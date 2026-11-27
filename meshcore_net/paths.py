"""Which repeaters a packet came through.

A flood packet carries the hash of each repeater it passed, 1, 2 or 3 bytes of the
repeater's public key (the sender chooses the size). The station resolves each hash to a
repeater it has heard advertise. Short hashes collide: when several repeaters share one,
the hop is flagged ambiguous and the one nearest the previous hop is chosen. A hash no
known repeater has stays unresolved ("path not captured" is shown for missing paths, and a
lone ``#1d56`` for an unknown hop).

Ported from v0.1's ``report.World.resolve_hop``. One change: only repeaters and room
servers are candidates. v0.1 fell back to any node, but a companion never forwards a flood
packet, so a companion matching a hash was always the wrong answer.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass

from .checkin import has_position

FORWARDING_TYPES = ("repeater", "room")


@dataclass(frozen=True)
class Node:
    key: str  # public key, lower-case hex: the full 64 characters from an advert
    name: str
    type: str  # "companion", "repeater", "room" or "sensor"
    lat: float | None = None
    lon: float | None = None
    last_seen: int = 0  # epoch ms

    @property
    def position(self) -> tuple[float, float] | None:
        return (self.lat, self.lon) if has_position(self.lat, self.lon) else None


def split_path(path_hex: str, hash_size: int) -> list[str]:
    """Split a packet's path bytes (hex) into one hash per hop."""
    width = 2 * hash_size
    if hash_size not in (1, 2, 3) or len(path_hex) % width:
        raise ValueError(f"a path of {len(path_hex) // 2} bytes does not split into {hash_size}-byte hashes")
    return [path_hex[i:i + width].lower() for i in range(0, len(path_hex), width)]


def km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def resolve(path: Iterable[str], nodes: Iterable[Node], start: tuple[float, float] | None = None) -> list[dict]:
    """One ``via`` entry per hop (contract v1 ``net.reception``): hash, name, position, ambiguous.

    ``start`` is where the sender is, when known; each resolved hop with a position becomes
    the point the next ambiguous hop is measured from.
    """
    forwarding = [n for n in nodes if n.type in FORWARDING_TYPES]
    prev = start
    via = []
    for h in path:
        h = h.lower()
        cands = [n for n in forwarding if n.key.startswith(h)]
        if not cands:
            via.append({"hash": h, "name": None, "lat": None, "lon": None, "ambiguous": False})
            continue
        located = [n for n in cands if n.position]
        if len(cands) > 1 and prev and located:
            pick = min(located, key=lambda n: (km(prev, n.position), n.key))
        else:
            pick = max(cands, key=lambda n: (n.last_seen, n.key))
        pos = pick.position
        via.append({"hash": h, "name": pick.name or pick.key[:6], "lat": pos[0] if pos else None,
                    "lon": pos[1] if pos else None, "ambiguous": len(cands) > 1})
        if pos:
            prev = pos
    return via
