import asyncio

from netbot.config import Config
from netbot.models import CONSOLE_KEY, ChannelMsg, DirectMsg, SelfInfo
from netbot.runner import run_bot


class FakeRadio:
    def __init__(self, script):
        self.events = asyncio.Queue()
        self.info = SelfInfo(name="NetBot", public_key="b0" * 32, lat=39.1, lon=-94.6)
        self.script = script
        self.sent = []

    async def connect(self):
        for item in self.script:
            self.events.put_nowait(item)

    async def close(self):
        pass

    def known_nodes(self):
        return []

    async def send_channel(self, idx, text):
        self.sent.append(("chan", text))
        return True

    async def send_dm(self, key, text):
        self.sent.append(("dm", key, text))
        return True


def test_console_net_runs_end_to_end(tmp_path, capsys):
    cfg = Config()
    cfg.storage.db_path = str(tmp_path / "t.db")
    cfg.storage.report_dir = str(tmp_path / "reports")
    cfg.net.tx_gap_seconds = 0
    radio = FakeRadio([
        DirectMsg(CONSOLE_KEY, "!open", 0),
        ChannelMsg(0, "K1ABC Pat", "K1ABC Pat EM29", 0, hops=1, snr=3.0),
        DirectMsg(CONSOLE_KEY, "!close", 0),
    ])
    closed = asyncio.run(run_bot(cfg, radio, stop_after_close=True, post=False))
    assert closed == [1]
    assert not any(s[0] == "dm" for s in radio.sent)  # console replies are printed, not transmitted
    assert "netbot> Net open." in capsys.readouterr().out
    chan = [s[1] for s in radio.sent if s[0] == "chan"]
    assert chan[0].startswith("QST") and "ACK: K1ABC" in chan and "CLOSED. 1 stations" in chan[-1]
    assert (tmp_path / "reports" / "net-0001.html").exists()
