"""The station's own advert: a flood advert once a day, so nodes on the mesh know it."""

from meshcore_net.engine import (ADVERT_EVERY, ADVERT_QUIET_BEFORE, ADVERT_RETRY, ADVERT_SETTLE, Adverted,
                                 ChannelMessage, Engine, Health, Log, SelfAdvert, Tick)
from meshcore_net.netconfig import NetConfig, example_json
from meshcore_net.schedule import MINUTE

T0 = 1796693400000  # Monday 2026-12-07 19:30 Central
OCC = {"net_slug": "mesh-net", "title": "MCARC Mesh Net", "date": "2026-12-07", "opens_at": T0,
       "closes_at": T0 + 60 * MINUTE, "until_local": "8:30 PM"}
STATION = "netbot-1"
DAY = 24 * 60 * MINUTE


def config(occurrences=()) -> NetConfig:
    return NetConfig.parse(example_json(list(occurrences)))


class Run:
    """An engine on a fake clock, recording when it asked for an advert."""

    def __init__(self, now: int, cfg: NetConfig | None = None, state: dict | None = None):
        self.now = now
        self.engine = Engine(STATION, cfg or config(), now=now, state=state)
        self.adverts: list[int] = []
        self.logs: list[str] = []

    def do(self, inp, at: int | None = None):
        if at is not None:
            self.now = at
        for a in self.engine.handle(inp, self.now):
            if isinstance(a, SelfAdvert):
                self.adverts.append(self.now)
            elif isinstance(a, Log):
                self.logs.append(a.message)

    def until(self, t: int, step: int = 10_000):
        while self.now < t:
            self.now = min(self.now + step, t)
            self.do(Tick(True))

    def confirm(self, ok: bool = True):
        self.do(Adverted(ok))


def test_the_first_advert_waits_for_the_station_to_settle_then_goes_once():
    start = T0 - 6 * 60 * MINUTE  # no net anywhere near
    r = Run(start)
    r.until(start + ADVERT_SETTLE - 10_000)
    assert r.adverts == []
    r.until(start + ADVERT_SETTLE)
    assert r.adverts == [start + ADVERT_SETTLE]
    r.confirm()
    r.until(start + ADVERT_SETTLE + DAY - 10_000)
    assert r.adverts == [start + ADVERT_SETTLE]  # once a day, not again before
    r.until(start + ADVERT_SETTLE + DAY)
    assert r.adverts == [start + ADVERT_SETTLE, start + ADVERT_SETTLE + DAY]
    assert any("daily flood advert" in m for m in r.logs)


def test_an_advert_the_radio_did_not_confirm_is_tried_again_after_the_retry_wait():
    start = T0 - 6 * 60 * MINUTE
    r = Run(start)
    r.until(start + ADVERT_SETTLE)
    first = r.adverts[0]
    r.until(first + ADVERT_RETRY - 10_000)  # no answer yet: no second try before the wait
    assert r.adverts == [first]
    r.until(first + ADVERT_RETRY)
    assert r.adverts == [first, first + ADVERT_RETRY]
    r.confirm(False)
    assert any("not sent" in m for m in r.logs)
    r.until(first + 2 * ADVERT_RETRY)
    assert r.adverts[-1] == first + 2 * ADVERT_RETRY
    r.confirm(True)
    r.until(first + 2 * ADVERT_RETRY + DAY - 10_000)
    assert len(r.adverts) == 3  # confirmed: the next is a day later


def test_never_while_a_net_is_open_or_in_the_quiet_time_before_one():
    start = T0 - ADVERT_QUIET_BEFORE - MINUTE  # settles inside the quiet time before the net
    r = Run(start, config([OCC]))
    r.until(T0 + 60 * MINUTE - 10_000)  # through the quiet time and the whole net
    assert r.adverts == []
    assert r.engine.net is not None
    r.until(T0 + 60 * MINUTE + 10_000)  # the net closed
    assert r.engine.net is None
    assert r.adverts == [T0 + 60 * MINUTE]  # the tick that closed it


def test_never_while_a_net_opened_by_command_is_open():
    start = T0 - 6 * 60 * MINUTE  # no scheduled net near: only the open net matters
    r = Run(start)
    r.do(ChannelMessage("KJ5HST Terrell: !net open 30", start // 1000 + 1), start + 10_000)
    assert r.engine.net is not None
    r.until(start + 30 * MINUTE - 10_000)
    assert r.adverts == []
    r.until(start + 30 * MINUTE + 10_000)  # the open net closed at its time
    assert r.engine.net is None
    assert len(r.adverts) == 1 and r.adverts[0] >= start + 30 * MINUTE


def test_never_while_the_radio_is_down():
    start = T0 - 6 * 60 * MINUTE
    r = Run(start)
    r.do(Health(radio="down"))
    r.until(start + 30 * MINUTE)
    assert r.adverts == []
    r.do(Health(radio="ok"))
    r.until(start + 30 * MINUTE + 10_000)
    assert r.adverts == [start + 30 * MINUTE + 10_000]


def test_the_last_advert_survives_a_restart_and_old_state_still_loads():
    start = T0 - 6 * 60 * MINUTE
    r = Run(start)
    r.until(start + ADVERT_SETTLE)
    r.confirm()
    sent = r.adverts[0]
    state = r.engine.state
    assert state["advert_at"] == sent
    again = Run(sent + 60 * MINUTE, state=state)  # restarted an hour later
    again.until(sent + DAY - 10_000)
    assert again.adverts == []
    again.until(sent + DAY)
    assert again.adverts == [sent + DAY]
    # A station saved before adverts existed has neither key, and sends its first once settled.
    old = {k: v for k, v in state.items() if k not in ("advert_at", "advert_tried")}
    fresh = Run(start, state=old)
    fresh.until(start + ADVERT_SETTLE)
    assert fresh.adverts == [start + ADVERT_SETTLE]


def test_a_new_engine_state_has_the_advert_keys():
    state = Engine(STATION, config(), now=T0).state
    assert state["advert_at"] is None and state["advert_tried"] is None


def test_doctor_and_status_say_when_the_advert_went_and_whether_it_carries_a_position():
    from meshcore_net.cli import advert_text
    assert advert_text(None, None).startswith("none sent yet")
    assert "without a position" in advert_text(T0, False)
    shared = advert_text(T0, True)
    assert "carries the node's position" in shared and "turn location sharing off" in shared
    assert "position" not in advert_text(T0, None)  # the node did not say: claim nothing
