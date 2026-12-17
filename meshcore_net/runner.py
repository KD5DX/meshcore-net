"""The station: the engine, the store, the radio and the website, running together.

Everything the engine is told goes through one queue and one consumer, in the order it
happened, stamped with the time it arrived. For each input the consumer asks the engine
what to do, **commits** the engine's new state and its events to the store, and only then
acts (transmits, replies, goes silent, logs). Committing first means a crash can lose an
action but never repeat one: a restart never sends an opening twice.

Around it run:

- the **radio** (``radio.Radio``), which feeds what the node hears into the queue;
- a **ticker**, once a second;
- the **config poll**, every 5 minutes (the website's ETag makes an unchanged config cost
  a 304);
- the **heartbeat**, every 30 seconds, outside the outbox, which also writes
  ``status.json`` for ``meshcorenet status``;
- the **bulletin poll**, every hour (5 minutes after a failure): the website's news and coming
  events (contract 1.9), for ``!net news`` and ``!net events``. The last good copy is kept in the
  store, so the commands answer from it while the website is away;
- the **command poll**, every 10 seconds: commands officers queued on the website's
  console, which go into the queue like a command heard on the channel (a website without the console
  answers 404, and the station then asks only every 5 minutes);
- **delivery** of the outbox (``site.Delivery``), woken whenever events are stored;
- the **sleep watch** (``hostsleep.SleepWatch``), every 5 seconds: when the computer was
  asleep it says so in the log, and the heartbeat goes at once, since a computer that wakes
  for a few seconds may not stay up for the next one;
- the **watchdog** (``watchdog.py``), every 30 seconds: when the website has refused the station,
  or not answered it, for 10 minutes, it posts to the club's Discord channel (``alerts.py``, the
  webhook set with ``meshcorenet alerts discord``), again every 30 minutes, and once when it is
  fixed. Its state is kept in the store, so a restart neither forgets an incident nor repeats it;
- the **transmitter**, which keeps at least 2 seconds between the node's transmissions,
  holds them while the node is reconnecting (2 minutes at most: a late net message is
  worse than none), and drops everything queued on ``Silence``.

SIGTERM (what ``pkill`` and systemd send) stops it cleanly: the loops end, the radio link is
closed, and ``status.json`` is written one last time with ``stopped_at``, so it never goes
on saying "connected" for a station that has gone. SIGHUP is left alone: ``nohup`` ignores
it, so closing the terminal that started the station does not stop it.

Startup order matters to the engine's orphan logic: the cached config, then the engine
with its saved state, then a tick, then a fresh config from the website. With no cached
config (the very first run) the station waits for the website before anything else.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import __version__
from . import alerts
from .aio import wait_event
from .bulletin import Bulletin, BulletinError
from .checkin import has_position
from .engine import (Adverted, BulletinUpdate, ConfigUpdate, ConsoleCommand, DirectMessage, Emit, Engine, Health, Input, Log,
                     PanelAnswer, PanelCommand, PanelSay, Reply, RequestUpgrade, ResyncNodes, SelfAdvert, Send, Sent,
                     Silence, Tick, UpgradeFiles)
from .hostsleep import SleepRecord, SleepWatch, span
from .localconfig import RESYNC_FILE, LocalConfig
from .netconfig import ConfigError, NetConfig
from .radio import Radio, RadioStatus
from .schedule import next_occurrence
from .upgrade import REQUEST_FILE, read_hold, read_last, signature
from .signing import StationKey
from .site import Answer, Delivery, Site
from .store import Event, Store
from .watchdog import Post, Seen, decide, posted
from .watchdog import Reply as WebsiteReply  # not engine.Reply, a reply sent on the air

log = logging.getLogger("meshcorenet")

TICK_S = 1.0
CONFIG_POLL_S = 300
HEARTBEAT_S = 30
COMMANDS_POLL_S = 10
COMMANDS_BACKOFF_S = 300  # the website has no console (404): ask again in 5 minutes
BULLETIN_POLL_S = 3600
BULLETIN_RETRY_S = 300  # the website did not answer, or answered something unreadable
SEND_GAP_S = 2.0
HOLD_WHILE_DOWN_S = 120
IDLE_DELIVERY_S = 30
FIRST_CONFIG_RETRY_S = 30
RESTART_MIN_S = 1.0  # a loop that failed waits this long before it runs again, doubling each time
RESTART_MAX_S = 60.0  # ... up to this, and back to the minimum after a run this long without failing
PANEL_LOG_EVERY_S = 60.0  # a panel hook that keeps failing is reported at most this often
PANEL_ANSWER_S = 5.0  # how long a button on the panel waits for the engine's answer
WATCH_S = 30.0  # how often the watchdog looks
WATCH_STATE = "watchdog"  # its state, in the store's meta


def console_commands(body: Any) -> list[ConsoleCommand]:
    """The commands in a ``GET /commands`` answer, oldest first. A malformed entry is
    skipped rather than failing the rest."""
    items = body.get("commands") if isinstance(body, dict) else None
    out: list[ConsoleCommand] = []
    for c in items if isinstance(items, list) else []:
        if not isinstance(c, dict):
            continue
        id_, text, by = c.get("id"), c.get("text"), c.get("by")
        if type(id_) is int and id_ >= 1 and isinstance(text, str) and isinstance(by, str):
            out.append(ConsoleCommand(id_, text[:500], by[:20]))
    return out


def reply(a: Answer | None) -> WebsiteReply | None:
    """An answer from the website, as the watchdog reads it."""
    if a is None:
        return None
    body = a.body if isinstance(a.body, dict) else {}
    detail = body.get("reason") if a.status == 401 and isinstance(body.get("reason"), str) else None
    return WebsiteReply(a.status, a.site_reason, a.retry_after, a.error, detail)


class NodeName:
    """The node's own name, as it prefixes every message it sends (an internal input)."""

    def __init__(self, name: str):
        self.name = name


class NodePosition:
    """Where the node is, from its own settings (an internal input): paths are measured back from
    here when the sender gave no position."""

    def __init__(self, position: tuple[float, float]):
        self.position = position


def stored_position(raw: str | None) -> tuple[float, float] | None:
    """The node's position as the store keeps it (``"lat,lon"``), or None."""
    try:
        lat, lon = (float(v) for v in (raw or "").split(","))
    except ValueError:
        return None
    return (lat, lon) if has_position(lat, lon) else None


def system_clock_synced() -> bool:
    """True when the operating system says its clock is synchronised. Only Linux can say
    (``timedatectl``); elsewhere, and when it cannot be asked, the clock is trusted."""
    if not sys.platform.startswith("linux") or not shutil.which("timedatectl"):
        return True
    try:
        out = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return True
    return out != "no"


def source_commit(package_dir: Path | None = None) -> str | None:
    """The git commit the station's code was loaded from, ``-dirty`` added when the checkout
    had local changes. None when it runs from an installed copy (the package is not the
    ``meshcore_net`` directory at the top of a git checkout) or git cannot say."""
    here = (package_dir or Path(__file__).parent).resolve()

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(here), *args], capture_output=True, text=True, timeout=5)

    try:
        top = git("rev-parse", "--show-toplevel")
        if top.returncode != 0 or Path(top.stdout.strip()).resolve() != here.parent:
            return None
        head = git("rev-parse", "--short=7", "HEAD")
        dirty = git("status", "--porcelain", "--untracked-files=no")
    except (OSError, subprocess.SubprocessError):
        return None
    sha = head.stdout.strip()
    if head.returncode != 0 or not sha:
        return None
    return f"{sha}-dirty" if dirty.returncode == 0 and dirty.stdout.strip() else sha


class Transmitter:
    def __init__(self, radio, gap_s: float = SEND_GAP_S, hold_s: float = HOLD_WHILE_DOWN_S,
                 clock: Callable[[], float] = time.monotonic, on_sent: Callable[[Emit], None] | None = None,
                 on_outcome: Callable[[Send | Reply, str], None] | None = None,
                 on_advert: Callable[[bool], None] | None = None):
        self.radio = radio
        self.on_advert = on_advert  # told whether the station's own advert went (the engine waits for it)
        self.on_sent = on_sent  # told each channel message's record once the radio has taken it
        self.on_outcome = on_outcome  # told what became of every send: "sent", "failed" or "dropped"
        self.gap_s = gap_s
        self.hold_s = hold_s
        self.clock = clock
        self.queue: asyncio.Queue = asyncio.Queue()
        self.generation = 0
        self.sent = 0
        self._last = -1e9

    def put(self, action: Send | Reply | SelfAdvert) -> None:
        self.queue.put_nowait((self.generation, action, self.clock()))

    def silence(self) -> None:
        self.generation += 1
        while not self.queue.empty():
            self._outcome(self.queue.get_nowait()[1], "dropped")

    def _outcome(self, action: Send | Reply | SelfAdvert, result: str) -> None:
        """Tell ``on_outcome`` (the panel), or for the station's advert ``on_advert`` (the engine).
        Whatever they raise is logged: it cannot stop a send."""
        if isinstance(action, SelfAdvert):
            try:
                if self.on_advert is not None:
                    self.on_advert(result == "sent")
            except Exception:  # noqa: BLE001
                log.exception("could not report the advert as %s", result)
            return
        if self.on_outcome is None:
            return
        try:
            self.on_outcome(action, result)
        except Exception:  # noqa: BLE001
            log.exception("could not report a send as %s", result)

    async def run(self) -> None:
        while True:
            gen, action, queued = await self.queue.get()
            while not self.radio.status.connected and gen == self.generation:
                if self.clock() - queued > self.hold_s:
                    break
                await asyncio.sleep(0.5)
            if gen != self.generation:
                self._outcome(action, "dropped")
                continue
            text = action.text if isinstance(action, (Send, Reply)) else "the station's advert"
            if not self.radio.status.connected:
                log.warning("not sent (the node was away for %d s): %s", self.hold_s, text)
                self._outcome(action, "dropped")
                continue
            wait = self._last + self.gap_s - self.clock()
            if wait > 0:
                await asyncio.sleep(wait)
            if gen != self.generation:
                self._outcome(action, "dropped")
                continue
            where = ("on the channel" if isinstance(action, Send) else f"to {action.key}" if isinstance(action, Reply)
                     else "as a flood")
            try:
                if isinstance(action, Send):
                    ok = await self.radio.send_channel(action.text, action.sender_ts)
                elif isinstance(action, Reply):
                    ok = await self.radio.send_dm(action.key, action.text)
                else:
                    ok = await self.radio.send_advert()
            except Exception as e:  # noqa: BLE001  (one send that raises must not stop the rest)
                self._last = self.clock()
                log.error("not sent %s (%s: %s): %s", where, type(e).__name__, e, text)
                self._outcome(action, "failed")
                continue
            self._last = self.clock()
            if ok:
                self.sent += 1
                if not isinstance(action, SelfAdvert):  # the engine logs its own advert, once confirmed
                    log.info("sent %s: %s", where, text)
                if isinstance(action, Send) and action.record is not None and self.on_sent is not None:
                    self.on_sent(action.record)
                self._outcome(action, "sent")
            else:
                log.warning("not sent %s: %s (%s)", where, text,
                            self.radio.status.problem or "the node did not accept it")
                self._outcome(action, "failed")


class Station:
    def __init__(self, cfg: LocalConfig, *, store: Store | None = None, site: Site | None = None,
                 radio: Radio | None = None, clock: Callable[[], float] = time.time,
                 clock_synced: Callable[[], bool] = system_clock_synced,
                 tick_s: float = TICK_S, config_poll_s: float = CONFIG_POLL_S, heartbeat_s: float = HEARTBEAT_S,
                 send_gap_s: float = SEND_GAP_S, commands_poll_s: float = COMMANDS_POLL_S,
                 commands_backoff_s: float = COMMANDS_BACKOFF_S, sleep_watch: SleepWatch | None = None,
                 commit: Callable[[], str | None] = source_commit, bulletin_poll_s: float = BULLETIN_POLL_S,
                 bulletin_retry_s: float = BULLETIN_RETRY_S, watch_s: float = WATCH_S,
                 alert_post: Callable[..., Any] | None = None):
        self.cfg = cfg
        self.clock = clock
        self.clock_synced = clock_synced
        self.tick_s, self.config_poll_s, self.heartbeat_s = tick_s, config_poll_s, heartbeat_s
        self.commands_poll_s, self.commands_backoff_s = commands_poll_s, commands_backoff_s
        self.bulletin_poll_s, self.bulletin_retry_s = bulletin_poll_s, bulletin_retry_s
        self.bulletin: Bulletin | None = None  # the last good copy, as the engine has it
        self.store = store or Store(cfg.db_file)
        if site is None:
            key = None if cfg.token and not cfg.key_file.exists() else StationKey.load(cfg.key_file)
            site = Site(cfg.site, cfg.station, key=key, token=cfg.token, clock=clock)
        self.site = site
        self.delivery = Delivery(self.store, self.site, clock)
        self.radio = radio or Radio(cfg.radio, self.put, clock_synced=clock_synced, on_change=self._radio_changed)
        self.radio.on_change = self._radio_changed
        self.tx = Transmitter(self.radio, gap_s=send_gap_s, on_sent=lambda record: self.put(Sent(record)),
                              on_outcome=self._send_outcome, on_advert=lambda ok: self.put(Adverted(ok)))
        # The station's own page (panel.py), when config.toml turns it on. None otherwise, and
        # whenever it could not start: the station runs the same with or without it.
        self.panel: Any = None
        if cfg.panel.on:
            from .panel import Panel
            self.panel = Panel(self, cfg.panel)
        self._panel_failures = 0
        self._panel_reported = -1e9
        self._panel_waiting: dict[str, asyncio.Future] = {}  # request id -> the page waiting for its answer
        self.queue: asyncio.Queue = asyncio.Queue()
        self.engine: Engine | None = None
        # The Emergency Coordinator's passcode (ares.secret), checked before the engine sees a
        # direct message (aresgate).
        from .aresgate import Gate
        self.ares_gate = Gate(cfg.home)
        self.started = clock()
        self.last_heartbeat: Answer | None = None
        self.heartbeat_failing_since: int | None = None  # ms: the first unanswered heartbeat since a good one
        self._wake = asyncio.Event()
        self._site_back = asyncio.Event()  # a heartbeat was answered again after failing
        self.watch_s = watch_s
        self.alert_post = alert_post or alerts.post
        self.watch_view: dict[str, Any] = {}  # for status.json: Discord set or not, and any open incident
        self._watch_saved: str | None = None
        self._alerts_problem: str | None = None
        self._beat_now = asyncio.Event()
        self._health = Health()
        self._upgrade_files: tuple | None = None  # what the upgrader's files looked like when last read
        self._resync_stuck = False  # a resync request that could not be taken away, said once
        self._upgrade_said: str | None = None  # the engine's upgrade view as status.json last had it
        self.sleep = sleep_watch or SleepWatch(wall=clock)
        self.sleep.on_sleep = self._slept
        self._source_commit = commit
        self.commit: str | None = None  # read at start: the code this process runs
        self.stopped_at: int | None = None
        self._stopping = False
        self._main: asyncio.Task | None = None

    # ---- the queue --------------------------------------------------------------------------

    def now_ms(self) -> int:
        return int(self.clock() * 1000)

    def put(self, inp: Input | NodeName | NodePosition) -> None:
        self.queue.put_nowait((self.now_ms(), inp))

    def _radio_changed(self, status: RadioStatus) -> None:
        if status.node_name and (self.engine is None or status.node_name != self.engine.node_name):
            self.put(NodeName(status.node_name))
        if status.position and (self.engine is None or tuple(status.position) != self.engine.here):
            self.put(NodePosition(tuple(status.position)))
        self._health_changed()
        self.write_status()

    @property
    def health(self) -> Health:
        """The radio and the website as the engine was last told (``!net status`` says this)."""
        return self._health

    def _health_changed(self) -> None:
        hb, last = self.last_heartbeat, self.delivery.last
        if (hb is not None and hb.status == 401) or (last is not None and last.status == 401):
            internet = "refused by the website"  # reachable, but nothing this station sends is kept
        elif self.delivery.online and (hb is None or hb.status == 204):
            internet = "ok"
        else:
            internet = "down"
        h = Health(radio="ok" if self.radio.status.connected else "down", internet=internet)
        if h != self._health:
            self._health = h
            self.put(h)

    def handle(self, inp: Input | NodeName | NodePosition, at: int) -> None:
        """One input: ask the engine, commit, then act."""
        if isinstance(inp, NodeName):
            self.engine.node_name = inp.name
            self.store.put("node_name", inp.name)
            return
        if isinstance(inp, NodePosition):
            self.engine.here = inp.position
            self.store.put("node_position", f"{inp.position[0]},{inp.position[1]}")
            return
        actions = self.engine.handle(inp, at)
        events = [Event(a.type, a.at, a.data) for a in actions if isinstance(a, Emit)]
        self.store.commit(self.engine.state, events, at)
        if events:
            self._wake.set()
        for a in actions:
            if isinstance(a, (Send, Reply, SelfAdvert)):
                self.tx.put(a)
            elif isinstance(a, Silence):
                self.tx.silence()
            elif isinstance(a, PanelAnswer):
                self._panel_answered(a)
            elif isinstance(a, RequestUpgrade):
                self._request_upgrade(a)
            elif isinstance(a, Log):
                getattr(log, a.level, log.info)(a.message)
            if isinstance(a, Emit) and a.type in ("net.opened", "net.closed"):
                self.write_status()
        if json.dumps(self.engine.upgrade_view(at), sort_keys=True) != self._upgrade_said:
            self.write_status()  # the upgrader waits on it: a cancelled countdown must show at once
        # Only now, with every send already handed to the transmitter, and guarded: the panel
        # looks at what happened and can never stop it from happening.
        self._panel_hook("observe", lambda panel: panel.observe(inp, actions, at))

    def _panel_answered(self, answer: PanelAnswer) -> None:
        waiting = self._panel_waiting.pop(answer.req_id, None)
        if waiting is not None and not waiting.done():
            waiting.set_result(answer)

    async def ask_panel(self, inp: PanelCommand | PanelSay, timeout: float = PANEL_ANSWER_S) -> PanelAnswer | None:
        """Put a panel request in the queue, as every input goes, and wait for the engine's
        answer. None when none came in ``timeout``: the request may still run, and since the
        engine runs each request id once, asking again with the same id gets its answer."""
        waiting = self._panel_waiting.get(inp.req_id)
        if waiting is None or waiting.done():
            waiting = asyncio.get_running_loop().create_future()
            self._panel_waiting[inp.req_id] = waiting
            self.put(inp)
        try:
            return await asyncio.wait_for(asyncio.shield(waiting), timeout)
        except asyncio.TimeoutError:
            if self._panel_waiting.get(inp.req_id) is waiting:
                del self._panel_waiting[inp.req_id]
            return None

    def _send_outcome(self, action: Send | Reply, result: str) -> None:
        self._panel_hook("outcome", lambda panel: panel.outcome(action, result))

    def _panel_hook(self, what: str, call: Callable[[Any], Any]) -> None:
        """Run one of the panel's hooks. The panel must never cost the net anything: whatever
        it raises is logged, at most once a minute with a count, and the station carries on."""
        if self.panel is None:
            return
        try:
            call(self.panel)
        except Exception:  # noqa: BLE001
            self._panel_failures += 1
            now = time.monotonic()
            if now - self._panel_reported >= PANEL_LOG_EVERY_S:
                self._panel_reported = now
                log.exception("the panel's %s failed (%d time(s) since the last report); the station carries on",
                              what, self._panel_failures)
                self._panel_failures = 0

    async def _consume(self) -> None:
        while True:
            at, inp = await self.queue.get()
            try:
                if isinstance(inp, DirectMessage):
                    inp = await self._gate_dm(inp)
                self.handle(inp, at)
            except Exception:  # noqa: BLE001  (one bad input must not stop the station)
                log.exception("could not handle %r", inp)

    async def _gate_dm(self, dm: DirectMessage) -> DirectMessage:
        """A direct message with any passcode in it checked and masked. If the check fails, the
        passcode is still masked and the answer is no."""
        from dataclasses import replace

        from .aresgate import split
        loop = asyncio.get_running_loop()
        try:
            return await self.ares_gate.check(dm, lambda f, *a: loop.run_in_executor(None, f, *a))
        except Exception:  # noqa: BLE001
            log.exception("could not check a passcode from %s", dm.key)
            masked, passcode = split(dm.text)
            return replace(dm, text=masked, passcode=None if passcode is None else "error")

    # ---- the website's config ---------------------------------------------------------------

    def cached_config(self) -> NetConfig | None:
        raw = self.store.get("config")
        if not raw:
            return None
        try:
            return NetConfig.parse(json.loads(raw))
        except (ConfigError, ValueError) as e:
            log.error("the saved copy of the website's config no longer reads (%s); waiting for a fresh one", e)
            return None

    async def fetch_config(self) -> NetConfig | None:
        """A new config from the website, or None when there is nothing new to act on."""
        etag = self.store.get("config_etag") if self.engine is not None else None
        a = await self.site.config(etag)
        if a.status == 304:
            return None
        if a.status != 200:
            log.warning("could not fetch the website's config (%s); keeping the copy this station has", a.reason)
            return None
        try:
            cfg = NetConfig.parse(a.body)
        except ConfigError as e:
            log.error("the website's config is not what contract v1 promises (%s); keeping the copy this station "
                      "has", e)
            return None
        if cfg.station is not None and cfg.station != self.cfg.station:
            log.error("the website knows this station's credential as %r, but config.toml says station = %r: "
                      "the website refuses every event under the wrong name. `meshcorenet doctor` explains",
                      cfg.station, self.cfg.station)
        self.store.put("config", json.dumps(a.body, separators=(",", ":"), ensure_ascii=False))
        self.store.put("config_etag", a.etag or "")
        return cfg

    async def _poll_config(self) -> None:
        while True:
            await asyncio.sleep(self.config_poll_s)
            cfg = await self.fetch_config()
            if cfg is not None:
                self.radio.use_channel(cfg.channel)
                self.put(ConfigUpdate(cfg))

    async def _first_config(self) -> NetConfig:
        cached = self.cached_config()
        if cached is not None:
            return cached
        while True:
            cfg = await self.fetch_config()
            if cfg is not None:
                return cfg
            log.warning("no config yet: retrying in %d s", FIRST_CONFIG_RETRY_S)
            await asyncio.sleep(FIRST_CONFIG_RETRY_S)

    # ---- the website's bulletin (contract 1.9) -----------------------------------------------

    def cached_bulletin(self) -> Bulletin | None:
        raw = self.store.get("bulletin")
        if not raw:
            return None
        try:
            return Bulletin.parse(json.loads(raw))
        except (BulletinError, ValueError) as e:
            log.error("the saved copy of the website's bulletin no longer reads (%s); waiting for a fresh one", e)
            return None

    async def fetch_bulletin(self) -> tuple[Bulletin | None, str]:
        """A new bulletin from the website (merged with the news this station has, when the
        website could not read the feed), or None; and how it went: ``ok``, ``missing`` (a
        website before 1.9) or ``failed``."""
        a = await self.site.bulletin()
        if a.status in (404, 405):
            return None, "missing"
        if a.status != 200:
            log.debug("bulletin: %s", a.reason)
            return None, "failed"
        try:
            fresh = Bulletin.parse(a.body)
        except BulletinError as e:
            log.error("the website's bulletin is not what contract 1.9 promises (%s); keeping the copy this station "
                      "has", e)
            return None, "failed"
        if fresh.dropped:
            log.warning("the website's bulletin had %d malformed item(s); they were left out", fresh.dropped)
        if fresh.news is None:
            log.info("the website could not read the news just now; keeping the news this station has")
        return fresh.merged(self.bulletin), "ok"

    def use_bulletin(self, b: Bulletin) -> None:
        """Keep ``b`` in the store and hand it to the engine."""
        if not b.same_content(self.bulletin):
            log.info("the website's bulletin: %s headline(s), %d coming net(s) and event(s)",
                     "no" if b.news is None else len(b.news), len(b.events))
        self.bulletin = b
        self.store.put("bulletin", json.dumps(b.to_json(), separators=(",", ":"), ensure_ascii=False))
        self.put(BulletinUpdate(b))

    async def _poll_bulletin(self) -> None:
        missing = failed = False
        while True:
            b, how = await self.fetch_bulletin()
            wait = self.bulletin_poll_s
            if b is not None:
                self.use_bulletin(b)
                missing = failed = False
            elif how == "missing":
                if not missing:
                    log.info("the website has no bulletin (a site before contract 1.9): !net news and !net events "
                             "answer \"not available\"; asking again every %d minutes", self.bulletin_poll_s // 60)
                missing = True
            else:
                if not failed:
                    log.warning("could not fetch the website's bulletin; keeping the copy this station has, and "
                                "trying again in %d minutes", self.bulletin_retry_s // 60)
                failed = True
                wait = self.bulletin_retry_s
            await asyncio.sleep(wait)

    # ---- the loops --------------------------------------------------------------------------

    def _upgrade_input(self) -> UpgradeFiles | None:
        """The upgrader's files (upgrade.py), when they have changed since they were last read."""
        sig = signature(self.cfg.home)
        if sig == self._upgrade_files:
            return None
        self._upgrade_files = sig
        return UpgradeFiles(read_hold(self.cfg.home), read_last(self.cfg.home))

    def _request_upgrade(self, action: RequestUpgrade) -> None:
        path = self.cfg.home / REQUEST_FILE
        try:
            path.write_text(f"{self.now_ms()} {action.by}\n", encoding="utf-8")
            log.info("asked the upgrader for an upgrade (%s), for %s", path.name, action.by)
        except OSError as e:
            log.error("could not ask the upgrader for an upgrade: %s: %s", path, e)

    def _resync_asked(self) -> bool:
        """Whether ``meshcorenet resync-nodes`` left its request. It is taken away before it is acted
        on, so a request that cannot be taken away is never acted on (and said once), rather than on
        every tick."""
        path = self.cfg.home / RESYNC_FILE
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        except OSError as e:
            if not self._resync_stuck:
                log.error("could not take away %s, so the repeaters are not sent again: %s", path, e)
                self._resync_stuck = True
            return False
        return True

    async def _tick(self) -> None:
        while True:
            files = self._upgrade_input()
            if files is not None:
                self.put(files)
            if self._resync_asked():
                self.put(ResyncNodes())
            self.put(Tick(clock_synced=self.clock_synced()))
            await asyncio.sleep(self.tick_s)

    async def _deliver(self) -> None:
        while True:
            self._wake.clear()
            self._site_back.clear()
            wait = await self.delivery.step()
            self._health_changed()
            if wait is None:
                await wait_event(self._wake, IDLE_DELIVERY_S)
            elif wait > 0:
                # The website answering a heartbeat again ends the wait early: after a database
                # limit's Retry-After (hours), the events go up as soon as it is back.
                await wait_event(self._site_back, wait)

    def heartbeat_body(self) -> dict[str, Any]:
        r = self.radio.status
        net = self.engine.net if self.engine else None
        radio: dict[str, Any] = {"connected": r.connected, "transport": r.transport, "firmware": r.firmware,
                                 "battery_mv": r.battery_mv, "channel_found": r.channel_slot is not None,
                                 "problem": r.problem[:200] if r.problem else None}
        if r.channel_slot is not None:
            radio["channel_slot"] = r.channel_slot
        body: dict[str, Any] = {"at": self.now_ms(), "uptime_s": int(self.clock() - self.started),
                                "outbox": self.store.pending_count(), "clock_synced": self.clock_synced(),
                                "net": net["id"] if net else None, "commands": True, "radio": radio,
                                "host": self.sleep.record.heartbeat()}
        if self.commit:
            body["commit"] = self.commit[:50]
        etag = self.store.get("config_etag")
        if etag:
            body["config_etag"] = etag[:100]
        return body

    async def _heartbeat(self) -> None:
        while True:
            self._beat_now.clear()
            self.last_heartbeat = await self.site.heartbeat(self.heartbeat_body())
            if self.last_heartbeat.status == 204:
                if self.heartbeat_failing_since is not None:
                    self._site_back.set()
                self.heartbeat_failing_since = None
            else:
                if self.heartbeat_failing_since is None:
                    self.heartbeat_failing_since = self.now_ms()
                log.debug("heartbeat: %s", self.last_heartbeat.reason)
            self._health_changed()
            self.write_status()
            await wait_event(self._beat_now, self.heartbeat_s)

    def _slept(self, asleep_s: float, record: SleepRecord) -> None:
        """The sleep watch found the computer was asleep: say so, and tell the website now."""
        began = (record.last_at or 0) / 1000
        clock = lambda t: time.strftime("%H:%M:%S", time.localtime(t))  # noqa: E731
        log.warning("the computer was asleep for %s, from about %s to %s: the station could neither hear the "
                    "radio nor reach the website meanwhile (%d sleep(s) since it started)", span(asleep_s),
                    clock(began), clock(began + asleep_s), record.sleeps)
        self.write_status()
        self._beat_now.set()

    async def _poll_commands(self) -> None:
        """Console commands. The website hands a command out on every poll until the station's
        ``console.command`` event reaches it; the engine runs each id once."""
        no_console = False
        while True:
            a = await self.site.commands()
            wait = self.commands_poll_s
            if a.status == 200:
                no_console = False
                for cmd in console_commands(a.body):
                    self.put(cmd)
            elif a.status in (404, 405):
                if not no_console:
                    log.info("the website has no net console (%s): asking again every %d minutes", a.reason,
                             self.commands_backoff_s // 60)
                no_console = True
                wait = self.commands_backoff_s
            else:
                log.debug("console commands: %s", a.reason)
            await asyncio.sleep(wait)

    # ---- the watchdog ------------------------------------------------------------------------

    async def _watch(self) -> None:
        while True:
            await self.watch()
            await asyncio.sleep(self.watch_s)

    def watch_seen(self) -> Seen:
        net = self.engine.net if self.engine else None
        return Seen(now=self.now_ms(), heartbeat=reply(self.last_heartbeat),
                    heartbeat_failing_since=self.heartbeat_failing_since, delivery=reply(self.delivery.last),
                    delivery_failing_since=self.delivery.failing_since, pending=self.store.pending_count(),
                    net=net["title"] if net else None)

    async def watch(self) -> Post | None:
        """One look: decide, post, keep the state. Returns what it tried to post."""
        try:
            state = json.loads(self.store.get(WATCH_STATE) or "{}")
        except ValueError:
            state = {}
        if not isinstance(state, dict):
            state = {}
        target, problem = self._alerts_target()
        state, p = decide(state, self.watch_seen(), self.cfg.station)
        if p is not None:
            ok, network = await self._post_alert(p, target, problem)
            state = posted(state, p, ok=ok, network=network, now=self.now_ms())
        saved = json.dumps(state, sort_keys=True)
        if saved != self._watch_saved:  # the store is on an SD card: write only what changed
            self.store.put(WATCH_STATE, saved)
            self._watch_saved = saved
        self.watch_view = {
            "discord": "not set" if target is None and problem is None else f"unusable: {problem}" if problem
            else "set",
            "incident": None if not state.get("since") else {
                "since": state["since"], "alerting": bool(state.get("opened")), "alerts_sent": state.get("sent", 0)},
        }
        return p

    def _alerts_target(self) -> tuple[alerts.Target | None, str | None]:
        try:
            return alerts.load_alerts(self.cfg.home), None
        except alerts.AlertsError as e:
            return None, str(e)

    async def _post_alert(self, p: Post, target: alerts.Target | None, problem: str | None) -> tuple[bool, bool]:
        if problem is not None:
            if problem != self._alerts_problem:
                log.error("the watchdog cannot post to Discord: %s", problem)
            self._alerts_problem = problem
            return False, False
        self._alerts_problem = None
        if target is None:
            log.warning("%s. %s (No Discord webhook is set, so this is only in the log: `meshcorenet alerts "
                        "discord` sets one.)", p.title, p.text.replace("\n\n", " "))
            return True, False
        ok, network = await self.alert_post(target.webhook, p, target.mention)
        if ok:
            log.info("told Discord: %s", p.title)
        return ok, network

    def write_status(self) -> None:
        """``status.json``, for ``meshcorenet status`` and ``doctor`` while the station runs."""
        if self.engine is None:
            return
        net = self.engine.net
        nxt = next_occurrence(self.engine.config.occurrences, self.now_ms())
        hb = self.last_heartbeat
        body = {
            "pid": os.getpid(), "version": __version__, "station": self.cfg.station, "site": self.cfg.site,
            "updated_at": self.now_ms(), "started_at": int(self.started * 1000), "clock_synced": self.clock_synced(),
            "commit": self.commit, "config_etag": self.store.get("config_etag") or None,
            "host": self.sleep.record.heartbeat(),
            "radio": {k: v for k, v in asdict(self.radio.status).items() if k != "changes"}
            | ({"connected": False, "problem": "the station stopped"} if self.stopped_at else {}),
            "stopped_at": self.stopped_at, "advert_at": self.engine.s.get("advert_at"),
            "channel": self.engine.config.channel, "node_name": self.engine.node_name,
            "website": {"heartbeat": hb.status if hb else None, "heartbeat_reason": hb.reason if hb else None,
                        "delivery": self.delivery.last.reason if self.delivery.last and self.delivery.last.status != 200
                        else None,
                        "delivered": self.delivery.delivered},
            "outbox": {"pending": self.store.pending_count(), "set_aside": self.store.set_aside_count()},
            "net": None if not net else {k: net[k] for k in ("id", "kind", "title", "opens_at", "closes_at", "until")}
            | {"checkins": len(net["checkins"])},
            "next": None if not nxt else {"title": nxt.title, "date": nxt.date, "opens_at": nxt.opens_at},
            "upgrade": self.engine.upgrade_view(self.now_ms()),
            "watchdog": self.watch_view or None,
        }
        self._upgrade_said = json.dumps(body["upgrade"], sort_keys=True)
        path = self.cfg.status_file
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(body, indent=1), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as e:
            log.debug("could not write %s: %s", path, e)

    async def start(self) -> list[asyncio.Task]:
        """Everything up to the moment the station is running; returns its tasks."""
        self.commit = self._source_commit()
        await self._start_panel()  # first: it shows the station waiting for the website's settings
        cfg = await self._first_config()
        self.engine = Engine(self.cfg.station, cfg, now=self.now_ms(), state=self.store.load_state(),
                             node_name=self.store.get("node_name") or None,
                             here=stored_position(self.store.get("node_position")))
        self._panel_hook("attach", lambda panel: panel.attach())  # before the first input: it misses nothing
        self.radio.use_channel(cfg.channel)
        # Before the first tick: a station started under an upgrade's hold must not open the net that
        # is due before it has read the hold.
        self.handle(self._upgrade_input() or UpgradeFiles(None, None), self.now_ms())
        self.handle(Tick(clock_synced=self.clock_synced()), self.now_ms())
        self.bulletin = self.cached_bulletin()
        if self.bulletin is not None:
            self.handle(BulletinUpdate(self.bulletin), self.now_ms())
        fresh = await self.fetch_config()
        if fresh is not None:
            self.radio.use_channel(fresh.channel)
            self.handle(ConfigUpdate(fresh), self.now_ms())
        self.write_status()
        loops = {"input": self._consume, "clock": self._tick, "radio": self.radio.run, "transmitter": self.tx.run,
                 "delivery": self._deliver, "heartbeat": self._heartbeat, "config": self._poll_config,
                 "commands": self._poll_commands, "bulletin": self._poll_bulletin, "sleep": self.sleep.run,
                 "watchdog": self._watch}
        return [asyncio.create_task(self._supervise(name, loop), name=name) for name, loop in loops.items()]

    async def _start_panel(self) -> None:
        """Start the panel's server. One that cannot start (its port is taken, say) is logged,
        and the station runs without it."""
        if self.cfg.panel.enabled and self.cfg.panel.problem:
            log.warning("the panel is off: %s (config.toml, [panel])", self.cfg.panel.problem)
        if self.panel is None:
            return
        try:
            await self.panel.start()
        except Exception as e:  # noqa: BLE001
            log.error("the panel could not start (%s: %s); the station runs without it", type(e).__name__, e)
            self.panel = None

    async def _stop_panel(self) -> None:
        panel, self.panel = self.panel, None
        if panel is None:
            return
        try:
            await panel.stop()
        except Exception:  # noqa: BLE001
            log.exception("the panel did not stop cleanly")

    async def _supervise(self, name: str, loop: Callable[[], Any]) -> None:
        """Run one of the station's loops for as long as the station runs. A loop that fails is
        logged and started again after a pause, so one unexpected error never ends the station
        (and with it the net). Cancelling still stops it."""
        pause = RESTART_MIN_S
        while True:
            began = time.monotonic()
            failure: BaseException | None = None
            try:
                await loop()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001  (anything at all: the point is that it cannot end the station)
                failure = e
            if time.monotonic() - began >= RESTART_MAX_S:
                pause = RESTART_MIN_S  # it ran well for a long while: this is a new failure, not a loop
            if failure is None:
                log.error("the %s loop stopped by itself; starting it again in %g s", name, pause)
            else:
                log.error("the %s loop failed; starting it again in %g s", name, pause, exc_info=failure)
            await asyncio.sleep(pause)
            pause = min(RESTART_MAX_S, pause * 2)

    def stop(self) -> None:
        """End ``run()`` cleanly (SIGTERM calls this)."""
        if self._main is not None and not self._stopping:
            self._stopping = True
            log.info("stopping: asked to")
            self._main.cancel()

    async def run(self) -> None:
        try:
            tasks = await self.start()
        except BaseException:
            await self._stop_panel()
            raise
        loop = asyncio.get_running_loop()
        self._main = asyncio.current_task()
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):  # not on Windows, or a thread
            loop.add_signal_handler(signal.SIGTERM, self.stop)
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            if not self._stopping:
                raise
            if hasattr(self._main, "uncancel"):
                self._main.uncancel()
        finally:
            await self._stop_panel()  # first: its requests read the store, which closes below
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.remove_signal_handler(signal.SIGTERM)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.stopped_at = self.now_ms()
            self.write_status()
            await self.site.close()
            self.store.close()

