"""An upgrade, as the running station sees it: the upgrader's files are read on every tick and at
start (so a station restarted under a hold never opens the net that is due before reading it),
``status.json`` shows what the station made of the hold at once (the upgrader waits on it), and
``!net upgrade`` touches the request file the upgrader watches."""

from __future__ import annotations

import asyncio
import json

from test_engine import OCC
from test_station import T0, Clock, FakeRadio, FakeSite, command, make, quick_backoff, stop, until  # noqa: F401

from meshcore_net.netconfig import example_json
from meshcore_net.upgrade import HOLD_FILE, LAST_FILE, REQUEST_FILE, countdown_text

LATER = T0 + 3 * 3600  # seconds: well clear of the scheduled net


def write(path, body: dict) -> None:
    path.write_text(json.dumps(body), encoding="utf-8")


def hold_body(phase: str, started_s: float, hid: str = "h1") -> dict:
    started = int(started_s * 1000)
    return {"id": hid, "to": "v1.0.0", "from": "v1.0.0-rc1", "phase": phase, "started_at": started,
            "expires_at": started + 10 * 60_000}


def status(tmp_path) -> dict:
    """status.json, or {} until the station has written it (under load that takes a while)."""
    try:
        return json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def hold_state(tmp_path) -> str | None:
    return ((status(tmp_path).get("upgrade") or {}).get("hold") or {}).get("state")


def test_a_station_started_under_an_install_hold_opens_the_due_net_only_once_it_lifts(tmp_path):
    async def t():
        clock, site, radio = Clock(T0 + 60), FakeSite(), FakeRadio()
        site.config_body = example_json([OCC], channel="#mcarc-test")
        write(tmp_path / HOLD_FILE, hold_body("installing", T0))
        st = make(tmp_path, clock, site, radio)
        tasks = await st.start()
        try:  # stop the station however the test ends: a failure must fail, not hang
            await until(lambda: radio.status.connected and hold_state(tmp_path) == "installing")
            await asyncio.sleep(0.1)  # many ticks with the net due
            assert hold_state(tmp_path) == "installing"
            assert st.engine.net is None and "net.opened" not in site.types()
            (tmp_path / HOLD_FILE).unlink()
            write(tmp_path / LAST_FILE, {"id": "h1", "from": "v1.0.0-rc1", "to": "v1.0.0", "result": "ok",
                                         "at": int(clock.t * 1000)})
            await until(lambda: st.engine.net is not None)
            assert st.engine.net is not None and st.engine.net["kind"] == "scheduled"
        finally:
            await stop(tasks)
    asyncio.run(t())


def test_a_countdown_is_said_and_its_cancelling_shows_in_status_at_once(tmp_path):
    async def t():
        clock, site, radio = Clock(LATER), FakeSite(), FakeRadio()
        site.config_body = example_json([], channel="#mcarc-test", ares=True)
        st = make(tmp_path, clock, site, radio, heartbeat_s=30)  # status.json is not rewritten by the heartbeat
        tasks = await st.start()
        try:
            await until(lambda: radio.status.connected)
            write(tmp_path / HOLD_FILE, hold_body("countdown", LATER))
            await until(lambda: [text for text, _ in radio.channel_sends] == [countdown_text("v1.0.0")])
            assert [text for text, _ in radio.channel_sends] == [countdown_text("v1.0.0")]
            await until(lambda: hold_state(tmp_path) == "countdown")
            command(st, "!net open 30", int(LATER) + 1)
            command(st, "!net emergency 30", int(LATER) + 2)
            await until(lambda: st.engine.net is not None)
            assert st.engine.net is not None and st.engine.net["kind"] == "emergency"
            await until(lambda: hold_state(tmp_path) == "cancelled")
            assert status(tmp_path)["upgrade"]["hold"]["reason"] == "an emergency net was opened"
        finally:
            await stop(tasks)
    asyncio.run(t())


def test_net_upgrade_touches_the_request_file_and_the_result_is_said_after_a_restart(tmp_path):
    async def t():
        clock, site, radio = Clock(LATER), FakeSite(), FakeRadio()
        st = make(tmp_path, clock, site, radio)
        tasks = await st.start()
        try:
            await until(lambda: radio.status.connected)
            command(st, "!net upgrade", int(LATER) + 1)
            await until(lambda: (tmp_path / REQUEST_FILE).exists())
            assert "KJ5HST" in (tmp_path / REQUEST_FILE).read_text(encoding="utf-8")
        finally:
            await stop(tasks)
        # The upgrader installs, restarts the station, and records the result.
        write(tmp_path / LAST_FILE, {"id": "h1", "from": "v1.0.0-rc1", "to": "v1.0.0", "result": "ok",
                                     "at": int(clock.t * 1000)})
        radio2 = FakeRadio()
        st2 = make(tmp_path, clock, site, radio2, store=st.store)
        tasks = await st2.start()
        try:
            await until(lambda: [text for text, _ in radio2.channel_sends] == ["Upgraded to v1.0.0 and ready for action."])
            await asyncio.sleep(0.05)
            assert [text for text, _ in radio2.channel_sends] == ["Upgraded to v1.0.0 and ready for action."]  # once
        finally:
            await stop(tasks)
    asyncio.run(t())
