# Introduction: from "car diagnostics" to bytes on the wire

This page assumes you know one thing: **OBD is how mechanics and apps talk to a
car's computers**. Everything else is explained here. It takes about 15 minutes
to read. After it, [protocol.md](protocol.md) (the byte-level reference) and the
code will make sense.

## 1. The car side

A modern car has dozens of small computers called **ECUs** (Electronic Control
Units): one for the engine, one for the gearbox, the airbags, the ABS, the
dashboard, the doors… Each one watches sensors, drives actuators, and keeps a
memory of faults (**DTCs**, Diagnostic Trouble Codes: the "check engine" light is
an ECU reporting one).

The ECUs talk to each other over in-car networks. Two kinds matter here:

- **CAN bus** (Controller Area Network): the standard network since the mid-2000s.
  Every message is a short **frame**: an **identifier** (11 or 29 bits, which also
  sets its priority) and up to **8 bytes** of data. Everyone on the bus sees every
  frame. Speeds are usually 500 kbit/s (also 100k, 125k, 250k, 1M).
- **K-line**: an older single-wire serial line (ISO 9141 / ISO 14230), around
  10400 baud, common on cars from the 1990s to the late 2000s. Before talking, the
  tester "wakes up" an ECU by sending its address **at 5 bits per second** (it
  takes 2 seconds), and the ECU answers with a sync byte (`0x55`) and two
  **key bytes** that say which protocol it speaks.

The **OBD-II port** is the 16-pin socket under the dashboard (mandatory in the US
since 1996 and in the EU since 2001/2004). It exposes the CAN bus pins, the
K-line pin, and the car battery (12 V), which powers a plugged-in adapter.

## 2. Diagnostic protocols: layers, like the internet

8 bytes per CAN frame is not much, so diagnostics are built in layers, the same
way web traffic sits on TCP on IP:

| Layer | What it does | Standards (and names you will meet) |
|---|---|---|
| Diagnostic service | "read the VIN", "read fault codes", "clear faults" | **UDS** (ISO 14229), **KWP2000** (ISO 14230-3), **KW1281** (old VW) |
| Transport | cuts long messages into frames, reassembles, acknowledges | **ISO-TP** (ISO 15765-2, the standard one), **VW TP2.0** and **VW TP1.6** (Volkswagen group, older cars) |
| Link | the wires | CAN, K-line |

Example: to read a car's VIN with UDS, the tester sends the 3-byte request
`22 F1 90` ("ReadDataByIdentifier, identifier F190"). The ECU answers
`62 F1 90` followed by the 17 VIN characters. That's 20 bytes, too long for one
CAN frame, so ISO-TP sends a "first frame", the tester answers with a "flow
control" frame, and the ECU sends the rest in "consecutive frames". The
diagnostic layer never sees those details.

A positive UDS answer starts with the request's first byte + `0x40` (`22` → `62`).
A refusal is `7F <service> <reason>`, for example `7F 19 11` ("service not
supported"). Reason `78` means "busy, answer coming", and the tester must keep
waiting.

## 3. The adapter

An **OBD adapter** plugs into the OBD-II port and bridges the car's networks to a
phone. The one studied here has two chips:

```
 phone app ──Bluetooth LE──▶ radio chip ──serial (UART)──▶ main microcontroller ──CAN / K-line──▶ ECUs
```

- The **radio** (an ST BlueNRG-2 on the 2nd generation) only relays bytes between
  Bluetooth and a serial line. It knows nothing about cars.
- The **microcontroller** (an STM32: a small ARM processor with built-in CAN
  controllers and serial ports) runs the adapter **firmware**: the program that
  receives commands from the phone and speaks CAN or K-line to the car.

Two hardware generations exist. Their microcontrollers differ (gen2: STM32F105,
gen3: an STM32G0-family chip), but both speak the same protocol to the phone, so
one client works with both.

## 4. Bluetooth Low Energy in one paragraph

BLE devices publish **services**, each holding **characteristics**: small values
identified by a UUID that a phone (the **central**) can read, write, or subscribe
to (**notify**: the device pushes updates). This adapter uses one characteristic,
`FFE1`, as a two-way pipe: the phone writes request bytes to it and receives
response bytes as notifications, at most 20 bytes per packet. A second
characteristic, `FFE4`, controls the radio itself (version queries, firmware
update). More in [protocol.md](protocol.md), Part C.

## 5. The adapter's own protocol

Inside the `FFE1` pipe, every message is a **frame**:

```
0F   payload (escaped)   CRC (2 bytes)   04
```

`0F` starts a frame, `04` ends it, and a `05` byte "escapes" any `0F`, `04` or `05`
that happens to be inside the payload. The CRC (a checksum) detects corrupted
frames. The payload can optionally be **scrambled** with a simple XOR pattern;
that hides the bytes from a casual look but is **not encryption** (the key is in
the frame).

The payload's first byte is the **opcode**, the command. Replies repeat the
opcode, then a **status** byte (`00` = OK), then data:

| Request | Reply | Meaning |
|---|---|---|
| `05` | `05 00` | ping |
| `12` | `12 00` + 12 bytes | the microcontroller's unique ID |
| `15` | `15 00 0C 3C` | battery voltage: 12 + 60/100 = 12.60 V |
| `20 02` | `20 00` | open a vehicle **session** of type 2 (ISO-TP) |
| `22 …` | `22 00` | configure the session (CAN IDs, ECU address…) |
| `21 …` | `21 00` … | send diagnostic data through the session, get the answer |

**Sessions** are the heart of it. The adapter handles the transport layer (ISO-TP,
TP2.0, TP1.6, K-line timing) itself; the phone sends and receives whole
diagnostic messages (UDS or KWP2000). Session types:

| Type | What | Typical cars |
|---|---|---|
| 1 | raw CAN frames, in and out | any CAN car (monitoring, OBD-II PIDs) |
| 2 | ISO-TP (UDS) | most cars since ~2008 |
| 3 | VW TP2.0 | VW-group cars of roughly the 2000s |
| 4 | VW TP1.6 | older VW-group CAN cars |
| 5 | K-line (KWP2000 / ISO 9141) | ~1996–2008 |
| 6 | ISO-TP with the adapter's alternate CAN pin selection | cars with diagnostic CAN on other pins |
| 7 | detect the CAN bus speed (gen3 only) | any CAN car |

## 6. How this project worked it out

No documentation was available, so:

1. **Reverse engineering.** The firmware files are machine code. A
   **disassembler/decompiler** (Ghidra) turns them back into readable, if
   nameless, C-like code (`FUN_08004a84` is just "the function at address
   0x08004a84"). Reading the code that handles Bluetooth bytes gives the frame
   format and the commands.
2. **Emulation.** Reading code can mislead, so the firmware is also *run*. An
   **emulator** executes the real machine code on a simulated processor (here
   Unicorn, built on QEMU's CPU core). The chips around the processor (serial
   ports, CAN controller, timers…) are simulated in Python, just enough for the
   firmware to work. A simulated radio, simulated ECUs (an engine ECU with a
   made-up VIN, a VW-style ECU, a K-line ECU) and a simulated CAN bus complete the
   picture.
3. **Testing.** The Python client is connected to the emulated adapter exactly as
   it would connect to a real one over Bluetooth, and the test suite checks every
   command and session type on both firmware generations. The same tests run on
   GitHub Actions at every push.

What this does **not** prove: nothing was run against a physical adapter or car.
Electrical behaviour, exact bus timing and the real radio are modelled, not
measured. See [protocol.md §8](protocol.md#8-confidence--caveats).

## 7. Safety and security

- **The link has no authentication.** Anyone within Bluetooth range of a plugged-in
  adapter can connect to it and talk to the car through it. Unplug adapters you are
  not using.
- **Diagnostic commands can change the car.** Reading is harmless; writing data,
  resetting ECUs, running routines or driving actuators can disable a control unit
  or move parts of the car. Only experiment on a bench or a parked car, and only
  with commands you understand for that specific ECU.
- **Flashing can brick hardware.** The client contains commands that rewrite the
  adapter's or the radio's firmware. They are documented for completeness and
  tested only in the emulator.

## 8. Glossary

| Term | Meaning |
|---|---|
| ECU | a car's control unit (computer) |
| DTC | diagnostic trouble code, a stored fault |
| OBD-II | the standard diagnostic socket and its basic services |
| CAN | the main in-car network; frames of ≤ 8 bytes with an ID |
| K-line | older single-wire serial diagnostic line |
| 5-baud init | waking a K-line ECU by sending its address at 5 bit/s |
| key bytes | two bytes a K-line ECU sends to say which protocol it speaks |
| ISO-TP | standard way to send long messages over CAN |
| TP2.0 / TP1.6 | Volkswagen's older CAN transport protocols |
| UDS | modern diagnostic services standard (ISO 14229) |
| KWP2000 | older diagnostic services standard (ISO 14230) |
| VIN | vehicle identification number (17 characters) |
| BLE | Bluetooth Low Energy |
| GATT / characteristic | BLE's way of exposing values a phone can read/write/subscribe to |
| firmware | the program running on a device's chip |
| MCU | microcontroller: a small processor with memory and peripherals on one chip |
| UART | a simple serial port |
| decompiler | tool that turns machine code back into approximate source code |
| emulator | software that runs machine code written for other hardware |
| CRC | checksum that detects transmission errors |
