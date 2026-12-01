"""Noticing that the computer the station runs on was asleep.

A sleeping computer runs nothing: the station neither hears the radio nor reaches the
website, and when it wakes nothing in its own state says it was ever away. A laptop with
its lid closed sleeps even under ``caffeinate -i`` (``-s`` holds off sleep only on mains
power), and it may wake for a few seconds every couple of minutes, which is enough to drop
and re-make a Bluetooth link but not to run a net.

Two clocks tell sleep apart from everything else. Both only ever move forward, at the same
rate while the computer is awake, but only one of them counts the time it spends asleep:

- macOS: ``CLOCK_MONOTONIC`` counts sleep; ``CLOCK_UPTIME_RAW`` (what ``time.monotonic``
  uses there) does not;
- Linux: ``CLOCK_BOOTTIME`` counts suspend; ``CLOCK_MONOTONIC`` does not.

So the gap that opens between them between two looks is exactly the time asleep, and
setting the wall clock moves neither. Elsewhere the wall clock stands in for the first,
which a clock change can fool; the threshold keeps the small corrections time sync makes
from counting.
"""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

SLEEP_MIN_S = 10.0  # shorter gaps are not reported
CHECK_S = 5.0


def sleep_clocks() -> tuple[Callable[[], float], Callable[[], float]]:
    """(a clock that counts time asleep, one that does not), the best pair this system has."""
    if sys.platform == "darwin" and hasattr(time, "CLOCK_UPTIME_RAW"):
        return (lambda: time.clock_gettime(time.CLOCK_MONOTONIC),
                lambda: time.clock_gettime(time.CLOCK_UPTIME_RAW))
    if hasattr(time, "CLOCK_BOOTTIME"):
        return (lambda: time.clock_gettime(time.CLOCK_BOOTTIME),
                lambda: time.clock_gettime(time.CLOCK_MONOTONIC))
    return time.time, time.monotonic


def span(seconds: float) -> str:
    """A length of time for a log line or `status`: "45 s", "2 min 05 s", "8 h 39 min"."""
    s = int(round(seconds))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min {s % 60:02d} s"
    return f"{s // 3600} h {s % 3600 // 60:02d} min"


@dataclass
class SleepRecord:
    """The computer's sleep since the station started (contract 1.2, the heartbeat's ``host``)."""
    sleeps: int = 0
    asleep_s: float = 0.0
    last_at: int | None = None  # epoch ms when the latest sleep began, to within a look (5 s)
    last_s: float | None = None

    def heartbeat(self) -> dict:
        body: dict = {"sleeps": self.sleeps, "asleep_s": int(round(self.asleep_s))}
        if self.last_at is not None and self.last_s is not None:
            body |= {"last_sleep_at": self.last_at, "last_sleep_s": int(round(self.last_s))}
        return body


class SleepWatch:
    """Looks every few seconds; a gap of at least ``min_s`` between the two clocks is a sleep.

    Sleeps that end and begin again before the station gets to look count as one, so
    ``sleeps`` is a lower bound and ``asleep_s`` is exact."""

    def __init__(self, *, with_sleep: Callable[[], float] | None = None,
                 without_sleep: Callable[[], float] | None = None, wall: Callable[[], float] = time.time,
                 min_s: float = SLEEP_MIN_S, check_s: float = CHECK_S,
                 on_sleep: Callable[[float, SleepRecord], None] = lambda asleep_s, record: None):
        if with_sleep is None or without_sleep is None:
            with_sleep, without_sleep = sleep_clocks()
        self.with_sleep, self.without_sleep, self.wall = with_sleep, without_sleep, wall
        self.min_s, self.check_s = min_s, check_s
        self.on_sleep = on_sleep
        self.record = SleepRecord()
        self._with, self._without = with_sleep(), without_sleep()

    def check(self) -> float | None:
        """Seconds asleep since the last look, when at least ``min_s``; otherwise None."""
        a, b = self.with_sleep(), self.without_sleep()
        asleep = (a - self._with) - (b - self._without)
        self._with, self._without = a, b
        if asleep < self.min_s:
            return None
        r = self.record
        r.sleeps += 1
        r.asleep_s += asleep
        r.last_at = int((self.wall() - asleep) * 1000)
        r.last_s = asleep
        return asleep

    async def run(self) -> None:
        while True:
            await asyncio.sleep(self.check_s)
            asleep = self.check()
            if asleep is not None:
                self.on_sleep(asleep, self.record)
