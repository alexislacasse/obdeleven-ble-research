"""Adapter-level commands on both firmware generations."""
import pytest

import obdeleven_client as oc

UID = bytes.fromhex("3412dcfe78563412efcdab90")      # the emulators' synthetic MCU ID


def test_ping(run):
    f = run(lambda c: c.ping())
    assert f is not None and f.payload == bytes.fromhex("0500")


@pytest.mark.parametrize("scramble", [True, False], ids=["scrambled", "plain"])
def test_frame_encodings(run, scramble):
    """The firmware accepts both the scrambled and the plain frame form."""
    async def body(c):
        return await c.get_chip_id()
    assert run(body, scramble=scramble) == UID


def test_battery_voltage(run):
    v = run(lambda c: c.get_battery_voltage())
    assert v == pytest.approx(12.6, abs=0.05)


def test_status_and_serial(run):
    async def body(c):
        return await c.get_status(), await c.get_serial()
    status, serial = run(body)
    assert status is not None and serial is not None and len(serial) == 11


def test_unknown_opcode(run, gen):
    async def body(c):
        c.response_timeout = 3
        return await c.request(bytes([0x0A]))
    f = run(body)
    if gen == 3:
        assert f.payload == bytes([0x0A, oc.GEN3_UNKNOWN_OPCODE])
    else:
        assert f is None                     # gen2 ignores unknown opcodes


def test_gen3_versions(run, gen):
    if gen != 3:
        pytest.skip("version strings are a gen3 command")
    v = run(lambda c: c.g3_get_versions())
    assert v == {"application": "1.2.2+Hotfix.Application.Public.Release",
                 "bootloader": "1.0.1"}


def test_radio_control_channel(run):
    """FFE4 magics answered by the virtual radio (port of the radio firmware)."""
    info = run(lambda c: c.radio_info())
    assert info.get("app_version") == (0, 1, 7) and info.get("bank") == 1


def test_radio_at_interface(bench):
    """The AT interface between the MCU and the radio."""
    radio = bench.dev.radio
    assert oc.AT.parse_response(radio.at_command(oc.AT.ping()))[:2] == (None, True)
    assert oc.AT.parse_address(radio.at_command(oc.AT.get_address())) == radio.mac
    assert oc.AT.parse_response(radio.at_command(oc.AT.raw("AT+BAC=1")))[:2] == (None, False)
