#!/usr/bin/env python3
"""
obdeleven_client.py — a clean-room Python client for the Bluetooth LE protocol of
the OBDeleven OBD-II adapters (2nd and 3rd generation).

Independent interoperability research: not affiliated with or endorsed by the
adapter's maker. "OBDeleven" is a trademark of its owner. See README.md.

The protocol was reconstructed by reverse-engineering the adapter firmware, the
BLE radio firmware and the Android app's GATT / radio-update layer, then
VERIFIED by running the real firmware of both generations under emulation
(emu/) against simulated vehicles: every check in tests/ runs on gen2 and gen3.

Command surfaces implemented:
  (A) Adapter protocol in the FFE0/FFE1 data pipe (Op.*, Gen3Op.*), including
      the vehicle-session layer: raw CAN, ISO-TP (UDS), VW TP2.0, VW TP1.6,
      K-line (ISO 9141 / KWP2000), and gen3 CAN bit-rate detection.
  (B) Radio control channel, service FFE3 / characteristic FFE4 (RadioCtl.*),
      and the radio bootloader OTA protocol (Ota.*, CRC-16/ARC packets).
  (C) Radio AT interpreter on the internal MCU<->radio UART (AT.*).

================================================================================
PROVENANCE / CONFIDENCE  (nothing here is from vendor documentation)
================================================================================
  EMULATOR-VERIFIED on both generations (tests/):
    - frame codec (scrambled + plain, CRC-16/XMODEM, byte stuffing, 20-B chunks)
    - device commands (ping, status, serial, chip ID, battery voltage, gen3
      version strings) and the [opcode, status, data] reply layout
    - session types 1-7 end to end against simulated ECUs
  DECOMPILED from the radio firmware and run as a port (emu/virtual_ble.py):
    - GATT layout, FFE4 control magics, the AT grammar and its 9 commands
  DECOMPILED only (deliberately not exercised):
    - adapter flash programming 0x19-0x1B; raw-CAN filter sub-commands
  FROM THE ANDROID APP only (untested):
    - radio OTA (Ota, OBDElevenClient.radio_ota); the radio bootloader is not
      available, so its replies are as the app expects them

SAFETY: the BLE link has no authentication or encryption (the "scrambling" is a
reversible XOR whose key travels in the frame). Functions that write flash,
update the radio or change an ECU are marked DANGEROUS / WARNING below.

Requires `bleak` only for the live BLE transport. The codec, all command
builders and the AT layer have no dependencies and are unit-tested offline
(run this file with `--selftest`).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import struct
from dataclasses import dataclass
from enum import IntEnum
from typing import Callable, Optional

# -----------------------------------------------------------------------------
# BLE identifiers (radio firmware GATT block; layout confirmed by the Android app)
# -----------------------------------------------------------------------------
SERVICE_UUID = "0000ffe0-0000-1000-8000-00805f9b34fb"       # data service
CHAR_DATA_UUID = "0000ffe1-0000-1000-8000-00805f9b34fb"     # write + notify (data pipe)
SERVICE_CTRL_UUID = "0000ffe3-0000-1000-8000-00805f9b34fb"  # radio control service
CHAR_CTRL_UUID = "0000ffe4-0000-1000-8000-00805f9b34fb"     # 4-byte magics / OTA (write + notify)
CCCD_UUID = "00002902-0000-1000-8000-00805f9b34fb"
# Backward-compatible names (FFE3 is a *service*, not a characteristic)
CHAR_FFE3_UUID = SERVICE_CTRL_UUID
CHAR_FFE4_UUID = CHAR_CTRL_UUID

# Frame control bytes
SOF = 0x0F
EOF = 0x04
ESC = 0x05
_STUFF = {SOF, EOF, ESC}


# =============================================================================
# PART 1 — STM32 host protocol (over BLE FFE1)
# =============================================================================
class Op(IntEnum):
    # class 0x0 — link / handshake
    PING = 0x05               # -> ack (2 bytes)
    RESET = 0x06              # -> reset diag state; returns an info block

    # class 0x1 — device info + emulated-EEPROM config + flash programming
    GET_STATUS = 0x10         # -> 1 status byte (fw returns constant 0x1D)
    GET_SERIAL = 0x11         # -> 11 bytes serial/config (flash 0x0801F800)
    GET_CHIP_ID = 0x12        # -> 12 bytes STM32 96-bit unique ID (0x1FFFF7E8)
    GET_CFG3 = 0x13           # -> 3 x uint16 from EEPROM keys 0,2,4
    SET_CFG3 = 0x14           # req: 3 x uint16 -> EEPROM keys 0,2,4
    GET_BATTERY_VOLT = 0x15   # -> float32 battery voltage
    SET_CFG1 = 0x16           # req: uint16 -> EEPROM key 6
    GET_CFG2 = 0x17           # -> values from EEPROM keys 8,10
    SET_CHANNEL_CFG = 0x18    # req: cfg for keys 8,10 + 3 channel-priority bytes
    FLASH_BEGIN = 0x19        # req: {uint16 block_count, uint32 base_addr}
    FLASH_WRITE = 0x1A        # req: {uint32 flash_addr, uint16 len, data[len]}
    FLASH_VERIFY = 0x1B       # -> digest over the programmed region

    # class 0x2 — diagnostic session (vehicle protocol state machines)
    SESSION_SELECT = 0x20     # req byte: session type 1..6 (also closes current)
    SESSION_OPEN = 0x21       # open/activate session (arg follows)
    SESSION_REQUEST = 0x22    # issue a request within the session


# status/return codes seen in the flash path (FUN_08005778/5738 mapping)
class Status(IntEnum):
    OK = 0x00
    GENERIC_ERR = 0x02
    ALIGN_ERR = 0x03          # odd length / misaligned
    PROG_FAIL = 0x06
    RANGE_ERR = 0x09          # address/size outside allowed flash window
    BUSY = 0xAB


# -----------------------------------------------------------------------------
# gen3 ("ThirdGen" app 1.2.2) command set — EMULATOR-VERIFIED (emu/emu_gen3.py).
# Same transport, frame codec, reply layout [opcode, status, data...] and the
# same session layer (0x20/0x21/0x22, types 1..7) as gen2, so every typed
# OBDElevenClient method works on both generations. Differences: gen3 has a
# few extra opcodes (below), session type 7, and answers status 0x06 to an
# unknown opcode (gen2 stays silent).
# -----------------------------------------------------------------------------
class Gen3Op(IntEnum):
    PING = 0x05               # -> 05 00
    RESET = 0x06              # reboots the adapter
    GET_INFO_08 = 0x08        # -> 08 00 03 (hardware generation?)
    GET_STATUS = 0x10         # -> 10 00 02 00
    GET_SERIAL = 0x11         # -> 11 00 <11 bytes> (all FF on a blank EEPROM)
    GET_CHIP_ID = 0x12        # -> 12 00 <96-bit MCU unique ID>
    GET_13 = 0x13             # -> 13 00 <6 bytes> (config words, like gen2 GET_CFG3)
    ACTION_14 = 0x14          # needs arguments: -> 14 01 without
    GET_VOLTAGE = 0x15        # -> 15 00 <volts> <hundredths>
    ACTION_16 = 0x16          # needs arguments: -> 16 01 without
    GET_17 = 0x17             # needs arguments: -> 17 01 without
    ACTION_18 = 0x18          # needs arguments: -> 18 01 without
    GET_1B = 0x1B             # no reply without arguments
    READ_BLOB_1C = 0x1C       # -> 1C 00 "1.2.2+Hotfix.Application.Public.Release"
    READ_BLOB_1D = 0x1D       # -> 1D 00 "1.0.1" (bootloader version)
    SESSION_SELECT = 0x20     # same as gen2, plus type 7 (CAN bit-rate detection)
    SESSION_OPEN = 0x21       # session DATA path (same as gen2)
    SESSION_REQUEST = 0x22    # session CONFIG / connect path (same as gen2)
    SEGMENTED_XFER = 0x7E     # multi-part transfer handler (FUN_08022a64); an empty
                              #   request answers 7E 00 10 01 22 02 08 01 — not decoded
    NEG_RESPONSE = 0x7F       # (no handler: 7F 06 like any unknown opcode)

GEN3_UNKNOWN_OPCODE = 0x06    # status byte gen3 returns for an unhandled opcode


# -----------------------------------------------------------------------------
# CRC-16/XMODEM (poly 0x1021, init 0x0000, MSB-first)  — matches FUN_08005380
# -----------------------------------------------------------------------------
def crc16_xmodem(data: bytes, crc: int = 0x0000) -> int:
    for b in data:
        for bit in range(7, -1, -1):
            msb = (crc >> 15) & 1
            inbit = (b >> bit) & 1
            crc = (crc << 1) & 0xFFFF
            if msb ^ inbit:
                crc ^= 0x1021
    return crc & 0xFFFF


def ror8(v: int) -> int:
    """Rotate an 8-bit value right by one bit (the firmware's key step)."""
    return ((v & 1) << 7 | (v >> 1)) & 0xFF


# -----------------------------------------------------------------------------
# Frame codec
# -----------------------------------------------------------------------------
def _stuff(out: bytearray, b: int) -> None:
    if b in _STUFF:
        out.append(ESC)
    out.append(b & 0xFF)


def encode_frame(payload: bytes, key: Optional[int] = None, scramble: bool = True) -> bytes:
    """Build a complete on-wire frame (mirrors device TX FUN_08007764)."""
    out = bytearray([SOF])
    if scramble:
        if key is None:
            key = os.urandom(1)[0]
        key |= 0x80                      # MSB set => scrambled marker; keeps KEY >= 0x80
        out.append(key)                  # KEY sent raw (never a control byte)
        crc = crc16_xmodem(bytes([key]))
        k = key
        for b in payload:
            s = (k ^ b) & 0xFF
            _stuff(out, s)
            crc = crc16_xmodem(bytes([s]), crc)
            k = ror8(k)
    else:
        crc = 0x0000
        for b in payload:
            _stuff(out, b)
            crc = crc16_xmodem(bytes([b]), crc)
    _stuff(out, crc & 0xFF)
    _stuff(out, (crc >> 8) & 0xFF)
    out.append(EOF)
    return bytes(out)


@dataclass
class DecodedFrame:
    payload: bytes            # payload[0] = opcode / response type
    key: Optional[int]
    crc_ok: bool
    raw: bytes = b""

    @property
    def opcode(self) -> int:
        return self.payload[0] if self.payload else -1


def _unstuff(body: bytes) -> bytes:
    out = bytearray()
    i = 0
    while i < len(body):
        if body[i] == ESC and i + 1 < len(body):
            out.append(body[i + 1]); i += 2
        else:
            out.append(body[i]); i += 1
    return bytes(out)


def decode_frame(raw: bytes) -> DecodedFrame:
    b = raw
    if b and b[0] == SOF:
        b = b[1:]
    if b and b[-1] == EOF:
        b = b[:-1]
    data = _unstuff(b)
    if len(data) < 2:
        return DecodedFrame(b"", None, False, raw)
    crc_rx = data[-2] | (data[-1] << 8)
    body = data[:-2]
    if body and (body[0] & 0x80):                       # scrambled
        key = body[0]
        crc_calc = crc16_xmodem(body)
        k = key
        payload = bytearray()
        for s in body[1:]:
            payload.append((s ^ k) & 0xFF); k = ror8(k)
        return DecodedFrame(bytes(payload), key, crc_calc == crc_rx, raw)
    crc_calc = crc16_xmodem(body)                        # plaintext
    return DecodedFrame(bytes(body), None, crc_calc == crc_rx, raw)


class FrameReassembler:
    """Feed BLE-notification chunks; yields complete decoded frames; survives
    frames split across notifications and escape bytes on a chunk boundary."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._in = False
        self._esc = False

    def feed(self, chunk: bytes):
        frames = []
        for byte in chunk:
            if not self._in:
                if byte == SOF:
                    self._in = True; self._buf = bytearray([SOF]); self._esc = False
                continue
            if self._esc:
                self._buf.append(byte); self._esc = False; continue
            if byte == ESC:
                self._buf.append(byte); self._esc = True; continue
            if byte == EOF:
                self._buf.append(EOF); frames.append(decode_frame(bytes(self._buf)))
                self._in = False; self._buf = bytearray(); continue
            if byte == SOF:
                self._buf = bytearray([SOF]); continue
            self._buf.append(byte)
        return frames


# -----------------------------------------------------------------------------
# Command builders (payload = opcode byte + arguments)
# -----------------------------------------------------------------------------
def cmd(op: int, *parts: bytes) -> bytes:
    return bytes([op]) + b"".join(parts)

# link
def build_ping() -> bytes:              return cmd(Op.PING)
def build_reset() -> bytes:             return cmd(Op.RESET)
# info
def build_get_status() -> bytes:        return cmd(Op.GET_STATUS)
def build_get_serial() -> bytes:        return cmd(Op.GET_SERIAL)
def build_get_chip_id() -> bytes:       return cmd(Op.GET_CHIP_ID)
def build_get_battery_voltage() -> bytes: return cmd(Op.GET_BATTERY_VOLT)
# emulated-EEPROM key/value config
def build_get_cfg3() -> bytes:          return cmd(Op.GET_CFG3)             # keys 0,2,4
def build_get_cfg2() -> bytes:          return cmd(Op.GET_CFG2)             # keys 8,10

def build_set_cfg3(v0: int, v1: int, v2: int) -> bytes:
    """0x14 — write EEPROM keys 0,2,4 (3 x uint16, little-endian). INFERRED order."""
    return cmd(Op.SET_CFG3, struct.pack("<HHH", v0, v1, v2))

def build_set_cfg1(value: int) -> bytes:
    """0x16 — write EEPROM key 6 (uint16)."""
    return cmd(Op.SET_CFG1, struct.pack("<H", value))

def build_set_channel_cfg(kv8: int, kv10: int, prio0: int, prio1: int, prio2: int) -> bytes:
    """0x18 — write EEPROM keys 8,10 and 3 channel-priority bytes (INFERRED).

    FUN_08002f64 stores {kv8, kv10}; FUN_080069a0 stores the 3 priority bytes
    that FUN_08004600 uses to pick the active comms channel (lowest value wins).
    """
    return cmd(Op.SET_CHANNEL_CFG,
               struct.pack("<HH", kv8, kv10), bytes([prio0 & 0xFF, prio1 & 0xFF, prio2 & 0xFF]))

# flash programming (DFU / calibration store)  -- WRITES STM32 INTERNAL FLASH
def build_flash_begin(block_count: int, base_addr: int) -> bytes:
    """0x19 — announce `block_count` upcoming FLASH_WRITE blocks at `base_addr`."""
    return cmd(Op.FLASH_BEGIN, struct.pack("<HI", block_count, base_addr))

def build_flash_write(flash_addr: int, data: bytes) -> bytes:
    """0x1A — one flash block: {uint32 flash_addr, uint16 len, data}.

    flash_addr must be in the device's writable flash window (>= 0x08000000);
    len must be even (halfword programming). After the announced number of
    blocks the device erases the target pages and programs them, then replies
    with a Status byte. DANGER: this writes the device's own firmware flash.
    """
    if len(data) % 2:
        data += b"\x00"
    return cmd(Op.FLASH_WRITE, struct.pack("<IH", flash_addr, len(data)), data)

def build_flash_verify() -> bytes:
    """0x1B — compute/return a digest over the programmed region."""
    return cmd(Op.FLASH_VERIFY)

# -----------------------------------------------------------------------------
# gen2 vehicle-session layer (dispatcher FUN_08004a84, class 0x2_). Six session
# objects live in RAM @0x20000014..0x2000007C, each with a vtable
# [init, close, open, tick, request]:
#   0x20 <type>   close current session, select + init `type`   -> 20 00
#   0x21 <...>    session.open(args)    — the DATA path (send)   -> 21 <status>..
#   0x22 <sub>..  session.request(args) — the CONFIG/CONNECT path -> 22 <status>..
# With no session selected 0x21/0x22 reply <op> FE; unknown 0x2_ sub-op -> FF.
# Every type is emulator-verified on both generations (tests/test_sessions.py).
# gen2 accepts any type byte in 0x20 but only 1..6 create a session (0x21/0x22
# then answer FE); gen3 answers 20 FF for a type above 7.
# -----------------------------------------------------------------------------
class Session(IntEnum):
    NONE = 0
    RAW_CAN = 1        # transmit/receive raw CAN frames
    ISOTP = 2          # ISO 15765-2 over CAN (UDS / KWP-on-CAN)
    VW_TP20 = 3        # VW TP2.0 (channel setup via CAN 0x200, 1 s keep-alive)
    VW_TP16 = 4        # VW TP1.6 (channel setup via CAN 0x200)
    KLINE = 5          # K-line 5-baud init -> ISO 9141-2 / KWP2000
    ISOTP_ALT = 6      # ISO-TP object + FUN_080038a0(1) (alternate CAN pins)
    CAN_AUTOBAUD = 7   # gen3 only: measure the bus bit rate (22 00 xx -> 22 00 <CanBitrate>)


class CanBitrate(IntEnum):        # bxCAN prescaler table, 9 tq @ 36 MHz APB1
    K100 = 0
    K125 = 1
    K250 = 2
    K500 = 3                      # default after session init (BTR 0x00240007)
    M1 = 4


class SessionStatus(IntEnum):     # status byte after 0x21 / 0x22
    OK = 0x00
    ISOTP_SEQUENCE = 0x05         # consecutive-frame sequence mismatch
    ISOTP_BAD_FC = 0x06           # flow-control frame not understood
    ISOTP_FC_OVERFLOW = 0x07      # ECU flow-control = overflow
    KLINE_INIT_FAILED = 0x09      # no sync byte / baud rate not measurable
    KLINE_UART = 0x0B             # gen3: UART setup failed or KB1 timeout
    KLINE_KB2_TIMEOUT = 0x0C      # gen3
    KLINE_ADDR_INV = 0x0D         # gen3: ECU's inverted address wrong or missing
    KLINE_BAD_KEYBYTES = 0x0E     # gen3: key bytes not recognised
    NO_SESSION = 0xFE             # 0x21/0x22 with no session selected
    FAILED = 0xFF                 # connect retries exhausted / bad argument


def build_session_select(session_type: int) -> bytes:
    """0x20 — close the current session and select/init `session_type` (Session)."""
    return cmd(Op.SESSION_SELECT, bytes([session_type & 0xFF]))

def build_session_open(arg: bytes = b"") -> bytes:
    """0x21 — raw session.open(arg) (data path). Prefer the typed builders below."""
    return cmd(Op.SESSION_OPEN, arg)

def build_session_request(arg: bytes = b"") -> bytes:
    """0x22 — raw session.request(arg) (config path). Prefer the typed builders."""
    return cmd(Op.SESSION_REQUEST, arg)

def _can_id(can_id: int, extended: bool) -> bytes:
    """CAN ID as u32 LE; bit 31 marks a 29-bit identifier."""
    v = (can_id & 0x1FFFFFFF) | 0x80000000 if extended else can_id & 0x7FF
    return struct.pack("<I", v)

# --- ISO-TP (Session.ISOTP) — emulator-verified --------------------------------
def build_isotp_set_tx_id(can_id: int, extended: bool = False) -> bytes:
    """22 01 <id u32 LE> — CAN ID the device transmits requests on (e.g. 0x7E0)."""
    return cmd(Op.SESSION_REQUEST, b"\x01", _can_id(can_id, extended))

def build_isotp_set_rx_id(can_id: int, extended: bool = False) -> bytes:
    """22 00 <id u32 LE> — CAN ID accepted as the ECU's response (e.g. 0x7E8)."""
    return cmd(Op.SESSION_REQUEST, b"\x00", _can_id(can_id, extended))

def build_isotp_set_ext_address(addr: Optional[int]) -> bytes:
    """22 02 <addr> — ISO-TP extended-addressing byte; None = normal addressing."""
    return cmd(Op.SESSION_REQUEST, b"\x02", bytes([0xFF if addr is None else addr & 0xFF]))

def build_isotp_send(pdu: bytes) -> bytes:
    """21 <len u16 LE> <PDU> — send a diagnostic PDU; firmware does SF/FF/CF/FC
    (sends FC 30 00 01 itself, pads to DLC 8 with 00).
    Replies: 21 00 (transmitted), then 21 00 <len u16 LE> <response PDU>,
    or 21 <SessionStatus> on a transport error."""
    return cmd(Op.SESSION_OPEN, struct.pack("<H", len(pdu)), pdu)

# --- raw CAN (Session.RAW_CAN) — decompiled -------------------------------------
def build_can_set_bitrate(rate: int) -> bytes:
    """22 00 <CanBitrate> — raw-CAN session bus speed."""
    return cmd(Op.SESSION_REQUEST, b"\x00", bytes([rate & 0xFF]))

def build_can_set_filter(mode: int, code: int) -> bytes:
    """22 01 <mode> <code u32 LE> — acceptance filter id/mode."""
    return cmd(Op.SESSION_REQUEST, b"\x01", bytes([mode & 0xFF]), struct.pack("<I", code))

def build_can_set_mask(mode: int, mask: int, bank: int = 0) -> bytes:
    """22 02 <bank> <mode> <mask u32 LE> — acceptance filter mask."""
    return cmd(Op.SESSION_REQUEST, b"\x02", bytes([bank & 0xFF, mode & 0xFF]), struct.pack("<I", mask))

def build_can_send(can_id: int, data: bytes, extended: bool = False) -> bytes:
    """21 <len u16> <id u32 LE> <dlc> <data> — transmit one frame (DLC <= 8;
    the firmware ignores len and replies 21 FF for DLC > 8)."""
    if len(data) > 8:
        raise ValueError("CAN payload > 8 bytes")
    return cmd(Op.SESSION_OPEN, struct.pack("<H", len(data) + 5), _can_id(can_id, extended),
               bytes([len(data)]), data)

@dataclass
class CanFrame:
    can_id: int          # bit 31 set = extended
    data: bytes

    @property
    def extended(self) -> bool:
        return bool(self.can_id & 0x80000000)

def parse_can_frame(payload: bytes) -> Optional[CanFrame]:
    """Unsolicited 21 00 <len u16> <id u32 LE> <dlc> <data> (raw-CAN RX callback,
    emulator-verified). Received 29-bit IDs arrive without the bit-31 flag."""
    if len(payload) < 9 or payload[0] != Op.SESSION_OPEN or payload[1] != 0:
        return None
    cid = struct.unpack_from("<I", payload, 4)[0]
    return CanFrame(cid, payload[9:9 + payload[8]])

# --- VW TP2.0 / TP1.6 / K-line (Sessions 3/4/5) ----------------------------------
def build_connect(ecu_address: int) -> bytes:
    """22 00 <addr> — TP2.0/TP1.6: channel setup on CAN 0x200 (10 tries, then 22 FF);
    K-line: 5-baud address init (~2 s for the address, then the ECU's sync and
    key bytes): 22 00 <bit time u16> <KB1> <KB2>, or 22 <error> (see
    SessionStatus.KLINE_*). Gen3 session 7 uses the same bytes to start the
    bit-rate detector (see OBDElevenClient.can_detect_bitrate)."""
    return cmd(Op.SESSION_REQUEST, b"\x00", bytes([ecu_address & 0xFF]))

def build_session_send(data: bytes) -> bytes:
    """21 <len u16 LE> <data> — send on an open TP2.0/TP1.6/K-line channel
    (21 FE until build_connect succeeded). TP2.0/TP1.6 data = vw_tp_message(pdu);
    K-line data = a complete frame, e.g. kwp_frame(pdu). The adapter answers
    21 00 (sent), then 21 00 <len> <response>; TP1.6 and K-line follow that with
    an empty 21 00 00 00."""
    return cmd(Op.SESSION_OPEN, struct.pack("<H", len(data)), data)

def parse_session_data(payload: bytes) -> Optional[bytes]:
    """21 00 <len u16 LE> <data> -> data (vehicle response). None for a bare ack."""
    if len(payload) >= 4 and payload[0] == Op.SESSION_OPEN and payload[1] == 0:
        n = struct.unpack_from("<H", payload, 2)[0]
        return payload[4:4 + n]
    return None

def kline_protocol(kb1: int, kb2: int) -> Optional[str]:
    """Protocol the gen3 firmware picks from the key bytes (FUN_0801f708):
    both are first stripped of their parity bit, then
      KW1281 (VW)      01/05, 01/0A or 09/00
      ISO 9141-2       08/08 (the firmware also compares with 94/94, which can
                       never match after the parity strip, so 94/94 ECUs end
                       up in the next rule)
      KWP2000          KB1 & 0x70 and KB2 & 0x0F both non-zero (ISO 14230)
    and anything else fails the connect with status 0x0E (returns None here)."""
    kb1, kb2 = kb1 & 0x7F, kb2 & 0x7F
    if (kb1, kb2) in ((0x01, 0x05), (0x01, 0x0A), (0x09, 0x00)):
        return "KW1281"
    if (kb1, kb2) == (0x08, 0x08):
        return "ISO9141-2"
    if kb1 & 0x70 and kb2 & 0x0F:
        return "KWP2000"
    return None

def parse_kline_init(payload: bytes) -> Optional[dict]:
    """22 00 <bit time us, u16 LE> <KB1> <KB2> after a successful K-line connect
    (emulator-verified on gen2 and gen3, e.g. 22 00 60 00 69 0F = 96 us/bit,
    i.e. 10400 baud, key bytes E9 8F with the parity bit removed). A failed
    connect is 22 <SessionStatus.KLINE_*>. Returns None on failure."""
    if len(payload) >= 6 and payload[0] == Op.SESSION_REQUEST and payload[1] == 0:
        bit_us = struct.unpack_from("<H", payload, 2)[0]
        kb1, kb2 = payload[4], payload[5]
        return {"bit_time_us": bit_us, "baud": round(1e6 / bit_us) if bit_us else 0,
                "kb1": kb1, "kb2": kb2, "protocol": kline_protocol(kb1, kb2)}
    return None

def kwp_frame(pdu: bytes, target: int = 0x01, source: int = 0xF1) -> bytes:
    """ISO 14230 (KWP2000 on K-line) frame: format byte 0x80|len, target,
    source, PDU, 8-bit additive checksum. In a K-line session the adapter sends
    exactly the bytes you give it, so the client builds the whole frame."""
    if not 0 < len(pdu) <= 0x3F:
        raise ValueError("KWP2000 PDU must be 1..63 bytes")
    msg = bytes([0x80 | len(pdu), target & 0xFF, source & 0xFF]) + pdu
    return msg + bytes([sum(msg) & 0xFF])

def parse_kwp_frame(frame: bytes) -> Optional[bytes]:
    """KWP2000 frame -> service PDU (None if the length or checksum is wrong)."""
    if len(frame) < 5 or sum(frame[:-1]) & 0xFF != frame[-1]:
        return None
    n = frame[0] & 0x3F
    if frame[0] & 0xC0 == 0x80 and n and len(frame) == n + 4:
        return frame[3:3 + n]
    if frame[0] & 0xC0 == 0x80 and n == 0 and len(frame) >= 5:   # length byte form
        return frame[4:4 + frame[3]]
    return None

def vw_tp_message(pdu: bytes) -> bytes:
    """TP2.0 / TP1.6 carry a 2-byte big-endian length in front of the KWP PDU."""
    return struct.pack(">H", len(pdu)) + pdu

def parse_vw_tp_message(data: bytes) -> Optional[bytes]:
    if len(data) < 2:
        return None
    n = struct.unpack_from(">H", data, 0)[0]
    return data[2:2 + n] if len(data) >= 2 + n else None

# response parse helpers. Every gen2 reply is [opcode, status, data...]
def reply_status(payload: bytes) -> Optional[int]:
    return payload[1] if len(payload) >= 2 else None

def reply_data(payload: bytes) -> bytes:
    return payload[2:] if len(payload) >= 2 else b""

def parse_chip_id(payload: bytes) -> Optional[bytes]:
    """0x12 -> the STM32 96-bit unique device ID (emulator-verified)."""
    body = reply_data(payload)
    return body[:12] if len(body) >= 12 else None

def parse_battery_voltage(payload: bytes) -> Optional[float]:
    """0x15 -> volts, sent as {whole, hundredths} (emulator-verified;
    ADC counts * 0.014036 V)."""
    body = reply_data(payload)
    return body[0] + body[1] / 100.0 if len(body) >= 2 else None

def parse_cfg3(payload: bytes):
    body = reply_data(payload)
    return struct.unpack_from("<HHH", body, 0) if len(body) >= 6 else None


# -----------------------------------------------------------------------------
# gen3 command builders: opcode byte + arguments, exactly as for gen2.
# -----------------------------------------------------------------------------
def g3(op: int, *parts: bytes) -> bytes:
    return bytes([op]) + b"".join(parts)

def g3_ping() -> bytes:            return g3(Gen3Op.PING)
def g3_reset() -> bytes:           return g3(Gen3Op.RESET)
def g3_get_info08() -> bytes:      return g3(Gen3Op.GET_INFO_08)
def g3_get_status() -> bytes:      return g3(Gen3Op.GET_STATUS)
def g3_get_serial() -> bytes:      return g3(Gen3Op.GET_SERIAL)
def g3_get_chip_id() -> bytes:     return g3(Gen3Op.GET_CHIP_ID)
def g3_get13() -> bytes:           return g3(Gen3Op.GET_13)
def g3_get_voltage() -> bytes:     return g3(Gen3Op.GET_VOLTAGE)
def g3_get17(args: bytes = b"") -> bytes: return g3(Gen3Op.GET_17, args)
def g3_get1b(args: bytes = b"") -> bytes: return g3(Gen3Op.GET_1B, args)
def g3_read_blob1c() -> bytes:     return g3(Gen3Op.READ_BLOB_1C)
def g3_read_blob1d() -> bytes:     return g3(Gen3Op.READ_BLOB_1D)
# 0x14/0x16/0x18 take arguments whose layout is not decoded (status 01 without)
def g3_action14(args: bytes = b"") -> bytes: return g3(Gen3Op.ACTION_14, args)
def g3_action16(args: bytes = b"") -> bytes: return g3(Gen3Op.ACTION_16, args)
def g3_action18(args: bytes = b"") -> bytes: return g3(Gen3Op.ACTION_18, args)
def g3_session_select(session_type: int) -> bytes:
    return g3(Gen3Op.SESSION_SELECT, bytes([session_type & 0xFF]))
def g3_session_open(arg: bytes = b"") -> bytes:
    """0x21 — same as build_session_open (session data path)."""
    return g3(Gen3Op.SESSION_OPEN, arg)
def g3_session_request(arg: bytes = b"") -> bytes:
    """0x22 — same as build_session_request (session config path)."""
    return g3(Gen3Op.SESSION_REQUEST, arg)
def g3_segmented(data: bytes = b"") -> bytes:
    """0x7E — raw access to the (undecoded) multi-part transfer handler."""
    return g3(Gen3Op.SEGMENTED_XFER, data)

def parse_g3_voltage(payload: bytes):
    """gen3 0x15 reply -> volts ({whole, hundredths}, same as gen2)."""
    return parse_battery_voltage(payload)

def parse_g3_text(payload: bytes) -> Optional[str]:
    """0x1C / 0x1D version strings."""
    body = reply_data(payload)
    return body.decode("ascii", "replace") if payload and payload[1:2] == b"\x00" else None


# =============================================================================
# PART 1b — Vehicle diagnostic layer that rides on the session opcodes
#   The device's session objects move bytes to/from the car; the *content* is a
#   standard diagnostic PDU. These helpers build/parse those PDUs (UDS, ISO 14229)
#   and do ISO-TP (ISO 15765-2) segmentation for payloads the client must frame.
#   A built PDU goes to SESSION_REQUEST (0x22); large PDUs can be streamed over
#   SEGMENTED_XFER (0x7E). So the session commands become usable, not opaque.
# =============================================================================
class UDSService(IntEnum):
    DIAGNOSTIC_SESSION_CONTROL = 0x10
    ECU_RESET = 0x11
    CLEAR_DTC = 0x14
    READ_DTC = 0x19
    READ_DATA_BY_ID = 0x22
    READ_MEMORY_BY_ADDRESS = 0x23
    SECURITY_ACCESS = 0x27
    COMMUNICATION_CONTROL = 0x28
    WRITE_DATA_BY_ID = 0x2E
    IO_CONTROL_BY_ID = 0x2F
    ROUTINE_CONTROL = 0x31
    REQUEST_DOWNLOAD = 0x34
    TRANSFER_DATA = 0x36
    REQUEST_TRANSFER_EXIT = 0x37
    TESTER_PRESENT = 0x3E
    CONTROL_DTC_SETTING = 0x85

NEG_RESPONSE_SID = 0x7F
POSITIVE_OFFSET = 0x40

UDS_NRC = {
    0x10: "generalReject", 0x11: "serviceNotSupported", 0x12: "subFunctionNotSupported",
    0x13: "incorrectMessageLengthOrInvalidFormat", 0x14: "responseTooLong",
    0x21: "busyRepeatRequest", 0x22: "conditionsNotCorrect", 0x24: "requestSequenceError",
    0x31: "requestOutOfRange", 0x33: "securityAccessDenied", 0x35: "invalidKey",
    0x36: "exceedNumberOfAttempts", 0x37: "requiredTimeDelayNotExpired",
    0x70: "uploadDownloadNotAccepted", 0x71: "transferDataSuspended",
    0x72: "generalProgrammingFailure", 0x73: "wrongBlockSequenceCounter",
    0x78: "requestCorrectlyReceived-ResponsePending",
    0x7E: "subFunctionNotSupportedInActiveSession",
    0x7F: "serviceNotSupportedInActiveSession",
    0x92: "voltageTooHigh", 0x93: "voltageTooLow",
}


def uds(service: int, *parts: bytes) -> bytes:
    return bytes([service]) + b"".join(parts)

def uds_session_control(sub: int = 0x01) -> bytes:        return uds(UDSService.DIAGNOSTIC_SESSION_CONTROL, bytes([sub]))
# WARNING: the builders below that CHANGE the vehicle (ECU reset, write data,
# clear DTCs, routine control, I/O control, security access) act on a real car
# when sent through a real adapter. Resetting an ECU or driving an actuator
# while the engine runs or the car moves can be dangerous; writing wrong data
# can disable a control unit. Use them only on a bench or a parked car, and
# only when you know what the identifiers mean for that specific ECU.
def uds_ecu_reset(sub: int = 0x01) -> bytes:              return uds(UDSService.ECU_RESET, bytes([sub]))
def uds_tester_present(sub: int = 0x00) -> bytes:         return uds(UDSService.TESTER_PRESENT, bytes([sub]))
def uds_read_data_by_id(did: int) -> bytes:              return uds(UDSService.READ_DATA_BY_ID, struct.pack(">H", did))
def uds_write_data_by_id(did: int, data: bytes) -> bytes: return uds(UDSService.WRITE_DATA_BY_ID, struct.pack(">H", did), data)
def uds_security_request_seed(level: int = 1) -> bytes:   return uds(UDSService.SECURITY_ACCESS, bytes([level]))          # odd subfn
def uds_security_send_key(level: int, key: bytes) -> bytes: return uds(UDSService.SECURITY_ACCESS, bytes([level + 1]), key)  # even subfn
def uds_routine_control(sub: int, routine_id: int, data: bytes = b"") -> bytes:
    return uds(UDSService.ROUTINE_CONTROL, bytes([sub]), struct.pack(">H", routine_id), data)
def uds_read_dtc(sub: int = 0x02, mask: int = 0xFF) -> bytes: return uds(UDSService.READ_DTC, bytes([sub, mask & 0xFF]))
def uds_clear_dtc(group: int = 0xFFFFFF) -> bytes:        return uds(UDSService.CLEAR_DTC, struct.pack(">I", group)[1:])
def uds_io_control(did: int, param: int, data: bytes = b"") -> bytes:
    return uds(UDSService.IO_CONTROL_BY_ID, struct.pack(">H", did), bytes([param]), data)


@dataclass
class UDSResponse:
    positive: bool
    service: int                 # requested service id (for +resp: resp[0]-0x40)
    data: bytes = b""            # positive-response data (after the SID echo)
    nrc: Optional[int] = None    # negative-response code
    pending: bool = False        # NRC 0x78 "response pending"

    @property
    def nrc_name(self) -> Optional[str]:
        return UDS_NRC.get(self.nrc) if self.nrc is not None else None


def parse_uds_response(resp: bytes) -> Optional[UDSResponse]:
    if not resp:
        return None
    if resp[0] == NEG_RESPONSE_SID and len(resp) >= 3:
        nrc = resp[2]
        return UDSResponse(False, resp[1], b"", nrc, pending=(nrc == 0x78))
    return UDSResponse(True, resp[0] - POSITIVE_OFFSET, resp[1:])


# --- ISO-TP (ISO 15765-2) classic-addressing segmentation/reassembly ----------
def isotp_segment(pdu: bytes) -> list:
    """Split a PDU into ISO-TP frames (SF, or FF + consecutive CFs)."""
    if len(pdu) <= 7:
        return [bytes([len(pdu)]) + pdu]
    frames = [bytes([0x10 | ((len(pdu) >> 8) & 0x0F), len(pdu) & 0xFF]) + pdu[:6]]
    rest, sn = pdu[6:], 1
    while rest:
        frames.append(bytes([0x20 | (sn & 0x0F)]) + rest[:7])
        rest, sn = rest[7:], sn + 1
    return frames


class IsoTpReassembler:
    """Reassemble ISO-TP SF/FF/CF frames back into a PDU."""
    def __init__(self):
        self._buf = bytearray(); self._expected = 0; self._sn = 0; self._active = False

    def feed(self, frame: bytes) -> Optional[bytes]:
        if not frame:
            return None
        pci = frame[0] >> 4
        if pci == 0:                                   # single frame
            n = frame[0] & 0x0F
            return bytes(frame[1:1 + n])
        if pci == 1:                                   # first frame
            self._expected = ((frame[0] & 0x0F) << 8) | frame[1]
            self._buf = bytearray(frame[2:8]); self._sn = 1; self._active = True
            return None
        if pci == 2 and self._active:                  # consecutive frame
            self._buf += frame[1:8]
            if len(self._buf) >= self._expected:
                self._active = False
                return bytes(self._buf[:self._expected])
            return None
        return None


# =============================================================================
# PART 2 — Radio module AT command set (over the STM32<->radio UART)
# =============================================================================
class AT:
    """The bluespp 0.1.7 radio's AT interpreter on the STM32<->radio UART
    (USART2, 115200 8N1 + CTS). Not reachable over BLE: the radio only parses
    AT while no central has notifications enabled (status & 5 != 5); once the
    phone subscribes to FFE1, UART bytes are forwarded verbatim.

    Exact port of the parser FUN_10065082 + dispatcher FUN_10064E90 (radio
    bank A, linked at 0x10064800):
      * a line must start with "AT", be >= 3 chars, end in CR or LF;
      * form is decided by the first '=' and '?':
          AT+X      exec       AT+X?    query
          AT+X=..   set        AT+X=?   test
      * names (table stride 0x44): AT, AT+AUM, AT+ADDR, AT+STAT, AT+AAN,
        AT+AAV, AT+AAC, AT+BAC, AT+LDV.
    Behaviour (every set form and every unknown line returns "ERROR\\n" — the
    firmware accepts NO operands at all):
      exec  AT            -> OK
      exec  AT+AUM        -> no reply; sets the update flag and resets into the
                             radio bootloader (OTA mode)
      test  AT+X=?        -> OK for AUM, ADDR, AAN, AAV, AAC, BAC, LDV
      query AT+ADDR?      -> "%02X:%02X:%02X:%02X:%02X:%02X\\n" OK   (BD address)
      query AT+STAT?      -> "%02X" OK (no newline) bit0 connected,
                             bit1 disconnect pending, bit2 notify enabled
      query AT+AAN?       -> "%d\\n" OK  running app bank (1/2, 0 = unknown)
      query AT+AAV?       -> "0.1.7\\n" OK  app version
      query AT+AAC?       -> "%d\\n" OK  bootloader value #1
      query AT+BAC?       -> "%d\\n" OK  bootloader value #2
      query AT+LDV?       -> "%u.%u.%u\\n" OK  BLE stack version
    Asynchronous events: "OK+CONN\\n" (central connected), "OK+LOST\\n"
    (central disconnected). All verified by running the port against the
    emulated STM32 (emu/virtual_ble.py).
    """
    TERM = b"\r\n"
    AT = "AT"
    AUM = "AT+AUM"
    ADDR = "AT+ADDR"
    STAT = "AT+STAT"
    AAN = "AT+AAN"
    AAV = "AT+AAV"
    AAC = "AT+AAC"
    BAC = "AT+BAC"
    LDV = "AT+LDV"
    NAMES = (AT, AUM, ADDR, STAT, AAN, AAV, AAC, BAC, LDV)
    QUERYABLE = (ADDR, STAT, AAN, AAV, AAC, BAC, LDV)

    STAT_CONNECTED = 0x01
    STAT_DISCONNECT_PENDING = 0x02
    STAT_NOTIFY_ENABLED = 0x04

    @staticmethod
    def exec(name: str = "AT") -> bytes:
        return name.encode("ascii") + AT.TERM

    @staticmethod
    def query(name: str) -> bytes:
        return name.encode("ascii") + b"?" + AT.TERM

    @staticmethod
    def test(name: str) -> bytes:
        return name.encode("ascii") + b"=?" + AT.TERM

    @staticmethod
    def raw(line: str) -> bytes:
        return line.encode("ascii") + AT.TERM

    # convenience
    @staticmethod
    def ping() -> bytes:              return AT.exec(AT.AT)
    @staticmethod
    def enter_update_mode() -> bytes: return AT.exec(AT.AUM)
    @staticmethod
    def get_address() -> bytes:       return AT.query(AT.ADDR)
    @staticmethod
    def get_status() -> bytes:        return AT.query(AT.STAT)
    @staticmethod
    def get_bank() -> bytes:          return AT.query(AT.AAN)
    @staticmethod
    def get_app_version() -> bytes:   return AT.query(AT.AAV)
    @staticmethod
    def get_stack_version() -> bytes: return AT.query(AT.LDV)

    @staticmethod
    def parse_response(text: bytes):
        """Split a radio reply into (value, ok, events).
        value = text before the final OK/ERROR (or None), ok = True/False/None,
        events = list of 'connected'/'disconnected' tokens seen."""
        events, ok = [], None
        s = text.replace(b"\r", b"")
        for tok, ev in ((b"OK+CONN\n", "connected"), (b"OK+LOST\n", "disconnected")):
            while tok in s:
                events.append(ev); s = s.replace(tok, b"", 1)
        if s.endswith(b"ERROR\n"):
            ok, s = False, s[:-6]
        elif s.endswith(b"OK\n"):
            ok, s = True, s[:-3]
        s = s.strip(b"\n")
        return (s.decode("ascii", "replace") if s else None), ok, events

    @staticmethod
    def parse_version(text: bytes):
        v, _, _ = AT.parse_response(text)
        parts = (v or "").split(".")
        return tuple(int(p) for p in parts) if len(parts) == 3 and all(p.isdigit() for p in parts) else None

    @staticmethod
    def parse_address(text: bytes) -> Optional[bytes]:
        v, _, _ = AT.parse_response(text)
        h = (v or "").replace(":", "")
        return bytes.fromhex(h) if len(h) == 12 else None

    @staticmethod
    def parse_status(text: bytes) -> Optional[int]:
        v, _, _ = AT.parse_response(text)
        try:
            return int(v, 16)
        except (TypeError, ValueError):
            return None


# =============================================================================
# Radio control characteristic (service FFE3 / characteristic FFE4)
# Writes are 4 bytes = a 24-bit magic in bytes 1..3 (byte 0 ignored); the
# radio app (handler in bank A) compares (b1<<8 | b2<<16 | b3<<24) and
# answers with a notification on FFE4. Magics confirmed in BOTH the radio
# firmware and the Android app (app stores them as hex strings, reversed).
# =============================================================================
class RadioCtl(IntEnum):
    GET_BANK = 0xDD204900        # -> 01 <bank>          (1 = A @0x10064800, 2 = B @0x10072000)
    QUERY_BOOT_1 = 0x6E2C8A00    # -> 02 <value>         (bootloader-provided, = AT+AAC)
    QUERY_BOOT_2 = 0x32269C00    # -> 03 <value>         (bootloader-provided, = AT+BAC)
    APP_VERSION = 0xA565EF00     # -> 06 00 01 07        (radio app 0.1.7)
    STACK_VERSION = 0x184C2200   # -> 07 <maj> <min> <rev>
    REBOOT = 0x64E45E00          # system reset, no reply
    ENTER_OTA = 0xB1FCF200       # set update flag + reset into the radio bootloader

    @staticmethod
    def build(magic: int) -> bytes:
        return struct.pack("<I", magic & 0xFFFFFF00)

    @staticmethod
    def parse(reply: bytes) -> Optional[dict]:
        if not reply:
            return None
        t = reply[0]
        if t == 0x01 and len(reply) >= 2: return {"bank": reply[1]}
        if t == 0x02 and len(reply) >= 2: return {"boot_value_1": reply[1]}
        if t == 0x03 and len(reply) >= 2: return {"boot_value_2": reply[1]}
        if t == 0x06 and len(reply) >= 4: return {"app_version": tuple(reply[1:4])}
        if t == 0x07 and len(reply) >= 4: return {"stack_version": tuple(reply[1:4])}
        return {"raw": bytes(reply)}


# =============================================================================
# Radio firmware update (.bauc) — protocol of the radio *bootloader*.
# The bootloader is not in the supplied images, so this part is taken from
# the Android app's radio-update routine only; the packet
# format and magics below are what the app sends. Untested against hardware.
# =============================================================================
def crc16_arc(data: bytes, crc: int = 0) -> int:
    """CRC-16/ARC (reflected poly 0xA001, init 0) — OTA packet checksum."""
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


class Ota:
    """Builders for the radio-bootloader OTA exchange on FFE4 (bootloader mode
    exposes only service FFE3). Packet = len u16 LE (whole packet) |
    CRC-16/ARC u16 LE over [cmd..] | cmd | body."""
    UPDATE_MAGIC = 0x53BE6F00        # start; reply[5] = target slot (1/2)
    TARGET_1 = 0xDB53DE02            # select image for slot 1
    TARGET_2 = 0x212BAD02            # select image for slot 2
    CMD_INFO = 0x02
    CMD_DATA = 0x04
    CHUNK = 132                      # bytes of image per DATA packet
    NOTIFY_REQUEST = 0x04            # notification byte[4]: send chunk byte[5]
    NOTIFY_DONE = 0x05               # byte[4] == 5 and byte[5] == 0xFF: finished

    @staticmethod
    def magic(value: int) -> bytes:
        return struct.pack("<I", value)

    @staticmethod
    def packet(cmd_byte: int, body: bytes) -> bytes:
        inner = bytes([cmd_byte]) + body
        return struct.pack("<HH", len(inner) + 4, crc16_arc(inner)) + inner

    @staticmethod
    def split_bauc(blob: bytes) -> list:
        """A .bauc holds two images back to back; each image's u32 at +4 is its
        own total length. Returns [image1, image2]."""
        out, off = [], 0
        while off + 8 <= len(blob):
            n = struct.unpack_from("<I", blob, off + 4)[0]
            if n == 0 or off + n > len(blob):
                break
            out.append(blob[off:off + n])
            off += n
        return out

    @staticmethod
    def info_packet(image: bytes) -> bytes:
        """cmd 0x02: <image length u32> <image magic u32> (from the image header)."""
        return Ota.packet(Ota.CMD_INFO, image[4:8] + image[0:4])

    @staticmethod
    def data_packet(image: bytes, index: int) -> bytes:
        """cmd 0x04: <chunk index u16 LE> <up to 132 image bytes>."""
        chunk = image[index * Ota.CHUNK:(index + 1) * Ota.CHUNK]
        return Ota.packet(Ota.CMD_DATA, struct.pack("<H", index) + chunk)

    @staticmethod
    def chunk_count(image: bytes) -> int:
        return (len(image) + Ota.CHUNK - 1) // Ota.CHUNK


# =============================================================================
# PART 3 — Live BLE client (bleak)
# =============================================================================
class OBDElevenClient:
    def __init__(self, address: str, scramble: bool = True, response_timeout: float = 2.0,
                 transport_factory: Optional[Callable[[str], object]] = None):
        """`transport_factory(address)` must return a bleak.BleakClient-compatible
        object (connect / start_notify / stop_notify / write_gatt_char /
        disconnect / is_connected). Default: bleak.BleakClient. The emulator's
        virtual radio (emu/virtual_ble.py) plugs in here."""
        self.address = address
        self.scramble = scramble
        self.response_timeout = response_timeout
        self._factory = transport_factory
        self._client = None
        self._reasm = FrameReassembler()
        self._rx: "asyncio.Queue[DecodedFrame]" = asyncio.Queue()
        self._log: Callable[[str], None] = lambda s: None

    async def __aenter__(self):
        await self.connect(); return self

    async def __aexit__(self, *exc):
        await self.disconnect()

    async def connect(self):
        if self._factory is not None:
            self._client = self._factory(self.address)
        else:
            from bleak import BleakClient
            self._client = BleakClient(self.address)
        await self._client.connect()
        await self._client.start_notify(CHAR_DATA_UUID, self._on_notify)

    async def disconnect(self):
        if self._client and self._client.is_connected:
            try: await self._client.stop_notify(CHAR_DATA_UUID)
            except Exception: pass
            await self._client.disconnect()

    @staticmethod
    async def scan(timeout: float = 6.0):
        from bleak import BleakScanner
        out = []
        devs = await BleakScanner.discover(timeout=timeout, return_adv=True)
        for addr, (dev, adv) in devs.items():
            uuids = [u.lower() for u in (adv.service_uuids or [])]
            if SERVICE_UUID in uuids or (adv.local_name or "").upper().startswith("HM"):
                out.append((addr, adv.local_name or dev.name or "?"))
        return out

    def _on_notify(self, _c, data: bytearray):
        for f in self._reasm.feed(bytes(data)):
            self._log(f"<= {f.raw.hex()} op=0x{f.opcode:02x} crc_ok={f.crc_ok}")
            self._rx.put_nowait(f)

    async def _write(self, payload: bytes):
        frame = encode_frame(payload, scramble=self.scramble)
        self._log(f"=> {frame.hex()} (payload {payload.hex()})")
        for i in range(0, len(frame), 20):
            await self._client.write_gatt_char(CHAR_DATA_UUID, frame[i:i + 20], response=False)

    async def request(self, payload: bytes, expect_op: Optional[int] = None):
        while not self._rx.empty():
            self._rx.get_nowait()
        await self._write(payload)
        try:
            while True:
                f = await asyncio.wait_for(self._rx.get(), self.response_timeout)
                if expect_op is None or f.opcode in (expect_op, payload[0]):
                    return f
        except asyncio.TimeoutError:
            return None

    # typed commands
    async def ping(self):             return await self.request(build_ping())
    async def reset(self):            return await self.request(build_reset())
    async def get_status(self):
        f = await self.request(build_get_status()); return reply_data(f.payload) if f else None
    async def get_serial(self):
        f = await self.request(build_get_serial()); return reply_data(f.payload) if f else None
    async def get_chip_id(self):
        f = await self.request(build_get_chip_id()); return parse_chip_id(f.payload) if f else None
    async def get_battery_voltage(self):
        f = await self.request(build_get_battery_voltage()); return parse_battery_voltage(f.payload) if f else None
    async def get_cfg3(self):
        f = await self.request(build_get_cfg3()); return parse_cfg3(f.payload) if f else None
    async def get_cfg2(self):
        f = await self.request(build_get_cfg2()); return reply_data(f.payload) if f else None
    async def set_cfg3(self, v0, v1, v2):     return await self.request(build_set_cfg3(v0, v1, v2))
    async def set_cfg1(self, value):          return await self.request(build_set_cfg1(value))
    async def set_channel_cfg(self, kv8, kv10, p0, p1, p2):
        return await self.request(build_set_channel_cfg(kv8, kv10, p0, p1, p2))
    async def session_select(self, t):        return await self.request(build_session_select(t))
    async def session_open(self, arg=b""):    return await self.request(build_session_open(arg))
    async def session_request(self, arg=b""): return await self.request(build_session_request(arg))

    async def wait_frame(self, opcode: int, timeout: Optional[float] = None):
        """Wait for the next frame with `opcode` (async session data / CAN RX)."""
        loop = asyncio.get_running_loop()
        end = loop.time() + (timeout if timeout is not None else self.response_timeout)
        while True:
            left = end - loop.time()
            if left <= 0:
                return None
            try:
                f = await asyncio.wait_for(self._rx.get(), left)
            except asyncio.TimeoutError:
                return None
            if f.opcode == opcode:
                return f

    async def isotp_setup(self, tx_id: int = 0x7E0, rx_id: int = 0x7E8,
                          extended: bool = False, ext_address: Optional[int] = None,
                          alt_pins: bool = False) -> bool:
        """Select the ISO-TP session and program its CAN IDs. True if all OK."""
        steps = [build_session_select(Session.ISOTP_ALT if alt_pins else Session.ISOTP),
                 build_isotp_set_tx_id(tx_id, extended),
                 build_isotp_set_rx_id(rx_id, extended)]
        if ext_address is not None:
            steps.append(build_isotp_set_ext_address(ext_address))
        for s in steps:
            f = await self.request(s)
            if not f or reply_status(f.payload) != 0:
                return False
        return True

    async def isotp_send(self, pdu: bytes, timeout: float = 5.0) -> Optional[bytes]:
        """Send a PDU in the open ISO-TP session and return the ECU's response PDU.
        Raises IOError on a transport status != 0."""
        f = await self.request(build_isotp_send(pdu))
        if not f:
            return None
        if reply_status(f.payload) != 0:
            raise IOError(f"session status 0x{f.payload[1]:02X}")
        data = parse_session_data(f.payload)
        while not data:                           # TX ack, or an empty end marker
            f = await self.wait_frame(Op.SESSION_OPEN, timeout)
            if not f:
                return None
            if reply_status(f.payload) != 0:
                raise IOError(f"session status 0x{f.payload[1]:02X}")
            data = parse_session_data(f.payload)
        return data

    async def uds_request(self, pdu: bytes, timeout: float = 5.0) -> Optional[UDSResponse]:
        """Send a UDS PDU over the ISO-TP session (call isotp_setup() first) and
        parse the reply; keeps waiting through NRC 0x78 (response pending)."""
        data = await self.isotp_send(pdu, timeout)
        while data and len(data) >= 3 and data[0] == 0x7F and data[2] == 0x78:
            f = await self.wait_frame(Op.SESSION_OPEN, timeout)
            data = parse_session_data(f.payload) if f else None
        return parse_uds_response(data) if data else None

    async def can_open(self, bitrate: int = CanBitrate.K500) -> bool:
        """Select the raw-CAN session at `bitrate`."""
        for s in (build_session_select(Session.RAW_CAN), build_can_set_bitrate(bitrate)):
            f = await self.request(s)
            if not f or reply_status(f.payload) != 0:
                return False
        return True

    async def can_send(self, can_id: int, data: bytes, extended: bool = False) -> bool:
        f = await self.request(build_can_send(can_id, data, extended))
        return bool(f) and reply_status(f.payload) == 0

    async def can_recv(self, timeout: Optional[float] = None) -> Optional[CanFrame]:
        f = await self.wait_frame(Op.SESSION_OPEN, timeout)
        return parse_can_frame(f.payload) if f else None

    async def vw_connect(self, session: int, ecu_address: int) -> bool:
        """Session.VW_TP20 / VW_TP16: select and open a channel to `ecu_address`."""
        f = await self.request(build_session_select(session))
        if not f or reply_status(f.payload) != 0:
            return False
        f = await self.request(build_connect(ecu_address))
        return bool(f) and reply_status(f.payload) == 0

    async def kline_connect(self, ecu_address: int, timeout: float = 15.0) -> Optional[dict]:
        """Session.KLINE: 5-baud init; returns parse_kline_init()'s dict or None.
        The address alone takes 2 s at 5 baud, so this waits up to `timeout`."""
        await self.request(build_session_select(Session.KLINE))
        f = await self._request_slow(build_connect(ecu_address), timeout)
        return parse_kline_init(f.payload) if f else None

    async def _request_slow(self, payload: bytes, timeout: float):
        saved, self.response_timeout = self.response_timeout, max(timeout, self.response_timeout)
        try:
            return await self.request(payload)
        finally:
            self.response_timeout = saved

    async def session_send(self, data: bytes, timeout: float = 5.0) -> Optional[bytes]:
        """Send raw data on an open TP2.0/TP1.6/K-line channel and return the
        raw response (see build_session_send for the data format)."""
        return await self.isotp_send(data, timeout)

    async def vw_request(self, pdu: bytes, timeout: float = 5.0) -> Optional[bytes]:
        """KWP2000 request over an open TP2.0/TP1.6 channel (after vw_connect):
        adds/strips the 2-byte length header and returns the response PDU."""
        data = await self.session_send(vw_tp_message(pdu), timeout)
        return parse_vw_tp_message(data) if data else None

    async def kline_request(self, pdu: bytes, target: int = 0x01, source: int = 0xF1,
                            timeout: float = 5.0) -> Optional[bytes]:
        """KWP2000 request over an open K-line channel (after kline_connect):
        frames the PDU (kwp_frame) and returns the ECU's response PDU."""
        data = await self.session_send(kwp_frame(pdu, target, source), timeout)
        return parse_kwp_frame(data) if data else None

    async def can_detect_bitrate(self, timeout: float = 10.0) -> Optional[int]:
        """gen3 only (Session.CAN_AUTOBAUD): listen to the CAN bus and return the
        detected CanBitrate, or None (no traffic for ~5 s, or gen2)."""
        f = await self.request(build_session_select(Session.CAN_AUTOBAUD))
        if not f or reply_status(f.payload) != 0:
            return None
        f = await self._request_slow(build_connect(CanBitrate.M1), timeout)
        if not f or reply_status(f.payload) != 0 or len(f.payload) < 3:
            return None
        return f.payload[2]

    async def flash_write_region(self, base_addr: int, blocks: list[tuple[int, bytes]]):
        """DANGEROUS — CAN PERMANENTLY BRICK THE ADAPTER: program its flash.
        Never run this against real hardware unless you know exactly what you
        are writing; it has only been exercised in the emulator. `blocks` = [(addr, data), ...].

        Sends FLASH_BEGIN(len(blocks), base_addr), then a FLASH_WRITE per block,
        returns the final status frame. Only use with a correct, verified image —
        this can brick the device.
        """
        await self.request(build_flash_begin(len(blocks), base_addr))
        last = None
        for addr, data in blocks:
            last = await self.request(build_flash_write(addr, data), expect_op=Op.FLASH_WRITE)
        await self.request(build_flash_verify())
        return last

    # ---- radio control characteristic (FFE3/FFE4) ----------------------------
    async def ctrl_open(self):
        """Subscribe to FFE4 notifications (radio control / OTA replies)."""
        if not hasattr(self, "_ctrl_q"):
            self._ctrl_q: "asyncio.Queue[bytes]" = asyncio.Queue()
            await self._client.start_notify(CHAR_CTRL_UUID,
                                            lambda _c, d: self._ctrl_q.put_nowait(bytes(d)))

    async def ctrl_write(self, data: bytes, timeout: Optional[float] = None,
                         expect_reply: bool = True) -> Optional[bytes]:
        await self.ctrl_open()
        while not self._ctrl_q.empty():
            self._ctrl_q.get_nowait()
        await self._client.write_gatt_char(CHAR_CTRL_UUID, data, response=True)
        if not expect_reply:
            return None
        try:
            return await asyncio.wait_for(self._ctrl_q.get(), timeout or self.response_timeout)
        except asyncio.TimeoutError:
            return None

    async def radio_ctl(self, magic: int) -> Optional[dict]:
        """Send a RadioCtl magic; returns the parsed FFE4 reply (None for reset magics)."""
        no_reply = magic in (RadioCtl.REBOOT, RadioCtl.ENTER_OTA)
        r = await self.ctrl_write(RadioCtl.build(magic), expect_reply=not no_reply)
        return RadioCtl.parse(r) if r else None

    async def radio_info(self) -> dict:
        out = {}
        for m in (RadioCtl.GET_BANK, RadioCtl.APP_VERSION, RadioCtl.STACK_VERSION,
                  RadioCtl.QUERY_BOOT_1, RadioCtl.QUERY_BOOT_2):
            out.update(await self.radio_ctl(m) or {})
        return out

    async def radio_ota(self, bauc: bytes, progress: Optional[Callable[[int, int], None]] = None,
                        timeout: float = 10.0) -> bool:
        """DANGEROUS — CAN PERMANENTLY BRICK THE RADIO: flash a .bauc into it. Must be connected to the
        radio *bootloader* (send RadioCtl.ENTER_OTA, then reconnect; the
        bootloader exposes only service FFE3). Sequence as in the Android app;
        not tested against real hardware."""
        images = Ota.split_bauc(bauc)
        r = await self.ctrl_write(Ota.magic(Ota.UPDATE_MAGIC), timeout)
        if not r or len(r) < 6:
            return False
        target = r[5]
        if target not in (1, 2) or len(images) < target:
            return False
        image = images[target - 1]
        r = await self.ctrl_write(Ota.magic(Ota.TARGET_1 if target == 1 else Ota.TARGET_2), timeout)
        if not r or r[0] not in (4, 5):
            return False
        total = Ota.chunk_count(image)
        r = await self.ctrl_write(Ota.info_packet(image), timeout)
        while r and len(r) >= 6:
            if r[4] == Ota.NOTIFY_DONE and r[5] == 0xFF:
                return True
            if r[4] != Ota.NOTIFY_REQUEST:
                return False
            idx = r[5]                          # app reads one byte
            if progress:
                progress(idx, total)
            r = await self.ctrl_write(Ota.data_packet(image, idx), timeout)
        return False

    # ---- gen3-only commands (the gen2 methods above work on gen3 too) ------
    async def g3_get_versions(self) -> dict:
        """Application and bootloader version strings (gen3 0x1C / 0x1D)."""
        out = {}
        for key, b in (("application", g3_read_blob1c()), ("bootloader", g3_read_blob1d())):
            f = await self.request(b)
            out[key] = parse_g3_text(f.payload) if f else None
        return out
    async def g3_get_info08(self):
        f = await self.request(g3_get_info08()); return reply_data(f.payload) if f else None
    async def g3_get_voltage(self):
        f = await self.request(g3_get_voltage()); return parse_g3_voltage(f.payload) if f else None
    async def g3_raw(self, payload: bytes, expect_op=None):
        """Escape hatch: send any payload (opcode byte + args) and await a reply."""
        return await self.request(payload, expect_op=expect_op)

    def enable_logging(self, fn: Callable[[str], None] = print):
        self._log = fn


# =============================================================================
# Offline self-test + CLI
# =============================================================================
def _selftest() -> None:
    print("== CRC-16/XMODEM reference vector ==")
    v = crc16_xmodem(b"123456789")
    assert v == 0x31C3, f"got 0x{v:04X}"
    print(f"  crc16_xmodem('123456789') = 0x{v:04X}  OK")

    print("\n== frame round-trip (scrambled + plaintext), incl. stuffing ==")
    cases = [build_get_chip_id(), build_ping(),
             build_flash_write(0x08002000, bytes([0x22, 0xF1, 0x90])),
             bytes(range(0, 20))]
    for payload in cases:
        for scr, key in ((True, 0x5A), (False, None)):
            frame = encode_frame(payload, key=key, scramble=scr)
            dec = decode_frame(frame)
            assert dec.crc_ok and dec.payload == payload, f"round-trip fail {payload.hex()} scr={scr}"
            assert frame[0] == SOF and frame[-1] == EOF
        print(f"  payload {payload.hex():<44} OK (scrambled+plaintext)")

    print("\n== reassembly across tiny split notifications (+ boundary escape) ==")
    full = encode_frame(bytes([Op.FLASH_WRITE, 0x0F, 0x04, 0x05, 0x99]), key=0x80)
    r = FrameReassembler(); got = []
    for i in range(0, len(full), 3):
        got += r.feed(full[i:i + 3])
    assert len(got) == 1 and got[0].crc_ok
    print(f"  reassembled 1 frame from {(len(full)+2)//3} chunks, crc_ok=True  OK")

    print("\n== every STM32 opcode builds a valid frame ==")
    builders = [
        ("PING", build_ping()), ("RESET", build_reset()),
        ("GET_STATUS", build_get_status()), ("GET_SERIAL", build_get_serial()),
        ("GET_CHIP_ID", build_get_chip_id()), ("GET_CFG3", build_get_cfg3()),
        ("SET_CFG3", build_set_cfg3(1, 2, 3)), ("GET_BATTERY_VOLT", build_get_battery_voltage()),
        ("SET_CFG1", build_set_cfg1(0x1234)), ("GET_CFG2", build_get_cfg2()),
        ("SET_CHANNEL_CFG", build_set_channel_cfg(1, 2, 0, 1, 2)),
        ("FLASH_BEGIN", build_flash_begin(1, 0x08002000)),
        ("FLASH_WRITE", build_flash_write(0x08002000, b"\xde\xad")),
        ("FLASH_VERIFY", build_flash_verify()),
        ("SESSION_SELECT", build_session_select(1)),
        ("SESSION_OPEN", build_isotp_send(bytes([0x22, 0xF1, 0x90]))),
        ("SESSION_REQUEST", build_isotp_set_tx_id(0x7E0)),
    ]
    seen_ops = set()
    for name, payload in builders:
        f = encode_frame(payload, key=0xA5)
        assert decode_frame(f).payload == payload
        seen_ops.add(payload[0])
        print(f"  {name:<18} payload={payload.hex():<22} wire={f.hex()}")
    # confirm we cover every Op enum value
    missing = {o.name for o in Op} - {Op(o).name for o in seen_ops}
    assert not missing, f"opcodes not exercised: {missing}"
    print(f"  -> all {len(set(o.value for o in Op))} gen2 STM32 opcodes exercised")

    print("\n== every gen3 opcode builds a valid frame (shared codec) ==")
    g3_builders = [
        ("PING", g3_ping()), ("RESET", g3_reset()), ("GET_INFO_08", g3_get_info08()),
        ("GET_STATUS", g3_get_status()), ("GET_SERIAL", g3_get_serial()),
        ("GET_CHIP_ID", g3_get_chip_id()), ("GET_13", g3_get13()),
        ("ACTION_14", g3_action14()), ("GET_VOLTAGE", g3_get_voltage()),
        ("ACTION_16", g3_action16()), ("GET_17", g3_get17()), ("ACTION_18", g3_action18()),
        ("GET_1B", g3_get1b()), ("READ_BLOB_1C", g3_read_blob1c()), ("READ_BLOB_1D", g3_read_blob1d()),
        ("SESSION_SELECT", g3_session_select(1)), ("SESSION_OPEN", g3_session_open()),
        ("SESSION_REQUEST", g3_session_request(bytes([0x22, 0xF1, 0x90]))),
        ("SEGMENTED_XFER", g3_segmented(bytes([0x22, 0xF1, 0x90]))),
    ]
    g3_seen = set()
    for name, payload in g3_builders:
        f = encode_frame(payload, key=0xA5)
        assert decode_frame(f).payload == payload
        g3_seen.add(payload[0])
        print(f"  {name:<16} payload={payload.hex():<22} wire={f.hex()}")
    # every Gen3Op except the receive-only NEG_RESPONSE marker is exercised
    g3_missing = {o.name for o in Gen3Op if o != Gen3Op.NEG_RESPONSE} - {Gen3Op(o).name for o in g3_seen}
    assert not g3_missing, f"gen3 opcodes not exercised: {g3_missing}"
    assert parse_g3_voltage(bytes([Gen3Op.GET_VOLTAGE, 0, 12, 34])) == 12.34
    assert parse_g3_text(bytes.fromhex("1d00312e302e31")) == "1.0.1"
    print("== K-line / VW TP helpers ==")
    k = parse_kline_init(bytes.fromhex("22006000690f"))
    assert k == {"bit_time_us": 96, "baud": 10417, "kb1": 0x69, "kb2": 0x0F,
                 "protocol": "KWP2000"}, k
    assert parse_kline_init(bytes.fromhex("2209")) is None
    assert kline_protocol(0x01, 0x8A) == "KW1281" and kline_protocol(0x08, 0x08) == "ISO9141-2"
    assert kline_protocol(0x94, 0x94) == "KWP2000" and kline_protocol(0x00, 0x00) is None
    f = kwp_frame(b"\x1a\x9b")
    assert f == bytes.fromhex("8201f11a9b29") and parse_kwp_frame(f) == b"\x1a\x9b"
    assert parse_kwp_frame(f[:-1] + b"\x00") is None
    assert vw_tp_message(b"\x1a\x9b") == bytes.fromhex("00021a9b")
    assert parse_vw_tp_message(bytes.fromhex("00025a9b")) == b"\x5a\x9b"
    print("  -> K-line init report, KWP2000 frames, TP length header OK")
    print(f"  -> all {len(g3_seen)} sendable gen3 opcodes exercised (0x7F is rx-only)")

    print("\n== radio AT command set (grammar of FUN_10065082) ==")
    for name in AT.NAMES:
        print(f"  {name:<8} exec={AT.exec(name)!r:<16} query={AT.query(name)!r:<18} test={AT.test(name)!r}")
    assert AT.get_address() == b"AT+ADDR?\r\n" and AT.ping() == b"AT\r\n"
    assert AT.enter_update_mode() == b"AT+AUM\r\n"
    assert AT.parse_address(b"00:80:E1:AB:3C:21\nOK\n") == bytes.fromhex("0080E1AB3C21")
    assert AT.parse_status(b"05OK\n") == 5
    assert AT.parse_version(b"0.1.7\nOK\n") == (0, 1, 7)
    assert AT.parse_response(b"ERROR\n") == (None, False, [])
    assert AT.parse_response(b"OK+CONN\n") == (None, None, ["connected"])
    assert AT.parse_response(b"1\nOK\n") == ("1", True, [])
    print("  reply parsers OK (ADDR, STAT w/o newline, LDV, ERROR, OK+CONN events)")

    print("\n== gen2 reply decoding (values observed on the emulated firmware) ==")
    assert parse_battery_voltage(bytes.fromhex("15000c3c")) == 12.60
    assert parse_chip_id(bytes.fromhex("12003412dcfe78563412efcdab90")) == bytes.fromhex("3412dcfe78563412efcdab90")
    assert reply_status(bytes.fromhex("21fe")) == SessionStatus.NO_SESSION
    print("  battery 15 00 0c 3c -> 12.60 V, chip id, status byte  OK")

    print("\n== gen2 session layer builders ==")
    sess = [
        ("select ISOTP", build_session_select(Session.ISOTP), "2002"),
        ("isotp tx 7E0", build_isotp_set_tx_id(0x7E0), "2201e0070000"),
        ("isotp rx 7E8", build_isotp_set_rx_id(0x7E8), "2200e8070000"),
        ("isotp rx 29b", build_isotp_set_rx_id(0x18DAF110, True), "220010f1da98"),
        ("isotp no ext", build_isotp_set_ext_address(None), "2202ff"),
        ("isotp send", build_isotp_send(b"\x22\xf1\x90"), "21030022f190"),
        ("can bitrate", build_can_set_bitrate(CanBitrate.K500), "220003"),
        ("can send", build_can_send(0x7DF, b"\x02\x01\x00"), "210800df07000003020100"),
        ("tp2.0 connect", build_connect(0x01), "220001"),
    ]
    for name, got, exp in sess:
        assert got.hex() == exp, f"{name}: {got.hex()} != {exp}"
        print(f"  {name:<14} {got.hex()}")
    vin = parse_session_data(bytes.fromhex("2100140062f1905756575a5a5a314b5a4157313233343536"))
    assert vin == bytes.fromhex("62f190") + b"WVWZZZ1KZAW123456"
    assert parse_session_data(bytes.fromhex("2100")) is None            # TX ack
    cf = parse_can_frame(bytes.fromhex("21000b00e8070000030241") + b"\x00")
    assert cf and cf.can_id == 0x7E8 and cf.data == b"\x02\x41\x00"
    print("  ISO-TP response 21 00 <len> <PDU>, TX ack, raw-CAN RX frame parse OK")

    print("\n== radio control (FFE4) and OTA packets ==")
    assert RadioCtl.build(RadioCtl.GET_BANK) == bytes.fromhex("004920dd")
    assert RadioCtl.parse(bytes.fromhex("06000107")) == {"app_version": (0, 1, 7)}
    v = crc16_arc(b"123456789")
    assert v == 0xBB3D, f"crc16_arc 0x{v:04X}"
    print("  RadioCtl magic wire form, reply parse, CRC-16/ARC('123456789') = 0xBB3D  OK")
    img = struct.pack("<II", 0xCAFEF00D, 300) + bytes(range(256)) + bytes(36)
    other = struct.pack("<II", 0x12345678, 20) + bytes(12)
    assert Ota.split_bauc(img + other) == [img, other]
    info = Ota.info_packet(img)
    assert info[:2] == b"\x0d\x00" and info[4] == Ota.CMD_INFO and info[5:] == img[4:8] + img[0:4]
    assert struct.unpack_from("<H", info, 2)[0] == crc16_arc(info[4:])
    d = Ota.data_packet(img, 2)
    assert struct.unpack_from("<H", d, 0)[0] == len(img) - 264 + 7 and d[5:7] == b"\x02\x00"
    assert Ota.chunk_count(img) == 3
    print(f"  INFO {info.hex()}  DATA[2] len={len(d)}  .bauc split  OK")

    print("\n== UDS (ISO 14229) request builders ==")
    uds_vecs = [
        ("DiagnosticSessionControl", uds_session_control(0x03), b"\x10\x03"),
        ("ECUReset",                 uds_ecu_reset(0x01),       b"\x11\x01"),
        ("TesterPresent",            uds_tester_present(),      b"\x3e\x00"),
        ("ReadDataByIdentifier",     uds_read_data_by_id(0xF190), b"\x22\xf1\x90"),
        ("WriteDataByIdentifier",    uds_write_data_by_id(0xF190, b"\xAB\xCD"), b"\x2e\xf1\x90\xab\xcd"),
        ("SecurityAccess seed",      uds_security_request_seed(1), b"\x27\x01"),
        ("SecurityAccess key",       uds_security_send_key(1, b"\xDE\xAD\xBE\xEF"), b"\x27\x02\xde\xad\xbe\xef"),
        ("RoutineControl",           uds_routine_control(0x01, 0x0203, b"\x04"), b"\x31\x01\x02\x03\x04"),
        ("ReadDTCInformation",       uds_read_dtc(0x02, 0xFF),  b"\x19\x02\xff"),
        ("ClearDiagnosticInfo",      uds_clear_dtc(0xFFFFFF),   b"\x14\xff\xff\xff"),
        ("InputOutputControl",       uds_io_control(0x1234, 0x03, b"\x01"), b"\x2f\x12\x34\x03\x01"),
    ]
    for name, got, exp in uds_vecs:
        assert got == exp, f"{name}: {got.hex()} != {exp.hex()}"
        print(f"  {name:<26} {got.hex()}")
    # positive + negative (incl. response-pending) response parsing
    pos = parse_uds_response(bytes([0x62, 0xF1, 0x90, 0x41, 0x42]))
    assert pos.positive and pos.service == 0x22 and pos.data == b"\xf1\x90\x41\x42"
    neg = parse_uds_response(bytes([0x7F, 0x22, 0x31]))
    assert (not neg.positive) and neg.service == 0x22 and neg.nrc == 0x31
    assert neg.nrc_name == "requestOutOfRange"
    pend = parse_uds_response(bytes([0x7F, 0x22, 0x78]))
    assert pend.pending and pend.nrc_name.startswith("requestCorrectlyReceived")
    print("  response parser OK (positive, negative+NRC, response-pending)")

    print("\n== ISO-TP (ISO 15765-2) segmentation round-trip ==")
    for pdu in [b"\x3e\x00", bytes(range(7)), bytes(range(8)),
                bytes((i * 7 + 1) & 0xFF for i in range(40))]:
        frames = isotp_segment(pdu)
        r = IsoTpReassembler()
        out = None
        for fr in frames:
            out = r.feed(fr) or out
        assert out == pdu, f"len {len(pdu)}: {out} != {pdu}"
        kind = "SF" if len(frames) == 1 else f"FF+{len(frames)-1}CF"
        print(f"  len {len(pdu):>3}  {len(frames):>2} frame(s) [{kind:<7}] round-trip OK")

    print("\nAll self-tests passed.")


async def _live(args) -> None:
    if args.scan:
        print("Scanning for FFE0 / HM-* ...")
        for addr, name in await OBDElevenClient.scan(timeout=args.timeout):
            print(f"  {addr}  {name}")
        return
    if not args.address:
        raise SystemExit("give --address <MAC/UUID> (or --scan)")
    async with OBDElevenClient(args.address, scramble=not args.plaintext) as dev:
        dev.enable_logging()
        print("status      :", (await dev.get_status() or b"").hex())
        cid = await dev.get_chip_id()
        print("chip id     :", cid.hex() if cid else None)
        print("serial      :", (await dev.get_serial() or b"").hex())
        print("battery V   :", await dev.get_battery_voltage())
        print("cfg(0,2,4)  :", await dev.get_cfg3())
        print("cfg(8,10)   :", (await dev.get_cfg2() or b"").hex())
        print("radio       :", await dev.radio_info())


def main() -> None:
    ap = argparse.ArgumentParser(
        description="OBDeleven (gen2/gen3) BLE client: read-only device queries. "
                    "Use the OBDElevenClient class for vehicle sessions.")
    ap.add_argument("--selftest", action="store_true", help="run the offline self-test")
    ap.add_argument("--scan", action="store_true", help="list nearby adapters")
    ap.add_argument("--address", help="BLE address (or macOS UUID) of the adapter")
    ap.add_argument("--plaintext", action="store_true", help="send unscrambled frames")
    ap.add_argument("--timeout", type=float, default=6.0)
    args = ap.parse_args()
    if args.selftest or not (args.scan or args.address):
        _selftest()
        if not (args.scan or args.address):
            return
    asyncio.run(_live(args))


if __name__ == "__main__":
    main()
