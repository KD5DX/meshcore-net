"""Keep every test away from the real station's folder.

A station keeps its settings, key and outbox in ``~/.config/meshcorenet`` (or
``$MESHCORENET_HOME``). Each test passes a folder of its own, but a test that loses that
argument, or a change to the code under test that drops it, falls back to the default. On the
computer that runs a club's station, the default IS the live station: ``setup`` there rewrites
its ``config.toml``, and the station picks up the damage at its next restart.

So before every test the default and ``~`` both point into pytest's own temporary folder, and
a lost argument lands there instead. ``tests/test_isolation.py`` checks that this holds.
"""

from __future__ import annotations

import pytest

from meshcore_net.localconfig import HOME_ENV


@pytest.fixture(autouse=True)
def _no_real_station_folder(tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(HOME_ENV, str(home / ".config" / "meshcorenet"))
