"""``meshcorenet install-panel``: the autostart entry and the script that opens the panel on the
station computer's screen. The script is run for real here, with a stand-in ``chromium`` that
records how it was called and a small web server standing in for the panel."""

from __future__ import annotations

import http.server
import json
import os
import stat
import subprocess
import threading
from pathlib import Path

import pytest

from meshcore_net import cli
from meshcore_net.panelscreen import DESKTOP_NAME, SCRIPT_NAME, WAIT_ENV, profile_path


def setup(home, enabled: bool = True):
    assert cli.main(["--home", str(home), "setup", "--station", "kd5dx-1", "--site", "https://mcarc.org/",
                     "--transport", "usb", "--port", "auto"]) == 0
    if enabled:
        path = home / "config.toml"
        path.write_text(path.read_text().replace("enabled = false", "enabled = true"))


def autostart() -> Path:
    return Path(os.environ["HOME"]) / ".config" / "autostart" / DESKTOP_NAME


def test_it_refuses_while_the_panel_is_off(tmp_path, capsys):
    setup(tmp_path, enabled=False)
    assert cli.main(["--home", str(tmp_path), "install-panel"]) == 1
    assert "the panel is off" in capsys.readouterr().err
    assert not autostart().exists() and not (tmp_path / SCRIPT_NAME).exists()


def test_it_writes_an_autostart_entry_that_runs_its_script_and_can_take_both_away(tmp_path, capsys):
    setup(tmp_path)
    assert cli.main(["--home", str(tmp_path), "install-panel"]) == 0
    script = tmp_path / SCRIPT_NAME
    assert stat.S_IMODE(script.stat().st_mode) == 0o755
    entry = autostart().read_text()
    assert f"Exec={script}\n" in entry and "Type=Application" in entry
    assert "http://127.0.0.1:8765/" in script.read_text()
    assert subprocess.run(["sh", "-n", str(script)]).returncode == 0
    assert cli.main(["--home", str(tmp_path), "install-panel", "--print"]) == 0
    assert cli.main(["--home", str(tmp_path), "install-panel", "--remove"]) == 0
    assert not autostart().exists() and not script.exists()
    assert "Nothing to remove" in (cli.main(["--home", str(tmp_path), "install-panel", "--remove"]) == 0
                                   and capsys.readouterr().out)


class Panel(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"panel")

    def log_message(self, *args):
        pass


@pytest.fixture
def panel_server():
    server = http.server.HTTPServer(("127.0.0.1", 0), Panel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()


def run_script(tmp_path, port: int, *, wayland: bool, wait_s: int = 5) -> list[str]:
    """Install for ``port``, then run the script with a stand-in chromium; return its arguments."""
    setup(tmp_path)
    path = tmp_path / "config.toml"
    path.write_text(path.read_text().replace("port = 8765", f"port = {port}"))
    assert cli.main(["--home", str(tmp_path), "install-panel"]) == 0
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    called = tmp_path / "chromium-called"
    fake = bin_dir / "chromium"
    fake.write_text(f"#!/bin/sh\nfor a in \"$@\"; do echo \"$a\"; done > {called}\n")
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin", WAIT_ENV: str(wait_s)}
    env.pop("WAYLAND_DISPLAY", None)
    if wayland:
        env["WAYLAND_DISPLAY"] = "wayland-0"
    done = subprocess.run([str(tmp_path / SCRIPT_NAME)], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return called.read_text().splitlines()


def test_on_wayland_it_opens_the_panel_in_its_own_profile_with_the_keyboards_flag(tmp_path, panel_server):
    args = run_script(tmp_path, panel_server, wayland=True)
    assert f"--app=http://127.0.0.1:{panel_server}/" in args
    assert f"--user-data-dir={profile_path()}" in args
    assert args[:2] == ["--ozone-platform=wayland", "--enable-wayland-ime"]
    assert "--hide-crash-restore-bubble" in args and "--start-maximized" in args


def test_without_wayland_it_adds_no_wayland_flags(tmp_path, panel_server):
    args = run_script(tmp_path, panel_server, wayland=False)
    assert not any("wayland" in a for a in args)


def test_after_a_power_cut_the_profile_is_told_it_closed_cleanly(tmp_path, panel_server):
    prefs = profile_path() / "Default" / "Preferences"
    prefs.parent.mkdir(parents=True)
    prefs.write_text(json.dumps({"profile": {"exited_cleanly": False, "exit_type": "Crashed"}, "other": 1}))
    run_script(tmp_path, panel_server, wayland=True)
    saved = json.loads(prefs.read_text())
    assert saved["profile"] == {"exited_cleanly": True, "exit_type": "Normal"} and saved["other"] == 1


def test_with_no_panel_answering_it_waits_and_then_opens_anyway(tmp_path):
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # nothing listens here once it is closed
    args = run_script(tmp_path, port, wayland=False, wait_s=2)
    assert f"--app=http://127.0.0.1:{port}/" in args  # the page then says it is connecting


def test_it_opens_the_browser_only_once_the_panel_answers(tmp_path):
    import socket
    import time
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    up_at: list[float] = []

    def start_late():
        time.sleep(1.5)  # the station comes up after the desktop
        server = http.server.HTTPServer(("127.0.0.1", port), Panel)
        up_at.append(time.time())
        threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=start_late, daemon=True).start()
    run_script(tmp_path, port, wayland=False, wait_s=20)
    opened_at = (tmp_path / "chromium-called").stat().st_mtime
    assert up_at and opened_at >= up_at[0]
