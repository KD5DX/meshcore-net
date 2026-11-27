"""The ``meshcorenet`` command (also ``mcnet``).

v0.2 so far has the net logic and its simulator. ``setup``, ``register``, ``doctor``,
``run`` and the rest arrive with the radio and website adapters.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .contract import STATION_ID, check_batch
from .sim import DEFAULT_STATION, SCENARIOS, run


def simulate(args: argparse.Namespace) -> int:
    if not STATION_ID.fullmatch(args.station):
        print(f"meshcorenet: {args.station!r} is not a station id (lowercase letters, digits, hyphens)",
              file=sys.stderr)
        return 2
    result = run(SCENARIOS[args.scenario](), args.station)
    if not args.quiet:
        print("\n".join(result.transcript))
    batches = result.batches()
    problems = [f"batch {n + 1}: {p}" for n, b in enumerate(batches) for p in check_batch(b, args.station)]
    for p in problems:
        print(f"meshcorenet: contract v1 would refuse {p}", file=sys.stderr)
    print(f"{len(result.events)} events in {len(batches)} batch(es) for station {args.station}"
          + ("" if problems else ", all valid under contract v1"), file=sys.stderr)
    if args.out:
        body = {"_": [f"meshcorenet simulate {args.scenario}: simulated, not recorded (see meshcore_net/sim.py)."],
                "station": args.station, "batches": batches}
        Path(args.out).write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="meshcorenet", description="MeshCoreNet: a MeshCore roll-call net station")
    parser.add_argument("--version", action="version", version=f"meshcorenet {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    sim = sub.add_parser("simulate", help="run a net with no radio and no website, and print what would happen")
    sim.add_argument("scenario", nargs="?", default="net1", choices=sorted(SCENARIOS),
                     help="net1: net #1 as v0.2 would run it (default); drill: a commanded drill")
    sim.add_argument("--station", default=DEFAULT_STATION, help=f"station id (default {DEFAULT_STATION})")
    sim.add_argument("--out", metavar="FILE", help="write the events as contract v1 POST /events batches (JSON)")
    sim.add_argument("--quiet", action="store_true", help="no transcript")
    sim.set_defaults(func=simulate)
    args = parser.parse_args(argv)
    return args.func(args)
