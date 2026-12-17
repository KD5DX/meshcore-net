"""The site adapter against a pretend website that keeps contract v1's rules: signatures and
tokens checked as the site checks them, all-or-nothing batches, a 409 on a reused seq, and
answers forced on purpose (503, 413, 401, a 400 for one event)."""

import asyncio
import json

import pytest
from aiohttp import web
from Crypto.Signature import eddsa

from meshcore_net.contract import check_batch
from meshcore_net.engine import ConsoleCommand
from meshcore_net.runner import console_commands
from meshcore_net.signing import KEY_HEADER, SIGNATURE_HEADER, TIME_HEADER, StationKey, signing_string
from meshcore_net.site import (BACKOFF_MIN_S, RETRY_AFTER_MAX_S, UNAUTHORIZED_RETRY_S, Delivery, Site,
                               check_site_url)
from meshcore_net.store import Event, Store

STATION = "kd5dx-test"
NOW = 1_796_693_400_000
KEY = StationKey.generate()
TOKEN = "a-test-token-0123456789"


def command(n: int, text: str | None = None) -> Event:
    return Event("command", NOW + n, {"from_call": "KJ5HST", "key_fp": "a1b2c3d4e5f6", "text": text or f"NET {n}",
                                      "accepted": True})


class Website:
    """Just enough of mcarc.org's station API, mounted under /club to prove the path that
    is signed is the path that is requested."""

    def __init__(self):
        self.stored: dict[int, str] = {}
        self.batches: list[list[int]] = []
        self.force: list = []  # statuses (or whole responses) to answer with, one per request, before behaving
        self.max_events = 100
        self.refuse_text = "REFUSE"
        self.registered = False
        self.heartbeats: list[dict] = []
        self.who: list[str] = []
        self.console: list[dict] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_route("*", "/club/api/mesh/v1/{endpoint}", self.handle)
        return app

    async def handle(self, request: web.Request) -> web.Response:
        body = await request.read()
        endpoint = request.match_info["endpoint"]
        if endpoint == "register":
            return self.register(request, body)
        who = self.authenticate(request, body)
        if who is None:
            return web.json_response({"error": "unauthorized", "reason": "bad-signature"}, status=401)
        self.who.append(who)
        if self.force:
            forced = self.force.pop(0)
            if isinstance(forced, web.Response):
                return forced
            return web.json_response({"error": "forced"}, status=forced)
        if endpoint == "config":
            if request.headers.get("If-None-Match") == 'W/"1"':
                return web.Response(status=304, headers={"ETag": 'W/"1"'})
            return web.json_response({"schema": 1}, headers={"ETag": 'W/"1"'})
        if endpoint == "heartbeat":
            self.heartbeats.append(json.loads(body))
            return web.Response(status=204)
        if endpoint == "commands":
            return web.json_response({"schema": 1, "commands": self.console}, headers={"Cache-Control": "no-store"})
        return self.events(json.loads(body))

    def authenticate(self, request, body) -> str | None:
        if KEY_HEADER in request.headers:
            if request.headers[KEY_HEADER] != KEY.fingerprint:
                return None
            msg = signing_string(request.method, request.path_qs, request.headers[TIME_HEADER], body).encode()
            try:
                eddsa.new(eddsa.import_public_key(bytes.fromhex(KEY.public_key)), "rfc8032").verify(
                    msg, bytes.fromhex(request.headers[SIGNATURE_HEADER]))
            except ValueError:
                return None
            return "key"
        if request.headers.get("Authorization") == f"Bearer {TOKEN}":
            return "token"
        return None

    def register(self, request, body):
        if self.authenticate(request, body) != "key":
            return web.json_response({"error": "unauthorized", "reason": "unknown-key"}, status=401)
        if self.registered:
            return web.json_response({"status": "registered", "station": STATION})
        return web.json_response({"status": "pending", "fingerprint": KEY.fingerprint}, status=202)

    def events(self, batch):
        events = batch["events"]
        if len(events) > self.max_events:
            return web.json_response({"error": "too-large"}, status=413)
        problems = check_batch(batch, STATION)
        problems += [f"events[{i}].data.text: refused" for i, e in enumerate(events)
                     if e["data"].get("text") == self.refuse_text]
        if problems:
            return web.json_response({"error": "invalid", "problems": problems}, status=400)
        canon = {e["seq"]: json.dumps(e, sort_keys=True) for e in events}
        conflicts = [s for s, c in canon.items() if s in self.stored and self.stored[s] != c]
        if conflicts:
            return web.json_response({"error": "seq-conflict", "conflicts": conflicts,
                                      "max_seq": max(self.stored)}, status=409)
        dup = sum(1 for s in canon if s in self.stored)
        self.stored.update(canon)
        self.batches.append(sorted(canon))
        return web.json_response({"stored": len(canon) - dup, "duplicates": dup})


def serve(test):
    """Run ``test(site, website, store)`` against a pretend website on localhost."""
    async def main():
        website = Website()
        runner = web.AppRunner(website.app())
        await runner.setup()
        tcp = web.TCPSite(runner, "127.0.0.1", 0)
        await tcp.start()
        port = runner.addresses[0][1]
        site = Site(f"http://127.0.0.1:{port}/club/", STATION, key=KEY, clock=lambda: NOW / 1000)
        try:
            await test(site, website, Store(":memory:"))
        finally:
            await site.close()
            await runner.cleanup()
    asyncio.run(main())


async def drain(d: Delivery, max_steps: int = 50) -> list[float]:
    waits = []
    for _ in range(max_steps):
        w = await d.step()
        if w is None:
            return waits
        waits.append(w)
        if w:  # a wait means the website is down or refused us: stop, as the runner would wait
            return waits
    raise AssertionError("delivery never finished")


# ---- the address ---------------------------------------------------------------------------

@pytest.mark.parametrize("url, base", [
    ("https://mcarc.org", "https://mcarc.org"),
    ("https://mcarc.org/", "https://mcarc.org"),
    ("https://club.example/sub/", "https://club.example/sub"),
    ("http://localhost:4321", "http://localhost:4321"),
    ("http://127.0.0.1:8787/", "http://127.0.0.1:8787"),
])
def test_website_addresses(url, base):
    assert check_site_url(url) == base


@pytest.mark.parametrize("url", ["http://mcarc.org", "mcarc.org", "ftp://mcarc.org", "https://mcarc.org/?x=1", ""])
def test_refused_addresses(url):
    with pytest.raises(ValueError):
        check_site_url(url)


# ---- the calls -----------------------------------------------------------------------------

def test_a_signed_request_verifies_on_the_website_under_a_path_prefix():
    async def t(site, website, store):
        a = await site.config()
        assert a.status == 200 and a.etag == 'W/"1"' and website.who == ["key"]
        assert (await site.config(a.etag)).status == 304
    serve(t)


def test_a_token_request_carries_the_bearer_header():
    async def t(site, website, store):
        site.key, site.token = None, TOKEN
        assert (await site.heartbeat({"at": NOW, "radio": {"connected": True}})).status == 204
        assert website.who == ["token"]
        assert website.heartbeats[0]["station"] == STATION and website.heartbeats[0]["schema"] == 1
        site.token = "wrong-token-0123456789"
        a = await site.config()
        assert a.status == 401 and "bad-signature" in a.reason
    serve(t)


def test_registration_is_pending_then_registered():
    async def t(site, website, store):
        a = await site.register()
        assert (a.status, a.body) == (202, {"status": "pending", "fingerprint": KEY.fingerprint})
        website.registered = True
        assert (await site.register()).body == {"status": "registered", "station": STATION}
    serve(t)


def test_no_answer_is_status_0_with_the_error():
    async def t():
        site = Site("http://127.0.0.1:9/", STATION, key=KEY, timeout_s=2)
        a = await site.config()
        await site.close()
        assert a.status == 0 and a.error and "no answer" in a.reason
    asyncio.run(t())


# ---- delivering the outbox -----------------------------------------------------------------

def test_the_outbox_is_delivered_in_order_and_then_idle():
    async def t(site, website, store):
        store.commit({}, [command(i) for i in range(1, 6)], NOW)
        assert await drain(Delivery(store, site)) == [0]
        assert website.batches == [[1, 2, 3, 4, 5]] and store.pending_count() == 0
    serve(t)


def test_a_website_that_is_down_keeps_everything_and_backs_off_then_drains_without_gaps():
    async def t(site, website, store):
        store.commit({}, [command(i) for i in range(1, 4)], NOW)
        d = Delivery(store, site)
        website.force = [503, 503]
        assert await d.step() == BACKOFF_MIN_S
        assert await d.step() == BACKOFF_MIN_S * 2 and not d.online
        store.commit({}, [command(4)], NOW)  # the net goes on meanwhile
        assert await drain(d) == [0]
        assert sorted(website.stored) == [1, 2, 3, 4] and d.online and d.backoff_s == 0
    serve(t)


def test_a_seq_conflict_renumbers_above_the_websites_highest_and_resends():
    async def t(site, website, store):
        website.stored = {1: "an older event", 2: "another", 7: "the website's highest"}
        store.commit({}, [command(i) for i in range(1, 4)], NOW)
        assert await drain(Delivery(store, site)) == [0, 0]
        assert website.batches == [[8, 9, 10]]
        assert [json.loads(website.stored[s])["data"]["text"] for s in (8, 9, 10)] == ["NET 1", "NET 2", "NET 3"]
    serve(t)


def test_one_event_the_website_refuses_is_set_aside_and_the_rest_are_delivered():
    async def t(site, website, store):
        store.commit({}, [command(1), command(2, "REFUSE"), command(3)], NOW)
        await drain(Delivery(store, site))
        assert sorted(website.stored) == [1, 3]
        aside = [r for r in store.recent(5) if r["set_aside"]]
        assert [r["seq"] for r in aside] == [2] and "refused" in aside[0]["set_aside"]
    serve(t)


def test_an_event_that_breaks_the_contract_is_set_aside_before_sending():
    async def t(site, website, store):
        bad = Event("net.changed", NOW, {"net": "someone-else:1796693400000", "closes_at": NOW})
        store.commit({}, [command(1), bad, command(3)], NOW)
        await drain(Delivery(store, site))
        assert website.batches == [[1, 3]]
        assert "belongs to another station" in store.recent(5)[1]["set_aside"]
    serve(t)


def test_too_large_shrinks_the_batch():
    async def t(site, website, store):
        website.max_events = 2
        store.commit({}, [command(i) for i in range(1, 6)], NOW)
        await drain(Delivery(store, site))
        assert sorted(website.stored) == [1, 2, 3, 4, 5]
        assert all(len(b) <= 2 for b in website.batches)
    serve(t)


def test_a_refused_credential_keeps_everything_and_waits_a_minute():
    async def t(site, website, store):
        store.commit({}, [command(1)], NOW)
        site.key, site.token = None, "not-the-token-0123456789"
        d = Delivery(store, site)
        assert await d.step() == UNAUTHORIZED_RETRY_S
        assert store.pending_count() == 1 and "401" in d.last.reason
    serve(t)


def test_the_signature_covers_the_exact_body_bytes():
    """Non-ASCII text survives the trip, and the website verifies the bytes actually sent."""
    async def t(site, website, store):
        store.commit({}, [command(1, "NET ÉMOJI 📡")], NOW)
        await drain(Delivery(store, site))
        assert json.loads(website.stored[1])["data"]["text"] == "NET ÉMOJI 📡"
    serve(t)


def test_console_commands_are_fetched_with_a_signed_get():
    async def test(site, website, store):
        website.console = [{"id": 3, "text": "NET CLOSE", "by": "KJ5HST", "created_at": NOW}]
        a = await site.commands()
        assert a.status == 200 and website.who == ["key"]
        assert console_commands(a.body) == [ConsoleCommand(3, "NET CLOSE", "KJ5HST")]
    serve(test)


def test_a_malformed_commands_answer_yields_no_commands():
    assert console_commands(None) == []
    assert console_commands({"commands": "NET OPEN"}) == []
    assert console_commands({"commands": [{"id": True, "text": "NET OPEN", "by": "X"},
                                          {"id": 2, "text": None, "by": "X"}, "NET STOP",
                                          {"id": 4, "text": "NET STOP", "by": "KJ5HST"}]}) == [
        ConsoleCommand(4, "NET STOP", "KJ5HST")]


# ---- the website's database refusing (contract 1.13) -----------------------------------------

def refused(reason: str | None, retry_after: str | None = None) -> web.Response:
    """A 503 as mcarc.org sends one from 1.13."""
    body = {"error": "unavailable", "detail": "events: D1 batch failed"} | ({"reason": reason} if reason else {})
    return web.json_response(body, status=503, headers={"Retry-After": retry_after} if retry_after else {})


def test_the_database_limit_holds_deliveries_until_the_reset_the_website_gives():
    async def t(site, website, store):
        store.commit({}, [command(1), command(2)], NOW)
        d = Delivery(store, site)
        website.force = [refused("database-limit", "4800")]
        assert await d.step() == 4800  # 1 h 20 min: until midnight UTC, not every 5 s to 5 min
        assert d.last.retry_after == 4800 and d.last.site_reason == "database-limit"
        assert store.pending_count() == 2 and d.backoff_s == 0
        assert await drain(d) == [0] and sorted(website.stored) == [1, 2]
    serve(t)


@pytest.mark.parametrize("header, wait", [
    ("999999", RETRY_AFTER_MAX_S),  # never longer than a day
    ("0", BACKOFF_MIN_S),  # never a busy loop
    ("Wed, 21 Oct 2026 07:28:00 GMT", BACKOFF_MIN_S),  # the date form: not ours; back off as usual
    ("soon", BACKOFF_MIN_S),
])
def test_a_retry_after_is_bounded_and_only_whole_seconds_count(header, wait):
    async def t(site, website, store):
        store.commit({}, [command(1)], NOW)
        website.force = [refused("database-limit", header)]
        assert await Delivery(store, site).step() == wait
    serve(t)


def test_another_database_failure_backs_off_as_before_and_says_why():
    async def t(site, website, store):
        store.commit({}, [command(1)], NOW)
        d = Delivery(store, site)
        website.force = [refused("database")]
        assert await d.step() == BACKOFF_MIN_S
        assert d.last.site_reason == "database" and d.last.retry_after is None
        assert "HTTP 503 database" in d.last.reason
    serve(t)


def test_failing_since_is_the_first_failure_and_ends_with_a_delivery():
    async def t(site, website, store):
        clock = [NOW / 1000]
        store.commit({}, [command(1)], NOW)
        d = Delivery(store, site, clock=lambda: clock[0])
        assert d.failing_since is None
        website.force = [503, 503]
        await d.step()
        assert d.failing_since == NOW
        clock[0] += 60
        await d.step()
        assert d.failing_since == NOW  # still the first
        clock[0] += 60
        assert await d.step() == 0 and d.failing_since is None
    serve(t)


def test_a_refused_credential_counts_as_failing():
    async def t(site, website, store):
        store.commit({}, [command(1)], NOW)
        site.key, site.token = None, "not-the-token-0123456789"
        d = Delivery(store, site, clock=lambda: NOW / 1000)
        await d.step()
        assert d.failing_since == NOW and d.last.status == 401
    serve(t)
