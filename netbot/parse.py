"""Text helpers: callsigns, grid squares, commands, message splitting, packet hashes."""

from __future__ import annotations

import re
from hashlib import sha256

CALLSIGN_RE = re.compile(r"\b(?:[A-Z]{1,2}|[A-Z]\d|\d[A-Z])\d[A-Z]{1,4}\b")
GRID_RE = re.compile(r"\b([A-Ra-r]{2}\d{2}(?:[A-Xa-x]{2})?)\b")
TRAFFIC_RE = re.compile(r"\b(TFC|TRAFFIC|W/TFC|W/T)\b", re.IGNORECASE)


def split_sender(text: str) -> tuple[str, str]:
    """MeshCore channel text arrives as 'NodeName: message'."""
    name, sep, body = text.partition(": ")
    if not sep:
        return "", text.strip()
    return name.strip(), body.strip()


def find_callsign(*texts: str) -> str | None:
    for t in texts:
        if not t:
            continue
        m = CALLSIGN_RE.search(t.upper().replace("_", " "))  # node names like K0ABC_COMP1
        if m:
            return m.group(0)
    return None


def find_grid(text: str) -> str | None:
    m = GRID_RE.search(text or "")
    if not m:
        return None
    g = m.group(1)
    return g[:2].upper() + g[2:4] + g[4:6].lower()


def grid_to_latlon(grid: str) -> tuple[float, float]:
    """Centre of a 4- or 6-character Maidenhead locator."""
    g = grid.strip()
    lon = (ord(g[0].upper()) - 65) * 20 - 180 + int(g[2]) * 2
    lat = (ord(g[1].upper()) - 65) * 10 - 90 + int(g[3])
    if len(g) >= 6:
        lon += (ord(g[4].lower()) - 97) * (2 / 24) + (1 / 24)
        lat += (ord(g[5].lower()) - 97) * (1 / 24) + (1 / 48)
    else:
        lon += 1
        lat += 0.5
    return round(lat, 5), round(lon, 5)


def has_traffic(text: str) -> bool:
    return bool(TRAFFIC_RE.search(text or ""))


def find_standdown(text: str, words: list[str]) -> str | None:
    for w in words:
        if re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", text or "", re.IGNORECASE):
            return w
    return None


def parse_command(text: str) -> tuple[str, str]:
    t = (text or "").strip()
    if t.startswith("!"):
        t = t[1:]
    cmd, _, args = t.partition(" ")
    return cmd.lower(), args.strip()


def key_matches(key_prefix: str, operators: list[str]) -> bool:
    key = (key_prefix or "").lower()
    if len(key) < 8:
        return False
    for op in operators:
        op = str(op).lower()
        n = min(len(op), len(key))
        if n >= 8 and op[:n] == key[:n]:
            return True
    return False


def chunk_items(prefix: str, items: list[str], max_len: int) -> list[str]:
    """Pack items into as few messages as possible: 'ACK: A B C', 'ACK: D E'."""
    out: list[str] = []
    line = prefix
    for item in items:
        candidate = f"{line} {item}"
        if len(candidate) > max_len and line != prefix:
            out.append(line)
            line = f"{prefix} {item}"
        else:
            line = candidate
    if line != prefix:
        out.append(line)
    return out


def clip(text: str, max_len: int) -> str:
    return text if len(text) <= max_len else text[: max_len - 3].rstrip() + "..."


def msg_hash(sender_timestamp: int, text: str) -> int:
    """Same hash the meshcore library uses to match a channel message to its RX log packets."""
    data = int(sender_timestamp).to_bytes(4, "little", signed=False) + text.encode("utf-8")
    return int.from_bytes(sha256(data).digest()[:4], "little", signed=False)


def split_path(path_hex: str, hops: int) -> list[str]:
    """Split a packet's path bytes into one hash per repeater (hashes are 1-3 bytes)."""
    if not path_hex or not hops:
        return []
    size = len(path_hex) // hops
    if size < 2 or size * hops != len(path_hex):
        return []
    return [path_hex[i : i + size].lower() for i in range(0, len(path_hex), size)]
