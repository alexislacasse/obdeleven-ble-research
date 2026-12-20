# CLAUDE.md

Guidance for AI coding assistants (and humans) working in this repository.

## What this is

Interoperability research on the OBDeleven OBD-II Bluetooth LE adapter: a
clean-room Python client for its BLE protocol, and emulators that run the
adapter's real firmware so the client can be tested without hardware or a car.
Read `README.md` first, then `docs/introduction.md` (concepts) and
`docs/protocol.md` (byte-level reference).

## Layout

| Path | Contents |
|---|---|
| `obdeleven_client.py` | the client: frame codec, command builders/parsers, async `OBDElevenClient` (bleak transport) |
| `emu/cortexm.py` | shared Cortex-M core on Unicorn: NVIC, priorities, SysTick, exception entry/return |
| `emu/emu_gen2.py` / `emu/emu_gen3.py` | STM32F105 (gen2) / STM32G0B1-class (gen3) peripheral models |
| `emu/timers.py` | STM32 timer + DMA request model (5-baud K-line init, sync timing, CAN bit-rate detection) |
| `emu/virtual_ble.py` | model of the BLE radio firmware + a bleak-compatible transport |
| `emu/vehicle.py`, `emu/virtual_kline.py` | simulated ECUs: UDS/ISO-TP, VW TP2.0, VW TP1.6, KWP2000 on K-line |
| `emu/bench.py` | `Bench(gen)` wires all of the above together; tests use it |
| `tests/` | pytest suite, every test runs on gen2 and gen3 |
| `firmware/` | third-party firmware images (not MIT licensed, see `firmware/README.md`) |
| `site/` | website generator: `index.md` (home page), template and CSS; `docs/*.md` become pages. Published to GitHub Pages by `.github/workflows/pages.yml` |

## Commands

```bash
pip install -r requirements.txt          # unicorn==2.1.4 is pinned on purpose
python obdeleven_client.py --selftest    # offline unit checks, < 1 s
python -m pytest -q tests                # full suite, ~5 min (CPU emulation)
python -m pytest -q tests -k "type5"     # one session type on both generations
python emu/demo.py --gen 3               # transcript of a tour through the client API
python site/build.py                     # website into build/site/ (needs: pip install markdown==3.11.5)
```

Firmware images are converted from `firmware/**/*.hex` into `build/` on first use.

## Conventions and pitfalls

- Every claim about the protocol must be backed by the decompiled firmware or an
  emulator run; mark anything else as unverified. Do not invent opcodes.
- Emulated time advances 1 ms per `emu.step()`; protocol timeouts in the firmware
  are in emulated time, client timeouts are wall-clock. Keep client timeouts long
  in tests (the default bench client uses 120 s).
- Peripheral models implement only what the firmware needs. When the firmware
  hangs, find the polling loop (`pc` histogram), read the register it waits on,
  then model that bit. Don't add speculative peripherals.
- Simulated ECU data (VIN, part numbers) is made up; keep it obviously fake.
- Commands that write to the adapter's flash, update the radio, or change an
  ECU (UDS write/reset/routine/IO control) are dangerous on real hardware. Keep
  the warnings in their docstrings and never call them in examples against a
  real device.
- No secrets, personal data or vendor-internal documents in the repo.
