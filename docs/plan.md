# Plan

Updated 2026-11-24, after net #1, a survey of related work ([related-work.md](related-work.md)),
and decisions on net style and channel.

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

## Decisions

| # | Decision | Options | Leaning |
|---|---|---|---|
| D1 | What counts as a check-in | any message · contains a callsign · carries a tag such as `#MCARCNET` | Tag, with callsign/grid parsed from the same message |
| D2 | Net style | directed drill (net control, phases) · open window (Freq51 style) · both | **Decided: an option.** Net control chooses per net; directed for emcomm practice, open window for health checks |
| D3 | Standalone or plugin | keep netbot standalone · port the net controller and reports into meshcore-bot as a plugin | Decide after D4's evaluation |
| D4 | Evaluate meshcore-bot | run it on a node; read its check-in plugin and path storage | Do this before more feature work |
| D5 | Website visibility | public · members-only | Open; tracked in #43 |
| D6 | Net channel | club channel only · selectable | **Decided:** regular nets run on the club channel (MCARC) only; in an emergency net control can pick another channel, including Public. See below |

## Emergency nets on another channel (D6)

Regular nets stay on the club channel. Net control can also open an **emergency net** on any
channel the bot's node has, including Public. That changes some safety defaults, because the
bot was designed around drills:

| | Drill net (club channel) | Emergency net (chosen channel) |
|---|---|---|
| Who opens it | schedule (if armed) or net control | net control only, with an explicit confirm naming the channel |
| Mode | assist or auto (D2) | **assist only**: a human runs the net |
| Stand-down words ("EMERGENCY", "MAYDAY", "REAL WORLD") | silence the bot | **do not apply**: those words are expected traffic. The STAND DOWN button and `!standdown` still work |
| Preamble | drill wording, "send REAL WORLD to stop the bot" | separate emergency preamble with no drill wording |
| Logging | net channel only, during the net | the same, on the chosen channel |
| Website / Discord / email | as configured | **off by default**, with a local report only. Real traffic may be sensitive, and net control can publish afterwards |
| Report | as now | marked as an emergency net, naming the channel |

Other implications:
- Each net records the channel it ran on (index and name), in the database, the report and the
  #43 payload.
- Switching channel loads that channel's key on the node, so routes are captured there too.
  The channel must already exist on the bot's node (Public is always slot 0).
- Public is shared with everyone in range, members or not, so keep the bot's ACKs and
  announcements brief to save airtime.
- A drill that turns into a real event still stands down as it does today. Net control then
  decides whether to open an emergency net.

## Next steps, in order

1. **Evaluate meshcore-bot** on a node (D4): connection handling, web viewer, `path`/`trace`,
   check-in plugin, whether it stores paths. Write the findings into related-work.md and make D3.
2. **Net options** (D2, D6): a per-net style choice (directed or open window), and an emergency
   net on a chosen channel with the safety defaults above. Both are net-controller work, so they
   apply whether netbot stays standalone or becomes a meshcore-bot plugin.
3. **Check-in tag** (D1): add a `checkin_tag` setting. Messages without the tag are logged as
   "heard" but not as check-ins. Put the tag in the preamble. Try it on the next practice net.
4. **Data contract** (#43): add `msg_hash` to each check-in as a de-duplication key, and look at
   compatibility with meshcore-bot's check-in API. Settle schema 2 (routes for every message,
   `radio.connected`, the net's channel and kind: drill or emergency).
5. **Map and report fixes from net #1:** offset stations that share a grid square; show only
   repeaters that carried traffic by default; change public wording ("Open the net by command").
6. **Dedicated club node** with an external antenna, named for the club, at a site other than
   KJ5HST Repeater's, so the bot doesn't hear everything through one repeater.
7. **Observers:** find out where nearby observers (e.g. "Unimatrix_Observer") publish; pick a
   feed (CoreScope / LetsMesh / own MQTT) and wire it to the existing decoder.
8. **Website:** plan #43 in the mcarc repo once D1, D3 and the contract changes are settled.
9. **Compare notes** with Denver Mesh (MeshCore weekly net) and the meshcore-bot author.

## Not planned

General-purpose bot features (weather, games, alerts) are meshcore-bot's territory, and so is a
native desktop app. The browser panel covers that.
