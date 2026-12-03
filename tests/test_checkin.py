import asyncio

import pytest
from meshcore.reader import MessageReader

from meshcore_net.checkin import (callsigns, find_grid, grid_center, has_position, identify, is_checkin, location,
                                  message_id,
                                  meshcore_hash, round_position, split_sender)

TAG = "#MCARCNET"


# ---- check-in rule (design §6.4, D3/D19) ------------------------------------------------

@pytest.mark.parametrize("body", [
    "!net qni KJ5HST Terrell Mico",      # what is taught
    "!NET QNI",
    "  !net   qni GED-1 George",
    "“!net qni KJ5HST Terrell Mico”",    # copied with its quote marks
    "KJ5HST Terrell Castroville EL09 #MCARCNET",     # the older forms still count
    "QNI KJ5HST Terrell Castroville",
    "qni GED-1 George",
    "  QNI",
    "Brian EL09oj #mcarcnet",          # the tag is case-insensitive
    "#MCARCNET N0CALL",
    "N0CALL Alex (#MCARCNET)",
    "N0CALL, #MCARCNET.",
])
def test_checkins(body):
    assert is_checkin(body, TAG)


@pytest.mark.parametrize("body", [
    "GN, George.",
    "will QNI later",                  # QNI must start the message
    "QNIX",
    "!net qnix",
    "!net status QNI",                 # a command, not a check-in
    "say !net qni later",              # it must start the message
    "net qni KJ5HST",                  # on the channel only "!net" is the station's word
    "N0CALL #MCARCNETS",               # whole word only
    "N0CALL x#MCARCNET",
    "N0CALL #MCARC",
    "",
])
def test_not_checkins(body):
    assert not is_checkin(body, TAG)


def test_net1_messages_carried_no_tag():
    # Net #1 ran on v0.1, which counted every first message. Under v0.2's rule its three
    # messages are comments: members check in by following the opening announcement.
    for body in ("AI5KC James EL09oj", "GN All", "Brian EL09oj"):
        assert not is_checkin(body, TAG)


def test_blank_tag_leaves_only_qni():
    assert not is_checkin("N0CALL", "")
    assert is_checkin("QNI N0CALL", "")


# ---- who --------------------------------------------------------------------------------

@pytest.mark.parametrize("body,sender,expected", [
    ("N0CALL Alex Castroville el09 #MCARCNET", "N0CALL Alex", "N0CALL"),
    ("Good signal here in Hondo", "N1CALL Sam", "N1CALL"),      # from the node name
    ("QNI GN All", "GED-1", "GED-1"),                            # no callsign: the node name
    ("Brian EL09oj #MCARCNET", "KJ5NZT_COMP1", "KJ5NZT"),        # _ splits words; grids are not calls
    ("qni kj5hst", "phone", "KJ5HST"),                           # upper-cased
    ("QNI", "", "unknown"),
    ("QNI W5ABC Pat, on my phone", "KJ5HST_COMP1", "W5ABC"),     # the message wins over the node name
    ("!net qni KJ5HST Terrell Mico", "phone", "KJ5HST"),
    ("!net qni", "KJ5HST (Terrell)", "KJ5HST"),                  # nothing after it: the node name
    ("!net qni Alex Castroville", "GED-1", "GED-1"),
])
def test_identify(body, sender, expected):
    assert identify(body, sender) == expected


def test_grids_and_qni_are_not_callsigns():
    assert callsigns("QNI EL09oj EM29 FN31pr #MCARCNET") == []
    assert callsigns("!net qni") == []
    assert callsigns("KD5DX NetBot and W5ABC") == ["KD5DX", "W5ABC"]


def test_split_sender():
    assert split_sender("KD5DX NetBot: hello: world") == ("KD5DX NetBot", "hello: world")
    assert split_sender("no sender here") == ("", "no sender here")


# ---- where ------------------------------------------------------------------------------

def test_grid_normalised_and_centred():
    assert find_grid("Castroville el09 #MCARCNET") == "EL09"
    assert find_grid("AI5KC James EL09OJ") == "EL09oj"
    lat, lon = grid_center("EL09")
    assert (lat, lon) == (29.5, -99.0)
    lat, lon = grid_center("EL09oj")
    assert (round(lat, 4), round(lon, 4)) == (29.3958, -98.7917)


def test_location_grid_wins_then_advert_rounded():
    assert location("AI5KC James EL09oj", (29.61234, -98.0)) == {"lat": 29.4, "lon": -98.79, "src": "grid"}
    assert location("GN All", (29.3612, -98.8789)) == {"lat": 29.36, "lon": -98.88, "src": "advert"}
    assert location("GN All", (0.0, 0.0)) is None          # MeshCore's "no position"
    assert location("GN All", (None, None)) is None
    assert location("GN All") is None


def test_a_position_out_of_range_or_not_a_number_is_no_position():
    # The garbled advert heard on 2026-12-02 (event 1221, set aside by contract v1).
    assert not has_position(30.194864, -668.171368)
    assert location("GN All", (30.194864, -668.171368)) is None
    assert not has_position(91.0, -98.8) and not has_position(-90.5, -98.8)
    assert not has_position(29.3, 180.01) and not has_position(29.3, -180.01)
    assert not has_position(float("nan"), -98.8) and not has_position(29.3, float("inf"))
    assert not has_position(True, -98.8) and not has_position("29.3", -98.8)
    # The limits themselves are positions, as contract v1 has them.
    assert has_position(90, 180) and has_position(-90.0, -180.0)
    assert has_position(29.3612, -98.8789)


def test_rounding_matches_javascript():
    # Math.round rounds halves up; Python's round() would give 0.12 (banker's) here.
    assert round_position(0.125) == 0.13
    assert round_position(-0.001) == 0.0 and str(round_position(-0.001)) == "0.0"   # never -0.0
    assert round_position(-98.8789) == -98.88


# ---- message id -------------------------------------------------------------------------

def library_hash(ts: int, text: str) -> int:
    """The hash the meshcore library gives a channel message it receives (CHANNEL_MSG_RECV_V3)."""
    class Collect:
        events = []

        async def dispatch(self, event):
            self.events.append(event)

    c = Collect()
    reader = MessageReader(c)
    reader.decrypt_channels = True
    frame = b"\x11" + b"\x18\0\0" + b"\x01" + b"\x02" + b"\x00" + ts.to_bytes(4, "little") + text.encode()
    asyncio.run(reader.handle_rx(bytearray(frame)))
    return c.events[-1].payload["txt_hash"]


def test_message_id_is_stable_and_carries_meshcore_hash():
    text = "AI5KC: AI5KC James EL09oj #MCARCNET"
    mid = message_id(1795916000, text)
    assert len(mid) == 16 and int(mid, 16) >= 0
    assert mid == message_id(1795916000, text)                    # a resend collapses
    assert mid != message_id(1795916001, text)
    assert mid != message_id(1795916000, text + ".")
    # The first 4 bytes are MeshCore's hash: the one the meshcore library computes for a
    # received channel message and matches raw packets with (v0.1 matched 68 of 74 hops by it).
    assert meshcore_hash(1795916000, text) == library_hash(1795916000, text)
    assert int.from_bytes(bytes.fromhex(mid[:8]), "little") == meshcore_hash(1795916000, text)
