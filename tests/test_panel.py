"""The station's panel: its settings, the model it shows, its hooks into the station, and the
page itself.

The panel must never cost the net anything: it is off unless asked for, a ``[panel]`` it
cannot use leaves the station running without it, its hook runs after the sends are handed
to the transmitter and inside its own guard, and its server failing to start is logged."""

from __future__ import annotations

import pytest

from meshcore_net import cli
from meshcore_net.localconfig import PANEL_PORT, LocalConfig, PanelSettings


def setup(home, *extra):
    return cli.main(["--home", str(home), "setup", "--station", "kd5dx-1", "--site", "https://mcarc.org/",
                     "--transport", "usb", "--port", "auto", *extra])


def edit(home, old: str, new: str) -> None:
    path = home / "config.toml"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


# ---- settings -------------------------------------------------------------------------------

def test_the_panel_is_off_unless_asked_for_and_setup_writes_it_off(tmp_path):
    assert setup(tmp_path) == 0
    panel = LocalConfig.load(tmp_path).panel
    assert panel == PanelSettings(enabled=False, listen="local", port=PANEL_PORT) and not panel.on
    assert "[panel]" in (tmp_path / "config.toml").read_text()


def test_a_config_from_before_the_panel_loads_with_the_panel_off(tmp_path):
    setup(tmp_path)
    path = tmp_path / "config.toml"
    path.write_text(path.read_text().split("[panel]")[0])  # what every station had until now
    panel = LocalConfig.load(tmp_path).panel
    assert not panel.on and panel.problem is None


def test_setup_run_again_keeps_a_hand_edited_panel(tmp_path):
    setup(tmp_path)
    edit(tmp_path, "enabled = false", "enabled = true")
    edit(tmp_path, f"port = {PANEL_PORT}", "port = 8770")
    assert cli.main(["--home", str(tmp_path), "setup", "--station", "kd5dx-2"]) == 0
    cfg = LocalConfig.load(tmp_path)
    assert cfg.station == "kd5dx-2"
    assert cfg.panel.on and cfg.panel.port == 8770


@pytest.mark.parametrize("raw, words", [
    ({"enabled": True, "listen": "everywhere"}, "is not \"local\" or \"lan\""),
    ({"enabled": True, "port": 80}, "port = 80"),
    ({"enabled": True, "port": "8765"}, "port = '8765'"),
    ({"enabled": "yes"}, "not true or false"),
    ("on", "not a table"),
])
def test_a_panel_it_cannot_use_is_off_and_says_why(raw, words):
    panel = PanelSettings.parse(raw)
    assert not panel.on and words in panel.problem


def test_setup_keeps_a_lan_panel(tmp_path):
    setup(tmp_path)
    edit(tmp_path, "enabled = false", "enabled = true")
    edit(tmp_path, 'listen = "local"', 'listen = "lan"')
    assert cli.main(["--home", str(tmp_path), "setup"]) == 0
    panel = LocalConfig.load(tmp_path).panel
    assert panel.on and panel.listen == "lan"


# ---- the model, and its hooks into the station ----------------------------------------------

import asyncio  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402

from test_station import T0, Clock, FakeRadio, FakeSite, drill, make, stop, until  # noqa: E402

from meshcore_net.checkin import message_id  # noqa: E402
from meshcore_net.engine import Advert, ChannelMessage, Emit, Heard, Send  # noqa: E402
from meshcore_net.panel import Panel  # noqa: E402
from meshcore_net.panelstate import FEED_MAX, PanelState  # noqa: E402
from meshcore_net.runner import Transmitter  # noqa: E402
from meshcore_net.store import Store  # noqa: E402

REPEATER_KEY = "a5f0" + "11" * 30


def checkin(st, call: str, ts: int, *, hops: int = 2, snr: float = 9.5,
            paths=((1, ("a5", "b7"), 9.5),)) -> str:
    """A member's check-in on the channel, and the copies of it the node heard."""
    text = f"{call} Op: {call} Op Castroville #MCARCNET"
    st.put(ChannelMessage(text, ts, hops, snr))
    mid = message_id(ts, text)
    for size, path, s in paths:
        st.put(Heard(mid, size, path, s, -90))
    return mid


def with_panel(st, state: PanelState | None = None) -> PanelState:
    """A panel on a port of its own (0: any free one), around ``state``."""
    st.panel = Panel(st, PanelSettings(enabled=True, port=0), state=state or PanelState(st))
    return st.panel.state


async def finish(st, tasks) -> None:
    await stop(tasks)
    await st._stop_panel()


def feed(panel, now=0):
    return panel.snapshot(now)["feed"]


def test_a_message_the_mesh_delivers_twice_is_one_line_in_the_feed(tmp_path):
    async def t():
        st = make(tmp_path, Clock())
        panel = with_panel(st)
        tasks = await st.start()
        st.put(ChannelMessage("AI5KC James: anyone on?", int(T0), 1, 9.0))
        st.put(ChannelMessage("AI5KC James: anyone on?", int(T0), 3, 4.0))  # flooded again by a repeater
        st.put(ChannelMessage("AI5KC James: anyone on?", int(T0) + 60, 1, 9.0))  # said again: a new message
        await until(lambda: st.queue.empty() and len(feed(panel)) >= 2)
        await asyncio.sleep(0.05)
        lines = feed(panel)
        assert [(x["sender"], x["text"], x["hops"]) for x in lines] == [
            ("AI5KC James", "anyone on?", 1), ("AI5KC James", "anyone on?", 1)]
        await finish(st, tasks)
    asyncio.run(t())


@pytest.mark.parametrize("ares", [False, True, None])
def test_the_state_says_whether_ares_nets_are_on(tmp_path, ares):
    async def t():
        site = FakeSite()
        if ares is not None:  # None: a website older than contract 1.6 sends no field
            site.config_body["ares"] = ares
        st = make(tmp_path, Clock(), site=site)
        panel = with_panel(st)
        tasks = await st.start()
        await until(lambda: st.engine is not None)
        assert panel.snapshot(int(T0 * 1000))["ares"] is (ares is not False)
        await finish(st, tasks)
    asyncio.run(t())


def test_the_state_shows_an_activated_net_and_that_ares_nets_open_by_direct_message(tmp_path):
    from meshcore_net.aresgate import ARES_SECRET_FILE
    from meshcore_net.engine import DirectMessage
    from meshcore_net.panelauth import Secret, write_secret

    async def t():
        write_secret(tmp_path, Secret.new("flood-2026", 0), ARES_SECRET_FILE)
        site = FakeSite()
        site.config_body.update(ares=True, ares_coordinators=["KI5VKS"])
        st = make(tmp_path, Clock(), site=site)
        panel = with_panel(st)
        tasks = await st.start()
        await until(lambda: st.engine is not None)
        st.put(Advert(key="e1488e01aabb" + "00" * 26, name="KI5VKS Elwin", type="companion"))
        st.put(DirectMessage("e1488e01aabb", "!net activate flood-2026 emergency KJ5HST 30 Flooding", at=st.now_ms()))
        await until(lambda: st.engine.net is not None)
        snap = panel.snapshot(st.now_ms())
        await finish(st, tasks)
        return snap

    snap = asyncio.run(t())
    assert snap["activation_by_dm"] is True
    assert snap["net"]["activation"] == {"by": "KI5VKS", "node": "e1488e01aabb", "ncs": "KJ5HST", "ncs_node": None,
                                         "purpose": "Flooding"}


def test_the_feed_keeps_the_last_200_lines(tmp_path):
    st = make(tmp_path, Clock())
    panel = PanelState(st)
    for i in range(FEED_MAX + 5):
        panel.observe(ChannelMessage(f"W5XYZ Sam: test {i}", int(T0) + i), [], int(T0 * 1000))
    lines = feed(panel)
    assert len(lines) == FEED_MAX and lines[0]["text"] == "test 5" and lines[-1]["text"] == f"test {FEED_MAX + 4}"


def test_each_send_shows_in_the_feed_and_then_what_became_of_it(tmp_path):
    async def t():
        radio = FakeRadio()
        st = make(tmp_path, Clock(), radio=radio)
        panel = with_panel(st)
        tasks = await st.start()
        await until(lambda: radio.status.connected)
        radio.fail_next = 1
        drill(st)  # the opening is refused by the node
        await until(lambda: any(x["dir"] == "out" and x["status"] == "failed" for x in feed(panel)))
        st.put(ChannelMessage("KJ5HST Terrell: !net status", int(T0) + 5))
        await until(lambda: any(x["dir"] == "out" and x["status"] == "sent" for x in feed(panel)))
        lines = feed(panel)
        assert [x["kind"] for x in lines if x["dir"] == "in"] == ["command", "command"]
        out = [x for x in lines if x["dir"] == "out"]
        assert out[0]["text"].startswith("EMCOM EXERCISE") and out[0]["status"] == "failed"
        assert out[1]["text"].startswith("@KJ5HST") and out[1]["status"] == "sent"
        await finish(st, tasks)
    asyncio.run(t())


def test_a_send_dropped_by_silence_or_after_the_hold_is_reported_as_dropped():
    async def t():
        radio = FakeRadio()
        told: list[tuple[str, str]] = []
        tx = Transmitter(radio, gap_s=0, hold_s=0.05, on_outcome=lambda a, r: told.append((a.text, r)))
        task = asyncio.create_task(tx.run())
        tx.put(Send("held too long", 1))  # the node is not connected
        await until(lambda: told)
        tx.put(Send("one", 2))
        tx.put(Send("two", 3))
        tx.silence()  # STOP: the queue is dropped
        await asyncio.sleep(0.02)
        task.cancel()
        assert told == [("held too long", "dropped"), ("one", "dropped"), ("two", "dropped")]
    asyncio.run(t())


def test_a_report_that_raises_never_stops_a_send_or_its_record(caplog):
    async def t():
        radio = FakeRadio()
        radio.status.connected = True
        records = []

        def outcome(action, result):
            raise RuntimeError("the panel broke")

        tx = Transmitter(radio, gap_s=0, on_sent=records.append, on_outcome=outcome)
        task = asyncio.create_task(tx.run())
        tx.put(Send("first", 1, record=Emit("net.message", 1, {"msg": "a"})))
        tx.put(Send("second", 2))
        await until(lambda: len(radio.channel_sends) == 2)
        task.cancel()
        assert [r.data["msg"] for r in records] == ["a"]
    with caplog.at_level(logging.ERROR, logger="meshcorenet"):
        asyncio.run(t())
    assert "could not report a send as sent" in caplog.text


def test_the_panel_looks_only_after_every_send_is_with_the_transmitter(tmp_path):
    """Its hook runs after the sends are handed over, so nothing it does can hold one back."""
    async def t():
        st = make(tmp_path, Clock())
        queued_when_seen: list[int] = []

        class Watching(PanelState):
            def observe(self, inp, actions, at):
                if any(isinstance(a, Send) for a in actions):
                    queued_when_seen.append(st.tx.queue.qsize())
                super().observe(inp, actions, at)

        with_panel(st, Watching(st))
        tasks = await st.start()
        for task in tasks:
            if task.get_name() == "transmitter":
                task.cancel()  # nothing takes from its queue now
        drill(st)
        await until(lambda: queued_when_seen)
        assert queued_when_seen[0] >= 1
        await finish(st, tasks)
    asyncio.run(t())


def test_a_panel_that_raises_never_stops_a_send_or_the_station(tmp_path, caplog):
    async def t():
        clock, site, radio = Clock(), FakeSite(), FakeRadio()
        st = make(tmp_path, clock, site, radio)

        class Broken(PanelState):
            def observe(self, inp, actions, at):
                raise RuntimeError("the panel broke")

        with_panel(st, Broken(st))
        tasks = await st.start()
        await until(lambda: radio.status.connected)
        drill(st)
        await until(lambda: radio.channel_sends)
        assert radio.channel_sends[0][0].startswith("EMCOM EXERCISE")
        checkin(st, "AI5KC", int(T0) + 30)
        await until(lambda: "net.reception" in site.types())
        await asyncio.sleep(0.05)  # many more ticks, each one failing in the panel
        await finish(st, tasks)
    with caplog.at_level(logging.ERROR, logger="meshcorenet"):
        asyncio.run(t())
    assert caplog.text.count("the panel's observe failed") == 1  # once a minute, not once a tick


def test_a_station_restarted_in_the_middle_of_a_net_shows_the_same_roster(tmp_path):
    async def t():
        clock, site = Clock(), FakeSite()
        first = make(tmp_path, clock, site, FakeRadio())
        panel = with_panel(first)
        tasks = await first.start()
        first.put(Advert(REPEATER_KEY, "KJ5HST Repeater", "repeater", 29.505, -98.915))
        drill(first, 30)
        await until(lambda: first.engine.net is not None)
        checkin(first, "AI5KC", int(T0) + 30, hops=6, snr=13.8,
                paths=[(2, ("1d56", "a5f0"), 13.8), (1, ("b7", "a5"), 6.25)])
        checkin(first, "W5XYZ", int(T0) + 40, hops=0, snr=11.0, paths=[(1, (), 11.0)])
        await until(lambda: len(panel.snapshot(first.now_ms())["net"]["roster"]) == 2
                    and sum(len(r["paths"]) for r in panel.snapshot(first.now_ms())["net"]["roster"]) == 3)
        before = panel.snapshot(first.now_ms())["net"]
        await finish(first, tasks)
        first.store.close()

        clock.t += 60  # the computer restarts
        second = make(tmp_path, clock, site, FakeRadio())
        again = with_panel(second)
        tasks = await second.start()
        after = again.snapshot(second.now_ms())["net"]
        await finish(second, tasks)
        assert after["open"] and after["id"] == before["id"]
        assert after["roster"] == before["roster"]
        ai5kc = after["roster"][0]
        assert (ai5kc["station"], ai5kc["hops"], ai5kc["snr"]) == ("AI5KC", 6, 13.8)
        assert [p["path"] for p in ai5kc["paths"]] == [["1d56", "a5f0"], ["b7", "a5"]]
        assert ai5kc["paths"][1]["via"][1]["name"] == "KJ5HST Repeater"
    asyncio.run(t())


def test_a_closed_net_stays_on_the_panel_as_the_last_net_even_after_a_restart(tmp_path):
    async def t():
        clock, site = Clock(), FakeSite()
        first = make(tmp_path, clock, site, FakeRadio())
        panel = with_panel(first)
        tasks = await first.start()
        drill(first, 10)
        await until(lambda: first.engine.net is not None)
        checkin(first, "AI5KC", int(T0) + 30)
        first.put(ChannelMessage("KJ5HST Terrell: !net close", int(T0) + 60))
        await until(lambda: first.engine.net is None and panel.snapshot(first.now_ms())["net"]["status"])
        last = panel.snapshot(first.now_ms())["net"]
        await finish(first, tasks)
        first.store.close()
        assert (last["open"], last["status"], last["kind"]) == (False, "closed_early", "drill")
        assert [r["station"] for r in last["roster"]] == ["AI5KC"] and last["roster"][0]["paths"]

        second = make(tmp_path, clock, site, FakeRadio())
        again = with_panel(second)
        tasks = await second.start()
        after = again.snapshot(second.now_ms())["net"]
        await finish(second, tasks)
        assert after == last
    asyncio.run(t())


def test_the_etag_changes_with_the_state_and_never_matches_a_station_from_before_a_restart(tmp_path):
    st = make(tmp_path, Clock())
    before, after = PanelState(st, run="aaaa1111"), PanelState(st, run="bbbb2222")
    tag = before.etag('{"net": "drill"}')
    assert before.etag('{"net": "drill"}') == tag  # unchanged: the page is told 304
    assert before.etag('{"net": null}') != tag
    # A restarted station starts its versions again, and its state is not the old one.
    assert after.etag('{"net": "the new one"}') != tag


def test_the_outbox_is_counted_at_most_every_5_seconds(tmp_path):
    st = make(tmp_path, Clock())
    panel = PanelState(st)
    counts = []
    st.store.pending_count = lambda: counts.append(1) or len(counts)
    for ms in (0, 1000, 4999, 5000, 5001, 10_000):
        panel.snapshot(ms)
    assert len(counts) == 3


# ---- the page --------------------------------------------------------------------------------

import re  # noqa: E402
from pathlib import Path  # noqa: E402

STATIC = Path(__file__).parent.parent / "meshcore_net" / "panel_static"


@pytest.mark.parametrize("script", sorted(p.name for p in STATIC.glob("*.js")))
def test_the_page_never_puts_text_from_the_air_into_markup(script):
    """Everything the page shows came over the air or from the website: it is set as text."""
    code = re.sub(r"/\*.*?\*/", "", (STATIC / script).read_text(), flags=re.S)  # comments may name the rule
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert sink not in code, sink


@pytest.mark.parametrize("page, files", [
    ("index.html", ["icon.svg", "leaflet/leaflet.css", "leaflet/leaflet.js", "map.js", "panel.css", "panel.js"]),
    ("login.html", ["icon.svg", "login.js", "panel.css"]),
    ("nopin.html", ["icon.svg", "panel.css"]),
])
def test_every_file_a_page_names_is_in_the_package(page, files):
    text = (STATIC / page).read_text()
    named = re.findall(r'(?:href|src)="/static/([^"]+)"', text)
    assert sorted(named) == files
    assert all((STATIC / name).is_file() for name in named)
    assert re.search(r'style="|<style', text) is None  # the panel's CSP allows no inline style
    assert re.search(r"<script>|\son[a-z]+=", text) is None  # nor inline script or handlers


def test_every_page_in_the_package_is_checked_above():
    assert sorted(p.name for p in STATIC.glob("*.html")) == ["index.html", "login.html", "nopin.html"]


# ---- the server ------------------------------------------------------------------------------

import socket  # noqa: E402

import aiohttp  # noqa: E402

from meshcore_net.localconfig import LocalConfig as _LocalConfig  # noqa: E402
from meshcore_net.panel import host_name  # noqa: E402
from meshcore_net.radio import RadioSettings  # noqa: E402


async def get(port: int, path: str, host: str | None = None, **headers):
    """A GET to the panel, as a browser naming ``host`` would send it."""
    async with aiohttp.ClientSession() as http:
        async with http.get(f"http://127.0.0.1:{port}{path}",
                            headers={"Host": host or f"127.0.0.1:{port}", **headers}) as r:
            return r.status, r.headers.copy(), await r.read()  # names stay case-insensitive


@pytest.mark.parametrize("host, name", [
    ("localhost:8765", "localhost"), ("127.0.0.1", "127.0.0.1"), ("[::1]:8765", "::1"), ("LOCALHOST.", "localhost"),
    ("evil.example:8765", "evil.example"), ("", ""), (None, ""), ("[::1", ""),
])
def test_the_host_header_is_read_without_its_port(host, name):
    assert host_name(host) == name


def test_the_page_and_its_state_are_served_to_this_computer_only(tmp_path, caplog):
    async def t():
        st = make(tmp_path, Clock())
        with_panel(st)
        tasks = await st.start()
        port = st.panel.port
        status, headers, page = await get(port, "/")
        assert status == 200 and b"<title>Net station</title>" in page
        assert headers["Content-Security-Policy"].startswith("default-src 'self'")
        assert (await get(port, "/static/panel.js"))[0] == 200
        assert (await get(port, "/static/nothing.js"))[0] == 404

        status, headers, body = await get(port, "/api/state")
        state = json.loads(body)
        assert status == 200 and state["run"] == st.panel.state.run and state["waiting"] is None
        assert int(headers["X-Panel-Now"]) == st.now_ms()
        tag = headers["ETag"]
        status, headers, body = await get(port, "/api/state", **{"If-None-Match": tag})
        assert (status, body, headers["ETag"]) == (304, b"", tag) and "X-Panel-Now" in headers
        st.put(ChannelMessage("AI5KC James: anyone on?", int(T0)))
        await until(lambda: feed(st.panel.state))
        status, headers, body = await get(port, "/api/state", **{"If-None-Match": tag})
        assert status == 200 and headers["ETag"] != tag and json.loads(body)["feed"][0]["text"] == "anyone on?"

        for host in (f"localhost:{port}", f"[::1]:{port}", "localhost"):
            assert (await get(port, "/api/state", host))[0] == 200, host
        for host in (f"evil.example:{port}", "mcarc.org", f"192.168.86.41:{port}"):
            status, headers, _ = await get(port, "/api/state", host)
            assert status == 400 and "X-Frame-Options" in headers, host
        await finish(st, tasks)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(t())
    assert not [r for r in caplog.records if r.name == "aiohttp.access"]  # a page asking every second


def test_the_panel_says_the_station_is_waiting_for_the_websites_settings(tmp_path):
    """It starts before anything else, so with no website and no saved config it can say so."""
    async def t():
        site = FakeSite()
        site.down = True
        st = make(tmp_path, Clock(), site)
        with_panel(st)
        starting = asyncio.create_task(st.start())
        await until(lambda: st.panel.port)
        status, _, body = await get(st.panel.port, "/api/state")
        state = json.loads(body)
        assert status == 200 and state["waiting"] == "the website's settings" and state["net"] is None
        assert st.engine is None
        starting.cancel()
        await asyncio.gather(starting, return_exceptions=True)
        await st._stop_panel()
    asyncio.run(t())


def test_a_panel_that_cannot_start_is_logged_and_the_station_runs_without_it(tmp_path, caplog):
    async def t():
        taken = socket.socket()
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        radio = FakeRadio()
        st = make(tmp_path, Clock(), radio=radio)
        st.panel = Panel(st, PanelSettings(enabled=True, port=taken.getsockname()[1]))
        tasks = await st.start()
        assert st.panel is None
        await until(lambda: radio.status.connected)
        drill(st)
        await until(lambda: radio.channel_sends)
        await finish(st, tasks)
        taken.close()
    with caplog.at_level(logging.ERROR, logger="meshcorenet"):
        asyncio.run(t())
    assert "the panel could not start" in caplog.text and "the station runs without it" in caplog.text


def test_config_toml_turns_the_panel_on_and_the_station_stops_it_when_it_stops(tmp_path):
    async def t():
        cfg = _LocalConfig(home=tmp_path, station="kd5dx-test", site="http://localhost:4321",
                           radio=RadioSettings(transport="ble"), key_file=tmp_path / "station.key",
                           panel=PanelSettings(enabled=True, port=0))
        from meshcore_net.runner import Station
        st = Station(cfg, store=None, site=FakeSite(), radio=FakeRadio(), clock=Clock(), clock_synced=lambda: True,
                     tick_s=0.005, heartbeat_s=0.05, commit=lambda: "abc1234")
        assert isinstance(st.panel, Panel)
        running = asyncio.create_task(st.run())
        await until(lambda: st.engine is not None and st.panel is not None and st.panel.port)
        port = st.panel.port
        assert (await get(port, "/api/state"))[0] == 200
        st.stop()
        await running
        assert st.panel is None
        with pytest.raises(aiohttp.ClientConnectionError):
            await get(port, "/api/state")
    asyncio.run(t())


def test_the_panel_is_off_unless_config_toml_turns_it_on(tmp_path, caplog):
    st = make(tmp_path, Clock())
    assert st.panel is None
    asyncio.run(st._start_panel())
    lan = _LocalConfig(home=tmp_path, station="kd5dx-test", site="http://localhost:4321",
                       radio=RadioSettings(transport="ble"), key_file=tmp_path / "station.key",
                       panel=PanelSettings.parse({"enabled": True, "listen": "everywhere"}))
    from meshcore_net.runner import Station
    st = Station(lan, store=Store(tmp_path / "x.db"), site=FakeSite(), radio=FakeRadio())
    assert st.panel is None
    with caplog.at_level(logging.WARNING, logger="meshcorenet"):
        asyncio.run(st._start_panel())
    assert "the panel is off: listen = 'everywhere' is not" in caplog.text


# ---- panel-demo ------------------------------------------------------------------------------

from meshcore_net.demo import run_demo  # noqa: E402
from meshcore_net.localconfig import default_home  # noqa: E402
from meshcore_net.sim import SCENARIOS, run as simulate  # noqa: E402


@pytest.mark.parametrize("name", ["net1", "drill"])
def test_panel_demo_plays_a_scenario_and_the_panel_shows_what_the_simulator_says(name, capsys):
    expected = simulate(SCENARIOS[name]())
    said = [e["data"] for e in expected.events if e["type"] == "net.message" and e["data"]["kind"] == "checkin"]
    checkins = [d["station"] for d in said]
    # The roster carries the paths of check-ins; other messages' copies are on the map (later).
    receptions = sum(1 for e in expected.events if e["type"] == "net.reception"
                     and e["data"]["msg"] in {d["msg"] for d in said})
    seen: dict = {}

    async def t():
        demo = asyncio.create_task(run_demo(name, port=0, speed=3000, step_s=0.01,
                                            on_ready=lambda st: seen.update(st=st)))
        await until(lambda: "st" in seen, timeout=5)
        st = seen["st"]
        home = st.cfg.home
        await until(lambda: (n := st.panel.state.snapshot(st.now_ms())["net"]) is not None and not n["open"],
                    timeout=20)
        status, _, body = await get(st.panel.port, "/api/state")
        state = json.loads(body)
        demo.cancel()
        await asyncio.gather(demo, return_exceptions=True)
        return status, state, home

    status, state, home = asyncio.run(t())
    assert status == 200
    net = state["net"]
    assert [r["station"] for r in net["roster"]] == checkins
    assert sum(len(r["paths"]) for r in net["roster"]) == receptions
    assert net["status"] == "closed"
    assert state["health"]["radio"]["connected"] and state["health"]["radio"]["transport"] == "demo (no radio)"
    assert any(line["dir"] == "out" and line["status"] == "sent" for line in state["feed"])
    assert "The panel: http://127.0.0.1:" in capsys.readouterr().out
    assert not home.exists()  # the demo's temporary folder is gone
    assert not default_home().exists()  # and it never made the station's own


def test_panel_demo_refuses_the_stations_own_port():
    assert cli.main(["panel-demo", "--port", str(PANEL_PORT)]) == 2


# ---- panel-pin -------------------------------------------------------------------------------

import io  # noqa: E402
import time  # noqa: E402
from unittest import mock  # noqa: E402
import stat  # noqa: E402

from meshcore_net.panelauth import SECRET_FILE, SecretFile  # noqa: E402


class Typed:
    """What a person types at getpass's prompts."""

    def __init__(self, *answers):
        self.answers = list(answers)

    def __call__(self, prompt=""):
        return self.answers.pop(0)


def test_panel_pin_keeps_the_pin_as_a_hash_for_the_owner_only(tmp_path, monkeypatch, capsys):
    setup(tmp_path)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("getpass.getpass", Typed("4821", "4821"))
    assert cli.main(["--home", str(tmp_path), "panel-pin"]) == 0
    path = tmp_path / SECRET_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and "4821" not in path.read_text()
    assert SecretFile(path).get().matches("4821")
    out = capsys.readouterr().out
    assert "signed out" in out and 'listen = "lan"' in out  # this station's panel is off: say how


def test_panel_pin_changes_nothing_when_the_two_differ_or_the_pin_is_too_short(tmp_path, monkeypatch, capsys):
    setup(tmp_path)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("getpass.getpass", Typed("4821", "4812"))
    with pytest.raises(SystemExit, match="differ"):
        cli.main(["--home", str(tmp_path), "panel-pin"])
    monkeypatch.setattr("getpass.getpass", Typed("482", "482"))
    assert cli.main(["--home", str(tmp_path), "panel-pin"]) == 2
    assert "4 to 64" in capsys.readouterr().err
    assert not (tmp_path / SECRET_FILE).exists()


def test_panel_pin_reads_a_piped_pin(tmp_path, monkeypatch):
    setup(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO("90210\n"))
    assert cli.main(["--home", str(tmp_path), "panel-pin"]) == 0
    assert SecretFile(tmp_path / SECRET_FILE).get().matches("90210")


# ---- the PIN and the home Wi-Fi ----------------------------------------------------------------

from meshcore_net.panel import is_loopback, same_origin  # noqa: E402
from meshcore_net.panelauth import Secret, write_secret  # noqa: E402

PIN = "4821"


class Remote(Panel):
    """The panel as a phone on the Wi-Fi meets it: the tests connect from this computer, which
    the real panel trusts."""

    def trusted(self, request):
        return False


def lan_panel(st, cls=Panel) -> Panel:
    st.panel = cls(st, PanelSettings(enabled=True, listen="lan", port=0), hostname="pi-shack.lan")
    return st.panel


async def post(port: int, path: str, body, *, host: str | None = None, origin=..., panel_header: bool = True,
               content_type: str = "application/json", cookie: str | None = None):
    host = host or f"127.0.0.1:{port}"
    headers = {"Host": host, "Content-Type": content_type}
    if origin is ...:
        origin = f"http://{host}"
    if origin:
        headers["Origin"] = origin
    if panel_header:
        headers["X-Panel"] = "1"
    if cookie:
        headers["Cookie"] = cookie
    data = json.dumps(body) if content_type == "application/json" else str(body)
    async with aiohttp.ClientSession() as http:
        async with http.post(f"http://127.0.0.1:{port}{path}", data=data, headers=headers) as r:
            return r.status, r.headers.copy(), await r.read()


def session_cookie(headers) -> str:
    return headers["Set-Cookie"].split(";")[0]  # "panel=…"


@pytest.mark.parametrize("remote, loopback", [("127.0.0.1", True), ("::1", True), ("::ffff:127.0.0.1", True),
                                              ("192.168.86.30", False), ("fe80::1", False), (None, False), ("", False)])
def test_only_the_stations_own_computer_is_a_loopback_peer(remote, loopback):
    assert is_loopback(remote) is loopback


@pytest.mark.parametrize("origin, host, same", [
    ("http://192.168.86.41:8765", "192.168.86.41:8765", True), ("http://pi-shack.local:8765", "PI-SHACK.local:8765", True),
    ("http://evil.example", "192.168.86.41:8765", False), ("https://192.168.86.41:8765", "192.168.86.41:8765", False),
    ("null", "192.168.86.41:8765", False), (None, "192.168.86.41:8765", False),
])
def test_a_post_must_come_from_a_page_with_the_same_origin(origin, host, same):
    assert same_origin(origin, host) is same


def test_on_the_wifi_with_no_pin_set_a_device_is_shown_only_how_to_set_one(tmp_path):
    async def t():
        st = make(tmp_path, Clock())
        lan_panel(st, Remote)
        tasks = await st.start()
        port = st.panel.port
        status, _, page = await get(port, "/")
        assert status == 200 and b"meshcorenet panel-pin" in page and b"panel.js" not in page
        assert (await get(port, "/api/state"))[0] == 401
        assert (await post(port, "/api/login", {"pin": PIN}))[0] == 409
        await finish(st, tasks)
    asyncio.run(t())


def test_the_stations_own_screen_needs_no_pin_even_open_to_the_wifi(tmp_path):
    async def t():
        st = make(tmp_path, Clock())
        lan_panel(st)  # the real panel; the test connects from this computer
        tasks = await st.start()
        assert {a[0] for a in st.panel._runner.addresses} & {"0.0.0.0", "::"}  # every address
        status, _, page = await get(st.panel.port, "/")
        assert status == 200 and b"panel.js" in page
        assert (await get(st.panel.port, "/api/state"))[0] == 200
        await finish(st, tasks)
    asyncio.run(t())


def test_on_the_wifi_a_device_signs_in_with_the_pin_until_the_pin_changes(tmp_path):
    async def t():
        st = make(tmp_path, Clock())
        write_secret(tmp_path, Secret.new(PIN, 0))
        lan_panel(st, Remote)
        tasks = await st.start()
        port = st.panel.port
        status, _, page = await get(port, "/")
        assert status == 200 and b"login.js" in page
        assert (await get(port, "/api/state"))[0] == 401
        assert (await post(port, "/api/login", {"pin": "1234"}))[0] == 401
        status, headers, _ = await post(port, "/api/login", {"pin": PIN})
        assert status == 204
        attrs = headers["Set-Cookie"].lower()
        assert "httponly" in attrs and "samesite=strict" in attrs and "max-age=7776000" in attrs
        cookie = session_cookie(headers)
        assert (await get(port, "/api/state", Cookie=cookie))[0] == 200
        status, _, page = await get(port, "/", Cookie=cookie)
        assert b"panel.js" in page
        write_secret(tmp_path, Secret.new("9157", 0))  # meshcorenet panel-pin: a new PIN
        assert (await get(port, "/api/state", Cookie=cookie))[0] == 401
        await finish(st, tasks)
    asyncio.run(t())


def test_five_wrong_pins_lock_a_device_out_and_then_even_the_right_one_waits(tmp_path):
    async def t():
        st = make(tmp_path, Clock())
        write_secret(tmp_path, Secret.new(PIN, 0))
        lan_panel(st, Remote)
        tasks = await st.start()
        for _ in range(5):
            assert (await post(st.panel.port, "/api/login", {"pin": "0000"}))[0] == 401
        status, headers, _ = await post(st.panel.port, "/api/login", {"pin": PIN})
        assert status == 429 and headers["Retry-After"] == "300"
        await finish(st, tasks)
    asyncio.run(t())


def test_a_burst_of_guesses_cannot_outrun_the_lockout(tmp_path):
    async def t():
        st = make(tmp_path, Clock())
        write_secret(tmp_path, Secret.new(PIN, 0))
        lan_panel(st, Remote)
        tasks = await st.start()
        answers = await asyncio.gather(*(post(st.panel.port, "/api/login", {"pin": f"00{i:02d}"}) for i in range(10)))
        await finish(st, tasks)
        return sorted(a[0] for a in answers)
    assert asyncio.run(t()) == [401] * 5 + [429] * 5


@pytest.mark.parametrize("change, status", [
    ({"panel_header": False}, 403), ({"origin": "http://evil.example"}, 403), ({"origin": None}, 403),
    ({"content_type": "text/plain"}, 415), ({"content_type": "application/x-www-form-urlencoded"}, 415),
])
def test_a_post_must_be_json_from_the_panels_own_page(tmp_path, change, status):
    async def t():
        st = make(tmp_path, Clock())
        write_secret(tmp_path, Secret.new(PIN, 0))
        lan_panel(st, Remote)
        tasks = await st.start()
        got = (await post(st.panel.port, "/api/login", {"pin": PIN}, **change))[0]
        await finish(st, tasks)
        return got
    assert asyncio.run(t()) == status


@pytest.mark.parametrize("host, allowed", [
    ("192.168.86.41", True), ("pi-shack", True), ("pi-shack.local", True), ("[fd00::41]", True),
    ("pi-shack.lan", True), ("pi-shack.lan.local", False),
    ("localhost", True), ("mcarc.org", False), ("evil.example", False), ("pi-shack.evil.example", False),
])
def test_on_the_wifi_the_host_must_name_the_station(tmp_path, host, allowed):
    async def t():
        st = make(tmp_path, Clock())
        lan_panel(st)
        tasks = await st.start()
        got = (await get(st.panel.port, "/api/state", f"{host}:{st.panel.port}"))[0]
        await finish(st, tasks)
        return got
    assert (asyncio.run(t()) != 400) is allowed


@pytest.mark.parametrize("peer, trusted", [(("127.0.0.1", 50000), True), (("::1", 50000, 0, 0), True),
                                           (("192.168.86.30", 50000), False), (("fd00::30", 50000, 0, 0), False)])
def test_the_real_panel_trusts_only_a_request_from_its_own_computer(tmp_path, peer, trusted):
    from unittest import mock

    from aiohttp.test_utils import make_mocked_request
    st = make(tmp_path, Clock())
    panel = lan_panel(st)
    transport = mock.Mock()
    transport.get_extra_info.side_effect = lambda name, default=None: peer if name == "peername" else default
    request = make_mocked_request("GET", "/api/state", headers={"Host": "pi-shack.local:8765"}, transport=transport)
    assert panel.trusted(request) is trusted
    assert panel.signed_in(request) is trusted  # no PIN and no cookie: only the station's own screen


def test_the_page_writes_times_the_clubs_way_whatever_the_browsers_language():
    script = (STATIC / "panel.js").read_text()
    assert 'const LOCALE = "en-US";' in script
    assert "DateTimeFormat(undefined" not in script and script.count("DateTimeFormat(LOCALE") == 2


def test_each_line_on_the_channel_shows_its_day_as_well_as_its_time():
    # The feed keeps the last 200 messages through restarts, so it can reach back days: a time
    # alone does not say which day a message was heard.
    script = (STATIC / "panel.js").read_text()
    feed_line = script[script.index("function feedLine("):script.index("// ---- the station")]
    assert "lineWhen(line.at)" in feed_line
    when = script[script.index("function lineWhen("):script.index("function feedLine(")]
    assert 'el("span", "line-clock", time(at)), " ", el("span", "line-day", day(at))' in when
    assert "dateTime = new Date(at).toISOString()" in when
    # Under the time on the Pi's screen; the column holds the widest day ("Wed, May 13", 84 px there).
    css = (STATIC / "panel.css").read_text()
    assert "\n.line-clock, .line-day { display: block; white-space: nowrap; }\n" in css
    assert "\n.line-day { font-size: var(--text-s); }\n" in css
    assert "grid-template-columns: 5.5rem minmax(0, 1fr);" in css[css.index("\n.line {"):]


def test_panel_demo_on_the_wifi_makes_up_a_pin_and_says_how_to_change_it(capsys):
    seen: dict = {}

    async def t():
        demo = asyncio.create_task(run_demo("drill", port=0, speed=3000, step_s=0.01, lan=True,
                                            on_ready=lambda st: seen.update(st=st)))
        await until(lambda: "st" in seen, timeout=5)
        st = seen["st"]
        out = capsys.readouterr().out
        pin = re.search(r"PIN (\d{6})", out).group(1)
        assert st.panel.settings.listen == "lan" and st.panel.secret.get().matches(pin)
        assert f"meshcorenet --home {st.cfg.home} panel-pin" in out
        assert (await get(st.panel.port, "/api/state"))[0] == 200  # this computer needs no PIN
        cookie = st.panel.secret.get().cookie(time.time())
        assert st.panel.secret.get().signed_in(cookie, time.time())
        # The command it prints works, and signs that device out:
        with mock.patch("sys.stdin", io.StringIO("462839\n")):
            assert cli.main(["--home", str(st.cfg.home), "panel-pin"]) == 0
        assert st.panel.secret.get().matches("462839") and not st.panel.secret.get().signed_in(cookie, time.time())
        demo.cancel()
        await asyncio.gather(demo, return_exceptions=True)
        assert not st.cfg.home.exists()
    asyncio.run(t())


# ---- the controls and Say ----------------------------------------------------------------------

def rid(n: int) -> str:
    return f"request-{n:04d}"


def test_a_button_opens_an_exercise_the_website_hears_it_was_the_panel_and_a_retry_runs_once(tmp_path):
    async def t():
        site, radio = FakeSite(), FakeRadio()
        st = make(tmp_path, Clock(), site, radio)
        with_panel(st)
        tasks = await st.start()
        await until(lambda: radio.status.connected)
        body = {"req_id": rid(1), "verb": "exercise", "minutes": 40, "by": "KJ5HST"}
        status, _, raw = await post(st.panel.port, "/api/command", body)
        answer = json.loads(raw)
        assert status == 200 and answer["accepted"] and answer["reply"].startswith("EmCom exercise open until")
        await until(lambda: radio.channel_sends and "net.opened" in site.types())
        again = await post(st.panel.port, "/api/command", body)  # a retry after a Wi-Fi drop
        assert json.loads(again[2]) == answer
        await until(lambda: "command" in site.types())
        commands = [e["data"] for e in site.stored.values() if e["type"] == "command"]
        assert commands == [{"from_call": "KJ5HST", "text": "NET EXERCISE 40", "accepted": True, "reason": None,
                             "via": "panel"}]
        assert site.types().count("net.opened") == 1 and len(radio.channel_sends) == 1
        await finish(st, tasks)
    asyncio.run(t())


def test_a_say_from_the_panel_during_a_net_reaches_the_website_with_who_typed_it(tmp_path):
    async def t():
        site, radio = FakeSite(), FakeRadio()
        st = make(tmp_path, Clock(), site, radio)
        with_panel(st)
        tasks = await st.start()
        await until(lambda: radio.status.connected)
        await post(st.panel.port, "/api/command", {"req_id": rid(1), "verb": "exercise", "by": "KJ5HST"})
        status, _, raw = await post(st.panel.port, "/api/say",
                                    {"req_id": rid(2), "text": "Shelter needs water", "by": "KJ5HST"})
        assert status == 200 and json.loads(raw) == {"reply": "On its way to the channel.", "accepted": True}
        await until(lambda: any(e["type"] == "net.message" and e["data"].get("by") for e in site.stored.values()))
        said = [e["data"] for e in site.stored.values() if e["type"] == "net.message" and e["data"].get("by")]
        assert said[0]["text"] == "(KJ5HST) Shelter needs water" and said[0]["by"] == "KJ5HST" and said[0]["kind"] == "bot"
        assert radio.channel_sends[-1][0] == "(KJ5HST) Shelter needs water"
        await finish(st, tasks)
    asyncio.run(t())


def test_a_button_with_no_answer_in_time_is_504_and_says_to_check_before_pressing_again(tmp_path):
    async def t():
        st = make(tmp_path, Clock())
        st.panel = Panel(st, PanelSettings(enabled=True, port=0), answer_s=0.2)
        tasks = await st.start()
        for task in tasks:
            if task.get_name() == "input":
                task.cancel()  # nothing takes from the queue now
        status, _, raw = await post(st.panel.port, "/api/command", {"req_id": rid(1), "verb": "status", "by": "KJ5HST"})
        assert status == 504 and "check the band" in json.loads(raw)["reply"]
        assert not st._panel_waiting  # nothing left waiting for ever
        await finish(st, tasks)
    asyncio.run(t())


def test_while_the_station_waits_for_the_website_a_button_is_refused_not_kept_for_later(tmp_path):
    async def t():
        site = FakeSite()
        site.down = True
        st = make(tmp_path, Clock(), site)
        with_panel(st)
        starting = asyncio.create_task(st.start())
        await until(lambda: st.panel.port)
        status, _, raw = await post(st.panel.port, "/api/command", {"req_id": rid(1), "verb": "open", "by": "KJ5HST"})
        assert status == 503 and "still starting" in json.loads(raw)["reply"]
        assert st.queue.empty()
        starting.cancel()
        await asyncio.gather(starting, return_exceptions=True)
        await st._stop_panel()
    asyncio.run(t())


@pytest.mark.parametrize("path, body", [
    ("/api/command", {"verb": "open", "by": "KJ5HST"}),                                       # no request id
    ("/api/command", {"req_id": "x", "verb": "open", "by": "KJ5HST"}),                        # too short
    ("/api/command", {"req_id": rid(1), "verb": "rollcall", "by": "KJ5HST"}),                 # not offered
    ("/api/command", {"req_id": rid(1), "verb": "open", "by": ""}),                           # nobody
    ("/api/command", {"req_id": rid(1), "verb": "open", "minutes": "40", "by": "KJ5HST"}),     # text minutes
    ("/api/command", {"req_id": rid(1), "verb": "open", "minutes": 0, "by": "KJ5HST"}),
    ("/api/command", {"req_id": rid(1), "verb": "open", "minutes": True, "by": "KJ5HST"}),
    ("/api/command", {"req_id": rid(1), "verb": "extend", "by": "KJ5HST"}),                   # extend by how much?
    ("/api/command", {"req_id": rid(1), "verb": "close", "minutes": 10, "by": "KJ5HST"}),
    ("/api/say", {"req_id": rid(1), "text": 42, "by": "KJ5HST"}),
    ("/api/say", {"req_id": rid(1), "text": "x" * 501, "by": "KJ5HST"}),
    ("/api/say", ["not", "an", "object"]),
])
def test_a_request_the_station_cannot_read_is_400_and_never_reaches_the_engine(tmp_path, path, body):
    async def t():
        st = make(tmp_path, Clock())
        with_panel(st)
        tasks = await st.start()
        await until(lambda: st.queue.empty())
        got = (await post(st.panel.port, path, body))[0]
        await finish(st, tasks)
        return got
    assert asyncio.run(t()) == 400


def test_a_device_on_the_wifi_that_has_not_signed_in_cannot_press_anything(tmp_path):
    async def t():
        st = make(tmp_path, Clock())
        write_secret(tmp_path, Secret.new(PIN, 0))
        lan_panel(st, Remote)
        tasks = await st.start()
        got = [(await post(st.panel.port, path, {"req_id": rid(1), "verb": "open", "text": "hi", "by": "KJ5HST"}))[0]
               for path in ("/api/command", "/api/say")]
        await finish(st, tasks)
        return got
    assert asyncio.run(t()) == [401, 401]


# ---- the map's data ------------------------------------------------------------------------------

def test_each_check_in_carries_where_it_was_sent_from(tmp_path):
    async def t():
        st = make(tmp_path, Clock())
        panel = with_panel(st)
        tasks = await st.start()
        drill(st, 30)
        await until(lambda: st.engine.net is not None)
        st.put(ChannelMessage("AI5KC James: AI5KC James EL09oj #MCARCNET", int(T0) + 30, 2, 9.0))
        await until(lambda: panel.snapshot(st.now_ms())["net"]["roster"])
        loc = panel.snapshot(st.now_ms())["net"]["roster"][0]["loc"]
        await finish(st, tasks)
        return loc
    loc = asyncio.run(t())
    assert loc and 29 < loc["lat"] < 30 and -99.1 < loc["lon"] < -98  # EL09oj, from the grid in the text


def test_between_nets_the_map_keeps_the_last_hours_paths_resolved_from_where_the_sender_advertised(tmp_path):
    async def t():
        clock = Clock()
        st = make(tmp_path, clock)
        panel = with_panel(st)
        tasks = await st.start()
        st.put(Advert(REPEATER_KEY, "KJ5HST Repeater", "repeater", 29.505, -98.915))
        st.put(Advert("6b" + "22" * 31, "W5XYZ Sam", "companion", 29.40, -98.80))
        st.put(ChannelMessage("W5XYZ Sam: anyone on?", int(T0), 1, 9.0))
        mid = message_id(int(T0), "W5XYZ Sam: anyone on?")
        st.put(Heard(mid, 2, ("a5f0",), 9.0, -90))
        st.put(Heard(mid, 2, ("a5f0",), 9.0, -90))  # the same copy twice: one path
        await until(lambda: panel.snapshot(st.now_ms())["heard"])
        await asyncio.sleep(0.05)
        [copy] = panel.snapshot(st.now_ms())["heard"]
        assert copy["sender"] == "W5XYZ Sam" and copy["start"] == [29.40, -98.80] and copy["hops"] == 1
        assert copy["via"][0]["name"] == "KJ5HST Repeater" and copy["via"][0]["lat"] == 29.505
        clock.t += 61 * 60
        assert panel.snapshot(st.now_ms())["heard"] == []  # an hour later
        await finish(st, tasks)
    asyncio.run(t())


def test_between_nets_a_path_from_a_sender_with_no_position_is_measured_back_from_the_station(tmp_path):
    async def t():
        st = make(tmp_path, Clock())
        panel = with_panel(st)
        tasks = await st.start()
        st.engine.here = (29.57, -98.88)  # where the station's own radio is
        st.put(Advert("58" + "11" * 31, "Dunlay3", "repeater", 29.35, -98.99))
        st.put(Advert("58" + "22" * 31, "Far North", "repeater", 29.99, -98.06))  # wins a tie on its key
        st.put(ChannelMessage("W5XYZ Sam: anyone on?", int(T0), 1, 9.0))
        mid = message_id(int(T0), "W5XYZ Sam: anyone on?")
        st.put(Heard(mid, 1, ("58",), 9.0, -90))
        await until(lambda: panel.snapshot(st.now_ms())["heard"])
        [copy] = panel.snapshot(st.now_ms())["heard"]
        assert copy["start"] is None
        assert (copy["via"][0]["name"], copy["via"][0]["ambiguous"]) == ("Dunlay3", True)
        await finish(st, tasks)
    asyncio.run(t())


def test_during_a_net_its_copies_are_the_nets_not_the_between_nets_map(tmp_path):
    async def t():
        st = make(tmp_path, Clock())
        panel = with_panel(st)
        tasks = await st.start()
        drill(st, 30)
        await until(lambda: st.engine.net is not None)
        checkin(st, "AI5KC", int(T0) + 30)
        await until(lambda: panel.snapshot(st.now_ms())["net"]["roster"][0]["paths"] if
                    panel.snapshot(st.now_ms())["net"]["roster"] else False)
        assert panel.snapshot(st.now_ms())["heard"] == []
        await finish(st, tasks)
    asyncio.run(t())


def test_the_between_nets_map_keeps_at_most_300_copies(tmp_path):
    from meshcore_net.panelstate import HEARD_MAX
    from meshcore_net.engine import Engine
    from meshcore_net.netconfig import NetConfig, example_json
    st = make(tmp_path, Clock())
    panel = PanelState(st)
    st.engine = Engine("kd5dx-test", NetConfig.parse(example_json([])), now=int(T0 * 1000))
    for i in range(HEARD_MAX + 20):
        panel.observe(Heard(f"{i:016x}", 1, (f"{i % 256:02x}",), 5.0, -90), [], int(T0 * 1000))
    heard = panel.snapshot(int(T0 * 1000))["heard"]
    assert len(heard) == HEARD_MAX and heard[0]["msg"] == f"{20:016x}"


def test_the_csp_lets_the_map_fetch_street_tiles_from_openstreetmap_and_nothing_else():
    from meshcore_net.panel import HEADERS
    rules = dict(r.strip().split(" ", 1) for r in HEADERS["Content-Security-Policy"].split(";"))
    assert rules["default-src"] == "'self'"
    assert rules["img-src"] == "'self' https://tile.openstreetmap.org"
    assert "script-src" not in rules and "style-src" not in rules  # still only the panel's own files


def test_upgrade_now_from_the_panel_asks_the_upgrader_and_the_state_shows_upgrades(tmp_path):
    async def t():
        from meshcore_net.upgrade import REQUEST_FILE
        site, radio = FakeSite(), FakeRadio()
        st = make(tmp_path, Clock(), site, radio)
        with_panel(st)
        tasks = await st.start()
        await until(lambda: radio.status.connected)
        status, _, raw = await post(st.panel.port, "/api/command",
                                    {"req_id": rid(1), "verb": "upgrade", "by": "KJ5HST"})
        answer = json.loads(raw)
        assert status == 200 and answer["accepted"] and answer["reply"].startswith("Checking for a new release.")
        await until(lambda: (tmp_path / REQUEST_FILE).exists())
        status, _, raw = await post(st.panel.port, "/api/command", {"req_id": rid(2), "verb": "upgrade", "by": "W5XYZ"})
        assert json.loads(raw)["accepted"] is False
        _, _, body = await get(st.panel.port, "/api/state")
        assert json.loads(body)["upgrade"] == {"hold": None, "last": None}
        await finish(st, tasks)
    asyncio.run(t())


# ---- the feed outlives a restart (the operator, 2026-12-05) ------------------------------------

def test_the_channel_feed_is_shown_again_after_the_station_restarts(tmp_path):
    """"restore the old messages to the screen before closing the app. When the app restarts,
    show the messages again." The feed is saved as it changes, so a stop of any kind loses none."""
    async def t():
        site, radio = FakeSite(), FakeRadio()
        st = make(tmp_path, Clock(), site, radio)
        with_panel(st)
        tasks = await st.start()
        try:
            await until(lambda: radio.status.connected)
            st.put(ChannelMessage("AI5KC James: anyone on?", int(T0), 2, 9.0))
            st.put(ChannelMessage("N5VYS Aaron: here, Lytle", int(T0) + 5, 1, 11.5))
            await until(lambda: len(feed(st.panel.state)) == 2)
            _, _, raw = await get(st.panel.port, "/api/state")
            before = json.loads(raw)["feed"]
        finally:
            await finish(st, tasks)
        st.store.close()
        again = make(tmp_path, Clock(), site, FakeRadio())  # the station starts again: same folder
        with_panel(again)
        tasks = await again.start()
        try:
            _, _, raw = await get(again.panel.port, "/api/state")
            after = json.loads(raw)["feed"]
            assert [(line["sender"], line["text"]) for line in after] == [
                ("AI5KC James", "anyone on?"), ("N5VYS Aaron", "here, Lytle")]
            assert after == before
            again.put(ChannelMessage("AI5KC James: anyone on?", int(T0), 2, 9.0))  # the mesh delivers it again
            again.put(ChannelMessage("KJ5HST Terrell: back after the restart", int(T0) + 60, 0, 14.0))
            await until(lambda: len(feed(again.panel.state)) == 3)
            lines = feed(again.panel.state)
            assert [line["text"] for line in lines] == ["anyone on?", "here, Lytle", "back after the restart"]
            assert len({line["id"] for line in lines}) == 3  # numbering goes on from the saved lines
        finally:
            await finish(again, tasks)
    asyncio.run(t())


def test_a_send_waiting_when_the_station_stopped_comes_back_dropped(tmp_path):
    st = make(tmp_path, Clock())
    state = PanelState(st)
    state._add("m1", {"at": 1, "dir": "out", "sender": "KD5DX NetBot", "text": "never went", "kind": None,
                      "status": "queued"})
    state._add("m2", {"at": 2, "dir": "out", "sender": "KD5DX NetBot", "text": "went", "kind": None,
                      "status": "sent"})
    state._save_feed()
    restored = PanelState(st)
    restored._restore_feed()
    assert [(line["text"], line["status"]) for line in feed(restored)] == [("never went", "dropped"),
                                                                            ("went", "sent")]


def test_an_unreadable_saved_feed_starts_empty_and_says_so(tmp_path, caplog):
    from meshcore_net.panelstate import FEED_KEY
    st = make(tmp_path, Clock())
    for bad in ("not json", "[1, 2]", '{"a": 1}'):
        st.store.put(FEED_KEY, bad)
        state = PanelState(st)
        with caplog.at_level(logging.WARNING, logger="meshcorenet"):
            state._restore_feed()
        assert feed(state) == [], bad
    assert "could not be read" in caplog.text


def test_the_saved_feed_keeps_the_last_200(tmp_path):
    from meshcore_net.panelstate import FEED_KEY
    st = make(tmp_path, Clock())
    state = PanelState(st)
    for i in range(FEED_MAX + 30):
        state._add(f"k{i}", {"at": i, "dir": "in", "sender": "x", "text": str(i), "hops": 1, "snr": 1.0, "kind": None})
    state._save_feed()
    assert len(json.loads(st.store.get(FEED_KEY))) == FEED_MAX
    restored = PanelState(st)
    restored._restore_feed()
    assert [line["text"] for line in feed(restored)][0] == "30" and len(feed(restored)) == FEED_MAX


def test_what_became_of_a_send_is_saved_at_once(tmp_path):
    """A Say the radio took just before the station stopped comes back "sent", not "dropped"."""
    from types import SimpleNamespace
    st = make(tmp_path, Clock())
    st.engine = SimpleNamespace(node_name="KD5DX NetBot")
    state = PanelState(st)
    send = Send("(KJ5HST) club party at 11", int(T0))
    state._sending(send, int(T0) * 1000)
    state._save_feed()
    state.outcome(send, "sent")  # and then the station stops, with nothing else said
    restored = PanelState(st)
    restored._restore_feed()
    assert [(line["text"], line["status"]) for line in restored._feed.values()] == [
        ("(KJ5HST) club party at 11", "sent")]
