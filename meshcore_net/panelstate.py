"""What the station's panel shows: a picture of the running station, built when the page asks.

The panel's page asks once a second (``GET /api/state``). Almost everything comes from
objects the station already holds in memory: the engine's open net, the radio's status, the
website's last answers. The station does not keep three things, so the panel keeps them here.
None of it is ever published:

- **the channel feed:** the last 200 messages on the net channel, heard or sent, each once
  (the mesh can deliver one message twice, and the engine drops repeats only during a net),
  with what became of each one the station sent. **It outlives a restart** (the operator,
  2026-12-05: "restore the old messages to the screen ... When the app restarts, show the
  messages again"): it is saved in the station's own database (``meta`` ``panel_feed``) each
  time it changes, so an upgrade, a reboot or a power cut loses none of it, and read back when
  the station starts. It stays on this computer; the website never sees it. A message still
  waiting to be sent when the station stopped was never sent, and comes back as "dropped";
- **the details of the open net, or of the last one:** each check-in's hops and SNR and the
  path of each copy heard, taken from the events the engine emits. When the station starts
  they are read once from the outbox, which keeps delivered events 30 days, so a station
  restarted in the middle of a net shows the same roster;
- **the last hour's paths between nets,** for the map: with no net open the engine records no
  reception, so the panel resolves each copy it sees heard (``paths.resolve``, against the
  nodes the station has heard advertise), at most 300;
- **the outbox's counts,** read at most every 5 seconds. That is the only SQLite query a
  request can cause.

The state's ETag is ``"{run}-{version}"``. ``run`` is new each time the station starts, and
``version`` goes up whenever the state differs from the last one served. Without the run, a
page holding an ETag from before a restart could match the new station's version number and
keep showing the old state.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

from . import __version__
from collections import deque

from .checkin import message_id, split_sender
from .engine import KIND_NAMES, ChannelMessage, Emit, Heard, Reply, Send, parse_command
from .paths import resolve
from .schedule import next_occurrence

if TYPE_CHECKING:  # pragma: no cover
    from .runner import Station

log = logging.getLogger("meshcorenet")

FEED_MAX = 200
FEED_KEY = "panel_feed"  # where the feed is saved (the store's meta table)
PENDING_MAX = 500  # sends waiting for their outcome; every path reports one, so this is only a bound
COUNTS_EVERY_MS = 5000
HEARD_KEEP_MS = 60 * 60 * 1000  # the map's paths between nets: the last hour
HEARD_MAX = 300


class NetRecord:
    """One net's details, from its events: when it opened and closed, its messages, its
    check-ins in order, and the copies of each message heard."""

    def __init__(self, net: str):
        self.id = net
        self.opened: dict | None = None
        self.opened_at: int | None = None
        self.closes_at: int | None = None
        self.closed: dict | None = None
        self.messages: dict[str, dict] = {}
        self.checkins: list[str] = []
        self.receptions: dict[str, list[dict]] = {}

    def take(self, type_: str, at: int, data: dict) -> None:
        if data.get("net") != self.id:
            return  # another net's event: a skipped occurrence closes in the middle of this one
        if type_ == "net.opened":
            self.opened, self.opened_at, self.closes_at = data, at, data.get("closes_at")
        elif type_ == "net.changed":
            self.closes_at = data.get("closes_at", self.closes_at)
        elif type_ == "net.message":
            msg = data.get("msg")
            self.messages.setdefault(msg, {**data, "at": at})
            if data.get("kind") == "checkin" and msg not in self.checkins:
                self.checkins.append(msg)
        elif type_ == "net.reception":
            self.receptions.setdefault(data.get("msg"), []).append(
                {k: data.get(k) for k in ("hash_size", "path", "via", "snr", "rssi")})
        elif type_ == "net.closed":
            self.closed = {**data, "at": at}

    def row(self, msg: str, station: str, sender: str, at: int) -> dict:
        m = self.messages.get(msg, {})
        return {"msg": msg, "at": at, "station": station, "sender": sender, "text": m.get("text"),
                "hops": m.get("hops"), "snr": m.get("snr"), "loc": m.get("loc"),
                "paths": self.receptions.get(msg, [])}


def _activation(net: dict) -> dict | None:
    """An Emergency Coordinator's activation of a net (contract 1.7), from the engine's open net
    or a stored net.opened; None for any other net."""
    if not net.get("activated_by"):
        return None
    return {"by": net["activated_by"], "node": net.get("activated_node"), "ncs": net.get("ncs"),
            "ncs_node": net.get("ncs_node"), "purpose": net.get("purpose")}


class PanelState:
    def __init__(self, station: Station, *, run: str | None = None):
        self.station = station
        self.run = run or secrets.token_hex(4)
        self.version = 0
        self._digest = b""
        self._feed: OrderedDict[str, dict] = OrderedDict()
        self._serial = 0
        self._pending: dict[int, dict] = {}  # id(Send or Reply) -> its feed line, until its outcome
        self._net: NetRecord | None = None
        self._counts = (0, 0)
        self._counted_at: int | None = None
        self._between: deque[dict] = deque(maxlen=HEARD_MAX)  # copies heard with no net open
        self._between_keys: set[str] = set()

    # ---- what the station tells the panel ----------------------------------------------------

    def attach(self) -> None:
        """The engine exists: read the channel feed saved before the station last stopped, and the
        open net's events, or the last net's, from the outbox."""
        self._restore_feed()
        engine = self.station.engine
        open_id = engine.net["id"] if engine is not None and engine.net else None
        events = self.station.store.net_events(open_id)
        self._net = NetRecord(open_id or events[0]["data"]["net"]) if open_id or events else None
        for e in events:
            self._net.take(e["type"], e["at"], e["data"])

    def observe(self, inp: Any, actions: list, at: int) -> None:
        """One input the station has handled, and the actions it took (already handed to the
        transmitter: the panel only ever looks)."""
        before = self._serial
        self._observe(inp, actions, at)
        if self._serial != before:
            self._save_feed()

    def _observe(self, inp: Any, actions: list, at: int) -> None:
        if isinstance(inp, ChannelMessage):
            self._heard(inp, at)
        elif isinstance(inp, Heard):
            self._copy_between_nets(inp, at)
        for a in actions:
            if isinstance(a, Emit):
                self._event(a)
            elif isinstance(a, (Send, Reply)):
                self._sending(a, at)

    def outcome(self, action: Send | Reply, result: str) -> None:
        """What became of a send: "sent", "failed" or "dropped"."""
        line = self._pending.pop(id(action), None)
        if line is not None:
            line["status"] = result
            self._save_feed()

    def _heard(self, m: ChannelMessage, at: int) -> None:
        mid = message_id(m.sender_ts, m.text)
        if mid in self._feed:
            return  # the mesh delivered it again
        sender, body = split_sender(m.text)
        verb, _ = parse_command(body, bang=True)
        self._add(mid, {"at": at, "dir": "in", "sender": sender, "text": body, "hops": m.hops, "snr": m.snr,
                        "kind": "command" if verb is not None and verb != "QNI" else None})

    def _copy_between_nets(self, h: Heard, at: int) -> None:
        """A copy of a channel message heard with no net open: the engine records none, so the
        map's path is resolved here, from where its sender last advertised."""
        engine = self.station.engine
        if engine is None or engine.net:
            return  # during a net the engine records it (net.reception), with the roster
        path = [p.lower() for p in h.path]
        key = f"{h.msg.lower()}/{h.hash_size}/{','.join(path)}"
        if key in self._between_keys:
            return
        nodes = engine.known_nodes()
        line = self._feed.get(h.msg)
        sender = line.get("sender") if line else None
        node = max((n for n in nodes if sender and n.name.lower() == sender.lower() and n.position),
                   key=lambda n: n.last_seen, default=None)
        start = node.position if node else None
        if len(self._between) == self._between.maxlen:
            self._between_keys.discard(self._between[0]["key"])
        self._between.append({"key": key, "at": at, "msg": h.msg, "sender": sender, "hops": len(path),
                              "via": resolve(path, nodes, start, engine.here), "start": list(start) if start else None,
                              "snr": h.snr})
        self._between_keys.add(key)

    def _sending(self, a: Send | Reply, at: int) -> None:
        if isinstance(a, Send):
            name = self.station.engine.node_name
            mid = message_id(a.sender_ts, f"{name}: {a.text}")
            line = {"at": at, "dir": "out", "sender": name, "text": a.text, "kind": None, "status": "queued"}
            self._add(mid if mid not in self._feed else None, line)
        else:
            line = {"at": at, "dir": "dm", "to": a.key, "text": a.text, "status": "queued"}
            self._add(None, line)
        self._pending[id(a)] = line
        while len(self._pending) > PENDING_MAX:
            del self._pending[next(iter(self._pending))]

    def _event(self, e: Emit) -> None:
        if e.type == "net.opened":
            self._net = NetRecord(e.data["net"])
        if self._net is not None:
            self._net.take(e.type, e.at, e.data)
        if e.type == "net.message":
            line = self._feed.get(e.data.get("msg"))
            if line is not None:
                line["kind"] = e.data.get("kind")

    def _save_feed(self) -> None:
        """The feed, into the station's database: on this computer only, never published."""
        self.station.store.put(FEED_KEY, json.dumps([[k, line] for k, line in self._feed.items()],
                                                    separators=(",", ":"), ensure_ascii=False))

    def _restore_feed(self) -> None:
        """The feed as it was saved. A send still waiting when the station stopped was never sent:
        it comes back as "dropped". Anything unreadable is let go: the feed starts empty."""
        raw = self.station.store.get(FEED_KEY)
        if not raw:
            return
        try:
            saved = [(str(k), dict(line)) for k, line in json.loads(raw)
                     if isinstance(line, dict) and isinstance(line.get("id"), int)]
        except (ValueError, TypeError):
            log.warning("the panel's saved channel feed could not be read; it starts empty")
            return
        for key, line in saved[-FEED_MAX:]:
            if line.get("status") == "queued":
                line["status"] = "dropped"
            self._feed[key] = line
            self._serial = max(self._serial, line["id"])

    def _add(self, key: str | None, line: dict) -> None:
        self._serial += 1
        line["id"] = self._serial
        self._feed[key or f"#{self._serial}"] = line
        while len(self._feed) > FEED_MAX:
            self._feed.popitem(last=False)

    # ---- what the page is given --------------------------------------------------------------

    def snapshot(self, now: int) -> dict:
        st = self.station
        engine = st.engine
        cfg = engine.config if engine is not None else None
        nxt = next_occurrence(cfg.occurrences, now) if cfg else None
        return {
            "run": self.run,
            "waiting": None if engine is not None else "the website's settings",
            "station": {"id": st.cfg.station, "version": __version__, "commit": st.commit, "site": st.cfg.site,
                        "started_at": int(st.started * 1000),
                        "node_name": engine.node_name if engine is not None else st.radio.status.node_name,
                        "channel": cfg.channel if cfg else None, "club_call": cfg.club_call if cfg else None,
                        "checkin_tag": cfg.checkin_tag if cfg else None,
                        "timezone": cfg.timezone if cfg else None},
            "health": self._health(now),
            "next": None if not nxt else {"title": nxt.title, "date": nxt.date, "opens_at": nxt.opens_at,
                                          "closes_at": nxt.closes_at, "until": nxt.until_local},
            "net": self._net_view(),
            "upgrade": engine.upgrade_view(now) if engine is not None else None,
            "feed": list(self._feed.values()),
            "heard": [{k: v for k, v in c.items() if k != "key"} for c in self._between
                      if now - c["at"] < HEARD_KEEP_MS],
            "operators": list(cfg.operators) if cfg else [],
            "emergency_operators": list(cfg.emergency_operators) if cfg and cfg.emergency_operators is not None
            else None,
            "ares": cfg.ares if cfg else True,  # contract 1.6: false hides the exercise and emergency buttons
            # contract 1.8: ARES nets open only on the coordinator's direct message, and an
            # activated net is run by its net control by direct message: the panel only shows it
            "activation_by_dm": bool(cfg and cfg.ares_coordinators is not None),
        }

    def etag(self, body: str) -> str:
        """The ETag of a serialised snapshot: a new version whenever it differs from the last."""
        digest = hashlib.sha256(body.encode()).digest()
        if digest != self._digest:
            self._digest = digest
            self.version += 1
        return f'"{self.run}-{self.version}"'

    def _health(self, now: int) -> dict:
        st = self.station
        r = st.radio.status
        if self._counted_at is None or now - self._counted_at >= COUNTS_EVERY_MS or now < self._counted_at:
            self._counts = (st.store.pending_count(), st.store.set_aside_count())
            self._counted_at = now
        hb = st.last_heartbeat
        return {"radio": {"connected": r.connected, "transport": r.transport, "node_name": r.node_name,
                          "firmware": r.firmware, "battery_mv": r.battery_mv, "channel_slot": r.channel_slot,
                          "problem": r.problem},
                "internet": st.health.internet, "heartbeat": hb.status if hb else None,
                "delivered": st.delivery.delivered,
                "outbox": {"waiting": self._counts[0], "refused": self._counts[1]}}

    def _net_view(self) -> dict | None:
        engine = self.station.engine
        net = engine.net if engine is not None else None
        if net:
            if self._net is None or self._net.id != net["id"]:
                self._net = NetRecord(net["id"])
            n = self._net
            return {"id": net["id"], "open": True, "kind": net["kind"], "kind_name": KIND_NAMES.get(net["kind"]),
                    "title": net["title"], "opens_at": net["opens_at"], "opened_at": net["opened_at"],
                    "closes_at": net["closes_at"], "until": net["until"], "opened_by": net["opened_by"],
                    "status": None, "closed_at": None, "activation": _activation(net),
                    "roster": [n.row(c["msg"], c["station"], c["sender"], c["at"]) for c in net["checkins"]]}
        n = self._net
        if n is None or n.opened is None:
            return None
        o, closed = n.opened, n.closed or {}
        roster = [n.row(msg, m.get("station"), m.get("sender"), m.get("at"))
                  for msg in n.checkins for m in [n.messages[msg]]]
        return {"id": n.id, "open": False, "kind": o.get("kind"), "kind_name": KIND_NAMES.get(o.get("kind")),
                "title": o.get("title"), "opens_at": o.get("opens_at"), "opened_at": n.opened_at,
                "closes_at": n.closes_at, "until": None, "opened_by": o.get("opened_by"),
                "status": closed.get("status"), "closed_at": closed.get("closed_at"), "roster": roster,
                "activation": _activation(o)}
