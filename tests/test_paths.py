import pytest

from meshcore_net.paths import MAX_HOP_KM, Node, km, resolve, split_path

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


# A check-in from a member who gave no position, heard on 2026-12-07 through repeaters whose 1-byte
# hashes each match three to five repeaters the station knew (positions rounded to about 1 km).
# Resolved forward from the most recently heard first hop, it was drawn around Austin.
STATION = (29.57, -98.88)
HEARD_12_07 = [
    Node("1c02" + "00" * 30, "THE MACHINE", "repeater", 30.43, -97.77, 100),
    Node("1c66" + "00" * 30, "Home Grown", "room", None, None, 200),
    Node("1ced" + "00" * 30, "Osprey-HF-Kyle", "repeater", 29.99, -97.90, 900),
    Node("1926" + "00" * 30, "R.I.P. 1", "repeater", 30.58, -97.86, 100),
    Node("1927" + "00" * 30, "R.I.P. 2", "repeater", 30.57, -97.90, 100),
    Node("19bc" + "00" * 30, "3 Pete", "repeater", 29.31, -98.89, 800),
    Node("19d5" + "00" * 30, "Oak Park Repeater", "repeater", 29.51, -98.46, 100),
    Node("19ee" + "00" * 30, "HMDZ", "repeater", 31.07, -97.74, 100),
    Node("5856" + "00" * 30, "St James Prsh EOC Tower", "repeater", 29.99, -90.82, 100),
    Node("589a" + "00" * 30, "Dunlay3", "repeater", 29.35, -98.99, 800),
    Node("58aa" + "00" * 30, "KI5JAH_FW_Rptr", "repeater", 29.92, -98.06, 100),
    Node("58cb" + "00" * 30, "Pick my Node Rptr", "repeater", 29.99, -98.06, 100),
    Node("58f1" + "00" * 30, "KG5BQZ-Repeater", "repeater", 29.80, -97.99, 900),
    Node("9953" + "00" * 30, "Ponca", "repeater", 29.58, -98.56, 100),
    Node("9955" + "00" * 30, "BEAR CREEK SOLAR", "repeater", 30.18, -98.01, 100),
    Node("995e" + "00" * 30, "BDWG Repeater", "repeater", 30.28, -97.79, 900),
    Node("99bc" + "00" * 30, "KJ5HST Repeater", "repeater", 29.57, -98.88, 800),
]


def test_with_no_sender_position_the_path_is_resolved_back_from_the_station_that_heard_it():
    # The last hop is the repeater the station heard, so it is near the station; each hop before
    # it is near the one after it.
    via = resolve(["1c", "19", "58", "99"], HEARD_12_07, end=STATION)
    assert via_names(via) == [("Home Grown", True), ("3 Pete", True), ("Dunlay3", True),
                              ("KJ5HST Repeater", True)]
    assert [(v["lat"], v["lon"]) for v in via] == [(None, None), (29.31, -98.89), (29.35, -98.99), (29.57, -98.88)]
    assert via_names(resolve(["1c", "19", "58"], HEARD_12_07, end=STATION)) == [
        ("Home Grown", True), ("3 Pete", True), ("Dunlay3", True)]


def test_without_either_end_the_old_guess_stands():
    # What the station sent on 2026-12-07, and what it still does when it does not know where it is.
    assert via_names(resolve(["1c", "19", "58", "99"], HEARD_12_07)) == [
        ("Osprey-HF-Kyle", True), ("R.I.P. 2", True), ("Pick my Node Rptr", True), ("BEAR CREEK SOLAR", True)]


def test_the_senders_position_still_comes_first():
    near_kyle = (30.0, -97.9)
    via = resolve(["1c"], HEARD_12_07, start=near_kyle, end=STATION)
    assert via_names(via) == [("Osprey-HF-Kyle", True)]


def test_an_ambiguous_hop_is_never_placed_beyond_a_links_reach():
    # Kyle is about 110 km from 3 Pete; the longest link the club's station had heard was 43 km.
    far = [Node("1c02" + "00" * 30, "THE MACHINE", "repeater", 30.43, -97.77, 100),
           Node("1ced" + "00" * 30, "Osprey-HF-Kyle", "repeater", 29.99, -97.90, 900)]
    assert MAX_HOP_KM < km((29.99, -97.90), (29.31, -98.89))
    assert resolve(["1c"], far, start=(29.31, -98.89)) == [
        {"hash": "1c", "name": None, "lat": None, "lon": None, "ambiguous": True}]
    unplaced = Node("1c66" + "00" * 30, "Home Grown", "room", None, None, 200)
    assert via_names(resolve(["1c"], [*far, unplaced], start=(29.31, -98.89))) == [("Home Grown", True)]
    # Within reach, the nearest still wins over one with no position.
    assert via_names(resolve(["1c"], [*far, unplaced], start=(30.0, -97.95))) == [("Osprey-HF-Kyle", True)]


def test_a_hop_only_one_repeater_has_is_taken_however_far():
    # Not a guess: a unique hash names the repeater, wherever it is.
    lone = Node("5856" + "00" * 30, "St James Prsh EOC Tower", "repeater", 29.99, -90.82, 100)
    assert via_names(resolve(["5856"], [lone], end=STATION)) == [("St James Prsh EOC Tower", False)]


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
