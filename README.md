# netbot: MeshCore weekly net assistant PROTOTYPE

Helps run a weekly net on a MeshCore channel and reports on how healthy the mesh is:

- **During the net:** posts the preamble, logs check-ins, acknowledges them in batches
  (one `ACK: K1ABC W2XYZ ...` per minute rather than one message per station), keeps the
  traffic list, and closes the net.
- **Afterwards:** writes a report with a map. It shows who checked in, how many hops each
  station needed, which repeaters carried the traffic, which regulars were missing, and
  which repeaters went quiet. The report can be posted to Discord, emailed (including
  Winlink addresses), or uploaded to the club website.

Members need only their normal MeshCore app. Each packet records the repeaters it passed
through, so the bot's single node can read every check-in's path.

**Project status and next steps:** [docs/plan.md](docs/plan.md). **Related projects**
(including agessaman/meshcore-bot and other weekly mesh nets): [docs/related-work.md](docs/related-work.md).

## v0.2, MeshCoreNet (in progress)

v0.2 is a rewrite, in `meshcore_net/` beside this prototype's `netbot/`, which keeps working
until v0.2 can talk to a radio and a website. It runs a scheduled roll-call net that the club's
website sets up, and reports every check-in back to the website (contract v1:
[docs/contract/](docs/contract/)). The design is `docs/MESH_NET_DESIGN.md` in
[KD5DX/mcarc](https://github.com/KD5DX/mcarc).

Done so far: the net logic, which is pure and needs no radio, and a simulator. Try it:

```sh
uv tool install --from . meshcore-net    # or: pip install -e .
meshcorenet simulate             # net #1 (2026-11-23) as v0.2 would run it
meshcorenet simulate drill       # a drill started, extended and roll-called by direct message
meshcorenet simulate --out events.json   # the events, as the website would receive them
```

Still to come: the radio and website adapters, `setup`/`register`/`doctor`/`run`, and the
service install. Tests: `pytest`; with `MCARC_DIR=../mcarc` they also check this station's
events against the website's own validator.

## Screenshots

From net #1, the first on-air net on the MCARC channel (2026-11-23, 3 check-ins, up to 6 hops).

**Net report:** each check-in's route through the repeaters to the bot (★), coloured by hop
count. Dashed segments pass through a repeater whose position is unknown.

![Net #1 report: map of check-in routes](docs/net-0001/06-report-map.png)
![Net #1 report: check-ins, comments and repeaters used](docs/net-0001/07-report-tables.png)

<table>
<tr>
<td width="50%"><img src="docs/net-0001/02-panel-three-checkins.png" alt="Control panel with check-ins open"></td>
<td width="50%"><img src="docs/net-0001/05-panel-between-nets-multipath.png" alt="Control panel between nets"></td>
</tr>
<tr>
<td><b>Control panel during the net:</b> phase and timer, net control buttons, STAND DOWN,
the channel log and a live check-in map.</td>
<td><b>Between nets:</b> what was heard on the channel in the last hour, with each message's
routes. This is kept in memory only and never stored or published.</td>
</tr>
</table>

More frames are in [`docs/net-0001/`](docs/net-0001/).

## Try it on your laptop (no radio needed)

```bash
python3.12 -m venv .venv            # needs Python 3.10+; macOS's built-in python3 (3.9) is too old
.venv/bin/pip install -e '.[dev]'
.venv/bin/netbot demo --open        # ~40 s simulated net, then opens the map in your browser
```

The demo makes up three past nets, takes a repeater off the air, and runs one net at high
speed. You can then see the map, the missing regulars, the quiet repeater and the text
report that would be emailed. To type as the other stations yourself:

```bash
cp config.example.toml config.toml
.venv/bin/netbot run --sim
#   /op !open                        (you, as net control, by DM)
#   K0ABC Pat: K0ABC Pat EM29 TFC    (a station checking in)
#   /down Hilltop East               (knock a repeater off the air)
#   /op !close
```

## With a real radio

1. **Give the bot its own node.** Flash a spare board (RAK4631, Heltec V3, T1000-E, ...)
   with *Companion* firmware (the USB build for a laptop or Pi) from the MeshCore web
   flasher. A companion node serves one client at a time, so it can't double as your phone's node.
2. Use the MeshCore app to name it (e.g. `NetBot`), set its position (that becomes the star on
   the map), and add the club channel with the same name and key everyone else uses.
3. Plug it in by USB and run `.venv/bin/netbot info`. That lists its channels (put the club
   channel's slot number in `[radio] channel_idx`) and its contacts with their key prefixes
   (put net control operators in `[control] operators`).
4. `.venv/bin/netbot listen` receives only and never transmits. It prints channel traffic with the repeater
   path of each copy heard, which confirms the bot can see paths on your mesh.
5. `.venv/bin/netbot run`. On a laptop, use `caffeinate -i .venv/bin/netbot run` so macOS doesn't
   sleep through the net. Commands can also be typed into this terminal (`!open`, `!close`,
   ...), which is how you drive the bot when it runs on your own node, since you can't DM yourself.

**Bluetooth:** set `transport = "ble"` and `ble_address` to part of the node's name. A
companion node talks to one client at a time and only advertises when nothing is connected,
so disconnect the MeshCore app first. macOS will ask whether your terminal may use Bluetooth.
If the node can't be reached (most often because a phone has it), netbot says why and keeps trying
every 20 s. It does the same if the node drops mid-net, and the panel shows a red banner meanwhile.
Messages queued during an outage are sent when it reconnects, unless they are over 2 minutes old.
`--no-wait` exits instead.
Messages the bot downloads from the node won't appear in the app later.

### Control panel

```bash
.venv/bin/netbot run --gui          # or: netbot run --sim --gui to try it with no radio
```

This opens a page in your browser with the net phase and timer, Open / Close check-ins /
Close / Arm buttons, a **STAND DOWN** button, "say on channel", relayed check-ins, the live
channel log, the check-in table and a map that fills in as stations check in. It works at
phone width. Each run prints a link containing a fresh access code. Commands also need a header
the page adds, and with the default `host = "127.0.0.1"` only this machine can reach it.

Between nets, the panel's map and table show what was heard on the net channel in the last
hour, along with each message's route. This is kept in memory only: it is never stored or published.

### Live view on the club website

With `[publish] live = true`, the bot keeps `reports/live.json` and `reports/live.html`
current during a net. `live.html` is the same page in read-only mode: no buttons, no channel
log. Get `live.json` to the site with `live_command` (any upload) or `live_url` (an HTTPS POST
with a bearer token, which suits a site that has its own API routes). While a net is open the
file refreshes at least every 30 s, so the page can tell a quiet net from a dead feed.

### Controlling the bot (DM to the bot's node)

Only keys listed in `[control] operators` are obeyed. Channel messages can't be used for
this because the sender name on a channel message is just text and anyone can type any name.

| DM | Effect |
|---|---|
| `!arm` | Arm for the next scheduled net. **The bot is off by default**, so someone arms it each week. |
| `!disarm` | Cancel. |
| `!open` | Open a net now. |
| `!traffic` | Close check-ins and read the traffic list. |
| `!close` | Close the net. Reports are written and posted. |
| `!add CALL [note]` | Log a check-in relayed by voice, phone, etc. |
| `!say TEXT` | Post TEXT on the net channel as the bot. |
| `!status`, `!help` | Status, or the list of commands. |
| `!standdown` | Go silent immediately. |

**Stand-down:** if *anyone* posts one of the `standdown_words` on the channel (default
`REAL WORLD`, `EMERGENCY`, `MAYDAY`, `BOT STOP`), the bot drops everything it was about to
send, closes the net as `stood_down`, disarms, and stays silent. A stood-down net is
reported locally only, with nothing posted. Unauthenticated messages can only make the bot
quieter, never make it talk. A false alarm costs nothing: an operator sends `!open` again.

**Modes:** `assist` (default) leaves net control with a human, and the bot only moves phases
when told. `auto` runs check-ins, traffic and close on timers. In both modes the net is
closed after `max_net_minutes`.

## Reports

After each net, `reports/` gets:

| File | Purpose |
|---|---|
| `net-NNNN.html` | Map plus tables. Lines show each check-in's path: station → repeaters → bot, coloured by hop count. A dashed line means part of the path is unknown. Grey dashed circles are regulars who weren't heard. |
| `index.html` | Coverage across recent nets. Thicker lines are links used more often. Areas with members but no links are where to look for dead zones. |
| `net-NNNN.txt` | Plain ASCII, 72 columns, about 2 KB. This is what gets emailed, and it's small enough for Winlink over RF. |
| `net-NNNN.json` | All the data, if the website wants to render it itself. |

You can publish to any or all of these:

- **Website:** set `[publish] command` (e.g. an `rsync` or `git push`) and `public_url`.
  The pages are static, so GitHub Pages or any host works.
- **Discord:** create a channel webhook and set `[discord] webhook_url`. The bot posts a summary.
  If there's no website, it attaches the map page as a file.
- **Email / Winlink:** fill in `[email]` and put the SMTP password in the environment
  variable named by `password_env`. Winlink users can be listed as `CALL@winlink.org`, but
  they must whitelist the sender address.

Re-send or preview: `netbot report` (rebuild files and print the text) and
`netbot publish --dry-run`.

**Where locations come from:** a member's node advert, if it shares a position, or a grid
square typed in the check-in (`K1ABC Pat EM79ux`). Before publishing, member positions are
rounded to `station_decimals` (2 ≈ 1 km).

**What the numbers mean:** hop counts and paths come from the packets themselves. SNR/RSSI
cover only the *last* hop into the bot's node. Everything is seen from where the bot's
node sits, so a station that reaches other members but not the bot shows up as missing.
Observers (below) fix that.

## Observers (planned)

Observers are repeaters or capture nodes that upload every packet they hear to MQTT, for
example [meshcoretomqtt](https://github.com/Cisien/meshcoretomqtt),
[CoreScope](https://github.com/Kpa-clawbot/CoreScope), or observer firmware builds. Each one
is another listening post. `netbot/observers.py` already decodes raw observer packets
(using the channel key) into receptions tagged with the observer that heard them, and the
reports already draw a path to whichever observer heard each copy. The MQTT subscription
itself still needs writing, because each observer project uses a different topic and JSON layout.

## Layout

```
netbot/
  net.py        net state machine (pure logic, tested with a fake clock)
  radio.py      MeshCore companion connection via the `meshcore` library
  sim.py        simulated mesh + demo
  runner.py     event loop, paced transmitter, publishing hand-off
  store.py      SQLite log
  report.py     stats, path resolution, history, text report
  webpage.py    Leaflet map pages
  discord.py    webhook post
  emailer.py    SMTP
  observers.py  decode observer packets
  web.py        control panel server + live feed for the website
  livepage.py   the live page (control and public modes)
  console.py    commands typed in the terminal
tests/          .venv/bin/pytest
```

## Running it permanently on a Raspberry Pi

Same steps, then run it as a systemd service with `Restart=always`. Restarting never re-arms
the bot (it starts disarmed), and a net left open by a crash is marked `interrupted` on the
next start.
