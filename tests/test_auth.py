import pytest

from meshcore_net.auth import operator_call

OPERATORS = ["KD5DX", "KJ5HST", "K5AB"]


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


def test_operators_are_compared_in_capitals():
    assert operator_call("kj5hst", ["kj5hst"]) == "KJ5HST"


def test_an_empty_list_lets_nobody_run_a_net():
    assert operator_call("KJ5HST Terrell", []) is None
