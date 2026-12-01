"""The net engine: a pure state machine that runs a net.

It never touches the radio or the website. Inputs go in (a clock tick, a channel message,
a heard packet, a direct message, an advert, a new config) with the time; actions come out
(send on the channel, reply by direct message, go silent, emit an event for the website,
log). The radio and website adapters carry the actions out. Because nothing here reads a
clock or does I/O, every rule can be tested by feeding inputs at chosen times.

A net's life (design §6.3): ``idle → open → closed``, one net at a time. Scheduled nets
come from the website's occurrences; ``open``, ``drill`` and ``emergency`` nets are started
by an operator's direct message or the website's console. An emergency net takes a callsign
on the website's emergency net control list, to open it and to extend, close or stop it. The engine's whole state is ``Engine.state``, plain JSON:
the store saves it after every input, and a restart passes it back, so a restart inside an
open window resumes silently and never loses a net.

The events are contract v1.1 (docs/contract/CONTRACT.md) without their ``seq``: the outbox
numbers them as it stores them.
"""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field
from typing import Any, Union

from . import schedule
from .announce import chunk, format_until, render
from .auth import KEY_MISMATCH, NOT_AN_OPERATOR, UNKNOWN_NODE, authorize
from .checkin import find_grid, has_position, identify, is_checkin, location, message_id, split_sender
from .contract import EPOCH_MS_MAX, EPOCH_MS_MIN
from .netconfig import NetConfig, Occurrence
from .paths import FORWARDING_TYPES, Node, resolve
from .schedule import MINUTE

STATE_VERSION = 1
DEFAULT_MINUTES = 60
MAX_MINUTES = 12 * 60
STALE_CLOSE = 5 * MINUTE  # back more than this after a net's close time: close it without a message
ANNOUNCE_LATENESS = MINUTE  # an announcement overdue by more than this (the station was down) is skipped
NODE_REFRESH = 24 * 60 * MINUTE  # an unchanged repeater is published again once a day
HANDLED_KEEP = 35 * 24 * 60 * MINUTE
CONSOLE_KEEP = 200  # console command ids remembered, so a command the website hands out twice runs once

HELP = "Cmds: NET OPEN|DRILL|EMERGENCY [min], NET EXTEND min, NET CLOSE, NET STOP, NET ROLLCALL, NET STATUS"
NOT_EMERGENCY_CONTROL = "not-emergency-control"  # a ``command`` event's reason (contract 1.1)
EMERGENCY_ONLY = "Emergency nets are limited to the club's emergency net control list."
REFUSED = {
    UNKNOWN_NODE: "Refused: this station has no advert from your node yet. Send a flood advert.",
    NOT_AN_OPERATOR: "Not authorized: your node name must include an operator's callsign.",
    KEY_MISMATCH: "Refused: that callsign is pinned to another node's key.",
    NOT_EMERGENCY_CONTROL: EMERGENCY_ONLY,
}


# ---- inputs ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class Tick:
    """Time passes. The runner ticks every second or so."""
    clock_synced: bool = True


@dataclass(frozen=True)
class ChannelMessage:
    """A message on the net's channel, as the node received it: ``Name: body``."""
    text: str
    sender_ts: int  # the sender's timestamp, epoch seconds (part of the message's id)
    hops: int | None = None
    snr: float | None = None


@dataclass(frozen=True)
class Heard:
    """One copy of a channel packet from the node's raw-packet log, matched to its message."""
    msg: str  # checkin.message_id of the message it carries
    hash_size: int
    path: tuple[str, ...]
    snr: float | None = None
    rssi: int | None = None


@dataclass(frozen=True)
class DirectMessage:
    key: str  # the sender's 6-byte public-key prefix, 12 hex
    text: str


@dataclass(frozen=True)
class ConsoleCommand:
    """A command an officer queued on the club's website console (``GET /commands``). The
    website has already checked who sent it, so it runs like an operator's direct message,
    except that the answers go back to the website instead of out on the radio. Only the
    emergency net control list is checked again here, against the net this station has open."""
    id: int  # the website's command id
    text: str  # ``NET OPEN 30``
    by: str  # the officer's callsign


@dataclass(frozen=True)
class Advert:
    key: str  # the node's public key, hex
    name: str
    type: str  # "companion", "repeater", "room", "sensor"
    lat: float | None = None
    lon: float | None = None
    advert_at: int | None = None  # the node's own clock, epoch ms: may be wrong or unset


@dataclass(frozen=True)
class ConfigUpdate:
    config: NetConfig


@dataclass(frozen=True)
class Health:
    """What the runner knows about the radio and the website, for ``NET STATUS``."""
    radio: str = "ok"
    internet: str = "ok"


@dataclass(frozen=True)
class Sent:
    """The radio took a channel message, so its ``net.message`` can now be recorded. A message
    that is dropped, held too long, refused or never sent is never recorded as said."""
    record: Emit


Input = Union[Tick, ChannelMessage, Heard, DirectMessage, ConsoleCommand, Advert, ConfigUpdate, Health, Sent]


# ---- actions --------------------------------------------------------------------------------

@dataclass(frozen=True)
class Send:
    """Post on the net channel. The radio sends it with ``sender_ts`` so that the station's
    own message, heard back from repeaters, matches the id it was published under. ``record``
    is its ``net.message``, for the website only once the radio has taken it (``Sent``)."""
    text: str
    sender_ts: int
    record: Emit | None = field(default=None, hash=False)


@dataclass(frozen=True)
class Reply:
    key: str
    text: str


@dataclass(frozen=True)
class Silence:
    """Drop anything still waiting to be sent."""


@dataclass(frozen=True)
class Emit:
    """An event for the website's outbox (contract v1, without ``seq``)."""
    type: str
    at: int
    data: dict = field(hash=False)


@dataclass(frozen=True)
class Log:
    level: str  # "info", "warning", "error"
    message: str


Action = Union[Send, Reply, Silence, Emit, Log]


QUOTES = "\"'`‘’‚‛“”„‟«»‹›"


def parse_command(text: str) -> tuple[str | None, str | None]:
    """``NET OPEN 30`` → ("OPEN", "30"). Anything not starting with NET is not a command.

    Quote marks around the whole message are dropped: an operator who copies a command
    from instructions that quote it sends ``“NET DRILL 10”`` (a phone turns the quotes
    curly), and treating that as chat would ignore the command without a word."""
    parts = (text or "").strip().strip(QUOTES).split()
    if not parts or parts[0].upper() != "NET":
        return None, None
    if len(parts) == 1:
        return "HELP", None
    return parts[1].upper(), parts[2] if len(parts) > 2 else None


def _minutes(arg: str | None, default: int | None) -> int | None:
    if arg is None:
        return default
    if not arg.isdigit() or not 1 <= int(arg) <= MAX_MINUTES:
        return None
    return int(arg)


class Engine:
    def __init__(self, station: str, config: NetConfig, *, now: int, node_name: str | None = None,
                 state: dict | None = None):
        self.station = station
        self.config = config
        self.node_name = node_name or config.node_name
        self.health = Health()
        self._pending: list[Action] = []
        if state is None:
            self.s: dict[str, Any] = {"v": STATE_VERSION, "since": now, "handled": {}, "orphans": [], "pins": {},
                                      "nodes": {}, "published": {}, "net": None, "console": []}
        else:
            if state.get("v") != STATE_VERSION:
                raise ValueError(f"engine state version {state.get('v')!r} is not {STATE_VERSION}")
            self.s = copy.deepcopy(state)
            self.s.setdefault("console", [])  # state saved before console commands existed
            if self.s["net"]:
                self._pending.append(Log("info", f"resumed net {self.s['net']['id']} silently"))

    @property
    def state(self) -> dict:
        """Everything the engine knows, as JSON-safe data. Save it after every input."""
        return copy.deepcopy(self.s)

    @property
    def net(self) -> dict | None:
        return self.s["net"]

    def handle(self, inp: Input, now: int) -> list[Action]:
        out, self._pending = self._pending, []
        if isinstance(inp, Tick):
            out += self._tick(now, inp.clock_synced)
        elif isinstance(inp, ChannelMessage):
            out += self._channel(inp, now)
        elif isinstance(inp, Heard):
            out += self._heard(inp, now)
        elif isinstance(inp, DirectMessage):
            out += self._direct(inp, now)
        elif isinstance(inp, ConsoleCommand):
            out += self._console(inp, now)
        elif isinstance(inp, Sent):
            out.append(inp.record)
        elif isinstance(inp, Advert):
            out += self._advert(inp, now)
        elif isinstance(inp, ConfigUpdate):
            self._keep_orphans(inp.config)
            self.config = inp.config
        elif isinstance(inp, Health):
            self.health = inp
        else:
            raise TypeError(f"not an engine input: {inp!r}")
        return out

    # ---- time -------------------------------------------------------------------------------

    def _tick(self, now: int, clock_synced: bool) -> list[Action]:
        out: list[Action] = []
        net = self.net
        if net:
            if now >= net["closes_at"]:
                status = "closed"
                out += self._close(now, status, silent=now - net["closes_at"] > STALE_CLOSE)
            else:
                out += self._announce(now)
        orphans = tuple(Occurrence(**o) for o in self.s["orphans"])
        out += self._scan(self.config.occurrences + orphans, now, clock_synced)
        self.s["orphans"] = [o for o in self.s["orphans"] if not self._dealt_with(o["opens_at"])]
        cutoff = now - HANDLED_KEEP
        self.s["handled"] = {k: v for k, v in self.s["handled"].items() if v >= cutoff}
        return out

    def _dealt_with(self, opens_at: int) -> bool:
        nid = schedule.net_id(self.station, opens_at)
        return nid in self.s["handled"] or bool(self.net and self.net["id"] == nid)

    def _keep_orphans(self, new: NetConfig) -> None:
        """The website lists an occurrence until it closes. One that drops out of the new list
        having closed by the website's own clock (``generated_at``) but that this station never
        dealt with — it was down, or its clock was not set — is kept until a tick can record it
        as missed. One that drops out before its close time was cancelled, and is let go."""
        listed = {o.opens_at for o in new.occurrences}
        kept = {o["opens_at"] for o in self.s["orphans"]}
        for occ in self.config.occurrences:
            if (occ.opens_at not in listed and occ.opens_at not in kept and occ.closes_at <= new.generated_at
                    and not self._dealt_with(occ.opens_at)):
                self.s["orphans"].append(asdict(occ))

    def _scan(self, occurrences: tuple[Occurrence, ...], now: int, clock_synced: bool) -> list[Action]:
        out: list[Action] = []
        for occ in occurrences:
            nid = schedule.net_id(self.station, occ.opens_at)
            if self._dealt_with(occ.opens_at):
                continue
            what = schedule.decide(occ, now, busy=self.net is not None, clock_synced=clock_synced,
                                   since=self.s["since"])
            if what == schedule.OPEN:
                out += self._open(self._new_net(nid, "scheduled", occ.title, occ.opens_at, occ.closes_at, now,
                                                until=occ.until_local, net_slug=occ.net_slug, date=occ.date), now)
            elif what in (schedule.MISSED, schedule.SKIPPED):
                out += self._not_held(occ, nid, what, now)
        return out

    def _announce(self, now: int) -> list[Action]:
        net = self.net
        if net["kind"] == "emergency":
            return []
        ann = self.config.announcements
        times = schedule.announcement_times(net["opened_at"], net["closes_at"], ann)
        last = net["last_announce_at"] or net["opened_at"]
        due = [t for t in times if last < t <= now]
        if not due:
            return []
        net["last_announce_at"] = due[-1]
        if ann.mode == "count" and net["announced"] >= (ann.count or 0):
            return []
        if net["sent"] >= schedule.CHANNEL_MESSAGES_MAX - 1:  # the closing always has room
            return [Log("warning", f"net {net['id']}: {schedule.CHANNEL_MESSAGES_MAX} channel messages; "
                                   "no more announcements")]
        if now - due[-1] > ANNOUNCE_LATENESS:
            return [Log("info", f"net {net['id']}: skipped an announcement due {(now - due[-1]) // 1000} s ago")]
        net["announced"] += 1
        new = [c["station"] for c in self._visible(net["checkins"][net["new_from"]:])]
        net["new_from"] = len(net["checkins"])
        return self._say(now, self._wording().announce, {"new": new if ann.include_new else []})

    # ---- opening and closing ----------------------------------------------------------------

    def _new_net(self, nid: str, kind: str, title: str, opens_at: int, closes_at: int, now: int, *, until: str,
                 net_slug: str | None = None, date: str | None = None, opened_by: str | None = None) -> dict:
        return {"id": nid, "kind": kind, "title": title, "net_slug": net_slug, "date": date, "opens_at": opens_at,
                "closes_at": closes_at, "opened_at": now, "opened_by": opened_by, "until": until,
                "checkins": [], "seen": [], "unpublished": [], "heard": [], "locs": {},
                "announced": 0, "last_announce_at": None, "new_from": 0, "sent": 0}

    def _open(self, net: dict, now: int) -> list[Action]:
        self.s["net"] = net
        data = {"net": net["id"], "kind": net["kind"], "title": net["title"], "channel": self.config.channel,
                "opens_at": net["opens_at"], "closes_at": net["closes_at"]}
        if net["kind"] == "scheduled":
            data.update(net_slug=net["net_slug"], date=net["date"])
        if net["opened_by"]:
            data["opened_by"] = net["opened_by"]
        late = now - net["opens_at"]
        out: list[Action] = [Emit("net.opened", now, data)]
        if late > MINUTE:
            out.append(Log("info", f"net {net['id']} opened {late // MINUTE} min late"))
        return out + self._say(now, self._wording().open, {})

    def _close(self, now: int, status: str, silent: bool = False) -> list[Action]:
        net = self.net
        out: list[Action] = []
        closed_at = now
        if status == "stopped":
            out.append(Silence())
        elif silent:
            closed_at = net["closes_at"]
            out.append(Log("warning", f"net {net['id']} closed without a message: the station was down at its "
                                      "close time"))
        else:
            calls = [c["station"] for c in self._visible(net["checkins"])]
            out += self._say(now, self._wording().close, {"calls": calls})
        out.append(Emit("net.closed", now, {"net": net["id"], "status": status, "closed_at": closed_at,
                                            "checkins": len(net["checkins"])}))
        self.s["handled"][net["id"]] = net["opens_at"]
        self.s["net"] = None
        return out

    def _not_held(self, occ: Occurrence, nid: str, status: str, now: int) -> list[Action]:
        self.s["handled"][nid] = occ.opens_at
        return [
            Emit("net.closed", now, {"net": nid, "status": status, "closed_at": occ.closes_at, "checkins": 0,
                                     "kind": "scheduled", "net_slug": occ.net_slug, "date": occ.date,
                                     "title": occ.title, "channel": self.config.channel, "opens_at": occ.opens_at,
                                     "closes_at": occ.closes_at}),
            Log("warning" if status == schedule.MISSED else "info", f"net {nid} {status}"),
        ]

    # ---- speaking ---------------------------------------------------------------------------

    def _wording(self):
        return self.config.wording[self.net["kind"]]

    def _visible(self, checkins: list[dict]) -> list[dict]:
        hidden = {h.upper() for h in self.config.hidden_stations}
        return [c for c in checkins if c["station"].upper() not in hidden and c["sender"].upper() not in hidden]

    def _say(self, now: int, template: str | None, lists: dict[str, list[str]]) -> list[Action]:
        net = self.net
        if not template:
            return []
        values = {"net": net["title"], "until": net["until"], "tag": self.config.checkin_tag,
                  "url": self.config.live_url, "left": max(0, round((net["closes_at"] - now) / MINUTE)),
                  "count": len(self._visible(net["checkins"]))}
        text = render(template, values, sender=self.node_name, lists=lists)
        if text is None:
            return [Log("error", f"net {net['id']}: a message would not fit in 160 bytes even shortened, "
                                 f"so it was not sent: {template!r}")]
        net["sent"] += 1
        ts = now // 1000
        mid = message_id(ts, f"{self.node_name}: {text}")
        # Counted above as said (the airtime cap counts attempts); recorded only once sent.
        return [Send(text, ts, record=Emit("net.message", now, {
            "net": net["id"], "msg": mid, "sender": self.node_name, "text": text, "kind": "bot",
            "station": self.config.club_call, "grid": None, "loc": None, "hops": 0, "snr": None}))]

    # ---- the channel ------------------------------------------------------------------------

    def _channel(self, m: ChannelMessage, now: int) -> list[Action]:
        net = self.net
        if not net:
            return []  # outside a net, channel chatter is not logged
        sender, body = split_sender(m.text)
        if sender == self.node_name:
            return []
        mid = message_id(m.sender_ts, m.text)
        if mid in net["seen"]:
            return []  # the same message again: a resend changes the packet, not the id
        net["seen"].append(mid)
        station = identify(body, sender)
        checked_in = {c["station"] for c in net["checkins"]}
        kind = "checkin" if is_checkin(body, self.config.checkin_tag) and station not in checked_in else "comment"
        node = self._node_named(sender)
        loc = location(body, node.position if node else None)
        if loc:
            net["locs"][mid] = [loc["lat"], loc["lon"]]
        if kind == "checkin":
            net["checkins"].append({"station": station, "sender": sender, "at": now, "msg": mid})
        elif not self.config.publish_messages:
            net["unpublished"].append(mid)
            return []
        return [Emit("net.message", now, {"net": net["id"], "msg": mid, "sender": (sender or "?")[:100],
                                          "text": body[:500], "kind": kind, "station": station[:40],
                                          "grid": find_grid(body), "loc": loc, "hops": m.hops, "snr": m.snr})]

    def _heard(self, h: Heard, now: int) -> list[Action]:
        net = self.net
        if not net or h.msg in net["unpublished"]:
            return []
        path = [p.lower() for p in h.path]
        key = f"{h.msg.lower()}/{h.hash_size}/{','.join(path)}"
        if key in net["heard"]:
            return []
        net["heard"].append(key)
        start = net["locs"].get(h.msg)
        via = resolve(path, self._nodes(), tuple(start) if start else None)
        return [Emit("net.reception", now, {"net": net["id"], "msg": h.msg, "observer": self.station,
                                            "hash_size": h.hash_size, "path": path,
                                            "via": via, "snr": h.snr, "rssi": h.rssi})]

    # ---- nodes ------------------------------------------------------------------------------

    def _nodes(self) -> list[Node]:
        return [Node(k, n["name"], n["type"], n["lat"], n["lon"], n["last_seen"]) for k, n in self.s["nodes"].items()]

    def _node_named(self, name: str) -> Node | None:
        named = [n for n in self._nodes() if name and n.name.lower() == name.lower()]
        return max(named, key=lambda n: n.last_seen) if named else None

    def _node_keyed(self, prefix: str) -> Node | None:
        found = [n for n in self._nodes() if n.key.startswith(prefix)]
        return max(found, key=lambda n: n.last_seen) if found else None

    def _advert(self, a: Advert, now: int) -> list[Action]:
        key = a.key.lower()
        lat, lon = (a.lat, a.lon) if has_position(a.lat, a.lon) else (None, None)
        self.s["nodes"][key] = {"name": a.name, "type": a.type, "lat": lat, "lon": lon, "last_seen": now}
        if a.type not in FORWARDING_TYPES:
            return []
        signature = [a.name, lat, lon]
        before = self.s["published"].get(key)
        if before and before["sig"] == signature and now - before["at"] < NODE_REFRESH:
            return []
        self.s["published"][key] = {"sig": signature, "at": now}
        # A node with no clock set advertises 1970; the website would refuse the whole batch.
        advert_at = a.advert_at if a.advert_at and EPOCH_MS_MIN <= a.advert_at <= EPOCH_MS_MAX else None
        return [Emit("node.seen", now, {"key": key[:12], "name": a.name or None, "type": a.type, "lat": lat,
                                        "lon": lon, "advert_at": advert_at})]

    # ---- commands ---------------------------------------------------------------------------

    def _direct(self, dm: DirectMessage, now: int) -> list[Action]:
        verb, arg = parse_command(dm.text)
        if verb is None:
            return []  # direct-message replies go only to commands
        key = dm.key.lower()
        node = self._node_keyed(key)
        decision = authorize(node.name if node else None, key, self.config.operators, self.s["pins"])
        accepted, reason = decision.accepted, decision.reason
        if accepted and self._emergency_refused(verb, decision.call):
            accepted, reason = False, NOT_EMERGENCY_CONTROL
        from_call = decision.call or ((node.name if node else "") or "unknown")[:20]
        out: list[Action] = [Emit("command", now, {"from_call": from_call, "key_fp": key, "text": dm.text[:500],
                                                   "accepted": accepted, "reason": reason})]
        if decision.pin:
            self.s["pins"][decision.call] = key
            out.append(Emit("operator.pinned", now, {"call": decision.call, "key_fp": key}))
        if not accepted:
            return out + [Log("warning", f"refused {dm.text!r} from {key} ({from_call}): {reason}"),
                          Reply(key, REFUSED[reason])]
        actions, replies, _ = self._command(verb, arg, decision.call, now)
        return out + actions + [Reply(key, text) for text in replies]

    def _console(self, cmd: ConsoleCommand, now: int) -> list[Action]:
        """A command from the website console. The website hands a command out on every poll
        until it hears the result, so an id seen before is skipped: each command runs once."""
        if cmd.id in self.s["console"]:
            return []
        self.s["console"] = (self.s["console"] + [cmd.id])[-CONSOLE_KEEP:]
        by = cmd.by.strip().upper()[:20] or "CONSOLE"
        verb, arg = parse_command(cmd.text)
        if verb is None:
            actions, replies, done = [], [f"Not a command: {cmd.text[:60]!r}. {HELP}"], False
        elif self._emergency_refused(verb, by):
            actions, replies, done = [], [EMERGENCY_ONLY], False
        else:
            actions, replies, done = self._command(verb, arg, by, now)
        reply = "\n".join(replies)[:1000]
        return [Emit("console.command", now, {"id": cmd.id, "by": by, "text": cmd.text[:500], "reply": reply,
                                              "accepted": done}),
                Log("info", f"console {cmd.text!r} from {by}: {reply}")] + actions

    def _emergency_refused(self, verb: str, call: str) -> bool:
        """Whether the emergency net control list refuses this command: opening an emergency
        net, or extending, closing or stopping one that is open, from a callsign not on it. A
        website older than contract 1.1 sends no list, and then every operator may, as before."""
        allowed = self.config.emergency_operators
        if allowed is None:
            return False
        net = self.net
        restricted = verb == "EMERGENCY" or (verb in ("EXTEND", "CLOSE", "STOP") and net is not None
                                             and net["kind"] == "emergency")
        return restricted and call.upper() not in allowed

    def _command(self, verb: str, arg: str | None, call: str, now: int) -> tuple[list[Action], list[str], bool]:
        """Run one command for an authorized operator: the actions it takes, its answers (a
        direct message's replies, or the website console's result), and whether it did what
        was asked (the console's ``accepted``): False for "Already open", "No net open." and a
        usage answer."""
        net = self.net
        reply = lambda text: ([], [text], False)  # noqa: E731  a refusal
        answer = lambda text: ([], [text], True)  # noqa: E731

        if verb in ("OPEN", "DRILL", "EMERGENCY"):
            if net:
                return reply(f"Already open: {net['title']} until {net['until']}.")
            minutes = _minutes(arg, DEFAULT_MINUTES)
            if minutes is None:
                return reply(f"Usage: NET {verb} [minutes, 1-{MAX_MINUTES}]")
            closes = now + minutes * MINUTE
            until = format_until(closes, self.config.timezone)
            kind = verb.lower()
            opened = self._open(self._new_net(schedule.net_id(self.station, now), kind, self._title(now), now,
                                              closes, now, until=until, opened_by=call), now)
            return opened, [f"{kind.capitalize()} net open until {until}."], True

        if verb in ("ROLLCALL", "ROSTER"):
            if not net:
                return reply("No net open.")
            calls = [c["station"] for c in net["checkins"]]
            return [], chunk(f"Roll call ({len(calls)}):", calls), True

        if verb == "STATUS":
            health = f"Radio {self.health.radio}, internet {self.health.internet}."
            if net:
                left = max(0, round((net["closes_at"] - now) / MINUTE))
                return answer(f"{net['kind'].capitalize()} net open until {net['until']}, {left} min left, "
                              f"{len(net['checkins'])} in. {health}")
            nxt = schedule.next_occurrence(self.config.occurrences, now)
            when = f"Next: {nxt.date} {format_until(nxt.opens_at, self.config.timezone)}." if nxt else "None scheduled."
            return answer(f"Idle. {when} {health}")

        if verb in ("EXTEND", "CLOSE", "STOP") and not net:
            return reply("No net open.")
        if verb == "EXTEND":
            minutes = _minutes(arg, None)
            if minutes is None:
                return reply(f"Usage: NET EXTEND minutes (1-{MAX_MINUTES})")
            net["closes_at"] += minutes * MINUTE
            net["until"] = format_until(net["closes_at"], self.config.timezone)
            return [Emit("net.changed", now, {"net": net["id"], "closes_at": net["closes_at"]})], [
                f"Extended: open until {net['until']}."], True
        if verb == "CLOSE":
            return self._close(now, "closed_early"), ["Closed."], True
        if verb == "STOP":
            return self._close(now, "stopped"), ["Stopped. Nothing more will be sent."], True
        return answer(HELP) if verb == "HELP" else reply(HELP)

    def _title(self, now: int) -> str:
        """A commanded net's title: the scheduled net's, when there is one, else the club's."""
        occ = schedule.next_occurrence(self.config.occurrences, now) or (
            self.config.occurrences[-1] if self.config.occurrences else None)
        return occ.title if occ else f"{self.config.club_call} Mesh Net"
