"""Post a net summary to a Discord channel through a webhook (no bot account needed)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid
from pathlib import Path

USER_AGENT = "netbot/0.1 (MeshCore net reporter)"  # Discord rejects urllib's default agent


def _clip(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def build_payload(rep: dict, link: str = "", username: str = "Mesh Net Bot") -> dict:
    n, s = rep["net"], rep["stats"]
    hist = " · ".join(f"{h} hop{'s' if h != '1' else ''}: {k}" if h != "0" else f"direct: {k}"
                      for h, k in s["hop_histogram"].items()) or "no hop data"
    desc = f"**{s['checkins']}** stations checked in"
    if s["avg_hops"] is not None:
        desc += f" · avg **{s['avg_hops']}** hops (max {s['max_hops']})"
    if s["receptions"]:
        desc += f"\n{s['multi_path']} heard via 2+ paths, {s['single_path']} via a single path"
    fields = [{"name": "Hops", "value": hist, "inline": False}]
    if rep["repeater_use"]:
        top = ", ".join(f"{r['name']} ({r['checkins']})" for r in rep["repeater_use"][:6])
        fields.append({"name": "Busiest repeaters", "value": _clip(top, 1024), "inline": False})
    for title, items in (
        ("Missing regulars", [m["station"] for m in rep["missing_regulars"]]),
        ("Quiet repeaters", [q["name"] for q in rep["quiet_repeaters"]]),
        ("New stations", rep["new_stations"]),
        ("Not on map", [c["station"] for c in rep["checkins"] if c["lat"] is None]),
    ):
        if items:
            fields.append({"name": title, "value": _clip(", ".join(items), 1024), "inline": True})
    if s["traffic"]:
        tfc = ", ".join(c["station"] for c in rep["checkins"] if c["traffic"])
        fields.append({"name": "Traffic listed", "value": _clip(tfc, 1024), "inline": True})
    worrying = rep["missing_regulars"] or rep["quiet_repeaters"]
    embed = {
        "title": _clip(f"{n['name']} · Net #{n['id']} · {n['date']}", 256),
        "description": _clip(desc, 4096),
        "color": 0xE0731B if worrying else 0x1A7F37,
        "fields": fields[:25],
        "footer": {"text": f"{n['mode']} mode · {n['minutes'] or 0} min · status {n['status']}"},
    }
    if link:
        embed["url"] = link
    return {"username": username, "embeds": [embed], "allowed_mentions": {"parse": []}}


def post(webhook_url: str, payload: dict, attachment: Path | None = None, timeout: float = 20) -> str:
    """Send the webhook. Returns a short status string; raises on HTTP errors."""
    if attachment is None:
        body = json.dumps(payload).encode()
        ctype = "application/json"
    else:
        boundary = uuid.uuid4().hex
        parts = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\n'
            f"Content-Type: application/json\r\n\r\n".encode() + json.dumps(payload).encode() + b"\r\n",
            f'--{boundary}\r\nContent-Disposition: form-data; name="files[0]"; filename="{attachment.name}"\r\n'
            f"Content-Type: text/html\r\n\r\n".encode() + attachment.read_bytes() + b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
        body = b"".join(parts)
        ctype = f"multipart/form-data; boundary={boundary}"
    req = urllib.request.Request(webhook_url, data=body, method="POST",
                                 headers={"Content-Type": ctype, "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        raise RuntimeError(f"Discord webhook failed: HTTP {e.code} {detail}") from e
