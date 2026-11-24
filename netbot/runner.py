"""Main loop: radio events in, controller actions out, paced transmissions, publishing."""

from __future__ import annotations

import asyncio
import logging
import time
import webbrowser

from .config import Config
from .console import console_commands
from .models import CONSOLE_KEY, GUI_KEY, LOCAL_KEYS, ChannelMsg, DirectMsg, NetClosed, Node, RadioStatus, Reception, \
    Reply, Say, Silence
from .net import NetController
from .publish import publish_net
from .store import Store

log = logging.getLogger("netbot")
_IDLE = object()
RETRY_SECONDS = 20  # how often to try the node again while something else holds it
MAX_QUEUE_AGE = 120  # a message that waited longer than this for the radio is dropped, not sent late


class Transmitter:
    """Sends one message at a time with a gap between them, to keep airtime polite."""

    def __init__(self, radio, channel_idx: int, gap: float, on_sent=None):
        self.radio = radio
        self.channel_idx = channel_idx
        self.gap = gap
        self.on_sent = on_sent
        self.queue: asyncio.Queue = asyncio.Queue()
        self.generation = 0
        self._last = 0.0
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    def put(self, action) -> None:
        self.queue.put_nowait((self.generation, action, time.monotonic()))

    def clear(self) -> None:
        self.generation += 1
        while not self.queue.empty():
            self.queue.get_nowait()
            self.queue.task_done()

    async def drain(self, timeout: float = 60) -> None:
        try:
            await asyncio.wait_for(self.queue.join(), timeout)
        except asyncio.TimeoutError:
            log.warning("transmit queue did not drain in %.0fs", timeout)

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            gen, action, queued = await self.queue.get()
            try:
                while not getattr(self.radio, "connected", True) and gen == self.generation:
                    if time.monotonic() - queued > MAX_QUEUE_AGE:
                        break
                    await asyncio.sleep(1)  # hold it until the node is back
                if not getattr(self.radio, "connected", True):
                    log.warning("dropped (radio offline for %ds): %s", MAX_QUEUE_AGE, getattr(action, "text", action))
                    continue
                wait = self._last + self.gap - loop.time()
                if wait > 0:
                    await asyncio.sleep(wait)
                if gen != self.generation:
                    continue  # silenced while waiting
                if isinstance(action, Say):
                    ok = await self.radio.send_channel(self.channel_idx, action.text)
                else:
                    ok = await self.radio.send_dm(action.key_prefix, action.text)
                self._last = loop.time()
                if ok and self.on_sent:
                    self.on_sent(action)
            except Exception:  # noqa: BLE001
                log.exception("send failed")
            finally:
                self.queue.task_done()


async def connect_radio(radio, *, wait: bool, live=None) -> None:
    """Connect, or (with wait) keep trying until the node is free. Raises RadioError without wait."""
    from .radio import RadioError

    attempt = 0
    while True:
        attempt += 1
        radio.status = "connecting…"
        if live:
            live.changed()
        try:
            await radio.connect()
        except RadioError as e:
            if not wait:
                raise
            radio.status = f"waiting for the node: {e}"
            if attempt == 1 or attempt % 15 == 0:
                log.warning("%s Trying again every %ds (Ctrl-C to quit).", e, RETRY_SECONDS)
            if live:
                live.changed()
            await asyncio.sleep(RETRY_SECONDS)
            continue
        radio.status = "connected"
        if attempt > 1:
            log.info("Connected to the node after %d attempts.", attempt)
        if live:
            live.changed()
        return


async def run_bot(cfg: Config, radio, *, arm: bool = False, open_now: bool = False, stop_after_close: bool = False,
                  post: bool = True, console: bool = False, gui: bool = False, wait: bool = False) -> list[int]:
    """Run until the radio stops (or, with stop_after_close, until one net is closed and published)."""
    store = Store(cfg.storage.db_path)
    stale = store.mark_interrupted(time.time())
    if stale:
        log.warning("%d net(s) left open by a previous run were marked interrupted", stale)
    ctl = NetController(cfg, store)

    live = None
    if gui or cfg.publish.live:
        from .web import Live

        live = Live(cfg, store, ctl, radio)

    def sent(action) -> None:
        if live:
            if isinstance(action, Say):
                live.record("out", radio.info.name, action.text)
            else:
                live.record("dm-out", action.key_prefix, action.text)

    tx = Transmitter(radio, cfg.radio.channel_idx, cfg.net.tx_gap_seconds, on_sent=sent)
    publishing: list[asyncio.Task] = []
    background: list[asyncio.Task] = []
    closed: list[int] = []
    server = None
    reconnecting: asyncio.Task | None = None

    def apply(actions) -> None:
        for a in actions:
            if isinstance(a, Reply) and a.key_prefix == CONSOLE_KEY:
                print(f"netbot> {a.text}", flush=True)
            elif isinstance(a, Reply) and a.key_prefix == GUI_KEY:
                if live:
                    live.reply(a.text)
            elif isinstance(a, (Say, Reply)):
                tx.put(a)
            elif isinstance(a, Silence):
                tx.clear()
            elif isinstance(a, NetClosed):
                log.info("net %d %s; writing reports", a.net_id, a.status)
                closed.append(a.net_id)
                publishing.append(asyncio.create_task(_publish_later(cfg, tx, a.net_id, post, live)))
        if actions and live:
            live.changed()

    try:
        if gui:
            from .web import GuiServer

            # Up before the radio, so a panel can say "waiting for the node" instead of nothing.
            server = GuiServer(cfg, live, radio.events, radio)
            url = await server.start()
            print(f"\nControl panel: {url}\n(the link includes this run's access code)\n", flush=True)
            if cfg.gui.open_browser:
                webbrowser.open(url)

        await connect_radio(radio, wait=wait, live=live)
        info = radio.info
        ctl.bot_name = info.name
        store.set_meta("bot", {"name": info.name, "public_key": info.public_key, "lat": info.lat, "lon": info.lon})
        for node in radio.known_nodes():
            store.upsert_node(node)
        tx.start()
        if cfg.publish.live:
            from .web import LiveFeed

            background.append(asyncio.create_task(LiveFeed(cfg, live).run()))
        if console:
            background.append(asyncio.create_task(console_commands(radio.events)))

        now = time.time()
        if arm:
            log.info(ctl.arm(now))
        if open_now:
            apply(ctl.open_net(now, "command line"))
        log.info("Ready: '%s' listening on channel %d (%s mode). %s", info.name, cfg.radio.channel_idx,
                 cfg.net.mode, ctl.status_text(now))

        was_connected = True
        while True:
            try:
                ev = await asyncio.wait_for(radio.events.get(), timeout=1.0)
            except asyncio.TimeoutError:
                ev = _IDLE
            if ev is None:
                break
            now = time.time()
            actions = []
            if isinstance(ev, ChannelMsg):
                if live and ev.channel_idx == cfg.radio.channel_idx and ev.sender != info.name:
                    live.record("in", ev.sender or "?", ev.body, ev.hops, ev.snr)
                    if ctl.net_id is None:
                        live.heard(ev)  # between nets: shown on the panel map, never stored
                actions = ctl.on_channel(ev, now)
            elif isinstance(ev, DirectMsg):
                if live and ev.key_prefix not in LOCAL_KEYS:
                    live.record("dm-in", ev.key_prefix, ev.text)
                actions = ctl.on_dm(ev, now)
            elif isinstance(ev, Reception):
                if ctl.net_id is not None:
                    store.add_reception(ctl.net_id, ev)
                    if live:
                        live.changed()
                elif live:
                    live.heard_route(ev)
            elif isinstance(ev, Node):
                store.upsert_node(ev)
            elif isinstance(ev, RadioStatus) and ev.gave_up and not (reconnecting and not reconnecting.done()):
                log.warning("The library stopped retrying; netbot will keep trying every %ds.", RETRY_SECONDS)
                reconnecting = asyncio.create_task(connect_radio(radio, wait=True, live=live))
            connected = getattr(radio, "connected", True)
            if connected != was_connected:
                was_connected = connected
                if not connected and not radio.status.startswith("waiting"):
                    radio.status = "disconnected, reconnecting…"
                if live:
                    live.changed()
            apply(actions + ctl.tick(now))
            if stop_after_close and closed and all(t.done() for t in publishing):
                break
        if ctl.net_id is not None:
            log.warning("stopping with net %d still open; it will be marked interrupted", ctl.net_id)
        await tx.drain(timeout=30)
        if publishing:
            await asyncio.gather(*publishing, return_exceptions=True)
    finally:
        for t in background + ([reconnecting] if reconnecting else []):
            t.cancel()
        if server:
            await server.stop()
        await tx.stop()
        await radio.close()
        store.close()
    return closed


async def _publish_later(cfg: Config, tx: Transmitter, net_id: int, post: bool, live=None) -> None:
    await tx.drain(timeout=120)  # let the closing message go out first
    try:
        result = await asyncio.to_thread(publish_net, cfg, net_id, post=post)
        for f in result.files:
            log.info("wrote %s", f)
    except Exception:  # noqa: BLE001
        log.exception("publishing net %d failed", net_id)
    if live:
        live.changed()  # the new report now appears under past nets
