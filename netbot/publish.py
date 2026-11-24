"""After a net closes: write report files, then post to Discord, email, and the website hook."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import discord, emailer
from .config import Config
from .report import build_index, build_net_report, render_text
from .store import Store
from .webpage import render_index_html, render_net_html

log = logging.getLogger("netbot.publish")


@dataclass
class PublishResult:
    files: list[Path] = field(default_factory=list)
    outcomes: list[str] = field(default_factory=list)


def report_link(cfg: Config, net_id: int) -> str:
    base = cfg.publish.public_url.rstrip("/")
    return f"{base}/net-{net_id:04d}.html" if base else ""


def write_reports(cfg: Config, net_id: int) -> tuple[dict, str, list[Path]]:
    store = Store(cfg.storage.db_path)
    try:
        rep = build_net_report(store, net_id, cfg)
        index = build_index(store, cfg)
    finally:
        store.close()
    out = Path(cfg.storage.report_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = out / f"net-{net_id:04d}"
    text = render_text(rep, report_link(cfg, net_id))
    files = {
        stem.with_suffix(".json"): json.dumps(rep, indent=1),
        stem.with_suffix(".txt"): text,
        stem.with_suffix(".html"): render_net_html(rep),
        out / "index.html": render_index_html(index),
    }
    for path, content in files.items():
        path.write_text(content, encoding="utf-8")
    return rep, text, list(files)


def publish_net(cfg: Config, net_id: int, *, post: bool = True, dry_run: bool = False) -> PublishResult:
    rep, text, files = write_reports(cfg, net_id)
    result = PublishResult(files=files)
    status = rep["net"]["status"]
    if not post:
        return result
    if status == "stood_down":
        result.outcomes.append("net was stood down: reports written locally, nothing posted")
        return result

    link = report_link(cfg, net_id)
    html_file = next(f for f in files if f.name.startswith("net-") and f.suffix == ".html")

    # Run the website upload before announcing, so the link works when people click it.
    if cfg.publish.command:
        env = {**os.environ, "NETBOT_NET_ID": str(net_id), "NETBOT_REPORT_DIR": str(Path(cfg.storage.report_dir)),
               "NETBOT_HTML": str(html_file), "NETBOT_TXT": str(html_file.with_suffix(".txt"))}
        if dry_run:
            result.outcomes.append(f"would run: {cfg.publish.command}")
        else:
            try:
                p = subprocess.run(cfg.publish.command, shell=True, env=env, capture_output=True, text=True,
                                   timeout=300)
                result.outcomes.append(f"publish command exit {p.returncode}"
                                       + (f": {p.stderr.strip()[:200]}" if p.returncode else ""))
            except subprocess.TimeoutExpired:
                result.outcomes.append("publish command timed out")

    if cfg.discord.webhook_url:
        payload = discord.build_payload(rep, link, cfg.discord.username)
        attach = html_file if (cfg.discord.attach_map and not link) else None
        if dry_run:
            result.outcomes.append("discord payload:\n" + json.dumps(payload, indent=1)
                                   + (f"\n(+ attachment {attach.name})" if attach else ""))
        else:
            try:
                result.outcomes.append("discord: " + discord.post(cfg.discord.webhook_url, payload, attach))
            except Exception as e:  # noqa: BLE001
                result.outcomes.append(f"discord: FAILED {e}")

    if cfg.email.enabled:
        msg = emailer.build_message(cfg, rep, text)
        if dry_run:
            result.outcomes.append(f"email to {msg['To']}: {msg['Subject']} ({len(text)} chars)")
        else:
            try:
                result.outcomes.append("email: " + emailer.send(cfg, msg))
            except Exception as e:  # noqa: BLE001
                result.outcomes.append(f"email: FAILED {e}")

    for o in result.outcomes:
        log.info(o)
    return result
