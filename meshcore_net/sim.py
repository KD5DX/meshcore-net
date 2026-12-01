"""A pretend mesh: run a whole net through the engine with no radio and no website.

Each scenario is a script of what the radio would hear (adverts, channel messages, the raw
packets that carried them, direct messages), at fixed times. The simulator feeds it to the
engine with a tick every 10 seconds, numbers the events the way the outbox will, and
returns them as contract v1 ``POST /events`` batches, plus a transcript for people.

``net1`` is net #1 (2026-11-23, the first on-air net on the MCARC channel) as v0.2 would
have run it: the stations, repeaters, hop counts, SNRs and paths are net #1's results (its
report, docs/net-0001/07-report-tables.png); the times are moved into Monday's scheduled
19:30-20:30 window; and the members' messages carry the check-in tag, because v0.2's
opening asks for it (v0.1 counted any first message). Repeater positions are approximate,
read off the report's map. Nothing here is a recording: net #1's packets were not kept.

``drill`` runs an EmCom exercise commanded on the channel (``!net exercise 40``): a check-in
before it opens, a stop refused to someone who is not a member, a status anyone may ask, an
extension the mesh delivers twice (it runs once), a roll call, a check-in the older way, and
traffic just before the 30-minute announcement.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from zoneinfo import ZoneInfo

from .checkin import message_id
from .contract import EVENTS_MAX_PER_BATCH, SCHEMA
from .engine import (Advert, ChannelMessage, DirectMessage, Emit, Engine, Heard, Input, Log, Reply, Send, Silence,
                     Tick)
from .netconfig import NetConfig, example_json
from .schedule import MINUTE

SECOND = 1000
TICK = 10 * SECOND
DEFAULT_STATION = "kd5dx-test"  # the website's test station (docs/contract), so the output can be replayed


def node_key(prefix: str, name: str) -> str:
    """A made-up public key that starts with ``prefix``, the same every run."""
    return (prefix + sha256(name.encode()).hexdigest())[:64]


@dataclass(frozen=True)
class Repeater:
    name: str
    prefix: str  # the start of its key: what path hashes match
    lat: float
    lon: float

    @property
    def key(self) -> str:
        return node_key(self.prefix, self.name)


# Net #1's repeaters. Cedar Hill and Mirage share the 1-byte hash c7, so a 1-byte path through
# Cedar Hill is ambiguous and has to be resolved by distance. No repeater starts with 1d56:
# net #1's first hop for AI5KC was never resolved, and stays that way here.
NET1_REPEATERS = [
    Repeater("KJ5HST Repeater", "a5f0", 29.505, -98.915),
    Repeater("Big Dog Repeater", "b712", 29.355, -99.017),
    Repeater("Cedar Hill", "c71e", 29.353, -98.993),
    Repeater("Mirage", "c79b", 29.95, -98.62),
    Repeater("Castroville Airport Rep", "3a44", 29.340, -98.844),
    Repeater("KJ5NZT_RPTR1", "5e80", 29.400, -98.790),
    Repeater("Dunlay3", "d3a7", 29.362, -99.005),
    Repeater("StoneHill_Repeater", "e1c2", 29.375, -98.760),
    Repeater("Lytle", "4c09", 29.208, -98.735),
]
_R = {r.name: r for r in NET1_REPEATERS}


def hops(size: int, *names: str) -> tuple[str, ...]:
    """A path as the packet carries it: each repeater's first ``size`` bytes, or a bare hash."""
    return tuple(_R[n].prefix[: 2 * size] if n in _R else n for n in names)


@dataclass
class Scenario:
    name: str
    config: NetConfig
    start: int
    end: int
    steps: list[tuple[int, Input]] = field(default_factory=list)
    body: dict = field(default_factory=dict)  # the website's GET /config answer that ``config`` was read from

    def at(self, t: int, inp: Input) -> None:
        self.steps.append((t, inp))

    def channel(self, t: int, text: str, *, hops_: int, snr: float, paths: list[tuple[int, tuple[str, ...], float]],
                resend: bool = False) -> None:
        """A message on the channel and the packets that carried it (hash size, path, SNR)."""
        ts = t // SECOND
        self.at(t, ChannelMessage(text, ts, hops_, snr))
        mid = message_id(ts, text)
        for i, (size, path, path_snr) in enumerate(paths):
            self.at(t + 200 * i, Heard(mid, size, path, path_snr, int(-60 - (15 - path_snr) * 3)))
        if resend:  # a repeater floods it again later: same message, same id
            self.at(t + 900, ChannelMessage(text, ts, hops_ + 1, snr - 3))
            self.at(t + 900, Heard(mid, *paths[0][:2], paths[0][2] - 3, -110))


def net1() -> Scenario:
    t0 = 1_795_483_800_000  # Monday 2026-11-23 19:30 Central: net #1's evening, in v0.2's scheduled slot
    occ = {"net_slug": "mesh-net", "title": "MCARC Mesh Net", "date": "2026-11-23", "opens_at": t0,
           "closes_at": t0 + 60 * MINUTE, "until_local": "8:30 PM"}
    body = example_json([occ], generated_at=t0 - 60 * MINUTE)
    s = Scenario("net1", NetConfig.parse(body), t0 - 15 * MINUTE, t0 + 61 * MINUTE, body=body)
    for i, r in enumerate(NET1_REPEATERS):
        s.at(t0 - 12 * MINUTE + i * 20 * SECOND, Advert(r.key, r.name, "repeater", r.lat, r.lon,
                                                        t0 - 12 * MINUTE + i * 20 * SECOND))
    s.at(t0 - 3 * MINUTE, Advert(node_key("6b", "KJ5NZT_COMP1"), "KJ5NZT_COMP1", "companion", 29.397, -98.792))
    m = t0 + 20 * MINUTE  # 19:50, when net #1's check-ins came in
    s.channel(m + 12 * SECOND, "AI5KC: AI5KC James EL09oj #MCARCNET", hops_=6, snr=13.8, paths=[
        (2, hops(2, "1d56", "KJ5NZT_RPTR1", "StoneHill_Repeater", "Lytle", "Big Dog Repeater", "KJ5HST Repeater"),
         13.8)])
    s.channel(m + 40 * SECOND, "GED-1: QNI GN All", hops_=2, snr=13.0, paths=[
        (1, hops(1, "Big Dog Repeater", "KJ5HST Repeater"), 13.0)])
    s.channel(m + 65 * SECOND, "KJ5NZT_COMP1: Brian EL09oj #MCARCNET", hops_=2, snr=12.5, resend=True, paths=[
        (1, hops(1, "KJ5NZT_RPTR1", "Dunlay3"), 12.5),
        (1, hops(1, "KJ5NZT_RPTR1", "Castroville Airport Rep", "Cedar Hill", "KJ5HST Repeater"), 6.25)])
    s.channel(m + 100 * SECOND, "AI5KC: GN, George.", hops_=6, snr=13.5, paths=[
        (2, hops(2, "1d56", "KJ5NZT_RPTR1", "StoneHill_Repeater", "Lytle", "Big Dog Repeater", "KJ5HST Repeater"),
         13.5)])
    return s


OPERATOR_KEY = node_key("a1b2c3d4e5f6", "KJ5HST Terrell")


def drill() -> Scenario:
    """An EmCom exercise commanded on the channel: a check-in before it opens, a refused stop from
    someone who is not a member, a status anyone may ask, an extend the mesh delivers twice
    (it runs once), a check-in the older way, and traffic just before the 30-minute
    announcement, which waits for a quiet minute. In an exercise the traffic is published."""
    t0 = 1_796_173_200_000  # Tuesday 2026-12-01 19:00 Central: no scheduled net
    body = example_json([], generated_at=t0 - 60 * MINUTE)
    s = Scenario("drill", NetConfig.parse(body), t0 - MINUTE, t0 + 47 * MINUTE, body=body)
    via = [(1, hops(1, "KJ5HST Repeater"), 9.0)]
    s.at(t0 - 50 * SECOND, Advert(OPERATOR_KEY, "KJ5HST Terrell", "companion", 29.57, -98.88))
    s.at(t0 - 40 * SECOND, Advert(node_key("5a", "W5XYZ Sam"), "W5XYZ Sam", "companion"))
    s.at(t0 - 30 * SECOND, Advert(_R["KJ5HST Repeater"].key, "KJ5HST Repeater", "repeater", 29.505, -98.915))
    s.channel(t0 - 20 * SECOND, "AI5KC: !net qni AI5KC James Castroville", hops_=1, snr=9.0, paths=via)
    s.channel(t0, "KJ5HST Terrell: !net exercise 40", hops_=1, snr=10.0, paths=via)
    s.channel(t0 + 2 * MINUTE, "AI5KC: !net qni AI5KC James Castroville safe", hops_=1, snr=9.0, paths=via)
    s.channel(t0 + 3 * MINUTE, "GED-1: QNI George #MCARCNET", hops_=1, snr=8.0,
              paths=[(1, hops(1, "KJ5HST Repeater"), 8.0)])
    s.channel(t0 + 4 * MINUTE, "W5XYZ Sam: !net stop", hops_=1, snr=7.0, paths=via)
    s.channel(t0 + 5 * MINUTE, "W5XYZ Sam: !net status", hops_=1, snr=7.0, paths=via)
    s.channel(t0 + 8 * MINUTE, "KJ5HST Terrell: !net extend 5", hops_=1, snr=10.0, paths=via, resend=True)
    s.channel(t0 + 9 * MINUTE, "KJ5HST Terrell: !net rollcall", hops_=1, snr=10.0, paths=via)
    s.channel(t0 + 29 * MINUTE + 40 * SECOND, "AI5KC: Shelter at the high school needs water, 40 cots",
              hops_=1, snr=9.0, paths=via)
    return s


SCENARIOS: dict[str, Callable[[], Scenario]] = {"net1": net1, "drill": drill}


@dataclass
class Result:
    station: str
    events: list[dict]
    transcript: list[str]

    def batches(self) -> list[dict]:
        return [{"schema": SCHEMA, "station": self.station, "events": self.events[i:i + EVENTS_MAX_PER_BATCH]}
                for i in range(0, len(self.events), EVENTS_MAX_PER_BATCH)]


def run(scenario: Scenario, station: str = DEFAULT_STATION) -> Result:
    cfg = scenario.config
    tz = ZoneInfo(cfg.timezone)
    engine = Engine(station, cfg, now=scenario.start)
    events: list[dict] = []
    transcript: list[str] = []
    clock = lambda t: datetime.fromtimestamp(t / 1000, tz).strftime("%H:%M:%S")  # noqa: E731

    def feed(inp: Input, now: int) -> None:
        if isinstance(inp, ChannelMessage):
            transcript.append(f"{clock(now)}  << {inp.text}   ({inp.hops} hops)")
        elif isinstance(inp, DirectMessage):
            transcript.append(f"{clock(now)}  << DM from {inp.key}: {inp.text}")
        for a in engine.handle(inp, now):
            if isinstance(a, Emit):
                events.append({"seq": len(events) + 1, "type": a.type, "at": a.at, "data": a.data})
            elif isinstance(a, Send):
                transcript.append(f"{clock(now)}  >> {engine.node_name}: {a.text}")
                if a.record is not None:  # no radio here: every message counts as sent
                    events.append({"seq": len(events) + 1, "type": a.record.type, "at": a.record.at,
                                   "data": a.record.data})
            elif isinstance(a, Reply):
                transcript.append(f"{clock(now)}  >> DM to {a.key}: {a.text}")
            elif isinstance(a, Silence):
                transcript.append(f"{clock(now)}  -- silence")
            elif isinstance(a, Log):
                transcript.append(f"{clock(now)}  !! {a.level}: {a.message}")

    steps = sorted(scenario.steps, key=lambda s: s[0])
    i = 0
    t = scenario.start
    while t <= scenario.end:
        while i < len(steps) and steps[i][0] <= t:
            feed(steps[i][1], steps[i][0])
            i += 1
        feed(Tick(), t)
        t += TICK
    return Result(station, events, transcript)
