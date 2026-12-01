"""The station's panel: a small web server inside the station, for the screen of the computer
it runs on.

    GET /             the page (panel_static/index.html)
    GET /static/...   its stylesheet and script
    GET /api/state    what the panel shows (panelstate.py), as JSON with an ETag; 304 when
                      the page already has it. ``X-Panel-Now`` carries the station's clock
                      on every answer, a 304 too, so the page counts down by itself.

It runs in the station's own process and event loop, because only one program can hold the
node, and it must never cost the net anything:

- it only looks: everything it learns arrives through the station's guarded hooks
  (``observe``, ``outcome``, ``attach``), after the sends have gone to the transmitter;
- the station starts it first, so the page can say it is waiting for the website, and a
  panel that cannot start (the port is taken) is logged and the station runs without it;
- the station stops it first, before the store closes under its requests;
- it writes no access log: a page asking every second would put 86,000 lines a day into
  the journal;
- its own runner, never ``web.run_app``, which would take over the station's signals.

**Who may ask.** It listens on 127.0.0.1 only, and answers only requests whose Host names
this computer (``localhost``, ``127.0.0.1``, ``[::1]``). Any web page can point a hostname
of its own at 127.0.0.1 (DNS rebinding), but the browser still sends that hostname as the
Host, so the page gets a 400. The Content-Security-Policy lets the page load only its own
files.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiohttp import web

from .localconfig import PanelSettings
from .panelstate import PanelState

if TYPE_CHECKING:  # pragma: no cover
    from .runner import Station

log = logging.getLogger("meshcorenet")

STATIC = Path(__file__).parent / "panel_static"
BIND = {"local": "127.0.0.1"}
LOCAL_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})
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


class Panel:
    def __init__(self, station: Station, settings: PanelSettings, *, state: PanelState | None = None):
        self.station = station
        self.settings = settings
        self.state = state or PanelState(station)
        self.port: int | None = None
        self._runner: web.AppRunner | None = None

    # ---- the station's hooks (each one guarded by the station) -------------------------------

    def attach(self) -> None:
        self.state.attach()

    def observe(self, inp: Any, actions: list, at: int) -> None:
        self.state.observe(inp, actions, at)

    def outcome(self, action: Any, result: str) -> None:
        self.state.outcome(action, result)

    # ---- the server --------------------------------------------------------------------------

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def allowed_hosts(self) -> frozenset[str]:
        return LOCAL_NAMES

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self._guard])
        app.router.add_get("/", self._index)
        app.router.add_get("/api/state", self._state)
        app.router.add_static("/static/", STATIC)
        return app

    async def start(self) -> None:
        runner = web.AppRunner(self.app(), access_log=None, shutdown_timeout=SHUTDOWN_S)
        await runner.setup()
        try:
            await web.TCPSite(runner, BIND[self.settings.listen], self.settings.port).start()
        except BaseException:
            await runner.cleanup()
            raise
        self._runner = runner
        self.port = runner.addresses[0][1]
        log.info("the panel is at %s", self.url)

    async def stop(self) -> None:
        runner, self._runner = self._runner, None
        if runner is not None:
            await runner.cleanup()

    @web.middleware
    async def _guard(self, request: web.Request, handler) -> web.StreamResponse:
        if host_name(request.headers.get("Host")) not in self.allowed_hosts():
            response: web.StreamResponse = web.Response(
                status=400, text="This panel answers only to the computer it runs on.\n")
        else:
            try:
                response = await handler(request)
            except web.HTTPException as e:  # a 404, say: it carries the same headers
                e.headers.update(HEADERS)
                raise
        response.headers.update(HEADERS)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response

    async def _index(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(STATIC / "index.html")

    async def _state(self, request: web.Request) -> web.Response:
        now = self.station.now_ms()
        body = json.dumps(self.state.snapshot(now), separators=(",", ":"), ensure_ascii=False)
        etag = self.state.etag(body)
        headers = {"ETag": etag, "Cache-Control": "no-cache", "X-Panel-Now": str(now)}
        if etag in (t.strip() for t in request.headers.get("If-None-Match", "").split(",")):
            return web.Response(status=304, headers=headers)
        return web.Response(text=body, content_type="application/json", headers=headers)
