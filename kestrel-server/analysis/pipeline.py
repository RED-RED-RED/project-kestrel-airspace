"""
analysis/pipeline.py
====================
Orchestration layer. Called by the MQTT subscriber after each detection is
written to the database. Runs trilateration + threat scoring and writes
results back, triggering WebSocket updates and alerts as needed.

Integration point:
    In mqtt/subscriber.py, after the DB write:

        from analysis.pipeline import AnalysisPipeline
        _pipeline = AnalysisPipeline(settings)   # module-level singleton

        async def _handle_detection(self, payload):
            ...
            # After DB writes:
            await _pipeline.process(event, conn)

The pipeline is intentionally fire-and-forget: if it raises, the detection
is already safely stored. Errors are logged but don't bubble up.
"""

import json
import logging
import time
from typing import Optional

from analysis.trilateration import TrilaterationEngine, NodeObservation, TrilaterationResult
from analysis.threat_scoring import ThreatScorer, ThreatFactors
from analysis.unidentified import ID_TYPE, is_unidentified
from core.config import Settings
from models.schemas import DetectionEvent

log = logging.getLogger("pipeline")

# A height or speed the drone stopped reporting this long ago no longer counts
# towards its threat score.
LOCATION_MAX_AGE_S = 30.0


class AnalysisPipeline:
    """
    Singleton that owns the trilateration engine and threat scorer.
    Thread-safe for asyncio use (single event loop).
    """

    def __init__(self, settings: Settings):
        self.settings     = settings
        self._trilat      = TrilaterationEngine()
        self._scorer      = ThreatScorer()
        self._last_scores: dict[str, float] = {}   # drone_id → last_score (for change detection)
        self._last_mismatch_alert: dict[str, float] = {}   # drone_id → time of last position_mismatch alert

    async def process(self, event: DetectionEvent, conn) -> None:
        """
        Run the full analysis pipeline for one detection event.
        conn: asyncpg connection (already in a transaction is fine)
        """
        try:
            await self._run(event, conn)
        except Exception as e:
            log.error(f"Analysis pipeline error for {event.drone.id}: {e}", exc_info=True)

    async def _run(self, event: DetectionEvent, conn) -> None:
        drone = event.drone

        # ── Step 1: Trilateration ──────────────────────────────────────────
        # Fetch survey_complete for this node so the WLS weighting can
        # apply a 3x confidence multiplier for surveyed nodes.
        node_row = await conn.fetchrow(
            "SELECT survey_complete FROM nodes WHERE node_id = $1", event.node_id
        )
        survey_complete = bool(node_row["survey_complete"]) if node_row else False

        # Ranging needs a real signal strength and a node that knows where it is
        mlat: Optional[TrilaterationResult] = None
        if event.rssi is not None and event.node_position.lat is not None:
            mlat = self._trilat.update(
                drone_id      = drone.id,
                broadcast_lat = drone.lat,
                broadcast_lon = drone.lon,
                observation   = NodeObservation(
                    node_id         = event.node_id,
                    node_lat        = event.node_position.lat,
                    node_lon        = event.node_position.lon,
                    node_alt        = event.node_position.alt or 0.0,   # not used in 2-D
                    rssi            = event.rssi,
                    ts              = event.ts,
                    survey_complete = survey_complete,
                ),
            )

        # ── Step 2: Fetch current drone state from DB ──────────────────────
        drone_row = await conn.fetchrow(
            "SELECT * FROM drone_tracks WHERE drone_id = $1", drone.id
        )
        if not drone_row:
            return

        drone_dict = dict(drone_row)
        pos_at = drone_dict.get("pos_at")
        if not drone.has_location and (
                pos_at is None or event.ts - pos_at.timestamp() > LOCATION_MAX_AGE_S):
            drone_dict.update(agl_m=None, height_agl=None, speed_h=None)

        # ── Step 3: Threat scoring ─────────────────────────────────────────
        threat: ThreatFactors = self._scorer.score(drone_dict, mlat)

        # ── Step 4: Persist results ────────────────────────────────────────
        await self._persist(conn, drone.id, threat, mlat)

        # ── Step 5: Alert on significant changes ──────────────────────────
        prev_score = self._last_scores.get(drone.id, 0.0)
        self._last_scores[drone.id] = threat.score

        await self._maybe_alert(conn, drone.id, threat, mlat, prev_score)

        log.debug(
            f"[{drone.id}] score={threat.score:.0f} ({threat.level})"
            + (f" mismatch={mlat.mismatch_m}m" if mlat else "")
        )

    # ── Persistence ────────────────────────────────────────────────────────

    async def _persist(
        self,
        conn,
        drone_id: str,
        threat: ThreatFactors,
        mlat: Optional[TrilaterationResult],
    ) -> None:
        """Write threat score and MLAT result into drone_tracks."""

        # Ensure the extra columns exist (idempotent — no-op if already present)
        await _ensure_analysis_columns(conn)

        if mlat:
            await conn.execute("""
                UPDATE drone_tracks SET
                    threat_score       = $2,
                    threat_level       = $3,
                    threat_factors     = $4,
                    mlat_lat           = $5,
                    mlat_lon           = $6,
                    mlat_radius_m      = $7,
                    mlat_mismatch_m    = $8,
                    spoof_confidence   = $9,
                    mlat_node_count    = $10,
                    analysis_updated_at = NOW()
                WHERE drone_id = $1
            """,
                drone_id,
                threat.score,
                threat.level,
                json.dumps(threat.to_dict()),
                mlat.est_lat,
                mlat.est_lon,
                mlat.est_radius_m,
                mlat.mismatch_m,
                mlat.spoof_confidence,
                mlat.node_count,
            )
        else:
            await conn.execute("""
                UPDATE drone_tracks SET
                    threat_score        = $2,
                    threat_level        = $3,
                    threat_factors      = $4,
                    analysis_updated_at = NOW()
                WHERE drone_id = $1
            """,
                drone_id,
                threat.score,
                threat.level,
                json.dumps(threat.to_dict()),
            )

    # ── Alert generation ───────────────────────────────────────────────────

    async def _maybe_alert(
        self,
        conn,
        drone_id: str,
        threat: ThreatFactors,
        mlat: Optional[TrilaterationResult],
        prev_score: float,
    ) -> None:
        """Generate analysis-driven alerts on threshold crossings."""
        from mqtt.ws_broadcaster import WSBroadcaster
        broadcaster = WSBroadcaster()

        # Alert: score crossed into HIGH
        # (the alert engine has its own alert for contacts without a drone ID)
        unidentified = is_unidentified(drone_id)
        if threat.score >= 70 and prev_score < 70 and not unidentified:
            top_factors = _top_factors(threat)
            await _insert_alert(conn, broadcaster, {
                "level":    "high",
                "category": "threat_score",
                "drone_id": drone_id,
                "title":    f"High threat score — {drone_id} ({threat.score:.0f}/100)",
                "description": f"Factors: {top_factors}",
            })

        # Alert: position mismatch detected via MLAT
        # (at most one per drone per alert_dedup_window_s, like the alert engine)
        if (mlat and mlat.mismatch_m is not None and mlat.mismatch_m > 250 and mlat.spoof_confidence > 0.6
                and self._mismatch_alert_due(ID_TYPE if unidentified else drone_id)):
            await _insert_alert(conn, broadcaster, {
                "level":    "high",
                "category": "position_mismatch",
                "drone_id": drone_id,
                "lat":      mlat.est_lat,
                "lon":      mlat.est_lon,
                "title":    f"Position mismatch — {drone_id}",
                "description": (
                    f"Broadcast position is {mlat.mismatch_m:.0f}m from MLAT estimate "
                    f"(spoof confidence {mlat.spoof_confidence*100:.0f}%). "
                    f"Broadcast: {mlat.broadcast_lat:.4f},{mlat.broadcast_lon:.4f} "
                    f"vs. estimated {mlat.est_lat:.4f},{mlat.est_lon:.4f}"
                ),
            })

    def _mismatch_alert_due(self, drone_id: str) -> bool:
        now = time.time()
        window = self.settings.alert_dedup_window_s
        if now - self._last_mismatch_alert.get(drone_id, 0.0) < window:
            return False
        self._last_mismatch_alert = {
            k: t for k, t in self._last_mismatch_alert.items() if now - t < window
        }
        self._last_mismatch_alert[drone_id] = now
        return True


# ── Helpers ────────────────────────────────────────────────────────────────────

def _top_factors(threat: ThreatFactors, n: int = 3) -> str:
    """Return the n highest-weight contributing factors as a readable string."""
    from analysis.threat_scoring import WEIGHTS
    contributions = {
        name: WEIGHTS[name] * getattr(threat, name)
        for name in WEIGHTS
    }
    top = sorted(contributions, key=contributions.__getitem__, reverse=True)[:n]
    parts = [f"{name.replace('_',' ')} ({contributions[name]:.0f}pt)" for name in top if contributions[name] > 0]
    return ', '.join(parts) if parts else 'none'


async def _insert_alert(conn, broadcaster, alert: dict) -> None:
    """Insert alert into DB, broadcast to WS clients and hand to the notifier."""
    from mqtt.notifier import notifier
    try:
        row = await conn.fetchrow("""
            INSERT INTO alerts (level, category, drone_id, node_id, title, description, lat, lon)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            RETURNING id, created_at, level, category, drone_id, node_id,
                      title, description, lat, lon, acknowledged
        """,
            alert.get("level", "medium"),
            alert.get("category", "analysis"),
            alert.get("drone_id"),
            alert.get("node_id"),
            alert.get("title"),
            alert.get("description"),
            alert.get("lat"),
            alert.get("lon"),
        )
        if row:
            await broadcaster.broadcast_alert(dict(row))
            # Fire-and-forget push; the notifier applies tags, level and cooldown.
            notifier.fire(notifier.notify_alert(dict(row)))
    except Exception as e:
        log.warning(f"Alert insert failed: {e}")


_analysis_columns_created = False

async def _ensure_analysis_columns(conn) -> None:
    """Lazily add analysis columns to drone_tracks if they don't exist yet."""
    global _analysis_columns_created
    if _analysis_columns_created:
        return

    columns = {
        "threat_score":        "REAL",
        "threat_level":        "TEXT",
        "threat_factors":      "TEXT",
        "mlat_lat":            "DOUBLE PRECISION",
        "mlat_lon":            "DOUBLE PRECISION",
        "mlat_radius_m":       "REAL",
        "mlat_mismatch_m":     "REAL",
        "spoof_confidence":    "REAL",
        "mlat_node_count":     "INT",
        "analysis_updated_at": "TIMESTAMPTZ",
    }

    for col, dtype in columns.items():
        try:
            await conn.execute(
                f"ALTER TABLE drone_tracks ADD COLUMN IF NOT EXISTS {col} {dtype};"
            )
        except Exception:
            pass   # Column likely already exists

    _analysis_columns_created = True
