"""One group of tests per vehicle session type (0x20 <type>), each run on
both the gen2 and the gen3 firmware against the simulated vehicle in
emu/bench.py."""
import pytest

import obdeleven_client as oc
from conftest import wait_ms

S = oc.Session


# --- protocol-independent session behaviour --------------------------------------
def test_data_without_session_is_refused(run):
    async def body(c):
        return await c.request(oc.build_session_send(b"\x00\x01\x3e"))
    assert run(body).payload == bytes.fromhex("21fe")


def test_out_of_range_session_type(run, gen):
    async def body(c):
        sel = await c.request(oc.build_session_select(8))
        cfg = await c.request(oc.build_can_set_bitrate(oc.CanBitrate.K500))
        return sel.payload, cfg.payload
    sel, cfg = run(body)
    if gen == 3:
        assert sel == bytes.fromhex("20ff")
    else:                                          # gen2 accepts the byte but opens nothing
        assert sel == bytes.fromhex("2000") and cfg == bytes.fromhex("22fe")


# --- 1: raw CAN ----------------------------------------------------------------------
def test_type1_raw_can_transmit(run, bench):
    async def body(c):
        assert await c.can_open(oc.CanBitrate.K500)
        assert await c.can_send(0x7DF, b"\x02\x01\x00")
        assert await c.can_send(0x18DB33F1, b"\x02\x01\x00", extended=True)
    run(body)
    assert (0x7DF, b"\x02\x01\x00") in bench.listener.frames
    assert any(cid == 0x18DB33F1 and ext for _, cid, ext, _ in bench.emu.can_tx)


def test_type1_raw_can_receive(run, bench):
    async def body(c):
        assert await c.can_open(oc.CanBitrate.K500)
        bench.can_inject(0x7E8, bytes.fromhex("064100BE3FA813"))
        std = await c.can_recv(timeout=30)
        bench.can_inject(0x18DAF110, b"\x01\x02", extended=True)
        ext = await c.can_recv(timeout=30)
        return std, ext
    std, ext = run(body)
    assert std.can_id == 0x7E8 and std.data == bytes.fromhex("064100BE3FA813")
    assert ext.can_id & 0x1FFFFFFF == 0x18DAF110 and ext.data == b"\x01\x02"


def test_type1_oversized_frame_rejected(run):
    async def body(c):
        assert await c.can_open()
        raw = oc.cmd(oc.Op.SESSION_OPEN, b"\x0e\x00", b"\xdf\x07\x00\x00", b"\x09", bytes(9))
        return await c.request(raw)
    assert run(body).payload == bytes.fromhex("21ff")


# --- 2: ISO-TP (UDS) -------------------------------------------------------------------
def test_type2_isotp_uds(run, bench):
    async def body(c):
        assert await c.isotp_setup(0x7E0, 0x7E8)
        tp = await c.uds_request(oc.uds_tester_present())
        vin = await c.uds_request(oc.uds_read_data_by_id(0xF190))
        wr = await c.uds_request(oc.uds_write_data_by_id(0xF198, b"0123456789"))
        nrc = await c.uds_request(oc.uds_read_dtc(0x02, 0xFF))
        return tp, vin, wr, nrc
    tp, vin, wr, nrc = run(body)
    assert tp.positive and tp.service == 0x3E
    assert vin.positive and vin.data[2:] == bench.uds.vin          # multi-frame response
    assert wr.positive and wr.service == 0x2E                     # multi-frame request
    assert bench.uds.requests[2] == oc.uds_write_data_by_id(0xF198, b"0123456789")
    assert not nrc.positive and nrc.nrc == 0x11


def test_type2_response_pending(run, bench):
    bench.uds.pending_first = True                                # ECU answers 7F xx 78 first
    async def body(c):
        assert await c.isotp_setup()
        return await c.uds_request(oc.uds_session_control(0x03))
    r = run(body)
    assert r.positive and r.service == 0x10


# --- 3: VW TP2.0 -----------------------------------------------------------------------
def test_type3_vw_tp20(run, bench):
    async def body(c):
        assert await c.vw_connect(S.VW_TP20, 0x01)
        ident = await c.vw_request(b"\x1a\x9b")
        await wait_ms(bench, 1500)                                # channel keep-alive
        tp = await c.vw_request(b"\x3e")
        return ident, tp
    ident, tp = run(body)
    assert ident == b"\x5a\x9b1K0907115  " and tp == b"\x7e"
    assert bench.tp20.events[0] == "setup 01c00010000301"
    assert "A3" in bench.tp20.events                              # keep-alive seen
    assert bench.tp20.messages[0] == oc.vw_tp_message(b"\x1a\x9b")


def test_type3_vw_tp20_no_ecu(run):
    async def body(c):
        return await c.vw_connect(S.VW_TP20, 0x55)
    assert run(body) is False


# --- 4: VW TP1.6 -----------------------------------------------------------------------
def test_type4_vw_tp16(run, bench):
    async def body(c):
        assert await c.vw_connect(S.VW_TP16, 0x02)
        return await c.vw_request(b"\x1a\x9b"), await c.vw_request(b"\x10\x89")
    ident, sess = run(body)
    assert ident == b"\x5a\x9b1K0907115  " and sess == b"\x50\x89"
    assert bench.tp16.events[0] == "setup 02c0a0"


# --- 5: K-line ---------------------------------------------------------------------------
def test_type5_kline(run, bench):
    async def body(c):
        info = await c.kline_connect(0x01)
        ident = await c.kline_request(b"\x1a\x9b")
        local = await c.kline_request(b"\x21\x01")
        return info, ident, local
    info, ident, local = run(body)
    assert info == {"bit_time_us": 96, "baud": 10417, "kb1": 0x69, "kb2": 0x0F,
                    "protocol": "KWP2000"}
    assert ident == b"\x5a\x9bVKL-ECU-0001" and local == b"\x61\x01\x12\x34"
    assert ("5baud", bench.kline.log[0][1], 0x01) == bench.kline.log[0]   # address seen on the wire
    assert bench.kline.requests[0] == oc.kwp_frame(b"\x1a\x9b")


def test_type5_kline_no_ecu(run, bench):
    async def body(c):
        await c.request(oc.build_session_select(S.KLINE))
        return await c._request_slow(oc.build_connect(0x33), 30)
    f = run(body)
    assert f.payload[0] == 0x22 and f.payload[1] != 0
    assert oc.parse_kline_init(f.payload) is None
    assert bench.kline.log[0][2] == 0x33                          # ECU decoded the address


# --- 6: ISO-TP on the alternate CAN pins ----------------------------------------------
def test_type6_isotp_alt(run, bench):
    async def body(c):
        assert await c.isotp_setup(0x7E0, 0x7E8, alt_pins=True)
        return await c.uds_request(oc.uds_read_data_by_id(0xF190))
    r = run(body)
    assert r.positive and r.data[2:] == bench.uds.vin


# --- 7: CAN bit-rate detection (gen3 only) ------------------------------------------
@pytest.mark.parametrize("rate,index", [(500_000, oc.CanBitrate.K500), (250_000, oc.CanBitrate.K250),
                                        (125_000, oc.CanBitrate.K125), (1_000_000, oc.CanBitrate.M1),
                                        (100_000, oc.CanBitrate.K100)])
def test_type7_can_autobaud(run, bench, gen, rate, index):
    if gen != 3:
        pytest.skip("session type 7 exists on gen3 only (see test_type7_absent_on_gen2)")
    bench.set_can_line_bitrate(rate)
    assert run(lambda c: c.can_detect_bitrate()) == index


def test_type7_can_autobaud_silent_bus(run, gen):
    if gen != 3:
        pytest.skip("gen3 only")
    async def body(c):
        await c.request(oc.build_session_select(S.CAN_AUTOBAUD))
        return await c._request_slow(oc.build_connect(oc.CanBitrate.M1), 30)
    assert run(body).payload == bytes.fromhex("22ffff")


def test_type7_absent_on_gen2(run, gen):
    if gen != 2:
        pytest.skip("gen2 only")
    async def body(c):
        sel = await c.request(oc.build_session_select(S.CAN_AUTOBAUD))
        cfg = await c.request(oc.build_connect(oc.CanBitrate.M1))
        return sel.payload, cfg.payload
    assert run(body) == (bytes.fromhex("2000"), bytes.fromhex("22fe"))
