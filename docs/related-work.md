# Related work

Surveyed 2026-11-24, after net #1. This is from public docs and project pages, not from
reading other projects' code. Items marked *unconfirmed* need checking against the code.
"netbot" below is MeshCoreNet's v0.1 prototype, which ran net #1; v0.2 replaced it.

## agessaman/meshcore-bot (closest match)

<https://github.com/agessaman/meshcore-bot>: "a multi-function, extensible, utility bot for
MeshCore networks." Python 3.10+, MIT licence, serial/BLE/TCP. When surveyed it had about 223
stars and 1,400+ commits, so it is mature and actively developed.

What it already does that overlaps with netbot:

| Area | meshcore-bot | netbot |
|---|---|---|
| MeshCore connection | serial / BLE / TCP | serial / BLE / TCP |
| Route reporting | `path`/`route` (a message's path), `trace` (hop count and SNR per hop), `multitest` (unique paths heard in 6 s), `stats paths` | Path of every check-in from RX-log packets; per-net route map |
| Check-ins | Check-in service plugin: one POST per check-in at flush time, `Authorization: Bearer`, fields `packet_hash` (dedup key), `username`, `message`, `channel`, `timestamp`, `source_bot`; sample receiver `scripts/checkin_receiver.py` | Check-ins logged per net; live state POSTed with a bearer token (KD5DX/mcarc#43) |
| Scheduling | Scheduled messages (cron-style) | Arm + weekly schedule |
| Discord | One-way bridge (webhook) | Net summary via webhook |
| Dashboard | Flask web viewer (contacts, mesh graph, packets, live activity) | Net control panel + public live page |
| Observer role | Packet Capture to MQTT; optional zero-hop neighbour discovery | Decoder for observer packets (MQTT feed not wired) |
| Maps | Uploads adverts to map.meshcore.dev; mesh graph | Per-net route map, coverage page |

Not found in its docs: a **directed net** (preamble, check-in/traffic/close phases, batched
ACKs, traffic list, relayed check-ins, stand-down on REAL WORLD), **routes attached to
check-ins** (its check-in payload has no path or hop fields), or **per-net reports**
(missing regulars, quiet repeaters, text report for Winlink). How its check-in plugin
recognises a check-in, and whether it stores per-message paths: *unconfirmed*.

Ideas worth adopting:
- **De-duplicate by packet hash.** Several bots or observers hearing the same check-in should
  produce one record. netbot already computes a message hash, but the report does not expose it.
- The check-in API is close to ours, so it may be possible to make the two compatible.

## Weekly mesh nets elsewhere

- **Freq51 (Utah)**, <https://freq51.net/weeklynet>: Meshtastic, Wednesdays 17:00–23:59 MT.
  Check-ins use a fixed format, `LONG NAME - CITY, STATE #FREQ51`, are reported automatically
  to a Discord channel, and are verifiable on a Meshview `/net` page. A summary report with
  total check-ins and activity stats is posted the next morning.
- **Bay Mesh**, <https://bayme.sh/docs/weekly-net/>: Meshtastic, Wednesdays 17:00–18:00.
  Format `LONG NAME - CITY #BayMeshNet`, with a check-in log on Meshview `/net` and a Discord
  voice call alongside.
- **Denver Mesh**, <https://denvermesh.org/more-info/weekly>: weekly net with Meshtastic **and
  MeshCore** channels, plus an MQTT option for people out of mesh range.

These are logging nets with an open check-in window, not directed drills. The useful idea is
the **hashtag check-in format**. Only messages carrying the tag count, which settles the
"GN All counted as a check-in" problem from net #1.

## Coverage and route visualisation

- **CoreScope**, <https://github.com/Kpa-clawbot/CoreScope>: self-hosted analyser fed by
  MQTT observers. It shows live packets, animated route playback, packet tracing and
  per-node analytics.
- **MeshMapper**, <https://wiki.meshmapper.net>: coverage mapping, with the repeater path
  behind each reception.
- Also: map.meshcore.dev; MeshCoreScanner (iOS); the LetsMesh packet analyser.

These cover "who can hear whom" across the whole mesh. None of them, as far as their pages
say, produce a per-net report tied to check-ins.

## Other bots (Meshtastic)

- meshing-around, <https://github.com/SpudGunMan/meshing-around>: BBS/utility bot. Its
  `checkin` command is for asset/safety check-ins, not nets.
- meshtastic-check-mate: radio-check responder.
