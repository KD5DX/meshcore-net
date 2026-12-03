"""Reading a channel message: who sent it, where they are, and whether it is a check-in.

The rules are the design's §6.4 (mcarc docs/MESH_NET_DESIGN.md):

- A message is a check-in if it starts with ``!net qni`` (taught since the club moved
  commands to the channel), starts with ``QNI``, or contains the net's tag
  (case-insensitive, as a whole word). The older two still count, so nobody who learned
  them is silently left off the roll. A station's first such message counts; the engine
  decides that.
- Who: the first callsign-shaped word in the message, else in the sender's node name,
  upper-cased. With no callsign, the node name itself (``GED-1``): unlicensed participants
  are welcome.
- Where: a grid square in the message (its centre), else the node's advert position,
  rounded to 2 decimal places (about 1 km). Nothing if neither exists.

A channel sender's name is free text that anyone can set, so all of this is a claim, not
an identity. That is fine for a net log.
"""

from __future__ import annotations

import math
import re
from hashlib import sha256

CALLSIGN_RE = re.compile(r"\b(?:[A-Z]{1,2}|[A-Z]\d|\d[A-Z])\d[A-Z]{1,4}\b")
GRID_RE = re.compile(r"\b([A-Ra-r]{2}\d{2}(?:[A-Xa-x]{2})?)\b")
QNI_RE = re.compile(r"^\s*QNI\b", re.IGNORECASE)
# Quote marks a phone may put around a copied message (``“!net qni …”``).
QUOTES = "\"'`‘’‚‛“”„‟«»‹›"
NET_QNI_RE = re.compile(r"^[\s" + re.escape(QUOTES) + r"]*!net\s+qni\b", re.IGNORECASE)

# A member's position is published to this many decimal places: about 1 km.
POSITION_DECIMALS = 2


def split_sender(text: str) -> tuple[str, str]:
    """MeshCore channel text arrives as ``NodeName: message``."""
    name, sep, body = (text or "").partition(": ")
    if not sep:
        return "", (text or "").strip()
    return name.strip(), body.strip()


def callsigns(text: str) -> list[str]:
    """Every callsign-shaped word, upper-cased, in order. ``_`` counts as a word break,
    because node names are often ``K0ABC_COMP1``."""
    return CALLSIGN_RE.findall((text or "").upper().replace("_", " "))


def find_callsign(*texts: str) -> str | None:
    for t in texts:
        found = callsigns(t)
        if found:
            return found[0]
    return None


def identify(body: str, sender: str) -> str:
    """The station a message is from: a callsign in the message, else in the node name,
    else the node name itself."""
    return find_callsign(body, sender) or (sender or "").strip() or "unknown"


def is_checkin(body: str, tag: str) -> bool:
    """True if the message starts with ``!net qni`` or QNI, or carries the net's tag as a
    whole word."""
    if NET_QNI_RE.search(body or "") or QNI_RE.search(body or ""):
        return True
    tag = (tag or "").strip()
    if not tag:
        return False
    return re.search(r"(?<!\w)" + re.escape(tag) + r"(?!\w)", body or "", re.IGNORECASE) is not None


def find_grid(text: str) -> str | None:
    """A Maidenhead locator in its usual case: field upper, subsquare lower (EL09, EL09oj)."""
    m = GRID_RE.search(text or "")
    if not m:
        return None
    g = m.group(1)
    return g[:4].upper() + g[4:6].lower()


def grid_center(grid: str) -> tuple[float, float]:
    """Centre of a 4- or 6-character Maidenhead locator, as (lat, lon)."""
    g = grid.strip()
    lon = (ord(g[0].upper()) - 65) * 20 - 180 + int(g[2]) * 2
    lat = (ord(g[1].upper()) - 65) * 10 - 90 + int(g[3])
    if len(g) >= 6:
        lon += (ord(g[4].lower()) - 97) * (2 / 24) + (1 / 24)
        lat += (ord(g[5].lower()) - 97) * (1 / 24) + (1 / 48)
    else:
        lon += 1
        lat += 0.5
    return lat, lon


def round_position(n: float) -> float:
    """Round to POSITION_DECIMALS exactly as the website does (JavaScript's Math.round,
    which rounds halves up), and never return -0.0."""
    f = 10**POSITION_DECIMALS
    return math.floor(n * f + 0.5) / f + 0.0


def has_position(lat: float | None, lon: float | None) -> bool:
    """Whether this is a real position. MeshCore reports "no position" as 0, 0. A garbled advert
    can carry anything (one heard on 2026-12-02 said longitude -668), and contract v1 refuses an
    event whose position is outside +-90 and +-180, so such a position counts as none: the node,
    or a check-in from it, then goes to the website without one instead of being set aside."""
    for v in (lat, lon):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return False
    # NaN and infinity fail these comparisons too.
    return -90 <= lat <= 90 and -180 <= lon <= 180 and not (lat == 0 and lon == 0)


def location(body: str, advert: tuple[float | None, float | None] | None = None) -> dict | None:
    """Where the sender is, rounded for publishing: a grid square in the message wins,
    then the node's advert position."""
    grid = find_grid(body)
    if grid:
        lat, lon = grid_center(grid)
        return {"lat": round_position(lat), "lon": round_position(lon), "src": "grid"}
    if advert and has_position(*advert):
        return {"lat": round_position(advert[0]), "lon": round_position(advert[1]), "src": "advert"}
    return None


def _digest(sender_ts: int, text: str) -> bytes:
    data = int(sender_ts).to_bytes(4, "little", signed=False) + text.encode("utf-8")
    return sha256(data).digest()


def message_id(sender_ts: int, text: str) -> str:
    """A channel message's id: 16 hex characters from its sender timestamp (seconds) and its
    full text (``Name: body``). A resend by the mesh changes the packet but not this, so
    duplicates collapse. Its first 4 bytes are MeshCore's own message hash (below)."""
    return _digest(sender_ts, text)[:8].hex()


def meshcore_hash(sender_ts: int, text: str) -> int:
    """The hash the meshcore library uses to match a channel message to the raw packets
    in the node's RX log."""
    return int.from_bytes(_digest(sender_ts, text)[:4], "little", signed=False)
