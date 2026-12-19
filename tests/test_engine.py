"""The net engine against the Phase 3 DONE list (mcarc docs/MESH_NET_DESIGN.md §11):
cadence, the 160-byte budget, check-in matching, each kind of net, command authorization,
restart and resume, late opening and missed nets. Every test also checks that what the
engine emitted is a batch the website would accept."""

import json

import pytest

from meshcore_net.announce import channel_bytes
from meshcore_net.contract import check_batch
from meshcore_net.engine import (ANSWERS_MAX, HELP, Advert, ChannelMessage, ConsoleCommand, DirectMessage, Emit,
                                 Engine, Health, Heard, Log, Reply, ResyncNodes, Send, Sent, Silence, Tick, ConfigUpdate,
                                 parse_command, rekeyed)
from meshcore_net.checkin import message_id
from meshcore_net.netconfig import NetConfig, example_json
from meshcore_net.radio import contact_advert
from meshcore_net.schedule import MINUTE

STATION = "kd5dx-test"
BOT = "KD5DX NetBot"
T0 = 1796693400000  # Monday 2026-12-07 19:30 Central
OCC = {"net_slug": "mesh-net", "title": "MCARC Mesh Net", "date": "2026-12-07", "opens_at": T0,
       "closes_at": T0 + 60 * MINUTE, "until_local": "8:30 PM"}
OP_KEY = "a1b2c3d4e5f6" + "00" * 26
OP_PREFIX = OP_KEY[:12]


def config(occurrences=(OCC,), **overrides) -> NetConfig:
    return NetConfig.parse(example_json(list(occurrences), **overrides))


class Run:
    """An engine on a fake clock, recording every action with the time it came out."""

    def __init__(self, cfg: NetConfig | None = None, now: int = T0 - 5 * MINUTE, state: dict | None = None):
        self.cfg = cfg or config()
        self.now = now
        self.engine = Engine(STATION, self.cfg, now=now, state=state)
        self.log: list[tuple[int, object]] = []
        self._ts = 0

    def do(self, inp, at: int | None = None):
        if at is not None:
            self.now = at
        actions = self.engine.handle(inp, self.now)
        self.log += [(self.now, a) for a in actions]
        return actions

    def until(self, t: int, step: int = 10_000, synced: bool = True):
        while self.now < t:
            self.now = min(self.now + step, t)
            self.do(Tick(synced))

    def say(self, text: str, at: int, ts: int | None = None, **kw):
        return self.do(ChannelMessage(text, ts if ts is not None else at // 1000, **kw), at)

    def command(self, text: str, at: int | None = None, name: str = "KJ5HST Terrell"):
        """A message on the channel from ``name``'s node. Each call is a new message, with its
        own sender timestamp, as two sends from a phone are."""
        at = self.now if at is None else at
        self._ts = max(self._ts + 1, at // 1000)
        return self.do(ChannelMessage(f"{name}: {text}", self._ts), at)

    def sends(self) -> list[tuple[float, str]]:
        """The net's own messages on the channel: opening, announcements, closing."""
        return [((t - T0) / MINUTE, a.text) for t, a in self.log if isinstance(a, Send) and a.record is not None]

    def answers(self) -> list[tuple[float, str]]:
        """The station's answers to commands on the channel (no ``net.message``)."""
        return [((t - T0) / MINUTE, a.text) for t, a in self.log if isinstance(a, Send) and a.record is None]

    def events(self, kind: str | None = None) -> list[Emit]:
        # A Send's record counts as emitted, as if the radio took it (the runner records it then).
        out = [a if isinstance(a, Emit) else a.record for _, a in self.log
               if isinstance(a, Emit) or (isinstance(a, Send) and a.record is not None)]
        return [e for e in out if kind is None or e.type == kind]

    def replies(self) -> list[str]:
        return [a.text for _, a in self.log if isinstance(a, Reply)]

    def logs(self) -> list[str]:
        return [a.message for _, a in self.log if isinstance(a, Log)]

    def assert_valid(self):
        events = [{"seq": i + 1, "type": e.type, "at": e.at, "data": e.data} for i, e in enumerate(self.events())]
        for i in range(0, max(len(events), 1), 100):
            body = json.loads(json.dumps({"schema": 1, "station": STATION, "events": events[i:i + 100]}))
            assert check_batch(body, STATION) == []


def operator(run: Run, name: str = "KJ5HST Terrell", key: str = OP_KEY):
    run.do(Advert(key, name, "companion"))


# ---- a scheduled net, start to finish --------------------------------------------------------

def test_scheduled_net_opens_announces_once_and_closes():
    r = Run()
    r.until(T0 + 61 * MINUTE)
    assert r.sends() == [
        (0, "MCARC Mesh Net roll call is OPEN until 8:30 PM. Check in: !net qni CALL NAME CITY. "
            "No license needed. mcarc.org/nets/mesh"),
        (30, "MCARC Mesh Net roll call: 30 min left, 0 in. Check in: !net qni CALL NAME CITY."),
        (60, "MCARC Mesh Net roll call CLOSED. 0 checked in: none. 73! mcarc.org/nets/mesh"),
    ]
    assert [e.type for e in r.events()] == ["net.opened", "net.message", "net.message", "net.message",
                                            "net.closed"]
    opened = r.events("net.opened")[0].data
    assert opened == {"net": f"{STATION}:{T0}", "kind": "scheduled", "title": "MCARC Mesh Net", "channel": "#mcarc",
                      "opens_at": T0, "closes_at": T0 + 60 * MINUTE, "net_slug": "mesh-net", "date": "2026-12-07"}
    assert r.events("net.closed")[0].data == {"net": f"{STATION}:{T0}", "status": "closed",
                                              "closed_at": T0 + 60 * MINUTE, "checkins": 0}
    bot = r.events("net.message")[0].data
    assert bot["kind"] == "bot" and bot["sender"] == BOT and bot["station"] == "KD5DX" and bot["hops"] == 0
    r.assert_valid()


def test_the_bots_message_id_is_what_the_radio_will_send():
    from meshcore_net.checkin import message_id
    r = Run()
    r.until(T0)
    send = next(a for _, a in r.log if isinstance(a, Send))
    assert r.events("net.message")[0].data["msg"] == message_id(send.sender_ts, f"{BOT}: {send.text}")


# ---- cadence ----------------------------------------------------------------------------------

def test_every_mode_and_the_twelve_message_cap():
    r = Run(config(announcements={"mode": "every", "count": None, "every_minutes": 3, "include_new": False}))
    r.until(T0 + 61 * MINUTE)
    times = [t for t, _ in r.sends()]
    assert times == [0, 3, 6, 9, 12, 15, 18, 21, 24, 27, 30, 60]     # 1 + 10 + 1 = 12 messages
    r.assert_valid()


def test_every_mode_never_in_the_last_two_minutes():
    r = Run(config(announcements={"mode": "every", "count": None, "every_minutes": 15, "include_new": False},
                   occurrences=[dict(OCC, closes_at=T0 + 46 * MINUTE)]))
    r.until(T0 + 47 * MINUTE)
    assert [t for t, _ in r.sends()] == [0, 15, 30, 46]


def test_count_mode_holds_its_count_when_extended():
    r = Run(config(announcements={"mode": "count", "count": 2, "every_minutes": None, "include_new": False}))
    r.until(T0 + 25 * MINUTE)                      # one announcement, at 20
    r.command("!net extend 60", T0 + 25 * MINUTE)
    r.until(T0 + 121 * MINUTE)
    # Extended to 120 minutes the slots become 40 and 80; the next after 20 is the second and last.
    assert [t for t, _ in r.sends()] == [0, 20, 40, 120]
    assert r.answers() == [(25, "@KJ5HST Extended: open until 9:30 PM.")]   # answers cost no announcement
    assert r.events("net.changed")[0].data == {"net": f"{STATION}:{T0}", "closes_at": T0 + 120 * MINUTE}
    r.assert_valid()


def test_announcement_names_new_stations():
    r = Run()
    r.until(T0)
    r.say("AI5KC: AI5KC James EL09oj #MCARCNET", T0 + 20 * MINUTE)
    r.say("GED-1: QNI GN All", T0 + 21 * MINUTE)
    r.until(T0 + 30 * MINUTE)
    assert r.sends()[-1] == (30, "MCARC Mesh Net roll call: 30 min left, 2 in. Check in: !net qni CALL NAME CITY. "
                                 "New: AI5KC GED-1")


def test_new_means_new_since_the_last_announcement():
    r = Run(config(announcements={"mode": "count", "count": 2, "every_minutes": None, "include_new": True}))
    r.until(T0)
    r.say("AI5KC: QNI AI5KC", T0 + 5 * MINUTE)
    r.until(T0 + 20 * MINUTE)
    r.say("GED-1: QNI GN All", T0 + 25 * MINUTE)
    r.until(T0 + 40 * MINUTE)
    assert [t.split(". ")[-1] for _, t in r.sends()[1:]] == ["New: AI5KC", "New: GED-1"]


def test_an_announcement_that_fell_due_while_the_station_was_down_is_skipped():
    r = Run()
    r.until(T0 + 10 * MINUTE)
    r2 = Run(state=r.engine.state, now=T0 + 35 * MINUTE)
    r2.until(T0 + 61 * MINUTE)
    assert [t for t, _ in r2.sends()] == [60]
    assert any("skipped an announcement due 310 s ago" in m for m in r2.logs())


# ---- the 160-byte budget -------------------------------------------------------------------

def test_no_message_ever_exceeds_160_bytes():
    r = Run(config(announcements={"mode": "every", "count": None, "every_minutes": 5, "include_new": True}))
    r.until(T0)
    for i in range(45):
        r.say(f"KJ5{chr(65 + i % 26)}{chr(65 + i // 26)}T: QNI Castroville", T0 + MINUTE + i * 1000)
    r.until(T0 + 61 * MINUTE)
    assert all(channel_bytes(BOT, text) <= 160 for _, text in r.sends())
    assert "+" in r.sends()[-1][1] and "45 checked in" in r.sends()[-1][1]
    r.assert_valid()


def test_wording_that_cannot_fit_is_not_sent():
    wording = json.loads(json.dumps(example_json()["wording"]))
    wording["scheduled"]["open"] = "x" * 150
    r = Run(config(wording=wording))
    r.until(T0)
    assert r.sends() == [] and r.events("net.opened")
    assert any("would not fit in 160 bytes" in m for m in r.logs())


# ---- check-ins -------------------------------------------------------------------------------

def test_checkin_matching_identity_and_duplicates():
    r = Run()
    r.say("AI5KC: AI5KC James EL09oj #MCARCNET", T0 - MINUTE)          # before the net: not logged
    r.until(T0)
    r.say("AI5KC: AI5KC James EL09oj #MCARCNET", T0 + 20 * MINUTE, ts=1796694600)
    r.say("AI5KC: AI5KC James EL09oj #MCARCNET", T0 + 20 * MINUTE + 900, ts=1796694600)   # the mesh resent it
    r.say("AI5KC: AI5KC James EL09oj #MCARCNET", T0 + 21 * MINUTE)    # again, later: a comment now
    r.say("GED-1: QNI GN All", T0 + 21 * MINUTE)
    r.say("KJ5NZT_COMP1: Brian EL09oj #mcarcnet", T0 + 22 * MINUTE)
    r.say("AI5KC: GN, George.", T0 + 22 * MINUTE)
    r.say("W5XYZ Sam: just listening tonight", T0 + 23 * MINUTE)
    r.say(f"{BOT}: an echo of our own message", T0 + 23 * MINUTE)
    messages = [(e.data["station"], e.data["kind"]) for e in r.events("net.message") if e.data["kind"] != "bot"]
    assert messages == [("AI5KC", "checkin"), ("AI5KC", "comment"), ("GED-1", "checkin"), ("KJ5NZT", "checkin"),
                        ("AI5KC", "comment"), ("W5XYZ", "comment")]
    first = r.events("net.message")[1].data
    assert first["grid"] == "EL09oj" and first["loc"] == {"lat": 29.4, "lon": -98.79, "src": "grid"}
    assert first["text"] == "AI5KC James EL09oj #MCARCNET" and first["sender"] == "AI5KC"
    r.until(T0 + 61 * MINUTE)
    assert r.sends()[-1][1] == "MCARC Mesh Net roll call CLOSED. 3 checked in: AI5KC GED-1 KJ5NZT. 73! " \
                               "mcarc.org/nets/mesh"
    assert r.events("net.closed")[0].data["checkins"] == 3
    r.assert_valid()


def test_advert_position_when_the_message_has_no_grid():
    r = Run()
    r.do(Advert("c0" + "11" * 31, "N1CALL Sam", "companion", 29.3477, -99.1412))
    r.until(T0)
    r.say("N1CALL Sam: QNI Sam in Hondo", T0 + MINUTE)
    assert r.events("net.message")[-1].data["loc"] == {"lat": 29.35, "lon": -99.14, "src": "advert"}


def test_comments_stay_private_when_the_club_says_so():
    r = Run(config(publish_messages=False))
    r.until(T0)
    r.say("AI5KC: GN, George.", T0 + MINUTE, ts=1796693460)
    r.say("GED-1: QNI GN All", T0 + MINUTE)
    from meshcore_net.checkin import message_id
    r.do(Heard(message_id(1796693460, "AI5KC: GN, George."), 1, ("a1",)), T0 + MINUTE)
    assert [e.data["kind"] for e in r.events("net.message")] == ["bot", "checkin"]
    assert r.events("net.reception") == []


def test_hidden_stations_are_left_off_the_air_but_recorded():
    r = Run(config(hidden_stations=["GED-1"]))
    r.until(T0)
    r.say("AI5KC: QNI AI5KC", T0 + MINUTE)
    r.say("GED-1: QNI GN All", T0 + MINUTE)
    r.until(T0 + 61 * MINUTE)
    assert "1 checked in: AI5KC." in r.sends()[-1][1]
    assert r.events("net.closed")[0].data["checkins"] == 2
    assert [e.data["station"] for e in r.events("net.message") if e.data["kind"] == "checkin"] == ["AI5KC", "GED-1"]


# ---- paths and nodes --------------------------------------------------------------------------

def test_receptions_resolve_hops_and_collapse_repeats():
    from meshcore_net.checkin import message_id
    r = Run()
    r.do(Advert("a5" + "11" * 31, "KJ5HST Repeater", "repeater", 29.505, -98.915, T0 - 3_600_000))
    r.do(Advert("b7" + "22" * 31, "Big Dog Repeater", "repeater", 29.355, -99.017))
    r.do(Heard("00" * 8, 1, ("a5",)), T0 - MINUTE)              # no net: nothing
    r.until(T0)
    mid = message_id(1796693520, "GED-1: QNI GN All")
    r.say("GED-1: QNI GN All", T0 + 2 * MINUTE, ts=1796693520, hops=2, snr=13.0)
    r.do(Heard(mid, 1, ("B7", "a5"), 13.0, -95), T0 + 2 * MINUTE)
    r.do(Heard(mid, 1, ("b7", "a5"), 11.0, -99), T0 + 2 * MINUTE)   # the same path again
    r.do(Heard(mid, 1, ("a5",), 9.5, -101), T0 + 2 * MINUTE)
    rx = [e.data for e in r.events("net.reception")]
    assert [x["path"] for x in rx] == [["b7", "a5"], ["a5"]]
    assert [v["name"] for v in rx[0]["via"]] == ["Big Dog Repeater", "KJ5HST Repeater"]
    assert rx[0]["observer"] == STATION and rx[0]["msg"] == mid
    r.assert_valid()


def test_an_ambiguous_first_hop_is_measured_from_the_sender():
    from meshcore_net.checkin import message_id
    r = Run()
    r.do(Advert("a5" + "11" * 31, "Near Castroville", "repeater", 29.40, -98.80), T0 - 2 * MINUTE)
    r.do(Advert("a5" + "22" * 31, "Far North", "repeater", 30.40, -98.80), T0 - MINUTE)   # heard more recently
    r.until(T0)
    mid = message_id(1796693520, "AI5KC: AI5KC James EL09oj #MCARCNET")
    r.say("AI5KC: AI5KC James EL09oj #MCARCNET", T0 + 2 * MINUTE, ts=1796693520)
    r.do(Heard(mid, 1, ("a5",)), T0 + 2 * MINUTE)
    (hop,) = r.events("net.reception")[0].data["via"]
    assert (hop["name"], hop["ambiguous"]) == ("Near Castroville", True)


def test_without_the_senders_position_the_hops_are_measured_back_from_the_station():
    from meshcore_net.checkin import message_id
    r = Run()
    r.engine.here = (29.57, -98.88)  # where the station's own radio is (the runner says)
    r.do(Advert("58" + "11" * 31, "Dunlay3", "repeater", 29.35, -98.99), T0 - 3 * MINUTE)
    r.do(Advert("58" + "22" * 31, "Far North", "repeater", 29.99, -98.06), T0 - 2 * MINUTE)  # heard more recently
    r.do(Advert("99" + "11" * 31, "KJ5HST Repeater", "repeater", 29.57, -98.88), T0 - 3 * MINUTE)
    r.do(Advert("99" + "22" * 31, "Far East", "repeater", 30.18, -98.01), T0 - 2 * MINUTE)
    r.until(T0)
    mid = message_id(1796693520, "GED-1: QNI GN All")  # no grid, and GED-1 never advertised a position
    r.say("GED-1: QNI GN All", T0 + 2 * MINUTE, ts=1796693520, hops=2)
    r.do(Heard(mid, 1, ("58", "99")), T0 + 2 * MINUTE)
    via = r.events("net.reception")[0].data["via"]
    assert [(v["name"], v["ambiguous"]) for v in via] == [("Dunlay3", True), ("KJ5HST Repeater", True)]
    r.assert_valid()


HONDO = "a1b2c3d4e5f6" + "77" * 26
ROOM = "c3d4e5f60718" + "00" * 26
# Red Hawk as the Pi had it on 2026-12-15: one 12-hex key, two full keys, one copy with a
# position and one without (35 repeaters were like this). The website keys them as one.
RED_FIX = "11b1f1bb9d20" + "ab" * 26
RED_NONE = "11b1f1bb9d20" + "cd" * 26
DAY = 1440 * MINUTE


def seen(r: Run) -> list[tuple]:
    return [(e.data["key"], e.data["name"], e.data["type"], e.data["lat"], e.data["lon"])
            for e in r.events("node.seen")]


def test_a_repeater_goes_up_when_first_heard_and_never_again_while_unchanged():
    r = Run()
    for i, at in enumerate((T0, T0 + MINUTE, T0 + DAY + 2 * MINUTE, T0 + 30 * DAY)):
        r.do(Advert(HONDO, "Hondo Rptr", "repeater", 29.348, -99.141, 1796690000000 + i * 1000), at)
    assert seen(r) == [("a1b2c3d4e5f6", "Hondo Rptr", "repeater", 29.348, -99.141)]
    r.assert_valid()


def test_a_change_of_position_name_or_type_goes_up():
    r = Run()
    r.do(Advert(HONDO, "Hondo Rptr", "repeater"), T0)                                # no position yet
    r.do(Advert(HONDO, "Hondo Rptr", "repeater", 29.348, -99.141), T0 + MINUTE)      # a position
    r.do(Advert(HONDO, "Hondo Rptr", "repeater", 29.349, -99.141), T0 + 2 * MINUTE)  # moved 111 m
    r.do(Advert(HONDO, "Hondo North", "repeater", 29.349, -99.141), T0 + 3 * MINUTE)  # renamed
    r.do(Advert(HONDO, "Hondo North", "room", 29.349, -99.141), T0 + 4 * MINUTE)      # now a room server
    assert [s[1:] for s in seen(r)] == [("Hondo Rptr", "repeater", None, None),
                                        ("Hondo Rptr", "repeater", 29.348, -99.141),
                                        ("Hondo Rptr", "repeater", 29.349, -99.141),
                                        ("Hondo North", "repeater", 29.349, -99.141),
                                        ("Hondo North", "room", 29.349, -99.141)]
    r.assert_valid()


def test_a_sighting_without_a_position_or_a_name_is_not_a_change():
    # The website keeps the name and the position it has when a sighting carries none, so there
    # is nothing to tell it.
    r = Run()
    r.do(Advert(HONDO, "Hondo Rptr", "repeater", 29.348, -99.141), T0)
    r.do(Advert(HONDO, "Hondo Rptr", "repeater"), T0 + MINUTE)
    r.do(Advert(HONDO, "Hondo Rptr", "repeater", 0.0, 0.0), T0 + 2 * MINUTE)     # MeshCore's "none"
    r.do(Advert(HONDO, "Hondo Rptr", "repeater", 30.1, -668.1), T0 + 3 * MINUTE)  # garbled: none
    r.do(Advert(HONDO, "", "repeater", 29.348, -99.141), T0 + 4 * MINUTE)
    assert len(seen(r)) == 1
    r.do(Advert(HONDO, "Hondo Rptr", "repeater", 29.35, -99.141), T0 + 5 * MINUTE)
    assert seen(r)[-1] == ("a1b2c3d4e5f6", "Hondo Rptr", "repeater", 29.35, -99.141)


BCW_B = "fa15d5378082" + "ab" * 26


def test_a_gps_repeater_wandering_by_a_few_metres_goes_up_once():
    # BCW_B as the Pi heard it on 2026-12-18: a GPS fix that moved 18 m, then 3 m.
    r = Run()
    r.do(Advert(BCW_B, "BCW_B", "repeater", 30.30429, -97.8908), T0)
    r.do(Advert(BCW_B, "BCW_B", "repeater", 30.304312, -97.89061), T0 + 18 * MINUTE)
    r.do(Advert(BCW_B, "BCW_B", "repeater", 30.304296, -97.890588), T0 + 64 * MINUTE)
    assert seen(r) == [("fa15d5378082", "BCW_B", "repeater", 30.30429, -97.8908)]
    r.assert_valid()


def test_a_move_of_100_m_or_more_goes_up_and_under_100_m_does_not():
    r = Run()
    r.do(Advert(HONDO, "Hondo Rptr", "repeater", 29.348, -99.141), T0)
    r.do(Advert(HONDO, "Hondo Rptr", "repeater", 29.348899, -99.141), T0 + MINUTE)  # 99.96 m north
    assert len(seen(r)) == 1
    r.do(Advert(HONDO, "Hondo Rptr", "repeater", 29.3489, -99.141), T0 + 2 * MINUTE)  # 100.08 m
    assert seen(r)[-1] == ("a1b2c3d4e5f6", "Hondo Rptr", "repeater", 29.3489, -99.141)


def test_small_moves_that_add_up_to_100_m_from_what_was_sent_go_up():
    # Measured from the position the website holds, not the last one heard, so a slow drift
    # still reaches it.
    r = Run()
    for i, lat in enumerate((29.348, 29.34836, 29.34872, 29.34908, 29.34872)):  # 0, 40, 80, 120, then 40 back
        r.do(Advert(HONDO, "Hondo Rptr", "repeater", lat, -99.141), T0 + i * MINUTE)
    assert [s[3] for s in seen(r)] == [29.348, 29.34908]
    assert r.engine.state["published"]["a1b2c3d4e5f6"]["sig"] == ["Hondo Rptr", "repeater", 29.34908, -99.141]


def test_a_rename_with_a_small_move_goes_up_with_the_position_heard():
    r = Run()
    r.do(Advert(BCW_B, "BCW_B", "repeater", 30.30429, -97.8908), T0)
    r.do(Advert(BCW_B, "BCW_B North", "repeater", 30.304312, -97.89061), T0 + MINUTE)
    assert seen(r)[-1] == ("fa15d5378082", "BCW_B North", "repeater", 30.304312, -97.89061)
    r.do(Advert(BCW_B, "BCW_B North", "room", 30.30429, -97.8908), T0 + 2 * MINUTE)
    assert seen(r)[-1] == ("fa15d5378082", "BCW_B North", "room", 30.30429, -97.8908)


def test_companions_never_go_up_and_a_room_with_no_clock_or_fix_goes_up_without_them():
    r = Run()
    r.do(Advert("c0" + "11" * 31, "AI5KC", "companion", 29.4, -98.8), T0)
    r.do(Advert(ROOM, "Castroville Room", "room", 0.0, 0.0, 0), T0)
    assert [e.data for e in r.events("node.seen")] == [
        {"key": "c3d4e5f60718", "name": "Castroville Room", "type": "room", "lat": None, "lon": None,
         "advert_at": None}]
    r.assert_valid()


def test_the_contact_list_replayed_on_every_connect_sends_nothing_new():
    contacts = [{"public_key": HONDO.upper(), "adv_name": "Hondo Rptr", "type": 2, "adv_lat": 29.348,
                 "adv_lon": -99.141, "last_advert": 1796690000},
                {"public_key": ROOM, "adv_name": "Castroville Room", "type": 3, "adv_lat": 0.0, "adv_lon": 0.0,
                 "last_advert": 0},
                {"public_key": "c0" + "11" * 31, "adv_name": "AI5KC", "type": 1, "adv_lat": 29.4,
                 "adv_lon": -98.8, "last_advert": 1796690000}]
    r = Run()
    for c in contacts:
        r.do(contact_advert(c), T0)
    assert [s[0] for s in seen(r)] == ["a1b2c3d4e5f6", "c3d4e5f60718"]
    again = Run(state=r.engine.state, now=T0 + 3 * DAY)  # a restart, days later
    for c in contacts:
        again.do(contact_advert(c))
    assert again.events("node.seen") == []


def test_a_repeater_heard_under_two_full_keys_goes_up_once():
    r = Run()
    r.do(Advert(RED_FIX, "Red Hawk", "repeater", 29.989933, -98.011399), T0)
    r.do(Advert(RED_NONE, "Red Hawk", "repeater"), T0 + MINUTE)
    r.do(Advert(RED_FIX, "Red Hawk", "repeater", 29.989933, -98.011399), T0 + 2 * MINUTE)
    r.do(Advert(RED_NONE, "Red Hawk", "repeater"), T0 + DAY + MINUTE)
    assert seen(r) == [("11b1f1bb9d20", "Red Hawk", "repeater", 29.989933, -98.011399)]
    assert len(r.engine.known_nodes()) == 2  # both are still known for placing hops
    r.assert_valid()


def _sent_before_1_14() -> dict:
    """The state a station before contract 1.14 saved: what it sent, by full key, as
    ``[name, lat, lon]``, sent again once a day."""
    state = Run().engine.state
    nodes = {RED_NONE: ("Red Hawk", "repeater", None, None, T0 - 6 * DAY),
             RED_FIX: ("Red Hawk", "repeater", 29.989933, -98.011399, T0 - DAY),
             # HPR had its position first and lost it later: the website kept the position.
             "18d1d59c0614" + "ab" * 26: ("HPR Repeater", "repeater", 30.275889, -98.041204, T0 - 9 * DAY),
             "18d1d59c0614" + "cd" * 26: ("HPR Repeater", "repeater", None, None, T0 - 2 * DAY),
             HONDO: ("Hondo Rptr", "repeater", 29.348, -99.141, T0 - 3 * DAY),
             ROOM: ("Castroville Room", "room", None, None, T0 - 4 * DAY),
             "c0" + "11" * 31: ("AI5KC", "companion", 29.4, -98.8, T0 - DAY)}
    for key, (name, kind, lat, lon, at) in nodes.items():
        state["nodes"][key] = {"name": name, "type": kind, "lat": lat, "lon": lon, "last_seen": at}
        if kind != "companion":
            state["published"][key] = {"sig": [name, lat, lon], "at": at}
    return state


def test_the_list_sent_before_1_14_is_rekeyed_on_the_first_start_and_nothing_goes_up_again():
    r = Run(state=_sent_before_1_14(), now=T0)
    assert r.engine.state["published"] == {
        "11b1f1bb9d20": {"sig": ["Red Hawk", "repeater", 29.989933, -98.011399], "at": T0 - DAY},
        "18d1d59c0614": {"sig": ["HPR Repeater", "repeater", 30.275889, -98.041204], "at": T0 - 2 * DAY},
        "a1b2c3d4e5f6": {"sig": ["Hondo Rptr", "repeater", 29.348, -99.141], "at": T0 - 3 * DAY},
        "c3d4e5f60718": {"sig": ["Castroville Room", "room", None, None], "at": T0 - 4 * DAY}}
    for key, n in _sent_before_1_14()["nodes"].items():
        r.do(Advert(key, n["name"], n["type"], n["lat"], n["lon"]), T0 + MINUTE)
    assert r.events("node.seen") == []
    assert any("by the website's 12-hex key" in m for m in r.logs())
    later = Run(state=r.engine.state, now=T0 + DAY)
    later.do(Tick(True))
    assert not any("12-hex" in m for m in later.logs())  # once only


def test_a_state_rekeyed_then_written_by_an_older_station_again_is_folded_in():
    # After a rollback to a station before 1.14 and an upgrade again: both keyings at once.
    state = _sent_before_1_14()
    state["published"] = rekeyed(state["published"], state["nodes"])
    state["published"][HONDO] = {"sig": ["Hondo Rptr", 29.35, -99.141], "at": T0 - 1}  # moved meanwhile
    r = Run(state=state, now=T0)
    assert set(r.engine.state["published"]) == {"11b1f1bb9d20", "18d1d59c0614", "a1b2c3d4e5f6", "c3d4e5f60718"}
    assert r.engine.state["published"]["a1b2c3d4e5f6"]["sig"] == ["Hondo Rptr", "repeater", 29.35, -99.141]


def test_resync_sends_every_repeater_and_room_the_station_knows_once_and_then_only_changes():
    r = Run()
    r.do(Advert(RED_FIX, "Red Hawk", "repeater", 29.989933, -98.011399), T0)
    r.do(Advert(RED_NONE, "Red Hawk", "repeater"), T0 + MINUTE)
    r.do(Advert(HONDO, "Hondo Rptr", "repeater", 29.348, -99.141), T0)
    r.do(Advert(ROOM, "Castroville Room", "room"), T0)
    r.do(Advert("c0" + "11" * 31, "AI5KC", "companion", 29.4, -98.8), T0)
    r.do(Advert("18d1d59c0614" + "cd" * 26, "HPR Repeater", "repeater", 30.28, -98.05), T0 + 2 * MINUTE)
    r.do(Advert("18d1d59c0614" + "ab" * 26, "HPR Repeater", "repeater", 30.27, -98.04), T0 + 3 * MINUTE)  # newest
    first = len(r.events("node.seen"))
    r.do(ResyncNodes(), T0 + 2 * DAY)
    again = seen(r)[first:]
    assert sorted(again) == [("11b1f1bb9d20", "Red Hawk", "repeater", 29.989933, -98.011399),
                             ("18d1d59c0614", "HPR Repeater", "repeater", 30.27, -98.04),
                             ("a1b2c3d4e5f6", "Hondo Rptr", "repeater", 29.348, -99.141),
                             ("c3d4e5f60718", "Castroville Room", "room", None, None)]
    assert any("4 repeaters and rooms" in m for m in r.logs())
    r.do(Advert(HONDO, "Hondo Rptr", "repeater", 29.348, -99.141), T0 + 2 * DAY + MINUTE)
    r.do(Advert(RED_NONE, "Red Hawk", "repeater"), T0 + 2 * DAY + MINUTE)
    assert len(seen(r)) == first + 4
    r.assert_valid()


def test_resync_sends_what_the_website_was_sent_even_when_the_last_sighting_lacked_it():
    r = Run()
    r.do(Advert(HONDO, "Hondo Rptr", "repeater", 29.348, -99.141), T0)
    r.do(Advert(HONDO, "", "repeater"), T0 + MINUTE)  # heard last with no name and no position
    r.do(ResyncNodes(), T0 + DAY)
    assert seen(r) == [("a1b2c3d4e5f6", "Hondo Rptr", "repeater", 29.348, -99.141)] * 2


def test_a_garbled_advert_position_is_sent_as_none_not_set_aside():
    # Event 1221, 2026-12-02: a repeater advert with a control-character name and longitude -668.
    r = Run()
    r.do(Advert("1bd8d29f9c84" + "00" * 26, "\x12e0,$\x0cmvt5ker", "repeater", 30.194864, -668.171368,
                1796243949000), T0)
    seen = r.events("node.seen")
    assert [(e.data["key"], e.data["lat"], e.data["lon"]) for e in seen] == [("1bd8d29f9c84", None, None)]
    r.assert_valid()


def test_a_check_in_from_a_node_with_a_garbled_position_still_reaches_the_website():
    r = Run()
    r.do(Advert("c0" + "22" * 31, "N1CALL Sam", "companion", 29.3477, -668.1))
    r.until(T0)
    r.say("N1CALL Sam: QNI Sam in Hondo", T0 + MINUTE)
    msg = r.events("net.message")[-1].data
    assert (msg["kind"], msg["station"], msg.get("loc")) == ("checkin", "N1CALL", None)
    r.assert_valid()


def test_an_advert_clock_in_1970_or_seconds_is_dropped_not_sent():
    r = Run()
    for i, bad in enumerate([1, 1796690000, 5_000_000_000_000]):
        r.do(Advert(f"{i:02x}" * 32, f"R{i}", "repeater", 29.3, -98.9, bad), T0)
    assert [e.data["advert_at"] for e in r.events("node.seen")] == [None, None, None]
    r.assert_valid()


# ---- each kind of net, and the commands ----------------------------------------------------

def test_drill_by_command_says_drill_every_time():
    r = Run(config(occurrences=[]), now=T0)
    r.command("!net drill 10", T0)
    r.say("AI5KC: !net qni AI5KC", T0 + 2 * MINUTE)
    r.until(T0 + 11 * MINUTE)
    texts = [t for _, t in r.sends()]
    assert len(texts) == 2 and all("EMCOM EXERCISE" in t for t in texts)  # 10 minutes is under the 30-minute cadence
    assert texts[0] == "EMCOM EXERCISE open until 7:40 PM, under emergency protocols. Emergency or priority " \
                       "traffic first. Check in: !net qni CALL NAME CITY STATUS."
    opened = r.events("net.opened")[0].data
    assert (opened["kind"], opened["opened_by"], opened["closes_at"]) == ("drill", "KJ5HST", T0 + 10 * MINUTE)
    assert "net_slug" not in opened
    assert r.answers() == []          # the drill's own opening message is the answer
    r.assert_valid()


@pytest.mark.parametrize("text, expected", [
    ("NET DRILL 10", ("DRILL", "10")),
    ("“NET DRILL 10”", ("DRILL", "10")),        # copied from quoted instructions, on a phone
    ('"NET OPEN 30"', ("OPEN", "30")),
    ("'net status'", ("STATUS", None)),
    ("`NET CLOSE`", ("CLOSE", None)),
    ("‘NET’", ("HELP", None)),
    ("  “ NET EXTEND 15 ”  ", ("EXTEND", "15")),
    ('say "NET OPEN"', (None, None)),           # quotes inside a message: still chat
    ("“hello there”", (None, None)),
    ("“”", (None, None)),
    ("", (None, None)),
])
def test_parse_command_drops_quote_marks_around_the_message(text, expected):
    assert parse_command(text) == expected


@pytest.mark.parametrize("text, expected", [
    ("!net drill 10", ("DRILL", "10")),
    ("!NET STATUS", ("STATUS", None)),
    ("!Net Extend 15", ("EXTEND", "15")),
    ("!net", ("HELP", None)),
    ("“!net drill 10”", ("DRILL", "10")),
    ("!net qni KJ5HST Terrell Mico", ("QNI", "KJ5HST")),
    ("net drill 10", (None, None)),             # on the channel, "net" is a word people say
    ("NET STATUS", (None, None)),
    ("net starts at 7:30", (None, None)),
    ("!network is down", (None, None)),
    ("say !net open", (None, None)),
    ("!", (None, None)),
])
def test_on_the_channel_only_bang_net_starts_a_command(text, expected):
    assert parse_command(text, bang=True) == expected


def test_the_console_may_send_the_bang_too():
    assert parse_command("!net open 30") == ("OPEN", "30")


def test_a_quoted_command_opens_the_net():
    r = Run(config(occurrences=[]), now=T0)
    r.command("“!net drill 10”", T0)
    assert [e.data["text"] for e in r.events("command")] == ["“!net drill 10”"]
    assert r.events("net.opened")[0].data["kind"] == "drill"
    r.assert_valid()


def test_the_stations_message_is_recorded_only_when_the_radio_reports_it_sent():
    r = Run(config(occurrences=[]), now=T0)
    out = r.command("!net drill 10")
    (send,) = [a for a in out if isinstance(a, Send)]
    assert not any(isinstance(a, Emit) and a.type == "net.message" for a in out)
    assert send.record.type == "net.message" and send.record.data["kind"] == "bot"
    assert send.record.data["text"] == send.text
    assert r.engine.handle(Sent(send.record), T0 + 2000) == [send.record]


def older_site_config(**overrides) -> NetConfig:
    """A config from a website older than contract 1.4: no publish_all, no emergency cadence,
    no emergency announcement."""
    body = example_json([OCC], **overrides)
    del body["publish_all"]
    body["announcements"] = {k: v for k, v in body["announcements"].items() if k != "emergency_every_minutes"}
    body["wording"] = dict(body["wording"], emergency={"open": "EMERGENCY NET open.", "close": "Emergency net CLOSED."})
    return NetConfig.parse(body)


def test_emergency_net_from_an_older_website_makes_no_announcements():
    r = Run(older_site_config(announcements={"mode": "every", "count": None, "every_minutes": 3,
                                             "include_new": True}), now=T0 - 2 * 60 * MINUTE)
    r.command("!net emergency 30")
    r.say("AI5KC: QNI AI5KC safe at home", r.now + MINUTE)
    r.until(T0 - 89 * MINUTE)
    assert [t for t, _ in r.sends()] == [-120, -90]
    r.assert_valid()


def test_emergency_net_announces_every_30_minutes_through_a_long_net():
    r = Run(config(), now=T0 - 5 * 60 * MINUTE)
    r.command("!net emergency 240")
    r.until(T0 - 59 * MINUTE)
    times = [t for t, _ in r.sends()]
    assert times == [-300, -270, -240, -210, -180, -150, -120, -90, -60]   # open, 7 announcements, close
    assert all(t.startswith("EMERGENCY NET until ") for _, t in r.sends()[1:-1])
    r.assert_valid()


def test_emergency_announcements_are_not_capped_at_ten():
    r = Run(config(), now=T0 - 13 * 60 * MINUTE)
    r.command("!net emergency 720")
    r.until(T0 - 59 * MINUTE)
    announcements = [t for _, t in r.sends() if t.startswith("EMERGENCY NET until ")]
    assert len(announcements) == 23                                   # every 30 minutes for 12 hours
    assert r.sends()[-1][1].startswith("Emergency net CLOSED.")


def test_an_emergency_announcement_waits_for_a_quiet_minute():
    r = Run(config(), now=T0 - 2 * 60 * MINUTE)
    start = r.now
    r.command("!net emergency 60")
    for s in (29 * 60 + 30, 30 * 60 + 10, 30 * 60 + 50):              # traffic around the 30-minute mark
        r.say(f"KJ5ERL: traffic {s}", start + s * 1000)
    r.until(start + 40 * MINUTE)
    (_, _), (when, text), = r.sends()[:2]
    assert text.startswith("EMERGENCY NET until ")
    assert start + (31 * 60 + 50) * 1000 <= T0 + when * MINUTE <= start + (32 * 60) * 1000   # a minute after the last


def test_an_emergency_announcement_with_no_quiet_minute_is_skipped_and_logged():
    r = Run(config(), now=T0 - 3 * 60 * MINUTE)
    start = r.now
    r.command("!net emergency 90")
    for s in range(29 * 60, 46 * 60, 30):                             # busy from 29 to 46 minutes
        r.say(f"KJ5ERL: traffic {s}", start + s * 1000)
    r.until(start + 70 * MINUTE)
    announced = [(t - (start - T0) / MINUTE) for t, x in r.sends() if x.startswith("EMERGENCY NET until ")]
    assert announced == [60]                                          # the 30-minute one never found a gap
    assert any("never quiet for a minute" in m for m in r.logs())


@pytest.mark.parametrize("kind, published", [("drill", True), ("emergency", True), ("open", False)])
def test_with_publishing_off_drill_and_emergency_traffic_is_still_published(kind, published):
    r = Run(config(publish_messages=False), now=T0 - 2 * 60 * MINUTE)
    r.command(f"!net {kind} 30")
    r.say("KJ5ERL: Shelter at the high school needs water", r.now + MINUTE)
    r.say("AI5KC: !net qni AI5KC James Castroville", r.now + 2 * MINUTE)
    kinds = [e.data["kind"] for e in r.events("net.message")]
    assert ("comment" in kinds) is published
    assert "checkin" in kinds
    r.assert_valid()


def test_without_publish_all_an_older_websites_config_publishes_no_drill_traffic():
    r = Run(older_site_config(publish_messages=False), now=T0 - 2 * 60 * MINUTE)
    r.command("!net drill 30")
    r.say("KJ5ERL: Shelter at the high school needs water", r.now + MINUTE)
    assert "comment" not in [e.data["kind"] for e in r.events("net.message")]


def test_open_net_runs_sixty_minutes_by_default_and_takes_the_scheduled_title():
    r = Run(now=T0 - 3 * 60 * MINUTE)
    r.command("!net open")
    assert r.events("net.opened")[0].data["closes_at"] == r.now + 60 * MINUTE
    assert r.sends()[0][1].startswith("MCARC Mesh Net roll call is OPEN until 5:30 PM.")


def test_who_may_do_what_on_the_channel():
    r = Run()
    r.command("!net status", name="W5XYZ Sam")       # anyone may ask
    r.command("!net open", name="W5XYZ Sam")         # a callsign, but not a member's
    r.command("!net open", name="GED-1")             # no callsign at all
    r.command("net open")                            # no "!": chat, so nothing at all
    r.command("!net open 20")                        # a member
    commands = [(e.data["from_call"], e.data["text"], e.data["accepted"], e.data["reason"])
                for e in r.events("command")]
    assert commands == [("W5XYZ", "!net status", True, None), ("W5XYZ", "!net open", False, "not-an-operator"),
                        ("GED-1", "!net open", False, "not-an-operator"), ("KJ5HST", "!net open 20", True, None)]
    assert all("key_fp" not in e.data for e in r.events("command"))
    assert r.events("operator.pinned") == []
    assert r.answers() == [
        (-5, "@W5XYZ Idle. Next: 2026-12-07 7:30 PM. Radio ok, internet ok."),
        (-5, "@W5XYZ Not authorized: your node name must include a member's callsign."),
        (-5, "@GED-1 Not authorized: your node name must include a member's callsign."),
    ]
    assert r.events("net.opened")[0].data["opened_by"] == "KJ5HST"
    r.assert_valid()


def test_close_stop_extend_rollcall_and_bad_commands_are_answered_on_the_channel():
    r = Run(config(occurrences=[]), now=T0)
    minute = iter(range(0, 60, 2))
    send = lambda text: r.command(text, T0 + next(minute) * MINUTE)  # noqa: E731
    send("!net close")         # 0: no net
    send("!net open 30")       # 2: opens until 8:02; its opening message is the answer
    send("!net open")          # 4: already open
    send("!net extend")        # 6: needs minutes
    send("!net dance")         # 8: not a command word: the help
    r.say("AI5KC: !net qni AI5KC", T0 + 9 * MINUTE)
    send("!net rollcall")      # 10
    send("!net extend 15")     # 12
    send("!net close")         # 14: closes; its closing message is the answer
    send("!net drill 99999")   # 16
    send("!net drill 5")       # 18
    send("!net stop")          # 20
    assert [text for _, text in r.answers()] == [
        "@KJ5HST No net open.",
        "@KJ5HST Already open: KD5DX Mesh Net until 8:02 PM.",
        "@KJ5HST Usage: !net extend minutes (1-720)",
        "@KJ5HST " + HELP,
        "@KJ5HST Roll call (1): AI5KC",
        "@KJ5HST Extended: open until 8:17 PM.",
        "@KJ5HST Usage: !net drill [minutes, 1-720]",
        "@KJ5HST Stopped. Nothing more will be sent.",
    ]
    assert [e.data["status"] for e in r.events("net.closed")] == ["closed_early", "stopped"]
    assert any(isinstance(a, Silence) for _, a in r.log)
    assert [t for _, t in r.sends()][-1].startswith("EMCOM EXERCISE ")      # the exercise's opening; STOP sent no closing
    assert all(len((BOT + ": " + t).encode()) <= 160 for _, t in r.answers())
    r.assert_valid()


# ---- emergency nets take the emergency net control list (contract 1.1) ----------------------

EMERGENCY_ONLY = "Emergency nets are limited to the club's emergency net control list."
CLUB_KEY = "cc" * 32


def test_emergency_nets_take_the_emergency_list_on_the_channel():
    # Both are members; only KJ5HST is on the emergency list (example_json's default). On the
    # channel the list is checked against the callsign in the node's name.
    r = Run(config(occurrences=[]), now=T0)
    minute = iter(range(0, 60, 2))
    club = lambda text: r.command(text, T0 + next(minute) * MINUTE, name="KD5DX Club")  # noqa: E731
    me = lambda text: r.command(text, T0 + next(minute) * MINUTE)  # noqa: E731
    club("!net emergency 30")    # refused: not on the list
    me("!net emergency 30")      # opens
    club("!net status")          # anyone may ask
    club("!net extend 15")       # refused, and so are close and stop
    club("!net close")
    club("!net stop")
    me("!net close")             # closes
    club("!net open 30")         # every other net stays open to every member
    club("!net close")
    commands = [(e.data["from_call"], e.data["text"], e.data["accepted"], e.data["reason"]) for e in r.events("command")]
    assert [c for c in commands if not c[2]] == [
        ("KD5DX", "!net emergency 30", False, "not-emergency-control"),
        ("KD5DX", "!net extend 15", False, "not-emergency-control"),
        ("KD5DX", "!net close", False, "not-emergency-control"),
        ("KD5DX", "!net stop", False, "not-emergency-control"),
    ]
    assert len(commands) == 9
    assert [(e.data["kind"], e.data["opened_by"]) for e in r.events("net.opened")] == [
        ("emergency", "KJ5HST"), ("open", "KD5DX")]
    assert [e.data["status"] for e in r.events("net.closed")] == ["closed_early", "closed_early"]
    answers = [text for _, text in r.answers()]
    assert answers[0] == "@KD5DX " + EMERGENCY_ONLY
    assert answers[1].startswith("@KD5DX EMERGENCY declared. Net under emergency protocols until 8:02 PM")  # status
    assert answers[2:] == ["@KD5DX " + EMERGENCY_ONLY] * 3
    r.assert_valid()


def test_emergency_nets_take_the_emergency_list_from_the_console_and_its_result_says_so():
    r = Run(config(occurrences=[]), now=T0)
    cmd = lambda i, text, by: r.do(ConsoleCommand(i, text, by))  # noqa: E731
    cmd(1, "NET EMERGENCY 30", "KD5DX")   # refused
    cmd(2, "NET EMERGENCY 30", "kj5hst")  # opens: the list is compared in capitals
    cmd(3, "NET CLOSE", "KD5DX")          # refused
    cmd(4, "NET STATUS", "KD5DX")         # answered
    cmd(5, "NET OPEN", "KJ5HST")          # already open: not done
    cmd(6, "NET CLOSE", "KJ5HST")         # closes
    cmd(7, "NET CLOSE", "KD5DX")          # no net open: not done
    cmd(8, "hello", "KJ5HST")             # not a command: not done
    results = [(e.data["id"], e.data["accepted"]) for e in r.events("console.command")]
    assert results == [(1, False), (2, True), (3, False), (4, True), (5, False), (6, True), (7, False), (8, False)]
    replies = [e.data["reply"] for e in r.events("console.command")]
    assert replies[0] == replies[2] == EMERGENCY_ONLY
    assert replies[4].startswith("Already open") and replies[6] == "No net open."
    assert [e.data["opened_by"] for e in r.events("net.opened")] == ["KJ5HST"]
    r.assert_valid()


def test_a_website_older_than_contract_1_1_leaves_emergency_nets_to_every_operator():
    older = example_json([])
    del older["emergency_operators"]
    r = Run(NetConfig.parse(older), now=T0)
    r.command("!net emergency 30", name="KD5DX Club")
    r.do(ConsoleCommand(1, "NET CLOSE", "KD5DX"))
    assert [e.data["kind"] for e in r.events("net.opened")] == ["emergency"]
    assert [e.data["accepted"] for e in r.events("console.command")] == [True]
    r.assert_valid()


# ---- ARES nets turned off on the website (contract 1.6) ---------------------------------------

ARES_OFF_TEXT = "ARES nets are turned off for this station."


def test_with_ares_nets_off_exercises_and_emergency_nets_are_refused_on_the_channel():
    # KJ5HST is on the emergency list (example_json's default): the switch overrides the list.
    r = Run(config(occurrences=[], ares=False), now=T0)
    minute = iter(range(0, 60, 2))
    me = lambda text: r.command(text, T0 + next(minute) * MINUTE)  # noqa: E731
    me("!net exercise 30")   # refused
    me("!net drill 30")      # the other word for an exercise: refused
    me("!net emergency 30")  # refused
    me("!net help")          # names only the verbs that work
    me("!net open 30")       # an open net still opens, and closes
    me("!net close")
    commands = [(e.data["text"], e.data["accepted"], e.data["reason"]) for e in r.events("command")]
    assert [c for c in commands if not c[1]] == [
        ("!net exercise 30", False, "ares-off"),
        ("!net drill 30", False, "ares-off"),
        ("!net emergency 30", False, "ares-off"),
    ]
    assert [e.data["kind"] for e in r.events("net.opened")] == ["open"]
    answers = [text for _, text in r.answers()]
    assert answers[:3] == ["@KJ5HST " + ARES_OFF_TEXT] * 3
    assert answers[3].startswith("@KJ5HST Cmds: !net open [min], extend min")
    assert "exercise" not in answers[3] and "emergency" not in answers[3]
    r.assert_valid()


def test_with_ares_nets_off_the_console_is_refused_and_its_result_says_why():
    r = Run(config(occurrences=[], ares=False), now=T0)
    for i, text in enumerate(("NET EXERCISE 30", "NET DRILL 30", "NET EMERGENCY 30", "hello", "NET OPEN 30"), 1):
        r.do(ConsoleCommand(i, text, "KJ5HST"))
    results = [(e.data["accepted"], e.data["reply"]) for e in r.events("console.command")]
    assert results[:3] == [(False, ARES_OFF_TEXT)] * 3
    assert results[3][1].startswith("Not a command") and "exercise" not in results[3][1]
    assert results[4][0] is True
    assert [e.data["kind"] for e in r.events("net.opened")] == ["open"]
    r.assert_valid()


def test_an_ares_net_open_when_ares_nets_are_turned_off_runs_to_its_end():
    r = Run(config(occurrences=[]), now=T0)
    r.command("!net exercise 30", T0)
    r.do(ConfigUpdate(config(occurrences=[], ares=False)), T0 + MINUTE)
    r.command("!net extend 15", T0 + 2 * MINUTE)    # the open exercise may still be extended
    r.command("!net close", T0 + 4 * MINUTE)        # and closed
    r.command("!net exercise 30", T0 + 6 * MINUTE)  # a new one is refused
    assert [e.data["kind"] for e in r.events("net.opened")] == ["drill"]
    assert [e.data["closes_at"] for e in r.events("net.changed")] == [T0 + 45 * MINUTE]
    assert [e.data["status"] for e in r.events("net.closed")] == ["closed_early"]
    assert r.events("command")[-1].data["reason"] == "ares-off"
    r.assert_valid()


# ---- commands on the channel: once, rationed, and out of the net's record ---------------------

def test_a_command_the_mesh_delivers_twice_runs_once():
    r = Run(config(occurrences=[]), now=T0)
    r.command("!net open 30")
    twice = ChannelMessage("KJ5HST Terrell: !net extend 15", T0 // 1000 + 60)
    r.do(twice, T0 + MINUTE)
    r.do(twice, T0 + MINUTE + 3000)                 # the same message by another path
    assert [e.data["closes_at"] for e in r.events("net.changed")] == [T0 + 45 * MINUTE]
    assert len(r.events("command")) == 2 and len(r.answers()) == 1
    r.command("!net extend 15", T0 + 2 * MINUTE)    # sent again on purpose: a new message
    assert [e.data["closes_at"] for e in r.events("net.changed")] == [T0 + 45 * MINUTE, T0 + 60 * MINUTE]


def test_a_question_is_answered_once_per_sender_per_minute():
    r = Run(config(occurrences=[]), now=T0)
    r.command("!net status", T0)
    r.command("!net status", T0 + 30_000)                          # again inside the minute: not answered
    r.command("!net help", T0 + 40_000)                            # another question: answered
    r.command("!net status", T0 + 40_000, name="W5XYZ Sam")        # someone else: answered
    r.command("!net status", T0 + MINUTE)                          # a minute on: answered again
    assert [(round(t * 60), text.split(" ")[0]) for t, text in r.answers()] == [
        (0, "@KJ5HST"), (40, "@KJ5HST"), (40, "@W5XYZ"), (60, "@KJ5HST")]
    assert len(r.events("command")) == 5                            # every command still reaches the website
    assert any("asked STATUS again within a minute" in m for m in r.logs())
    r.assert_valid()


def test_six_answers_a_minute_then_one_busy_notice_per_rush():
    r = Run(config(occurrences=[]), now=T0)
    for i in range(ANSWERS_MAX + 3):
        r.command("!net status", T0 + i * 1000, name=f"W{i}XYZ")
    texts = [t for _, t in r.answers()]
    assert len(texts) == ANSWERS_MAX + 1                            # six answers, then the busy notice once
    assert texts[-1] == "@W6XYZ Busy: the station answers at most 6 requests a minute. Ask again in a minute."
    assert len(r.events("command")) == ANSWERS_MAX + 3              # every command still reaches the website
    assert sum("said busy once" in m for m in r.logs()) == 1
    assert sum("the busy notice has gone" in m for m in r.logs()) == 2
    r.command("!net status", T0 + MINUTE + 2000, name="W9XYZ")      # room again: answered
    assert r.answers()[-1][1].startswith("@W9XYZ Idle.")
    for i in range(ANSWERS_MAX + 1):                                # a later rush gets its own notice
        r.command("!net status", T0 + 5 * MINUTE + i * 1000, name=f"K{i}ABC")
    assert r.answers()[-1][1] == "@K6ABC Busy: the station answers at most 6 requests a minute. Ask again in a minute."
    assert sum("said busy once" in m for m in r.logs()) == 2
    assert all(len(f"{BOT}: {t}".encode()) <= 160 for _, t in r.answers())


@pytest.mark.parametrize("kind, help_starts, status_starts", [
    ("emergency", "EMERGENCY declared; emergency protocols in effect. Need help? Say what, where, how many.",
     "EMERGENCY declared. Net under emergency protocols until "),
    ("exercise", "EMCOM EXERCISE under emergency protocols. Need help (exercise)? Say what, where, how many.",
     "EMCOM EXERCISE. Net under emergency protocols until "),
])
def test_during_an_emergency_or_exercise_help_and_status_say_so_to_everyone(kind, help_starts, status_starts):
    r = Run(config(occurrences=[]), now=T0)
    r.command(f"!net {kind} 60", T0)
    r.command("!net help", T0 + MINUTE, name="W5XYZ Sam")             # a visitor
    r.command("!net help", T0 + MINUTE, name="KJ5HST Terrell")        # a member: the emergency, not the commands
    r.command("!net status", T0 + MINUTE, name="W5XYZ Sam")
    answers = [t for _, t in r.answers()]
    assert answers[0].startswith(f"@W5XYZ {help_starts}") and answers[1].startswith(f"@KJ5HST {help_starts}")
    assert answers[2].startswith(f"@W5XYZ {status_starts}")
    assert all(len(f"{BOT}: {t}".encode()) <= 160 for t in answers)
    r.command("!net close", T0 + 2 * MINUTE)
    r.command("!net help", T0 + 3 * MINUTE, name="KJ5HST Terrell")    # after it: the commands again
    assert r.answers()[-1][1].startswith("@KJ5HST Cmds: !net open|exercise|emergency")


def test_exercise_is_the_taught_word_and_drill_still_works():
    assert parse_command("!net exercise 30", bang=True) == ("DRILL", "30")
    assert parse_command("!net drill 30", bang=True) == ("DRILL", "30")
    r = Run(config(occurrences=[]), now=T0)
    r.command("!net exercise 10", T0)
    assert r.events("net.opened")[0].data["kind"] == "drill"
    assert r.events("command")[0].data["text"] == "!net exercise 10"


def test_an_emergency_status_fits_even_with_the_radio_and_internet_down():
    r = Run(config(occurrences=[]), now=T0)
    r.command("!net emergency 720", T0)
    r.engine.health = Health(radio="down", internet="refused by the website")
    r.command("!net status", T0 + MINUTE, name="KJ5ERL")
    (text,) = [t for _, t in r.answers()]
    assert text.startswith("@KJ5ERL EMERGENCY declared.") and len(f"{BOT}: {text}".encode()) <= 160


def test_a_control_confirmation_does_not_reset_a_spent_busy_notice():
    r = Run(config(occurrences=[]), now=T0)
    r.command("!net open 30", T0)
    for i in range(ANSWERS_MAX + 1):                                  # six answers, then the busy notice
        r.command("!net status", T0 + 1000 + i * 100, name=f"W{i}XYZ")
    assert r.answers()[-1][1].startswith("@W6XYZ Busy:")
    r.command("!net extend 15", T0 + 2000)                            # confirmed, past the cap
    r.command("!net status", T0 + 3000, name="K1ABC")                 # the rush's notice is spent: silence
    texts = [t for _, t in r.answers()]
    assert texts[-1].startswith("@KJ5HST") and sum("Busy" in t for t in texts) == 1


def test_a_command_over_the_limits_still_runs():
    r = Run(config(occurrences=[]), now=T0)
    for i in range(ANSWERS_MAX):
        r.command("!net status", T0, name=f"W{i}XYZ")
    r.command("!net open 30", T0 + 1000)
    r.command("!net extend 15", T0 + 2000)
    assert [e.data["closes_at"] for e in r.events("net.changed")] == [T0 + 1000 + 45 * MINUTE]
    assert r.answers()[-1][1].startswith("@KJ5HST") and "Busy" not in r.answers()[-1][1]   # net control is told
    assert len(r.answers()) == ANSWERS_MAX + 1
    r.command("!net status", T0 + 3000, name="W9XYZ")                # the rush still gets its one notice
    assert r.answers()[-1][1].startswith("@W9XYZ Busy:")
    assert r.sends()[0][1].startswith("KD5DX Mesh Net roll call is OPEN")   # the net's own messages are not rationed


def test_commands_and_answers_are_not_part_of_the_nets_record():
    r = Run()                                        # publish_messages is on: a comment would be published
    r.until(T0)
    r.say("AI5KC: !net qni AI5KC James", T0 + MINUTE)
    status = r.command("!net status", T0 + 2 * MINUTE)
    r.say("W5XYZ: good evening all", T0 + 3 * MINUTE)
    (answer,) = [a for a in status if isinstance(a, Send)]
    assert answer.record is None
    assert [(e.data["kind"], e.data["text"]) for e in r.events("net.message") if e.data["kind"] != "bot"] == [
        ("checkin", "!net qni AI5KC James"), ("comment", "good evening all")]
    command_id = message_id(r._ts, "KJ5HST Terrell: !net status")
    answer_id = message_id(answer.sender_ts, f"{BOT}: {answer.text}")
    checkin_id = r.events("net.message")[1].data["msg"]
    for msg in (command_id, answer_id, checkin_id):
        r.do(Heard(msg, 1, ("a1",)), T0 + 4 * MINUTE)
    assert [e.data["msg"] for e in r.events("net.reception")] == [checkin_id]
    r.assert_valid()


def test_a_command_is_heard_when_no_net_is_open():
    r = Run(config(occurrences=[]), now=T0)
    r.command("!net status")
    assert r.answers() == [(0, "@KJ5HST Idle. None scheduled. Radio ok, internet ok.")]
    assert r.events("net.message") == []


def test_checking_in_with_no_net_open_says_when_the_next_one_is():
    r = Run(now=T0 - 30 * MINUTE)
    r.say("AI5KC Jim: !net qni AI5KC Jim Hondo", T0 - 30 * MINUTE)
    r.say("AI5KC Jim: QNI AI5KC", T0 - 29 * MINUTE)        # the older form, with no net: chatter, as always
    assert r.answers() == [(-30, "@AI5KC No net open. Next: 2026-12-07 7:30 PM.")]
    assert r.events() == []
    r.until(T0 + MINUTE)
    r.say("AI5KC Jim: !net qni AI5KC Jim Hondo", T0 + MINUTE)
    assert len(r.answers()) == 1                     # during the net a check-in is never answered
    assert [(c["station"]) for c in r.engine.net["checkins"]] == ["AI5KC"]


@pytest.mark.parametrize("text, station", [
    ("KJ5HST (Terrell): !net qni KJ5HST Terrell Mico", "KJ5HST"),
    ("KJ5HST (Terrell): !NET QNI", "KJ5HST"),              # nothing after it: the node name's callsign
    ("KJ5HST (Terrell): “!net qni W5XYZ for Sam”", "W5XYZ"),
    ("GED-1: !net qni Alex Castroville", "GED-1"),       # no licence needed
    ("KJ5HST (Terrell): QNI KJ5HST Terrell Mico", "KJ5HST"),           # the older forms still count
    ("KJ5HST (Terrell): KJ5HST Terrell Mico #MCARCNET", "KJ5HST"),
])
def test_checking_in(text, station):
    r = Run()
    r.until(T0)
    r.do(ChannelMessage(text, T0 // 1000 + 60), T0 + MINUTE)
    assert [(e.data["kind"], e.data["station"]) for e in r.events("net.message") if e.data["kind"] != "bot"] == [
        ("checkin", station)]
    assert r.answers() == [] and r.events("command") == []
    r.assert_valid()


def test_a_direct_message_gets_a_pointer_to_the_channel_and_runs_nothing():
    r = Run(config(occurrences=[]), now=T0)
    operator(r)
    r.do(DirectMessage(OP_PREFIX, "NET OPEN 30"), T0)
    r.do(DirectMessage(OP_PREFIX, "help"), T0 + 5 * MINUTE)       # within 10 minutes: nothing
    r.do(DirectMessage("5a" * 6, "hello"), T0 + 5 * MINUTE)        # someone else: pointed too
    r.do(DirectMessage(OP_PREFIX, "?"), T0 + 10 * MINUTE)
    pointer = "Commands go on the #mcarc channel now: send !net help there."
    assert [(a.key, a.text) for _, a in r.log if isinstance(a, Reply)] == [
        (OP_PREFIX, pointer), ("5a" * 6, pointer), (OP_PREFIX, pointer)]
    assert r.events() == [] and r.sends() == [] and r.answers() == []


def test_help_lists_the_commands_for_a_member_and_says_how_to_check_in_for_anyone_else():
    r = Run(config(occurrences=[]), now=T0)
    r.command("!net help")
    r.command("!net", name="GED-1")                # "!net" alone is help
    r.command("!net help", name="W5XYZ Sam")
    assert [t for _, t in r.answers()] == [
        "@KJ5HST " + HELP,
        "@GED-1 This is KD5DX NetBot, the club's net station. During a net, check in with: !net qni CALL NAME CITY. "
        "mcarc.org/nets/mesh",
        "@W5XYZ This is KD5DX NetBot, the club's net station. During a net, check in with: !net qni CALL NAME CITY. "
        "mcarc.org/nets/mesh",
    ]
    assert all(len(f"{BOT}: {t}".encode()) <= 160 for _, t in r.answers())


def test_an_answer_drops_the_name_before_it_would_not_fit():
    r = Run(config(occurrences=[]), now=T0)
    r.command("!net status", name="Sam " + "x" * 110)      # no callsign: the answer would name the node
    (text,) = [t for _, t in r.answers()]
    assert text == "Idle. None scheduled. Radio ok, internet ok."
    r.command("!net status", T0 + MINUTE, name="KJ5HST " + "x" * 110)   # a callsign keeps it short
    assert r.answers()[-1][1].startswith("@KJ5HST Idle.")


def test_the_roll_call_on_the_channel_is_one_message_without_hidden_stations():
    r = Run(config(hidden_stations=["W9HID"]))
    r.until(T0)
    calls = [f"W{i}AB" for i in range(40)] + ["W9HID"]
    for i, call in enumerate(calls):
        r.say(f"{call}: !net qni {call}", T0 + i * 1000)
    r.command("!net rollcall", T0 + MINUTE)
    r.command("!net status", T0 + MINUTE, name="W5XYZ Sam")
    (roll, status) = [t for _, t in r.answers()]
    assert roll.startswith("@KJ5HST Roll call (40): W0AB W1AB") and roll.endswith(" more")
    assert "W9HID" not in roll and len(f"{BOT}: {roll}".encode()) <= 160
    assert ", 40 in." in status
    console = r.do(ConsoleCommand(1, "NET ROLLCALL", "KJ5HST"), T0 + 2 * MINUTE)
    assert "W9HID" in [e for e in console if isinstance(e, Emit)][0].data["reply"]   # officers see everyone


def test_state_saved_before_channel_commands_still_loads_and_keeps_the_pins_key():
    r = Run(config(occurrences=[]), now=T0)
    older = r.engine.state
    for key in ("commands", "answered", "answers"):
        del older[key]
    again = Run(config(occurrences=[]), now=T0, state=older)
    again.command("!net status")
    assert len(again.answers()) == 1
    assert "pins" in again.engine.state              # older code reads it: a rollback still loads


# ---- restarts, late openings, missed and skipped nets ------------------------------------------

def test_restart_inside_the_window_resumes_silently():
    r = Run()
    r.until(T0 + 10 * MINUTE)
    r.say("AI5KC: QNI AI5KC", T0 + 5 * MINUTE, ts=1796693700)
    saved = json.loads(json.dumps(r.engine.state))               # what the store keeps
    r2 = Run(state=saved, now=T0 + 12 * MINUTE)
    r2.say("AI5KC: QNI AI5KC", T0 + 12 * MINUTE, ts=1796693700)  # heard again after the restart: a duplicate
    r2.say("GED-1: QNI GN All", T0 + 13 * MINUTE)
    r2.until(T0 + 61 * MINUTE)
    assert r2.logs()[0] == f"resumed net {STATION}:{T0} silently"
    assert [t for t, _ in r2.sends()] == [30, 60]                # no second opening
    assert "2 checked in: AI5KC GED-1." in r2.sends()[-1][1]
    assert [e.data["station"] for e in r2.events("net.message") if e.data["kind"] != "bot"] == ["GED-1"]
    r2.assert_valid()


def test_a_station_that_starts_late_opens_late_with_the_time_left():
    r = Run(now=T0 + 20 * MINUTE)
    r.until(T0 + 61 * MINUTE)
    # Opened at the first tick (20:10); the announcement is halfway through what was left
    # (40:05), sent on the next 10-second tick.
    assert [t for t, _ in r.sends()] == pytest.approx([20 + 1 / 6, 40 + 1 / 6, 60])
    assert "OPEN until 8:30 PM" in r.sends()[0][1]
    assert r.events("net.opened")[0].data["opens_at"] == T0      # the net keeps its scheduled id and times
    assert any("opened 20 min late" in m for m in r.logs())


def test_fewer_than_ten_minutes_left_is_missed():
    r = Run(now=T0 + 51 * MINUTE)
    r.until(T0 + 61 * MINUTE)
    assert r.sends() == []
    closed = r.events("net.closed")
    assert len(closed) == 1 and closed[0].data["status"] == "missed"
    assert closed[0].data["closed_at"] == T0 + 60 * MINUTE and closed[0].data["net_slug"] == "mesh-net"
    r.assert_valid()


def test_down_for_the_whole_window_is_missed_once():
    r = Run(now=T0 - 60 * MINUTE)
    r.until(T0 - 59 * MINUTE)
    saved = r.engine.state
    r2 = Run(state=saved, now=T0 + 70 * MINUTE)
    r2.until(T0 + 75 * MINUTE)
    assert [e.data["status"] for e in r2.events("net.closed")] == ["missed"]
    r2.assert_valid()


def test_a_net_that_ended_before_the_station_ever_started_is_not_its_business():
    r = Run(now=T0 + 70 * MINUTE)
    r.until(T0 + 75 * MINUTE)
    assert r.events() == []


def test_a_scheduled_net_due_during_another_net_is_skipped():
    r = Run(now=T0 - 5 * MINUTE)
    r.command("!net drill 30")
    r.until(T0 + 61 * MINUTE)
    statuses = [(e.data["net"], e.data["status"]) for e in r.events("net.closed")]
    assert statuses == [(f"{STATION}:{T0}", "skipped"), (f"{STATION}:{T0 - 5 * MINUTE}", "closed")]
    assert len(r.events("net.opened")) == 1                      # the scheduled one did not open afterwards
    r.assert_valid()


def test_waits_for_the_clock_before_opening():
    r = Run()
    r.until(T0 + 30 * MINUTE, synced=False)
    assert r.sends() == []
    r.until(T0 + 31 * MINUTE)
    assert r.sends()[0][0] == pytest.approx(30 + 1 / 6)


def test_back_long_after_the_close_time_closes_without_a_message():
    r = Run()
    r.until(T0 + 10 * MINUTE)
    r2 = Run(state=r.engine.state, now=T0 + 70 * MINUTE)
    r2.do(Tick())
    assert r2.sends() == []
    assert r2.events("net.closed")[0].data == {"net": f"{STATION}:{T0}", "status": "closed",
                                               "closed_at": T0 + 60 * MINUTE, "checkins": 0}


def test_back_just_after_the_close_time_still_says_goodbye():
    r = Run()
    r.until(T0 + 10 * MINUTE)
    r2 = Run(state=r.engine.state, now=T0 + 63 * MINUTE)
    r2.do(Tick())
    assert r2.sends()[0][1].startswith("MCARC Mesh Net roll call CLOSED.")


def test_a_net_that_closed_while_the_station_was_down_is_missed_even_if_the_list_drops_it_first():
    # After a reboot the new config can arrive before the clock is set. The website stopped
    # listing the net when it closed (by the website's clock), but it was never recorded.
    r = Run(now=T0 - 60 * MINUTE)
    r.until(T0 - 59 * MINUTE)
    r2 = Run(state=r.engine.state, now=T0 + 70 * MINUTE)
    later = dict(OCC, date="2026-12-14", opens_at=T0 + 7 * 1440 * MINUTE, closes_at=T0 + (7 * 1440 + 60) * MINUTE)
    r2.do(ConfigUpdate(config(occurrences=[later], generated_at=T0 + 65 * MINUTE)))
    r2.do(Tick(clock_synced=False))
    assert r2.events() == []
    r2.do(Tick())
    r2.do(Tick(), T0 + 71 * MINUTE)
    assert [(e.data["net"], e.data["status"]) for e in r2.events("net.closed")] == [(f"{STATION}:{T0}", "missed")]
    assert r2.engine.state["orphans"] == []
    r2.assert_valid()


def test_a_cancelled_net_is_let_go():
    r = Run(now=T0 - 60 * MINUTE)
    r.do(ConfigUpdate(config(occurrences=[], generated_at=T0 - 60 * MINUTE)))   # officers removed tonight's net
    r.until(T0 + 61 * MINUTE)
    assert r.events() == [] and r.engine.state["orphans"] == []


def test_state_is_plain_json_and_version_checked():
    r = Run()
    r.until(T0 + MINUTE)
    assert json.loads(json.dumps(r.engine.state)) == r.engine.state
    with pytest.raises(ValueError):
        Engine(STATION, config(), now=T0, state=dict(r.engine.state, v=99))


# ---- commands from the website console ------------------------------------------------------

def test_a_console_command_runs_like_a_channel_command_but_answers_the_website():
    r = Run(config(occurrences=[]), now=T0)
    r.do(ConsoleCommand(7, "NET DRILL 10", "kj5hst"), T0)
    opened = r.events("net.opened")[0].data
    assert (opened["kind"], opened["opened_by"], opened["closes_at"]) == ("drill", "KJ5HST", T0 + 10 * MINUTE)
    assert r.sends()[0][1].startswith("EMCOM EXERCISE ")
    assert r.replies() == [] and r.answers() == []  # nothing goes back over the radio
    assert [e.data for e in r.events("console.command")] == [
        {"id": 7, "by": "KJ5HST", "text": "NET DRILL 10", "reply": "EmCom exercise open until 7:40 PM.", "accepted": True}]
    assert r.events("command") == [] and r.events("operator.pinned") == []
    r.assert_valid()


def test_a_console_command_handed_out_twice_runs_once():
    r = Run(config(occurrences=[]), now=T0)
    r.do(ConsoleCommand(7, "NET OPEN 30", "KJ5HST"), T0)
    assert r.do(ConsoleCommand(7, "NET OPEN 30", "KJ5HST"), T0 + 10_000) == []
    r.do(ConsoleCommand(8, "NET OPEN 30", "KJ5HST"), T0 + 20_000)
    assert [e.data["reply"] for e in r.events("console.command")] == [
        "Open net open until 8:00 PM.", "Already open: KD5DX Mesh Net until 8:00 PM."]
    assert len(r.events("net.opened")) == 1
    r.assert_valid()


def test_console_command_ids_survive_a_restart_and_older_state_still_loads():
    r = Run(config(occurrences=[]), now=T0)
    r.do(ConsoleCommand(7, "NET OPEN 30", "KJ5HST"), T0)
    again = Run(config(occurrences=[]), now=T0 + MINUTE, state=r.engine.state)
    assert [a for a in again.do(ConsoleCommand(7, "NET OPEN 30", "KJ5HST")) if not isinstance(a, Log)] == []
    older = r.engine.state
    del older["console"]  # saved by a station from before the console
    Run(config(occurrences=[]), now=T0, state=older).do(ConsoleCommand(9, "NET STATUS", "KJ5HST"))


def test_console_status_extend_rollcall_stop_and_nonsense_answer_in_the_event():
    r = Run(config(occurrences=[]), now=T0)
    cmd = lambda i, text: r.do(ConsoleCommand(i, text, "KJ5HST"))  # noqa: E731
    cmd(1, "NET STATUS")
    cmd(2, "NET OPEN 30")
    r.say("AI5KC: QNI AI5KC", T0 + MINUTE)
    cmd(3, "NET EXTEND 15")
    cmd(4, "NET ROLLCALL")
    cmd(5, "NET STOP")
    cmd(6, "hello")
    replies = [e.data["reply"] for e in r.events("console.command")]
    assert replies[0] == "Idle. None scheduled. Radio ok, internet ok."
    assert replies[1:5] == ["Open net open until 8:00 PM.", "Extended: open until 8:15 PM.", "Roll call (1): AI5KC",
                            "Stopped. Nothing more will be sent."]
    assert replies[5].startswith("Not a command: 'hello'. Cmds: ")
    assert any(isinstance(a, Silence) for _, a in r.log)
    assert r.replies() == []
    r.assert_valid()
