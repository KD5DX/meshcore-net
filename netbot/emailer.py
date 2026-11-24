"""Email the plain-text report. Winlink users can be included as CALL@winlink.org.

Winlink only accepts internet mail from senders on the recipient's whitelist, so ask
Winlink recipients to add the bot's sender address to their whitelist.
"""

from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage

from .config import Config


def build_message(cfg: Config, rep: dict, text: str) -> EmailMessage:
    n = rep["net"]
    msg = EmailMessage()
    msg["From"] = cfg.email.sender
    msg["To"] = ", ".join(cfg.email.to)
    msg["Subject"] = cfg.email.subject.format(net=n["name"], date=n["date"], id=n["id"])
    msg.set_content(text)  # plain text only: keeps it small for Winlink over RF
    return msg


def send(cfg: Config, msg: EmailMessage, timeout: float = 30) -> str:
    e = cfg.email
    if e.smtp_port == 465:
        server = smtplib.SMTP_SSL(e.smtp_host, e.smtp_port, timeout=timeout, context=ssl.create_default_context())
    else:
        server = smtplib.SMTP(e.smtp_host, e.smtp_port, timeout=timeout)
    with server:
        if e.smtp_port != 465 and e.starttls:
            server.starttls(context=ssl.create_default_context())
        if e.username:
            if not cfg.smtp_password:
                raise RuntimeError(f"SMTP password not set: export {e.password_env}=...")
            server.login(e.username, cfg.smtp_password)
        server.send_message(msg)
    return f"sent to {len(e.to)} recipient(s)"
