"""Rendering what the station says, within MeshCore's limit.

MeshCore cuts a channel message over 160 bytes without saying so, and the 160 includes the
sender's name and the ``: `` after it (``KD5DX NetBot: ...``). The limit is in UTF-8 bytes,
so an emoji costs 4. The station therefore never sends a message it has not measured: it
shortens the lists first (``AI5KC GED-1 +6 more``), then drops ``{url}``, and if the
message still does not fit it sends nothing and says so in the log. It never sends a
message that would arrive cut off.

Template variables (design §6.5): ``{net}`` ``{until}`` ``{tag}`` ``{left}`` ``{count}``
``{url}``, ``{ncs}`` and ``{purpose}`` (contract 1.8), and the lists ``{new}`` (stations new since the last announcement) and
``{calls}`` (the roll). Anything else in braces is left as written.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from zoneinfo import ZoneInfo

MESSAGE_MAX_BYTES = 160
VAR_RE = re.compile(r"\{([a-z_]+)\}")

# How a list variable reads: (prefix when it has items, text when it has none).
LIST_FORMAT = {"new": ("New: ", ""), "calls": ("", "none")}


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def channel_bytes(sender: str, text: str) -> int:
    """What a channel message costs against the limit: ``Name: text`` in UTF-8."""
    return utf8_len(f"{sender}: {text}")


def _fill(template: str, values: Mapping[str, str]) -> str:
    text = VAR_RE.sub(lambda m: values.get(m.group(1), m.group(0)), template)
    return re.sub(r" {2,}", " ", text).strip()


def _list_text(name: str, items: list[str], shown: int) -> str:
    prefix, empty = LIST_FORMAT.get(name, ("", ""))
    if not items:
        return empty
    words = items[:shown]
    if shown < len(items):
        words = words + [f"+{len(items) - shown} more"]
    return prefix + " ".join(words)


def render(template: str, values: Mapping[str, object], *, sender: str,
           lists: Mapping[str, list[str]] | None = None, max_bytes: int = MESSAGE_MAX_BYTES) -> str | None:
    """The message text (without the ``Name: `` MeshCore adds), or None if it cannot fit.

    Lists shrink first, from all their items down to none; only then is ``{url}`` dropped
    and the lists tried again from the top.
    """
    lists = dict(lists or {})
    scalars = {k: str(v) for k, v in values.items()}
    longest = max((len(v) for v in lists.values()), default=0)
    for keep_url in (True, False):
        base = dict(scalars)
        if not keep_url:
            if not scalars.get("url"):
                break
            base["url"] = ""
        for shown in range(longest, -1, -1):
            filled = dict(base, **{name: _list_text(name, items, shown) for name, items in lists.items()})
            text = _fill(template, filled)
            if channel_bytes(sender, text) <= max_bytes:
                return text
    return None


def chunk(prefix: str, items: list[str], max_bytes: int = MESSAGE_MAX_BYTES) -> list[str]:
    """Pack items into as few messages as fit: ``Roll call (14): A B C`` then ``A B C``.
    The prefix goes on the first message only."""
    out: list[str] = []
    line = prefix
    for item in items:
        candidate = f"{line} {item}" if line else item
        if utf8_len(candidate) > max_bytes and line and line != prefix:
            out.append(line)
            line = item
        else:
            line = candidate
    if line and (line != prefix or not out):
        out.append(line)
    return out


def shorten(text: str, max_bytes: int) -> str:
    """``text`` within ``max_bytes`` UTF-8 bytes: whole if it fits, else cut after a word and
    ended with ``…`` (inside a word only when the first word alone is too long). Empty when not
    even ``…`` fits."""
    if utf8_len(text) <= max_bytes:
        return text
    words = text.split(" ")
    while len(words) > 1:
        words.pop()
        cut = " ".join(words).rstrip(" ,;:-") + "…"
        if utf8_len(cut) <= max_bytes:
            return cut
    s = text
    while s and utf8_len(s + "…") > max_bytes:
        s = s[:-1]
    return s + "…" if s else ""


def format_until(epoch_ms: int, timezone: str) -> str:
    """A close time for people, as the website writes it: ``8:30 PM``."""
    t = datetime.fromtimestamp(epoch_ms / 1000, ZoneInfo(timezone))
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"
