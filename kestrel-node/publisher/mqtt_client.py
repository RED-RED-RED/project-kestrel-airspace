"""
publisher/mqtt_client.py
========================
Publishes Remote ID detections + node heartbeats to the central MQTT broker.

Topic schema:
  kestrel/<node_id>/detection   — one JSON message per drone detection
  kestrel/<node_id>/heartbeat   — periodic node health/GPS update
  kestrel/<node_id>/status      — LWT (Last Will Testament) for offline detection

All messages are JSON. The KESTREL platform subscribes to kestrel/# and fans out
to TimescaleDB + WebSocket clients.
"""

import json
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Optional

import paho.mqtt.client as mqtt

from config.settings import NodeConfig
from parser.opendroneid import RIDFrame

log = logging.getLogger("mqtt")

# Heartbeats and aircraft lists describe "right now". One that waited longer
# than this (broker outage) is dropped instead of being replayed as current.
SNAPSHOT_MAX_AGE_S = 60.0

# Sent as `v` in every message. From 2 on, null means "unknown" and 0 is a real
# reading; before that both were sent as 0.
PAYLOAD_VERSION = 2


@dataclass
class _Message:
    topic: str
    payload: dict
    qos: int
    snapshot: bool       # heartbeat / aircraft list: only useful while fresh
    queued_at: float     # monotonic


class MQTTPublisher:
    """
    Thread-safe MQTT publisher with:
      - Automatic reconnect with exponential backoff
      - Internal queue so scanners never block on network I/O. When it is full
        the oldest heartbeat or aircraft list goes first, then the oldest
        detection; adding a message never blocks and never raises
      - Every message carries `queued_s`, how long it waited here, so the server
        can tell when it was observed without trusting this node's clock
      - Last Will Testament for offline detection on the KESTREL platform
    """

    def __init__(self, cfg: NodeConfig):
        self.cfg = cfg
        self.node_id = cfg.node_id
        # Topic prefix from config (mqtt.topic_prefix); must match the server's
        self._prefix = (getattr(cfg, "mqtt_topic_prefix", None) or "kestrel").strip("/")
        self._q: deque[_Message] = deque()
        self._q_max = max(int(cfg.max_queue_size), 1)
        self._q_ready = threading.Condition()   # guards _q and _dropped
        self._dropped = 0                       # messages lost since startup
        self._connected = threading.Event()
        self._stop = threading.Event()

        # Primary first (LAN IP when on-site), then the optional fallback
        # (the server's Tailscale name, so a remote node reconnects over the
        # tailnet). The supervisor thread rotates through these whenever the
        # current host fails to connect or the link drops.
        self._hosts = [cfg.mqtt_host] + (
            [cfg.mqtt_host_fallback]
            if cfg.mqtt_host_fallback and cfg.mqtt_host_fallback != cfg.mqtt_host
            else []
        )
        self._host_idx = 0

        self._client = mqtt.Client(
            client_id=f"kestrel-node-{self.node_id}",
            clean_session=True,
        )
        self._client.on_connect    = self._on_connect
        self._client.on_disconnect = self._on_disconnect

        if cfg.mqtt_user:
            self._client.username_pw_set(cfg.mqtt_user, cfg.mqtt_password)

        if cfg.mqtt_tls:
            self._client.tls_set()

        # Last Will Testament: if we drop unexpectedly, broker publishes this
        lwt_topic = f"{self._prefix}/{self.node_id}/status"
        lwt_payload = json.dumps({"node_id": self.node_id, "status": "offline", "ts": time.time()})
        self._client.will_set(lwt_topic, lwt_payload, qos=1, retain=True)

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    def connect(self):
        host = self._hosts[self._host_idx]
        self._client.connect_async(host, self.cfg.mqtt_port, keepalive=60)
        self._client.loop_start()

        # Start the drain thread
        self._drain_thread = threading.Thread(target=self._drain_queue, daemon=True)
        self._drain_thread.start()

        # Supervisor rotates LAN <-> Tailscale when a host won't connect.
        # Only needed when a fallback host is configured.
        if len(self._hosts) > 1:
            self._supervisor_thread = threading.Thread(target=self._supervise, daemon=True)
            self._supervisor_thread.start()

        if len(self._hosts) > 1:
            log.info(
                f"MQTT connecting to {host}:{self.cfg.mqtt_port}… "
                f"(fallback: {self._hosts[1]})"
            )
        else:
            log.info(f"MQTT connecting to {host}:{self.cfg.mqtt_port}…")

    def _supervise(self):
        """
        Watch the connection and rotate to the next host when the current one
        fails to connect (or drops) within mqtt_connect_timeout_s. With a LAN
        primary and a Tailscale fallback, this means: on-site the node binds to
        the LAN IP; if that's unreachable (node is remote, or the LAN path is
        down) it flips to the Tailscale name, and back again when conditions
        change. paho keeps retrying the current host on its own between flips.
        """
        timeout = max(self.cfg.mqtt_connect_timeout_s, 1.0)
        while not self._stop.is_set():
            # Returns immediately while connected; blocks up to `timeout` when not.
            if self._connected.wait(timeout=timeout):
                # Connected — re-check periodically so a later drop is caught.
                self._stop.wait(timeout=5.0)
                continue
            if self._stop.is_set():
                break
            # Still not connected after the timeout — try the other host.
            self._host_idx = (self._host_idx + 1) % len(self._hosts)
            next_host = self._hosts[self._host_idx]
            log.warning(f"MQTT host unreachable — switching to {next_host}:{self.cfg.mqtt_port}")
            try:
                self._client.connect_async(next_host, self.cfg.mqtt_port, keepalive=60)
            except Exception as e:
                log.error(f"MQTT reconnect to {next_host} failed: {e}")

    def disconnect(self):
        self._stop.set()
        self._publish_status("offline")
        self._client.loop_stop()
        self._client.disconnect()

    # ------------------------------------------------------------------ #
    # Public publish methods
    # ------------------------------------------------------------------ #

    def publish_detection(
        self,
        node_id: str,
        transport: str,
        frame: RIDFrame,
        rssi: Optional[int],
        src_addr: str,
        node_lat: Optional[float],
        node_lon: Optional[float],
        node_alt: Optional[float],
        band: Optional[str] = None,
    ):
        """Enqueue a drone detection event. Non-blocking. None = unknown."""
        payload = {
            "node_id": node_id,
            "transport": transport,
            "band": band,
            "rssi": rssi,
            "src_addr": src_addr,
            "node_position": {
                "lat": node_lat,
                "lon": node_lon,
                "alt": node_alt,
            },
            "drone": {
                "id":           frame.drone_id,
                "id_type":      frame.id_type,
                "ua_type":      frame.ua_type or None,
                "status":       frame.status,
                "lat":          frame.lat,
                "lon":          frame.lon,
                "location_age_s": frame.location_age_s,
                "alt_baro":     frame.alt_baro,
                "alt_geo":      frame.alt_geo,
                "height_agl":   frame.height_agl,
                "height_type":  frame.height_type or None,
                "speed_h":      frame.speed_h,
                "speed_v":      frame.speed_v,
                "heading":      frame.heading,
                "operator_id":  frame.operator_id or None,
                "operator_lat": frame.operator_lat,
                "operator_lon": frame.operator_lon,
                "description":  frame.description or None,
            },
            "ts": frame.timestamp,
        }
        topic = f"{self._prefix}/{node_id}/detection"
        self._enqueue(topic, payload, qos=1)

    def send_heartbeat(self, gps, radios: list[str] | None = None,
                       radio_status: list[dict] | None = None):
        """Publish node health metrics. Called every N seconds by the main loop."""
        import psutil
        sats_heard, cno_max = gps.signal()
        payload = {
            "node_id": self.node_id,
            "status": "online",
            "ts": time.time(),
            "gps": {
                "lat": gps.lat,
                "lon": gps.lon,
                "alt": gps.alt,
                "fix": gps.has_fix,
                "sats": gps.satellites,       # used in the fix
                "sats_heard": sats_heard,     # received at all; None if not reported
                "cno_max": cno_max,           # strongest, dB-Hz
            },
            "system": {
                "cpu_pct":  psutil.cpu_percent(interval=None),
                "mem_pct":  psutil.virtual_memory().percent,
                "disk_pct": psutil.disk_usage("/").percent,
                "temp_c":   _read_cpu_temp(),
                "uptime_s": int(time.time() - psutil.boot_time()),
            },
            "radios": radios or [],
            "mqtt": {"queued": len(self._q), "dropped": self._dropped},
        }
        if radio_status is not None:
            # Live per-radio health (scanner/health.py). `radios` stays for
            # servers that predate this field.
            payload["radio_status"] = radio_status
        topic = f"{self._prefix}/{self.node_id}/heartbeat"
        self._enqueue(topic, payload, qos=0, snapshot=True)

    def publish_rf_detection(self, signal: dict, gps, contact_key=None):
        """
        Publish a classified RF link (SDR) to kestrel/<node>/rf_detection.

        `signal` is the RFSignal dict: signal_type, band, center_freq_hz,
        bandwidth_hz, rssi, snr_db, confidence, hop_rate_hz, burst_rate_hz.
        """
        payload = {
            "node_id": self.node_id,
            "node_position": {"lat": gps.lat, "lon": gps.lon, "alt": gps.alt},
            "signal": signal,
            "ts": time.time(),
        }
        if contact_key:
            payload["contact_key"] = contact_key
        topic = f"{self._prefix}/{self.node_id}/rf_detection"
        self._enqueue(topic, payload, qos=0)

    def publish_aircraft(self, aircraft: list, gps):
        """
        Publish the current crewed-aircraft picture (ADS-B) to
        kestrel/<node>/aircraft as one message per poll (full current list).

        Informational only — the server keeps these out of the drone threat
        pipeline, but flags low, nearby aircraft for deconfliction.
        """
        payload = {
            "node_id": self.node_id,
            "node_position": {"lat": gps.lat, "lon": gps.lon, "alt": gps.alt},
            "aircraft": aircraft,
            "count": len(aircraft),
            "ts": time.time(),
        }
        topic = f"{self._prefix}/{self.node_id}/aircraft"
        self._enqueue(topic, payload, qos=0, snapshot=True)

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #

    def _enqueue(self, topic: str, payload: dict, qos: int = 1, snapshot: bool = False):
        """Queue a message, making room if needed. Never blocks or raises Full."""
        msg = _Message(topic, payload, qos, snapshot, time.monotonic())
        with self._q_ready:
            full = len(self._q) >= self._q_max
            if full:
                self._drop_one()
                self._dropped += 1
                dropped = self._dropped
            self._q.append(msg)
            self._q_ready.notify()
        if full and (dropped == 1 or dropped % 100 == 0):
            log.warning(f"MQTT queue full: {dropped} message(s) dropped since startup")

    def _drop_one(self):
        """Remove the oldest snapshot, or the oldest message if there is none."""
        for i, msg in enumerate(self._q):
            if msg.snapshot:
                del self._q[i]
                return
        self._q.popleft()

    def _next_message(self, timeout: float) -> Optional[_Message]:
        with self._q_ready:
            if not self._q:
                self._q_ready.wait(timeout)
            return self._q.popleft() if self._q else None

    def _drain_queue(self):
        """
        Worker thread: send queued messages in order.

        While the broker is unreachable the worker keeps the message it already
        took. Putting it back could block on a full queue, and this thread is
        the only one that empties it.
        """
        pending: Optional[_Message] = None
        while not self._stop.is_set():
            if pending is None:
                pending = self._next_message(timeout=1)
                if pending is None:
                    continue
            if not self._connected.wait(timeout=1):
                continue
            if self._send(pending):
                pending = None
            else:
                self._stop.wait(0.5)

    def _send(self, msg: _Message) -> bool:
        """Publish one message. False means the link is down: keep it and retry."""
        waited = time.monotonic() - msg.queued_at
        if msg.snapshot and waited > SNAPSHOT_MAX_AGE_S:
            return True
        try:
            body = json.dumps({"v": PAYLOAD_VERSION, **msg.payload,
                               "queued_s": round(waited, 3)},
                              separators=(",", ":"))   # compact: no spaces
            rc = self._client.publish(msg.topic, body, qos=msg.qos).rc
        except Exception as e:
            log.error(f"Publish exception: {e}")
            return True
        if rc == mqtt.MQTT_ERR_NO_CONN:
            # Dropped between the check and the send. paho keeps qos 1 messages
            # and resends them itself, so only retry the ones it discards.
            return msg.qos > 0
        if rc != mqtt.MQTT_ERR_SUCCESS:
            log.error(f"Publish failed rc={rc} topic={msg.topic}")
        return True

    def _publish_status(self, status: str):
        topic = f"{self._prefix}/{self.node_id}/status"
        payload = json.dumps({"node_id": self.node_id, "status": status, "ts": time.time()})
        try:
            self._client.publish(topic, payload, qos=1, retain=True)
        except Exception:
            pass

    def _on_connect(self, client, userdata, flags, rc):
        if rc == 0:
            log.info(f"MQTT connected to {self._hosts[self._host_idx]}")
            self._connected.set()
            self._publish_status("online")
        else:
            log.error(f"MQTT connect failed rc={rc}")
            self._connected.clear()

    def _on_disconnect(self, client, userdata, rc):
        self._connected.clear()
        if rc != 0:
            log.warning(f"MQTT disconnected unexpectedly (rc={rc}) — will auto-reconnect")


def _read_cpu_temp() -> Optional[float]:
    """Read Raspberry Pi CPU temperature."""
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return round(int(f.read().strip()) / 1000.0, 1)
    except Exception:
        return None
