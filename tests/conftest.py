"""Shared fixtures: every test gets a freshly booted emulated adapter (gen2 or
gen3) on a simulated vehicle, and runs coroutines against an OBDElevenClient
connected to it through the virtual BLE radio."""
from __future__ import annotations

import asyncio
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "emu")]

from bench import Bench  # noqa: E402


@pytest.fixture(params=[2, 3], ids=["gen2", "gen3"])
def gen(request):
    return request.param


@pytest.fixture
def bench(gen):
    return Bench(gen)


@pytest.fixture
def run(bench):
    """run(async_fn) -> result: calls async_fn(client) with a connected client."""
    def _run(fn, **client_kw):
        async def main():
            client = bench.client(**client_kw)
            await client.connect()
            try:
                return await fn(client)
            finally:
                await client.disconnect()
        return asyncio.run(main())
    return _run


async def wait_ms(bench, ms: int):
    """Let `ms` milliseconds of emulated time pass (the transport keeps pumping)."""
    end = bench.emu.ticks + ms
    while bench.emu.ticks < end:
        await asyncio.sleep(0.005)
