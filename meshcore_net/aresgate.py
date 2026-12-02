"""The Emergency Coordinator's passcode (contract 1.8), checked before a direct message reaches
the engine, so the engine stays quick and pure and the passcode goes no further.

A coordinator's direct message carries the passcode as the word after the command:
``!net activate <passcode> ...``, ``!net ncs <passcode> <call>``, ``!net close <passcode>``.
The gate masks it in the text the engine sees (and so in every event and log line after it),
and gives its verdict:

- ``ok``: the passcode matches ``ares.secret`` (set with ``meshcorenet ares-passcode``);
- ``wrong``: it does not. Five wrong tries from one node lock that node out for 15 minutes,
  and twenty from all nodes together lock everyone out (``panelauth.Lockout``);
- ``locked``: that node, or everyone, must wait ``wait_s`` seconds first;
- ``unset``: this station has no passcode, so nobody can activate;
- ``error``: the check itself failed (logged): treated as no.

Any other direct message passes unchanged, with no verdict. The check is scrypt, slow on
purpose, so it runs off the event loop, one at a time.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path

from .engine import DirectMessage
from .panelauth import Lockout, PinError, SecretFile

ARES_SECRET_FILE = "ares.secret"
PASSCODE_MIN, PASSCODE_MAX = 8, 64
LOCK_S = 15 * 60
MASK = "••••"
_GATED = re.compile(r"^\s*(!net)\s+(activate|ncs|close)\s+(\S+)(.*)$", re.IGNORECASE | re.DOTALL)


def check_passcode(passcode: str) -> str:
    """The passcode as it will be stored, or PinError saying what is wrong with it. It is one
    word, typed on a radio: no spaces."""
    if not isinstance(passcode, str):
        raise PinError("the passcode must be text")
    p = passcode.strip()
    if not PASSCODE_MIN <= len(p) <= PASSCODE_MAX:
        raise PinError(f"the passcode must be {PASSCODE_MIN} to {PASSCODE_MAX} characters")
    if any(c.isspace() for c in p):
        raise PinError("the passcode must be one word, with no spaces")
    if any(ord(c) < 32 or ord(c) == 127 for c in p):
        raise PinError("the passcode must not contain control characters")
    return p


def split(text: str) -> tuple[str, str | None]:
    """``text`` with the passcode masked, and the passcode; or ``text`` and None when it carries
    none (``!net close`` with nothing after it is the net control's, not the coordinator's)."""
    m = _GATED.match(text)
    if not m:
        return text, None
    return f"{m.group(1)} {m.group(2).lower()} {MASK}{m.group(4)}", m.group(3)


Executor = Callable[..., Awaitable]


class Gate:
    def __init__(self, home: Path, lockout: Lockout | None = None):
        self.secret = SecretFile(Path(home) / ARES_SECRET_FILE)
        self.lockout = lockout or Lockout(lock_s=LOCK_S)
        self._one_at_a_time = asyncio.Lock()

    def is_set(self) -> bool:
        return self.secret.get() is not None

    async def check(self, dm: DirectMessage, run: Executor) -> DirectMessage:
        masked, passcode = split(dm.text)
        if passcode is None:
            return dm
        async with self._one_at_a_time:  # a burst of guesses cannot outrun the lockout
            secret = self.secret.get()
            if secret is None:
                return replace(dm, text=masked, passcode="unset")
            wait = self.lockout.wait(dm.key)
            if wait > 0:
                return replace(dm, text=masked, passcode="locked", wait_s=int(wait) + 1)
            ok = await run(secret.matches, passcode)
            if ok:
                self.lockout.succeeded(dm.key)
            else:
                self.lockout.failed(dm.key)
            return replace(dm, text=masked, passcode="ok" if ok else "wrong")
