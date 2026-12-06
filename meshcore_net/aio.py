"""Small asyncio helpers the station's loops share."""

from __future__ import annotations

import asyncio


async def wait_event(event: asyncio.Event, timeout: float) -> bool:
    """Wait for ``event`` for at most ``timeout`` seconds; True if it was set.

    Not ``asyncio.wait_for(event.wait(), timeout)``: on Python 3.10 and 3.11 that loses a
    cancellation which arrives just as the event is set (python/cpython#86296, fixed in 3.12),
    and a loop waiting that way then never stops. The station's stop, and the restart an
    upgrade does, would wait for ever (or until systemd kills it). Found by a test that
    stopped the station just after a net opened."""
    if event.is_set():
        return True
    waiter = asyncio.ensure_future(event.wait())
    try:
        done, _ = await asyncio.wait({waiter}, timeout=timeout)
    finally:
        waiter.cancel()
    return bool(done)
