import asyncio
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from netbot.config import Config, ConfigError, config_from_dict
from netbot.models import GUI_KEY, SelfInfo
from netbot.net import NetController
from netbot.store import Store
from netbot.web import GuiServer, Live, LiveFeed


class StubRadio:
    channel_name = "MCARC"
    info = SelfInfo(name="K0NET (Net Bot)")


def make(tmp_path):
    cfg = Config()
    cfg.storage.report_dir = str(tmp_path / "reports")
    store = Store(":memory:")
    store.set_meta("bot", {"name": "K0NET (Net Bot)", "public_key": "a1b2c3d4e5f6" + "00" * 26})
    ctl = NetController(cfg, store, bot_name="K0NET (Net Bot)")
    live = Live(cfg, store, ctl, StubRadio())
    return cfg, store, ctl, live


def run(coro):
    return asyncio.run(coro)


def test_control_panel_requires_access_code_and_local_host(tmp_path):
    cfg, _, _, live = make(tmp_path)

    async def go():
        events = asyncio.Queue()
        gui = GuiServer(cfg, live, events, StubRadio())
        async with TestClient(TestServer(gui.build_app())) as c:
            assert (await c.get("/")).status == 401
            assert (await c.get("/api/state?t=wrong")).status == 401
            assert (await c.get(f"/?t={gui.token}", headers={"Host": "evil.example:8765"})).status == 403

            r = await c.get(f"/?t={gui.token}")
            assert r.status == 200 and "netbot_t" in r.cookies
            assert "STAND DOWN" in await r.text()
            state = await (await c.get("/api/state")).json()  # cookie now authenticates GETs
            assert state["phase"] == "idle" and state["channel"]["name"] == "MCARC"

            # commands need the header, not just the cookie (blocks cross-site form posts)
            assert (await c.post("/api/command", json={"text": "!open"})).status == 401
            hdr = {"X-Netbot-Token": gui.token}
            assert (await c.post("/api/command", data="text=!open", headers=hdr)).status == 415
            assert (await c.post("/api/command", json={"text": "!open"}, headers=hdr)).status == 200
            msg = events.get_nowait()
            assert msg.key_prefix == GUI_KEY and msg.text == "!open"
            assert (await c.post("/api/sim", json={"line": "X: y"}, headers=hdr)).status == 404  # not in sim mode

    run(go())


def test_public_state_leaves_out_operator_details(tmp_path):
    cfg, _, ctl, live = make(tmp_path)
    live.record("in", "K0ABC", "hello")
    live.reply("Net open.")
    ctl.open_net(1_790_000_000, "test")
    public, control = live.build(public=True), live.build(public=False)
    assert public["phase"] == "checkin" and public["report"]["net"]["id"] == 1
    assert public["schema"] == 1 and public["bot_id"]
    for key in ("log", "replies", "pending_acks", "channel"):
        assert key not in public and key in control


def test_live_feed_writes_on_change_and_phase_flip(tmp_path):
    cfg, _, ctl, live = make(tmp_path)
    cfg.publish.live = True
    feed = LiveFeed(cfg, live)
    feed.dir.mkdir(parents=True)

    async def go():
        assert await feed.tick(1000, 30)  # first write
        assert not await feed.tick(1005, 30)  # nothing changed
        ctl.open_net(1006, "test")
        assert await feed.tick(1006, 30)  # phase flip writes at once
        data = json.loads((feed.dir / "live.json").read_text())
        assert data["phase"] == "checkin" and data["written_at"] == 1006
        assert "log" not in data
        assert not await feed.tick(1020, 30)
        assert await feed.tick(1037, 30)  # heartbeat during a net, even with no changes

    run(go())


def test_discord_webhook_host_is_allow_listed():
    config_from_dict({"discord": {"webhook_url": "https://discord.com/api/webhooks/1/abc"}})
    with pytest.raises(ConfigError):
        config_from_dict({"discord": {"webhook_url": "https://discord.com.evil.example/api/webhooks/1/abc"}})
    with pytest.raises(ConfigError):
        config_from_dict({"publish": {"live_url": "http://mcarc.org/api/mesh-net"}})


def test_between_nets_activity_is_mapped_but_never_stored_or_published(tmp_path):
    from netbot.models import NODE_COMPANION, NODE_REPEATER, ChannelMsg, Node, Reception

    cfg, store, ctl, live = make(tmp_path)
    store.set_meta("bot", {"name": "K0NET (Net Bot)", "lat": 39.10, "lon": -94.58, "public_key": "a1" * 32})
    store.upsert_node(Node("40a1" + "00" * 30, "Hilltop", NODE_REPEATER, 39.13, -94.40, 1))
    store.upsert_node(Node("c0ff" + "00" * 30, "W0XYZ-Sam-L1", NODE_COMPANION, 38.95, -94.50, 1))
    live.heard_route(Reception(1234, "W0XYZ-Sam-L1", 10.0, ["40a1"], "local", 13.0, -70))
    live.heard(ChannelMsg(3, "W0XYZ-Sam-L1", "Ack", time_now := __import__("time").time(), hops=1, snr=13.0,
                          msg_hash=1234))

    act = live.build(public=False)["activity"]
    row = act["checkins"][0]
    assert row["station"] == "W0XYZ" and row["routes"] == ["Hilltop"] and row["lat"] == 38.95
    assert act["repeaters"][0]["name"] == "Hilltop"
    assert "activity" not in live.build(public=True)
    assert store.nets() == [] and store.checkins(1) == []  # nothing written

    ctl.open_net(time_now, "test")  # during a net the real check-in log takes over
    assert live.build(public=False)["activity"] is None
