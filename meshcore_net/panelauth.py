"""The panel's PIN, its session cookie, and the lockout.

The station's own computer needs no PIN: its screen shows the panel as it is. Every other
device on the home Wi-Fi signs in once with the PIN and gets a cookie good for 90 days.

**``panel.secret``** in the station's folder (mode 600, never in ``config.toml``, so ``setup``
never rewrites it) holds an scrypt hash of the PIN and the key that signs cookies. A new PIN
gets a new key, which signs every device out. The panel reads the file again whenever it
changes, so ``meshcorenet panel-pin`` needs no restart.

**The cookie** is ``{expires}.{HMAC-SHA256(key, expires)}``: the station checks the expiry it
signed, so a device cannot stretch it, and keeps nothing in memory, so a restart signs nobody
out.

**The lockout:** 5 wrong PINs from one address lock that address out for 5 minutes, and 20
wrong PINs from all addresses together lock everyone out for 5 minutes, so a device that
keeps changing its address (IPv6 makes that easy) cannot get round the first rule.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

SECRET_FILE = "panel.secret"
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 1  # about 20 ms on a Mac, a little more on a Pi 5
PIN_MIN, PIN_MAX = 4, 64
COOKIE = "panel"
SESSION_S = 90 * 24 * 3600
TRIES = 5
GLOBAL_TRIES = 20
LOCK_S = 5 * 60


class PinError(ValueError):
    pass


def check_pin(pin: str) -> str:
    """The PIN as it will be stored, or PinError saying what is wrong with it."""
    if not isinstance(pin, str):
        raise PinError("the PIN must be text")
    pin = pin.strip()
    if not PIN_MIN <= len(pin) <= PIN_MAX:
        raise PinError(f"the PIN must be {PIN_MIN} to {PIN_MAX} characters")
    if any(ord(c) < 32 or ord(c) == 127 for c in pin):
        raise PinError("the PIN must not contain control characters")
    return pin


@dataclass(frozen=True)
class Secret:
    salt: bytes
    hash: bytes
    cookie_key: bytes
    set_at: int  # epoch ms
    n: int = SCRYPT_N
    r: int = SCRYPT_R
    p: int = SCRYPT_P

    @classmethod
    def new(cls, pin: str, now_ms: int) -> Secret:
        salt = secrets.token_bytes(16)
        return cls(salt=salt, hash=_scrypt(check_pin(pin), salt, SCRYPT_N, SCRYPT_R, SCRYPT_P),
                   cookie_key=secrets.token_bytes(32), set_at=now_ms)

    def matches(self, pin: str) -> bool:
        """Slow on purpose (scrypt): call it off the event loop."""
        if not isinstance(pin, str) or not PIN_MIN <= len(pin.strip()) <= PIN_MAX:
            return False
        return hmac.compare_digest(_scrypt(pin.strip(), self.salt, self.n, self.r, self.p), self.hash)

    def cookie(self, now_s: float) -> str:
        expires = int(now_s) + SESSION_S
        return f"{expires}.{self._mac(expires)}"

    def signed_in(self, cookie: str | None, now_s: float) -> bool:
        if not cookie:
            return False
        expires, _, mac = cookie.partition(".")
        if not expires.isdigit() or int(expires) <= now_s:
            return False
        return hmac.compare_digest(mac, self._mac(int(expires)))

    def _mac(self, expires: int) -> str:
        return hmac.new(self.cookie_key, f"panel-session:{expires}".encode(), hashlib.sha256).hexdigest()

    def to_json(self) -> dict:
        return {"v": 1, "salt": self.salt.hex(), "hash": self.hash.hex(), "cookie_key": self.cookie_key.hex(),
                "set_at": self.set_at, "n": self.n, "r": self.r, "p": self.p}

    @classmethod
    def from_json(cls, raw: dict) -> Secret:
        if raw.get("v") != 1:
            raise ValueError(f"version {raw.get('v')!r}")
        return cls(salt=bytes.fromhex(raw["salt"]), hash=bytes.fromhex(raw["hash"]),
                   cookie_key=bytes.fromhex(raw["cookie_key"]), set_at=int(raw["set_at"]),
                   n=int(raw["n"]), r=int(raw["r"]), p=int(raw["p"]))


def _scrypt(pin: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(pin.encode(), salt=salt, n=n, r=r, p=p, dklen=32, maxmem=64 * 1024 * 1024)


def write_secret(home: Path, secret: Secret, name: str = SECRET_FILE) -> Path:
    """Write ``panel.secret`` (or ``name``) readable by its owner only, replacing any old one whole."""
    path = Path(home) / name
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(secret.to_json(), f)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


class SecretFile:
    """``panel.secret``, read again whenever it changes. None while there is no PIN (or the
    file does not read: then nobody can sign in, which fails safe)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.problem: str | None = None
        self._seen: tuple | None = None
        self._secret: Secret | None = None

    def get(self) -> Secret | None:
        try:
            st = self.path.stat()
            seen = (st.st_mtime_ns, st.st_size, st.st_ino)
        except FileNotFoundError:
            self._seen, self._secret, self.problem = None, None, None
            return None
        if seen != self._seen:
            self._seen = seen
            try:
                self._secret, self.problem = Secret.from_json(json.loads(self.path.read_text(encoding="utf-8"))), None
            except (OSError, ValueError, KeyError, TypeError) as e:
                self._secret, self.problem = None, f"{self.path} does not read ({e}): run `meshcorenet panel-pin` again"
        return self._secret


class Lockout:
    """Wrong PINs, per address and all together. ``wait(addr)`` is the seconds that address
    must wait before it may try again (0: it may)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, tries: int = TRIES,
                 global_tries: int = GLOBAL_TRIES, lock_s: float = LOCK_S):
        self.clock, self.tries, self.global_tries, self.lock_s = clock, tries, global_tries, lock_s
        self._failures: dict[str, deque] = {}
        self._all: deque = deque()
        self._until: dict[str, float] = {}
        self._all_until = 0.0

    def wait(self, addr: str) -> float:
        now = self.clock()
        self._prune(now)
        return max(0.0, self._until.get(addr, 0.0) - now, self._all_until - now)

    def failed(self, addr: str) -> None:
        now = self.clock()
        self._prune(now)
        mine = self._failures.setdefault(addr, deque())
        mine.append(now)
        self._all.append(now)
        if len(mine) >= self.tries:
            self._until[addr] = now + self.lock_s
            mine.clear()
        if len(self._all) >= self.global_tries:
            self._all_until = now + self.lock_s
            self._all.clear()

    def succeeded(self, addr: str) -> None:
        self._failures.pop(addr, None)

    def _prune(self, now: float) -> None:
        cutoff = now - self.lock_s
        while self._all and self._all[0] < cutoff:
            self._all.popleft()
        for addr in list(self._failures):
            q = self._failures[addr]
            while q and q[0] < cutoff:
                q.popleft()
            if not q:
                del self._failures[addr]
        for addr in [a for a, t in self._until.items() if t <= now]:
            del self._until[addr]
