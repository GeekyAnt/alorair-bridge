"""Checks the bridge against frames captured from a real Sentinel HD55S.

The device MAC in the captured frames has been replaced with aa:bb:cc:dd:ee:ff
and the checksums recalculated. Everything else is as captured.
"""
import asyncio
import json

import alorair_bridge as ab

MAC = bytes.fromhex("aabbccddeeff")

STATUS = bytes.fromhex(
    "0d0e000000000000aabbccddeeff00000000002d0b1c00000000"
    "100000010000010110" "3c39" "00000000" "2a" "0006" "00000000" "0131"
    "0000000000" "5c" "0020" "000000000000000000000000" "08"
    "06e816")
HEARTBEAT = bytes.fromhex("0d0e000000000000aabbccddeeff000000000000090100000000" "052016")
SETPOINT_48 = bytes.fromhex("0d0e000000000000aabbccddeeff6b1038fb0001092300000000" "30" "072116")
POWER_OFF = bytes.fromhex("0d0e000000000000aabbccddeeff6b10399f0001092100000000" "00" "069416")
POWER_ON = bytes.fromhex("0d0e000000000000aabbccddeeff6b1039b40001092100000000" "01" "06aa16")
HB_REPLY = bytes.fromhex("0d0e000000000000aabbccddeeff6b10399d0001090100000000" "00" "067216")


def test_protocol():
    assert len(STATUS) == 74 and len(HEARTBEAT) == 29
    # builder reproduces every captured frame byte for byte
    assert ab.build_frame(MAC, 0x09, 0x01) == HEARTBEAT
    assert ab.build_frame(MAC, 0x09, 0x23, b"\x30", 0x6B1038FB) == SETPOINT_48
    assert ab.build_frame(MAC, 0x09, 0x21, b"\x00", 0x6B10399F) == POWER_OFF
    assert ab.build_frame(MAC, 0x09, 0x21, b"\x01", 0x6B1039B4) == POWER_ON
    assert ab.build_frame(MAC, 0x09, 0x01, b"\x00", 0x6B10399D) == HB_REPLY

    # stream splitting, including junk and frames split across reads
    buf = ab.FrameBuffer()
    stream = b"\xff\x00" + HEARTBEAT + STATUS + b"\x0d" + SETPOINT_48
    items = []
    for i in range(0, len(stream), 7):
        items += buf.feed(stream[i:i + 7])
    frames = [i for k, i in items if k == "frame"]
    raws = b"".join(i for k, i in items if k == "raw")
    assert [f.fn for f in frames] == [0x01, 0x1C, 0x23], [f.fn for f in frames]
    assert raws == b"\xff\x00\x0d", raws
    assert b"".join(i.raw if k == "frame" else i for k, i in items) == stream

    st = ab.decode_status(frames[1].data)
    assert st["power"] and st["compressor"] and st["fan"]
    assert (st["temperature_f"], st["temperature_c"], st["humidity"]) == (60, 16, 57)
    assert (st["grains"], st["setpoint"], st["coil_temperature_c"]) == (42, 49, 1)
    assert st["action"] == "drying"

    # a corrupted checksum is not accepted as a frame
    bad = bytearray(STATUS)
    bad[40] ^= 1
    assert not [i for k, i in ab.FrameBuffer().feed(bytes(bad)) if k == "frame"]

    for topic, payload in ab.discovery_configs(ab.Config(), MAC.hex()):
        json.dumps(payload)
        assert topic.startswith("homeassistant/")
    old = STATUS[26:71]
    changed = bytearray(old)
    changed[10] = 0x40      # humidity: decoded, not reported
    changed[29] = 0x5d      # unidentified counter
    changed[40] = 0x01      # unidentified, previously zero
    assert ab.unidentified_changes(old, old) == []
    assert ab.unidentified_changes(old, bytes(changed)) == ["29: 5c->5d", "40: 00->01"]
    assert ab.unidentified_changes(old, old + b"\x00") == ["length 45->46"]

    print("protocol ok")


class RecMqtt(ab.NullMqtt):
    def __init__(self):
        self.msgs = {}

    def start(self):
        pass

    def publish(self, topic, payload, retain=True):
        self.msgs[topic] = payload


async def read_frame(reader):
    buf = ab.FrameBuffer()
    while True:
        chunk = await asyncio.wait_for(reader.read(4096), 3)
        assert chunk, "connection closed"
        frames = [i for k, i in buf.feed(chunk) if k == "frame"]
        if frames:
            return frames[0]


async def test_local():
    cfg = ab.Config(listen_host="127.0.0.1", listen_port=16200, mode="local")
    bridge = ab.Bridge(cfg)
    await bridge.start()
    bridge.mqtt = rec = RecMqtt()

    # the unit's first connection: one heartbeat, then it hangs up
    r, w = await asyncio.open_connection("127.0.0.1", 16200)
    w.write(HEARTBEAT)
    await w.drain()
    w.close()

    r, w = await asyncio.open_connection("127.0.0.1", 16200)
    w.write(HEARTBEAT)
    reply = await read_frame(r)
    assert (reply.ftype, reply.fn, reply.data) == (0x09, 0x01, b"\x00") and reply.ts > 0
    w.write(STATUS)
    await w.drain()
    await asyncio.sleep(0.2)
    base = "alorair/aabbccddeeff"
    assert rec.msgs[base + "/humidity"] == "57"
    assert rec.msgs[base + "/setpoint"] == "49"
    assert rec.msgs[base + "/action"] == "drying"
    assert rec.msgs[base + "/available"] == "online"
    assert "homeassistant/humidifier/alorair_aabbccddeeff/dehumidifier/config" in rec.msgs

    await bridge.handle_command("aabbccddeeff", "setpoint", "60")
    cmd = await read_frame(r)
    assert (cmd.ftype, cmd.fn, cmd.data) == (0x09, 0x23, bytes([60]))
    await bridge.handle_command("aabbccddeeff", "power", "OFF")
    cmd = await read_frame(r)
    assert (cmd.ftype, cmd.fn, cmd.data) == (0x09, 0x21, b"\x00")
    await bridge.handle_command("aabbccddeeff", "setpoint", "10")   # clamped
    cmd = await read_frame(r)
    assert cmd.data == bytes([ab.SETPOINT_MIN])

    w.close()
    await asyncio.sleep(0.2)
    assert rec.msgs[base + "/available"] == "offline"
    await bridge.stop()
    print("local mode ok")


async def test_relay():
    seen = []

    async def cloud(reader, writer):
        buf = ab.FrameBuffer()
        while True:
            chunk = await reader.read(4096)
            if not chunk:
                return
            for kind, item in buf.feed(chunk):
                if kind == "frame":
                    seen.append(item)
                    if item.fn == 0x01:
                        writer.write(HB_REPLY)
                    elif item.fn == 0x1C:
                        writer.write(SETPOINT_48)   # cloud pushes an app command
                    await writer.drain()

    fake = await asyncio.start_server(cloud, "127.0.0.1", 16300)
    cfg = ab.Config(listen_host="127.0.0.1", listen_port=16201, mode="relay",
                    upstream=(("127.0.0.1", 16300),))
    bridge = ab.Bridge(cfg)
    await bridge.start()
    bridge.mqtt = rec = RecMqtt()

    r, w = await asyncio.open_connection("127.0.0.1", 16201)
    w.write(HEARTBEAT)
    assert (await read_frame(r)).raw == HB_REPLY          # reply came from the cloud
    w.write(STATUS)
    assert (await read_frame(r)).raw == SETPOINT_48       # app command passed through
    assert [f.fn for f in seen] == [0x01, 0x1C]
    assert rec.msgs["alorair/aabbccddeeff/humidity"] == "57"

    await bridge.handle_command("aabbccddeeff", "power", "ON")   # local command still works
    cmd = await read_frame(r)
    assert (cmd.fn, cmd.data) == (0x21, b"\x01")
    w.close()
    await bridge.stop()
    fake.close()

    # upstream down: falls back to answering locally
    cfg = ab.Config(listen_host="127.0.0.1", listen_port=16202, mode="relay",
                    upstream=(("127.0.0.1", 16399),))
    bridge = ab.Bridge(cfg)
    await bridge.start()
    bridge.mqtt = RecMqtt()
    r, w = await asyncio.open_connection("127.0.0.1", 16202)
    w.write(HEARTBEAT)
    reply = await read_frame(r)
    assert reply.fn == 0x01 and reply.ts > 0
    w.close()
    await bridge.stop()
    print("relay mode ok")


if __name__ == "__main__":
    test_protocol()
    asyncio.run(test_local())
    asyncio.run(test_relay())
