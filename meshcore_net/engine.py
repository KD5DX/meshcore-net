"""The net engine: a pure state machine that runs a net.

It never touches the radio or the website. Inputs go in (a clock tick, a channel message,
a heard packet, a direct message, an advert, a new config) with the time; actions come out
(send on the channel, point a direct message's sender to the channel, go silent, emit an
event for the website, log). The radio and website adapters carry the actions out. Because nothing here reads a
clock or does I/O, every rule can be tested by feeding inputs at chosen times.

A net's life (design §6.3): ``idle → open → closed``, one net at a time. Scheduled nets
come from the website's occurrences; ``open``, ``drill`` and ``emergency`` nets are started
by a member's ``!net`` command on the net channel, or from the website's console. An
emergency net takes a callsign on the website's emergency net control list, to open it and
to extend, close or stop it.

The station answers ``!net`` commands on the channel, within airtime limits (``news``, ``event`` and
``events`` read the website's bulletin, ``bulletin.py``): a question or
a refusal is answered once per sender per command word a minute, and there are at most 6
answers a minute. The request that finds the 6 used up gets one "busy" notice, and then
nothing until there is room again. It never answers a check-in during a net. Commands and
their answers are not part of a net's record. A direct message gets only a pointer to the
channel.

The engine's whole state is ``Engine.state``, plain JSON: the store saves it after every
input, and a restart passes it back, so a restart inside an open window resumes silently and
never loses a net.

The events are contract v1.3 (docs/contract/CONTRACT.md) without their ``seq``: the outbox
numbers them as it stores them.
"""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Union
from zoneinfo import ZoneInfo

from . import schedule
from .announce import MESSAGE_MAX_BYTES, channel_bytes, chunk, format_until, render, shorten
from .auth import NOT_AN_OPERATOR, operator_call
from .bulletin import Bulletin, Event
from .checkin import (QUOTES, callsigns, find_grid, has_position, identify, is_checkin, location, message_id,
                      split_sender)
from .contract import EPOCH_MS_MAX, EPOCH_MS_MIN
from .netconfig import Announcements, NetConfig, Occurrence
from .paths import FORWARDING_TYPES, Node, km, resolve
from .schedule import MINUTE
from .upgrade import (COUNTDOWN, NET_MARGIN_MS, REPORT_WITHIN_MS, REPORTED_RESULTS, UPGRADING_TEXT, Hold,
                      Last, countdown_text, ready_text)

STATE_VERSION = 1
DEFAULT_MINUTES = 60
MAX_MINUTES = 12 * 60
STALE_CLOSE = 5 * MINUTE  # back more than this after a net's close time: close it without a message
ANNOUNCE_LATENESS = MINUTE  # an announcement overdue by more than this (the station was down) is skipped
# Drill and emergency nets announce on their own cadence, with no cap on the count, and an
# announcement waits until the channel has been quiet this long, so the station never talks
# over traffic. It waits up to half the cadence; then that one is skipped.
EMCOMM_KINDS = ("drill", "emergency")
QUIET_BEFORE_ANNOUNCE = MINUTE
HANDLED_KEEP = 35 * 24 * 60 * MINUTE
CONSOLE_KEEP = 200  # console command ids remembered, so a command the website hands out twice runs once
COMMANDS_KEEP = 200  # channel command ids remembered, so a command the mesh delivers twice runs once
PANEL_KEEP = 50  # panel requests remembered with their answers: a retried request runs once, and gets the answer
PANEL_VERBS = ("OPEN", "DRILL", "EMERGENCY", "EXTEND", "CLOSE", "STOP", "STATUS", "UPGRADE")
OPENING = ("OPEN", "DRILL", "EMERGENCY")
SAYS_PER_MINUTE = 6  # the panel's Say and commands typed on the console: messages on the channel in any minute
# These carry the ARES passcode, so a text typed for the air that holds one never goes out.
PASSCODE_VERBS = ("ACTIVATE", "NCS")
NEVER_ON_AIR = ("Never on the air: an ARES activation or handover goes by direct message to the station, "
                "or on the website's console.")

# Every answer on the channel floods every repeater in range, so answers are rationed.
ANSWER_COOLDOWN = MINUTE  # a question or a refusal: one answer per sender per command word in this time
ANSWER_WINDOW = MINUTE
ANSWERS_MAX = 6  # answers on the channel in any ANSWER_WINDOW, all senders together
BUSY = "Busy: the station answers at most {max} requests a minute. Ask again in a minute."
DM_POINTER_COOLDOWN = 10 * MINUTE  # a direct message's sender is pointed to the channel at most this often
# The station's own advert: a flood advert once a day, so that nodes on the mesh know it (its name
# and key) and can send it a direct message. Never while a net is open (it would compete with the
# net for airtime), and only once the radio says it went; a failed one is tried again after
# ADVERT_RETRY.
ADVERT_EVERY = 24 * 60 * MINUTE
ADVERT_RETRY = 10 * MINUTE
ADVERT_SETTLE = 2 * MINUTE  # none this soon after the station starts: the radio's real state is not known yet
ADVERT_QUIET_BEFORE = 10 * MINUTE  # none this close to a scheduled net's opening, which has the air first

CONTROL = ("OPEN", "DRILL", "EMERGENCY", "EXTEND", "CLOSE", "STOP", "UPGRADE")  # these take a member's callsign
UPGRADE_KEEP = 20  # upgrade holds remembered (announced, cancelled, reported), so each is acted on once
# Exactly 160 bytes as "KD5DX NetBot: @KJ5HST Cmds: ...", so it has no room for "news [n], event(s)".
HELP = ("Cmds: !net open|exercise|emergency [min], extend min, close, stop, status, rollcall, news, events, help. "
        "Check in: !net qni CALL NAME CITY")
# The same with ARES nets turned off on the website (contract 1.6): only the verbs that work.
HELP_NO_ARES = ("Cmds: !net open [min], extend min, close, stop, status, rollcall, news [n], event(s), help. "
                "Check in: !net qni CALL NAME CITY")
ARES_VERBS = ("DRILL", "EMERGENCY")  # the verbs that open an ARES net: an EmCom exercise, an emergency net
# While an emergency net (or an EmCom exercise, the drill kind) is open, help and status say so
# first, to everyone: the net runs under emergency protocols, and whoever needs help says what,
# where and how many. The console still has the commands.
EMERGENCY_HELP = ("EMERGENCY declared; emergency protocols in effect. Need help? Say what, where, how many. "
                  "Check in: !net qni CALL NAME CITY STATUS")
EXERCISE_HELP = ("EMCOM EXERCISE under emergency protocols. Need help (exercise)? Say what, where, how many. "
                 "Check in: !net qni CALL NAME CITY STATUS")
STATUS_OPENING = {"emergency": "EMERGENCY declared. Net under emergency protocols",
                  "drill": "EMCOM EXERCISE. Net under emergency protocols"}
# How a net's kind is named to people (the console's replies). The drill kind is an EmCom exercise.
KIND_NAMES = {"scheduled": "Scheduled net", "open": "Open net", "drill": "EmCom exercise", "emergency": "Emergency net"}
VISITOR_HELP = "This is {bot}, the club's net station. During a net, check in with: !net qni CALL NAME CITY. {url}"
DM_POINTER = "Commands go on the {channel} channel now: send !net help there."
NOT_EMERGENCY_CONTROL = "not-emergency-control"  # a ``command`` event's reason (contract 1.1)
EMERGENCY_ONLY = "Emergency nets are limited to the club's emergency net control list."
ARES_OFF = "ares-off"  # a ``command`` event's reason (contract 1.6)
ARES_OFF_TEXT = "ARES nets are turned off for this station."
# With a website from contract 1.8, an ARES net opens only when an Emergency coordinator
# activates it: by direct message, or (1.10) on the website's net console. Its net control runs
# it by direct message.
ACTIVATION_ONLY = "activation-only"
ACTIVATION_ONLY_TEXT = ("ARES nets are activated by an Emergency coordinator: on the club's net console, or by "
                        "direct message to the station.")
BY_DM = "net-control-by-dm"
UPGRADING = "upgrading"  # a ``command`` event's reason: no net opens while the station upgrades
BY_DM_TEXT = "This net is run by its net control by direct message."
REFUSED = {
    NOT_AN_OPERATOR: "Not authorized: your node name must include a member's callsign.",
    NOT_EMERGENCY_CONTROL: EMERGENCY_ONLY,
    ARES_OFF: ARES_OFF_TEXT,
    ACTIVATION_ONLY: ACTIVATION_ONLY_TEXT,
    BY_DM: BY_DM_TEXT,
    UPGRADING: UPGRADING_TEXT,
}
DM_FRESH = 10 * MINUTE  # a coordinator's or net control's direct message older than this does nothing
DMS_KEEP = 200  # direct messages remembered, so one the mesh delivers twice runs once
PURPOSE_MAX = 100
ACTIVATE_USAGE = "Usage: !net activate <passcode> emergency|exercise <net control callsign> [minutes] [purpose]"
# With a website from contract 1.10, a coordinator signed in to the website's console activates
# an ARES net there too, and may extend, close or stop the activated net from it.
CONSOLE_ACTIVATE_USAGE = "Usage: NET ACTIVATE EMERGENCY|EXERCISE <net control callsign> [minutes] [purpose]"
STALE_TEXT = "That message is more than 10 minutes old, or your radio's clock is wrong: send it again."
NET_CONTROL_VERBS = ("EXTEND", "CLOSE", "STOP", "STATUS", "ROLLCALL", "ROSTER")
# The website's bulletin (contract 1.9): anyone may ask, at any time, as for status.
NEWS_UNAVAILABLE = "News is not available right now."
NO_NEWS = "No news."
EVENTS_UNAVAILABLE = "Events are not available right now."
NO_EVENTS = "No events coming up."
# A bulletin older than this no longer covers the coming days (the website sends 31 days of
# them): with nothing left in it, "not available" is the truth, not "no events".
BULLETIN_STALE = 30 * 24 * 60 * MINUTE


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
    """A direct message to the station. With a website from contract 1.8, a coordinator's or
    net control's ``!net`` command for an ARES net; otherwise the sender is pointed to the
    channel (contract 1.3). The passcode in it was checked and masked before it got here
    (``aresgate``)."""
    key: str  # the sender's 6-byte public-key prefix, 12 hex
    text: str
    at: int | None = None  # when the sender's radio says it sent it (epoch ms)
    passcode: str | None = None  # the gate's verdict: ok, wrong, locked, unset, error; None if none was given
    wait_s: int = 0  # with "locked": how long that node must wait


@dataclass(frozen=True)
class ConsoleCommand:
    """A command an officer queued on the club's website console (``GET /commands``). The
    website has already checked who sent it, so it runs like a member's command on the channel,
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
class BulletinUpdate:
    """The website's news and coming events (contract 1.9), as the station last fetched them."""
    bulletin: Bulletin


@dataclass(frozen=True)
class Health:
    """What the runner knows about the radio and the website, for ``!net status``."""
    radio: str = "ok"
    internet: str = "ok"


@dataclass(frozen=True)
class Sent:
    """The radio took a channel message, so its ``net.message`` can now be recorded. A message
    that is dropped, held too long, refused or never sent is never recorded as said."""
    record: Emit


@dataclass(frozen=True)
class Adverted:
    """What became of the station's own advert (``SelfAdvert``): the radio sent it, or not."""
    ok: bool


@dataclass(frozen=True)
class PanelCommand:
    """A button pressed on the station's own panel (panel.py). The PIN only says the device may
    use the panel; who pressed is ``by``, which must be on the club's net control list, and the
    emergency list applies as to every command. It runs once per ``req_id`` (a Wi-Fi retry or a
    double tap), and its answer goes back to the panel: nothing is said on the air in answer."""
    req_id: str
    text: str  # ``NET OPEN 30``
    by: str


@dataclass(frozen=True)
class PanelSay:
    """Text typed on the panel to say on the net channel, as the station."""
    req_id: str
    text: str
    by: str


@dataclass(frozen=True)
class UpgradeFiles:
    """What the upgrader's files say (upgrade.py): the hold, if any, and its last run's result.
    The runner hands them over whenever either file changes, and once at start."""
    hold: Hold | None
    last: Last | None


@dataclass(frozen=True)
class ResyncNodes:
    """Send every repeater and room the station knows to the website again (``meshcorenet
    resync-nodes``), after the website's copy was lost."""


Input = Union[Tick, ChannelMessage, Heard, DirectMessage, ConsoleCommand, Advert, ConfigUpdate, Health, Sent, Adverted,
              PanelCommand, PanelSay, BulletinUpdate, UpgradeFiles, ResyncNodes]


# ---- actions --------------------------------------------------------------------------------

@dataclass(frozen=True)
class Send:
    """Post on the net channel. The radio sends it with ``sender_ts`` so that the station's
    own message, heard back from repeaters, matches the id it was published under. ``record``
    is its ``net.message``, for the website only once the radio has taken it (``Sent``). An
    answer to a command has none: it is not part of the net's record."""
    text: str
    sender_ts: int
    record: Emit | None = field(default=None, hash=False)


@dataclass(frozen=True)
class Reply:
    """A direct message to one node: only ever the pointer to the channel."""
    key: str
    text: str


@dataclass(frozen=True)
class Silence:
    """Drop anything still waiting to be sent."""


@dataclass(frozen=True)
class SelfAdvert:
    """Send the station's own advert as a flood, so that every node in range of a repeater learns
    its name and key. The radio reports back with ``Adverted``."""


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


@dataclass(frozen=True)
class PanelAnswer:
    """The answer to a panel request, for the page that asked (the runner hands it back)."""
    req_id: str
    reply: str
    accepted: bool  # did what was asked


@dataclass(frozen=True)
class RequestUpgrade:
    """An operator asked for an upgrade: touch the upgrader's request file (upgrade.py). The
    station never installs anything itself; it would be replacing its own program."""
    by: str


Action = Union[Send, Reply, Silence, Emit, Log, PanelAnswer, SelfAdvert, RequestUpgrade]


def site_view(before: list | None, name: str | None, kind: str, lat: float | None, lon: float | None) -> list:
    """What the website holds for a repeater or room once it has this sighting, as
    ``[name, type, lat, lon]``: its update keeps the name and the position it has when a sighting
    carries none. ``before`` is what it held, as this function gave it."""
    name = name or None
    if before is not None:
        name = name or before[0]
        if lat is None or lon is None:
            lat, lon = before[2], before[3]
    return [name, kind, lat, lon]


# A repeater with a GPS fix reports a position that wanders by a few metres from one advert to the
# next (BCW_B, 2026-12-18: 18 m, then 3 m). A move shorter than this is not news to the website.
MOVED_M = 100


def unchanged(before: list, view: list) -> bool:
    """Whether ``view`` would tell the website nothing it holds as ``before`` (both as site_view
    gives them): the same name and type, and the same position or one less than MOVED_M from it."""
    if before[:2] != view[:2]:
        return False
    if None in before[2:] or None in view[2:]:
        return before[2:] == view[2:]
    return km((before[2], before[3]), (view[2], view[3])) * 1000 < MOVED_M


def rekeyed(published: dict, nodes: dict) -> dict | None:
    """``published`` as a station before contract 1.14 kept it (by full key, ``[name, lat, lon]``),
    keyed instead by the website's 12-hex key, each entry what the website holds: a key's copies
    folded oldest first, as the website's update folded them. None when there is nothing to change."""
    if all(len(k) == 12 for k in published):
        return None
    out: dict[str, dict] = {}
    for key, p in sorted(published.items(), key=lambda kv: kv[1]["at"]):
        if len(p["sig"]) == 3:
            name, lat, lon = p["sig"]
            kind = (nodes.get(key) or {}).get("type", "repeater")
        else:
            name, kind, lat, lon = p["sig"]
        before = out.get(key[:12])
        out[key[:12]] = {"sig": site_view(before["sig"] if before else None, name, kind, lat, lon), "at": p["at"]}
    return out


def parse_command(text: str, *, bang: bool = False) -> tuple[str | None, str | None]:
    """``!net open 30`` or ``NET OPEN 30`` → ("OPEN", "30"); ``!net`` alone is help.

    On the net channel (``bang``) only ``!net`` starts a command, because there "net" is a
    word people say ("net starts at 7:30"). The website's console sends ``NET …`` and may
    send the ``!`` too.

    Quote marks around the whole message are dropped: someone who copies a command from
    instructions that quote it sends ``“!net drill 10”`` (a phone turns the quotes curly),
    and treating that as chat would ignore the command without a word."""
    parts = (text or "").strip().strip(QUOTES).split()
    if not parts:
        return None, None
    word = parts[0].upper()
    if word != "!NET" and (bang or word != "NET"):
        return None, None
    if len(parts) == 1:
        return "HELP", None
    verb = parts[1].upper()
    # An EmCom exercise is the drill kind: "!net exercise" is taught, "!net drill" still works.
    return ("DRILL" if verb == "EXERCISE" else verb), parts[2] if len(parts) > 2 else None


def said_by(call: str, text: str) -> str:
    """What goes on the air when someone speaks through the station (the panel's Say, a command
    typed on the website's console): their callsign in parentheses, then the text. The channel
    reads ``MCARC NetBot: (KJ5HST) Club party at 11``: MeshCore puts the station's own name and
    a colon in front of everything it sends, so the callsign cannot go inside the name."""
    return f"({call}) {text}"


def _dm_command(text: str) -> tuple[str | None, list[str]]:
    """``!net activate •••• emergency KJ5HST 90 Flooding`` → ("ACTIVATE", ["••••", "emergency", ...]).
    Only ``!net`` starts one."""
    parts = (text or "").strip().strip(QUOTES).split()
    if len(parts) < 2 or parts[0].upper() != "!NET":
        return None, []
    return parts[1].upper(), parts[2:]


def _minutes(arg: str | None, default: int | None) -> int | None:
    if arg is None:
        return default
    if not arg.isdigit() or not 1 <= int(arg) <= MAX_MINUTES:
        return None
    return int(arg)


class Engine:
    def __init__(self, station: str, config: NetConfig, *, now: int, node_name: str | None = None,
                 here: tuple[float, float] | None = None, state: dict | None = None):
        self.station = station
        self.config = config
        self.node_name = node_name or config.node_name
        # Where the station's own radio is, from the node's settings (the runner says, and keeps it
        # across restarts). The hops of a sender with no position are measured back from here.
        self.here = here
        self.health = Health()
        self.bulletin: Bulletin | None = None  # not part of the state: the runner keeps it in the store
        self.hold: Hold | None = None  # the upgrader's files: read again by the runner after a restart
        self.last_upgrade: Last | None = None
        self._said_held: set[str] = set()  # holds already logged as holding back a scheduled net, or expired
        self._pending: list[Action] = []
        self._started = now
        if state is None:
            # "pins" is no longer used (contract 1.3); it stays so that older code still loads this state.
            self.s: dict[str, Any] = {"v": STATE_VERSION, "since": now, "handled": {}, "orphans": [], "pins": {},
                                      "nodes": {}, "published": {}, "net": None, "console": [], "commands": [],
                                      "answered": {}, "answers": [], "busy": False, "panel": [], "says": [],
                                      "dms": [], "advert_at": None, "advert_tried": None,
                                      "upgrade": {"announced": [], "cancelled": {}, "reported": []}}
        else:
            if state.get("v") != STATE_VERSION:
                raise ValueError(f"engine state version {state.get('v')!r} is not {STATE_VERSION}")
            self.s = copy.deepcopy(state)
            self.s.setdefault("console", [])  # state saved before console commands existed
            self.s.setdefault("commands", [])  # ... and before commands came on the channel
            self.s.setdefault("answered", {})
            self.s.setdefault("answers", [])
            self.s.setdefault("busy", False)
            self.s.setdefault("panel", [])  # state saved before the panel had controls
            self.s.setdefault("says", [])
            self.s.setdefault("dms", [])  # state saved before direct messages were commands again
            self.s.setdefault("advert_at", None)  # ... and before the station sent adverts
            self.s.setdefault("advert_tried", None)
            self.s.setdefault("upgrade", {"announced": [], "cancelled": {}, "reported": []})  # ... and upgrades
            moved = rekeyed(self.s["published"], self.s["nodes"])  # ... and before contract 1.14
            if moved is not None:
                self._pending.append(Log("info", f"repeaters and rooms sent to the website: {len(self.s['published'])} "
                                                 f"records by full key are now {len(moved)} by the website's 12-hex "
                                                 f"key; none is sent again"))
                self.s["published"] = moved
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
        elif isinstance(inp, PanelCommand):
            out += self._panel(inp, now)
        elif isinstance(inp, PanelSay):
            out += self._panel_say(inp, now)
        elif isinstance(inp, Sent):
            out.append(inp.record)
        elif isinstance(inp, Adverted):
            out += self._adverted(inp, now)
        elif isinstance(inp, Advert):
            out += self._advert(inp, now)
        elif isinstance(inp, ConfigUpdate):
            self._keep_orphans(inp.config)
            self.config = inp.config
        elif isinstance(inp, Health):
            self.health = inp
        elif isinstance(inp, BulletinUpdate):
            self.bulletin = inp.bulletin
        elif isinstance(inp, UpgradeFiles):
            out += self._upgrade_files(inp, now)
        elif isinstance(inp, ResyncNodes):
            out += self._resync_nodes(now)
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
        self.s["answered"] = {k: v for k, v in self.s["answered"].items()
                              if now - v < (DM_POINTER_COOLDOWN if k.startswith("dm:") else ANSWER_COOLDOWN)}
        return out + self._self_advert(now) + self._upgrade_tick(now)

    def _self_advert(self, now: int) -> list[Action]:
        """The daily advert, when it is due: none sent yet, or the last one ADVERT_EVERY ago. Not
        in the station's first ADVERT_SETTLE, while a net is open or within ADVERT_QUIET_BEFORE of a
        scheduled one, or while the radio is down; and not again within ADVERT_RETRY of a try the
        radio has not confirmed."""
        if self.net is not None or self.health.radio != "ok" or now - self._started < ADVERT_SETTLE:
            return []
        if any(o.opens_at - ADVERT_QUIET_BEFORE <= now < o.closes_at for o in self.config.occurrences):
            return []
        last, tried = self.s["advert_at"], self.s["advert_tried"]
        if last is not None and now - last < ADVERT_EVERY:
            return []
        if tried is not None and now - tried < ADVERT_RETRY:
            return []
        self.s["advert_tried"] = now
        return [SelfAdvert()]

    def _adverted(self, inp: Adverted, now: int) -> list[Action]:
        if inp.ok:
            self.s["advert_at"] = now
            return [Log("info", "sent the station's daily flood advert, so nodes on the mesh know it")]
        return [Log("warning", f"the station's advert was not sent; trying again in {ADVERT_RETRY // MINUTE} min")]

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
                held, logs = self._upgrade_gate(True, f"{occ.title} is due", now)
                out += logs
                if held:
                    if nid not in self._said_held:
                        self._said_held.add(nid)
                        out.append(Log("warning", f"{occ.title} is due but the station is upgrading: it opens once "
                                                  "the upgrade is done"))
                    continue
                out += self._open(self._new_net(nid, "scheduled", occ.title, occ.opens_at, occ.closes_at, now,
                                                until=occ.until_local, net_slug=occ.net_slug, date=occ.date), now)
            elif what in (schedule.MISSED, schedule.SKIPPED):
                out += self._not_held(occ, nid, what, now)
        return out

    def _announce(self, now: int) -> list[Action]:
        net = self.net
        template = self._wording().announce
        if not template:  # an emergency net, from a website older than contract 1.4
            return []
        ann = self.config.announcements
        cadence = ann.emergency_every_minutes if net["kind"] in EMCOMM_KINDS else None
        if cadence:
            every = Announcements(mode="every", count=None, every_minutes=cadence, include_new=ann.include_new)
            times = schedule.announcement_times(net["opened_at"], net["closes_at"], every, capped=False)
        else:
            times = schedule.announcement_times(net["opened_at"], net["closes_at"], ann)
        last = net["last_announce_at"] or net["opened_at"]
        due = [t for t in times if last < t <= now]
        if not due:
            return []
        lateness = cadence * MINUTE // 2 if cadence else ANNOUNCE_LATENESS
        if cadence:
            heard = net.get("last_heard_at")
            if heard is not None and now - heard < QUIET_BEFORE_ANNOUNCE and now - due[-1] <= lateness:
                return []  # traffic is flowing: wait for a quiet minute, and try again on the next tick
        net["last_announce_at"] = due[-1]
        if not cadence and ann.mode == "count" and net["announced"] >= (ann.count or 0):
            return []
        if not cadence and net["sent"] >= schedule.CHANNEL_MESSAGES_MAX - 1:  # the closing always has room
            return [Log("warning", f"net {net['id']}: {schedule.CHANNEL_MESSAGES_MAX} channel messages; "
                                   "no more announcements")]
        if now - due[-1] > lateness:
            why = "the channel was never quiet for a minute" if cadence else "the station was not running"
            return [Log("info", f"net {net['id']}: skipped an announcement due {(now - due[-1]) // 1000} s ago: {why}")]
        net["announced"] += 1
        new = [c["station"] for c in self._visible(net["checkins"][net["new_from"]:])]
        net["new_from"] = len(net["checkins"])
        return self._say(now, template, {"new": new if ann.include_new else []})

    # ---- opening and closing ----------------------------------------------------------------

    def _new_net(self, nid: str, kind: str, title: str, opens_at: int, closes_at: int, now: int, *, until: str,
                 net_slug: str | None = None, date: str | None = None, opened_by: str | None = None) -> dict:
        return {"id": nid, "kind": kind, "title": title, "net_slug": net_slug, "date": date, "opens_at": opens_at,
                "closes_at": closes_at, "opened_at": now, "opened_by": opened_by, "until": until,
                "checkins": [], "seen": [], "unpublished": [], "heard": [], "locs": {},
                "announced": 0, "last_announce_at": None, "new_from": 0, "sent": 0, "last_heard_at": None}

    def _open(self, net: dict, now: int) -> list[Action]:
        self.s["net"] = net
        data = {"net": net["id"], "kind": net["kind"], "title": net["title"], "channel": self.config.channel,
                "opens_at": net["opens_at"], "closes_at": net["closes_at"]}
        if net["kind"] == "scheduled":
            data.update(net_slug=net["net_slug"], date=net["date"])
        if net["opened_by"]:
            data["opened_by"] = net["opened_by"]
        for k in ("activated_by", "activated_node", "ncs", "ncs_node", "purpose"):  # contract 1.7
            if net.get(k):
                data[k] = net[k]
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
                  "count": len(self._visible(net["checkins"])),
                  "ncs": net.get("ncs") or net.get("opened_by") or "", "purpose": net.get("purpose") or ""}
        text = render(template, values, sender=self.node_name, lists=lists)
        if text is None and values["purpose"]:  # a long purpose must not cost the message itself
            text = render(template, {**values, "purpose": ""}, sender=self.node_name, lists=lists)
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
        sender, body = split_sender(m.text)
        if sender == self.node_name:
            return []
        if self.net:
            self.net["last_heard_at"] = now  # anything said, a command included, is traffic to wait for
        verb, arg = parse_command(body, bang=True)
        if verb is not None and verb != "QNI":
            return self._channel_command(m, sender, body, verb, arg, now)
        net = self.net
        if not net:
            if verb == "QNI":
                return self._checkin_with_no_net(m, sender, now)
            return []  # outside a net, channel chatter is not logged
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
        elif not self.config.publish_messages and net["kind"] not in self.config.publish_all:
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
        via = resolve(path, self._nodes(), tuple(start) if start else None, self.here)
        return [Emit("net.reception", now, {"net": net["id"], "msg": h.msg, "observer": self.station,
                                            "hash_size": h.hash_size, "path": path,
                                            "via": via, "snr": h.snr, "rssi": h.rssi})]

    # ---- nodes ------------------------------------------------------------------------------

    def known_nodes(self) -> list[Node]:
        """Every node the station has heard advertise, as paths.resolve takes them."""
        return self._nodes()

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
        # Contract 1.14: a repeater or room goes up when it is new, or when what the website holds
        # for it would change; never only because time passed, or because the radio's contact list
        # was read again. Kept by the website's key, so one heard under two full keys that share
        # their first 6 bytes (35 were, on 2026-12-15) goes up once. Contract 1.15: a move under
        # MOVED_M is no change, measured from what was sent, so a slow drift still goes up.
        key12 = key[:12]
        before = self.s["published"].get(key12)
        view = site_view(before["sig"] if before else None, a.name, a.type, lat, lon)
        if before and unchanged(before["sig"], view):
            return []
        self.s["published"][key12] = {"sig": view, "at": now}
        # A node with no clock set advertises 1970; the website would refuse the whole batch.
        advert_at = a.advert_at if a.advert_at and EPOCH_MS_MIN <= a.advert_at <= EPOCH_MS_MAX else None
        return [Emit("node.seen", now, {"key": key12, "name": a.name or None, "type": a.type, "lat": lat,
                                        "lon": lon, "advert_at": advert_at})]

    def _resync_nodes(self, now: int) -> list[Action]:
        """Every repeater and room sent to the website, sent again as the website held it: once per
        12-hex key, with the name and position it kept when a later sighting carried none (a node's
        own record holds only its latest sighting). Then only changes go up, as before."""
        sent = self.s["published"]
        for p in sent.values():
            p["at"] = now
        return [Log("info", f"resync: {len(sent)} repeaters and rooms sent to the website again")] + [
            Emit("node.seen", now, {"key": k, "name": p["sig"][0], "type": p["sig"][1], "lat": p["sig"][2],
                                    "lon": p["sig"][3], "advert_at": None})
            for k, p in sorted(sent.items())]

    # ---- commands ---------------------------------------------------------------------------

    def _direct(self, dm: DirectMessage, now: int) -> list[Action]:
        """A direct message. With a website from contract 1.8: the Emergency Coordinator's command
        (it carries the passcode, checked and masked by ``aresgate``), or the net control's
        command for the activated ARES net that is open. Anything else, and everything from an
        older website, is not a command: the sender is pointed to the channel (contract 1.3)."""
        if self.config.ares_coordinators is None:
            return self._dm_pointer(dm, now)
        verb, rest = _dm_command(dm.text)
        net = self.net
        coordinator = dm.passcode is not None
        for_net_control = verb in NET_CONTROL_VERBS and net is not None and bool(net.get("activated_by"))
        if verb is None or not (coordinator or for_net_control or verb in ("ACTIVATE", "NCS")):
            return self._dm_pointer(dm, now)
        key = dm.key.lower()
        mid = f"{key}:{dm.at}:{dm.text}"
        if mid in self.s["dms"]:
            return []  # the mesh delivered it twice
        self.s["dms"] = (self.s["dms"] + [mid])[-DMS_KEEP:]
        stale = dm.at is None or now - dm.at > DM_FRESH
        if coordinator or verb in ("ACTIVATE", "NCS"):
            return self._coordinator_dm(dm, key, verb, rest, stale, now)
        return self._net_control_dm(dm, key, verb, rest, stale, now)

    def _dm_answer(self, key: str, text: str, now: int, *, refusal: bool) -> list[Action]:
        """Answer a direct message by direct message. Refusals at most once a minute per node."""
        if refusal:
            if not self._due(f"dmr:{key}", now):
                return []
            self.s["answered"][f"dmr:{key}"] = now
        return [Reply(key, text[:150])]

    def _dm_event(self, call: str, key: str, text: str, accepted: bool, reason: str | None, now: int) -> Emit:
        return Emit("command", now, {"from_call": call[:20], "key_fp": key, "text": text[:500],
                                     "accepted": accepted, "reason": reason, "via": "dm"})

    def _unique_node(self, call: str) -> str | None:
        """The one node heard whose name carries ``call``, as 12 hex; None if none or several."""
        found = {n.key[:12] for n in self._nodes() if operator_call(n.name, (call,)) is not None}
        return found.pop() if len(found) == 1 else None

    def _coordinator_dm(self, dm: DirectMessage, key: str, verb: str, rest: list[str], stale: bool,
                        now: int) -> list[Action]:
        """``!net activate``, ``!net ncs`` or ``!net close`` from the Emergency Coordinator."""
        node = self._node_keyed(key)
        who = operator_call(node.name, self.config.ares_coordinators) if node else None
        call = who or (node.name if node and node.name else key)
        refusal = None
        if not self.config.ares:
            refusal = (ARES_OFF, ARES_OFF_TEXT)
        elif stale:
            refusal = ("stale", STALE_TEXT)
        elif dm.passcode is None:
            refusal = ("usage", ACTIVATE_USAGE)
        elif dm.passcode == "unset":
            refusal = ("no-passcode", "No ARES passcode is set on this station.")
        elif dm.passcode == "locked":
            refusal = ("locked-out", f"Too many wrong passcodes from your node: try again in "
                                     f"{max(1, -(-dm.wait_s // 60))} min.")
        elif dm.passcode != "ok":
            refusal = ("wrong-passcode", "Wrong passcode.")
        elif node is None:
            refusal = ("no-advert", "The station has not heard your node's advert: send one, then try again.")
        elif who is None:
            refusal = ("not-a-coordinator", "Your node's name must include a coordinator's callsign.")
        if refusal:
            return [self._dm_event(call, key, dm.text, False, refusal[0], now),
                    Log("warning", f"refused {dm.text!r} by direct message from {key} ({call}): {refusal[0]}")
                    ] + self._dm_answer(key, refusal[1], now, refusal=True)
        net = self.net
        actions: list[Action] = []
        if verb == "ACTIVATE":
            actions, reply, done = self._activate(who, key, rest[1:], now, ACTIVATE_USAGE)
        elif verb == "NCS":
            calls = callsigns(rest[1]) if len(rest) > 1 else []
            if not net or not net.get("activated_by"):
                reply, done = "No activated net is open.", False
            elif len(calls) != 1 or calls[0] != rest[1].upper():
                reply, done = "Usage: !net ncs <passcode> <net control callsign>", False
            else:
                net["ncs"], net["ncs_node"] = calls[0], self._unique_node(calls[0])
                actions = [Emit("net.control", now, {"net": net["id"], "ncs": net["ncs"], "ncs_node": net["ncs_node"],
                                                     "by": who, "by_node": key, "why": "handoff"})]
                reply, done = f"Net control is now {net['ncs']}" + (
                    f", node {net['ncs_node']}." if net["ncs_node"] else ": their first direct message fixes their node."), True
        elif verb == "CLOSE":
            if not net or not net.get("activated_by"):
                reply, done = "No activated net is open.", False
            else:
                actions, reply, done = self._close(now, "closed_early"), "Closed.", True
        else:
            reply, done = ACTIVATE_USAGE, False
        return ([self._dm_event(who, key, dm.text, done, None, now),
                 Log("info", f"{dm.text!r} by direct message from {who} ({key}): {reply}")]
                + actions + self._dm_answer(key, reply, now, refusal=not done))

    def _activate(self, ec: str, key: str | None, words: list[str], now: int,
                  usage: str) -> tuple[list[Action], str, bool]:
        """Open the ARES net the coordinator ``ec`` activates: ``words`` is ``kind call [minutes]
        [purpose]``. ``key`` is the node the direct message came from, or None from the website's
        console (1.10), where the website's sign-in says who the coordinator is."""
        if len(words) < 2:
            return [], usage, False
        kind = {"emergency": "emergency", "exercise": "drill", "drill": "drill"}.get(words[0].lower())
        calls = callsigns(words[1])
        if kind is None or len(calls) != 1 or calls[0] != words[1].upper():
            return [], usage, False
        tail = words[2:]
        minutes = DEFAULT_MINUTES
        if tail and tail[0].isdigit():
            minutes = _minutes(tail[0], DEFAULT_MINUTES)
            tail = tail[1:]
        if minutes is None:
            return [], usage, False
        if self.net:
            return [], f"Already open: {self.net['title']} until {self.net['until']}.", False
        held, logs = self._upgrade_gate(True, "an ARES net was activated", now)
        if held:
            return logs, UPGRADING_TEXT, False
        ncs = calls[0]
        closes = now + minutes * MINUTE
        until = format_until(closes, self.config.timezone)
        net = self._new_net(schedule.net_id(self.station, now), kind, self._title(now), now, closes, now,
                            until=until, opened_by=ec)
        net.update(activated_by=ec, activated_node=key, ncs=ncs, ncs_node=self._unique_node(ncs),
                   purpose=" ".join(tail)[:PURPOSE_MAX] or None)
        actions = logs + self._open(net, now)
        reply = f"{KIND_NAMES[kind]} open until {until}. Net control {ncs}" + (
            f", node {net['ncs_node']}." if net["ncs_node"] else ": their first direct message fixes their node.")
        return actions, reply, True

    def _net_control_dm(self, dm: DirectMessage, key: str, verb: str, rest: list[str], stale: bool,
                        now: int) -> list[Action]:
        """The net control's command for the activated net that is open. Their first direct
        message fixes their node (``net.control`` pinned); after that only that node may."""
        net = self.net
        node = self._node_keyed(key)
        call = net["ncs"]
        refusal = None
        if stale:
            refusal = ("stale", STALE_TEXT)
        elif net.get("ncs_node") and key != net["ncs_node"]:
            refusal = ("not-net-control", "Only the net control may run this net by direct message.")
        elif not net.get("ncs_node") and (node is None or operator_call(node.name, (call,)) is None):
            refusal = ("not-net-control", "Only the net control may run this net by direct message.")
        if refusal:
            who = node.name if node and node.name else key
            return [self._dm_event(who, key, dm.text, False, refusal[0], now)] + self._dm_answer(
                key, refusal[1], now, refusal=True)
        out: list[Action] = []
        if not net.get("ncs_node"):
            net["ncs_node"] = key
            out.append(Emit("net.control", now, {"net": net["id"], "ncs": call, "ncs_node": key, "by": call,
                                                 "by_node": key, "why": "pinned"}))
        actions, replies, done = self._command(verb, rest[0] if rest else None, call, now)
        out.append(self._dm_event(call, key, dm.text, done, None, now))
        answers = [a for r in (replies or ["Done."]) for a in self._dm_answer(key, r, now, refusal=False)]
        return out + actions + answers

    def _dm_pointer(self, dm: DirectMessage, now: int) -> list[Action]:
        """A direct message that is not a command (contract 1.3). Its sender is pointed to the
        channel, at most once every 10 minutes."""
        key = dm.key.lower()
        if not self._due(f"dm:{key}", now, DM_POINTER_COOLDOWN):
            return []
        self.s["answered"][f"dm:{key}"] = now
        node = self._node_keyed(key)
        return [Log("info", f"direct message from {key} ({node.name if node else 'no advert heard'}): "
                            f"{dm.text[:60]!r}; pointed to the channel"),
                Reply(key, DM_POINTER.format(channel=self.config.channel))]

    def _channel_command(self, m: ChannelMessage, sender: str, body: str, verb: str, arg: str | None,
                         now: int, via: str | None = None) -> list[Action]:
        """A ``!net`` command heard on the net channel: run it once, tell the website, and
        answer on the channel. ``via``: "panel" for one typed in the panel's Say box."""
        if not self._first_time(m):
            return []
        return self._as_channel_command(sender, body, verb, arg, now, via=via)[0]

    def _as_channel_command(self, sender: str, body: str, verb: str, arg: str | None, now: int, *,
                            via: str | None = None, event: bool = True) -> tuple[list[Action], bool]:
        """Run ``body`` as ``sender``'s command on the channel, under the channel's rules, answered
        on the channel: what it does, and whether it did what was asked (the console's
        ``accepted``). ``event``: tell the website with a ``command`` event; a command typed on
        the console is told as its ``console.command`` instead (contract 1.12)."""
        call = operator_call(sender, self.config.operators)
        who = call or self._who(sender)
        reason = None
        if verb in CONTROL:
            if call is None:
                reason = NOT_AN_OPERATOR
            elif self._ares_refusal(verb):
                reason = self._ares_refusal(verb)
            elif self._emergency_refused(verb, call):
                reason = NOT_EMERGENCY_CONTROL
        out: list[Action] = []
        if reason is None and verb in OPENING:
            held, logs = self._upgrade_gate(verb == "EMERGENCY", "an emergency net was opened", now)
            out += logs
            reason = UPGRADING if held else None
        if event:
            out += [Emit("command", now, {"from_call": who[:20], "text": body[:500], "accepted": reason is None,
                                          "reason": reason} | ({"via": via} if via else {}))]
        if reason:
            out.append(Log("warning", f"refused {body!r} on the channel from {sender!r}: {reason}"))
            return out + self._answer(sender, who, verb, REFUSED[reason], now), False
        if verb == "STATUS":
            return out + self._answer(sender, who, verb, self._status(now, visible=True), now), True
        if verb in ("ROLLCALL", "ROSTER"):
            if not self.net:
                return out + self._answer(sender, who, verb, "No net open.", now), False
            calls = [c["station"] for c in self._visible(self.net["checkins"])]
            return out + self._answer(sender, who, verb, f"Roll call ({len(calls)}): {{calls}}", now,
                                      lists={"calls": calls}), True
        if verb == "NEWS":
            news = self.bulletin.news if self.bulletin else None
            found = bool(news) and (arg is None or (arg.isdigit() and 1 <= int(arg) <= len(news)))
            return out + self._news(sender, who, arg, now), found
        if verb in ("EVENT", "EVENTS"):
            return out + self._events(sender, who, verb, now), bool(self._coming(now))
        if verb not in CONTROL:  # help, or a word the station does not know
            return out + self._answer(sender, who, "HELP", self._help(call), now,
                                      values={"bot": self.node_name, "url": self.config.live_url}), verb == "HELP"
        actions, replies, done = self._command(verb, arg, call, now)
        if any(isinstance(a, Send) for a in actions):
            replies = []  # the net's own opening or closing message is the answer
        answers = self._answer(sender, who, verb, replies[0], now, limited=not done) if replies else []
        return out + actions + answers, done

    # ---- the website's bulletin: news and coming events (contract 1.9) -------------------------

    def _news(self, sender: str, who: str, arg: str | None, now: int) -> list[Action]:
        """``!net news``: the headlines' lead topics, numbered, in one message. ``!net news N``:
        that one's whole headline, shortened to fit, and its link. Each N, a wrong one included,
        is its own question, so someone reading through them is not told to wait a minute."""
        news = self.bulletin.news if self.bulletin else None
        key = "NEWS" if arg is None else f"NEWS {arg[:10].upper()}"
        if news is None:
            return self._answer(sender, who, key, NEWS_UNAVAILABLE, now)
        if not news:
            return self._answer(sender, who, key, NO_NEWS, now)
        if arg is None:
            items = [f"{i} {n.headline}" for i, n in enumerate(news, 1)]
            return self._answer(sender, who, key, "News: {news}", now, lists={"news": items})
        if not arg.isdigit() or not 1 <= int(arg) <= len(news):
            return self._answer(sender, who, key, f"Usage: !net news [1-{len(news)}]", now)
        n = news[int(arg) - 1]
        link = " " + n.url.removeprefix("https://")
        return self._answer(sender, who, key, shorten(n.title, self._room(who) - len(link.encode())) + link, now)

    def _events(self, sender: str, who: str, verb: str, now: int) -> list[Action]:
        """``!net event``: the next net or event, with where. ``!net events``: as many of the
        coming ones as fit in one message, and how many more."""
        coming = self._coming(now)
        if coming is None:
            return self._answer(sender, who, verb, EVENTS_UNAVAILABLE, now)
        if not coming:
            return self._answer(sender, who, verb, NO_EVENTS, now)
        room = self._room(who)
        if verb == "EVENT":
            e = coming[0]
            head = f"Next: {self._when(e, short=False)} "
            text = head + e.title + (f", {e.where}" if e.where else "")
            if len(text.encode()) > room:
                text = head + shorten(e.title, room - len(head.encode()))
            return self._answer(sender, who, verb, text, now)
        items = [f"{self._when(e, short=True)} {e.title}" for e in coming]
        for shown in range(len(items), 0, -1):
            more = f" +{len(items) - shown} more" if shown < len(items) else ""
            text = "; ".join(items[:shown]) + more
            if len(text.encode()) <= room:
                return self._answer(sender, who, verb, text, now)
        more = f" +{len(items) - 1} more" if len(items) > 1 else ""
        return self._answer(sender, who, verb, shorten(items[0], room - len(more.encode())) + more, now)

    def _coming(self, now: int) -> list[Event] | None:
        """The bulletin's nets and events that have not begun (an all-day one: not ended), or
        None when the station has no bulletin, or one too old to cover the coming days."""
        b = self.bulletin
        if b is None or (not any(e.until > now for e in b.events) and now - b.generated_at > BULLETIN_STALE):
            return None
        return [e for e in b.events if e.until > now]

    def _room(self, who: str) -> int:
        """The bytes an answer's text has, after the station's name and ``@WHO``."""
        return MESSAGE_MAX_BYTES - channel_bytes(self.node_name, "@" + who + " ")

    def _when(self, e: Event, *, short: bool) -> str:
        """``Sun 12/6 7:00 PM`` (``short``: ``Sun 12/6 7PM``, ``7:30PM``); all day: ``Sat 6/27``,
        or ``Sat 6/27-6/28`` over several days. In the club's time zone."""
        tz = ZoneInfo(self.config.timezone)
        t = datetime.fromtimestamp(e.at / 1000, tz)
        day = f"{t:%a} {t.month}/{t.day}"
        if e.all_day:
            last = datetime.fromtimestamp((e.until - 1) / 1000, tz)
            return day + (f"-{last.month}/{last.day}" if last.date() > t.date() else "")
        hour, half = t.hour % 12 or 12, "AM" if t.hour < 12 else "PM"
        if short:
            return f"{day} {hour}{'' if t.minute == 0 else f':{t.minute:02d}'}{half}"
        return f"{day} {hour}:{t.minute:02d} {half}"

    def _checkin_with_no_net(self, m: ChannelMessage, sender: str, now: int) -> list[Action]:
        """``!net qni`` with no net open: say so, and when the next one is."""
        if not self._first_time(m):
            return []
        return self._no_net_to_check_in(sender, now)

    def _no_net_to_check_in(self, sender: str, now: int) -> list[Action]:
        return [Log("info", f"check-in from {sender!r} with no net open")] + self._answer(
            sender, self._who(sender), "QNI", f"No net open. {self._next(now)}", now)

    def _first_time(self, m: ChannelMessage) -> bool:
        """Whether this command is new: the mesh can deliver one message twice, and a second
        ``!net extend 15`` must not extend again. A command heard during a net is also kept
        out of its record, copies included."""
        mid = message_id(m.sender_ts, m.text)
        if mid in self.s["commands"]:
            return False
        self.s["commands"] = (self.s["commands"] + [mid])[-COMMANDS_KEEP:]
        if self.net:
            self.net["unpublished"].append(mid)
        return True

    @staticmethod
    def _who(sender: str) -> str:
        """How an answer names the person who asked: the callsign in their node's name, else
        the name itself."""
        found = callsigns(sender)
        return found[0] if found else (sender or "unknown")

    def _due(self, key: str, now: int, cooldown: int = ANSWER_COOLDOWN) -> bool:
        last = self.s["answered"].get(key)
        return last is None or now - last >= cooldown

    def _answer(self, sender: str, who: str, verb: str, template: str, now: int, *, limited: bool = True,
                values: dict | None = None, lists: dict | None = None) -> list[Action]:
        """Answer a command on the channel, within the airtime limits, as ``@WHO text``.

        ``limited`` (questions and refusals): once per sender per command word a minute; a
        repeat inside the minute is skipped, and the answer it already had is on the channel.
        They get at most 6 answers a minute, all senders together. The request that finds them
        used up gets ONE busy notice, so whoever asked learns why there is no answer; after
        that, nothing until a limited answer goes out again. Either way the command itself has
        already run, and the log says what was skipped.

        Not limited: the confirmation of an accepted control command (extend, close, …). Net
        control must always learn that it worked, so a rush of questions cannot crowd it out;
        it still counts toward the 6. An answer is not part of a net's record: no
        ``net.message``, and its copies heard back are not published either."""
        key = f"{sender.lower()}|{verb}"
        if limited and not self._due(key, now):
            return [Log("info", f"not answered on the channel: {sender!r} asked {verb} again within a minute")]
        recent = [t for t in self.s["answers"] if now - t < ANSWER_WINDOW]
        self.s["answers"] = recent
        if limited and len(recent) >= ANSWERS_MAX:
            if self.s["busy"]:
                return [Log("warning", f"not answered on the channel: {ANSWERS_MAX} answers in the last minute "
                                       f"already, and the busy notice has gone ({sender!r}, {verb})")]
            self.s["busy"] = True
            return [Log("warning", f"not answered on the channel: {ANSWERS_MAX} answers in the last minute "
                                   f"already; said busy once ({sender!r}, {verb})")] + \
                self._say_answer(who, BUSY.format(max=ANSWERS_MAX), verb, now)
        out = self._say_answer(who, template, verb, now, values=values, lists=lists)
        if any(isinstance(a, Send) for a in out):
            if limited:
                self.s["answered"][key] = now
            self.s["answers"].append(now)
            if limited:  # a control confirmation sent past the cap leaves the rush's notice spent
                self.s["busy"] = False
        return out

    def _say_answer(self, who: str, template: str, verb: str, now: int, *, values: dict | None = None,
                    lists: dict | None = None) -> list[Action]:
        """One message on the channel addressed to ``who``, within 160 bytes (the name goes
        first if it fits), kept out of the net's record."""
        prefix = "@" + who.replace("{", "(").replace("}", ")") + " "
        text = render(prefix + template, values or {}, sender=self.node_name, lists=lists)
        if text is None:
            text = render(template, values or {}, sender=self.node_name, lists=lists)
        if text is None:
            return [Log("error", f"an answer to {verb} would not fit in 160 bytes, so it was not sent: "
                                 f"{template!r}")]
        ts = now // 1000
        if self.net:
            self.net["unpublished"].append(message_id(ts, f"{self.node_name}: {text}"))
        return [Send(text, ts)]

    def _next(self, now: int) -> str:
        nxt = schedule.next_occurrence(self.config.occurrences, now)
        return f"Next: {nxt.date} {format_until(nxt.opens_at, self.config.timezone)}." if nxt else "None scheduled."

    def _help(self, call: str | None) -> str:
        """``help``'s answer: the emergency first while an emergency net or an exercise is open."""
        kind = self.net["kind"] if self.net else None
        if kind == "emergency":
            return EMERGENCY_HELP
        if kind == "drill":
            return EXERCISE_HELP
        return self._commands_help() if call else VISITOR_HELP

    def _commands_help(self) -> str:
        """The member's list of commands: without the ARES verbs when ARES nets are off."""
        return HELP if self.config.ares and self.config.ares_coordinators is None else HELP_NO_ARES

    def _status(self, now: int, *, visible: bool = False) -> str:
        """``status``'s answer. On the channel (``visible``) the hidden stations are not counted,
        as in the announcements."""
        health = f"Radio {self.health.radio}, internet {self.health.internet}."
        net = self.net
        if not net:
            return f"Idle. {self._next(now)} {health}"
        left = max(0, round((net["closes_at"] - now) / MINUTE))
        count = len(self._visible(net["checkins"]) if visible else net["checkins"])
        opening = STATUS_OPENING.get(net["kind"])
        if opening:
            return f"{opening} until {net['until']}: {left} min left, {count} in. {health}"
        return f"{net['kind'].capitalize()} net open until {net['until']}, {left} min left, {count} in. {health}"

    def _console(self, cmd: ConsoleCommand, now: int) -> list[Action]:
        """A command from the website console. The website hands a command out on every poll
        until it hears the result, so an id seen before is skipped: each command runs once.

        With a website from contract 1.10 a coordinator (``by`` on ``ares_coordinators``, which the
        website sets from who is signed in) may also activate an ARES net here, and extend, close
        or stop the activated net that is open.

        From 1.12 a text with the channel's ``!`` (``!net news 4``) is a channel command an officer
        typed: it runs as if ``by`` had sent it on the channel (``_console_typed``). The buttons
        send ``NET …``, without it, and answer here only, as before. ``!net activate`` and ``!net
        ncs`` keep their meaning here (1.10, as ``NET ACTIVATE``) and never go on the air: they
        carry the ARES passcode on the channel."""
        if cmd.id in self.s["console"]:
            return []
        self.s["console"] = (self.s["console"] + [cmd.id])[-CONSOLE_KEEP:]
        by = cmd.by.strip().upper()[:20] or "CONSOLE"
        typed, typed_arg = parse_command(cmd.text, bang=True)
        verb, arg = parse_command(cmd.text)
        refusal = self._ares_refusal(verb)
        # A coordinator runs an activated net from here as by direct message, so neither the
        # net-control-by-dm rule nor the emergency list (not theirs to pass) applies to them.
        coordinator_runs = refusal == BY_DM and self._is_coordinator(by)
        if typed is not None and typed not in PASSCODE_VERBS:
            actions, replies, done = self._console_typed(cmd.text, by, typed, typed_arg, now)
        elif verb is None:
            actions, replies, done = [], [f"Not a command: {cmd.text[:60]!r}. {self._commands_help()}"], False
        elif verb == "ACTIVATE" and self.config.ares_coordinators is not None:
            actions, reply, done = self._console_activate(cmd.text, by, now)
            replies = [reply]
        elif refusal and not coordinator_runs:
            actions, replies, done = [], [REFUSED[refusal]], False
        elif not coordinator_runs and self._emergency_refused(verb, by):
            actions, replies, done = [], [EMERGENCY_ONLY], False
        else:
            held, actions = (self._upgrade_gate(verb == "EMERGENCY", "an emergency net was opened", now)
                             if verb in OPENING else (False, []))
            if held:
                replies, done = [UPGRADING_TEXT], False
            else:
                more, replies, done = self._command(verb, arg, by, now)
                actions += more
        reply = "\n".join(replies)[:1000]
        return [Emit("console.command", now, {"id": cmd.id, "by": by, "text": cmd.text[:500], "reply": reply,
                                              "accepted": done}),
                Log("info", f"console {cmd.text!r} from {by}: {reply}")] + actions

    def _is_coordinator(self, call: str) -> bool:
        coordinators = self.config.ares_coordinators
        return coordinators is not None and call.upper() in coordinators

    def _console_activate(self, text: str, by: str, now: int) -> tuple[list[Action], str, bool]:
        """``NET ACTIVATE EMERGENCY|EXERCISE <net control> [minutes] [purpose]`` from the website's
        console (1.10): as the coordinator's direct message, from ``by``, with no node."""
        if not self.config.ares:
            return [], ARES_OFF_TEXT, False
        if not self._is_coordinator(by):
            return [], f"{by} is not an Emergency coordinator, so cannot activate an ARES net.", False
        words = (text or "").strip().strip(QUOTES).split()[2:]
        return self._activate(by, None, words, now, CONSOLE_ACTIVATE_USAGE)

    def _console_typed(self, text: str, by: str, verb: str, arg: str | None,
                       now: int) -> tuple[list[Action], list[str], bool]:
        """A ``!net`` command an officer typed on the website's console (contract 1.12), run as if
        ``by`` had sent it on the channel (the operator, 2026-12-05: "execute as if run from
        anywhere else"). It goes on the air first with their callsign, ``(KJ5HST) !net news 4``,
        then runs as theirs under the channel's rules, and the station answers on the channel.
        The same answers, one per line, are the console's reply. ``!net qni CALL …`` checks CALL
        in to the open net, entered by ``by``. Like everything said through the station it is
        refused, never cut, when it would not fit."""
        typed = text.strip()
        said = said_by(by, typed)
        refusal = self._say_refusal(typed, said, now)
        if refusal is not None:
            return [Log("info", f"console command from {by} not said: {refusal}")], [refusal], False
        self.s["says"].append(now)
        ts = now // 1000
        mid = message_id(ts, f"{self.node_name}: {said}")  # the id its copies are heard back under
        out: list[Action] = [Send(said, ts)]
        if verb == "QNI" and self.net:
            more, replies, done = self._console_checkin(mid, typed, by, now)
            return out + more, replies, done
        if self.net:
            self.net["unpublished"].append(mid)  # a command is not part of the net's record
        if verb == "QNI":
            more, done = self._no_net_to_check_in(by, now), False
        else:
            more, done = self._as_channel_command(by, typed, verb, arg, now, event=False)
        return out + more, self._said(more), done

    @staticmethod
    def _said(actions: list[Action]) -> list[str]:
        """What these actions say on the channel, and why an answer they owed was not said."""
        lines = []
        for a in actions:
            if isinstance(a, Send):
                lines.append(a.text)
            elif isinstance(a, Log) and a.message.startswith("not answered on the channel"):
                lines.append(a.message[0].upper() + a.message[1:])
        return lines

    def _console_checkin(self, mid: str, typed: str, by: str, now: int) -> tuple[list[Action], list[str], bool]:
        """``!net qni CALL NAME CITY`` typed on the console while a net is open: CALL is checked in,
        entered by ``by``, under the message that went on the air (its copies heard back are its
        receptions). With no callsign in it, ``by`` checks in. A station already in has made a
        comment, as on the channel."""
        net = self.net
        net["seen"].append(mid)
        station = identify(typed, by)
        loc = location(typed, None)
        if loc:
            net["locs"][mid] = [loc["lat"], loc["lon"]]
        if station in {c["station"] for c in net["checkins"]}:
            kind, replies, done = "comment", [f"{station} is already checked in."], False
            if not self.config.publish_messages and net["kind"] not in self.config.publish_all:
                net["unpublished"].append(mid)
                return [], replies, done
        else:
            net["checkins"].append({"station": station, "sender": self.node_name, "at": now, "msg": mid})
            kind, replies, done = "checkin", [f"Checked in: {station}, entered by {by}."], True
        return [Emit("net.message", now, {"net": net["id"], "msg": mid, "sender": self.node_name,
                                          "text": typed[:500], "kind": kind, "station": station[:40],
                                          "grid": find_grid(typed), "loc": loc, "hops": None, "snr": None,
                                          "by": by})], replies, done

    # ---- upgrades (upgrade.py) ---------------------------------------------------------------

    def _active_hold(self, now: int) -> Hold | None:
        """The upgrader's hold, while it holds: not cancelled, and not past its end."""
        hold = self.hold
        if hold is None or now >= hold.ends_at() or hold.id in self.s["upgrade"]["cancelled"]:
            return None
        return hold

    def _upgrade_gate(self, emergency: bool, why: str, now: int) -> tuple[bool, list[Action]]:
        """Whether an upgrade keeps a net from opening now, and what to log. In the countdown an
        emergency (an ARES activation, an emergency net, or a scheduled net coming due) cancels
        the upgrade instead, and opens: the operator's rule is that an emergency beats an upgrade.
        Once the install has begun there is nothing to cancel, so everything waits."""
        hold = self._active_hold(now)
        if hold is None:
            return False, []
        if emergency and hold.phase == COUNTDOWN:
            return False, self._cancel_hold(hold, why)
        return True, []

    def _cancel_hold(self, hold: Hold, why: str) -> list[Action]:
        cancelled = self.s["upgrade"]["cancelled"]
        cancelled[hold.id] = why
        while len(cancelled) > UPGRADE_KEEP:
            del cancelled[next(iter(cancelled))]
        return [Log("warning", f"upgrade to {hold.to} cancelled: {why}")]

    def _upgrade_files(self, inp: UpgradeFiles, now: int) -> list[Action]:
        """The upgrader's files changed. A new countdown is said on the channel once, unless a net
        is open, which cancels it (the upgrader checked, but a net may have opened since)."""
        self.hold, self.last_upgrade = inp.hold, inp.last
        out: list[Action] = []
        hold = self._active_hold(now)
        u = self.s["upgrade"]
        if hold is not None and hold.id not in u["announced"]:
            u["announced"] = (u["announced"] + [hold.id])[-UPGRADE_KEEP:]
            if self.net:
                out += self._cancel_hold(hold, "a net is open")
            elif hold.phase == COUNTDOWN:
                out += [Send(countdown_text(hold.to), now // 1000),
                        Log("info", f"upgrade to {hold.to} in {(hold.started_at + 60_000 - now) // 1000} s: "
                                    "said on the channel; no net opens until it is done")]
            else:
                out.append(Log("info", f"upgrading to {hold.to}: no net opens until it is done"))
        return out + self._upgrade_tick(now)

    def _upgrade_tick(self, now: int) -> list[Action]:
        """A hold that ran out is logged once; an upgrade's result is said once, when the hold has
        lifted, the radio is up and no net is open (it waits for those), and only if it is recent."""
        out: list[Action] = []
        hold = self.hold
        if hold is not None and now >= hold.ends_at() and hold.id not in self._said_held:
            self._said_held.add(hold.id)
            out.append(Log("warning", f"the hold for the upgrade to {hold.to} ran out: nets may open again"))
        last, u = self.last_upgrade, self.s["upgrade"]
        if last is None or last.result not in REPORTED_RESULTS or last.id in u["reported"]:
            return out
        if now - last.at > REPORT_WITHIN_MS:
            u["reported"] = (u["reported"] + [last.id])[-UPGRADE_KEEP:]
            return out + [Log("info", f"the upgrade to {last.to} ({last.result}) is too old to announce")]
        if self._active_hold(now) or self.net or self.health.radio != "ok":
            return out
        u["reported"] = (u["reported"] + [last.id])[-UPGRADE_KEEP:]
        return out + [Send(ready_text(last), now // 1000), Log("info", f"upgrade to {last.to}: {last.result}, said")]

    def _upgrade_request(self, call: str, now: int) -> tuple[list[Action], list[str], bool]:
        """``!net upgrade`` or the panel's button: the station checks what it can (the upgrader
        checks again, and looks for a release), then asks the upgrader."""
        if self._active_hold(now):
            return [], ["An upgrade is already under way."], False
        if self.net:
            return [], ["No upgrade while a net is open."], False
        soon = [o for o in self.config.occurrences if o.opens_at - NET_MARGIN_MS <= now < o.closes_at]
        if soon:
            at = format_until(soon[0].opens_at, self.config.timezone)
            return [], [f"No upgrade: {soon[0].title} opens at {at}."], False
        if self.health.radio != "ok":
            return [], ["No upgrade while the radio is not connected."], False
        return [RequestUpgrade(call), Log("info", f"{call} asked for an upgrade")], [
            "Checking for a new release. If there is one, I will announce the upgrade 60 seconds ahead."], True

    def upgrade_view(self, now: int) -> dict:
        """What the station made of the upgrader's files, for ``status.json`` and the panel."""
        hold, last, u = self.hold, self.last_upgrade, self.s["upgrade"]
        view: dict[str, Any] = {"hold": None, "last": None}
        if hold is not None:
            state = ("cancelled" if hold.id in u["cancelled"] else "expired" if now >= hold.ends_at()
                     else hold.phase)
            view["hold"] = {"id": hold.id, "to": hold.to, "from": hold.came_from, "state": state,
                            "reason": u["cancelled"].get(hold.id), "ends_at": hold.ends_at()}
        if last is not None:
            view["last"] = {"id": last.id, "to": last.to, "from": last.came_from, "result": last.result, "at": last.at}
        return view

    # ---- the station's panel ------------------------------------------------------------------

    def _panel_again(self, req_id: str) -> PanelAnswer | None:
        """The answer already given to this request: a retry runs nothing again."""
        for rid, reply, accepted in self.s["panel"]:
            if rid == req_id:
                return PanelAnswer(req_id, reply, accepted)
        return None

    def _panel_answer(self, req_id: str, reply: str, accepted: bool) -> PanelAnswer:
        self.s["panel"] = (self.s["panel"] + [[req_id, reply, accepted]])[-PANEL_KEEP:]
        return PanelAnswer(req_id, reply, accepted)

    def _not_operator(self, by: str) -> str:
        return f"{by or 'That callsign'} is not on the club's net control list."

    def _panel(self, cmd: PanelCommand, now: int) -> list[Action]:
        """A button on the station's panel, decided here as a console command is, plus the checks
        the console gets elsewhere: the website signs in the officer and hands each command out
        under an id, so for the panel both the operator check and running once live here."""
        again = self._panel_again(cmd.req_id)
        if again is not None:
            return [again]
        by = cmd.by.strip().upper()[:20]
        verb, arg = parse_command(cmd.text)
        actions: list[Action] = []
        reason = None
        if by not in self.config.operators:
            reason, replies, done = NOT_AN_OPERATOR, [self._not_operator(by)], False
        elif verb not in PANEL_VERBS:
            replies, done = [f"Not a panel command: {cmd.text[:60]!r}."], False
        elif self._ares_refusal(verb):
            reason = self._ares_refusal(verb)
            replies, done = [REFUSED[reason]], False
        elif self._emergency_refused(verb, by):
            reason, replies, done = NOT_EMERGENCY_CONTROL, [EMERGENCY_ONLY], False
        elif verb in OPENING and self.health.radio != "ok":
            replies, done = ["The radio is not connected, so no net can be opened."], False
        else:
            held, actions = (self._upgrade_gate(verb == "EMERGENCY", "an emergency net was opened", now)
                             if verb in OPENING else (False, []))
            if held:
                reason, replies, done = UPGRADING, [UPGRADING_TEXT], False
            else:
                more, replies, done = self._command(verb, arg, by, now)
                actions += more
        reply = "\n".join(replies)[:1000]
        return [Emit("command", now, {"from_call": by or "?", "text": cmd.text[:500], "accepted": done,
                                      "reason": reason, "via": "panel"}),
                Log("info", f"panel {cmd.text!r} from {by}: {reply}")] + actions + [
            self._panel_answer(cmd.req_id, reply, done)]

    def _say_refusal(self, typed: str, said: str, now: int) -> str | None:
        """Why a text someone typed for the air (the panel's Say, a command typed on the website's
        console) may not go out as ``said``, or None. They share one limit on the air: at most
        SAYS_PER_MINUTE in any minute."""
        self.s["says"] = [t for t in self.s["says"] if now - t < MINUTE]
        size = channel_bytes(self.node_name, said)
        if not typed:
            return "There is nothing to say."
        if any(ord(c) < 32 or ord(c) == 127 for c in typed):
            return "Say it on one line, with no control characters."
        if parse_command(typed, bang=True)[0] in PASSCODE_VERBS:
            return NEVER_ON_AIR  # these carry the ARES passcode: never said on the air
        if size > MESSAGE_MAX_BYTES:
            return (f"Too long: {size} bytes with the station's name and your callsign in front, and the "
                    f"most is {MESSAGE_MAX_BYTES}. Shorten it.")
        if len(self.s["says"]) >= SAYS_PER_MINUTE:
            return f"At most {SAYS_PER_MINUTE} messages a minute: wait a moment."
        if self.health.radio != "ok":
            return "The radio is not connected."
        return None

    def _panel_say(self, say: PanelSay, now: int) -> list[Action]:
        """Say something on the channel from the panel. Never through ``_say``: that needs an open
        net, fills templates, and counts against a net's announcements, so Says would silence
        them. Too long is refused, never cut.

        The callsign of whoever typed it goes on the air in front of the text ("MCARC NetBot:
        (KJ5HST) Club party at 11"), so listeners know who is speaking through the station."""
        again = self._panel_again(say.req_id)
        if again is not None:
            return [again]
        by = say.by.strip().upper()[:20]
        typed = say.text.strip()
        text = said_by(by, typed)  # what goes on the air, after the station's name
        if by not in self.config.operators:
            refusal = self._not_operator(by)
        else:
            refusal = self._say_refusal(typed, text, now)
        if refusal is not None:
            return [Log("info", f"panel say from {by} refused: {refusal}"),
                    self._panel_answer(say.req_id, refusal, False)]
        self.s["says"].append(now)
        ts = now // 1000
        net = self.net
        record = None
        if net:  # part of the net's record, once the radio has taken it
            record = Emit("net.message", now, {
                "net": net["id"], "msg": message_id(ts, f"{self.node_name}: {text}"), "sender": self.node_name,
                "text": text, "kind": "bot", "station": self.config.club_call, "grid": None, "loc": None, "hops": 0,
                "snr": None, "by": by})
        where = f"net {net['id']}" if net else "no net open: not recorded"
        out: list[Action] = [Send(text, ts, record=record), Log("info", f"panel say from {by} ({where}): {text!r}"),
                             self._panel_answer(say.req_id, "On its way to the channel.", True)]
        verb, arg = parse_command(typed, bang=True)
        if verb is not None and verb != "QNI":
            # A command typed in Say runs as if its typist had sent it on the channel (the operator,
            # 2026-12-05: "Run it, answer on the air"): it goes out as typed, then the station runs
            # it as theirs and answers on the channel. A check-in stays text: the station is not them.
            out += self._channel_command(ChannelMessage(text, ts), by, typed, verb, arg, now, via="panel")
        return out

    def _ares_refusal(self, verb: str | None) -> str | None:
        """Why a command on the channel, from the console or from the panel is refused for ARES
        reasons, or None:
        - ``ares-off`` (1.6): it opens an ARES net (an EmCom exercise or an emergency net) while
          the website has them off. A net of those kinds already open runs to its end.
        - ``activation-only`` (1.8): it opens an ARES net, which only the Emergency
          Coordinator's direct message does.
        - ``net-control-by-dm`` (1.8): it extends, closes or stops an activated net, which its
          net control does by direct message (and the coordinator can close).
        From 1.10 the console lets a coordinator past the last one, and activates for them
        (``_console``)."""
        if verb in ARES_VERBS:
            if not self.config.ares:
                return ARES_OFF
            if self.config.ares_coordinators is not None:
                return ACTIVATION_ONLY
        net = self.net
        if verb in ("EXTEND", "CLOSE", "STOP") and net is not None and net.get("activated_by"):
            return BY_DM
        return None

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
        """Run one command for an authorized operator: the actions it takes, its answers (on
        the channel, or in the website console's result), and whether it did what was asked
        (the console's ``accepted``): False for "Already open", "No net open." and a usage
        answer."""
        net = self.net
        reply = lambda text: ([], [text], False)  # noqa: E731  a refusal
        answer = lambda text: ([], [text], True)  # noqa: E731

        if verb == "UPGRADE":
            return self._upgrade_request(call, now)
        if verb in ("OPEN", "DRILL", "EMERGENCY"):
            if net:
                return reply(f"Already open: {net['title']} until {net['until']}.")
            minutes = _minutes(arg, DEFAULT_MINUTES)
            if minutes is None:
                return reply(f"Usage: !net {verb.lower()} [minutes, 1-{MAX_MINUTES}]")
            closes = now + minutes * MINUTE
            until = format_until(closes, self.config.timezone)
            kind = verb.lower()
            opened = self._open(self._new_net(schedule.net_id(self.station, now), kind, self._title(now), now,
                                              closes, now, until=until, opened_by=call), now)
            return opened, [f"{KIND_NAMES.get(kind, kind)} open until {until}."], True

        if verb in ("ROLLCALL", "ROSTER"):
            if not net:
                return reply("No net open.")
            calls = [c["station"] for c in net["checkins"]]
            return [], chunk(f"Roll call ({len(calls)}):", calls), True

        if verb == "STATUS":
            return answer(self._status(now))

        if verb in ("EXTEND", "CLOSE", "STOP") and not net:
            return reply("No net open.")
        if verb == "EXTEND":
            minutes = _minutes(arg, None)
            if minutes is None:
                return reply(f"Usage: !net extend minutes (1-{MAX_MINUTES})")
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
