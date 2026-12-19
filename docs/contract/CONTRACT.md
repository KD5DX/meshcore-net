# MeshCoreNet station API: contract v1.15

This is how a MeshCoreNet station (the software that runs a club's MeshCore net) talks to
its club's website. mcarc.org is the first implementation and the reference. The design
behind it is [`docs/MESH_NET_DESIGN.md`](https://github.com/KD5DX/mcarc/blob/main/docs/MESH_NET_DESIGN.md)
§6.9 and §7.2, in the mcarc repository. This file is the exact rules. The examples in
[`fixtures/`](fixtures/) are what the site and the station software both test against.
The canonical copy of this file and the fixtures is in the MeshCoreNet repository
([KD5DX/meshcore-net](https://github.com/KD5DX/meshcore-net), `docs/contract/`), and mcarc
keeps a pinned copy in `docs/mesh/` for its tests.

On mcarc.org the rules are enforced by `src/utils/mesh-contract.ts` (what may be sent),
`mesh-auth.ts` (who sent it), `mesh-project.ts` (what it becomes in the database),
`mesh-config.ts` (what the station runs from) and `mesh-bulletin.ts` (what it reads out).

## Conventions

- **Base path:** `/api/mesh/v1/`.
- **Bodies are UTF-8 JSON.** A POST must send `Content-Type: application/json`. A body
  that is not valid UTF-8 JSON is refused with 400.
- **Every time is epoch milliseconds, UTC, as an integer**, between 2020 and 2100. A time
  in seconds is refused with 400, and the problem says so. Display strings
  (`until_local`) are for display only.
- **A station id** is lowercase letters, digits and hyphens, 1–40 characters, starting
  and ending with a letter or digit (`kd5dx-1`).
- **A net id** is `<station id>:<opening time in epoch ms>`, e.g. `kd5dx-1:1796693400000`.
- **Error bodies** are `{"error": "<code>", ...}`. A 400 lists up to 20 `problems`, each a
  path and what is wrong with it (`events[3].data.closes_at: must be after opens_at`).

## Authentication

Every endpoint except `POST /register` needs one of two credentials. A request with
neither gets 401 and writes nothing.

### 1. A signature (the primary method)

The station holds an Ed25519 key pair (RFC 8032). Its **public** key, 64 hex characters,
is registered by an officer in Keystatic → *Mesh Net Stations*. The entry's name is the
station's id. The private key never leaves the station.

Each request carries three headers:

| Header | Value |
|---|---|
| `X-MeshCoreNet-Key` | The key's **fingerprint**: the first 16 hex characters of the SHA-256 of the 32 raw public-key bytes |
| `X-MeshCoreNet-Time` | The station's clock, epoch ms, 13 digits |
| `X-MeshCoreNet-Signature` | The Ed25519 signature of the signing string, 128 hex characters |

The **signing string** is five lines joined by `\n`, with no trailing newline, signed as
UTF-8:

```
MeshCoreNet-v1
<METHOD, upper case>
<path and query exactly as requested, e.g. /api/mesh/v1/events>
<the X-MeshCoreNet-Time value>
<hex SHA-256 of the exact body bytes; for an empty body e3b0c442…b855>
```

The site refuses a time more than **5 minutes** from its own clock. A replay inside that
window changes nothing, because every write is idempotent. A request that sends
`X-MeshCoreNet-Key` is judged by its signature alone. A bad signature is never retried as
a token.

### 2. A token (for testing, and for sites that cannot check signatures)

`Authorization: Bearer <token>`, where the token is 16–512 characters with no spaces. The
site stores only its SHA-256. On mcarc.org that is the Worker secret `MESH_STATION_TOKENS`:
entries of the form `<station id>:<hex sha256 of the token>`, separated by commas, spaces
or new lines. A malformed entry is skipped and logged.

### The station is the credential

The station id comes from the credential: the Mesh Net Stations entry, or the token's entry.
A body whose `station` field says anything else is refused with 400.

### 401 reasons

The 401 body is `{"error": "unauthorized", "reason": "<reason>"}`:

| Reason | Meaning |
|---|---|
| `missing-credentials` | Neither credential was sent |
| `unknown-key` | No active Mesh Net Stations entry has this fingerprint (or, for `/register`, the fingerprint is not that of the key in the body) |
| `bad-time` | `X-MeshCoreNet-Time` is not 13 digits (seconds?) |
| `clock-skew` | The time is more than 5 minutes off: sync the station's clock |
| `bad-signature` | The signature does not verify: wrong key, or the body, path or method changed |
| `bad-token` | The token is not listed, or the header is malformed |

## Endpoints

| Endpoint | Credential | Success | Errors |
|---|---|---|---|
| `GET /config` | Station | 200 config + `ETag`, or 304 | 401; 503 |
| `POST /events` | Station | 200 `{"stored": n, "duplicates": m}` | 400, 401, 409, 413, 503 |
| `POST /heartbeat` | Station | 204 | 400, 401, 413, 503 |
| `GET /commands` | Station | 200 `{"schema": 1, "commands": [...]}` | 401; 503 |
| `GET /bulletin` (1.9) | Station | 200 bulletin | 401; 503 |
| `POST /register` | Signed by the key in the body | 202 pending, or 200 registered | 400, 401, 413, 429, 503 |

Any other method gets 405. What a station does with each status:

| Status | Meaning | What the station does |
|---|---|---|
| 400 | The request is wrong; nothing was written | Log it and set the batch aside. Resending the same thing will not help |
| 401 | The credential failed; nothing was written | Report the `reason` (`meshcorenet doctor`); keep the batch |
| 409 | `POST /events` only: a `seq` was reused for a different event; nothing was written | Renumber the outbox above `max_seq` and resend |
| 413 | Too large; nothing was written | Split the batch |
| 429 | `POST /register` only: 20 registrations are already pending | Try again later |
| 503 | The site cannot do its part; nothing was written | Keep everything and retry with backoff |

503 is never used for the station's own mistakes, so a station can always retry a 503.

From 1.13 a 503 says why when the site's database refused (`{"error": "unavailable",
"detail": "…", "reason": "…"}`):

- `reason: "database-limit"`: the database has used up its daily allowance and refuses every
  request until it resets. On mcarc.org that is Cloudflare D1's free plan, counted across the
  site's account per UTC day. The response carries `Retry-After`, the seconds until the reset.
  Nothing the station sends can be stored before then.
- `reason: "database"`: any other database failure. No `Retry-After`.

A 503 without `reason` failed for another cause (the site's content did not load, for example),
or comes from a site before 1.13. `detail` is for a person reading a log; never act on its words.
A station may use `reason` and `Retry-After` to say why it is waiting and how long, and to hold
back deliveries until the reset. One that ignores them retries with backoff, as before.

### `GET /config`

What the station runs from. Send `If-None-Match` with the last `ETag` you got: 304 means
nothing you act on has changed. The tag is weak and ignores `generated_at`. 503 means the
site's content did not load. Keep the copy you have, and never read a 503 as "no nets".

```json
{
  "schema": 1,
  "generated_at": 1796170000000,
  "station": "kd5dx-1",
  "timezone": "America/Chicago",
  "club_call": "KD5DX",
  "channel": "#mcarc",
  "checkin_tag": "#MCARCNET",
  "live_url": "mcarc.org/nets/mesh",
  "operators": ["KD5DX", "N0CALL"],
  "emergency_operators": ["N0CALL"],
  "ares": false,
  "ares_coordinators": ["N0CALL"],
  "hidden_stations": [],
  "publish_messages": false,
  "publish_all": ["drill", "emergency"],
  "announcements": { "mode": "count", "count": 1, "every_minutes": null, "include_new": true,
                     "emergency_every_minutes": 30 },
  "wording": {
    "scheduled": { "open": "…", "announce": "…", "close": "…" },
    "open": { "open": "…", "announce": "…", "close": "…" },
    "drill": { "open": "…", "announce": "…", "close": "…" },
    "emergency": { "open": "…", "announce": "…", "close": "…" }
  },
  "occurrences": [
    { "net_slug": "mesh-net", "title": "MCARC Mesh Net", "date": "2026-12-07",
      "opens_at": 1796693400000, "closes_at": 1796697000000, "until_local": "8:30 PM" }
  ]
}
```

- `station` (1.2): the station id the website knows this request's credential as. A
  station whose own id differs has every event refused (400), so it says so in its log and
  in `meshcorenet doctor`. A config without the field comes from a site older than 1.2.
- `operators`: the callsigns that may command the station with `!net` on the net channel
  (by direct message before 1.3), and the callsigns the website's console accepts: the club
  call and every member callsign. On the channel the station reads the callsign from the
  sender's node name, which anyone holding the channel's key can set: a claim, not a proof.
- `emergency_operators` (1.1): the only callsigns that may open an emergency net, or
  extend, close or stop one while it is open, on the channel (checked against the node
  name, as above) or from the console.
  Officers set the list, and the club call is on it only if they list it. It is never
  empty: rather than send an empty list, the site answers 503. The station refuses such a
  command from anyone else with *"Emergency nets are limited to the club's emergency net
  control list."* A config without the field (from a site older than 1.1) leaves emergency
  nets to every operator, as before. With `ares: false` (1.6) a 1.6 station does not use the
  list, but the site still sends it: a station from before 1.6 ignores `ares` and goes by
  this list.
- `ares` (1.6): whether the club runs ARES nets, that is EmCom exercises (kind `drill`) and
  emergency nets. With `false` the station refuses `!net exercise`, `!net drill` and
  `!net emergency` from the channel, the console and its panel, with *"ARES nets are turned
  off for this station."*: a `command` event with `reason: "ares-off"`, or for the console a
  `console.command` with `accepted: false` and that `reply`. Its `!net help` names only the
  other verbs. A net of those kinds that is already open runs to its end. mcarc.org sends
  `false`: "open nets only". A config without the field (from a site older than 1.6) means
  `true`, as before.
- `publish_messages`: whether everything said on the net channel during a net is sent as
  `net.message` (`comment`), or only check-ins and the station's own messages.
- `publish_all` (1.4): the net kinds whose every channel message is sent, whatever
  `publish_messages` says. mcarc.org sends `["drill", "emergency"]`: in an emergency net the
  traffic is the record. A config without it (from a site older than 1.4) means `[]`. (A
  `drill` is what people are told is an *EmCom exercise*, opened by `!net exercise` or
  `!net drill`; the kind's name in the contract does not change.)
- `announcements`: `count` is set only in `count` mode and `every_minutes` only in `every`
  mode. The other one is `null`. `emergency_every_minutes` (1.4) is the drill and
  emergency cadence: those nets announce that often for as long as they run, with no cap on
  the number, and each announcement waits until the channel has been quiet for a minute
  (skipped if no quiet minute comes within half the cadence). Without it, they use the
  cadence above.
- `ares_coordinators` (1.8): the callsigns that may activate an ARES net, by direct message to
  the station with its passcode (see "ARES nets activated by direct message" below). Officers
  set the list; on mcarc.org it is the same list as `emergency_operators`, which the site
  keeps sending for stations before 1.8. It is never empty. A config without it (from a site
  older than 1.8) keeps ARES nets as before 1.8: opened on the channel or from the console by
  `emergency_operators`.
- `wording`: an emergency net's `announce` arrives from 1.4. Without it the station does
  not announce in an emergency net, as before. Every message must fit in 160 bytes with the
  station's `NAME: ` prefix.
- `occurrences`: every ACTIVE mesh net for the next 8 weeks, sorted by `opens_at`. A net
  stays in the list until it closes, so a station that restarts mid-net still finds it.
  The times are computed by the same code as the site's calendar feed, so the two cannot
  disagree, across DST changes included. A net with no start time is left out (and logged).

### `POST /events`

One batch from the station's outbox: `{"schema": 1, "station": "<id>", "events": [...]}`.
At most **100 events** and **256 KB**. Each event is
`{"seq": <int ≥ 1>, "type": "<type>", "at": <epoch ms>, "data": {…}}`.

- **All or nothing.** One D1 transaction. One bad event refuses the batch with 400.
- **Idempotent.** `(station, seq)` is unique. An event resent with the same `seq` and the
  same content is counted in `duplicates` and changes nothing. "Same content" means the
  same `type`, `at` and `data` after the site's normalisation, with key order ignored.
- **A reused seq is a conflict.** An event resent with an existing `seq` and DIFFERENT
  content refuses the whole batch with 409:
  `{"error": "seq-conflict", "conflicts": [<seq>, …], "max_seq": <highest stored>}`. That
  happens when a station loses its store and starts counting again. Without the 409, every
  new event would be dropped quietly as a "duplicate".
- **Own nets only.** `net.opened`, `net.changed` and `net.closed` must name a net whose id
  starts with the sending station's id. A `net.reception`'s `observer` must be the sending
  station.
- **Unique within the batch.** The same `seq` twice in one batch is refused.
- **Forward compatible.** An event whose type is well formed (`[a-z][a-z0-9_]*`, dotted)
  but unknown is stored as sent and otherwise ignored. A known event may carry fields this
  contract does not list. They are stored as sent.
- **Privacy.** The site clamps a member's position (`net.message` `loc`) to 2 decimal
  places, about 1 km, before storing it. Repeater and room-server positions are kept as
  published. A position of exactly `0, 0` (MeshCore's "none") is stored as no position.
  Hex values are lowercased and grid squares normalised (`EL09ab`).

| Event | Fields (`?` = optional; null is the same as absent) |
|---|---|
| `net.opened` | `net` (own), `kind` (`scheduled`/`open`/`drill`/`emergency`), `title` ≤ 200, `channel` ≤ 100, `opens_at`, `closes_at` (after `opens_at`); `net_slug` and `date` (YYYY-MM-DD) required for `scheduled`, else `?`; `opened_by?` (callsign, for a commanded net); and (1.7, an EmCom exercise or an emergency net only) `activated_by?` (callsign ≤ 20) with `activated_node?` (12 hex), `ncs?` (callsign ≤ 20) with `ncs_node?` (12 hex), `purpose?` ≤ 100 |
| `net.changed` | `net` (own), `closes_at` |
| `net.message` | `net`, `msg` (hex, 8–64), `sender` ≤ 100, `text` ≤ 500, `kind` (`checkin`/`comment`/`bot`), `station?` (the sender's callsign) ≤ 40, `grid?` (Maidenhead), `loc?` `{lat, lon, src?}`, `hops?` 0–64, `snr?`, `by?` (1.5: for a `bot` message typed on the station's own panel, the callsign of who typed it; 1.12: for a `checkin` or `comment` an officer typed on the website's console, the callsign of who entered it) ≤ 20 |
| `net.reception` | `net`, `msg`, `observer` (the sender), `hash_size` 1–3, `path` (≤ 64 hop hashes, each `hash_size` bytes of hex; `[]` when heard direct), `via?` (≤ 64 `{hash, name?, lat?, lon?, ambiguous?}`), `snr?`, `rssi?` |
| `net.closed` | `net` (own), `status` (`closed`/`closed_early`/`stopped`/`missed`/`skipped`), `closed_at`, `checkins` ≥ 0; and, for a net that never sent `net.opened` (missed, skipped), `kind?`, `net_slug?`, `date?`, `title?`, `channel?`, `opens_at?`, `closes_at?` |
| `node.seen` | Repeaters and room servers only: `key` (the 6-byte key prefix, 12 hex), `name?`, `type` (`repeater`/`room`), `lat?`, `lon?`, `advert_at?` |
| `command` | A `!net` command heard on the net channel: `from_call` ≤ 20 (the callsign in the sender's node name, else the node name), `key_fp?` (hex: before 1.3, when commands came by direct message, the sender's key; from 1.8, for a direct message, the sender's node, 12 hex), `text` ≤ 500 (a passcode in it is masked: `••••`), `accepted` (bool), `reason?` ≤ 200 (`not-an-operator`, from 1.1 `not-emergency-control`, from 1.6 `ares-off`, from 1.8 `activation-only`, `net-control-by-dm`, and for a direct message `stale`, `usage`, `no-passcode`, `locked-out`, `wrong-passcode`, `no-advert`, `not-a-coordinator`, `not-net-control`; from 1.11 `upgrading`; before 1.3 also `unknown-node`/`key-mismatch`), `via?` (1.5: `panel` for a command pressed on the station's own panel; 1.8: `dm` for a direct message; with either, `accepted` means it did what was asked, as in `console.command`) |
| `net.control` | 1.7: who runs an ARES net from now on. `net` (own; an EmCom exercise or an emergency net), `ncs` (callsign) ≤ 20, `ncs_node?` (12 hex), `by` (callsign) ≤ 20, `by_node?` (12 hex), `why` (`pinned`/`handoff`) |
| `operator.pinned` | Before 1.3 only (a station from 1.3 never sends it; a site still accepts it): `call`, `key_fp` (hex) |
| `console.command` | The result of a website console command: `id` (the command's id from `GET /commands`, integer ≥ 1), `by` (callsign) ≤ 20, `text` ≤ 500, `reply` ≤ 1000 (the station's answers, one per line; may be empty; 1.12: for a typed `!net` command, what the station said on the channel in answer), `accepted?` (1.1, bool: true when the station did what was asked; false when it refused, for the emergency list, ARES nets turned off (1.6), a net already open or no net open, and `reply` says why) |

A `net.changed` for a net the site has no row for changes no row. Send `net.opened` first.
The outbox's order does that.

**When a station sends `node.seen` (1.14).** A station sends `node.seen` for a repeater or room
server when it first hears it, and again only when what the site holds for it would change: its
`name`, `type` or position. A sighting with no name or no position is not a change, because the
site keeps the name and the position it has when a `node.seen` carries none. Nor is a move of
less than 100 m from the position the station last sent (1.15): a repeater with a GPS fix reports
a position that wanders by a few metres between adverts. A node that drifts 100 m or more from
that position, however slowly, is sent again. The station keeps what it sent by the 12-hex `key`,
so a node heard under two public keys that share their first 6 bytes is sent once. It never sends
a node again only because time passed, so the time of a node's latest `node.seen` is when it last
changed, not when it was last heard. To rebuild a site's list (after its database was restored),
the station's operator runs `meshcorenet resync-nodes`, which sends every node again with the
name, type and position the station last sent for it.

**An activation's record (1.7).** Where a club's Emergency Coordinator activates an ARES net
(an EmCom exercise or an emergency net), the net's `net.opened` says so:
- `activated_by` and `activated_node`: the coordinator's callsign, and the first 6 bytes of
  the public key of the node the activation came from;
- `ncs` and `ncs_node`: the net control station named in it, and its node once the station
  knows which one it is;
- `purpose`: what the coordinator said the net is for.

A node is 12 lowercase hex characters, as in `node.seen`. A `net.control` records each later
change: `why: "pinned"` when the station learns the net control's node, `"handoff"` when the
coordinator names another net control (`by` and `by_node` say who did). The site shows the
latest as the net's net control, and the changes in order on the net's report. A net opened
without an activation (a routine net, or an ARES net from a station before 1.7) carries none of
these fields.

### `POST /heartbeat`

Every 30 seconds, always, outside the outbox (a stale heartbeat is worthless). Only the
latest is kept, timed by the **site's** clock, so "station offline" never depends on the
station's clock.

```json
{ "schema": 1, "station": "kd5dx-1", "at": 1796693400000, "version": "0.3.0",
  "uptime_s": 3600, "outbox": 0, "clock_synced": true, "net": null, "commands": true,
  "commit": "c4e3d48", "config_etag": "W/\"fd528ac95b038ae7f432326240ba8f07\"",
  "radio": { "connected": true, "transport": "usb", "firmware": "v1.14.0", "battery_mv": null,
             "channel_found": true, "channel_slot": 3, "problem": null },
  "host": { "sleeps": 2, "asleep_s": 754, "last_sleep_at": 1796690000000, "last_sleep_s": 125 } }
```

Required: `schema`, `station`, `at`, `version`, and `radio.connected`, which the
station-offline alert reads. The rest is optional. `transport` is `usb`, `ble` or `tcp`.
`commands: true` says the station polls `GET /commands`, so the website's console can say
whether a command will be picked up. At most 8 KB.

From 1.2, also optional:
- `radio.channel_found`: whether the node holds the net channel (the config's `channel`).
  `false` with `connected: true` means the station can neither hear nor send on the net.
  Absent means the station is older than 1.2 and did not say, never "no channel".
- `radio.channel_slot`: the node's channel slot holding it, an integer from 0.
- `radio.problem`: why the radio is not connected, or why the net cannot run, ≤ 200
  characters. Free text from the station: a site shows it only to the people who run it.
- `commit`: the source commit the station runs, ≤ 50 (`c4e3d48`, or `c4e3d48-dirty` when
  the checkout had local changes). Absent when it runs from an installed copy.
- `config_etag`: the `ETag` of the `GET /config` answer the station is running from,
  ≤ 100, so the site can say whether it has the current settings.
- `host`: the computer's sleep since the station started (a sleeping computer runs
  nothing: the station neither hears the radio nor reaches the site). `sleeps` and
  `asleep_s` (integers from 0) count and total them. `last_sleep_at` (epoch ms, when it
  fell asleep) and `last_sleep_s` describe the latest, and are absent until there is one.
  The station measures sleep against a clock that stops while the computer sleeps, so a
  changed wall clock does not count.

A heartbeat is answered with 204 and no body. A station counts any other status except
401 as the website being down, so the site must never answer one with a body.

### `GET /commands`

Commands that officers queued for this station on the website's console. A station that
supports them asks every 10 seconds. A site without the console answers 404, and the
station then asks only every 5 minutes.

```json
{ "schema": 1,
  "commands": [ { "id": 41, "text": "NET OPEN 30", "by": "KJ5HST", "created_at": 1796693400000 } ] }
```

- `text` is a command in the station's syntax (`NET OPEN 30`, `NET CLOSE`, …), which the
  console's buttons send. The station runs it as it would run a member's `!net` command on the
  channel, and answers only in `console.command`.
- **From 1.12** `text` may also be a `!net` command an officer typed (`!net news 4`, `!net qni
  N0CALL Bob Castroville`): the channel's `!` marks it. The station runs it as if `by` had sent
  it on the channel:
  - it says it on the channel first, with the callsign in parentheses, as `(KJ5HST) !net news 4`
    (the station's name goes in front of everything it sends). A text that would not fit in 160
    bytes that way is refused, never cut, and so is one past the station's limit on the air (6
    such messages a minute, with its panel's Say) or with its radio down: nothing goes out;
  - it runs it as `by`'s channel command, under the channel's rules (`operators` for the
    commands that need a member's callsign, `emergency_operators`, ARES), and answers on the
    channel, `@KJ5HST …`. `reply` holds the same answers, one per line, and says when an answer
    was rationed;
  - `!net qni [CALL] …` during an open net checks CALL in (`by` if it names no callsign). Its
    `net.message` has `kind: checkin` (`comment` when CALL is already in), `station` CALL,
    `sender` the station's node name, the text as typed, `msg` the id of what went on the air
    (its copies heard back are its receptions), no `hops`, and `by`. With no net open the
    station answers on the channel that none is;
  - no `command` event: a console command is reported as its `console.command` only. A typed
    command and its answers are not part of a net's record, as on the channel; a check-in is.
  - `!net activate` and `!net ncs` keep their console meaning (as `NET ACTIVATE`) and never go
    on the air, since on the channel they carry the ARES passcode. The website never queues a
    typed one.
- `by` is the officer's callsign. The website has already checked who sent the command
  (a person who may edit the club's website, using a callsign on the config's
  `operators`, and for an emergency net one on `emergency_operators`; with `ares: false`
  it queues no exercise or emergency command), so the station does not check `operators`
  again, except for a typed `!net` command (1.12), which is under the channel's rules. It does check `emergency_operators` (1.1), because
  its own net is the one that counts: what the website last heard may be seconds old.
  The net's `opened_by` is `by`.
- The list holds the station's commands that have no result yet and have not expired,
  oldest first. **A command expires 2 minutes after it was queued**, so a station that was
  offline never runs a stale command when it returns.
- **From 1.10** a coordinator may also send `NET ACTIVATE EMERGENCY|EXERCISE <net control>
  [minutes] [purpose]`, and `NET EXTEND`, `NET CLOSE` or `NET STOP` for the activated net that is
  open (see "ARES nets activated by direct message"). For these `by` must be the coordinator the
  signed-in person is, which the website works out from their sign-in, never a callsign they
  choose: the station checks only that `by` is on `ares_coordinators` (and `ares` is true).
- The website hands a command out on every request until the station's
  `console.command` event for its `id` arrives. The station runs each `id` once and
  remembers the ids it has run.
- For a button's `NET …` command the answers that a command on the channel would get go into
  the `console.command` event's `reply` instead. Nothing is sent over the radio in answer.

### `GET /bulletin`

The news and the club's coming nets and events (1.9), which the station reads out on the
channel for `!net news`, `!net event` and `!net events`. A station that supports it asks as it
starts and every hour, 5 minutes after a failure, and keeps the last good copy, so the commands
answer from it while the site is away. A site before 1.9 answers 404: the commands then say
they are not available.

```json
{ "schema": 1, "generated_at": 1796170000000,
  "news": [ { "headline": "TCP/IP over the air",
              "title": "TCP/IP over the air, LoRa APRS, New Wave Hams, more...",
              "url": "https://hamweekly.com/archive/amateur-radio-weekly-issue-449/" } ],
  "events": [ { "at": 1796173200000, "until": 1796173200000, "all_day": false,
                "title": "Thursday Ragchew Net", "where": "145.290 MHz" } ] }
```

- `news`: the newest headlines, at most 5 (a station reads at most 10), newest first.
  `headline` is short (what `!net news` lists, numbered); `title` is the whole headline and
  `url` (https) where to read it (what `!net news N` says). **`null` means the site could not
  read its news source just now: keep the news you have.** `[]` means there is none.
- `events`: soonest first, from now to 31 days ahead, at most 40 (a station reads at most
  100). `at` is when it starts (an all-day item: the start of its first day, club time);
  `until` is when it leaves the list, `at` for a timed item and the end of its last day for an
  all-day or several-day one. The station drops an item whose `until` has passed when it
  answers, so a copy hours or days old still answers right. `where` (a frequency, a channel, a
  place) may be `null`.
- Each string is one line, at most 300 characters. A station leaves out an item it cannot read
  and keeps the rest; it refuses the whole body only if it is not a schema-1 bulletin.
- 503 means the site's content did not load: keep the copy you have. The news source failing
  is not a 503: the answer carries the events and `news: null`.
- **On mcarc.org:** the news is what /news lists under Headlines (Ham Radio Weekly's newest
  issues: `headline` is an issue's first topic); the events are every active net, every Events
  entry, and the monthly meeting, whose date is worked out from Site Settings' Meeting Schedule
  text ("2nd Saturday of every month at 9:00 AM"; text without an "Nth weekday" leaves the
  meeting out, and the site logs it).

### `POST /register`

`{"schema": 1, "public_key": "<64 hex>"}`, at most 2 KB, signed (as above) by that same
key, which proves the sender holds it.

- **200** `{"status": "registered", "station": "<id>"}`: the key is already an active Net
  Stations entry.
- **202** `{"status": "pending", "fingerprint": "<fp>"}`: recorded, or already recorded,
  for an officer to approve by copying the key into Mesh Net Stations. Repeating it adds
  nothing.
- **429** `{"error": "too-many-pending"}`: 20 are already pending.

Registration grants nothing. It stores the key, its fingerprint and when it was first and
last asked for. There is no free text. A pending registration expires 7 days after it was
first made.

## ARES nets activated by direct message (1.8)

With a config that has `ares_coordinators` (and `ares` true), an ARES net (an EmCom exercise
or an emergency net) opens only when a coordinator activates it, by direct message to the
station's node:

| Direct message | From | Does |
|---|---|---|
| `!net activate <passcode> emergency\|exercise <net control> [minutes] [purpose]` | a coordinator | opens the net (60 minutes unless given), naming its net control |
| `!net ncs <passcode> <callsign>` | a coordinator | hands the open activated net to another net control |
| `!net close <passcode>` | a coordinator | closes it |
| `!net extend <minutes>`, `close`, `stop`, `status`, `rollcall` | the net control | runs it |
| `NET ACTIVATE emergency\|exercise <net control> [minutes] [purpose]` on the website's console (1.10) | a coordinator, signed in to the website | opens the net, as the direct message does |
| `NET EXTEND <minutes>`, `NET CLOSE`, `NET STOP` on the website's console (1.10) | a coordinator, signed in to the website | runs the activated net that is open |

- **The passcode** is set on the station (`meshcorenet ares-passcode`) and kept there as a
  hash; it never reaches the website, and is masked (`••••`) in every event and log line. Five
  wrong tries from one node lock that node out for 15 minutes.
- **A coordinator** is a node whose name carries a callsign on `ares_coordinators`. The station
  must have heard the node's advert, to know its name.
- **The net control's node** is the one heard node named with that callsign, if there is exactly
  one; otherwise their first direct message fixes it (`net.control`, `why: "pinned"`). After
  that, only that node runs the net.
- A direct message sent more than 10 minutes before it arrives (by its sender's clock), or one
  already handled, does nothing.
- Every command is a `command` event (`via: "dm"`, `key_fp` the sender's node), accepted or
  refused with its reason, and is answered by direct message (refusals at most once a minute
  per node).
- On the channel, from the console and from the panel, an ARES net cannot be opened
  (`activation-only`), and an activated one cannot be extended, closed or stopped
  (`net-control-by-dm`), except from the console by a coordinator (1.10). Anyone may still ask
  `status` and `help`, and check in.
- **From the console (1.10)** there is no direct message, so no node: the `net.opened` has
  `activated_by` (the console's `by`, also `opened_by`) and no `activated_node`. The website's
  sign-in is what says who the coordinator is. The command is recorded as its `console.command`
  (not a `command` event), whose `reply` says why it was refused: ARES nets turned off, not a
  coordinator, the usage, or a net already open. The net control then runs the net by direct
  message, as after an activation by direct message.
- **What it is worth.** MeshCore encrypts a direct message between the two nodes, with a short
  message authentication code, so the passcode is a gate, not strong authentication. The node
  the activation came from is recorded (`activated_node`) for that reason.
- **Wording (1.8):** `{ncs}` (the net control, else whoever opened the net) and `{purpose}` may
  appear in any template. A purpose that would not fit in 160 bytes is left out of that
  message, not the message itself. A station before 1.8 leaves both as written.

## Fixtures

| File | What it is | What a test must show |
|---|---|---|
| [`fixtures/net-1.json`](fixtures/net-1.json) | A recorded-style net in three `POST /events` batches from station `kd5dx-test`. It includes values the site normalises on purpose | Each batch is accepted |
| [`fixtures/net-1.expected.json`](fixtures/net-1.expected.json) | The responses and rows one replay must produce | One replay gives exactly these. A second gives all duplicates and changes no row |
| [`fixtures/signing.json`](fixtures/signing.json) | Two **test-only** key pairs and three signed requests | The station's signing string, body hash and signature match each vector byte for byte (Ed25519 is deterministic) |

⚠️ The test keys' private halves are published, so they must never be registered. mcarc's
Keystatic reader test fails if one appears in Mesh Net Stations.

## Testing on mcarc.org's own code (in the mcarc repository)

- `npm test` runs the contract, the signing vectors, and the projection SQL against SQLite
  itself (`node:sqlite`): one replay of `net-1` must equal `net-1.expected.json`, and a
  second must change no column of any row.
- **In workerd, against local D1** (never against a Cloudflare preview: previews use the
  production database):
  1. `npx wrangler d1 migrations apply mcarc-mesh --local`
  2. Temporarily add a Mesh Net Stations entry `src/content/meshStations/kd5dx-test.yaml` with
     the test station key from `signing.json`. **Delete it afterwards.**
  3. Optionally put `MESH_STATION_TOKENS='name:<sha256>'` in `dist/server/.dev.vars`
     after building.
  4. `npm run build`, then `npx astro preview`, and replay `net-1` with signed requests.

## Versioning

`schema: 1` is in every body. A body with any other `schema` is refused with 400, and
nothing is written. Within schema 1, new event types and new optional fields may be
added. Anything that changes the meaning of an existing field is schema 2.

**1.1** (December 2026), all within schema 1:
- `GET /config` gains `emergency_operators`. A station from before 1.1 ignores it, and
  with it the restriction.
- `console.command` gains `accepted?`. A site from before 1.1 stores it as sent.
- The station checks a console command against `emergency_operators` when it opens an
  emergency net or acts on one, and a refused direct message's `command` event gives
  `reason: "not-emergency-control"`.

**1.2** (December 2026), all within schema 1:
- `GET /config` gains `station`. A station from before 1.2 ignores it.
- `POST /heartbeat` gains `commit`, `config_etag`, `host`, and in `radio`,
  `channel_found`, `channel_slot` and `problem`. A site from before 1.2 drops them and
  answers 204 as before.

**1.15** (December 2026), all within schema 1:
- A station does not send `node.seen` for a move of less than 100 m from the position it last sent
  for that node (see "`POST /events`", after the table). A station before 1.15 sends every change
  of position, however small, so a repeater with a GPS fix goes up again each time its fix wanders.
  A site needs no change: the position it holds may be up to 100 m from the node's latest.

**1.14** (December 2026), all within schema 1:
- A station sends `node.seen` only for a node that is new, or whose name, type or position changed
  (see "`POST /events`", after the table). A station before 1.14 also sends a node again whenever
  it hears it a day or more after it last sent it, and so sends most of them each time it
  reconnects to its radio and reads the radio's contact list. A site needs no change: what it
  holds for a node is the same, and only the time of its latest `node.seen` means "last changed"
  instead of "last heard".

**1.13** (December 2026), all within schema 1:
- A 503 may carry `reason` (`database-limit` or `database`) and, with `database-limit`, a
  `Retry-After` header (see "Endpoints", after the status table). A station before 1.13 ignores
  both and retries with backoff as before; a site before 1.13 sends neither.

**1.12** (December 2026), all within schema 1:
- `GET /commands` may carry a `!net` command an officer typed on the console. The station says it
  on the channel as `(<by>) <text>`, runs it as `by`'s channel command and answers on the
  channel; the `console.command` `reply` holds the same answers. `!net qni` checks a station in,
  its `net.message` carrying `by` (see "`GET /commands`").
- `net.message.by` (1.5, for a `bot` message) is also on a check-in entered from the console.
- What the station's panel says for someone (Say) goes on the air as `(<callsign>) <text>`
  instead of `<callsign>: <text>`, the operator's choice, so it reads the same as a console's.
- A station before 1.12 answers a typed `!net` text from the console with its help and
  `accepted: false`, and says nothing on the air: a site that offers typed commands before its
  station runs 1.12 sees them refused. A site before 1.12 never sends one.

**1.11** (December 2026), all within schema 1:
- `command.reason` gains `upgrading`: a net opening (`open`, `exercise`, `emergency`, on the
  channel, the console or the panel) refused while the station upgrades itself. During the
  60-second countdown an ARES activation, an emergency net or a scheduled net coming due
  cancels the upgrade instead. A site from before 1.11 stores the reason as any other.
- `!net upgrade` on the channel (an operator's) and the panel's `upgrade` ask the station's
  upgrader to look for a new release; each is a `command` event like any other
  (`via: "panel"` for the panel). The console does not offer it.
- A `!net` command typed in the panel's Say box is said on the channel as typed and then run as
  its typist's channel command: a `command` event with `via: "panel"` and the text as typed.
- The station's own messages about an upgrade are channel messages with no event: none is sent
  during a net, since the station never upgrades during one.

**1.10** (December 2026), all within schema 1:
- `GET /commands` may carry `NET ACTIVATE …` from a coordinator, and `NET EXTEND`, `NET CLOSE`
  and `NET STOP` from a coordinator for the activated net that is open (see "ARES nets activated
  by direct message"). The `net.opened` has `activated_by` and no `activated_node`, which a site
  from 1.7 already accepts. A station before 1.10 answers `NET ACTIVATE` with its help and
  `accepted: false`, and refuses the others as before (`net-control-by-dm`): a site that offers
  them before its station runs 1.10 sees them refused, and nothing opens.

**1.9** (December 2026), all within schema 1:
- `GET /bulletin`: the news and the coming nets and events, for `!net news [n]`, `!net event`
  and `!net events` on the channel (anyone may ask, rationed as `status` is). A station before
  1.9 never asks; a 1.9 station given a 404 by an older site says the commands are not
  available. A `command` event records them as for any channel command.

**1.8** (December 2026), all within schema 1:
- `GET /config` gains `ares_coordinators`. With it, ARES nets are activated by the coordinator's
  direct message and run by the net control's (see "ARES nets activated by direct message").
  A station before 1.8 ignores it and keeps the rules before it; a 1.8 station given a config
  without it does too.
- `command` gains `via: "dm"`, `key_fp` for a direct message, and new reasons.
- The wording gains `{ncs}` and `{purpose}`. A site sends them only to stations from 1.8, or a
  station before it says them as written.

**1.7** (December 2026), all within schema 1:
- `net.opened` gains `activated_by?`, `activated_node?`, `ncs?`, `ncs_node?` and `purpose?`, on
  an EmCom exercise or an emergency net only; a new event, `net.control`, records a net
  control's node and handovers. A site from before 1.7 stores both as sent and shows nothing
  new; a later site projects them from the stored events.

**1.6** (December 2026), all within schema 1:
- `GET /config` gains `ares`. With `false` the station refuses exercises and emergency nets
  (`reason: "ares-off"`), and a net of those kinds already open runs to its end. A station
  from before 1.6 ignores the field and keeps going by `emergency_operators`, which the site
  therefore still sends. A 1.6 station given a config from an older site allows ARES nets
  as before.

**1.5** (December 2026), all within schema 1:
- `command` gains `via?`: `"panel"` for a command pressed on the station's own panel (its
  screen, or a device on the home Wi-Fi signed in with the panel's PIN). With `via`,
  `accepted` means the command did what was asked, as in `console.command`; the station checks
  the callsign pressing against `operators`, and `emergency_operators` as for every command.
- `net.message` gains `by?`: on a `bot` message typed on the panel, the callsign of who typed it.
- A site from before 1.5 keeps both fields in the event's data as sent and shows nothing new.
  A station from before 1.5 never sends them.

**1.4** (December 2026), all within schema 1:
- `GET /config` gains `publish_all`, `announcements.emergency_every_minutes` and
  `wording.emergency.announce`. A station before 1.4 ignores all three: it drops drill and
  emergency traffic when `publish_messages` is off, and an emergency net does not announce.
  A 1.4 station given a config from an older site runs every net as before.
- The station confirms an accepted control command (open, extend, close, …) even when 6
  answers have gone out in the last minute. Questions and refusals stay rationed.

**1.3** (December 2026), all within schema 1:
- Commands move from direct messages to the net channel (`!net open 30`, `!net status`, …),
  at the club's request. A `command` event has no `key_fp` (it is optional from 1.3), and
  `operator.pinned` is no longer sent. A site from before 1.3 refuses a `command` without
  `key_fp`; the station sets that one event aside and delivers the rest, so the only loss
  while the site is older is the record of those commands.
