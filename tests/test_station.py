"""The station running as a whole, with a pretend node and a pretend website on a clock the
test moves: a drill commanded by direct message from open to close, a restart in the middle
of a net that resumes silently, an outbox that survives the website going away and drains
in order when it returns, and the cached config when the website cannot be reached."""

import asyncio
import json
import os
import signal
import subprocess
from pathlib import Path

import pytest

from meshcore_net import runner as runner_mod
from meshcore_net import site as site_mod
from meshcore_net.engine import Advert, ChannelMessage, DirectMessage, Reply, SelfAdvert, Send
from meshcore_net.hostsleep import SleepWatch
from meshcore_net.localconfig import RESYNC_FILE, LocalConfig
from meshcore_net.netconfig import example_json
from meshcore_net.radio import RadioSettings, RadioStatus
from meshcore_net.runner import Station, Transmitter, source_commit, span
from meshcore_net.site import Answer, Site
from meshcore_net.store import Store

STATION = "kd5dx-test"
BOT = "KD5DX NetBot"
T0 = 1_796_693_400.0  # Monday 2026-12-07 19:30 Central, seconds
OP_KEY = "a1b2c3d4e5f6" + "00" * 26
MINUTE = 60.0


class Clock:
    def __init__(self, t: float = T0):
        self.t = t

    def __call__(self) -> float:
        return self.t


LIMIT_ANSWER = Answer(503, {"error": "unavailable", "detail": "x", "reason": "database-limit"}, retry_after=3600)


class FakeSite:
    def __init__(self):
        self.station = STATION
        self.down = False
        self.raise_next = 0  # heartbeats that raise
        self.refuse = False  # answer as a website that does not know this station's key
        self.limit = False  # answer as mcarc.org does when its database hit its daily limit (contract 1.13)
        self.stored: dict[int, dict] = {}
        self.heartbeats: list[dict] = []
        self.config_body = example_json([], channel="#mcarc-test")
        self.console: list[dict] = []  # commands queued on the website's console
        self.has_console = True
        self.command_polls = 0
        self.bulletin_body: dict | None = None  # None: a website before contract 1.9 (404)
        self.bulletin_polls = 0

    async def config(self, etag=None):
        if self.down:
            return Answer(0, error="unreachable")
        tag = f'W/"{abs(hash(json.dumps(self.config_body, sort_keys=True)))}"'
        if etag == tag:
            return Answer(304, etag=etag)
        return Answer(200, self.config_body, tag)

    async def events(self, events):
        if self.down:
            return Answer(0, error="unreachable")
        if self.limit:
            return LIMIT_ANSWER
        for e in events:
            assert e["seq"] not in self.stored or self.stored[e["seq"]] == e, "a seq was reused"
            self.stored[e["seq"]] = e
        return Answer(200, {"stored": len(events), "duplicates": 0})

    async def heartbeat(self, body):
        if self.raise_next:
            self.raise_next -= 1
            raise RuntimeError("the heartbeat broke")
        if self.down:
            return Answer(0, error="unreachable")
        if self.limit:
            return LIMIT_ANSWER
        if self.refuse:
            return Answer(401, {"error": "unauthorized", "reason": "unknown-key"})
        self.heartbeats.append(body)
        return Answer(204)

    async def commands(self):
        if self.down:
            return Answer(0, error="unreachable")
        self.command_polls += 1
        if not self.has_console:
            return Answer(404, {"error": "not-found"})
        done = {e["data"]["id"] for e in self.stored.values() if e["type"] == "console.command"}
        return Answer(200, {"schema": 1, "commands": [c for c in self.console if c["id"] not in done]})

    async def bulletin(self):
        self.bulletin_polls += 1
        if self.down:
            return Answer(0, error="unreachable")
        if self.bulletin_body is None:
            return Answer(404, {"error": "not-found"})
        return Answer(200, self.bulletin_body)

    async def close(self):
        pass

    def types(self) -> list[str]:
        return [self.stored[s]["type"] for s in sorted(self.stored)]


class FakeRadio:
    def __init__(self, name: str = BOT, slot: int | None = 1, problem: str | None = None,
                 position: tuple[float, float] | None = None):
        self.status = RadioStatus(transport="ble")
        self.name = name
        self.position = position
        self.slot, self.problem = slot, problem
        self.channel = None
        self.channel_sends: list[tuple[str, int]] = []
        self.replies: list[tuple[str, str]] = []
        self.on_change = lambda s: None
        self.raise_next = 0  # sends that raise, as a library or a vanished handle can
        self.fail_next = 0  # sends the node refuses (send_channel returns False)
        self.adverts = 0  # the station's own adverts the node sent
        self.advert_fails = 0  # adverts the node refuses

    def use_channel(self, name):
        self.channel = name

    async def run(self):
        self.status.connected, self.status.node_name, self.status.channel_slot = True, self.name, self.slot
        self.status.problem, self.status.position = self.problem, self.position
        self.on_change(self.status)
        await asyncio.Event().wait()

    async def send_channel(self, text, sender_ts):
        if self.raise_next:
            self.raise_next -= 1
            raise AttributeError("'NoneType' object has no attribute 'commands'")
        if self.fail_next:
            self.fail_next -= 1
            return False
        self.channel_sends.append((text, sender_ts))
        return True

    async def send_dm(self, key, text):
        self.replies.append((key, text))
        return True

    async def send_advert(self):
        if self.advert_fails:
            self.advert_fails -= 1
            return False
        self.adverts += 1
        return True


def local(tmp_path) -> LocalConfig:
    return LocalConfig(home=tmp_path, station=STATION, site="http://localhost:4321",
                       radio=RadioSettings(transport="ble"), key_file=tmp_path / "station.key")


def make(tmp_path, clock, site=None, radio=None, store=None, **kw) -> Station:
    kw = {"heartbeat_s": 0.05, "commit": lambda: "abc1234", **kw}
    return Station(local(tmp_path), store=store or Store(tmp_path / "station.db"), site=site or FakeSite(),
                   radio=radio or FakeRadio(), clock=clock, clock_synced=lambda: True, tick_s=0.005,
                   config_poll_s=0.05, send_gap_s=0, commands_poll_s=0.01, commands_backoff_s=0.5, **kw)


class SleepClocks:
    """A clock that counts time asleep and one that does not, for a SleepWatch."""

    def __init__(self):
        self.counting, self.not_counting = 1000.0, 1000.0

    def watch(self, wall) -> SleepWatch:
        return SleepWatch(with_sleep=lambda: self.counting, without_sleep=lambda: self.not_counting, wall=wall,
                          check_s=0.005)


async def until(cond, timeout=3.0):
    for _ in range(int(timeout / 0.005)):
        if cond():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition never became true")


async def stop(tasks):
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture(autouse=True)
def quick_backoff(monkeypatch):
    monkeypatch.setattr(site_mod, "BACKOFF_MIN_S", 0.01)
    monkeypatch.setattr(site_mod, "BACKOFF_MAX_S", 0.02)
    monkeypatch.setattr(runner_mod, "RESTART_MIN_S", 0.01)
    monkeypatch.setattr(runner_mod, "RESTART_MAX_S", 0.02)


def command(station: Station, text: str, ts: int) -> None:
    """A member's command on the net channel."""
    station.put(ChannelMessage(f"KJ5HST Terrell: {text}", ts))


def drill(station: Station, minutes: int = 10) -> None:
    station.put(Advert(OP_KEY, "KJ5HST Terrell", "companion"))
    command(station, f"!net drill {minutes}", int(T0) + 1)


def test_a_drill_commanded_on_the_channel_runs_from_open_to_close_and_reaches_the_website(tmp_path):
    async def t():
        clock, site, radio = Clock(), FakeSite(), FakeRadio()
        st = make(tmp_path, clock, site, radio)
        tasks = await st.start()
        assert radio.channel == "#mcarc-test"
        await until(lambda: radio.status.connected)
        drill(st)
        await until(lambda: radio.channel_sends)
        assert radio.channel_sends[0][0].startswith("EMCOM EXERCISE ")      # the opening is the answer
        st.put(DirectMessage(OP_KEY[:12], "NET CLOSE"))             # a direct message runs nothing
        await until(lambda: radio.replies)
        assert radio.replies[0][1] == "Commands go on the #mcarc-test channel now: send !net help there."
        st.put(ChannelMessage("AI5KC James: AI5KC James EL09oj #MCARCNET", int(T0) + 30, hops=3))
        for _ in range(22):  # 11 minutes in 30-second steps, past the drill's close
            clock.t += 30
            await asyncio.sleep(0.02)
        await until(lambda: any("CLOSED" in s for s, _ in radio.channel_sends))
        await until(lambda: "net.closed" in site.types() and st.store.pending_count() == 0)
        assert sorted(site.stored) == list(range(1, len(site.stored) + 1))
        assert site.types()[:2] == ["command", "net.opened"]          # no pin since contract 1.3
        assert "key_fp" not in site.stored[1]["data"]
        assert [e["data"]["kind"] for e in site.stored.values() if e["type"] == "net.message"] == [
            "bot", "checkin", "bot"]                                     # a 10-minute drill: under its 30-minute cadence
        await until(lambda: site.heartbeats)
        assert site.heartbeats[-1]["radio"]["connected"] is True
        status = json.loads((tmp_path / "status.json").read_text())
        assert status["net"] is None and status["node_name"] == BOT and status["outbox"]["pending"] == 0
        await stop(tasks)
    asyncio.run(t())


def test_resync_nodes_asked_for_by_its_file_sends_every_repeater_again_once(tmp_path):
    async def t():
        clock, site, radio = Clock(), FakeSite(), FakeRadio()
        st = make(tmp_path, clock, site, radio)
        tasks = await st.start()
        await until(lambda: radio.status.connected)
        st.put(Advert("a1b2c3d4e5f6" + "77" * 26, "Hondo Rptr", "repeater", 29.348, -99.141))
        st.put(Advert("c3d4e5f60718" + "00" * 26, "Castroville Room", "room"))
        st.put(Advert("a1b2c3d4e5f6" + "77" * 26, "Hondo Rptr", "repeater", 29.348, -99.141))  # a repeat
        await until(lambda: site.types().count("node.seen") == 2 and st.store.pending_count() == 0)
        (tmp_path / RESYNC_FILE).write_text("1797500000000\n")  # what meshcorenet resync-nodes leaves
        await until(lambda: site.types().count("node.seen") == 4)
        assert not (tmp_path / RESYNC_FILE).exists()
        await asyncio.sleep(0.1)  # twenty ticks on: it was done once
        assert site.types().count("node.seen") == 4
        await stop(tasks)
    asyncio.run(t())


def test_a_resync_request_that_cannot_be_taken_away_is_not_acted_on(tmp_path, caplog):
    async def t():
        clock, site, radio = Clock(), FakeSite(), FakeRadio()
        st = make(tmp_path, clock, site, radio)
        (tmp_path / RESYNC_FILE).mkdir()  # unlink() refuses a directory
        tasks = await st.start()
        st.put(Advert("a1b2c3d4e5f6" + "77" * 26, "Hondo Rptr", "repeater", 29.348, -99.141))
        await until(lambda: site.types().count("node.seen") == 1)
        await asyncio.sleep(0.1)
        assert site.types().count("node.seen") == 1
        await stop(tasks)
    with caplog.at_level("ERROR"):
        asyncio.run(t())
    assert len([r for r in caplog.records if "repeaters are not sent again" in r.getMessage()]) == 1


def test_a_restart_in_the_middle_of_a_net_resumes_silently_and_numbering_continues(tmp_path):
    async def t():
        clock, site = Clock(), FakeSite()
        first = make(tmp_path, clock, site, FakeRadio())
        tasks = await first.start()
        drill(first)
        await until(lambda: first.store.pending_count() == 0 and "net.opened" in site.types())
        net_id = first.engine.net["id"]
        await stop(tasks)
        first.store.close()

        clock.t += 2 * MINUTE  # the computer reboots
        radio = FakeRadio()
        second = make(tmp_path, clock, site, radio)
        tasks = await second.start()
        await asyncio.sleep(0.1)
        assert second.engine.net["id"] == net_id
        assert radio.channel_sends == []  # no second opening
        clock.t += 9 * MINUTE
        await until(lambda: any("CLOSED" in s for s, _ in radio.channel_sends))
        await until(lambda: "net.closed" in site.types() and second.store.pending_count() == 0)
        assert sorted(site.stored) == list(range(1, len(site.stored) + 1))
        assert site.types().count("net.opened") == 1
        await stop(tasks)
    asyncio.run(t())


def test_the_outbox_survives_the_website_going_away_and_drains_in_order_without_gaps(tmp_path):
    async def t():
        clock, site, radio = Clock(), FakeSite(), FakeRadio()
        st = make(tmp_path, clock, site, radio)
        tasks = await st.start()
        drill(st)
        await until(lambda: "net.opened" in site.types() and st.store.pending_count() == 0)
        site.down = True
        for i, call in enumerate(["AI5KC", "KJ5NZT", "KE5ABC"]):
            st.put(ChannelMessage(f"{call}: {call} #MCARCNET", int(T0) + 60 + i, hops=1))
        await until(lambda: st.store.pending_count() == 3)
        await until(lambda: st._health.internet == "down")
        assert radio.channel_sends  # the net goes on, on the air
        command(st, "!net status", int(T0) + 90)
        await until(lambda: any("internet down" in text for text, _ in radio.channel_sends))
        site.down = False
        await until(lambda: st.store.pending_count() == 0)
        assert sorted(site.stored) == list(range(1, len(site.stored) + 1))
        assert [e["data"]["station"] for e in site.stored.values() if e["data"].get("kind") == "checkin"] == [
            "AI5KC", "KJ5NZT", "KE5ABC"]
        await until(lambda: st._health.internet == "ok")
        await stop(tasks)
    asyncio.run(t())


def test_with_the_website_down_it_runs_from_its_cached_config(tmp_path):
    async def t():
        store = Store(tmp_path / "station.db")
        store.put("config", json.dumps(example_json([], channel="#cached")))
        site = FakeSite()
        site.down = True
        radio = FakeRadio()
        st = make(tmp_path, Clock(), site, radio, store=store)
        tasks = await st.start()
        assert st.engine.config.channel == "#cached" and radio.channel == "#cached"
        await stop(tasks)
    asyncio.run(t())


def test_the_nodes_real_name_reaches_the_engine_and_is_remembered(tmp_path):
    async def t():
        st = make(tmp_path, Clock(), radio=FakeRadio(name="KJ5HST T1000"))
        tasks = await st.start()
        await until(lambda: st.engine.node_name == "KJ5HST T1000")
        assert st.store.get("node_name") == "KJ5HST T1000"
        await stop(tasks)
    asyncio.run(t())


def test_where_the_radio_is_reaches_the_engine_and_is_remembered(tmp_path):
    async def t():
        st = make(tmp_path, Clock(), radio=FakeRadio(position=(29.57, -98.88)))
        tasks = await st.start()
        await until(lambda: st.engine.here == (29.57, -98.88))
        await stop(tasks)
        # Started again, it knows before its radio says: a check-in heard first is still measured from here.
        again = make(tmp_path, Clock(), radio=FakeRadio(), store=st.store)
        tasks = await again.start()
        assert again.engine.here == (29.57, -98.88)
        await stop(tasks)
    asyncio.run(t())


# ---- the transmitter ---------------------------------------------------------------------------

def test_the_transmitter_holds_while_the_node_is_away_and_silence_drops_the_queue():
    async def t():
        radio = FakeRadio()
        tx = Transmitter(radio, gap_s=0, hold_s=5)
        task = asyncio.create_task(tx.run())
        tx.put(Send("one", 1))
        tx.put(Reply("a1b2c3d4e5f6", "two"))
        await asyncio.sleep(0.05)
        assert radio.channel_sends == [] and radio.replies == []
        radio.status.connected = True
        await until(lambda: radio.channel_sends and radio.replies)
        radio.status.connected = False
        tx.put(Send("three", 3))
        await asyncio.sleep(0.05)
        tx.silence()
        radio.status.connected = True
        tx.put(Send("four", 4))
        await until(lambda: len(radio.channel_sends) == 2)
        assert [s for s, _ in radio.channel_sends] == ["one", "four"]
        task.cancel()
    asyncio.run(t())


def test_the_transmitter_sends_the_station_advert_and_says_whether_it_went():
    async def t():
        radio = FakeRadio()
        radio.status.connected = True
        told: list[bool] = []
        tx = Transmitter(radio, gap_s=0, hold_s=0.05, on_advert=told.append)
        task = asyncio.create_task(tx.run())
        tx.put(SelfAdvert())
        await until(lambda: told == [True])
        assert radio.adverts == 1
        radio.advert_fails = 1
        tx.put(SelfAdvert())
        await until(lambda: len(told) == 2)
        assert told == [True, False] and radio.adverts == 1
        radio.status.connected = False  # held, then dropped: not sent
        tx.put(SelfAdvert())
        await until(lambda: len(told) == 3)
        assert told == [True, False, False]
        tx.put(Send("one", 1))  # a channel message after an advert still goes
        radio.status.connected = True
        await until(lambda: radio.channel_sends)
        task.cancel()
    asyncio.run(t())


def test_a_send_that_raises_or_fails_is_logged_and_the_next_one_still_goes(caplog):
    async def t():
        radio = FakeRadio()
        radio.status.connected, radio.status.problem = True, None
        radio.raise_next, radio.fail_next = 1, 1
        tx = Transmitter(radio, gap_s=0, hold_s=5)
        task = asyncio.create_task(tx.run())
        for i, text in enumerate(["raises", "refused", "goes"]):
            tx.put(Send(text, i))
        await until(lambda: radio.channel_sends)
        assert radio.channel_sends == [("goes", 2)] and not task.done()
        task.cancel()
    with caplog.at_level("INFO", logger="meshcorenet"):
        asyncio.run(t())
    lines = [r.getMessage() for r in caplog.records]
    assert "not sent on the channel (AttributeError: 'NoneType' object has no attribute 'commands'): raises" in lines
    assert "not sent on the channel: refused (the node did not accept it)" in lines
    assert "sent on the channel: goes" in lines


def test_a_failing_loop_is_started_again_and_logged_and_cancelling_still_stops_it(tmp_path, caplog):
    async def t():
        station = make(tmp_path, Clock())
        runs = []

        async def flaky():
            runs.append(len(runs))
            if len(runs) < 3:
                raise ValueError(f"failure {len(runs)}")
            await asyncio.Event().wait()

        task = asyncio.create_task(station._supervise("flaky", flaky))
        await until(lambda: len(runs) == 3)
        assert not task.done()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
    with caplog.at_level("ERROR", logger="meshcorenet"):
        asyncio.run(t())
    failed = [r for r in caplog.records if r.getMessage().startswith("the flaky loop failed")]
    assert len(failed) == 2 and failed[0].exc_info is not None


def test_an_error_in_the_transmitter_or_a_loop_does_not_end_the_station(tmp_path):
    """Before, the eight loops ran under one gather: the first exception ended the process."""
    async def t():
        radio, site = FakeRadio(), FakeSite()
        radio.raise_next = 1  # the drill's opening message
        site.raise_next = 1   # and one heartbeat
        station = make(tmp_path, Clock(), site=site, radio=radio)
        tasks = await station.start()
        drill(station)
        await until(lambda: len(site.heartbeats) >= 2)
        command(station, "!net close", int(T0) + 2)
        await until(lambda: radio.channel_sends)
        first = radio.channel_sends[0][0]
        assert first.startswith("EMCOM EXERCISE ") and "CLOSED" in first  # the opening raised; the closing went out
        assert not any(task.done() for task in tasks)
        await stop(tasks)
    asyncio.run(t())


def test_a_message_the_node_refused_is_never_recorded_as_said(tmp_path, caplog):
    """The net is still open (net.opened goes at once); only what the radio took is recorded."""
    async def t():
        radio, site = FakeRadio(), FakeSite()
        radio.fail_next = 1  # the node refuses the drill's opening
        station = make(tmp_path, Clock(), site=site, radio=radio)
        tasks = await station.start()
        drill(station)
        await until(lambda: "net.opened" in site.types())
        command(station, "!net close", int(T0) + 2)
        await until(lambda: "net.closed" in site.types() and station.store.pending_count() == 0
                    and any(e["type"] == "net.message" for e in site.stored.values()))
        said = [e["data"]["text"] for e in site.stored.values() if e["type"] == "net.message"]
        assert len(said) == 1 and "CLOSED" in said[0]
        assert said[0] == radio.channel_sends[0][0]
        await stop(tasks)
    with caplog.at_level("WARNING", logger="meshcorenet"):
        asyncio.run(t())
    assert any(r.getMessage().startswith("not sent on the channel: EMCOM EXERCISE ") for r in caplog.records)


def test_the_transmitter_gives_up_on_a_message_held_too_long():
    async def t():
        radio = FakeRadio()
        tx = Transmitter(radio, gap_s=0, hold_s=0.05)
        task = asyncio.create_task(tx.run())
        tx.put(Send("stale", 1))
        await asyncio.sleep(0.7)
        radio.status.connected = True
        tx.put(Send("fresh", 2))
        await until(lambda: radio.channel_sends)
        assert radio.channel_sends == [("fresh", 2)]
        task.cancel()
    asyncio.run(t())


def test_a_changed_config_on_the_website_reaches_the_engine_and_the_radio(tmp_path):
    async def t():
        site, radio = FakeSite(), FakeRadio()
        st = make(tmp_path, Clock(), site, radio)
        tasks = await st.start()
        assert radio.channel == "#mcarc-test"
        site.config_body = example_json([], channel="#mcarc")
        await until(lambda: radio.channel == "#mcarc" and st.engine.config.channel == "#mcarc")
        assert json.loads(st.store.get("config"))["channel"] == "#mcarc"
        await stop(tasks)
    asyncio.run(t())


def test_a_console_command_from_the_website_opens_a_net_once_and_answers_the_website(tmp_path):
    async def t():
        clock, site, radio = Clock(), FakeSite(), FakeRadio()
        st = make(tmp_path, clock, site, radio)
        site.console = [{"id": 7, "text": "NET DRILL 10", "by": "KJ5HST", "created_at": int(T0 * 1000)},
                        {"id": "x", "text": "NET STOP", "by": "KJ5HST"}]  # malformed: skipped
        tasks = await st.start()
        await until(lambda: "console.command" in site.types() and st.store.pending_count() == 0)
        await asyncio.sleep(0.1)  # several more polls
        assert site.types().count("console.command") == 1 and site.types().count("net.opened") == 1
        done = next(e["data"] for e in site.stored.values() if e["type"] == "console.command")
        assert done["id"] == 7 and done["reply"].startswith("EmCom exercise open until")
        assert radio.channel_sends[0][0].startswith("EMCOM EXERCISE ") and radio.replies == []
        await until(lambda: site.heartbeats)
        assert site.heartbeats[-1]["commands"] is True
        await stop(tasks)
    asyncio.run(t())


def test_a_command_typed_on_the_console_goes_on_the_air_and_its_answer_back_to_the_website(tmp_path):
    """Contract 1.12, end to end: the website's command, the radio, the website's result."""
    async def t():
        clock, site, radio = Clock(), FakeSite(), FakeRadio()
        st = make(tmp_path, clock, site, radio)
        site.console = [{"id": 8, "text": "!net status", "by": "KJ5HST", "created_at": int(T0 * 1000)}]
        tasks = await st.start()
        try:
            await until(lambda: "console.command" in site.types() and len(radio.channel_sends) >= 2)
            said = [text for text, _ in radio.channel_sends]
            assert said[0] == "(KJ5HST) !net status" and said[1].startswith("@KJ5HST ")
            done = next(e["data"] for e in site.stored.values() if e["type"] == "console.command")
            assert (done["id"], done["reply"], done["accepted"]) == (8, said[1], True)
            assert "command" not in site.types()
        finally:
            await stop(tasks)
    asyncio.run(t())


def test_a_website_without_the_console_is_asked_only_every_few_minutes(tmp_path):
    async def t():
        site = FakeSite()
        site.has_console = False
        st = make(tmp_path, Clock(), site, FakeRadio())
        tasks = await st.start()
        await asyncio.sleep(0.2)  # 20 polls at the normal rate; the backoff allows one
        assert site.command_polls == 1
        await stop(tasks)
    asyncio.run(t())


# ---- the website's bulletin (contract 1.9) ------------------------------------------------------

def bulletin_body(news=("TCP/IP over the air", "Open Source AMBE"), events=1) -> dict:
    at = int((T0 + 30 * MINUTE) * 1000)
    return {"schema": 1, "generated_at": int(T0 * 1000),
            "news": None if news is None else [{"headline": h, "title": f"{h}, more", "url": f"https://hamweekly.com/{i}/"}
                                               for i, h in enumerate(news, 1)],
            "events": [{"at": at + i * 60_000, "until": at + i * 60_000, "all_day": False, "title": f"Net {i}",
                        "where": None} for i in range(events)]}


def sent_texts(radio: FakeRadio) -> list[str]:
    return [text for text, _ in radio.channel_sends]


def test_the_bulletin_is_fetched_at_start_kept_and_read_out(tmp_path):
    async def t():
        site, radio = FakeSite(), FakeRadio()
        site.bulletin_body = bulletin_body()
        st = make(tmp_path, Clock(), site, radio)
        tasks = await st.start()
        await until(lambda: st.engine.bulletin is not None and radio.status.connected)
        assert json.loads(st.store.get("bulletin"))["news"][0]["headline"] == "TCP/IP over the air"
        command(st, "!net news", int(T0) - 100)
        command(st, "!net event", int(T0) - 99)
        await until(lambda: len(radio.channel_sends) == 2)
        assert sent_texts(radio) == ["@KJ5HST News: 1 TCP/IP over the air 2 Open Source AMBE",
                                     "@KJ5HST Next: Mon 12/7 8:00 PM Net 0"]
        await stop(tasks)
    asyncio.run(t())


def test_with_the_website_down_the_commands_answer_from_the_saved_bulletin(tmp_path):
    async def t():
        site = FakeSite()
        site.bulletin_body = bulletin_body()
        store = Store(tmp_path / "station.db")
        st = make(tmp_path, Clock(), site, FakeRadio(), store=store)
        tasks = await st.start()
        await until(lambda: st.store.get("bulletin"))
        await stop(tasks)
        site.down = True
        radio = FakeRadio()
        st = make(tmp_path, Clock(), site, radio, store=store)
        tasks = await st.start()
        assert st.engine.bulletin is not None  # from the store, before any fetch
        await until(lambda: radio.status.connected)
        command(st, "!net news 2", int(T0) - 100)
        await until(lambda: radio.channel_sends)
        assert sent_texts(radio) == ["@KJ5HST Open Source AMBE, more hamweekly.com/2/"]
        await stop(tasks)
    asyncio.run(t())


def test_a_bulletin_without_news_keeps_the_news_the_station_had(tmp_path, caplog):
    async def t():
        site = FakeSite()
        site.bulletin_body = bulletin_body()
        st = make(tmp_path, Clock(), site, FakeRadio(), bulletin_poll_s=0.02)
        tasks = await st.start()
        await until(lambda: st.engine.bulletin is not None)
        site.bulletin_body = bulletin_body(news=None, events=3)
        await until(lambda: len(st.engine.bulletin.events) == 3)
        assert [n.headline for n in st.engine.bulletin.news] == ["TCP/IP over the air", "Open Source AMBE"]
        assert json.loads(st.store.get("bulletin"))["news"][1]["headline"] == "Open Source AMBE"
        await stop(tasks)
    caplog.set_level("INFO", logger="meshcorenet")
    asyncio.run(t())
    assert "could not read the news just now" in caplog.text


def test_a_website_before_1_9_is_logged_once_and_the_commands_say_not_available(tmp_path, caplog):
    async def t():
        site, radio = FakeSite(), FakeRadio()
        st = make(tmp_path, Clock(), site, radio, bulletin_poll_s=0.01)
        tasks = await st.start()
        await until(lambda: site.bulletin_polls >= 5 and radio.status.connected)
        command(st, "!net events", int(T0) - 100)
        await until(lambda: radio.channel_sends)
        assert sent_texts(radio) == ["@KJ5HST Events are not available right now."]
        await stop(tasks)
    caplog.set_level("INFO", logger="meshcorenet")
    asyncio.run(t())
    assert caplog.text.count("has no bulletin") == 1


def test_a_failed_fetch_keeps_the_bulletin_and_is_tried_again_sooner(tmp_path, caplog):
    async def t():
        site = FakeSite()
        site.bulletin_body = bulletin_body()
        st = make(tmp_path, Clock(), site, FakeRadio(), bulletin_poll_s=60, bulletin_retry_s=0.01)
        tasks = await st.start()
        await until(lambda: st.engine.bulletin is not None)
        await stop(tasks)
        site.bulletin_body = {"schema": 2}
        st = make(tmp_path, Clock(), site, FakeRadio(), store=st.store, bulletin_poll_s=60, bulletin_retry_s=0.01)
        polls = site.bulletin_polls
        tasks = await st.start()
        await until(lambda: site.bulletin_polls >= polls + 3)  # the retry, not the hourly wait
        assert [n.headline for n in st.engine.bulletin.news] == ["TCP/IP over the air", "Open Source AMBE"]
        await stop(tasks)
    asyncio.run(t())
    assert "not what contract 1.9 promises" in caplog.text
    assert caplog.text.count("could not fetch the website's bulletin") == 1


def test_the_heartbeat_says_what_the_station_cannot_do(tmp_path):
    """Contract 1.2: the channel, the radio's problem, the commit and settings it runs, the sleeps."""
    async def t():
        problem = "the node has no channel '#mcarc-test'"
        site, radio = FakeSite(), FakeRadio(slot=None, problem=problem)
        st = make(tmp_path, Clock(), site, radio)
        tasks = await st.start()
        await until(lambda: site.heartbeats and site.heartbeats[-1]["radio"]["connected"])
        beat = site.heartbeats[-1]
        assert beat["radio"]["channel_found"] is False and "channel_slot" not in beat["radio"]
        assert beat["radio"]["problem"] == problem
        assert beat["commit"] == "abc1234"
        assert beat["config_etag"] == st.store.get("config_etag") and beat["config_etag"].startswith('W/"')
        assert beat["host"] == {"sleeps": 0, "asleep_s": 0}
        status = json.loads(st.cfg.status_file.read_text())
        assert (status["commit"], status["config_etag"], status["host"]) == (
            "abc1234", beat["config_etag"], {"sleeps": 0, "asleep_s": 0})
        await stop(tasks)
    asyncio.run(t())


def test_a_radio_with_the_channel_reports_its_slot_and_no_problem(tmp_path):
    async def t():
        site = FakeSite()
        st = make(tmp_path, Clock(), site, FakeRadio(slot=3), commit=lambda: None)
        tasks = await st.start()
        await until(lambda: site.heartbeats and site.heartbeats[-1]["radio"]["connected"])
        beat = site.heartbeats[-1]
        assert (beat["radio"]["channel_found"], beat["radio"]["channel_slot"], beat["radio"]["problem"]) == (
            True, 3, None)
        assert "commit" not in beat  # an installed copy, or git could not say
        await stop(tasks)
    asyncio.run(t())


def test_a_sleep_is_logged_and_the_website_told_at_once(tmp_path, caplog):
    async def t():
        clock, site, clocks = Clock(), FakeSite(), SleepClocks()
        st = make(tmp_path, clock, site, heartbeat_s=60, sleep_watch=clocks.watch(clock))
        tasks = await st.start()
        await until(lambda: site.heartbeats)
        before = len(site.heartbeats)
        clock.t += 125
        clocks.counting += 125  # asleep: only the clock that counts sleep moved
        await until(lambda: len(site.heartbeats) > before)  # not 60 s later: now
        host = site.heartbeats[-1]["host"]
        assert (host["sleeps"], host["asleep_s"], host["last_sleep_s"]) == (1, 125, 125)
        assert host["last_sleep_at"] == int((T0 + 125 - 125) * 1000)
        assert json.loads(st.cfg.status_file.read_text())["host"] == host
        told = len(site.heartbeats)
        await asyncio.sleep(0.2)  # and then back to the usual pace, not a heartbeat on every turn
        assert len(site.heartbeats) == told
        await stop(tasks)
    with caplog.at_level("WARNING", logger="meshcorenet"):
        asyncio.run(t())
    said = [r.getMessage() for r in caplog.records if "asleep" in r.getMessage()]
    assert len(said) == 1 and said[0].startswith("the computer was asleep for 2 min 05 s, from about ")


def test_a_website_that_refuses_the_station_is_not_internet_ok(tmp_path):
    """NET STATUS used to say "internet ok" while every heartbeat and event was refused."""
    async def t():
        site = FakeSite()
        site.refuse = True
        st = make(tmp_path, Clock(), site)
        tasks = await st.start()
        await until(lambda: st.engine.health.internet == "refused by the website")
        site.refuse = False
        await until(lambda: st.engine.health.internet == "ok")
        await stop(tasks)
    asyncio.run(t())


def test_a_config_for_another_station_id_is_logged(tmp_path, caplog):
    async def t():
        site = FakeSite()
        site.config_body = example_json([], channel="#mcarc-test", station="kd5dx-2")
        st = make(tmp_path, Clock(), site)
        tasks = await st.start()
        await stop(tasks)
    with caplog.at_level("ERROR", logger="meshcorenet"):
        asyncio.run(t())
    assert any("knows this station's credential as 'kd5dx-2', but config.toml says station = 'kd5dx-test'"
               in r.getMessage() for r in caplog.records)


def test_a_config_for_this_station_or_from_an_older_website_is_not_logged(tmp_path, caplog):
    async def t():
        for body in (example_json([], channel="#mcarc-test", station=STATION),
                     example_json([], channel="#mcarc-test")):
            site = FakeSite()
            site.config_body = body
            st = make(tmp_path, Clock(), site, store=Store(tmp_path / f"{len(body)}.db"))
            await stop(await st.start())
    with caplog.at_level("ERROR", logger="meshcorenet"):
        asyncio.run(t())
    assert not any("credential as" in r.getMessage() for r in caplog.records)


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_the_commit_is_read_from_the_checkout_the_code_runs_from(tmp_path):
    repo = tmp_path / "checkout"
    (repo / "meshcore_net").mkdir(parents=True)
    (repo / "meshcore_net" / "x.py").write_text("x = 1\n")
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-q", "-m", "x")
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short=7", "HEAD"], capture_output=True,
                         text=True).stdout.strip()
    assert source_commit(repo / "meshcore_net") == sha
    (repo / "meshcore_net" / "x.py").write_text("x = 2\n")
    assert source_commit(repo / "meshcore_net") == f"{sha}-dirty"
    (repo / "notes.txt").write_text("untracked files are not local changes to the code\n")
    git(repo, "checkout", "-q", "--", "meshcore_net/x.py")
    assert source_commit(repo / "meshcore_net") == sha


def test_an_installed_copy_reports_no_commit(tmp_path):
    repo = tmp_path / "project"
    pkg = repo / ".venv" / "lib" / "site-packages" / "meshcore_net"
    pkg.mkdir(parents=True)
    (repo / "README").write_text("a project that installed MeshCoreNet into its own venv\n")
    git(repo, "init", "-q")
    git(repo, "add", "README")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-q", "-m", "x")
    assert source_commit(pkg) is None  # inside a checkout with a HEAD, but not the checkout's own package
    assert source_commit(tmp_path / "nowhere") is None


def test_spans_read_as_a_person_would_say_them():
    assert [span(s) for s in (0, 45, 125, 3599, 31_140)] == ["0 s", "45 s", "2 min 05 s", "59 min 59 s",
                                                              "8 h 39 min"]


def test_sigterm_stops_the_station_cleanly_and_its_last_status_says_so(tmp_path):
    """pkill sends SIGTERM. Before, the process died at once and status.json said "connected"."""
    async def t():
        site = FakeSite()
        st = make(tmp_path, Clock(), site)
        run = asyncio.create_task(st.run())
        await until(lambda: site.heartbeats and site.heartbeats[-1]["radio"]["connected"])
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(run, 3)  # ends, and without an error
        status = json.loads(st.cfg.status_file.read_text())
        assert status["stopped_at"] == int(T0 * 1000)
        assert (status["radio"]["connected"], status["radio"]["problem"]) == (False, "the station stopped")
    asyncio.run(t())


def test_cancelling_the_station_still_leaves_a_last_status(tmp_path):
    """Ctrl-C cancels it from outside: the cancellation goes on up, after the last status."""
    async def t():
        site = FakeSite()
        st = make(tmp_path, Clock(), site)
        run = asyncio.create_task(st.run())
        await until(lambda: site.heartbeats)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        assert json.loads(st.cfg.status_file.read_text())["stopped_at"] is not None
    asyncio.run(t())


class WireSite(FakeSite):
    """A FakeSite that also keeps each heartbeat exactly as the real Site would send it."""

    def __init__(self):
        super().__init__()
        self.wire: list[dict] = []

    async def heartbeat(self, body):
        real = Site("http://localhost:4321", STATION, token="t" * 16)

        async def call(method, endpoint, sent=None, **kw):
            self.wire.append(sent)
            return Answer(204)
        real.call = call
        await real.heartbeat(body)
        return await super().heartbeat(body)


def website_heartbeats(mcarc: Path, bodies: list[dict], tmp: Path) -> list:
    """The website's own checkHeartbeat (bundled from TypeScript with esbuild) on each body:
    the kept value when it accepts one, its problems when it does not."""
    subprocess.run([str(mcarc / "node_modules/.bin/esbuild"), str(mcarc / "src/utils/mesh-contract.ts"), "--bundle",
                    "--format=esm", f"--outfile={tmp / 'contract.mjs'}", "--log-level=warning"], check=True)
    (tmp / "run.mjs").write_text(
        "import { checkHeartbeat } from './contract.mjs';\n"
        "let s = ''; process.stdin.on('data', (d) => (s += d)); process.stdin.on('end', () => {\n"
        f"  const out = JSON.parse(s).map((b) => {{ const r = checkHeartbeat(b, {json.dumps(STATION)});"
        " return r.ok ? { ok: r.value } : { problems: r.problems }; });\n"
        "  process.stdout.write(JSON.stringify(out)); });\n")
    done = subprocess.run(["node", str(tmp / "run.mjs")], input=json.dumps(bodies), capture_output=True, text=True,
                          check=True)
    return json.loads(done.stdout)


MCARC_DIR = os.environ.get("MCARC_DIR")


@pytest.mark.skipif(not MCARC_DIR, reason="set MCARC_DIR to a KD5DX/mcarc checkout with node_modules to compare "
                                          "with the website's check")
def test_the_websites_own_check_accepts_real_heartbeats_and_keeps_every_new_field(tmp_path):
    """A heartbeat the website refuses counts as the website being down, so a field the two
    disagree about would show a healthy station as offline."""
    async def wire(radio, sleep_s, n):
        clock, site, clocks = Clock(), WireSite(), SleepClocks()
        home = tmp_path / str(n)
        home.mkdir()
        st = make(home, clock, site, radio, sleep_watch=clocks.watch(clock))
        tasks = await st.start()
        await until(lambda: site.heartbeats and site.heartbeats[-1]["radio"]["connected"])
        if sleep_s:
            clock.t += sleep_s
            clocks.counting += sleep_s
            await until(lambda: site.heartbeats[-1]["host"]["sleeps"] == 1)
        await stop(tasks)
        return site.wire[-1]

    async def bodies():
        return [await wire(FakeRadio(slot=None, problem="the node has no channel 'MCARC' " + "x" * 300), 125, 0),
                await wire(FakeRadio(slot=3), 0, 1)]

    sent = asyncio.run(bodies())
    kept = website_heartbeats(Path(MCARC_DIR), sent, tmp_path)
    for body, answer in zip(sent, kept):
        assert "ok" in answer, answer
        value = answer["ok"]
        for key in ("commit", "config_etag"):
            assert value[key] == body[key], key
        assert value["host"] == {"last_sleep_at": None, "last_sleep_s": None, **body["host"]}  # absent is null there
        for key in ("connected", "channel_found", "problem"):
            assert value["radio"][key] == body["radio"][key], key
        assert value["radio"]["channel_slot"] == body["radio"].get("channel_slot")
    assert kept[0]["ok"]["host"]["last_sleep_s"] == 125 and kept[0]["ok"]["radio"]["channel_found"] is False
    assert len(kept[0]["ok"]["radio"]["problem"]) == 200  # cut to the contract's limit, not refused
    assert kept[1]["ok"]["radio"]["channel_slot"] == 3 and kept[1]["ok"]["host"]["last_sleep_at"] is None


# ---- the watchdog ----------------------------------------------------------------------------

HOOK = "https://discord.com/api/webhooks/123/token-for-tests"


class FakeDiscord:
    def __init__(self):
        self.posts: list = []
        self.ok = True

    async def __call__(self, webhook, post, mention):
        assert webhook == HOOK
        self.posts.append(post)
        return (self.ok, False)

    def kinds(self) -> list[str]:
        return [p.kind for p in self.posts]


def watched(tmp_path, clock, site, discord, **kw) -> Station:
    from meshcore_net.alerts import write_alerts
    write_alerts(tmp_path, HOOK, "", now=1)
    return make(tmp_path, clock, site, alert_post=discord, watch_s=0.01, **kw)


async def minutes(clock, n: int, step_s: float = 30.0):
    """Move the station's clock on ``n`` minutes, letting its loops run at each step."""
    for _ in range(int(n * 60 / step_s)):
        clock.t += step_s
        await asyncio.sleep(0.03)


def test_the_watchdog_tells_discord_after_10_minutes_and_once_when_it_is_fixed(tmp_path):
    async def t():
        clock, site, discord = Clock(), FakeSite(), FakeDiscord()
        st = watched(tmp_path, clock, site, discord)
        tasks = await st.start()
        await until(lambda: site.heartbeats)
        site.limit = True
        await minutes(clock, 8)
        assert discord.posts == []  # under 10 minutes: nothing
        await minutes(clock, 4)
        await until(lambda: discord.kinds() == ["alert"])
        assert discord.posts[0].title == "MeshCore station kd5dx-test: the website's database hit its daily limit"
        status = json.loads((tmp_path / "status.json").read_text())
        assert status["watchdog"]["discord"] == "set" and status["watchdog"]["incident"]["alerts_sent"] == 1
        assert HOOK not in (tmp_path / "status.json").read_text()
        await minutes(clock, 10)
        assert discord.kinds() == ["alert"]  # the next is 30 minutes after the first
        site.limit = False
        await until(lambda: discord.kinds() == ["alert", "fixed"])
        assert discord.posts[1].title == "MeshCore station kd5dx-test: the website is answering again"
        await minutes(clock, 2)
        assert discord.kinds() == ["alert", "fixed"]
        await stop(tasks)
    asyncio.run(t())


def test_a_restart_mid_incident_neither_forgets_it_nor_says_it_again(tmp_path):
    async def t():
        clock, site, discord = Clock(), FakeSite(), FakeDiscord()
        first = watched(tmp_path, clock, site, discord)
        tasks = await first.start()
        site.down = True
        await minutes(clock, 12)
        await until(lambda: discord.kinds() == ["alert"])
        await stop(tasks)
        first.store.close()

        clock.t += MINUTE  # the station restarts; the website is still away
        second = watched(tmp_path, clock, site, discord)
        tasks = await second.start()
        await minutes(clock, 5)
        assert discord.kinds() == ["alert"]
        await minutes(clock, 23)  # past 30 minutes after the first alert
        await until(lambda: discord.kinds() == ["alert", "alert"])
        assert discord.posts[1].count == 2
        since = discord.posts[0].text.split(" (")[0]  # "Since 7:30 PM": when the website went away
        assert discord.posts[1].text.startswith(since + " (")  # not when the second process started
        await stop(tasks)
    asyncio.run(t())


def test_with_no_webhook_set_the_alert_goes_to_the_log(tmp_path, caplog):
    async def t():
        clock, site = Clock(), FakeSite()
        st = make(tmp_path, clock, site, watch_s=0.01)
        tasks = await st.start()
        site.down = True
        await minutes(clock, 11)
        await until(lambda: "meshcorenet alerts discord" in caplog.text)
        status = json.loads((tmp_path / "status.json").read_text())
        assert status["watchdog"]["discord"] == "not set"
        await stop(tasks)
    with caplog.at_level("WARNING", logger="meshcorenet"):
        asyncio.run(t())
    assert "MeshCore station kd5dx-test can't reach the website" in caplog.text


def test_a_database_limits_long_wait_ends_as_soon_as_a_heartbeat_is_answered(tmp_path):
    async def t():
        clock, site = Clock(), FakeSite()
        st = make(tmp_path, clock, site)
        tasks = await st.start()
        site.limit = True
        drill(st)
        await until(lambda: st.store.pending_count() > 0 and st.delivery.last is LIMIT_ANSWER)
        site.limit = False  # the limit resets long before the hour the 503 asked for
        await until(lambda: st.store.pending_count() == 0)
        assert "net.opened" in site.types()
        await stop(tasks)
    asyncio.run(t())
