"""The station watchdog: it tells the club's Discord channel when the website has refused the
station, or not answered it, for 10 minutes; again every 30 minutes while that lasts; and once
when it is fixed.

The website has its own alerts, but they run on Cloudflare and keep their records in the
website's database, so when that database refuses (its daily limit) or Cloudflare is down, they
cannot speak. The station runs elsewhere, notices at once (its heartbeat goes unanswered), and
posts straight to Discord.

Pure: no network, no clock, no files. ``decide`` says what to post, the runner posts it and
reports back with ``posted``, and keeps the state (a JSON object) in ``station.db``'s meta, so
a restart mid-incident neither forgets it nor says it twice.

- **Failing** means the last heartbeat was not answered 204, or events are waiting and every
  delivery since the last good one has failed. It began at the earlier of the two.
- An **alert** goes out once that has lasted ``OPEN_AFTER_MS``, then every ``REPEAT_MS``, at
  any hour (the website refusing loses the record and the forms, not only a net).
- **Fixed** goes out once, when a heartbeat is answered and nothing is waiting, and only if an
  alert was due. A failure shorter than ``OPEN_AFTER_MS`` is never mentioned.
- A post that fails is tried again after ``RETRY_POST_MS``. When the station could reach
  neither the website nor Discord all along, its own internet was most likely down: nothing
  could be said meanwhile, and the one message afterwards says so.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

OPEN_AFTER_MS = 10 * 60_000
REPEAT_MS = 30 * 60_000
RETRY_POST_MS = 2 * 60_000

TimeText = Callable[[int], str]


def local_time(ms: int) -> str:
    """'4:20 PM', in the station's own time zone."""
    t = time.localtime(ms / 1000)
    return f"{t.tm_hour % 12 or 12}:{t.tm_min:02d} {'AM' if t.tm_hour < 12 else 'PM'}"


def lasting(ms: int) -> str:
    m = max(1, round(ms / 60_000))
    if m < 60:
        return f"{m} minute{'' if m == 1 else 's'}"
    h, rest = divmod(m, 60)
    return f"{h} hour{'' if h == 1 else 's'}" + (f" {rest} minute{'' if rest == 1 else 's'}" if rest else "")


@dataclass(frozen=True)
class Reply:
    """What the website last answered one kind of request."""
    status: int  # 0: no answer
    site_reason: str | None = None  # a 503's reason (contract 1.13)
    retry_after: int | None = None  # seconds
    error: str | None = None  # status 0: what went wrong
    detail: str | None = None  # a 401's reason


@dataclass(frozen=True)
class Seen:
    """What the station knows about the website at ``now`` (all times epoch ms)."""
    now: int
    heartbeat: Reply | None  # None: no heartbeat answered yet
    heartbeat_failing_since: int | None  # the first unanswered heartbeat since the last good one
    delivery: Reply | None  # the last delivery's answer
    delivery_failing_since: int | None  # the first failed delivery since the last good one
    pending: int  # events waiting
    net: str | None = None  # the title of the net that is on, if one is


@dataclass(frozen=True)
class Post:
    kind: str  # "alert" or "fixed"
    title: str
    text: str
    count: int = 0  # an alert's number


def _failing(s: Seen) -> tuple[int, Reply] | None:
    """Since when, and the answer that says what is wrong; None if nothing is."""
    found: list[tuple[int, Reply]] = []
    if s.heartbeat is not None and s.heartbeat.status != 204 and s.heartbeat_failing_since is not None:
        found.append((s.heartbeat_failing_since, s.heartbeat))
    if s.pending > 0 and s.delivery is not None and s.delivery_failing_since is not None:
        found.append((s.delivery_failing_since, s.delivery))
    if not found:
        return None
    since = min(t for t, _ in found)
    return since, found[0][1]  # the heartbeat's answer first: it is the newer, and always asked


def decide(state: dict, s: Seen, station: str, at: TimeText = local_time) -> tuple[dict, Post | None]:
    """The new state, and what to post now (None: nothing)."""
    st = dict(state)
    failing = _failing(s)
    if failing is not None:
        since, reply = failing
        st["since"] = min(st.get("since") or since, since)
        st["refused"] = reply.status == 401
        st["answered"] = bool(st.get("answered")) or reply.status != 0
        st["most_waiting"] = max(st.get("most_waiting", 0), s.pending)
        st.setdefault("sent", 0)
        if not st.get("opened") and s.now - st["since"] >= OPEN_AFTER_MS:
            st["opened"] = True
        if st.get("opened") and _due(st, s.now):
            return st, _alert(st, s, reply, station, at)
        return st, None
    if not st.get("since"):
        return {}, None
    if s.heartbeat is None or s.heartbeat.status != 204 or s.pending > 0:
        return st, None  # answering again, but not yet caught up
    if not st.get("opened"):
        return {}, None  # over before anyone needed telling
    if st.get("next_try") and s.now < st["next_try"]:
        return st, None
    return st, _fixed(st, s, station, at)


def posted(state: dict, post: Post, *, ok: bool, network: bool, now: int) -> dict:
    """The state after the runner tried ``post``. ``network``: it failed for want of a
    connection (rather than Discord refusing it)."""
    st = dict(state)
    if ok:
        if post.kind == "fixed":
            return {}
        st["sent"] = st.get("sent", 0) + 1
        st["last_sent"] = now
        st.pop("next_try", None)
        return st
    st["post_failures"] = st.get("post_failures", 0) + 1
    st["next_try"] = now + RETRY_POST_MS
    if not network:
        st["post_refused"] = True
    return st


def _due(st: dict, now: int) -> bool:
    if st.get("next_try") and now < st["next_try"]:
        return False
    return st.get("last_sent") is None or now - st["last_sent"] >= REPEAT_MS


def _what(reply: Reply, now: int, at: TimeText) -> tuple[str, str]:
    """The title's ending, and what has been happening, as a clause after "Since <time>"."""
    if reply.status == 401:
        return (": the website refuses this station's key",
                f"the website has refused this station's key ({reply.detail or 'no reason given'}). This does not "
                "fix itself: whoever looks after the station runs `meshcorenet doctor` on it, which says what to do")
    if reply.status == 0:
        return " can't reach the website", f"the website has not answered ({reply.error or 'no answer'})"
    if reply.status == 503 and reply.site_reason == "database-limit":
        resets = f", which resets at {at(now + reply.retry_after * 1000)}" if reply.retry_after else ""
        return (": the website's database hit its daily limit",
                f"the website has refused the station: its database has used up its daily limit{resets}")
    if reply.status == 503 and reply.site_reason == "database":
        return ": the website's database is failing", "the website has refused the station: its database is failing"
    return ": the website is refusing the station", f"the website has answered HTTP {reply.status}"


def _alert(st: dict, s: Seen, reply: Reply, station: str, at: TimeText) -> Post:
    n = st.get("sent", 0) + 1
    ending, what = _what(reply, s.now, at)
    lines = [f"Since {at(st['since'])} ({lasting(s.now - st['since'])}) {what}."]
    if s.pending:
        lines.append(f"{s.pending} event{'' if s.pending == 1 else 's'} wait on the station; none is lost, and "
                     f"{'it goes' if s.pending == 1 else 'they go'} up when the website answers again.")
    if s.net:
        lines.append(f"{s.net} is on: the net carries on over the air, and the website will catch up.")
    until = "the website accepts the key again" if reply.status == 401 else "the website answers again"
    lines.append(f"Alert {n}. It repeats every 30 minutes until {until}.")
    return Post("alert", f"MeshCore station {station}{ending}", "\n\n".join(lines), n)


def _fixed(st: dict, s: Seen, station: str, at: TimeText) -> Post:
    since, sent, waited = st["since"], st.get("sent", 0), st.get("most_waiting", 0)
    kept = (f" The {waited} event{'' if waited == 1 else 's'} kept meanwhile "
            f"{'has' if waited == 1 else 'have'} gone up." if waited else "")
    if sent == 0 and st.get("post_failures") and not st.get("post_refused") and not st.get("answered"):
        return Post("fixed", f"MeshCore station {station} is back online",
                    f"From {at(since)} to {at(s.now)} ({lasting(s.now - since)}) the station could reach neither the "
                    "website nor Discord: its own internet connection was most likely down. A net that was on ran "
                    f"on the air.{kept}")
    title = (f"MeshCore station {station}: the website accepts this station's key again" if st.get("refused")
             else f"MeshCore station {station}: the website is answering again")
    told = (f" {sent} alert{' was' if sent == 1 else 's were'} sent." if sent
            else " No alert could be posted meanwhile.")
    return Post("fixed", title, f"The website answered again at {at(s.now)}, after {lasting(s.now - since)} "
                                f"(from {at(since)}).{kept}{told}")


def sample_posts(station: str, at: TimeText, now: int) -> tuple[Post, Post]:
    """What ``meshcorenet alerts test`` posts: a sample alert and a sample "fixed"."""
    note = "\n\nThis is a test from `meshcorenet alerts test`; nothing is wrong."
    st = {"since": now - 25 * 60_000, "sent": 1, "most_waiting": 3}
    sample = Seen(now=now, heartbeat=Reply(0, error="a sample"), heartbeat_failing_since=st["since"], delivery=None,
                  delivery_failing_since=None, pending=3)
    alert = _alert({**st, "sent": 0}, sample, Reply(503, site_reason="database-limit", retry_after=3600), station, at)
    fixed = _fixed(st, sample, station, at)
    return (Post("alert", "TEST: " + alert.title, alert.text + note, alert.count),
            Post("fixed", "TEST: " + fixed.title, fixed.text + note))
