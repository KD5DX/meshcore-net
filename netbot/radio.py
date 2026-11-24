"""Talking to a MeshCore companion radio through the `meshcore` Python library.

The bot needs its own companion node (USB, BLE or WiFi firmware). Besides normal messages it
turns on RX logging, so for each check-in we get the packet's path: the list of repeaters
it went through. Everyone else just uses their normal app.
"""

from __future__ import annotations

import asyncio
import glob
import logging
import sys
import time

from .config import RadioConfig
from .models import ChannelMsg, DirectMsg, Node, RadioStatus, Reception, SelfInfo
from .parse import msg_hash, split_path, split_sender

log = logging.getLogger("netbot.radio")

SERIAL_PATTERNS = {
    "darwin": ["/dev/cu.usbmodem*", "/dev/cu.usbserial*", "/dev/cu.SLAB_USBtoUART*", "/dev/cu.wchusbserial*"],
    "linux": ["/dev/ttyACM*", "/dev/ttyUSB*"],
}


class RadioError(Exception):
    pass


def find_serial_ports() -> list[str]:
    patterns = SERIAL_PATTERNS.get(sys.platform, SERIAL_PATTERNS["linux"])
    ports: list[str] = []
    for p in patterns:
        ports += sorted(glob.glob(p))
    return ports


def resolve_serial_port(port: str) -> str:
    if port and port != "auto":
        return port
    ports = find_serial_ports()
    if not ports:
        raise RadioError("No USB serial device found. Plug in the bot's MeshCore node or set [radio] port.")
    if len(ports) > 1:
        log.warning("Several serial ports found %s; using %s (set [radio] port to choose)", ports, ports[0])
    return ports[0]


def _latlon(lat, lon) -> tuple[float | None, float | None]:
    if lat in (None, 0, 0.0) and lon in (None, 0, 0.0):
        return None, None
    return lat, lon


def reception_from_log(p: dict, channel_name: str, observer: str = "local") -> Reception | None:
    """Turn a decoded RX-log / observer packet into a Reception, if it is a message on our channel."""
    if p.get("payload_typename") != "GRP_TXT" or "msg_hash" not in p or p.get("msg_hash") is None:
        return None
    if channel_name and p.get("chan_name") != channel_name:
        return None
    sender, _ = split_sender(p.get("message") or "")
    hops = int(p.get("path_len") or 0)
    return Reception(
        msg_hash=p["msg_hash"], sender=sender, received_at=float(p.get("recv_time") or time.time()),
        path=split_path(p.get("path") or "", hops), observer=observer, snr=p.get("snr"), rssi=p.get("rssi"),
    )


def node_from_advert(p: dict) -> Node | None:
    if p.get("payload_typename") != "ADVERT" or not p.get("adv_key"):
        return None
    lat, lon = _latlon(p.get("adv_lat"), p.get("adv_lon"))
    return Node(public_key=p["adv_key"], name=p.get("adv_name", ""), type=int(p.get("adv_type") or 0),
                lat=lat, lon=lon, last_seen=float(p.get("recv_time") or time.time()))


class MeshCoreRadio:
    def __init__(self, cfg: RadioConfig):
        self.cfg = cfg
        self.events: asyncio.Queue = asyncio.Queue()
        self.mc = None
        self.info = SelfInfo()
        self.channel_name = ""
        self.status = "not connected"

    @property
    def connected(self) -> bool:
        return bool(self.mc is not None and self.mc.is_connected)

    def hint(self) -> str:
        """The usual reasons a connection fails, in words a net control operator can act on."""
        c = self.cfg
        if c.transport == "ble":
            who = f"MeshCore-{c.ble_address}" if c.ble_address and ":" not in c.ble_address else "The node"
            return (f"{who} isn't advertising. A node stops advertising while a phone or another app is "
                    "connected to it: disconnect it there (or turn off that phone's Bluetooth). Also check "
                    "that it is switched on and in range.")
        if c.transport == "serial":
            return ("Check the USB cable, that the node runs USB companion firmware, and that no other "
                    "program (the MeshCore app, another netbot) has the port open.")
        return f"Check the node is on and reachable at {c.host}:{c.tcp_port}, and that no other client is connected."

    async def _open(self, reconnect: bool) -> None:
        try:
            from meshcore import MeshCore
        except ImportError as e:  # pragma: no cover
            raise RadioError("The 'meshcore' package is not installed (pip install meshcore)") from e
        c = self.cfg
        if c.transport not in ("serial", "ble", "tcp"):
            raise RadioError(f"transport {c.transport!r} needs a real radio (serial, ble or tcp)")
        retry = {"auto_reconnect": reconnect, "max_reconnect_attempts": 10}
        try:
            if c.transport == "serial":
                port = resolve_serial_port(c.port)
                log.info("Connecting to %s", port)
                self.mc = await MeshCore.create_serial(port, c.baud, **retry)
            elif c.transport == "ble":
                self.mc = await MeshCore.create_ble(c.ble_address or None, pin=c.ble_pin or None, **retry)
            else:
                self.mc = await MeshCore.create_tcp(c.host, c.tcp_port, **retry)
        except RadioError:
            raise
        except Exception as e:  # noqa: BLE001  (the library raises plain ConnectionError, OSError, bleak errors)
            self.mc = None
            raise RadioError(f"Could not connect ({e}). {self.hint()}") from e
        if self.mc is None:
            raise RadioError(f"No response from the node. {self.hint()}")

    async def connect(self) -> None:
        """Connect (or reconnect from scratch). Raises RadioError with an actionable message."""
        from meshcore import EventType

        if self.mc is not None:
            await self.close()
            self.mc = None
        await self._open(reconnect=True)
        c = self.cfg
        si = self.mc.self_info or {}
        lat, lon = _latlon(si.get("adv_lat"), si.get("adv_lon"))
        self.info = SelfInfo(name=si.get("name", ""), public_key=si.get("public_key", ""), lat=lat, lon=lon, extra=si)

        ch = await self.mc.commands.get_channel(c.channel_idx)
        if ch.type == EventType.ERROR:
            raise RadioError(f"Could not read channel slot {c.channel_idx} on the node")
        self.channel_name = ch.payload.get("channel_name", "")
        self.channel_secret = ch.payload.get("channel_secret", b"")  # for ObserverDecoder
        if not self.channel_name:
            raise RadioError(f"Channel slot {c.channel_idx} is empty. Run `netbot info` to see the node's channels.")
        log.info("Node '%s', net channel %d = '%s'", self.info.name, c.channel_idx, self.channel_name)

        # Loading the channel (above) gives the library its key; this lets it decrypt RX-log
        # copies of channel packets so we can see each message's path.
        self.mc.set_decrypt_channel_logs(True)
        self.mc.subscribe(EventType.CHANNEL_MSG_RECV, self._on_channel)
        self.mc.subscribe(EventType.CONTACT_MSG_RECV, self._on_dm)
        self.mc.subscribe(EventType.RX_LOG_DATA, self._on_rx_log)
        self.mc.subscribe(EventType.DISCONNECTED, self._on_disconnected)
        self.mc.subscribe(EventType.CONNECTED, self._on_connected)
        await self.mc.ensure_contacts()
        await self.mc.start_auto_message_fetching()

    async def close(self) -> None:
        if self.mc is not None:
            try:
                await self.mc.stop_auto_message_fetching()
                await self.mc.disconnect()
            except Exception:  # noqa: BLE001
                log.debug("error while disconnecting", exc_info=True)

    def known_nodes(self) -> list[Node]:
        out = []
        for c in (self.mc.contacts if self.mc else {}).values():
            lat, lon = _latlon(c.get("adv_lat"), c.get("adv_lon"))
            out.append(Node(public_key=c["public_key"], name=c.get("adv_name", ""), type=int(c.get("type") or 0),
                            lat=lat, lon=lon, last_seen=float(c.get("last_advert") or 0) or None))
        return out

    async def send_channel(self, channel_idx: int, text: str) -> bool:
        from meshcore import EventType

        res = await self.mc.commands.send_chan_msg(channel_idx, text)
        if res.type == EventType.ERROR:
            log.error("channel send failed: %s", res.payload)
            return False
        return True

    async def send_dm(self, key_prefix: str, text: str) -> bool:
        from meshcore import EventType

        contact = self.mc.get_contact_by_key_prefix(key_prefix)
        if contact is None:
            await self.mc.ensure_contacts(follow=True)
            contact = self.mc.get_contact_by_key_prefix(key_prefix)
        if contact is None:
            log.warning("cannot DM %s: not in the node's contacts", key_prefix)
            return False
        res = await self.mc.commands.send_msg(contact, text)
        if res.type == EventType.ERROR:
            log.error("DM to %s failed: %s", key_prefix, res.payload)
            return False
        return True

    # ---- library callbacks --------------------------------------------------------------
    async def _on_channel(self, event) -> None:
        p = event.payload
        text = (p.get("text") or "").rstrip("\x00")
        sender, body = split_sender(text)
        hops = p.get("path_len")
        mh = p.get("txt_hash")
        if mh is None and p.get("sender_timestamp") is not None:
            mh = msg_hash(p["sender_timestamp"], text)
        self.events.put_nowait(ChannelMsg(
            channel_idx=p.get("channel_idx", -1), sender=sender, body=body, received_at=time.time(),
            hops=None if hops in (None, 255) else hops, snr=p.get("SNR"), msg_hash=mh,
        ))

    async def _on_dm(self, event) -> None:
        p = event.payload
        hops = p.get("path_len")
        self.events.put_nowait(DirectMsg(
            key_prefix=p.get("pubkey_prefix", ""), text=(p.get("text") or "").strip(), received_at=time.time(),
            hops=None if hops in (None, 255) else hops, snr=p.get("SNR"),
        ))

    async def _on_disconnected(self, event) -> None:
        p = event.payload or {}
        if p.get("reason") == "manual_disconnect":
            return
        gave_up = bool(p.get("reconnect_failed"))
        self.status = "disconnected" + (" (retrying)" if gave_up else "")
        log.warning("Lost the node (%s). %s", p.get("reason", "unknown"), self.hint())
        self.events.put_nowait(RadioStatus(False, self.status, gave_up=gave_up))

    async def _on_connected(self, event) -> None:
        self.status = "connected"
        self.events.put_nowait(RadioStatus(True, "connected"))

    async def _on_rx_log(self, event) -> None:
        p = event.payload
        item = reception_from_log(p, self.channel_name) or node_from_advert(p)
        if item is not None:
            self.events.put_nowait(item)


async def listen(cfg: RadioConfig) -> None:
    """`netbot listen`: receive only. Prints channel traffic with hops and repeater paths, and
    adverts heard. Never transmits. Use it to check the bot can see paths on your mesh."""
    from meshcore import EventType

    radio = MeshCoreRadio(cfg)
    await radio.connect()
    # Load every channel's key so packet paths show for all channels, not just the net channel.
    for idx in range(16):
        ch = await radio.mc.commands.get_channel(idx)
        if ch.type == EventType.ERROR:
            break
    radio.channel_name = ""
    nodes = {n.public_key.lower(): n for n in radio.known_nodes()}

    def hop_name(h: str) -> str:
        names = [n.name for k, n in nodes.items() if k.startswith(h) and n.name]
        return names[0] if len(names) == 1 else (f"{names[0]}?" if names else f"#{h}")

    def show(text: str) -> None:
        print(f"{time.strftime('%H:%M:%S')}  {text}", flush=True)

    print(f"Listening as '{radio.info.name}' (all channels; net channel is {cfg.channel_idx}); "
          f"{len(nodes)} contacts known. Nothing will be transmitted. Ctrl-C to stop.\n"
          "Each 'heard via' line is one copy of a packet; a message heard several ways shows several lines.",
          flush=True)
    try:
        while True:
            ev = await radio.events.get()
            if isinstance(ev, Reception):
                route = " > ".join(hop_name(h) for h in ev.path) or "direct (no repeater)"
                size = f"{len(ev.path[0]) // 2}-byte ids" if ev.path else ""
                show(f"   heard via {route}   SNR {ev.snr}  RSSI {ev.rssi}   [{ev.sender}] {size}")
            elif isinstance(ev, ChannelMsg):
                hops = "?" if ev.hops is None else ev.hops
                show(f"ch{ev.channel_idx} {ev.sender}: {ev.body}   ({hops} hops, SNR {ev.snr})")
            elif isinstance(ev, DirectMsg):
                show(f"DM from {ev.key_prefix}: {ev.text}")
            elif isinstance(ev, Node):
                nodes[ev.public_key.lower()] = ev
                pos = f"{ev.lat:.3f},{ev.lon:.3f}" if ev.lat is not None else "no position"
                kind = {1: "companion", 2: "repeater", 3: "room", 4: "sensor"}.get(ev.type, str(ev.type))
                show(f"advert: {ev.name} ({kind}, {pos})")
    finally:
        await radio.close()


async def print_node_info(cfg: RadioConfig) -> None:
    """`netbot info`: show the node's identity, channels and contacts (to fill in the config)."""
    from meshcore import EventType

    radio = MeshCoreRadio(cfg)
    await radio._open(reconnect=False)
    try:
        si = radio.mc.self_info or {}
        print(f"Node name : {si.get('name')}")
        print(f"Public key: {si.get('public_key')}")
        print(f"Position  : {si.get('adv_lat')}, {si.get('adv_lon')}")
        print(f"Radio     : {si.get('radio_freq')} MHz  BW {si.get('radio_bw')}  SF{si.get('radio_sf')}")
        print("\nChannels (use the slot number as [radio] channel_idx):")
        for idx in range(16):
            ch = await radio.mc.commands.get_channel(idx)
            if ch.type == EventType.ERROR:
                break
            name = ch.payload.get("channel_name", "")
            if name:
                print(f"  {idx:2d}  {name}")
        await radio.mc.ensure_contacts()
        print("\nContacts (put a member's key prefix in [control] operators to let them command the bot):")
        for n in sorted(radio.known_nodes(), key=lambda n: (n.type, n.name.lower())):
            kind = {1: "companion", 2: "repeater", 3: "room", 4: "sensor"}.get(n.type, str(n.type))
            pos = f"{n.lat:.4f},{n.lon:.4f}" if n.lat is not None else "-"
            print(f"  {n.public_key[:12]}  {kind:9s}  {n.name:28s} {pos}")
    finally:
        await radio.mc.disconnect()
