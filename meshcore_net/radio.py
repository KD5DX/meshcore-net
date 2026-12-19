"""The radio adapter: the station's MeshCore node, through the community's library
(``meshcore`` on PyPI, meshcore_py).

Two parts:

- **Converters** (pure, tested without a radio): the library's event payloads become the
  engine's inputs. A channel message, a copy of a channel packet from the node's raw-packet
  log (decrypted with the channel key, which is how a message's path is known), a direct
  message, and an advert.
- **``Radio``**, which keeps a connection to the node **forever**. The library's own
  reconnect gives up after a few tries, so it is switched off and this loop reconnects
  instead, with backoff, for as long as the station runs. On every connect it sets the
  node's clock (when the computer's clock is synchronised), finds the net channel by name
  (adding a ``#hashtag`` channel to a free slot if the node lacks it: a hashtag channel's
  key comes from its name, so adding it shares nothing), turns on decryption of the
  raw-packet log, feeds the node's contacts to the engine as adverts, and starts fetching
  messages. A battery query every minute doubles as a watchdog: a link that has died
  without saying so (it happens over Bluetooth) is dropped and reconnected.

The node serves one connection at a time. Over Bluetooth that means the phone app must be
disconnected from it while the station runs.
"""

from __future__ import annotations

import asyncio
import glob
import logging
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from Crypto.Signature import eddsa

from .aio import wait_event
from .checkin import has_position, message_id
from .engine import Advert, ChannelMessage, DirectMessage, Heard, Input

log = logging.getLogger("meshcorenet.radio")

TRANSPORTS = ("usb", "ble", "tcp")
NODE_TYPES = {1: "companion", 2: "repeater", 3: "room", 4: "sensor"}
PLAIN_TEXT = 0  # txt_type: 0 plain text, 1 CLI data, 2 signed plain text
NO_PATH = 255  # path_len for a message that came direct
COMMAND_TIMEOUT_S = 10
WATCHDOG_S = 60
RECONNECT_MIN_S = 2
RECONNECT_MAX_S = 60
DEFAULT_CHANNEL_SLOTS = 8

SERIAL_PATTERNS = {
    "darwin": ["/dev/cu.usbmodem*", "/dev/cu.usbserial*", "/dev/cu.SLAB_USBtoUART*", "/dev/cu.wchusbserial*"],
    "linux": ["/dev/ttyACM*", "/dev/ttyUSB*"],
}


class RadioError(Exception):
    pass


# ---- converters (pure) ------------------------------------------------------------------------

def split_path(path_hex: str, hash_size: int) -> tuple[str, ...]:
    """A packet's path as hop hashes of ``hash_size`` bytes each."""
    step = 2 * hash_size
    path_hex = (path_hex or "").lower()
    return tuple(path_hex[i:i + step] for i in range(0, len(path_hex) - step + 1, step))


def channel_message(p: dict, slot: int | None) -> ChannelMessage | None:
    """``CHANNEL_MSG_RECV``: a message on the net channel's slot, as ``Name: body``."""
    if slot is None or p.get("channel_idx") != slot or p.get("txt_type", PLAIN_TEXT) != PLAIN_TEXT:
        return None
    ts = p.get("sender_timestamp")
    text = (p.get("text") or "").rstrip("\x00")
    if ts is None or not text:
        return None
    hops = p.get("path_len")
    return ChannelMessage(text=text, sender_ts=int(ts), hops=None if hops in (None, NO_PATH) else int(hops),
                          snr=p.get("SNR"))


def heard(p: dict, channel_name: str) -> Heard | None:
    """``RX_LOG_DATA``: one copy of a packet the node heard. Only a channel message on the
    net channel that the library could decrypt counts: its decrypted text and timestamp give
    the message's id, which is how the copy is matched to its message."""
    if p.get("payload_typename") != "GRP_TXT" or not channel_name or p.get("chan_name") != channel_name:
        return None
    text, ts = p.get("message"), p.get("sender_timestamp")
    size = p.get("path_hash_size")
    if not text or ts is None or size not in (1, 2, 3) or p.get("txt_type", PLAIN_TEXT) != PLAIN_TEXT:
        return None
    path = split_path(p.get("path") or "", size)
    if len(path) != (p.get("path_len") or 0):
        return None
    return Heard(msg=message_id(int(ts), text), hash_size=size, path=path, snr=p.get("snr"), rssi=p.get("rssi"))


def direct_message(p: dict) -> DirectMessage | None:
    """``CONTACT_MSG_RECV``: a direct message, plain text only. It is not a command (contract
    1.3): the engine points its sender to the channel."""
    if p.get("txt_type", PLAIN_TEXT) != PLAIN_TEXT or not p.get("pubkey_prefix"):
        return None
    ts = p.get("sender_timestamp")
    return DirectMessage(key=p["pubkey_prefix"].lower(), text=(p.get("text") or "").rstrip("\x00").strip(),
                         at=int(ts) * 1000 if isinstance(ts, int) and not isinstance(ts, bool) else None)


def _advert(key: str | None, name: str | None, kind: int | None, lat, lon, ts_s) -> Advert | None:
    if not key or kind not in NODE_TYPES:
        return None
    return Advert(key=key.lower(), name=name or "", type=NODE_TYPES[kind], lat=lat, lon=lon,
                  advert_at=int(ts_s) * 1000 if ts_s else None)


# An advert's payload is the node's public key (32 bytes), its clock (4), its signature (64), then
# the app data: flags, position and name. The signature covers all but itself (MeshCore
# ``Mesh::createAdvert``).
ADVERT_APP_DATA_AT = 32 + 4 + 64
_unchecked_warned = False


def signed(raw: bytes) -> bool:
    """Whether an advert's payload carries its node's signature over what it says, as the
    node's firmware checks it before it believes one. A payload too short to hold one fails
    too: its key or signature comes out short, and the check refuses it."""
    key, clock, signature, app = raw[:32], raw[32:36], raw[36:ADVERT_APP_DATA_AT], raw[ADVERT_APP_DATA_AT:]
    try:
        eddsa.new(eddsa.import_public_key(key), "rfc8032").verify(key + clock + app, signature)
    except ValueError:  # a damaged key that is no point on the curve, or a signature that fails
        return False
    return True


def advert(p: dict) -> Advert | None:
    """``RX_LOG_DATA`` carrying an advert: a node announcing itself (repeaters every few
    hours, members when they send one). The log is written before the firmware checks the
    advert's signature, so a damaged copy reaches it too, with its name, position and key
    garbled together; one whose signature fails is ignored."""
    global _unchecked_warned
    if p.get("payload_typename") != "ADVERT":
        return None
    raw = p.get("pkt_payload")
    if isinstance(raw, (bytes, bytearray)):
        if not signed(bytes(raw)):
            log.info("radio: ignored an advert that fails its signature (key %s, name %r): a damaged copy",
                     (p.get("adv_key") or "?")[:12], p.get("adv_name"))
            return None
    elif not _unchecked_warned:
        _unchecked_warned = True
        log.warning("radio: the meshcore library gave no raw bytes for an advert, so its signature "
                    "cannot be checked; adverts are taken unchecked")
    return _advert(p.get("adv_key"), p.get("adv_name"), p.get("adv_type"), p.get("adv_lat"), p.get("adv_lon"),
                   p.get("adv_timestamp"))


def contact_advert(c: dict) -> Advert | None:
    """A node from the node's own contact list, which it built from adverts it heard before
    the station started."""
    return _advert(c.get("public_key"), c.get("adv_name"), c.get("type"), c.get("adv_lat"), c.get("adv_lon"),
                   c.get("last_advert"))


def find_serial_ports() -> list[str]:
    ports: list[str] = []
    for pattern in SERIAL_PATTERNS.get(sys.platform, SERIAL_PATTERNS["linux"]):
        ports += sorted(glob.glob(pattern))
    return ports


# ---- the connection ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RadioSettings:
    transport: str = "usb"
    port: str = "auto"  # usb: a serial device, or "auto"
    address: str = ""  # ble: the node's name ("MeshCore-...") or address; empty finds the first MeshCore node
    pin: str = ""  # ble: the pairing PIN, if the node asks for one
    host: str = ""  # tcp
    tcp_port: int = 5000

    def __post_init__(self):
        if self.transport not in TRANSPORTS:
            raise ValueError(f"radio transport must be one of {', '.join(TRANSPORTS)}, not {self.transport!r}")

    def hint(self) -> str:
        """The usual reason a connection fails, in words a volunteer can act on."""
        if self.transport == "ble":
            return ("A node stops advertising over Bluetooth while a phone or another program is connected to it: "
                    "disconnect it there. Check it is switched on and in range.")
        if self.transport == "usb":
            return ("Check the USB cable, that the node runs USB companion firmware, and that no other program "
                    "(the MeshCore app, another station) has the port open.")
        return f"Check the node is on and reachable at {self.host}:{self.tcp_port}, and that nothing else is connected."


@dataclass
class RadioStatus:
    connected: bool = False
    transport: str = ""
    firmware: str | None = None
    battery_mv: int | None = None
    node_name: str | None = None
    node_key: str | None = None
    channel_slot: int | None = None
    problem: str | None = None  # why it is not connected, or why the net cannot run
    scope: str | None = None  # a default flood scope (region) saved on the node: see scope_problem
    # Whether the node's own advert carries its position (its location setting, adv_loc_policy):
    # True, anyone on the mesh can place the station on a map; None, the node did not say.
    advert_position: bool | None = None
    # Where the node is, from its own settings (whether or not its advert shares it): a path from a
    # sender with no position is measured back from here (paths.resolve). None when it has none.
    position: tuple[float, float] | None = None
    changes: int = field(default=0, repr=False)


def own_position(self_info: dict) -> tuple[float, float] | None:
    """Where the node says it is (its SELF_INFO), or None: MeshCore writes "no position" as 0, 0."""
    lat, lon = self_info.get("adv_lat"), self_info.get("adv_lon")
    return (lat, lon) if has_position(lat, lon) else None


def scope_problem(scope: str | None) -> str | None:
    """What a default scope saved on the node means for the net, or None when there is none.

    A node with a saved default scope (companion firmware 1.15 and later, set from the app)
    scopes every message it floods to that region, the net's included. Every repeater on
    firmware 1.10 or later that does not have the region drops those messages without telling
    anyone, so the net can go unheard while the station reports each send as taken. Repeaters
    forward unscoped messages by default, which is why the station never scopes its own."""
    if not scope:
        return None
    return (f"the node scopes every message to the region {scope!r}, and repeaters without that region drop "
            "them: clear its default scope in the MeshCore app")


class Radio:
    def __init__(self, settings: RadioSettings, deliver: Callable[[Input], None], *,
                 clock_synced: Callable[[], bool] = lambda: True, add_channel: bool = True,
                 on_change: Callable[[RadioStatus], None] = lambda s: None):
        self.settings = settings
        self.deliver = deliver
        self.clock_synced = clock_synced
        self.add_channel = add_channel
        self.on_change = on_change
        self.channel_name = ""
        self.status = RadioStatus(transport=settings.transport)
        self.mc = None
        self._lost = asyncio.Event()

    # ---- what the runner calls ----------------------------------------------------------------

    def use_channel(self, name: str) -> None:
        """The net channel, from the website's config. A change while connected reconnects,
        which finds the new channel."""
        if name != self.channel_name:
            changed_while_up = bool(self.channel_name) and self.status.connected
            self.channel_name = name
            if changed_while_up:
                log.info("the net channel is now %s: reconnecting to the node to load it", name)
                self._lost.set()

    async def send_channel(self, text: str, sender_ts: int) -> bool:
        from meshcore import EventType

        mc = self.mc  # once: the link can drop, and the handle go, while this waits
        if mc is None or not self.status.connected or self.status.channel_slot is None:
            return False
        ev = await mc.commands.send_chan_msg(self.status.channel_slot, text, timestamp=sender_ts)
        if ev.type == EventType.ERROR:
            log.error("channel send failed: %s", ev.payload)
            return False
        return True

    async def send_advert(self) -> bool:
        """The node's own advert as a flood: its name and key (and its position, if its location
        setting shares it) to every node a repeater reaches."""
        from meshcore import EventType

        mc = self.mc
        if mc is None or not self.status.connected:
            return False
        ev = await mc.commands.send_advert(flood=True)
        if ev.type == EventType.ERROR:
            log.error("advert failed: %s", ev.payload)
            return False
        return True

    async def send_dm(self, key: str, text: str) -> bool:
        from meshcore import EventType

        mc = self.mc  # once: ensure_contacts waits, and the link can drop meanwhile
        if mc is None or not self.status.connected:
            return False
        contact = mc.get_contact_by_key_prefix(key)
        if contact is None:
            await mc.ensure_contacts(follow=True)
            contact = mc.get_contact_by_key_prefix(key)
        if contact is None:
            log.warning("cannot reply to %s: it is not in the node's contacts (has it sent an advert?)", key)
            return False
        ev = await mc.commands.send_msg(contact, text)
        if ev.type == EventType.ERROR:
            log.error("direct message to %s failed: %s", key, ev.payload)
            return False
        return True

    async def run(self) -> None:
        """Connect, serve until the link drops, and connect again, forever."""
        wait = RECONNECT_MIN_S
        while True:
            try:
                await self._connect()
                wait = RECONNECT_MIN_S
                await self._serve()
            except asyncio.CancelledError:
                if self.status.connected:
                    self._set(connected=False, problem="stopped")
                await self._close()
                raise
            except Exception as e:  # noqa: BLE001  (the library raises ConnectionError, OSError, bleak errors...)
                self._set(connected=False, problem=f"{e}. {self.settings.hint()}")
                log.warning("radio: %s", self.status.problem)
            # Disconnected first, then the handle: closing can take seconds, and a send that
            # still saw "connected" would use a handle that is gone.
            if self.status.connected:
                self._set(connected=False, problem="lost the node")
                log.warning("radio: lost the node; reconnecting")
            await self._close()
            await asyncio.sleep(wait)
            wait = min(RECONNECT_MAX_S, wait * 2)

    # ---- inside ---------------------------------------------------------------------------------

    def _set(self, **changes) -> None:
        for k, v in changes.items():
            setattr(self.status, k, v)
        self.status.changes += 1
        self.on_change(self.status)

    async def _open(self):
        from meshcore import MeshCore

        s = self.settings
        kw = {"default_timeout": COMMAND_TIMEOUT_S, "auto_reconnect": False}
        if s.transport == "usb":
            port = s.port
            if not port or port == "auto":
                ports = find_serial_ports()
                if not ports:
                    raise RadioError("no USB serial device found")
                port = ports[0]
            mc = await MeshCore.create_serial(port, 115200, **kw)
        elif s.transport == "ble":
            mc = await MeshCore.create_ble(s.address or None, pin=s.pin or None, **kw)
        else:
            mc = await MeshCore.create_tcp(s.host, s.tcp_port, **kw)
        if mc is None:
            raise RadioError("the node did not answer")
        return mc

    async def _connect(self) -> None:
        from meshcore import EventType

        self._lost = asyncio.Event()
        self.mc = mc = await self._open()

        async def on_disconnected(event):
            if (event.payload or {}).get("reason") != "manual_disconnect":
                self._lost.set()

        mc.subscribe(EventType.DISCONNECTED, on_disconnected)
        info = await mc.commands.send_device_query()
        dev = info.payload if info.type == EventType.DEVICE_INFO else {}
        firmware = dev.get("ver") or dev.get("fw_build") or None
        si = mc.self_info or {}
        if self.clock_synced():
            await mc.commands.set_time(int(time.time()))
        else:
            log.warning("radio: the computer's clock is not synchronised; the node's clock was left alone")
        slot = await self._find_channel(mc, dev.get("max_channels") or DEFAULT_CHANNEL_SLOTS)
        mc.set_decrypt_channel_logs(True)

        async def on_channel(event):
            self._feed(channel_message(event.payload, self.status.channel_slot))

        async def on_direct(event):
            self._feed(direct_message(event.payload))

        async def on_log(event):
            self._feed(heard(event.payload, self.channel_name) or advert(event.payload))

        mc.subscribe(EventType.CHANNEL_MSG_RECV, on_channel)
        mc.subscribe(EventType.CONTACT_MSG_RECV, on_direct)
        mc.subscribe(EventType.RX_LOG_DATA, on_log)
        await mc.ensure_contacts()
        for c in list((mc.contacts or {}).values()):
            self._feed(contact_advert(c))
        await mc.start_auto_message_fetching()
        missing = None if slot is not None else (
            f"the node has no channel {self.channel_name!r}" if self.channel_name else "no net channel yet")
        scope = await self._saved_scope(mc)
        problem = "; ".join(p for p in (missing, scope_problem(scope)) if p) or None
        policy = si.get("adv_loc_policy")
        self._set(connected=True, firmware=firmware, node_name=si.get("name") or None,
                  node_key=si.get("public_key") or None, channel_slot=slot, problem=problem, scope=scope,
                  battery_mv=await self._battery(), advert_position=None if policy is None else policy != 0,
                  position=own_position(si))
        log.info("radio: connected to %r over %s (firmware %s), net channel %s in slot %s",
                 self.status.node_name, self.settings.transport, firmware, self.channel_name or "-", slot)
        if missing:
            log.error("radio: %s; the station cannot run a net until it has one", missing)
        if scope:
            log.error("radio: %s", scope_problem(scope))

    async def _saved_scope(self, mc) -> str | None:
        """The default flood scope saved on the node, or None. A node whose firmware is older
        than the question (before 1.15) has none to save, and does not answer it."""
        from meshcore import EventType

        ask = getattr(mc.commands, "get_default_flood_scope", None)
        if ask is None:
            return None
        try:
            ev = await ask()
        except Exception as e:  # noqa: BLE001  (a question an older node cannot answer must not stop the connect)
            log.debug("radio: the node did not say whether it has a default scope: %s", e)
            return None
        if ev.type != EventType.DEFAULT_FLOOD_SCOPE:
            return None
        return (ev.payload or {}).get("scope_name") or None

    async def _find_channel(self, mc, slots: int) -> int | None:
        """The slot holding the net channel. Reading every slot also gives the library each
        channel's key, which it needs to decrypt the raw-packet log."""
        from meshcore import EventType

        found = empty = None
        for idx in range(slots):
            ev = await mc.commands.get_channel(idx)
            if ev.type == EventType.ERROR:
                break
            name = ev.payload.get("channel_name", "")
            if name and name == self.channel_name and found is None:
                found = idx
            if not name and empty is None:
                empty = idx
        if found is not None or not self.channel_name.startswith("#") or not self.add_channel:
            return found
        if empty is None:
            log.error("radio: the node has no free channel slot for %s", self.channel_name)
            return None
        ev = await mc.commands.set_channel(empty, self.channel_name)
        if ev.type == EventType.ERROR:
            log.error("radio: could not add %s to the node: %s", self.channel_name, ev.payload)
            return None
        await mc.commands.get_channel(empty)
        log.warning("radio: added the hashtag channel %s to the node, in slot %d", self.channel_name, empty)
        return empty

    async def _battery(self) -> int | None:
        from meshcore import EventType

        ev = await self.mc.commands.get_bat()
        return ev.payload.get("level") if ev.type == EventType.BATTERY else None

    async def _serve(self) -> None:
        """Wait for the link to drop. A battery query every minute keeps the status fresh and
        notices a link that died silently."""
        misses = 0
        while not self._lost.is_set():
            if await wait_event(self._lost, WATCHDOG_S):
                return
            mv = await self._battery()
            if mv is None:
                misses += 1
                if misses >= 2:
                    log.warning("radio: the node stopped answering")
                    return
            else:
                misses = 0
                if mv != self.status.battery_mv:
                    self._set(battery_mv=mv)

    async def _close(self) -> None:
        mc, self.mc = self.mc, None
        if mc is not None:
            try:
                await asyncio.wait_for(mc.disconnect(), COMMAND_TIMEOUT_S)
            except Exception:  # noqa: BLE001
                log.debug("error while disconnecting", exc_info=True)

    def _feed(self, inp: Input | None) -> None:
        if inp is not None:
            self.deliver(inp)
