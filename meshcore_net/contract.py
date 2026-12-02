"""Contract v1, the station's side: would the website accept this batch of events?

docs/contract/CONTRACT.md is the specification. This module is a port of the website's
``checkEventBatch`` (mcarc ``src/utils/mesh-contract.ts``) and reports the same problems in
the same words, so a parity test can compare the two line for line. The station checks its
own events with it before queuing them: a batch the website refuses with 400 is set aside,
not retried, so a station bug caught here is one that never strands a net's record.

Only the events are ported. The heartbeat and registration bodies come with the website
adapter.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from typing import Any

SCHEMA = 1
EVENTS_MAX_PER_BATCH = 100
EVENTS_MAX_BYTES = 256 * 1024
PROBLEMS_MAX = 20

EPOCH_MS_MIN = 1_577_836_800_000  # 2020-01-01T00:00:00Z
EPOCH_MS_MAX = 4_102_444_800_000  # 2100-01-01T00:00:00Z
MAX_SAFE_INTEGER = 2**53 - 1

NET_KINDS = ("scheduled", "open", "drill", "emergency")
NET_CLOSE_STATUSES = ("closed", "closed_early", "stopped", "missed", "skipped")
MESSAGE_KINDS = ("checkin", "comment", "bot")
COMMAND_VIA = ("panel", "dm")  # 1.5: the station's own panel; 1.8: a direct message
NODE_TYPES = ("repeater", "room")
KNOWN_EVENT_TYPES = ("net.opened", "net.changed", "net.message", "net.reception", "net.closed", "node.seen",
                     "command", "operator.pinned", "console.command", "net.control")
ARES_KINDS = ("drill", "emergency")
NET_CONTROL_WHY = ("pinned", "handoff")

# The website's patterns, written for fullmatch, with ASCII digits (\d in Python is Unicode).
STATION_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?")
NET_ID = re.compile(r"([a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?):([0-9]{13})")
HEX = re.compile(r"[0-9a-fA-F]+")
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,99}")
EVENT_TYPE = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*")
GRID = re.compile(r"[A-Ra-r]{2}[0-9]{2}(?:[A-Xa-x]{2}(?:[0-9]{2})?)?")
ISO_DATE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")


def net_station(net: str) -> str | None:
    """The station named in a net id, or None if it is not a net id."""
    m = NET_ID.fullmatch(net) if isinstance(net, str) else None
    return m.group(1) if m else None


def _js_length(s: str) -> int:
    """String length as JavaScript counts it (UTF-16 code units): an emoji is 2."""
    return len(s.encode("utf-16-le")) // 2


def _is_iso_date(s: str) -> bool:
    m = ISO_DATE.fullmatch(s)
    if not m:
        return False
    y, mo, d = (int(x) for x in m.groups())
    leap = y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)
    days = [31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    return 1 <= mo <= 12 and 1 <= d <= days[mo - 1]


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_safe_integer(v: Any) -> bool:
    if not _is_number(v):
        return False
    if isinstance(v, float) and not (math.isfinite(v) and v.is_integer()):
        return False
    return abs(v) <= MAX_SAFE_INTEGER


class _Fields:
    """Reads one object's fields, appending each failure to ``problems``."""

    def __init__(self, src: dict, path: str, problems: list[str]):
        self.src, self.path, self.problems = src, path, problems

    def fail(self, key: str, message: str) -> None:
        self.problems.append(f"{self.path}.{key}: {message}")

    def _missing(self, key: str, optional: bool) -> bool:
        if self.src.get(key) is not None:
            return False
        if not optional:
            self.fail(key, "is required")
        return True

    def text(self, key: str, *, max: int, min: int = 1, pattern: re.Pattern | None = None,
             test: Callable[[str], bool] | None = None, lower: bool = False, optional: bool = False) -> str | None:
        if self._missing(key, optional):
            return None
        v = self.src[key]
        if not isinstance(v, str):
            return self._bad(key, "must be a string")
        if v == "" and optional:
            return None
        s = v.lower() if lower else v
        if _js_length(s) < min:
            return self._bad(key, "must not be empty")
        if _js_length(s) > max:
            return self._bad(key, f"must be at most {max} characters")
        if (pattern and not pattern.fullmatch(s)) or (test and not test(s)):
            return self._bad(key, "is not in the expected format")
        return s

    def int(self, key: str, *, min: int, max: int, optional: bool = False) -> int | None:
        if self._missing(key, optional):
            return None
        v = self.src[key]
        if not _is_safe_integer(v):
            return self._bad(key, "must be an integer")
        if v < min or v > max:
            if min == EPOCH_MS_MIN:
                return self._bad(key, "must be epoch milliseconds (is it in seconds?)")
            return self._bad(key, f"must be between {min} and {max}")
        return int(v)

    def epoch(self, key: str, optional: bool = False) -> int | None:
        return self.int(key, min=EPOCH_MS_MIN, max=EPOCH_MS_MAX, optional=optional)

    def num(self, key: str, *, min: int, max: int, optional: bool = False) -> float | None:
        if self._missing(key, optional):
            return None
        v = self.src[key]
        if not _is_number(v) or not math.isfinite(v):
            return self._bad(key, "must be a number")
        if v < min or v > max:
            return self._bad(key, f"must be between {min} and {max}")
        return v

    def flag(self, key: str, optional: bool = False) -> bool | None:
        if self._missing(key, optional):
            return None
        if not isinstance(self.src[key], bool):
            return self._bad(key, "must be true or false")
        return self.src[key]

    def one_of(self, key: str, values: tuple[str, ...], optional: bool = False) -> str | None:
        if self._missing(key, optional):
            return None
        v = self.src[key]
        if not isinstance(v, str) or v not in values:
            return self._bad(key, f"must be one of {', '.join(values)}")
        return v

    def object(self, key: str, read: Callable[["_Fields"], None], optional: bool = False) -> None:
        if self._missing(key, optional):
            return
        v = self.src[key]
        if not isinstance(v, dict):
            self._bad(key, "must be an object")
            return
        read(_Fields(v, f"{self.path}.{key}", self.problems))

    def list(self, key: str, max: int, read: Callable[[Any, str], None], optional: bool = False) -> None:
        if self.src.get(key) is None:
            if not optional:
                self.fail(key, "is required")
            return
        v = self.src[key]
        if not isinstance(v, list):
            self._bad(key, "must be a list")
            return
        if len(v) > max:
            self._bad(key, f"must have at most {max} items")
            return
        for i, item in enumerate(v):
            read(item, f"{self.path}.{key}[{i}]")

    def _bad(self, key: str, message: str) -> None:
        self.fail(key, message)
        return None


# ---- positions ----------------------------------------------------------------------------

def _member_location(f: _Fields) -> None:
    f.num("lat", min=-90, max=90)
    f.num("lon", min=-180, max=180)
    f.text("src", max=20, optional=True)


def _node_position(f: _Fields) -> None:
    f.num("lat", min=-90, max=90, optional=True)
    f.num("lon", min=-180, max=180, optional=True)


# ---- the events ---------------------------------------------------------------------------

NET = dict(max=60, pattern=NET_ID)
MSG = dict(max=64, min=8, pattern=HEX, lower=True)
KEY_FP = dict(max=64, pattern=HEX, lower=True)
CALL = dict(max=20)


def _own_net(f: _Fields, station: str) -> None:
    net = f.text("net", **NET)
    if net is not None and net_station(net) != station:
        f.fail("net", "belongs to another station (a station opens, changes and closes only nets starting "
                      f"\"{station}:\")")


def _net_opened(f: _Fields, station: str) -> None:
    _own_net(f, station)
    kind = f.one_of("kind", NET_KINDS)
    scheduled = kind == "scheduled"
    f.text("net_slug", max=100, pattern=SLUG, optional=not scheduled)
    f.text("date", max=10, test=_is_iso_date, optional=not scheduled)
    f.text("title", max=200)
    f.text("channel", max=100)
    opens = f.epoch("opens_at")
    closes = f.epoch("closes_at")
    if opens is not None and closes is not None and closes <= opens:
        f.fail("closes_at", "must be after opens_at")
    f.text("opened_by", **CALL, optional=True)
    # An Emergency Coordinator's activation (contract 1.7): an ARES net only.
    activation = [f.text("activated_by", **CALL, optional=True), _node(f, "activated_node"),
                  f.text("ncs", **CALL, optional=True), _node(f, "ncs_node"), f.text("purpose", max=100, optional=True)]
    if kind is not None and kind not in ARES_KINDS and any(v is not None for v in activation):
        f.fail("activated_by", "an activation is only for an EmCom exercise (drill) or an emergency net")


def _node(f: _Fields, key: str, optional: bool = True) -> str | None:
    """A node: the first 6 bytes of its public key, 12 hex, as node.seen sends it."""
    return f.text(key, max=12, min=12, pattern=HEX, lower=True, optional=optional)


def _net_control(f: _Fields, station: str) -> None:
    _own_net(f, station)
    f.text("ncs", **CALL)
    _node(f, "ncs_node")
    f.text("by", **CALL)
    _node(f, "by_node")
    f.one_of("why", NET_CONTROL_WHY)


def _net_changed(f: _Fields, station: str) -> None:
    _own_net(f, station)
    f.epoch("closes_at")


def _net_message(f: _Fields, station: str) -> None:
    f.text("net", **NET)
    f.text("msg", **MSG)
    f.text("sender", max=100)
    f.text("text", max=500, min=0)
    f.one_of("kind", MESSAGE_KINDS)
    f.text("station", max=40, optional=True)
    f.text("grid", max=8, pattern=GRID, optional=True)
    f.object("loc", _member_location, True)
    f.int("hops", min=0, max=64, optional=True)
    f.num("snr", min=-64, max=64, optional=True)
    f.text("by", **CALL, optional=True)  # 1.5: who typed a bot message on the station's panel


def _net_reception(f: _Fields, station: str) -> None:
    f.text("net", **NET)
    f.text("msg", **MSG)
    observer = f.text("observer", max=40, pattern=STATION_ID)
    if observer is not None and observer != station:
        f.fail("observer", "must be the station sending the event")
    hash_size = f.int("hash_size", min=1, max=3)

    def path_item(item: Any, path: str) -> None:
        ok = isinstance(item, str) and HEX.fullmatch(item) and (hash_size is None or len(item) == hash_size * 2)
        if not ok:
            f.problems.append(f"{path}: must be {hash_size if hash_size is not None else 'n'}-byte hex")

    f.list("path", 64, path_item)

    def via_item(item: Any, path: str) -> None:
        if not isinstance(item, dict):
            f.problems.append(f"{path}: must be an object")
            return
        hop = _Fields(item, path, f.problems)
        hop.text("hash", max=6, min=2, pattern=HEX, lower=True)
        hop.text("name", max=100, optional=True)
        _node_position(hop)
        hop.flag("ambiguous", True)

    f.list("via", 64, via_item, True)
    f.num("snr", min=-64, max=64, optional=True)
    f.num("rssi", min=-200, max=0, optional=True)


def _net_closed(f: _Fields, station: str) -> None:
    _own_net(f, station)
    f.one_of("status", NET_CLOSE_STATUSES)
    f.epoch("closed_at")
    f.int("checkins", min=0, max=100_000)
    f.one_of("kind", NET_KINDS, True)
    f.text("net_slug", max=100, pattern=SLUG, optional=True)
    f.text("date", max=10, test=_is_iso_date, optional=True)
    f.text("title", max=200, optional=True)
    f.text("channel", max=100, optional=True)
    f.epoch("opens_at", optional=True)
    f.epoch("closes_at", optional=True)


def _node_seen(f: _Fields, station: str) -> None:
    f.text("key", max=12, min=12, pattern=HEX, lower=True)
    f.text("name", max=100, optional=True)
    f.one_of("type", NODE_TYPES)
    _node_position(f)
    f.epoch("advert_at", optional=True)


def _command(f: _Fields, station: str) -> None:
    f.text("from_call", **CALL)
    f.text("key_fp", **KEY_FP, optional=True)  # 1.3: a command on the channel has no key
    f.text("text", max=500, min=0)
    f.flag("accepted")
    f.text("reason", max=200, optional=True)
    f.one_of("via", COMMAND_VIA, True)  # 1.5: pressed on the station's own panel


def _operator_pinned(f: _Fields, station: str) -> None:
    f.text("call", **CALL)
    f.text("key_fp", **KEY_FP)


def _console_command(f: _Fields, station: str) -> None:
    f.int("id", min=1, max=MAX_SAFE_INTEGER)
    f.text("by", **CALL)
    f.text("text", max=500, min=0)
    f.text("reply", max=1000, min=0)
    f.flag("accepted", optional=True)  # contract 1.1; optional, as the website reads it


READERS: dict[str, Callable[[_Fields, str], None]] = {
    "net.opened": _net_opened,
    "net.changed": _net_changed,
    "net.message": _net_message,
    "net.reception": _net_reception,
    "net.closed": _net_closed,
    "node.seen": _node_seen,
    "command": _command,
    "operator.pinned": _operator_pinned,
    "console.command": _console_command,
    "net.control": _net_control,
}


def _read_event(raw: Any, i: int, station: str, problems: list[str]) -> int | None:
    """Check one event; return its seq if it passed."""
    path = f"events[{i}]"
    if not isinstance(raw, dict):
        problems.append(f"{path}: must be an object")
        return None
    before = len(problems)
    f = _Fields(raw, path, problems)
    seq = f.int("seq", min=1, max=MAX_SAFE_INTEGER)
    type_ = f.text("type", max=40, pattern=EVENT_TYPE)
    at = f.epoch("at")
    data = raw.get("data")
    if not isinstance(data, dict):
        problems.append(f"{path}.data: must be an object")
        return None
    if type_ in READERS:
        READERS[type_](_Fields(data, f"{path}.data", problems), station)
    if len(problems) > before or seq is None or type_ is None or at is None:
        return None
    return seq


def check_batch(body: Any, station: str) -> list[str]:
    """The problems the website would report for this ``POST /events`` body from
    ``station``, at most 20, in its words. An empty list means it would be accepted."""
    problems: list[str] = []
    if not isinstance(body, dict):
        return ["body: must be a JSON object"]
    schema = body.get("schema")
    if not (_is_number(schema) and schema == SCHEMA):
        return [f"schema: unsupported (this site speaks schema {SCHEMA})"]
    if body.get("station") != station:
        return [f"station: must be \"{station}\", the station the credential belongs to"]
    events = body.get("events")
    if not isinstance(events, list):
        return ["events: must be a list"]
    if len(events) > EVENTS_MAX_PER_BATCH:
        return [f"events: at most {EVENTS_MAX_PER_BATCH} per batch"]
    seen: set[int] = set()
    for i, raw in enumerate(events):
        seq = _read_event(raw, i, station, problems)
        if seq is None:
            continue
        if seq in seen:
            problems.append(f"events[{i}].seq: {seq} appears twice in this batch")
        seen.add(seq)
    return problems[:PROBLEMS_MAX]
