"""No test can reach the real station's folder (the guard is in ``tests/conftest.py``)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from meshcore_net import cli
from meshcore_net.localconfig import HOME_ENV, default_home


def real_station_folder() -> Path | None:
    """This user's real ``~/.config/meshcorenet``, from the account database, not ``$HOME``
    (which the guard changes). None where there is no such database."""
    try:
        import pwd
    except ImportError:  # pragma: no cover - not POSIX
        return None
    return (Path(pwd.getpwuid(os.getuid()).pw_dir) / ".config" / "meshcorenet").resolve()


def guard_problem(base: Path) -> str | None:
    """Why the default station folder is not safe to write, or None when it is."""
    home = default_home().resolve()
    if base not in home.parents:
        return f"the default station folder {home} is outside pytest's temporary folder {base}"
    if home == real_station_folder():
        return f"the default station folder {home} is the real one"
    return None


def test_the_default_station_folder_is_inside_pytests_temporary_folder(tmp_path_factory):
    base = Path(tmp_path_factory.getbasetemp()).resolve()
    assert guard_problem(base) is None
    assert base in Path.home().resolve().parents
    assert base in Path("~").expanduser().resolve().parents


def test_without_the_variable_the_default_still_stays_inside_it(tmp_path_factory, monkeypatch):
    monkeypatch.delenv(HOME_ENV)
    base = Path(tmp_path_factory.getbasetemp()).resolve()
    assert guard_problem(base) is None


def test_a_setup_that_loses_its_folder_writes_into_the_temporary_one(tmp_path_factory, capsys):
    # This runs setup with no --home on purpose. Without the guard that is the real station's
    # folder, so it checks the guard first and stops before setup if the guard is not there.
    base = Path(tmp_path_factory.getbasetemp()).resolve()
    problem = guard_problem(base)
    if problem:
        pytest.fail(f"not running setup: {problem}")
    assert cli.main(["setup", "--station", "kd5dx-1", "--site", "https://mcarc.org/",
                     "--transport", "ble", "--address", "MeshCore-test"]) == 0
    written = Path(os.environ[HOME_ENV]) / "config.toml"
    assert written.is_file()
    assert base in written.resolve().parents
