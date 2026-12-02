"""The station's panel: a small web server inside the station, for the screen of the computer
it runs on, and (with ``listen = "lan"``) for phones and computers on the home Wi-Fi.

    GET  /             the page; for another device not signed in, the sign-in page, or the
                       no-PIN page while the station has no PIN
    GET  /static/...   the pages' stylesheet, scripts and icon
    GET  /api/state    what the panel shows (panelstate.py), as JSON with an ETag; 304 when
                       the page already has it. ``X-Panel-Now`` carries the station's clock
                       on every answer, a 304 too, so the page counts down by itself.
    POST /api/login    ``{"pin": ...}``: 204 and the session cookie; 401 wrong PIN; 429 locked
                       out (``Retry-After``); 409 no PIN set

It runs in the station's own process and event loop, because only one program can hold the
node, and it must never cost the net anything:

- it only looks: everything it learns arrives through the station's guarded hooks
  (``observe``, ``outcome``, ``attach``), after the sends have gone to the transmitter;
- the station starts it first, so the page can say it is waiting for the website, and a
  panel that cannot start (the port is taken) is logged and the station runs without it;
- the station stops it first, before the store closes under its requests;
- it writes no access log: a page asking every second would put 86,000 lines a day into
  the journal;
- its own runner, never ``web.run_app``, which would take over the station's signals;
- the PIN's scrypt runs in an executor, one sign-in at a time, never on the event loop.

**Who may ask.**

- **The station's own computer** (a request from a loopback address) needs no PIN: its screen
  shows the panel as it is. Anything that can make such a request already runs on that
  computer, where the station's key is.
- **Any other device** needs the PIN once (panelauth.py), and then a cookie good for 90 days.
- **The Host must name this computer:** ``localhost``, ``127.0.0.1``, ``[::1]``, and with
  ``listen = "lan"`` also an IP address, its hostname, or ``hostname.local``. A web page can
  point a hostname of its own at the station (DNS rebinding), but its browser still sends that
  hostname as the Host, so the page gets a 400.
- **A POST must be JSON, carry ``X-Panel``, and come from a page whose Origin is the Host it
  names**, so no other web page can post to the panel, including one open in the station
  computer's own browser.
- **The Content-Security-Policy** lets the pages load only their own files.

Plain HTTP on the home Wi-Fi is an accepted risk: someone holding the Wi-Fi key could watch a
sign-in. The port is never forwarded.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import socket
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from aiohttp import web

from .localconfig import PanelSettings
from .panelauth import COOKIE, SECRET_FILE, SESSION_S, Lockout, SecretFile
from .panelstate import PanelState

if TYPE_CHECKING:  # pragma: no cover
    from .runner import Station

log = logging.getLogger("meshcorenet")

STATIC = Path(__file__).parent / "panel_static"
BIND = {"local": "127.0.0.1", "lan": None}  # None: every address this computer has
LOCAL_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})
OPEN_PATHS = ("/static/", "/api/login")  # what another device may ask for before it signs in
SHUTDOWN_S = 1.0  # aiohttp 3.9 moved this onto the runner; MeshCoreNet needs >=3.9
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


def host_name(host: str | None) -> str:
    """The name in a Host header, without its port: ``[::1]:8765`` → ``::1``."""
    host = (host or "").strip().lower()
    if host.startswith("["):
        return host[1:host.find("]")] if "]" in host else ""
    if host.count(":") == 1:
        host = host.split(":", 1)[0]
    return host.rstrip(".")


def is_ip(name: str) -> bool:
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def is_loopback(remote: str | None) -> bool:
    """Whether a peer address is this computer itself (``::ffff:127.0.0.1`` too)."""
    try:
        addr = ipaddress.ip_address(remote or "")
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    return (mapped or addr).is_loopback


def same_origin(origin: str | None, host: str | None) -> bool:
    if not origin or not host:
        return False
    parts = urlsplit(origin)
    return parts.scheme == "http" and parts.netloc.lower() == host.strip().lower()


class Panel:
    def __init__(self, station: Station, settings: PanelSettings, *, state: PanelState | None = None,
                 secret: SecretFile | None = None, wall: Callable[[], float] = time.time,
                 lockout: Lockout | None = None, hostname: str | None = None):
        self.station = station
        self.settings = settings
        self.state = state or PanelState(station)
        self.secret = secret or SecretFile(station.cfg.home / SECRET_FILE)
        self.wall = wall  # real time, for cookies (the demo's station clock runs fast)
        self.lockout = lockout or Lockout()
        self.hostname = (hostname or socket.gethostname()).lower().rstrip(".")
        self.short_name = self.hostname.split(".")[0]  # "mac.lan" answers mDNS as "mac.local"
        self.port: int | None = None
        self._runner: web.AppRunner | None = None
        self._signing_in = asyncio.Lock()

    # ---- the station's hooks (each one guarded by the station) -------------------------------

    def attach(self) -> None:
        self.state.attach()

    def observe(self, inp: Any, actions: list, at: int) -> None:
        self.state.observe(inp, actions, at)

    def outcome(self, action: Any, result: str) -> None:
        self.state.outcome(action, result)

    # ---- who may ask -------------------------------------------------------------------------

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def host_allowed(self, name: str) -> bool:
        if name in LOCAL_NAMES:
            return True
        if self.settings.listen != "lan":
            return False
        return is_ip(name) or name in (self.hostname, self.short_name, f"{self.short_name}.local")

    def trusted(self, request: web.Request) -> bool:
        """The station's own computer: no PIN."""
        return is_loopback(request.remote)

    def signed_in(self, request: web.Request) -> bool:
        if self.trusted(request):
            return True
        secret = self.secret.get()
        return secret is not None and secret.signed_in(request.cookies.get(COOKIE), self.wall())

    # ---- the server --------------------------------------------------------------------------

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self._guard])
        app.router.add_get("/", self._index)
        app.router.add_get("/api/state", self._state)
        app.router.add_post("/api/login", self._login)
        app.router.add_static("/static/", STATIC)
        return app

    async def start(self) -> None:
        if self.settings.listen == "lan" and self.secret.get() is None:
            log.warning("the panel has no PIN yet, so other devices are shown only how to set one: run "
                        "`meshcorenet panel-pin`")
        runner = web.AppRunner(self.app(), access_log=None, shutdown_timeout=SHUTDOWN_S)
        await runner.setup()
        try:
            await web.TCPSite(runner, BIND[self.settings.listen], self.settings.port).start()
        except BaseException:
            await runner.cleanup()
            raise
        self._runner = runner
        # With listen = "lan" there is a socket per address family. They share the configured
        # port; with port 0 (tests) each gets its own, and 127.0.0.1 reaches the IPv4 one.
        ipv4 = [a[1] for a in runner.addresses if len(a) == 2]
        self.port = ipv4[0] if ipv4 else runner.addresses[0][1]
        where = f" and on the home Wi-Fi (http://{self.short_name}.local:{self.port}/)" \
            if self.settings.listen == "lan" else ""
        log.info("the panel is at %s%s", self.url, where)

    async def stop(self) -> None:
        runner, self._runner = self._runner, None
        if runner is not None:
            await runner.cleanup()

    @web.middleware
    async def _guard(self, request: web.Request, handler) -> web.StreamResponse:
        response = self._refuse(request)
        if response is None:
            try:
                response = await handler(request)
            except web.HTTPException as e:  # a 404, say: it carries the same headers
                e.headers.update(HEADERS)
                raise
        response.headers.update(HEADERS)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response

    def _refuse(self, request: web.Request) -> web.StreamResponse | None:
        """The answer to a request the panel will not serve, or None to serve it."""
        if not self.host_allowed(host_name(request.headers.get("Host"))):
            return web.Response(status=400, text="This panel answers only to the station's own names.\n")
        if request.method == "POST":
            if request.content_type != "application/json":
                return web.json_response({"error": "json-only"}, status=415)
            if "X-Panel" not in request.headers or not same_origin(request.headers.get("Origin"),
                                                                   request.headers.get("Host")):
                return web.json_response({"error": "not-from-the-panel"}, status=403)
        if request.path == "/" or request.path.startswith(OPEN_PATHS) or self.signed_in(request):
            return None
        return web.json_response({"error": "sign-in"}, status=401)

    async def _index(self, request: web.Request) -> web.StreamResponse:
        if self.signed_in(request):
            page = "index.html"
        else:
            page = "nopin.html" if self.secret.get() is None else "login.html"
        return web.FileResponse(STATIC / page)

    async def _login(self, request: web.Request) -> web.Response:
        if self.trusted(request):
            return web.Response(status=204)  # the station's own computer needs no PIN
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "json-only"}, status=400)
        pin = body.get("pin") if isinstance(body, dict) else None
        addr = request.remote or "?"
        async with self._signing_in:  # one at a time: a burst of guesses cannot outrun the lockout
            secret = self.secret.get()
            if secret is None:
                return web.json_response({"error": "no-pin"}, status=409)
            wait = self.lockout.wait(addr)
            if wait > 0:
                return web.json_response({"error": "locked-out"}, status=429,
                                         headers={"Retry-After": str(math.ceil(wait))})
            ok = await asyncio.get_running_loop().run_in_executor(None, secret.matches, pin)
            if not ok:
                self.lockout.failed(addr)
                log.warning("the panel: a wrong PIN from %s", addr)
                return web.json_response({"error": "wrong-pin"}, status=401)
            self.lockout.succeeded(addr)
        log.info("the panel: %s signed in", addr)
        response = web.Response(status=204)
        response.set_cookie(COOKIE, secret.cookie(self.wall()), max_age=SESSION_S, path="/", httponly=True,
                            samesite="Strict")
        return response

    async def _state(self, request: web.Request) -> web.Response:
        now = self.station.now_ms()
        body = json.dumps(self.state.snapshot(now), separators=(",", ":"), ensure_ascii=False)
        etag = self.state.etag(body)
        headers = {"ETag": etag, "Cache-Control": "no-cache", "X-Panel-Now": str(now)}
        if etag in (t.strip() for t in request.headers.get("If-None-Match", "").split(",")):
            return web.Response(status=304, headers=headers)
        return web.Response(text=body, content_type="application/json", headers=headers)
