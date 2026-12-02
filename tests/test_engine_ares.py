"""ARES nets with a website from contract 1.8: the Emergency Coordinator activates one by direct
message with the station's passcode (checked and masked before the engine, `aresgate`), names
the net control, and may hand the net over or close it; the net control runs it by direct
message, their first one fixing their node. Nothing else opens an ARES net, and nothing else
runs an activated one."""

from __future__ import annotations

from test_engine import T0, Run, config
from test_engine_panel import answers, press

from meshcore_net.engine import Advert, ConsoleCommand, DirectMessage, Reply, Send
from meshcore_net.netconfig import NetConfig, example_json
from meshcore_net.schedule import MINUTE

EC = "e1488e01aabb"
NCS = "a1b2c3d4e5f6"
OTHER = "0a0b0c0d0e0f"
MASK = "••••"


def ares(**over):
    return config(occurrences=[], **{"ares": True, "ares_coordinators": ["KI5VKS"], **over})


def heard(r: Run, key: str, name: str):
    r.do(Advert(key=key + "00" * 26, name=name, type="companion"))


def dm(r: Run, key: str, text: str, at: int | None = None, passcode: str | None = None, sent: int | None = None):
    at = r.now if at is None else at
    return r.do(DirectMessage(key, text, at=at if sent is None else sent, passcode=passcode), at)


def replies(actions) -> list[str]:
    return [a.text for a in actions if isinstance(a, Reply)]


def ready() -> Run:
    r = Run(ares(), now=T0)
    heard(r, EC, "KI5VKS Elwin")
    heard(r, NCS, "KJ5HST Terrell")
    return r


def activate(r: Run, text: str = f"!net activate {MASK} emergency KJ5HST 90 Flooding on the Medina", **kw):
    return dm(r, EC, text, passcode=kw.pop("passcode", "ok"), **kw)


def test_the_coordinator_activates_an_emergency_net_naming_the_net_control():
    r = ready()
    out = activate(r)
    [opened] = r.events("net.opened")
    assert {k: opened.data.get(k) for k in (
        "kind", "opened_by", "activated_by", "activated_node", "ncs", "ncs_node", "purpose")} == {
        "kind": "emergency", "opened_by": "KI5VKS", "activated_by": "KI5VKS", "activated_node": EC,
        "ncs": "KJ5HST", "ncs_node": NCS, "purpose": "Flooding on the Medina"}
    assert any(isinstance(a, Send) and a.text.startswith("EMERGENCY NET open") for a in out)
    assert replies(out) == ["Emergency net open until 9:00 PM. Net control KJ5HST, node a1b2c3d4e5f6."]
    [cmd] = r.events("command")
    assert cmd.data == {"from_call": "KI5VKS", "key_fp": EC, "text": f"!net activate {MASK} emergency KJ5HST 90 "
                        "Flooding on the Medina", "accepted": True, "reason": None, "via": "dm"}
    r.assert_valid()


def test_an_exercise_and_a_net_control_whose_node_is_not_known_yet():
    r = Run(ares(), now=T0)
    heard(r, EC, "KI5VKS Elwin")
    out = activate(r, f"!net activate {MASK} exercise N5VYS")
    [opened] = r.events("net.opened")
    assert (opened.data["kind"], opened.data["ncs"], opened.data.get("ncs_node")) == ("drill", "N5VYS", None)
    assert replies(out)[0].endswith("Net control N5VYS: their first direct message fixes their node.")
    r.assert_valid()


def test_each_refusal_says_why_and_opens_nothing():
    cases = [
        (dict(passcode="wrong"), "wrong-passcode", "Wrong passcode."),
        (dict(passcode="unset"), "no-passcode", "No ARES passcode is set on this station."),
        (dict(passcode="error"), "wrong-passcode", "Wrong passcode."),
        (dict(sent=T0 - 11 * MINUTE), "stale", "more than 10 minutes old"),
    ]
    for kw, reason, words in cases:
        r = ready()
        out = activate(r, **kw)
        assert r.engine.net is None and r.events("command")[-1].data["reason"] == reason, kw
        assert words in replies(out)[0], kw
    r = ready()
    out = dm(r, EC, f"!net activate {MASK} emergency KJ5HST", passcode="locked")
    assert r.engine.net is None and "try again in" in replies(out)[0]
    r = Run(ares(), now=T0)  # the station never heard the coordinator's node
    assert "advert" in replies(activate(r))[0] and r.engine.net is None
    r = Run(ares(), now=T0)
    heard(r, EC, "W5XYZ Sam")  # a node named for someone who is not a coordinator
    assert "coordinator" in replies(activate(r))[0] and r.engine.net is None
    r = Run(ares(ares=False), now=T0)
    heard(r, EC, "KI5VKS Elwin")
    assert replies(activate(r)) == ["ARES nets are turned off for this station."]
    for bad in (f"!net activate {MASK}", f"!net activate {MASK} picnic KJ5HST", f"!net activate {MASK} emergency 12345",
                f"!net activate {MASK} emergency KJ5HST 9999"):
        r = ready()
        assert replies(activate(r, bad)) == ["Usage: !net activate <passcode> emergency|exercise <net control "
                                             "callsign> [minutes] [purpose]"], bad
    r.assert_valid()


def test_refusals_are_answered_once_a_minute_per_node_and_a_twice_delivered_message_runs_once():
    r = ready()
    first = activate(r, passcode="wrong", at=T0)
    second = activate(r, f"!net activate {MASK} emergency KJ5HST 30", passcode="wrong", at=T0 + 10_000)
    assert len(replies(first)) == 1 and replies(second) == []
    assert len(r.events("command")) == 2  # both still reach the website
    r = ready()
    activate(r, at=T0)
    again = activate(r, at=T0 + 5_000, sent=T0)  # the same message by another path
    assert again == [] and len(r.events("net.opened")) == 1


def test_the_net_control_runs_the_net_by_direct_message_from_the_node_it_was_pinned_to():
    r = Run(ares(), now=T0)
    heard(r, EC, "KI5VKS Elwin")
    activate(r, f"!net activate {MASK} emergency KJ5HST 60")  # no advert from KJ5HST yet: node not known
    heard(r, NCS, "KJ5HST Terrell")
    heard(r, OTHER, "KJ5HST spare radio")
    out = dm(r, NCS, "!net extend 15", at=T0 + MINUTE)
    [pinned] = r.events("net.control")
    assert pinned.data == {"net": r.engine.net["id"], "ncs": "KJ5HST", "ncs_node": NCS, "by": "KJ5HST",
                           "by_node": NCS, "why": "pinned"}
    assert [e.data["closes_at"] for e in r.events("net.changed")] == [T0 + 75 * MINUTE]
    assert replies(out)
    out = dm(r, OTHER, "!net close", at=T0 + 2 * MINUTE)  # the right name, the wrong node
    assert r.engine.net is not None and "Only the net control" in replies(out)[0]
    status = dm(r, NCS, "!net status", at=T0 + 3 * MINUTE)
    assert replies(status)[0].startswith("EMERGENCY declared")
    dm(r, NCS, "!net close", at=T0 + 4 * MINUTE)
    assert r.engine.net is None and [e.data["status"] for e in r.events("net.closed")] == ["closed_early"]
    r.assert_valid()


def test_the_coordinator_hands_the_net_over_and_can_close_it():
    r = ready()
    heard(r, OTHER, "N5VYS Bob")
    activate(r)
    out = dm(r, EC, f"!net ncs {MASK} N5VYS", passcode="ok", at=T0 + MINUTE)
    [handoff] = r.events("net.control")
    assert handoff.data == {"net": r.engine.net["id"], "ncs": "N5VYS", "ncs_node": OTHER, "by": "KI5VKS",
                                 "by_node": EC, "why": "handoff"}
    assert replies(out) == ["Net control is now N5VYS, node 0a0b0c0d0e0f."]
    assert "Only the net control" in replies(dm(r, NCS, "!net extend 15", at=T0 + 2 * MINUTE))[0]
    dm(r, OTHER, "!net extend 15", at=T0 + 3 * MINUTE)
    assert len(r.events("net.changed")) == 1
    out = dm(r, EC, f"!net close {MASK}", passcode="ok", at=T0 + 4 * MINUTE)
    assert r.engine.net is None and replies(out) == ["Closed."]
    r.assert_valid()


def test_nothing_else_opens_an_ares_net_or_runs_an_activated_one():
    r = ready()
    r.command("!net emergency 30", T0)  # KJ5HST is on the emergency list, and still refused
    assert r.engine.net is None and r.events("command")[-1].data["reason"] == "activation-only"
    r.do(ConsoleCommand(1, "NET DRILL 30", "KJ5HST"))
    assert r.events("console.command")[-1].data["reply"].startswith("ARES nets are activated by the Emergency")
    [a] = answers(press(r, "p1", "NET EMERGENCY 30"))
    assert not a.accepted and r.engine.net is None
    activate(r, at=T0 + MINUTE)
    r.command("!net extend 15", T0 + 2 * MINUTE)
    assert r.events("command")[-1].data["reason"] == "net-control-by-dm"
    r.do(ConsoleCommand(2, "NET CLOSE", "KJ5HST"), T0 + 3 * MINUTE)
    assert r.events("console.command")[-1].data["reply"] == "This net is run by its net control by direct message."
    [a] = answers(press(r, "p2", "NET STOP", at=T0 + 4 * MINUTE))
    assert not a.accepted and r.engine.net is not None
    r.command("!net open 30", T0 + 5 * MINUTE)  # a routine net is still anyone's: here, already open
    r.assert_valid()


def test_routine_nets_and_help_with_contract_1_8():
    r = ready()
    r.command("!net help", T0)
    assert "exercise" not in r.answers()[-1][1] and "!net open [min]" in r.answers()[-1][1]
    r.command("!net open 30", T0 + MINUTE)
    assert [e.data["kind"] for e in r.events("net.opened")] == ["open"]
    r.command("!net close", T0 + 2 * MINUTE)
    assert r.engine.net is None


def test_a_website_older_than_1_8_keeps_direct_messages_as_pointers_to_the_channel():
    r = Run(config(occurrences=[]), now=T0)
    heard(r, EC, "KI5VKS Elwin")
    out = activate(r)
    assert r.engine.net is None and replies(out) and "channel" in replies(out)[0]


def test_the_wording_names_the_net_control_and_the_purpose_and_a_long_purpose_never_costs_the_message():
    body = example_json([], ares=True, ares_coordinators=["KI5VKS"])
    body["wording"]["emergency"] = {"open": "EMERGENCY NET open until {until}. Net control {ncs}. {purpose}",
                                    "announce": "EMERGENCY NET until {until}. Net control {ncs}.", "close": "Closed."}
    cfg = NetConfig.parse(body)
    r = Run(cfg, now=T0)
    heard(r, EC, "KI5VKS Elwin")
    out = activate(r, f"!net activate {MASK} emergency KJ5HST 60 Flooding on the Medina")
    assert [a.text for a in out if isinstance(a, Send)] == [
        "EMERGENCY NET open until 8:30 PM. Net control KJ5HST. Flooding on the Medina"]
    r = Run(cfg, now=T0)
    heard(r, EC, "KI5VKS Elwin")
    out = activate(r, f"!net activate {MASK} emergency KJ5HST 60 " + " ".join(["word"] * 40))
    # 100 characters of purpose do not fit in 160 bytes with the rest: it goes, the message stays.
    assert [a.text for a in out if isinstance(a, Send)] == ["EMERGENCY NET open until 8:30 PM. Net control KJ5HST."]
