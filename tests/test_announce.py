import pytest

from meshcore_net.announce import channel_bytes, chunk, format_until, render, utf8_len
from meshcore_net.netconfig import EXAMPLE_WORDING

BOT = "KD5DX NetBot"
VALUES = {"net": "MCARC Mesh Net", "until": "8:30 PM", "tag": "#MCARCNET", "url": "mcarc.org/nets/mesh",
          "left": 30, "count": 12}
TWELVE = ["KJ5HST", "AI5KC", "KJ5NZT", "GED-1", "N5ABC", "W5XYZ", "KF5QRS", "AC5TU", "K5VWX", "N0CALL",
          "KE5JKL", "WB5MNO"]


def test_the_designs_measured_sizes():
    # The default wording with the "KD5DX NetBot: " prefix (design §6.5), since check-ins became !net qni.
    s = EXAMPLE_WORDING["scheduled"]
    opening = render(s["open"], VALUES, sender=BOT)
    assert opening == ("MCARC Mesh Net roll call is OPEN until 8:30 PM. Check in: !net qni CALL NAME CITY. "
                       "No license needed. mcarc.org/nets/mesh")
    assert channel_bytes(BOT, opening) == 135
    o = render(EXAMPLE_WORDING["open"]["open"], VALUES, sender=BOT)
    assert channel_bytes(BOT, o) == 116
    e = render(EXAMPLE_WORDING["emergency"]["open"], VALUES, sender=BOT)
    assert channel_bytes(BOT, e) == 153
    # Drill and emergency wording has no list and no link to drop, so it must fit as written.
    for kind in ("drill", "emergency"):
        for part, template in EXAMPLE_WORDING[kind].items():
            text = render(template, dict(VALUES, until="12:30 AM"), sender=BOT, lists={"calls": ["KJ5HST"]})
            assert text is not None and channel_bytes(BOT, text) <= 160, (kind, part)


def test_closing_with_twelve_real_callsigns_shortens_the_roll():
    # The design measured 133 bytes "with 12 stations"; twelve real 5- and 6-character
    # callsigns need 164, so the roll ends "+2 more" and the link stays.
    close = render(EXAMPLE_WORDING["scheduled"]["close"], VALUES, sender=BOT, lists={"calls": TWELVE})
    assert close == ("MCARC Mesh Net roll call CLOSED. 12 checked in: KJ5HST AI5KC KJ5NZT GED-1 N5ABC W5XYZ KF5QRS "
                     "AC5TU K5VWX N0CALL +2 more. 73! mcarc.org/nets/mesh")
    assert channel_bytes(BOT, close) == 158


@pytest.mark.parametrize("n", range(0, 61))
def test_closing_never_exceeds_160_bytes_and_accounts_for_everyone(n):
    calls = [f"KJ5{chr(65 + i % 26)}{chr(65 + i // 26)}T" for i in range(n)]
    close = render(EXAMPLE_WORDING["scheduled"]["close"], dict(VALUES, count=n), sender=BOT, lists={"calls": calls})
    assert close is not None and channel_bytes(BOT, close) <= 160
    listed = close.split("checked in: ")[1].split(". 73!")[0]
    if n == 0:
        assert listed == "none"
        return
    words = listed.split()
    more = int(words[-2][1:]) if words[-1] == "more" else 0
    shown = words[:-2] if more else words
    assert shown == calls[:len(shown)] and len(shown) + more == n


def test_lists_shrink_before_the_url_goes():
    calls = [f"KJ5{chr(65 + i)}AA" for i in range(16)]
    close = render(EXAMPLE_WORDING["scheduled"]["close"], dict(VALUES, count=16), sender=BOT, lists={"calls": calls})
    assert close.endswith("73! mcarc.org/nets/mesh") and "more" in close


@pytest.mark.parametrize("title_len,keeps_url,listed", [
    (81, True, "+3 more"),               # 14 + 81 + 65 = 160 bytes: fits with no names shown
    (82, False, "KJ5HST AI5KC GED-1"),   # one byte over even with no names: the link goes, the names return
])
def test_the_url_goes_only_when_no_list_length_fits(title_len, keeps_url, listed):
    close = render(EXAMPLE_WORDING["scheduled"]["close"], dict(VALUES, net="X" * title_len, count=3), sender=BOT,
                   lists={"calls": ["KJ5HST", "AI5KC", "GED-1"]})
    assert ("mcarc.org/nets/mesh" in close) is keeps_url
    assert f"checked in: {listed}." in close and channel_bytes(BOT, close) <= 160


def test_never_cut_off():
    assert render("x" * 147, {}, sender=BOT) is None          # 14 + 147 = 161 bytes
    assert render("x" * 146, {}, sender=BOT) == "x" * 146     # exactly 160


def test_measured_in_utf8_bytes():
    # 37 four-byte emoji are 37 characters but 148 bytes: 162 with the prefix, so nothing is sent.
    assert render("\U0001F4E1" * 37, {}, sender=BOT) is None
    assert channel_bytes(BOT, render("\U0001F4E1" * 36, {}, sender=BOT)) == 158
    # The website may write the close time with a narrow no-break space (3 bytes in UTF-8).
    until = "8:30 PM"
    text = render("{net} until {until}", dict(VALUES, until=until), sender=BOT)
    assert utf8_len(text) == len(text) + 2


def test_template_details():
    assert render("{net}: {nope} {", VALUES, sender=BOT) == "MCARC Mesh Net: {nope} {"   # left as written
    a = render(EXAMPLE_WORDING["scheduled"]["announce"], VALUES, sender=BOT, lists={"new": []})
    assert a == "MCARC Mesh Net roll call: 30 min left, 12 in. Check in: !net qni CALL NAME CITY."   # no stray space
    a = render(EXAMPLE_WORDING["scheduled"]["announce"], VALUES, sender=BOT, lists={"new": ["AI5KC", "GED-1"]})
    assert a.endswith("CITY. New: AI5KC GED-1")
    # An officer's own template may put an empty list mid-sentence.
    assert render("{count} in. {new} Check in with {tag}.", VALUES, sender=BOT,
                  lists={"new": []}) == "12 in. Check in with #MCARCNET."


def test_chunk_for_the_consoles_roll_call():
    calls = [f"KJ5{chr(65 + i % 26)}{chr(65 + i // 26)}T" for i in range(40)]
    parts = chunk("Roll call (40):", calls)
    assert len(parts) > 1 and parts[0].startswith("Roll call (40): ")
    assert all(utf8_len(p) <= 160 for p in parts)
    assert " ".join(parts).split()[3:] == calls
    assert chunk("Roll call (0):", []) == ["Roll call (0):"]


@pytest.mark.parametrize("utc_ms,expected", [
    (1796697000000, "8:30 PM"),   # 2026-12-07 20:30 CST (UTC-6)
    (1804991400000, "8:30 PM"),   # Sat 2027-03-13 20:30 CST, the evening before the change
    (1805074200000, "8:30 PM"),   # Sun 2027-03-14 20:30 CDT (UTC-5): read as CST it would be 7:30 PM
    (1825551000000, "8:30 PM"),   # Sat 2027-11-06 20:30 CDT, the evening before the change
    (1825641000000, "8:30 PM"),   # Sun 2027-11-07 20:30 CST (UTC-6): read as CDT it would be 9:30 PM
    (1796653800000, "8:30 AM"),
    (1796634000000, "3:00 AM"),
    (1796677200000, "3:00 PM"),
    (1796626800000, "1:00 AM"),
    (1796666400000, "12:00 PM"),  # noon
    (1796623200000, "12:00 AM"),  # midnight
])
def test_format_until_across_daylight_saving(utc_ms, expected):
    assert format_until(utc_ms, "America/Chicago") == expected
