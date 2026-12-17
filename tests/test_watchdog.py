"""The watchdog's decisions: when the station tells the club's Discord that the website is
refusing it, how often, what it says, and the one "fixed". No network and no clock: the
runner's side is in test_station.py."""

import json
import time

from meshcore_net.watchdog import (OPEN_AFTER_MS, REPEAT_MS, RETRY_POST_MS, Reply, Seen, decide, lasting, posted,
                                   sample_posts)

STATION = "netbot-1"
T0 = 1_797_458_400_000  # 2026-12-15 22:00 UTC
MIN = 60_000


def at(ms: int) -> str:
    return time.strftime("%H:%M", time.gmtime(ms / 1000))


def seen(now: int, *, hb: Reply | None = Reply(204), hb_since: int | None = None, dl: Reply | None = None,
         dl_since: int | None = None, pending: int = 0, net: str | None = None) -> Seen:
    return Seen(now=now, heartbeat=hb, heartbeat_failing_since=hb_since, delivery=dl, delivery_failing_since=dl_since,
                pending=pending, net=net)


LIMIT = Reply(503, site_reason="database-limit", retry_after=4800)


def run(state: dict, s: Seen, ok: bool = True, network: bool = False):
    """One decision, and the post's outcome as the runner reports it."""
    state, post = decide(state, s, STATION, at)
    if post is not None:
        state = posted(state, post, ok=ok, network=network, now=s.now)
    return state, post


def test_a_healthy_station_says_nothing():
    state, post = run({}, seen(T0))
    assert post is None and state == {}


def test_ten_minutes_of_refusals_raise_one_alert_then_one_every_30_minutes():
    state: dict = {}
    posts = []
    for m in range(0, 75, 1):
        state, post = run(state, seen(T0 + m * MIN, hb=LIMIT, hb_since=T0, pending=3))
        if post:
            posts.append((m, post.count))
    assert posts == [(10, 1), (40, 2), (70, 3)]
    assert OPEN_AFTER_MS == 10 * MIN and REPEAT_MS == 30 * MIN


def test_the_alert_says_what_is_failing_since_when_and_what_is_waiting():
    _, post = run({}, seen(T0 + 10 * MIN, hb=LIMIT, hb_since=T0, pending=3))
    assert post.kind == "alert"
    assert post.title == "MeshCore station netbot-1: the website's database hit its daily limit"
    assert "Since 22:00 (10 minutes)" in post.text
    assert "resets at 23:30" in post.text  # now + Retry-After 4800 s
    assert "3 events wait on the station; none is lost" in post.text
    assert "Alert 1. It repeats every 30 minutes until the website answers again." in post.text
    assert "over the air" not in post.text  # no net on


def test_during_a_net_it_says_the_net_carries_on():
    _, post = run({}, seen(T0 + 10 * MIN, hb=LIMIT, hb_since=T0, net="MCARC MeshCore Net"))
    assert "MCARC MeshCore Net is on: the net carries on over the air, and the website will catch up." in post.text


def test_a_short_failure_that_ends_says_nothing_at_all():
    state, post = run({}, seen(T0 + 9 * MIN, hb=Reply(0, error="timeout"), hb_since=T0))
    assert post is None and state["since"] == T0
    state, post = run(state, seen(T0 + 10 * MIN - 1))  # answered again, nothing waiting
    assert post is None and state == {}


def test_fixed_is_said_once_when_the_website_answers_and_the_queue_has_drained():
    state, _ = run({}, seen(T0 + 10 * MIN, hb=LIMIT, hb_since=T0, pending=5))
    state, post = run(state, seen(T0 + 20 * MIN, pending=5))  # heartbeat answered; events not yet up
    assert post is None
    state, post = run(state, seen(T0 + 21 * MIN))  # drained
    assert post.kind == "fixed"
    assert post.title == "MeshCore station netbot-1: the website is answering again"
    assert "answered again at 22:21, after 21 minutes (from 22:00)" in post.text
    assert "The 5 events kept meanwhile have gone up. 1 alert was sent." in post.text
    assert state == {}
    state, post = run(state, seen(T0 + 22 * MIN))
    assert post is None and state == {}


def test_events_failing_with_heartbeats_answered_also_raise_the_alert():
    _, post = run({}, seen(T0 + 10 * MIN, dl=Reply(503), dl_since=T0, pending=2))
    assert post is not None and "Since 22:00" in post.text
    # nothing waiting: a failed delivery long ago is not a failure now
    _, post = run({}, seen(T0 + 10 * MIN, dl=Reply(503), dl_since=T0, pending=0))
    assert post is None


def test_a_restart_mid_incident_neither_loses_it_nor_says_it_twice():
    state, post = run({}, seen(T0 + 10 * MIN, hb=LIMIT, hb_since=T0))
    assert post.count == 1
    state = json.loads(json.dumps(state))  # through station.db's meta, as the runner keeps it
    # the new process has its own idea of when the failure began: its first heartbeat
    state, post = run(state, seen(T0 + 15 * MIN, hb=LIMIT, hb_since=T0 + 14 * MIN))
    assert post is None and state["since"] == T0
    state, post = run(state, seen(T0 + 40 * MIN, hb=LIMIT, hb_since=T0 + 14 * MIN))
    assert post.count == 2 and "Since 22:00 (40 minutes)" in post.text
    state = json.loads(json.dumps(state))
    state, post = run(state, seen(T0 + 45 * MIN))  # restarted again, and the website is fine
    assert post.kind == "fixed" and "2 alerts were sent" in post.text and state == {}


def test_a_refused_key_says_an_officer_must_fix_it():
    refused = Reply(401, detail="unknown-key")
    state, post = run({}, seen(T0 + 10 * MIN, hb=refused, hb_since=T0))
    assert post.title == "MeshCore station netbot-1: the website refuses this station's key"
    assert "(unknown-key)" in post.text and "meshcorenet doctor" in post.text and "does not fix itself" in post.text
    assert "until the website accepts the key again" in post.text
    _, post = run(state, seen(T0 + 30 * MIN))
    assert post.title == "MeshCore station netbot-1: the website accepts this station's key again"


def test_no_answer_and_other_statuses_are_worded_plainly():
    _, post = run({}, seen(T0 + 10 * MIN, hb=Reply(0, error="Cannot connect to host mcarc.org"), hb_since=T0))
    assert post.title == "MeshCore station netbot-1 can't reach the website"
    assert "the website has not answered (Cannot connect to host mcarc.org)" in post.text
    _, post = run({}, seen(T0 + 10 * MIN, hb=Reply(503, site_reason="database"), hb_since=T0))
    assert post.title == "MeshCore station netbot-1: the website's database is failing"
    _, post = run({}, seen(T0 + 10 * MIN, hb=Reply(502), hb_since=T0))
    assert post.title == "MeshCore station netbot-1: the website is refusing the station"
    assert "the website has answered HTTP 502" in post.text


def test_a_post_that_fails_is_tried_again_after_two_minutes_not_every_check():
    state, post = run({}, seen(T0 + 10 * MIN, hb=LIMIT, hb_since=T0), ok=False, network=True)
    assert post.count == 1 and state["sent"] == 0
    for s in range(1, 4):  # every 30 s, as the heartbeat goes
        state, post = run(state, seen(T0 + 10 * MIN + s * 30_000, hb=LIMIT, hb_since=T0), ok=False, network=True)
        assert post is None
    state, post = run(state, seen(T0 + 10 * MIN + RETRY_POST_MS, hb=LIMIT, hb_since=T0))
    assert post.count == 1 and state["sent"] == 1  # the same alert, now delivered


def test_the_stations_own_outage_is_said_once_afterwards():
    """No internet on the Pi: the website never answered and Discord could not be reached."""
    state: dict = {}
    for m in range(0, 50):
        state, _ = run(state, seen(T0 + m * MIN, hb=Reply(0, error="Network is unreachable"), hb_since=T0, pending=4),
                       ok=False, network=True)
    state, post = run(state, seen(T0 + 50 * MIN))
    assert post.kind == "fixed"
    assert post.title == "MeshCore station netbot-1 is back online"
    assert "From 22:00 to 22:50 (50 minutes) the station could reach neither the website nor Discord" in post.text
    assert "its own internet connection was most likely down" in post.text
    assert "4 events kept meanwhile have gone up" in post.text


def test_a_webhook_discord_refuses_is_not_read_as_the_stations_own_outage():
    state: dict = {}
    for m in range(0, 15):
        state, _ = run(state, seen(T0 + m * MIN, hb=Reply(0, error="timeout"), hb_since=T0), ok=False, network=False)
    _, post = run(state, seen(T0 + 20 * MIN))  # after the 2 minutes a failed post waits
    assert post.title == "MeshCore station netbot-1: the website is answering again"
    assert "No alert could be posted meanwhile." in post.text


def test_a_website_that_answered_means_the_stations_internet_was_up():
    """The website refused (503), so the station was online; Discord was what it could not reach."""
    state: dict = {}
    for m in range(0, 15):
        state, _ = run(state, seen(T0 + m * MIN, hb=LIMIT, hb_since=T0), ok=False, network=True)
    _, post = run(state, seen(T0 + 20 * MIN))
    assert post.title == "MeshCore station netbot-1: the website is answering again"
    assert "own internet" not in post.text


def test_the_test_posts_are_marked_and_say_nothing_is_wrong():
    alert, fixed = sample_posts(STATION, at, T0)
    assert alert.title.startswith("TEST: ") and fixed.title.startswith("TEST: ")
    assert alert.kind == "alert" and fixed.kind == "fixed"
    for p in (alert, fixed):
        assert "a test from `meshcorenet alerts test`; nothing is wrong" in p.text


def test_lasting():
    assert lasting(90_000) == "2 minutes"
    assert lasting(60_000) == "1 minute"
    assert lasting(72 * MIN) == "1 hour 12 minutes"
    assert lasting(120 * MIN) == "2 hours"
