"""The ``meshcorenet`` command (also ``mcnet``).

    meshcorenet setup            the radio, the club's website, this station's id; makes the station key
    meshcorenet register         ask the website to register this station's key
    meshcorenet doctor           check everything a net needs, and say what to fix
    meshcorenet run              run the station (what the service runs)
    meshcorenet status           what the station is doing, the next net, the last events
    meshcorenet listen           receive only: print what the node hears; never transmits
    meshcorenet install-service  run the station at boot (Linux, systemd)
    meshcorenet update           upgrade MeshCoreNet from its git checkout or GitHub; restart the service
    meshcorenet simulate         run a net with no radio and no website
    meshcorenet panel-demo       the station's panel, showing a pretend net
    meshcorenet panel-pin        set the PIN other devices sign in to the station's panel with
    meshcorenet ares-passcode    set the passcode the Emergency Coordinator activates ARES nets with
    meshcorenet install-panel    open the station's panel on this computer's screen at login
    meshcorenet install-wifi-watchdog  restart the Wi-Fi, then the computer, when the router stops answering

Everything lives in one folder: ``~/.config/meshcorenet`` unless ``--home`` or
``MESHCORENET_HOME`` says otherwise.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import __version__
from .contract import STATION_ID, check_batch
from .hostsleep import span
from .localconfig import (CONFIG_FILE, PANEL_PORT, RESYNC_FILE, LocalConfig, LocalConfigError, PanelSettings,
                          default_home, render)
from .netconfig import ConfigError, NetConfig
from .radio import TRANSPORTS, Radio, RadioSettings, find_serial_ports, scope_problem
from .schedule import next_occurrence
from .signing import KeyFileError, StationKey
from .sim import DEFAULT_STATION, SCENARIOS, run as run_scenario
from .site import Site, check_site_url
from .store import Store

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

try:
    import fcntl
except ImportError:  # pragma: no cover  (Windows: no lock; run one station at a time)
    fcntl = None

OK, FAIL, WARN = "✓", "✗", "!"
RADIO_CHECK_S = 45

# What to do about each 401 reason (contract v1).
UNAUTHORIZED_ADVICE = {
    "missing-credentials": "this station sent no credential: run `meshcorenet setup`",
    "unknown-key": "the website does not know this key yet: run `meshcorenet register`, then ask an officer to add "
                   "the key to Mesh Net Stations",
    "bad-time": "this computer's clock is not sending epoch milliseconds: check the clock",
    "clock-skew": "this computer's clock is more than 5 minutes off: synchronise it (NTP)",
    "bad-signature": "the signature did not verify: is station.key the key the website has?",
    "bad-token": "the website does not accept this token: check it with the club's website admin",
}


def say(mark: str, what: str, detail: str = "") -> None:
    print(f" {mark} {what}" + (f": {detail}" if detail else ""))


def home_of(args) -> Path:
    return Path(args.home).expanduser() if args.home else default_home()


def load_config(args) -> LocalConfig:
    try:
        return LocalConfig.load(home_of(args))
    except LocalConfigError as e:
        raise SystemExit(f"meshcorenet: {e}") from None


def make_site(cfg: LocalConfig) -> Site:
    key = None
    if cfg.key_file.exists() or not cfg.token:
        try:
            key = StationKey.load(cfg.key_file)
        except KeyFileError as e:
            raise SystemExit(f"meshcorenet: {e}") from None
    return Site(cfg.site, cfg.station, key=key, token=cfg.token)


@contextlib.contextmanager
def station_lock(cfg: LocalConfig, *, hold: bool):
    """The running station holds a lock on ``station.lock``; ``doctor`` and ``listen`` use it
    to tell whether the node is already taken. Yields True when this process has the lock."""
    if fcntl is None:
        yield True
        return
    cfg.home.mkdir(parents=True, exist_ok=True)
    with open(cfg.lock_file, "a+") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            if hold:
                f.seek(0)
                f.truncate()
                f.write(str(os.getpid()))
                f.flush()
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def station_running(cfg: LocalConfig) -> bool:
    with station_lock(cfg, hold=False) as mine:
        return not mine


def read_status(cfg: LocalConfig) -> dict | None:
    try:
        return json.loads(cfg.status_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def when(ms: int | None, tz: str | None = None) -> str:
    if not ms:
        return "-"
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(ms / 1000, ZoneInfo(tz) if tz else None).strftime("%a %Y-%m-%d %H:%M")


def cached_netconfig(cfg: LocalConfig) -> NetConfig | None:
    if not cfg.db_file.exists():
        return None
    store = Store(cfg.db_file)
    try:
        raw = store.get("config")
        return NetConfig.parse(json.loads(raw)) if raw else None
    except (ConfigError, ValueError):
        return None
    finally:
        store.close()


# ---- setup ----------------------------------------------------------------------------------------

def ask(prompt: str, default: str = "") -> str:
    if not sys.stdin.isatty():
        return default
    answer = input(f"{prompt}" + (f" [{default}]" if default else "") + ": ").strip()
    return answer or default


async def scan_ble(seconds: float = 6) -> list[tuple[str, str]]:
    from bleak import BleakScanner

    found = await BleakScanner.discover(timeout=seconds)
    return sorted({(d.name, d.address) for d in found if d.name and d.name.startswith("MeshCore")})


def setup(args) -> int:
    home = home_of(args)
    try:
        old = LocalConfig.load(home)
    except LocalConfigError:
        old = None
    r = old.radio if old else RadioSettings(transport="usb" if find_serial_ports() else "ble")

    transport = args.transport or ask(f"How is the node connected ({', '.join(TRANSPORTS)})", r.transport)
    port, address, pin, host, tcp_port = r.port, r.address, r.pin, r.host, r.tcp_port
    if transport == "usb":
        ports = find_serial_ports()
        print(f"USB serial devices: {', '.join(ports) or 'none found'}")
        port = args.port or ask("Serial device (auto = the first one)", port or "auto")
    elif transport == "ble":
        address = args.address
        if address is None and sys.stdin.isatty():
            print("Looking for MeshCore nodes over Bluetooth (disconnect the phone app from the node first)...")
            nodes = asyncio.run(scan_ble())
            for name, addr in nodes:
                print(f"   {name}   ({addr})")
            address = ask("The node's name or address (empty = the first MeshCore node found)",
                          nodes[0][0] if len(nodes) == 1 else r.address)
        address = r.address if address is None else address
        pin = args.pin if args.pin is not None else pin
    elif transport == "tcp":
        host = args.host or ask("The node's address", host)
        tcp_port = args.tcp_port or tcp_port
    try:
        radio = RadioSettings(transport=transport, port=port, address=address, pin=pin, host=host,
                              tcp_port=int(tcp_port))
    except ValueError as e:
        print(f"meshcorenet: {e}", file=sys.stderr)
        return 2

    site = args.site or ask("The club's website", old.site if old else "https://")
    try:
        site = check_site_url(site)
    except ValueError as e:
        print(f"meshcorenet: {e}", file=sys.stderr)
        return 2
    station = args.station or ask("This station's id (its name in the website's Mesh Net Stations, e.g. kd5dx-1)",
                                  old.station if old else "")
    if not STATION_ID.fullmatch(station or ""):
        print(f"meshcorenet: {station!r} is not a station id (lowercase letters, digits and hyphens, e.g. kd5dx-1)",
              file=sys.stderr)
        return 2
    token_env = args.token_env if args.token_env is not None else (old.token_env if old else "")

    home.mkdir(parents=True, exist_ok=True)
    panel = old.panel if old else PanelSettings()  # setup asks nothing about the panel: keep what is there
    (home / CONFIG_FILE).write_text(render(station, site, radio, token_env, panel), encoding="utf-8")
    cfg = LocalConfig.load(home)
    if cfg.key_file.exists():
        key = StationKey.load(cfg.key_file)
        made = "kept the existing station key"
    else:
        key = StationKey.generate()
        key.save(cfg.key_file)
        made = "made a new station key"
    print(f"\nSaved {home / CONFIG_FILE}; {made} ({cfg.key_file}).\n")
    print(f"  Station id   {station}")
    print(f"  Fingerprint  {key.fingerprint}")
    print(f"  Public key   {key.public_key}\n")
    print("Next: an officer adds this station to the website (Keystatic -> Mesh Net Stations, named "
          f"{station}, with the public key above),\nor run `meshcorenet register` to send the key to the website "
          "for approval. Then `meshcorenet doctor`.")
    return 0


# ---- register -------------------------------------------------------------------------------------

def register(args) -> int:
    cfg = load_config(args)
    site = make_site(cfg)
    if site.key is None:
        print("meshcorenet: registering needs the station key; this station uses a token, which the website's "
              "admin sets up instead", file=sys.stderr)
        return 2

    async def go():
        try:
            return await site.register()
        finally:
            await site.close()

    a = asyncio.run(go())
    body = a.body if isinstance(a.body, dict) else {}
    if a.status == 200:
        known = body.get("station")
        print(f"Registered: the website accepts this station as {known!r}.")
        if known != cfg.station:
            print(f"meshcorenet: but config.toml says station = {cfg.station!r}. Change it to {known!r} "
                  "(`meshcorenet setup --station ...`), or the website will refuse its reports.", file=sys.stderr)
            return 1
        return 0
    if a.status == 202:
        print(f"Pending: the website has this station's key, waiting for an officer.\n"
              f"  Fingerprint  {site.key.fingerprint}   (read this out to the officer to confirm)\n"
              f"  Public key   {site.key.public_key}\n"
              f"The officer adds it in Keystatic -> Mesh Net Stations, named {cfg.station}. Run `meshcorenet register` "
              "again afterwards: it says \"Registered\" once the website has deployed the change.")
        return 0
    if a.status == 429:
        print("meshcorenet: the website already has 20 registrations waiting; try again later", file=sys.stderr)
    else:
        print(f"meshcorenet: registration failed: {a.reason}", file=sys.stderr)
    return 1


# ---- doctor ---------------------------------------------------------------------------------------

async def check_radio(cfg: LocalConfig, channel: str | None):
    """Connect once, look, and let go. Never adds a channel or transmits."""
    r = Radio(cfg.radio, lambda inp: None, add_channel=False)
    if channel:
        r.use_channel(channel)
    try:
        await asyncio.wait_for(r._connect(), RADIO_CHECK_S)
        return r.status, None
    except Exception as e:  # noqa: BLE001
        return None, f"{e or type(e).__name__}. {cfg.radio.hint()}"
    finally:
        with contextlib.suppress(Exception):
            await r._close()


def doctor(args) -> int:
    from .runner import system_clock_synced

    failures = 0

    def fail(what, detail):
        nonlocal failures
        failures += 1
        say(FAIL, what, detail)

    print(f"MeshCoreNet {__version__}")
    try:
        cfg = LocalConfig.load(home_of(args))
    except LocalConfigError as e:
        fail("settings", str(e))
        return 1
    say(OK, "settings", f"station {cfg.station}, website {cfg.site}, radio over {cfg.radio.transport}")

    try:
        site = make_site(cfg)
    except SystemExit as e:
        fail("credential", str(e))
        return 1
    if site.key:
        say(OK, "station key", f"fingerprint {site.key.fingerprint}")
    else:
        say(OK, "token", f"from ${cfg.token_env}")

    if system_clock_synced():
        say(OK, "clock", "synchronised" if sys.platform.startswith("linux") else "trusted (only Linux can check)")
    else:
        fail("clock", "not synchronised: scheduled nets will not open until it is (check NTP)")

    async def website():
        try:
            return await site.config()
        finally:
            await site.close()

    answer = asyncio.run(website())
    netcfg = None
    if answer.status == 200:
        unreadable = None
        try:
            netcfg = NetConfig.parse(answer.body)
        except ConfigError as e:
            unreadable = e
        known = netcfg.station if netcfg else None
        if known is None or known == cfg.station:
            say(OK, "website", f"reachable, and it knows this key as station {known}" if known else
                "reachable, and it accepts this station's key")
        else:
            fail("website", f"it knows this key as station {known!r}, but config.toml says station = "
                            f"{cfg.station!r}, so it refuses every event: set station = \"{known}\" in config.toml, "
                            "or ask an officer to rename the Mesh Net Stations entry")
        if netcfg and known is None:
            say(WARN, "station id", "the website is older than contract 1.2 and does not say which station it "
                                    "knows this key as")
        if unreadable:
            fail("net config", f"the website's config does not read: {unreadable}")
    elif answer.status == 401:
        reason = answer.body.get("reason", "") if isinstance(answer.body, dict) else ""
        fail("website", f"refused this station ({reason}): {UNAUTHORIZED_ADVICE.get(reason, answer.reason)}")
    elif answer.status == 0:
        fail("website", f"{answer.reason}: check the internet connection and the address in config.toml")
    else:
        fail("website", f"{answer.reason}: the website cannot serve its config right now")
    netcfg = netcfg or cached_netconfig(cfg)

    if netcfg:
        nxt = next_occurrence(netcfg.occurrences, int(time.time() * 1000))
        say(OK, "net", f"channel {netcfg.channel}, tag {netcfg.checkin_tag}, {len(netcfg.operators)} operator(s)")
        ec = netcfg.emergency_operators
        if not netcfg.ares:
            say(OK, "ARES nets", "turned off on the website: EmCom exercises and emergency nets are refused")
        elif netcfg.ares_coordinators is not None:
            from .aresgate import ARES_SECRET_FILE
            from .panelauth import SecretFile
            has = SecretFile(cfg.home / ARES_SECRET_FILE).get() is not None
            say(OK if has else WARN, "ARES nets",
                f"activated by direct message from {', '.join(netcfg.ares_coordinators)}"
                + ("" if has else "; but no passcode is set, so none can be: run `meshcorenet ares-passcode`"))
        else:
            say(OK if ec else WARN, "emergency nets",
                f"limited to {', '.join(ec)}" if ec else
                "the website sends no emergency net control list (older than contract 1.1): every operator may run one")
        say(OK if nxt else WARN, "schedule",
            f"next: {nxt.title}, {when(nxt.opens_at, netcfg.timezone)}" if nxt else
            "no scheduled net in the next 8 weeks (commanded nets still work)")

    from . import alerts
    try:
        target = alerts.load_alerts(cfg.home)
    except alerts.AlertsError as e:
        fail("alerts", f"{e}; set it again with `meshcorenet alerts discord`")
    else:
        say(OK if target else WARN, "alerts",
            ("posted to Discord when the website refuses the station for 10 minutes"
             + (f", mentioning {target.mention}" if target.mention else "") + " (`meshcorenet alerts test` checks it)")
            if target else "no Discord webhook: when the website refuses the station, only its log says so "
                           "(`meshcorenet alerts discord` sets one)")

    if station_running(cfg):
        st = read_status(cfg) or {}
        radio = st.get("radio") or {}
        age = (time.time() * 1000 - (st.get("updated_at") or 0)) / 1000
        incident = (st.get("watchdog") or {}).get("incident")
        if incident:
            n = incident.get("alerts_sent", 0)
            where = "posted to Discord" if (st.get("watchdog") or {}).get("discord") == "set" else "written to its log"
            say(WARN, "watchdog", f"the website has refused the station since {when(incident.get('since'))}; "
                                  f"{n} alert{'' if n == 1 else 's'} {where}")
        if radio.get("connected") and radio.get("channel_slot") is not None and not radio.get("problem"):
            say(OK, "radio", f"the running station is connected to {radio.get('node_name')!r} (firmware "
                             f"{radio.get('firmware')}), channel in slot {radio.get('channel_slot')}; "
                             f"status {age:.0f} s old")
        else:
            fail("radio", f"the running station reports: {radio.get('problem') or 'not connected'}")
        say(OK, "advert", advert_text(st.get("advert_at"), radio.get("advert_position")))
        host = st.get("host") or {}
        last = host.get("last_sleep_at")
        if last and time.time() * 1000 - last < 24 * 3600 * 1000:
            say(WARN, "computer", f"it slept {host.get('sleeps')} time(s) since the station started, the last at "
                                  f"{when(last)} for {span(host.get('last_sleep_s') or 0)}. A sleeping computer "
                                  "drops the radio and runs no net: keep it awake (a laptop needs mains power and "
                                  "its lid open)")
    else:
        status, error = asyncio.run(check_radio(cfg, netcfg.channel if netcfg else None))
        if error:
            fail("radio", error)
        else:
            say(OK, "radio", f"{status.node_name!r} over {cfg.radio.transport}, firmware {status.firmware}"
                             + (f", battery {status.battery_mv} mV" if status.battery_mv else ""))
            if netcfg and status.channel_slot is None:
                if netcfg.channel.startswith("#"):
                    say(WARN, "channel", f"the node has no {netcfg.channel}; the station adds it when it starts")
                else:
                    fail("channel", f"the node has no channel {netcfg.channel!r}: add it in the MeshCore app")
            elif netcfg:
                say(OK, "channel", f"{netcfg.channel} in slot {status.channel_slot}")
            if status.scope:
                fail("scope", scope_problem(status.scope))
            if status.advert_position is not None:
                say(OK, "advert", "the station sends a flood advert once a day, "
                    + ("with the node's position (turn location sharing off in the node's settings to stop it)"
                       if status.advert_position else "without a position"))
            if status.node_name and "bot" not in status.node_name.lower():
                say(WARN, "node name", f"{status.node_name!r}: community bot guidelines ask for \"bot\" in a "
                                       "station's name")

    if cfg.db_file.exists():
        store = Store(cfg.db_file)
        pending, aside = store.pending_count(), store.set_aside_count()
        store.close()
        say(OK if pending < 100 else WARN, "outbox", f"{pending} event(s) waiting to be delivered"
            + (f", {aside} refused by the website (see `meshcorenet status`)" if aside else ""))
    print("All good." if not failures else f"{failures} problem(s) to fix.")
    return 1 if failures else 0


# ---- run, status, listen --------------------------------------------------------------------------

def log_format(tty: bool, journal: bool) -> tuple[str, str | None]:
    """The log line's format and date format. The systemd journal stamps every line itself.
    Anywhere else the line carries its own time: the date too when it goes to a file (a
    station started with ``nohup … >> station.log``), whose lines are read days later."""
    if journal:
        return "%(levelname)s %(name)s: %(message)s", None
    if tty:
        return "%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"
    return "%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"


def setup_logging(verbose: bool) -> None:
    # systemd sets JOURNAL_STREAM for a service whose output goes to the journal.
    fmt, datefmt = log_format(sys.stderr.isatty(), bool(os.environ.get("JOURNAL_STREAM")))
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, format=fmt, datefmt=datefmt)
    logging.getLogger("meshcore").setLevel(logging.WARNING)
    logging.getLogger("bleak").setLevel(logging.WARNING)


def run(args) -> int:
    from .runner import Station

    cfg = load_config(args)
    setup_logging(args.verbose)
    with station_lock(cfg, hold=True) as mine:
        if not mine:
            print("meshcorenet: this station is already running (see `meshcorenet status`)", file=sys.stderr)
            return 1
        site = make_site(cfg)
        logging.getLogger("meshcorenet").info("MeshCoreNet %s: station %s, website %s, radio over %s", __version__,
                                              cfg.station, cfg.site, cfg.radio.transport)
        try:
            asyncio.run(Station(cfg, site=site).run())
        except KeyboardInterrupt:
            pass
    return 0


def advert_text(last: int | None, position: bool | None) -> str:
    """The station's own advert, for ``doctor`` and ``status``: when it last went, and whether it
    carries the node's position (the node's location setting decides)."""
    text = (f"last sent {when(last)}" if last else "none sent yet: the first goes once the radio is up and no net "
            "is open") + "; a flood advert once a day"
    if position:
        return text + ("; it carries the node's position, so anyone on the mesh can place the station on a map "
                       "(turn location sharing off in the node's settings to stop it)")
    return text + ("; without a position" if position is False else "")


def status(args) -> int:
    cfg = load_config(args)
    st = read_status(cfg)
    running = station_running(cfg)
    print(f"Station {cfg.station}: " + ("running" if running else "NOT running")
          + (f" (pid {st.get('pid')}, MeshCoreNet {st.get('version')}"
             + (f", commit {st['commit']}" if st.get("commit") else "") + ")" if st and running else ""))
    if st and not running:
        print(f"  What follows is its last report, from {when(st.get('updated_at'))}: "
              + ("it stopped cleanly then." if st.get("stopped_at") else
                 "it did not stop cleanly (a crash, a kill, or the computer shutting down), so this is what it "
                 "said last, not how it ended."))
    if st:
        r, w, o = st.get("radio") or {}, st.get("website") or {}, st.get("outbox") or {}
        print(f"  Radio     {'connected to ' + repr(r.get('node_name')) if r.get('connected') else 'NOT connected'}"
              f" over {r.get('transport')}" + (f", {r.get('problem')}" if r.get("problem") else ""))
        print(f"  Channel   {st.get('channel')} (slot {r.get('channel_slot')})")
        print(f"  Website   heartbeat {w.get('heartbeat') or '-'}; {w.get('delivered', 0)} events delivered since start"
              + (f"; last delivery problem: {w.get('delivery')}" if w.get("delivery") else ""))
        print(f"  Outbox    {o.get('pending', 0)} waiting, {o.get('set_aside', 0)} refused")
        print(f"  Advert    {advert_text(st.get('advert_at'), r.get('advert_position'))}")
        h = st.get("host")
        if isinstance(h, dict):
            print("  Computer  " + (
                f"slept {h.get('sleeps')} time(s) since the station started, {span(h.get('asleep_s') or 0)} in all; "
                f"the last at {when(h.get('last_sleep_at'))} for {span(h.get('last_sleep_s') or 0)}"
                if h.get("sleeps") else "has not slept since the station started"))
        net = st.get("net")
        print("  Net       " + (f"{net['kind']} net {net['title']!r} open until {net['until']}, "
                                f"{net['checkins']} checked in" if net else "none open"))
        nxt = st.get("next")
        print("  Next      " + (f"{nxt['title']}, {when(nxt['opens_at'])}" if nxt else "none scheduled"))
        print("  Upgrades  " + _upgrades_line(cfg.home))
        wd = st.get("watchdog")
        if isinstance(wd, dict):
            inc = wd.get("incident")
            print(f"  Watchdog  Discord {wd.get('discord')}; " + (
                f"the website has refused the station since {when(inc.get('since'))}, "
                f"{inc.get('alerts_sent', 0)} alert(s) posted" if inc else "the website is answering"))
        wifi = _wifi_line(cfg.home)
        if wifi:
            print("  Wi-Fi     " + wifi)
        print(f"  Updated   {when(st.get('updated_at'))}" + ("" if running else " (the last time it ran)"))
    if cfg.db_file.exists():
        store = Store(cfg.db_file)
        recent = store.recent(args.events)
        store.close()
        if recent:
            print(f"\nLast {len(recent)} events:")
        for e in recent:
            state = "sent" if e["sent_at"] else ("REFUSED: " + e["set_aside"] if e["set_aside"] else "waiting")
            d = e["data"]
            what = d.get("text") or d.get("status") or d.get("name") or d.get("net") or ""
            print(f"  {e['seq']:>6}  {when(e['at'])}  {e['type']:<15} {str(what)[:60]:<60}  {state}")
    return 0


def listen(args) -> int:
    from .engine import Advert, ChannelMessage, DirectMessage, Heard

    cfg = load_config(args)
    setup_logging(args.verbose)
    if station_running(cfg):
        print("meshcorenet: the station is running and has the node; stop it first, or watch its log "
              "(`journalctl -u meshcorenet -f`)", file=sys.stderr)
        return 1
    netcfg = cached_netconfig(cfg)
    channel = args.channel or (netcfg.channel if netcfg else "")

    def show(inp) -> None:
        t = time.strftime("%H:%M:%S")
        if isinstance(inp, ChannelMessage):
            print(f"{t}  {inp.text}   ({'?' if inp.hops is None else inp.hops} hops, SNR {inp.snr})", flush=True)
        elif isinstance(inp, Heard):
            route = " > ".join(inp.path) or "direct"
            print(f"{t}     heard via {route}   ({inp.hash_size}-byte ids, SNR {inp.snr}, RSSI {inp.rssi})", flush=True)
        elif isinstance(inp, DirectMessage):
            print(f"{t}  DM from {inp.key}: {inp.text}", flush=True)
        elif isinstance(inp, Advert):
            pos = f"{inp.lat:.3f},{inp.lon:.3f}" if inp.lat is not None else "no position"
            print(f"{t}  advert: {inp.name} ({inp.type}, {pos})", flush=True)

    print(f"Listening on {channel or '(no channel known: pass --channel)'}. Nothing is transmitted. Ctrl-C stops.")
    radio = Radio(cfg.radio, show, add_channel=False)
    radio.use_channel(channel)
    try:
        asyncio.run(radio.run())
    except KeyboardInterrupt:
        pass
    return 0


# ---- install-service, update, simulate -------------------------------------------------------------

def install_service(args) -> int:
    from .service import can_install, install, unit_text

    cfg = load_config(args)
    user = args.user or os.environ.get("SUDO_USER") or getpass.getuser()
    exe = shutil.which("meshcorenet") or str(Path(sys.argv[0]).resolve())
    text = unit_text(station=cfg.station, user=user, home=cfg.home, exe=exe)
    why = can_install()
    if args.print or why:
        print(text)
        if why and not args.print:
            print(f"meshcorenet: cannot install it here: {why}.", file=sys.stderr)
            if why == "needs root":
                print(f"Run: sudo {exe} --home {cfg.home} install-service --user {user}", file=sys.stderr)
            return 1
        return 0
    for c in install(text):
        print("ran:", " ".join(c))
    print("The station now starts at boot. Logs: journalctl -u meshcorenet -f")
    return 0


REPO = "https://github.com/KD5DX/meshcore-net"
REINSTALL = f"uv tool install --force git+{REPO}"
# A uv tool receipt names where a package came from with one of these; a package taken from an
# index by name has none of them.
UV_SOURCE_KEYS = ("git", "directory", "path", "url", "editable")


def install_source(package_dir: Path, prefix: Path) -> tuple[str, Path]:
    """How the running copy of MeshCoreNet was installed, which decides how ``update`` upgrades it.

    ``checkout``  it runs from a git clone (an editable install, as for development): pull it.
    ``uv-tool``   ``uv tool install git+...``, the way INSTALL.md says: ``uv tool upgrade``
                  fetches the same source again.
    ``other``     anything else, which ``update`` does not guess at. MeshCoreNet is published
                  only on GitHub, so upgrading ``meshcore-net`` by name from PyPI would install
                  whatever somebody else had published under that name, or nothing.
    """
    root = package_dir.parent
    if (root / ".git").exists() and (root / "pyproject.toml").is_file():
        return "checkout", root
    receipt = prefix / "uv-receipt.toml"
    try:
        tool = tomllib.loads(receipt.read_text(encoding="utf-8")).get("tool", {})
    except (OSError, tomllib.TOMLDecodeError):
        return "other", prefix
    for req in tool.get("requirements", []):
        if isinstance(req, dict) and req.get("name") == "meshcore-net" and any(k in req for k in UV_SOURCE_KEYS):
            return "uv-tool", prefix
    return "other", prefix


def _where() -> tuple[Path, Path]:
    """Where the running code lives, and its Python environment."""
    return Path(__file__).resolve().parent, Path(sys.prefix)


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)


def _pull(root: Path) -> str:
    """Bring a checkout up to date and refresh its dependencies: "updated", "current" or "failed"."""
    status = _git(root, "status", "--porcelain", "--untracked-files=no")
    if status.returncode != 0:
        print(f"meshcorenet: git cannot read {root}: {status.stderr.strip()}", file=sys.stderr)
        return "failed"
    if status.stdout.strip():
        print(f"meshcorenet: {root} has changes that are not committed; commit or stash them, then update "
              f"again:\n{status.stdout.rstrip()}", file=sys.stderr)
        return "failed"
    before = _git(root, "rev-parse", "HEAD").stdout.strip()
    print(f"running: git -C {root} pull --ff-only")
    pull = _git(root, "pull", "--ff-only")
    if pull.returncode != 0:
        print(f"meshcorenet: git pull failed: {(pull.stderr or pull.stdout).strip()}", file=sys.stderr)
        return "failed"
    after = _git(root, "rev-parse", "HEAD").stdout.strip()
    if after == before:
        print(f"Already up to date ({after[:7]}).")
        return "current"
    print(_git(root, "log", "--oneline", f"{before}..{after}").stdout.rstrip(), flush=True)
    uv = shutil.which("uv")
    if uv:
        refresh = [uv, "pip", "install", "--python", sys.executable, "-e", str(root)]
    elif importlib.util.find_spec("pip"):
        refresh = [sys.executable, "-m", "pip", "install", "-e", str(root)]
    else:
        print("meshcorenet: pulled, but neither uv nor pip is here to refresh its dependencies: "
              f"run  uv pip install --python {sys.executable} -e {root}", file=sys.stderr)
        return "failed"
    print("running:", " ".join(refresh), flush=True)
    return "updated" if subprocess.run(refresh).returncode == 0 else "failed"


def _installed_version() -> str:
    """The version installed now, as the installer recorded it. This process still runs the one it
    started with, and importing the code again could read bytecode cached from before the upgrade."""
    done = subprocess.run([sys.executable, "-I", "-c",
                           "import importlib.metadata as m; print(m.version('meshcore-net'))"],
                          capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else "(unknown)"


def update(args) -> int:
    from . import service, upgrader
    from .upgrade import REQUEST_FILE

    if upgrader.is_installed():
        # The upgrader keeps the club's rule (no upgrade during a net, 60 seconds' notice on the
        # channel, no net while it runs); asking it is the only way to upgrade this station.
        home = home_of(args)
        (home / REQUEST_FILE).write_text(f"{int(time.time() * 1000)} {getpass.getuser()}\n", encoding="utf-8")
        print("Asked the upgrader. It upgrades to the latest release if there is one and no net is open or due "
              "within 30 minutes,\nsaying so on the channel 60 seconds ahead. Follow it with: "
              "journalctl -u meshcorenet-upgrade -f")
        return 0

    package_dir, prefix = _where()
    kind, place = install_source(package_dir, prefix)
    if kind == "checkout":
        outcome = _pull(place)
        if outcome != "updated":
            return 0 if outcome == "current" else 1
    elif kind == "uv-tool":
        uv = shutil.which("uv")
        if not uv:
            print("meshcorenet: this copy was installed with uv tool, but uv is not on the PATH.", file=sys.stderr)
            return 1
        command = [uv, "tool", "upgrade", "meshcore-net"]
        print("running:", " ".join(command), flush=True)
        if subprocess.run(command).returncode != 0:
            return 1
    else:
        print(f"meshcorenet: this copy of MeshCoreNet ({package_dir}) was not installed from a git checkout or "
              f"with uv tool, so update will not guess how to upgrade it. MeshCoreNet is published only on "
              f"GitHub, not on PyPI. Reinstall it with:\n  {REINSTALL}", file=sys.stderr)
        return 1
    print(f"MeshCoreNet {__version__} is now {_installed_version()}.")
    if service.UNIT_PATH.exists():
        restart = ["systemctl", "restart", "meshcorenet"]
        if os.geteuid() != 0:
            restart = ["sudo", *restart]
        print("running:", " ".join(restart), flush=True)
        return subprocess.run(restart).returncode
    print("Restart the station to run the new version.")
    return 0


def simulate(args: argparse.Namespace) -> int:
    if not STATION_ID.fullmatch(args.station):
        print(f"meshcorenet: {args.station!r} is not a station id (lowercase letters, digits, hyphens)",
              file=sys.stderr)
        return 2
    result = run_scenario(SCENARIOS[args.scenario](), args.station)
    if not args.quiet:
        print("\n".join(result.transcript))
    batches = result.batches()
    problems = [f"batch {n + 1}: {p}" for n, b in enumerate(batches) for p in check_batch(b, args.station)]
    for p in problems:
        print(f"meshcorenet: contract v1 would refuse {p}", file=sys.stderr)
    print(f"{len(result.events)} events in {len(batches)} batch(es) for station {args.station}"
          + ("" if problems else ", all valid under contract v1"), file=sys.stderr)
    if args.out:
        body = {"_": [f"meshcorenet simulate {args.scenario}: simulated, not recorded (see meshcore_net/sim.py)."],
                "station": args.station, "batches": batches}
        Path(args.out).write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 1 if problems else 0


def read_pin(what: str = "panel PIN", rule: str = "4 or more characters") -> str:
    """The new PIN (or passcode), typed twice without an echo; or, from a pipe, the first line."""
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\n")
    pin = getpass.getpass(f"New {what} ({rule}): ")
    if getpass.getpass("The same again: ") != pin:
        raise SystemExit(f"meshcorenet: the two {what}s differ; nothing was changed")
    return pin


def ares_passcode(args: argparse.Namespace) -> int:
    from .aresgate import ARES_SECRET_FILE, PASSCODE_MAX, PASSCODE_MIN, check_passcode
    from .panelauth import PinError, Secret, write_secret

    cfg = load_config(args)
    try:
        passcode = check_passcode(read_pin("ARES passcode", f"{PASSCODE_MIN} to {PASSCODE_MAX} characters, one word"))
        path = write_secret(cfg.home, Secret.new(passcode, int(time.time() * 1000)), ARES_SECRET_FILE)
    except PinError as e:
        print(f"meshcorenet: {e}; nothing was changed", file=sys.stderr)
        return 2
    print(f"Saved ({path}, readable by you only). The station uses it at once, with no restart.\n"
          "Give it to the club's Emergency Coordinator only. They activate an ARES net by direct message to "
          "this station's node:\n  !net activate <passcode> emergency <net control callsign> [minutes] [purpose]\n"
          "ARES nets must also be on in the website's Mesh Net Settings, and the coordinator's callsign in its "
          "list, in the name of the node they send from.")
    return 0


def read_secret(prompt: str) -> str:
    """One line typed without an echo; or, from a pipe, the first line."""
    if not sys.stdin.isatty():
        return sys.stdin.readline().strip()
    return getpass.getpass(f"{prompt}: ").strip()


def resync_nodes(args: argparse.Namespace) -> int:
    cfg = load_config(args)
    (cfg.home / RESYNC_FILE).write_text(f"{int(time.time() * 1000)}\n", encoding="utf-8")
    print("Asked the station to send every repeater and room to the website again, with what it last sent for "
          "each. A running station does it within a second; a stopped one, when it starts. It is needed only "
          "after the website lost its copy (a restore of its database): otherwise a repeater goes up only "
          "when it is new or changes.")
    return 0


def alerts_command(args: argparse.Namespace) -> int:
    """Where the station's watchdog tells the club that the website is refusing it."""
    from . import alerts
    from .watchdog import local_time, sample_posts

    cfg = load_config(args)
    if args.action == "discord":
        url = read_secret("The Discord webhook URL (the channel's settings: Integrations, Webhooks, Copy Webhook URL)")
        try:
            path = alerts.write_alerts(cfg.home, url, args.mention or "", now=int(time.time() * 1000))
        except alerts.AlertsError as e:
            print(f"meshcorenet: {e}; nothing was changed", file=sys.stderr)
            return 2
        print(f"Saved ({path}, readable by you only). The station uses it at once, with no restart: when the "
              "website refuses it for 10 minutes, it posts to that channel, again every 30 minutes, and once when "
              "it is fixed.\nCheck it with `meshcorenet alerts test`, which posts a sample of each, marked TEST.")
        return 0
    if args.action == "off":
        if alerts.remove_alerts(cfg.home):
            print("Discord alerts are off: when the website refuses the station, it is only in its log.")
        else:
            print("Discord alerts were not on.")
        return 0
    try:
        target = alerts.load_alerts(cfg.home)
    except alerts.AlertsError as e:
        print(f"meshcorenet: {e}; set it again with `meshcorenet alerts discord`", file=sys.stderr)
        return 2
    if target is None:
        print("No Discord webhook is set: `meshcorenet alerts discord` sets one.")
        return 1
    alert, fixed = sample_posts(cfg.station, local_time, int(time.time() * 1000))

    async def both() -> list[bool]:
        return [(await alerts.post(target.webhook, p, target.mention))[0] for p in (alert, fixed)]
    results = asyncio.run(both())
    if all(results):
        print("Posted a TEST alert and a TEST \"fixed\" to the channel. If both are there, the station's alerts "
              "will reach it.")
        return 0
    print("Discord refused the post, or could not be reached (the log line above says which): check the webhook "
          "in the channel's settings, and set it again with `meshcorenet alerts discord`.")
    return 1


def panel_pin(args: argparse.Namespace) -> int:
    from .panelauth import PinError, Secret, write_secret

    cfg = load_config(args)
    try:
        path = write_secret(cfg.home, Secret.new(read_pin(), int(time.time() * 1000)))
    except PinError as e:
        print(f"meshcorenet: {e}; nothing was changed", file=sys.stderr)
        return 2
    print(f"Saved ({path}, readable by you only). Every device signed in before is signed out; the station "
          "uses the new PIN at once, with no restart.")
    if cfg.panel.listen != "lan" or not cfg.panel.on:
        print('Devices on the home Wi-Fi reach the panel only with [panel] enabled = true and listen = "lan" in '
              f"{cfg.home / CONFIG_FILE} (then restart the station).")
    return 0


def install_panel(args: argparse.Namespace) -> int:
    from .panelscreen import (POLICY_DIR, POLICY_NAME, SCRIPT_NAME, desktop_path, desktop_text, install,
                              install_policy, is_open, menu_path, menu_text, open_window, policy_text, remove,
                              remove_policy, script_text)

    cfg = load_config(args)
    script = cfg.home / SCRIPT_NAME
    if args.policy:
        # Chromium's policy letting the panel go full screen with no touch: a system file, so root.
        if os.geteuid() != 0:
            exe = shutil.which("meshcorenet") or sys.argv[0]
            print(f"meshcorenet: the full-screen policy is a system file ({POLICY_DIR / POLICY_NAME}): run\n"
                  f"  sudo {exe} --home {cfg.home} install-panel --policy" + (" --remove" if args.remove else ""),
                  file=sys.stderr)
            return 1
        if args.remove:
            gone = remove_policy()
            print(f"Removed {gone}." if gone else "No policy to remove.")
            return 0
        path = install_policy(cfg.panel.port)
        print(f"Wrote {path}: the panel goes full screen by itself from the next time its window opens "
              f"(meshcorenet install-panel --open, as the station's user).")
        return 0
    if args.remove:
        gone = remove(cfg.home)
        print("Removed " + " and ".join(str(p) for p in gone) + "." if gone else "Nothing to remove.")
        return 0
    if args.print:
        print(f"# {script}\n{script_text(cfg.panel.port, fullscreen=cfg.panel.fullscreen)}\n"
              f"# {desktop_path()}\n{desktop_text(script)}\n# {menu_path()}\n{menu_text(script)}\n"
              f"# {POLICY_DIR / POLICY_NAME} (sudo … install-panel --policy)\n{policy_text(cfg.panel.port)}")
        return 0
    if not cfg.panel.on:
        why = cfg.panel.problem or "it needs [panel] enabled = true"
        print(f"meshcorenet: the panel is off in {cfg.home / CONFIG_FILE} ({why}): turn it on, restart the station, "
              "then run this again", file=sys.stderr)
        return 1
    was_open = is_open()
    script, desktop, menu, changed = install(cfg.home, cfg.panel.port, cfg.panel.fullscreen)
    how = "full screen" if cfg.panel.fullscreen else "in a window"
    if args.open or (args.open_if_changed and changed and was_open):
        # The upgrader asks for --open-if-changed: an open window runs the old launcher until it
        # is opened again; a window the operator closed stays closed.
        open_window(cfg.home)
        print(f"Wrote {script}; opened the panel on this screen, {how}.")
        return 0
    if args.open_if_changed:
        print(f"Wrote {script}" + ("" if changed else " (unchanged)") + "; the panel's window was left as it is.")
        return 0
    print(f"Wrote {script}, {desktop} and {menu}.\nThe panel opens on this screen, {how}, at every login, once "
          f"the station serves it, and from the menu (MeshCoreNet panel). To open it now: meshcorenet install-panel "
          f"--open")
    return 0


def panel_demo(args: argparse.Namespace) -> int:
    from .demo import run_demo

    if args.port == PANEL_PORT:
        print(f"meshcorenet: port {PANEL_PORT} is the station's own panel; the demo uses another (default 8766)",
              file=sys.stderr)
        return 2
    if not args.speed > 0:
        print("meshcorenet: --speed must be more than 0", file=sys.stderr)
        return 2
    setup_logging(args.verbose)
    try:
        return asyncio.run(run_demo(args.scenario, port=args.port, speed=args.speed, lan=args.lan))
    except KeyboardInterrupt:
        return 0


def _upgrades_line(home: Path) -> str:
    from . import upgrader

    last = upgrader.describe_last(home)
    auto = "automatic (every 15 minutes, or !net upgrade)" if upgrader.is_installed() else "by hand (no upgrader)"
    return auto + (f"; last {last}" if last else "")


def _wifi_line(home: Path) -> str | None:
    from . import wifiwatch

    last = wifiwatch.describe(home)
    if wifiwatch.is_installed():
        return ("watched (the Wi-Fi is restarted after 3 minutes without the router, the computer after 15)"
                + (f"; {last}" if last else ""))
    return f"not watched; {last}" if last else None


def upgrader_step(args) -> int:
    """``meshcorenet upgrader <step>``: one step of the upgrader script (upgrader.py)."""
    from .upgrader import main_step

    return main_step(args.step, args, home_of(args))


def install_upgrader(args) -> int:
    import pwd

    from . import upgrader
    from .panelscreen import DESKTOP_NAME

    cfg = load_config(args)
    user = args.user or os.environ.get("SUDO_USER") or getpass.getuser()
    user_home = Path(pwd.getpwnam(user).pw_dir)
    bin_dir = args.bin or f"{user_home}/.local/bin"
    autostart = user_home / ".config" / "autostart" / DESKTOP_NAME
    script = upgrader.script_text(home=cfg.home, bin_dir=bin_dir, autostart=autostart)
    units = upgrader.unit_texts(station=cfg.station, user=user, home=cfg.home)
    if args.print:
        print(f"# {cfg.home / upgrader.SCRIPT_NAME}\n{script}")
        for name, text in units.items():
            print(f"# {upgrader.UNITS_DIR / name}\n{text}")
        print(f"# {upgrader.SUDOERS_PATH}\n{upgrader.SUDOERS.format(user=user)}")
        return 0
    if args.script_only:
        print(f"Wrote {upgrader.write_script(cfg.home, script)} (no timer, no path unit: run it yourself).")
        return 0
    from .service import can_install

    why = can_install()
    if why:
        print(f"meshcorenet: cannot install the upgrader here: {why}.", file=sys.stderr)
        if why == "needs root":
            exe = shutil.which("meshcorenet") or sys.argv[0]
            print(f"Run: sudo {exe} --home {cfg.home} install-upgrader --user {user}", file=sys.stderr)
        return 1
    if args.remove:
        for c in upgrader.remove():
            print("ran:", " ".join(c))
        (cfg.home / upgrader.SCRIPT_NAME).unlink(missing_ok=True)
        print("The upgrader is off: upgrade by hand, keeping the club's rule.")
        return 0
    path = upgrader.write_script(cfg.home, script, user)
    for c in upgrader.install(units, user):
        print("ran:", " ".join(c))
    print(f"Wrote {path}. It looks for a new release every 15 minutes, and when an operator asks "
          "(!net upgrade, or the panel).\nLogs: journalctl -u meshcorenet-upgrade -f")
    return 0


def wifi_watchdog(args) -> int:
    """``meshcorenet wifi-watchdog``: what the Wi-Fi watchdog's service runs (wifiwatch.py)."""
    from . import wifiwatch

    setup_logging(args.verbose)
    with contextlib.suppress(KeyboardInterrupt):
        wifiwatch.watch(home_of(args), wifiwatch.Host(dry_run=args.dry_run))
    return 0


def install_wifi_watchdog(args) -> int:
    import pwd

    from . import wifiwatch
    from .service import can_install

    cfg = load_config(args)
    user = args.user or os.environ.get("SUDO_USER") or getpass.getuser()
    bin_dir = args.bin or f"{pwd.getpwnam(user).pw_dir}/.local/bin"
    unit = wifiwatch.unit_text(station=cfg.station, user=user, home=cfg.home, bin_dir=bin_dir)
    if args.print:
        print(f"# {wifiwatch.UNITS_DIR / wifiwatch.UNIT_NAME}\n{unit}")
        print(f"# {wifiwatch.SUDOERS_PATH}\n{wifiwatch.SUDOERS.format(user=user)}")
        return 0
    why = can_install()
    if why:
        print(f"meshcorenet: cannot install the Wi-Fi watchdog here: {why}.", file=sys.stderr)
        if why == "needs root":
            exe = shutil.which("meshcorenet") or sys.argv[0]
            print(f"Run: sudo {exe} --home {cfg.home} install-wifi-watchdog --user {user}", file=sys.stderr)
        return 1
    if args.remove:
        for c in wifiwatch.remove():
            print("ran:", " ".join(c))
        print("The Wi-Fi watchdog is off.")
        return 0
    if not shutil.which("nmcli"):
        print("meshcorenet: this computer's network is not run by NetworkManager (no nmcli), and the Wi-Fi "
              "watchdog works through it.", file=sys.stderr)
        return 1
    host = wifiwatch.Host()
    gw = host.gateway()
    if not gw or not host.ping(gw):
        print(f"meshcorenet: the router ({gw or 'no default route'}) does not answer a ping now, so the watchdog "
              "would restart this computer. Mend the network first.", file=sys.stderr)
        return 1
    for c in wifiwatch.install(unit, user):
        print("ran:", " ".join(c))
    print(f"The Wi-Fi watchdog pings the router ({gw}) every 30 seconds. Without an answer it restarts the Wi-Fi "
          "after 3 minutes, and the computer after 15, never during a net and at most once in 6 hours.\n"
          f"Logs: journalctl -u {wifiwatch.UNIT_NAME} -f")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="meshcorenet", description="MeshCoreNet: a MeshCore roll-call net station")
    parser.add_argument("--version", action="version", version=f"meshcorenet {__version__}")
    parser.add_argument("--home", help="the station's folder (default ~/.config/meshcorenet, or $MESHCORENET_HOME)")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)
    # --home is accepted after the command too (``meshcorenet install-service --home …``), where
    # people put it. Given there, it wins; left out, the one before the command stands.
    home = argparse.ArgumentParser(add_help=False)
    home.add_argument("--home", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    def command(name: str, **kw) -> argparse.ArgumentParser:
        return sub.add_parser(name, parents=[home], **kw)

    p = command("setup", help="set up this station: the radio, the club's website, its id and key")
    p.add_argument("--station", help="this station's id, e.g. kd5dx-1")
    p.add_argument("--site", help="the club's website, e.g. https://mcarc.org")
    p.add_argument("--transport", choices=TRANSPORTS)
    p.add_argument("--port", help="usb: the serial device (default auto)")
    p.add_argument("--address", help="ble: the node's name or address (empty: the first MeshCore node)")
    p.add_argument("--pin", help="ble: the pairing PIN")
    p.add_argument("--host", help="tcp: the node's address")
    p.add_argument("--tcp-port", type=int)
    p.add_argument("--token-env", help="the token method: the environment variable holding the token")
    p.set_defaults(func=setup)

    command("register", help="ask the website to register this station's key").set_defaults(func=register)
    command("doctor", help="check everything a net needs, and say what to fix").set_defaults(func=doctor)
    command("run", help="run the station").set_defaults(func=run)
    p = command("status", help="what the station is doing, the next net, the last events")
    p.add_argument("--events", type=int, default=10, help="how many recent events to show (default 10)")
    p.set_defaults(func=status)
    p = command("listen", help="receive only: print what the node hears; never transmits")
    p.add_argument("--channel", help="the channel to decode (default: the net channel)")
    p.set_defaults(func=listen)
    p = command("install-service", help="run the station at boot (Linux, systemd)")
    p.add_argument("--user", help="the account the station runs as (default: you)")
    p.add_argument("--print", action="store_true", help="only print the systemd unit")
    p.set_defaults(func=install_service)
    command("update", help="upgrade MeshCoreNet: through the upgrader if it is installed, else from its git checkout "
                           "or GitHub").set_defaults(func=update)
    p = command("install-upgrader", help="upgrade to each new release by itself, under the club's rule (Linux, "
                                         "systemd)")
    p.add_argument("--user", help="the account the station runs as (default: you)")
    p.add_argument("--bin", help="where meshcorenet and uv are (default: the user's ~/.local/bin)")
    p.add_argument("--print", action="store_true", help="only print the script, the units and the sudo rule")
    p.add_argument("--remove", action="store_true", help="take it away again")
    p.add_argument("--script-only", action="store_true", help="only write the script (to run it yourself)")
    p.set_defaults(func=install_upgrader)
    up = command("upgrader", help="a step of the upgrader script (it runs these itself)")
    steps = up.add_subparsers(dest="step", required=True)
    steps.add_parser("check", help="is there a newer release, and may it go on now? exit 0: '<to> <from>'; "
                                   "10: nothing to do; 11: not now")
    p = steps.add_parser("hold", help="hold nets for an upgrade, or lift the hold")
    p.add_argument("phase", choices=["countdown", "installing", "clear"])
    p.add_argument("--id")
    p.add_argument("--to")
    p.add_argument("--from", dest="came_from")
    p = steps.add_parser("wait", help="the countdown: exit 3 if the station cancels it")
    p.add_argument("--id", required=True)
    p.add_argument("--seconds", type=int, default=60)
    p = steps.add_parser("verify", help="the restarted station runs this release, radio connected")
    p.add_argument("--ref", required=True)
    p.add_argument("--since", type=int, required=True, help="ms: it must have started after this")
    p.add_argument("--timeout", type=int, default=180)
    p = steps.add_parser("record", help="record the result (the station says it), and lift the hold")
    p.add_argument("--id", required=True)
    p.add_argument("--to", required=True)
    p.add_argument("--from", dest="came_from", required=True)
    p.add_argument("--result", required=True)
    p.add_argument("--reason", default="")
    up.set_defaults(func=upgrader_step)
    p = command("install-wifi-watchdog", help="restart the Wi-Fi, then the computer, when the router stops "
                                              "answering (Linux, systemd, NetworkManager)")
    p.add_argument("--user", help="the account the station runs as (default: you)")
    p.add_argument("--bin", help="where meshcorenet is (default: the user's ~/.local/bin)")
    p.add_argument("--print", action="store_true", help="only print the unit and the sudo rule")
    p.add_argument("--remove", action="store_true", help="take it away again")
    p.set_defaults(func=install_wifi_watchdog)
    p = command("wifi-watchdog", help="watch the router and bring the Wi-Fi back (what the watchdog's service runs)")
    p.add_argument("--dry-run", action="store_true", help="say what it would do, and change nothing")
    p.set_defaults(func=wifi_watchdog)

    sim = command("simulate", help="run a net with no radio and no website, and print what would happen")
    sim.add_argument("scenario", nargs="?", default="net1", choices=sorted(SCENARIOS),
                     help="net1: net #1 as v0.2 would run it (default); drill: a commanded drill")
    sim.add_argument("--station", default=DEFAULT_STATION, help=f"station id (default {DEFAULT_STATION})")
    sim.add_argument("--out", metavar="FILE", help="write the events as contract v1 POST /events batches (JSON)")
    sim.add_argument("--quiet", action="store_true", help="no transcript")
    sim.set_defaults(func=simulate)

    command("panel-pin", help="set the PIN other devices on the home Wi-Fi sign in to the station's panel with"
            ).set_defaults(func=panel_pin)
    p = command("alerts", help="where the station tells the club that the website is refusing it: a Discord channel")
    p.add_argument("action", choices=["discord", "test", "off"],
                   help="discord: set the channel's webhook (typed without an echo, or piped); test: post a sample "
                        "alert and a sample fixed; off: take the webhook away")
    p.add_argument("--mention", help="with discord: who the alerts mention, <@&ROLE_ID>, @here or @everyone")
    p.set_defaults(func=alerts_command)
    command("resync-nodes", help="send every repeater and room to the website again (after its database was "
                                 "restored)").set_defaults(func=resync_nodes)
    command("ares-passcode", help="set the passcode the Emergency Coordinator activates ARES nets with"
            ).set_defaults(func=ares_passcode)
    p = command("install-panel", help="open the station's panel on this computer's screen at login (Linux desktop)")
    p.add_argument("--print", action="store_true", help="only print what it would write")
    p.add_argument("--remove", action="store_true", help="take it away again")
    p.add_argument("--open", action="store_true", help="also open it now, closing the window that is open")
    p.add_argument("--policy", action="store_true",
                   help="(as root) let Chromium put the panel full screen with no touch; with --remove, take it away")
    p.add_argument("--open-if-changed", action="store_true",
                   help="open it again only if it is open and its launcher changed (the upgrader uses this)")
    p.set_defaults(func=install_panel)

    demo = command("panel-demo", help="the station's panel on this computer, showing a pretend net: no radio, "
                                      "no website, nothing kept")
    demo.add_argument("--scenario", default="net1", choices=sorted(SCENARIOS),
                      help="net1: net #1 as v0.2 would run it (default); drill: an EmCom exercise")
    demo.add_argument("--port", type=int, default=8766, help="the panel's port (default 8766)")
    demo.add_argument("--speed", type=float, default=30.0,
                      help="how many times faster than real time the net runs (default 30)")
    demo.add_argument("--lan", action="store_true",
                      help="open it to the home Wi-Fi too, behind a PIN made up for the demo and printed")
    demo.set_defaults(func=panel_demo)

    args = parser.parse_args(argv)
    return args.func(args)
