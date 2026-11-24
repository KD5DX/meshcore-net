from datetime import datetime

import pytest

from netbot.config import Config
from netbot.models import ChannelMsg, DirectMsg, NetClosed, Reply, Say, Silence
from netbot.net import NetController, Phase, next_occurrence
from netbot.store import Store

OP = "a1b2c3d4e5f6"
T0 = datetime(2026, 11, 24, 19, 0).timestamp()  # a Tuesday


@pytest.fixture
def cfg():
    c = Config()
    c.net.mode = "auto"
    c.net.checkin_minutes = 10
    c.net.traffic_minutes = 5
    c.net.ack_batch_seconds = 60
    c.control.operators = [OP]
    return c


@pytest.fixture
def ctl(cfg):
    return NetController(cfg, Store(":memory:"), bot_name="NetBot")


def chan(text, t, hops=1):
    sender, _, body = text.partition(": ")
    return ChannelMsg(0, sender, body, t, hops=hops, snr=4.0)


def dm(text, t, key=OP):
    return DirectMsg(key, text, t)


def says(actions):
    return [a.text for a in actions if isinstance(a, Say)]


def test_idle_bot_ignores_channel_and_is_silent(ctl):
    assert ctl.on_channel(chan("K1ABC Pat: hello", T0), T0) == []
    assert ctl.tick(T0 + 3600) == []
    assert ctl.store.nets() == []


def test_full_auto_net(ctl):
    out = ctl.on_dm(dm("!open", T0), T0)
    assert ctl.phase == Phase.CHECKIN
    assert len(says(out)) == 2 and isinstance(out[-1], Reply)

    ctl.on_channel(chan("K1ABC Pat: K1ABC Pat EM79ux", T0 + 10), T0 + 10)
    ctl.on_channel(chan("Sam's node: W0XYZ Sam TFC", T0 + 20, hops=3), T0 + 20)
    ctl.on_channel(chan("K1ABC Pat: forgot to say hi", T0 + 30), T0 + 30)  # duplicate -> comment
    assert ctl.tick(T0 + 40) == []  # ACKs are batched
    assert says(ctl.tick(T0 + 61)) == ["ACK: K1ABC W0XYZ(T)"]

    out = ctl.tick(T0 + 601)  # check-in window over
    assert ctl.phase == Phase.TRAFFIC
    assert any("Traffic in this order: W0XYZ" in s for s in says(out))

    ctl.on_channel(chan("N0QRS Lee: N0QRS late", T0 + 620), T0 + 620)
    out = ctl.tick(T0 + 601 + 300)
    closed = [a for a in out if isinstance(a, NetClosed)]
    assert closed and closed[0].status == "closed"
    assert any("CLOSED. 3 stations" in s for s in says(out))
    assert ctl.phase == Phase.IDLE

    rows = ctl.store.checkins(closed[0].net_id)
    assert [r["station"] for r in rows] == ["K1ABC", "W0XYZ", "N0QRS"]
    assert rows[0]["grid"] == "EM79ux" and rows[1]["traffic"] == 1 and rows[2]["late"] == 1
    assert ctl.store.messages(closed[0].net_id)[0]["kind"] == "comment"


def test_auto_net_without_traffic_closes_after_checkins(ctl):
    ctl.open_net(T0, "test")
    ctl.on_channel(chan("K1ABC Pat: K1ABC", T0 + 5), T0 + 5)
    out = ctl.tick(T0 + 601)
    assert any(isinstance(a, NetClosed) for a in out)


def test_assist_mode_waits_for_net_control(ctl, cfg):
    cfg.net.mode = "assist"
    ctl.open_net(T0, "test")
    ctl.tick(T0 + 2000)
    assert ctl.phase == Phase.CHECKIN
    ctl.on_dm(dm("!traffic", T0 + 2001), T0 + 2001)
    assert ctl.phase == Phase.TRAFFIC
    out = ctl.on_dm(dm("!close", T0 + 2002), T0 + 2002)
    assert any(isinstance(a, NetClosed) for a in out)


def test_max_duration_closes_net(ctl, cfg):
    cfg.net.mode = "assist"
    ctl.open_net(T0, "test")
    out = ctl.tick(T0 + cfg.net.max_net_minutes * 60 + 1)
    assert [a.status for a in out if isinstance(a, NetClosed)] == ["timeout"]


def test_standdown_word_from_anyone_silences_bot(ctl):
    ctl.open_net(T0, "test")
    ctl.on_channel(chan("K1ABC Pat: K1ABC", T0 + 5), T0 + 5)
    out = ctl.on_channel(chan("Somebody: This is REAL WORLD traffic", T0 + 9), T0 + 9)
    assert isinstance(out[0], Silence)
    assert [a.status for a in out if isinstance(a, NetClosed)] == ["stood_down"]
    assert says(out) == []  # never transmits on the channel
    assert ctl.phase == Phase.IDLE and ctl.pending_acks == []
    assert ctl.tick(T0 + 100) == []


def test_standdown_also_disarms(ctl, cfg):
    cfg.net.schedule_weekday, cfg.net.schedule_time = "tue", "19:30"
    ctl.on_dm(dm("!arm", T0), T0)
    assert ctl.armed_for
    ctl.on_channel(chan("X: mayday", T0 + 1), T0 + 1)
    assert ctl.armed_for is None
    assert ctl.tick(T0 + 1800) == []


def test_unauthorized_dm_is_ignored(ctl):
    assert ctl.on_dm(dm("!open", T0, key="ffffffffffff"), T0) == []
    assert ctl.phase == Phase.IDLE


def test_schedule_opens_only_when_armed(ctl, cfg):
    cfg.net.schedule_weekday, cfg.net.schedule_time = "tue", "19:30"
    assert ctl.tick(T0 + 1800) == []  # not armed: nothing happens at net time
    out = ctl.on_dm(dm("!arm", T0), T0)
    assert "Tue 11/24 19:30" in out[0].text
    assert ctl.tick(T0 + 1799) == []
    assert says(ctl.tick(T0 + 1800))
    assert ctl.phase == Phase.CHECKIN


def test_missed_schedule_does_not_open_late(ctl, cfg):
    cfg.net.schedule_weekday, cfg.net.schedule_time = "tue", "19:30"
    ctl.arm(T0)
    assert ctl.tick(T0 + 1800 + 3600) == []  # e.g. laptop was asleep
    assert ctl.phase == Phase.IDLE and ctl.armed_for is None


def test_relay_checkin(ctl):
    ctl.open_net(T0, "test")
    out = ctl.on_dm(dm("!add n0ghi via phone", T0 + 5), T0 + 5)
    assert "Logged N0GHI" in out[0].text
    row = ctl.store.checkins(ctl.net_id)[0]
    assert row["source"] == "relay" and row["station"] == "N0GHI"


def test_next_occurrence():
    assert datetime.fromtimestamp(next_occurrence("tue", "19:30", T0)) == datetime(2026, 11, 24, 19, 30)
    assert datetime.fromtimestamp(next_occurrence("tue", "18:00", T0)) == datetime(2026, 12, 1, 18, 0)


def test_console_is_always_an_operator(ctl, cfg):
    from netbot.models import CONSOLE_KEY

    cfg.control.operators = []
    out = ctl.on_dm(dm("!open", T0, key=CONSOLE_KEY), T0)
    assert ctl.phase == Phase.CHECKIN
    assert isinstance(out[-1], Reply) and out[-1].key_prefix == CONSOLE_KEY
