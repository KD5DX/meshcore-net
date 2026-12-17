"""The Wi-Fi watchdog: when it restarts the Wi-Fi, when it restarts the computer, when it never
does, and what it says. ``decide`` has no clock and runs no commands; ``Host`` is tested with a
fake ``run``, and the loop with a fake host."""

import json
from pathlib import Path

import pytest

from meshcore_net import wifiwatch
from meshcore_net.wifiwatch import (BOUNCE_AFTER_MS, BOUNCE_EVERY_MS, REBOOT_AFTER_MS, REBOOT_SPACING_MS, Host,
                                    Seen, after, decide, describe, load, save, watch)

T0 = 1_797_500_000_000  # 2026-12-17, a Thursday afternoon
MIN = 60_000
GW = "192.168.86.1"


def status(now: int, *, net: dict | None = None, opens_in: int | None = None, age: int = 30_000) -> dict:
    nxt = {"title": "MCARC MeshCore Net", "opens_at": now + opens_in} if opens_in is not None else None
    return {"updated_at": now - age, "net": net, "next": nxt, "radio": {"connected": True}}


FRESH = object()  # a status.json the station wrote 30 seconds ago


def seen(now: int, router: bool = False, *, gateway: str | None = GW, wifi_on: bool | None = True,
         st=FRESH) -> Seen:
    return Seen(now=now, router=router, gateway=gateway, wifi_on=wifi_on, status=status(now) if st is FRESH else st)


def misses(state: dict, start: int, end: int, every: int = 30_000, **kw) -> tuple[dict, list[tuple[int, str]], list]:
    """Checks every 30 seconds from ``start`` to ``end`` (inclusive) with the router silent. Each
    action succeeds. Returns the state, the actions as (minutes after T0, kind), and every log."""
    acts, logs = [], []
    t = start
    while t <= end:
        state, said, act = decide(state, seen(t, **kw))
        logs += said
        if act is not None:
            acts.append(((t - T0) / MIN, act.kind))
            state, more = after(state, act, ok=True)
            logs += more
        t += every
    return state, acts, logs


def texts(logs) -> list[str]:
    return [text for _level, text in logs]


def test_a_router_that_answers_needs_nothing():
    state, logs, act = decide({}, seen(T0, router=True))
    assert act is None and logs == [] and state.get("failing_since") is None


def test_the_first_miss_is_said_once_and_nothing_is_done_before_3_minutes():
    state, acts, logs = misses({}, T0, T0 + BOUNCE_AFTER_MS - 30_000)
    assert acts == []
    assert len(logs) == 1 and logs[0][0] == "warning"
    assert GW in logs[0][1] and "3 minutes" in logs[0][1] and "15" in logs[0][1]
    assert state["failing_since"] == T0


def test_the_wifi_is_restarted_after_3_minutes_and_again_every_5_while_the_router_stays_silent():
    _, acts, _ = misses({}, T0, T0 + REBOOT_AFTER_MS - 30_000)
    assert BOUNCE_AFTER_MS == 3 * MIN and BOUNCE_EVERY_MS == 5 * MIN
    assert acts == [(3.0, "bounce"), (8.0, "bounce"), (13.0, "bounce")]


def test_after_15_minutes_the_computer_restarts_when_no_net_is_near():
    state, acts, logs = misses({}, T0, T0 + REBOOT_AFTER_MS)
    assert acts[-1] == (15.0, "reboot")
    assert state["rebooted_at"] == T0 + REBOOT_AFTER_MS
    assert any("restarting the computer" in t and "15 minutes" in t for t in texts(logs))


def test_no_restart_while_a_net_is_open_though_the_wifi_is_still_restarted():
    net = {"id": "netbot-1-1797500000000"}
    state, acts, logs = misses({}, T0, T0 + 24 * MIN, st=status(T0 + 24 * MIN, net=net))
    assert "reboot" not in [k for _, k in acts]
    assert acts == [(3.0, "bounce"), (8.0, "bounce"), (13.0, "bounce"), (18.0, "bounce"), (23.0, "bounce")]
    held = [t for t in texts(logs) if "not restarting" in t]
    assert held == ["not restarting the computer: a net is open"]  # said once, not every 30 seconds
    # The net closes: the next check restarts it.
    state, _, act = decide(state, seen(T0 + 24 * MIN + 30_000))
    assert act is not None and act.kind == "reboot"


def test_no_restart_when_a_net_opens_within_30_minutes():
    now = T0 + REBOOT_AFTER_MS
    state, _, _ = misses({}, T0, now - 30_000)
    _, logs, act = decide(state, seen(now, st=status(now, opens_in=29 * MIN)))
    assert act is None or act.kind != "reboot"
    assert "not restarting the computer: MCARC MeshCore Net opens within 30 minutes" in texts(logs)
    _, _, act = decide(state, seen(now, st=status(now, opens_in=31 * MIN)))
    assert act is not None and act.kind == "reboot"


def test_a_stopped_station_holds_nothing_back_even_with_a_net_in_its_last_status():
    now = T0 + REBOOT_AFTER_MS
    state, _, _ = misses({}, T0, now - 30_000)
    stale = status(now, net={"id": "x"}, age=10 * MIN)
    _, _, act = decide(state, seen(now, st=stale))
    assert act is not None and act.kind == "reboot"
    _, _, act = decide(state, seen(now, st=None))
    assert act is not None and act.kind == "reboot"
    stopped = dict(status(now, net={"id": "x"}), stopped_at=now - 60_000)  # fresh, but it said it stopped
    _, _, act = decide(state, seen(now, st=stopped))
    assert act is not None and act.kind == "reboot"


def test_at_most_one_restart_in_6_hours_so_a_router_that_is_down_itself_is_no_loop():
    now = T0 + REBOOT_AFTER_MS
    state, _, _ = misses({"rebooted_at": now - REBOOT_SPACING_MS + 1}, T0, now - 30_000)
    _, logs, act = decide(state, seen(now))
    assert act is None or act.kind != "reboot"
    assert any("not restarting the computer" in t and "6 hours" in t for t in texts(logs))
    state["rebooted_at"] = now - REBOOT_SPACING_MS
    _, _, act = decide(state, seen(now))
    assert act is not None and act.kind == "reboot"
    state["rebooted_at"] = now - 5 * 3600_000  # 5 hours ago: still too soon
    _, _, act = decide(state, seen(now))
    assert act is None or act.kind != "reboot"


def test_when_the_router_answers_again_the_outage_is_said_and_kept():
    state, _, _ = misses({}, T0, T0 + REBOOT_AFTER_MS)  # bounces at 3, 8, 13, then the restart at 15
    state, logs, act = decide(state, seen(T0 + 17 * MIN, router=True))
    assert act is None
    assert texts(logs) == ["the router answers again after 17 minutes; the Wi-Fi was restarted 3 times, "
                           "and the computer once"]
    assert state["last"] == {"from": T0, "to": T0 + 17 * MIN, "bounces": 3, "rebooted": True}
    assert state.get("failing_since") is None and state.get("bounces", 0) == 0
    # The next outage starts afresh.
    _, acts, _ = misses(state, T0 + 20 * MIN, T0 + 23 * MIN + 30_000)
    assert acts == [(23.0, "bounce")]


def test_a_restart_before_this_outage_is_not_counted_in_it():
    state, _, _ = misses({"rebooted_at": T0 - 2 * 3600_000}, T0, T0 + 4 * MIN)
    state, logs, _ = decide(state, seen(T0 + 5 * MIN, router=True))
    assert texts(logs) == ["the router answers again after 5 minutes; the Wi-Fi was restarted once"]
    assert state["last"]["rebooted"] is False


def test_a_short_miss_is_said_when_it_ends_with_nothing_done():
    state, _, _ = misses({}, T0, T0 + MIN)
    state, logs, _ = decide(state, seen(T0 + 90_000, router=True))
    assert texts(logs) == ["the router answers again after 1 minute"]
    assert state["last"] == {"from": T0, "to": T0 + 90_000, "bounces": 0, "rebooted": False}


def test_a_wifi_someone_switched_off_is_left_off_until_it_is_on_again():
    state, acts, logs = misses({}, T0, T0 + 20 * MIN, wifi_on=False, gateway=None)
    assert acts == []
    assert texts(logs) == ["the Wi-Fi is switched off, so the watchdog leaves it alone until it is switched on"]
    state, logs, act = decide(state, seen(T0 + 21 * MIN))
    assert act is None
    assert "the Wi-Fi is on again: watching the router" in texts(logs)
    _, acts, _ = misses(state, T0 + 21 * MIN + 30_000, T0 + 24 * MIN)
    assert acts == [(24.0, "bounce")]  # counted from when it was switched on


def test_a_restart_that_left_the_wifi_off_turns_it_on_again_rather_than_standing_down():
    state, _, _ = misses({}, T0, T0 + BOUNCE_AFTER_MS - 30_000)
    state, _, act = decide(state, seen(T0 + BOUNCE_AFTER_MS))
    assert act.kind == "bounce"
    state, logs = after(state, act, ok=False)
    assert state["left_off"] is True and any(level == "error" for level, _ in logs)
    state, logs, act = decide(state, seen(T0 + BOUNCE_AFTER_MS + 30_000, wifi_on=False))
    assert act is not None and act.kind == "wifi_on"
    assert "switched off" not in " ".join(texts(logs))
    state, _ = after(state, act, ok=True)
    assert state["left_off"] is False


def test_no_default_route_counts_as_a_silent_router():
    _, logs, _ = decide({}, seen(T0, gateway=None))
    assert "no default route" in logs[0][1]


def test_a_failed_restart_of_the_computer_is_said_and_not_retried_every_30_seconds():
    state, _, _ = misses({}, T0, T0 + REBOOT_AFTER_MS - 30_000)
    state, _, act = decide(state, seen(T0 + REBOOT_AFTER_MS))
    state, logs = after(state, act, ok=False)
    assert any(level == "error" and "could not restart the computer" in t for level, t in logs)
    _, _, act = decide(state, seen(T0 + REBOOT_AFTER_MS + 30_000))
    assert act is None or act.kind != "reboot"


def test_the_state_outlives_a_restart_so_the_outage_spans_it(tmp_path):
    state, _, _ = misses({}, T0, T0 + REBOOT_AFTER_MS)
    save(tmp_path, state)
    state = load(tmp_path)  # the computer came back
    state, logs, _ = decide(state, seen(T0 + 17 * MIN, router=True))
    assert state["last"]["rebooted"] is True and state["last"]["from"] == T0
    assert load(tmp_path / "missing") == {}
    (tmp_path / wifiwatch.STATE_FILE).write_text("{not json", encoding="utf-8")
    assert load(tmp_path) == {}


def test_describe_says_the_last_outage(tmp_path):
    assert describe(tmp_path) is None
    save(tmp_path, {"last": {"from": T0, "to": T0 + 17 * MIN, "bounces": 3, "rebooted": True}})
    text = describe(tmp_path)
    assert text.startswith("last out ") and "for 17 minutes" in text
    assert "Wi-Fi restarted 3 times" in text and "computer restarted" in text


# --- Host: the commands -----------------------------------------------------------------------------------

ROUTE = """Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT
wlan0\t00000000\t0156A8C0\t0003\t0\t0\t600\t00000000\t0\t0\t0
wlan0\t0056A8C0\t00000000\t0001\t0\t0\t600\t00FFFFFF\t0\t0\t0
"""


class Ran:
    def __init__(self, answers: dict[str, tuple[int, str]] | None = None):
        self.calls: list[list[str]] = []
        self.answers = answers or {}

    def __call__(self, cmd, **kw):
        self.calls.append(list(cmd))
        code, out = self.answers.get(" ".join(cmd), (0, ""))
        return type("P", (), {"returncode": code, "stdout": out, "stderr": ""})()


def host(tmp_path: Path, ran: Ran, **kw) -> Host:
    route = tmp_path / "route"
    route.write_text(kw.pop("route", ROUTE), encoding="utf-8")
    return Host(run=ran, sleep=lambda s: None, route_file=route, **kw)


def test_the_gateway_is_read_from_the_default_route_lowest_metric_first(tmp_path):
    assert host(tmp_path, Ran()).gateway() == GW
    two = ROUTE + "eth0\t00000000\t0A56A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
    assert host(tmp_path, Ran(), route=two).gateway() == "192.168.86.10"
    none = ROUTE.splitlines()[0] + "\nwlan0\t0056A8C0\t00000000\t0001\t0\t0\t600\t00FFFFFF\t0\t0\t0\n"
    assert host(tmp_path, Ran(), route=none).gateway() is None
    down = ROUTE.splitlines()[0] + "\nwlan0\t00000000\t0156A8C0\t0002\t0\t0\t600\t00000000\t0\t0\t0\n"
    assert host(tmp_path, Ran(), route=down).gateway() is None  # a gateway route that is not up


def test_the_router_is_pinged_and_the_wifi_read_without_sudo(tmp_path):
    ran = Ran({f"ping -n -q -c 3 -W 2 {GW}": (1, ""), "nmcli -t radio wifi": (0, "enabled\n")})
    h = host(tmp_path, ran)
    assert h.ping(GW) is False and h.wifi_on() is True
    assert ran.calls == [["ping", "-n", "-q", "-c", "3", "-W", "2", GW], ["nmcli", "-t", "radio", "wifi"]]
    assert host(tmp_path, Ran({"nmcli -t radio wifi": (0, "disabled\n")})).wifi_on() is False
    assert host(tmp_path, Ran({"nmcli -t radio wifi": (8, "")})).wifi_on() is None


def test_a_wifi_restart_is_off_then_on_through_sudo_and_checks_it_came_on(tmp_path):
    ran = Ran({"nmcli -t radio wifi": (0, "enabled\n")})
    slept: list[float] = []
    h = host(tmp_path, ran)
    h.sleep = slept.append
    assert h.bounce() is True
    assert slept == [5]  # off, 5 seconds, on
    assert ran.calls == [["sudo", "-n", "nmcli", "radio", "wifi", "off"],
                         ["sudo", "-n", "nmcli", "radio", "wifi", "on"],
                         ["nmcli", "-t", "radio", "wifi"]]
    stuck = Ran({"nmcli -t radio wifi": (0, "disabled\n")})
    assert host(tmp_path, stuck).bounce() is False
    assert stuck.calls.count(["sudo", "-n", "nmcli", "radio", "wifi", "on"]) == 3


def test_a_restart_of_the_computer_goes_through_sudo(tmp_path):
    ran = Ran()
    assert host(tmp_path, ran).reboot() is True
    assert ran.calls == [["sudo", "-n", "systemctl", "reboot"]]
    assert host(tmp_path, Ran({"sudo -n systemctl reboot": (1, "")})).reboot() is False


def test_a_dry_run_changes_nothing(tmp_path, caplog):
    caplog.set_level("INFO")
    ran = Ran()
    h = host(tmp_path, ran, dry_run=True)
    assert h.bounce() is True and h.turn_on() is True and h.reboot() is True
    assert ran.calls == []
    assert sum("dry run" in r.getMessage() for r in caplog.records) == 3


# --- the loop ---------------------------------------------------------------------------------------------

class FakeHost:
    def __init__(self, answers: list[bool]):
        self.answers = list(answers)
        self.did: list[str] = []
        self.home: Path | None = None
        self.state_at_reboot: dict | None = None

    def gateway(self):
        return GW

    def ping(self, gw):
        return self.answers.pop(0) if self.answers else True

    def wifi_on(self):
        return True

    def bounce(self):
        self.did.append("bounce")
        return True

    def turn_on(self):
        self.did.append("wifi_on")
        return True

    def reboot(self):
        self.did.append("reboot")
        self.state_at_reboot = load(self.home)
        return True


def test_the_loop_checks_every_30_seconds_acts_and_saves_before_a_restart(tmp_path):
    clock = {"t": T0}

    def sleep(s):
        clock["t"] += int(s * 1000)

    fake = FakeHost([False] * 31 + [True])
    fake.home = tmp_path
    (tmp_path / "status.json").write_text(json.dumps(status(T0)), encoding="utf-8")
    watch(tmp_path, fake, now=lambda: clock["t"], sleep=sleep, checks=33)
    assert fake.did == ["bounce", "bounce", "bounce", "reboot"]
    assert fake.state_at_reboot["rebooted_at"] == T0 + REBOOT_AFTER_MS  # on disk before the restart
    assert load(tmp_path)["last"]["rebooted"] is True


# --- install ----------------------------------------------------------------------------------------------

def test_the_unit_runs_the_watchdog_as_the_station_account(tmp_path):
    text = wifiwatch.unit_text(station="netbot-1", user="kj5hst", home=Path("/home/kj5hst/.config/meshcorenet"),
                               bin_dir="/home/kj5hst/.local/bin")
    assert "User=kj5hst" in text and "Restart=always" in text and "WantedBy=multi-user.target" in text
    assert ("ExecStart=/home/kj5hst/.local/bin/meshcorenet --home /home/kj5hst/.config/meshcorenet wifi-watchdog"
            in text)


def test_the_sudo_rule_allows_exactly_wifi_off_wifi_on_and_a_restart():
    rule = wifiwatch.SUDOERS.format(user="kj5hst")
    allowed = sorted(c.strip() for c in rule.split("NOPASSWD:", 1)[1].split(","))
    assert allowed == sorted(["/usr/bin/nmcli radio wifi off", "/usr/bin/nmcli radio wifi on",
                              "/bin/nmcli radio wifi off", "/bin/nmcli radio wifi on",
                              "/usr/bin/systemctl reboot", "/bin/systemctl reboot"])
    assert rule.startswith("kj5hst ALL=(root) NOPASSWD: ") and rule.endswith("\n")


def test_install_writes_the_unit_and_a_checked_sudo_rule_then_starts_it(tmp_path, monkeypatch):
    monkeypatch.setattr(wifiwatch, "UNITS_DIR", tmp_path)
    monkeypatch.setattr(wifiwatch, "SUDOERS_PATH", tmp_path / "sudoers")
    ran = Ran()
    commands = wifiwatch.install("UNIT", "kj5hst", run=ran)
    assert (tmp_path / wifiwatch.UNIT_NAME).read_text() == "UNIT"
    assert (tmp_path / "sudoers").read_text() == wifiwatch.SUDOERS.format(user="kj5hst")
    assert oct((tmp_path / "sudoers").stat().st_mode & 0o777) == "0o440"
    assert ran.calls[0][:2] == ["visudo", "-cf"]
    assert commands == [["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", wifiwatch.UNIT_NAME]]
    assert ran.calls[1:] == commands
    assert wifiwatch.is_installed()
    wifiwatch.remove(run=ran)
    assert not (tmp_path / wifiwatch.UNIT_NAME).exists() and not (tmp_path / "sudoers").exists()


def test_install_keeps_no_sudo_rule_that_visudo_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(wifiwatch, "UNITS_DIR", tmp_path)
    monkeypatch.setattr(wifiwatch, "SUDOERS_PATH", tmp_path / "sudoers")

    def refuse(cmd, **kw):
        if cmd[0] == "visudo":
            raise wifiwatch.subprocess.CalledProcessError(1, cmd)
        return Ran()(cmd)

    with pytest.raises(wifiwatch.subprocess.CalledProcessError):
        wifiwatch.install("UNIT", "kj5hst", run=refuse)
    assert not (tmp_path / "sudoers").exists() and not (tmp_path / "sudoers.tmp").exists()
