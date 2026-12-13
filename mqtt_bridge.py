"""MQTT bridge between the watcher and a small screen.

Outbound: the hold fill, because the fill is the one number a pilot needs at a
glance, and this process is the only one that knows it -- the estimate lives in
memory, anchored to the log, and never leaves this machine otherwise.

Inbound: a reset. The screen can zero the estimate when the hold has been
emptied, which is exactly what the desktop button does. A display you can touch
should correct the thing it displays, not a copy of it.

MQTT 3.1.1 over a plain socket: no dependency, and the broker is already the
one the kiln panel talks to.
"""
from __future__ import annotations

import json
import re
import socket
import struct
import threading
import time

log_prefix = "mqtt"


def _enc_len(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n % 128
        n //= 128
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _str(text: str) -> bytes:
    data = str(text).encode()
    return struct.pack("!H", len(data)) + data


def _packet(first: int, body: bytes) -> bytes:
    return bytes([first]) + _enc_len(len(body)) + body


def _connect(cfg: dict, client_id: str, keepalive: int = 30) -> bytes:
    flags = 0x02
    payload = _str(client_id)
    if cfg.get("username"):
        flags |= 0x80
        payload += _str(cfg["username"])
    if cfg.get("password"):
        flags |= 0x40
        payload += _str(cfg["password"])
    body = _str("MQTT") + bytes([4, flags]) + struct.pack("!H", keepalive) + payload
    return _packet(0x10, body)


# Publishing every value on every tick meant ~15 topics per pilot every two
# seconds, most of them unchanged: 259 messages per 20 s on a three-pilot
# fleet. Everything here is retained, so a silent topic still holds its last
# value -- a panel that reboots reads it back. The cache below drops repeats,
# with a slow heartbeat so a broker restart (retained store lost) heals on its
# own instead of leaving the screen frozen on stale numbers.
REPUBLISH_S = 300.0
_last_published: dict[str, tuple[str, float]] = {}


def _should_publish(topic: str, payload: str, now: float) -> bool:
    prev = _last_published.get(topic)
    if prev and prev[0] == payload and (now - prev[1]) < REPUBLISH_S:
        return False
    _last_published[topic] = (payload, now)
    return True


def _forget_all() -> None:
    """A failed send invalidates the cache: the next tick republishes all."""
    _last_published.clear()


def _publish(topic: str, payload: str, retain: bool = True) -> bytes:
    body = _str(topic) + str(payload).encode()
    return _packet(0x31 if retain else 0x30, body)


def _subscribe(topic: str) -> bytes:
    body = struct.pack("!H", 1) + _str(topic) + bytes([0])
    return _packet(0x82, body)


def _open(cfg: dict, client_id: str) -> socket.socket:
    sock = socket.create_connection(
        (cfg["host"], int(cfg.get("port") or 1883)), timeout=6)
    sock.sendall(_connect(cfg, client_id))
    reply = sock.recv(4)
    if len(reply) < 4 or reply[0] != 0x20 or reply[3] != 0:
        sock.close()
        raise OSError("broker refused the connection")
    return sock


def slug(name: str) -> str:
    """HA-safe identity for a pilot name: 'Fancy Name' -> 'fancy_name'."""
    return re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_") or "pilot"


def publish_pilots(cfg: dict, pilots: dict) -> tuple[bool, str]:
    """Publish each pilot's own hold under eve/pilot/<slug>/.

    The aggregate topic answers "which hold fills first"; a page per miner
    answers "how is mine doing", which is a different question and needs its
    own numbers.
    """
    prefix = (cfg.get("prefix") or "eve/hold").rstrip("/")
    root = prefix.rsplit("/", 1)[0] if "/" in prefix else "eve"
    try:
        sock = _open(cfg, cfg.get("client_id", "ore-hold-watcher") + "-pilots")
        now = time.monotonic()
        for name, values in pilots.items():
            base = f"{root}/pilot/{slug(name)}"
            for key, value in values.items():
                topic = f"{base}/{key}"
                if _should_publish(topic, str(value), now):
                    sock.sendall(_publish(topic, value))
        sock.sendall(b"\xe0\x00")
        sock.close()
        return True, ""
    except OSError as exc:
        _forget_all()   # a dropped connection: republish everything next tick
        return False, str(exc)[:80]


def pilot_discovery(pilots) -> list:
    """Discovery entries for each pilot, built from the names at hand."""
    entries = []
    for name, label in pilots:
        key = slug(name)
        base = f"eve/pilot/{key}"
        entries += [
            ("sensor", f"eve_pilot_{key}_fill", {
                "name": f"{label} hold fill", "unit_of_measurement": "%",
                "state_class": "measurement", "icon": "mdi:pickaxe",
                "state_topic": f"{base}/pct"}),
            ("sensor", f"eve_pilot_{key}_volume", {
                "name": f"{label} hold volume", "unit_of_measurement": "m³",
                "state_class": "measurement", "icon": "mdi:cube-outline",
                "state_topic": f"{base}/m3"}),
            ("sensor", f"eve_pilot_{key}_eta", {
                "name": f"{label} full in", "unit_of_measurement": "min",
                "icon": "mdi:timer-sand", "state_topic": f"{base}/eta"}),
            ("sensor", f"eve_pilot_{key}_dmg_out", {
                "name": f"{label} damage dealt", "unit_of_measurement": "HP",
                "state_class": "measurement", "icon": "mdi:sword",
                "state_topic": f"{base}/dmg_out"}),
            ("sensor", f"eve_pilot_{key}_dmg_in", {
                "name": f"{label} damage taken", "unit_of_measurement": "HP",
                "state_class": "measurement", "icon": "mdi:shield-outline",
                "state_topic": f"{base}/dmg_in"}),
            ("button", f"eve_pilot_{key}_reset", {
                "name": f"Reset {label}", "icon": "mdi:restore",
                "command_topic": "eve/hold/reset",
                "payload_press": str(name)[:40]}),
        ]
    return entries


def publish_hold(cfg: dict, values: dict) -> tuple[bool, str]:
    prefix = (cfg.get("prefix") or "eve/hold").rstrip("/")
    try:
        sock = _open(cfg, cfg.get("client_id") or "ore-hold-watcher")
        now = time.monotonic()
        for key, value in values.items():
            topic = f"{prefix}/{key}"
            if _should_publish(topic, str(value), now):
                sock.sendall(_publish(topic, value))
        sock.sendall(b"\xe0\x00")
        sock.close()
        return True, ""
    except OSError as exc:
        _forget_all()
        return False, str(exc)[:80]


class ResetListener(threading.Thread):
    """Subscribe to the reset topic and call back with the pilot name.

    Reconnects on its own: the broker lives in a container that gets restarted,
    and a screen that silently stops resetting would be worse than no screen.
    """

    def __init__(self, cfg: dict, on_reset, topic: str = "eve/hold/reset"):
        super().__init__(daemon=True, name="mqtt-reset")
        self.cfg = cfg
        self.on_reset = on_reset
        self.topic = topic
        self._stop = threading.Event()
        self._failing = False

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self._serve()
            except OSError as exc:
                if not self._failing:
                    print(f"{log_prefix}: reset listener down ({exc}), retrying",
                          flush=True)
                    self._failing = True
                time.sleep(5)
            except Exception as exc:                  # noqa: BLE001
                print(f"{log_prefix}: listener error {exc}", flush=True)
                time.sleep(5)

    def _serve(self) -> None:
        sock = _open(self.cfg, self.cfg.get("client_id", "ore-hold-watcher") + "-rs")
        sock.sendall(_subscribe(self.topic))
        if self._failing:
            print(f"{log_prefix}: reset listener back", flush=True)
            self._failing = False
        sock.settimeout(40)
        last_ping = time.time()
        with sock:
            while not self._stop.is_set():
                try:
                    data = sock.recv(1024)
                except socket.timeout:
                    data = b""
                if not data:
                    now = time.time()
                    if now - last_ping > 25:
                        sock.sendall(b"\xc0\x00")      # PINGREQ
                        last_ping = now
                    continue
                # PUBLISH: 0x30 | len | topic | payload -- QoS 0 only, which is
                # what a button press from a small screen needs.
                if data[0] & 0xF0 == 0x30:
                    self._handle(data)

    def _handle(self, packet: bytes) -> None:
        pos = 1
        multiplier = 1
        length = 0
        while True:
            byte = packet[pos]
            pos += 1
            length += (byte & 0x7F) * multiplier
            multiplier *= 128
            if not byte & 0x80:
                break
        topic_len = struct.unpack("!H", packet[pos:pos + 2])[0]
        pos += 2
        topic = packet[pos:pos + topic_len].decode(errors="replace")
        pos += topic_len
        payload = packet[pos:pos + length].decode(errors="replace").strip()
        if topic == self.topic:
            print(f"{log_prefix}: reset requested for {payload!r}", flush=True)
            try:
                self.on_reset(payload)
            except Exception as exc:                  # noqa: BLE001
                print(f"{log_prefix}: reset failed: {exc}", flush=True)




# --- Home Assistant discovery ---------------------------------------------
# The panel on the desk is an EspControl device: it renders Home Assistant
# entities, it does not read MQTT. So the bridge announces itself to HA with
# discovery messages -- one per value -- and the entities appear by themselves
# in the panel's entity picker. No firmware, no YAML, nothing to reflash.
DEVICE = {
    "identifiers": ["eve_hold_bridge"],
    "name": "EVE Ledger",
    "manufacturer": "ore-hold-watcher",
    "model": "MQTT bridge",
}

DISCOVERY = [
    ("sensor", "eve_hold_pct", {
        "name": "Hold fill", "unit_of_measurement": "%",
        "state_class": "measurement", "icon": "mdi:pickaxe",
        "state_topic": "eve/hold/pct"}),
    ("sensor", "eve_hold_m3", {
        "name": "Hold volume", "unit_of_measurement": "m³",
        "state_class": "measurement", "icon": "mdi:cube-outline",
        "state_topic": "eve/hold/m3"}),
    ("sensor", "eve_hold_eta", {
        "name": "Full in", "unit_of_measurement": "min",
        "icon": "mdi:timer-sand", "state_topic": "eve/hold/eta"}),
    ("sensor", "eve_hold_pilot", {
        "name": "Pilot", "icon": "mdi:account",
        "state_topic": "eve/hold/pilot"}),
    ("button", "eve_hold_reset", {
        "name": "Reset hold", "icon": "mdi:restore",
        "command_topic": "eve/hold/reset", "payload_press": "all"}),
]


def publish_discovery(cfg: dict, pilots=()) -> tuple[bool, str]:
    """Announce every entity to Home Assistant, retained.

    Retained so HA re-creates them after a restart without waiting for the
    watcher to be running; unique_id fixed so a restart updates rather than
    duplicates.
    """
    try:
        sock = _open(cfg, cfg.get("client_id", "ore-hold-watcher") + "-disc")
        for kind, key, body in list(DISCOVERY) + pilot_discovery(pilots):
            payload = dict(body)
            payload["unique_id"] = key
            payload.setdefault("availability_topic", "eve/hold/online")
            payload["device"] = DEVICE
            topic = f"homeassistant/{kind}/{key}/config"
            sock.sendall(_publish(topic, json.dumps(payload)))
        sock.sendall(_publish("eve/hold/online", "online"))
        _forget_all()   # fresh discovery: the states must follow it
        sock.sendall(b"\xe0\x00")
        sock.close()
        return True, ""
    except OSError as exc:
        return False, str(exc)[:80]


def load_config(settings: dict) -> dict | None:
    """Broker settings from settings.json, or None when not configured."""
    host = str(settings.get("mqtt_host") or "").strip()
    if not host:
        return None
    return {
        "host": host,
        "port": int(settings.get("mqtt_port") or 1883),
        "username": settings.get("mqtt_user") or "",
        "password": settings.get("mqtt_pass") or "",
        "prefix": settings.get("mqtt_prefix") or "eve/hold",
    }
