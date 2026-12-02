"""The config the club's website sends a station (contract v1.4, ``GET /config``).

The schedule, wording, channel, tag, operators and the emergency net control list all come
from the website, so the same install serves any club. ``NetConfig.parse`` is strict: a config that does not parse is
refused and the station keeps running from the copy it has, which is what the contract
asks of a 503 too (never read a broken config as "no nets").
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SCHEMA = 1
KINDS = ("scheduled", "open", "drill", "emergency")


class ConfigError(ValueError):
    """The website's config does not have the shape contract v1 promises."""


@dataclass(frozen=True)
class Announcements:
    mode: str  # "count": `count` announcements spaced across the window; "every": one each `every_minutes`
    count: int | None
    every_minutes: int | None
    include_new: bool  # name the stations that checked in since the last announcement
    # Drill and emergency nets announce on their own cadence, uncapped, waiting for a quiet
    # channel (contract 1.4). None from a website older than 1.4: they use the cadence above.
    emergency_every_minutes: int | None = None


@dataclass(frozen=True)
class Wording:
    open: str
    close: str
    # None for an emergency net from a website older than 1.4, which sends no emergency
    # announcement: such a net does not announce.
    announce: str | None = None


@dataclass(frozen=True)
class Occurrence:
    net_slug: str
    title: str
    date: str
    opens_at: int  # epoch ms, UTC: the website does the time-zone arithmetic
    closes_at: int
    until_local: str  # the close time for people, e.g. "8:30 PM"


@dataclass(frozen=True)
class NetConfig:
    timezone: str
    club_call: str
    channel: str
    checkin_tag: str
    live_url: str
    operators: tuple[str, ...]
    # The only callsigns that may open, extend, close or stop an emergency net (contract 1.1).
    # None when the website is older than 1.1 and does not send the list: emergency nets are
    # then open to every operator, as they were before.
    emergency_operators: tuple[str, ...] | None
    hidden_stations: tuple[str, ...]
    publish_messages: bool
    announcements: Announcements
    wording: dict[str, Wording] = field(hash=False)
    occurrences: tuple[Occurrence, ...]
    generated_at: int = 0
    # The station id the website knows this credential as (contract 1.2). None from a website
    # older than 1.2.
    station: str | None = None
    # The net kinds whose every channel message is sent and published, whatever
    # publish_messages says (contract 1.4; mcarc.org sends drill and emergency). Empty from a
    # website older than 1.4: publish_messages decides for every net, as before.
    publish_all: tuple[str, ...] = ()
    # Whether the club runs ARES nets: EmCom exercises (the drill kind) and emergency nets
    # (contract 1.6). False: the station refuses to open them. True from a website older than
    # 1.6, which sends no such field: those nets are allowed, as they were before.
    ares: bool = True
    # The callsigns that may activate an ARES net by direct message, with the station's
    # passcode (contract 1.8). None from a website older than 1.8: ARES nets are then opened
    # as before 1.8, on the channel and from the console by the emergency list.
    ares_coordinators: tuple[str, ...] | None = None

    @property
    def node_name(self) -> str:
        """The station's node name, which MeshCore puts in front of every message it sends."""
        return f"{self.club_call.strip() or 'KD5DX'} NetBot"

    @classmethod
    def parse(cls, obj: Any) -> NetConfig:
        r = _Reader(obj, "config")
        if r.get("schema", int) != SCHEMA:
            raise ConfigError(f"config.schema: unsupported (this station speaks schema {SCHEMA})")
        tz = r.get("timezone", str)
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ConfigError(f"config.timezone: unknown time zone {tz!r}") from e
        a = _Reader(r.get("announcements", dict), "config.announcements")
        mode = a.get("mode", str)
        if mode not in ("count", "every"):
            raise ConfigError("config.announcements.mode: must be count or every")
        announcements = Announcements(
            mode=mode,
            count=a.get("count", int) if mode == "count" else None,
            every_minutes=a.get("every_minutes", int) if mode == "every" else None,
            include_new=a.get("include_new", bool),
            emergency_every_minutes=_optional_minutes(a, "emergency_every_minutes"),
        )
        w = _Reader(r.get("wording", dict), "config.wording")
        wording = {}
        for kind in KINDS:
            k = _Reader(w.get(kind, dict), f"config.wording.{kind}")
            optional = kind == "emergency" and "announce" not in k.obj  # before 1.4
            wording[kind] = Wording(open=k.get("open", str), close=k.get("close", str),
                                    announce=None if optional else k.get("announce", str))
        occurrences = []
        for i, raw in enumerate(r.get("occurrences", list)):
            o = _Reader(raw, f"config.occurrences[{i}]")
            occ = Occurrence(net_slug=o.get("net_slug", str), title=o.get("title", str), date=o.get("date", str),
                             opens_at=o.get("opens_at", int), closes_at=o.get("closes_at", int),
                             until_local=o.get("until_local", str))
            if occ.closes_at <= occ.opens_at:
                raise ConfigError(f"config.occurrences[{i}].closes_at: must be after opens_at")
            occurrences.append(occ)
        return cls(
            timezone=tz,
            club_call=r.get("club_call", str),
            channel=r.get("channel", str),
            checkin_tag=r.get("checkin_tag", str),
            live_url=r.get("live_url", str),
            operators=tuple(c.upper() for c in _strings(r.get("operators", list), "config.operators")),
            emergency_operators=_emergency_operators(r),
            hidden_stations=tuple(_strings(r.get("hidden_stations", list), "config.hidden_stations")),
            publish_messages=r.get("publish_messages", bool),
            announcements=announcements,
            wording=wording,
            occurrences=tuple(sorted(occurrences, key=lambda o: o.opens_at)),
            generated_at=r.get("generated_at", int),
            station=r.get("station", str) if "station" in r.obj else None,
            publish_all=_publish_all(r),
            ares=r.get("ares", bool) if "ares" in r.obj else True,
            ares_coordinators=_ares_coordinators(r),
        )


class _Reader:
    def __init__(self, obj: Any, path: str):
        if not isinstance(obj, dict):
            raise ConfigError(f"{path}: must be an object")
        self.obj, self.path = obj, path

    def get(self, key: str, kind: type) -> Any:
        v = self.obj.get(key)
        ok = isinstance(v, kind) and not (kind is int and isinstance(v, bool))
        if not ok:
            raise ConfigError(f"{self.path}.{key}: must be {kind.__name__}")
        return v


def _emergency_operators(r: _Reader) -> tuple[str, ...] | None:
    """Optional (added in contract 1.1), but never empty: the website answers 503 rather than
    send an empty list, so an empty one is a broken config, and the station keeps its copy."""
    if "emergency_operators" not in r.obj:
        return None
    calls = tuple(c.upper() for c in _strings(r.get("emergency_operators", list), "config.emergency_operators"))
    if not calls:
        raise ConfigError("config.emergency_operators: must name at least one callsign")
    return calls


def _ares_coordinators(r: _Reader) -> tuple[str, ...] | None:
    """Optional (added in contract 1.8); when given, at least one callsign."""
    if "ares_coordinators" not in r.obj:
        return None
    calls = tuple(c.upper() for c in _strings(r.get("ares_coordinators", list), "config.ares_coordinators"))
    if not calls:
        raise ConfigError("config.ares_coordinators: must name at least one callsign")
    return calls


def _publish_all(r: _Reader) -> tuple[str, ...]:
    """Optional (added in contract 1.4): net kinds, each one of KINDS."""
    if "publish_all" not in r.obj:
        return ()
    kinds = _strings(r.get("publish_all", list), "config.publish_all")
    unknown = [k for k in kinds if k not in KINDS]
    if unknown:
        raise ConfigError(f"config.publish_all: unknown net kind {unknown[0]!r}")
    return tuple(kinds)


def _optional_minutes(a: _Reader, key: str) -> int | None:
    """An optional whole number of minutes (added in contract 1.4), at least 1."""
    if a.obj.get(key) is None:
        return None
    minutes = a.get(key, int)
    if minutes < 1:
        raise ConfigError(f"{a.path}.{key}: must be at least 1")
    return minutes


def _strings(items: list, path: str) -> list[str]:
    if not all(isinstance(s, str) for s in items):
        raise ConfigError(f"{path}: must be a list of strings")
    return items


# ---- an example, for the simulator and the tests ---------------------------------------------

# mcarc.org's defaults (mcarc src/utils/mesh-net.ts, MESH_NET_DEFAULTS). In service the wording
# comes from the website; these are here so the simulator speaks the way the club's site does.
_ANNOUNCE = "{net} roll call: {left} min left, {count} in. Check in: !net qni CALL NAME CITY. {new}"
_CLOSE = "{net} roll call CLOSED. {count} checked in: {calls}. 73! {url}"
EXAMPLE_WORDING = {
    "scheduled": {
        "open": "{net} roll call is OPEN until {until}. Check in: !net qni CALL NAME CITY. No license needed. {url}",
        "announce": _ANNOUNCE,
        "close": _CLOSE,
    },
    "open": {
        "open": "{net} roll call is OPEN until {until}. Check in: !net qni CALL NAME CITY. {url}",
        "announce": _ANNOUNCE,
        "close": _CLOSE,
    },
    # The drill kind is an EmCom exercise: it rehearses the emergency net.
    "drill": {
        "open": "EMCOM EXERCISE open until {until}, under emergency protocols. Emergency or priority traffic first. "
                "Check in: !net qni CALL NAME CITY STATUS.",
        "announce": "EMCOM EXERCISE until {until}, under emergency protocols. Priority traffic only; others stand by. "
                    "Check in: !net qni CALL NAME CITY STATUS.",
        "close": "EMCOM EXERCISE CLOSED. {count} checked in: {calls}. End of exercise. The channel is free.",
    },
    "emergency": {
        "open": "EMERGENCY NET open until {until}, under emergency protocols. Emergency or priority traffic first. "
                "Check in: !net qni CALL NAME CITY STATUS.",
        "announce": "EMERGENCY NET until {until}. Emergency and priority traffic only; all others stand by. "
                    "Check in: !net qni CALL NAME CITY STATUS.",
        "close": "Emergency net CLOSED. {count} stations checked in. Thank you. The channel is free.",
    },
}


def example_json(occurrences: list[dict] | None = None, **overrides: Any) -> dict:
    """A ``GET /config`` body like mcarc.org's, with its defaults."""
    body = {
        "schema": SCHEMA,
        "generated_at": 1_795_000_000_000,
        "timezone": "America/Chicago",
        "club_call": "KD5DX",
        "channel": "#mcarc",
        "checkin_tag": "#MCARCNET",
        "live_url": "mcarc.org/nets/mesh",
        "operators": ["KD5DX", "KJ5HST"],
        "emergency_operators": ["KJ5HST"],
        "hidden_stations": [],
        "publish_messages": True,
        "publish_all": ["drill", "emergency"],
        "announcements": {"mode": "count", "count": 1, "every_minutes": None, "include_new": True,
                          "emergency_every_minutes": 30},
        "wording": EXAMPLE_WORDING,
        "occurrences": occurrences or [],
    }
    body.update(overrides)
    return body
