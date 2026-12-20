"""
vehicle.py — simulated control units for the emulated OBD adapter.

A CanBus connects any number of ECUs to the emulated MCU's CAN controller
(both firmwares expose emu.on_can_tx and emu.feed_can). ECUs implemented:

  UdsEcu   ISO 15765-2 (ISO-TP) + UDS (ISO 14229), e.g. engine ECU 0x7E0/0x7E8
  Tp20Ecu  VW TP2.0: channel setup on 0x200+addr, parameters A0/A1,
           sequenced data frames with B_ acknowledgements, KWP2000 inside
  Tp16Ecu  VW TP1.6: setup on 0x200+addr, tester sends on 0x7A0
  Listener records every frame (raw-CAN tests)

All ECU data in here (VIN, identifiers, values) is made up.
"""
from __future__ import annotations

import struct
from collections import deque

CAN1 = 0x40006400
VIN = b"WVWZZZ1KZAW123456"


class CanBus:
    def __init__(self, emu, base: int = CAN1):
        self.emu, self.base, self.nodes = emu, base, []
        self.log: list[tuple[str, int, str]] = []
        emu.on_can_tx = self._from_mcu

    def add(self, node):
        node.bus = self
        self.nodes.append(node)
        return node

    def _from_mcu(self, base, cid, ext, data):
        self.log.append(("tester", cid, bytes(data).hex()))
        for n in list(self.nodes):
            n.on_frame(cid, bytes(data))

    def send(self, cid: int, data: bytes, ext: bool = False):
        self.log.append(("ecu", cid, bytes(data).hex()))
        self.emu.feed_can(self.base, cid, bytes(data), ext)


def kwp_service(pdu: bytes) -> bytes:
    """A tiny KWP2000 (ISO 14230-3) server shared by the TP2.0/TP1.6/K-line ECUs."""
    sid = pdu[0]
    if sid == 0x10:
        return bytes([0x50]) + pdu[1:2]
    if sid == 0x3E:
        return b"\x7E"
    if sid == 0x1A:
        return b"\x5A" + pdu[1:2] + b"1K0907115  "
    if sid == 0x21:
        return b"\x61" + pdu[1:2] + bytes([0x12, 0x34])
    if sid == 0x18:                                    # ReadDTCByStatus: none stored
        return b"\x58\x00"
    return bytes([0x7F, sid, 0x11])


class Listener:
    def __init__(self):
        self.frames: list[tuple[int, bytes]] = []

    def on_frame(self, cid, data):
        self.frames.append((cid, data))


class UdsEcu:
    def __init__(self, req_id=0x7E0, resp_id=0x7E8, vin=VIN, pending_first=False):
        self.req_id, self.resp_id, self.vin = req_id, resp_id, vin
        self.pending_first = pending_first           # answer 7F xx 78 before the real reply
        self._rx, self._rx_len, self._tx = bytearray(), 0, deque()
        self.requests: list[bytes] = []

    def _send(self, data8: bytes):
        self.bus.send(self.resp_id, (data8 + b"\xAA" * 8)[:8])

    def on_frame(self, cid, data):
        if cid != self.req_id or not data:
            return
        pci = data[0] >> 4
        if pci == 0:
            self.handle(data[1:1 + (data[0] & 0xF)])
        elif pci == 1:
            self._rx_len = ((data[0] & 0xF) << 8) | data[1]
            self._rx = bytearray(data[2:8])
            self._send(b"\x30\x00\x00")
        elif pci == 2:
            self._rx += data[1:8]
            if len(self._rx) >= self._rx_len:
                self.handle(bytes(self._rx[:self._rx_len]))
        elif pci == 3:
            while self._tx:
                self._send(self._tx.popleft())

    def respond(self, pdu: bytes):
        if len(pdu) <= 7:
            self._send(bytes([len(pdu)]) + pdu)
            return
        self._send(bytes([0x10 | (len(pdu) >> 8), len(pdu) & 0xFF]) + pdu[:6])
        rest, sn = pdu[6:], 1
        while rest:
            self._tx.append(bytes([0x20 | (sn & 0xF)]) + rest[:7])
            rest, sn = rest[7:], sn + 1

    def handle(self, pdu: bytes):
        self.requests.append(pdu)
        sid = pdu[0]
        if self.pending_first:
            self.respond(bytes([0x7F, sid, 0x78]))
        if sid == 0x22 and pdu[1:3] == b"\xF1\x90":
            self.respond(b"\x62\xF1\x90" + self.vin)
        elif sid == 0x3E:
            self.respond(b"\x7E\x00")
        elif sid == 0x10:
            self.respond(bytes([0x50, pdu[1], 0x00, 0x32, 0x01, 0xF4]))
        elif sid == 0x2E:
            self.respond(bytes([0x6E]) + pdu[1:3])
        else:
            self.respond(bytes([0x7F, sid, 0x11]))


class _VwTpEcu:
    """Data-transfer part shared by TP2.0 and TP1.6 (frame op in the high
    nibble: 0x0/0x1 expect an ACK, 0x2/0x3 do not; bit 4 = last frame)."""
    PARAMS = bytes([0xA1, 0x0F, 0x8A, 0xFF, 0x4A, 0xFF])

    def __init__(self, address: int):
        self.address = address
        self.connected = False
        self.rx = bytearray()
        self.tx_seq = 0
        self.messages: list[bytes] = []
        self.events: list[str] = []

    def _data_frame(self, data):
        op, seq = data[0] >> 4, data[0] & 0xF
        self.rx += data[1:]
        if op in (0x0, 0x1):                         # tester wants an ACK
            self._send(bytes([0xB0 | ((seq + 1) & 0xF)]))
        if op in (0x1, 0x3):                         # last frame of the message
            msg, self.rx = bytes(self.rx), bytearray()
            self.messages.append(msg)
            n = struct.unpack(">H", msg[:2])[0] if len(msg) >= 2 else 0
            pdu = msg[2:2 + n] if n and n == len(msg) - 2 else msg
            self._send_message(kwp_service(pdu))

    def _send_message(self, pdu: bytes):
        payload = struct.pack(">H", len(pdu)) + pdu
        chunks = [payload[i:i + 7] for i in range(0, len(payload), 7)]
        for i, c in enumerate(chunks):
            last = i == len(chunks) - 1
            op = 0x10 if last else 0x20                 # last: request ACK
            self._send(bytes([op | (self.tx_seq & 0xF)]) + c)
            self.tx_seq += 1

    def _control(self, data):
        if data[0] == 0xA0 or data[0] == 0xA3:          # parameters / channel test
            self._send(self.PARAMS)
            self.events.append("A0" if data[0] == 0xA0 else "A3")
        elif data[0] == 0xA8:                           # disconnect
            self._send(b"\xA8")
            self.connected = False
            self.events.append("A8")
        elif data[0] >> 4 in (0xB, 0x9):                # ACK from tester
            self.events.append("ack %02X" % data[0])


class Tp20Ecu(_VwTpEcu):
    """ECU-side TX on 0x300, RX on 0x740 (values the ECU hands out at setup)."""

    def __init__(self, address=0x01, ecu_rx=0x740, ecu_tx=0x300):
        super().__init__(address)
        self.ecu_rx, self.ecu_tx = ecu_rx, ecu_tx

    def _send(self, data):
        self.bus.send(self.ecu_tx, data)

    def on_frame(self, cid, data):
        if cid == 0x200 and len(data) == 7 and data[0] == self.address and data[1] == 0xC0:
            self.events.append("setup " + data.hex())
            self.connected, self.tx_seq, self.rx = True, 0, bytearray()
            self.bus.send(0x200 + self.address, bytes([0x00, 0xD0]) +
                          struct.pack("<HH", self.ecu_tx, self.ecu_rx) + b"\x01")
        elif cid == self.ecu_rx and data and self.connected:
            (self._control if data[0] & 0x80 else self._data_frame)(data)


class Tp16Ecu(_VwTpEcu):
    """VW TP1.6: setup reply `00 D0 <id low>` -> ECU transmits on 0x700|id,
    the tester transmits on 0x7A0."""

    def __init__(self, address=0x01, id_low=0xB0):
        super().__init__(address)
        self.ecu_tx = 0x700 | id_low
        self.id_low = id_low

    def _send(self, data):
        self.bus.send(self.ecu_tx, data)

    def on_frame(self, cid, data):
        if cid == 0x200 and len(data) == 3 and data[0] == self.address and data[1] == 0xC0:
            self.events.append("setup " + data.hex())
            self.connected, self.tx_seq, self.rx = True, 0, bytearray()
            self.bus.send(0x200 + self.address, bytes([0x00, 0xD0, self.id_low]))
        elif cid == 0x7A0 and data and self.connected:
            (self._control if data[0] & 0x80 else self._data_frame)(data)
