"""An upgrade, as the engine sees it (upgrade.py). The operator's rule (2026-12-05): no upgrade
during a net; say on the channel 60 seconds ahead; no net starts while it runs; say when it is
done. An emergency beats an upgrade: in the countdown an ARES activation, an emergency net or a
scheduled net coming due cancels the upgrade and opens. Once the install has begun, every opening
waits. A hold ends by itself, so a crashed upgrader cannot keep nets from opening."""

from __future__ import annotations

from test_engine import BOT, T0, Run, config
from test_engine_ares import EC, MASK, activate, console, heard, ready
from test_engine_panel import answers, press

from meshcore_net.announce import MESSAGE_MAX_BYTES, channel_bytes
from meshcore_net.engine import Engine, Health, RequestUpgrade, Send, Tick, UpgradeFiles
from meshcore_net.schedule import MINUTE
from meshcore_net.upgrade import (COUNTDOWN, HOLD_MAX_MS, INSTALLING, UPGRADING_TEXT, Hold, Last, countdown_text,
                                  ready_text)

FROM, TO = "v1.0.0-rc1", "v1.0.0"
LATER = T0 + 3 * 60 * MINUTE  # well clear of the scheduled net at T0


def hold(phase: str = COUNTDOWN, started: int = LATER, hid: str = "h1", minutes: int = 10) -> Hold:
    return Hold(hid, TO, FROM, phase, started, started + minutes * MINUTE)


def last(result: str = "ok", at: int = LATER, lid: str = "h1") -> Last:
    return Last(lid, FROM, TO, result, at)


def sends(actions) -> list[str]:
    return [a.text for a in actions if isinstance(a, Send)]


def idle(now: int = LATER, **cfg) -> Run:
    return Run(config(occurrences=(), **cfg), now=now)


def held(r: Run) -> dict | None:
    return r.engine.upgrade_view(r.now)["hold"]


# ---- the countdown -----------------------------------------------------------------------------

def test_the_countdown_is_said_once_and_every_routine_opening_is_refused():
    r = idle()
    said = sends(r.do(UpgradeFiles(hold(), None)))
    assert said == [countdown_text(TO)] == [
        "Will upgrade to v1.0.0 in 60 seconds and be back in about 2 minutes. Nets cannot open until then."]
    assert sends(r.do(UpgradeFiles(hold(), None))) == []  # the same hold read again: said once
    assert held(r)["state"] == COUNTDOWN

    r.command("!net open 30")
    assert r.answers()[-1][1] == f"@KJ5HST {UPGRADING_TEXT}"
    assert r.events("command")[-1].data == {"from_call": "KJ5HST", "text": "!net open 30", "accepted": False,
                                            "reason": "upgrading"}
    assert console(r, 1, "NET OPEN 30", by="KJ5HST") == {
        "id": 1, "by": "KJ5HST", "text": "NET OPEN 30", "reply": UPGRADING_TEXT, "accepted": False}
    [answer] = answers(press(r, "p1", "NET OPEN 30"))
    assert (answer.reply, answer.accepted) == (UPGRADING_TEXT, False)
    assert r.events("command")[-1].data["reason"] == "upgrading"
    assert r.events("net.opened") == [] and held(r)["state"] == COUNTDOWN  # refused, not cancelled
    r.command("!net status")  # anything else still answers
    assert r.answers()[-1][1].startswith("@KJ5HST Idle.")
    r.assert_valid()


def test_an_ares_activation_in_the_countdown_cancels_the_upgrade_and_opens():
    for how in ("dm", "console"):
        r = ready()
        r.do(UpgradeFiles(hold(started=r.now), None))
        if how == "dm":
            activate(r)
        else:
            console(r, 1, "NET ACTIVATE EMERGENCY KJ5HST 90 Flooding on the Medina")
        assert len(r.events("net.opened")) == 1, how
        assert held(r)["state"] == "cancelled"
        assert held(r)["reason"] == "an ARES net was activated"
        assert any("upgrade to v1.0.0 cancelled: an ARES net was activated" in m for m in r.logs())


def test_an_emergency_net_from_the_channel_cancels_the_countdown_but_an_exercise_waits():
    r = idle(ares=True)  # a website before 1.8 (no coordinators): ARES nets open from the channel
    r.do(UpgradeFiles(hold(), None))
    r.command("!net exercise 30")
    assert r.events("net.opened") == [] and held(r)["state"] == COUNTDOWN
    r.command("!net emergency 60")
    assert r.events("net.opened")[0].data["kind"] == "emergency" and held(r)["state"] == "cancelled"


def test_a_scheduled_net_coming_due_in_the_countdown_cancels_the_upgrade_and_opens_on_time():
    r = Run(now=T0 - 30_000)
    r.do(UpgradeFiles(hold(started=T0 - 30_000), None))
    r.until(T0 + 10_000)
    assert r.events("net.opened")[0].at == T0
    assert held(r)["state"] == "cancelled" and held(r)["reason"] == "MCARC Mesh Net is due"


def test_a_cancelled_countdown_holds_nothing_after_the_net_that_cancelled_it():
    """The upgrader removes a cancelled hold's file, but if it has not yet, the hold must not
    keep the next net from opening until it runs out."""
    r = idle(ares=True)
    r.do(UpgradeFiles(hold(), None))
    r.command("!net emergency 30")
    r.command("!net close", at=r.now + MINUTE)
    assert len(r.events("net.closed")) == 1 and held(r)["state"] == "cancelled"
    r.command("!net open 30", at=r.now + MINUTE)
    assert len(r.events("net.opened")) == 2


def test_a_countdown_that_finds_a_net_open_is_cancelled_and_not_said():
    r = idle()
    r.command("!net open 30")
    assert len(r.events("net.opened")) == 1
    assert sends(r.do(UpgradeFiles(hold(), None))) == []
    assert held(r)["state"] == "cancelled" and held(r)["reason"] == "a net is open"


# ---- the install -------------------------------------------------------------------------------

def test_while_installing_nothing_opens_and_a_due_scheduled_net_opens_late_once_the_hold_lifts():
    r = Run(now=T0 - MINUTE)
    r.do(UpgradeFiles(hold(INSTALLING, started=T0 - MINUTE), None))
    r.until(T0 + 2 * MINUTE)
    assert r.events("net.opened") == []
    assert sum("is due but the station is upgrading" in m for m in r.logs()) == 1  # once, not every tick
    r.command("!net emergency 60")  # nothing to cancel once the install has begun
    assert r.events("net.opened") == [] and r.answers()[-1][1] == f"@KJ5HST {UPGRADING_TEXT}"
    r.do(UpgradeFiles(None, last()))
    r.do(Tick(True))
    [opened] = r.events("net.opened")
    assert opened.at == T0 + 2 * MINUTE and opened.data["kind"] == "scheduled"


def test_an_activation_while_installing_is_refused_and_says_to_try_again():
    r = ready()
    r.do(UpgradeFiles(hold(INSTALLING, started=r.now), None))
    out = activate(r)
    assert r.events("net.opened") == [] and UPGRADING_TEXT in [a.text for a in out if hasattr(a, "key")]
    assert console(r, 1, "NET ACTIVATE EMERGENCY KJ5HST 90")["reply"] == UPGRADING_TEXT


def test_a_hold_runs_out_by_itself_and_its_file_cannot_make_it_last_longer():
    r = idle()
    r.do(UpgradeFiles(hold(INSTALLING, started=LATER - HOLD_MAX_MS, minutes=600), None))  # says 10 hours
    assert held(r)["state"] == "expired"
    r.do(Tick(True))
    assert sum("ran out" in m for m in r.logs()) == 1
    r.do(Tick(True))
    assert sum("ran out" in m for m in r.logs()) == 1
    r.command("!net open 30")
    assert len(r.events("net.opened")) == 1
    short = idle()
    short.do(UpgradeFiles(Hold("h2", TO, FROM, INSTALLING, LATER - 2 * MINUTE, LATER - MINUTE), None))
    assert held(short)["state"] == "expired"  # its own end, sooner than the most


# ---- the result ---------------------------------------------------------------------------------

def test_the_result_is_said_once_when_the_hold_has_lifted_and_the_radio_is_up():
    r = idle()
    assert sends(r.do(UpgradeFiles(hold(INSTALLING), last()))) == []  # still held
    r.do(Health(radio="down"))
    assert sends(r.do(UpgradeFiles(None, last()))) == []  # nobody to tell yet
    r.do(Health(radio="ok"))
    assert sends(r.do(Tick(True))) == ["Upgraded to v1.0.0 and ready for action."]
    assert sends(r.do(Tick(True))) == []
    again = Run(config(occurrences=()), now=LATER, state=r.engine.state)  # the station restarts
    assert sends(again.do(UpgradeFiles(None, last()))) == []


def test_a_rollback_says_so_and_runs_that_did_not_install_say_nothing():
    r = idle()
    assert sends(r.do(UpgradeFiles(None, last("rolled-back")))) == [
        "Upgrade to v1.0.0 failed. Back on v1.0.0-rc1 and ready for action."]
    for result in ("no-new-release", "net-open", "cancelled"):
        assert sends(idle().do(UpgradeFiles(None, last(result)))) == [], result
    stale = idle(now=LATER + 16 * MINUTE)
    assert sends(stale.do(UpgradeFiles(None, last()))) == []
    assert sends(stale.do(Tick(True))) == [] and sum("too old" in m for m in stale.logs()) == 1


def test_every_upgrade_message_fits_the_channel_with_the_station_name():
    big = "v10.10.10-rc10"
    for text in (countdown_text(big), ready_text(Last("x", big, big, "ok", 0)),
                 ready_text(Last("x", big, big, "rolled-back", 0))):
        assert channel_bytes(BOT, text) <= MESSAGE_MAX_BYTES, text
    assert channel_bytes(BOT, f"@KJ5HST {UPGRADING_TEXT}") <= MESSAGE_MAX_BYTES


# ---- asking for one ------------------------------------------------------------------------------

def requests(actions) -> list[RequestUpgrade]:
    return [a for a in actions if isinstance(a, RequestUpgrade)]


def test_net_upgrade_asks_the_upgrader_only_from_an_operator_and_when_nothing_stands_in_the_way():
    r = idle()
    assert requests(r.command("!net upgrade", name="W5XYZ Bob")) == []
    assert r.events("command")[-1].data["reason"] == "not-an-operator"
    assert requests(r.command("!net upgrade")) == [RequestUpgrade("KJ5HST")]
    assert r.answers()[-1][1] == ("@KJ5HST Checking for a new release. If there is one, I will announce the "
                                  "upgrade 60 seconds ahead.")
    assert channel_bytes(BOT, r.answers()[-1][1]) <= MESSAGE_MAX_BYTES
    [answer] = answers(out := press(r, "p1", "NET UPGRADE"))
    assert answer.accepted and requests(out) == [RequestUpgrade("KJ5HST")]
    r.assert_valid()


def test_net_upgrade_says_what_stands_in_the_way():
    soon = Run(now=T0 - 20 * MINUTE)  # the scheduled net opens in 20 minutes
    assert requests(soon.command("!net upgrade")) == []
    assert soon.answers()[-1][1] == "@KJ5HST No upgrade: MCARC Mesh Net opens at 7:30 PM."
    r = idle()
    r.command("!net open 30")
    assert requests(r.command("!net upgrade", at=r.now + MINUTE)) == []
    assert r.answers()[-1][1] == "@KJ5HST No upgrade while a net is open."
    h = idle()
    h.do(UpgradeFiles(hold(), None))
    [answer] = answers(press(h, "p1", "NET UPGRADE"))
    assert (answer.reply, answer.accepted) == ("An upgrade is already under way.", False)
    down = idle()
    down.do(Health(radio="down"))
    [answer] = answers(press(down, "p1", "NET UPGRADE"))
    assert answer.reply == "No upgrade while the radio is not connected." and not requests([answer])


def test_state_saved_before_upgrades_still_loads():
    old = Engine("kd5dx-test", config(occurrences=()), now=LATER).state
    del old["upgrade"]
    r = Run(config(occurrences=()), now=LATER, state=old)
    assert sends(r.do(UpgradeFiles(hold(), None))) == [countdown_text(TO)]


def test_a_net_that_cancelled_a_countdown_runs_as_usual():
    """A cancelled countdown leaves nothing behind: the coordinator closes the net as usual."""
    r = ready()
    r.do(UpgradeFiles(hold(started=r.now), None))
    activate(r)
    heard(r, EC, "KI5VKS Elwin")
    out = activate(r, f"!net close {MASK}", at=r.now + MINUTE)
    assert r.events("net.closed") and out
