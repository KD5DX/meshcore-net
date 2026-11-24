import asyncio
import hmac
import json
from hashlib import sha256

from Crypto.Cipher import AES

from netbot.config import Config
from netbot.discord import build_payload
from netbot.models import NODE_COMPANION, NODE_REPEATER, Node, Reception
from netbot.observers import ObserverDecoder
from netbot.parse import msg_hash
from netbot.report import build_index, build_net_report, render_text
from netbot.store import Store
from netbot.webpage import render_index_html, render_net_html

T0 = 1_790_000_000.0


def make_store(cfg):
    s = Store(":memory:")
    s.set_meta("bot", {"name": "NetBot", "lat": 39.104321, "lon": -94.581234})
    s.upsert_node(Node("21" + "00" * 31, "Water Tower", NODE_REPEATER, 39.181234, -94.53, T0))
    s.upsert_node(Node("a5" + "00" * 31, "Hilltop", NODE_REPEATER, 39.12, -94.30, T0))
    s.upsert_node(Node("c0" + "11" * 31, "K1ABC Pat", NODE_COMPANION, 39.256789, -94.512345, T0))
    return s


def add_net(s, opened, stations, path_for):
    nid = s.open_net("Test Net", "auto", "test", opened)
    for i, (station, node) in enumerate(stations):
        at = opened + 60 + i
        body = f"{station} checking in"
        mh = msg_hash(int(at), f"{node}: {body}")
        for path in path_for(station):
            s.add_reception(nid, Reception(mh, node, at, path, "local", 5.5, -90))
        s.add_checkin(nid, station, node, body, at, hops=len(path_for(station)[0]) if path_for(station) else None,
                      msg_hash=mh)
    s.close_net(nid, opened + 1500, "closed")
    return nid


def test_report_paths_history_and_privacy():
    cfg = Config()
    s = make_store(cfg)
    everyone = [("K1ABC", "K1ABC Pat"), ("W0XYZ", "W0XYZ Sam"), ("N0QRS", "N0QRS Lee")]
    old_paths = {"K1ABC": [["21"]], "W0XYZ": [["a5", "21"]], "N0QRS": [[]]}
    for w in (3, 2, 1):
        add_net(s, T0 - w * 7 * 86400, everyone, lambda st: old_paths[st])
    # tonight: Hilltop is quiet, W0XYZ missing, K1ABC heard two ways, a newcomer arrives
    tonight = add_net(s, T0, [("K1ABC", "K1ABC Pat"), ("N0QRS", "N0QRS Lee"), ("KC0VWX", "KC0VWX Drew")],
                      lambda st: {"K1ABC": [["21"], []]}.get(st, [[]]))
    rep = build_net_report(s, tonight, cfg)

    k1 = rep["checkins"][0]
    assert k1["station"] == "K1ABC" and k1["path_count"] == 2
    assert k1["routes"] == ["direct", "Water Tower"]
    assert (k1["lat"], k1["lon"]) == (39.26, -94.51)  # rounded for publishing
    assert k1["paths"][1]["points"][0] == [39.26, -94.51]
    assert k1["paths"][1]["points"][1] == [39.181, -94.53]
    assert k1["paths"][1]["complete"]
    assert [m["station"] for m in rep["missing_regulars"]] == ["W0XYZ"]
    assert rep["new_stations"] == ["KC0VWX"]
    assert [q["name"] for q in rep["quiet_repeaters"]] == ["Hilltop"]
    assert rep["stats"]["multi_path"] == 1
    assert (rep["bot"]["lat"], rep["bot"]["lon"]) == (39.1, -94.58)  # home node: member-level rounding

    text = render_text(rep, "https://example.org/net/net-0004.html")
    assert "Missing regulars  W0XYZ" in text and "Hilltop" in text
    assert all(len(line) <= 72 for line in text.splitlines())
    text.encode("ascii")

    idx = build_index(s, cfg)
    assert len(idx["nets"]) == 4 and idx["links"]
    assert "<script" in render_index_html(idx)


def test_html_escapes_member_text():
    cfg = Config()
    s = make_store(cfg)
    nid = s.open_net("Test Net", "auto", "test", T0)
    s.add_checkin(nid, "K1ABC", "K1ABC Pat", "</script><img src=x onerror=alert(1)>", T0 + 5)
    s.close_net(nid, T0 + 60, "closed")
    page = render_net_html(build_net_report(s, nid, cfg))
    assert "<img src=x" not in page
    data = page.split('<script id="data" type="application/json">')[1].split("</script>")[0]
    assert json.loads(data)["checkins"][0]["text"].startswith("</script>")


def test_discord_payload_limits():
    cfg = Config()
    s = make_store(cfg)
    nid = add_net(s, T0, [(f"K{i}ABC", f"K{i}ABC") for i in range(200)], lambda st: [[]])
    p = build_payload(build_net_report(s, nid, cfg), "https://example.org/x.html")
    e = p["embeds"][0]
    assert len(e["title"]) <= 256 and len(e["fields"]) <= 25
    assert all(len(f["value"]) <= 1024 for f in e["fields"])
    assert p["allowed_mentions"] == {"parse": []}


def _grp_txt_packet(secret: bytes, ts: int, text: str, path: bytes) -> str:
    """Build an encrypted MeshCore group-text packet the way the library's parser expects it."""
    plain = ts.to_bytes(4, "little") + b"\x00" + text.encode()
    plain += b"\x00" * (-len(plain) % 16)
    cipher = AES.new(secret, AES.MODE_ECB).encrypt(plain)
    mac = hmac.new(secret, cipher, sha256).digest()[:2]
    payload = bytes.fromhex(sha256(secret).hexdigest()[:2]) + mac + cipher
    header = (5 << 2) | 1  # GRP_TXT, flood
    return (bytes([header, len(path)]) + path + payload).hex()


def test_observer_decoder_matches_channel_message_hash():
    secret = sha256(b"#club-net").digest()[:16]
    ts, text = 1_790_000_123, "K1ABC Pat: K1ABC checking in"
    raw = _grp_txt_packet(secret, ts, text, bytes.fromhex("21a5"))
    dec = ObserverDecoder("#club-net", secret)
    rec = asyncio.run(dec.decode(raw, observer="c0ffee", snr=6.25, rssi=-88))
    assert isinstance(rec, Reception)
    assert rec.msg_hash == msg_hash(ts, text)  # links observer copies to the check-in
    assert rec.path == ["21", "a5"] and rec.sender == "K1ABC Pat" and rec.observer == "c0ffee"

    other = _grp_txt_packet(sha256(b"#other").digest()[:16], ts, text, b"")
    assert asyncio.run(dec.decode(other, observer="c0ffee")) is None
