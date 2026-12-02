"""The panel's PIN, cookie and lockout, on their own: no server, no station."""

from __future__ import annotations

import json
import stat

import pytest

from meshcore_net.panelauth import (LOCK_S, SECRET_FILE, SESSION_S, Lockout, PinError, Secret, SecretFile, check_pin,
                                    write_secret)

NOW_MS = 1_796_173_200_000
NOW = NOW_MS / 1000


def test_the_pin_is_kept_only_as_a_hash_and_checks_out():
    secret = Secret.new("4821", NOW_MS)
    assert secret.matches("4821") and secret.matches(" 4821 ")
    assert not secret.matches("4822") and not secret.matches("") and not secret.matches(None)
    assert "4821" not in json.dumps(secret.to_json())
    assert Secret.from_json(json.loads(json.dumps(secret.to_json()))) == secret


@pytest.mark.parametrize("pin, words", [("123", "4 to 64"), ("x" * 65, "4 to 64"), ("12\n34", "control"),
                                        (1234, "text")])
def test_a_pin_that_will_not_do_says_why(pin, words):
    with pytest.raises(PinError, match=words):
        check_pin(pin)


def test_a_cookie_signs_in_until_it_expires_and_cannot_be_forged_or_stretched():
    secret = Secret.new("4821", NOW_MS)
    cookie = secret.cookie(NOW)
    assert secret.signed_in(cookie, NOW) and secret.signed_in(cookie, NOW + SESSION_S - 1)
    assert not secret.signed_in(cookie, NOW + SESSION_S)  # 90 days later
    expires, _, mac = cookie.partition(".")
    assert not secret.signed_in(f"{int(expires) + 86400}.{mac}", NOW)  # stretched by a day
    assert not secret.signed_in(f"{expires}.{'0' * 64}", NOW)
    for junk in (None, "", "abc", ".", f"{expires}.", "-1.abc"):
        assert not secret.signed_in(junk, NOW)


def test_a_new_pin_signs_every_device_out():
    old = Secret.new("4821", NOW_MS)
    cookie = old.cookie(NOW)
    assert not Secret.new("4821", NOW_MS).signed_in(cookie, NOW)  # even the same PIN: a new key


def test_the_secret_file_is_for_its_owner_only_and_is_read_again_when_it_changes(tmp_path):
    first = Secret.new("4821", NOW_MS)
    path = write_secret(tmp_path, first)
    assert path == tmp_path / SECRET_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    file = SecretFile(path)
    assert file.get() == first
    cookie = first.cookie(NOW)
    write_secret(tmp_path, Secret.new("9157", NOW_MS))  # meshcorenet panel-pin, while the station runs
    assert file.get() != first and not file.get().signed_in(cookie, NOW)
    assert not list(tmp_path.glob("*.tmp"))


def test_no_secret_file_means_no_pin_and_a_broken_one_lets_nobody_in(tmp_path):
    file = SecretFile(tmp_path / SECRET_FILE)
    assert file.get() is None and file.problem is None
    (tmp_path / SECRET_FILE).write_text("{not json")
    assert file.get() is None and "panel-pin" in file.problem


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_five_wrong_pins_lock_that_address_out_for_five_minutes():
    clock = Clock()
    lock = Lockout(clock)
    for _ in range(4):
        lock.failed("192.168.86.30")
    assert lock.wait("192.168.86.30") == 0
    lock.failed("192.168.86.30")
    assert lock.wait("192.168.86.30") == LOCK_S
    assert lock.wait("192.168.86.31") == 0  # another device is not held up
    clock.t += LOCK_S
    assert lock.wait("192.168.86.30") == 0


def test_wrong_pins_spread_over_five_minutes_do_not_add_up_and_a_right_one_clears_them():
    clock = Clock()
    lock = Lockout(clock)
    for _ in range(4):
        lock.failed("phone")
    clock.t += LOCK_S + 1
    lock.failed("phone")
    assert lock.wait("phone") == 0
    for _ in range(3):
        lock.failed("phone")
    lock.succeeded("phone")
    lock.failed("phone")
    assert lock.wait("phone") == 0


def test_twenty_wrong_pins_from_many_addresses_lock_everyone_out():
    clock = Clock()
    lock = Lockout(clock)
    for i in range(20):
        lock.failed(f"2001:db8::{i}")  # a device that changes its address every try
    assert lock.wait("2001:db8::99") == LOCK_S
    clock.t += LOCK_S
    assert lock.wait("2001:db8::99") == 0
