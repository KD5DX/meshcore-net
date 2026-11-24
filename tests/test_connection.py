import asyncio

import pytest

import netbot.runner as runner
from netbot.config import RadioConfig
from netbot.models import Say
from netbot.radio import MeshCoreRadio, RadioError
from netbot.runner import Transmitter, connect_radio


class FlakyRadio:
    """Fails to connect `failures` times (like a node held by a phone), then works."""

    def __init__(self, failures):
        self.failures, self.attempts, self.connected, self.status = failures, 0, False, ""
        self.sent = []

    async def connect(self):
        self.attempts += 1
        if self.attempts <= self.failures:
            raise RadioError("MeshCore-K0NET isn't advertising.")
        self.connected = True

    async def send_channel(self, idx, text):
        self.sent.append(text)
        return True


def test_waits_for_the_node_then_connects(monkeypatch):
    monkeypatch.setattr(runner, "RETRY_SECONDS", 0)
    r = FlakyRadio(failures=3)
    asyncio.run(connect_radio(r, wait=True))
    assert r.attempts == 4 and r.connected and r.status == "connected"


def test_no_wait_fails_fast_with_the_reason():
    r = FlakyRadio(failures=1)
    with pytest.raises(RadioError, match="isn't advertising"):
        asyncio.run(connect_radio(r, wait=False))
    assert r.attempts == 1


def test_transmitter_holds_messages_until_the_radio_is_back():
    async def go():
        r = FlakyRadio(failures=0)
        tx = Transmitter(r, 0, gap=0)
        tx.start()
        tx.put(Say("ACK: K0ABC"))
        await asyncio.sleep(0.3)
        assert r.sent == []  # held while offline
        r.connected = True
        await tx.drain(timeout=5)
        assert r.sent == ["ACK: K0ABC"]
        await tx.stop()

    asyncio.run(go())


def test_transmitter_drops_messages_that_waited_too_long(monkeypatch):
    monkeypatch.setattr(runner, "MAX_QUEUE_AGE", 0.2)

    async def go():
        r = FlakyRadio(failures=0)
        tx = Transmitter(r, 0, gap=0)
        tx.start()
        tx.put(Say("stale ACK"))
        await tx.drain(timeout=5)
        r.connected = True
        tx.put(Say("fresh"))
        await tx.drain(timeout=5)
        assert r.sent == ["fresh"]
        await tx.stop()

    asyncio.run(go())


def test_ble_failure_explains_that_another_device_may_hold_the_node(monkeypatch):
    import meshcore

    async def refuse(*a, **k):
        raise ConnectionError("Failed to connect to device")

    monkeypatch.setattr(meshcore.MeshCore, "create_ble", refuse)
    radio = MeshCoreRadio(RadioConfig(transport="ble", ble_address="K0NET"))
    with pytest.raises(RadioError) as e:
        asyncio.run(radio.connect())
    msg = str(e.value)
    assert "MeshCore-K0NET isn't advertising" in msg and "phone or another app" in msg
    assert not radio.connected
