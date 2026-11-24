"""Live net state for people to watch.

  Live        builds the state JSON and keeps the recent channel log (in memory only).
  GuiServer   local control panel, `netbot run --gui`. Can make the node transmit, so it is
              protected by a random access code in the URL, a SameSite cookie, a header on
              every command, and (when bound to localhost) a Host check.
  LiveFeed    writes reports/live.json + live.html for the club website, read-only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import socket
import time
from collections import deque
from pathlib import Path

from aiohttp import web

from .config import Config
from .livepage import render_live_html
from .models import GUI_KEY, ChannelMsg, DirectMsg, Reception
from .parse import find_callsign, find_grid
from .report import World, _bot_info, _paths_for, _routes, build_net_report

log = logging.getLogger("netbot.web")
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
# Version of the public live.json / live POST payload. Bump on any breaking change: the club
# website stores these, and must be able to tell old shapes from new.
LIVE_SCHEMA = 1
ACTIVITY_SECONDS = 3600  # how far back the panel's "heard on the channel" layer looks


class Live:
    def __init__(self, cfg: Config, store, ctl, radio):
        self.cfg, self.store, self.ctl, self.radio = cfg, store, ctl, radio
        self.log: deque = deque(maxlen=150)
        self.replies: deque = deque(maxlen=10)
        # Between nets: what was heard on the net channel, and the routes it took. Memory only,
        # never stored or published; it exists so net control can watch the mesh between nets.
        self.heard_msgs: deque = deque(maxlen=60)
        self.heard_routes: dict[int, list[Reception]] = {}
        self.version = 0

    def changed(self) -> None:
        self.version += 1

    def record(self, direction: str, who: str, text: str, hops=None, snr=None) -> None:
        self.log.append({"at": time.time(), "dir": direction, "who": who, "text": text, "hops": hops, "snr": snr})
        self.changed()

    def heard(self, msg: ChannelMsg) -> None:
        self.heard_msgs.append(msg)
        self.changed()

    def heard_route(self, r: Reception) -> None:
        self.heard_routes.setdefault(r.msg_hash, []).append(r)
        while len(self.heard_routes) > 400:  # oldest first (dicts keep insertion order)
            self.heard_routes.pop(next(iter(self.heard_routes)))
        if any(m.msg_hash == r.msg_hash for m in self.heard_msgs):
            self.changed()  # a late copy of a message already shown: another path for the map

    def activity(self) -> dict | None:
        """Recent net-channel messages shaped like report check-ins, so the panel can map them."""
        cutoff = time.time() - ACTIVITY_SECONDS
        msgs = [m for m in self.heard_msgs if m.received_at >= cutoff]
        if not msgs:
            return None
        bot = _bot_info(self.store, self.cfg)
        world = World(self.store.nodes(), bot, self.cfg)
        rows, repeaters = [], {}
        for m in msgs:
            grid = find_grid(m.body)
            lat, lon, src = world.locate_station({"node_name": m.sender, "grid": grid})
            pt = (lat, lon) if lat is not None else None
            recs = [{"observer": r.observer, "path": r.path, "snr": r.snr, "rssi": r.rssi}
                    for r in self.heard_routes.get(m.msg_hash, [])]
            paths = _paths_for(world, pt, recs)
            for p in paths:
                for v in p["via"]:
                    if v["lat"] is not None:
                        repeaters.setdefault(v["name"], {"name": v["name"], "lat": v["lat"], "lon": v["lon"],
                                                         "checkins": 0, "quiet": False})["checkins"] += 1
            snrs = [p["snr"] for p in paths if p["snr"] is not None] + ([m.snr] if m.snr is not None else [])
            rows.append({
                "station": find_callsign(m.sender, m.body) or m.sender or "?", "node_name": m.sender,
                "text": m.body, "at": m.received_at, "time": time.strftime("%H:%M", time.localtime(m.received_at)),
                "hops": min(p["hops"] for p in paths) if paths else m.hops, "snr": max(snrs) if snrs else None,
                "late": False, "traffic": False, "source": "mesh", "grid": grid, "lat": lat, "lon": lon,
                "loc_source": src, "paths": paths, "path_count": len(paths),
                "via": [], "routes": _routes(paths),
            })
        return {"checkins": rows, "repeaters": list(repeaters.values()), "missing_regulars": [], "bot": bot,
                "minutes": ACTIVITY_SECONDS // 60}

    def reply(self, text: str) -> None:
        self.replies.append({"at": time.time(), "text": text})
        self.changed()

    def _nets(self) -> list[dict]:
        out = []
        for n in self.store.nets()[:12]:
            f = f"net-{n['id']:04d}.html"
            if n["status"] != "open" and (Path(self.cfg.storage.report_dir) / f).exists():
                out.append({"id": n["id"], "date": time.strftime("%Y-%m-%d", time.localtime(n["opened_at"])),
                            "checkins": n["checkins"], "status": n["status"], "file": f})
        return out

    def build(self, public: bool) -> dict:
        ctl, n = self.ctl, self.cfg.net
        net_id = ctl.net_id or self.store.last_net_id()
        report = None
        if net_id:
            try:
                report = build_net_report(self.store, net_id, self.cfg)
            except Exception:  # noqa: BLE001
                log.exception("live report for net %s failed", net_id)
        state = {
            "now": time.time(), "net_name": n.name, "mode": n.mode, "phase": ctl.phase.value, "net_id": ctl.net_id,
            "opened_at": ctl.opened_at, "phase_ends": ctl.phase_ends, "armed_for": ctl.armed_for,
            "schedule": f"{n.schedule_weekday[:3].title()} {n.schedule_time}" if n.schedule_weekday else "",
            "report": report, "nets": self._nets(), "bot": report["bot"] if report else _bot_info(self.store, self.cfg),
        }
        if public:
            bot_key = (self.store.get_meta("bot", {}) or {}).get("public_key", "")
            # (bot_id, net_id) identifies a net across bots and database resets.
            state.update({"schema": LIVE_SCHEMA, "bot_id": bot_key[:12] or "unknown"})
            return state
        state.update({
            "channel": {"idx": self.cfg.radio.channel_idx, "name": getattr(self.radio, "channel_name", "")},
            "pending_acks": list(ctl.pending_acks), "replies": list(self.replies), "log": list(self.log),
            "sim": self.cfg.radio.transport == "sim", "max_msg_len": n.max_msg_len,
            "radio": {"connected": bool(getattr(self.radio, "connected", True)),
                      "status": getattr(self.radio, "status", "")},
            "activity": self.activity() if ctl.net_id is None else None,
        })
        state["bot"] = {**state["bot"], "name": self.radio.info.name}
        return state


class GuiServer:
    def __init__(self, cfg: Config, live: Live, events: asyncio.Queue, radio):
        self.cfg, self.live, self.events, self.radio = cfg, live, events, radio
        self.token = secrets.token_urlsafe(12)
        self._runner: web.AppRunner | None = None
        self._closing = False
        self._page = render_live_html("control", "netbot", "/reports/")

    @property
    def url(self) -> str:
        host = self.cfg.gui.host
        if host in ("0.0.0.0", "::", ""):
            host = socket.gethostname()
        elif host == "::1":
            host = "[::1]"
        return f"http://{host}:{self.cfg.gui.port}/?t={self.token}"

    def build_app(self) -> web.Application:
        report_dir = Path(self.cfg.storage.report_dir)
        report_dir.mkdir(parents=True, exist_ok=True)
        app = web.Application(middlewares=[self._guard])
        app.router.add_get("/", self._index)
        app.router.add_get("/api/state", self._state)
        app.router.add_get("/api/events", self._sse)
        app.router.add_post("/api/command", self._command)
        app.router.add_post("/api/sim", self._sim)
        app.router.add_static("/reports", report_dir)
        return app

    async def start(self) -> str:
        self._runner = web.AppRunner(self.build_app(), access_log=None, shutdown_timeout=1)
        await self._runner.setup()
        await web.TCPSite(self._runner, self.cfg.gui.host, self.cfg.gui.port).start()
        return self.url

    async def stop(self) -> None:
        self._closing = True
        if self._runner:
            await self._runner.cleanup()

    # ---- security -----------------------------------------------------------------------
    def _host_ok(self, host: str) -> bool:
        if self.cfg.gui.host not in LOOPBACK:
            return True  # opted in to LAN access; the access code still applies
        name = host.rsplit(":", 1)[0].strip("[]") if host else ""
        return name in LOOPBACK  # blocks DNS-rebinding pages that point a hostname at 127.0.0.1

    @web.middleware
    async def _guard(self, request: web.Request, handler):
        if not self._host_ok(request.host):
            return web.Response(status=403, text="Forbidden host")
        if request.method == "POST":
            supplied = request.headers.get("X-Netbot-Token", "")
        else:
            supplied = request.query.get("t") or request.cookies.get("netbot_t", "")
        if not secrets.compare_digest(supplied, self.token):
            return web.Response(status=401, text="Open the link netbot printed when it started (it has the access code).")
        return await handler(request)

    # ---- handlers -----------------------------------------------------------------------
    async def _index(self, request: web.Request) -> web.Response:
        resp = web.Response(text=self._page, content_type="text/html")
        resp.set_cookie("netbot_t", self.token, httponly=True, samesite="Strict")
        return resp

    async def _state(self, request: web.Request) -> web.Response:
        return web.json_response(self.live.build(public=False))

    async def _sse(self, request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await resp.prepare(request)
        seen, last = -1, 0.0
        try:
            while not self._closing:
                if self.live.version != seen:
                    seen = self.live.version
                    data = json.dumps(self.live.build(public=False), separators=(",", ":"))
                    await resp.write(f"data: {data}\n\n".encode())
                    last = time.monotonic()
                elif time.monotonic() - last > 15:
                    await resp.write(b": keepalive\n\n")
                    last = time.monotonic()
                await asyncio.sleep(0.4)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return resp

    async def _json_body(self, request: web.Request) -> dict:
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="JSON only")
        try:
            body = await request.json()
        except json.JSONDecodeError as e:
            raise web.HTTPBadRequest(text="bad JSON") from e
        return body if isinstance(body, dict) else {}

    async def _command(self, request: web.Request) -> web.Response:
        text = str((await self._json_body(request)).get("text", "")).strip()[:300]
        if not text:
            raise web.HTTPBadRequest(text="empty command")
        await self.events.put(DirectMsg(GUI_KEY, text, time.time()))
        return web.json_response({"ok": True})

    async def _sim(self, request: web.Request) -> web.Response:
        if self.cfg.radio.transport != "sim" or not hasattr(self.radio, "inject"):
            raise web.HTTPNotFound(text="not running the simulator")
        line = str((await self._json_body(request)).get("line", "")).strip()[:300]
        if line:
            await self.radio.inject(line)
        return web.json_response({"ok": True})


class LiveFeed:
    """Keeps reports/live.json current for the club website and runs the upload command."""

    def __init__(self, cfg: Config, live: Live):
        self.cfg, self.live = cfg, live
        self.dir = Path(cfg.storage.report_dir)
        self._last_body = ""
        self._last_write = 0.0
        self._last_phase = None
        self._upload: asyncio.subprocess.Process | None = None
        self._session = None
        self._posting: asyncio.Task | None = None

    async def run(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        interval = self.cfg.publish.live_interval_seconds
        (self.dir / "live.html").write_text(
            render_live_html("public", self.cfg.net.name, "", interval), encoding="utf-8")
        try:
            while True:
                try:
                    await self.tick(time.time(), interval)
                except Exception:  # noqa: BLE001
                    log.exception("live feed update failed")
                await asyncio.sleep(3)
        finally:
            await self.close()

    async def tick(self, now: float, interval: float) -> bool:
        state = self.live.build(public=True)
        body = json.dumps({k: v for k, v in state.items() if k != "now"}, sort_keys=True)
        phase_changed = state["phase"] != self._last_phase
        due = now - self._last_write >= interval
        # During a net, write at least every interval even when nothing changed: that heartbeat is
        # how the website tells "quiet net" from "the bot's feed has died".
        heartbeat = state["phase"] != "idle" and due
        if not (phase_changed or heartbeat or (body != self._last_body and due)):
            return False
        state["written_at"] = now
        tmp = self.dir / "live.json.tmp"
        tmp.write_text(json.dumps(state, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, self.dir / "live.json")
        self._last_body, self._last_write, self._last_phase = body, now, state["phase"]
        await self._run_upload()
        if self.cfg.publish.live_url and not (self._posting and not self._posting.done()):
            self._posting = asyncio.create_task(self._post(state))
        return True

    async def _post(self, state: dict) -> None:
        import aiohttp

        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        headers = {"Authorization": f"Bearer {self.cfg.live_token}", "User-Agent": "netbot/0.1"}
        try:
            async with self._session.post(self.cfg.publish.live_url, json=state, headers=headers) as r:
                if r.status >= 300:
                    log.warning("live POST -> HTTP %s: %s", r.status, (await r.text())[:200])
        except Exception as e:  # noqa: BLE001
            log.warning("live POST failed: %s", e)

    async def close(self) -> None:
        if self._session:
            await self._session.close()

    async def _run_upload(self) -> None:
        cmd = self.cfg.publish.live_command
        if not cmd:
            return
        if self._upload and self._upload.returncode is None:
            log.info("previous live upload still running; skipping this one")
            return
        env = {**os.environ, "NETBOT_REPORT_DIR": str(self.dir), "NETBOT_LIVE_JSON": str(self.dir / "live.json")}
        self._upload = await asyncio.create_subprocess_shell(
            cmd, env=env, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        asyncio.create_task(self._reap(self._upload))

    @staticmethod
    async def _reap(proc) -> None:
        try:
            _, err = await asyncio.wait_for(proc.communicate(), 120)
            if proc.returncode:
                log.warning("live upload exited %s: %s", proc.returncode, err.decode(errors="replace")[:200])
        except asyncio.TimeoutError:
            proc.kill()
            log.warning("live upload timed out")
