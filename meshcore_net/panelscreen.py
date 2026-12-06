"""``meshcorenet install-panel``: open the station's panel on this computer's screen at login.

It writes two files:

- ``~/.config/autostart/meshcorenet-panel.desktop``, which the desktop runs when it starts
  (on Raspberry Pi OS's labwc desktop, through ``lxsession-xdg-autostart``);
- ``panel-screen`` in the station's folder, the script that entry runs. It
  - waits for the panel to answer, since the desktop comes up before the station, which waits
    for the clock;
  - tells the panel's own browser profile it closed cleanly, so a power cut never leaves a
    "Restore pages?" question on a screen with no keyboard;
  - opens Chromium (``chromium`` or ``chromium-browser``) as an app window, maximized, with a
    profile of its own: the panel's tab, signed-in state and chosen callsign never mix with
    anyone's browsing;
  - on Wayland adds ``--ozone-platform=wayland`` (started from outside the session, Chromium
    tried X11 and exited). No input-method flag: on the Pi's labwc desktop, Chromium 156 brings
    up the on-screen keyboard (squeekboard) for the Say box without one, tested both ways.

``meshcorenet install-panel --remove`` takes both away; ``--print`` shows them.

**Full screen** (``[panel] fullscreen``, on unless set to false): the window opens with
``--start-fullscreen``, which on the Pi's labwc desktop fills the screen with no frame and no
taskbar, and stays so when the page reloads. That is how an upgrade reaches the screen: the page
reloads itself when the station's version changes (panel.js), so it loads the new code and stays
full screen, with nothing to relaunch. The page is opened as ``/?screen=1``, so it knows it is on
the station's own screen: there its corner button closes the panel (``window.close()``, which an
``--app`` window with one page allows), since a touchscreen has no key to leave full screen. The
same script is also in the desktop's menu (*MeshCoreNet panel*), to open it again. It never opens
a second window; with ``--replace`` it closes the open one first (``install-panel --open``).
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

DESKTOP_NAME = "meshcorenet-panel.desktop"  # the autostart entry, and the menu entry
SCRIPT_NAME = "panel-screen"
PROFILE_DIR = "meshcorenet-panel-browser"
WAIT_ENV = "MESHCORENET_PANEL_WAIT_S"
WAIT_S = 600


def config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def desktop_path() -> Path:
    return config_home() / "autostart" / DESKTOP_NAME


def menu_path() -> Path:
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return data / "applications" / DESKTOP_NAME


def profile_path() -> Path:
    return config_home() / PROFILE_DIR


def script_text(port: int, python: str = sys.executable, profile: Path | None = None, fullscreen: bool = True) -> str:
    url = f"http://127.0.0.1:{port}/"
    size = "--start-fullscreen" if fullscreen else "--start-maximized"
    return f"""#!/bin/sh
# Made by `meshcorenet install-panel`: opens the station's panel on this computer's screen.
# Run `meshcorenet install-panel` again rather than editing this.
# --replace: close the panel's window first, if it is open; else an open window is left alone.
url={shlex.quote(url)}
profile={shlex.quote(str(profile or profile_path()))}

if pgrep -f -- "--user-data-dir=$profile" >/dev/null 2>&1; then
    if [ "${{1:-}}" != "--replace" ]; then
        echo "meshcorenet panel-screen: the panel is already open"
        exit 0
    fi
    pkill -f -- "--user-data-dir=$profile"
    i=0
    while pgrep -f -- "--user-data-dir=$profile" >/dev/null 2>&1 && [ $i -lt 50 ]; do sleep 0.2; i=$((i+1)); done
fi

# Wait for the panel (the desktop starts before the station, which waits for the clock), and
# tell the panel's browser profile it closed cleanly: no "Restore pages?" after a power cut.
{shlex.quote(python)} - "$url" "$profile" <<'PY'
import json, os, sys, time, urllib.request
url, profile = sys.argv[1], sys.argv[2]
for _ in range(int(os.environ.get("{WAIT_ENV}", "{WAIT_S}"))):
    try:
        urllib.request.urlopen(url, timeout=2).close()
        break
    except Exception:
        time.sleep(1)
prefs = os.path.join(profile, "Default", "Preferences")
try:
    with open(prefs, encoding="utf-8") as f:
        p = json.load(f)
    p.setdefault("profile", {{}}).update(exited_cleanly=True, exit_type="Normal")
    with open(prefs, "w", encoding="utf-8") as f:
        json.dump(p, f)
except (OSError, ValueError):
    pass
PY

browser=$(command -v chromium || command -v chromium-browser)
if [ -z "$browser" ]; then
    echo "meshcorenet panel-screen: no chromium or chromium-browser on this computer" >&2
    exit 1
fi
set -- --user-data-dir="$profile" --no-first-run --no-default-browser-check --password-store=basic \\
    --noerrdialogs --hide-crash-restore-bubble {size} --app="${{url}}?screen=1"
if [ -n "$WAYLAND_DISPLAY" ]; then
    set -- --ozone-platform=wayland "$@"
fi
exec "$browser" "$@"
"""


def desktop_text(script: Path) -> str:
    return f"""[Desktop Entry]
Type=Application
Name=MeshCoreNet panel
Comment=The station's panel on this screen (made by meshcorenet install-panel)
Exec={script}
Terminal=false
X-GNOME-Autostart-enabled=true
"""


def menu_text(script: Path) -> str:
    return f"""[Desktop Entry]
Type=Application
Name=MeshCoreNet panel
Comment=Open the station's panel on this screen again (made by meshcorenet install-panel)
Exec={script}
Terminal=false
Categories=Utility;
"""


def install(home: Path, port: int, fullscreen: bool = True) -> tuple[Path, Path, Path, bool]:
    """Write the script (executable), the autostart entry and the menu entry. Returns their
    paths, and whether the script is new or changed (an open window still runs the old one)."""
    script = Path(home) / SCRIPT_NAME
    text = script_text(port, fullscreen=fullscreen)
    try:
        changed = script.read_text(encoding="utf-8") != text
    except OSError:
        changed = True
    _write(script, text, 0o755)
    entries = []
    for path, body in ((desktop_path(), desktop_text(script)), (menu_path(), menu_text(script))):
        path.parent.mkdir(parents=True, exist_ok=True)
        _write(path, body, 0o644)
        entries.append(path)
    return script, entries[0], entries[1], changed


def is_open(profile: Path | None = None) -> bool:
    """Whether the panel's own browser (its profile) is running on this computer."""
    found = subprocess.run(["pgrep", "-f", "--", f"--user-data-dir={profile or profile_path()}"],
                           capture_output=True)
    return found.returncode == 0


def session_env() -> dict[str, str]:
    """What a program needs to open a window on this computer's desktop, also from a system
    service (the upgrader), which has none of it: the user's runtime folder and Wayland socket."""
    env = dict(os.environ)
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    env["XDG_RUNTIME_DIR"] = runtime
    if "WAYLAND_DISPLAY" not in env:
        sockets = sorted(p.name for p in Path(runtime).glob("wayland-[0-9]*") if not p.name.endswith(".lock"))
        if sockets:
            env["WAYLAND_DISPLAY"] = sockets[0]
    return env


def open_window(home: Path) -> list[str]:
    """Open the panel's window now, closing the one that is open: outside the caller's own
    process group and, where systemd runs the user's session, in it (``systemd-run --user``), so
    that it outlives a oneshot service like the upgrader, whose leftover processes systemd ends."""
    script = Path(home) / SCRIPT_NAME
    env = session_env()
    if shutil.which("systemd-run") and Path(env["XDG_RUNTIME_DIR"], "systemd").exists():
        command = ["systemd-run", "--user", "--collect", "--quiet",
                   f"--setenv=XDG_RUNTIME_DIR={env['XDG_RUNTIME_DIR']}"]
        if env.get("WAYLAND_DISPLAY"):
            command.append(f"--setenv=WAYLAND_DISPLAY={env['WAYLAND_DISPLAY']}")
        command += [str(script), "--replace"]
        subprocess.run(command, env=env, check=True)
        return command
    command = [str(script), "--replace"]
    subprocess.Popen(command, env=env, start_new_session=True, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
    return command


def remove(home: Path) -> list[Path]:
    gone = []
    for path in (Path(home) / SCRIPT_NAME, desktop_path(), menu_path()):
        if path.exists():
            path.unlink()
            gone.append(path)
    return gone


def _write(path: Path, text: str, mode: int) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
