"""The website's bulletin (contract 1.9, ``GET /bulletin``): the news and the club's coming nets
and events, which the station reads out for ``!net news``, ``!net event`` and ``!net events``.

The station asks for it every hour and keeps the last good copy, so the commands answer from
that copy whatever the website is doing at the moment. Unlike the config, a bad item is left
out and the rest kept: a malformed headline must not cost the events. Only a body that is not
a schema-1 bulletin at all is refused whole.

``news`` is None when the website could not read the news feed just now: the station then keeps
the news it had (``merged``). An empty list is a real answer: there is no news.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from .contract import EPOCH_MS_MAX, EPOCH_MS_MIN

SCHEMA = 1
NEWS_MAX = 10
EVENTS_MAX = 100
TEXT_MAX = 300


class BulletinError(ValueError):
    """The website's bulletin does not have the shape contract 1.9 promises."""


@dataclass(frozen=True)
class NewsItem:
    headline: str  # the lead topic: what ``!net news`` lists
    title: str  # the whole headline: what ``!net news N`` says, with the link
    url: str


@dataclass(frozen=True)
class Event:
    at: int  # when it starts, epoch ms (an all-day item: the start of its first day)
    until: int  # when it leaves the list, epoch ms: a timed item at its start, an all-day one after its last day
    all_day: bool
    title: str
    where: str | None


@dataclass(frozen=True)
class Bulletin:
    generated_at: int
    news: tuple[NewsItem, ...] | None
    events: tuple[Event, ...]
    dropped: int = 0  # items left out because they were malformed (for the log)

    @classmethod
    def parse(cls, obj: Any) -> Bulletin:
        if not isinstance(obj, dict):
            raise BulletinError("bulletin: not a JSON object")
        if obj.get("schema") != SCHEMA:
            raise BulletinError(f"bulletin.schema: unsupported (this station speaks schema {SCHEMA})")
        generated_at = obj.get("generated_at")
        if not _epoch(generated_at):
            raise BulletinError("bulletin.generated_at: not a time in epoch ms")
        raw_news, raw_events = obj.get("news"), obj.get("events")
        if raw_news is not None and not isinstance(raw_news, list):
            raise BulletinError("bulletin.news: not a list or null")
        if not isinstance(raw_events, list):
            raise BulletinError("bulletin.events: not a list")
        dropped = 0
        news: list[NewsItem] | None = None
        if raw_news is not None:
            news = []
            for n in raw_news[:NEWS_MAX]:
                item = _news_item(n)
                if item is None:
                    dropped += 1
                else:
                    news.append(item)
        events: list[Event] = []
        for e in raw_events[:EVENTS_MAX]:
            ev = _event(e)
            if ev is None:
                dropped += 1
            else:
                events.append(ev)
        events.sort(key=lambda e: (e.at, e.title))
        return cls(generated_at=generated_at, news=None if news is None else tuple(news), events=tuple(events),
                   dropped=dropped)

    def merged(self, older: Bulletin | None) -> Bulletin:
        """This bulletin, keeping ``older``'s news when the website could not read the feed."""
        if self.news is not None or older is None:
            return self
        return Bulletin(generated_at=self.generated_at, news=older.news, events=self.events, dropped=self.dropped)

    def to_json(self) -> dict:
        """The bulletin in the website's shape, for the store: ``parse`` reads it back."""
        return {"schema": SCHEMA, "generated_at": self.generated_at,
                "news": None if self.news is None else [asdict(n) for n in self.news],
                "events": [asdict(e) for e in self.events]}

    def same_content(self, other: Bulletin | None) -> bool:
        return other is not None and self.news == other.news and self.events == other.events


def _epoch(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and EPOCH_MS_MIN <= v <= EPOCH_MS_MAX


def _text(v: Any) -> str | None:
    """One line of text, or None if it is not a non-empty string of a sensible length."""
    if not isinstance(v, str):
        return None
    one = " ".join(v.split())
    return one if 0 < len(one) <= TEXT_MAX else None


def _news_item(v: Any) -> NewsItem | None:
    if not isinstance(v, dict):
        return None
    headline, title, url = _text(v.get("headline")), _text(v.get("title")), v.get("url")
    if headline is None or title is None or not isinstance(url, str):
        return None
    if not url.startswith("https://") or len(url) > TEXT_MAX or any(c.isspace() for c in url) or len(url) <= 8:
        return None
    return NewsItem(headline=headline, title=title, url=url)


def _event(v: Any) -> Event | None:
    if not isinstance(v, dict):
        return None
    at, until, all_day = v.get("at"), v.get("until"), v.get("all_day")
    title, where = _text(v.get("title")), v.get("where")
    if not _epoch(at) or not _epoch(until) or until < at or not isinstance(all_day, bool) or title is None:
        return None
    if where is not None:
        where = _text(where)
    return Event(at=at, until=until, all_day=all_day, title=title, where=where)
