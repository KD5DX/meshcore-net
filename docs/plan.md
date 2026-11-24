# Plan

Updated 2026-11-24, after net #1 and a survey of related work ([related-work.md](related-work.md)).

## Where things stand

- **Working on the air:** BLE connection that waits for the node and reconnects; control panel
  (open, close check-ins, close, say, relayed check-ins, stand-down); batched ACKs; per-check-in
  route capture with 2-byte repeater IDs; per-net report with map, text and JSON.
- **Net #1** (2026-11-23, MCARC channel): 5 minutes, 3 check-ins, up to 6 hops. Screenshots are
  in [net-0001/](net-0001/).
- **Built but untested on the air:** Discord webhook, email/Winlink, live feed to a website,
  observer decoding, auto mode, scheduled arming.
- **Website:** the proposal and data contract are in KD5DX/mcarc#43, with nothing built on the
  site yet.

## What the survey changes

1. **netbot is not the only MeshCore bot.** agessaman/meshcore-bot is mature, MIT-licensed and
   widely used, and it already covers connections, route commands, scheduling, Discord, a web
   dashboard and observer capture. What it does not appear to cover is netbot's core: a directed
   net with route-annotated check-ins and per-net reports.
2. **Other weekly mesh nets use a hashtag check-in format** (`#FREQ51`, `#BayMeshNet`). That
   settles the open check-in-rule question better than any rule we could invent.
3. **De-duplicating by packet hash** is the established way to merge reports from several
   listeners (bots and observers). netbot should expose the hash it already computes.

## Decisions needed

| # | Decision | Options | Leaning |
|---|---|---|---|
| D1 | What counts as a check-in | any message · contains a callsign · carries a tag such as `#MCARCNET` | Tag, with callsign/grid parsed from the same message |
| D2 | Net style | directed drill (net control, phases) · open window (Freq51 style) · both | Both: directed for emcomm practice, open window for health checks |
| D3 | Standalone or plugin | keep netbot standalone · port the net controller and reports into meshcore-bot as a plugin | Decide after D4's evaluation |
| D4 | Evaluate meshcore-bot | run it on a node; read its check-in plugin and path storage | Do this before more feature work |
| D5 | Website visibility | public · members-only | Open; tracked in #43 |

## Next steps, in order

1. **Evaluate meshcore-bot** on a node (D4): connection handling, web viewer, `path`/`trace`,
   check-in plugin, whether it stores paths. Write the findings into related-work.md and make D3.
2. **Check-in tag** (D1): add a `checkin_tag` setting. Messages without the tag are logged as
   "heard" but not as check-ins. Put the tag in the preamble. Try it on the next practice net.
3. **Data contract** (#43): add `msg_hash` to each check-in as a de-duplication key, and look at
   compatibility with meshcore-bot's check-in API. Settle schema 2 (routes for every message,
   `radio.connected`).
4. **Map and report fixes from net #1:** offset stations that share a grid square; show only
   repeaters that carried traffic by default; change public wording ("Open the net by command").
5. **Dedicated club node** with an external antenna, named for the club, at a site other than
   KJ5HST Repeater's, so the bot doesn't hear everything through one repeater.
6. **Observers:** find out where nearby observers (e.g. "Unimatrix_Observer") publish; pick a
   feed (CoreScope / LetsMesh / own MQTT) and wire it to the existing decoder.
7. **Website:** plan #43 in the mcarc repo once D1, D3 and the contract changes are settled.
8. **Compare notes** with Denver Mesh (MeshCore weekly net) and the meshcore-bot author.

## Not planned

General-purpose bot features (weather, games, alerts) are meshcore-bot's territory, and so is a
native desktop app. The browser panel covers that.
