# AlorAir Sentinel HD55S Wi-Fi protocol

Notes on the protocol between an AlorAir Sentinel HD55S and its cloud server,
worked out from packet captures of one unit and then confirmed by running
that unit against this bridge. This is unofficial and incomplete. Confidence
levels are given throughout.

In the examples the device MAC has been replaced with `aa:bb:cc:dd:ee:ff` and
the checksums recalculated. Everything else is as captured.

## Transport

- The unit resolves `online-app.toovem.com` with an ordinary DNS A query and
  connects to the first address returned, TCP port 6200.
- The connection is plain TCP: no TLS, no login, no registration, no key
  exchange or token. The unit identifies itself only by the MAC address
  inside each frame.
- The server only ever sent heartbeat replies and commands.

### Connection start

Seen identically after two cold boots against the vendor cloud and again
against this bridge:

1. TCP connect.
2. About 1.7 s later the unit sends one heartbeat, then closes the connection
   at once without waiting for a reply.
3. It opens a second connection from the next source port.
4. About 1.7 s later it sends a heartbeat. The server replies.
5. Status frames start a few seconds after that.

### Reconnecting

When the server closed the connection and was listening again a second later,
the unit reconnected within about one second with no power cycle, and carried
on running undisturbed. Behaviour during a longer outage, including whether
it repeats the DNS lookup, has not been tested. After a DNS change the unit
was power cycled to make it look the name up again.

## Frame format

The same layout is used in both directions. Multi-byte fields are big-endian.

| Bytes | Field |
|---|---|
| 0-1 | `0d 0e` start marker |
| 2-7 | zero |
| 8-13 | device MAC |
| 14-17 | Unix time. Zero in frames from the unit, the current time in frames from the server |
| 18-19 | data length N |
| 20 | type: `09` control, `0b` status |
| 21 | function code |
| 22-25 | zero |
| 26 to 26+N-1 | data |
| next 2 | checksum: 16-bit sum of every preceding byte |
| last | `16` end marker |

Total frame length is 29 + N.

## Messages

| Type, function | Direction | Data | Meaning | Confidence |
|---|---|---|---|---|
| `09 01` | unit to server, every 30 s | none | heartbeat | confirmed |
| `09 01` | server to unit | `00` | heartbeat reply, carrying the time | confirmed |
| `09 21` | server to unit | `00` or `01` | power off / on | confirmed, including when sent by this bridge |
| `09 23` | server to unit | one byte | set humidity target, percent | confirmed, including when sent by this bridge |
| `0b 1c` | unit to server, every 10 s | 45 bytes | periodic status | confirmed |
| `0b 21`, `0b 23` | unit to server | 45 bytes | status sent within about a second of a command, echoing the command's function code | confirmed |

The unit acts on a command and reports the new state in under a second.

It is not known whether the unit checks the timestamp in server frames or
needs heartbeat replies to stay connected. The bridge always supplies both.

## Status payload

45 data bytes. Positions are zero-based within the data.

| Pos | Meaning | Confidence | Evidence |
|---|---|---|---|
| 3 | power, 1 = on | confirmed | follows power commands |
| 6 | compressor, 1 = running | confirmed | goes to 0 a few seconds after power-off or after the target is raised above the reading; matched the wattage on an energy-monitoring plug (about 320 W running) |
| 7 | fan, 1 = running | confirmed | stays 1 for about 50-65 s after the compressor stops, then 0 |
| 8 | temperature, °C | confirmed | 16 to 17 as position 9 went 60 to 62 |
| 9 | temperature, °F | confirmed | matches the app |
| 10 | relative humidity, % | confirmed | matches the app |
| 15 | moisture content, grains per pound | confirmed | app showed "042 gr/lb" when the byte was 42 |
| 22 | coil temperature, °C | probable | fell from 17 to 2 in about 40 s of compressor running; climbed back toward room temperature after it stopped; reads 1-3 in steady running. Treated as a signed byte, but no negative value has been seen |
| 23 | humidity target, % | confirmed | follows target commands |

### Not yet identified

| Pos | Seen | Notes |
|---|---|---|
| 0 | always `10` | |
| 17 | 6 to 7 | possibly dew point in °C: in the right range, though a degree or two below a calculated value. A guess |
| 29 | `5c` (92), later `5d` (93) | went up by one at some point across a power cycle and compressor restart. Probably a counter: run hours, compressor starts or power cycles |
| 31 | always `20` (32) | |
| 44 | always `08` | |
| all others | zero | |

### Not yet seen at all

- a continuous-mode flag (the manual says a target below 36% selects
  continuous mode; valid targets are 36-90%)
- a defrost flag
- any fault, drain or pump flag
- traffic for the app's "LOCATED" button, its "Chamber History" view, or
  firmware updates
- any message type other than those listed above

The bridge logs unknown frame types and changes in unidentified status bytes
so these can be filled in.

## Example frames

Spaces separate header, data and trailer (checksum plus end marker).

Periodic status: unit on, compressor and fan running, 16 °C / 60 °F, 57% RH,
42 gr/lb, coil 1 °C, target 49%:

    0d0e000000000000aabbccddeeff00000000002d0b1c00000000
    1000000100000101103c39000000002a0006000000000131
    00000000005c002000000000000000000000000008
    06e816

Heartbeat from the unit:

    0d0e000000000000aabbccddeeff000000000000090100000000 052016

Heartbeat reply from the server (time `6b10399d`):

    0d0e000000000000aabbccddeeff6b10399d0001090100000000 00 067216

Set target to 48% (time `6b1038fb`):

    0d0e000000000000aabbccddeeff6b1038fb0001092300000000 30 072116

Power off (time `6b10399f`) and power on (time `6b1039b4`):

    0d0e000000000000aabbccddeeff6b10399f0001092100000000 00 069416
    0d0e000000000000aabbccddeeff6b1039b40001092100000000 01 06aa16

## Capturing more

On a router or gateway that can see the unit's traffic:

    tcpdump -nn -i <interface> -X -s0 -c 60 host <unit address> and port 6200

Or run the bridge in relay mode with `LOG_LEVEL=DEBUG` and use the vendor app:
anything the cloud sends that is not a heartbeat is logged.
