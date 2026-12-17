"""The Wi-Fi watchdog: when the station's computer stops reaching its router, bring its Wi-Fi back.

On 2026-12-17 the club station's Raspberry Pi stopped passing traffic over Wi-Fi at 03:35 CT and
stayed off the network for 13 hours. The station ran on and kept every event, but nothing on the
Pi noticed, and the operator's hard reset was what brought it back.

Every 30 seconds this pings the router (the gateway of the default route). When the router has not
answered for

- **3 minutes**, it turns the Wi-Fi off and on again, and again every 5 minutes while it stays away;
- **15 minutes**, it restarts the computer, as the hard reset did. Never while a net is open or due
  within 30 minutes (the margin the upgrader keeps), and at most once in 6 hours, so a router that
  is itself down does not restart the computer over and over.

It watches only the router. When the router answers and the internet beyond it does not, nothing on
this computer can mend that (the station's own watchdog tells the club). When someone has switched
the Wi-Fi off, it leaves it off.

``decide()`` is the whole policy, with no clock and no commands. ``Host`` runs the commands, and
``install()`` writes the systemd unit and a sudo rule for exactly the commands it needs: the
service runs as the station's account, like the upgrader.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .localconfig import STATUS_FILE
from .upgrade import NET_MARGIN_MS
from .upgrader import STATUS_FRESH_MS

log = logging.getLogger("meshcorenet.wifi")

CHECK_S = 30
BOUNCE_AFTER_MS = 3 * 60_000
BOUNCE_EVERY_MS = 5 * 60_000
REBOOT_AFTER_MS = 15 * 60_000
REBOOT_SPACING_MS = 6 * 3600_000
STATE_FILE = "wifi-watchdog.json"
ROUTE_FILE = Path("/proc/net/route")


@dataclass(frozen=True)
class Seen:
    """One check: did the router answer, and what the station last said about its nets."""
    now: int
    router: bool  # the router answered a ping
    gateway: str | None  # the router pinged (None: no default route)
    wifi_on: bool | None  # the Wi-Fi radio is switched on (None: could not tell)
    status: Any  # the station's status.json, or None


@dataclass(frozen=True)
class Do:
    kind: str  # "bounce" (Wi-Fi off and on), "wifi_on", "reboot"


def span(ms: int) -> str:
    m = ms // 60_000
    if m < 1:
        return "less than a minute"
    if m < 120:
        return f"{m} minute{'' if m == 1 else 's'}"
    h, m = divmod(m, 60)
    return f"{h} hours" + (f" {m} minute{'' if m == 1 else 's'}" if m else "")


def _times(n: int) -> str:
    return "once" if n == 1 else f"{n} times"


def reboot_hold(status: Any, now: int, rebooted_at: int | None) -> str | None:
    """Why the computer may not be restarted now, or None."""
    if rebooted_at is not None and now - rebooted_at < REBOOT_SPACING_MS:
        return "it restarted the computer less than 6 hours ago"
    if isinstance(status, dict):
        updated = status.get("updated_at")
        # A station that stopped, or wrote nothing for 2 minutes, runs no net to protect.
        if isinstance(updated, int) and not status.get("stopped_at") and now - updated <= STATUS_FRESH_MS:
            if status.get("net"):
                return "a net is open"
            nxt = status.get("next") or {}
            opens = nxt.get("opens_at") if isinstance(nxt, dict) else None
            if isinstance(opens, int) and opens - NET_MARGIN_MS <= now:
                return f"{nxt.get('title') or 'a net'} opens within {NET_MARGIN_MS // 60_000} minutes"
    return None


def _clear(st: dict) -> None:
    st.update(failing_since=None, bounced_at=None, bounces=0, held=None)


def decide(state: dict, s: Seen) -> tuple[dict, list[tuple[str, str]], Do | None]:
    """The next state, what to log (level, text), and at most one thing to do."""
    st = dict(state)
    logs: list[tuple[str, str]] = []
    if s.wifi_on is False and not st.get("left_off"):
        if not st.get("stood_down"):
            logs.append(("info", "the Wi-Fi is switched off, so the watchdog leaves it alone until it is switched on"))
        st["stood_down"] = True
        _clear(st)
        return st, logs, None
    if st.get("stood_down"):
        st["stood_down"] = False
        logs.append(("info", "the Wi-Fi is on again: watching the router"))
    if st.get("left_off"):
        if s.wifi_on is not True:
            logs.append(("warning", "turning the Wi-Fi back on: restarting it left it off"))
            return st, logs, Do("wifi_on")
        st["left_off"] = False

    since = st.get("failing_since")
    if s.router:
        if since is not None:
            rebooted_at = st.get("rebooted_at")
            rebooted = (rebooted_at is not None and rebooted_at >= since
                        and st.get("reboot_failed_at") != rebooted_at)
            bounces = st.get("bounces", 0)
            text = f"the router answers again after {span(s.now - since)}"
            parts = []
            if bounces:
                parts.append(f"the Wi-Fi was restarted {_times(bounces)}")
            if rebooted:
                parts.append("and the computer once" if bounces else "the computer was restarted")
            if parts:
                text += "; " + ", ".join(parts)
            logs.append(("info", text))
            st["last"] = {"from": since, "to": s.now, "bounces": bounces, "rebooted": rebooted}
            _clear(st)
        return st, logs, None

    if since is None:
        _clear(st)
        st["failing_since"] = s.now
        where = f"the router ({s.gateway})" if s.gateway else "the router (no default route)"
        logs.append(("warning", f"{where} does not answer: the watchdog restarts the Wi-Fi after "
                                f"{BOUNCE_AFTER_MS // 60_000} minutes, and the computer after "
                                f"{REBOOT_AFTER_MS // 60_000}"))
        return st, logs, None

    away = s.now - since
    if away >= REBOOT_AFTER_MS:
        why = reboot_hold(s.status, s.now, st.get("rebooted_at"))
        if why is None:
            st["rebooted_at"] = s.now
            logs.append(("warning", f"restarting the computer: the router has not answered for {span(away)}"))
            return st, logs, Do("reboot")
        if st.get("held") != why:
            st["held"] = why
            logs.append(("warning", f"not restarting the computer: {why}"))
    bounced_at = st.get("bounced_at")
    if away >= BOUNCE_AFTER_MS and (bounced_at is None or s.now - bounced_at >= BOUNCE_EVERY_MS):
        st["bounced_at"] = s.now
        st["bounces"] = st.get("bounces", 0) + 1
        logs.append(("warning", f"restarting the Wi-Fi: the router has not answered for {span(away)}"))
        return st, logs, Do("bounce")
    return st, logs, None


def after(state: dict, act: Do, ok: bool) -> tuple[dict, list[tuple[str, str]]]:
    """The state once ``act`` has run. For the Wi-Fi, ``ok`` means it is on afterwards."""
    st = dict(state)
    logs: list[tuple[str, str]] = []
    if act.kind in ("bounce", "wifi_on"):
        st["left_off"] = not ok
        if not ok:
            logs.append(("error", f"could not turn the Wi-Fi back on; trying again in {CHECK_S} seconds"))
    elif act.kind == "reboot" and not ok:
        st["reboot_failed_at"] = st.get("rebooted_at")
        logs.append(("error", "could not restart the computer (is the sudo rule there? `sudo meshcorenet "
                              "install-wifi-watchdog` writes it); the next try is in 6 hours"))
    return st, logs


def load(home: Path) -> dict:
    try:
        state = json.loads((home / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def save(home: Path, state: dict) -> None:
    path = home / STATE_FILE
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def describe(home: Path) -> str | None:
    """``last out Thu 12-17 03:35 for 17 minutes; Wi-Fi restarted 3 times; computer restarted``."""
    last = load(home).get("last")
    if not isinstance(last, dict) or not isinstance(last.get("from"), int) or not isinstance(last.get("to"), int):
        return None
    text = (f"last out {time.strftime('%a %m-%d %H:%M', time.localtime(last['from'] / 1000))} "
            f"for {span(last['to'] - last['from'])}")
    if last.get("bounces"):
        text += f"; Wi-Fi restarted {_times(last['bounces'])}"
    if last.get("rebooted"):
        text += "; computer restarted"
    return text


class Host:
    """The commands. Reading needs no rights; the three changes go through ``sudo -n``."""

    def __init__(self, run: Callable[..., Any] = subprocess.run, sleep: Callable[[float], None] = time.sleep,
                 route_file: Path = ROUTE_FILE, dry_run: bool = False):
        self.run, self.sleep, self.route_file, self.dry_run = run, sleep, route_file, dry_run

    def _run(self, cmd: list[str]) -> Any:
        try:
            return self.run(cmd, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as e:
            return type("Failed", (), {"returncode": 127, "stdout": "", "stderr": str(e)})()

    def gateway(self) -> str | None:
        """The default route's gateway with the lowest metric, from ``/proc/net/route``."""
        try:
            lines = self.route_file.read_text(encoding="ascii").splitlines()[1:]
        except OSError:
            return None
        best: tuple[int, str] | None = None
        for line in lines:
            f = line.split()
            if len(f) < 8 or f[1] != "00000000":
                continue
            try:
                flags, metric, gw = int(f[3], 16), int(f[6]), bytes.fromhex(f[2])[::-1]
            except ValueError:
                continue
            if flags & 0x1 and flags & 0x2 and len(gw) == 4 and (best is None or metric < best[0]):
                best = (metric, ".".join(str(b) for b in gw))
        return best[1] if best else None

    def ping(self, gateway: str) -> bool:
        return self._run(["ping", "-n", "-q", "-c", "3", "-W", "2", gateway]).returncode == 0

    def wifi_on(self) -> bool | None:
        p = self._run(["nmcli", "-t", "radio", "wifi"])
        if p.returncode != 0:
            return None
        return {"enabled": True, "disabled": False}.get((p.stdout or "").strip())

    def bounce(self) -> bool:
        """Wi-Fi off, 5 seconds, on. True when it is on afterwards."""
        if self.dry_run:
            log.info("dry run: would turn the Wi-Fi off and on")
            return True
        p = self._run(["sudo", "-n", "nmcli", "radio", "wifi", "off"])
        if p.returncode != 0:
            log.warning("could not turn the Wi-Fi off: %s", (p.stderr or "").strip() or p.returncode)
        else:
            self.sleep(5)
        return self.turn_on()

    def turn_on(self) -> bool:
        if self.dry_run:
            log.info("dry run: would turn the Wi-Fi on")
            return True
        for i in range(3):
            if i:
                self.sleep(5)
            p = self._run(["sudo", "-n", "nmcli", "radio", "wifi", "on"])
            if p.returncode != 0:
                log.warning("could not turn the Wi-Fi on: %s", (p.stderr or "").strip() or p.returncode)
            if self.wifi_on():
                return True
        return False

    def reboot(self) -> bool:
        if self.dry_run:
            log.info("dry run: would restart the computer")
            return True
        p = self._run(["sudo", "-n", "systemctl", "reboot"])
        if p.returncode != 0:
            log.error("systemctl reboot failed: %s", (p.stderr or "").strip() or p.returncode)
        return p.returncode == 0


def _status(home: Path) -> Any:
    try:
        return json.loads((home / STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _emit(logs: list[tuple[str, str]]) -> None:
    for level, text in logs:
        log.log(getattr(logging, level.upper()), "%s", text)


def watch(home: Path, host: Host, *, now: Callable[[], int] = lambda: int(time.time() * 1000),
          sleep: Callable[[float], None] = time.sleep, checks: int | None = None) -> None:
    """The service: a check every 30 seconds, for ever (or ``checks`` times)."""
    state = load(home)
    log.info("watching the router every %d seconds: the Wi-Fi is restarted after %d minutes without it, "
             "the computer after %d (never during a net)%s", CHECK_S, BOUNCE_AFTER_MS // 60_000,
             REBOOT_AFTER_MS // 60_000, " (dry run: nothing is changed)" if getattr(host, "dry_run", False) else "")
    n = 0
    while checks is None or n < checks:
        n += 1
        gw = host.gateway()
        router = bool(gw) and host.ping(gw)
        seen = Seen(now=now(), router=router, gateway=gw, wifi_on=host.wifi_on(), status=_status(home))
        new, logs, act = decide(state, seen)
        _emit(logs)
        if act is not None:
            save(home, new)  # before a restart of the computer, so the next boot knows it happened
            ok = {"bounce": host.bounce, "wifi_on": host.turn_on, "reboot": host.reboot}[act.kind]()
            new, more = after(new, act, ok)
            _emit(more)
        if new != state:
            save(home, new)
        state = new
        sleep(CHECK_S)


# --- install ------------------------------------------------------------------------------------------

UNIT = """\
[Unit]
Description=Bring the Wi-Fi of the MeshCoreNet station {station} back when its router stops answering
Documentation=https://github.com/KD5DX/meshcore-net
After=NetworkManager.service

[Service]
User={user}
Environment=MESHCORENET_HOME={home}
ExecStart={bin_dir}/meshcorenet --home {home} wifi-watchdog
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
"""

SUDOERS = ("{user} ALL=(root) NOPASSWD: /usr/bin/nmcli radio wifi off, /usr/bin/nmcli radio wifi on, "
           "/bin/nmcli radio wifi off, /bin/nmcli radio wifi on, /usr/bin/systemctl reboot, /bin/systemctl reboot\n")

UNITS_DIR = Path("/etc/systemd/system")
SUDOERS_PATH = Path("/etc/sudoers.d/meshcorenet-wifi-watchdog")
UNIT_NAME = "meshcorenet-wifi-watchdog.service"


def unit_text(*, station: str, user: str, home: Path, bin_dir: str) -> str:
    return UNIT.format(station=station, user=user, home=home, bin_dir=bin_dir)


def install(unit: str, user: str, run: Callable[..., Any] = subprocess.run) -> list[list[str]]:
    """Write the unit and the sudo rule (checked by ``visudo`` first), then start the service.
    Needs root. Returns the commands it ran after the check."""
    (UNITS_DIR / UNIT_NAME).write_text(unit, encoding="utf-8")
    tmp = SUDOERS_PATH.with_name(SUDOERS_PATH.name + ".tmp")
    tmp.write_text(SUDOERS.format(user=user), encoding="utf-8")
    tmp.chmod(0o440)
    try:
        run(["visudo", "-cf", str(tmp)], check=True, stdout=subprocess.DEVNULL)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, SUDOERS_PATH)
    commands = [["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", UNIT_NAME]]
    for c in commands:
        run(c, check=True)
    return commands


def remove(run: Callable[..., Any] = subprocess.run) -> list[list[str]]:
    commands = [["systemctl", "disable", "--now", UNIT_NAME]]
    for c in commands:
        run(c, check=False)
    (UNITS_DIR / UNIT_NAME).unlink(missing_ok=True)
    SUDOERS_PATH.unlink(missing_ok=True)
    run(["systemctl", "daemon-reload"], check=False)
    return commands + [["systemctl", "daemon-reload"]]


def is_installed() -> bool:
    return (UNITS_DIR / UNIT_NAME).exists()
