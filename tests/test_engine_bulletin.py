"""``!net news``, ``!net event`` and ``!net events``: the website's bulletin (contract 1.9), read
out on the channel in one message each, within 160 bytes, rationed as ``status`` is."""

from datetime import datetime
from zoneinfo import ZoneInfo

from meshcore_net.announce import MESSAGE_MAX_BYTES, channel_bytes
from meshcore_net.bulletin import Bulletin
from meshcore_net.engine import BULLETIN_STALE, HELP_NO_ARES, BulletinUpdate, Emit

from test_engine import BOT, T0, Run, config
from meshcore_net.schedule import MINUTE

CENTRAL = ZoneInfo("America/Chicago")


def central(y, mo, d, h=0, mi=0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=CENTRAL).timestamp() * 1000)


NEWS = [
    ("TCP/IP over the air", "TCP/IP over the air, LoRa APRS, New Wave Hams, more...", 449),
    ("Open Source AMBE", "Open Source AMBE, Ham Radio horror podcast, tour of USS Lexington radio room, more...", 448),
    ("Double Bazooka dipole", "Double Bazooka dipole, VARA FM alternatives, engaging mesh users, more...", 447),
    ("Ham Radio 2027 calendar", "Ham Radio 2027 calendar, new social media site, beans on the air, more...", 446),
    ("TETRA on a C62", "TETRA on a C62, success with Scouts, POTA trip planner, more...", 445),
]


def timed(at: int, title: str, where: str | None = None) -> dict:
    return {"at": at, "until": at, "all_day": False, "title": title, "where": where}


EVENTS = [
    timed(central(2026, 12, 7, 19, 30), "MCARC MeshCore Net", "MeshCore · MCARC"),  # T0
    timed(central(2026, 12, 8, 19), "SW Texas Prayer Net", "145.290 MHz"),
    timed(central(2026, 12, 8, 20), "Local Winlink Net", "145.290 MHz"),
    timed(central(2026, 12, 9, 19), "Simplex 2m SSB Net", "144.270 MHz"),
    timed(central(2026, 12, 10, 19, 30), "Thursday Ragchew Net", "145.290 MHz"),
    timed(central(2026, 12, 12, 9), "Club meeting", "First Baptist Church"),
    timed(central(2026, 12, 13, 19), "Sunday ARES Net", "145.290 MHz"),
]


def body(news=None, events=None, generated_at=T0 - 60 * MINUTE) -> dict:
    news = NEWS if news is None else news
    return {"schema": 1, "generated_at": generated_at,
            "news": news if news == "null" else [
                {"headline": h, "title": t, "url": f"https://hamweekly.com/archive/amateur-radio-weekly-issue-{n}/"}
                for h, t, n in news],
            "events": EVENTS if events is None else events}


def run(news=None, events=None, *, now=T0 - 5 * MINUTE, generated_at=T0 - 60 * MINUTE, ares=True) -> Run:
    r = Run(config(ares=ares) if not ares else None, now=now)
    b = body(news, events, generated_at)
    if b["news"] == "null":
        b["news"] = None
    r.do(BulletinUpdate(Bulletin.parse(b)))
    return r


def texts(r: Run) -> list[str]:
    return [t for _, t in r.answers()]


def fits(text: str) -> bool:
    return channel_bytes(BOT, text) <= MESSAGE_MAX_BYTES


# ---- news ------------------------------------------------------------------------------------

def test_news_lists_the_lead_topics_numbered_in_one_message():
    r = run()
    r.command("!net news")
    assert texts(r) == ["@KJ5HST News: 1 TCP/IP over the air 2 Open Source AMBE 3 Double Bazooka dipole "
                        "4 Ham Radio 2027 calendar 5 TETRA on a C62"]
    assert fits(texts(r)[0])
    r.assert_valid()


def test_news_that_does_not_fit_ends_with_how_many_more():
    long = [(f"Headline number {i} about something long", "t", 400 + i) for i in range(1, 6)]
    r = run(news=long)
    r.command("!net news")
    [text] = texts(r)
    assert fits(text) and text.endswith(" more") and "1 Headline number 1" in text


def test_news_n_gives_the_whole_headline_shortened_to_fit_and_its_link():
    r = run()
    r.command("!net news 1")
    r.command("!net news 2")
    first, second = texts(r)
    assert first == ("@KJ5HST TCP/IP over the air, LoRa APRS, New Wave Hams, more... "
                     "hamweekly.com/archive/amateur-radio-weekly-issue-449/")
    assert second.endswith("… hamweekly.com/archive/amateur-radio-weekly-issue-448/")
    assert second.startswith("@KJ5HST Open Source AMBE, Ham Radio horror podcast, tour")
    assert fits(second) and not fits(second.replace("…", " Lexington radio room…"))


def test_each_item_is_its_own_question_but_the_same_one_twice_in_a_minute_is_not_answered_again():
    r = run()
    r.command("!net news")
    r.command("!net news 1")
    r.command("!net news 2")
    r.command("!net news 2")  # again within the minute: it already has its answer
    assert len(texts(r)) == 3
    assert any("asked NEWS 2 again within a minute" in m for m in r.logs())
    r.now += MINUTE
    r.command("!net news 2")
    assert len(texts(r)) == 4


def test_news_n_out_of_range_or_not_a_number_says_how():
    r = run()
    r.command("!net news 6")
    r.now += MINUTE
    r.command("!net news two")
    assert texts(r) == ["@KJ5HST Usage: !net news [1-5]"] * 2


def test_no_bulletin_or_no_news_is_said_as_such():
    r = Run()
    r.command("!net news")
    r.command("!net news 1")  # the same answer, within the minute: not said again
    assert texts(r) == ["@KJ5HST News is not available right now."]
    r = run(news=[])
    r.command("!net news")
    assert texts(r) == ["@KJ5HST No news."]


# ---- events ----------------------------------------------------------------------------------

def test_event_is_the_next_one_with_where_it_is():
    r = run()
    r.command("!net event")
    assert texts(r) == ["@KJ5HST Next: Mon 12/7 7:30 PM MCARC MeshCore Net, MeshCore · MCARC"]


def test_an_item_that_has_begun_is_no_longer_next():
    r = run(now=T0)
    r.command("!net event")
    assert texts(r) == ["@KJ5HST Next: Tue 12/8 7:00 PM SW Texas Prayer Net, 145.290 MHz"]


def test_events_lists_as_many_as_fit_and_how_many_more():
    r = run()
    r.command("!net events")
    [text] = texts(r)
    assert text == ("@KJ5HST Mon 12/7 7:30PM MCARC MeshCore Net; Tue 12/8 7PM SW Texas Prayer Net; "
                    "Tue 12/8 8PM Local Winlink Net +4 more")
    assert fits(text)
    assert not fits(text.replace(" +4 more", "; Wed 12/9 7PM Simplex 2m SSB Net +3 more"))  # one more is too many


def test_events_that_all_fit_have_no_more():
    r = run(events=EVENTS[5:])
    r.command("!net events")
    assert texts(r) == ["@KJ5HST Sat 12/12 9AM Club meeting; Sun 12/13 7PM Sunday ARES Net"]


def test_an_all_day_item_shows_its_days_and_stays_through_the_last_one():
    field_day = {"at": central(2026, 12, 12), "until": central(2026, 12, 14), "all_day": True,
                 "title": "Field Day", "where": "Castroville"}
    one_day = {"at": central(2026, 12, 15), "until": central(2026, 12, 16), "all_day": True,
               "title": "Hamfest", "where": None}
    r = run(events=[field_day, one_day], now=central(2026, 12, 13, 20))
    r.command("!net event")
    r.command("!net events")
    assert texts(r) == ["@KJ5HST Next: Sat 12/12-12/13 Field Day, Castroville",
                        "@KJ5HST Sat 12/12-12/13 Field Day; Tue 12/15 Hamfest"]


def test_a_long_title_drops_the_place_first_then_is_shortened():
    long = timed(central(2026, 12, 8, 19), "A very long event title " * 6, "Somewhere far away with a long name")
    r = run(events=[long])
    r.command("!net event")
    r.command("!net events")
    event, events = texts(r)
    assert fits(event) and event.startswith("@KJ5HST Next: Tue 12/8 7:00 PM A very long") and event.endswith("…")
    assert "Somewhere" not in event
    assert fits(events) and events.endswith("…")


def test_a_title_that_fits_alone_is_kept_whole_and_the_place_left_off():
    title = "Medina County Amateur Radio Corporation Winter Hamfest, Swap Meet and Tailgate"  # with the place, 171 bytes
    r = run(events=[timed(central(2026, 12, 8, 19), title, "Castroville Regional Park Pavilion, Alsace Ave")])
    r.command("!net event")
    assert texts(r) == [f"@KJ5HST Next: Tue 12/8 7:00 PM {title}"]


def test_no_bulletin_no_events_left_or_a_stale_one():
    r = Run()
    r.command("!net event")
    r.command("!net events")
    assert texts(r) == ["@KJ5HST Events are not available right now."] * 2
    r = run(events=[], now=T0)
    r.command("!net event")
    assert texts(r) == ["@KJ5HST No events coming up."]
    # A month without a fresh bulletin: what is left of it has all begun, which says nothing.
    r = run(now=EVENTS[-1]["at"] + 1, generated_at=EVENTS[-1]["at"] + 1 - BULLETIN_STALE - 1)
    r.command("!net events")
    assert texts(r) == ["@KJ5HST Events are not available right now."]


# ---- for everyone, at any time, and on the record as commands --------------------------------

def test_anyone_may_ask_during_a_net_and_the_answer_is_not_part_of_the_nets_record():
    r = run(now=T0 - 1)
    r.until(T0 + MINUTE)  # the scheduled net is open
    assert r.engine.net is not None
    r.command("!net events", name="Visitor Node")
    r.command("!net news", name="Visitor Node")
    answers = texts(r)
    assert answers[0].startswith("@Visitor Node Tue 12/8 7PM SW Texas Prayer Net;")
    assert answers[1].startswith("@Visitor Node News: 1 TCP/IP over the air")
    assert all(not m.data["text"].startswith(("@Visitor", "Tue")) for m in r.events("net.message"))
    commands = [e.data for e in r.events("command")]
    assert [(c["text"], c["accepted"]) for c in commands] == [("!net events", True), ("!net news", True)]
    r.assert_valid()


def test_help_lists_the_new_commands_and_fits():
    r = Run(config(ares=False))
    r.command("!net help")
    assert texts(r) == ["@KJ5HST " + HELP_NO_ARES]
    assert "news [n], event(s)" in HELP_NO_ARES
    r = Run()
    r.command("!net help")
    assert texts(r)[0].startswith("@KJ5HST Cmds:") and "news, events" in texts(r)[0] and fits(texts(r)[0])


def test_a_bulletin_update_replaces_the_last():
    r = run()
    r.do(BulletinUpdate(Bulletin.parse(body(news=[("Fresh", "Fresh news", 450)]))))
    r.command("!net news")
    assert texts(r) == ["@KJ5HST News: 1 Fresh"]
    assert not any(isinstance(a, Emit) and a.type == "net.message" for _, a in r.log)
