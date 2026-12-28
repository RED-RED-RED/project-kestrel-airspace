"""
core/runtime_settings.py
========================
A thin runtime layer over the frozen .env Settings so a handful of settings can
be edited from the GUI and take effect **without a redeploy**.

Values live in the `settings` DB table and override the matching .env default.
Only keys in EDITABLE can be changed; everything else still comes from .env.
Consumers that want live values call get(key) instead of reading the cached
Settings singleton.

NOTE: there is intentionally no authentication on the settings API — this
platform is designed for a trusted LAN only (see README). Anyone who can reach
the dashboard can change these.
"""

from __future__ import annotations

import logging

from core.config import get_settings
from db.database import get_pool

log = logging.getLogger("runtime-settings")

# key -> metadata. type drives coercion + the form widget; secret hides the value.
EDITABLE: dict[str, dict] = {
    # Notifications (Pushover) — all live-editable
    "pushover_enabled":        {"type": "bool",  "group": "Notifications", "label": "Enabled"},
    "pushover_token":          {"type": "str",   "group": "Notifications", "label": "API token", "secret": True},
    "pushover_user":           {"type": "str",   "group": "Notifications", "label": "User / group key", "secret": True},
    "pushover_min_level":      {"type": "enum",  "group": "Notifications", "label": "Min level", "choices": ["medium", "high"]},
    "pushover_cooldown_s":     {"type": "int",   "group": "Notifications", "label": "Per-drone re-alert (s)"},
    "pushover_max_per_hour":   {"type": "int",   "group": "Notifications", "label": "Max per hour"},
    "pushover_emergency_categories": {"type": "str", "group": "Notifications", "label": "Emergency categories (CSV)"},
    # Emergency (Watchlist/Hostile) repeat cadence — how a priority-2 push nags
    "pushover_emergency_retry_s":  {"type": "int", "group": "Notifications", "label": "Emergency re-alert every (s, min 30)"},
    "pushover_emergency_expire_s": {"type": "int", "group": "Notifications", "label": "Emergency stops after (s)"},
    "pushover_health_enabled": {"type": "bool",  "group": "Notifications", "label": "Critical health pushes"},
    "pushover_temp_crit_c":    {"type": "float", "group": "Notifications", "label": "Temp critical (°C)"},
    "pushover_disk_crit_pct":  {"type": "float", "group": "Notifications", "label": "Disk critical (%)"},
    # Drone alerts — live-editable
    "alert_returning_drone_enabled": {"type": "bool", "group": "Drones", "label": "Alert when a known drone returns"},
    "alert_returning_drone_after_s": {"type": "int",  "group": "Drones", "label": "Returning after no detection for (s, min 60)",
                                      "min": 60, "max": 604800},
    # Live map freshness — live-editable
    "live_active_s":           {"type": "int",   "group": "Live map", "label": "Solid window (s)"},
    "live_window_s":           {"type": "int",   "group": "Live map", "label": "Remove after (s)"},
    # Remote ID make/model reference (FAA Declaration of Compliance source)
    "rid_doc_source_url":      {"type": "str",   "group": "Remote ID", "label": "FAA DoC source URL"},
    # Node health — live-editable
    "alert_node_offline_enabled": {"type": "bool", "group": "Nodes", "label": "Alert when a node goes offline"},
    "alert_radio_down_enabled": {"type": "bool", "group": "Nodes", "label": "Alert when a node's radio goes down"},
    "radio_down_after_s":       {"type": "int",  "group": "Nodes", "label": "Radio down for at least (s, min 60)",
                                 "min": 60, "max": 3600},
    "node_offline_after_s":    {"type": "int",   "group": "Nodes", "label": "Mark offline after no heartbeat (s, min 300)",
                                "min": 300, "max": 86400},
    # Low-aircraft deconfliction advisory (ADS-B) — live-editable
    "alert_low_aircraft_agl_ft":     {"type": "float", "group": "Airspace (ADS-B)", "label": "Alert below (ft AGL)",
                                      "min": 50, "max": 5000},
    "alert_low_aircraft_radius_km":  {"type": "float", "group": "Airspace (ADS-B)", "label": "Within radius of a node (km)",
                                      "min": 0.5, "max": 50},
    "alert_low_aircraft_cooldown_s": {"type": "float", "group": "Airspace (ADS-B)", "label": "Re-alert same aircraft after (s)",
                                      "min": 10, "max": 3600},
}

# Shown read-only in the GUI for visibility (never secret).
READONLY_DISPLAY = [
    "db_host", "db_name", "mqtt_host", "mqtt_port",
    "alert_speed_threshold_ms", "alert_no_rid_min_alt_m", "alert_operator_max_km",
    "alert_dedup_window_s",
    "rf_alert_min_confidence", "rf_correlation_radius_m",
    "flight_gap_s", "flight_min_points",
    "server_health_interval_s", "ws_broadcast_interval_ms",
    "detection_retention_days", "alert_retention_days",
]

_overrides: dict[str, object] = {}


def _coerce(key: str, raw) -> object:
    meta = EDITABLE[key]
    t = meta["type"]
    if t == "bool":
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    if t in ("int", "float"):
        v = int(float(raw)) if t == "int" else float(raw)
        # Clamp to the field's bounds, if it declares any.
        if "min" in meta:
            v = max(v, meta["min"])
        if "max" in meta:
            v = min(v, meta["max"])
        return v
    return str(raw)


def get(key: str):
    """Current value: a runtime override if present, else the .env default."""
    if key in _overrides:
        return _overrides[key]
    return getattr(get_settings(), key)


def get_override(key: str):
    """The GUI-set value for key, or None when it's still on its .env default."""
    return _overrides.get(key)


def emergency_set() -> set[str]:
    return {c.strip() for c in str(get("pushover_emergency_categories")).split(",") if c.strip()}


async def load_overrides() -> None:
    """Populate the in-memory override cache from the settings table at startup."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT key, value FROM settings")
    except Exception as e:
        log.warning(f"could not load settings overrides: {e}")
        return
    _overrides.clear()
    for r in rows:
        k = r["key"]
        if k in EDITABLE:
            try:
                _overrides[k] = _coerce(k, r["value"])
            except Exception:
                pass
    if _overrides:
        log.info(f"Loaded {len(_overrides)} runtime setting override(s)")


async def set_many(updates: dict) -> dict:
    """Validate + persist + apply editable settings. Returns what was applied
    (secret values are applied but not echoed back by the API layer)."""
    applied = {}
    pool = await get_pool()
    async with pool.acquire() as conn:
        for key, val in updates.items():
            meta = EDITABLE.get(key)
            if meta is None:
                continue
            if meta["type"] == "enum" and str(val) not in meta["choices"]:
                continue
            try:
                coerced = _coerce(key, val)
            except Exception:
                continue
            await conn.execute("""
                INSERT INTO settings (key, value, updated_at) VALUES ($1, $2, NOW())
                ON CONFLICT (key) DO UPDATE SET value = $2, updated_at = NOW()
            """, key, str(coerced))
            _overrides[key] = coerced
            applied[key] = coerced
    return applied


def snapshot() -> dict:
    """Describe all settings for the GUI. Secret values are never returned —
    only whether they are configured."""
    editable = []
    for key, meta in EDITABLE.items():
        val = get(key)
        entry = {
            "key": key, "group": meta["group"], "label": meta["label"],
            "type": meta["type"], "secret": meta.get("secret", False),
        }
        if meta.get("choices"):
            entry["choices"] = meta["choices"]
        for bound in ("min", "max"):
            if bound in meta:
                entry[bound] = meta[bound]
        if meta.get("secret"):
            entry["configured"] = bool(val)
        else:
            entry["value"] = val
        editable.append(entry)

    s = get_settings()
    readonly = [{"key": k, "value": getattr(s, k, None)} for k in READONLY_DISPLAY]
    return {"editable": editable, "readonly": readonly}
