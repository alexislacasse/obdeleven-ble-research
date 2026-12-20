# OBDeleven adapter — BLE protocol reference (reverse-engineering report)

Byte-level reference. New to the subject? Read [introduction.md](introduction.md)
first. Reverse-engineered from the firmware images in `firmware/` with **Ghidra
11.4.2** (headless) plus Capstone, then checked by running both application
images in the emulators in `emu/` (everything marked *verified* has a test in
`tests/`). Independent interoperability/security research; not affiliated with
or endorsed by the vendor.

| | 2nd gen | 3rd gen |
|---|---|---|
| File | `...OBDeleven_2nd_gen_App_FW_V29_RC1_Beta_Internal.hex` | `...ThirdGen-Application_Release_1.2.2_Hotfix_Public.hex` |
| Format | Intel HEX → 25,096 B raw | Intel HEX → 113,556 B raw |
| Flash span | `0x08002000`–`0x08008208` (app partition; 8 KB bootloader below) | `0x08011000`–`0x0802CB94` (app; 64 KB bootloader below) |
| Reset / SP | `0x080021F4` / `0x20006BA0` | `0x08014DD0` / `0x20024000` |
| Vector table | in flash at image start | at image start (VTOR = `0x08011000`); handlers copied to RAM |
| MCU | STM32F105/107 (Cortex-M3, 64 KB RAM) | STM32G0B1-class (Cortex-M0+, 144 KB RAM) |
| Toolchain | (RTOS, embOS-style heap msgs) | GCC (libgcc soft-div present) |

## 1. Hardware / MCU

**gen2: STM32F105/107 "connectivity line"** (Cortex-M3), from the peripheral map:
dual bxCAN (CAN1 `0x40006400`, CAN2 `0x40006800`), USART2 `0x40004400` to the
BLE module (115200 8N1), UART4 `0x40004C00` for the K-line (PC10 TX, PC11 RX;
UART5 on PC12/PD2 is a second K-line channel), TIM6/TIM7 for protocol timing,
EXTI lines 11/2 to time the K-line sync byte, ADC1 + DMA for the battery voltage.

**gen3: STM32G0B1-class** (Cortex-M0+, 144 KB SRAM, 32 IRQs): two FDCAN
controllers (`0x40006400`/`0x40006800`, message RAM `0x4000B400`), USART2 to the
BLE module (BRR `0x22C` = 115200 at 64 MHz), USART4 for the K-line (10400 baud),
TIM1 output compare + DMA for the 5-baud address and TIM1 input capture for the
sync byte, TIM4 input capture + DMA for CAN bit-rate detection, a 24C02 EEPROM on
I2C3 (configuration), ADC with VREFINT calibration (battery on `ADC_IN7`).

Neither MCU has a radio: **BLE is a separate module on a UART** (Part C).

## 2. BLE transport layer — it's a transparent serial pipe

The STM32 does **not** run a BLE stack. It drives an **external BLE module as a
transparent UART ⇆ GATT bridge**. All app⇆device data is an opaque byte stream over
one BLE characteristic (notify in / write out); the module chunks it into ≤20-byte
BLE writes/notifications. The real "protocol" is the **byte framing the STM32 pushes
through that pipe** (section 4).

**2nd gen** — the module is an **ST BlueNRG-2 running ST's "bluespp 0.1.7"**
transparent-UART app (the third supplied file, Part C). It advertises an
HM-10-compatible profile (manufacturer data `"HM"`, service `0xFFE0`), and the
STM32 watches the module's `OK+CONN` / `OK+LOST` status lines on USART2
(115200 8N1, CTS flow control). GATT, confirmed from the radio firmware and the
Android app:
- **Service `0xFFE0` / characteristic `0xFFE1`** (write + notify, 20 B) — data pipe.
- **Service `0xFFE3` / characteristic `0xFFE4`** — radio control and radio OTA
  (Part C.5). In radio-bootloader mode only `FFE3` is exposed.

**3rd gen** — no `OK+CONN`/AT-strings and no UUID text in the image; the
transport sits behind a driver object (`FUN_0801944a`). The firmware polls input
**PB5** (`FUN_0801c5c4`): while it is low, a power-management state machine
(`FUN_0801a04e`) keeps taking a low-power path (`FUN_08025344`) that shuts the
CAN controller down, so vehicle sessions fail after a few messages. PB5 behaves
like the radio's "central connected" output and the emulator drives it that way;
the board wiring itself is not known. With PB5 high the firmware also sends an
unsolicited `05 00` once. The gen3 radio module firmware was not supplied, so its
GATT layout is unverified (scan a device to check).

## 3. Connection lifecycle (2nd gen, explicit)

- `FUN_08002818` (init): allocates a **2000-byte RX ring buffer**, registers two
  stream matchers for `"OK+CONN"` (`0x08008094`) and `"OK+LOST"` (`0x0800809C`),
  installs a byte callback.
- `FUN_08003170` (per-RX-byte): feeds each byte to a rolling matcher
  (`FUN_08002e40`). `OK+CONN` → sets **connected flag** (`+0x2C`); `OK+LOST` →
  **flushes the ring buffer** and clears the flag.
- `FUN_08002858` (main-loop poll): when the flag changes, calls the app's registered
  callback with `1` (connected) / `0` (disconnected).
- UART RX is **DMA-driven** (not per-byte IRQ); the two non-default IRQs are EXTI and
  a CAN-mailbox RX copier.

## 4. Frame layer (the actual "Bluetooth protocol") — IDENTICAL across both gens

Each logical message is wrapped in a byte-stuffed frame:

```
0x0F  |  PAYLOAD (optionally scrambled, byte-stuffed)  |  CRC16 (2 B, stuffed)  |  0x04
 SOF                                                       CRC-16/CCITT            EOF
```

- **`0x0F` = Start-Of-Frame** (resets the receiver's frame state).
- **`0x04` = End-Of-Frame / commit.**
- **`0x05` = escape (DLE).** Any literal `0x04`, `0x05`, or `0x0F` inside the payload
  or CRC is sent as `0x05` followed by that byte.
  - gen2 deframer: `FUN_080076C0`; gen2 TX: `thunk_FUN_08007764`.
  - gen3 TX encoder: `FUN_08022D80`; gen3 stuffer: `FUN_08022BE8`
    (`if byte∈{0x04,0x05,0x0F}: emit 0x05 first`).
- **CRC = CRC-16/CCITT, polynomial `0x1021`, MSB-first** (bitwise), appended
  low-byte then high-byte before EOF. Present in **both** images
  (gen3: `FUN_0802678C`; constant `0x1021` in both).
- **Stale-frame timeout:** ~5000 ms of inactivity resets the partial frame.

### Optional payload scrambling (light obfuscation, NOT encryption)
A per-byte XOR with a rotating 1-bit key:
```
out[i] = in[i] XOR key
key    = rotate_right_1(key)      // key = (key & 1)<<7 | key>>1
```
- Enabled when the key/length seed has its **MSB set** (receiver checks the top bit).
- **gen2:** simple rotate keystream seeded from a byte in the packet
  (in `FUN_08004A84`).
- **gen3:** keystream key seeded from a **Park–Miller MINSTD PRNG**
  (`x = 16807·x mod (2^31−1)`, Schrage's method, default seed `0x12345987`;
  `FUN_08026808`). Reproducible — so this is obfuscation, not cryptography.

## 5. Application / command layer

After deframing (+ optional descramble), the **first payload byte is the opcode**:
high nibble = command *class*, low nibble = *subcommand*. Dispatcher:
gen2 `FUN_08004A84`.

| Class (hi nibble) | Meaning (gen2) |
|---|---|
| `0x0_` | Link/handshake control — e.g. `0x05` ack, `0x06` **reset + return device-info block** |
| `0x1_` | Main diagnostic command table (sub 0x0–0xB) |
| `0x2_` | Diagnostic-**session** vtable ops on a session object: `0x21` open, `0x22` request, `0x20` close (with a ~3 s session keepalive, `FUN_08006BD8`) |

Key `0x1_` subcommands (gen2) — **corrected after decompiling the handlers**:
- `0x10` GET_STATUS → 1 status byte · `0x11` GET_SERIAL → 11 B from flash `0x0801F800`
  · `0x12` GET_CHIP_ID → **STM32 96-bit unique ID** (`0x1FFFF7E8`) · `0x15`
  GET_BATTERY_VOLT → 2 bytes **`{volts, hundredths}`**, from ADC counts ×
  0.014036 V (emulator: 898 counts → `15 00 0C 3C` = 12.60 V). An earlier draft
  said float32; that was wrong.
- **Every gen2 reply is `[opcode, status, data…]`** (status `00` = OK, `FE` = no
  session, `FF` = error). Verified for every opcode on the emulator.
- `0x13`/`0x14`/`0x16`/`0x17`/`0x18` — **emulated-EEPROM key/value config**
  (`FUN_08003344` read / `FUN_080033D4` write scan flash pages for key matches):
  0x13 read keys 0,2,4 · 0x14 write keys 0,2,4 · 0x16 write key 6 · 0x17 read keys
  8,10 · 0x18 write keys 8,10 + 3 channel-priority bytes (`FUN_08004600` picks the
  active comms channel).
- `0x19`/`0x1A`/`0x1B` — **FLASH PROGRAMMING** (device self-update / calibration
  store), **not** a CAN tunnel (earlier draft was wrong): `0x19` FLASH_BEGIN
  `{uint16 count, uint32 base}` · `0x1A` FLASH_WRITE `{uint32 addr, uint16 len,
  data}` accumulated then **erase+program** STM32 internal flash — `FUN_08005778`
  programs halfwords (addr ≥ `0x08000000`), `FUN_08005738`/`FUN_08003598` erase pages
  via `FLASH_CR` · `0x1B` FLASH_VERIFY computes an MD5-style digest (`FUN_08003670`)
  over the written region.

The `0x2_` **session** opcodes are the vehicle channel — see 6b for the
emulator-verified wire format.

**Division of labour:** the phone app implements the diagnostic protocol logic
(UDS/KWP2000, coding/adaptation); the device runs the per-protocol **session state
machines** over CAN/K-line, exposes **device info** and an **emulated-EEPROM config
store**, and supports **flash self-programming**.

## 6. gen2 vs gen3 — what changed
- Same frame format (SOF/EOF/escape `0x0F/0x04/0x05`), same CRC-16/CCITT, same
  XOR+rotate scramble, same reply layout `[opcode, status, data…]` and the same
  session layer (6b): **one client serves both** (every test runs on both).
- gen3 generates the scramble key from a Park–Miller PRNG; gen2 from a simpler seed.
- Unknown opcode: gen3 answers `<op> 06`; gen2 stays silent.
- gen3 adds version strings (`0x1C`/`0x1D`), session type 7 (CAN bit-rate
  detection), FDCAN instead of bxCAN, a hardware-timer K-line driver instead of
  gen2's bit-banged GPIO, and the PB5 link-state input.

### gen3 command set (dispatcher `FUN_08022520`, replies from the emulator)

| Op | Request | Reply (emulated) | Meaning |
|----|---------|------------------|---------|
| `05` | — | `05 00` | ping |
| `06` | — | (resets) | reboot |
| `08` | — | `08 00 03` | constant `03` |
| `10` | — | `10 00 02 00` | status |
| `11` | — | `11 00` + 11 bytes | serial (all `FF` on a blank EEPROM) |
| `12` | — | `12 00` + 12 bytes | MCU unique ID |
| `13` | — | `13 00` + 6 bytes | config words (like gen2 `13`) |
| `14` `16` `17` `18` | arguments | `xx 01` without arguments | not decoded |
| `15` | — | `15 00 <V> <V/100>` | battery voltage (verified 11.8–14.2 V) |
| `1B` | arguments | no reply without arguments | not decoded |
| `1C` | — | `1C 00 "1.2.2+Hotfix.Application.Public.Release"` | application version |
| `1D` | — | `1D 00 "1.0.1"` | bootloader version |
| `19` `1A` | — | `xx 06` | not on gen3 (gen2 flash programming) |
| `20` `21` `22` | as gen2 | as gen2 | session layer (6b), plus type 7 |
| `7E` | — | `7E 00 10 01 22 02 08 01` | multi-part transfer handler (`FUN_08022a64`), not decoded |
| other | — | `xx 06` | unknown opcode |

## 6b. Vehicle-session layer (both gens, emulator-verified)
gen2 `FUN_08004A84` class `0x2_`, gen3 `FUN_080224a4/4e6/4d0`. Each session type
is an object with a table `[init, close, config(0x22), tick, data(0x21)]`.

| Op | Meaning | Reply |
|---|---|---|
| `20 <type>` | close the current session, select and init `type` | `20 00` (gen3: `20 FF` for type > 7; gen2 accepts any byte, but types outside 1–6 open nothing) |
| `21 <len u16 LE> <data>` | the **data** path (send) | `21 <status> …` |
| `22 <sub> …` | the **config / connect** path | `22 <status> …` |

With no session open, `21`/`22` reply `<op> FE`.

| Type | Protocol | Config (`0x22`) | Data (`0x21`) |
|---|---|---|---|
| 1 | raw CAN | `22 00 <bitrate>` (0 = 100k, 1 = 125k, 2 = 250k, 3 = 500k default, 4 = 1M); filters `22 01 <mode> <id u32>`, `22 02 <bank> <mode> <mask u32>` (decompiled only) | TX: `21 <len16> <id u32 LE, bit31 = extended> <dlc ≤ 8> <data>` → `21 00` (`21 FF` if DLC > 8). RX (unsolicited): `21 00 <len16> <id u32 LE> <dlc> <data>`; a received 29-bit ID arrives **without** the bit-31 flag |
| 2 | ISO-TP (ISO 15765-2) | `22 01 <tx id u32 LE>`, `22 00 <rx id u32 LE>`, `22 02 <ext addr / FF>` | `21 <len16> <PDU>` → `21 00` (sent), then `21 00 <len16> <response PDU>`; errors `21 05/06/07`. The firmware does SF/FF/CF/FC itself (own FC `30 00 01`, pads with `00`) |
| 3 | VW TP2.0 | `22 00 <ECU addr>` → CAN `0x200: <addr> C0 00 10 00 03 01`; the ECU answers on `0x200+addr` with the channel IDs; parameters `A0 0F 8A FF 0A FF` → `A1 …`; then `22 00`. 10 tries, then `22 FF`. Keep-alive `A3` every 1 s | `21 <len16> <len u16 BE> <KWP PDU>` → `21 00`, then `21 00 <len16> <len u16 BE> <response>`. The firmware handles sequence numbers and ACKs (`B0|seq+1`) |
| 4 | VW TP1.6 | `22 00 <addr>` → CAN `0x200: <addr> C0 A0`; the ECU answers `00 D0 <id low>` and transmits on `0x700|id low`; the tester transmits on `0x7A0` | as type 3, followed by an empty `21 00 00 00` |
| 5 | K-line (ISO 9141 / KWP2000) | `22 00 <addr>`: 5-baud address (~2 s), ECU sync `55` + key bytes, tester sends `~KB2`, ECU sends `~addr`. Reply `22 00 <bit time µs u16 LE> <KB1> <KB2>` (parity stripped; e.g. `22 00 60 00 69 0F` = 96 µs = 10400 baud, key bytes `E9 8F`) or `22 <error>`: `09` no sync, `0B` UART / KB1 timeout, `0C` KB2 timeout, `0D` no `~addr`, `0E` unknown key bytes (gen3 codes) | `21 <len16> <complete K-line frame incl. header and checksum>` → `21 00`, `21 00 <len16> <ECU frame>`, then `21 00 00 00` |
| 6 | ISO-TP on the alternate CAN pins | as type 2 | as type 2 |
| 7 | **gen3 only:** CAN bit-rate detection | `22 00 <n>` starts listening; `22 00 <bitrate index>` when found, `22 FF FF` after ~5 s of silence | — |

Key-byte rules (gen3 `FUN_0801f708`), after the parity bit is stripped:
`01 05`, `01 0A` or `09 00` → KW1281; `08 08` → ISO 9141-2 (the firmware also
compares with `94 94`, which cannot match after the strip); KB1 & `0x70` and
KB2 & `0x0F` both non-zero → KWP2000; anything else → error `0E`.

How each gen drives the K-line: gen2 bit-bangs the address on PC10 with
SysTick-timed delays, counts the sync byte's falling edges with EXTI line 11
(PC11) while TIM6 runs (`6 000 000 / (count + 1)` = baud), then switches to
UART4. gen3 generates the address with TIM1 output compare (toggle mode,
200 ms per bit, DMA-fed compare values), measures the sync byte with TIM1 input
capture at 1 MHz, then uses USART4.

gen3 TP2.0 detail (`FUN_080215b8`): the counter of unacknowledged messages is
only reset by an `A1` parameter frame (connect or keep-alive), and the
retransmission timeout is the raw T1 byte in milliseconds (`0x8A` = 138 ms).

The adapter carries the transport; the **content** is standard diagnostics
(UDS ISO 14229 on ISO-TP, KWP2000 on TP2.0/TP1.6/K-line) built by the app. The
client has helpers for both (`uds_*`, `kwp_frame`, `vw_tp_message`).

## 7. How to talk to it / sniff it (practical)
1. **Find the GATT layout:** scan with `nRF Connect` or `bluetoothctl` — note the
   service + the write/notify characteristics (gen2 ≈ `FFE0`/`FFE1`).
2. **Sniff:** Android "Bluetooth HCI snoop log" while using the official app, open in
   Wireshark, or a Sniffle/nRF52 sniffer. You'll see the raw framed bytes.
3. **Deframe:** split on `0x0F`…`0x04`, un-escape `0x05`, drop/verify the trailing
   2-byte **CRC-16/CCITT (0x1021)**. If payload looks scrambled (seed MSB set),
   XOR-derotate (gen3: Park–Miller keystream, seed `0x12345987`).
4. **Parse:** first byte = class/sub opcode (section 5), second = status. Vehicle
   traffic is `0x21` (data) on a session configured with `0x22` (6b); `0x1A` is flash
   programming, not vehicle traffic.

## 8. Confidence & caveats
- **Verified in the emulator, on both gens** (see `tests/`): the frame codec in
  both encodings, device-info commands, battery voltage, all seven session types
  against simulated ECUs (UDS on ISO-TP, VW TP2.0 with keep-alive, VW TP1.6,
  KWP2000 over a K-line wire model, raw CAN TX/RX, gen3 bit-rate detection).
- **Decompiled only:** flash programming `0x19`–`0x1B` (deliberately not run),
  raw-CAN filter commands, the meaning of gen3 `0x14`/`0x16`–`0x18`/`0x1B`/`0x7E`.
- **Inferred:** gen3 PB5 = radio link status; the gen3 radio's GATT layout.
- **Untested:** radio OTA (the radio bootloader was not supplied); anything
  electrical or timing-critical on a real bus. Nothing here has been run against
  a real adapter or car: the emulators run the real firmware code, but the
  peripherals, the radio and the ECUs are Python models.
- **Security:** the link has **no authentication and no encryption**. Any BLE
  central in range can connect and drive the vehicle sessions; the "scrambling"
  is a reversible XOR keystream whose key travels in the frame.

## Appendix — key functions
**gen2 (base 0x08002000):** main `0x080069B0` · BLE init `0x08002818` ·
matcher step `0x08002E40` · RX byte feed `0x08003170` · state poll `0x08002858` ·
**deframer `0x080076C0`** · **dispatcher `0x08004A84`** · TX `0x08007764` ·
halfword flash program `0x08005778`.
**gen3 (base 0x08011000):** **TX frame encoder `0x08022D80`** · stuffer `0x08022BE8` ·
CRC-16 `0x0802678C` (poly `0x1021`) · PRNG `0x08026808` · transport-write vtable
`0x0801944A`.

---

# Part C — The radio firmware (`bluespp-app-binaries 0.1.7`, `.bauc`)

This is the firmware for the **separate BLE module** used by the gen2 device — it
**closes the loop**: it is the source of the `OK+CONN` / `OK+LOST` strings the STM32
watches for (Part 3).

## C.1 Container & load
- The 19,480-byte `.bauc` holds **two images back to back**. Each image's u32 at
  offset +4 is its own total length (image 1 = `0x260C` bytes); this is also how the
  Android app splits the file. Header magics `E1D1110F` (image 1) and `CAD4CD78`
  (image 2), both version `0.1.7`.
- **Image 1 is linked at `0x10064800` (bank A), image 2 at `0x10072000` (bank B).**
  Proof: the vector table's default handlers (`b .`) and 49 internal pointers per
  image only resolve at those bases, and the GET_BANK handler compares the running
  address against exactly these constants. An earlier draft used base `0x10060000`.
  That made calls inside the image look like calls "out of the file" into an
  external stack. That conclusion was wrong: the AT parser and all handlers are in
  the image.
- `.data` initialiser at image offset `0x21C8` is copied to RAM at boot.

## C.2 Chip
Address map — **code/flash at `0x1004_0000`+ (this app at `+0x20000`), RAM at
`0x2000_0000`** — is the signature of an **STMicro BlueNRG-1 / BlueNRG-2** (Cortex-M0
single-chip BLE SoC with the stack in ROM). So **gen2 = ST STM32F105/107 host + ST
BlueNRG-2 radio** (both ST). *(Chip ID is inferred from the memory map, not an
explicit stack string — high but not absolute confidence.)*

## C.3 GATT profile
Bluetooth base UUID `0000xxxx-0000-1000-8000-00805F9B34FB`:

| Service | Characteristic | Role |
|---|---|---|
| **`0xFFE0`** | **`0xFFE1`** | data pipe — write / write-no-response + notify, 20 B |
| **`0xFFE3`** | **`0xFFE4`** | radio control + OTA — 4-byte magics, replies by notify |

An earlier draft listed FFE3 as a characteristic. The Android app treats a device
that exposes only `FFE3` as being in the radio bootloader (update mode).

## C.4 Advertising
- AD: `03 02 E0 FF` → *Incomplete list of 16-bit Service UUIDs = **0xFFE0***.
- Manufacturer-specific AD begins **`"HM"`** (`0x48 0x4D`) — the module advertises as an
  HM-class device.

## C.5 Bridge behaviour and the FFE4 control channel
- UART bytes from the STM32 go to the phone as **FFE1 notifications only while a
  central is connected and has enabled notify** (`status & 5 == 5`). Otherwise the
  radio treats them as AT lines (C.6). Phone writes to FFE1 go straight to the UART.
- Status byte (RAM `0x200010B8`): bit0 connected (`FUN_10065AE4`), bit1 disconnect
  pending, bit2 FFE1 notify enabled (`FUN_10065DBC`). Cleared on disconnect
  (`FUN_10065B2C`).
- Connect → `OK+CONN\n`, disconnect → `OK+LOST\n` on the UART.
- **FFE4 writes** are 4 bytes; the radio compares `b1<<8 | b2<<16 | b3<<24`
  (`b0` ignored). The same constants appear in the Android app as hex strings,
  which it reverses into little-endian bytes:

| Magic | Reply (notify on FFE4) |
|---|---|
| `0xDD204900` GET_BANK | `01 <bank>` (1 = A, 2 = B) |
| `0x6E2C8A00` | `02 <value>` (value from the bootloader, = `AT+AAC?`) |
| `0x32269C00` | `03 <value>` (value from the bootloader, = `AT+BAC?`) |
| `0xA565EF00` APP_VERSION | `06 00 01 07` (0.1.7) |
| `0x184C2200` STACK_VERSION | `07 <maj> <min> <rev>` |
| `0x64E45E00` REBOOT | none — system reset |
| `0xB1FCF200` ENTER_OTA | none — sets the update flag and resets into the radio bootloader |

## C.6 AT interpreter on the STM32↔radio UART (exact, from `FUN_10065082` + `FUN_10064E90`)
- A line must start with `AT`, be at least 3 characters long and end in CR or LF.
  The first `=` and `?` decide the form: `AT+X` exec, `AT+X?` query, `AT+X=…` set,
  `AT+X=?` test.
- Table (stride `0x44`, `{name[0x40], len}`): `AT`, `AT+AUM`, `AT+ADDR`, `AT+STAT`,
  `AT+AAN`, `AT+AAV`, `AT+AAC`, `AT+BAC`, `AT+LDV`.
- **No command takes an operand: every set form returns `ERROR\n`.** The earlier
  draft guessed set syntaxes for baud rate, name and so on. Those guesses were
  wrong, and the client no longer offers them.

| Command | Reply |
|---|---|
| `AT` (exec) | `OK\n` |
| `AT+AUM` (exec) | no reply; enter the radio bootloader (same as FFE4 ENTER_OTA) |
| `AT+ADDR?` | `%02X:%02X:%02X:%02X:%02X:%02X\n` + `OK\n` (BD address) |
| `AT+STAT?` | `%02X` (status byte, **no newline**) + `OK\n` |
| `AT+AAN?` | running bank `%d\n` + `OK\n` |
| `AT+AAV?` | `0.1.7\n` + `OK\n` |
| `AT+AAC?` / `AT+BAC?` | bootloader values `%d\n` + `OK\n` |
| `AT+LDV?` | BLE stack version `%u.%u.%u\n` + `OK\n` |
| `AT+X=?` | `OK\n` for AUM, ADDR, AAN, AAV, AAC, BAC, LDV |
| anything else | `ERROR\n` |

In the emulator, the gen2 STM32 firmware sent no AT commands while booting. It only
listens for `OK+CONN`/`OK+LOST`.

## C.7 Updated end-to-end picture (gen2)
```
 Phone app  ──BLE GATT──▶  BlueNRG-2 radio  ──USART2 115200──▶  STM32F105/107  ──CAN/K-line──▶  vehicle
 (UDS/KWP     FFE0/FFE1 data  (bluespp 0.1.7)    + OK+CONN/OK+LOST    framing 0x0F/0x04/0x05
  PDUs)       FFE3/FFE4 ctrl   AT when idle        status lines      CRC-16, [op,status,data],
                                                                     0x20 select / 0x22 config /
                                                                     0x21 data (ISO-TP, TP2.0, ...)
```
The OBDeleven **frame/opcode protocol (Part 4–5)** rides *inside* the FFE1 data pipe;
the radio neither parses nor needs to understand it — it only relays bytes and reports
link state.

---

# Part D — Running the firmware in an emulator

QEMU has no model for either MCU, so both run on **Unicorn 2.1.4** with Python
peripheral models. Details, the model inventory and how to extend it are in
[emulator.md](emulator.md). In short:

- `emu/cortexm.py`: shared Cortex-M core — NVIC with priorities and nesting,
  SysTick (1 emulated ms per step), exception entry/return, VTOR, AIRCR reset.
- `emu/emu_gen2.py` (Cortex-M3) and `emu/emu_gen3.py` (Cortex-M0+): memory maps
  and the peripherals each firmware needs (RCC, flash, UART, DMA, ADC,
  bxCAN/FDCAN, timers, GPIO/EXTI, RTC, I2C EEPROM, IWDG).
- `emu/virtual_ble.py`: a port of the radio firmware's bridge, FFE4 and AT logic,
  plus a `bleak`-compatible transport so the unmodified client connects to it.
- `emu/vehicle.py`, `emu/virtual_kline.py`: simulated ECUs (all data made up).
- `emu/bench.py`: one call builds adapter + radio + vehicle; the tests use it.

Both images boot in about 1.5 emulated seconds; the whole test suite (both
generations, every session type) takes a few minutes on one CPU core.

# Part E — What the Android app confirmed

Only the BLE scan/GATT wrapper and the radio-update routine were looked at, to
confirm the GATT layout and learn the radio OTA sequence. The app itself is not
part of this repository.

- GATT use matches C.3: data on `FFE0/FFE1`. Control is `FFE3/FFE4`. A device that
  exposes only `FFE3` is treated as being in update mode.
- The FFE4 magics in C.5 appear as hex strings that are reversed into
  little-endian u32s before writing.
- **Radio OTA** (taken from the app only — the radio bootloader is not in the
  supplied files, so this is untested):
  1. In the app: write `ENTER_OTA` (`B1FCF200`) and reconnect to the bootloader.
  2. Write `53BE6F00`. The reply's byte 5 is the target slot (1 or 2).
  3. Write `DB53DE02` (slot 1) or `212BAD02` (slot 2). OK if `reply[0]` is 4 or 5.
  4. Send an INFO packet. Then, for each notification with `byte[4] = 04`, send
     the DATA packet for chunk `byte[5]`. Stop when `byte[4] = 05, byte[5] = FF`.
  - Packet = `len u16 LE (whole packet) | CRC-16/ARC u16 LE over the rest | cmd | body`.
    INFO: cmd `02`, body = image length u32 + image magic u32 (13 bytes total).
    DATA: cmd `04`, body = chunk index u16 LE + up to 132 image bytes.
  - Implemented as `Ota` and `OBDElevenClient.radio_ota()`.
