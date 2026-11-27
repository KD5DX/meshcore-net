"""Running the station at boot: a systemd unit (Linux, e.g. Raspberry Pi OS).

The unit restarts the station whenever it stops, and starts it only after the network is up
and the clock is synchronised (``systemd-time-wait-sync``, which this enables), so the
station never opens a scheduled net on a wrong clock. Logs go to journald:
``journalctl -u meshcorenet -f``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

UNIT_NAME = "meshcorenet.service"
UNIT_PATH = Path("/etc/systemd/system") / UNIT_NAME

UNIT = """\
[Unit]
Description=MeshCoreNet station {station}
Documentation=https://github.com/KD5DX/meshcore-net
Wants=network-online.target time-sync.target
After=network-online.target time-sync.target

[Service]
Type=simple
User={user}
Environment=MESHCORENET_HOME={home}
Environment=PYTHONUNBUFFERED=1
# The token method only: put MESHCORENET_TOKEN=... in this file (readable by {user} only).
EnvironmentFile=-{home}/station.env
ExecStart={exe} run
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
"""


def unit_text(*, station: str, user: str, home: Path, exe: str) -> str:
    return UNIT.format(station=station, user=user, home=home, exe=exe)


def install(text: str) -> list[list[str]]:
    """Write the unit and start it. Needs root. Returns the commands it ran."""
    UNIT_PATH.write_text(text, encoding="utf-8")
    commands = [
        ["systemctl", "daemon-reload"],
        ["systemctl", "enable", "systemd-time-wait-sync.service"],
        ["systemctl", "enable", "--now", UNIT_NAME],
    ]
    for c in commands:
        subprocess.run(c, check=True)
    return commands


def can_install() -> str | None:
    """Why this computer cannot install the service here and now, or None if it can."""
    if not sys.platform.startswith("linux"):
        return "running at boot is set up for Linux (systemd) only; on this computer, run `meshcorenet run`"
    if not Path("/run/systemd/system").exists():
        return "this Linux does not run systemd"
    if os.geteuid() != 0:
        return "needs root"
    return None
