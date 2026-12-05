"""The station's side of an upgrade: the files it shares with the upgrader, and what it says.

The upgrader (a script outside the station's own install, because an upgrade replaces the
Python the station runs from) talks to the running station through three files in the station's
folder. Files, not a network call: the panel may be off, the internet may be down, and the hold
must outlast the restart it causes.

- ``upgrade-hold.json``, written by the upgrader. While it holds, no net opens:
  - ``phase: "countdown"``, the 60 seconds before the install. The station says on the channel
    that it will upgrade. An ARES activation, an emergency net, or a scheduled net coming due
    cancels the upgrade instead of waiting for it, and the net opens;
  - ``phase: "installing"``, from the install until the upgrader has checked the new station.
    Every opening is refused, a scheduled net included (it opens late once the hold lifts).
  A hold ends when the upgrader removes it, or by itself at ``expires_at`` (never more than
  ``HOLD_MAX_MS`` after it began), so a crashed upgrader cannot keep nets from opening.
- ``upgrade-last.json``, written by the upgrader when a run ends: from, to, and the result. After
  an upgrade (``ok``) or a rollback (``rolled-back``) the station says so on the channel, once.
- ``upgrade-request``, touched by the station when an operator asks for an upgrade (``!net
  upgrade``, or the panel's button). The upgrader watches it.

The station tells the upgrader what it made of a hold in ``status.json`` (``upgrade``)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HOLD_FILE = "upgrade-hold.json"
LAST_FILE = "upgrade-last.json"
REQUEST_FILE = "upgrade-request"

COUNTDOWN = "countdown"
INSTALLING = "installing"
PHASES = (COUNTDOWN, INSTALLING)
REPORTED_RESULTS = ("ok", "rolled-back")  # the results the station announces

COUNTDOWN_S = 60
HOLD_MAX_MS = 10 * 60_000  # no hold lasts longer than this, whatever its file says
NET_MARGIN_MS = 30 * 60_000  # no upgrade when a scheduled net opens within this
REPORT_WITHIN_MS = 15 * 60_000  # an upgrade's result older than this is not announced
TAG_MAX = 40


@dataclass(frozen=True)
class Hold:
    id: str
    to: str  # the release being installed, as its tag: "v1.0.0"
    came_from: str  # the release before it
    phase: str
    started_at: int  # ms
    expires_at: int  # ms

    def ends_at(self) -> int:
        return min(self.expires_at, self.started_at + HOLD_MAX_MS)


@dataclass(frozen=True)
class Last:
    id: str
    came_from: str
    to: str
    result: str  # "ok", "rolled-back", or why nothing was installed
    at: int  # ms


def _text(d: dict, key: str, limit: int = TAG_MAX) -> str | None:
    v = d.get(key)
    return v if isinstance(v, str) and 0 < len(v) <= limit and v.isprintable() else None


def _ms(d: dict, key: str) -> int | None:
    v = d.get(key)
    return v if type(v) is int and v >= 0 else None


def _load(path: Path) -> dict | None:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def parse_hold(body: Any) -> Hold | None:
    """A hold from the upgrader's file, or None for anything that is not one."""
    if not isinstance(body, dict):
        return None
    hid, to, came_from, phase = _text(body, "id", 64), _text(body, "to"), _text(body, "from"), body.get("phase")
    started, expires = _ms(body, "started_at"), _ms(body, "expires_at")
    if None in (hid, to, came_from, started, expires) or phase not in PHASES:
        return None
    return Hold(hid, to, came_from, phase, started, expires)


def parse_last(body: Any) -> Last | None:
    if not isinstance(body, dict):
        return None
    lid, to, came_from, result, at = (_text(body, "id", 64), _text(body, "to"), _text(body, "from"),
                                      _text(body, "result", 100), _ms(body, "at"))
    if None in (lid, to, came_from, result, at):
        return None
    return Last(lid, came_from, to, result, at)


def read_hold(home: Path) -> Hold | None:
    return parse_hold(_load(home / HOLD_FILE))


def read_last(home: Path) -> Last | None:
    return parse_last(_load(home / LAST_FILE))


def signature(home: Path) -> tuple:
    """Changes whenever either file the upgrader writes changes: cheap enough for every tick."""
    out = []
    for name in (HOLD_FILE, LAST_FILE):
        try:
            st = (home / name).stat()
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


# What the station says: the wording the operator approved, less the station's name, which the
# radio already puts in front ("MCARC NetBot: Will upgrade to ...").
def countdown_text(to: str) -> str:
    return (f"Will upgrade to {to} in {COUNTDOWN_S} seconds and be back in about 2 minutes. "
            "Nets cannot open until then.")


def ready_text(last: Last) -> str:
    if last.result == "ok":
        return f"Upgraded to {last.to} and ready for action."
    return f"Upgrade to {last.to} failed. Back on {last.came_from} and ready for action."


UPGRADING_TEXT = "Upgrading: try again in about 2 minutes."
