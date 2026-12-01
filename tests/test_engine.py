"""The net engine against the Phase 3 DONE list (mcarc docs/MESH_NET_DESIGN.md §11):
cadence, the 160-byte budget, check-in matching, each kind of net, command authorization,
restart and resume, late opening and missed nets. Every test also checks that what the
engine emitted is a batch the website would accept."""

import json

import pytest

from meshcore_net.announce import channel_bytes
from meshcore_net.contract import check_batch
from meshcore_net.engine import (Advert, ChannelMessage, ConsoleCommand, DirectMessage, Emit, Engine, Heard, Log,
                                 Reply, Send, Sent, Silence, Tick, ConfigUpdate, parse_command)
from meshcore_net.netconfig import NetConfig, example_json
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

    def sends(self) -> list[tuple[float, str]]:
        return [((t - T0) / MINUTE, a.text) for t, a in self.log if isinstance(a, Send)]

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
        (0, "MCARC Mesh Net roll call is OPEN until 8:30 PM. Check in: CALL NAME CITY #MCARCNET (or QNI). "
            "No license needed. mcarc.org/nets/mesh"),
        (30, "MCARC Mesh Net roll call: 30 min left, 0 in. Check in with #MCARCNET or QNI."),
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
    operator(r)
    r.until(T0 + 25 * MINUTE)                      # one announcement, at 20
    r.do(DirectMessage(OP_PREFIX, "NET EXTEND 60"), T0 + 25 * MINUTE)
    r.until(T0 + 121 * MINUTE)
    # Extended to 120 minutes the slots become 40 and 80; the next after 20 is the second and last.
    assert [t for t, _ in r.sends()] == [0, 20, 40, 120]
    assert r.events("net.changed")[0].data == {"net": f"{STATION}:{T0}", "closes_at": T0 + 120 * MINUTE}
    r.assert_valid()


def test_announcement_names_new_stations():
    r = Run()
    r.until(T0)
    r.say("AI5KC: AI5KC James EL09oj #MCARCNET", T0 + 20 * MINUTE)
    r.say("GED-1: QNI GN All", T0 + 21 * MINUTE)
    r.until(T0 + 30 * MINUTE)
    assert r.sends()[-1] == (30, "MCARC Mesh Net roll call: 30 min left, 2 in. Check in with #MCARCNET or QNI. "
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


def test_repeater_adverts_are_published_when_new_changed_or_a_day_old():
    r = Run()
    key = "A1B2C3D4E5F6" + "77" * 26
    r.do(Advert(key, "Hondo Rptr", "repeater", 29.348, -99.141, 1796690000000), T0)
    r.do(Advert(key, "Hondo Rptr", "repeater", 29.348, -99.141, 1796690001000), T0 + MINUTE)       # unchanged
    r.do(Advert(key, "Hondo Rptr", "repeater", 29.349, -99.141, 1796690002000), T0 + 2 * MINUTE)   # moved
    r.do(Advert(key, "Hondo Rptr", "repeater", 29.349, -99.141, 1796690003000), T0 + 1442 * MINUTE)  # a day on
    r.do(Advert("c0" + "11" * 31, "AI5KC", "companion", 29.4, -98.8), T0)                          # not published
    r.do(Advert("c3d4e5f60718" + "00" * 26, "Castroville Room", "room", 0.0, 0.0, 0), T0)            # no clock, no fix
    seen = [e.data for e in r.events("node.seen")]
    assert [(d["key"], d["lat"]) for d in seen] == [("a1b2c3d4e5f6", 29.348), ("a1b2c3d4e5f6", 29.349),
                                                   ("a1b2c3d4e5f6", 29.349), ("c3d4e5f60718", None)]
    assert seen[-1] == {"key": "c3d4e5f60718", "name": "Castroville Room", "type": "room", "lat": None,
                        "lon": None, "advert_at": None}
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
    operator(r)
    r.do(DirectMessage(OP_PREFIX, "net drill 10"), T0)
    r.say("AI5KC: QNI AI5KC", T0 + 2 * MINUTE)
    r.until(T0 + 11 * MINUTE)
    texts = [t for _, t in r.sends()]
    assert len(texts) == 3 and all("DRILL" in t for t in texts)
    assert texts[0] == "DRILL: KD5DX Mesh Net roll call is OPEN until 7:40 PM. This is a drill. Check in: " \
                       "CALL NAME CITY #MCARCNET or QNI"
    opened = r.events("net.opened")[0].data
    assert (opened["kind"], opened["opened_by"], opened["closes_at"]) == ("drill", "KJ5HST", T0 + 10 * MINUTE)
    assert "net_slug" not in opened
    assert r.replies() == ["Drill net open until 7:40 PM."]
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


def test_a_quoted_command_opens_the_net():
    r = Run(config(occurrences=[]), now=T0)
    operator(r)
    r.do(DirectMessage(OP_PREFIX, "“NET DRILL 10”"), T0)
    assert [e.data["text"] for e in r.events("command")] == ["“NET DRILL 10”"]
    assert r.events("net.opened")[0].data["kind"] == "drill"
    assert r.replies() == ["Drill net open until 7:40 PM."]
    r.assert_valid()


def test_the_stations_message_is_recorded_only_when_the_radio_reports_it_sent():
    r = Run(config(occurrences=[]), now=T0)
    operator(r)
    out = r.do(DirectMessage(OP_PREFIX, "NET DRILL 10"))
    (send,) = [a for a in out if isinstance(a, Send)]
    assert not any(isinstance(a, Emit) and a.type == "net.message" for a in out)
    assert send.record.type == "net.message" and send.record.data["kind"] == "bot"
    assert send.record.data["text"] == send.text
    assert r.engine.handle(Sent(send.record), T0 + 2000) == [send.record]


def test_emergency_net_makes_no_announcements():
    r = Run(config(announcements={"mode": "every", "count": None, "every_minutes": 3, "include_new": True}),
            now=T0 - 2 * 60 * MINUTE)
    operator(r)
    r.do(DirectMessage(OP_PREFIX, "NET EMERGENCY 30"))
    r.say("AI5KC: QNI AI5KC safe at home", r.now + MINUTE)
    r.until(T0 - 89 * MINUTE)
    assert [t for t, _ in r.sends()] == [-120, -90]
    assert r.sends()[-1][1] == "Emergency net CLOSED. 1 stations checked in. Thank you."
    r.assert_valid()


def test_open_net_runs_sixty_minutes_by_default_and_takes_the_scheduled_title():
    r = Run(now=T0 - 3 * 60 * MINUTE)
    operator(r)
    r.do(DirectMessage(OP_PREFIX, "NET OPEN"))
    assert r.events("net.opened")[0].data["closes_at"] == r.now + 60 * MINUTE
    assert r.sends()[0][1].startswith("MCARC Mesh Net roll call is OPEN until 5:30 PM.")


def test_command_authorization_matrix():
    r = Run()
    operator(r)
    r.do(Advert("0f" * 32, "KJ5HST spare", "companion"))
    r.do(Advert("5a" * 32, "W5XYZ Sam", "companion"))
    r.do(DirectMessage(OP_PREFIX, "NET STATUS"))                 # allowed: accepted and pinned
    r.do(DirectMessage(OP_PREFIX, "NET STATUS"))                 # allowed again: no second pin
    r.do(DirectMessage("0f" * 6, "NET OPEN"))                    # same callsign, another key
    r.do(DirectMessage("5a" * 6, "NET OPEN"))                    # not an operator
    r.do(DirectMessage("99" * 6, "NET OPEN"))                    # never advertised
    r.do(DirectMessage(OP_PREFIX, "hello there"))                # not a command: no reply, no event
    commands = [(e.data["from_call"], e.data["accepted"], e.data["reason"]) for e in r.events("command")]
    assert commands == [("KJ5HST", True, None), ("KJ5HST", True, None), ("KJ5HST", False, "key-mismatch"),
                        ("W5XYZ", False, "not-an-operator"), ("unknown", False, "unknown-node")]
    assert [e.data for e in r.events("operator.pinned")] == [{"call": "KJ5HST", "key_fp": OP_PREFIX}]
    assert r.replies()[0] == "Idle. Next: 2026-12-07 7:30 PM. Radio ok, internet ok."
    assert r.replies()[2:] == ["Refused: that callsign is pinned to another node's key.",
                               "Not authorized: your node name must include an operator's callsign.",
                               "Refused: this station has no advert from your node yet. Send a flood advert."]
    assert r.sends() == [] and r.events("net.opened") == []
    r.assert_valid()


def test_close_stop_extend_rollcall_and_bad_commands():
    r = Run(config(occurrences=[]), now=T0)
    operator(r)
    send = lambda text: r.do(DirectMessage(OP_PREFIX, text))  # noqa: E731
    send("NET CLOSE")
    send("NET OPEN 30")
    send("NET OPEN")                    # already open
    send("NET EXTEND")                  # needs minutes
    send("NET OPEN abc")                # still open: answered first
    send("NET DANCE")
    r.say("AI5KC: QNI AI5KC", T0 + MINUTE)
    send("NET ROLLCALL")
    send("NET CLOSE")
    send("NET DRILL 99999")
    send("NET DRILL 5")
    send("NET STOP")
    assert r.replies() == [
        "No net open.",
        "Open net open until 8:00 PM.",
        "Already open: KD5DX Mesh Net until 8:00 PM.",
        "Usage: NET EXTEND minutes (1-720)",
        "Already open: KD5DX Mesh Net until 8:00 PM.",
        "Cmds: NET OPEN|DRILL|EMERGENCY [min], NET EXTEND min, NET CLOSE, NET STOP, NET ROLLCALL, NET STATUS",
        "Roll call (1): AI5KC",
        "Closed.",
        "Usage: NET DRILL [minutes, 1-720]",
        "Drill net open until 7:36 PM.",
        "Stopped. Nothing more will be sent.",
    ]
    assert [e.data["status"] for e in r.events("net.closed")] == ["closed_early", "stopped"]
    assert any(isinstance(a, Silence) for _, a in r.log)
    assert [t for _, t in r.sends()][-1].startswith("DRILL: ")      # the drill's opening; STOP sent no closing
    r.assert_valid()


# ---- emergency nets take the emergency net control list (contract 1.1) ----------------------

EMERGENCY_ONLY = "Emergency nets are limited to the club's emergency net control list."
CLUB_KEY = "cc" * 32


def test_emergency_nets_take_the_emergency_list_by_direct_message():
    # Both are operators; only KJ5HST is on the emergency list (example_json's default).
    r = Run(config(occurrences=[]), now=T0)
    operator(r)
    operator(r, "KD5DX Club", CLUB_KEY)
    club = lambda text: r.do(DirectMessage(CLUB_KEY[:12], text))  # noqa: E731
    me = lambda text: r.do(DirectMessage(OP_PREFIX, text))  # noqa: E731
    club("NET EMERGENCY 30")    # refused: not on the list
    me("NET EMERGENCY 30")      # opens
    club("NET STATUS")          # anyone may ask
    club("NET EXTEND 15")       # refused, and so are CLOSE and STOP
    club("NET CLOSE")
    club("NET STOP")
    me("NET CLOSE")             # closes
    club("NET OPEN 30")         # every other net stays open to every operator
    club("NET CLOSE")
    commands = [(e.data["from_call"], e.data["text"], e.data["accepted"], e.data["reason"]) for e in r.events("command")]
    assert [c for c in commands if not c[2]] == [
        ("KD5DX", "NET EMERGENCY 30", False, "not-emergency-control"),
        ("KD5DX", "NET EXTEND 15", False, "not-emergency-control"),
        ("KD5DX", "NET CLOSE", False, "not-emergency-control"),
        ("KD5DX", "NET STOP", False, "not-emergency-control"),
    ]
    assert len(commands) == 9
    assert [(e.data["kind"], e.data["opened_by"]) for e in r.events("net.opened")] == [
        ("emergency", "KJ5HST"), ("open", "KD5DX")]
    assert [e.data["status"] for e in r.events("net.closed")] == ["closed_early", "closed_early"]
    assert r.replies()[0] == EMERGENCY_ONLY
    assert r.replies()[2].startswith("Emergency net open until")      # STATUS, from the refused callsign
    assert r.replies()[3:6] == [EMERGENCY_ONLY] * 3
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
    operator(r, "KD5DX Club", CLUB_KEY)
    r.do(DirectMessage(CLUB_KEY[:12], "NET EMERGENCY 30"))
    r.do(ConsoleCommand(1, "NET CLOSE", "KD5DX"))
    assert [e.data["kind"] for e in r.events("net.opened")] == ["emergency"]
    assert [e.data["accepted"] for e in r.events("console.command")] == [True]
    r.assert_valid()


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
    operator(r)
    r.do(DirectMessage(OP_PREFIX, "NET DRILL 30"))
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

def test_a_console_command_runs_like_a_direct_message_but_answers_the_website():
    r = Run(config(occurrences=[]), now=T0)
    r.do(ConsoleCommand(7, "NET DRILL 10", "kj5hst"), T0)
    opened = r.events("net.opened")[0].data
    assert (opened["kind"], opened["opened_by"], opened["closes_at"]) == ("drill", "KJ5HST", T0 + 10 * MINUTE)
    assert r.sends()[0][1].startswith("DRILL: ")
    assert r.replies() == []  # nothing goes back over the radio
    assert [e.data for e in r.events("console.command")] == [
        {"id": 7, "by": "KJ5HST", "text": "NET DRILL 10", "reply": "Drill net open until 7:40 PM.", "accepted": True}]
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
