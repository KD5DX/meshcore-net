"""The station running as a whole, with a pretend node and a pretend website on a clock the
test moves: a drill commanded by direct message from open to close, a restart in the middle
of a net that resumes silently, an outbox that survives the website going away and drains
in order when it returns, and the cached config when the website cannot be reached."""

import asyncio
import json

import pytest

from meshcore_net import runner as runner_mod
from meshcore_net import site as site_mod
from meshcore_net.engine import Advert, ChannelMessage, DirectMessage, Reply, Send
from meshcore_net.localconfig import LocalConfig
from meshcore_net.netconfig import example_json
from meshcore_net.radio import RadioSettings, RadioStatus
from meshcore_net.runner import Station, Transmitter
from meshcore_net.site import Answer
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


class FakeSite:
    def __init__(self):
        self.station = STATION
        self.down = False
        self.raise_next = 0  # heartbeats that raise
        self.stored: dict[int, dict] = {}
        self.heartbeats: list[dict] = []
        self.config_body = example_json([], channel="#mcarc-test")
        self.console: list[dict] = []  # commands queued on the website's console
        self.has_console = True
        self.command_polls = 0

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

    async def close(self):
        pass

    def types(self) -> list[str]:
        return [self.stored[s]["type"] for s in sorted(self.stored)]


class FakeRadio:
    def __init__(self, name: str = BOT):
        self.status = RadioStatus(transport="ble")
        self.name = name
        self.channel = None
        self.channel_sends: list[tuple[str, int]] = []
        self.replies: list[tuple[str, str]] = []
        self.on_change = lambda s: None
        self.raise_next = 0  # sends that raise, as a library or a vanished handle can
        self.fail_next = 0  # sends the node refuses (send_channel returns False)

    def use_channel(self, name):
        self.channel = name

    async def run(self):
        self.status.connected, self.status.node_name, self.status.channel_slot = True, self.name, 1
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


def local(tmp_path) -> LocalConfig:
    return LocalConfig(home=tmp_path, station=STATION, site="http://localhost:4321",
                       radio=RadioSettings(transport="ble"), key_file=tmp_path / "station.key")


def make(tmp_path, clock, site=None, radio=None, store=None) -> Station:
    return Station(local(tmp_path), store=store or Store(tmp_path / "station.db"), site=site or FakeSite(),
                   radio=radio or FakeRadio(), clock=clock, clock_synced=lambda: True, tick_s=0.005,
                   config_poll_s=0.05, heartbeat_s=0.05, send_gap_s=0, commands_poll_s=0.01,
                   commands_backoff_s=0.5)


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


def drill(station: Station, minutes: int = 10) -> None:
    station.put(Advert(OP_KEY, "KJ5HST Terrell", "companion"))
    station.put(DirectMessage(OP_KEY[:12], f"NET DRILL {minutes}"))


def test_a_drill_by_direct_message_runs_from_open_to_close_and_reaches_the_website(tmp_path):
    async def t():
        clock, site, radio = Clock(), FakeSite(), FakeRadio()
        st = make(tmp_path, clock, site, radio)
        tasks = await st.start()
        assert radio.channel == "#mcarc-test"
        await until(lambda: radio.status.connected)
        drill(st)
        await until(lambda: radio.channel_sends and radio.replies)
        assert radio.channel_sends[0][0].startswith("DRILL: ")
        assert radio.replies[0][1].startswith("Drill net open until")
        st.put(ChannelMessage("AI5KC James: AI5KC James EL09oj #MCARCNET", int(T0) + 30, hops=3))
        for _ in range(22):  # 11 minutes in 30-second steps, so the announcement falls due on time
            clock.t += 30
            await asyncio.sleep(0.02)
        await until(lambda: any("CLOSED" in s for s, _ in radio.channel_sends))
        await until(lambda: "net.closed" in site.types() and st.store.pending_count() == 0)
        assert sorted(site.stored) == list(range(1, len(site.stored) + 1))
        assert site.types()[:3] == ["command", "operator.pinned", "net.opened"]
        assert [e["data"]["kind"] for e in site.stored.values() if e["type"] == "net.message"] == [
            "bot", "checkin", "bot", "bot"]
        await until(lambda: site.heartbeats)
        assert site.heartbeats[-1]["radio"]["connected"] is True
        status = json.loads((tmp_path / "status.json").read_text())
        assert status["net"] is None and status["node_name"] == BOT and status["outbox"]["pending"] == 0
        await stop(tasks)
    asyncio.run(t())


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
        st.put(DirectMessage(OP_KEY[:12], "NET STATUS"))
        await until(lambda: any("internet down" in text for _, text in radio.replies))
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
        station.put(DirectMessage(OP_KEY[:12], "NET CLOSE"))
        await until(lambda: radio.channel_sends)
        first = radio.channel_sends[0][0]
        assert first.startswith("DRILL: ") and "CLOSED" in first  # the opening raised; the closing went out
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
        station.put(DirectMessage(OP_KEY[:12], "NET CLOSE"))
        await until(lambda: "net.closed" in site.types() and station.store.pending_count() == 0
                    and any(e["type"] == "net.message" for e in site.stored.values()))
        said = [e["data"]["text"] for e in site.stored.values() if e["type"] == "net.message"]
        assert len(said) == 1 and "CLOSED" in said[0]
        assert said[0] == radio.channel_sends[0][0]
        await stop(tasks)
    with caplog.at_level("WARNING", logger="meshcorenet"):
        asyncio.run(t())
    assert any(r.getMessage().startswith("not sent on the channel: DRILL: ") for r in caplog.records)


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
        assert done["id"] == 7 and done["reply"].startswith("Drill net open until")
        assert radio.channel_sends[0][0].startswith("DRILL: ") and radio.replies == []
        await until(lambda: site.heartbeats)
        assert site.heartbeats[-1]["commands"] is True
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
