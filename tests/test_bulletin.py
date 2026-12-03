"""The website's bulletin (contract 1.9): what the station accepts, what it leaves out, and how a
bulletin without news keeps the news the station had."""

import pytest

from meshcore_net.bulletin import Bulletin, BulletinError, Event, NewsItem

T = 1_796_693_400_000


def news(n: int = 1, **over) -> dict:
    return {"headline": f"Lead {n}", "title": f"Lead {n}, more", "url": f"https://hamweekly.com/{n}/", **over}


def event(at: int = T, **over) -> dict:
    return {"at": at, "until": at, "all_day": False, "title": "Ragchew", "where": "145.290 MHz", **over}


def body(**over) -> dict:
    return {"schema": 1, "generated_at": T, "news": [news(1), news(2)], "events": [event()], **over}


def test_a_bulletin_reads_whole():
    b = Bulletin.parse(body())
    assert b.generated_at == T and b.dropped == 0
    assert b.news == (NewsItem("Lead 1", "Lead 1, more", "https://hamweekly.com/1/"),
                      NewsItem("Lead 2", "Lead 2, more", "https://hamweekly.com/2/"))
    assert b.events == (Event(T, T, False, "Ragchew", "145.290 MHz"),)


def test_null_news_is_not_the_same_as_no_news():
    assert Bulletin.parse(body(news=None)).news is None
    assert Bulletin.parse(body(news=[])).news == ()


def test_events_are_put_in_order():
    b = Bulletin.parse(body(events=[event(T + 2, title="B"), event(T, title="Z"), event(T + 2, title="A")]))
    assert [(e.at, e.title) for e in b.events] == [(T, "Z"), (T + 2, "A"), (T + 2, "B")]


@pytest.mark.parametrize("bad", [
    news(url="http://hamweekly.com/1/"),
    news(url="https://hamweekly.com/a b"),
    news(url="javascript:alert(1)"),
    news(url="https://"),
    news(url=None),
    news(headline=""),
    news(title="   "),
    news(title="x" * 301),
    "a headline",
])
def test_a_malformed_headline_is_left_out_and_the_rest_kept(bad):
    b = Bulletin.parse(body(news=[news(1), bad]))
    assert [n.headline for n in b.news] == ["Lead 1"] and b.dropped == 1
    assert b.events  # the events are untouched


@pytest.mark.parametrize("bad", [
    event(at=T // 1000),  # seconds, not ms
    event(at=True),
    event(until=T - 1),  # leaves before it starts
    event(all_day="no"),
    event(title=""),
    event(at=None),
    [],
])
def test_a_malformed_event_is_left_out_and_the_rest_kept(bad):
    b = Bulletin.parse(body(events=[event(), bad]))
    assert len(b.events) == 1 and b.dropped == 1


def test_a_place_that_is_not_text_is_no_place():
    assert Bulletin.parse(body(events=[event(where=7)])).events[0].where is None
    assert Bulletin.parse(body(events=[event(where=None)])).events[0].where is None


def test_text_is_one_line():
    b = Bulletin.parse(body(news=[news(1, title="Lead\n1,\tmore")], events=[event(title=" Club\r\nmeeting ")]))
    assert b.news[0].title == "Lead 1, more" and b.events[0].title == "Club meeting"


@pytest.mark.parametrize("bad, why", [
    ([], "not a JSON object"),
    (body(schema=2), "schema"),
    (body(generated_at=T // 1000), "generated_at"),
    (body(news="none"), "news"),
    (body(events=None), "events"),
])
def test_a_body_that_is_not_a_bulletin_is_refused_whole(bad, why):
    with pytest.raises(BulletinError, match=why):
        Bulletin.parse(bad)


def test_at_most_10_headlines_and_100_events_are_read():
    b = Bulletin.parse(body(news=[news(i) for i in range(20)], events=[event(T + i) for i in range(150)]))
    assert len(b.news) == 10 and len(b.events) == 100


def test_without_news_the_old_news_is_kept_and_new_news_replaces_it():
    old = Bulletin.parse(body())
    no_news = Bulletin.parse(body(news=None, events=[], generated_at=T + 1))
    merged = no_news.merged(old)
    assert merged.news == old.news and merged.events == () and merged.generated_at == T + 1
    assert Bulletin.parse(body(news=[])).merged(old).news == ()
    assert no_news.merged(None).news is None


def test_the_stored_copy_reads_back_the_same():
    b = Bulletin.parse(body())
    assert Bulletin.parse(b.to_json()) == b
    assert Bulletin.parse(Bulletin.parse(body(news=None)).to_json()).news is None
    assert b.same_content(Bulletin.parse(body(generated_at=T + 5)))
    assert not b.same_content(Bulletin.parse(body(news=[])))
    assert not b.same_content(None)
