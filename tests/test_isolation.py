"""No test can reach the real station's folder (the guard is in ``tests/conftest.py``)."""

from __future__ import annotations

import os
from pathlib import Path

from meshcore_net import cli
from meshcore_net.localconfig import HOME_ENV, default_home


def test_the_default_station_folder_is_inside_pytests_temporary_folder(tmp_path_factory):
    base = Path(tmp_path_factory.getbasetemp()).resolve()
    assert base in default_home().resolve().parents
    assert base in Path.home().resolve().parents
    assert base in Path("~").expanduser().resolve().parents


def test_without_the_variable_the_default_still_stays_inside_it(tmp_path_factory, monkeypatch):
    monkeypatch.delenv(HOME_ENV)
    base = Path(tmp_path_factory.getbasetemp()).resolve()
    assert base in default_home().resolve().parents


def test_a_setup_that_loses_its_folder_writes_into_the_temporary_one(tmp_path_factory, capsys):
    assert cli.main(["setup", "--station", "kd5dx-1", "--site", "https://mcarc.org/",
                     "--transport", "ble", "--address", "MeshCore-test"]) == 0
    written = Path(os.environ[HOME_ENV]) / "config.toml"
    assert written.is_file()
    assert Path(tmp_path_factory.getbasetemp()).resolve() in written.resolve().parents
