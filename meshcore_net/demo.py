"""``meshcorenet panel-demo``: the station's panel showing a pretend net, on this computer.

It runs a real station (the engine, the store, the panel) through a scenario from sim.py:
``net1`` (net #1, 2026-11-23) or ``drill`` (an EmCom exercise commanded on the channel). The
node and the website are pretend ones defined here, and the clock runs faster than real time.
Once the scenario is over the clock runs at real time, and the panel shows the net just held.

It is safe next to a working station:

- everything lives in a temporary folder, deleted when the demo stops. It never opens the
  station's own folder, its key, its store or its node;
- nothing goes on the air and nothing reaches the internet;
- the panel listens on another port (8766), never the station's own (8765);
- with ``--lan`` it is open to the home Wi-Fi too, behind a PIN made up for the demo and
  printed. ``meshcorenet --home <the demo's folder> panel-pin`` changes it, which signs every
  device out, as on a station.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import socket
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from .localconfig import CONFIG_FILE, LocalConfig, PanelSettings, render
from .panelauth import Secret, write_secret
from .radio import RadioSettings, RadioStatus
from .runner import SEND_GAP_S, Station
from .sim import DEFAULT_STATION, SCENARIOS, Scenario
from .site import Answer
from .store import Store

log = logging.getLogger("meshcorenet")

DEMO_PORT = 8766
DEFAULT_SPEED = 30.0
STEP_S = 0.1  # how often the demo's clock moves, in real seconds
CONFIG_ETAG = 'W/"demo"'


class DemoClock:
    """The demo's clock, in epoch seconds: the station reads it, the scenario moves it."""

    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


class DemoRadio:
    """A node that is always connected and sends everything it is given, to nobody."""

    def __init__(self, name: str):
        self.status = RadioStatus(transport="demo (no radio)")
        self.name = name
        self.on_change: Callable[[RadioStatus], None] = lambda s: None
        self.sent: list[str] = []

    def use_channel(self, name: str) -> None:
        self.channel = name

    async def run(self) -> None:
        s = self.status
        s.connected, s.node_name, s.channel_slot, s.firmware = True, self.name, 1, "demo"
        self.on_change(s)
        await asyncio.Event().wait()

    async def send_channel(self, text: str, sender_ts: int) -> bool:
        self.sent.append(text)
        return True

    async def send_dm(self, key: str, text: str) -> bool:
        return True

    async def send_advert(self) -> bool:
        self.adverts = getattr(self, "adverts", 0) + 1
        return True


class DemoSite:
    """A website that hands out the scenario's config and keeps nothing it is sent."""

    def __init__(self, station: str, body: dict):
        self.station = station
        self.body = body

    async def config(self, etag: str | None = None) -> Answer:
        return Answer(304, etag=etag) if etag == CONFIG_ETAG else Answer(200, self.body, CONFIG_ETAG)

    async def events(self, events: list[dict]) -> Answer:
        return Answer(200, {"stored": len(events), "duplicates": 0})

    async def heartbeat(self, body: dict) -> Answer:
        return Answer(204)

    async def commands(self) -> Answer:
        return Answer(200, {"schema": 1, "commands": []})

    async def bulletin(self) -> Answer:
        return Answer(404, {"error": "not-found"})  # no news or events in a demo: they answer "not available"

    async def close(self) -> None:
        pass


def build(scenario: Scenario, home: Path, port: int, clock: DemoClock, speed: float, lan: bool = False) -> Station:
    """A station for the scenario in ``home``, with its panel on ``port``."""
    cfg = LocalConfig(home=home, station=DEFAULT_STATION, site="none (a demo)", radio=RadioSettings(transport="usb"),
                      key_file=home / "station.key",
                      panel=PanelSettings(enabled=True, listen="lan" if lan else "local", port=port))
    # A tick at least every 10 seconds of the demo's time, as the simulator ticks.
    tick_s = max(0.01, min(1.0, 10 / speed))
    # Sends 2 seconds apart in the demo's time, as on the air: the transmitter counts real seconds,
    # so at 30x a real station's gap would put a minute of the demo between two messages.
    return Station(cfg, store=Store(home / "station.db"), site=DemoSite(DEFAULT_STATION, scenario.body),
                   radio=DemoRadio(scenario.config.node_name), clock=clock, clock_synced=lambda: True,
                   tick_s=tick_s, send_gap_s=SEND_GAP_S / speed)


async def advance(clock: DemoClock, to: float, speed: float, step_s: float = STEP_S) -> None:
    """Move the clock to ``to`` (epoch seconds), ``speed`` times faster than real time."""
    while clock.t < to:
        await asyncio.sleep(step_s)
        clock.t = min(to, clock.t + step_s * speed)


async def drive(station: Station, scenario: Scenario, clock: DemoClock, speed: float, step_s: float = STEP_S) -> None:
    """Play the scenario into the station, each input at its time; then let the clock run on."""
    while station.engine is None:
        await asyncio.sleep(0.02)
    for at, inp in sorted(scenario.steps, key=lambda s: s[0]):
        await advance(clock, at / 1000, speed, step_s)
        station.put(inp)
    await advance(clock, scenario.end / 1000, speed, step_s)
    log.info("panel-demo: the %s scenario is over; the clock now runs at real time", scenario.name)
    while True:
        await asyncio.sleep(step_s)
        clock.t += step_s


def lan_address() -> str | None:
    """This computer's address on the local network, as a phone on the Wi-Fi would reach it.
    (A UDP socket "connected" to an outside address sends nothing; it only picks the route.)"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return None


async def run_demo(name: str, *, port: int = DEMO_PORT, speed: float = DEFAULT_SPEED, step_s: float = STEP_S,
                   lan: bool = False, on_ready: Callable[[Station], None] | None = None) -> int:
    scenario = SCENARIOS[name]()
    with tempfile.TemporaryDirectory(prefix="meshcorenet-demo-") as tmp:
        clock = DemoClock(scenario.start / 1000)
        pin = None
        if lan:
            pin = f"{secrets.randbelow(10**6):06d}"
            write_secret(Path(tmp), Secret.new(pin, int(time.time() * 1000)))
        station = build(scenario, Path(tmp), port, clock, speed, lan)
        running = asyncio.create_task(station.run())
        while station.engine is None and not running.done():
            await asyncio.sleep(0.02)
        if station.panel is None:  # the station tried to start it before it made the engine
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
            print(f"meshcorenet: the panel could not start on port {port} (is something using it? try --port)")
            return 1
        print(f"The panel: {station.panel.url}\n"
              f"A pretend net ({name}), {speed:g} times real time. Nothing goes on the air or to the website, "
              f"and nothing is kept. Ctrl-C stops.\nIts folder, deleted when it stops: {tmp}", flush=True)
        if lan:
            # A config.toml of its own, so that `meshcorenet --home <this folder> panel-pin` works here.
            (Path(tmp) / CONFIG_FILE).write_text(render(DEFAULT_STATION, "http://localhost", station.cfg.radio, "",
                                                        station.cfg.panel), encoding="utf-8")
            here = lan_address()
            print(f"On the Wi-Fi: http://{station.panel.short_name}.local:{station.panel.port}/"
                  + (f" or http://{here}:{station.panel.port}/" if here else "")
                  + f"  PIN {pin}\nA new PIN (signs every device out): meshcorenet --home {tmp} panel-pin",
                  flush=True)
        if on_ready is not None:
            on_ready(station)
        driving = asyncio.create_task(drive(station, scenario, clock, speed, step_s))
        try:
            await running
        finally:
            driving.cancel()
            await asyncio.gather(driving, return_exceptions=True)
    return 0
