"""The Emergency Coordinator's passcode (contract 1.8): masked before the engine sees a direct
message, checked off the event loop, locked out after five wrong tries from one node, and set
with `meshcorenet ares-passcode` as a hash only its owner can read."""

from __future__ import annotations

import asyncio
import stat

import pytest
from test_cli import setup

from meshcore_net import cli
from meshcore_net.aresgate import ARES_SECRET_FILE, MASK, Gate, check_passcode, split
from meshcore_net.engine import DirectMessage
from meshcore_net.panelauth import Lockout, PinError, Secret, SecretFile, write_secret

PASS = "flood-2026"
EC = "e1488e01aabb"


def run(coro):
    return asyncio.run(coro)


async def inline(f, *a):  # the station runs it in an executor; here, the same call inline
    return f(*a)


def gate(tmp_path, passcode: str | None = PASS, **lockout) -> Gate:
    if passcode is not None:
        write_secret(tmp_path, Secret.new(passcode, 0), ARES_SECRET_FILE)
    return Gate(tmp_path, Lockout(clock=lambda: 1000.0, **lockout) if lockout else None)


@pytest.mark.parametrize("text, masked, passcode", [
    (f"!net activate {PASS} emergency KJ5HST 90 Flooding", f"!net activate {MASK} emergency KJ5HST 90 Flooding", PASS),
    (f"!NET Activate {PASS} exercise KJ5HST", f"!NET activate {MASK} exercise KJ5HST", PASS),
    (f"!net ncs {PASS} N5VYS", f"!net ncs {MASK} N5VYS", PASS),
    (f"!net close {PASS}", f"!net close {MASK}", PASS),
    ("!net close", "!net close", None),          # the net control's close: no passcode
    ("!net extend 15", "!net extend 15", None),
    ("hello there", "hello there", None),
])
def test_the_passcode_is_the_word_after_the_command_and_is_masked(text, masked, passcode):
    assert split(text) == (masked, passcode)


def test_a_passcode_is_one_word_of_8_to_64_characters():
    assert check_passcode("  flood-2026 ") == "flood-2026"
    for bad in ("short", "has a space", "x" * 65, "tab\there1"):
        with pytest.raises(PinError):
            check_passcode(bad)


def test_the_verdicts_and_the_text_never_keeps_the_passcode(tmp_path):
    g = gate(tmp_path)
    right = run(g.check(DirectMessage(EC, f"!net activate {PASS} emergency KJ5HST"), inline))
    wrong = run(g.check(DirectMessage(EC, "!net activate nope-nope-nope emergency KJ5HST"), inline))
    plain = DirectMessage(EC, "!net extend 15")
    assert (right.passcode, wrong.passcode) == ("ok", "wrong")
    assert PASS not in right.text and "nope" not in wrong.text and MASK in right.text
    assert run(g.check(plain, inline)) is plain
    assert run(gate(tmp_path / "none", passcode=None).check(
        DirectMessage(EC, f"!net activate {PASS} emergency KJ5HST"), inline)).passcode == "unset"


def test_five_wrong_tries_from_one_node_lock_it_out_and_the_right_one_then_waits(tmp_path):
    g = gate(tmp_path, tries=5, lock_s=900)
    for _ in range(5):
        assert run(g.check(DirectMessage(EC, "!net close wrong-wrong"), inline)).passcode == "wrong"
    locked = run(g.check(DirectMessage(EC, f"!net close {PASS}"), inline))
    assert (locked.passcode, locked.wait_s) == ("locked", 901)
    other = run(g.check(DirectMessage("0a0b0c0d0e0f", f"!net close {PASS}"), inline))
    assert other.passcode == "ok"  # another node is not locked out


def test_ares_passcode_keeps_a_hash_for_the_owner_only_and_refuses_a_bad_one(tmp_path, monkeypatch, capsys):
    setup(tmp_path)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    answers = iter([PASS, PASS])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    assert cli.main(["--home", str(tmp_path), "ares-passcode"]) == 0
    path = tmp_path / ARES_SECRET_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and PASS not in path.read_text()
    assert SecretFile(path).get().matches(PASS)
    assert "!net activate <passcode> emergency" in capsys.readouterr().out
    answers = iter(["two words!", "two words!"])
    assert cli.main(["--home", str(tmp_path), "ares-passcode"]) == 2
    assert SecretFile(path).get().matches(PASS)  # unchanged


def test_the_running_station_masks_the_passcode_before_the_engine_and_every_log_line(tmp_path, caplog):
    from test_station import Clock, make, stop, until

    async def t():
        write_secret(tmp_path, Secret.new(PASS, 0), ARES_SECRET_FILE)
        st = make(tmp_path, Clock())
        seen: list[DirectMessage] = []
        handle = st.handle
        st.handle = lambda inp, at: (seen.append(inp) if isinstance(inp, DirectMessage) else None, handle(inp, at))
        tasks = await st.start()
        st.put(DirectMessage(EC, f"!net activate {PASS} emergency KJ5HST 30 Flooding", at=0))
        await until(lambda: seen)
        await until(lambda: st.queue.empty())
        await stop(tasks)
        return seen

    with caplog.at_level("DEBUG"):
        seen = asyncio.run(t())
    assert [(d.text, d.passcode) for d in seen] == [(f"!net activate {MASK} emergency KJ5HST 30 Flooding", "ok")]
    assert PASS not in caplog.text
