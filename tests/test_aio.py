"""wait_event: a loop waiting on an event with a timeout must stop when it is cancelled, even if
the event is set at the same moment (python/cpython#86296: asyncio.wait_for loses that
cancellation on Python 3.10 and 3.11, and the station's stop then waited for ever)."""

from __future__ import annotations

import asyncio

import pytest

from meshcore_net.aio import wait_event


def test_a_cancellation_that_arrives_as_the_event_is_set_is_not_lost():
    async def t():
        for _ in range(50):
            event = asyncio.Event()
            task = asyncio.ensure_future(wait_event(event, 10))
            await asyncio.sleep(0)  # it is waiting now
            event.set()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    asyncio.run(t())


def test_it_says_whether_the_event_came_or_the_time_ran_out():
    async def t():
        event = asyncio.Event()
        assert await wait_event(event, 0.01) is False
        asyncio.get_running_loop().call_later(0.01, event.set)
        assert await wait_event(event, 5) is True
        assert await wait_event(event, 0) is True  # already set
    asyncio.run(t())
