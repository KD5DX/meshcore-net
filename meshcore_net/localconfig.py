"""The station's own settings: ``config.toml`` in the station's folder.

It holds only what the website cannot tell the station: how to reach the node, the club's
website, this station's id, and its credential. The schedule, wording, channel, tag and
operators all come from the website, so the same install serves any club.

The folder is ``~/.config/meshcorenet`` unless ``MESHCORENET_HOME`` (or ``--home``) says
otherwise. It also holds the station key, the store and the status file.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from .contract import STATION_ID
from .radio import TRANSPORTS, RadioSettings
from .site import check_site_url

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

HOME_ENV = "MESHCORENET_HOME"
CONFIG_FILE = "config.toml"
KEY_FILE = "station.key"
DB_FILE = "station.db"
STATUS_FILE = "status.json"
LOCK_FILE = "station.lock"
RESYNC_FILE = "resync-nodes"  # left by `meshcorenet resync-nodes`; the running station takes it away


class LocalConfigError(ValueError):
    pass


PANEL_PORT = 8765
PANEL_LISTEN = ("local", "lan")  # this computer only; or the home Wi-Fi too, with a PIN


@dataclass(frozen=True)
class PanelSettings:
    """``[panel]``: the station's own web page, for the screen of the computer it runs on.

    Off unless ``enabled = true``, so a station that does not want it opens no port. A
    ``[panel]`` that cannot be used turns the panel off with ``problem`` saying why, and the
    station runs without it: a typo here must never stop a net."""
    enabled: bool = False
    listen: str = "local"
    port: int = PANEL_PORT
    fullscreen: bool = True  # on this computer's screen: fill it (no window frame), or a window
    problem: str | None = None

    @property
    def on(self) -> bool:
        return self.enabled and self.problem is None

    @classmethod
    def parse(cls, raw: object) -> PanelSettings:
        if not isinstance(raw, dict):
            return cls(problem="[panel] is not a table")
        enabled, listen, port = raw.get("enabled", False), raw.get("listen", "local"), raw.get("port", PANEL_PORT)
        fullscreen = raw.get("fullscreen", True)
        problems = []
        if not isinstance(fullscreen, bool):
            problems.append(f"fullscreen = {fullscreen!r} is not true or false")
            fullscreen = True
        if not isinstance(enabled, bool):
            problems.append(f"enabled = {enabled!r} is not true or false")
            enabled = False
        if listen not in PANEL_LISTEN:
            problems.append(f"listen = {listen!r} is not \"local\" or \"lan\"")
        if not isinstance(listen, str):
            listen = "local"
        if type(port) is not int or not 1024 <= port <= 65535:
            problems.append(f"port = {port!r} is not a port from 1024 to 65535")
            port = PANEL_PORT
        return cls(enabled=enabled, listen=listen, port=port, fullscreen=fullscreen,
                   problem="; ".join(problems) or None)


def default_home() -> Path:
    return Path(os.environ.get(HOME_ENV) or Path.home() / ".config" / "meshcorenet").expanduser()


@dataclass(frozen=True)
class LocalConfig:
    home: Path
    station: str
    site: str
    radio: RadioSettings
    key_file: Path
    token_env: str = ""
    panel: PanelSettings = PanelSettings()

    @property
    def token(self) -> str | None:
        return os.environ.get(self.token_env) or None if self.token_env else None

    @property
    def db_file(self) -> Path:
        return self.home / DB_FILE

    @property
    def status_file(self) -> Path:
        return self.home / STATUS_FILE

    @property
    def lock_file(self) -> Path:
        return self.home / LOCK_FILE

    @classmethod
    def load(cls, home: Path | None = None) -> LocalConfig:
        home = Path(home or default_home()).expanduser()
        path = home / CONFIG_FILE
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise LocalConfigError(f"no station here ({path}): run `meshcorenet setup`") from None
        except tomllib.TOMLDecodeError as e:
            raise LocalConfigError(f"{path}: {e}") from None
        station = raw.get("station", "")
        if not isinstance(station, str) or not STATION_ID.fullmatch(station):
            raise LocalConfigError(f"{path}: station = {station!r} is not a station id "
                                   "(lowercase letters, digits and hyphens, e.g. kd5dx-1)")
        try:
            site = check_site_url(raw.get("site", ""))
        except ValueError as e:
            raise LocalConfigError(f"{path}: site: {e}") from None
        r = raw.get("radio", {})
        try:
            radio = RadioSettings(transport=r.get("transport", "usb"), port=str(r.get("port", "auto")),
                                  address=str(r.get("address", "")), pin=str(r.get("pin", "")),
                                  host=str(r.get("host", "")), tcp_port=int(r.get("tcp_port", 5000)))
        except (ValueError, TypeError) as e:
            raise LocalConfigError(f"{path}: [radio]: {e}") from None
        a = raw.get("auth", {})
        key_file = Path(str(a.get("key", KEY_FILE))).expanduser()
        return cls(home=home, station=station, site=site, radio=radio,
                   key_file=key_file if key_file.is_absolute() else home / key_file,
                   token_env=str(a.get("token_env", "")), panel=PanelSettings.parse(raw.get("panel", {})))


def render(station: str, site: str, radio: RadioSettings, token_env: str = "",
           panel: PanelSettings = PanelSettings()) -> str:
    """The text of ``config.toml``, with a comment on every line a volunteer might change."""
    q = json.dumps  # a JSON string is a valid TOML basic string
    return f"""# MeshCoreNet station settings. Made by `meshcorenet setup`; edit freely, then restart the station.
# The net itself (schedule, wording, channel, operators) comes from the club's website.

station = {q(station)}   # this station's id: its name in the website's Net Stations
site = {q(site)}   # the club's website (https; plain http only for localhost, for testing)

[radio]
transport = {q(radio.transport)}   # {", ".join(TRANSPORTS)}
port = {q(radio.port)}   # usb: the serial device, or "auto"
address = {q(radio.address)}   # ble: the node's name or address; empty finds the first MeshCore node
pin = {q(radio.pin)}   # ble: the pairing PIN, if the node asks for one
host = {q(radio.host)}   # tcp: the node's address
tcp_port = {int(radio.tcp_port)}

[auth]
key = {q(KEY_FILE)}   # the station's private key, in this folder. Never share it
token_env = {q(token_env)}   # the token method instead: the environment variable holding the token

[panel]
enabled = {"true" if panel.enabled else "false"}   # the station's own page, on this computer's screen: http://127.0.0.1:{panel.port}/
listen = {q(panel.listen)}   # local: this computer only; lan: the home Wi-Fi too, with a PIN (meshcorenet panel-pin)
port = {int(panel.port)}
fullscreen = {"true" if panel.fullscreen else "false"}   # fill this computer's screen; false: a window
"""
