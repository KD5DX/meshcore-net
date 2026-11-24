"""Configuration: a TOML file mapped onto dataclasses with safe defaults."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field, fields
from pathlib import Path
from urllib.parse import urlparse

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

# A configured URL is somewhere the bot sends data, so only Discord's own hosts are accepted.
DISCORD_HOSTS = {"discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"}
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

DEFAULT_PREAMBLE = [
    "QST {net} is OPEN. Weekly mesh test + emcomm drill. Real emergency? Send REAL WORLD and this bot goes silent.",
    "Check in now: CALL NAME GRID (e.g. K1ABC Pat EM79ux). Add TFC if you have traffic. Check-ins open {checkin_minutes} min.",
]
DEFAULT_CLOSING = "{net} is CLOSED. {count} stations checked in, avg {avg_hops} hops. Thanks all, 73."


class ConfigError(Exception):
    pass


@dataclass
class RadioConfig:
    transport: str = "serial"  # serial | ble | tcp | sim
    port: str = "auto"  # serial device, or "auto" to pick the first USB serial port
    baud: int = 115200
    ble_address: str = ""  # empty = scan for a MeshCore device
    ble_pin: str = ""
    host: str = ""
    tcp_port: int = 4000
    channel_idx: int = 0  # slot on the bot's node that holds the net channel


@dataclass
class NetConfig:
    name: str = "Mesh Net"
    mode: str = "assist"  # assist: humans move the net along; auto: bot runs the timeline
    schedule_weekday: str = ""  # e.g. "tue"; empty = only open by command
    schedule_time: str = ""  # "HH:MM", local time
    schedule_grace_minutes: float = 10
    checkin_minutes: float = 15
    traffic_minutes: float = 10
    max_net_minutes: float = 60
    ack_batch_seconds: float = 60
    tx_gap_seconds: float = 4
    max_msg_len: int = 130
    preamble: list = field(default_factory=lambda: list(DEFAULT_PREAMBLE))
    closing: str = DEFAULT_CLOSING


@dataclass
class ControlConfig:
    operators: list = field(default_factory=list)  # public key prefixes (hex) allowed to command the bot
    standdown_words: list = field(default_factory=lambda: ["REAL WORLD", "EMERGENCY", "MAYDAY", "BOT STOP"])
    reply_unauthorized: bool = False


@dataclass
class StorageConfig:
    db_path: str = "netbot.db"
    report_dir: str = "reports"


@dataclass
class MapConfig:
    bot_lat: float | None = None  # override the bot node's advertised position
    bot_lon: float | None = None
    station_decimals: int = 2  # rounding for published member locations (2 ~= 1 km)
    repeater_decimals: int = 3
    regular_window: int = 4  # a "regular" checked into at least regular_min of the last regular_window nets
    regular_min: int = 2
    repeater_radius_km: float = 40  # map repeaters this close to the bot, plus any that carried traffic


@dataclass
class PublishConfig:
    public_url: str = ""  # URL where report_dir is served (for links in Discord/email)
    command: str = ""  # shell command run after reports are written, e.g. rsync to the club website
    live: bool = False  # keep report_dir/live.json + live.html current during nets (for the club website)
    live_interval_seconds: float = 30
    live_command: str = ""  # uploads live.json, e.g. scp "$NETBOT_LIVE_JSON" host:/var/www/net/
    live_url: str = ""  # or POST live.json to a web endpoint (e.g. an API route on the club site)
    live_token_env: str = "NETBOT_LIVE_TOKEN"  # bearer token for live_url, read from this environment variable


@dataclass
class DiscordConfig:
    webhook_url: str = ""
    username: str = "Mesh Net Bot"
    attach_map: bool = True  # attach the HTML map page when there is no public_url to link to


@dataclass
class EmailConfig:
    enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    starttls: bool = True
    username: str = ""
    password_env: str = "NETBOT_SMTP_PASSWORD"  # the password is read from this environment variable
    sender: str = ""
    to: list = field(default_factory=list)  # Winlink users: CALL@winlink.org
    subject: str = "{net} report {date}"


@dataclass
class GuiConfig:
    enabled: bool = False  # or pass --gui
    host: str = "127.0.0.1"  # "0.0.0.0" to reach it from a phone on your Wi-Fi (access code still required)
    port: int = 8765
    open_browser: bool = True


@dataclass
class SimConfig:
    center_lat: float = 39.10
    center_lon: float = -94.58
    seed: int = 7


@dataclass
class Config:
    radio: RadioConfig = field(default_factory=RadioConfig)
    net: NetConfig = field(default_factory=NetConfig)
    control: ControlConfig = field(default_factory=ControlConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    map: MapConfig = field(default_factory=MapConfig)
    publish: PublishConfig = field(default_factory=PublishConfig)
    discord: DiscordConfig = field(default_factory=DiscordConfig)
    email: EmailConfig = field(default_factory=EmailConfig)
    gui: GuiConfig = field(default_factory=GuiConfig)
    sim: SimConfig = field(default_factory=SimConfig)
    path: Path | None = None

    @property
    def smtp_password(self) -> str:
        return os.environ.get(self.email.password_env, "")

    @property
    def live_token(self) -> str:
        return os.environ.get(self.publish.live_token_env, "")


def _build(cls, data: dict, section: str):
    known = {f.name for f in fields(cls)}
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"[{section}]: unknown setting(s) {', '.join(sorted(unknown))}")
    return cls(**data)


def load_config(path: str | Path) -> Config:
    path = Path(path).expanduser()
    if not path.exists():
        raise ConfigError(f"{path} not found. Copy config.example.toml to config.toml and edit it.")
    with path.open("rb") as f:
        raw = tomllib.load(f)
    return config_from_dict(raw, base_dir=path.parent, path=path)


def config_from_dict(raw: dict, base_dir: Path | None = None, path: Path | None = None) -> Config:
    sections = {f.name: f.type for f in fields(Config) if f.name != "path"}
    unknown = set(raw) - set(sections)
    if unknown:
        raise ConfigError(f"unknown section(s) {', '.join(sorted(unknown))}")
    cfg = Config(path=path)
    for name in sections:
        if name in raw:
            current = getattr(cfg, name)
            setattr(cfg, name, _build(type(current), raw[name], name))
    if base_dir is not None:
        for attr in ("db_path", "report_dir"):
            p = Path(getattr(cfg.storage, attr)).expanduser()
            if not p.is_absolute():
                p = base_dir / p
            setattr(cfg.storage, attr, str(p))
    validate(cfg)
    return cfg


def validate(cfg: Config) -> None:
    if cfg.radio.transport not in ("serial", "ble", "tcp", "sim"):
        raise ConfigError("[radio] transport must be serial, ble, tcp or sim")
    if cfg.radio.transport == "tcp" and not cfg.radio.host:
        raise ConfigError("[radio] host is required for tcp")
    if cfg.net.mode not in ("assist", "auto"):
        raise ConfigError("[net] mode must be assist or auto")
    if bool(cfg.net.schedule_weekday) != bool(cfg.net.schedule_time):
        raise ConfigError("[net] set both schedule_weekday and schedule_time, or neither")
    if cfg.net.schedule_weekday and cfg.net.schedule_weekday[:3].lower() not in WEEKDAYS:
        raise ConfigError("[net] schedule_weekday must be mon..sun")
    if cfg.net.schedule_time and not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", cfg.net.schedule_time):
        raise ConfigError("[net] schedule_time must be HH:MM (24h)")
    if not 40 <= cfg.net.max_msg_len <= 150:
        raise ConfigError("[net] max_msg_len should be between 40 and 150")
    for op in cfg.control.operators:
        if not re.fullmatch(r"[0-9a-fA-F]{8,64}", str(op)):
            raise ConfigError(f"[control] operator key '{op}' must be 8-64 hex characters")
    hook = urlparse(cfg.discord.webhook_url) if cfg.discord.webhook_url else None
    if hook and (hook.scheme != "https" or hook.hostname not in DISCORD_HOSTS):
        raise ConfigError("[discord] webhook_url must be an https://discord.com/api/webhooks/... URL")
    live = urlparse(cfg.publish.live_url) if cfg.publish.live_url else None
    if live and not (live.scheme == "https" or (live.scheme == "http" and live.hostname in ("127.0.0.1", "localhost"))):
        raise ConfigError("[publish] live_url must be https:// (http only for localhost testing)")
    if cfg.email.enabled and not (cfg.email.smtp_host and cfg.email.sender and cfg.email.to):
        raise ConfigError("[email] enabled needs smtp_host, sender and at least one 'to' address")
