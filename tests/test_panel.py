"""The station's panel: its settings, the model it shows, its hooks into the station, and the
page itself.

The panel must never cost the net anything: it is off unless asked for, a ``[panel]`` it
cannot use leaves the station running without it, its hook runs after the sends are handed
to the transmitter and inside its own guard, and its server failing to start is logged."""

from __future__ import annotations

import pytest

from meshcore_net import cli
from meshcore_net.localconfig import PANEL_PORT, LocalConfig, PanelSettings


def setup(home, *extra):
    return cli.main(["--home", str(home), "setup", "--station", "kd5dx-1", "--site", "https://mcarc.org/",
                     "--transport", "usb", "--port", "auto", *extra])


def edit(home, old: str, new: str) -> None:
    path = home / "config.toml"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


# ---- settings -------------------------------------------------------------------------------

def test_the_panel_is_off_unless_asked_for_and_setup_writes_it_off(tmp_path):
    assert setup(tmp_path) == 0
    panel = LocalConfig.load(tmp_path).panel
    assert panel == PanelSettings(enabled=False, listen="local", port=PANEL_PORT) and not panel.on
    assert "[panel]" in (tmp_path / "config.toml").read_text()


def test_a_config_from_before_the_panel_loads_with_the_panel_off(tmp_path):
    setup(tmp_path)
    path = tmp_path / "config.toml"
    path.write_text(path.read_text().split("[panel]")[0])  # what every station had until now
    panel = LocalConfig.load(tmp_path).panel
    assert not panel.on and panel.problem is None


def test_setup_run_again_keeps_a_hand_edited_panel(tmp_path):
    setup(tmp_path)
    edit(tmp_path, "enabled = false", "enabled = true")
    edit(tmp_path, f"port = {PANEL_PORT}", "port = 8770")
    assert cli.main(["--home", str(tmp_path), "setup", "--station", "kd5dx-2"]) == 0
    cfg = LocalConfig.load(tmp_path)
    assert cfg.station == "kd5dx-2"
    assert cfg.panel.on and cfg.panel.port == 8770


@pytest.mark.parametrize("raw, words", [
    ({"enabled": True, "listen": "lan"}, "needs a PIN"),
    ({"enabled": True, "listen": "everywhere"}, "is not \"local\""),
    ({"enabled": True, "port": 80}, "port = 80"),
    ({"enabled": True, "port": "8765"}, "port = '8765'"),
    ({"enabled": "yes"}, "not true or false"),
    ("on", "not a table"),
])
def test_a_panel_it_cannot_use_is_off_and_says_why(raw, words):
    panel = PanelSettings.parse(raw)
    assert not panel.on and words in panel.problem


def test_a_lan_panel_stays_asked_for_so_setup_does_not_quietly_drop_it(tmp_path):
    setup(tmp_path)
    edit(tmp_path, "enabled = false", "enabled = true")
    edit(tmp_path, 'listen = "local"', 'listen = "lan"')
    assert cli.main(["--home", str(tmp_path), "setup"]) == 0
    panel = LocalConfig.load(tmp_path).panel
    assert panel.enabled and panel.listen == "lan" and not panel.on
