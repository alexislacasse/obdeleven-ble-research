"""
timers.py — general-purpose STM32 timer + DMA request model (F1 and G0 share
the register layout), advanced in 1 ms slices by the emulators.

Supported: up-counting with PSC/ARR, update events (UIF, UDE), compare
channels 1-4 (CCxIF, CCxDE), output-compare toggle/active/inactive/forced
modes (the output level of each channel is logged with a timestamp, which is
how the K-line 5-baud address byte is observed), DMA requests serviced
from a matching DMA channel (CPAR == the requesting register), and the
timer interrupts.

DMA register layout (both families): ISR 0x00, IFCR 0x04, per channel n
(1-based) CCR 0x08+0x14*(n-1), CNDTR +4, CPAR +8, CMAR +12.
"""
from __future__ import annotations

import struct
from collections import deque

CR1, DIER, SR, EGR, CCMR1, CCMR2, CCER, CNT, PSC, ARR = (
    0x00, 0x0C, 0x10, 0x14, 0x18, 0x1C, 0x20, 0x24, 0x28, 0x2C)
CCR = (0x34, 0x38, 0x3C, 0x40)


class DmaController:
    def __init__(self, emu, base: int, channels: int, irq_of_channel):
        self.emu, self.base, self.n, self.irq_of = emu, base, channels, irq_of_channel
        self.pos: dict[int, int] = {}        # channel -> items transferred

    def _ch(self, n):
        return self.base + 0x08 + 0x14 * (n - 1)

    def on_write(self, off: int):
        """Called after a write to the DMA block; resets progress on enable."""
        if off >= 0x08 and (off - 0x08) % 0x14 == 0:
            n = (off - 0x08) // 0x14 + 1
            if self.emu.regs[self.base + off] & 1:
                self.pos[n] = 0

    def channel_for(self, periph_addr: int):
        r = self.emu.regs
        for n in range(1, self.n + 1):
            c = self._ch(n)
            if r[c] & 1 and r[c + 8] == periph_addr and r[c + 4]:
                return n
        return None

    def request(self, periph_addr: int, read_periph, write_periph) -> bool:
        """One DMA request from a peripheral register. True if serviced."""
        n = self.channel_for(periph_addr)
        if n is None:
            return False
        r, c, uc = self.emu.regs, self._ch(n), self.emu.uc
        ccr = r[c]
        msize = 1 << ((ccr >> 10) & 3)
        i = self.pos.get(n, 0)
        maddr = r[c + 12] + (i * msize if ccr & 0x80 else 0)       # MINC
        fmt = {1: "<B", 2: "<H", 4: "<I"}[msize]
        if ccr & 0x10:                                             # mem -> periph
            write_periph(periph_addr, struct.unpack(fmt, uc.mem_read(maddr, msize))[0])
        else:                                                      # periph -> mem
            uc.mem_write(maddr, struct.pack(fmt, read_periph(periph_addr) & ((1 << 8 * msize) - 1)))
        self.pos[n] = i + 1
        r[c + 4] -= 1
        sh = 4 * (n - 1)
        if r[c + 4] == 0:
            r[self.base] |= 0x3 << sh                              # GIF | TCIF
            if ccr & 0x20:                                         # CIRC
                r[c + 4], self.pos[n] = self.pos[n], 0
            if ccr & 0x2:
                self.emu.raise_irq(self.irq_of(self.base, n))
        return True


class Timer:
    def __init__(self, emu, base: int, clock_hz: int, irq_update: int, irq_cc: int,
                 dmas=()):
        self.emu, self.base, self.clk = emu, base, clock_hz
        self.irq_up, self.irq_cc, self.dmas = irq_update, irq_cc, dmas
        self.frac = 0.0
        self.now_us = 0.0
        self.level = [0, 0, 0, 0]
        self.edges: list[tuple[float, int, int]] = []   # (time us, channel, level)
        self.on_edge = None                              # callback(t_us, ch, level)
        self.inputs: deque = deque()                     # (t_us, level) on TI1 (and TI2)
        self.input_level = 1
        self.event_timed = False                         # see on_write

    def reg(self, o):
        return self.emu.regs[self.base + o]

    def setreg(self, o, v):
        self.emu.regs[self.base + o] = v

    def on_write(self, o, value, old=None):
        if o == EGR and value & 1:                       # UG: reinitialise counter
            self.setreg(CNT, 0)
            self.frac = 0.0
        # A counter started/stopped from an interrupt that the emulator raised
        # for a timed event (emu.event_time_us) counts the exact time between
        # the two events instead of whole 1 ms emulation slices.
        t_ev = getattr(self.emu, "event_time_us", None) if self.event_timed else None
        if t_ev is not None and not getattr(self.emu, "active", None):
            t_ev = None                                  # only from interrupt context
        if o == CR1 and old is not None and (old ^ value) & 1 and t_ev is not None:
            if value & 1:
                self.ev_start, self.ev_cnt = t_ev, self.reg(CNT)
            elif getattr(self, "ev_start", None) is not None:
                rate = self.clk / (self.reg(PSC) + 1) / 1e6
                self.setreg(CNT, int(self.ev_cnt + (t_ev - self.ev_start) * rate) & 0xFFFF)
                self.ev_start, self.frac = None, 0.0

    def _dma(self, addr):
        for d in self.dmas:
            if d.request(addr, lambda a: self.emu.regs[a],
                         lambda a, v: self.emu.regs.__setitem__(a, v)):
                return

    def _oc_mode(self, ch):
        ccmr = self.reg(CCMR1 if ch < 2 else CCMR2)
        return (ccmr >> (4 + 8 * (ch % 2))) & 7

    def _compare(self, ch, t_us):
        sr = self.reg(SR) | (2 << ch)
        self.setreg(SR, sr)
        mode = self._oc_mode(ch)
        new = {1: 1, 2: 0, 3: self.level[ch] ^ 1}.get(mode)
        if new is not None and new != self.level[ch]:
            self.level[ch] = new
            if self.reg(CCER) & (5 << (4 * ch)):         # CCxE or CCxNE
                self.edges.append((t_us, ch + 1, new))
                if self.on_edge:
                    self.on_edge(t_us, ch + 1, new)
        dier = self.reg(DIER)
        if dier & (0x200 << ch):
            self._dma(self.base + CCR[ch])
        if dier & (2 << ch):
            self.emu.raise_irq(self.irq_cc)

    def _is_input(self, ch):
        ccmr = self.reg(CCMR1 if ch < 2 else CCMR2)
        return (ccmr >> (8 * (ch % 2))) & 3

    def _capture(self, level, cnt):
        """An edge on the timer input pin(s) TI1/TI2 at counter value cnt."""
        ccer = self.reg(CCER)
        for ch in range(4):
            sel = self._is_input(ch)
            if not sel or not ccer & (1 << (4 * ch)):
                continue
            pol = (ccer >> (4 * ch + 1)) & 1 | ((ccer >> (4 * ch + 3)) & 1) << 1
            rising = level == 1
            if not (pol == 3 or (pol == 0 and rising) or (pol == 1 and not rising)):
                continue
            self.setreg(CCR[ch], cnt)
            self.setreg(SR, self.reg(SR) | (2 << ch))
            dier = self.reg(DIER)
            if dier & (0x200 << ch):
                self._dma(self.base + CCR[ch])
            if dier & (2 << ch):
                self.emu.raise_irq(self.irq_cc)

    def drive_input(self, t_us: float, level: int):
        """Schedule a level change on the input line at absolute time t_us."""
        self.inputs.append((t_us, level))

    def _update(self, t_us):
        self.setreg(SR, self.reg(SR) | 1)
        if self.reg(CR1) & 0x8:                          # OPM: stop at update
            self.setreg(CR1, self.reg(CR1) & ~1)
        dier = self.reg(DIER)
        if dier & 0x100:
            self._dma(self.base + ARR)
        if dier & 1:
            self.emu.raise_irq(self.irq_up)

    def advance(self, us: float = 1000.0):
        t0, t_end = self.now_us, self.now_us + us
        if getattr(self, "ev_start", None) is not None and self.reg(CR1) & 1:
            self.now_us = t_end                          # event-timed: see on_write
            return
        if not self.reg(CR1) & 1:
            while self.inputs and self.inputs[0][0] < t_end:
                self.input_level = self.inputs.popleft()[1]
            self.now_us = t_end
            return
        rate = self.clk / (self.reg(PSC) + 1) / 1e6        # counts per us
        t = t0
        cnt = self.reg(CNT) + self.frac
        arr = self.reg(ARR) or 0xFFFF
        while t < t_end and self.reg(CR1) & 1:
            icnt = int(cnt)
            comps = [self.reg(CCR[ch]) for ch in range(4)
                     if not self._is_input(ch) and icnt < self.reg(CCR[ch]) <= arr]
            nxt_cnt = min(comps + [arr + 1])
            t_cnt = t + (nxt_cnt - cnt) / rate
            t_in = self.inputs[0][0] if self.inputs else float("inf")
            tn = min(t_cnt, t_in, t_end)
            cnt += (tn - t) * rate
            t = tn
            if t == t_in and t_in <= t_cnt:
                _, lv = self.inputs.popleft()
                if lv != self.input_level:
                    self.input_level = lv
                    self._capture(lv, int(cnt) % (arr + 1))
                continue
            if t == t_cnt and t_cnt < t_end or (t == t_cnt == t_end):
                cnt = float(nxt_cnt)
                if nxt_cnt == arr + 1:
                    cnt = 0.0
                    self.setreg(CNT, 0)
                    self._update(t)
                else:
                    self.setreg(CNT, nxt_cnt)
                    for ch in range(4):
                        if not self._is_input(ch) and self.reg(CCR[ch]) == nxt_cnt:
                            self._compare(ch, t)
                    cnt = float(self.reg(CNT)) + 1e-9
                    arr = self.reg(ARR) or 0xFFFF
        self.frac = cnt - int(cnt)
        self.setreg(CNT, int(cnt) % ((self.reg(ARR) or 0xFFFF) + 1))
        self.now_us = t_end


def uart_edges(data: bytes, t_start: float, baud: float, gap_us: float = 0.0):
    """Level changes (t_us, level) of 8N1 bytes on an idle-high line."""
    out, t, level = [], t_start, 1
    bit = 1e6 / baud
    for b in data:
        bits = [0] + [(b >> i) & 1 for i in range(8)] + [1]
        for v in bits:
            if v != level:
                out.append((t, v))
                level = v
            t += bit
        t += gap_us
    return out, t


def decode_uart(edges, baud: float, t_from: float = 0.0, idle: int = 1):
    """Decode 8N1 bytes from (t_us, level) transitions of an idle-high line."""
    ev = [(t, lv) for t, lv in edges if t >= t_from]
    bit, out, i = 1e6 / baud, [], 0
    def level_at(t):
        lv = idle
        for te, l in ev:
            if te <= t + 1e-6:
                lv = l
            else:
                break
        return lv
    while i < len(ev):
        t, lv = ev[i]
        if lv != 0:
            i += 1
            continue
        b = sum(level_at(t + (k + 1.5) * bit) << k for k in range(8))
        out.append((t, b))
        t_stop = t + 9.5 * bit
        while i < len(ev) and ev[i][0] < t_stop:
            i += 1
    return out


def decode_5baud(edges, channel: int, idle_level: int = 1, bit_us: float = 200_000):
    """Decode a 5-baud (or any slow UART-style) byte from logged output edges:
    start bit, 7 data bits LSB first, odd parity, stop bit. Returns the byte
    (data bits only) or None."""
    ev = [(t, lv) for t, ch, lv in edges if ch == channel]
    if not ev:
        return None
    start = ev[0][0]
    bits = []
    for k in range(10):
        t = start + (k + 0.5) * bit_us
        lv = idle_level
        for te, l in ev:
            if te <= t:
                lv = l
        bits.append(lv)
    if bits[0] == idle_level:
        bits = [b ^ 1 for b in bits]                     # inverted output stage
    data = sum(b << i for i, b in enumerate(bits[1:8]))
    return data
