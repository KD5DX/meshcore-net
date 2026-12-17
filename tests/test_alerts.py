"""Where the watchdog posts: the webhook's allow-list, the owner-only file it is kept in, the
Discord message, and the post itself against a pretend Discord on localhost."""

import asyncio
import json
import os
import stat

import pytest
from aiohttp import web

from meshcore_net.alerts import (ALERTS_FILE, AlertsError, check_mention, check_webhook, load_alerts, message, post,
                                 remove_alerts, write_alerts)
from meshcore_net.watchdog import Post

HOOK = "https://discord.com/api/webhooks/123456789012345678/AbC-dEf_123"


@pytest.mark.parametrize("url", [
    HOOK,
    "https://discordapp.com/api/webhooks/1/x",
    "https://discord.com/api/v10/webhooks/1/x-y_z",
    f"  {HOOK}\n",  # pasted with spaces around it
])
def test_discords_own_webhook_addresses_are_accepted(url):
    assert check_webhook(url) == url.strip()


@pytest.mark.parametrize("url", [
    "https://discord.com.evil.example/api/webhooks/1/x",  # a host that only starts like Discord's
    "https://evil.example/discord.com/api/webhooks/1/x",
    "https://discord.com@evil.example/api/webhooks/1/x",
    "https://evil.example\\@discord.com/api/webhooks/1/x",
    "https://evil.example/@discord.com/api/webhooks/1/x",
    "https://ptb.discord.com/api/webhooks/1/x",
    "https://discord.com:8443/api/webhooks/1/x",
    "http://discord.com/api/webhooks/1/x",
    "https://discord.com/api/webhooks/1/x?thread_id=2",
    "https://discord.com/api/webhooks/1/x#y",
    "https://discord.com/api/webhooks/x/y",
    "https://discord.com/api/webhooks/1/x/extra",
    "https://discord.com/api/webhooks/1/x y",
    "https://DISCORD.com/api/webhooks/1/x",
    "",
])
def test_anything_else_is_refused(url):
    with pytest.raises(AlertsError):
        check_webhook(url)


@pytest.mark.parametrize("mention, ok", [
    ("", True), ("<@&123456789>", True), ("@here", True), ("@everyone", True),
    ("@Net Control", False), ("<@123>", False), ("<@&abc>", False),
])
def test_a_mention_is_a_role_or_here_or_everyone(mention, ok):
    if ok:
        assert check_mention(mention) == mention
    else:
        with pytest.raises(AlertsError):
            check_mention(mention)


def test_the_webhook_is_kept_readable_by_the_station_only_and_read_back(tmp_path):
    path = write_alerts(tmp_path, HOOK, "<@&42>", now=1)
    assert path == tmp_path / ALERTS_FILE
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    target = load_alerts(tmp_path)
    assert (target.webhook, target.mention) == (HOOK, "<@&42>")
    assert HOOK not in repr(target)  # never printed by accident
    assert remove_alerts(tmp_path) and load_alerts(tmp_path) is None and not remove_alerts(tmp_path)


def test_no_file_is_no_alerts_and_a_bad_file_is_refused_not_used(tmp_path):
    assert load_alerts(tmp_path) is None
    (tmp_path / ALERTS_FILE).write_text(json.dumps({"discord": "https://discord.com.evil.example/api/webhooks/1/x"}))
    with pytest.raises(AlertsError):
        load_alerts(tmp_path)
    (tmp_path / ALERTS_FILE).write_text("not json")
    with pytest.raises(AlertsError):
        load_alerts(tmp_path)


def test_writing_refuses_a_bad_address_and_keeps_the_old_one(tmp_path):
    write_alerts(tmp_path, HOOK, "", now=1)
    with pytest.raises(AlertsError):
        write_alerts(tmp_path, "https://evil.example/api/webhooks/1/x", "", now=2)
    assert load_alerts(tmp_path).webhook == HOOK


def test_the_message_is_an_embed_red_for_an_alert_green_for_fixed_and_a_mention_only_in_content():
    alert = message(Post("alert", "T", "body", 1), "<@&42>")
    assert alert["content"] == "<@&42>" and alert["allowed_mentions"] == {"parse": [], "roles": ["42"]}
    assert alert["embeds"] == [{"title": "T", "description": "body", "color": 0xB91C1C}]
    fixed = message(Post("fixed", "T", "body"), "")
    assert "content" not in fixed and fixed["allowed_mentions"] == {"parse": []}
    assert fixed["embeds"][0]["color"] == 0x15803D
    assert message(Post("alert", "T", "x"), "@here")["allowed_mentions"] == {"parse": ["everyone"]}
    long = message(Post("alert", "t" * 300, "d" * 5000), "")["embeds"][0]
    assert len(long["title"]) == 256 and len(long["description"]) == 4096


def discord(status: int):
    """Run ``test(url, received)`` against a pretend Discord answering ``status``."""
    def wrap(test):
        async def main():
            received: list = []

            async def hook(request: web.Request) -> web.Response:
                received.append((request.query.get("wait"), await request.json()))
                return web.Response(status=status)
            app = web.Application()
            app.router.add_post("/api/webhooks/1/x", hook)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            try:
                await test(f"http://127.0.0.1:{runner.addresses[0][1]}/api/webhooks/1/x", received)
            finally:
                await runner.cleanup()
        asyncio.run(main())
    return wrap


def test_a_post_discord_takes_is_ok():
    @discord(204)
    async def t(url, received):
        assert await post(url, Post("alert", "T", "b", 1), "") == (True, False)
        assert received[0][0] == "true" and received[0][1]["embeds"][0]["title"] == "T"


def test_a_post_discord_refuses_is_not_a_network_failure(caplog):
    @discord(404)
    async def t(url, received):
        assert await post(url, Post("alert", "T", "b", 1), "") == (False, False)
    assert "404" in caplog.text and "webhooks" not in caplog.text  # the address is never logged


def test_no_connection_is_a_network_failure(caplog):
    async def t():
        assert await post("http://127.0.0.1:9/api/webhooks/1/secret-token", Post("alert", "T", "b"), "",
                          timeout_s=2) == (False, True)
    asyncio.run(t())
    assert "secret-token" not in caplog.text
