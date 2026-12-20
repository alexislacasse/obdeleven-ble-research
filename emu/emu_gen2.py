#!/usr/bin/env python3
"""
emu_gen2.py — run the OBDeleven gen2 STM32F105/107 application image under
Unicorn (QEMU's CPU core) with just enough peripheral modelling to boot it
and talk to it over its BLE-module UART.

Model:
  * Cortex-M3 core (Unicorn, THUMB|MCLASS), flash @0x08000000, app @0x08002000,
    64 KiB SRAM @0x20000000.
  * Peripherals 0x40000000-0x4002FFFF and the system block 0xE0000000 are
    MMIO-mapped through Python callbacks backed by a register file, with
    behaviour added per register where the firmware needs it (RCC ready bits,
    USART status flags, DMA counters, ...).
  * Exceptions are delivered by hand: a standard 8-word frame is pushed, LR is
    set to EXC_RETURN 0xFFFFFFF9 and the vector is taken; the return address
    page is mapped and hooked so 'bx lr' pops the frame.
"""
from __future__ import annotations

import struct
import sys
from collections import defaultdict, deque  # noqa: F401

from cortexm import CortexM, SystemReset  # noqa: F401  (re-export)
from timers import DmaController, Timer

FLASH, FLASH_SZ = 0x08000000, 0x40000
APP_BASE = 0x08002000
SRAM, SRAM_SZ = 0x20000000, 0x10000
PERIPH, PERIPH_SZ = 0x40000000, 0x30000

PERIPH_NAMES = {
    0x40000000: "TIM2", 0x40000400: "TIM3", 0x40000800: "TIM4", 0x40000C00: "TIM5",
    0x40001000: "TIM6", 0x40001400: "TIM7", 0x40002800: "RTC", 0x40002C00: "WWDG",
    0x40003000: "IWDG", 0x40003800: "SPI2", 0x40003C00: "SPI3",
    0x40004400: "USART2", 0x40004800: "USART3", 0x40004C00: "UART4",
    0x40005000: "UART5", 0x40005400: "I2C1", 0x40005800: "I2C2",
    0x40006400: "CAN1", 0x40006800: "CAN2", 0x40006C00: "BKP", 0x40007000: "PWR",
    0x40007400: "DAC", 0x40010000: "AFIO", 0x40010400: "EXTI",
    0x40010800: "GPIOA", 0x40010C00: "GPIOB", 0x40011000: "GPIOC",
    0x40011400: "GPIOD", 0x40011800: "GPIOE", 0x40012400: "ADC1",
    0x40012800: "ADC2", 0x40012C00: "TIM1", 0x40013000: "SPI1",
    0x40013800: "USART1", 0x40020000: "DMA1", 0x40020400: "DMA2",
    0x40021000: "RCC", 0x40022000: "FLASH", 0x40023000: "CRC",
}
UARTS = {0x40013800: "USART1", 0x40004400: "USART2", 0x40004800: "USART3",
         0x40004C00: "UART4", 0x40005000: "UART5"}
# IRQ numbers (STM32F105/107 connectivity line)
GPIO_PORTS = (0x40010800, 0x40010C00, 0x40011000, 0x40011400, 0x40011800)
EXTI_IRQ = {0: 6, 1: 7, 2: 8, 3: 9, 4: 10, **{n: 23 for n in range(5, 10)},
            **{n: 40 for n in range(10, 16)}}
IRQ_OF_UART = {0x40013800: 37, 0x40004400: 38, 0x40004800: 39,
               0x40004C00: 52, 0x40005000: 53}


def pname(addr: int) -> str:
    base = addr & ~0x3FF
    return f"{PERIPH_NAMES.get(base, hex(base))}+0x{addr - base:03X}"


class Emu(CortexM):
    CPUID = 0x411FC231                         # Cortex-M3 r1p1

    def __init__(self, image: bytes, verbose: bool = False):
        super().__init__(verbose)
        uc = self.uc
        uc.mem_map(FLASH, FLASH_SZ)
        uc.mem_write(FLASH, b"\xff" * FLASH_SZ)
        uc.mem_write(APP_BASE, image)
        uc.mem_map(SRAM, SRAM_SZ)
        # system memory page: flash-size register + 96-bit unique ID (synthetic)
        uc.mem_map(0x1FFFF000, 0x1000)
        uc.mem_write(0x1FFFF7E0, struct.pack("<H", 256))
        uc.mem_write(0x1FFFF7E8, bytes.fromhex("3412DCFE" "78563412" "EFCDAB90"))
        self.map_periph(PERIPH, PERIPH_SZ)
        # Cortex-M3 bit-band aliases: one word per bit of SRAM / peripherals
        uc.mmio_map(0x42000000, PERIPH_SZ * 32, self._bb_read, PERIPH,
                    self._bb_write, PERIPH)
        uc.mmio_map(0x22000000, SRAM_SZ * 32, self._bb_read, SRAM,
                    self._bb_write, SRAM)
        self.boot(APP_BASE)
        self.uart_rx: dict[int, deque] = defaultdict(deque)
        self.uart_tx: dict[int, bytearray] = defaultdict(bytearray)
        self.dma_tx_log = []
        self.can_tx = []
        self.can_rx = {0x40006400: (deque(), deque()), 0x40006800: (deque(), deque())}
        self.on_can_tx = None
        dma_irq = lambda base, n: (11 + n - 1) if base == 0x40020000 else (56 + min(n, 4) - 1)
        self.dma1 = DmaController(self, 0x40020000, 7, dma_irq)
        self.dma2 = DmaController(self, 0x40020400, 5, dma_irq)
        dmas = (self.dma1, self.dma2)
        # STM32F105/107 timers: (base, update IRQ, CC IRQ); all clocked at 72 MHz
        self.timers = {b: Timer(self, b, 72_000_000, up, cc, dmas) for b, up, cc in (
            (0x40012C00, 25, 27), (0x40000000, 28, 28), (0x40000400, 29, 29),
            (0x40000800, 30, 30), (0x40000C00, 50, 50), (0x40001000, 54, 54),
            (0x40001400, 55, 55))}
        # K-line pins: output levels written by the firmware are reported to
        # on_pin(t_us, port, pin, level); input levels are scheduled with
        # drive_pin() and turned into EXTI interrupts (one per 1 ms slice, with
        # the exact edge time in event_time_us for the timer model).
        self.timers[0x40001000].event_timed = True   # TIM6 times the K-line sync byte
        self.on_pin = None
        self.pin_level: dict[tuple[int, int], int] = {}
        self.pin_events: list[tuple[float, int, int, int]] = []
        self.event_time_us = None
        self._reset_values()

    # ------------------------------------------------------------ GPIO/EXTI
    def _gpio_out(self, port, old, o, value):
        if o == 0x10:
            sets, clears = value & 0xFFFF, value >> 16
        elif o == 0x14:
            sets, clears = 0, value & 0xFFFF
        else:
            sets, clears = value & ~old & 0xFFFF, old & ~value & 0xFFFF
        t = self.ticks * 1000.0
        for pin in range(16):
            lv = 1 if sets >> pin & 1 else 0 if clears >> pin & 1 else None
            if lv is None:
                continue
            odr = self.regs[port + 0x0C]
            self.regs[port + 0x0C] = (odr | 1 << pin) if lv else (odr & ~(1 << pin))
            if self.on_pin:
                self.on_pin(t, port, pin, lv)

    def drive_pin(self, t_us: float, port: int, pin: int, level: int):
        """Schedule an input level change on a GPIO pin (seen in IDR and by EXTI)."""
        self.pin_events.append((t_us, port, pin, level))
        self.pin_events.sort()

    def _service_pins(self):
        now = self.ticks * 1000.0
        self.event_time_us = None
        r = self.regs
        while self.pin_events and self.pin_events[0][0] <= now:
            t, port, pin, lv = self.pin_events.pop(0)
            prev = self.pin_level.get((port, pin), 1)
            self.pin_level[(port, pin)] = lv
            idr = r[port + 0x08]
            r[port + 0x08] = (idr | 1 << pin) if lv else (idr & ~(1 << pin))
            if lv == prev:
                continue
            # AFIO_EXTICRx selects the port of EXTI line `pin`
            sel = r[0x40010008 + 4 * (pin // 4)] >> (4 * (pin % 4)) & 0xF
            if sel != (port - 0x40010800) // 0x400 or not r[0x40010400] >> pin & 1:
                continue
            edge_reg = 0x40010408 if lv else 0x4001040C       # RTSR / FTSR
            if not r[edge_reg] >> pin & 1:
                continue
            r[0x40010414] |= 1 << pin
            self.raise_irq(EXTI_IRQ[pin])
            self.event_time_us = t
            break                                   # one timed edge per slice

    # ------------------------------------------------------------------ regs
    def _reset_values(self):
        r = self.regs
        for base in UARTS:
            r[base + 0x00] = 0x00C0               # SR: TXE | TC
        r[0x40022000] = 0x30                       # FLASH_ACR

    def periph_read(self, addr, size=4):
        return self._periph_read(addr)

    def periph_write(self, addr, value, size=4):
        self._periph_write(addr, value, size)

    def _periph_read(self, addr):
        r = self.regs
        base = addr & ~0x3FF
        o = addr - base
        if base == 0x40021000:                     # RCC
            if o == 0x00:                          # CR: echo ON bits as RDY
                cr = r[addr]
                rdy = 0
                if cr & (1 << 0): rdy |= 1 << 1    # HSIRDY
                if cr & (1 << 16): rdy |= 1 << 17  # HSERDY
                if cr & (1 << 24): rdy |= 1 << 25  # PLLRDY
                if cr & (1 << 26): rdy |= 1 << 27  # PLL2RDY
                if cr & (1 << 28): rdy |= 1 << 29  # PLL3RDY
                return cr | rdy | 0x3
            if o == 0x04:                          # CFGR: SWS mirrors SW
                c = r[addr]
                return (c & ~0xC) | ((c & 3) << 2)
            if o == 0x24:                          # CSR: LSIRDY
                return r[addr] | (2 if r[addr] & 1 else 0)
            if o == 0x20:                          # BDCR: LSERDY
                return r[addr] | (2 if r[addr] & 1 else 0)
        if base in UARTS:
            if o == 0x00:                          # SR
                sr = 0xC0
                if self.uart_rx[base]: sr |= 0x20  # RXNE
                return sr
            if o == 0x04:                          # DR
                q = self.uart_rx[base]
                return q.popleft() if q else 0
        if base == 0x40022000 and o == 0x0C:       # FLASH_SR: not busy, EOP
            return 0x20
        if base == 0x40012400 or base == 0x40012800:   # ADC
            if o == 0x00:                          # SR: EOC
                return 0x02 | 0x10
            if o == 0x08:                          # CR2: clear CAL/RSTCAL
                return r[addr] & ~0xC
            if o == 0x4C:                          # DR: ~12.6 V on the divider
                return 0x0A00
        if base == 0x40006400 or base == 0x40006800:   # bxCAN
            if o == 0x04:                          # MSR: track INRQ/SLEEP
                mcr = r[base]
                return (mcr & 1) | ((mcr >> 1) & 1) << 1
            if o == 0x08:                          # TSR: mailboxes empty + done flags
                return 0x1C000000 | (r[addr] & 0x00030303)
            if o in (0x0C, 0x10):                  # RFxR: FMP = queued frames
                q = self.can_rx[base][(o - 0x0C) // 4]
                return min(len(q), 3)
            if 0x1B0 <= o < 0x1D0:                 # FIFOx mailbox
                fifo = (o - 0x1B0) // 0x10
                q = self.can_rx[base][fifo]
                if not q:
                    return 0
                cid, ext, data = q[0]
                k = (o - 0x1B0) % 0x10
                if k == 0:
                    return (cid << 3 | 4) if ext else (cid << 21)
                if k == 4:
                    return len(data)
                d = (data + bytes(8))[:8]
                return struct.unpack_from("<I", d, 0 if k == 8 else 4)[0]
        if base == 0x40003000:                     # IWDG
            return 0
        return r[addr]

    def _periph_write(self, addr, value, size):
        base = addr & ~0x3FF
        o = addr - base
        if base in UARTS and o == 0x04:            # DR write = TX byte
            self.uart_tx[base].append(value & 0xFF)
            return
        if base in UARTS and o == 0x00:            # SR write clears flags
            return
        if base in (0x40006400, 0x40006800):
            if o == 0x08:                          # TSR: write-1-to-clear
                self.regs[addr] &= ~value
                return
            if o in (0x0C, 0x10) and value & 0x20:   # RFOMx: release mailbox
                q = self.can_rx[base][(o - 0x0C) // 4]
                if q:
                    q.popleft()
                return
            if o in (0x180, 0x190, 0x1A0) and value & 1:  # TIxR.TXRQ
                mb = (o - 0x180) // 0x10
                tdtr = self.regs[base + o + 4]
                lo, hi = self.regs[base + o + 8], self.regs[base + o + 12]
                ext = bool(value & 4)
                cid = (value >> 3) if ext else (value >> 21)
                data = struct.pack("<II", lo, hi)[:tdtr & 0xF]
                self.can_tx.append((base, cid, ext, data))
                self.regs[base + 0x08] |= 0x3 << (8 * mb)    # RQCP|TXOK
                if self.on_can_tx:
                    self.on_can_tx(base, cid, ext, data)
                self.regs[addr] = value & ~1
                return
        if base == 0x40010400 and o == 0x14:       # EXTI_PR: write-1-to-clear
            self.regs[addr] &= ~value
            return
        old = self.regs[addr]
        self.regs[addr] = value
        if base in GPIO_PORTS and o in (0x0C, 0x10, 0x14):
            self._gpio_out(base, old if o == 0x0C else None, o, value)
        if base in self.timers:
            self.timers[base].on_write(o, value, old)
        if base == 0x40020000:
            self.dma1.on_write(o)
        elif base == 0x40020400:
            self.dma2.on_write(o)
        if base in (0x40020000, 0x40020400) and o >= 0x08:
            self._dma_write(base, o)

    # --- bit-band ---------------------------------------------------------
    def _bb_target(self, region, off):
        byte = region + off // 32
        bit = (off % 32) // 4
        word = byte & ~3
        return word, bit + 8 * (byte - word)

    def _bb_read(self, uc, off, size, region):
        word, bit = self._bb_target(region, off)
        if region == PERIPH:
            v = self._periph_read(word)
        else:
            v = struct.unpack("<I", uc.mem_read(word, 4))[0]
        return (v >> bit) & 1

    def _bb_write(self, uc, off, size, value, region):
        word, bit = self._bb_target(region, off)
        if region == PERIPH:
            cur = self.regs[word]
            new = (cur | (1 << bit)) if value & 1 else (cur & ~(1 << bit))
            self._note("W", word, new)
            self._periph_write(word, new, 4)
        else:
            cur = struct.unpack("<I", uc.mem_read(word, 4))[0]
            new = (cur | (1 << bit)) if value & 1 else (cur & ~(1 << bit))
            uc.mem_write(word, struct.pack("<I", new))

    # --- DMA ------------------------------------------------------------
    def _dma_write(self, base, o):
        ch = (o - 0x08) // 0x14 + 1
        reg = (o - 0x08) % 0x14
        if reg != 0x00:
            return
        ccr = self.regs[base + o]
        if not (ccr & 1):
            return
        cpar = self.regs[base + o + 0x08]
        cmar = self.regs[base + o + 0x0C]
        n = self.regs[base + o + 0x04]
        if ccr & 0x10 and (cpar & ~0x3FF) in UARTS and cpar & 0x3FF == 4:
            # memory -> UART DR: perform the transfer immediately
            data = self.uc.mem_read(cmar, n)
            self.uart_tx[cpar & ~0x3FF] += data
            self.dma_tx_log.append((ch, bytes(data)))
            self.regs[base + o + 0x04] = 0
            isr = self.regs[base + 0x00]
            self.regs[base + 0x00] = isr | (0x2 << ((ch - 1) * 4)) | (1 << ((ch - 1) * 4))
            if ccr & 0x2 and base == 0x40020000:      # TCIE -> DMA1_Chx IRQ
                self.raise_irq(11 + ch - 1)

    # ----------------------------------------------------------- devices
    battery_volts = 12.6                     # read by the firmware at 0.014036 V per ADC count

    @property
    def adc_counts(self):
        return (round(self.battery_volts / 0.014036),) * 5

    def feed_uart(self, base: int, data: bytes):
        """Bytes arriving on a UART's RX pin (from the BLE radio)."""
        self.uart_rx[base].extend(data)

    def feed_can(self, base: int, cid: int, data: bytes, ext: bool = False, fifo: int = 0):
        self.can_rx[base][fifo].append((cid, ext, bytes(data)))

    def take_uart_tx(self, base: int) -> bytes:
        out = bytes(self.uart_tx[base])
        self.uart_tx[base].clear()
        return out

    def service(self):
        r = self.regs
        self._service_pins()
        for t in self.timers.values():
            t.advance(1000.0)
        for base, irq in IRQ_OF_UART.items():
            cr1 = r[base + 0x0C]
            if not cr1 & 0x2000:
                continue
            if (cr1 & 0x20 and self.uart_rx[base]) or cr1 & 0x80 or cr1 & 0x40:
                self.raise_irq(irq)
        for base, irqs in ((0x40006400, (20, 21)), (0x40006800, (64, 65))):
            ier = r[base + 0x14]
            if self.can_rx[base][0] and ier & 0x2:
                self.raise_irq(irqs[0])
            if self.can_rx[base][1] and ier & 0x10:
                self.raise_irq(irqs[1])
        # ADC1 -> DMA1 channel 1 circular buffer
        ccr = r[0x40020008]
        if ccr & 1:
            cmar, n = r[0x40020014], r[0x4002000C] or 5
            for i in range(min(n, len(self.adc_counts))):
                self.uc.mem_write(cmar + 2 * i, struct.pack("<H", self.adc_counts[i]))
            if ccr & 0x2 and self.ticks % 4 == 0:
                r[0x40020000] |= 0x3                 # GIF1 | TCIF1
                self.raise_irq(11)


if __name__ == "__main__":
    img = open(sys.argv[1], "rb").read()
    e = Emu(img, verbose=True)
    seen = deque(maxlen=8)
    for i in range(int(sys.argv[2]) if len(sys.argv) > 2 else 200):
        e.step()
        seen.append(e.pc())
    print("pc trail:", [hex(x) for x in seen])
    for base, buf in e.uart_tx.items():
        print(f"{UARTS[base]} TX:", bytes(buf))
