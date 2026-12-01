"""``meshcorenet simulate``: net #1 replayed on v0.2, and a commanded drill. The output must be
what the website accepts: contract v1 batches whose events have the shapes of the website's
own fixture (docs/contract/fixtures/net-1.json)."""

import json
import os
from collections import defaultdict
from pathlib import Path

import pytest

from meshcore_net.cli import main
from meshcore_net.contract import KNOWN_EVENT_TYPES, check_batch
from meshcore_net.sim import DEFAULT_STATION, SCENARIOS, drill, net1, run

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = ROOT / "tests/fixtures/sim-net1.json"
SITE_FIXTURE = json.loads((ROOT / "docs/contract/fixtures/net-1.json").read_text())


def events_of(result, kind):
    return [e["data"] for e in result.events if e["type"] == kind]


def test_net1_is_reproducible_and_matches_its_fixture():
    golden = json.loads(GOLDEN.read_text())
    assert golden["station"] == DEFAULT_STATION
    assert run(net1()).batches() == golden["batches"]
    assert run(net1()).batches() == run(net1()).batches()


def test_net1_carries_net1s_results():
    # docs/net-0001/07-report-tables.png: three check-ins, one comment, these routes.
    result = run(net1())
    msgs = [(m["station"], m["kind"], m["hops"], m["snr"]) for m in events_of(result, "net.message")
            if m["kind"] != "bot"]
    assert msgs == [("AI5KC", "checkin", 6, 13.8), ("GED-1", "checkin", 2, 13.0), ("KJ5NZT", "checkin", 2, 12.5),
                    ("AI5KC", "comment", 6, 13.5)]
    routes = [" > ".join(v["name"] or f"#{v['hash']}" for v in r["via"]) for r in events_of(result, "net.reception")]
    assert routes == [
        "#1d56 > KJ5NZT_RPTR1 > StoneHill_Repeater > Lytle > Big Dog Repeater > KJ5HST Repeater",
        "Big Dog Repeater > KJ5HST Repeater",
        "KJ5NZT_RPTR1 > Dunlay3",
        "KJ5NZT_RPTR1 > Castroville Airport Rep > Cedar Hill > KJ5HST Repeater",
        "#1d56 > KJ5NZT_RPTR1 > StoneHill_Repeater > Lytle > Big Dog Repeater > KJ5HST Repeater",
    ]
    cedar = events_of(result, "net.reception")[3]["via"][2]
    assert cedar["hash"] == "c7" and cedar["ambiguous"] is True       # shares c7 with Mirage; nearest wins
    assert [r["hash_size"] for r in events_of(result, "net.reception")] == [2, 1, 1, 1, 2]
    assert events_of(result, "net.closed") == [{"net": f"{DEFAULT_STATION}:1795483800000", "status": "closed",
                                                "closed_at": 1795487400000, "checkins": 3}]
    closing = [m["text"] for m in events_of(result, "net.message") if m["kind"] == "bot"][-1]
    assert closing == "MCARC Mesh Net roll call CLOSED. 3 checked in: AI5KC GED-1 KJ5NZT. 73! mcarc.org/nets/mesh"


def test_drill_exercises_the_commands_on_the_channel():
    result = run(drill())
    commands = [(c["from_call"], c["text"], c["accepted"]) for c in events_of(result, "command")]
    assert commands == [("KJ5HST", "!net drill 40", True), ("W5XYZ", "!net stop", False),
                        ("W5XYZ", "!net status", True), ("KJ5HST", "!net extend 5", True),
                        ("KJ5HST", "!net rollcall", True)]
    assert events_of(result, "operator.pinned") == []
    assert [c["closes_at"] - 1796173200000 for c in events_of(result, "net.changed")] == [45 * 60_000]  # once
    assert events_of(result, "net.closed")[0]["status"] == "closed"
    said = [m["station"] for m in events_of(result, "net.message") if m["kind"] == "checkin"]
    assert said == ["AI5KC", "GED-1"]
    kinds = [m["kind"] for m in events_of(result, "net.message")]
    assert kinds == ["bot", "checkin", "checkin", "comment", "bot", "bot"]   # traffic yes, commands never
    # The 19:30 announcement waits a quiet minute after the 19:29:40 traffic.
    assert any(line.startswith("19:30:40  >> KD5DX NetBot: DRILL: EMERGENCY NET until") for line in result.transcript)
    answers = [line.split(">> KD5DX NetBot: ", 1)[1] for line in result.transcript if ">> KD5DX NetBot: @" in line]
    assert answers == [
        "@AI5KC No net open. None scheduled.",
        "@W5XYZ Not authorized: your node name must include a member's callsign.",
        "@W5XYZ EMCOM EXERCISE. Net under emergency protocols until 7:40 PM: 35 min left, 2 in. Radio ok, internet ok.",
        "@KJ5HST Extended: open until 7:45 PM.",
        "@KJ5HST Roll call (2): AI5KC GED-1",
    ]


# The fields of each event type in the website's fixture: what the station sends must be
# drawn from the same set, and must include every field the fixture always sends.
def site_shapes():
    keys = defaultdict(list)
    for batch in SITE_FIXTURE["batches"]:
        for e in batch["events"]:
            keys[e["type"]].append(set(e["data"]))
    return {t: (set.union(*sets), set.intersection(*sets)) for t, sets in keys.items()}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_output_is_what_the_website_accepts(name):
    result = run(SCENARIOS[name]())
    for batch in result.batches():
        assert check_batch(json.loads(json.dumps(batch)), DEFAULT_STATION) == []
    shapes = site_shapes()
    for e in result.events:
        assert e["type"] in KNOWN_EVENT_TYPES
        allowed, always = shapes[e["type"]]
        if e["type"] == "net.opened" and e["data"]["kind"] != "scheduled":
            allowed, always = allowed | {"opened_by"}, always - {"net_slug", "date"}
        if e["type"] == "command":  # contract 1.3: a command on the channel has no key
            always = always - {"key_fp"}
        assert always <= set(e["data"]) <= allowed, (e["type"], set(e["data"]) ^ allowed)
    assert [e["seq"] for e in result.events] == list(range(1, len(result.events) + 1))


def test_every_event_type_the_site_fixture_has_is_exercised():
    seen = {e["type"] for name in SCENARIOS for e in run(SCENARIOS[name]()).events}
    assert set(site_shapes()) - {"radio.stats", "operator.pinned"} <= seen   # pins ended with contract 1.3


def test_cli_writes_the_fixture_and_checks_its_input(tmp_path, capsys):
    out = tmp_path / "net1.json"
    assert main(["simulate", "net1", "--quiet", "--out", str(out)]) == 0
    assert out.read_text() == GOLDEN.read_text()
    assert "all valid under contract v1" in capsys.readouterr().err
    assert main(["simulate", "drill"]) == 0
    assert "DRILL: EMERGENCY NET open until" in capsys.readouterr().out
    assert main(["simulate", "--station", "Bad Station!"]) == 2


@pytest.mark.skipif(not os.environ.get("MCARC_DIR"), reason="set MCARC_DIR to a KD5DX/mcarc checkout with "
                                                            "node_modules to check with the website's validator")
def test_the_websites_own_validator_accepts_the_simulators_output(tmp_path):
    from test_contract import website_problems
    cases = [(b, DEFAULT_STATION) for name in sorted(SCENARIOS) for b in run(SCENARIOS[name]()).batches()]
    assert website_problems(Path(os.environ["MCARC_DIR"]), cases, tmp_path) == [[] for _ in cases]
