"""
api/routes/websocket.py
=======================
WebSocket endpoint for the KESTREL dashboard.

Clients connect to ws://<server>/ws and receive:
  - Immediate full live_state snapshot on connect
  - live_state push every 500ms (configurable)
  - Real-time detection / alert / node_update events as they arrive

The live_state loop runs as a per-connection task so each client gets
independent timing without blocking the MQTT subscriber.

When an API key is set, the client must send it first, as an X-Api-Key header or as
the message {"type": "auth", "key": "..."}. Otherwise it is closed with code 4401.
"""

import asyncio
import json
import logging
import time

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from core import auth
from core.config import get_settings
from core import node_location, runtime_settings as rt
from core.aircraft_store import aircraft_store
from db.database import get_pool
from mqtt.ws_broadcaster import get_manager

log = logging.getLogger("ws-route")
router = APIRouter()
settings = get_settings()

WS_UNAUTHORIZED = 4401      # close code the dashboard reads as "ask for the key"
AUTH_WAIT_S = 5.0
RETRY_S = 2.0               # after a snapshot fails


async def _authorised(ws: WebSocket) -> bool:
    key = auth.get_settings().api_key
    if not key or auth.key_matches(ws.headers.get("x-api-key", ""), key):
        return True
    try:
        msg = json.loads(await asyncio.wait_for(ws.receive_text(), AUTH_WAIT_S))
    except (asyncio.TimeoutError, ValueError):
        return False
    return isinstance(msg, dict) and msg.get("type") == "auth" and auth.key_matches(str(msg.get("key", "")), key)


@router.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    try:
        if not await _authorised(ws):
            await ws.close(WS_UNAUTHORIZED)
            return
    except WebSocketDisconnect:
        return
    manager = get_manager()
    await manager.connect(ws)

    # Start a per-connection task that pushes live state snapshots
    push_task = asyncio.create_task(_live_state_pusher(ws))

    try:
        while True:
            # Keep connection alive; handle any client messages (e.g. ping)
            data = await ws.receive_text()
            if data == "ping":
                await ws.send_text('{"type":"pong"}')
    except WebSocketDisconnect:
        pass
    except Exception as e:
        log.debug(f"WS connection error: {e}")
    finally:
        push_task.cancel()
        await manager.disconnect(ws)


async def _live_state_pusher(ws: WebSocket):
    """
    Periodically builds a full live state snapshot and sends it to one client.
    Runs as a background task per connection.

    A query_running guard prevents a new DB query from starting if the previous
    one hasn't finished yet — this stops connection-pool exhaustion when the DB
    is slow. If a snapshot can't be built (database down) it keeps trying, so the
    dashboard recovers by itself once the database is back.
    """
    interval = settings.ws_broadcast_interval_ms / 1000.0
    query_running = False
    failing = False

    while True:
        if not query_running:
            try:
                query_running = True
                state = await _build_live_state()
            except Exception as e:
                if not failing:
                    log.warning(f"Live state unavailable, retrying: {e}")
                failing = True
                await asyncio.sleep(RETRY_S)
                continue
            finally:
                query_running = False
            failing = False
            try:
                await ws.send_json({"type": "live_state", "payload": state})
            except Exception:
                break   # Connection is gone
        await asyncio.sleep(interval)


async def _build_live_state() -> dict:
    """Query current state from DB for the live KESTREL dashboard snapshot."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Drones seen within the live window (older ones live only in history).
        # age_s lets the UI dim a contact once it passes live_active_s.
        # live_window_s is an int-coerced setting (runtime_settings), safe to inline.
        drone_rows = await conn.fetch(f"""
            SELECT drone_id, first_seen, last_seen,
                   last_node_id, last_transport, last_rssi,
                   lat, lon, alt_baro, alt_geo, height_agl, agl_m, agl_src,
                   speed_h, speed_v, heading, status,
                   id_type, ua_type, operator_id,
                   operator_lat, operator_lon, description,
                   has_valid_rid, detection_count, detecting_nodes, active_nodes,
                   make, model, mfr_code, id_source,
                   EXTRACT(EPOCH FROM (NOW() - last_seen))::int AS age_s,
                   EXTRACT(EPOCH FROM (NOW() - pos_at))::int AS pos_age_s
            FROM drone_tracks
            WHERE last_seen > NOW() - INTERVAL '{rt.get("live_window_s")} seconds'
              AND identified_as IS NULL
            ORDER BY last_seen DESC
        """)

        # All nodes
        node_rows = await conn.fetch("""
            SELECT node_id, site_name, status, last_seen,
                   lat, lon, alt, gps_fix, satellites,
                   cpu_pct, mem_pct, disk_pct, temp_c, uptime_s, radios,
                   radio_status, radio_status_at
            FROM nodes
            ORDER BY node_id
        """)

        # Recent unacknowledged alerts (last 100)
        alert_rows = await conn.fetch("""
            SELECT id, created_at, level, category,
                   drone_id, node_id, title, description,
                   lat, lon, acknowledged, acknowledged_at, ref_id
            FROM alerts
            WHERE acknowledged = FALSE
            ORDER BY created_at DESC
            LIMIT 100
        """)

        # Detection rate (per minute, last 5 min)
        rate_row = await conn.fetchrow("""
            SELECT COUNT(*) AS cnt
            FROM detections
            WHERE detected_at > NOW() - INTERVAL '5 minutes'
        """)
        det_rate = round((rate_row["cnt"] or 0) / 5.0, 1)

        # Active RF contacts (SDR-classified links)
        try:
            rf_rows = await conn.fetch(f"""
                SELECT contact_id, first_seen, last_seen, signal_type, band,
                       center_freq_hz, bandwidth_hz, last_rssi, best_rssi,
                       confidence, hop_rate_hz, detecting_nodes, active_nodes, detection_count,
                       correlated, correlated_drone_id, compliant,
                       correlation_reason, correlation_count,
                       est_lat, est_lon, est_radius_m, threat_score, threat_level,
                       EXTRACT(EPOCH FROM (NOW() - last_seen))::int AS age_s
                FROM rf_contacts
                WHERE last_seen > NOW() - INTERVAL '{rt.get("live_window_s")} seconds'
                ORDER BY threat_score DESC NULLS LAST, last_seen DESC
            """)
        except Exception:
            rf_rows = []   # table may not exist yet on a server mid-upgrade

    return {
        "drones":         [_row_to_dict(r) for r in drone_rows],
        "nodes":          [node_location.apply_to_row(_row_to_dict(r)) for r in node_rows],
        "recent_alerts":  [_row_to_dict(r) for r in alert_rows],
        "rf_contacts":    [_row_to_dict(r) for r in rf_rows],
        "aircraft":       aircraft_store.current(),
        "detection_rate": det_rate,
        "live_active_s":  rt.get("live_active_s"),
        "ts":             time.time(),
    }


def _row_to_dict(row) -> dict:
    d = dict(row)
    # asyncpg hands JSONB back as text (no codec registered)
    if isinstance(d.get("radio_status"), str):
        try:
            d["radio_status"] = json.loads(d["radio_status"])
        except ValueError:
            d["radio_status"] = None
    # Serialize datetimes to ISO strings
    for k, v in d.items():
        if hasattr(v, "isoformat"):
            d[k] = v.isoformat()
    return d
