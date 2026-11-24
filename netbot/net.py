"""The net itself: a small state machine that turns messages and clock ticks into actions.

It never touches the radio. It returns actions (Say, Reply, Silence, NetClosed) that the
runner carries out, so the logic can be tested with a fake clock.

Safety rules:
  * Default off. The bot only opens a net when an operator arms it (each week) or opens it.
  * Anyone can make the bot go quiet (stand-down words on the channel); only operators,
    identified by public key over DM, can make it talk.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import Enum

from .config import WEEKDAYS, Config
from .models import LOCAL_KEYS, Action, ChannelMsg, DirectMsg, NetClosed, Reply, Say, Silence
from .parse import (chunk_items, clip, find_callsign, find_grid, find_standdown, has_traffic, key_matches,
                    parse_command)
from .store import Store

HELP = "Cmds: !arm !disarm !open !traffic !close !add CALL [note] !say TEXT !status !standdown"


class Phase(str, Enum):
    IDLE = "idle"
    CHECKIN = "checkin"
    TRAFFIC = "traffic"


def next_occurrence(weekday: str, hhmm: str, after: float) -> float:
    """Next local date/time matching weekday + HH:MM strictly after `after`."""
    now = datetime.fromtimestamp(after)
    hour, minute = (int(x) for x in hhmm.split(":"))
    days = (WEEKDAYS.index(weekday[:3].lower()) - now.weekday()) % 7
    cand = now.replace(hour=hour, minute=minute, second=0, microsecond=0) + timedelta(days=days)
    if cand.timestamp() <= after:
        cand += timedelta(days=7)
    return cand.timestamp()


class _SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"


class NetController:
    def __init__(self, cfg: Config, store: Store, bot_name: str = ""):  # bot_name may be set after connecting
        self.cfg = cfg
        self.store = store
        self.bot_name = bot_name
        self.phase = Phase.IDLE
        self.net_id: int | None = None
        self.armed_for: float | None = None
        self.opened_at: float | None = None
        self.phase_ends: float | None = None
        self.stations: dict[str, dict] = {}
        self.pending_acks: list[str] = []
        self.last_ack = 0.0

    # ---- helpers ------------------------------------------------------------------------
    @property
    def auto(self) -> bool:
        return self.cfg.net.mode == "auto"

    def _fmt(self, template: str, **extra) -> str:
        n = self.cfg.net
        values = _SafeDict(net=n.name, checkin_minutes=f"{n.checkin_minutes:g}",
                           traffic_minutes=f"{n.traffic_minutes:g}", count=len(self.stations), **extra)
        return clip(template.format_map(values), n.max_msg_len)

    def _say_list(self, prefix: str, items: list[str]) -> list[Action]:
        return [Say(t) for t in chunk_items(prefix, items, self.cfg.net.max_msg_len)]

    def _flush_acks(self, now: float) -> list[Action]:
        self.last_ack = now
        if not self.pending_acks:
            return []
        items, self.pending_acks = self.pending_acks, []
        return self._say_list("ACK:", items)

    def status_text(self, now: float) -> str:
        if self.phase == Phase.IDLE:
            if self.armed_for:
                when = datetime.fromtimestamp(self.armed_for).strftime("%a %m/%d %H:%M")
                return f"Idle, armed for {when}."
            return "Idle, not armed."
        mins = (now - (self.opened_at or now)) / 60
        tfc = sum(1 for s in self.stations.values() if s["traffic"])
        return f"Net {self.net_id} {self.phase.value}, {mins:.0f} min, {len(self.stations)} check-ins, {tfc} w/ TFC."

    # ---- operations ---------------------------------------------------------------------
    def arm(self, now: float) -> str:
        n = self.cfg.net
        if not n.schedule_weekday:
            return "No schedule configured; use !open to start a net."
        self.armed_for = next_occurrence(n.schedule_weekday, n.schedule_time, now)
        self.store.add_event(None, now, "armed", str(self.armed_for))
        return "Armed. Net opens " + datetime.fromtimestamp(self.armed_for).strftime("%a %m/%d %H:%M") + "."

    def open_net(self, now: float, opened_by: str) -> list[Action]:
        if self.phase != Phase.IDLE:
            return []
        self.net_id = self.store.open_net(self.cfg.net.name, self.cfg.net.mode, opened_by, now)
        self.phase = Phase.CHECKIN
        self.opened_at = now
        self.phase_ends = now + self.cfg.net.checkin_minutes * 60 if self.auto else None
        self.armed_for = None
        self.stations = {}
        self.pending_acks = []
        self.last_ack = now
        return [Say(self._fmt(line)) for line in self.cfg.net.preamble]

    def close_checkins(self, now: float) -> list[Action]:
        if self.phase != Phase.CHECKIN:
            return []
        actions = self._flush_acks(now)
        tfc = [s for s, v in self.stations.items() if v["traffic"]]
        count = len(self.stations)
        if tfc:
            actions += self._say_list(f"Check-ins closed, {count} stns. Traffic in this order:", tfc)
            actions.append(Say("Pass traffic when called. Late check-ins still welcome."))
        elif self.auto:
            actions.append(Say(f"Check-ins closed, {count} stns. No traffic listed."))
            return actions + self.close_net(now)
        else:
            actions.append(Say(f"Check-ins closed, {count} stns. Net control has the floor."))
        self.phase = Phase.TRAFFIC
        self.phase_ends = now + self.cfg.net.traffic_minutes * 60 if self.auto else None
        self.store.add_event(self.net_id, now, "phase", "traffic")
        return actions

    def close_net(self, now: float, status: str = "closed") -> list[Action]:
        if self.phase == Phase.IDLE or self.net_id is None:
            return []
        actions = self._flush_acks(now)
        hops = [c["hops"] for c in self.store.checkins(self.net_id) if c["hops"] is not None]
        avg = f"{sum(hops) / len(hops):.1f}" if hops else "n/a"
        actions.append(Say(self._fmt(self.cfg.net.closing, avg_hops=avg, max_hops=max(hops) if hops else "n/a",
                                     time=datetime.fromtimestamp(now).strftime("%H:%M"))))
        self.store.close_net(self.net_id, now, status)
        actions.append(NetClosed(self.net_id, status))
        self._reset()
        return actions

    def stand_down(self, now: float, reason: str) -> list[Action]:
        """Go silent immediately. Never transmits on the channel."""
        actions: list[Action] = [Silence()]
        self.store.add_event(self.net_id, now, "standdown", reason)
        if self.net_id is not None and self.phase != Phase.IDLE:
            self.store.close_net(self.net_id, now, "stood_down")
            actions.append(NetClosed(self.net_id, "stood_down"))
        self._reset()
        return actions

    def _reset(self) -> None:
        self.phase = Phase.IDLE
        self.net_id = None
        self.armed_for = None
        self.opened_at = None
        self.phase_ends = None
        self.pending_acks = []

    def add_relay_checkin(self, now: float, args: str, by: str) -> str:
        if self.phase == Phase.IDLE:
            return "No net open."
        if not args:
            return "Usage: !add CALL [note]"
        station = find_callsign(args.split()[0]) or args.split()[0]
        if station in self.stations:
            return f"{station} already checked in."
        self._record_checkin(now, station, node_name="", body=args, source="relay", note_by=by)
        return f"Logged {station} (relay)."

    def _record_checkin(self, now: float, station: str, node_name: str, body: str, *, hops=None, snr=None,
                        msg_hash=None, source="mesh", note_by="") -> None:
        late = self.phase == Phase.TRAFFIC
        tfc = has_traffic(body)
        self.stations[station] = {"traffic": tfc, "late": late}
        self.store.add_checkin(self.net_id, station, node_name, body, now, hops=hops, snr=snr, msg_hash=msg_hash,
                               late=late, traffic=tfc, source=source, grid=find_grid(body))
        if note_by:
            self.store.add_event(self.net_id, now, "relay_checkin", f"{station} by {note_by}")
        self.pending_acks.append(f"{station}(T)" if tfc else station)

    # ---- inputs -------------------------------------------------------------------------
    def on_channel(self, msg: ChannelMsg, now: float) -> list[Action]:
        if msg.channel_idx != self.cfg.radio.channel_idx:
            return []
        if self.bot_name and msg.sender == self.bot_name:
            return []
        word = find_standdown(msg.body, self.cfg.control.standdown_words)
        if word:
            return self.stand_down(now, f"'{word}' from {msg.sender or '?'} on channel")
        if self.phase == Phase.IDLE:
            return []  # outside a net we do not log channel chatter
        station = find_callsign(msg.sender, msg.body) or msg.sender or "unknown"
        if station not in self.stations:
            self._record_checkin(now, station, msg.sender, msg.body, hops=msg.hops, snr=msg.snr,
                                 msg_hash=msg.msg_hash)
        else:
            kind = "traffic" if self.phase == Phase.TRAFFIC else "comment"
            self.store.add_message(self.net_id, station, msg.body, now, kind)
        return []

    def on_dm(self, msg: DirectMsg, now: float) -> list[Action]:
        authorized = msg.key_prefix in LOCAL_KEYS or key_matches(msg.key_prefix, self.cfg.control.operators)
        if not authorized:
            self.store.add_event(self.net_id, now, "unauthorized_dm", f"{msg.key_prefix}: {msg.text[:80]}")
            return [Reply(msg.key_prefix, "Not authorized.")] if self.cfg.control.reply_unauthorized else []
        cmd, args = parse_command(msg.text)
        self.store.add_event(self.net_id, now, "command", f"{msg.key_prefix}: {cmd} {args}".strip())
        reply = lambda text: Reply(msg.key_prefix, clip(text, self.cfg.net.max_msg_len))  # noqa: E731

        if cmd in ("standdown", "stop", "qrt"):
            return self.stand_down(now, f"!{cmd} from {msg.key_prefix}") + [reply("Stood down. Silent until next command.")]
        if cmd == "arm":
            return [reply(self.arm(now))]
        if cmd == "disarm":
            self.armed_for = None
            return [reply("Disarmed.")]
        if cmd in ("open", "start", "startnet"):
            if self.phase != Phase.IDLE:
                return [reply(f"Net {self.net_id} already open.")]
            return self.open_net(now, msg.key_prefix) + [reply("Net open.")]
        if cmd in ("traffic", "next"):
            if self.phase != Phase.CHECKIN:
                return [reply("Not taking check-ins right now.")]
            return self.close_checkins(now) + [reply("Check-ins closed.")]
        if cmd in ("close", "end"):
            if self.phase == Phase.IDLE:
                return [reply("No net open.")]
            return self.close_net(now) + [reply("Net closed. Report is being generated.")]
        if cmd == "add":
            return [reply(self.add_relay_checkin(now, args, msg.key_prefix))]
        if cmd == "status":
            return [reply(self.status_text(now))]
        if cmd == "say":
            if not args:
                return [reply("Usage: !say TEXT")]
            return [Say(clip(args, self.cfg.net.max_msg_len)), reply("Sent to channel.")]
        return [reply(HELP)]

    def tick(self, now: float) -> list[Action]:
        if self.phase == Phase.IDLE:
            if self.armed_for and now >= self.armed_for:
                late_by = now - self.armed_for
                if late_by <= self.cfg.net.schedule_grace_minutes * 60:
                    return self.open_net(now, "schedule")
                self.store.add_event(None, now, "missed_schedule", f"{late_by / 60:.0f} min late; disarmed")
                self.armed_for = None
            return []

        actions: list[Action] = []
        if self.pending_acks and now - self.last_ack >= self.cfg.net.ack_batch_seconds:
            actions += self._flush_acks(now)
        if self.opened_at is not None and now - self.opened_at >= self.cfg.net.max_net_minutes * 60:
            self.store.add_event(self.net_id, now, "timeout", "max_net_minutes reached")
            return actions + self.close_net(now, "timeout")
        if self.phase_ends is not None and now >= self.phase_ends:
            if self.phase == Phase.CHECKIN:
                actions += self.close_checkins(now)
            else:
                actions += self.close_net(now)
        return actions
