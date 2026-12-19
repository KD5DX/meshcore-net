"""The radio adapter.

The converters are fed firmware frames through the meshcore library's own reader, so the
payloads are the ones the library really produces: a channel packet encrypted with the
channel key as the firmware does it, decrypted by the library from the raw-packet log, and
matched to its message. The connection loop runs against a pretend node: it reconnects
after a drop, adds a missing hashtag channel, and notices a node that stopped answering."""

import asyncio
import hashlib
import hmac

import pytest
from Crypto.Cipher import AES
from Crypto.PublicKey import ECC
from Crypto.Signature import eddsa
from meshcore import EventType
from meshcore.events import Event
from meshcore.reader import MessageReader

from meshcore_net import radio as radio_mod
from meshcore_net.checkin import message_id
from meshcore_net.engine import Advert, ChannelMessage, DirectMessage, Emit, Engine, Heard, Send, Tick
from meshcore_net.netconfig import NetConfig, example_json
from meshcore_net.radio import (Radio, RadioSettings, advert, channel_message, contact_advert, direct_message, heard,
                                split_path)

CHANNEL = "#mcarc-test"
SECRET = hashlib.sha256(CHANNEL.encode()).digest()[:16]
BOT = "KD5DX NetBot"
TS = 1_796_693_460  # seconds


class Collect:
    def __init__(self):
        self.events: list[Event] = []

    async def dispatch(self, event):
        self.events.append(event)


def read(*frames: bytes) -> list[Event]:
    """Feed frames to the library's reader, with the net channel loaded in slot 1."""
    async def go():
        c = Collect()
        reader = MessageReader(c)
        reader.decrypt_channels = True
        await reader.handle_rx(bytearray(b"\x12\x01" + CHANNEL.encode().ljust(32, b"\0") + SECRET))  # CHANNEL_INFO
        for f in frames:
            await reader.handle_rx(bytearray(f))
        return [e for e in c.events if e.type != EventType.CHANNEL_INFO]
    return asyncio.run(go())


def channel_packet(text: str, ts: int = TS, path: bytes = b"", hash_size: int = 1, secret: bytes = SECRET) -> bytes:
    """A flooded channel message as it travels: AES-128-ECB with the channel key, a 2-byte
    HMAC, the channel hash, and the path the repeaters wrote."""
    plain = ts.to_bytes(4, "little") + b"\x00" + text.encode()
    plain += b"\0" * (-len(plain) % 16)
    crypted = AES.new(secret, AES.MODE_ECB).encrypt(plain)
    mac = hmac.new(secret, crypted, hashlib.sha256).digest()[:2]
    hops = len(path) // hash_size
    return bytes([0x15, ((hash_size - 1) << 6) | hops]) + path + hashlib.sha256(secret).digest()[:1] + mac + crypted


def log_frame(packet: bytes, snr: float = 6.5, rssi: int = -97) -> bytes:
    return bytes([0x88, int(snr * 4) & 0xFF, rssi & 0xFF]) + packet


def node_key(seed: int) -> ECC.EccKey:
    """A node's Ed25519 identity, the same every run."""
    return ECC.construct(curve="Ed25519", seed=bytes([seed]) * 32)


def public(key: ECC.EccKey) -> bytes:
    return key.public_key().export_key(format="raw")


def advert_packet(key: ECC.EccKey, name: str, kind: int, lat: float | None = None, lon: float | None = None,
                  ts: int = TS) -> bytes:
    """A flooded advert as the firmware makes it (MeshCore ``Mesh::createAdvert``): the node's
    public key, its clock, and its signature over those and the app data that follows."""
    flags = kind | 0x80 | (0x10 if lat is not None else 0)
    app = bytes([flags])
    if lat is not None:
        app += int(lat * 1e6).to_bytes(4, "little", signed=True) + int(lon * 1e6).to_bytes(4, "little", signed=True)
    app += name.encode()
    signed = public(key) + ts.to_bytes(4, "little")
    return bytes([0x11, 0x00]) + signed + eddsa.new(key, "rfc8032").sign(signed + app) + app


# A real advert, as a repeater sent it: the WW7STR/PugetMesh Cougar repeater, from the MeshCore
# packet decoder's tests (github.com/michaelhart/meshcore-decoder, tests/advert.test.ts, MIT).
COUGAR = bytes.fromhex(
    "11007E7662676F7F0850A8A355BAAFBFC1EB7B4174C340442D7D7161C9474A2C94006CE7CF682E58408DD8FCC51906EC"
    "A98EBF94A037886BDADE7ECD09FD92B839491DF3809C9454F5286D1D3370AC31A34593D569E9A042A3B41FD331DFFB7E"
    "18599CE1E60992A076D50238C5B8F85757375354522F50756765744D65736820436F75676172")


# ---- converters, through the library's reader --------------------------------------------------

def test_split_path():
    assert split_path("a5b7c7", 1) == ("a5", "b7", "c7")
    assert split_path("A5F0B712", 2) == ("a5f0", "b712")
    assert split_path("", 1) == ()


def test_a_channel_message_on_the_net_slot():
    frame = b"\x11" + bytes([26]) + b"\0\0" + b"\x01" + bytes([2]) + b"\x00" + TS.to_bytes(4, "little") \
        + b"KJ5HST Terrell: KJ5HST Terrell EL09 #MCARCNET"
    (e,) = read(frame)
    assert channel_message(e.payload, slot=1) == ChannelMessage(
        "KJ5HST Terrell: KJ5HST Terrell EL09 #MCARCNET", TS, hops=2, snr=6.5)
    assert channel_message(e.payload, slot=0) is None
    assert channel_message(e.payload, slot=None) is None


def test_a_direct_message():
    frame = b"\x10" + b"\x18\0\0" + bytes.fromhex("a1b2c3d4e5f6") + b"\xff" + b"\x00" + TS.to_bytes(4, "little") \
        + b"NET DRILL 10"
    (e,) = read(frame)
    assert direct_message(e.payload) == DirectMessage("a1b2c3d4e5f6", "NET DRILL 10", at=TS * 1000)
    signed = b"\x10" + b"\x18\0\0" + bytes.fromhex("a1b2c3d4e5f6") + b"\xff" + b"\x02" + TS.to_bytes(4, "little") \
        + b"\0\0\0\0NET STOP"
    (e,) = read(signed)
    assert direct_message(e.payload) is None


def test_a_heard_copy_is_decrypted_and_matched_to_its_message():
    text = "AI5KC James: AI5KC James EL09oj #MCARCNET"
    (e,) = read(log_frame(channel_packet(text, path=bytes.fromhex("1d565e80"), hash_size=2)))
    h = heard(e.payload, CHANNEL)
    assert h == Heard(msg=message_id(TS, text), hash_size=2, path=("1d56", "5e80"), snr=6.5, rssi=-97)
    assert heard(e.payload, "#mcarc") is None


def test_a_copy_heard_direct_has_an_empty_path():
    (e,) = read(log_frame(channel_packet("GED-1: GN All QNI")))
    assert heard(e.payload, CHANNEL).path == ()


def test_another_channels_packet_is_not_heard():
    other = hashlib.sha256(b"#elsewhere").digest()[:16]
    (e,) = read(log_frame(channel_packet("X: hello", secret=other)))
    assert heard(e.payload, CHANNEL) is None


def test_the_stations_own_message_heard_back_links_to_the_id_it_was_published_under():
    """The engine publishes its message under message_id(sender_ts, "Name: text"); the radio
    sends it with that sender_ts; a repeater's copy, decrypted from the log, must give the same id."""
    occ = {"net_slug": "mesh-net", "title": "MCARC Mesh Net", "date": "2026-12-07", "opens_at": TS * 1000,
           "closes_at": TS * 1000 + 3_600_000, "until_local": "8:31 PM"}
    cfg = NetConfig.parse(example_json([occ], channel=CHANNEL))
    engine = Engine("kd5dx-test", cfg, now=TS * 1000 - 1000, node_name=BOT)
    out = engine.handle(Tick(), TS * 1000)
    send = next(a for a in out if isinstance(a, Send))
    published = send.record  # recorded only once the radio has taken it, so not a separate action
    assert published.type == "net.message"
    assert not any(isinstance(a, Emit) and a.type == "net.message" for a in out)
    (e,) = read(log_frame(channel_packet(f"{BOT}: {send.text}", ts=send.sender_ts, path=b"\xa5")))
    assert heard(e.payload, CHANNEL).msg == published.data["msg"]


def test_adverts_from_the_log_and_from_the_contact_list():
    node = node_key(7)
    key = public(node)
    (e,) = read(log_frame(advert_packet(node, "Big Dog Repeater", 2, 29.355, -99.017)))
    assert advert(e.payload) == Advert(key.hex(), "Big Dog Repeater", "repeater", 29.355, -99.017, TS * 1000)
    (e,) = read(log_frame(advert_packet(node, "KJ5HST T1000", 1)))
    assert advert(e.payload) == Advert(key.hex(), "KJ5HST T1000", "companion", None, None, TS * 1000)
    contact = b"\x03" + key + b"\x02" + b"\x00" + b"\xff" + b"\0" * 64 + b"Lytle".ljust(32, b"\0") \
        + TS.to_bytes(4, "little") + int(29.208e6).to_bytes(4, "little", signed=True) \
        + int(-98.735e6).to_bytes(4, "little", signed=True) + b"\0\0\0\0"
    (e,) = read(contact)
    assert contact_advert(e.payload) == Advert(key.hex(), "Lytle", "repeater", 29.208, -98.735, TS * 1000)
    assert contact_advert({"public_key": key.hex(), "type": 9}) is None


def test_a_real_advert_passes_its_signature_check():
    (e,) = read(log_frame(COUGAR))
    assert advert(e.payload) == Advert("7e7662676f7f0850a8a355baafbfc1eb7b4174c340442d7d7161c9474a2c9400",
                                       "WW7STR/PugetMesh Cougar", "repeater", 47.543968, -122.108616,
                                       1758455660 * 1000)


def flip(packet: bytes, at: int, bit: int) -> bytes:
    damaged = bytearray(packet)
    damaged[at] ^= 1 << bit
    return bytes(damaged)


def test_every_one_bit_damage_to_a_real_advert_is_ignored(caplog):
    # The node's firmware drops an advert whose signature fails, but the raw-packet log the
    # station reads is written before that check. A damaged copy once sent the website
    # "C\x0frcuit Of The Am`'<cas" for "Circuit Of The Americas", under a key that was damaged too.
    caplog.set_level("INFO")
    taken = []
    for at in range(2, len(COUGAR)):  # the advert, not the packet's header or path length
        for bit in range(8):
            for e in read(log_frame(flip(COUGAR, at, bit))):
                if advert(e.payload) is not None:
                    taken.append((at, bit))
    assert taken == []
    assert "fails its signature" in caplog.text


def test_a_damaged_name_position_or_key_is_ignored_and_logged(caplog):
    caplog.set_level("INFO")
    name_at = len(COUGAR) - 3  # in "Cougar"
    for damaged in (flip(COUGAR, name_at, 2),   # "Coucar"
                    flip(COUGAR, 2 + 100 + 3, 4),  # the latitude
                    flip(COUGAR, 2 + 20, 0)):      # the key, past its first 6 bytes
        (e,) = read(log_frame(damaged))
        assert e.payload["payload_typename"] == "ADVERT" and advert(e.payload) is None
    assert "Coucar" in caplog.text and "7e7662676f7f" in caplog.text


def test_an_advert_too_short_to_carry_a_signature_is_ignored():
    (e,) = read(log_frame(COUGAR))
    short = dict(e.payload, pkt_payload=e.payload["pkt_payload"][:99])
    assert advert(short) is None


def test_an_advert_the_log_gives_no_raw_bytes_for_is_taken_unchecked_with_one_warning(caplog, monkeypatch):
    # A meshcore library that stops passing the raw bytes must not silently drop every advert.
    monkeypatch.setattr(radio_mod, "_unchecked_warned", False)
    (e,) = read(log_frame(COUGAR))
    bare = {k: v for k, v in e.payload.items() if k != "pkt_payload"}
    assert advert(bare).name == "WW7STR/PugetMesh Cougar"
    assert advert(bare) is not None
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "signature" in warnings[0].getMessage()


# ---- the connection loop, against a pretend node -------------------------------------------------

class FakeCommands:
    def __init__(self, node):
        self.node = node

    async def send_device_query(self):
        if self.node.answering is not None:  # a node that is slow to answer while connecting
            self.node.asked.set()
            await self.node.answering.wait()
        return Event(EventType.DEVICE_INFO, {"ver": "v1.14.0", "max_channels": 4})

    async def set_time(self, t):
        self.node.calls.append(("set_time", t))
        return Event(EventType.OK, {})

    async def get_channel(self, idx):
        if idx >= len(self.node.channels):
            return Event(EventType.ERROR, {})
        return Event(EventType.CHANNEL_INFO, {"channel_idx": idx, "channel_name": self.node.channels[idx]})

    async def set_channel(self, idx, name):
        self.node.channels[idx] = name
        self.node.calls.append(("set_channel", idx, name))
        return Event(EventType.OK, {})

    async def get_default_flood_scope(self):
        if self.node.scope is False:  # firmware too old to answer
            return Event(EventType.ERROR, {"reason": "timeout"})
        return Event(EventType.DEFAULT_FLOOD_SCOPE, {"scope_name": self.node.scope} if self.node.scope else {})

    async def get_bat(self):
        if self.node.silent:
            return Event(EventType.ERROR, {"reason": "timeout"})
        return Event(EventType.BATTERY, {"level": 4100})

    async def send_chan_msg(self, slot, text, timestamp=None):
        self.node.calls.append(("send", slot, text, timestamp))
        return Event(EventType.OK, {})

    async def send_msg(self, contact, text):
        self.node.calls.append(("dm", contact["public_key"][:12], text))
        return Event(EventType.MSG_SENT, {})


class FakeNode:
    def __init__(self, channels=("Public", "", "#mcarc-test", ""), silent=False, scope=None):
        self.channels = list(channels)
        self.silent = silent
        self.scope = scope
        self.calls: list = []
        self.commands = FakeCommands(self)
        self.subs: dict = {}
        self.self_info = {"name": BOT, "public_key": "ab" * 32}
        self.contacts = {"k": {"public_key": "c79b" + "00" * 30, "type": 2, "adv_name": "Mirage", "adv_lat": 29.95,
                               "adv_lon": -98.62, "last_advert": TS}}
        self.disconnected = False
        self.closing: asyncio.Event | None = None
        self.closing_started = asyncio.Event()
        self.answering: asyncio.Event | None = None
        self.asked = asyncio.Event()

    def subscribe(self, kind, cb):
        self.subs[kind] = cb

    def set_decrypt_channel_logs(self, v):
        self.calls.append(("decrypt", v))

    async def ensure_contacts(self, follow=False):
        return True

    async def start_auto_message_fetching(self):
        self.calls.append(("fetching",))

    def get_contact_by_key_prefix(self, prefix):
        return next((c for c in self.contacts.values() if c["public_key"].startswith(prefix)), None)

    async def disconnect(self):
        if self.closing is not None:  # a node that takes its time to let go
            self.closing_started.set()
            await self.closing.wait()
        self.disconnected = True

    async def drop(self):
        await self.subs[EventType.DISCONNECTED](Event(EventType.DISCONNECTED, {"reason": "ble_disconnect"}))


def station(nodes, channel=CHANNEL, **kw):
    fed = []
    r = Radio(RadioSettings(transport="ble"), fed.append, **kw)
    r.use_channel(channel)
    it = iter(nodes)

    async def fake_open():
        try:
            return next(it)
        except StopIteration:
            raise ConnectionError("no MeshCore node found") from None

    r._open = fake_open
    return r, fed


async def until(cond, timeout=2.0):
    for _ in range(int(timeout / 0.01)):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never became true")


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(radio_mod, "RECONNECT_MIN_S", 0.01)
    monkeypatch.setattr(radio_mod, "WATCHDOG_S", 0.05)


def test_it_finds_the_channel_sets_the_clock_and_feeds_the_contacts():
    async def t():
        node = FakeNode()
        r, fed = station([node])
        task = asyncio.create_task(r.run())
        await until(lambda: r.status.connected)
        assert r.status.channel_slot == 2 and r.status.problem is None and r.status.firmware == "v1.14.0"
        assert r.status.node_name == BOT and r.status.battery_mv == 4100
        assert node.calls[0][0] == "set_time" and ("decrypt", True) in node.calls and ("fetching",) in node.calls
        assert not any(c[0] == "set_channel" for c in node.calls)
        assert [a.name for a in fed] == ["Mirage"]
        assert await r.send_channel("hello", 123) and node.calls[-1] == ("send", 2, "hello", 123)
        task.cancel()
    asyncio.run(t())


@pytest.mark.parametrize("info, here", [
    ({"adv_lat": 29.57, "adv_lon": -98.88}, (29.57, -98.88)),
    ({"adv_lat": 0.0, "adv_lon": 0.0}, None),  # MeshCore's "no position"
    ({}, None),
])
def test_the_radio_says_where_it_is_from_the_nodes_own_settings(info, here):
    async def t():
        node = FakeNode()
        node.self_info = {**node.self_info, **info}
        r, _ = station([node])
        task = asyncio.create_task(r.run())
        await until(lambda: r.status.connected)
        assert r.status.position == here
        task.cancel()
    asyncio.run(t())


def test_a_missing_hashtag_channel_is_added_to_the_first_free_slot():
    async def t():
        node = FakeNode(channels=["Public", "#other", "", ""])
        r, _ = station([node])
        task = asyncio.create_task(r.run())
        await until(lambda: r.status.connected)
        assert r.status.channel_slot == 2 and ("set_channel", 2, CHANNEL) in node.calls
        task.cancel()
    asyncio.run(t())


def test_a_missing_private_channel_is_reported_not_invented():
    async def t():
        node = FakeNode(channels=["Public", "", "", ""])
        r, _ = station([node], channel="Club Private")
        task = asyncio.create_task(r.run())
        await until(lambda: r.status.connected)
        assert r.status.channel_slot is None and "no channel 'Club Private'" in r.status.problem
        assert not await r.send_channel("hello", 1)
        task.cancel()
    asyncio.run(t())


@pytest.mark.parametrize("channels, missing", [(("Public", "", "#mcarc-test", ""), False),
                                               (("Public", "", "", ""), True)])
def test_a_default_scope_saved_on_the_node_is_a_problem(channels, missing):
    async def t():
        node = FakeNode(channels=channels, scope="#sat")
        r, _ = station([node], channel="Club Private" if missing else CHANNEL)
        task = asyncio.create_task(r.run())
        await until(lambda: r.status.connected)
        assert r.status.scope == "#sat"
        assert "scopes every message to the region '#sat'" in r.status.problem
        assert ("no channel 'Club Private'" in r.status.problem) is missing     # both are said
        assert len(r.status.problem) <= 200      # the heartbeat carries 200 characters of it
        task.cancel()
    asyncio.run(t())


@pytest.mark.parametrize("scope", [None, False])  # none saved; firmware too old to say
def test_no_saved_scope_is_no_problem(scope):
    async def t():
        node = FakeNode(scope=scope)
        r, _ = station([node])
        task = asyncio.create_task(r.run())
        await until(lambda: r.status.connected)
        assert r.status.scope is None and r.status.problem is None
        task.cancel()
    asyncio.run(t())


def test_listening_never_adds_a_channel():
    async def t():
        node = FakeNode(channels=["Public", "", "", ""])
        r, _ = station([node], add_channel=False)
        task = asyncio.create_task(r.run())
        await until(lambda: r.status.connected)
        assert r.status.channel_slot is None and not any(c[0] == "set_channel" for c in node.calls)
        task.cancel()
    asyncio.run(t())


def test_a_dropped_link_reconnects_and_failures_keep_retrying():
    async def t():
        first, second = FakeNode(), FakeNode()
        changes = []
        r, _ = station([first, second], on_change=lambda s: changes.append(s.connected))
        task = asyncio.create_task(r.run())
        await until(lambda: r.status.connected)
        await first.drop()
        await until(lambda: r.mc is second and r.status.connected)
        assert first.disconnected and changes.count(False) >= 1
        await second.drop()  # no third node: the loop keeps trying and says why
        await until(lambda: not r.status.connected and "no MeshCore node found" in (r.status.problem or ""))
        assert not task.done()
        task.cancel()
    asyncio.run(t())


def test_a_send_while_the_link_is_closing_is_refused_not_raised():
    """The handle goes only after the status says disconnected, so a send in between (closing
    can take seconds) is refused instead of raising on a handle that is gone."""
    async def t():
        first, second = FakeNode(), FakeNode()
        first.closing = asyncio.Event()
        r, _ = station([first, second])
        task = asyncio.create_task(r.run())
        await until(lambda: r.status.connected)
        assert await r.send_channel("before", 1)
        assert await r.send_dm("c79b00000000", "hello")
        await first.drop()
        await first.closing_started.wait()  # inside _close, before the handle is cleared
        assert not r.status.connected and r.status.problem == "lost the node"
        assert not await r.send_channel("during", 2)
        assert not await r.send_dm("c79b00000000", "during")
        first.closing.set()
        await until(lambda: r.mc is second and r.status.connected)
        assert [c for c in first.calls if c[0] in ("send", "dm")] == [
            ("send", 2, "before", 1), ("dm", "c79b00000000", "hello")]
        task.cancel()
    asyncio.run(t())


def test_nothing_is_sent_while_reconnecting_before_the_channel_is_found_again():
    """While reconnecting, the new handle exists before the channel lookup finishes, and the
    old slot is still on the status: a send then must wait for "connected", not use the slot."""
    async def t():
        first, second = FakeNode(), FakeNode()
        second.answering = asyncio.Event()
        r, _ = station([first, second])
        task = asyncio.create_task(r.run())
        await until(lambda: r.status.connected)
        await first.drop()
        await second.asked.wait()  # the new node is open, and still being set up
        assert r.mc is second and not r.status.connected and r.status.channel_slot == 2
        assert not await r.send_channel("too early", 3)
        second.answering.set()
        await until(lambda: r.status.connected)
        assert [c for c in second.calls if c[0] == "send"] == []
        task.cancel()
    asyncio.run(t())


def test_a_node_that_stops_answering_is_dropped_and_reconnected():
    async def t():
        quiet, fresh = FakeNode(), FakeNode()
        r, _ = station([quiet, fresh])
        task = asyncio.create_task(r.run())
        await until(lambda: r.status.connected)
        quiet.silent = True
        await until(lambda: r.mc is fresh and r.status.connected, timeout=3)
        assert quiet.disconnected
        task.cancel()
    asyncio.run(t())


def test_a_new_channel_from_the_website_reconnects_to_load_it():
    async def t():
        first, second = FakeNode(channels=["Public", "", "#mcarc-test", "#mcarc"]), FakeNode(
            channels=["Public", "", "#mcarc-test", "#mcarc"])
        r, _ = station([first, second])
        task = asyncio.create_task(r.run())
        await until(lambda: r.status.connected and r.status.channel_slot == 2)
        r.use_channel("#mcarc")
        await until(lambda: r.mc is second and r.status.channel_slot == 3)
        task.cancel()
    asyncio.run(t())
