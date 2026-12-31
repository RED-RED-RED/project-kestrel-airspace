"""
mqtt/subscriber.py
==================
Async MQTT subscriber. Connects to Mosquitto, subscribes to all node topics,
parses incoming messages, writes to TimescaleDB, runs the alert engine,
and pushes live updates to WebSocket clients.

Topic subscriptions:
  kestrel/+/detection  → DetectionEvent → write to DB + alert engine + WS broadcast
  kestrel/+/heartbeat  → NodeHeartbeat  → upsert node health in DB + WS broadcast
  kestrel/+/status     → node online/offline → upsert node status
  kestrel/+/rf_event   → RF burst → write to rf_events table

Uses aiomqtt (async wrapper around paho).
"""

import asyncio
import json
import logging
import time

import aiomqtt
from pydantic import ValidationError

from core.config import Settings
from db.database import get_pool
from models.schemas import DetectionEvent, NodeHeartbeat, RFDetectionEvent, AircraftReport
from core.aircraft_store import aircraft_store
from core.radio_watch import radio_watch
from core import node_location, runtime_settings as rt
from analysis.agl import resolve_drone_agl, resolve_aircraft_agl_ft
from analysis import rid_identity
from analysis.unidentified import ID_TYPE as UNIDENTIFIED, Identifier, is_unidentified
from mqtt.alert_engine import AlertEngine
from mqtt.ws_broadcaster import WSBroadcaster
from mqtt.notifier import notifier
from analysis.pipeline import AnalysisPipeline
from analysis.rf_scoring import score_rf_contact

log = logging.getLogger("mqtt")

# Older than this on arrival (a node catching up after an outage) and a message
# is history: stored, but not alerted on, scored or shown as if it were live.
LIVE_MAX_AGE_S = 60.0


def _observed_at(payload: dict, now: float):
    """
    When a message's content was observed, on this server's clock.

    Nodes send `queued_s`, how long the message waited on the node, so the
    answer doesn't depend on the node's clock. Older nodes don't: use their
    timestamp, but never a time in the future.
    """
    queued = payload.get("queued_s")
    if isinstance(queued, (int, float)):
        return now - max(queued, 0.0)
    ts = payload.get("ts")
    return min(ts, now) if isinstance(ts, (int, float)) else ts


def _superseded(ts: float, last_seen: float | None) -> bool:
    """True if newer data than `ts` is already stored. A stored time in the
    future came from a bad clock and must not block updates."""
    return (last_seen is not None and ts < last_seen - 0.001
            and last_seen <= time.time() + 5)


def _haversine_m(lat1, lon1, lat2, lon2) -> float:
    """Great-circle distance in metres."""
    from math import radians, sin, cos, asin, sqrt
    r = 6371000.0
    dlat = radians(lat2 - lat1)
    dlon = radians(lon2 - lon1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
    return 2 * r * asin(sqrt(a))


def _rssi_range_m(rssi: float) -> float:
    """
    Very rough distance ring from RSSI, for drawing a single-node contact.
    Not calibrated: -40 dBm ~ 50 m (close), -90 dBm ~ 2 km (far). Clamped.
    This is a visual aid, never a position fix.
    """
    if rssi is None:
        return 1000.0
    frac = min(max((-40 - rssi) / 50.0, 0.0), 1.0)   # 0 at -40, 1 at -90
    return 50.0 + frac * 1950.0


# RF links on several nodes count as the same activity within these limits
RF_MATCH_WINDOW_S = 60
RF_MATCH_MAX_DISTANCE_M = 10_000.0
RF_MATCH_CHANNEL_HZ = 20_000_000
FIXED_CHANNEL = {"fpv_video_5g", "fpv_video_analog", "video_1g2"}

# Links a DJI drone makes itself
DJI_LINKS = {"dji_ocusync", "fpv_video_5g"}


def _explains(drone: dict, signal_type: str) -> bool:
    """Whether a Remote ID drone's make accounts for this kind of link."""
    return "dji" in (drone["make"] or "").lower() and signal_type in DJI_LINKS


class MQTTSubscriber:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.alert_engine = AlertEngine(settings)
        self.broadcaster = WSBroadcaster()
        self.pipeline = AnalysisPipeline(settings)
        # Track detection timestamps for rate calculation
        self._detection_times: list[float] = []
        self._identifier = Identifier()

    async def run(self):
        """Main async MQTT loop — reconnects automatically on disconnect."""
        backoff = 1
        while True:
            try:
                await self._connect_and_subscribe()
                backoff = 1
            except aiomqtt.MqttError as e:
                log.warning(f"MQTT error: {e} — reconnecting in {backoff}s")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
            except asyncio.CancelledError:
                log.info("MQTT subscriber cancelled.")
                return
            except Exception as e:
                log.error(f"Unexpected MQTT error: {e}")
                await asyncio.sleep(backoff)

    async def _connect_and_subscribe(self):
        prefix = self.settings.mqtt_topic_prefix
        async with aiomqtt.Client(
            hostname=self.settings.mqtt_host,
            port=self.settings.mqtt_port,
            username=self.settings.mqtt_user,
            password=self.settings.mqtt_password,
            identifier="kestrel-server",
            keepalive=30,
        ) as client:
            log.info(f"MQTT connected to {self.settings.mqtt_host}:{self.settings.mqtt_port}")

            # Subscribe to all node topics
            await client.subscribe(f"{prefix}/+/detection")
            await client.subscribe(f"{prefix}/+/heartbeat")
            await client.subscribe(f"{prefix}/+/status")
            await client.subscribe(f"{prefix}/+/rf_event")
            await client.subscribe(f"{prefix}/+/rf_detection")
            await client.subscribe(f"{prefix}/+/aircraft")
            log.info(f"Subscribed to {prefix}/#")

            async for message in client.messages:
                topic = str(message.topic)
                try:
                    payload = json.loads(message.payload.decode("utf-8"))
                    await self._dispatch(topic, payload)
                except json.JSONDecodeError:
                    log.warning(f"Invalid JSON on topic {topic}")
                except Exception as e:
                    log.error(f"Error processing {topic}: {e}", exc_info=True)

    async def _dispatch(self, topic: str, payload: dict):
        """Route incoming MQTT message to the right handler."""
        parts = topic.split("/")
        # Require exactly <prefix>/<node_id>/<type> — reject malformed topics
        if len(parts) != 3:
            log.warning(f"Ignoring message on unexpected topic: {topic}")
            return
        msg_type = parts[2]
        if "ts" in payload:
            payload["ts"] = _observed_at(payload, time.time())
        if msg_type in ("detection", "rf_event", "rf_detection", "aircraft"):
            node_location.apply_to_message(payload)

        if msg_type == "detection":
            await self._handle_detection(payload)
        elif msg_type == "heartbeat":
            await self._handle_heartbeat(payload)
        elif msg_type == "status":
            await self._handle_status(payload)
        elif msg_type == "rf_event":
            await self._handle_rf_event(payload)
        elif msg_type == "rf_detection":
            await self._handle_rf_detection(payload)
        elif msg_type == "aircraft":
            await self._handle_aircraft(payload)

    # ------------------------------------------------------------------ #
    # Detection handler
    # ------------------------------------------------------------------ #

    async def _handle_detection(self, payload: dict):
        try:
            event = DetectionEvent(**payload)
        except ValidationError as e:
            log.warning(f"Detection validation error: {e}")
            return

        if not self._identifier.resolve(event):
            return                              # no drone ID, and not confirmed yet

        # Resolve height above ground once, so storage, alerts, scoring and the
        # live feed all use the same number.
        event.drone.agl_m, event.drone.agl_src = resolve_drone_agl(
            event.drone.height_agl, event.drone.alt_geo, event.node_position.alt,
            event.drone.height_type,
        )

        late_s = time.time() - event.ts
        late = late_s > LIVE_MAX_AGE_S

        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                # 1. Insert into detections (append-only)
                await conn.execute("""
                    INSERT INTO detections (
                        detected_at, node_id, transport, rssi, src_addr,
                        drone_id, drone_lat, drone_lon,
                        alt_baro, alt_geo, height_agl,
                        speed_h, speed_v, heading, status,
                        id_type, ua_type, operator_id,
                        operator_lat, operator_lon, description,
                        node_lat, node_lon, node_alt,
                        agl_m, agl_src, height_type, band
                    ) VALUES (
                        to_timestamp($1), $2, $3, $4, $5,
                        $6, $7, $8,
                        $9, $10, $11,
                        $12, $13, $14, $15,
                        $16, $17, $18,
                        $19, $20, $21,
                        $22, $23, $24,
                        $25, $26, $27, $28
                    )
                """,
                    event.ts, event.node_id, event.transport,
                    event.rssi, event.src_addr,
                    event.drone.id, event.drone.lat, event.drone.lon,
                    event.drone.alt_baro, event.drone.alt_geo, event.drone.height_agl,
                    event.drone.speed_h, event.drone.speed_v, event.drone.heading,
                    event.drone.status,
                    event.drone.id_type, event.drone.ua_type, event.drone.operator_id,
                    event.drone.operator_lat, event.drone.operator_lon,
                    event.drone.description,
                    event.node_position.lat, event.node_position.lon,
                    event.node_position.alt,
                    event.drone.agl_m, event.drone.agl_src, event.drone.height_type,
                    event.band,
                )

                # When it was last seen before this detection, for the
                # returning-drone alert (the upsert overwrites it).
                prev_seen = await conn.fetchval(
                    "SELECT EXTRACT(EPOCH FROM last_seen)::float8 "
                    "FROM drone_tracks WHERE drone_id = $1",
                    event.drone.id,
                )

                # 2. Update drone_tracks (live state — one row per drone)
                if _superseded(event.ts, prev_seen):
                    await self._count_older_detection(conn, event)
                else:
                    await self._upsert_track(conn, event)

                was = self._identifier.now_identified(event)
                if was:
                    await conn.execute(
                        "UPDATE drone_tracks SET identified_as = $2 WHERE drone_id = $1",
                        was, event.drone.id)

        # 3. Run alert engine (outside transaction — non-critical)
        await self.alert_engine.evaluate(event, prev_seen=prev_seen,
                                         late_s=late_s if late else None)
        if late:
            log.info(f"Detection of {event.drone.id} by {event.node_id} is {late_s:.0f}s old: "
                     f"stored as history (outage, or that node's clock is slow)")
            return

        # 3b. Run analysis pipeline (trilateration + threat scoring)
        async with pool.acquire() as _ac:
            await self.pipeline.process(event, _ac)

        # 4. Track detection rate
        now = time.time()
        self._detection_times.append(now)
        self._detection_times = [t for t in self._detection_times if now - t < 300]

        # 5. Broadcast to WebSocket clients
        await self.broadcaster.broadcast_detection(event)

    async def _upsert_track(self, conn, event: DetectionEvent):
        """
        Make this detection the drone's current state. Whatever it doesn't
        report keeps its last known value: position with its own time (pos_at),
        and height, speed and heading only until the next Location message.
        """
        d = event.drone
        pos_ts = None if d.lat is None else event.ts - max(d.location_age_s or 0.0, 0.0)
        has_valid_rid = bool(
            event.drone.operator_id
            and event.drone.operator_id.strip()
            and not is_unidentified(event.drone.id)
        )
        # Decode make/model from the CTA-2063-A serial (offline, cheap).
        ident = rid_identity.enrich(event.drone.id_type, event.drone.id)
        await conn.execute("""
            INSERT INTO drone_tracks (
                drone_id, first_seen, last_seen,
                last_node_id, last_transport, last_rssi,
                lat, lon, alt_baro, alt_geo, height_agl,
                speed_h, speed_v, heading, status,
                id_type, ua_type, operator_id,
                operator_lat, operator_lon, description,
                has_valid_rid, detection_count, detecting_nodes, active_nodes,
                make, model, mfr_code, id_source,
                agl_m, agl_src, height_type, pos_at
            ) VALUES (
                $1, to_timestamp($2), to_timestamp($2),
                $3, $4, $5,
                $6, $7, $8, $9, $10,
                $11, $12, $13, $14,
                $15, $16, $17,
                $18, $19, $20,
                $21, 1, ARRAY[$3], ARRAY[$3],
                $22, $23, $24, $25,
                $26, $27, $28, to_timestamp($30)
            )
            ON CONFLICT (drone_id) DO UPDATE SET
                last_seen       = to_timestamp($2),
                last_node_id    = $3,
                last_transport  = $4,
                last_rssi       = $5,
                -- A stored position without pos_at is from before it existed:
                -- its age is unknown, so it isn't kept
                lat             = COALESCE($6, CASE WHEN drone_tracks.pos_at IS NOT NULL
                                                    THEN drone_tracks.lat END),
                lon             = COALESCE($7, CASE WHEN drone_tracks.pos_at IS NOT NULL
                                                    THEN drone_tracks.lon END),
                pos_at          = COALESCE(to_timestamp($30), drone_tracks.pos_at),
                alt_baro        = CASE WHEN $29 THEN $8  ELSE drone_tracks.alt_baro END,
                alt_geo         = CASE WHEN $29 THEN $9  ELSE drone_tracks.alt_geo END,
                height_agl      = CASE WHEN $29 THEN $10 ELSE drone_tracks.height_agl END,
                speed_h         = CASE WHEN $29 THEN $11 ELSE drone_tracks.speed_h END,
                speed_v         = CASE WHEN $29 THEN $12 ELSE drone_tracks.speed_v END,
                heading         = CASE WHEN $29 THEN $13 ELSE drone_tracks.heading END,
                status          = CASE WHEN $29 THEN $14 ELSE drone_tracks.status END,
                id_type         = $15,
                ua_type         = COALESCE($16, drone_tracks.ua_type),
                operator_id     = COALESCE($17, drone_tracks.operator_id),
                operator_lat    = COALESCE($18, drone_tracks.operator_lat),
                operator_lon    = COALESCE($19, drone_tracks.operator_lon),
                description     = COALESCE($20, drone_tracks.description),
                has_valid_rid   = $21 OR ($31 AND COALESCE(drone_tracks.operator_id, '') <> ''),
                identified_as   = NULL,
                -- This detection is already in the table
                active_nodes    = ARRAY(
                    SELECT DISTINCT node_id FROM detections
                    WHERE drone_id = $1
                      AND detected_at >  to_timestamp($2) - INTERVAL '60 seconds'
                      AND detected_at <= to_timestamp($2) + INTERVAL '60 seconds'),
                detection_count = drone_tracks.detection_count + 1,
                detecting_nodes = (
                    SELECT ARRAY(
                        SELECT DISTINCT unnest(
                            drone_tracks.detecting_nodes || ARRAY[$3]
                        )
                    )
                ),
                make      = COALESCE($22, drone_tracks.make),
                model     = COALESCE($23, drone_tracks.model),
                mfr_code  = COALESCE($24, drone_tracks.mfr_code),
                id_source = $25,
                agl_m       = CASE WHEN $29 THEN $26 ELSE drone_tracks.agl_m END,
                agl_src     = CASE WHEN $29 THEN $27 ELSE drone_tracks.agl_src END,
                height_type = CASE WHEN $29 THEN $28 ELSE drone_tracks.height_type END
        """,
            event.drone.id, event.ts,
            event.node_id, event.transport, event.rssi,
            event.drone.lat, event.drone.lon,
            event.drone.alt_baro, event.drone.alt_geo, event.drone.height_agl,
            event.drone.speed_h, event.drone.speed_v, event.drone.heading,
            event.drone.status,
            event.drone.id_type, event.drone.ua_type, event.drone.operator_id,
            event.drone.operator_lat, event.drone.operator_lon,
            event.drone.description,
            has_valid_rid,
            ident["make"], ident["model"], ident["mfr_code"], ident["id_source"],
            event.drone.agl_m, event.drone.agl_src, event.drone.height_type,
            d.has_location, pos_ts, not is_unidentified(d.id),
        )

    async def _count_older_detection(self, conn, event: DetectionEvent):
        """A detection older than the current state: count it, change nothing else."""
        await conn.execute("""
            UPDATE drone_tracks SET
                first_seen      = LEAST(first_seen, to_timestamp($2)),
                detection_count = detection_count + 1,
                detecting_nodes = (
                    SELECT ARRAY(SELECT DISTINCT unnest(detecting_nodes || ARRAY[$3]))
                )
            WHERE drone_id = $1
        """, event.drone.id, event.ts, event.node_id)

    # ------------------------------------------------------------------ #
    # Heartbeat handler
    # ------------------------------------------------------------------ #

    async def _handle_heartbeat(self, payload: dict):
        try:
            hb = NodeHeartbeat(**payload)
        except (ValidationError, KeyError) as e:
            log.warning(f"Heartbeat validation error: {e}")
            return

        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO nodes (
                    node_id, status, last_seen,
                    lat, lon, alt, gps_fix, satellites,
                    cpu_pct, mem_pct, disk_pct, temp_c, uptime_s,
                    radios, jamming_state, spoofing_state, survey_complete,
                    radio_status, radio_status_at
                ) VALUES ($1, 'online', to_timestamp($2), $3, $4, $5, $6, $7,
                          $8, $9, $10, $11, $12, $13, $14, $15, $16,
                          $17::jsonb, CASE WHEN $17::jsonb IS NULL THEN NULL ELSE to_timestamp($2) END)
                ON CONFLICT (node_id) DO UPDATE SET
                    status          = 'online',
                    last_seen       = to_timestamp($2),
                    -- No position yet (just restarted): keep the last known one
                    lat             = COALESCE($3, nodes.lat),
                    lon             = COALESCE($4, nodes.lon),
                    alt             = COALESCE($5, nodes.alt),
                    gps_fix         = $6,
                    satellites      = $7,
                    cpu_pct         = $8,
                    mem_pct         = $9,
                    disk_pct        = $10,
                    temp_c          = $11,
                    uptime_s        = $12,
                    radios          = $13,
                    -- Missing on small heartbeats from newer nodes: keep the last value
                    jamming_state   = COALESCE($14, nodes.jamming_state),
                    spoofing_state  = COALESCE($15, nodes.spoofing_state),
                    survey_complete = COALESCE($16, nodes.survey_complete),
                    -- Full radio status rides on some heartbeats only: keep the last one
                    radio_status    = COALESCE($17::jsonb, nodes.radio_status),
                    radio_status_at = CASE WHEN $17::jsonb IS NULL THEN nodes.radio_status_at
                                           ELSE to_timestamp($2) END
                -- Never let an older heartbeat replace a newer one (unless the
                -- stored time is in the future, from a bad clock)
                WHERE nodes.last_seen IS NULL
                   OR nodes.last_seen <= to_timestamp($2)
                   OR nodes.last_seen > NOW() + INTERVAL '5 seconds'
            """,
                hb.node_id, hb.ts,
                hb.gps.get("lat"),
                hb.gps.get("lon"),
                hb.gps.get("alt"),
                hb.gps.get("fix", False),
                hb.gps.get("sats", 0),
                hb.system.get("cpu_pct"),
                hb.system.get("mem_pct"),
                hb.system.get("disk_pct"),
                hb.system.get("temp_c"),
                hb.system.get("uptime_s"),
                hb.radios or [],
                hb.jamming_state,
                hb.spoofing_state,
                hb.gps.get("survey_complete"),
                json.dumps(hb.radio_status, separators=(",", ":")) if hb.radio_status is not None else None,
            )

            # Append a health-history sample for the System tab (best effort —
            # a failure here must not drop the heartbeat).
            try:
                await conn.execute("""
                    INSERT INTO node_health
                        (time, node_id, cpu_pct, mem_pct, disk_pct, temp_c,
                         uptime_s, satellites, gps_fix)
                    VALUES (to_timestamp($1), $2, $3, $4, $5, $6, $7, $8, $9)
                """,
                    hb.ts, hb.node_id,
                    hb.system.get("cpu_pct"),
                    hb.system.get("mem_pct"),
                    hb.system.get("disk_pct"),
                    hb.system.get("temp_c"),
                    hb.system.get("uptime_s"),
                    hb.gps.get("sats", 0),
                    hb.gps.get("fix", False),
                )
            except Exception as e:
                log.debug(f"node_health insert skipped: {e}")

        if time.time() - hb.ts > LIVE_MAX_AGE_S:
            return      # replayed after an outage: history only

        # The nodes table keeps the GPS position; everything live uses the one in use
        if loc := node_location.manual(hb.node_id):
            hb.gps.update(loc)
            payload["gps"] = {**payload["gps"], **loc}

        # Fire GPS jamming alert if needed
        await self.alert_engine.evaluate_heartbeat(hb)

        # A radio on this (online) node that has stayed down
        if hb.radio_status is not None:
            for radio in radio_watch.evaluate(hb.node_id, hb.radio_status,
                                              rt.get("radio_down_after_s")):
                await self.alert_engine.radio_down(
                    hb.node_id, radio, hb.gps.get("lat"), hb.gps.get("lon"))

        # Critical node-health pushes (temp/disk) — fire-and-forget, only when
        # notifications are actually configured/enabled.
        if notifier.is_active():
            for kind, detail in notifier.maybe_health_from_heartbeat(hb.node_id, hb.system):
                notifier.fire(notifier.notify_health(hb.node_id, kind, detail))

        await self.broadcaster.broadcast_node_update(hb.node_id, "online", payload)

    # ------------------------------------------------------------------ #
    # Status (LWT) handler
    # ------------------------------------------------------------------ #

    async def _handle_status(self, payload: dict):
        node_id = payload.get("node_id")
        status = payload.get("status", "offline")
        if not node_id:
            return

        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO nodes (node_id, status, last_seen)
                VALUES ($1, $2, NOW())
                ON CONFLICT (node_id) DO UPDATE SET
                    status    = $2,
                    last_seen = NOW()
            """, node_id, status)

        if status == "offline":
            log.warning(f"Node {node_id} went offline (LWT received)")
            radio_watch.forget_node(node_id)
            await self.alert_engine.node_offline(node_id)

        await self.broadcaster.broadcast_node_update(node_id, status, payload)

    # ------------------------------------------------------------------ #
    # RF event handler
    # ------------------------------------------------------------------ #

    async def _handle_aircraft(self, payload: dict):
        """ADS-B picture from a node: store the current aircraft (the live_state
        snapshot carries them to the dashboard) and run the low-aircraft
        deconfliction check. Aircraft never enter the drone threat pipeline."""
        try:
            report = AircraftReport(**payload)
        except ValidationError as e:
            log.warning(f"Aircraft validation error: {e}")
            return

        age_s = max(time.time() - report.ts, 0.0)
        if age_s > LIVE_MAX_AGE_S:
            log.info(f"Aircraft list from {report.node_id} is {age_s:.0f}s old: ignored")
            return

        aircraft = [ac.model_dump() for ac in report.aircraft]
        for ac in aircraft:
            # The node's ages are from when it built the list; add the delay since.
            for k in ("seen", "seen_pos"):
                if ac.get(k) is not None:
                    ac[k] = round(ac[k] + age_s, 1)
            ac["agl_ft"], ac["agl_src"] = resolve_aircraft_agl_ft(
                ac.get("alt_geom"), ac.get("alt_baro"), report.node_position.alt
            )
        aircraft_store.update(report.node_id, aircraft)
        await self.alert_engine.evaluate_aircraft(
            report.node_id,
            report.node_position.lat,
            report.node_position.lon,
            report.node_position.alt,
            aircraft,
        )

    async def _handle_rf_event(self, payload: dict):
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO rf_events (detected_at, node_id, freq_hz, power_db, snr_db,
                                       node_lat, node_lon, node_alt)
                VALUES (to_timestamp($1), $2, $3, $4, $5, $6, $7, $8)
            """,
                payload.get("ts", time.time()),
                payload.get("node_id"),
                payload.get("freq_hz"),
                payload.get("power_db"),
                payload.get("snr_db"),
                payload.get("node_position", {}).get("lat"),
                payload.get("node_position", {}).get("lon"),
                payload.get("node_position", {}).get("alt"),
            )

    # ------------------------------------------------------------------ #
    # RF detection handler (classified SDR links)
    # ------------------------------------------------------------------ #

    async def _handle_rf_detection(self, payload: dict):
        try:
            event = RFDetectionEvent(**payload)
        except ValidationError as e:
            log.warning(f"RF detection validation error: {e}")
            return

        sig = event.signal
        contact_id = event.contact_key or f"{event.node_id}:{sig.signal_type}:{sig.band}"

        late = time.time() - event.ts > LIVE_MAX_AGE_S

        pool = await get_pool()
        async with pool.acquire() as conn:
            prev_seen = await conn.fetchval(
                "SELECT EXTRACT(EPOCH FROM last_seen)::float8 "
                "FROM rf_contacts WHERE contact_id = $1",
                contact_id,
            )
            if _superseded(event.ts, prev_seen):
                # Older than what the contact shows: count it, change nothing else
                await conn.execute("""
                    UPDATE rf_contacts SET
                        first_seen      = LEAST(first_seen, to_timestamp($2)),
                        detection_count = detection_count + 1
                    WHERE contact_id = $1
                """, contact_id, event.ts)
                return

            active_nodes = await self._nodes_hearing(conn, event, contact_id)

            # ── Compare with Remote ID ────────────────────────────────────
            # A link that classifies as a drone but has no Remote ID track
            # near the detecting node is a likely non-compliant drone.
            near = await self._rid_drones_near(conn, event)
            correlated = bool(near)
            corr_drone_id = near[0]["drone_id"] if near else None

            est_lat = event.node_position.lat
            est_lon = event.node_position.lon
            est_radius = _rssi_range_m(sig.rssi)

            # ── Upsert the live contact ──────────────────────────────────
            row = await conn.fetchrow("""
                INSERT INTO rf_contacts (
                    contact_id, first_seen, last_seen, signal_type, band,
                    center_freq_hz, bandwidth_hz, last_rssi, best_rssi,
                    confidence, hop_rate_hz, detecting_nodes, detection_count,
                    correlated, correlated_drone_id, compliant,
                    est_lat, est_lon, est_radius_m,
                    active_since, active_nodes,
                    correlation_reason, correlation_count, correlated_at
                ) VALUES (
                    $1, to_timestamp($2), to_timestamp($2), $3, $4,
                    $5, $6, $7, $7,
                    $8, $9, ARRAY[$10], 1,
                    $11, $12, $13,
                    $14, $15, $16,
                    to_timestamp($2), $17,
                    $18, $19, to_timestamp($20)
                )
                ON CONFLICT (contact_id) DO UPDATE SET
                    last_seen       = to_timestamp($2),
                    center_freq_hz  = $5,
                    bandwidth_hz    = $6,
                    last_rssi       = $7,
                    best_rssi       = GREATEST(rf_contacts.best_rssi, $7),
                    confidence      = $8,
                    hop_rate_hz     = $9,
                    detecting_nodes = (
                        SELECT ARRAY(SELECT DISTINCT unnest(
                            rf_contacts.detecting_nodes || ARRAY[$10]))
                    ),
                    detection_count = rf_contacts.detection_count + 1,
                    correlated          = $11,
                    correlated_drone_id = $12,
                    compliant           = $13,
                    est_lat         = $14,
                    est_lon         = $15,
                    est_radius_m    = $16,
                    active_since    = CASE WHEN rf_contacts.last_seen
                                                > to_timestamp($2) - INTERVAL '120 seconds'
                                           THEN COALESCE(rf_contacts.active_since, to_timestamp($2))
                                           ELSE to_timestamp($2) END,
                    active_nodes        = $17,
                    correlation_reason  = $18,
                    correlation_count   = $19,
                    correlated_at       = to_timestamp($20)
                RETURNING contact_id, signal_type, band, best_rssi, last_rssi,
                          detecting_nodes, detection_count, correlated, active_nodes,
                          EXTRACT(EPOCH FROM (last_seen - active_since))::float8 AS active_s
            """,
                contact_id, event.ts, sig.signal_type, sig.band,
                sig.center_freq_hz, sig.bandwidth_hz, sig.rssi,
                sig.confidence, sig.hop_rate_hz, event.node_id,
                correlated, corr_drone_id, (None if correlated else False),
                est_lat, est_lon, est_radius,
                active_nodes,
                near[0]["reason"] if near else None, len(near) or None,
                event.ts if near else None,
            )

            # ── Score and persist threat ─────────────────────────────────
            contact = dict(row)
            threat = score_rf_contact(contact)
            await conn.execute(
                "UPDATE rf_contacts SET threat_score=$2, threat_level=$3 WHERE contact_id=$1",
                contact_id, threat.score, threat.level,
            )

        if late:
            return      # delivered after an outage: history, not a live link

        # ── Alerts (outside the DB transaction) ──────────────────────────
        await self.alert_engine.evaluate_rf(
            event, contact_id, threat, correlated, corr_drone_id,
            active_s=contact.get("active_s") or 0.0,
            explained=any(_explains(d, sig.signal_type) for d in near),
        )

        # ── Broadcast to the packet feed ─────────────────────────────────
        await self.broadcaster.broadcast_rf_detection(
            event, contact_id, threat, correlated, corr_drone_id, active_nodes,
            est_lat, est_lon, est_radius
        )

    async def _nodes_hearing(self, conn, event: RFDetectionEvent, contact_id: str) -> list[str]:
        """
        Nodes that hear matching activity right now, this one included: same
        signal type and band within a minute, and close enough to be the same
        transmitter. Each node has its own contact, so this is what tells that
        several nodes hear a link.
        """
        sig = event.signal
        if sig.signal_type == "wideband_rf":
            return [event.node_id]      # could be Wi-Fi, which every node has around it
        rows = await conn.fetch(
            """SELECT last_node_id, center_freq_hz, est_lat, est_lon
               FROM (SELECT detecting_nodes[1] AS last_node_id, * FROM rf_contacts) c
               WHERE last_seen BETWEEN to_timestamp($2) - ($1 || ' seconds')::interval
                                   AND to_timestamp($2) + ($1 || ' seconds')::interval
                 AND signal_type = $3 AND band = $4 AND contact_id <> $5""",
            str(RF_MATCH_WINDOW_S), event.ts, sig.signal_type, sig.band, contact_id,
        )
        nodes = {event.node_id}
        lat, lon = event.node_position.lat, event.node_position.lon
        for r in rows:
            if None not in (lat, lon, r["est_lat"], r["est_lon"]) and \
                    _haversine_m(lat, lon, r["est_lat"], r["est_lon"]) > RF_MATCH_MAX_DISTANCE_M:
                continue
            # A video link stays on its channel; a control link hops
            if sig.signal_type in FIXED_CHANNEL and r["center_freq_hz"] is not None and \
                    abs(r["center_freq_hz"] - sig.center_freq_hz) > RF_MATCH_CHANNEL_HZ:
                continue
            nodes.add(r["last_node_id"])
        return sorted(n for n in nodes if n)

    async def _rid_drones_near(self, conn, event: RFDetectionEvent) -> list[dict]:
        """
        Remote ID drones this link could belong to, closest first, each with
        `reason`: "nearby" (within rf_correlation_radius_m of the node) or
        "same_node" (see below).

        One node can't position the emitter, so this is a possible match and
        not an identity: another drone can be flying near a compliant one. If
        nothing is broadcasting RID nearby, the link is dark.

        When the distance can't be worked out (the drone or the node has no
        current position), a drone this node itself hears counts as nearby.
        Unidentified contacts don't count: they send Remote ID, but not an ID.
        """
        window = getattr(self.settings, "rf_correlation_window_s", 20)
        radius = getattr(self.settings, "rf_correlation_radius_m", 750.0)
        rows = await conn.fetch(
            """SELECT drone_id, make, last_node_id,
                      CASE WHEN pos_at > to_timestamp($2) - ($1 || ' seconds')::interval
                           THEN lat END AS lat,
                      lon
               FROM drone_tracks
               WHERE last_seen > to_timestamp($2) - ($1 || ' seconds')::interval
                 AND id_type IS DISTINCT FROM $3""",
            str(window), event.ts, UNIDENTIFIED,
        )
        nlat, nlon = event.node_position.lat, event.node_position.lon
        near = []
        for r in rows:
            if nlat is not None and r["lat"] is not None:
                d, reason = _haversine_m(nlat, nlon, r["lat"], r["lon"]), "nearby"
            elif r.get("last_node_id") == event.node_id:
                d, reason = radius, "same_node"
            else:
                continue
            if d <= radius:
                near.append({"drone_id": r["drone_id"], "make": r.get("make"),
                             "distance_m": d, "reason": reason})
        return sorted(near, key=lambda n: n["distance_m"])

    def get_detection_rate(self) -> float:
        """Detections per minute over last 5 minutes."""
        now = time.time()
        recent = [t for t in self._detection_times if now - t < 300]
        return round(len(recent) / 5.0, 1) if recent else 0.0
