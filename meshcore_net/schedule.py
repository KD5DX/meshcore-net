"""When things happen: which occurrence is due, and when the station announces.

The website sends each occurrence's open and close as UTC instants (epoch ms), so nothing
here does daylight-saving arithmetic. Every function takes the time as an argument.

The guards below hold whatever the settings say (design §6.5): every channel message is
re-flooded by every repeater that hears it, so the station speaks rarely.
"""

from __future__ import annotations

from .netconfig import Announcements, Occurrence

MINUTE = 60_000
ANNOUNCE_MIN_GAP = 3 * MINUTE  # between announcements, and after the opening
QUIET_BEFORE_CLOSE = 2 * MINUTE  # no announcement in a net's last 2 minutes
CHANNEL_MESSAGES_MAX = 12  # per net, opening and closing included
ANNOUNCEMENTS_MAX = CHANNEL_MESSAGES_MAX - 2
LATE_OPEN_MIN_REMAINING = 10 * MINUTE  # a station that comes up later than this records the net as missed

# What to do about an occurrence (decide()).
OPEN = "open"
MISSED = "missed"
SKIPPED = "skipped"


def net_id(station: str, opens_at: int) -> str:
    """``<station id>:<opening time in epoch ms>``, the contract's net id."""
    return f"{station}:{int(opens_at)}"


def announcement_times(start: int, closes_at: int, ann: Announcements, *, capped: bool = True) -> list[int]:
    """When to announce in a net that opened at ``start`` and closes at ``closes_at``.

    ``count`` mode spaces that many evenly across the window; ``every`` mode announces each N
    minutes. Either way an announcement comes at least 3 minutes after the one before (or
    the opening), never in the last 2 minutes, and there are at most 10, unless ``capped`` is
    false: a drill or emergency net's own cadence bounds its airtime, and it may run 12 hours.
    """
    if ann.mode == "count":
        n = max(0, min(ann.count or 0, ANNOUNCEMENTS_MAX))
        span = closes_at - start
        candidates = [start + span * k // (n + 1) for k in range(1, n + 1)]
    else:
        step = max(ann.every_minutes or 0, ANNOUNCE_MIN_GAP // MINUTE) * MINUTE
        candidates = []
        t = start + step
        while t <= closes_at - QUIET_BEFORE_CLOSE and (not capped or len(candidates) < ANNOUNCEMENTS_MAX):
            candidates.append(t)
            t += step
    out: list[int] = []
    prev = start
    for t in candidates:
        if t <= closes_at - QUIET_BEFORE_CLOSE and t - prev >= ANNOUNCE_MIN_GAP:
            out.append(t)
            prev = t
    return out[:ANNOUNCEMENTS_MAX] if capped else out


def decide(occ: Occurrence, now: int, *, busy: bool, clock_synced: bool, since: int) -> str | None:
    """What to do about a scheduled occurrence the station has not dealt with yet.

    - While the clock is not synchronised → None: ``now`` cannot be trusted to judge a
      window (a Pi with no real-time clock boots at its last shutdown time).
    - Not due yet → None.
    - Inside its window: ``skipped`` if another net is open; ``missed`` if fewer than 10
      minutes remain; otherwise ``open`` (late, with the time remaining, if the station came
      up after the opening).
    - Over: ``missed`` if it opened after the station started (``since``) — the station was
      down or unsynchronised for the whole window. An occurrence that ended before the
      station ever started is none of its business (None).
    """
    if not clock_synced or now < occ.opens_at:
        return None
    if now >= occ.closes_at:
        return MISSED if occ.opens_at >= since else None
    if busy:
        return SKIPPED
    if occ.closes_at - now < LATE_OPEN_MIN_REMAINING:
        return MISSED
    return OPEN


def next_occurrence(occurrences: tuple[Occurrence, ...], now: int) -> Occurrence | None:
    """The next occurrence that has not opened yet."""
    return next((o for o in occurrences if o.opens_at > now), None)
