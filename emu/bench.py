"""
bench.py — a complete virtual test bench: emulated adapter firmware (gen2 or
gen3) + virtual BLE radio + simulated vehicle.

    bench = Bench(gen=3)
    client = bench.client()          # an OBDElevenClient wired to the emulator
    await client.connect()

The simulated vehicle has, on the CAN bus (500 kbit/s):
  * bench.uds      UDS engine ECU, ISO-TP 0x7E0 -> 0x7E8
  * bench.tp20     VW TP2.0 ECU, logical address 0x01
  * bench.tp16     VW TP1.6 ECU, logical address 0x02
  * bench.listener records every frame the adapter transmits
and on the K-line:
  * bench.kline    KWP2000 ECU, 5-baud address 0x01 (key bytes E9 8F)

`bench.can_inject(id, data)` puts an arbitrary frame on the bus and
`bench.set_can_line_bitrate(rate)` makes CAN traffic visible to the gen3
bit-rate detector (session type 7).
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [HERE, ROOT]

import obdeleven_client as oc                                   # noqa: E402
from vehicle import CanBus, Listener, Tp16Ecu, Tp20Ecu, UdsEcu   # noqa: E402
from virtual_ble import EmulatedBleakClient, EmulatedDevice      # noqa: E402
from virtual_kline import KLineEcu, KLineWire                    # noqa: E402

HEX_FILES = {
    2: os.path.join(ROOT, "firmware", "gen2", "OBDeleven_2nd_gen_App_FW_V29_RC1_Beta_Internal.hex"),
    3: os.path.join(ROOT, "firmware", "gen3", "ThirdGen-Application_Release_1.2.2_Hotfix_Public.hex"),
}
BUILD = os.path.join(ROOT, "build")
UART4 = 0x40004C00
GPIOC = 0x40011000
TIM1 = 0x40012C00


def image_path(gen: int) -> str:
    """Flat firmware image for `gen`: $OBD_FW_GEN2 / $OBD_FW_GEN3 if set, else
    build/genN.bin, converted from the .hex in firmware/ on first use."""
    env = os.environ.get(f"OBD_FW_GEN{gen}")
    if env:
        return env
    out = os.path.join(BUILD, f"gen{gen}.bin")
    if not os.path.exists(out) or os.path.getmtime(out) < os.path.getmtime(HEX_FILES[gen]):
        from hex2bin import convert
        os.makedirs(BUILD, exist_ok=True)
        convert(HEX_FILES[gen], out)
    return out


class Bench:
    def __init__(self, gen: int = 2, image: str | None = None, boot_steps: int = 1500):
        self.gen = gen
        self.dev = EmulatedDevice(image or image_path(gen), gen=gen, boot_steps=boot_steps)
        emu = self.emu = self.dev.emu
        self.bus = CanBus(emu)
        self.uds = self.bus.add(UdsEcu())
        self.tp20 = self.bus.add(Tp20Ecu(address=0x01))
        self.tp16 = self.bus.add(Tp16Ecu(address=0x02))
        self.listener = self.bus.add(Listener())
        self.kline = KLineEcu(address=0x01)
        if gen == 3:
            # TIM1 drives the 5-baud address and times the sync byte; USART4 at 10400 baud
            self.wire = KLineWire(emu, self.kline, UART4, emu.timers[TIM1],
                                  uart_enabled=lambda: emu.regs[UART4] & 5 == 5)
        else:
            # PC10 = K-line TX (bit-banged address, then UART4 TX), PC11 = RX
            # (EXTI11 + TIM6 time the sync byte, then UART4 RX)
            self.kline.drive = lambda t, lv: emu.drive_pin(t, GPIOC, 11, lv)
            emu.on_pin = (lambda t, port, pin, lv:
                          self.kline.on_line(t, lv) if (port, pin) == (GPIOC, 10) else None)
            self.wire = KLineWire(emu, self.kline, UART4,
                                  uart_enabled=lambda: emu.regs[UART4 + 0x0C] & 0x2004 == 0x2004)
        self.dev.hooks.append(self.wire.tick)

    def client(self, response_timeout: float = 120.0, scramble: bool = True) -> oc.OBDElevenClient:
        return oc.OBDElevenClient("emulated", scramble=scramble, response_timeout=response_timeout,
                                  transport_factory=lambda _a: EmulatedBleakClient(self.dev))

    def can_inject(self, can_id: int, data: bytes, extended: bool = False):
        self.bus.send(can_id, data, extended)

    def set_can_line_bitrate(self, rate: int | None):
        self.emu.can_line_bitrate = rate
