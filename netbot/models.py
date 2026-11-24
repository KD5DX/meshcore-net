"""Plain data types passed between the radio, the net controller and the store."""

from __future__ import annotations

from dataclasses import dataclass, field

# MeshCore advert types
NODE_COMPANION = 1
NODE_REPEATER = 2
NODE_ROOM = 3
NODE_SENSOR = 4
NODE_TYPE_NAMES = {NODE_COMPANION: "companion", NODE_REPEATER: "repeater", NODE_ROOM: "room", NODE_SENSOR: "sensor"}

# Commands typed in the bot's own terminal or web panel arrive as DirectMsg from these
# pseudo-keys. They are local to the machine running the bot, so they are trusted.
CONSOLE_KEY = "console"
GUI_KEY = "gui"
LOCAL_KEYS = (CONSOLE_KEY, GUI_KEY)


# ---- inbound events (radio -> runner) ------------------------------------------------


@dataclass
class ChannelMsg:
    """A message on a group channel. The sender name is just text: it is not authenticated."""

    channel_idx: int
    sender: str
    body: str
    received_at: float
    hops: int | None = None  # repeaters the packet passed through (0 = heard directly)
    snr: float | None = None  # SNR of the last hop into our node
    msg_hash: int | None = None  # links this message to Reception records


@dataclass
class DirectMsg:
    """A direct message. key_prefix identifies the sender cryptographically."""

    key_prefix: str  # 12 hex chars (6 bytes) of the sender's public key
    text: str
    received_at: float
    hops: int | None = None
    snr: float | None = None


@dataclass
class Reception:
    """One copy of a channel packet heard by one observer (our node, or an MQTT observer).

    Flood packets record every repeater they pass through, so the same message heard
    several times gives several paths: that redundancy is a good health signal.
    """

    msg_hash: int
    sender: str
    received_at: float
    path: list[str]  # repeater hash prefixes (hex) in the order the packet travelled
    observer: str = "local"  # "local" = the bot's own radio, else the observer's key/id
    snr: float | None = None  # last hop into the observer
    rssi: int | None = None


@dataclass
class RadioStatus:
    """The link to the bot's own node changed (e.g. a phone took the node over)."""

    connected: bool
    detail: str = ""
    gave_up: bool = False  # the library stopped retrying; the runner takes over


@dataclass
class Node:
    public_key: str
    name: str
    type: int
    lat: float | None = None
    lon: float | None = None
    last_seen: float | None = None


# ---- outbound actions (net controller -> runner) -------------------------------------


@dataclass
class Say:
    """Post on the net channel."""

    text: str


@dataclass
class Reply:
    """Send a direct message."""

    key_prefix: str
    text: str


@dataclass
class Silence:
    """Drop anything still waiting to be transmitted."""


@dataclass
class NetClosed:
    net_id: int
    status: str  # "closed", "timeout", "stood_down"


Action = Say | Reply | Silence | NetClosed
Event = ChannelMsg | DirectMsg | Reception | Node | RadioStatus


@dataclass
class SelfInfo:
    name: str = ""
    public_key: str = ""
    lat: float | None = None
    lon: float | None = None
    extra: dict = field(default_factory=dict)
