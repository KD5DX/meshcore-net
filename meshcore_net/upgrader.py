"""The upgrader: the station upgrades itself to the latest MeshCoreNet release, under the club's rule.

The operator's rule (2026-12-05): no upgrade during a net; say on the channel 60 seconds ahead;
no net starts while it runs; say when it is done. The station's side of it is ``upgrade.py``
and the engine's hold. This module is the other side.

**The script** (``install-upgrader`` writes it into the station folder as ``upgrader``) is bash,
outside the uv tool's environment, because an upgrade replaces the Python program the station
runs from. Each step it cannot do in bash it asks of ``meshcorenet upgrader <step>``:

1. ``check``: is there a newer release, and may it go on now? Exit 0 prints ``<to> <from>``;
   10 means nothing to do (up to date, or that release failed before); 11 means not now (a net
   is open or due within 30 minutes, the station is not running or its radio is down, or an
   upgrade is already under way); anything else is an error. Only the release GitHub marks
   *latest* is ever installed, so two waiting releases give one upgrade (the operator's U8).
2. ``hold countdown``: the station says it will upgrade in 60 seconds, and holds nets.
3. ``wait``: 60 seconds, watching ``status.json``. Exit 3 means the station cancelled the
   upgrade (an ARES activation, an emergency net, a scheduled net coming due).
4. ``hold installing``, then ``uv tool install --force git+…@<to>`` and a restart of the
   station.
5. ``verify``: within 3 minutes the new station must be running, its radio connected, the new
   version and the new release tag installed. Not ``doctor``: that also asks the website, and
   the station is built to run with the internet down, so an outage would roll back a good
   upgrade.
6. On failure, roll back: reinstall ``<from>``, restart, verify. The failed release is not tried
   again until a newer one is published.
7. ``record``: ``upgrade-last.json`` (the station says the result on the air), and the hold is
   lifted.

The installed release is known by its **tag** (``requested_revision`` in the install's
``direct_url.json``), not its package version: two tags on the same code (the operator's
v1-rc1 then v1.0) would otherwise look the same, and the Pi would reinstall every 15 minutes.

**Running it:** a systemd timer every 15 minutes, and a path unit that starts it as soon as an
operator asks (``!net upgrade`` or the panel touch ``upgrade-request``). ``install-upgrader``
writes the script and the units; ``--remove`` takes them away.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any

from .localconfig import STATUS_FILE
from .upgrade import HOLD_FILE, LAST_FILE, NET_MARGIN_MS, REQUEST_FILE, parse_hold, parse_last, read_hold

API = "https://api.github.com/repos/KD5DX/meshcore-net/releases/latest"
REPO = "git+https://github.com/KD5DX/meshcore-net"
API_ENV, REPO_ENV, RESTART_ENV = "MESHCORENET_UPGRADE_API", "MESHCORENET_UPGRADE_REPO", "MESHCORENET_UPGRADE_RESTART"
RESTART = "sudo -n systemctl restart meshcorenet"
FAILED_FILE = "upgrade-failed.json"
SCRIPT_NAME = "upgrader"
LOCK_FILE = "upgrade.lock"

# exit codes of ``meshcorenet upgrader <step>``
GO, ERROR, CANCELLED, NOTHING, NOT_NOW = 0, 1, 3, 10, 11

STATUS_FRESH_MS = 2 * 60_000  # status.json older than this: the station is not running
VERIFY_S = 180
COUNTDOWN_S = 60
FAILED_KEEP = 20
TAG_RE = re.compile(r"v(\d+)\.(\d+)\.(\d+)(?:-rc(\d+))?")
REF_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


def tag_key(tag: str | None) -> tuple[int, int, int, int, int] | None:
    """A release tag's place in line, or None for a tag this does not understand. ``v1.0.0-rc1``
    comes before ``v1.0.0`` (PEP 440's order for a release candidate)."""
    m = TAG_RE.fullmatch(tag or "")
    if not m:
        return None
    major, minor, patch, rc = m.groups()
    return int(major), int(minor), int(patch), 0 if rc else 1, int(rc or 0)


@dataclass(frozen=True)
class Installed:
    version: str  # the code's own ``__version__``, which is what the running station reports
    tag: str | None  # the release tag it was installed from, if any
    commit: str | None

    @property
    def ref(self) -> str | None:
        """What to reinstall it from: its tag, else its commit."""
        return self.tag or (self.commit[:12] if self.commit else None)

    def is_ref(self, ref: str) -> bool:
        return ref == self.tag or bool(self.commit and len(ref) >= 7 and self.commit.startswith(ref))


def installed() -> Installed:
    """This copy of MeshCoreNet: its code's version, and its install record."""
    from . import __version__

    dist = metadata.distribution("meshcore-net")
    try:
        direct = json.loads(dist.read_text("direct_url.json") or "null") or {}
    except ValueError:
        direct = {}
    vcs = direct.get("vcs_info") if isinstance(direct, dict) else None
    vcs = vcs if isinstance(vcs, dict) else {}
    tag = vcs.get("requested_revision")
    commit = vcs.get("commit_id")
    return Installed(__version__, tag if tag_key(tag) else None, commit if isinstance(commit, str) else None)


@dataclass(frozen=True)
class Release:
    tag: str
    prerelease: bool
    draft: bool


def latest_release(api: str, timeout: float = 20) -> Release:
    """The release GitHub marks latest (never a pre-release or a draft). A ``file://`` address
    is read as the same JSON, for testing."""
    req = urllib.request.Request(api, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": "MeshCoreNet-upgrader"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (https, or file:// in tests)
        body = json.loads(r.read().decode("utf-8"))
    tag = body.get("tag_name") if isinstance(body, dict) else None
    if not isinstance(tag, str) or not REF_RE.fullmatch(tag):
        raise ValueError(f"the release has no usable tag: {tag!r}")
    return Release(tag, bool(body.get("prerelease")), bool(body.get("draft")))


def _json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_json(path: Path, body: Any) -> None:
    """Whole or not at all: the station reads these files every second."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(body, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def failed_tags(home: Path) -> list[str]:
    body = _json(home / FAILED_FILE)
    return [t for t in body if isinstance(t, str)] if isinstance(body, list) else []


def gate(status: Any, now_ms: int) -> str | None:
    """Why the station may not be upgraded now, from its ``status.json``, or None."""
    if not isinstance(status, dict):
        return "the station is not running (no status.json)"
    updated = status.get("updated_at")
    if status.get("stopped_at") or not isinstance(updated, int) or now_ms - updated > STATUS_FRESH_MS:
        return "the station is not running"
    if status.get("net"):
        return "a net is open"
    nxt = status.get("next") or {}
    opens = nxt.get("opens_at") if isinstance(nxt, dict) else None
    if isinstance(opens, int) and opens - NET_MARGIN_MS <= now_ms:
        return f"{nxt.get('title') or 'a net'} opens within {NET_MARGIN_MS // 60_000} minutes"
    radio = status.get("radio") or {}
    if not (isinstance(radio, dict) and radio.get("connected")):
        return "the radio is not connected"
    return None


def check(home: Path, now_ms: int, api: str, mine: Installed) -> tuple[int, str]:
    """Step 1 and 2: ``(GO, "<to> <from>")``, or why not."""
    if mine.ref is None:
        return ERROR, ("this copy of MeshCoreNet was not installed from GitHub, so there is nothing to roll back to; "
                       "install a release with:\n  uv tool install --force "
                       "git+https://github.com/KD5DX/meshcore-net@<tag>")
    try:
        latest = latest_release(api)
    except Exception as e:  # noqa: BLE001  (an outage or a bad answer: try again at the next check)
        return ERROR, f"could not ask for the latest release: {e}"
    if latest.prerelease or latest.draft or tag_key(latest.tag) is None:
        return NOTHING, f"the latest release ({latest.tag}) is not one this installs"
    if latest.tag in failed_tags(home):
        return NOTHING, f"{latest.tag} failed here before; waiting for a newer release"
    if mine.tag is not None and tag_key(mine.tag) >= tag_key(latest.tag):
        return NOTHING, f"up to date ({mine.tag})"
    hold = read_hold(home)
    # The hold file, not the station's echo of it in status.json, which lags the file by up to a
    # tick: a check just after an upgrade would see the lifted hold still "installing".
    why = ("an upgrade is already under way" if hold is not None and now_ms < hold.ends_at()
           else gate(_json(home / STATUS_FILE), now_ms))
    if why:
        return NOT_NOW, f"{latest.tag} is waiting: not now, {why}"
    return GO, f"{latest.tag} {mine.ref}"


def write_hold(home: Path, hid: str, to: str, came_from: str, phase: str, now_ms: int) -> None:
    """The hold the station obeys (upgrade.py). Each phase starts its own 10 minutes."""
    body = {"id": hid, "to": to, "from": came_from, "phase": phase, "started_at": now_ms,
            "expires_at": now_ms + 10 * 60_000}
    if parse_hold(body) is None:
        raise ValueError(f"not a hold: {body}")
    _write_json(home / HOLD_FILE, body)


def clear_hold(home: Path) -> None:
    try:
        (home / HOLD_FILE).unlink()
    except FileNotFoundError:
        pass


def _hold_seen(home: Path, hid: str) -> dict | None:
    status = _json(home / STATUS_FILE)
    upgrade = status.get("upgrade") if isinstance(status, dict) else None
    hold = upgrade.get("hold") if isinstance(upgrade, dict) else None
    return hold if isinstance(hold, dict) and hold.get("id") == hid else None


def wait_countdown(home: Path, hid: str, seconds: int, now: Callable[[], float] = time.time,
                   sleep: Callable[[float], None] = time.sleep) -> tuple[int, str]:
    """Step 3: the countdown, watching what the station made of the hold."""
    end, seen = now() + seconds, False
    while True:
        hold = _hold_seen(home, hid)
        if hold is not None:
            seen = True
            if hold.get("state") == "cancelled":
                return CANCELLED, hold.get("reason") or "the station cancelled it"
            if hold.get("state") == "expired":
                return CANCELLED, "the hold ran out before the install"
        if now() >= end:
            return GO, ("the countdown is over" if seen
                        else "the countdown is over, but the station never showed the hold")
        sleep(1)


def verify(home: Path, ref: str, since_ms: int, mine: Callable[[], Installed], timeout_s: int = VERIFY_S,
           now: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep) -> tuple[int, str]:
    """Step 5: the station restarted since ``since_ms`` runs ``ref``, with its radio connected."""
    end, why = now() + timeout_s, "no status yet"
    while True:
        inst = mine()
        status = _json(home / STATUS_FILE)
        ms = int(now() * 1000)
        if not inst.is_ref(ref):
            why = f"{ref} is not what is installed ({inst.ref})"
        elif not isinstance(status, dict) or not isinstance(status.get("started_at"), int):
            why = "no status from the station"
        elif status["started_at"] < since_ms:
            why = "the station has not restarted"
        elif status.get("stopped_at") or not isinstance(status.get("updated_at"), int) \
                or ms - status["updated_at"] > STATUS_FRESH_MS:
            why = "the station is not running"
        elif status.get("version") != inst.version:
            why = f"the station runs {status.get('version')}, not {inst.version}"
        elif not (status.get("radio") or {}).get("connected"):
            why = "the radio is not connected"
        else:
            return GO, f"running {ref} ({inst.version}), radio connected"
        if now() >= end:
            return ERROR, why
        sleep(2)


def record(home: Path, hid: str, came_from: str, to: str, result: str, reason: str, now_ms: int) -> None:
    """Step 7: the result (which the station says on the air), the failed list, and the hold lifted.
    The hold goes first: the station says the result only once the hold has lifted."""
    clear_hold(home)
    if result == "rolled-back":
        failed = [t for t in failed_tags(home) if t != to] + [to]
        _write_json(home / FAILED_FILE, failed[-FAILED_KEEP:])
    body = {"id": hid, "from": came_from, "to": to, "result": result, "at": now_ms}
    if reason:
        body["reason"] = reason[:200]
    if parse_last(body) is None:
        raise ValueError(f"not a result: {body}")
    _write_json(home / LAST_FILE, body)


# ---- the script and the units ------------------------------------------------------------------

SCRIPT = r"""#!/bin/bash
# Made by `meshcorenet install-upgrader`: upgrades this station to the latest MeshCoreNet release,
# under the club's rule: never during a net; said on the channel 60 seconds ahead; no net opens
# while it runs; said again when it is done; rolled back if the new version does not come up.
# Run `meshcorenet install-upgrader` again rather than editing this.
set -u
export PATH="{bin}:/usr/local/bin:/usr/bin:/bin"
home="{home}"
repo="${{MESHCORENET_UPGRADE_REPO:-{repo}}}"
restart="${{MESHCORENET_UPGRADE_RESTART:-{restart}}}"
mcn() {{ meshcorenet --home "$home" "$@"; }}
now_ms() {{ echo $(( $(date +%s) * 1000 )); }}

exec 9>"$home/{lock}"
if ! flock -n 9; then echo "an upgrade is already running"; exit 0; fi

plan=$(mcn upgrader check 2>&1)
code=$?
case $code in
  0) ;;
  10|11) echo "$plan"; exit 0 ;;
  *) echo "the check failed: $plan" >&2; exit 1 ;;
esac
read -r to from <<<"$plan"
id="$(date +%s)-$to"
echo "upgrading from $from to $to ($id)"

mcn upgrader hold countdown --id "$id" --to "$to" --from "$from" || exit 1
if ! why=$(mcn upgrader wait --id "$id" --seconds {countdown}); then
  echo "cancelled: $why"
  mcn upgrader record --id "$id" --from "$from" --to "$to" --result cancelled --reason "$why" \
    || rm -f "$home/{hold}"
  exit 0
fi

install() {{ uv tool install --force "$repo@$1"; }}
mcn upgrader hold installing --id "$id" --to "$to" --from "$from" || exit 1
since=$(( $(now_ms) - 1000 ))
result=ok
reason=""
if ! install "$to"; then
  reason="the install failed"
elif ! sh -c "$restart"; then
  reason="the station did not restart"
elif ! out=$(mcn upgrader verify --ref "$to" --since "$since" 2>&1); then
  reason="${{out:-the new version did not come up}}"
fi
if [ -n "$reason" ]; then
  echo "the upgrade to $to failed ($reason); going back to $from" >&2
  result=rolled-back
  mcn upgrader hold installing --id "$id" --to "$to" --from "$from" || true
  since=$(( $(now_ms) - 1000 ))
  install "$from" && sh -c "$restart" && mcn upgrader verify --ref "$from" --since "$since" \
    || echo "going back to $from did not bring the station up either: look at journalctl -u meshcorenet" >&2
fi
# The panel's launcher, written again for this version; an open panel window that runs an older
# launcher is opened again (full screen). Otherwise the page reloads itself on the new version.
if [ -e "{autostart}" ]; then mcn install-panel --open-if-changed || true; fi
mcn upgrader record --id "$id" --from "$from" --to "$to" --result "$result" --reason "$reason" \
  || rm -f "$home/{hold}"
echo "done: $result"
"""

SERVICE = """\
[Unit]
Description=Upgrade the MeshCoreNet station {station} to the latest release, under the club's rule
Documentation=https://github.com/KD5DX/meshcore-net
Wants=network-online.target
After=network-online.target meshcorenet.service

[Service]
Type=oneshot
User={user}
Environment=MESHCORENET_HOME={home}
ExecStart={home}/{script}
TimeoutStartSec=25min
"""

TIMER = """\
[Unit]
Description=Look for a new MeshCoreNet release every 15 minutes

[Timer]
OnCalendar=*:0/15
Persistent=true
RandomizedDelaySec=60

[Install]
WantedBy=timers.target
"""

PATH_UNIT = """\
[Unit]
Description=Upgrade MeshCoreNet as soon as an operator asks (!net upgrade, or the panel)

[Path]
PathChanged={home}/{request}
Unit=meshcorenet-upgrade.service

[Install]
WantedBy=multi-user.target
"""

SUDOERS = "{user} ALL=(root) NOPASSWD: /usr/bin/systemctl restart meshcorenet, /bin/systemctl restart meshcorenet\n"

UNITS_DIR = Path("/etc/systemd/system")
SUDOERS_PATH = Path("/etc/sudoers.d/meshcorenet-upgrade")
SERVICE_NAME = "meshcorenet-upgrade.service"
TIMER_NAME = "meshcorenet-upgrade.timer"
PATH_NAME = "meshcorenet-upgrade.path"


def script_text(*, home: Path, bin_dir: Path, autostart: Path, repo: str = REPO, restart: str = RESTART) -> str:
    return SCRIPT.format(bin=bin_dir, home=home, repo=repo, restart=restart, lock=LOCK_FILE, hold=HOLD_FILE,
                         countdown=COUNTDOWN_S, autostart=autostart)


def unit_texts(*, station: str, user: str, home: Path) -> dict[str, str]:
    return {SERVICE_NAME: SERVICE.format(station=station, user=user, home=home, script=SCRIPT_NAME),
            TIMER_NAME: TIMER,
            PATH_NAME: PATH_UNIT.format(home=home, request=REQUEST_FILE)}


def write_script(home: Path, text: str, user: str | None = None) -> Path:
    path = home / SCRIPT_NAME
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    if user and os.geteuid() == 0:
        import shutil
        shutil.chown(path, user)
    return path


def install(units: dict[str, str], user: str) -> list[list[str]]:
    """Write the units and the sudo rule (only ``systemctl restart meshcorenet``), then start
    the timer and the path unit. Needs root. Returns the commands it ran."""
    for name, text in units.items():
        (UNITS_DIR / name).write_text(text, encoding="utf-8")
    tmp = SUDOERS_PATH.with_name(SUDOERS_PATH.name + ".tmp")
    tmp.write_text(SUDOERS.format(user=user), encoding="utf-8")
    tmp.chmod(0o440)
    subprocess.run(["visudo", "-cf", str(tmp)], check=True, stdout=subprocess.DEVNULL)
    os.replace(tmp, SUDOERS_PATH)
    commands = [["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", TIMER_NAME, PATH_NAME]]
    for c in commands:
        subprocess.run(c, check=True)
    return commands


def remove() -> list[list[str]]:
    commands = [["systemctl", "disable", "--now", TIMER_NAME, PATH_NAME]]
    for c in commands:
        subprocess.run(c, check=False)
    for name in (SERVICE_NAME, TIMER_NAME, PATH_NAME):
        (UNITS_DIR / name).unlink(missing_ok=True)
    SUDOERS_PATH.unlink(missing_ok=True)
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    return commands + [["systemctl", "daemon-reload"]]


def is_installed() -> bool:
    return (UNITS_DIR / TIMER_NAME).exists()


def describe_last(home: Path) -> str | None:
    """``v1.0.0-rc1 to v1.0.0: ok, Sat 12-05 17:20`` for ``status``."""
    last = parse_last(_json(home / LAST_FILE))
    if last is None:
        return None
    when = time.strftime("%a %Y-%m-%d %H:%M", time.localtime(last.at / 1000))
    return f"{last.came_from} to {last.to}: {last.result}, {when}"


def main_step(step: str, args: Any, home: Path) -> int:
    """``meshcorenet upgrader <step>``: one step for the script, its answer on stdout."""
    now_ms = int(time.time() * 1000)
    if step == "check":
        code, text = check(home, now_ms, os.environ.get(API_ENV) or API, installed())
    elif step == "hold":
        if args.phase == "clear":
            clear_hold(home)
            code, text = GO, "the hold is lifted"
        else:
            write_hold(home, args.id, args.to, args.came_from, args.phase, now_ms)
            code, text = GO, f"{args.phase}: holding nets for the upgrade to {args.to}"
    elif step == "wait":
        code, text = wait_countdown(home, args.id, args.seconds)
    elif step == "verify":
        code, text = verify(home, args.ref, args.since, installed, timeout_s=args.timeout)
    elif step == "record":
        record(home, args.id, args.came_from, args.to, args.result, args.reason or "", now_ms)
        code, text = GO, f"recorded: {args.result}"
    else:
        raise ValueError(step)
    print(text, file=sys.stdout if code in (GO, NOTHING, NOT_NOW, CANCELLED) else sys.stderr)
    return code

