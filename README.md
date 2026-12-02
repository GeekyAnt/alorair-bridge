# alorair-bridge

Local Home Assistant bridge for the AlorAir Sentinel HD55S Wi-Fi dehumidifier.

> **Unofficial.** This project is not affiliated with, endorsed by or
> supported by AlorAir. It was worked out from network captures of a single
> Sentinel HD55S and has only been tested on that one unit. Other models and
> firmware versions may behave differently. Use it at your own risk.

## What it does

The dehumidifier opens a plain TCP connection to `online-app.toovem.com:6200`
and speaks an unencrypted, unauthenticated binary protocol. This service
stands in for that server. You point the hostname at it with a local DNS
record, and it:

- publishes live readings to Home Assistant over MQTT every 10 seconds, with
  auto-discovery
- accepts power and humidity-target commands from Home Assistant
- in `relay` mode, passes everything on to the vendor cloud as well, so the
  AlorAir app keeps working

Nothing on the dehumidifier is modified. Deleting the DNS record and
restarting the unit puts everything back as it was.

Why bother: the vendor app shows periodic samples that can be many minutes
old. The bridge gives Home Assistant the unit's actual state, including
whether the compressor is running, as the unit reports it.

The protocol is documented in [PROTOCOL.md](PROTOCOL.md).

## Requirements

- A machine on your network that is always on, with Python 3.
  Developed and run on Debian 13 with Python 3.13 and paho-mqtt 2.2.
- An MQTT broker that Home Assistant uses (for example the Mosquitto add-on),
  with Home Assistant's MQTT integration and discovery enabled.
- A router or DNS server where you can add a local DNS record.
- The dehumidifier must be able to reach the bridge on TCP 6200. If it sits
  on an isolated IoT network, add a firewall rule for that.

## Setup

These are the steps used on the author's Debian 13 machine, with the install
path and service user made generic. Addresses below are examples: `10.0.0.10`
is the bridge machine and `10.0.0.20` is the MQTT broker.

### 1. Create an MQTT login

Create a login for the bridge on your broker, for example username `alorair`.
With Home Assistant's Mosquitto add-on, add it under the add-on's
configuration (Logins), or create a Home Assistant user for it.

### 2. Install the service

    sudo apt-get install -y python3-venv git
    sudo useradd --system --home-dir /opt/alorair-bridge --shell /usr/sbin/nologin alorair
    sudo git clone <this repository's URL> /opt/alorair-bridge
    cd /opt/alorair-bridge
    sudo python3 -m venv .venv
    sudo .venv/bin/pip install -r requirements.txt

    sudo install -m 600 -o root -g root deploy/alorair-bridge.env.example /etc/alorair-bridge.env
    sudoedit /etc/alorair-bridge.env        # set MQTT_HOST and MQTT_PASSWORD

    sudo install -m 644 deploy/alorair-bridge.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now alorair-bridge
    journalctl -u alorair-bridge -f

You should see:

    listening on 0.0.0.0:6200, mode=relay
    MQTT connected to 10.0.0.20:1883

`MQTT connection refused: Not authorized` means the username or password in
`/etc/alorair-bridge.env` does not match the broker.

The password lives only in `/etc/alorair-bridge.env`, readable by root.
systemd reads it and passes the values to the service. Do not put real
credentials in the example file; `*.env` files are git-ignored for the same
reason.

### 3. Point the dehumidifier at the bridge

Give the bridge machine a fixed address, then add a local DNS record on your
router or DNS server:

    online-app.toovem.com  ->  A  ->  10.0.0.10

The unit only looks the name up when it opens a connection, so make it
reconnect:

1. Switch the unit off in the app (or at its panel).
2. Wait about a minute, until the fan has stopped.
3. Cut its mains power for 30 seconds, then restore it.
4. Switch it back on, from the app or from Home Assistant.

The log should then show something like:

    device connected from ('10.0.20.50', 53362)
    device aabbccddeeff is on connection ('10.0.20.50', 53362)
    device disconnected from ('10.0.20.50', 53362)
    device connected from ('10.0.20.50', 53363)
    device aabbccddeeff is on connection ('10.0.20.50', 53363)
    published Home Assistant discovery for aabbccddeeff
    aabbccddeeff: drying, 57% RH (target 55%), 60 F, compressor on, fan on, coil 1 C

The connect, disconnect, connect pattern at the start is normal. A new device
appears in Home Assistant under the MQTT integration.

If the unit never connects, check in this order: the DNS record, the firewall
between the unit's network and the bridge, and that the unit was fully power
cycled.

### 4. Undo

Delete the DNS record and power cycle the unit as in step 3. Then
`sudo systemctl disable --now alorair-bridge`.

### Docker

A `Dockerfile` and `docker-compose.yml` are included as an alternative. They
have not been tested by the author.

## Entities

| Entity | Notes |
|---|---|
| Dehumidifier | A `humidifier` entity: on/off, target humidity (36-90%), current humidity, action (off / idle / drying) |
| Humidity | The unit's own sensor, % |
| Temperature | The unit's own sensor, reported in °F |
| Moisture content | Grains per pound, as the unit reports it |
| Compressor | Running / not running |
| Fan | Running / not running |
| Coil temperature | °C. Falls to about 1-2 °C while the compressor runs and climbs back toward room temperature after it stops |
| Raw status | Disabled by default. The 45 status bytes as hex, for decoding the remaining fields |

## Configuration

All settings are environment variables. See
[deploy/alorair-bridge.env.example](deploy/alorair-bridge.env.example).

| Variable | Default | Meaning |
|---|---|---|
| `MODE` | `relay` | `relay` mirrors each device connection to the vendor cloud and answers locally if the cloud is unreachable. `local` never contacts the cloud; the vendor app will show the unit as offline |
| `UPSTREAM` | two IP addresses | Vendor cloud addresses as `host:port`, comma-separated. Use IP addresses, not the hostname, or the DNS override will loop the bridge back to itself |
| `MQTT_HOST` | unset | Broker address. If unset the bridge runs without MQTT and only logs |
| `MQTT_PORT` | `1883` | |
| `MQTT_USERNAME`, `MQTT_PASSWORD` | unset | |
| `LISTEN_HOST`, `LISTEN_PORT` | `0.0.0.0`, `6200` | The unit always connects to port 6200 |
| `BASE_TOPIC` | `alorair` | MQTT topic prefix |
| `DISCOVERY_PREFIX` | `homeassistant` | Home Assistant discovery prefix |
| `DEVICE_NAME`, `DEVICE_MODEL` | `AlorAir Dehumidifier`, `Sentinel HD55S` | Shown in Home Assistant |
| `LOG_LEVEL` | `INFO` | `DEBUG` also logs bytes that could not be parsed |

## Logging

The bridge logs a line each time the decoded state changes, every command it
sends, any non-heartbeat frame from the cloud, and any frame type it does not
recognise. It also logs the full raw status at start-up and a line whenever a
status byte with no known meaning changes:

    journalctl -u alorair-bridge | grep -E "unidentified|raw status"

If you see those change on your unit, the findings are welcome as an issue.

## Cautions

- **No authentication.** The protocol has no login or encryption. Anything
  that can reach the unit's connection, or that the unit can be pointed at,
  can read and control it. Keep the unit on an isolated network and do not
  expose port 6200 to the internet.
- **Do not cut mains power while the compressor is running.** Switch the unit
  off first and wait for the fan to stop. The compressor has a restart delay
  of roughly three minutes; do not toggle power rapidly.
- **Avoid short-cycling from automations.** Moving the target across the
  current humidity stops or starts the compressor within seconds. Automations
  that change the target or power should not do so every few minutes.
- **Target range is 36-90%.** The bridge clamps to this. According to the
  manual, a target below 36% selects continuous mode, which the bridge does
  not send.
- **The unit's own sensor is what it controls on.** Its readings shift when
  the fan starts (on the test unit, temperature dropped about 2 °C) and may
  differ by several points from a sensor elsewhere in the room.
- **The cloud addresses may change.** `UPSTREAM` holds fixed IP addresses. If
  the vendor app stops updating while Home Assistant still works, look the
  hostname up on a public resolver and update `UPSTREAM`.
- **Firmware updates could change the protocol** or add checks that break
  this. In relay mode the unit remains reachable by the vendor cloud.
- **One unit, limited testing.** See the notice at the top.

## Tests

    python3 test_bridge.py

Checks the frame builder against captured frames byte for byte, the stream
parser against junk and split reads, and both modes against a simulated unit
and a simulated cloud. The tests need no MQTT broker and no dependencies.

## Licence

MIT. See [LICENSE](LICENSE).
