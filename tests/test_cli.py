"""The command line: setup writes the settings and a key (and never replaces the key),
register says what the website answered, status reads what the station wrote, doctor has
advice for every refusal the contract defines, and the systemd unit waits for the clock."""

import json
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from meshcore_net import cli, service
from meshcore_net.localconfig import LocalConfig, LocalConfigError
from meshcore_net.netconfig import example_json
from meshcore_net.radio import RadioStatus, scope_problem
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
    assert "it did not stop cleanly" in out  # no stopped_at: what it said last, not how it ended
    assert "Computer" not in out  # a station older than the sleep watch says nothing about it


def test_status_of_a_station_that_stopped_says_so_and_shows_its_computers_sleep(tmp_path, capsys):
    setup(tmp_path)
    (tmp_path / "status.json").write_text(json.dumps({
        "pid": 1, "version": "0.4.0", "updated_at": 1_796_693_400_000, "stopped_at": 1_796_693_400_000,
        "radio": {"connected": False, "transport": "ble", "problem": "the station stopped"},
        "host": {"sleeps": 2, "asleep_s": 31_140, "last_sleep_at": 1_796_690_000_000, "last_sleep_s": 125},
        "website": {}, "outbox": {}, "net": None, "next": None}))
    assert cli.main(["--home", str(tmp_path), "status"]) == 0
    out = capsys.readouterr().out
    assert "it stopped cleanly then" in out and "NOT connected" in out and "the station stopped" in out
    assert "slept 2 time(s) since the station started, 8 h 39 min in all; the last at " in out
    assert "for 2 min 05 s" in out


def doctor(tmp_path, monkeypatch, capsys, config: dict, running_status: dict | None = None, **radio_status):
    """``doctor`` against a website answering ``config``, with a radio that is fine unless
    ``radio_status`` says otherwise."""
    setup(tmp_path)

    async def answer(self, etag=None):
        return Answer(200, config)

    async def radio(cfg, channel):
        fine = dict(connected=True, node_name="KD5DX NetBot", firmware="v1.17", channel_slot=3)
        return RadioStatus(**(fine | radio_status)), None
    monkeypatch.setattr(Site, "config", answer)
    monkeypatch.setattr(cli, "check_radio", radio)
    if running_status is not None:
        (tmp_path / "status.json").write_text(json.dumps(running_status))
        monkeypatch.setattr(cli, "station_running", lambda cfg: True)
    code = cli.main(["--home", str(tmp_path), "doctor"])
    return code, capsys.readouterr().out


@pytest.mark.parametrize("config, code, words", [
    (example_json(station="kd5dx-1"), 0, "reachable, and it knows this key as station kd5dx-1"),
    (example_json(station="kd5dx-9"), 1, 'so it refuses every event: set station = "kd5dx-9" in config.toml'),
    (example_json(), 0, "older than contract 1.2"),
    (example_json(ares=False), 0, "turned off on the website: EmCom exercises and emergency nets are refused"),
    (example_json(ares_coordinators=["KI5VKS"]), 0, "but no passcode is set, so none can be: run `meshcorenet ares-passcode`"),
    (example_json(), 0, "emergency nets: limited to KJ5HST"),
])
def test_doctor_checks_the_station_id_the_website_knows_this_key_as(tmp_path, monkeypatch, capsys, config, code,
                                                                   words):
    got, out = doctor(tmp_path, monkeypatch, capsys, config)
    assert (got, words in out) == (code, True), out


def test_doctor_warns_when_the_running_stations_computer_slept_in_the_last_day(tmp_path, monkeypatch, capsys):
    import time
    now = int(time.time() * 1000)
    running = {"updated_at": now, "radio": {"connected": True, "node_name": "KD5DX NetBot", "channel_slot": 3},
               "host": {"sleeps": 3, "asleep_s": 700, "last_sleep_at": now - 3_600_000, "last_sleep_s": 125}}
    code, out = doctor(tmp_path, monkeypatch, capsys, example_json(station="kd5dx-1"), running)
    assert code == 0 and "! computer: it slept 3 time(s) since the station started" in out and "2 min 05 s" in out
    running["host"]["last_sleep_at"] = now - 2 * 24 * 3_600_000
    code, out = doctor(tmp_path, monkeypatch, capsys, example_json(station="kd5dx-1"), running)
    assert code == 0 and "computer" not in out


def test_doctor_fails_a_node_with_a_saved_default_scope(tmp_path, monkeypatch, capsys):
    code, out = doctor(tmp_path, monkeypatch, capsys, example_json(station="kd5dx-1"), scope="#sat",
                       problem=scope_problem("#sat"))
    assert code == 1 and "scope: the node scopes every message to the region '#sat'" in out, out


def test_doctor_fails_a_running_station_whose_radio_reports_a_problem(tmp_path, monkeypatch, capsys):
    import time
    running = {"updated_at": int(time.time() * 1000), "host": {},
               "radio": {"connected": True, "node_name": "KD5DX NetBot", "channel_slot": 3,
                         "problem": scope_problem("#sat")}}
    code, out = doctor(tmp_path, monkeypatch, capsys, example_json(station="kd5dx-1"), running)
    assert code == 1 and "the running station reports: the node scopes every message" in out, out


@pytest.mark.parametrize("tty, journal, has_date, has_time", [
    (False, False, True, True),     # a file (nohup ... >> station.log): read days later
    (True, False, False, True),     # a terminal
    (False, True, False, False),    # the systemd journal stamps each line itself
])
def test_log_lines_carry_the_time_unless_the_journal_adds_it(tty, journal, has_date, has_time):
    import logging
    fmt, datefmt = cli.log_format(tty, journal)
    record = logging.LogRecord("meshcorenet.radio", logging.WARNING, __file__, 1, "radio: lost", None, None)
    record.created = 1796693405.0   # 2026-12-07 19:30:05 Central
    line = logging.Formatter(fmt, datefmt).format(record)
    assert line.endswith("WARNING meshcorenet.radio: radio: lost") or line.endswith("WARNING radio: lost")
    assert bool(re.search(r"\d{4}-\d{2}-\d{2}", line)) is has_date
    assert bool(re.search(r"\d{2}:\d{2}:\d{2}", line)) is has_time


@pytest.mark.parametrize("argv, home", [
    (["status", "--home", "/after"], "/after"),         # where people put it (INSTALL.md did)
    (["--home", "/before", "status"], "/before"),
    (["--home", "/before", "status", "--home", "/after"], "/after"),
    (["status"], None),
])
def test_home_is_accepted_before_or_after_the_command(monkeypatch, argv, home):
    seen = {}
    monkeypatch.setattr(cli, "status", lambda args: seen.setdefault("home", args.home) and 0)
    cli.main(argv)
    assert seen["home"] == home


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


# ---- update: from where this copy was installed, never from PyPI by name ----------------------

def checkout(tmp_path):
    root = tmp_path / "meshcore-net"
    (root / ".git").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname = "meshcore-net"\n')
    return root / "meshcore_net", tmp_path / "venv"


def uv_tool(tmp_path, requirement):
    prefix = tmp_path / "tools" / "meshcore-net"
    prefix.mkdir(parents=True)
    (prefix / "uv-receipt.toml").write_text(f"[tool]\nrequirements = [{requirement}]\n")
    return prefix / "lib/python3.11/site-packages/meshcore_net", prefix


GITHUB = '{ name = "meshcore-net", git = "https://github.com/KD5DX/meshcore-net" }'


def fake_runs(monkeypatch, where, *, dirty="", heads=("aaa1111", "bbb2222"), pull=0, upgrade=0, unit=None):
    """Stands in for every command update runs, and records them."""
    runs, heads = [], list(heads)

    def run(command, **_):
        c = [str(x) for x in command]
        runs.append(c)
        out, rc = "", 0
        if c[0] == "git":
            verb = c[3]
            out = {"status": dirty, "rev-parse": heads.pop(0) if verb == "rev-parse" else "",
                   "log": "bbb2222 the console\n"}.get(verb, "")
            rc = pull if verb == "pull" else 0
        elif "-I" in c:
            out = "0.3.0.dev0\n"
        elif c[1:3] == ["tool", "upgrade"]:
            rc = upgrade
        return subprocess.CompletedProcess(command, rc, out, "")

    monkeypatch.setattr(cli, "_where", lambda: where)
    monkeypatch.setattr(cli.subprocess, "run", run)
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(service, "UNIT_PATH", unit or Path("/nonexistent/meshcorenet.service"))
    return runs


def from_an_index(runs):
    """Any command that installs meshcore-net by name, which would come from PyPI."""
    return [c for c in runs if "install" in c and ("meshcore-net" in c or "-U" in c)]


def test_update_tells_how_this_copy_was_installed(tmp_path):
    assert cli.install_source(*checkout(tmp_path / "a")) == ("checkout", tmp_path / "a" / "meshcore-net")
    assert cli.install_source(*uv_tool(tmp_path / "b", GITHUB))[0] == "uv-tool"
    assert cli.install_source(*uv_tool(tmp_path / "c", '{ name = "meshcore-net", directory = "/src" }'))[0] == "uv-tool"
    # taken from an index by name: upgrading it again would ask the index, so it is not a source
    assert cli.install_source(*uv_tool(tmp_path / "d", '{ name = "meshcore-net" }'))[0] == "other"
    assert cli.install_source(*uv_tool(tmp_path / "e", '{ name = "meshcore-net", specifier = ">=0.2" }'))[0] == "other"
    assert cli.install_source(*uv_tool(tmp_path / "f", 'not toml ['))[0] == "other"
    venv = tmp_path / "g" / "venv"
    assert cli.install_source(venv / "lib/python3.11/site-packages/meshcore_net", venv)[0] == "other"


def test_update_pulls_a_checkout_and_reinstalls_it_from_there(tmp_path, monkeypatch, capsys):
    package, _ = where = checkout(tmp_path)
    runs = fake_runs(monkeypatch, where)
    assert cli.main(["update"]) == 0
    root = str(package.parent)
    assert ["git", "-C", root, "pull", "--ff-only"] in runs
    assert ["/usr/bin/uv", "pip", "install", "--python", sys.executable, "-e", root] in runs
    assert from_an_index(runs) == []
    out = capsys.readouterr().out
    assert "bbb2222 the console" in out and "is now 0.3.0.dev0" in out and "Restart the station" in out


def test_update_leaves_a_checkout_with_uncommitted_changes_alone(tmp_path, monkeypatch, capsys):
    runs = fake_runs(monkeypatch, checkout(tmp_path), dirty=" M meshcore_net/engine.py\n")
    assert cli.main(["update"]) == 1
    assert not any("pull" in c or "install" in c for c in runs)
    assert "commit or stash" in capsys.readouterr().err


def test_update_of_a_current_checkout_or_a_failed_pull_installs_nothing(tmp_path, monkeypatch, capsys):
    runs = fake_runs(monkeypatch, checkout(tmp_path / "a"), heads=("aaa1111", "aaa1111"))
    assert cli.main(["update"]) == 0
    assert "Already up to date" in capsys.readouterr().out
    assert not any("install" in c for c in runs)
    runs = fake_runs(monkeypatch, checkout(tmp_path / "b"), pull=1)
    assert cli.main(["update"]) == 1
    assert not any("install" in c for c in runs)


def test_update_upgrades_a_uv_tool_from_its_own_source(tmp_path, monkeypatch):
    runs = fake_runs(monkeypatch, uv_tool(tmp_path, GITHUB))
    assert cli.main(["update"]) == 0
    assert ["/usr/bin/uv", "tool", "upgrade", "meshcore-net"] in runs
    assert from_an_index(runs) == []


def test_update_will_not_guess_and_never_asks_pypi(tmp_path, monkeypatch, capsys):
    venv = tmp_path / "venv"
    runs = fake_runs(monkeypatch, (venv / "lib/python3.11/site-packages/meshcore_net", venv))
    assert cli.main(["update"]) == 1
    assert runs == []
    err = capsys.readouterr().err
    assert "not on PyPI" in err and cli.REINSTALL in err


def test_update_restarts_the_service_when_there_is_one(tmp_path, monkeypatch):
    unit = tmp_path / "meshcorenet.service"
    unit.write_text("[Unit]\n")
    runs = fake_runs(monkeypatch, uv_tool(tmp_path, GITHUB), unit=unit)
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    assert cli.main(["update"]) == 0
    assert runs[-1] == ["systemctl", "restart", "meshcorenet"]
