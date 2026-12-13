# Installing a MeshCoreNet station

About half an hour, most of it waiting for an officer to add the station on the website.

## 1. The node

The station needs a MeshCore node of its own. Nobody's phone can use it while the station
runs: a node serves one connection at a time.

1. Flash it with companion firmware at [flasher.meshcore.co.uk](https://flasher.meshcore.co.uk).
   The **USB** build (`companion_radio_usb`) is the steadiest. The Bluetooth build works too.
2. In the MeshCore app, give it a name with "Bot" in it (community bot guidelines ask for
   that), e.g. `MCARC NetBot`, set it to the region's radio settings, and send a **flood
   advert** so the mesh knows it.
3. Bluetooth build only: disconnect the app from it (or turn off that phone's Bluetooth).

**The net channel.** A `#hashtag` channel needs no setup: if the node lacks it, the station
adds it to a free slot. A **private** channel (the MCARC net's is one) has a key of its own,
which the club gives its members on request; mcarc.org/nets/mesh says how. Add it to the
node in the MeshCore app, with that key, before the station takes the node over. The station
never invents a private channel, and `meshcorenet doctor` says when the node lacks it.

**No region scope.** Leave the node's default scope (region) unset. A scope saved on the node
applies to everything it sends, and every repeater on firmware 1.10 or later that lacks that
region drops those messages without telling anyone. The station asks at each connect and
reports a saved scope as a problem, in `doctor`, `status` and the website's console.

Region scopes were looked at on 2026-12-01. The station's library (meshcore 2.3.19) and
companion firmware 1.15 and later support them, but a scope only works once every repeater
around carries the region. Until the area's repeater owners agree on one, the station sends
unscoped, which repeaters forward by default
([MeshCore: region filtering](https://blog.meshcore.io/2026/01/20/region-filtering)).

## 2. The computer

A Raspberry Pi on Raspberry Pi OS (64-bit, Bookworm or later) is the usual choice; a Pi Zero 2
W is enough. Lite does for the station alone. To show the station's panel on a screen attached
to the Pi, install the version with the desktop (MCARC's: a Pi 5 with the official 7-inch
touchscreen). Plug the node into a USB data port (a Pi Zero needs an OTG adapter).

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh     # uv installs Python programs; log out and back in
uv tool install git+https://github.com/KD5DX/meshcore-net
sudo usermod -aG dialout "$USER"                     # USB serial access; log out and back in
```

For testing, a laptop works the same way (Linux, macOS or Windows). On macOS the first
Bluetooth connection asks permission for the terminal app, and a Bluetooth address is a
long ID rather than `AA:BB:...`; `meshcorenet setup` finds it for you.

## 3. Set it up

```sh
meshcorenet setup
```

It asks how the node is connected, the club's website (e.g. `https://mcarc.org`) and this
station's id (lowercase letters, digits and hyphens, e.g. `netbot-1`; the officer uses the same
name). It makes the **station key** and prints its fingerprint and public key. Everything is
kept in `~/.config/meshcorenet/`. **Never share `station.key`**: it is how the website knows
reports come from this station.

## 4. Register it with the website

Any one of these:

| Method | You | An officer |
|---|---|---|
| **Key in Keystatic** | Send the officer the public key that `setup` printed | Keystatic → *Mesh Net Stations* → new entry named after the station id, paste the public key, save |
| **Self-register** | `meshcorenet register`, then read the fingerprint out to the officer | Copies the pending key into *Mesh Net Stations* the same way, after checking the fingerprint matches |
| **Token** | Put `MESHCORENET_TOKEN=...` in `~/.config/meshcorenet/station.env` and set `token_env = "MESHCORENET_TOKEN"` in `config.toml` | The website's admin adds the token's SHA-256 to the Worker secret `MESH_STATION_TOKENS` (for testing) |

The website takes a few minutes to deploy a Keystatic change. `meshcorenet register` says
"Registered" once it has.

## 5. Check it

```sh
meshcorenet doctor
```

Every line should be ✓. Each ✗ says what to fix. The usual ones:

| doctor says | Fix |
|---|---|
| website: refused this station (unknown-key) | The key is not in *Mesh Net Stations* yet, or the deploy has not finished |
| website: refused this station (clock-skew) | The computer's clock is off: check it has internet time (NTP) |
| radio: ... isn't advertising / not found | A phone is connected to the node, or it is off or out of range |
| radio: no USB serial device | Cable (some are power-only), or the node is not on USB companion firmware |
| channel: the node has no channel 'X' | A private channel must be added to the node in the app (a `#hashtag` one is added automatically) |

## 6. Run it at boot (Linux)

```sh
sudo ~/.local/bin/meshcorenet --home ~/.config/meshcorenet install-service --user "$USER"
```

The service starts after the network is up and the clock is synchronised, and restarts
whenever it stops. A scheduled net never opens on a wrong clock.

```sh
meshcorenet status                     # what it is doing, the next net, the last events
journalctl -u meshcorenet -f           # its log
sudo systemctl restart meshcorenet     # restart it
sudo systemctl stop meshcorenet        # stop it (it starts again at the next boot)
meshcorenet update                     # upgrade now (with the upgrader of section 7: under the club's rule)
```

MeshCoreNet is published only on GitHub, not on PyPI. Install and upgrade it as above, never
with `pip install meshcore-net`: that name on PyPI could belong to anybody.

## 7. Upgrades and the panel (Linux)

To upgrade itself to each new release, under the club's rule (README, *Upgrades*):

```sh
sudo ~/.local/bin/meshcorenet --home ~/.config/meshcorenet install-upgrader --user "$USER"
```

The station's panel (README, *The station's panel*) is off until `config.toml`, in
`~/.config/meshcorenet/`, turns it on:

```toml
[panel]
enabled = true
listen = "lan"   # also phones and computers on the home Wi-Fi; leave it out for this computer only
```

Restart the station (`sudo systemctl restart meshcorenet`), then:

```sh
meshcorenet --home ~/.config/meshcorenet panel-pin               # with listen = "lan": the PIN they sign in with
meshcorenet --home ~/.config/meshcorenet install-panel --open    # on this computer's screen, at every login (a desktop)
sudo ~/.local/bin/meshcorenet --home ~/.config/meshcorenet install-panel --policy   # full screen with no touch, once
```

## 8. Or run it by hand (a laptop, for testing)

Without systemd, start it in the background with its log in a file. On macOS, `caffeinate -is`
keeps the Mac awake (on Linux, leave it out):

```sh
nohup caffeinate -is meshcorenet --home ~/.config/meshcorenet run >> ~/.config/meshcorenet/station.log 2>&1 &
meshcorenet --home ~/.config/meshcorenet status    # what it is doing
tail -f ~/.config/meshcorenet/station.log          # its log: each line carries the date and time
pkill -f "meshcorenet --home"                      # stop it cleanly: `status` then says it stopped
```

To restart it, stop it and run the first line again. Nothing restarts it after a crash or a
reboot: that is what the service in section 6 is for.

`caffeinate` does **not** help with the lid closed on battery: the Mac sleeps anyway, waking
for a few seconds every couple of minutes, and the station drops its radio and runs no net.
Keep a Mac that runs a net on mains power with its lid open. The station notices when its
computer slept: it logs each sleep, `meshcorenet status` and `doctor` show them, and the
website's net console and alerts say so.

## Testing against a website on your own computer

`site = "http://localhost:4321"` is allowed (plain HTTP is refused for anything else). Use a
test channel such as `#mcarc-test`, never the club's net channel, and remember that a station
registered on a test website is not registered on the real one.

## Swapping hardware

- **A new node:** add the private net channel to it and leave its region scope unset
  (section 1), then plug it in and restart the station. The station key stays, so nothing
  changes on the website. Send a flood advert from the new node.
- **A new computer:** **stop the old station first** (`sudo systemctl disable --now
  meshcorenet`, or `pkill -f "meshcorenet --home"`). Then either copy `~/.config/meshcorenet/`
  across (keep `station.key` private), or set up afresh and register the new key; an officer
  then deletes the old *Mesh Net Stations* entry.

**Never run two stations for one club.** Each would run every net on the air and answer
every command, and the website would hear everything twice. Nothing prevents it: the
station's lock only stops a second one on the same computer, in the same folder.
