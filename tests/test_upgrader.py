"""The upgrader's own steps (upgrader.py): which release, whether now, the countdown, the check of
the new station, the record, and the script and units it installs. The script itself is run end
to end against a fake release in the session that built it; here it is checked for syntax (and
by shellcheck where that is installed)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from meshcore_net import cli, upgrader
from meshcore_net.upgrade import HOLD_FILE, LAST_FILE, read_hold, read_last
from meshcore_net.upgrader import (CANCELLED, ERROR, GO, NOT_NOW, NOTHING, Installed, check, gate, record, tag_key,
                                   verify, wait_countdown, write_hold)

NOW = 1_796_700_000_000  # ms
RC1 = Installed("1.0.0rc1", "v1.0.0-rc1", "a" * 40)


def status(**over) -> dict:
    body = {"pid": 1, "version": "1.0.0rc1", "updated_at": NOW - 5_000, "started_at": NOW - 60_000, "stopped_at": None,
            "net": None, "next": {"title": "MCARC MeshCore Net", "opens_at": NOW + 3 * 3_600_000},
            "radio": {"connected": True}, "upgrade": {"hold": None, "last": None}}
    return body | over


def home_with(tmp_path: Path, st: dict | None = None, release: dict | None = None) -> tuple[Path, str]:
    if st is not None:
        (tmp_path / "status.json").write_text(json.dumps(st))
    api = tmp_path / "latest.json"
    api.write_text(json.dumps(release if release is not None else {"tag_name": "v1.0.0", "prerelease": False,
                                                                    "draft": False}))
    return tmp_path, api.as_uri()


# ---- which release --------------------------------------------------------------------------------

def test_tags_are_ordered_with_a_release_candidate_before_its_release():
    order = ["v0.9.9", "v1.0.0-rc1", "v1.0.0-rc2", "v1.0.0", "v1.0.1", "v1.1.0", "v2.0.0-rc1"]
    assert sorted(order, key=tag_key) == order
    for bad in ("v1-rc1", "1.0.0", "v1.0", "v1.0.0rc1", "latest", "", None):
        assert tag_key(bad) is None, bad


def test_a_newer_release_goes_when_nothing_stands_in_the_way(tmp_path):
    home, api = home_with(tmp_path, status())
    assert check(home, NOW, api, RC1) == (GO, "v1.0.0 v1.0.0-rc1")


def test_two_tags_on_the_same_code_give_one_upgrade_and_no_loop(tmp_path):
    """The operator's test (U6): v1-rc1, then v1.0 on the same code. Compared by tag, rc1 is behind
    and 1.0.0 is not; compared by package version they could look alike for ever."""
    home, api = home_with(tmp_path, status())
    assert check(home, NOW, api, RC1)[0] == GO
    now_on = Installed("1.0.0rc1", "v1.0.0", "a" * 40)  # same code, same version: the tag is what moved
    assert check(home, NOW, api, now_on) == (NOTHING, "up to date (v1.0.0)")


def test_nothing_to_do_for_an_older_or_failed_or_odd_release(tmp_path):
    on_101 = Installed("1.0.1", "v1.0.1", "b" * 40)
    home, api = home_with(tmp_path, status())
    assert check(home, NOW, api, on_101)[0] == NOTHING
    (home / upgrader.FAILED_FILE).write_text(json.dumps(["v1.0.0"]))
    assert check(home, NOW, api, RC1) == (NOTHING, "v1.0.0 failed here before; waiting for a newer release")
    for release in ({"tag_name": "v2.0.0", "prerelease": True}, {"tag_name": "v2.0.0", "draft": True},
                    {"tag_name": "nightly"}):
        home2, api2 = home_with(tmp_path, status(), release)
        assert check(home2, NOW, api2, Installed("1", None, "c" * 40))[0] == NOTHING, release


def test_an_install_with_no_tag_upgrades_and_can_roll_back_to_its_commit(tmp_path):
    home, api = home_with(tmp_path, status())
    from_main = Installed("0.4.0.dev0", None, "e5c420726dee17eef17ab54faa0eb87234df1fdd")
    assert check(home, NOW, api, from_main) == (GO, "v1.0.0 e5c420726dee")
    assert from_main.is_ref("e5c420726dee") and not from_main.is_ref("e5c4")


def test_errors_say_why_and_never_go(tmp_path):
    home, api = home_with(tmp_path, status())
    assert check(home, NOW, api, Installed("1", None, None))[0] == ERROR  # nothing to roll back to
    assert check(home, NOW, (tmp_path / "missing.json").as_uri(), RC1)[0] == ERROR
    home3, api3 = home_with(tmp_path, status(), {"tag_name": "v1.0.0; rm -rf /"})
    assert check(home3, NOW, api3, RC1)[0] == ERROR  # a tag the script would pass to a shell


# ---- whether now -----------------------------------------------------------------------------------

@pytest.mark.parametrize("st, why", [
    (None, "the station is not running (no status.json)"),
    (status(updated_at=NOW - 3 * 60_000), "the station is not running"),
    (status(stopped_at=NOW - 1000), "the station is not running"),
    (status(net={"id": "n", "kind": "open"}), "a net is open"),
    (status(next={"title": "MCARC MeshCore Net", "opens_at": NOW + 29 * 60_000}),
     "MCARC MeshCore Net opens within 30 minutes"),
    (status(radio={"connected": False}), "the radio is not connected"),
])
def test_the_gate_says_why_not_now(st, why):
    assert gate(st, NOW) == why


def test_the_gate_opens_31_minutes_before_a_net():
    assert gate(status(next={"title": "x", "opens_at": NOW + 31 * 60_000}), NOW) is None


def test_an_upgrade_under_way_is_known_by_its_hold_file_not_by_the_stations_echo(tmp_path):
    """Found end to end: a check run just after an upgrade read status.json before the station had
    rewritten it, saw the lifted hold still "installing", and said an upgrade was under way."""
    lagging = status(upgrade={"hold": {"id": "h0", "state": "installing"}, "last": None})
    home, api = home_with(tmp_path, lagging)
    assert check(home, NOW, api, RC1)[0] == GO  # no hold file: the echo is stale
    write_hold(home, "h1", "v1.0.0", "v1.0.0-rc1", "installing", NOW - 60_000)
    assert check(home, NOW, api, RC1) == (NOT_NOW, "v1.0.0 is waiting: not now, an upgrade is already under way")
    write_hold(home, "h2", "v1.0.0", "v1.0.0-rc1", "installing", NOW - 11 * 60_000)  # ran out: a crashed run
    assert check(home, NOW, api, RC1)[0] == GO


def test_not_now_names_the_waiting_release(tmp_path):
    home, api = home_with(tmp_path, status(net={"id": "n"}))
    assert check(home, NOW, api, RC1) == (NOT_NOW, "v1.0.0 is waiting: not now, a net is open")


# ---- the countdown, the check of the new station, the record --------------------------------------

class Clock:
    def __init__(self, t: float = NOW / 1000):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


def test_the_hold_file_is_one_the_station_reads(tmp_path):
    write_hold(tmp_path, "h1", "v1.0.0", "v1.0.0-rc1", "countdown", NOW)
    h = read_hold(tmp_path)
    assert (h.id, h.to, h.came_from, h.phase, h.started_at, h.ends_at()) == (
        "h1", "v1.0.0", "v1.0.0-rc1", "countdown", NOW, NOW + 600_000)
    assert not list(tmp_path.glob("*.tmp"))
    with pytest.raises(ValueError):
        write_hold(tmp_path, "h1", "v1.0.0", "v1.0.0-rc1", "later", NOW)


def test_the_countdown_runs_its_time_unless_the_station_cancels_it(tmp_path):
    clock = Clock()
    (tmp_path / "status.json").write_text(json.dumps(status(upgrade={"hold": {"id": "h1", "state": "countdown"}})))
    assert wait_countdown(tmp_path, "h1", 60, clock, clock.sleep) == (GO, "the countdown is over")
    assert clock.t >= NOW / 1000 + 60
    (tmp_path / "status.json").write_text(json.dumps(status(upgrade={"hold": {
        "id": "h1", "state": "cancelled", "reason": "an ARES net was activated"}})))
    assert wait_countdown(tmp_path, "h1", 60, clock, clock.sleep) == (CANCELLED, "an ARES net was activated")
    other = status(upgrade={"hold": {"id": "older", "state": "cancelled"}})  # another hold's state is not ours
    (tmp_path / "status.json").write_text(json.dumps(other))
    assert wait_countdown(tmp_path, "h1", 5, clock, clock.sleep)[0] == GO


def test_the_new_station_must_have_restarted_on_the_new_release_with_its_radio(tmp_path):
    since = NOW - 10_000
    new = Installed("1.0.0", "v1.0.0", "b" * 40)

    def attempt(st: dict | None, mine: Installed = new, timeout: int = 0) -> tuple[int, str]:
        if st is None:
            (tmp_path / "status.json").unlink(missing_ok=True)
        else:
            (tmp_path / "status.json").write_text(json.dumps(st))
        clock = Clock(NOW / 1000)
        return verify(tmp_path, "v1.0.0", since, lambda: mine, timeout, clock, clock.sleep)

    good = status(version="1.0.0", started_at=NOW - 5_000, updated_at=NOW - 1_000)
    assert attempt(good) == (GO, "running v1.0.0 (1.0.0), radio connected")
    assert attempt(good, RC1) == (ERROR, "v1.0.0 is not what is installed (v1.0.0-rc1)")
    assert attempt(None) == (ERROR, "no status from the station")
    assert attempt(good | {"started_at": since - 1}) == (ERROR, "the station has not restarted")
    assert attempt(good | {"version": "1.0.0rc1"}) == (ERROR, "the station runs 1.0.0rc1, not 1.0.0")
    assert attempt(good | {"radio": {"connected": False}}) == (ERROR, "the radio is not connected")
    assert attempt(good | {"updated_at": NOW - 3 * 60_000}) == (ERROR, "the station is not running")
    assert attempt(good | {"radio": {"connected": False}}, timeout=30)[0] == ERROR  # waits, then gives up


def test_the_record_lifts_the_hold_first_and_remembers_a_failed_release(tmp_path):
    write_hold(tmp_path, "h1", "v1.0.1", "v1.0.0", "installing", NOW)
    record(tmp_path, "h1", "v1.0.0", "v1.0.1", "rolled-back", "the radio is not connected", NOW)
    assert not (tmp_path / HOLD_FILE).exists()
    last = read_last(tmp_path)
    assert (last.id, last.came_from, last.to, last.result, last.at) == ("h1", "v1.0.0", "v1.0.1", "rolled-back", NOW)
    assert json.loads((tmp_path / LAST_FILE).read_text())["reason"] == "the radio is not connected"
    assert upgrader.failed_tags(tmp_path) == ["v1.0.1"]
    record(tmp_path, "h2", "v1.0.0", "v1.0.2", "ok", "", NOW)
    assert upgrader.failed_tags(tmp_path) == ["v1.0.1"] and read_last(tmp_path).result == "ok"


# ---- what it installs ----------------------------------------------------------------------------

def script(tmp_path: Path) -> str:
    return upgrader.script_text(home=tmp_path, bin_dir=Path("/home/kj5hst/.local/bin"),
                                autostart=Path("/home/kj5hst/.config/autostart/meshcorenet-panel.desktop"))


def test_the_script_is_valid_bash_and_keeps_the_rule_in_order(tmp_path):
    text = script(tmp_path)
    path = tmp_path / "upgrader"
    path.write_text(text)
    assert subprocess.run(["bash", "-n", str(path)]).returncode == 0
    if shutil.which("shellcheck"):
        result = subprocess.run(["shellcheck", "-s", "bash", str(path)], capture_output=True, text=True)
        assert result.returncode == 0, result.stdout
    order = ["upgrader check", "hold countdown", "upgrader wait --id \"$id\" --seconds 60", "hold installing",
             'install "$to"', 'sh -c "$restart"', 'upgrader verify --ref "$to"', 'install "$from"',
             'upgrader record --id "$id" --from "$from" --to "$to" --result "$result"']
    places = [text.index(step) for step in order]
    assert places == sorted(places), "the steps are out of the rule's order"
    assert "flock -n 9" in text and 'uv tool install --force "$repo@$1"' in text
    # an open panel window that runs an older launcher is opened again, full screen; a closed one stays closed
    assert text.index("upgrader verify --ref \"$to\"") < text.index("install-panel --open-if-changed") \
        < text.index('upgrader record --id "$id" --from "$from" --to "$to" --result "$result"')


def test_the_units_run_every_15_minutes_and_when_asked(tmp_path):
    units = upgrader.unit_texts(station="netbot-1", user="kj5hst", home=tmp_path)
    assert "OnCalendar=*:0/15" in units["meshcorenet-upgrade.timer"]
    assert f"PathChanged={tmp_path}/upgrade-request" in units["meshcorenet-upgrade.path"]
    service = units["meshcorenet-upgrade.service"]
    assert "Type=oneshot" in service and "User=kj5hst" in service and f"ExecStart={tmp_path}/upgrader" in service
    assert upgrader.SUDOERS.format(user="kj5hst").startswith("kj5hst ALL=(root) NOPASSWD: /usr/bin/systemctl restart "
                                                             "meshcorenet,")


def test_the_cli_runs_a_step_with_its_exit_code(tmp_path, monkeypatch, capsys):
    home, api = home_with(tmp_path, status(net={"id": "n"}))
    monkeypatch.setenv(upgrader.API_ENV, api)
    monkeypatch.setattr(upgrader, "installed", lambda: RC1)
    assert cli.main(["--home", str(home), "upgrader", "check"]) == NOT_NOW
    assert "a net is open" in capsys.readouterr().out
    assert cli.main(["--home", str(home), "upgrader", "hold", "countdown", "--id", "h1", "--to", "v1.0.0",
                     "--from", "v1.0.0-rc1"]) == GO
    assert read_hold(home).phase == "countdown"
    assert cli.main(["--home", str(home), "upgrader", "record", "--id", "h1", "--to", "v1.0.0", "--from",
                     "v1.0.0-rc1", "--result", "cancelled", "--reason", "a net is open"]) == GO
    assert read_hold(home) is None and read_last(home).result == "cancelled"


def test_the_package_version_and_the_codes_version_agree():
    """A release sets both. The running station reports ``__version__``; the install record and the
    release's tag come from pyproject.toml. A release that changed one and not the other would
    report a version the upgrader never expected."""
    try:
        import tomllib
    except ImportError:  # Python 3.10
        import tomli as tomllib

    from meshcore_net import __version__
    pyproject = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == __version__


def test_update_asks_the_upgrader_when_it_is_installed_so_a_manual_update_keeps_the_rule(tmp_path, monkeypatch,
                                                                                          capsys):
    from meshcore_net.upgrade import REQUEST_FILE

    monkeypatch.setattr(upgrader, "is_installed", lambda: True)
    assert cli.main(["--home", str(tmp_path), "update"]) == 0
    assert (tmp_path / REQUEST_FILE).exists() and "Asked the upgrader" in capsys.readouterr().out


def test_status_says_how_upgrades_happen_and_the_last_one(tmp_path, monkeypatch):
    monkeypatch.setattr(upgrader, "is_installed", lambda: False)
    assert cli._upgrades_line(tmp_path) == "by hand (no upgrader)"
    record(tmp_path, "h1", "v1.0.0-rc1", "v1.0.0", "ok", "", NOW)
    monkeypatch.setattr(upgrader, "is_installed", lambda: True)
    line = cli._upgrades_line(tmp_path)
    assert line.startswith("automatic (every 15 minutes, or !net upgrade); last v1.0.0-rc1 to v1.0.0: ok, ")
