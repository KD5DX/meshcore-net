import copy
import json
import re
from pathlib import Path

import pytest

from meshcore_net.netconfig import ConfigError, NetConfig, example_json

CONTRACT = (Path(__file__).resolve().parent.parent / "docs/contract/CONTRACT.md").read_text()


def contract_example() -> dict:
    """The ``GET /config`` example printed in CONTRACT.md."""
    block = re.search(r"### `GET /config`.*?```json\n(.*?)```", CONTRACT, re.S).group(1)
    return json.loads(block)


def test_parses_the_contract_example():
    cfg = NetConfig.parse(contract_example())
    assert cfg.channel == "#mcarc" and cfg.checkin_tag == "#MCARCNET"
    assert cfg.operators == ("KD5DX", "N0CALL")
    assert cfg.emergency_operators == ("N0CALL",)
    assert cfg.announcements.mode == "count" and cfg.announcements.count == 1
    assert cfg.announcements.every_minutes is None
    assert cfg.wording["emergency"].announce == "…"
    assert cfg.publish_messages is False and cfg.publish_all == ("drill", "emergency")
    assert cfg.announcements.emergency_every_minutes == 30
    (occ,) = cfg.occurrences
    assert (occ.opens_at, occ.closes_at, occ.until_local) == (1796693400000, 1796697000000, "8:30 PM")
    assert cfg.node_name == "KD5DX NetBot"
    assert cfg.station == "kd5dx-1"


def test_example_and_ordering():
    later = {"net_slug": "mesh-net", "title": "T", "date": "2026-12-14", "opens_at": 1797298200000,
             "closes_at": 1797301800000, "until_local": "8:30 PM"}
    sooner = dict(later, date="2026-12-07", opens_at=1796693400000, closes_at=1796697000000)
    cfg = NetConfig.parse(example_json([later, sooner], operators=["kd5dx", "kj5hst"]))
    assert [o.date for o in cfg.occurrences] == ["2026-12-07", "2026-12-14"]
    assert cfg.operators == ("KD5DX", "KJ5HST")


def test_the_emergency_list_is_upper_cased_and_optional_for_an_older_website():
    assert NetConfig.parse(example_json(emergency_operators=["kj5hst", "n5vys"])).emergency_operators == (
        "KJ5HST", "N5VYS")
    older = example_json()
    del older["emergency_operators"]
    assert NetConfig.parse(older).emergency_operators is None


def test_ares_nets_are_on_unless_the_website_turns_them_off_from_contract_1_6():
    assert NetConfig.parse(example_json()).ares is True  # a website older than 1.6 sends no field
    assert NetConfig.parse(example_json(ares=False)).ares is False
    assert NetConfig.parse(example_json(ares=True)).ares is True
    with pytest.raises(ConfigError, match=r"config\.ares: must be bool"):
        NetConfig.parse(example_json(ares="false"))


def test_the_station_id_is_optional_for_an_older_website():
    assert NetConfig.parse(example_json(station="kd5dx-2")).station == "kd5dx-2"
    assert NetConfig.parse(example_json()).station is None


def test_drill_and_emergency_publish_all_and_announce_from_contract_1_4():
    cfg = NetConfig.parse(example_json())
    assert cfg.publish_all == ("drill", "emergency")
    assert cfg.announcements.emergency_every_minutes == 30
    assert cfg.wording["emergency"].announce.startswith("EMERGENCY NET until {until}.")


def test_a_website_older_than_1_4_leaves_every_net_as_it_was():
    older = example_json()
    del older["publish_all"]
    del older["announcements"]["emergency_every_minutes"]
    del older["wording"]["emergency"]["announce"]
    cfg = NetConfig.parse(older)
    assert cfg.publish_all == ()
    assert cfg.announcements.emergency_every_minutes is None
    assert cfg.wording["emergency"].announce is None


@pytest.mark.parametrize("change, message", [
    ({"publish_all": ["drill", "picnic"]}, "config.publish_all: unknown net kind 'picnic'"),
    ({"publish_all": "drill"}, "config.publish_all: must be list"),
    ({"publish_all": ["drill", 7]}, "config.publish_all: must be a list of strings"),
])
def test_refuses_a_broken_publish_all(change, message):
    with pytest.raises(ConfigError, match=re.escape(message)):
        NetConfig.parse(example_json(**change))


@pytest.mark.parametrize("minutes, message", [
    (0, "config.announcements.emergency_every_minutes: must be at least 1"),
    ("30", "config.announcements.emergency_every_minutes: must be int"),
    (True, "config.announcements.emergency_every_minutes: must be int"),
])
def test_refuses_a_broken_emergency_cadence(minutes, message):
    body = example_json()
    body["announcements"] = dict(body["announcements"], emergency_every_minutes=minutes)
    with pytest.raises(ConfigError, match=re.escape(message)):
        NetConfig.parse(body)


def test_an_emergency_announcement_that_is_there_must_be_text():
    body = copy.deepcopy(example_json())
    body["wording"]["emergency"]["announce"] = 7
    with pytest.raises(ConfigError, match=re.escape("config.wording.emergency.announce: must be str")):
        NetConfig.parse(body)


def broken(path: str, value) -> dict:
    body = copy.deepcopy(contract_example())
    target = body
    keys = path.split(".")
    for k in keys[:-1]:
        target = target[int(k)] if k.isdigit() else target[k]
    last = int(keys[-1]) if keys[-1].isdigit() else keys[-1]
    if value is None:
        del target[last]
    else:
        target[last] = value
    return body


@pytest.mark.parametrize("path,value,message", [
    ("schema", 2, "config.schema: unsupported"),
    ("timezone", "Mars/Olympus", "config.timezone: unknown time zone"),
    ("announcements.mode", "sometimes", "config.announcements.mode"),
    ("announcements.count", True, "config.announcements.count: must be int"),
    ("wording.drill", None, "config.wording.drill: must be dict"),
    ("wording", [], "config.wording: must be dict"),
    ("occurrences.0", "x", "config.occurrences[0]: must be an object"),
    ("wording.open.announce", None, "config.wording.open.announce: must be str"),
    ("occurrences.0.closes_at", 1796693400000, "config.occurrences[0].closes_at: must be after opens_at"),
    ("occurrences.0.opens_at", "soon", "config.occurrences[0].opens_at: must be int"),
    ("operators", ["KD5DX", 7], "config.operators: must be a list of strings"),
    ("publish_messages", None, "config.publish_messages: must be bool"),
    ("emergency_operators", ["N0CALL", 7], "config.emergency_operators: must be a list of strings"),
    ("emergency_operators", "N0CALL", "config.emergency_operators: must be list"),
    ("emergency_operators", [], "config.emergency_operators: must name at least one callsign"),
    ("station", 7, "config.station: must be str"),
    ("station", None, None),
])
def test_refuses_a_broken_config(path, value, message):
    if message is None:  # an optional field left out is not broken
        NetConfig.parse(broken(path, value))
        return
    with pytest.raises(ConfigError, match=re.escape(message)):
        NetConfig.parse(broken(path, value))


def test_every_mode():
    body = broken("announcements", {"mode": "every", "count": None, "every_minutes": 15, "include_new": False})
    a = NetConfig.parse(body).announcements
    assert (a.mode, a.count, a.every_minutes, a.include_new) == ("every", None, 15, False)
