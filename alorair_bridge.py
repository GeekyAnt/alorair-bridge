#!/usr/bin/env python3
"""alorair-bridge

Local bridge for AlorAir Sentinel Wi-Fi dehumidifiers (tested against captures
from a Sentinel HD55S). The unit normally opens a plain TCP connection to
online-app.toovem.com:6200. Point that hostname at this service with a local
DNS record and it will:

  * publish live readings to Home Assistant over MQTT (auto-discovery)
  * accept power and setpoint commands from Home Assistant
  * optionally relay everything to the real cloud so the vendor app keeps working

Frame layout (both directions), all multi-byte fields big-endian:

  0-1    0d 0e          start marker
  2-7    00 x6
  8-13   device MAC
  14-17  unix time      (0 from the unit, real time from the server)
  18-19  data length N
  20     type           09 = control, 0b = status
  21     function       01 heartbeat, 21 power, 23 setpoint, 1c periodic status
  22-25  00 x4
  26..   N data bytes
  +2     checksum       16-bit sum of every preceding byte
  +1     16             end marker
"""

import asyncio
import json
import logging
import os
import signal
import struct
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

log = logging.getLogger("alorair")

START = b"\x0d\x0e"
END = 0x16
HEADER_LEN = 26
OVERHEAD = 29
MAX_DATA = 512

TYPE_CONTROL = 0x09
TYPE_STATUS = 0x0B
FN_HEARTBEAT = 0x01
FN_POWER = 0x21
FN_SETPOINT = 0x23

SETPOINT_MIN = 36
SETPOINT_MAX = 90


# --------------------------------------------------------------------------
# Protocol
# --------------------------------------------------------------------------

def checksum(data: bytes) -> int:
    return sum(data) & 0xFFFF


def build_frame(mac: bytes, ftype: int, fn: int, data: bytes = b"", ts: int = 0) -> bytes:
    body = (
        START
        + bytes(6)
        + mac
        + struct.pack(">IH", ts & 0xFFFFFFFF, len(data))
        + bytes([ftype, fn])
        + bytes(4)
        + data
    )
    return body + struct.pack(">H", checksum(body)) + bytes([END])


@dataclass
class Frame:
    mac: bytes
    ts: int
    ftype: int
    fn: int
    data: bytes
    raw: bytes

    @property
    def mac_hex(self) -> str:
        return self.mac.hex()

    def describe(self) -> str:
        return "type=%02x fn=%02x len=%d data=%s" % (
            self.ftype, self.fn, len(self.data), self.data.hex())


def parse_frame(raw: bytes) -> Frame:
    ts, length = struct.unpack(">IH", raw[14:20])
    return Frame(
        mac=raw[8:14], ts=ts, ftype=raw[20], fn=raw[21],
        data=raw[HEADER_LEN:HEADER_LEN + length], raw=raw,
    )


class FrameBuffer:
    """Splits a TCP byte stream into validated frames.

    feed() returns a list of ("frame", Frame) and ("raw", bytes) items in
    stream order, so a relay can pass through anything it does not recognise.
    """

    def __init__(self) -> None:
        self.buf = bytearray()

    def feed(self, chunk: bytes) -> List[Tuple[str, object]]:
        self.buf.extend(chunk)
        out: List[Tuple[str, object]] = []
        while self.buf:
            if not self.buf.startswith(START):
                idx = self.buf.find(START, 1)
                if idx == -1:
                    # keep a trailing 0d in case the marker is split across reads
                    keep = 1 if self.buf[-1] == START[0] else 0
                    cut = len(self.buf) - keep
                    if cut == 0:
                        break
                    out.append(("raw", bytes(self.buf[:cut])))
                    del self.buf[:cut]
                    if keep:
                        break
                    continue
                out.append(("raw", bytes(self.buf[:idx])))
                del self.buf[:idx]
                continue
            if len(self.buf) < 20:
                break
            length = struct.unpack(">H", self.buf[18:20])[0]
            if length > MAX_DATA:
                out.append(("raw", bytes(self.buf[:1])))
                del self.buf[:1]
                continue
            total = OVERHEAD + length
            if len(self.buf) < total:
                break
            raw = bytes(self.buf[:total])
            ok = raw[-1] == END and struct.unpack(">H", raw[-3:-1])[0] == checksum(raw[:-3])
            if not ok:
                out.append(("raw", bytes(self.buf[:1])))
                del self.buf[:1]
                continue
            out.append(("frame", parse_frame(raw)))
            del self.buf[:total]
        return out


def _s8(value: int) -> int:
    return value - 256 if value > 127 else value


def decode_status(data: bytes) -> Optional[dict]:
    """Decode the 45-byte status payload. Positions marked (?) are unconfirmed."""
    if len(data) < 24:
        return None
    power = bool(data[3])
    compressor = bool(data[6])
    return {
        "power": power,
        "compressor": compressor,
        "fan": bool(data[7]),
        "temperature_c": _s8(data[8]),
        "temperature_f": data[9],
        "humidity": data[10],
        "grains": data[15],
        "coil_temperature_c": _s8(data[22]),   # (?) tracks coil warm-up after compressor stop
        "setpoint": data[23],
        "action": "off" if not power else ("drying" if compressor else "idle"),
        "raw": data.hex(),
    }


# Status positions decode_status() already reports. Everything else is
# unidentified and is logged whenever it changes, so counters and rare flags
# (defrost, faults, continuous mode) can be matched to what the unit was doing.
KNOWN_POSITIONS = frozenset((3, 6, 7, 8, 9, 10, 15, 22, 23))


def unidentified_changes(old: bytes, new: bytes) -> List[str]:
    """Describe changes in status bytes that have no decoded meaning yet."""
    if len(old) != len(new):
        return ["length %d->%d" % (len(old), len(new))]
    return ["%d: %02x->%02x" % (i, old[i], new[i])
            for i in range(len(new))
            if i not in KNOWN_POSITIONS and old[i] != new[i]]


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

@dataclass
class Config:
    listen_host: str = "0.0.0.0"
    listen_port: int = 6200
    mode: str = "relay"                      # relay | local
    upstream: Tuple[Tuple[str, int], ...] = (("47.77.188.71", 6200), ("43.110.37.64", 6200))
    mqtt_host: str = ""
    mqtt_port: int = 1883
    mqtt_username: str = ""
    mqtt_password: str = ""
    base_topic: str = "alorair"
    discovery_prefix: str = "homeassistant"
    device_name: str = "AlorAir Dehumidifier"
    device_model: str = "Sentinel HD55S"

    @classmethod
    def from_env(cls) -> "Config":
        cfg = cls()
        env = os.environ
        cfg.listen_host = env.get("LISTEN_HOST", cfg.listen_host)
        cfg.listen_port = int(env.get("LISTEN_PORT", cfg.listen_port))
        cfg.mode = env.get("MODE", cfg.mode).strip().lower()
        if cfg.mode not in ("relay", "local"):
            raise SystemExit("MODE must be 'relay' or 'local'")
        if env.get("UPSTREAM"):
            hosts = []
            for item in env["UPSTREAM"].split(","):
                host, _, port = item.strip().partition(":")
                hosts.append((host, int(port or 6200)))
            cfg.upstream = tuple(hosts)
        cfg.mqtt_host = env.get("MQTT_HOST", "")
        cfg.mqtt_port = int(env.get("MQTT_PORT", cfg.mqtt_port))
        cfg.mqtt_username = env.get("MQTT_USERNAME", "")
        cfg.mqtt_password = env.get("MQTT_PASSWORD", "")
        cfg.base_topic = env.get("BASE_TOPIC", cfg.base_topic).strip("/")
        cfg.discovery_prefix = env.get("DISCOVERY_PREFIX", cfg.discovery_prefix).strip("/")
        cfg.device_name = env.get("DEVICE_NAME", cfg.device_name)
        cfg.device_model = env.get("DEVICE_MODEL", cfg.device_model)
        return cfg


# --------------------------------------------------------------------------
# Home Assistant discovery
# --------------------------------------------------------------------------

def discovery_configs(cfg: Config, mac_hex: str) -> List[Tuple[str, dict]]:
    base = "%s/%s" % (cfg.base_topic, mac_hex)
    uid = "alorair_%s" % mac_hex
    device = {
        "identifiers": [uid],
        "name": cfg.device_name,
        "manufacturer": "AlorAir",
        "model": cfg.device_model,
        "connections": [["mac", ":".join(mac_hex[i:i + 2] for i in range(0, 12, 2))]],
    }
    availability = {
        "availability": [
            {"topic": "%s/bridge/status" % cfg.base_topic},
            {"topic": "%s/available" % base},
        ],
        "availability_mode": "all",
    }

    def topic(component: str, key: str) -> str:
        return "%s/%s/%s/%s/config" % (cfg.discovery_prefix, component, uid, key)

    def entity(key: str, name: Optional[str], extra: dict) -> dict:
        payload = {"name": name, "unique_id": "%s_%s" % (uid, key), "device": device}
        payload.update(availability)
        payload.update(extra)
        return payload

    def sensor(key: str, name: str, extra: dict) -> Tuple[str, dict]:
        merged = {"state_topic": "%s/%s" % (base, key), "state_class": "measurement"}
        merged.update(extra)
        return topic("sensor", key), entity(key, name, merged)

    def running(key: str, name: str) -> Tuple[str, dict]:
        return topic("binary_sensor", key), entity(key, name, {
            "state_topic": "%s/%s" % (base, key),
            "payload_on": "ON", "payload_off": "OFF", "device_class": "running",
        })

    return [
        (topic("humidifier", "dehumidifier"), entity("dehumidifier", None, {
            "device_class": "dehumidifier",
            "command_topic": "%s/power/set" % base,
            "state_topic": "%s/power" % base,
            "payload_on": "ON", "payload_off": "OFF",
            "target_humidity_command_topic": "%s/setpoint/set" % base,
            "target_humidity_state_topic": "%s/setpoint" % base,
            "current_humidity_topic": "%s/humidity" % base,
            "action_topic": "%s/action" % base,
            "min_humidity": SETPOINT_MIN, "max_humidity": SETPOINT_MAX,
        })),
        sensor("humidity", "Humidity", {"device_class": "humidity", "unit_of_measurement": "%"}),
        sensor("temperature", "Temperature",
               {"device_class": "temperature", "unit_of_measurement": "°F"}),
        sensor("grains", "Moisture content",
               {"unit_of_measurement": "gr/lb", "icon": "mdi:water-opacity"}),
        sensor("coil_temperature", "Coil temperature",
               {"device_class": "temperature", "unit_of_measurement": "°C"}),
        running("compressor", "Compressor"),
        running("fan", "Fan"),
        (topic("sensor", "raw"), entity("raw", "Raw status", {
            "state_topic": "%s/raw" % base,
            "entity_category": "diagnostic",
            "enabled_by_default": False,
            "icon": "mdi:hexadecimal",
        })),
    ]


def state_messages(cfg: Config, mac_hex: str, st: dict) -> List[Tuple[str, str]]:
    base = "%s/%s" % (cfg.base_topic, mac_hex)
    onoff = lambda flag: "ON" if flag else "OFF"   # noqa: E731
    return [
        ("%s/power" % base, onoff(st["power"])),
        ("%s/compressor" % base, onoff(st["compressor"])),
        ("%s/fan" % base, onoff(st["fan"])),
        ("%s/action" % base, st["action"]),
        ("%s/humidity" % base, str(st["humidity"])),
        ("%s/temperature" % base, str(st["temperature_f"])),
        ("%s/grains" % base, str(st["grains"])),
        ("%s/coil_temperature" % base, str(st["coil_temperature_c"])),
        ("%s/setpoint" % base, str(st["setpoint"])),
        ("%s/raw" % base, st["raw"]),
    ]


# --------------------------------------------------------------------------
# MQTT
# --------------------------------------------------------------------------

class NullMqtt:
    """Used when MQTT_HOST is not set: log what would have been published."""

    def start(self) -> None:
        log.warning("MQTT_HOST not set: running without MQTT (log only)")

    def stop(self) -> None:
        pass

    def publish(self, topic: str, payload: str, retain: bool = True) -> None:
        log.debug("mqtt (disabled) %s = %s", topic, payload)


class Mqtt:
    def __init__(self, cfg: Config, loop: asyncio.AbstractEventLoop,
                 on_command: Callable, on_connected: Callable) -> None:
        import paho.mqtt.client as mqtt
        self.cfg = cfg
        self.loop = loop
        self.on_command = on_command
        self.on_connected = on_connected
        self.bridge_topic = "%s/bridge/status" % cfg.base_topic
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="alorair-bridge")
        if cfg.mqtt_username:
            self.client.username_pw_set(cfg.mqtt_username, cfg.mqtt_password)
        self.client.will_set(self.bridge_topic, "offline", retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

    def start(self) -> None:
        self.client.connect_async(self.cfg.mqtt_host, self.cfg.mqtt_port, keepalive=60)
        self.client.loop_start()

    def stop(self) -> None:
        try:
            self.client.publish(self.bridge_topic, "offline", retain=True).wait_for_publish(2)
        except Exception:
            pass
        self.client.loop_stop()
        self.client.disconnect()

    def publish(self, topic: str, payload: str, retain: bool = True) -> None:
        self.client.publish(topic, payload, retain=retain)

    def _on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            log.error("MQTT connection refused: %s", reason_code)
            return
        log.info("MQTT connected to %s:%d", self.cfg.mqtt_host, self.cfg.mqtt_port)
        client.publish(self.bridge_topic, "online", retain=True)
        client.subscribe("%s/+/power/set" % self.cfg.base_topic)
        client.subscribe("%s/+/setpoint/set" % self.cfg.base_topic)
        self.loop.call_soon_threadsafe(self.on_connected)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties) -> None:
        log.warning("MQTT disconnected: %s", reason_code)

    def _on_message(self, client, userdata, msg) -> None:
        parts = msg.topic.split("/")
        if len(parts) < 4:
            return
        mac_hex, what = parts[-3], parts[-2]
        payload = msg.payload.decode("utf-8", "replace").strip()
        asyncio.run_coroutine_threadsafe(self.on_command(mac_hex, what, payload), self.loop)


# --------------------------------------------------------------------------
# Bridge
# --------------------------------------------------------------------------

class DeviceConn:
    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self.peer = writer.get_extra_info("peername")
        self.lock = asyncio.Lock()
        self.mac: Optional[bytes] = None
        self.upstream_writer: Optional[asyncio.StreamWriter] = None

    async def send(self, data: bytes) -> None:
        async with self.lock:
            self.writer.write(data)
            await self.writer.drain()


class Bridge:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.mqtt = NullMqtt()
        self.conns: Dict[str, DeviceConn] = {}
        self.discovered: set = set()
        self.last_state: Dict[str, dict] = {}
        self.server: Optional[asyncio.AbstractServer] = None

    # ---- lifecycle -------------------------------------------------------

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        if self.cfg.mqtt_host:
            self.mqtt = Mqtt(self.cfg, loop, self.handle_command, self._mqtt_connected)
        self.mqtt.start()
        self.server = await asyncio.start_server(
            self._handle_device, self.cfg.listen_host, self.cfg.listen_port)
        log.info("listening on %s:%d, mode=%s", self.cfg.listen_host,
                 self.cfg.listen_port, self.cfg.mode)

    async def stop(self) -> None:
        if self.server:
            self.server.close()
        for conn in list(self.conns.values()):
            conn.writer.close()
        self.mqtt.stop()

    def _mqtt_connected(self) -> None:
        # republish discovery and current state after a (re)connect
        self.discovered.clear()
        for mac_hex, st in self.last_state.items():
            self._publish_status(mac_hex, st)
        for mac_hex in self.conns:
            self.mqtt.publish("%s/%s/available" % (self.cfg.base_topic, mac_hex), "online")

    # ---- upstream --------------------------------------------------------

    async def _open_upstream(self):
        for host, port in self.cfg.upstream:
            try:
                return await asyncio.wait_for(asyncio.open_connection(host, port), timeout=5)
            except (OSError, asyncio.TimeoutError) as exc:
                log.warning("upstream %s:%d unreachable: %s", host, port, exc)
        return None

    # ---- device connection ----------------------------------------------

    async def _handle_device(self, reader: asyncio.StreamReader,
                             writer: asyncio.StreamWriter) -> None:
        conn = DeviceConn(writer)
        log.info("device connected from %s", conn.peer)
        upstream_reader = None
        if self.cfg.mode == "relay":
            upstream = await self._open_upstream()
            if upstream:
                upstream_reader, conn.upstream_writer = upstream
            else:
                log.warning("no upstream available: answering this connection locally")

        tasks = [asyncio.create_task(self._device_loop(conn, reader))]
        if upstream_reader is not None:
            tasks.append(asyncio.create_task(self._upstream_loop(conn, upstream_reader)))
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for w in (conn.upstream_writer, writer):
                if w is not None:
                    w.close()
            self._unregister(conn)
            log.info("device disconnected from %s", conn.peer)

    async def _device_loop(self, conn: DeviceConn, reader: asyncio.StreamReader) -> None:
        buf = FrameBuffer()
        while True:
            chunk = await reader.read(4096)
            if not chunk:
                return
            for kind, item in buf.feed(chunk):
                if kind == "frame":
                    await self._on_device_frame(conn, item)
                    payload = item.raw
                else:
                    log.debug("unparsed bytes from device: %s", item.hex())
                    payload = item
                if conn.upstream_writer is not None:
                    conn.upstream_writer.write(payload)
                    await conn.upstream_writer.drain()

    async def _upstream_loop(self, conn: DeviceConn, reader: asyncio.StreamReader) -> None:
        buf = FrameBuffer()
        while True:
            chunk = await reader.read(4096)
            if not chunk:
                return
            for kind, item in buf.feed(chunk):
                if kind == "frame":
                    if not (item.ftype == TYPE_CONTROL and item.fn == FN_HEARTBEAT):
                        log.info("cloud -> device: %s", item.describe())
                    await conn.send(item.raw)
                else:
                    log.debug("unparsed bytes from cloud: %s", item.hex())
                    await conn.send(item)

    async def _on_device_frame(self, conn: DeviceConn, frame: Frame) -> None:
        self._register(conn, frame.mac)
        if frame.ftype == TYPE_STATUS:
            st = decode_status(frame.data)
            if st is None:
                log.warning("short status frame: %s", frame.describe())
                return
            self._publish_status(frame.mac_hex, st)
        elif frame.ftype == TYPE_CONTROL and frame.fn == FN_HEARTBEAT:
            if conn.upstream_writer is None:
                reply = build_frame(frame.mac, TYPE_CONTROL, FN_HEARTBEAT, b"\x00", int(time.time()))
                await conn.send(reply)
        else:
            log.info("device -> cloud (unknown): %s", frame.describe())

    def _register(self, conn: DeviceConn, mac: bytes) -> None:
        mac_hex = mac.hex()
        if self.conns.get(mac_hex) is conn:
            return
        conn.mac = mac
        self.conns[mac_hex] = conn
        log.info("device %s is on connection %s", mac_hex, conn.peer)
        self.mqtt.publish("%s/%s/available" % (self.cfg.base_topic, mac_hex), "online")

    def _unregister(self, conn: DeviceConn) -> None:
        if conn.mac is None:
            return
        mac_hex = conn.mac.hex()
        if self.conns.get(mac_hex) is conn:
            del self.conns[mac_hex]
            self.mqtt.publish("%s/%s/available" % (self.cfg.base_topic, mac_hex), "offline")

    def _publish_status(self, mac_hex: str, st: dict) -> None:
        if mac_hex not in self.discovered:
            for topic, payload in discovery_configs(self.cfg, mac_hex):
                self.mqtt.publish(topic, json.dumps(payload))
            self.discovered.add(mac_hex)
            log.info("published Home Assistant discovery for %s", mac_hex)
        previous = self.last_state.get(mac_hex)
        if previous is None or any(previous[k] != st[k] for k in st if k != "raw"):
            log.info(
                "%s: %s, %d%% RH (target %d%%), %d F, compressor %s, fan %s, coil %d C",
                mac_hex, st["action"], st["humidity"], st["setpoint"], st["temperature_f"],
                "on" if st["compressor"] else "off", "on" if st["fan"] else "off",
                st["coil_temperature_c"])
        if previous is None:
            log.info("%s: raw status %s", mac_hex, st["raw"])
        else:
            changes = unidentified_changes(bytes.fromhex(previous["raw"]),
                                           bytes.fromhex(st["raw"]))
            if changes:
                log.info("%s: unidentified bytes changed [%s] raw=%s",
                         mac_hex, ", ".join(changes), st["raw"])
        self.last_state[mac_hex] = st
        for topic, payload in state_messages(self.cfg, mac_hex, st):
            self.mqtt.publish(topic, payload)

    # ---- commands from Home Assistant -----------------------------------

    async def handle_command(self, mac_hex: str, what: str, payload: str) -> None:
        conn = self.conns.get(mac_hex)
        if conn is None or conn.mac is None:
            log.warning("command for %s ignored: device not connected", mac_hex)
            return
        if what == "power":
            state = payload.upper()
            if state not in ("ON", "OFF"):
                log.warning("bad power payload: %r", payload)
                return
            fn, value = FN_POWER, 1 if state == "ON" else 0
        elif what == "setpoint":
            try:
                value = int(round(float(payload)))
            except ValueError:
                log.warning("bad setpoint payload: %r", payload)
                return
            value = max(SETPOINT_MIN, min(SETPOINT_MAX, value))
            fn = FN_SETPOINT
        else:
            return
        frame = build_frame(conn.mac, TYPE_CONTROL, fn, bytes([value]), int(time.time()))
        log.info("home assistant -> device %s: %s = %d", mac_hex, what, value)
        try:
            await conn.send(frame)
        except OSError as exc:
            log.warning("failed to send command: %s", exc)


async def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s")
    bridge = Bridge(Config.from_env())
    await bridge.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    await bridge.stop()


if __name__ == "__main__":
    asyncio.run(main())
