# MeshCoreNet

Runs a club's roll-call net on a [MeshCore](https://meshcore.co.uk) channel, unattended, and
reports it to the club's website as it happens.

- **Scheduled nets** come from the club's website: it says when, on which channel, with what
  wording. At the start time the station opens the net on the channel, announces it, counts
  check-ins, and closes with the roll call.
- **Check-ins** are `!net qni CALL NAME CITY` on the net channel (`!net qni KJ5HST Terrell
  Mico`). The older forms still count: a message starting with `QNI`, or carrying the net's
  tag. Members need only the ordinary MeshCore app. No licence is needed to take part.
- **Paths:** the station decrypts the copies of each message its node hears, so the website
  can show which repeaters carried every check-in.
- **What it reports:** check-ins and its own messages always; everything else said on the
  channel during a net when the club publishes it. In an **EmCom exercise or an emergency
  net** it reports everything said, whatever that setting says (the club's choice, sent in
  the config): there the traffic is the record. An EmCom exercise rehearses the emergency
  net; the contract calls it a `drill`.
- **Commands go on the net channel too**, starting with `!net`:
  - anyone may ask: `!net help`, `!net status`, `!net rollcall`, and from the club's website
    (contract 1.9) `!net news` (the latest headlines), `!net news <n>` (that one's link),
    `!net event` (the next net or event) and `!net events` (as many as fit in one message);
  - a member runs a net: `!net open [minutes]`, `!net extend <min>`, `!net close`,
    `!net stop`;
  - During an emergency net or an exercise, `help` and `status` say so first, to everyone:
    the net runs under emergency protocols, and whoever needs help says what, where and how
    many.

  The station reads the callsign from the sender's node name, so a member's node name must
  include their callsign. The website lists the members. Anyone holding the channel's key can name a node anything, so on a private club channel
  this is the trust the channel already has; every command reaches the website with the
  name it came from. A direct message to the station gets only a pointer to the channel,
  except in an ARES net (below).
- **ARES nets** (an EmCom exercise or an emergency net) are off unless the club's website turns
  them on (contract 1.6). Activating an ARES net is the Emergency Coordinator's call, so then
  only a coordinator the website lists opens one, by direct message to the station's node, with
  a passcode set on the station (`meshcorenet ares-passcode`):
  `!net activate <passcode> emergency|exercise <net control callsign> [minutes] [purpose]`.
  - The net control it names runs the net by direct message (`!net extend <min>`, `close`,
    `stop`, `status`, `rollcall`), from one node: the one heard with that callsign, or the one
    their first direct message comes from. The coordinator can hand it over
    (`!net ncs <passcode> <callsign>`) or close it (`!net close <passcode>`).
  - A coordinator signed in to the club's website can also activate one from its net console
    (`NET ACTIVATE emergency|exercise <net control callsign> [minutes] [purpose]`, contract
    1.10), and extend, close or stop the activated net there. The website says which
    coordinator is signed in; the station checks that callsign is on its coordinator list. The
    passcode by direct message stays, because it works with the internet down.
  - Nobody else opens one, or runs an activated one, on the channel, from the website's console
    or from the panel. Anyone may still check in and ask `status` and `help`.
  - The passcode is kept on the station as a hash and masked (`••••`) in every event and log
    line. Five wrong tries from one node lock it out for 15 minutes, and a message more than 10
    minutes old does nothing. A MeshCore direct message carries only a short authentication
    code, so the passcode is a gate, not strong authentication: the node each command came from
    is recorded too.
  - The website records who activated the net, from which node, the net control, the purpose
    and each handover (contract 1.7). Nothing here claims to follow any county's ARES SOP:
    each Emergency Coordinator writes their own. At mcarc.org ARES nets are on (since
    2026-12-03, at the Emergency Coordinator's request), with two coordinators.
- **Or from the club's website:** net control gets a net console there (for people who can edit
  the website) with the same commands, except that only a coordinator opens an ARES net there. The station asks the website for them every 10 seconds and runs
  each one exactly as it would a command on the channel; a command not picked up within 2
  minutes expires. A `!net` command typed there (contract 1.12) runs as if the officer had sent
  it on the channel: it goes on the air first (`MCARC NetBot: (KJ5HST) !net news 4`), the station
  answers on the channel, and the console shows the same answer. `!net qni CALL NAME CITY` there
  checks CALL in to the open net, entered by the officer. `!net activate` and `!net ncs` are
  refused, since they carry the ARES passcode.
- **It keeps going.** With the internet down it runs from its cached schedule and delivers
  everything, in order, when the connection returns. It reconnects to its node forever, and
  a restart in the middle of a net resumes it silently.
- **It speaks rarely:** an opening, the announcements the club sets, and a closing. At least
  3 minutes between announcements, at most 12 messages per net, and nothing over MeshCore's
  160-byte limit. An exercise or an emergency net announces on its own cadence for as long as it
  runs (every 10 minutes at mcarc.org), asking that the channel be kept for emergency and
  priority traffic, and each announcement waits for a quiet minute so it never talks over
  traffic. It answers commands on the channel (`@KJ5HST Extended: open until 8:45 PM.`), but
  a question or a refusal only once per person per command a minute, and never more than 6
  answers a minute; the request that finds them used up gets one `Busy` notice, then nothing
  until there is room. Net control's commands are always confirmed. It never answers a
  check-in during a net: the announcements name who is new, and the website shows the
  roll.
- **It adverts once a day,** as a flood, so members' nodes learn its name and key and can send
  it a direct message. Never while a net is open or due within 10 minutes, nor in its first two
  minutes after starting; it counts an advert only once the node says it went, and tries a
  failed one again after 10 minutes. The node's own location setting decides whether the
  advert carries its position: `doctor` and `status` say which, and when the last one went.
- **It tells the website about a repeater once,** when it first hears it, and again only when its
  name or type changes, or it moves 100 m or more (contracts 1.14 and 1.15: a GPS fix that wanders
  by a few metres is not a move). Hearing it again, days later or when the station reconnects to
  its radio and reads the node's contact list, sends nothing. After a restore of
  the website's database, `meshcorenet resync-nodes` sends them all again.
- **It believes an advert only when its signature checks out,** as the node's own firmware does.
  The raw-packet log the station reads is written before the firmware's check, so it also carries
  damaged copies, with the name, position and key garbled together ("C\x0frcuit Of The Am`'<cas"
  for "Circuit Of The Americas"). Those are ignored, with a line in the log.
- **It never scopes its messages to a region.** Every repeater on MeshCore firmware 1.10 or
  later that lacks a region drops what is scoped to it, without a word, so the station stays
  unscoped, and treats a default scope saved on its node as a problem
  ([INSTALL.md](INSTALL.md#1-the-node)).

**Status:** v0.4 in development, a prototype. Its first scheduled net ran on the air on
2026-11-30, with 7 check-ins. Before that it was bench-tested on the air with drills, with the
website, the station and the radio each cut in the middle of a net. The design, and why it is
built this way, is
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
| `meshcorenet update` | With the upgrader installed, asks it to upgrade now (under the club's rule, below). Without it, upgrades MeshCoreNet from where it came from (GitHub, or its git checkout) and restarts the service |
| `meshcorenet install-upgrader` | Upgrades the station to each new release by itself, under the club's rule (Linux, systemd; below). `--print` shows what it writes, `--remove` takes it away |
| `meshcorenet install-wifi-watchdog` | Restarts the Wi-Fi, then the computer, when the router stops answering, never during a net (Linux, systemd, NetworkManager; below). `--print` shows what it writes, `--remove` takes it away |
| `meshcorenet simulate` | Runs a net with no radio and no website, and prints what would happen |
| `meshcorenet panel-demo` | The station's panel, showing a pretend net (`--scenario net1` or `drill`) at http://127.0.0.1:8766/: no radio, no website, nothing kept. `--lan` opens it to the Wi-Fi too, with a PIN made up and printed |
| `meshcorenet ares-passcode` | Sets the passcode the club's Emergency Coordinator activates ARES nets with, by direct message. Kept as a hash; a new one replaces it at once |
| `meshcorenet panel-pin` | Sets the PIN that phones and computers on the home Wi-Fi sign in to the panel with. A new PIN signs every device out |
| `meshcorenet alerts discord` | Sets the Discord channel the station tells when the website refuses it (below). `alerts test` posts a sample of each message, marked TEST; `alerts off` takes it away |
| `meshcorenet resync-nodes` | Sends every repeater and room to the website again, with what it last sent for each: only after the website lost its copy (a restore of its database). A running station does it within a second |
| `meshcorenet install-panel` | Opens the panel on the station computer's own screen at every login (a Linux desktop, such as the Pi's), once the station serves it, and puts it in the desktop's menu. `--open` opens it now; `--remove` takes it away; `sudo … --policy` lets it go full screen with no touch |

`mcnet` is the same command, shorter.

### The station's panel

With `enabled = true` under `[panel]` in `config.toml`, the station serves a page of its own
at http://127.0.0.1:8765/, for the screen of the computer it runs on: the net and its
check-ins with their paths, everything said on the channel, and the radio, the website and
the outbox. It works with the internet down. The channel's last 200 messages are kept on this
computer (never sent to the website), so they are on the screen again after a restart, an
upgrade or a power cut. It is off unless turned on, and answers only
that computer unless told otherwise (below). A panel that cannot start is logged, and the
station runs without it.

It also runs the net: open a net, extend, close, stop and status, and Say on the channel as
the station, with the callsign of whoever typed it in front (`MCARC NetBot: (KJ5HST) Club party
at 11`). A `!net` command typed there goes out as typed and also runs, as if its typist had sent
it on the channel: the answer goes on the channel (`@KJ5HST …`). `!net activate` and `!net ncs`
are refused there, since they carry the ARES passcode. Under Say, *Sending…* turns to *Sent.* once the radio has taken it, or says it was not
sent. An activated ARES net is shown, with who activated it and its net control, but is
not run from the panel. Whoever presses chooses their callsign,
which must be on the website's net control list;
the station decides every press as it decides the website console's, runs each one once, and
answers on the panel, never on the air. The website sees each press as a `command` with
`via: "panel"`, and a Say during a net as part of its record with who typed it.

On the station's own screen **full screen is its resting state** (`fullscreen = false` under
`[panel]` keeps it a window). On the Pi, Chromium in full screen takes taps on the page (the tabs,
the buttons) but neither a dropdown's pick nor the on-screen keyboard. So touching a text box or a
dropdown turns it into a window first, and 2 minutes after the last touch it goes full screen
again. The corner button switches between the two. It goes full screen with no touch only where
Chromium's policy allows the panel's address: `sudo meshcorenet --home DIR install-panel
--policy`, once. Without it, the first touch does it. After an upgrade the page reloads itself.
The desktop's menu opens it again if it is closed (*MeshCoreNet panel*). The Station tab has
**Upgrade now** (below).

With `listen = "lan"` it also answers phones and computers on the home Wi-Fi, at
`http://<hostname>.local:8765/`. Each signs in once with the PIN set by
`meshcorenet panel-pin` and stays signed in for 90 days; five wrong PINs lock a device out for
five minutes. The station's own screen never asks for the PIN. Until a PIN is set, other
devices are shown only how to set one. Don't forward the port: the panel is for the home
network.

## When the website refuses the station

The station keeps everything it hears while the website is away, and sends it when it is back.
It also tells the club. When the website has refused it, or not answered it, for 10 minutes, the
station posts to a Discord channel: what is failing (no answer, a refused key, the website's
database at its daily limit and when that resets), since when, and how many events are waiting.
It posts again every 30 minutes, at any hour, and once more when the website answers and the
events have gone up. The website's own alerts cannot do this when its database is the thing
refusing, and the station runs elsewhere.

Make a webhook in the channel's settings (Integrations, Webhooks, New Webhook, Copy Webhook URL),
then on the station:

```sh
meshcorenet alerts discord            # paste the URL; it is not shown, and is kept readable by you only
meshcorenet alerts discord --mention '<@&ROLE_ID>'   # or with a role to mention
meshcorenet alerts test               # a sample alert and a sample "fixed", marked TEST
```

Only Discord's own webhook addresses are accepted. Without one, the same messages go to the
station's log. If the station's own internet is down, nothing can go out until it is back; then
one message says when it was away. `meshcorenet doctor` and `status` show whether alerts are set
and any open incident.

## When the Wi-Fi stops

On 2026-12-17 the club station's Raspberry Pi stopped passing traffic over Wi-Fi at 03:35 and
stayed off the network for 13 hours. The station ran on and kept every event, but nothing noticed,
and a hard reset brought it back. The Wi-Fi watchdog does what that reset did, sooner:

```sh
sudo meshcorenet --home ~/.config/meshcorenet install-wifi-watchdog --user <the station's account>
```

Every 30 seconds it pings the router. When the router has not answered for **3 minutes**, it turns
the Wi-Fi off and on again, and again every 5 minutes. After **15 minutes** it restarts the
computer, but never while a net is open or due within 30 minutes (the upgrader's margin), and at
most once in 6 hours, so a router that is down itself is no loop. When the router answers and the
internet beyond it does not, it does nothing: nothing on this computer can mend that. When someone
has switched the Wi-Fi off, it leaves it off.

It runs as the station's account. Its sudo rule allows only `nmcli radio wifi off`, `nmcli radio
wifi on` and `systemctl reboot`. It will not install while the router does not answer a ping.
`meshcorenet status` shows it and its last outage; the log is
`journalctl -u meshcorenet-wifi-watchdog`. `meshcorenet wifi-watchdog --dry-run` says what it
would do and changes nothing; `install-wifi-watchdog --remove` takes it away.

## Upgrades

`sudo meshcorenet --home ~/.config/meshcorenet install-upgrader --user <the station's account>`
makes the station upgrade itself to each new release, under the club's rule (MCARC's operator,
2026-12-05):

1. **Never during a net**, nor within 30 minutes of a scheduled one, nor with the station down
   or its radio off. It tries again at the next check.
2. **60 seconds' notice on the channel:** *"Will upgrade to v1.0.1 in 60 seconds and be back in
   about 2 minutes. Nets cannot open until then."* Until the upgrade is done, no net opens.
   An ARES activation, an emergency net, or a scheduled net coming due **cancels the upgrade**
   and opens: an emergency beats an upgrade.
3. **The install and the restart.** Within 3 minutes the new version must be running with its
   radio connected. If not, it **goes back** to the release it had.
4. **The result, on the channel:** *"Upgraded to v1.0.1 and ready for action."*, or *"Upgrade
   to v1.0.1 failed. Back on v1.0.0 and ready for action."* A release that failed is not tried
   again until a newer one is published.

It looks every 15 minutes (a systemd timer), and at once when an operator sends `!net upgrade`
on the channel or presses **Upgrade now** on the panel (a path unit). `meshcorenet update` asks
it too. Only the release GitHub marks *latest* is installed; a pre-release never is.
`meshcorenet status` says how upgrades happen and the last one; the log is
`journalctl -u meshcorenet-upgrade`. `install-upgrader --remove` turns it off.

**Publishing a release** (this repository): a PR sets the version in both `pyproject.toml` and
`meshcore_net/__init__.py` (a test keeps them equal; `1.0.1`, or `1.1.0rc1` for a release
candidate), then tag the merged commit `v1.0.1` (or `v1.1.0-rc1`) and publish a GitHub release
for it. A release candidate is published as a pre-release, so stations ignore it; install one by
hand with `uv tool install --force git+https://github.com/KD5DX/meshcore-net@v1.1.0-rc1`.

## How it is built

The net logic is pure: it knows nothing about radios or websites, takes the time as an
argument, and returns what to do. Adapters carry that out.

```
meshcore_net/
  engine.py      the net's life as a state machine: inputs in, actions out
  checkin.py     who a message is from, where they are, whether it is a check-in
  announce.py    the station's wording, within 160 bytes
  schedule.py    which net is next, and when to announce
  auth.py        who may run a net from the channel (a member's callsign in the node name)
  paths.py       repeater hashes to repeaters
  contract.py    contract v1's rules, as the website applies them
  netconfig.py   the config the website sends
  radio.py       the node, through meshcore_py: reconnects forever
  site.py        the website: signed calls, and delivering the outbox
  watchdog.py    when to tell the club that the website is refusing the station, and the words
  alerts.py      the Discord webhook: its allow-list, its owner-only file, and the post
  wifiwatch.py   the Wi-Fi watchdog: when to restart the Wi-Fi or the computer, and its unit and sudo rule
  store.py       SQLite: the engine's state and the outbox, committed together
  runner.py      everything running together
  cli.py         the meshcorenet command
  sim.py         a pretend mesh, for meshcorenet simulate
  panelstate.py  what the station's panel shows, built from the running station
  panel.py       the panel's web server, inside the station
  panelauth.py   the panel's PIN, its sign-in cookie, and the lockout
  panel_static/  the panel's page, stylesheet and script
  demo.py        meshcorenet panel-demo: the panel over a pretend net
```

## Trying it, and developing it

```sh
uv venv && uv pip install -e '.[dev]'
.venv/bin/meshcorenet simulate          # net #1 (2026-11-23) as v0.2 would run it
.venv/bin/meshcorenet simulate drill    # a drill commanded on the channel, with answers and a refusal
.venv/bin/meshcorenet panel-demo        # the panel, at http://127.0.0.1:8766/, over net #1
.venv/bin/python -m pytest              # the tests
```

The tests are safe to run on the computer that runs the station: before each one,
`tests/conftest.py` points `~` and `MESHCORENET_HOME` at a temporary folder, so a test that
loses its own folder cannot reach the real one.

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
