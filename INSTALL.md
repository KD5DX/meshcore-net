# Installing a MeshCoreNet station

About half an hour, most of it waiting for an officer to add the station on the website.

## 1. The node

The station needs a MeshCore node of its own. Nobody's phone can use it while the station
runs: a node serves one connection at a time.

1. Flash it with companion firmware at [flasher.meshcore.co.uk](https://flasher.meshcore.co.uk).
   The **USB** build (`companion_radio_usb`) is the steadiest. The Bluetooth build works too.
2. In the MeshCore app, give it a name with "Bot" in it (community bot guidelines ask for
   that), e.g. `KD5DX NetBot`, set it to the region's radio settings, and send a **flood
   advert** so the mesh knows it.
3. Bluetooth build only: disconnect the app from it (or turn off that phone's Bluetooth).

The net channel needs no setup: if it is a `#hashtag` channel and the node lacks it, the
station adds it to a free slot.

## 2. The computer

A Raspberry Pi on Raspberry Pi OS Lite (64-bit, Bookworm or later) is the usual choice; a
Pi Zero 2 W is enough. Plug the node into a USB data port (a Pi Zero needs an OTG adapter).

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
station's id (lowercase letters, digits and hyphens, e.g. `kd5dx-1`; the officer uses the same
name). It makes the **station key** and prints its fingerprint and public key. Everything is
kept in `~/.config/meshcorenet/`. **Never share `station.key`**: it is how the website knows
reports come from this station.

## 4. Register it with the website

Any one of these:

| Method | You | An officer |
|---|---|---|
| **Key in Keystatic** | Send the officer the public key that `setup` printed | Keystatic → *Net Stations* → new entry named after the station id, paste the public key, save |
| **Self-register** | `meshcorenet register`, then read the fingerprint out to the officer | Copies the pending key into *Net Stations* the same way, after checking the fingerprint matches |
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
| website: refused this station (unknown-key) | The key is not in *Net Stations* yet, or the deploy has not finished |
| website: refused this station (clock-skew) | The computer's clock is off: check it has internet time (NTP) |
| radio: ... isn't advertising / not found | A phone is connected to the node, or it is off or out of range |
| radio: no USB serial device | Cable (some are power-only), or the node is not on USB companion firmware |
| channel: the node has no channel 'X' | A private channel must be added to the node in the app (a `#hashtag` one is added automatically) |

## 6. Run it at boot (Linux)

```sh
sudo ~/.local/bin/meshcorenet install-service --home ~/.config/meshcorenet --user "$USER"
```

The service starts after the network is up and the clock is synchronised, and restarts
whenever it stops. A scheduled net never opens on a wrong clock.

```sh
meshcorenet status                 # what it is doing, the next net, the last events
journalctl -u meshcorenet -f       # its log
meshcorenet update                 # upgrade from GitHub and restart
```

MeshCoreNet is published only on GitHub, not on PyPI. Install and upgrade it as above, never
with `pip install meshcore-net`: that name on PyPI could belong to anybody.

On a laptop, run `meshcorenet run` in a terminal instead. On macOS, `caffeinate -is meshcorenet
run` keeps the Mac from sleeping while it is idle, but **not with its lid closed on battery**:
then it sleeps anyway, waking for a few seconds every couple of minutes, and the station drops
its radio and runs no net. Keep a Mac that runs a net on mains power with its lid open. The
station notices when its computer slept: it logs each sleep, `meshcorenet status` and
`doctor` show them, and the website's net console and alerts say so.

## Testing against a website on your own computer

`site = "http://localhost:4321"` is allowed (plain HTTP is refused for anything else). Use a
test channel such as `#mcarc-test`, never the club's net channel, and remember that a station
registered on a test website is not registered on the real one.

## Swapping hardware

- **A new node:** plug it in and restart the station. The station key stays, so nothing
  changes on the website. Send a flood advert from the new node.
- **A new computer:** either copy `~/.config/meshcorenet/` across (keep `station.key`
  private), or set up afresh and register the new key; an officer then deletes the old
  *Net Stations* entry.
