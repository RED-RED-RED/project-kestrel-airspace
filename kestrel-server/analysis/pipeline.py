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
from types import SimpleNamespace
from typing import Optional

from analysis.trilateration import (ESTIMATE_MAX_AGE_S, NodeObservation, TrilaterationEngine,
                                    TrilaterationResult)
from analysis.threat_scoring import HIGH_THRESHOLD, ThreatScorer, ThreatFactors
from analysis.unidentified import ID_TYPE, is_unidentified
from core import node_location, runtime_settings as rt
from core.config import Settings
from models.schemas import DetectionEvent

log = logging.getLogger("pipeline")

# A height or speed the drone stopped reporting this long ago no longer counts
# towards its threat score.
LOCATION_MAX_AGE_S = 30.0

# After a threat_score alert, the score has to fall below this before another
# one, so a score moving around the threshold alerts once.
HIGH_CLEARED = HIGH_THRESHOLD - 10


QUALITY_TEXT = {
    "poor_geometry": "the nodes are badly placed for this position",
    "poor_fit":      "the signal strengths don't agree on a position",
}

MLAT_COLUMNS = ("mlat_lat", "mlat_lon", "mlat_radius_m", "mlat_mismatch_m", "spoof_confidence",
                "mlat_node_count", "mlat_fit_error_m", "mlat_quality", "mlat_at")


def current_mlat_sql() -> str:
    """SELECT columns for the estimate, NULL once it is too old to show."""
    fresh = f"mlat_at > NOW() - INTERVAL '{ESTIMATE_MAX_AGE_S:.0f} seconds'"
    return ", ".join(f"CASE WHEN {fresh} THEN {c} END AS {c}" for c in MLAT_COLUMNS)


class AnalysisPipeline:
    """
    Singleton that owns the trilateration engine and threat scorer.
    Thread-safe for asyncio use (single event loop).
    """

    def __init__(self, settings: Settings):
        self.settings     = settings
        self._trilat      = TrilaterationEngine()
        self._scorer      = ThreatScorer()
        self._high_since_alert: dict[str, tuple[bool, float]] = {}   # drone_id → (still high, last heard)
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
        if node_location.manual(event.node_id):
            survey_complete = False     # the survey was of the GPS position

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

        # The last estimate stands until it expires, on the card and in the score
        mlat_at = drone_dict.get("mlat_at")
        expired = mlat_at is None or event.ts - mlat_at.timestamp() > ESTIMATE_MAX_AGE_S
        evidence = mlat
        if mlat is None and not expired:
            evidence = SimpleNamespace(mismatch_m=drone_dict.get("mlat_mismatch_m"),
                                       quality=drone_dict.get("mlat_quality"))

        # ── Step 3: Threat scoring ─────────────────────────────────────────
        threat: ThreatFactors = self._scorer.score(drone_dict, evidence)

        # ── Step 4: Persist results ────────────────────────────────────────
        await self._persist(conn, drone.id, threat, mlat, event.ts, expired)

        # ── Step 5: Alert on significant changes ──────────────────────────
        became_high = self._became_high(drone.id, threat.score, event.ts, drone_dict)
        await self._maybe_alert(conn, drone.id, threat, mlat, became_high,
                                make=drone_dict.get("make"), model=drone_dict.get("model"))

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
        ts: float,
        expired: bool,
    ) -> None:
        """
        Write threat score and MLAT result into drone_tracks. Without a new
        result, the stored one is kept until it has expired.
        """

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
                    mlat_fit_error_m   = $11,
                    mlat_quality       = $12,
                    mlat_at            = to_timestamp($13),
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
                mlat.fit_error_m,
                mlat.quality,
                ts,
            )
        else:
            clear = "".join(f"{col} = NULL, " for col in MLAT_COLUMNS) if expired else ""
            await conn.execute(f"""
                UPDATE drone_tracks SET
                    {clear}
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

    def _became_high(self, drone_id: str, score: float, ts: float, row: dict) -> bool:
        """
        Whether this score calls for a threat_score alert: it reached the high
        level, and the drone wasn't there already. Being away as long as for a
        returning_drone alert starts over. After a server restart, the stored
        score tells whether it was already high.
        """
        away_after = rt.get("alert_returning_drone_after_s")
        high, heard = self._high_since_alert.get(drone_id, (None, 0.0))
        if high is None:
            scored_at = row.get("analysis_updated_at")
            high = (row.get("threat_score") or 0.0) >= HIGH_THRESHOLD and scored_at is not None
            heard = scored_at.timestamp() if high else ts
        if ts - heard >= away_after:
            high = False
        now_high = score >= (HIGH_CLEARED if high else HIGH_THRESHOLD)
        self._high_since_alert[drone_id] = (now_high, ts)
        if len(self._high_since_alert) > 1000:
            self._high_since_alert = {k: v for k, v in self._high_since_alert.items()
                                      if ts - v[1] < away_after}
        return now_high and not high

    async def _maybe_alert(
        self,
        conn,
        drone_id: str,
        threat: ThreatFactors,
        mlat: Optional[TrilaterationResult],
        became_high: bool,
        make: Optional[str] = None,
        model: Optional[str] = None,
    ) -> None:
        """Generate analysis-driven alerts on threshold crossings."""
        from mqtt.ws_broadcaster import WSBroadcaster
        broadcaster = WSBroadcaster()

        # Alert: score crossed into HIGH
        # (the alert engine has its own alert for contacts without a drone ID)
        unidentified = is_unidentified(drone_id)
        if became_high and not unidentified:
            top_factors = _top_factors(threat)
            await _insert_alert(conn, broadcaster, {
                "level":    "high",
                "category": "threat_score",
                "drone_id": drone_id,
                "make":     make,
                "model":    model,
                "title":    f"High threat score — {drone_id} ({threat.score:.0f}/100)",
                "description": f"Factors: {top_factors}",
            })

        # Alert: position mismatch detected via MLAT
        # (at most one per drone per alert_dedup_window_s, like the alert engine)
        if (mlat and mlat.mismatch_m is not None and mlat.mismatch_m > 250 and mlat.spoof_confidence > 0.6
                and self._mismatch_alert_due(ID_TYPE if unidentified else drone_id)):
            weak = mlat.quality != "ok"
            await _insert_alert(conn, broadcaster, {
                "level":    "medium" if weak else "high",
                "category": "position_mismatch",
                "drone_id": drone_id,
                "make":     make,
                "model":    model,
                "lat":      mlat.est_lat,
                "lon":      mlat.est_lon,
                "title":    f"Position mismatch — {drone_id}",
                "description": (
                    f"Broadcast position is {mlat.mismatch_m:.0f}m from MLAT estimate "
                    f"(spoof confidence {mlat.spoof_confidence*100:.0f}%). "
                    f"Broadcast: {mlat.broadcast_lat:.4f},{mlat.broadcast_lon:.4f} "
                    f"vs. estimated {mlat.est_lat:.4f},{mlat.est_lon:.4f}"
                    + (f". The estimate is weak: {QUALITY_TEXT[mlat.quality]}." if weak else "")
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
            # The alerts table has no make/model, so they're added here.
            notifier.fire(notifier.notify_alert(
                {**row, "make": alert.get("make"), "model": alert.get("model")}))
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
        "mlat_fit_error_m":    "REAL",
        "mlat_quality":        "TEXT",
        "mlat_at":             "TIMESTAMPTZ",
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
