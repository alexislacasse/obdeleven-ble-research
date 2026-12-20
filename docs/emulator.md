# The emulators

The adapter firmware is real machine code for STM32 microcontrollers. To test
the client without hardware, `emu/` runs that code on a simulated CPU and
simulates, in Python, everything around the CPU: the chip's peripherals, the
Bluetooth radio, and a car's control units.

```
 OBDElevenClient ──(bleak-compatible transport)──▶ VirtualRadio ──USART2──▶ firmware on Unicorn
        ▲                       emu/virtual_ble.py                         emu/emu_gen2.py / emu_gen3.py
        │                                                                          │
   your code / tests                                         CAN (CanBus) ◀────────┤
                                                    UdsEcu, Tp20Ecu, Tp16Ecu       │
                                                                                   │
                                                  K-line (KLineWire) ◀─────────────┘
                                                    KLineEcu
```

## Running

```bash
pip install -r requirements.txt
python emu/demo.py --gen 3          # guided tour, prints every exchange
python -m pytest -q tests           # the full suite on both generations
```

From your own code:

```python
import asyncio, sys
sys.path[:0] = [".", "emu"]
from bench import Bench, oc

async def main():
    bench = Bench(gen=2)                 # boots the firmware, builds the simulated car
    client = bench.client()              # a normal OBDElevenClient
    await client.connect()
    await client.isotp_setup(0x7E0, 0x7E8)
    print(await client.uds_request(oc.uds_read_data_by_id(0xF190)))
    await client.disconnect()

asyncio.run(main())
```

## How time works

One `emu.step()` runs 20 000 instructions and then counts as **1 ms** of adapter
time: SysTick fires once per step, timers advance by 1 ms, simulated ECUs see the
clock move. The transport keeps stepping the emulator in the background while the
client waits, so the client's (wall-clock) timeouts must be generous; the bench
client uses 120 s. A K-line connect is ~5 s of adapter time and takes about one
second of real time.

Where the firmware needs sub-millisecond precision, the models compute it from
event timestamps instead of slicing time finer:

- K-line bytes are delivered to the UART at their exact end-of-byte times.
- gen2 measures the K-line sync byte by starting and stopping TIM6 from an EXTI
  interrupt; the emulator raises one EXTI interrupt per step and tells the timer
  the edge's exact time (`event_time_us`), so the measured count is right.
- gen3 timer input captures (K-line sync, CAN bit-rate detection) are computed
  from edge timestamps inside the timer model.

## Files

| File | What it models |
|---|---|
| `cortexm.py` | Cortex-M core services Unicorn lacks: NVIC (enable, pending, priorities, nesting), SysTick, exception entry/return, VTOR, SCB reset. Subclasses supply `periph_read`/`periph_write`/`service` |
| `emu_gen2.py` | STM32F105/107: RCC, flash, USART1-5, DMA1/2, ADC (battery), bxCAN1/2, TIM1-7, GPIO + EXTI (K-line pins), bit-band aliases |
| `emu_gen3.py` | STM32G0B1-class: RCC, flash, PWR, RTC, USARTs, DMA1/2 + DMAMUX, ADC + VREFINT, FDCAN1/2 with message RAM, TIM1 / TIM4, I2C3 + 24C02 EEPROM, IWDG, GPIO (PB5 = BLE link) |
| `timers.py` | STM32 timer (PSC/ARR, output compare, input capture, one-pulse, DMA requests, interrupts) and DMA channel model shared by both chips |
| `virtual_ble.py` | the radio firmware's bridge logic, FFE4 control magics and AT interpreter (ported from the decompiled radio image), plus `EmulatedBleakClient` |
| `vehicle.py` | `CanBus`, `UdsEcu` (ISO-TP + UDS), `Tp20Ecu`, `Tp16Ecu`, `Listener` |
| `virtual_kline.py` | `KLineEcu` (5-baud init, key bytes, KWP2000 server) and `KLineWire` (connects it to timer outputs/inputs, GPIO pins and the UART) |
| `bench.py` | `Bench(gen)`: everything wired together, the way the tests use it |
| `hex2bin.py` | Intel HEX to flat binary (images are built into `build/` automatically) |

## What the models do and don't do

They implement what the firmware observably needs and nothing more: register
bits the firmware polls, interrupts it enables, DMA transfers it sets up. Some
values are fitted rather than known:

- gen2 battery: 0.014036 V per ADC count (read from the firmware's conversion).
- gen3 battery: the firmware's own VREFINT-calibrated conversion is run; the
  input divider (1:22.94 plus a 0.41 V offset) was fitted by sweeping the ADC
  inputs. The emulated reading is within 0.02 V.
- The chip unique ID, serial and EEPROM contents are synthetic.
- The radio model's stack version and bootloader values are placeholders
  (those come from parts of the radio not supplied).

Electrical behaviour, bus arbitration, error frames and real timing jitter are
not modelled. Passing tests mean the client and the firmware agree on the
protocol; they don't prove behaviour on a physical car.

## Extending

When the firmware hangs in the emulator it is almost always polling a register
the model doesn't set:

1. Run a few hundred steps and look at the most frequent `emu.pc()` values.
2. Find that loop in the decompiled code and the register it reads.
3. Model that bit in `periph_read` (or a `service()` update), keeping the change
   as narrow as the firmware's need.

Keep simulated ECU data obviously fake, and add a test in `tests/` for any new
behaviour, run on both generations where it applies.
