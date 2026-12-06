"""Contract 1.12: a ``!net`` command an officer types on the website's console runs as if they had
sent it on the channel (the operator, 2026-12-05: "I would like !net commands run from the
console to execute as if run from anywhere else"). It goes on the air first with their callsign
in parentheses, ``(KJ5HST) !net news 4``; it runs under the channel's rules as theirs; the
station answers on the channel; and the console's reply holds the same answers. ``!net qni CALL``
checks CALL in to the open net, entered by the officer. The buttons (``NET …``) still answer on
the console only, and nothing that carries the ARES passcode goes on the air."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from test_engine import BOT, T0, Run, config
from test_engine_bulletin import run as with_bulletin
from test_engine_panel import say
from test_engine_upgrade import hold, idle

from meshcore_net.announce import MESSAGE_MAX_BYTES, channel_bytes
from meshcore_net.checkin import message_id
from meshcore_net.engine import (SAYS_PER_MINUTE, ConsoleCommand, Health, Heard, Send, UpgradeFiles, said_by)
from meshcore_net.schedule import MINUTE
from meshcore_net.upgrade import UPGRADING_TEXT


def typed(r: Run, i: int, text: str, by: str = "KJ5HST", at: int | None = None) -> tuple[list[str], dict]:
    """The console's command ``i``: what went on the air, and the ``console.command`` result."""
    actions = r.do(ConsoleCommand(i, text, by), at)
    return [a.text for a in actions if isinstance(a, Send)], r.events("console.command")[-1].data


def idle_at_t0() -> Run:
    return Run(config(occurrences=[]), now=T0)


def members(r: Run) -> list:
    """The net's messages other than the station's own (its opening, its announcements)."""
    return [e for e in r.events("net.message") if e.data["kind"] != "bot"]


def test_the_callsign_goes_on_the_air_in_parentheses():
    assert said_by("KJ5HST", "!net news 4") == "(KJ5HST) !net news 4"


def test_a_typed_command_is_said_then_answered_on_the_channel_and_the_console_gets_the_same_answer():
    r = idle_at_t0()
    said, result = typed(r, 1, "!net status")
    assert said == ["(KJ5HST) !net status", "@KJ5HST Idle. None scheduled. Radio ok, internet ok."]
    assert result == {"id": 1, "by": "KJ5HST", "text": "!net status", "reply": said[1], "accepted": True}
    assert r.events("command") == []  # a console command is reported as its console.command only
    # A button still answers on the console only.
    button, result = typed(r, 2, "NET STATUS", at=T0 + MINUTE)
    assert button == [] and result["reply"] == "Idle. None scheduled. Radio ok, internet ok."
    r.assert_valid()


def test_news_and_events_typed_on_the_console_are_read_out_on_the_channel():
    r = with_bulletin()
    said, result = typed(r, 1, "!net news 2")
    assert said[0] == "(KJ5HST) !net news 2" and said[1].startswith("@KJ5HST Open Source AMBE")
    assert (result["reply"], result["accepted"]) == (said[1], True)
    said, result = typed(r, 2, "!net news 9", at=r.now + MINUTE)
    assert said[1] == "@KJ5HST Usage: !net news [1-5]" and not result["accepted"]
    said, result = typed(r, 3, "!net events", at=r.now + MINUTE)
    assert said[1].startswith("@KJ5HST Mon 12/7 7:30PM MCARC MeshCore Net") and result["accepted"]
    r.assert_valid()


def test_open_typed_on_the_console_opens_as_theirs_and_the_nets_opening_is_the_answer():
    r = idle_at_t0()
    said, result = typed(r, 1, "!net open 30")
    [opened] = r.events("net.opened")
    assert (opened.data["kind"], opened.data["opened_by"]) == ("open", "KJ5HST")
    assert said[0] == "(KJ5HST) !net open 30" and len(said) == 2
    assert result["reply"] == said[1] and result["accepted"]  # the net's own opening message
    said, result = typed(r, 2, "!net open 30", at=T0 + MINUTE)
    assert said == ["(KJ5HST) !net open 30", "@KJ5HST Already open: KD5DX Mesh Net until 8:00 PM."]
    assert not result["accepted"] and len(r.events("net.opened")) == 1
    r.assert_valid()


def test_a_command_typed_during_a_net_is_kept_out_of_its_record_copies_included():
    r = idle_at_t0()
    typed(r, 1, "!net open 30")
    at = T0 + MINUTE
    said, _ = typed(r, 2, "!net rollcall", at=at)
    mid = message_id(at // 1000, f"{BOT}: {said[0]}")
    assert mid in r.engine.net["unpublished"]
    r.do(Heard(mid, 1, ("a1",)))
    assert r.events("net.reception") == [] and members(r) == []


def test_the_channels_rules_apply_as_from_that_callsign():
    r = idle_at_t0()
    said, result = typed(r, 1, "!net open 30", by="W5XYZ")  # not on the club's net control list
    assert said[1] == "@W5XYZ Not authorized: your node name must include a member's callsign."
    assert not result["accepted"] and r.engine.net is None
    said, result = typed(r, 2, "!net status", by="W5XYZ")  # anyone may ask, as on the channel
    assert said[1].startswith("@W5XYZ Idle.") and result["accepted"]


def test_a_check_in_typed_on_the_console_is_entered_by_the_officer():
    r = idle_at_t0()
    typed(r, 1, "!net open 30")
    net = r.engine.net["id"]
    at = T0 + MINUTE
    said, result = typed(r, 2, "!net qni N0CALL Bob Castroville EL09", at=at)
    assert said == ["(KJ5HST) !net qni N0CALL Bob Castroville EL09"]  # a check-in has no answer, as on the channel
    assert (result["reply"], result["accepted"]) == ("Checked in: N0CALL, entered by KJ5HST.", True)
    [msg] = members(r)
    mid = message_id(at // 1000, f"{BOT}: {said[0]}")  # the message that went on the air
    assert {k: v for k, v in msg.data.items() if k != "loc"} == {
        "net": net, "msg": mid, "sender": BOT, "text": "!net qni N0CALL Bob Castroville EL09", "kind": "checkin",
        "station": "N0CALL", "grid": "EL09", "hops": None, "snr": None, "by": "KJ5HST"}
    assert [c["station"] for c in r.engine.net["checkins"]] == ["N0CALL"]
    r.do(Heard(mid, 1, ("a1",)))  # its copies heard back are its receptions
    assert [e.data["msg"] for e in r.events("net.reception")] == [mid]

    _, result = typed(r, 3, "!net qni N0CALL", at=at + MINUTE)
    assert (result["reply"], result["accepted"]) == ("N0CALL is already checked in.", False)
    _, result = typed(r, 4, "!net qni Terrell Castroville", at=at + 2 * MINUTE)  # no callsign: the officer
    assert result["reply"] == "Checked in: KJ5HST, entered by KJ5HST."
    assert [c["station"] for c in r.engine.net["checkins"]] == ["N0CALL", "KJ5HST"]
    r.assert_valid()


def test_a_check_in_typed_with_no_net_open_is_answered_on_the_channel():
    r = idle_at_t0()
    said, result = typed(r, 1, "!net qni N0CALL")
    assert said == ["(KJ5HST) !net qni N0CALL", "@KJ5HST No net open. None scheduled."]
    assert (result["reply"], result["accepted"]) == (said[1], False)
    assert members(r) == []


def test_a_question_asked_again_within_a_minute_is_said_but_answered_once_and_the_console_says_why():
    r = idle_at_t0()
    typed(r, 1, "!net status")
    said, result = typed(r, 2, "!net status", at=T0 + 10_000)
    assert said == ["(KJ5HST) !net status"]
    assert result["reply"] == "Not answered on the channel: 'KJ5HST' asked STATUS again within a minute"


def test_the_passcode_verbs_never_go_on_the_air_and_keep_their_console_meaning():
    r = idle_at_t0()
    for i, text in enumerate(["!net activate 1234 emergency KJ5HST 90 Flooding", "!NET ncs 1234 KG5OMX"], 1):
        said, result = typed(r, i, text)
        assert said == [] and not result["accepted"], text
    assert r.engine.net is None and members(r) == []


def test_what_cannot_go_on_the_air_is_refused_and_nothing_is_said():
    r = idle_at_t0()
    room = MESSAGE_MAX_BYTES - channel_bytes(BOT, "(KJ5HST) ")
    said, result = typed(r, 1, "!net " + "x" * (room - 5))  # exactly 160 bytes: goes, and gets the help
    assert len(said) == 2 and channel_bytes(BOT, said[0]) == MESSAGE_MAX_BYTES
    said, result = typed(r, 2, "!net " + "x" * (room - 4))
    assert said == [] and not result["accepted"] and result["reply"].startswith("Too long: 161 bytes")
    said, result = typed(r, 3, "!net status\n!net open 30")
    assert said == [] and result["reply"] == "Say it on one line, with no control characters."
    r.engine.health = Health(radio="lost")
    said, result = typed(r, 4, "!net status")
    assert said == [] and result["reply"] == "The radio is not connected."


def test_the_console_and_the_panels_say_share_one_limit_on_the_air():
    r = idle_at_t0()
    for i in range(SAYS_PER_MINUTE - 1):
        say(r, f"s{i}", f"hello {i}")
    said, result = typed(r, 1, "!net help", at=T0 + 1000)
    assert said[0] == "(KJ5HST) !net help" and result["accepted"]
    said, result = typed(r, 2, "!net status", at=T0 + 2000)
    assert said == [] and result["reply"] == f"At most {SAYS_PER_MINUTE} messages a minute: wait a moment."
    said, _ = typed(r, 3, "!net status", at=T0 + MINUTE + 1000)
    assert said[0] == "(KJ5HST) !net status"


def test_no_net_opens_from_a_typed_command_while_the_station_upgrades():
    r = idle()
    r.do(UpgradeFiles(hold(), None))
    said, result = typed(r, 1, "!net open 30")
    assert said == ["(KJ5HST) !net open 30", f"@KJ5HST {UPGRADING_TEXT}"]
    assert not result["accepted"] and r.engine.net is None


@pytest.mark.skipif(not os.environ.get("MCARC_DIR"), reason="set MCARC_DIR to a KD5DX/mcarc checkout with "
                                                           "node_modules to check with the website's validator")
def test_the_website_accepts_the_events_of_typed_commands(tmp_path):
    from test_contract import STATION, website_problems
    r = idle_at_t0()
    typed(r, 1, "!net open 30")
    typed(r, 2, "!net qni N0CALL Bob Castroville EL09", at=T0 + MINUTE)
    typed(r, 3, "!net qni N0CALL", at=T0 + 2 * MINUTE)
    typed(r, 4, "!net rollcall", at=T0 + 3 * MINUTE)
    events = [{"seq": i + 1, "type": e.type, "at": e.at, "data": e.data} for i, e in enumerate(r.events())]
    assert {e["type"] for e in events} >= {"console.command", "net.opened", "net.message"}
    body = {"schema": 1, "station": STATION, "events": events}
    assert website_problems(Path(os.environ["MCARC_DIR"]), [(body, STATION)], tmp_path) == [[]]
