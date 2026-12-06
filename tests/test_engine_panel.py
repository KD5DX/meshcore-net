"""The station's panel, as the engine sees it: buttons (PanelCommand) and Say (PanelSay).

The engine decides every one, as it decides the console's: it runs each request once, checks
that whoever pressed is on the club's net control list (and on the emergency list where that
applies), and answers the panel, never the air. A Say goes on the channel as the station, with
the callsign of whoever typed it in front: during a net it is part of the net's record with who
typed it, outside a net it is recorded nowhere, and it never spends the net's own announcements."""

from __future__ import annotations

from test_engine import BOT, STATION, T0, Run, config

from meshcore_net.announce import MESSAGE_MAX_BYTES, channel_bytes
from meshcore_net.checkin import message_id
from meshcore_net.contract import check_batch
from meshcore_net.engine import (Emit, Engine, Health, Log, PanelAnswer, PanelCommand, PanelSay, Send, Tick)
from meshcore_net.schedule import MINUTE


def answers(actions) -> list[PanelAnswer]:
    return [a for a in actions if isinstance(a, PanelAnswer)]


def sends(actions) -> list[Send]:
    return [a for a in actions if isinstance(a, Send)]


def press(run: Run, req_id: str, text: str, by: str = "KJ5HST", at: int | None = None):
    return run.do(PanelCommand(req_id, text, by), at)


def say(run: Run, req_id: str, text: str, by: str = "KJ5HST", at: int | None = None):
    return run.do(PanelSay(req_id, text, by), at)


def exercise_open(run: Run) -> None:
    press(run, "open-1", "NET EXERCISE 40")
    assert run.engine.net is not None and run.engine.net["kind"] == "drill"


# ---- buttons ----------------------------------------------------------------------------------

def test_a_button_opens_an_exercise_once_however_often_the_request_arrives():
    run = Run(config(occurrences=()))
    first = press(run, "r1", "NET EXERCISE 40")
    [answer] = answers(first)
    assert answer.accepted and answer.reply.startswith("EmCom exercise open until")
    assert sends(first)[0].text.startswith("EMCOM EXERCISE")  # the net's own opening: not an answer
    command = run.events("command")
    assert [e.data for e in command] == [{"from_call": "KJ5HST", "text": "NET EXERCISE 40", "accepted": True,
                                          "reason": None, "via": "panel"}]
    again = press(run, "r1", "NET EXERCISE 40")  # a Wi-Fi retry, or a double tap
    assert again == [PanelAnswer("r1", answer.reply, True)]
    assert len(run.events("command")) == 1 and len(run.events("net.opened")) == 1


def test_a_callsign_not_on_the_net_control_list_is_refused_whatever_the_pin_says():
    run = Run(config(occurrences=()))
    actions = press(run, "r1", "NET OPEN 30", by="W5XYZ")
    [answer] = answers(actions)
    assert not answer.accepted and "not on the club's net control list" in answer.reply
    assert run.engine.net is None and not sends(actions)
    assert run.events("command")[0].data | {} == {"from_call": "W5XYZ", "text": "NET OPEN 30", "accepted": False,
                                                  "reason": "not-an-operator", "via": "panel"}


def test_with_ares_nets_off_the_exercise_and_emergency_buttons_are_refused():
    run = Run(config(occurrences=(), ares=False))
    for req_id, text in (("r1", "NET EXERCISE 40"), ("r2", "NET EMERGENCY 40")):
        [answer] = answers(press(run, req_id, text))
        assert not answer.accepted and answer.reply == "ARES nets are turned off for this station."
    assert run.engine.net is None
    assert [e.data["reason"] for e in run.events("command")] == ["ares-off", "ares-off"]
    [opened] = answers(press(run, "r3", "NET OPEN 30"))
    assert opened.accepted and run.engine.net["kind"] == "open"


def test_an_emergency_net_takes_a_callsign_on_the_emergency_list():
    run = Run(config(occurrences=()))  # operators KD5DX and KJ5HST; emergency: KJ5HST
    [refused] = answers(press(run, "r1", "NET EMERGENCY 60", by="KD5DX"))
    assert not refused.accepted and run.engine.net is None
    assert run.events("command")[-1].data["reason"] == "not-emergency-control"
    [opened] = answers(press(run, "r2", "NET EMERGENCY 60", by="KJ5HST"))
    assert opened.accepted and run.engine.net["kind"] == "emergency"
    [close] = answers(press(run, "r3", "NET CLOSE", by="KD5DX"))  # and to close one
    assert not close.accepted and run.engine.net is not None


def test_extend_close_and_status_answer_the_panel_and_say_nothing_on_the_air_in_answer():
    run = Run(config(occurrences=()))
    exercise_open(run)
    closes = run.engine.net["closes_at"]
    actions = press(run, "r2", "NET EXTEND 15")
    assert answers(actions)[0].accepted and run.engine.net["closes_at"] == closes + 15 * MINUTE
    assert not sends(actions)
    status = press(run, "r3", "NET STATUS")
    assert answers(status)[0].reply.startswith("EMCOM EXERCISE") and not sends(status)
    closing = press(run, "r4", "NET CLOSE")
    assert answers(closing)[0].accepted and run.engine.net is None
    assert [s.text for s in sends(closing)][0].startswith("EMCOM EXERCISE")  # the net's own closing


def test_no_net_opens_from_the_panel_while_the_radio_is_down():
    run = Run(config(occurrences=()))
    run.do(Health(radio="down", internet="ok"))
    [answer] = answers(press(run, "r1", "NET OPEN 30"))
    assert not answer.accepted and "radio is not connected" in answer.reply and run.engine.net is None


def test_a_word_the_panel_does_not_offer_is_refused():
    run = Run(config(occurrences=()))
    [answer] = answers(press(run, "r1", "NET ROLLCALL"))
    assert not answer.accepted and "Not a panel command" in answer.reply


# ---- Say --------------------------------------------------------------------------------------

def test_a_say_during_a_net_is_in_its_record_with_who_typed_it_and_spends_no_announcement():
    run = Run(config(occurrences=()))
    exercise_open(run)
    spent = run.engine.net["sent"]
    actions = say(run, "s1", "Shelter at the high school needs water")
    [send] = sends(actions)
    assert send.text == "(KJ5HST) Shelter at the high school needs water" and answers(actions)[0].accepted
    assert send.record.type == "net.message"
    assert {k: send.record.data[k] for k in ("kind", "sender", "by", "text")} == {
        "kind": "bot", "sender": BOT, "by": "KJ5HST", "text": "(KJ5HST) Shelter at the high school needs water"}
    # the record's id is the id of what went on the air, so the copies the station hears match it
    on_air = f"{BOT}: (KJ5HST) Shelter at the high school needs water"
    assert send.record.data["msg"] == message_id(send.sender_ts, on_air)
    assert run.engine.net["sent"] == spent


def test_a_say_goes_on_the_air_with_the_callsign_of_whoever_typed_it_in_front():
    run = Run(config(occurrences=()))
    for i, by in enumerate(["KJ5HST", " kd5dx "]):
        [send] = sends(say(run, f"s{i}", "  Club party Saturday at 11  ", by=by))
        assert send.text == f"({by.strip().upper()}) Club party Saturday at 11"


def test_a_say_outside_a_net_goes_out_and_is_recorded_nowhere():
    run = Run(config(occurrences=()))
    actions = say(run, "s1", "Testing the station")
    [send] = sends(actions)
    assert send.record is None and not [a for a in actions if isinstance(a, Emit)]
    assert any(isinstance(a, Log) and "KJ5HST" in a.message for a in actions)  # the journal names who


def test_a_say_too_long_is_refused_never_cut():
    run = Run(config(occurrences=()))
    room = MESSAGE_MAX_BYTES - channel_bytes(BOT, "(KJ5HST) ")
    assert sends(say(run, "s1", "x" * room))  # exactly 160 bytes with the name and the callsign: goes
    actions = say(run, "s2", "x" * (room + 1))
    [answer] = answers(actions)
    assert not sends(actions) and not answer.accepted and "Too long: 161 bytes" in answer.reply


def test_a_say_must_be_one_line_from_someone_on_the_list():
    run = Run(config(occurrences=()))
    for i, (text, by) in enumerate([("two\nlines", "KJ5HST"), ("tab\there", "KJ5HST"), ("   ", "KJ5HST"),
                                    ("hello", "W5XYZ")]):
        actions = say(run, f"s{i}", text, by=by)
        assert not sends(actions) and not answers(actions)[0].accepted, text


def test_says_are_limited_to_six_a_minute():
    run = Run(config(occurrences=()))
    for i in range(6):
        assert sends(say(run, f"s{i}", f"message {i}", at=run.now + 1000))
    [answer] = answers(say(run, "s6", "one too many", at=run.now + 1000))
    assert not answer.accepted and "6 messages a minute" in answer.reply
    assert sends(say(run, "s7", "a minute later", at=run.now + MINUTE))


def test_a_say_is_refused_while_the_radio_is_down():
    run = Run(config(occurrences=()))
    run.do(Health(radio="down", internet="ok"))
    actions = say(run, "s1", "anyone?")
    assert not sends(actions) and "radio is not connected" in answers(actions)[0].reply


def test_a_say_retried_runs_once():
    run = Run(config(occurrences=()))
    assert sends(say(run, "s1", "once"))
    assert say(run, "s1", "once") == [PanelAnswer("s1", "On its way to the channel.", True)]


# ---- the contract and saved state --------------------------------------------------------------

def test_panel_events_meet_contract_1_5():
    run = Run(config(occurrences=()))
    exercise_open(run)
    say(run, "s1", "Shelter at the high school needs water")
    press(run, "r2", "NET OPEN 30", by="W5XYZ")
    events = [{"seq": i + 1, "type": e.type, "at": e.at, "data": e.data} for i, e in enumerate(run.events())]
    assert check_batch({"schema": 1, "station": STATION, "events": events}, STATION) == []
    bad = dict(events[0], data=dict(events[0]["data"], via="phone")) if events[0]["type"] == "command" else None
    assert bad is not None and check_batch({"schema": 1, "station": STATION, "events": [bad]}, STATION)


def test_state_saved_before_the_panel_had_controls_still_loads():
    old = Engine(STATION, config(occurrences=()), now=T0).state
    del old["panel"], old["says"]
    run = Run(config(occurrences=()), state=old)
    assert answers(press(run, "r1", "NET STATUS"))[0].accepted
    run.do(Tick())


import os  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402


@pytest.mark.skipif(not os.environ.get("MCARC_DIR"), reason="set MCARC_DIR to a KD5DX/mcarc checkout with "
                                                           "node_modules to check with the website's validator")
def test_the_website_accepts_the_panels_events(tmp_path):
    from test_contract import website_problems
    run = Run(config(occurrences=()))
    exercise_open(run)
    say(run, "s1", "Shelter at the high school needs water")
    press(run, "r2", "NET OPEN 30", by="W5XYZ")
    events = [{"seq": i + 1, "type": e.type, "at": e.at, "data": e.data} for i, e in enumerate(run.events())]
    assert {e["type"] for e in events} >= {"command", "net.opened", "net.message"}
    body = {"schema": 1, "station": STATION, "events": events}
    assert website_problems(Path(os.environ["MCARC_DIR"]), [(body, STATION)], tmp_path) == [[]]


# ---- a command typed in Say (the operator, 2026-12-05: "Run it, answer on the air") ----------

def test_a_command_typed_in_say_goes_out_and_runs_as_its_typists_answered_on_the_channel():
    run = Run(config(occurrences=()))
    actions = say(run, "s1", "!net status")
    texts = [s.text for s in sends(actions)]
    assert texts[0] == "(KJ5HST) !net status"  # as typed, as before
    assert texts[1].startswith("@KJ5HST Idle.") and len(texts) == 2  # then the station's answer, on the air
    assert answers(actions)[0].accepted
    assert run.events("command")[-1].data == {"from_call": "KJ5HST", "text": "!net status", "accepted": True,
                                             "reason": None, "via": "panel"}
    opened = say(run, "s2", "!net open 30", at=run.now + MINUTE)
    assert run.engine.net is not None and len(run.events("net.opened")) == 1
    assert sends(opened)[0].text == "(KJ5HST) !net open 30"
    run.assert_valid()


def test_a_say_that_is_not_a_command_or_is_a_check_in_is_only_said():
    run = Run(config(occurrences=()))
    for i, text in enumerate(["net starts at 7:30", "!net qni KJ5HST Terrell Castroville", "!netting"]):
        actions = say(run, f"s{i}", text, at=run.now + i * MINUTE)
        assert [s.text for s in sends(actions)] == [f"(KJ5HST) {text}"], text
    assert run.events("command") == []


def test_a_say_carrying_the_ares_passcode_is_refused_and_nothing_goes_on_the_air():
    run = Run(config(occurrences=()))
    for i, text in enumerate(["!net activate 1234 emergency KJ5HST 90 Flooding", "!NET ncs 1234 KG5OMX"]):
        actions = say(run, f"s{i}", text)
        [answer] = answers(actions)
        assert not sends(actions) and not answer.accepted and answer.reply.startswith("Never on the air"), text
    assert run.events("command") == []
