"""
virtual_kline.py — an ECU on the K-line (ISO 9141-2 / ISO 14230 KWP2000).

The ECU only sees line levels, so it works with any way the firmware drives
the wire (timer output compare, bit-banged GPIO or a UART):

  * on_line(t_us, level)  — the tester pulled/released the line;
  * tick(now_us)          — called every emulated millisecond;
  * drive(t_us, level)    — callback the ECU uses to drive the line.

Init sequence (ISO 9141 / 14230 5-baud init):
  tester: address byte at 5 baud (7 data bits LSB first, odd parity)
  ECU   : W1 later 0x55 (sync), then KB1, KB2 at 10400 baud
  tester: ~KB2 ;  ECU: ~address
After that every complete message from the tester gets a response.
KWP2000 messages use a format byte (0x80 | len, target, source), data and an
8-bit additive checksum.
"""
from __future__ import annotations

from timers import decode_uart, uart_edges

BAUD = 10400


def kwp_frame(data: bytes, tgt=0xF1, src=0x01) -> bytes:
    msg = bytes([0x80 | len(data), tgt, src]) + data
    return msg + bytes([sum(msg) & 0xFF])


class KLineEcu:
    def __init__(self, drive=None, address=0x01, kb1=0xE9, kb2=0x8F, echo=False):
        self.drive, self.address, self.kb = drive, address, (kb1, kb2)
        self.send_byte = None                         # callback(t_end_us, byte)
        self.tx_bytes: list[tuple[float, int]] = []   # tester bytes seen via a UART
        self.echo = echo
        self.line_tx: list[tuple[float, int]] = []    # tester's levels
        self.state = "idle"
        self.t_start = None
        self.t_mark = 0.0
        self.rx = bytearray()
        self.last_rx_t = 0.0
        self.log: list = []
        self.requests: list[bytes] = []

    # -- tester side -------------------------------------------------------
    def on_line(self, t_us: float, level: int):
        self.line_tx.append((t_us, level))
        if self.echo:
            self.drive(t_us + 1, level)
        if self.state == "idle" and level == 0 and self.t_start is None:
            self.t_start = t_us

    def on_byte(self, t_us: float, b: int):
        """A byte the tester transmitted through its UART."""
        self.tx_bytes.append((t_us, b))

    def _send(self, t_us: float, data: bytes, gap_us: float = 1000.0):
        edges, t_end = uart_edges(data, t_us, BAUD, gap_us)
        if self.drive:
            for t, lv in edges:
                self.drive(t, lv)
        if self.send_byte:
            bit, t = 1e6 / BAUD, t_us
            for b in data:
                self.send_byte(t + 10 * bit, b)
                t += 10 * bit + gap_us
        self.log.append(("ECU->", t_us, data.hex()))
        return t_end

    def _decode_since(self, t_from):
        got = [(t, b) for t, b in self.tx_bytes if t >= t_from]
        return got or decode_uart(self.line_tx, BAUD, t_from)

    def tick(self, now: float):
        if self.state == "idle" and self.t_start is not None and now > self.t_start + 2_100_000:
            addr = self._decode_5baud(self.t_start)
            self.log.append(("5baud", self.t_start, addr))
            self.t_start = None
            if addr == self.address:
                t = self._send(now + 40_000, b"\x55")
                t = self._send(t + 8_000, bytes([self.kb[0]]))
                t = self._send(t + 8_000, bytes([self.kb[1]]))
                self.t_mark, self.state = t, "wait_kb2_inv"
        elif self.state == "wait_kb2_inv":
            got = self._decode_since(self.t_mark)
            if got:
                self.log.append(("tester->", got[0][0], hex(got[0][1])))
                if got[0][1] == self.kb[1] ^ 0xFF:
                    t = self._send(got[0][0] + 1_000 + 30_000, bytes([self.address ^ 0xFF]))
                    self.t_mark, self.state = t, "ready"
                else:
                    self.state = "idle"
        elif self.state == "ready":
            got = [b for b in self._decode_since(self.t_mark)]
            if not got:
                return
            last_t = got[-1][0]
            if now - last_t < 25_000:                 # P3: message still arriving
                return
            msg = bytes(b for _, b in got)
            self.t_mark = last_t + 1_000
            self.log.append(("tester->", last_t, msg.hex()))
            self.requests.append(msg)
            resp = self.handle(msg)
            if resp:
                self._send(now + 25_000, resp, gap_us=500)

    def _decode_5baud(self, t0):
        bit = 200_000
        def lvl(t):
            lv = 1
            for te, l in self.line_tx:
                if te <= t:
                    lv = l
            return lv
        bits = [lvl(t0 + (k + 0.5) * bit) for k in range(9)]
        if bits[0] != 0:
            return None
        return sum(b << i for i, b in enumerate(bits[1:8]))

    # -- diagnostic server -------------------------------------------------
    def handle(self, msg: bytes):
        """KWP2000 (ISO 14230) request -> response frame. Accepts a full
        frame (format byte + addresses + checksum) or a bare service PDU."""
        pdu = msg
        if len(msg) >= 4 and msg[0] & 0xC0 == 0x80 and (msg[0] & 0x3F) == len(msg) - 4 \
                and sum(msg[:-1]) & 0xFF == msg[-1]:
            pdu = msg[3:-1]
        if not pdu:
            return None
        sid = pdu[0]
        if sid == 0x81:                                   # StartCommunication
            out = bytes([0xC1, 0xEF, 0x8F])
        elif sid == 0x10:
            out = bytes([0x50]) + pdu[1:2]
        elif sid == 0x3E:
            out = b"\x7E"
        elif sid == 0x1A:                                 # ReadEcuIdentification
            out = b"\x5A" + pdu[1:2] + b"VKL-ECU-0001"
        elif sid == 0x21:                                 # ReadDataByLocalIdentifier
            out = b"\x61" + pdu[1:2] + bytes([0x12, 0x34])
        else:
            out = bytes([0x7F, sid, 0x11])
        return kwp_frame(out)


class KLineWire:
    """Connects a KLineEcu to an emulated MCU: the line level goes to a timer
    input (sync measurement), ECU bytes go to the K-line UART's RX while that
    UART is enabled, and tester output (timer compare edges and UART TX bytes)
    goes to the ECU. With echo=True the tester also reads back its own bytes,
    as on a real single-wire K-line."""

    def __init__(self, emu, ecu: KLineEcu, uart_base: int, timer=None,
                 out_channel: int = 1, invert_out: bool = True, echo: bool = False,
                 uart_enabled=None):
        self.emu, self.ecu, self.uart, self.timer = emu, ecu, uart_base, timer
        self.echo, self.pending = echo, []
        self.uart_enabled = uart_enabled or (lambda: True)
        ecu.send_byte = lambda t, b: self.pending.append((t, b))
        if timer is not None:
            ecu.drive = timer.drive_input
            timer.on_edge = (lambda t, ch, lv: ecu.on_line(t, (1 - lv) if invert_out else lv)
                             if ch == out_channel else None)

    def now(self):
        return self.timer.now_us if self.timer is not None else self.emu.ticks * 1000.0

    def tick(self):
        now = self.now()
        out = self.emu.take_uart_tx(self.uart)
        for i, b in enumerate(out):
            t = now - (len(out) - i) * 1e6 / BAUD * 10
            self.ecu.on_byte(t, b)
            if self.echo:
                self.pending.append((now, b))
        due = [p for p in self.pending if p[0] <= now]
        self.pending = [p for p in self.pending if p[0] > now]
        for _, b in sorted(due):
            if self.uart_enabled():
                self.emu.feed_uart(self.uart, bytes([b]))
        self.ecu.tick(now)
