"""Observer packets: extra listening posts for the net.

Observers are nodes (usually repeaters with an MQTT uplink, e.g. meshcoretomqtt, CoreScope,
or observer firmware builds) that publish every raw packet they hear. Feeding those packets
through ObserverDecoder turns each copy of a check-in into a Reception tagged with the
observer that heard it, so the map shows paths into several points, not just the bot's node.

The MQTT subscription itself is not wired up yet because topic and JSON layouts differ
between observer projects. Whatever the feed, call `decode()` with the packet's raw hex
plus the observer's id, SNR and RSSI, and put the result on the runner's event queue.
"""

from __future__ import annotations

import time
from hashlib import sha256

from .models import Node, Reception
from .radio import node_from_advert, reception_from_log


class ObserverDecoder:
    def __init__(self, channel_name: str, channel_secret: bytes):
        from meshcore.meshcore_parser import MeshcorePacketParser

        self.channel_name = channel_name
        self.parser = MeshcorePacketParser()
        self.parser.decrypt_channels = True
        self.parser.channels[0] = {
            "channel_idx": 0, "channel_name": channel_name, "channel_secret": channel_secret,
            "channel_hash": sha256(channel_secret).hexdigest()[:2],
        }

    async def decode(self, raw_hex: str, observer: str, snr: float | None = None, rssi: int | None = None,
                     received_at: float | None = None) -> Reception | Node | None:
        log_data = {"snr": snr, "rssi": rssi, "recv_time": received_at or time.time()}
        parsed = await self.parser.parsePacketPayload(bytes.fromhex(raw_hex), log_data)
        return reception_from_log(parsed, self.channel_name, observer=observer) or node_from_advert(parsed)
