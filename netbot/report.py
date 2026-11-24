"""Turn the log of one net into a report: stats, resolved repeater paths, map points, text.

Everything published goes through here, so this is where member locations get rounded.
"""

from __future__ import annotations

import math
import textwrap
from collections import Counter, defaultdict
from datetime import datetime

from .config import Config
from .models import NODE_REPEATER, NODE_ROOM, Node
from .parse import grid_to_latlon
from .store import Store


def _km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def _rnd(v: float | None, d: int) -> float | None:
    return None if v is None else round(v, d)


class World:
    """What we know about nodes: names, types, positions. Resolves path hashes to repeaters."""

    def __init__(self, nodes: list[Node], bot: dict, cfg: Config):
        self.nodes = nodes
        self.cfg = cfg
        self.repeaters = [n for n in nodes if n.type in (NODE_REPEATER, NODE_ROOM)]
        self.by_name: dict[str, Node] = {}
        for n in sorted(nodes, key=lambda n: n.last_seen or 0):
            if n.name:
                self.by_name[n.name.lower()] = n
        self.bot = bot

    def resolve_hop(self, h: str, prev: tuple[float, float] | None) -> dict:
        cands = [n for n in self.repeaters if n.public_key.startswith(h)] or [
            n for n in self.nodes if n.public_key.startswith(h)
        ]
        if not cands:
            return {"hash": h, "name": None, "lat": None, "lon": None, "ambiguous": False}
        located = [n for n in cands if n.lat is not None]
        if len(cands) > 1 and prev and located:
            pick = min(located, key=lambda n: _km(prev, (n.lat, n.lon)))
        else:
            pick = max(cands, key=lambda n: n.last_seen or 0)
        d = self.cfg.map.repeater_decimals
        return {"hash": h, "name": pick.name or pick.public_key[:6], "lat": _rnd(pick.lat, d), "lon": _rnd(pick.lon, d),
                "ambiguous": len(cands) > 1}

    def locate_station(self, checkin: dict) -> tuple[float | None, float | None, str | None]:
        node = self.by_name.get((checkin.get("node_name") or "").lower())
        d = self.cfg.map.station_decimals
        if node and node.lat is not None:
            return _rnd(node.lat, d), _rnd(node.lon, d), "advert"
        if checkin.get("grid"):
            lat, lon = grid_to_latlon(checkin["grid"])
            return _rnd(lat, d), _rnd(lon, d), "grid"
        return None, None, None

    def observer(self, observer: str) -> dict:
        if observer == "local":
            return {"name": self.bot.get("name") or "net bot", "lat": self.bot.get("lat"), "lon": self.bot.get("lon")}
        node = next((n for n in self.nodes if n.public_key.startswith(observer.lower())), None)
        d = self.cfg.map.repeater_decimals
        if node:
            return {"name": node.name or observer, "lat": _rnd(node.lat, d), "lon": _rnd(node.lon, d)}
        return {"name": observer, "lat": None, "lon": None}


def _bot_info(store: Store, cfg: Config) -> dict:
    bot = dict(store.get_meta("bot", {}) or {})
    lat = cfg.map.bot_lat if cfg.map.bot_lat is not None else bot.get("lat")
    lon = cfg.map.bot_lon if cfg.map.bot_lon is not None else bot.get("lon")
    # The bot usually runs on someone's own node at home, so it gets member-level rounding.
    d = cfg.map.station_decimals
    return {"name": bot.get("name", ""), "lat": _rnd(lat, d), "lon": _rnd(lon, d)}


def _paths_for(world: World, station_pt, receptions: list[dict]) -> list[dict]:
    seen: dict[tuple, dict] = {}
    for r in receptions:
        key = (r["observer"], tuple(r["path"]))
        if key in seen:
            if r["snr"] is not None and (seen[key]["snr"] is None or r["snr"] > seen[key]["snr"]):
                seen[key]["snr"], seen[key]["rssi"] = r["snr"], r["rssi"]
            continue
        prev = station_pt
        via = []
        for h in r["path"]:
            hop = world.resolve_hop(h, prev)
            via.append(hop)
            if hop["lat"] is not None:
                prev = (hop["lat"], hop["lon"])
        obs = world.observer(r["observer"])
        pts = [station_pt] + [(v["lat"], v["lon"]) if v["lat"] is not None else None for v in via]
        pts.append((obs["lat"], obs["lon"]) if obs["lat"] is not None else None)
        seen[key] = {
            "observer": obs["name"], "hops": len(r["path"]), "snr": r["snr"], "rssi": r["rssi"], "via": via,
            "points": [list(p) for p in pts if p is not None], "complete": all(p is not None for p in pts),
        }
    return sorted(seen.values(), key=lambda p: (p["hops"], -(p["snr"] or -99)))


def _routes(paths: list[dict]) -> list[str]:
    """One readable string per distinct path, e.g. 'Hilltop > Water Tower' or 'direct'."""
    out = []
    for p in paths:
        r = " > ".join(v["name"] or f"#{v['hash']}" for v in p["via"]) or "direct"
        if p["observer"] and len({q["observer"] for q in paths}) > 1:
            r += f" (heard at {p['observer']})"
        if r not in out:
            out.append(r)
    return out


def build_net_report(store: Store, net_id: int, cfg: Config) -> dict:
    net = store.net(net_id)
    if net is None:
        raise ValueError(f"no net #{net_id}")
    bot = _bot_info(store, cfg)
    world = World(store.nodes(), bot, cfg)
    receptions = store.receptions(net_id)
    by_hash: dict[int, list[dict]] = defaultdict(list)
    for r in receptions:
        by_hash[r["msg_hash"]].append(r)

    checkins = []
    repeater_use: Counter = Counter()
    for c in store.checkins(net_id):
        lat, lon, loc_src = world.locate_station(c)
        pt = (lat, lon) if lat is not None else None
        paths = _paths_for(world, pt, by_hash.get(c["msg_hash"], [])) if c["msg_hash"] is not None else []
        via_names = []
        for p in paths:
            for v in p["via"]:
                label = v["name"] or f"#{v['hash']}"
                if label not in via_names:
                    via_names.append(label)
        repeater_use.update(via_names)
        # fewest hops any copy needed; the message's own hop count is whichever copy arrived first
        hops = min(p["hops"] for p in paths) if paths else c["hops"]
        snrs = [p["snr"] for p in paths if p["snr"] is not None] + ([c["snr"]] if c["snr"] is not None else [])
        checkins.append({
            "station": c["station"], "node_name": c["node_name"], "text": c["text"], "at": c["at"],
            "time": datetime.fromtimestamp(c["at"]).strftime("%H:%M"), "hops": hops,
            "snr": max(snrs) if snrs else None, "late": bool(c["late"]), "traffic": bool(c["traffic"]),
            "source": c["source"], "grid": c["grid"], "lat": lat, "lon": lon, "loc_source": loc_src,
            "paths": paths, "path_count": len(paths), "via": via_names, "routes": _routes(paths),
        })

    # history: regulars who did not make it, first-timers, repeaters that went quiet
    prior = store.prior_completed_nets(net_id, cfg.map.regular_window)
    attendance = Counter(s for stations in store.stations_in(prior).values() for s in stations)
    present = {c["station"] for c in checkins}
    missing = []
    for s in sorted(s for s, k in attendance.items() if k >= cfg.map.regular_min and s not in present):
        last = store.last_checkin_of(s, net_id)
        lat, lon, _ = world.locate_station(last) if last else (None, None, None)
        missing.append({"station": s, "last_seen": datetime.fromtimestamp(last["at"]).strftime("%Y-%m-%d") if last
                        else None, "lat": lat, "lon": lon})
    new_stations = sorted(present - store.stations_before(net_id)) if prior else []

    prior_hashes: Counter = Counter()
    for pid in prior:
        prior_hashes.update({h for r in store.receptions(pid) for h in r["path"]})
    tonight_hashes = {h for r in receptions for h in r["path"]}
    quiet = []
    for h, k in prior_hashes.items():
        if h not in tonight_hashes and k >= cfg.map.regular_min:
            hop = world.resolve_hop(h, None)
            quiet.append({"hash": h, "name": hop["name"] or f"#{h}", "lat": hop["lat"], "lon": hop["lon"],
                          "nets": k})

    bot_echo = sorted({world.resolve_hop(h, None)["name"] or f"#{h}" for r in receptions
                       if bot["name"] and r["sender"] == bot["name"] for h in r["path"]})

    hop_vals = [c["hops"] for c in checkins if c["hops"] is not None]
    d = cfg.map.repeater_decimals
    repeaters = []
    bot_pt = (bot["lat"], bot["lon"]) if bot.get("lat") is not None else None
    for n in world.repeaters:
        if n.lat is None:
            continue
        name = n.name or n.public_key[:6]
        used, is_quiet = repeater_use.get(name, 0), any(q["name"] == name for q in quiet)
        near = bot_pt is not None and _km(bot_pt, (n.lat, n.lon)) <= cfg.map.repeater_radius_km
        if used or is_quiet or near:  # a big mesh has hundreds; keep the map readable
            repeaters.append({"name": name, "lat": _rnd(n.lat, d), "lon": _rnd(n.lon, d), "checkins": used,
                              "quiet": is_quiet})
    opened, closed = net["opened_at"], net["closed_at"]
    return {
        "net": {
            "id": net_id, "name": net["name"], "mode": net["mode"], "status": net["status"],
            "opened_at": opened, "closed_at": closed,
            "date": datetime.fromtimestamp(opened).strftime("%Y-%m-%d"),
            "start": datetime.fromtimestamp(opened).strftime("%a %Y-%m-%d %H:%M"),
            "end": datetime.fromtimestamp(closed).strftime("%H:%M") if closed else None,
            "minutes": round((closed - opened) / 60) if closed else None,
        },
        "bot": bot,
        "stats": {
            "checkins": len(checkins),
            "late": sum(c["late"] for c in checkins),
            "traffic": sum(c["traffic"] for c in checkins),
            "relayed": sum(c["source"] == "relay" for c in checkins),
            "located": sum(c["lat"] is not None for c in checkins),
            "avg_hops": round(sum(hop_vals) / len(hop_vals), 1) if hop_vals else None,
            "max_hops": max(hop_vals) if hop_vals else None,
            "direct": sum(1 for h in hop_vals if h == 0),
            "hop_histogram": {str(h): k for h, k in sorted(Counter(hop_vals).items())},
            "multi_path": sum(1 for c in checkins if c["path_count"] >= 2),
            "single_path": sum(1 for c in checkins if c["path_count"] == 1),
            "receptions": len(receptions),
        },
        "checkins": checkins,
        "messages": [{"time": datetime.fromtimestamp(m["at"]).strftime("%H:%M"), "station": m["station"],
                      "kind": m["kind"], "text": m["text"]} for m in store.messages(net_id)],
        "repeaters": sorted(repeaters, key=lambda r: -r["checkins"]),
        "repeater_use": [{"name": k, "checkins": v} for k, v in repeater_use.most_common()],
        "quiet_repeaters": sorted(quiet, key=lambda q: q["name"]),
        "bot_echo": bot_echo,
        "missing_regulars": missing,
        "new_stations": new_stations,
        "notes": [
            "SNR/RSSI are for the last hop into the receiving node, not the whole path.",
            f"Member locations are rounded to {cfg.map.station_decimals} decimal places before publishing.",
        ],
    }


def build_index(store: Store, cfg: Config, recent: int = 12) -> dict:
    """Cumulative coverage across recent nets: where check-ins come from and the links they use."""
    nets = [n for n in store.nets() if n["status"] != "open"]
    rows = [{
        "id": n["id"], "name": n["name"], "status": n["status"],
        "date": datetime.fromtimestamp(n["opened_at"]).strftime("%Y-%m-%d"),
        "checkins": n["checkins"], "avg_hops": round(n["avg_hops"], 1) if n["avg_hops"] is not None else None,
    } for n in nets]
    stations: dict[str, dict] = {}
    links: Counter = Counter()
    repeaters: dict[str, dict] = {}
    considered = [n["id"] for n in nets if n["status"] in ("closed", "timeout")][:recent]
    for nid in reversed(considered):
        rep = build_net_report(store, nid, cfg)
        for c in rep["checkins"]:
            s = stations.setdefault(c["station"], {"station": c["station"], "nets": 0, "best_hops": None,
                                                   "lat": None, "lon": None})
            s["nets"] += 1
            if c["hops"] is not None and (s["best_hops"] is None or c["hops"] < s["best_hops"]):
                s["best_hops"] = c["hops"]
            if c["lat"] is not None:
                s["lat"], s["lon"] = c["lat"], c["lon"]
            for p in c["paths"]:
                pts = [tuple(x) for x in p["points"]]
                if p["complete"]:
                    links.update({tuple(sorted((a, b))) for a, b in zip(pts, pts[1:])})
        for r in rep["repeaters"]:
            repeaters.setdefault(r["name"], {**r, "checkins": 0})["checkins"] += r["checkins"]
    bot = _bot_info(store, cfg)
    return {
        "title": cfg.net.name, "nets": rows, "considered": len(considered), "bot": bot,
        "stations": sorted(stations.values(), key=lambda s: s["station"]),
        "repeaters": list(repeaters.values()),
        "links": [{"a": list(a), "b": list(b), "count": k} for (a, b), k in links.most_common()],
    }


# ---- plain text (email / Winlink) ---------------------------------------------------------

def _ascii(s: str) -> str:
    return (s or "").encode("ascii", "replace").decode("ascii")


def _fmt(v, spec: str = "", none: str = "-") -> str:
    return none if v is None else format(v, spec)


def render_text(rep: dict, link: str = "", width: int = 72) -> str:
    """Compact ASCII report, small enough to send over Winlink RF."""
    n, s = rep["net"], rep["stats"]
    out: list[str] = []
    add = out.append
    add(f"{n['name'].upper()} - NET #{n['id']} REPORT")
    when = f"{n['start']}-{n['end']}" if n["end"] else n["start"]
    add(f"{when} ({_fmt(n['minutes'])} min), {n['mode']} mode, status {n['status']}")
    add("")
    add("SUMMARY")
    summary = lambda line: out.extend(textwrap.wrap(line, width, subsequent_indent=" " * 20))  # noqa: E731
    summary(f"  Check-ins ....... {s['checkins']} ({s['late']} late, {s['relayed']} relayed, {s['traffic']} w/ traffic)")
    summary(f"  Hops ............ avg {_fmt(s['avg_hops'])}, max {_fmt(s['max_hops'])}, direct {s['direct']}")
    if s["receptions"]:
        summary(f"  Redundancy ...... {s['multi_path']} heard via 2+ paths, {s['single_path']} via one path only")
    if rep["new_stations"]:
        summary(f"  New stations .... {', '.join(rep['new_stations'])}")
    if rep["missing_regulars"]:
        summary(f"  Missing regulars  {', '.join(m['station'] for m in rep['missing_regulars'])}")
    if rep["quiet_repeaters"]:
        summary(f"  Quiet repeaters . {', '.join(q['name'] for q in rep['quiet_repeaters'])} (used before, not tonight)")
    if rep["bot_echo"]:
        summary(f"  Bot repeated by . {', '.join(rep['bot_echo'])}")
    add("")
    add("CHECK-INS")
    add(f"  {'Time':5} {'Station':10} {'Hops':>4} {'SNR':>5}  Via")
    for c in rep["checkins"]:
        flags = "".join(f for f, on in (("T", c["traffic"]), ("L", c["late"]), ("R", c["source"] == "relay")) if on)
        via = " | ".join(c["routes"]) or ("direct" if c["hops"] == 0 else "-")
        line = f"  {c['time']:5} {c['station'][:10]:10} {_fmt(c['hops']):>4} {_fmt(c['snr'], '.1f'):>5}  {via}"
        if flags:
            line += f" [{flags}]"
        out.extend(textwrap.wrap(line, width, subsequent_indent=" " * 31) or [line])
    add("  T=traffic L=late R=relayed by net control; | separates alternate paths")
    if rep["messages"]:
        add("")
        add("TRAFFIC / COMMENTS")
        for m in rep["messages"]:
            for i, ln in enumerate(textwrap.wrap(f"{m['time']} {m['station']}: {m['text']}", width - 2)):
                add(("  " if i == 0 else "    ") + ln)
    if rep["repeater_use"]:
        add("")
        add("REPEATERS USED (check-ins routed through each)")
        for r in rep["repeater_use"]:
            add(f"  {r['name'][:40]:40} {r['checkins']:>3}")
    add("")
    if link:
        add(f"Map and details: {link}")
    for note in rep["notes"]:
        out.extend(textwrap.wrap(note, width))
    return _ascii("\n".join(out)) + "\n"
