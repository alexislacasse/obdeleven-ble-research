#!/usr/bin/env python3
"""
demo.py — a guided tour: boots the real adapter firmware in the emulator, connects
the Python client through the virtual Bluetooth radio and talks to every kind of
simulated car control unit. Prints what goes in and what comes out.

    python emu/demo.py --gen 2        # or --gen 3, add -v to see the raw frames
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bench import Bench, oc  # noqa: E402


def show(what, value):
    print(f"  {what:<44} {value}")


async def tour(gen: int, verbose: bool):
    t0 = time.time()
    bench = Bench(gen)
    print(f"gen{gen} firmware booted in {time.time() - t0:.1f} s "
          f"(emulated {bench.emu.ticks} ms)")
    c = bench.client()
    if verbose:
        c.enable_logging()
    await c.connect()

    print("\nAdapter")
    show("ping", (await c.ping()).payload.hex())
    show("MCU unique ID", (await c.get_chip_id()).hex())
    show("car battery voltage", f"{await c.get_battery_voltage()} V")
    if gen == 3:
        show("firmware versions", await c.g3_get_versions())
    show("radio (FFE4 control channel)", await c.radio_info())

    print("\nEngine ECU over ISO-TP (session 2), UDS requests")
    await c.isotp_setup(0x7E0, 0x7E8)
    r = await c.uds_request(oc.uds_read_data_by_id(0xF190))
    show("22 F1 90  ReadDataByIdentifier VIN", r.data[2:].decode())
    r = await c.uds_request(oc.uds_read_dtc(0x02, 0xFF))
    show("19 02 FF  ReadDTCInformation", f"refused, NRC 0x{r.nrc:02X} ({r.nrc_name})")

    print("\nVW-style ECU over TP2.0 (session 3), KWP2000 requests")
    show("connect to ECU 0x01", await c.vw_connect(oc.Session.VW_TP20, 0x01))
    show("1A 9B  ReadEcuIdentification", await c.vw_request(b"\x1a\x9b"))

    print("\nOlder VW-style ECU over TP1.6 (session 4)")
    show("connect to ECU 0x02", await c.vw_connect(oc.Session.VW_TP16, 0x02))
    show("10 89  StartDiagnosticSession", (await c.vw_request(b"\x10\x89")).hex())

    print("\nK-line ECU (session 5): 5-baud wake-up, then KWP2000")
    show("connect to ECU 0x01 (takes ~2 s of car time)", await c.kline_connect(0x01))
    show("1A 9B  ReadEcuIdentification", await c.kline_request(b"\x1a\x9b"))

    print("\nRaw CAN (session 1)")
    await c.can_open(oc.CanBitrate.K500)
    await c.can_send(0x7DF, b"\x02\x01\x0d")
    show("sent 7DF 02 01 0D; bus saw", [(hex(i), d.hex()) for i, d in bench.listener.frames[-1:]])
    bench.can_inject(0x7E8, bytes.fromhex("03410D32"))
    f = await c.can_recv(timeout=30)
    show("received", f"id 0x{f.can_id:X} data {f.data.hex()}")

    if gen == 3:
        print("\nCAN bit-rate detection (session 7, gen3 only)")
        bench.set_can_line_bitrate(250_000)
        show("bus running at 250 kbit/s -> detected", oc.CanBitrate(await c.can_detect_bitrate()).name)

    await c.disconnect()
    print(f"\ndone in {time.time() - t0:.1f} s wall time, {bench.emu.ticks / 1000:.1f} s of adapter time")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--gen", type=int, choices=(2, 3), default=2)
    ap.add_argument("-v", "--verbose", action="store_true", help="print raw frames")
    a = ap.parse_args()
    asyncio.run(tour(a.gen, a.verbose))
