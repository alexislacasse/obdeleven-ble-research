#!/usr/bin/env python3
"""
emu_gen3.py — run the OBDeleven 3rd-gen application image (STM32G0B1-class,
Cortex-M0+, 144 KiB SRAM, 2x FDCAN) under Unicorn.

The gen3 application starts at 0x08011000 (a bootloader, not supplied, sits
below it). Peripheral models follow the STM32G0 reference manual (RM0444):
  RCC 0x40021000, FLASH 0x40022000, USARTx (ISR/RDR/TDR layout), DMA1/2 +
  DMAMUX, FDCAN1/2 at 0x40006400/0x40006800 with message RAM at 0x4000B400
  (Rx FIFOs, Tx buffers, Tx event FIFO), ADC with DMA and VREFINT calibration
  (battery on ADC_IN7), TIM1 (K-line 5-baud output and sync capture), TIM4
  capture for CAN bit-rate detection, I2C3 + 24C02 EEPROM, RTC, IWDG, GPIO
  ports at 0x50000000 (PB5 = BLE link input), unique ID at 0x1FFF7590.
"""
from __future__ import annotations

import struct
import sys
from collections import defaultdict, deque

from cortexm import CortexM, SystemReset  # noqa: F401  (re-export)
from timers import DmaController, Timer

FLASH, FLASH_SZ = 0x08000000, 0x80000
APP_BASE = 0x08011000
SRAM, SRAM_SZ = 0x20000000, 0x24000
SYSMEM = 0x1FFF0000
GPIOB = 0x50000400
VREFINT_CAL = 1655            # factory VREFINT reading at VDDA = 3.0 V (typical G0 value)
VDDA_MV = 3300
BATTERY_CH = 7                # ADC_IN7 = battery sense (found by sweeping the inputs)
BATTERY_DIVIDER = 22.94
BATTERY_OFFSET_V = 0.41
PERIPH, PERIPH_SZ = 0x40000000, 0x30000
IOPORT, IOPORT_SZ = 0x50000000, 0x2000

RCC, FLASHIF, EXTI, DMA1, DMA2, DMAMUX = (0x40021000, 0x40022000, 0x40021800, 0x40020000,
                                         0x40020400, 0x40020800)
FDCAN1, FDCAN2, SRAMCAN = 0x40006400, 0x40006800, 0x4000B400
CAN_RAM = {FDCAN1: SRAMCAN, FDCAN2: SRAMCAN + 0x350}

# USART instances and their NVIC lines (RM0444 table 54)
UARTS = {0x40013800: 27, 0x40004400: 28, 0x40004800: 29, 0x40004C00: 29,
         0x40005000: 29, 0x40013C00: 29, 0x40008000: 29, 0x40008400: 28}
UART_NAMES = {0x40013800: "USART1", 0x40004400: "USART2", 0x40004800: "USART3",
              0x40004C00: "USART4", 0x40005000: "USART5", 0x40013C00: "USART6",
              0x40008000: "LPUART1", 0x40008400: "LPUART2"}
FDCAN_IRQ = (21, 22)            # FDCAN_IT0 / FDCAN_IT1 (shared with TIM16/TIM17)
I2CS = (0x40005400, 0x40005800, 0x40008800)


class I2cEeprom:
    """24C02-style EEPROM (8-bit word address, 256 B) on the I2C bus; logs traffic."""

    def __init__(self, size=0x100, addr_bytes=1):
        self.mem = bytearray(b"\xff" * size)
        self.addr_bytes, self.ptr, self.wbuf = addr_bytes, 0, []
        self.log = []

    def start(self, dev, read, nbytes):
        self.log.append(("R" if read else "W", hex(dev), nbytes))
        if not read:
            self.wbuf = []

    def write(self, b):
        self.wbuf.append(b)
        if len(self.wbuf) == self.addr_bytes:
            self.ptr = int.from_bytes(bytes(self.wbuf), "big") % len(self.mem)
        elif len(self.wbuf) > self.addr_bytes:
            self.mem[self.ptr] = b
            self.ptr = (self.ptr + 1) % len(self.mem)

    def read(self):
        v = self.mem[self.ptr]
        self.ptr = (self.ptr + 1) % len(self.mem)
        return v


UID = bytes.fromhex("3412DCFE" "78563412" "EFCDAB90")


class Gen3Emu(CortexM):
    CPUID = 0x410CC601            # Cortex-M0+

    def __init__(self, image: bytes, verbose: bool = False):
        super().__init__(verbose)
        uc = self.uc
        uc.mem_map(FLASH, FLASH_SZ)
        uc.mem_write(FLASH, b"\xff" * FLASH_SZ)
        uc.mem_write(APP_BASE, image)
        uc.mem_map(0, 0x8000)                         # boot alias of flash (readable)
        uc.mem_write(0, b"\xff" * 0x8000)
        uc.mem_map(SRAM, SRAM_SZ)
        uc.mem_map(SYSMEM, 0x8000)
        uc.mem_write(0x1FFF7590, UID)
        uc.mem_write(0x1FFF75E0, struct.pack("<H", 512))
        uc.mem_write(0x1FFF75AA, struct.pack("<H", VREFINT_CAL))   # VREFINT @ 3.0 V
        self.map_periph(PERIPH, PERIPH_SZ)
        self.map_periph(IOPORT, IOPORT_SZ)
        self.uart_rx: dict[int, deque] = defaultdict(deque)
        self.uart_tx: dict[int, bytearray] = defaultdict(bytearray)
        self.can_tx: list = []
        self.can_rx = {FDCAN1: (deque(), deque()), FDCAN2: (deque(), deque())}
        self.tx_events = {FDCAN1: deque(), FDCAN2: deque()}    # Tx event FIFO slots in use
        self.tef_get = {FDCAN1: 0, FDCAN2: 0}
        self.on_can_tx = None
        self.gpio_in: dict[int, int] = defaultdict(int)     # port base -> IDR
        # ADC input voltages in mV per channel (VREFINT is channel 13)
        self.adc_mv: dict[int, float] = {}
        self.battery_volts = 12.6
        self._adc_pos = 0
        self.canram = bytearray(0x6A0)
        # Bitrate (bit/s) of traffic on the CAN RX line, seen by timer input capture
        # (session type 7 = automatic bitrate detection). None = idle bus.
        self.can_line_bitrate = None
        self._edge_rng = 12345
        irq = lambda base, n: 9 if (base == DMA1 and n == 1) else 10 if (base == DMA1 and n <= 3) else 11
        self.dma1 = DmaController(self, DMA1, 7, irq)
        self.dma2 = DmaController(self, DMA2, 5, irq)
        self.timers = {0x40012C00: Timer(self, 0x40012C00, 64_000_000, 13, 14, (self.dma1, self.dma2))}
        self.i2c_dev = I2cEeprom()
        self.boot(APP_BASE)

    # ---------------------------------------------------------------- reads
    def periph_read(self, addr: int, size: int) -> int:
        r = self.regs
        if SRAMCAN <= addr < SRAMCAN + 0x6A0:          # message RAM: byte-addressable
            return int.from_bytes(self.canram[addr - SRAMCAN:addr - SRAMCAN + size], "little")
        base, o = addr & ~0x3FF, addr & 0x3FF
        if base == RCC:
            if o == 0x00:                              # CR: ON bits -> RDY bits
                cr = r[addr]
                rdy = (cr & (1 << 8)) << 2 | (cr & (1 << 16)) << 1 | (cr & (1 << 24)) << 1
                return cr | rdy | (1 << 10)
            if o == 0x08:                              # CFGR: SWS mirrors SW
                c = r[addr]
                return (c & ~0x38) | ((c & 7) << 3)
            if o in (0x5C, 0x60):                      # BDCR / CSR: LSE/LSI ready
                return r[addr] | (2 if r[addr] & 1 else 0)
        if base == FLASHIF and o == 0x10:              # SR: never busy
            return r[addr] & ~(1 << 16)
        if base == 0x40007000 and o == 0x14:           # PWR_SR2: VOSF clear
            return 0
        if base in UARTS:
            if o == 0x1C:                              # ISR
                isr = 0xC0 | (1 << 21) | (1 << 22)     # TXE TC TEACK REACK
                if self.uart_rx[base]:
                    isr |= 0x20                        # RXNE
                return isr
            if o == 0x24:                              # RDR
                q = self.uart_rx[base]
                return q.popleft() if q else 0
        if base in (FDCAN1, FDCAN2):
            return self._fdcan_read(base, o)
        if base == 0x40012400:                         # ADC
            if o == 0x00:                              # ISR: ADRDY EOC EOS EOCAL
                return 0x80F
            if o == 0x08:                              # CR: ADCAL self-clears,
                v = r[addr] & ~(1 << 31)               # ADDIS clears ADEN and itself
                if v & 2:
                    v &= ~3
                    r[addr] = v
                return v
            if o == 0x40:                              # DR: next channel of the sequence
                return self._adc_next()
        if base == 0x40002800 and o == 0x0C:           # RTC_ICSR: INITF follows INIT
            v = r[addr]
            return v | 0x34 | (0x40 if v & 0x80 else 0)   # RSF INITS WUTWF
        if base in I2CS:
            if o == 0x18:                              # ISR: ready for anything
                return 0xE7                            # TXE TXIS RXNE STOPF TC TCR
            if o == 0x24:                              # RXDR
                return self.i2c_dev.read()
        if base == 0x40003000:                         # IWDG SR
            return 0
        if IOPORT <= addr < IOPORT + IOPORT_SZ and o == 0x10:   # GPIOx_IDR
            return self.gpio_in[base] | (r[base + 0x14] & 0xFFFF)
        return r[addr]

    # --------------------------------------------------------------- writes
    def periph_write(self, addr: int, value: int, size: int):
        if SRAMCAN <= addr < SRAMCAN + 0x6A0:
            self.canram[addr - SRAMCAN:addr - SRAMCAN + size] = value.to_bytes(size, "little")
            return
        base, o = addr & ~0x3FF, addr & 0x3FF
        if base in UARTS:
            if o == 0x28:                              # TDR
                self.uart_tx[base].append(value & 0xFF)
                return
            if o in (0x20, 0x18):                      # ICR / RQR
                return
        if base in I2CS:
            if o == 0x04 and value & (1 << 13):        # CR2.START
                self.i2c_dev.start((value >> 1) & 0x7F, bool(value & (1 << 10)),
                                   (value >> 16) & 0xFF)
            elif o == 0x28:                            # TXDR
                self.i2c_dev.write(value & 0xFF)
            elif o == 0x1C:                            # ICR
                return
        if base in (FDCAN1, FDCAN2) and self._fdcan_write(base, o, value):
            return
        if IOPORT <= addr < IOPORT + IOPORT_SZ and o == 0x18:   # BSRR
            odr = self.regs[base + 0x14]
            odr = (odr | (value & 0xFFFF)) & ~(value >> 16)
            self.regs[base + 0x14] = odr
            return
        if IOPORT <= addr < IOPORT + IOPORT_SZ and o == 0x28:   # BRR
            self.regs[base + 0x14] &= ~value
            return
        self.regs[addr] = value
        if base in self.timers:
            self.timers[base].on_write(o, value)
        if base == DMA2:
            self.dma2.on_write(o)
        if base == DMA1:
            self.dma1.on_write(o)
            if o >= 0x08:
                self._dma_write(o)

    # ------------------------------------------------------------------ DMA
    def _dma_write(self, o):
        ch, reg = (o - 0x08) // 0x14 + 1, (o - 0x08) % 0x14
        if reg != 0:
            return
        r = self.regs
        ccr = r[DMA1 + o]
        if not ccr & 1:
            return
        cpar, cmar, n = r[DMA1 + o + 8], r[DMA1 + o + 12], r[DMA1 + o + 4]
        ubase = cpar & ~0x3FF
        if ccr & 0x10 and ubase in UARTS and cpar & 0x3FF == 0x28:   # mem -> TDR
            data = self.uc.mem_read(cmar, n)
            self.uart_tx[ubase] += data
            r[DMA1 + o + 4] = 0
            r[DMA1] |= 0x3 << ((ch - 1) * 4)
            if ccr & 0x2:
                self.raise_irq(9 if ch == 1 else 10 if ch <= 3 else 11)

    # ---------------------------------------------------------------- FDCAN
    # Message RAM (RM0444 §35.3.x): per instance 0x350 bytes
    #   0x000 28 std filters, 0x070 8 ext filters, 0x0B0 Rx FIFO0 (3 x 72 B),
    #   0x188 Rx FIFO1 (3 x 72 B), 0x260 Tx event FIFO, 0x278 Tx buffers (3 x 72 B)
    def _fdcan_read(self, base, o):
        r = self.regs
        if o == 0x18:                                  # CCCR
            return r[base + o]
        if o in (0x90, 0x98):                          # RXF0S / RXF1S
            q = self.can_rx[base][(o - 0x90) // 8]
            n = min(len(q), 3)
            if n:
                self._fdcan_stage(base, (o - 0x90) // 8)
            return n                                   # get index stays 0
        if o == 0xC4:                                  # TXFQS: 3 free, put idx 0
            return 3
        if o == 0xC8:                                  # TXBRP: nothing pending
            return 0
        if o == 0xE4:                                  # TXEFS: fill level, get/put index
            n = len(self.tx_events[base])
            return n | (self.tef_get[base] << 8) | (((self.tef_get[base] + n) % 3) << 16)
        return r[base + o]

    def _fdcan_stage(self, base, fifo):
        cid, ext, data = self.can_rx[base][fifo][0]
        el = CAN_RAM[base] + (0x0B0 if fifo == 0 else 0x188)
        w0 = (1 << 30 | cid) if ext else (cid << 18)
        w1 = len(data) << 16
        d = (bytes(data) + bytes(8))[:8]
        o = el - SRAMCAN
        self.canram[o:o + 16] = struct.pack("<II", w0, w1) + d

    def _fdcan_write(self, base, o, value) -> bool:
        r = self.regs
        if o == 0x50:                                  # IR: write 1 to clear
            r[base + o] &= ~value
            return True
        if o in (0x94, 0x9C):                          # RXF0A / RXF1A
            q = self.can_rx[base][(o - 0x94) // 8]
            if q:
                q.popleft()
            return True
        if o == 0xE8:                                  # TXEFA: release events up to index
            while self.tx_events[base]:
                slot = self.tx_events[base].popleft()
                self.tef_get[base] = (slot + 1) % 3
                if slot == value & 3:
                    break
            return True
        if o == 0xCC:                                  # TXBAR
            for idx in range(3):
                if value >> idx & 1:
                    el = CAN_RAM[base] + 0x278 + 72 * idx - SRAMCAN
                    w0, w1, d0, d1 = struct.unpack_from("<4I", self.canram, el)
                    ext = bool(w0 & (1 << 30))
                    cid = w0 & 0x1FFFFFFF if ext else (w0 >> 18) & 0x7FF
                    dlc = (w1 >> 16) & 0xF
                    data = struct.pack("<II", d0, d1)[:min(dlc, 8)]
                    self.can_tx.append((base, cid, ext, data))
                    r[base + 0xD4] |= 1 << idx         # TXBTO
                    r[base + 0x50] |= (1 << 7) | (1 << 9)   # IR.TC, IR.TFE
                    if w1 & (1 << 23) and len(self.tx_events[base]) < 3:   # EFC: log event
                        slot = (self.tef_get[base] + len(self.tx_events[base])) % 3
                        ev = CAN_RAM[base] + 0x260 + 8 * slot - SRAMCAN
                        mm = w1 & 0xFF000000                # message marker
                        self.canram[ev:ev + 8] = struct.pack(
                            "<II", w0 & 0x7FFFFFFF, (w1 & 0x000F0000) | (1 << 22) | mm)
                        self.tx_events[base].append(slot)
                        r[base + 0x50] |= 1 << 10       # IR.TEFN
                    if self.on_can_tx:
                        self.on_can_tx(base, cid, ext, data)
            return True
        return False

    # -------------------------------------------------------------- devices
    def set_ble_link(self, up: bool):
        """PB5 is an input the firmware polls (FUN_0801c5c4) to choose between
        its active state and a low-power path that shuts the CAN controller
        down. It behaves like the radio's "central connected" output, so the
        virtual radio drives it high while a phone is connected. (Inferred
        from the firmware's behaviour; the board wiring is not known.)"""
        if up:
            self.gpio_in[GPIOB] |= 1 << 5
        else:
            self.gpio_in[GPIOB] &= ~(1 << 5)

    def feed_uart(self, base: int, data: bytes):
        self.uart_rx[base].extend(data)

    def take_uart_tx(self, base: int) -> bytes:
        out = bytes(self.uart_tx[base])
        self.uart_tx[base].clear()
        return out

    def feed_can(self, base: int, cid: int, data: bytes, ext: bool = False, fifo: int = 0):
        self.can_rx[base][fifo].append((cid, ext, bytes(data)))

    def _timer_clock(self, tim):
        return 64_000_000 // (self.regs[tim + 0x28] + 1)

    def _capture_edges(self):
        """Timer input capture via DMA: write CAN edge timestamps into memory."""
        r = self.regs
        for ch in range(1, 8):
            o = DMA1 + 0x08 + 0x14 * (ch - 1)
            ccr, n, cpar, cmar = r[o], r[o + 4], r[o + 8], r[o + 12]
            tim = cpar & ~0x3FF
            if not (ccr & 1 and n and not ccr & 0x10 and 0x34 <= cpar & 0x3FF <= 0x40
                    and tim in (0x40000000, 0x40000400, 0x40000800, 0x40012C00, 0x40014000)):
                continue
            bit = self._timer_clock(tim) / self.can_line_bitrate
            t, words = 0, []
            for _ in range(n):
                self._edge_rng = (self._edge_rng * 1103515245 + 12345) & 0x7FFFFFFF
                t += bit * (1 + (self._edge_rng >> 16) % 5)     # 1..5 bit runs
                words.append(int(t) & 0xFFFF)
            width = 2 if (ccr >> 10) & 3 == 1 else 4
            fmt = "<%d%s" % (n, "H" if width == 2 else "I")
            self.uc.mem_write(cmar, struct.pack(fmt, *words))
            r[o + 4] = 0
            r[DMA1] |= 0x3 << ((ch - 1) * 4)              # GIF | TCIF
            if ccr & 0x2:
                self.raise_irq(9 if ch == 1 else 10 if ch <= 3 else 11)

    def _adc_channels(self):
        chselr = self.regs[0x40012428]
        if self.regs[0x4001240C] & (1 << 21):             # CHSELRMOD: 8 nibbles, F = end
            seq = []
            for i in range(8):
                ch = chselr >> (4 * i) & 0xF
                if ch == 0xF:
                    break
                seq.append(ch)
            return seq or [0]
        return [c for c in range(19) if chselr >> c & 1] or [0]

    def _adc_next(self):
        seq = self._adc_channels()
        ch = seq[self._adc_pos % len(seq)]
        self._adc_pos = (self._adc_pos + 1) % len(seq)
        if ch == 13:
            mv = VREFINT_CAL * 3000 / 4095
        elif ch == BATTERY_CH and ch not in self.adc_mv:
            # OBD pin 16 through the input diode and a ~1:23 divider (fitted
            # to the firmware's conversion: 1.000 V on the pin reads 23.35 V)
            mv = max(0.0, (self.battery_volts - BATTERY_OFFSET_V) * 1000 / BATTERY_DIVIDER)
        else:
            mv = self.adc_mv.get(ch, 0.0)
        return max(0, min(4095, round(mv * 4095 / VDDA_MV)))

    def _service_adc(self):
        """Continuous ADC conversions moved by DMA (ADSTART and DMAEN set)."""
        r = self.regs
        if not r[0x40012408] & 4 or not r[0x4001240C] & 1:
            return
        for _ in range(256):
            if not self.dma1.request(0x40012440, lambda a: self._adc_next(), lambda a, v: None):
                break
            if r[0x40020000 + 0x0C] == 0 or (r[0x40020000 + 0x08] & 0x20 and self.dma1.pos.get(1) == 0):
                break                                   # one buffer per millisecond

    def service(self):
        r = self.regs
        for t in self.timers.values():
            t.advance(1000.0)
        if self.can_line_bitrate:
            self._capture_edges()
        self._service_adc()
        for base, irq in UARTS.items():
            cr1 = r[base]
            if not cr1 & 1:
                continue
            if (cr1 & 0x20 and self.uart_rx[base]) or cr1 & 0xC0:
                self.raise_irq(irq)
        for base in (FDCAN1, FDCAN2):
            ir = r[base + 0x50]
            for fifo, bit in ((0, 0), (1, 3)):
                if self.can_rx[base][fifo]:
                    ir |= 1 << bit
            r[base + 0x50] = ir
            ie, ils, ile = r[base + 0x54], r[base + 0x58], r[base + 0x5C]
            if ir & ie:
                line = 1 if ir & ie & ils else 0      # crude: any group on line 1
                if ile >> line & 1:
                    self.raise_irq(FDCAN_IRQ[line])


if __name__ == "__main__":
    e = Gen3Emu(open(sys.argv[1], "rb").read(), verbose="-v" in sys.argv)
    trail = deque(maxlen=8)
    for i in range(int(sys.argv[2]) if len(sys.argv) > 2 else 300):
        e.step()
        trail.append(hex(e.pc()))
    print("pc trail:", list(trail))
    print("i2c:", e.i2c_dev.log[:20])
    print("enabled irqs:", sorted(e.enabled_irq), "systick:", hex(e.regs[0xE000E014]))
    for b, buf in e.uart_tx.items():
        print(f"{UART_NAMES.get(b, hex(b))} TX:", bytes(buf)[:200])
