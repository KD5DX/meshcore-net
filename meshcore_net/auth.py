"""Who may command the station by direct message (design §6.6, D8).

Direct messages are encrypted node to node and identify the sender by key, so they cannot
be forged the way a channel name can. The rule:

- The allowed callsigns are the website's ``operators`` list.
- The sender's advertised node name must contain an allowed callsign, as a whole callsign.
- The first accepted command pins that key to that callsign. After that, a different key
  using the same callsign is refused (and logged, and published).

The key is the 6-byte public-key prefix MeshCore gives with every direct message (12 hex).
MeshCore itself identifies a direct message's sender by it, and only a node holding the
matching private key can send a message the station decrypts under it.

Prototype trade-off, from the design: before a member's first command, someone could name a
node with that member's callsign and be accepted. Commands only start and stop nets, and
every one is published with its key, so that is acceptable for a prototype.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from .checkin import callsigns

UNKNOWN_NODE = "unknown-node"  # no advert from this key yet, so no name to check
NOT_AN_OPERATOR = "not-an-operator"
KEY_MISMATCH = "key-mismatch"  # the callsign is pinned to another node's key


@dataclass(frozen=True)
class Decision:
    accepted: bool
    call: str | None  # the callsign the sender claims, when there is one
    reason: str | None = None
    pin: bool = False  # accepted for the first time: pin this key to `call`


def authorize(node_name: str | None, key: str, operators: Iterable[str], pins: Mapping[str, str]) -> Decision:
    """Decide whether the node ``key``, advertised as ``node_name``, may command the station."""
    if not node_name:
        return Decision(False, None, UNKNOWN_NODE)
    key = key.lower()
    allowed = {c.upper() for c in operators}
    claimed = callsigns(node_name)
    call = next((c for c in claimed if c in allowed), None)
    if call is None:
        return Decision(False, claimed[0] if claimed else None, NOT_AN_OPERATOR)
    pinned = pins.get(call)
    if pinned is None:
        return Decision(True, call, pin=True)
    if pinned.lower() == key:
        return Decision(True, call)
    return Decision(False, call, KEY_MISMATCH)


def operator_call(node_name: str | None, operators: Iterable[str]) -> str | None:
    """The first callsign in ``node_name`` that is on ``operators``, as a whole callsign;
    None when there is none. For commands on the net channel (contract 1.3), where the node
    name is all a message says about its sender."""
    allowed = {c.upper() for c in operators}
    return next((c for c in callsigns(node_name or "") if c in allowed), None)
