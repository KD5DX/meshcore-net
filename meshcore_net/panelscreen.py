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
"""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

DESKTOP_NAME = "meshcorenet-panel.desktop"
SCRIPT_NAME = "panel-screen"
PROFILE_DIR = "meshcorenet-panel-browser"
WAIT_ENV = "MESHCORENET_PANEL_WAIT_S"
WAIT_S = 600


def config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def desktop_path() -> Path:
    return config_home() / "autostart" / DESKTOP_NAME


def profile_path() -> Path:
    return config_home() / PROFILE_DIR


def script_text(port: int, python: str = sys.executable, profile: Path | None = None) -> str:
    url = f"http://127.0.0.1:{port}/"
    return f"""#!/bin/sh
# Made by `meshcorenet install-panel`: opens the station's panel on this computer's screen.
# Run `meshcorenet install-panel` again rather than editing this.
url={shlex.quote(url)}
profile={shlex.quote(str(profile or profile_path()))}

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
    --noerrdialogs --hide-crash-restore-bubble --start-maximized --app="$url"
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


def install(home: Path, port: int) -> tuple[Path, Path]:
    """Write the script (executable) and the autostart entry; returns both paths."""
    script = Path(home) / SCRIPT_NAME
    _write(script, script_text(port), 0o755)
    desktop = desktop_path()
    desktop.parent.mkdir(parents=True, exist_ok=True)
    _write(desktop, desktop_text(script), 0o644)
    return script, desktop


def remove(home: Path) -> list[Path]:
    gone = []
    for path in (Path(home) / SCRIPT_NAME, desktop_path()):
        if path.exists():
            path.unlink()
            gone.append(path)
    return gone


def _write(path: Path, text: str, mode: int) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
