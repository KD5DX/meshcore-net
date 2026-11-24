from netbot.parse import (chunk_items, find_callsign, find_grid, find_standdown, grid_to_latlon, has_traffic,
                          key_matches, parse_command, split_path, split_sender)


def test_split_sender():
    assert split_sender("K1ABC Pat: checking in") == ("K1ABC Pat", "checking in")
    assert split_sender("no sender here") == ("", "no sender here")
    assert split_sender("Node: time is 19:30") == ("Node", "time is 19:30")


def test_find_callsign_prefers_node_name_then_body():
    assert find_callsign("K1ABC-mobile", "hello") == "K1ABC"
    assert find_callsign("Pat's node", "kd0tuv alex here") == "KD0TUV"
    assert find_callsign("Pat", "checking in from EM79ux") is None
    assert find_callsign("W0XYZ/M") == "W0XYZ"
    assert find_callsign("K0ABC_COMP1", "Pat EM29ab") == "K0ABC"
    assert find_callsign("W0XYZ-Sam-L1") == "W0XYZ"


def test_grid():
    assert find_grid("K1ABC Pat em79UX tfc") == "EM79ux"
    assert find_grid("K1ABC Pat EM79") == "EM79"
    lat, lon = grid_to_latlon("EM79")
    assert (lat, lon) == (39.5, -85.0)
    lat, lon = grid_to_latlon("EM79ux")
    assert 39.9 < lat < 40.0 and -84.3 < lon < -84.1


def test_traffic_and_standdown():
    assert has_traffic("K1ABC w/tfc")
    assert has_traffic("one piece of TRAFFIC")
    assert not has_traffic("K1ABC Pat")
    words = ["REAL WORLD", "MAYDAY"]
    assert find_standdown("this is real world, stop the drill", words) == "REAL WORLD"
    assert find_standdown("realworldly", words) is None
    assert find_standdown("all good", words) is None


def test_commands_and_keys():
    assert parse_command("!add K1ABC via phone") == ("add", "K1ABC via phone")
    assert parse_command("Status") == ("status", "")
    assert key_matches("a1b2c3d4e5f6", ["A1B2C3D4E5F6"])
    assert key_matches("a1b2c3d4e5f6", ["a1b2c3d4e5f60011223344"])
    assert not key_matches("a1b2c3d4e5f6", ["a1b2c3d4e5f7"])
    assert not key_matches("a1b2", ["a1b2"])  # too short to trust


def test_chunk_items_respects_length():
    items = [f"K{i}ABC" for i in range(40)]
    msgs = chunk_items("ACK:", items, 60)
    assert all(len(m) <= 60 for m in msgs)
    assert " ".join(m[5:] for m in msgs).split() == items


def test_split_path():
    assert split_path("21a5", 2) == ["21", "a5"]
    assert split_path("21a5c3d4", 2) == ["21a5", "c3d4"]
    assert split_path("", 0) == []
    assert split_path("21a", 2) == []
