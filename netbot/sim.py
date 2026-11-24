"""A pretend mesh for trying the bot on a laptop with no radio attached.

SimWorld places repeaters and member stations around a centre point and works out
plausible flood paths from each station to the bot's node. SimRadio uses it to turn typed lines
(or a script) into the same events a real radio produces. `netbot demo` adds some made-up
net history and runs one net end to end so you can look at the reports.
"""

from __future__ import annotations

import asyncio
import math
import random
import time
from datetime import datetime

from .config import Config, SimConfig
from .console import stdin_lines
from .models import NODE_COMPANION, NODE_REPEATER, ChannelMsg, DirectMsg, Node, Reception, SelfInfo
from .parse import find_callsign, find_grid, grid_to_latlon, msg_hash, split_sender
from .report import _km
from .store import Store

REPEATER_NAMES = ["Water Tower", "Hospital Roof", "North Ridge", "County EOC", "Fairgrounds", "Hilltop East",
                  "Grain Elevator"]
STATIONS = ["K0ABC Pat", "W0XYZ Sam", "N0QRS Lee", "KD0TUV Alex", "AC0WX Jo", "KF0MNO Chris", "W0DEF Robin",
            "N0GHI Dana", "KE0JKL Max", "K0PQR Jamie", "WB0STU Casey", "KC0VWX Drew"]
EAST_SIDE = {"W0DEF Robin", "N0GHI Dana"}  # only reachable through Hilltop East
NO_ADVERT_POSITION = {"AC0WX Jo", "K0PQR Jamie"}  # these members give a grid square instead


def _offset(center: tuple[float, float], km_north: float, km_east: float) -> tuple[float, float]:
    lat = center[0] + km_north / 111.0
    lon = center[1] + km_east / (111.0 * math.cos(math.radians(center[0])))
    return round(lat, 5), round(lon, 5)


def latlon_to_grid(lat: float, lon: float) -> str:
    lon += 180
    lat += 90
    a, b = int(lon // 20), int(lat // 10)
    c, d = int((lon % 20) // 2), int(lat % 10)
    e, f = int((lon % 2) * 12), int((lat % 1) * 24)
    return f"{chr(65 + a)}{chr(65 + b)}{c}{d}{chr(97 + e)}{chr(97 + f)}"


class SimWorld:
    def __init__(self, cfg: SimConfig):
        self.rnd = random.Random(cfg.seed)
        self.center = (cfg.center_lat, cfg.center_lon)
        self.bot = Node("b0" + "7e" * 31, "NetBot", NODE_COMPANION, *self.center)
        ring = [(9, 4), (-7, 8), (16, -6), (2, -10), (-15, -4), (3, 24), (-10, 15)]
        self.repeaters = []
        for i, (name, (n, e)) in enumerate(zip(REPEATER_NAMES, ring)):
            key = f"{0x21 + i * 0x1d:02x}" + "".join(f"{self.rnd.randrange(256):02x}" for _ in range(31))
            self.repeaters.append(Node(key, name, NODE_REPEATER, *_offset(self.center, n, e), last_seen=time.time()))
        self.offline: set[str] = set()
        self.stations: dict[str, Node] = {}
        for i, name in enumerate(STATIONS):
            if name in EAST_SIDE:
                pos = _offset(self.center, self.rnd.uniform(-6, 6), self.rnd.uniform(31, 36))
            else:
                ang, dist = self.rnd.uniform(0, 2 * math.pi), self.rnd.uniform(3, 24)
                pos = _offset(self.center, dist * math.sin(ang), dist * math.cos(ang))
            key = f"{0xc0 + i:02x}" + "".join(f"{self.rnd.randrange(256):02x}" for _ in range(31))
            self.stations[name] = Node(key, name, NODE_COMPANION, *pos, last_seen=time.time())

    def nodes(self) -> list[Node]:
        out = list(self.repeaters)
        for name, n in self.stations.items():
            if name in NO_ADVERT_POSITION:
                out.append(Node(n.public_key, n.name, n.type, None, None, n.last_seen))
            else:
                out.append(n)
        return out

    def position_of(self, sender: str, body: str = "") -> tuple[float, float]:
        if sender in self.stations:
            n = self.stations[sender]
            return n.lat, n.lon
        grid = find_grid(body)
        if grid:
            return grid_to_latlon(grid)
        h = sum(map(ord, sender))
        return _offset(self.center, (h % 30) - 15, ((h // 7) % 30) - 15)

    def grid_of(self, sender: str) -> str:
        n = self.stations[sender]
        return latlon_to_grid(n.lat, n.lon)

    def _route(self, start: tuple[float, float], rnd: random.Random) -> list[Node] | None:
        """Greedy flood path toward the bot through repeaters that are on the air."""
        bot = (self.bot.lat, self.bot.lon)
        up = [r for r in self.repeaters if r.name not in self.offline]
        cur, path = start, []
        while _km(cur, bot) > 11:
            options = [r for r in up if r not in path and _km(cur, (r.lat, r.lon)) < 22
                       and _km((r.lat, r.lon), bot) < _km(cur, bot)]
            if not options or len(path) >= 5:
                return None
            options.sort(key=lambda r: _km(cur, (r.lat, r.lon)))
            pick = options[0] if len(options) == 1 or rnd.random() < 0.7 else options[1]
            path.append(pick)
            cur = (pick.lat, pick.lon)
        return path

    def receptions(self, sender: str, body: str, mh: int, at: float) -> list[Reception]:
        rnd = random.Random(mh)
        start = self.position_of(sender, body)
        out = []
        for attempt in range(3):
            path = self._route(start, rnd)
            if path is None:
                break
            hashes = [r.public_key[:2] for r in path]
            if any(o.path == hashes for o in out):
                continue
            last = (path[-1].lat, path[-1].lon) if path else start
            dist = _km(last, (self.bot.lat, self.bot.lon))
            snr = round(max(-14.0, 11 - dist * 1.3 + rnd.uniform(-2, 2)), 2)
            out.append(Reception(mh, sender, at + 0.4 * attempt, hashes, "local", snr, int(-60 - dist * 4)))
            if rnd.random() < 0.45:
                break
        return out


class SimRadio:
    OPERATOR_KEY = "5151aa5151aa"

    def __init__(self, cfg: Config, script: list[tuple[float, str]] | None = None, world: SimWorld | None = None):
        self.cfg = cfg
        self.world = world or SimWorld(cfg.sim)
        self.script = script
        self.events: asyncio.Queue = asyncio.Queue()
        self.info = SelfInfo(name="NetBot", public_key=self.world.bot.public_key, lat=self.world.bot.lat,
                             lon=self.world.bot.lon)
        self.channel_name = "#club-net"
        self.connected = True
        self.status = "simulated"
        self._task: asyncio.Task | None = None

    async def connect(self) -> None:
        if self.OPERATOR_KEY not in self.cfg.control.operators:
            self.cfg.control.operators.append(self.OPERATOR_KEY)
        self._task = asyncio.create_task(self._play() if self.script is not None else self._interactive())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()

    def known_nodes(self) -> list[Node]:
        return self.world.nodes()

    @staticmethod
    def _show(text: str) -> None:
        print(f"{datetime.now():%H:%M:%S}  {text}", flush=True)

    async def send_channel(self, channel_idx: int, text: str) -> bool:
        self._show(f">> [ch {channel_idx}] {self.info.name}: {text}")
        return True

    async def send_dm(self, key_prefix: str, text: str) -> bool:
        self._show(f">> [DM to {key_prefix}] {text}")
        return True

    async def inject(self, line: str) -> None:
        line = line.strip()
        now = time.time()
        if not line:
            return
        if line in ("/quit", "/exit"):
            await self.events.put(None)
            return
        if line.startswith("/dm "):
            _, key, text = (line.split(" ", 2) + [""])[:3]
            await self.events.put(DirectMsg(key, text, now))
            return
        if line.startswith("/op "):
            await self.events.put(DirectMsg(self.OPERATOR_KEY, line[4:], now))
            return
        if line.startswith("/down "):
            self.world.offline.add(line[6:].strip())
            self._show(f"(sim) repeater '{line[6:].strip()}' is now off the air")
            return
        sender, body = split_sender(line)
        if not sender:
            self._show("(sim) type 'Name: message', '/op !command', '/dm KEY text', '/down REPEATER' or '/quit'")
            return
        ts = int(now)
        mh = msg_hash(ts, f"{sender}: {body}")
        recs = self.world.receptions(sender, body, mh, now)
        if not recs:
            self._show(f"(sim) {sender} is out of range: nobody hears it")
            return
        for r in recs:
            await self.events.put(r)
        await self.events.put(ChannelMsg(self.cfg.radio.channel_idx, sender, body, now, hops=len(recs[0].path),
                                         snr=recs[0].snr, msg_hash=mh))
        self._show(f"<< {sender}: {body}   ({len(recs[0].path)} hops, {len(recs)} path(s))")

    async def _play(self) -> None:
        for delay, line in self.script or []:
            await asyncio.sleep(delay)
            await self.inject(line)

    async def _interactive(self) -> None:
        print("Simulated mesh. You are every other station. Examples:\n"
              "  /op !open                 operator DM: open the net (also !traffic, !close, !status, !standdown)\n"
              "  K0ABC Pat: K0ABC Pat EM29 TFC   a check-in on the channel (any 'Name: text')\n"
              "  /down Hilltop East        take a repeater off the air\n"
              "  /quit\n"
              f"Stations on the sim map: {', '.join(self.world.stations)}\n", flush=True)
        lines = stdin_lines()
        while (line := await lines.get()) is not None:
            await self.inject(line)
        await self.events.put(None)


def seed_history(store: Store, world: SimWorld, cfg: Config, weeks: int = 3) -> None:
    """Invent a few past nets so the demo has regulars, new stations and repeater history."""
    rnd = random.Random(cfg.sim.seed + 1)
    store.set_meta("bot", {"name": world.bot.name, "public_key": world.bot.public_key,
                           "lat": world.bot.lat, "lon": world.bot.lon})
    for n in world.nodes():
        store.upsert_node(n)
    regulars = [s for s in STATIONS if s != "KC0VWX Drew"]
    for w in range(weeks, 0, -1):
        opened = time.time() - w * 7 * 86400 - 3600
        net_id = store.open_net(cfg.net.name, cfg.net.mode, "schedule", opened)
        present = [s for s in regulars if rnd.random() < 0.85] + list(EAST_SIDE)
        for i, s in enumerate(dict.fromkeys(present)):
            at = opened + 60 + i * 40
            body = f"{find_callsign(s)} {s.split()[1]}" + (f" {world.grid_of(s)}" if s in NO_ADVERT_POSITION else "")
            mh = msg_hash(int(at), f"{s}: {body}")
            recs = world.receptions(s, body, mh, at)
            for r in recs:
                store.add_reception(net_id, r)
            store.add_checkin(net_id, find_callsign(s) or s, s, body, at, hops=len(recs[0].path) if recs else None,
                              snr=recs[0].snr if recs else None, msg_hash=mh, grid=find_grid(body))
        store.close_net(net_id, opened + 25 * 60, "closed")


def demo_script(world: SimWorld) -> list[tuple[float, str]]:
    g = world.grid_of
    return [
        (0.5, "/op !open"),
        (2.0, "K0ABC Pat: K0ABC Pat checking in"),
        (1.0, "W0XYZ Sam: W0XYZ Sam TFC"),
        (1.0, "N0QRS Lee: N0QRS Lee"),
        (1.0, f"AC0WX Jo: AC0WX Jo {g('AC0WX Jo')}"),
        (1.0, "KD0TUV Alex: KD0TUV Alex, mobile"),
        (1.0, "KC0VWX Drew: KC0VWX Drew, first time on the net!"),
        (1.0, "W0DEF Robin: W0DEF Robin"),  # east side: out of range while Hilltop East is down
        (1.0, "KE0JKL Max: KE0JKL Max"),
        (1.0, f"K0PQR Jamie: K0PQR Jamie {g('K0PQR Jamie')}"),
        (1.0, "KF0MNO Chris: KF0MNO Chris"),
        (1.5, "/op !add N0GHI via phone"),
        (9.0, "W0XYZ Sam: TFC 1 for EOC: shelter at Lincoln HS has 40 cots, needs water. W0XYZ"),
        (2.0, "K0ABC Pat: copied, will relay to EOC"),
    ]
