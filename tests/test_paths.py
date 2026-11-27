import pytest

from meshcore_net.paths import Node, km, resolve, split_path

HILL = Node("a5" + "11" * 31, "Hilltop", "repeater", 29.50, -98.90, 1000)
TOWER = Node("a5" + "22" * 31, "Water Tower", "repeater", 29.20, -98.70, 2000)   # shares a5 with Hilltop
ROOM = Node("c3d4" + "33" * 30, "Castroville Room", "room", 0.0, 0.0, 500)        # no position (0, 0)
PHONE = Node("77" + "44" * 31, "KJ5HST phone", "companion", 29.4, -98.8, 3000)


def via_names(via):
    return [(v["name"], v["ambiguous"]) for v in via]


def test_resolves_unique_hashes_with_positions():
    via = resolve(["c3d4"], [HILL, TOWER, ROOM])
    assert via == [{"hash": "c3d4", "name": "Castroville Room", "lat": None, "lon": None, "ambiguous": False}]


def test_unknown_hash_stays_unresolved():
    assert resolve(["1d56"], [HILL]) == [{"hash": "1d56", "name": None, "lat": None, "lon": None,
                                          "ambiguous": False}]


def test_ambiguous_hop_picks_the_one_nearest_the_previous_hop():
    near_hill = (29.49, -98.91)
    near_tower = (29.21, -98.71)
    assert via_names(resolve(["a5"], [HILL, TOWER], near_hill)) == [("Hilltop", True)]
    assert via_names(resolve(["a5"], [HILL, TOWER], near_tower)) == [("Water Tower", True)]


def test_ambiguous_hop_without_a_reference_takes_the_most_recently_heard():
    assert via_names(resolve(["a5"], [HILL, TOWER])) == [("Water Tower", True)]


def test_each_located_hop_becomes_the_reference_for_the_next():
    tower_side = Node("b7" + "55" * 31, "South Relay", "repeater", 29.21, -98.69, 10)
    via = resolve(["b7", "a5"], [HILL, TOWER, tower_side], start=(29.9, -99.5))
    assert via_names(via) == [("South Relay", False), ("Water Tower", True)]


def test_companions_never_forward():
    # v0.1 fell back to any node; a companion matching a hash is never the repeater.
    assert via_names(resolve(["77"], [PHONE])) == [(None, False)]


def test_hashes_are_case_insensitive_and_reported_lower_case():
    assert resolve(["A5"], [HILL])[0]["hash"] == "a5" and resolve(["A5"], [HILL])[0]["name"] == "Hilltop"


@pytest.mark.parametrize("path_hex,size,expected", [
    ("a1b2c3", 1, ["a1", "b2", "c3"]),
    ("A1B2C3D4", 2, ["a1b2", "c3d4"]),
    ("a1b2c3", 3, ["a1b2c3"]),
    ("", 2, []),
])
def test_split_path(path_hex, size, expected):
    assert split_path(path_hex, size) == expected


@pytest.mark.parametrize("path_hex,size", [("a1b2c3", 2), ("a1", 4), ("a1b2", 0)])
def test_split_path_refuses_a_mismatch(path_hex, size):
    with pytest.raises(ValueError):
        split_path(path_hex, size)


def test_km():
    assert km((29.347, -99.141), (29.355, -98.878)) == pytest.approx(25.5, abs=0.5)   # Hondo to Castroville
