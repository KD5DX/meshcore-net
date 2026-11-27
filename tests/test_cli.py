"""The command line: setup writes the settings and a key (and never replaces the key),
register says what the website answered, status reads what the station wrote, doctor has
advice for every refusal the contract defines, and the systemd unit waits for the clock."""

import json
import re
import stat
from pathlib import Path

import pytest

from meshcore_net import cli
from meshcore_net.localconfig import LocalConfig, LocalConfigError
from meshcore_net.service import unit_text
from meshcore_net.site import Answer, Site
from meshcore_net.store import Event, Store

CONTRACT = (Path(__file__).parent.parent / "docs/contract/CONTRACT.md").read_text()


def setup(home, *extra):
    return cli.main(["--home", str(home), "setup", "--station", "kd5dx-1", "--site", "https://mcarc.org/",
                     "--transport", "ble", "--address", "MeshCore-KJ5HST", *extra])


def test_setup_writes_the_settings_and_a_private_key(tmp_path, capsys):
    assert setup(tmp_path) == 0
    cfg = LocalConfig.load(tmp_path)
    assert (cfg.station, cfg.site, cfg.radio.transport, cfg.radio.address) == (
        "kd5dx-1", "https://mcarc.org", "ble", "MeshCore-KJ5HST")
    assert stat.S_IMODE(cfg.key_file.stat().st_mode) == 0o600
    out = capsys.readouterr().out
    assert "made a new station key" in out and "Fingerprint" in out


def test_setup_again_keeps_the_key(tmp_path, capsys):
    setup(tmp_path)
    key = (tmp_path / "station.key").read_text()
    assert cli.main(["--home", str(tmp_path), "setup", "--station", "kd5dx-2"]) == 0
    assert (tmp_path / "station.key").read_text() == key
    assert LocalConfig.load(tmp_path).station == "kd5dx-2"
    assert LocalConfig.load(tmp_path).radio.address == "MeshCore-KJ5HST"
    assert "kept the existing station key" in capsys.readouterr().out


@pytest.mark.parametrize("args, message", [
    (["--station", "KD5DX 1"], "not a station id"),
    (["--site", "http://mcarc.org"], "use https"),
])
def test_setup_refuses_bad_values(tmp_path, capsys, args, message):
    base = {"--station": "kd5dx-1", "--site": "https://mcarc.org", "--transport": "usb"}
    base.update(dict(zip(args[::2], args[1::2])))
    flat = [x for kv in base.items() for x in kv]
    assert cli.main(["--home", str(tmp_path), "setup", *flat]) == 2
    assert message in capsys.readouterr().err


def test_a_hand_edited_settings_file_is_checked(tmp_path):
    setup(tmp_path)
    path = tmp_path / "config.toml"
    path.write_text(path.read_text().replace('transport = "ble"', 'transport = "wifi"'))
    with pytest.raises(LocalConfigError, match="transport must be one of usb, ble, tcp"):
        LocalConfig.load(tmp_path)
    with pytest.raises(LocalConfigError, match="meshcorenet setup"):
        LocalConfig.load(tmp_path / "nowhere")


@pytest.mark.parametrize("answer, code, words", [
    (Answer(202, {"status": "pending", "fingerprint": "x"}), 0, "Pending"),
    (Answer(200, {"status": "registered", "station": "kd5dx-1"}), 0, "Registered"),
    (Answer(200, {"status": "registered", "station": "kd5dx-9"}), 1, "Change it to 'kd5dx-9'"),
    (Answer(429, {"error": "too-many-pending"}), 1, "20 registrations"),
])
def test_register_says_what_the_website_answered(tmp_path, capsys, monkeypatch, answer, code, words):
    setup(tmp_path)

    async def fake(self):
        return answer
    monkeypatch.setattr(Site, "register", fake)
    assert cli.main(["--home", str(tmp_path), "register"]) == code
    out = capsys.readouterr()
    assert words in out.out + out.err


def test_status_reads_what_the_station_wrote(tmp_path, capsys):
    setup(tmp_path)
    (tmp_path / "status.json").write_text(json.dumps({
        "pid": 1, "version": "0.2.0", "updated_at": 1_796_693_400_000, "channel": "#mcarc-test",
        "radio": {"connected": True, "node_name": "KD5DX NetBot", "transport": "ble", "channel_slot": 2},
        "website": {"heartbeat": 204, "delivered": 7}, "outbox": {"pending": 1, "set_aside": 0},
        "net": {"kind": "drill", "title": "MCARC Mesh Net", "until": "8:40 PM", "checkins": 2}, "next": None}))
    store = Store(tmp_path / "station.db")
    store.commit({}, [Event("net.opened", 1_796_693_400_000, {"net": "kd5dx-1:1796693400000"})], 1_796_693_400_000)
    store.close()
    assert cli.main(["--home", str(tmp_path), "status"]) == 0
    out = capsys.readouterr().out
    assert "NOT running" in out and "connected to 'KD5DX NetBot'" in out and "drill net" in out
    assert "net.opened" in out and "waiting" in out


def test_doctor_has_advice_for_every_401_reason_in_the_contract():
    table = CONTRACT.split("### 401 reasons", 1)[1].split("## Endpoints", 1)[0]
    reasons = set(re.findall(r"^\| `([a-z-]+)` \|", table, re.M))
    assert reasons and reasons == set(cli.UNAUTHORIZED_ADVICE)


def test_the_service_waits_for_the_network_and_the_clock_and_always_restarts(tmp_path):
    text = unit_text(station="kd5dx-1", user="pi", home=tmp_path, exe="/home/pi/.local/bin/meshcorenet")
    assert "After=network-online.target time-sync.target" in text
    assert "Restart=always" in text and "User=pi" in text
    assert f"Environment=MESHCORENET_HOME={tmp_path}" in text
    assert "ExecStart=/home/pi/.local/bin/meshcorenet run" in text


def test_simulate_still_runs(capsys):
    assert cli.main(["simulate", "drill", "--quiet"]) == 0
    assert "all valid under contract v1" in capsys.readouterr().err
