"""netbot command line."""

from __future__ import annotations

import argparse
import asyncio
import logging
import shutil
import sys
import webbrowser
from pathlib import Path

from .config import Config, ConfigError, load_config


def _load(args) -> Config:
    cfg = load_config(args.config)
    if getattr(args, "sim", False):
        cfg.radio.transport = "sim"
    return cfg


def cmd_run(args) -> int:
    cfg = _load(args)
    from .runner import run_bot

    if cfg.radio.transport == "sim":
        from .sim import SimRadio

        radio = SimRadio(cfg)
    else:
        from .radio import MeshCoreRadio

        radio = MeshCoreRadio(cfg.radio)
    console = cfg.radio.transport != "sim" and sys.stdin.isatty()  # the simulator has its own prompt
    asyncio.run(run_bot(cfg, radio, arm=args.arm, open_now=args.open_now, post=not args.no_post, console=console,
                        gui=args.gui or cfg.gui.enabled, wait=not args.no_wait))
    return 0


def cmd_listen(args) -> int:
    from .radio import listen

    asyncio.run(listen(_load(args).radio))
    return 0


def cmd_info(args) -> int:
    from .radio import print_node_info

    asyncio.run(print_node_info(_load(args).radio))
    return 0


def _net_id(cfg: Config, wanted: int | None) -> int:
    from .store import Store

    if wanted:
        return wanted
    store = Store(cfg.storage.db_path)
    try:
        last = store.last_net_id()
    finally:
        store.close()
    if last is None:
        raise ConfigError("no nets recorded yet")
    return last


def cmd_report(args) -> int:
    from .publish import write_reports

    cfg = _load(args)
    _, text, files = write_reports(cfg, _net_id(cfg, args.net))
    print(text)
    for f in files:
        print(f"wrote {f}")
    return 0


def cmd_publish(args) -> int:
    from .publish import publish_net

    cfg = _load(args)
    result = publish_net(cfg, _net_id(cfg, args.net), dry_run=args.dry_run)
    for f in result.files:
        print(f"wrote {f}")
    for o in result.outcomes or ["nothing to post: set [discord] webhook_url, [email] or [publish] command"]:
        print(o)
    return 0


def cmd_demo(args) -> int:
    from .config import Config
    from .runner import run_bot
    from .sim import SimRadio, SimWorld, demo_script, seed_history
    from .store import Store

    out = Path(args.out).resolve()
    if out.exists():
        shutil.rmtree(out)
    cfg = Config()
    cfg.radio.transport = "sim"
    cfg.storage.db_path = str(out / "demo.db")
    cfg.storage.report_dir = str(out / "reports")
    cfg.net.name = "Demo Club Mesh Net"
    cfg.net.mode = "auto"
    cfg.net.checkin_minutes = 0.3
    cfg.net.traffic_minutes = 0.25
    cfg.net.ack_batch_seconds = 5
    cfg.net.tx_gap_seconds = 0.3

    world = SimWorld(cfg.sim)
    store = Store(cfg.storage.db_path)
    seed_history(store, world, cfg)
    store.close()
    world.offline.add("Hilltop East")  # this week a repeater is down
    print("Demo: three past nets invented; tonight the 'Hilltop East' repeater is off the air.\n"
          "Running one auto-mode net at high speed (about 40 seconds)...\n", flush=True)
    radio = SimRadio(cfg, script=demo_script(world), world=world)
    closed = asyncio.run(run_bot(cfg, radio, stop_after_close=True, post=False))
    if not closed:
        print("demo did not complete")
        return 1
    reports = Path(cfg.storage.report_dir)
    page = reports / f"net-{closed[-1]:04d}.html"
    print(f"\nText report (what email/Winlink would get):\n{'-' * 72}")
    print((reports / f"net-{closed[-1]:04d}.txt").read_text())
    print(f"Map:      {page}\nCoverage: {reports / 'index.html'}")
    if args.open:
        webbrowser.open(page.as_uri())
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="netbot", description="MeshCore weekly net assistant")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    def with_config(sp):
        sp.add_argument("-c", "--config", default="config.toml", help="config file (default: config.toml)")
        return sp

    r = with_config(sub.add_parser("run", help="run the bot"))
    r.add_argument("--sim", action="store_true", help="no radio: type messages as other stations")
    r.add_argument("--arm", action="store_true", help="arm for the next scheduled net")
    r.add_argument("--open-now", action="store_true", help="open a net immediately")
    r.add_argument("--no-post", action="store_true", help="write reports but do not post to Discord/email")
    r.add_argument("--gui", action="store_true", help="serve the control panel in your browser")
    r.add_argument("--no-wait", action="store_true",
                   help="exit if the node can't be reached (default: keep trying, e.g. while a phone holds it)")
    r.set_defaults(fn=cmd_run)

    with_config(sub.add_parser("info", help="show the radio's identity, channels and contacts")).set_defaults(fn=cmd_info)
    with_config(sub.add_parser("listen", help="receive only: print channel traffic with hops and paths")
                ).set_defaults(fn=cmd_listen)

    rp = with_config(sub.add_parser("report", help="rebuild report files for a net and print the text"))
    rp.add_argument("--net", type=int, help="net number (default: latest)")
    rp.set_defaults(fn=cmd_report)

    pb = with_config(sub.add_parser("publish", help="(re)post a net's report to Discord/email/website"))
    pb.add_argument("--net", type=int, help="net number (default: latest)")
    pb.add_argument("--dry-run", action="store_true", help="show what would be sent")
    pb.set_defaults(fn=cmd_publish)

    d = sub.add_parser("demo", help="simulate a whole net with made-up stations and write reports")
    d.add_argument("--out", default="demo", help="output folder (default: ./demo, replaced each run)")
    d.add_argument("--open", action="store_true", help="open the map in your browser afterwards")
    d.set_defaults(fn=cmd_demo)

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    if not args.verbose:
        logging.getLogger("meshcore").setLevel(logging.WARNING)
    try:
        return args.fn(args)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception as e:  # noqa: BLE001
        if args.verbose:
            raise
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
