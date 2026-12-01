# MeshCoreNet

Runs a club's roll-call net on a [MeshCore](https://meshcore.co.uk) channel, unattended, and
reports it to the club's website as it happens.

- **Scheduled nets** come from the club's website: it says when, on which channel, with what
  wording. At the start time the station opens the net on the channel, announces it, counts
  check-ins, and closes with the roll call.
- **Check-ins** are messages carrying the net's tag (`KJ5HST Terrell Castroville #MCARCNET`)
  or starting with `QNI`. Members need only the ordinary MeshCore app. No licence is needed
  to take part.
- **Paths:** the station decrypts the copies of each message its node hears, so the website
  can show which repeaters carried every check-in.
- **Operators** command it by direct message: `NET OPEN`, `NET DRILL`, `NET EMERGENCY`
  (`[minutes]`), `NET EXTEND <min>`, `NET CLOSE`, `NET STOP`, `NET ROLLCALL`, `NET STATUS`,
  `NET HELP`. The website lists who may: every member, except that an emergency net, to
  open it and to extend, close or stop it, takes a callsign on the website's emergency net
  control list.
- **Or from the club's website:** officers who can edit the website get a net console there
  with the same commands. The station asks the website for them every 10 seconds and runs
  each one exactly as it would a direct message; a command not picked up within 2 minutes
  expires.
- **It keeps going.** With the internet down it runs from its cached schedule and delivers
  everything, in order, when the connection returns. It reconnects to its node forever, and
  a restart in the middle of a net resumes it silently.
- **It speaks rarely:** an opening, the announcements the club sets, and a closing. At least
  3 minutes between announcements, at most 12 messages per net, nothing over MeshCore's
  160-byte limit, and no replies to check-ins on the channel.

**Status:** v0.2, a prototype, bench-tested on the air: drills commanded by direct message, with
the website, the station and the radio each cut in the middle of a net. No scheduled net has run
on the air yet. The design, and why it is built this way, is
[`docs/MESH_NET_DESIGN.md`](https://github.com/KD5DX/mcarc/blob/main/docs/MESH_NET_DESIGN.md)
in the Medina County Amateur Radio Corporation's website repository.

## What you need

- A **MeshCore node** with companion firmware, used only by the station: the USB build
  (`companion_radio_usb`) is the steadiest. The Bluetooth build works too, with the phone app
  disconnected from it. Name it with "Bot" in it, e.g. `KD5DX NetBot`.
- A small **computer**: a Raspberry Pi (a Pi Zero 2 W is enough) or any Linux, macOS or
  Windows machine for testing.
- A **website** that speaks the station API, contract v1 ([`docs/contract/`](docs/contract/)).
  [mcarc.org](https://mcarc.org) is the first one.

Installing and registering a station: [**INSTALL.md**](INSTALL.md).

## Commands

| Command | What it does |
|---|---|
| `meshcorenet setup` | Asks for the radio, the club's website and this station's id; makes the station key |
| `meshcorenet register` | Asks the website to register this station's key, for an officer to approve |
| `meshcorenet doctor` | Checks the settings, key, clock, website, schedule, radio and channel, and says what to fix |
| `meshcorenet run` | Runs the station (what the service runs) |
| `meshcorenet status` | What the station is doing, the next net, the last events |
| `meshcorenet listen` | Receive only: prints what the node hears, with paths. Never transmits |
| `meshcorenet install-service` | Runs the station at boot (Linux, systemd) |
| `meshcorenet update` | Upgrades MeshCoreNet from where it came from (GitHub, or its git checkout) and restarts the service |
| `meshcorenet simulate` | Runs a net with no radio and no website, and prints what would happen |

`mcnet` is the same command, shorter.

## How it is built

The net logic is pure: it knows nothing about radios or websites, takes the time as an
argument, and returns what to do. Adapters carry that out.

```
meshcore_net/
  engine.py      the net's life as a state machine: inputs in, actions out
  checkin.py     who a message is from, where they are, whether it is a check-in
  announce.py    the station's wording, within 160 bytes
  schedule.py    which net is next, and when to announce
  auth.py        who may command the station (callsigns, keys pinned on first use)
  paths.py       repeater hashes to repeaters
  contract.py    contract v1's rules, as the website applies them
  netconfig.py   the config the website sends
  radio.py       the node, through meshcore_py: reconnects forever
  site.py        the website: signed calls, and delivering the outbox
  store.py       SQLite: the engine's state and the outbox, committed together
  runner.py      everything running together
  cli.py         the meshcorenet command
  sim.py         a pretend mesh, for meshcorenet simulate
```

## Trying it, and developing it

```sh
uv venv && uv pip install -e '.[dev]'
.venv/bin/meshcorenet simulate          # net #1 (2026-11-23) as v0.2 would run it
.venv/bin/meshcorenet simulate drill    # a drill commanded, extended and roll-called by direct message
.venv/bin/python -m pytest              # the tests
```

In a checkout, `meshcorenet update` pulls it (fast-forward only, and not over changes you
have not committed) and reinstalls it in place.

With a checkout of [KD5DX/mcarc](https://github.com/KD5DX/mcarc) beside this one,
`MCARC_DIR=../mcarc pytest` also checks the station's events against the website's own
validator.

## Net #1

The first net on the MCARC channel (2026-11-23, run by this project's v0.1 prototype): three
check-ins, up to six hops. Each check-in's route through the repeaters to the station (★),
coloured by hop count.

![Net #1: map of check-in routes](docs/net-0001/06-report-map.png)
![Net #1: check-ins, comments and repeaters used](docs/net-0001/07-report-tables.png)

Related projects, including the community's general-purpose meshcore-bot:
[docs/related-work.md](docs/related-work.md).

## Licence

MIT. See [LICENSE](LICENSE).
