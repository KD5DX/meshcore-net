"""The station's contract check against the website's fixtures, and against the website's
own validator when a mcarc checkout is available (MCARC_DIR)."""

import copy
import json
import os
import subprocess
from pathlib import Path

import pytest

from meshcore_net.contract import check_batch

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = json.loads((ROOT / "docs/contract/fixtures/net-1.json").read_text())
STATION = FIXTURE["station"]
DELETE = object()


def batch(i: int) -> dict:
    return copy.deepcopy(FIXTURE["batches"][i])


def mutated(b: int, e: int, key: str, value) -> dict:
    """Fixture batch ``b`` with ``events[e].data[key]`` (or a dotted path) set or deleted."""
    body = batch(b)
    target = body["events"][e]
    parts = key.split(".")
    for p in parts[:-1]:
        target = target[int(p)] if p.isdigit() else target[p]
    if value is DELETE:
        del target[parts[-1]]
    else:
        target[parts[-1]] = value
    return body


def console_batch(**data) -> dict:
    """A batch holding one ``console.command``: the result of a website console command."""
    body = batch(0)
    fields = {"id": 7, "by": "KJ5HST", "text": "NET OPEN 30", "reply": "Open net open until 8:00 PM.", **data}
    body["events"] = [{"seq": 1, "type": "console.command", "at": body["events"][0]["at"],
                       "data": {k: v for k, v in fields.items() if v is not DELETE}}]
    return body


def opened_batch(**data) -> dict:
    """Fixture batch 1 with its ``net.opened`` changed: each key set, or removed with DELETE."""
    body = batch(0)
    target = body["events"][0]["data"]
    for k, v in data.items():
        if v is DELETE:
            target.pop(k, None)
        else:
            target[k] = v
    return body


def entered_batch() -> dict:
    """Fixture batch 2's check-in as one an officer typed on the console (1.12): the station's node
    is the sender, ``by`` is who entered it, and there are no hops."""
    body = mutated(1, 0, "data.by", "KJ5HST")
    body["events"][0]["data"].update(sender="KD5DX NetBot", text="!net qni N0CALL Alex Castroville el09", hops=None)
    return body


# An ARES net a coordinator activated (1.7 record): an emergency net has no slug or date.
ACTIVATED = dict(kind="emergency", net_slug=DELETE, date=DELETE, opened_by="KI5VKS", activated_by="KI5VKS",
                 ncs="KG5OMX", purpose="Flooding on the Medina")


# (body, the problems the website reports). Each line is the website's own wording; the
# parity test below checks that against the website's code.
CASES = [
    ("fixture batch 1", batch(0), []),
    ("fixture batch 2", batch(1), []),
    ("fixture batch 3 (with an unknown event type)", batch(2), []),
    ("time in seconds", mutated(0, 0, "at", 1796693401),
     ["events[0].at: must be epoch milliseconds (is it in seconds?)"]),
    ("another station's net", mutated(0, 0, "data.net", "kd5dx-2:1796693400000"),
     ['events[0].data.net: belongs to another station (a station opens, changes and closes only nets starting '
      '"kd5dx-test:")']),
    ("net id in capitals", mutated(0, 0, "data.net", "KD5DX-test:1796693400000"),
     ["events[0].data.net: is not in the expected format"]),
    ("closes before it opens", mutated(0, 0, "data.closes_at", 1796693400000),
     ["events[0].data.closes_at: must be after opens_at"]),
    ("scheduled without a slug", mutated(0, 0, "data.net_slug", DELETE), ["events[0].data.net_slug: is required"]),
    ("an open net needs no slug", mutated(0, 0, "data.kind", "open"), []),
    ("impossible date", mutated(0, 0, "data.date", "2026-02-30"), ["events[0].data.date: is not in the expected format"]),
    ("message id too short", mutated(1, 0, "data.msg", "9f2c41"), ["events[0].data.msg: must not be empty"]),
    ("message kind", mutated(1, 0, "data.kind", "chat"), ["events[0].data.kind: must be one of checkin, comment, bot"]),
    ("grid", mutated(1, 0, "data.grid", "EL9"), ["events[0].data.grid: is not in the expected format"]),
    ("hops too many", mutated(1, 0, "data.hops", 65), ["events[0].data.hops: must be between 0 and 64"]),
    ("hops not whole", mutated(1, 0, "data.hops", 2.5), ["events[0].data.hops: must be an integer"]),
    ("whole float is an integer, as in JavaScript", mutated(1, 0, "data.hops", 2.0), []),
    ("location without lon", mutated(1, 0, "data.loc.lon", DELETE), ["events[0].data.loc.lon: is required"]),
    ("text over 500 in UTF-16 units", mutated(1, 0, "data.text", "x" * 499 + "\U0001F4E1"),
     ["events[0].data.text: must be at most 500 characters"]),
    ("someone else's reception", mutated(1, 1, "data.observer", "kd5dx-2"),
     ["events[1].data.observer: must be the station sending the event"]),
    ("hop hash of the wrong size", mutated(1, 1, "data.path", ["a1", "c3d4"]),
     ["events[1].data.path[0]: must be 2-byte hex"]),
    ("hop that is not an object", mutated(1, 1, "data.via", ["a1b2"]), ["events[1].data.via[0]: must be an object"]),
    ("rssi above zero", mutated(1, 1, "data.rssi", 5), ["events[1].data.rssi: must be between -200 and 0"]),
    ("command flag", mutated(1, 5, "data.accepted", "yes"), ["events[5].data.accepted: must be true or false"]),
    ("callsign too long", mutated(1, 5, "data.from_call", "X" * 21),
     ["events[5].data.from_call: must be at most 20 characters"]),
    ("a command on the channel has no key (1.3)", mutated(1, 5, "data.key_fp", DELETE), []),
    ("a command's key, when there is one, is still hex", mutated(1, 5, "data.key_fp", "zz"),
     ["events[5].data.key_fp: is not in the expected format"]),
    ("an activation by direct message names its node (1.8)", opened_batch(**ACTIVATED, activated_node="e1488e01aabb"),
     []),
    ("an activation from the console has no node (1.10)", opened_batch(**ACTIVATED), []),
    ("console command", console_batch(), []),
    ("console command with an empty reply", console_batch(reply=""), []),
    ("console command refused", console_batch(accepted=False), []),
    ("a command typed on the console, its answers one per line (1.12)",
     console_batch(text="!net news 2", reply="@KJ5HST Open Source AMBE, Ham Radio horror podcast, more...\n"
                                              "Not answered on the channel: 'KJ5HST' asked NEWS 2 again within a minute"),
     []),
    ("a check-in entered on the console, with who entered it (1.12)", entered_batch(), []),
    ("who entered a message is a callsign (1.12)", mutated(1, 0, "data.by", "X" * 21),
     ["events[0].data.by: must be at most 20 characters"]),
    ("console command accepted as text", console_batch(accepted="no"),
     ["events[0].data.accepted: must be true or false"]),
    ("console command id zero", console_batch(id=0), ["events[0].data.id: must be between 1 and 9007199254740991"]),
    ("console command id as text", console_batch(id="7"), ["events[0].data.id: must be an integer"]),
    ("console command without who", console_batch(by=DELETE), ["events[0].data.by: is required"]),
    ("console reply too long", console_batch(reply="x" * 1001),
     ["events[0].data.reply: must be at most 1000 characters"]),
    ("node key too short", mutated(0, 1, "data.key", "a1b2c3d4e5"), ["events[1].data.key: must not be empty"]),
    ("node type", mutated(0, 1, "data.type", "companion"), ["events[1].data.type: must be one of repeater, room"]),
    ("close status", mutated(2, 3, "data.status", "done"),
     ["events[3].data.status: must be one of closed, closed_early, stopped, missed, skipped"]),
    ("no data", mutated(0, 0, "data", DELETE), ["events[0].data: must be an object"]),
    ("bad event type", mutated(0, 0, "type", "Net.Opened"), ["events[0].type: is not in the expected format"]),
    ("seq zero", mutated(0, 0, "seq", 0), ["events[0].seq: must be between 1 and 9007199254740991"]),
    ("seq twice", mutated(0, 1, "seq", 1), ["events[1].seq: 1 appears twice in this batch"]),
    ("schema 2", {**batch(0), "schema": 2}, ["schema: unsupported (this site speaks schema 1)"]),
    ("schema true", {**batch(0), "schema": True}, ["schema: unsupported (this site speaks schema 1)"]),
    ("wrong station", {**batch(0), "station": "kd5dx-2"},
     ['station: must be "kd5dx-test", the station the credential belongs to']),
    ("too many events", {**batch(0), "events": batch(0)["events"] * 26}, ["events: at most 100 per batch"]),
]


@pytest.mark.parametrize("name,body,expected", CASES, ids=[c[0] for c in CASES])
def test_contract_cases(name, body, expected):
    assert check_batch(body, STATION) == expected


def test_problems_are_capped_at_20():
    body = batch(1)
    for e in body["events"]:
        e["at"] = 1
        e["seq"] = 0
    body["events"] *= 3
    assert len(check_batch(body, STATION)) == 20


def website_problems(mcarc: Path, cases: list[tuple[object, str]], tmp: Path) -> list[list[str]]:
    """Run the website's own checkEventBatch (bundled from TypeScript with esbuild) on each case."""
    subprocess.run([str(mcarc / "node_modules/.bin/esbuild"), str(mcarc / "src/utils/mesh-contract.ts"), "--bundle",
                    "--format=esm", f"--outfile={tmp / 'contract.mjs'}", "--log-level=warning"], check=True)
    (tmp / "run.mjs").write_text(
        "import { checkEventBatch } from './contract.mjs';\n"
        "let s = ''; process.stdin.on('data', (d) => (s += d)); process.stdin.on('end', () => {\n"
        "  const out = JSON.parse(s).map(([body, station]) => { const r = checkEventBatch(body, station);"
        " return r.ok ? [] : r.problems; });\n"
        "  process.stdout.write(JSON.stringify(out)); });\n")
    done = subprocess.run(["node", str(tmp / "run.mjs")], input=json.dumps(cases), capture_output=True, text=True,
                          check=True)
    return json.loads(done.stdout)


MCARC_DIR = os.environ.get("MCARC_DIR")


@pytest.mark.skipif(not MCARC_DIR, reason="set MCARC_DIR to a KD5DX/mcarc checkout with node_modules to compare "
                                          "with the website's validator")
def test_parity_with_the_website(tmp_path):
    cases = [(body, STATION) for _, body, _ in CASES]
    assert website_problems(Path(MCARC_DIR), cases, tmp_path) == [check_batch(b, s) for b, s in cases]
