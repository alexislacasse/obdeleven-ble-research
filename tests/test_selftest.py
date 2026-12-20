"""The client's offline self-test (frame codec, builders, parsers)."""
import obdeleven_client as oc


def test_client_selftest():
    oc._selftest()
