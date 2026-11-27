import pytest

from meshcore_net.netconfig import Announcements, Occurrence
from meshcore_net.schedule import MINUTE, MISSED, OPEN, SKIPPED, announcement_times, decide, net_id, next_occurrence

T0 = 1796693400000  # Monday 2026-12-07 19:30 Central


def count(n: int) -> Announcements:
    return Announcements("count", n, None, True)


def every(m: int) -> Announcements:
    return Announcements("every", None, m, True)


def minutes(times: list[int], start: int = T0) -> list[float]:
    return [(t - start) / MINUTE for t in times]


# ---- cadence (D7, §6.5) -----------------------------------------------------------------

@pytest.mark.parametrize("ann,length,expected", [
    (count(1), 60, [30]),
    (count(2), 60, [20, 40]),
    (count(3), 60, [15, 30, 45]),
    (count(0), 60, []),
    (count(3), 10, [5]),             # 2.5-minute spacing breaks the 3-minute floor: 2.5 and 7.5 go
    (count(1), 3, []),               # 1.5 min after opening, and inside the last 2 minutes
    (count(12), 600, [600 * k / 11 for k in range(1, 11)]),   # at most 10: 12 channel messages per net
    (every(15), 60, [15, 30, 45]),
    (every(15), 47, [15, 30, 45]),   # 45 leaves exactly 2 minutes: allowed
    (every(15), 46, [15, 30]),       # 45 would be inside the last 2 minutes
    (every(1), 60, [3, 6, 9, 12, 15, 18, 21, 24, 27, 30]),     # floor of 3 minutes, at most 10
    (every(120), 60, []),
])
def test_cadence(ann, length, expected):
    times = announcement_times(T0, T0 + length * MINUTE, ann)
    assert minutes(times) == pytest.approx(expected, abs=1 / 60_000)


def test_cadence_after_a_late_opening_uses_the_time_left():
    # Opened 20 minutes late in a 19:30-20:30 net: one announcement halfway through what is left.
    start = T0 + 20 * MINUTE
    assert minutes(announcement_times(start, T0 + 60 * MINUTE, count(1)), start) == [20]


# ---- what to do about an occurrence -----------------------------------------------------

OCC = Occurrence("mesh-net", "MCARC Mesh Net", "2026-12-07", T0, T0 + 60 * MINUTE, "8:30 PM")


@pytest.mark.parametrize("at,busy,synced,since,expected", [
    (-1, False, True, 0, None),                    # not due yet
    (0, False, True, 0, OPEN),
    (49, False, True, 0, OPEN),                    # late, with 11 minutes left
    (50, False, True, 0, OPEN),                    # exactly 10 left: still opens
    (51, False, True, 0, MISSED),                  # fewer than 10 left
    (0, True, True, 0, SKIPPED),                   # another net is open
    (5, False, False, 0, None),                    # waits for the clock
    (55, False, False, 0, None),                   # and judges nothing until it is synchronised
    (60, True, False, 0, None),
    (60, False, True, 0, MISSED),                  # the station was down for the whole window
    (60, False, True, T0 + 1, None),               # ...before it ever started: not its business
    (30, False, True, T0 + 20 * MINUTE, OPEN),     # first start inside the window: opens late
])
def test_decide(at, busy, synced, since, expected):
    assert decide(OCC, T0 + at * MINUTE, busy=busy, clock_synced=synced, since=since) == expected


def test_net_id_and_next():
    assert net_id("kd5dx-1", T0) == "kd5dx-1:1796693400000"
    later = Occurrence("mesh-net", "MCARC Mesh Net", "2026-12-14", T0 + 7 * 1440 * MINUTE,
                       T0 + (7 * 1440 + 60) * MINUTE, "8:30 PM")
    assert next_occurrence((OCC, later), T0 - 1) is OCC
    assert next_occurrence((OCC, later), T0) is later
    assert next_occurrence((OCC, later), later.opens_at) is None
