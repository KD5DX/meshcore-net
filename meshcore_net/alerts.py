"""Where the station's watchdog (watchdog.py) posts: the club's Discord channel, through a
webhook kept in ``alerts.secret``, readable by the station's account only, like ``panel.secret``.

The webhook address is a secret: whoever holds it can post to the channel as the club. So it is
never logged, never in ``status.json``, and never on the command line: ``meshcorenet alerts
discord`` reads it from the terminal without an echo, or from a pipe.

Only Discord's own webhook addresses are accepted, matched whole: ``https://discord.com`` (or
``discordapp.com``) ``/api/webhooks/<id>/<token>``, with no user, port, query or anything after.
A host that merely starts like Discord's (``discord.com.evil.example``) is refused, because this
address is where the station sends what it posts. The file is checked again each time it is
read, so a hand-edited address is refused too.

A mention goes in the message's ``content``, the only place Discord resolves one; inside an
embed it is plain text. ``allowed_mentions`` is always sent, so nothing in a message can ping
anyone the mention does not name.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp

from .watchdog import Post

log = logging.getLogger("meshcorenet.alerts")

ALERTS_FILE = "alerts.secret"
WEBHOOK = re.compile(r"https://(?:discord\.com|discordapp\.com)/api/(?:v\d+/)?webhooks/\d+/[A-Za-z0-9_-]+")
ROLE = re.compile(r"<@&(\d+)>")
RED, GREEN = 0xB91C1C, 0x15803D
TITLE_MAX, DESCRIPTION_MAX = 256, 4096
TIMEOUT_S = 20


class AlertsError(ValueError):
    pass


@dataclass(frozen=True)
class Target:
    webhook: str = field(repr=False)
    mention: str = ""


def check_webhook(url: str) -> str:
    u = (url or "").strip()
    if not WEBHOOK.fullmatch(u):
        raise AlertsError("not a Discord webhook address: it must be https://discord.com/api/webhooks/<id>/<token>, "
                          "as Discord's channel settings (Integrations, Webhooks, Copy Webhook URL) give it")
    return u


def check_mention(mention: str) -> str:
    m = (mention or "").strip()
    if m and not ROLE.fullmatch(m) and m not in ("@here", "@everyone"):
        raise AlertsError("a mention is a role, written <@&ROLE_ID>, or @here or @everyone")
    return m


def write_alerts(home: Path, webhook: str, mention: str, *, now: int) -> Path:
    """Write ``alerts.secret`` readable by its owner only, replacing any old one whole."""
    body = {"discord": check_webhook(webhook), "mention": check_mention(mention), "set_at": now}
    path = Path(home) / ALERTS_FILE
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(body, f)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def load_alerts(home: Path) -> Target | None:
    """The Discord target; None when no alerts are set. Raises AlertsError for a file that is
    there but unusable, which must not pass for "no alerts"."""
    path = Path(home) / ALERTS_FILE
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as e:
        raise AlertsError(f"{path} cannot be read ({type(e).__name__})") from None
    try:
        body = json.loads(raw)
    except ValueError:
        raise AlertsError(f"{path} is not what `meshcorenet alerts discord` writes") from None
    if not isinstance(body, dict):
        raise AlertsError(f"{path} is not what `meshcorenet alerts discord` writes")
    return Target(check_webhook(str(body.get("discord", ""))), check_mention(str(body.get("mention", ""))))


def remove_alerts(home: Path) -> bool:
    path = Path(home) / ALERTS_FILE
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def message(p: Post, mention: str) -> dict:
    """The Discord message: one embed, red for an alert and green for fixed."""
    role = ROLE.fullmatch(mention or "")
    if role:
        head: dict = {"content": mention, "allowed_mentions": {"parse": [], "roles": [role.group(1)]}}
    elif mention in ("@here", "@everyone"):
        head = {"content": mention, "allowed_mentions": {"parse": ["everyone"]}}
    else:
        head = {"allowed_mentions": {"parse": []}}
    embed = {"title": p.title[:TITLE_MAX], "description": p.text[:DESCRIPTION_MAX],
             "color": GREEN if p.kind == "fixed" else RED}
    return head | {"embeds": [embed]}


async def post(webhook: str, p: Post, mention: str, *, timeout_s: float = TIMEOUT_S) -> tuple[bool, bool]:
    """Post ``p``. Returns (posted, failed for want of a connection). The address is not
    checked here (``load_alerts`` did), and never logged."""
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_s)) as session:
            async with session.post(webhook, params={"wait": "true"}, json=message(p, mention),
                                    allow_redirects=False) as r:
                if 200 <= r.status < 300:
                    return True, False
                log.error("Discord refused the station's alert: HTTP %d (`meshcorenet alerts test` checks the webhook)",
                          r.status)
                return False, False
    except (aiohttp.ClientError, TimeoutError, OSError) as e:
        log.warning("could not reach Discord to post the station's alert (%s)", type(e).__name__)
        return False, True
