# OBDeleven BLE protocol: open documentation, Python client and firmware emulators

<p class="lede">How the <strong>OBDeleven</strong> OBD-II car-diagnostics adapter talks to
its phone app over Bluetooth Low Energy, a <strong>Python client</strong> that speaks
that protocol, and <strong>emulators</strong> that run the adapter's real firmware so
everything can be tested without the hardware or a car.</p>

<div class="actions">
  <a class="primary" href="../docs/introduction.md">New to car diagnostics? Start here</a>
  <a href="../docs/protocol.md">Protocol reference</a>
  <a href="https://github.com/alexislacasse/obdeleven-ble-research">Code on GitHub</a>
</div>

> **Independent research.** This project is not affiliated with, endorsed by or
> supported by the makers of OBDeleven or any car manufacturer. Nothing here comes
> from vendor documentation: it was worked out from the adapter's firmware.

## What problem does this solve?

Plug a diagnostic adapter into a car's OBD port (the socket under the dashboard)
and a phone app can read fault codes, show live engine data or change settings in
the car's computers. The app and the adapter talk over Bluetooth using a private
protocol. This project documents that protocol, so that other software (your own
scripts, open-source tools, security reviews) can work with the adapter.

## What's in the project

<div class="cards" markdown="1">
<div class="card" markdown="1">

### Protocol documentation

A [beginner's introduction](../docs/introduction.md) (ECUs, CAN, K-line, UDS,
Bluetooth LE, from zero, in about 15 minutes) and a
[byte-level reference](../docs/protocol.md): frames, checksums, commands and
vehicle sessions.

</div>
<div class="card" markdown="1">

### Python client

[`obdeleven_client.py`](../obdeleven_client.py): one file, every known command,
vehicle sessions for raw CAN, ISO-TP/UDS, VW TP2.0, VW TP1.6 and K-line (KWP2000).
Uses [bleak](https://github.com/hbldh/bleak) for real Bluetooth.

</div>
<div class="card" markdown="1">

### Firmware emulators

The real 2nd- and 3rd-generation firmware running on an emulated STM32, with a
simulated Bluetooth radio, CAN bus and car ECUs.
[How it works](../docs/emulator.md).

</div>
<div class="card" markdown="1">

### Tests on every push

A pytest suite runs the client against both emulated firmwares, every command and
every vehicle session type, on
[GitHub Actions](https://github.com/alexislacasse/obdeleven-ble-research/actions/workflows/tests.yml).

</div>
</div>

## Try it in two minutes (no hardware needed)

Python 3.10 or newer:

```bash
git clone https://github.com/alexislacasse/obdeleven-ble-research
cd obdeleven-ble-research
pip install -r requirements.txt
python obdeleven_client.py --selftest     # offline checks, instant
python emu/demo.py --gen 3                # boot the real gen3 firmware and talk to a simulated car
python -m pytest -q tests                 # full test suite, a few minutes
```

The demo prints every exchange, for example:

```
Engine ECU over ISO-TP (session 2), UDS requests
  22 F1 90  ReadDataByIdentifier VIN           WVWZZZ1KZAW123456
K-line ECU (session 5): 5-baud wake-up, then KWP2000
  connect to ECU 0x01 (takes ~2 s of car time) {'baud': 10417, 'protocol': 'KWP2000', ...}
```

(The VIN and all other "car" data in the simulator are made up.)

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

The client has so far only been run against the emulators. If you try it on
hardware, start with read-only commands, and please
[report what you find](https://github.com/alexislacasse/obdeleven-ble-research/issues).

## How it was made

1. **Decompiled** the adapter firmware (two generations) and the Bluetooth radio
   firmware with Ghidra, and read the code that handles Bluetooth bytes and talks
   to the car.
2. **Emulated** both adapter firmwares with Unicorn (QEMU's CPU core) plus Python
   models of the chip peripherals, the radio and the car's control units.
3. **Verified** the client against the running firmware: every command and every
   vehicle session type, on both generations.

The protocol reference lists
[what is verified, what is only decompiled and what is inferred](../docs/protocol.md#8-confidence--caveats).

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
| real hardware | not tested | not tested |

"Verified" means checked against the real firmware running in the emulator.

## Safety and security

- **Read before you write.** Reading data is harmless. Writing data, resetting
  control units, running routines or driving actuators can disable a control unit
  or move parts of the car. Only do it on a bench or a parked car, with commands
  you understand for that specific unit.
- **Flashing can brick devices.** The client documents the firmware-update
  commands for completeness; they were tested only in the emulator.
- **The Bluetooth link has no authentication and no encryption.** Anyone in radio
  range can connect to a plugged-in adapter and send commands to the car through
  it. Unplug the adapter when you're not using it.

## Contributing and license

Issues and pull requests are welcome, especially captures from real adapters
(remove your VIN and anything personal first). Code and documentation are under the
[MIT license](../LICENSE); the third-party firmware images in
[`firmware/`](../firmware/README.md) are excluded.
