import pytest

from meshcore_net.auth import KEY_MISMATCH, NOT_AN_OPERATOR, UNKNOWN_NODE, Decision, authorize, operator_call

OPERATORS = ["KD5DX", "KJ5HST", "K5AB"]
MINE = "a1b2c3d4e5f6"
OTHER = "0f0e0d0c0b0a"


# The design's command authorization matrix: allowed, unknown, and pinned-key mismatch.
@pytest.mark.parametrize("name,key,pins,expected", [
    ("KJ5HST Terrell", MINE, {}, Decision(True, "KJ5HST", pin=True)),               # first command pins
    ("KJ5HST Terrell", MINE, {"KJ5HST": MINE}, Decision(True, "KJ5HST")),           # same key again
    ("KJ5HST Terrell", MINE.upper(), {"KJ5HST": MINE}, Decision(True, "KJ5HST")),   # key case does not matter
    ("KJ5HST Terrell", OTHER, {"KJ5HST": MINE}, Decision(False, "KJ5HST", KEY_MISMATCH)),
    ("W5XYZ Sam", MINE, {}, Decision(False, "W5XYZ", NOT_AN_OPERATOR)),             # a callsign, not allowed
    ("GED-1", MINE, {}, Decision(False, None, NOT_AN_OPERATOR)),                    # no callsign at all
    (None, MINE, {}, Decision(False, None, UNKNOWN_NODE)),                          # never advertised
    ("", MINE, {}, Decision(False, None, UNKNOWN_NODE)),
    ("W5XYZ and KJ5HST", MINE, {}, Decision(True, "KJ5HST", pin=True)),             # the allowed one counts
    ("kj5hst_comp1", MINE, {}, Decision(True, "KJ5HST", pin=True)),
    ("AK5ABC", MINE, {}, Decision(False, "AK5ABC", NOT_AN_OPERATOR)),               # K5AB is inside, not it
    ("KD5DX NetBot", MINE, {"KJ5HST": MINE}, Decision(True, "KD5DX", pin=True)),    # pins are per callsign
])
def test_authorization_matrix(name, key, pins, expected):
    assert authorize(name, key, OPERATORS, pins) == expected


def test_operators_are_compared_in_capitals():
    assert authorize("kj5hst", MINE, ["kj5hst"], {}).accepted


def test_removing_an_operator_revokes_a_pinned_key():
    assert authorize("KJ5HST", MINE, ["KD5DX"], {"KJ5HST": MINE}) == Decision(False, "KJ5HST", NOT_AN_OPERATOR)



# Who may run a net from the channel: a node name holding an operator's callsign, whole.
@pytest.mark.parametrize("name,expected", [
    ("KJ5HST Terrell", "KJ5HST"),
    ("KJ5HST (Terrell)", "KJ5HST"),
    ("W5XYZ Sam", None),                   # a callsign, but not an operator
    ("GED-1", None),                       # no callsign at all
    (None, None),
    ("", None),
    ("W5XYZ and KJ5HST", "KJ5HST"),        # the operator's callsign counts, wherever it is
    ("kj5hst_comp1", "KJ5HST"),            # "_" is a word break
    ("AK5ABC", None),                      # K5AB is inside it, not it
    ("KD5DX NetBot", "KD5DX"),
])
def test_operator_call(name, expected):
    assert operator_call(name, OPERATORS) == expected


def test_operator_call_compares_in_capitals():
    assert operator_call("kj5hst", ["kj5hst"]) == "KJ5HST"


def test_an_empty_list_lets_nobody_run_a_net():
    assert operator_call("KJ5HST Terrell", []) is None
