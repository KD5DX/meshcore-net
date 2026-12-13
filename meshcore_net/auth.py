"""Who may command the station on the net channel (design §6.6, D8).

Commands are ``!net …`` messages on the net channel, at the club's request (they came by
direct message before contract 1.3). A channel message says who sent it only in its text:
``Name: body``, where the name is whatever the sender's node is called. Anyone holding the
channel's key can name a node anything, so the callsign is a claim, not a proof. For a
private club channel that is the same trust as the channel itself.

The rule:

- Anyone on the channel may ask (``help``, ``status``, ``rollcall``) and check in.
- Starting, extending, closing or stopping a net takes a node name containing a callsign
  on the website's ``operators`` list: the club call and the callsigns the club chooses (at
  mcarc.org, Site Settings -> MeshCore net operators; every member until 2026-12-12).
- An emergency net also takes the website's emergency net control list (the engine
  checks that, against the same callsign).

Every command is published to the website with the name it came from, and officers can
always run the net from the website's console, which signs them in.
"""

from __future__ import annotations

from collections.abc import Iterable

from .checkin import callsigns

NOT_AN_OPERATOR = "not-an-operator"


def operator_call(node_name: str | None, operators: Iterable[str]) -> str | None:
    """The first callsign in ``node_name`` that is on ``operators``, as a whole callsign;
    None when there is none."""
    allowed = {c.upper() for c in operators}
    return next((c for c in callsigns(node_name or "") if c in allowed), None)
