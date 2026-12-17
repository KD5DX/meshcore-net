"""The site adapter: the station's side of contract v1 (docs/contract/CONTRACT.md).

``Site`` makes the calls (config, events, heartbeat, register, commands, bulletin), signed with the
station key or carrying a token. ``Delivery`` empties the outbox into ``POST /events``, in
order, and does what the contract's status table says for each answer:

| Status | What the station does |
|---|---|
| 200 | Mark the batch delivered |
| 400 | Set the bad event aside (never resent); the rest go on |
| 401 | Keep everything; report the reason; try again in a minute |
| 409 | Renumber everything undelivered above the website's ``max_seq``; resend |
| 413 | Send smaller batches |
| 503, no answer, anything else | Keep everything; retry with backoff |

From contract 1.13 a 503 may say the website's database refused (``reason``: ``database-limit`` or
``database``), and for the daily limit carry ``Retry-After``, the seconds until it resets. Deliveries
then wait that long (at most a day) instead of backing off from 5 seconds; heartbeats go on, and the
runner wakes delivery early once one is answered again.

Before sending, each batch is checked with the website's own rules (``contract.check_batch``),
so a malformed event is set aside here, with the website's words, without costing a round trip.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from . import __version__
from .contract import EVENTS_MAX_BYTES, EVENTS_MAX_PER_BATCH, SCHEMA, check_batch
from .signing import StationKey
from .store import Store

log = logging.getLogger("meshcorenet.site")

API = "/api/mesh/v1/"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
TIMEOUT_S = 20
BACKOFF_MIN_S = 5
BACKOFF_MAX_S = 300
UNAUTHORIZED_RETRY_S = 60
RETRY_AFTER_MAX_S = 24 * 3600  # a Retry-After longer than a day is not believed
EVENT_INDEX = re.compile(r"^events\[(\d+)\]")


def check_site_url(url: str) -> str:
    """The club's website as a base URL without a trailing slash. HTTPS is required; plain
    HTTP only for a website running on this computer, for testing."""
    parts = urlsplit((url or "").strip())
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise ValueError(f"{url!r} is not a website address (https://...)")
    if parts.scheme == "http" and parts.hostname not in LOCAL_HOSTS:
        raise ValueError(f"{url!r}: use https (plain http is allowed only for localhost, for testing)")
    if parts.query or parts.fragment:
        raise ValueError(f"{url!r}: just the website, with no ?query or #fragment")
    return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}"


def encode(body: Any) -> bytes:
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


@dataclass(frozen=True)
class Answer:
    status: int  # 0: no answer (network error or timeout)
    body: Any = None
    etag: str | None = None
    error: str | None = None
    retry_after: int | None = None  # a Retry-After header in whole seconds; None without one (or a date)

    @property
    def site_reason(self) -> str | None:
        """Why a 503 failed, when the website says (contract 1.13: ``database-limit``, ``database``)."""
        b = self.body if isinstance(self.body, dict) else {}
        r = b.get("reason")
        return r if self.status == 503 and isinstance(r, str) and r else None

    @property
    def reason(self) -> str:
        """In words a volunteer can act on."""
        if self.status == 0:
            return f"no answer from the website ({self.error})"
        b = self.body if isinstance(self.body, dict) else {}
        detail = b.get("reason") or b.get("error") or ""
        problems = "; ".join(str(p) for p in b.get("problems", [])[:3])
        return f"HTTP {self.status}" + (f" {detail}" if detail else "") + (f": {problems}" if problems else "")


class Site:
    def __init__(self, url: str, station: str, *, key: StationKey | None = None, token: str | None = None,
                 clock: Callable[[], float] = time.time, timeout_s: float = TIMEOUT_S):
        self.base = check_site_url(url)
        self.station = station
        self.key = key
        self.token = token
        self.clock = clock
        self.timeout = aiohttp.ClientTimeout(total=timeout_s)
        self._session: aiohttp.ClientSession | None = None

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def call(self, method: str, endpoint: str, body: Any = None, *, etag: str | None = None,
                   sign_with: StationKey | None = None) -> Answer:
        url = self.base + API + endpoint
        path = urlsplit(url).path
        data = b"" if body is None else encode(body)
        headers: dict[str, str] = {"User-Agent": f"MeshCoreNet/{__version__}", "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if etag:
            headers["If-None-Match"] = etag
        key = sign_with or self.key
        if key is not None:
            headers.update(key.headers(method, path, data, int(self.clock() * 1000)))
        elif self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=self.timeout)
        try:
            async with self._session.request(method, url, data=data or None, headers=headers,
                                             allow_redirects=False) as r:
                raw = await r.read()
                try:
                    parsed = json.loads(raw) if raw else None
                except ValueError:
                    parsed = None
                return Answer(r.status, parsed, r.headers.get("ETag"), retry_after=retry_after(r.headers))
        except (aiohttp.ClientError, TimeoutError, OSError) as e:
            return Answer(0, error=str(e) or type(e).__name__)

    async def config(self, etag: str | None = None) -> Answer:
        return await self.call("GET", "config", etag=etag)

    async def events(self, events: list[dict]) -> Answer:
        return await self.call("POST", "events", {"schema": SCHEMA, "station": self.station, "events": events})

    async def commands(self) -> Answer:
        """Commands an officer queued for this station on the website's console."""
        return await self.call("GET", "commands")

    async def bulletin(self) -> Answer:
        """The news and the club's coming nets and events (contract 1.9). A site before 1.9
        answers 404."""
        return await self.call("GET", "bulletin")

    async def heartbeat(self, body: dict) -> Answer:
        return await self.call("POST", "heartbeat", {"schema": SCHEMA, "station": self.station, "version": __version__,
                                                     **body})

    async def register(self) -> Answer:
        """Ask the website to register this station's key. Always signed by that key, which
        proves the station holds it; a token cannot register."""
        if self.key is None:
            raise ValueError("registering needs the station key (meshcorenet setup makes one)")
        return await self.call("POST", "register", {"schema": SCHEMA, "public_key": self.key.public_key},
                               sign_with=self.key)


def retry_after(headers: Any) -> int | None:
    """A ``Retry-After`` of whole seconds. The HTTP-date form is not one mcarc.org sends: None."""
    raw = (headers.get("Retry-After") or "").strip()
    return int(raw) if raw.isascii() and raw.isdigit() else None


@dataclass
class Delivery:
    """Empties the outbox into ``POST /events``. Call ``step`` until it returns None."""
    store: Store
    site: Site
    clock: Callable[[], float] = time.time
    limit: int = EVENTS_MAX_PER_BATCH
    solo_until: int = 0  # after a 400, send one at a time up to this seq to find the bad one
    backoff_s: float = 0
    last: Answer | None = None
    delivered: int = 0
    failing_since: int | None = None  # ms: the first failed attempt since the last delivery
    _log_key: str = field(default="", repr=False)

    @property
    def online(self) -> bool:
        return self.last is None or self.last.status not in (0, 429) and self.last.status < 500

    async def step(self) -> float | None:
        """Send one batch. Returns the seconds to wait before the next step (0: go again
        now), or None when nothing is waiting."""
        pending = self.store.pending(self.limit)
        if not pending:
            return None
        if pending[0]["seq"] <= self.solo_until:
            pending = pending[:1]
        pending = self._precheck(pending)
        if not pending:
            return 0
        while len(pending) > 1 and len(encode({"schema": SCHEMA, "station": self.site.station,
                                              "events": pending})) > EVENTS_MAX_BYTES:
            pending = pending[: len(pending) // 2]
        seqs = [e["seq"] for e in pending]
        a = await self.site.events(pending)
        self.last = a
        now = int(self.clock() * 1000)
        if a.status == 200:
            self.store.mark_sent(seqs, now)
            self.delivered += len(seqs)
            self.backoff_s = 0
            self.failing_since = None
            self._log_key = "ok"
            log.info("delivered events %d-%d (%s)", seqs[0], seqs[-1], a.body)
            return 0
        if a.status == 400 or (a.status == 413 and len(seqs) == 1):
            if len(seqs) == 1:
                self.store.set_aside(seqs, a.reason)
                log.error("the website refused event %d; set aside, never resent: %s", seqs[0], a.reason)
            else:
                self.solo_until = seqs[-1]
            return 0
        if a.status == 413:
            self.limit = max(1, len(seqs) // 2)
            return 0
        if a.status == 409:
            top = a.body.get("max_seq") if isinstance(a.body, dict) else None
            if isinstance(top, int) and not isinstance(top, bool):
                n = self.store.renumber_pending(top)
                log.warning("the website already has events up to seq %d (this station's store was replaced?); "
                            "renumbered %d undelivered events above it", top, n)
                return 0
        if self.failing_since is None:
            self.failing_since = now
        if a.status == 401:
            self._say("error", f"401 {a.reason}", f"the website refused this station's credential ({a.reason}); "
                                                  "events are kept. `meshcorenet doctor` explains")
            return UNAUTHORIZED_RETRY_S
        if a.status == 503 and a.retry_after is not None:
            wait = min(RETRY_AFTER_MAX_S, max(BACKOFF_MIN_S, a.retry_after))
            self._say("warning", f"wait {a.site_reason}", f"the website asks the station to wait ({a.reason}); "
                                                          f"{self.store.pending_count()} events kept, trying again "
                                                          f"in {wait // 60} min, or as soon as it answers again")
            return wait
        self.backoff_s = min(BACKOFF_MAX_S, max(BACKOFF_MIN_S, self.backoff_s * 2))
        self._say("warning", f"down {a.status}", f"could not deliver events ({a.reason}); "
                                                 f"{self.store.pending_count()} kept, retrying")
        return self.backoff_s

    def _precheck(self, pending: list[dict]) -> list[dict]:
        """Set aside the events the website's own rules would refuse; return the rest."""
        problems = check_batch({"schema": SCHEMA, "station": self.site.station, "events": pending},
                               self.site.station)
        bad: dict[int, list[str]] = {}
        for p in problems:
            m = EVENT_INDEX.match(p)
            if m and int(m.group(1)) < len(pending):
                bad.setdefault(int(m.group(1)), []).append(p)
        for i, reasons in bad.items():
            seq = pending[i]["seq"]
            self.store.set_aside([seq], "; ".join(reasons))
            log.error("event %d breaks contract v1; set aside, never sent: %s", seq, "; ".join(reasons))
        return [e for i, e in enumerate(pending) if i not in bad]

    def _say(self, level: str, key: str, message: str) -> None:
        """Log a change of state once, not on every retry."""
        if key != self._log_key:
            self._log_key = key
            getattr(log, level)(message)
