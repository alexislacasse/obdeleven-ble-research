# obdeleven-ble-research

[![tests](../../actions/workflows/tests.yml/badge.svg)](../../actions/workflows/tests.yml)

An open description of how the **OBDeleven** car-diagnostics adapter talks to
its phone app over Bluetooth, a **Python client** that speaks that protocol, and
**emulators** that run the adapter's real firmware so everything can be tested
without the hardware or a car.

> **Disclaimer.** This is independent interoperability and security research.
> It is not affiliated with, endorsed by or supported by Voltas IT or the makers
> of OBDeleven, nor by any car manufacturer. "OBDeleven" and other names are
> trademarks of their respective owners and are used only to say what this
> project is compatible with. The firmware files in `firmware/` belong to their
> owners and are not covered by this project's license. Nothing here comes from
> vendor documentation; it was all worked out from the firmware itself.

## What problem does this solve?

Plug a diagnostic adapter into a car's OBD port (the socket under the
dashboard), and a phone app can read fault codes, see live engine data or
change settings in the car's computers. The app and the adapter talk over
Bluetooth using a private protocol. This project documents that protocol so
that other software (your own scripts, open-source tools, security reviews)
can work with the adapter.

Website: **https://alexislacasse.github.io/obdeleven-ble-research/** (the same docs as web pages).

New to car diagnostics? **[docs/introduction.md](docs/introduction.md)**
explains ECUs, CAN, K-line, UDS, Bluetooth LE and the adapter, starting from
zero, in about 15 minutes.

## What's here

| Path | What it is |
|---|---|
| [`obdeleven_client.py`](obdeleven_client.py) | Python client: frame encoding, every known command, vehicle sessions (CAN, ISO-TP/UDS, VW TP2.0, VW TP1.6, K-line), radio control. One file, no dependencies except `bleak` for real Bluetooth |
| [`emu/`](emu) | emulators for the 2nd- and 3rd-generation firmware, a simulated Bluetooth radio, simulated car ECUs ([docs/emulator.md](docs/emulator.md)) |
| [`tests/`](tests) | pytest suite: the client against both emulated firmwares, every session type |
| [`docs/protocol.md`](docs/protocol.md) | the byte-level protocol reference |
| [`firmware/`](firmware) | the firmware images used ([provenance](firmware/README.md)) |

## Quick start (no hardware needed)

Python 3.10 or newer.

```bash
pip install -r requirements.txt
python obdeleven_client.py --selftest     # offline checks, instant
python emu/demo.py --gen 2                # boot the real gen2 firmware and talk to a simulated car
python emu/demo.py --gen 3                # same with the gen3 firmware
python -m pytest -q tests                 # full test suite, ~2-5 minutes
```

The demo prints something like:

```
Engine ECU over ISO-TP (session 2), UDS requests
  22 F1 90  ReadDataByIdentifier VIN           WVWZZZ1KZAW123456
K-line ECU (session 5): 5-baud wake-up, then KWP2000
  connect to ECU 0x01 (takes ~2 s of car time) {'baud': 10417, 'protocol': 'KWP2000', ...}
```

(The VIN and every other piece of "car" data in the simulator are made up.)

## Using a real adapter

```python
import asyncio
import obdeleven_client as oc

async def main():
    print(await oc.OBDElevenClient.scan())            # find nearby adapters
    async with oc.OBDElevenClient("AA:BB:CC:DD:EE:FF") as dev:
        print("battery:", await dev.get_battery_voltage(), "V")
        # read the VIN from the engine ECU (UDS over ISO-TP, CAN IDs 7E0/7E8)
        await dev.isotp_setup(0x7E0, 0x7E8)
        r = await dev.uds_request(oc.uds_read_data_by_id(0xF190))
        print("VIN:", r.data[2:].decode() if r and r.positive else r)

asyncio.run(main())
```

Or from the command line: `python obdeleven_client.py --scan`, then
`python obdeleven_client.py --address <address>` for a read-only device report.

The client has only been run against the emulators. If you try it on hardware,
start with read-only commands, and please report what you find.

## Safety and security

- **Read before you write.** Reading data is harmless. Writing data, resetting
  ECUs, running routines or driving actuators (the UDS helpers marked WARNING)
  can disable a control unit or move parts of the car. Only do it on a bench or
  a parked car, with commands you understand for that specific ECU.
- **Flashing can brick devices.** `flash_write_region` (adapter firmware) and
  `radio_ota` (radio firmware) are documented for completeness, tested only in
  the emulator, and can make a device unusable.
- **The Bluetooth link has no authentication and no encryption.** Anyone in
  radio range can connect to a plugged-in adapter and send commands to the car
  through it. The optional "scrambling" is a reversible XOR whose key is sent
  in the same frame; it hides nothing from an attacker. Unplug the adapter when
  you're not using it.

## How it was made

1. **Decompiled** the adapter firmware (two generations) and the Bluetooth radio
   firmware with Ghidra, and read the code that handles Bluetooth bytes and talks
   to the car.
2. **Emulated** both adapter firmwares with Unicorn (QEMU's CPU core) plus Python
   models of the chip peripherals, the radio and the car's ECUs.
3. **Verified** the client against the running firmware: every command and every
   vehicle session type, on both generations, in CI on every push.

[docs/protocol.md §8](docs/protocol.md#8-confidence--caveats) lists what is
verified, what is only decompiled, and what is inferred.

## Status

| | gen2 | gen3 |
|---|---|---|
| frame codec, device commands | verified | verified |
| session 1 raw CAN (send + receive) | verified | verified |
| session 2 ISO-TP / UDS | verified | verified |
| session 3 VW TP2.0 | verified | verified |
| session 4 VW TP1.6 | verified | verified |
| session 5 K-line (KWP2000) | verified | verified |
| session 6 ISO-TP, alternate pins | verified | verified |
| session 7 CAN bit-rate detection | not present | verified |
| radio control (FFE4) / AT | radio firmware port | not supplied for gen3 |
| radio firmware update | from the app, untested | — |
| real hardware | not tested | not tested |

## Contributing

Issues and pull requests are welcome, especially captures from real adapters
(remove your VIN and anything personal first). See [CLAUDE.md](CLAUDE.md) for
the repository conventions; the same rules apply to human contributors.

## License

[MIT](LICENSE) for the code and documentation in this repository. The
third-party firmware images in `firmware/` are excluded (see
[firmware/README.md](firmware/README.md)).
