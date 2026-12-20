#!/usr/bin/env python3
"""
virtual_ble.py — a software stand-in for the adapter's BLE radio (BlueNRG-2,
"bluespp" app 0.1.7), wired to the emulated STM32 (emu_gen2.py or
emu_gen3.py; both talk to the radio on USART2 at 115200 baud).

Behaviour is taken from the decompiled radio firmware, not invented:

  GATT          service FFE0 / char FFE1  = transparent data pipe (write + notify)
                service FFE3 / char FFE4  = 4-byte control magics (write + notify)
  link status   on connect   -> "OK+CONN\\n" to the STM32 UART   (status bit0)
                CCCD enable  -> status bit2 (notifications on)
                on disconnect-> "OK+LOST\\n"                      (bits cleared)
  UART -> BLE   forwarded as FFE1 notifications only while bit0 && bit2;
                otherwise bytes are collected up to '\\n' and fed to the
                AT parser (FUN_10065082 / FUN_10064e90).
  AT grammar    AT          exec  -> "OK\\n"
                AT+X?       query -> value + "OK\\n"   (ADDR STAT AAN AAV AAC BAC LDV)
                AT+X=?      test  -> "OK\\n" (not for STAT / AT)
                AT+X=...    set   -> "ERROR\\n" always
                AT+AUM      exec  -> enter update bootloader (reset)
  FFE4 magics   value = b1<<8|b2<<16|b3<<24 (byte 0 ignored), see FFE4_* below.
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
from emu_gen2 import Emu, SystemReset   # noqa: E402

USART2 = 0x40004400
FFE1 = "0000ffe1-0000-1000-8000-00805f9b34fb"
FFE4 = "0000ffe4-0000-1000-8000-00805f9b34fb"

FFE4_QUERY_2 = 0x6E2C8A00     # -> 02 <bootloader getter +4>
FFE4_QUERY_3 = 0x32269C00     # -> 03 <bootloader getter +8>
FFE4_REBOOT = 0x64E45E00      # -> system reset
FFE4_STACK_VER = 0x184C2200   # -> 07 <cfg[0x1c..0x1e]>
FFE4_ENTER_OTA = 0xB1FCF200   # -> set update flag + reset into bootloader
FFE4_GET_BANK = 0xDD204900    # -> 01 <bank 1|2>
FFE4_APP_VER = 0xA565EF00     # -> 06 00 01 07


class VirtualRadio:
    """Model of the bluespp radio app, bridging a central (the client) and the
    STM32 UART of an Emu instance."""

    def __init__(self, mac=bytes.fromhex("0080E1AB3C21"), bank=1,
                 stack_ver=(2, 1, 0), boot_getters=(1, 0)):
        self.mac = mac
        self.bank = bank
        self.stack_ver = stack_ver
        self.boot_getters = boot_getters      # values behind vtable +4 / +8
        self.status = 0
        self.at_line = bytearray()
        self.to_mcu = bytearray()             # bytes for the STM32 RX pin
        self.notify = {}                       # uuid -> callback
        self.events = []                       # human-readable log
        self.ota_requested = False
        self.rebooted = False

    # ---- central side --------------------------------------------------
    def central_connect(self):
        self.status |= 0x01
        self.to_mcu += b"OK+CONN\n"
        self.events.append("connect -> OK+CONN")

    def central_enable_notify(self, uuid, cb):
        self.notify[uuid] = cb
        if uuid == FFE1:
            self.status |= 0x04

    def central_disconnect(self):
        self.status = (self.status & ~0x05) | 0x02
        self.to_mcu += b"OK+LOST\n"
        self.notify.clear()
        self.events.append("disconnect -> OK+LOST")

    def central_write(self, uuid, data: bytes):
        if uuid == FFE1:
            self.to_mcu += data
        elif uuid == FFE4:
            self._ffe4(bytes(data))

    # ---- FFE4 control channel -------------------------------------------
    def _ffe4(self, d):
        if len(d) != 4:
            return
        v = (d[3] << 24) | (d[2] << 16) | (d[1] << 8)
        reply = None
        if v == FFE4_QUERY_2:
            reply = bytes([0x02, self.boot_getters[0] & 0xFF])
        elif v == FFE4_QUERY_3:
            reply = bytes([0x03, self.boot_getters[1] & 0xFF])
        elif v == FFE4_STACK_VER:
            reply = bytes([0x07, *self.stack_ver])
        elif v == FFE4_GET_BANK:
            reply = bytes([0x01, self.bank])
        elif v == FFE4_APP_VER:
            reply = bytes.fromhex("06000107")
        elif v == FFE4_REBOOT:
            self.rebooted = True
            self.events.append("FFE4 reboot")
        elif v == FFE4_ENTER_OTA:
            self.ota_requested = self.rebooted = True
            self.events.append("FFE4 enter-OTA")
        if reply is not None and FFE4 in self.notify:
            self.notify[FFE4](FFE4, bytearray(reply))

    # ---- STM32 UART TX side ---------------------------------------------
    def from_mcu(self, data: bytes):
        if not data:
            return
        if self.status & 0x05 == 0x05 and FFE1 in self.notify:
            for i in range(0, len(data), 20):
                self.notify[FFE1](FFE1, bytearray(data[i:i + 20]))
            return
        for b in data:                         # AT mode
            self.at_line.append(b)
            if b == 0x0A or len(self.at_line) >= 0x7F:
                self.to_mcu += self.at_command(bytes(self.at_line))
                self.at_line.clear()

    # ---- AT interpreter (exact port of FUN_10065082 + FUN_10064e90) ------
    TABLE = ["DUMMY", "AT", "AT+AUM", "AT+ADDR", "AT+STAT", "AT+AAN",
             "AT+AAV", "AT+AAC", "AT+BAC", "AT+LDV"]

    @classmethod
    def parse(cls, line: bytes):
        """-> (kind, index, args) ; kind 1=query 2=set 3=test 4=exec, 0=nomatch"""
        if not line.startswith(b"AT") or len(line.split(b"\0")[0]) < 3:
            return 0, 0, b""
        s = line[:0x40]
        eq = q = end = 0
        for i, c in enumerate(s):
            if c == 0:
                end = end or i
                break
            if c == ord("=") and not eq:
                eq = i
            elif c == ord("?") and not q:
                q = i
            elif c in (0x0D, 0x0A) and not end:
                end = i
        if not q and not eq:
            name, kind, argi = s[:end], 4, end
        elif not eq:
            name, kind, argi = s[:q], 1, q + 1
        elif not q:
            name, kind, argi = s[:eq], 2, eq + 1
        else:
            if eq != q - 1:
                return 0, 0, b""
            name, kind, argi = s[:eq], 3, q + 1
        for idx, n in enumerate(cls.TABLE):
            if idx and name == n.encode():
                return kind, idx, line[argi:]
        return 0, 0, b""

    def at_command(self, line: bytes) -> bytes:
        kind, idx, _ = self.parse(line)
        ok, err = b"OK\n", b"ERROR\n"
        if kind == 3:
            return ok if idx in (2, 3) or 5 <= idx <= 9 else err
        if kind == 4:
            if idx == 1:
                return ok
            if idx == 2:                       # AT+AUM: update mode + reset
                self.ota_requested = self.rebooted = True
                self.events.append("AT+AUM -> enter-OTA")
                return b""
            return err
        if kind == 1 and 3 <= idx <= 9:
            name = self.TABLE[idx]
            if name == "AT+ADDR":
                m = self.mac
                val = ("%02X:%02X:%02X:%02X:%02X:%02X\n" % tuple(m[:6])).encode()
            elif name == "AT+STAT":
                val = b"%02X" % self.status
            elif name == "AT+AAN":
                val = b"%d\n" % self.bank
            elif name == "AT+AAV":
                val = b"0.1.7\n"
            elif name == "AT+AAC":
                val = b"%d\n" % self.boot_getters[0]
            elif name == "AT+BAC":
                val = b"%d\n" % self.boot_getters[1]
            else:                              # AT+LDV
                val = ("%u.%u.%u\n" % self.stack_ver).encode()
            return val + ok
        return err                             # set form & unknown -> ERROR


class EmulatedDevice:
    """Owns the STM32 emulator + virtual radio and pumps bytes between them."""

    def __init__(self, image_path: str, gen: int = 2, boot_steps: int = 1500):
        image = open(image_path, "rb").read()
        if gen == 3:
            from emu_gen3 import Gen3Emu
            self.emu = Gen3Emu(image)
        else:
            self.emu = Emu(image)
        self.gen = gen
        self.radio = VirtualRadio()
        self.hooks: list = []          # called after every emulated millisecond
        for _ in range(boot_steps):
            self.emu.step()
        self.radio.from_mcu(self.emu.take_uart_tx(USART2))

    def pump(self, steps: int = 20):
        for _ in range(steps):
            if self.radio.to_mcu:
                self.emu.feed_uart(USART2, bytes(self.radio.to_mcu))
                self.radio.to_mcu.clear()
            if self.gen == 3:
                self.emu.set_ble_link(bool(self.radio.status & 0x01))
            self.emu.step()
            for hook in self.hooks:
                hook()
            tx = self.emu.take_uart_tx(USART2)
            if tx:
                self.radio.from_mcu(tx)


class EmulatedBleakClient:
    """bleak.BleakClient look-alike backed by an EmulatedDevice."""

    def __init__(self, device: EmulatedDevice):
        self.dev = device
        self.is_connected = False
        self._task = None

    async def _run(self):
        while self.is_connected:
            self.dev.pump(5)
            await asyncio.sleep(0)

    async def connect(self):
        self.is_connected = True
        self.dev.radio.central_connect()
        self._task = asyncio.create_task(self._run())

    async def start_notify(self, uuid, cb):
        self.dev.radio.central_enable_notify(uuid.lower(), cb)

    async def stop_notify(self, uuid):
        self.dev.radio.notify.pop(uuid.lower(), None)

    async def write_gatt_char(self, uuid, data, response=False):
        self.dev.radio.central_write(uuid.lower(), bytes(data))
        await asyncio.sleep(0)

    async def disconnect(self):
        self.dev.radio.central_disconnect()
        self.is_connected = False
        if self._task:
            await self._task
        self.dev.pump(20)
