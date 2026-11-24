"""Terminal input: operator commands typed at the console, and stdin for the simulator."""

from __future__ import annotations

import asyncio
import sys
import threading
import time

from .models import CONSOLE_KEY, DirectMsg

CONSOLE_HELP = "Console: type !open !traffic !close !status !add CALL !arm !standdown (or quit)"


def stdin_lines() -> asyncio.Queue:
    """Lines typed in the terminal; None at end of input.

    Read on a daemon thread so a pending read never holds up shutdown.
    """
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()

    def push(item) -> None:
        try:
            loop.call_soon_threadsafe(q.put_nowait, item)
        except RuntimeError:  # loop already closed
            pass

    def worker() -> None:
        try:
            for line in sys.stdin:
                push(line)
        finally:
            push(None)

    threading.Thread(target=worker, name="stdin", daemon=True).start()
    return q


async def console_commands(events: asyncio.Queue) -> None:
    """Feed typed commands to the bot as if net control had sent them by DM."""
    print(CONSOLE_HELP, flush=True)
    lines = stdin_lines()
    while (line := await lines.get()) is not None:
        line = line.strip()
        if not line:
            continue
        if line.lower() in ("quit", "exit", "/quit"):
            await events.put(None)
            return
        await events.put(DirectMsg(CONSOLE_KEY, line, time.time()))
