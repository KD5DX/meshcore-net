"""The sleep watch, on clocks the test moves: a sleep is the gap that opens between a clock
that counts time asleep and one that does not, and nothing else counts."""

import asyncio
import sys
import time

import pytest

from meshcore_net import hostsleep
from meshcore_net.hostsleep import SleepRecord, SleepWatch

WALL0 = 1_796_690_000.0  # epoch seconds


class Clocks:
    """A computer's three clocks. ``awake(s)`` moves all of them; ``asleep(s)`` moves the
    clock that counts sleep and the wall clock, as a sleeping computer does."""

    def __init__(self):
        self.counting, self.not_counting, self.wall_t = 1_000.0, 500.0, WALL0

    def awake(self, s: float) -> None:
        self.counting += s
        self.not_counting += s
        self.wall_t += s

    def asleep(self, s: float) -> None:
        self.counting += s
        self.wall_t += s

    def watch(self, **kw) -> SleepWatch:
        return SleepWatch(with_sleep=lambda: self.counting, without_sleep=lambda: self.not_counting,
                          wall=lambda: self.wall_t, **kw)


def test_awake_time_is_never_a_sleep():
    c = Clocks()
    w = c.watch()
    for _ in range(100):
        c.awake(5)
        assert w.check() is None
    assert w.record == SleepRecord()
    assert w.record.heartbeat() == {"sleeps": 0, "asleep_s": 0}


def test_a_sleep_is_measured_exactly_and_dated_from_when_it_began():
    c = Clocks()
    w = c.watch()
    c.awake(2)
    began = c.wall_t
    c.asleep(125)
    c.awake(3)  # the station looks a few seconds after waking
    assert w.check() == 125
    assert w.record.heartbeat() == {"sleeps": 1, "asleep_s": 125, "last_sleep_at": int((began + 3) * 1000),
                                    "last_sleep_s": 125}
    # Dated from the look, so to within one look: here 3 s late, never early.
    assert 0 <= w.record.last_at - int(began * 1000) <= 5_000


def test_a_gap_under_the_threshold_is_not_a_sleep_and_does_not_carry_over():
    c = Clocks()
    w = c.watch(min_s=10)
    c.asleep(9.9)
    assert w.check() is None
    c.asleep(9.9)  # two short gaps in a row are not added together
    assert w.check() is None
    assert w.record.sleeps == 0


def test_sleeps_add_up_and_the_latest_is_kept():
    c = Clocks()
    w = c.watch()
    c.asleep(600)
    w.check()
    c.awake(5)
    c.asleep(30)
    c.asleep(30)  # two sleeps before the station gets to look count as one
    w.check()
    r = w.record
    assert (r.sleeps, round(r.asleep_s), round(r.last_s)) == (2, 660, 60)


def test_a_changed_wall_clock_is_not_a_sleep():
    c = Clocks()
    w = c.watch()
    c.wall_t += 3600  # someone set the clock an hour ahead
    c.awake(5)
    assert w.check() is None
    c.wall_t -= 7200
    c.awake(5)
    assert w.check() is None


def test_the_watch_reports_each_sleep_as_it_finds_it():
    c = Clocks()
    seen = []
    w = c.watch(check_s=0, on_sleep=lambda s, record: seen.append((s, record.sleeps)))

    async def main():
        task = asyncio.create_task(w.run())
        await asyncio.sleep(0)
        c.asleep(40)
        for _ in range(3):
            await asyncio.sleep(0)
        task.cancel()

    asyncio.run(main())
    assert seen == [(40, 1)]


@pytest.mark.skipif(sys.platform != "darwin", reason="the macOS clock pair")
def test_on_macos_the_pair_is_monotonic_against_uptime():
    counting, not_counting = hostsleep.sleep_clocks()
    # The uptime clock is the one time.monotonic uses, and has fallen behind by every
    # second this Mac has slept since it started.
    assert abs(not_counting() - time.monotonic()) < 1
    assert counting() >= not_counting()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the Linux clock pair")
def test_on_linux_the_pair_is_boottime_against_monotonic():
    counting, not_counting = hostsleep.sleep_clocks()
    assert abs(not_counting() - time.monotonic()) < 1
    assert counting() >= not_counting()


def test_without_a_clock_pair_the_wall_clock_stands_in(monkeypatch):
    monkeypatch.setattr(hostsleep.sys, "platform", "win32")
    monkeypatch.delattr(hostsleep.time, "CLOCK_BOOTTIME", raising=False)
    counting, not_counting = hostsleep.sleep_clocks()
    assert (counting, not_counting) == (time.time, time.monotonic)
