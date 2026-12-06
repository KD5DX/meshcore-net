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


def run_script(tmp_path, port: int, *, wayland: bool, wait_s: int = 5, fullscreen: bool | None = None,
               already_open: bool = False, args: tuple[str, ...] = ()) -> list[str]:
    """Install for ``port``, then run the script with a stand-in chromium; return its arguments
    (none if it did not open one). ``already_open``: stand-in pgrep and pkill, as if the panel's
    browser ran until pkill."""
    setup(tmp_path)
    path = tmp_path / "config.toml"
    text = path.read_text().replace("port = 8765", f"port = {port}")
    if fullscreen is not None:
        text = text.replace("fullscreen = true", f"fullscreen = {'true' if fullscreen else 'false'}")
    path.write_text(text)
    assert cli.main(["--home", str(tmp_path), "install-panel"]) == 0
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    called = tmp_path / "chromium-called"
    called.unlink(missing_ok=True)
    fake = bin_dir / "chromium"
    fake.write_text(f"#!/bin/sh\nfor a in \"$@\"; do echo \"$a\"; done > {called}\n")
    fake.chmod(0o755)
    if already_open:
        running = tmp_path / "running"
        running.write_text("yes")
        (bin_dir / "pgrep").write_text(f"#!/bin/sh\n[ -e {running} ]\n")
        (bin_dir / "pkill").write_text(f"#!/bin/sh\necho \"$@\" > {tmp_path / 'pkill-called'}\nrm -f {running}\n")
        for name in ("pgrep", "pkill"):
            (bin_dir / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin", WAIT_ENV: str(wait_s)}
    env.pop("WAYLAND_DISPLAY", None)
    if wayland:
        env["WAYLAND_DISPLAY"] = "wayland-0"
    done = subprocess.run([str(tmp_path / SCRIPT_NAME), *args], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return called.read_text().splitlines() if called.exists() else []


def test_on_wayland_it_opens_the_panel_in_its_own_profile_on_wayland(tmp_path, panel_server):
    args = run_script(tmp_path, panel_server, wayland=True)
    assert f"--app=http://127.0.0.1:{panel_server}/?screen=1&full=1" in args  # this screen, full screen
    assert f"--user-data-dir={profile_path()}" in args
    assert args[0] == "--ozone-platform=wayland" and "--enable-wayland-ime" not in args
    # A window: the page makes itself full screen, so it can leave it again (the corner button, the keyboard)
    assert "--hide-crash-restore-bubble" in args and "--start-maximized" in args and "--start-fullscreen" not in args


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
    assert f"--app=http://127.0.0.1:{port}/?screen=1&full=1" in args  # the page then says it is connecting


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



# ---- full screen, one window, the menu, opening it again ---------------------------------------

def test_with_fullscreen_off_the_page_is_not_asked_to_fill_the_screen(tmp_path, panel_server):
    args = run_script(tmp_path, panel_server, wayland=True, fullscreen=False)
    assert f"--app=http://127.0.0.1:{panel_server}/?screen=1" in args and "--start-maximized" in args


def test_it_never_opens_a_second_window_but_replaces_the_open_one_when_asked(tmp_path, panel_server):
    assert run_script(tmp_path, panel_server, wayland=True, already_open=True) == []
    assert not (tmp_path / "pkill-called").exists()
    args = run_script(tmp_path, panel_server, wayland=True, already_open=True, args=("--replace",))
    assert "--start-maximized" in args
    assert (tmp_path / "pkill-called").read_text().split() == ["-f", "--", f"--user-data-dir={profile_path()}"]


def test_it_puts_the_panel_in_the_menu_and_says_when_the_launcher_changed(tmp_path):
    from meshcore_net import panelscreen
    setup(tmp_path)
    _, _, menu, changed = panelscreen.install(tmp_path, 8765)
    assert changed and menu.exists() and f"Exec={tmp_path / SCRIPT_NAME}\n" in menu.read_text()
    assert "Categories=Utility;" in menu.read_text() and "Autostart" not in menu.read_text()
    assert panelscreen.install(tmp_path, 8765)[3] is False  # the same again: unchanged
    assert panelscreen.install(tmp_path, 8765, fullscreen=False)[3] is True
    assert menu in panelscreen.remove(tmp_path) and not menu.exists()


def test_the_upgrader_opens_it_again_only_if_it_is_open_and_its_launcher_changed(tmp_path, monkeypatch, capsys):
    from meshcore_net import panelscreen
    setup(tmp_path)
    opened = []
    monkeypatch.setattr(panelscreen, "open_window", lambda home: opened.append(home))
    monkeypatch.setattr(panelscreen, "is_open", lambda profile=None: False)
    assert cli.main(["--home", str(tmp_path), "install-panel", "--open-if-changed"]) == 0
    assert opened == []  # closed by the operator: it stays closed
    path = tmp_path / "config.toml"
    path.write_text(path.read_text().replace("fullscreen = true", "fullscreen = false"))
    monkeypatch.setattr(panelscreen, "is_open", lambda profile=None: True)
    assert cli.main(["--home", str(tmp_path), "install-panel", "--open-if-changed"]) == 0
    assert opened == [tmp_path]  # open, and its launcher changed: opened again with the new one
    assert cli.main(["--home", str(tmp_path), "install-panel", "--open-if-changed"]) == 0
    assert opened == [tmp_path]  # unchanged: left alone
    assert cli.main(["--home", str(tmp_path), "install-panel", "--open"]) == 0
    assert opened == [tmp_path, tmp_path]


def test_opening_from_a_service_goes_through_the_users_session(tmp_path, monkeypatch):
    """The upgrader is a oneshot system service: systemd ends what it leaves running, so the
    window is started in the user's own session (systemd-run --user), on their Wayland display."""
    from meshcore_net import panelscreen
    runtime = tmp_path / "run"
    (runtime / "systemd").mkdir(parents=True)
    (runtime / "wayland-0").touch()
    (runtime / "wayland-0.lock").touch()
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setattr(panelscreen.shutil, "which", lambda name: f"/usr/bin/{name}")
    ran = []
    monkeypatch.setattr(panelscreen.subprocess, "run", lambda command, **kw: ran.append(command))
    command = panelscreen.open_window(tmp_path)
    assert ran == [command]
    assert command[:4] == ["systemd-run", "--user", "--collect", "--quiet"]
    assert f"--setenv=XDG_RUNTIME_DIR={runtime}" in command and "--setenv=WAYLAND_DISPLAY=wayland-0" in command
    assert command[-2:] == [str(tmp_path / SCRIPT_NAME), "--replace"]


def test_the_fullscreen_setting_is_read_and_written_and_a_bad_one_says_why():
    from meshcore_net.localconfig import PanelSettings, render
    from meshcore_net.radio import RadioSettings
    assert PanelSettings.parse({}).fullscreen is True
    assert PanelSettings.parse({"fullscreen": False}).fullscreen is False
    bad = PanelSettings.parse({"enabled": True, "fullscreen": "yes"})
    assert bad.problem == "fullscreen = 'yes' is not true or false" and not bad.on
    text = render("kd5dx-1", "https://mcarc.org", RadioSettings(transport="usb"), "",
                  PanelSettings(enabled=True, fullscreen=False))
    assert "fullscreen = false" in text


def test_the_policy_lets_only_the_panels_address_go_full_screen_and_needs_root(tmp_path, monkeypatch, capsys):
    from meshcore_net import panelscreen
    setup(tmp_path)
    assert json.loads(panelscreen.policy_text(8765)) == {"AutomaticFullscreenAllowedForUrls": ["http://127.0.0.1:8765"]}
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    assert cli.main(["--home", str(tmp_path), "install-panel", "--policy"]) == 1
    assert "sudo" in capsys.readouterr().err
    policies = tmp_path / "policies"
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(panelscreen, "POLICY_DIR", policies)
    monkeypatch.setattr(panelscreen.install_policy, "__defaults__", (policies,))
    monkeypatch.setattr(panelscreen.remove_policy, "__defaults__", (policies,))
    assert cli.main(["--home", str(tmp_path), "install-panel", "--policy"]) == 0
    written = policies / panelscreen.POLICY_NAME
    assert json.loads(written.read_text())["AutomaticFullscreenAllowedForUrls"] == ["http://127.0.0.1:8765"]
    assert cli.main(["--home", str(tmp_path), "install-panel", "--policy", "--remove"]) == 0
    assert not written.exists()
