"""
core/node_location.py
=====================
Where a node is: its own GPS, or a location set by hand in the dashboard (for a
node indoors, or anywhere its GPS has no usable fix).

The nodes table always holds what the GPS last reported. A location set by hand
lives in node_locations, and is applied here to every message from the node and
to every node row on its way out. So the node needs no change, and switching
back to GPS brings back the GPS position.
"""

from __future__ import annotations

import logging
import time

from db.database import get_pool

log = logging.getLogger("node-location")

# node_id -> {manual, lat, lon, alt, since}. Kept while switched to GPS too, so
# the dashboard can offer the last coordinates again.
_saved: dict[str, dict] = {}


async def load() -> None:
    """Fill the cache from the database at startup."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT node_id, manual, lat, lon, alt,
                   EXTRACT(EPOCH FROM updated_at)::float8 AS since
            FROM node_locations
        """)
    _saved.clear()
    _saved.update({r["node_id"]: {k: r[k] for k in ("manual", "lat", "lon", "alt", "since")}
                   for r in rows})


async def set_manual(node_id: str, lat: float, lon: float, alt: float | None) -> None:
    await _save(node_id, {"manual": True, "lat": lat, "lon": lon, "alt": alt})


async def use_gps(node_id: str) -> None:
    """Back to the node's GPS. The coordinates are kept for next time."""
    if node_id in _saved:
        await _save(node_id, {**_saved[node_id], "manual": False})


async def _save(node_id: str, loc: dict) -> None:
    loc["since"] = time.time()
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO node_locations (node_id, manual, lat, lon, alt, updated_at)
            VALUES ($1, $2, $3, $4, $5, to_timestamp($6))
            ON CONFLICT (node_id) DO UPDATE SET
                manual = $2, lat = $3, lon = $4, alt = $5, updated_at = to_timestamp($6)
        """, node_id, loc["manual"], loc["lat"], loc["lon"], loc["alt"], loc["since"])
    _saved[node_id] = loc
    log.info(f"{node_id} location: {'set by hand' if loc['manual'] else 'node GPS'}")


def manual(node_id: str) -> dict | None:
    """{lat, lon, alt} while this node's location is set by hand, else None."""
    s = _saved.get(node_id)
    return {k: s[k] for k in ("lat", "lon", "alt")} if s and s["manual"] else None


def apply_to_message(payload: dict) -> None:
    """Put the hand-set location on a message about something the node observed."""
    loc = manual(payload.get("node_id"))
    pos = payload.get("node_position")
    if loc is None:
        return
    # Observed before the location was set, and delivered late: the node may
    # have been somewhere else, so its own position is the better one.
    if (pos and pos.get("lat") is not None
            and payload.get("ts", time.time()) < _saved[payload["node_id"]]["since"]):
        return
    payload["node_position"] = loc


def apply_to_row(d: dict) -> dict:
    """Node row for the API: lat/lon/alt in use, where they come from, and both
    positions for the settings form."""
    d["gps_position"] = {k: d.get(k) for k in ("lat", "lon", "alt")}
    s = _saved.get(d["node_id"])
    d["manual_position"] = {k: s[k] for k in ("lat", "lon", "alt")} if s else None
    loc = manual(d["node_id"])
    d["location_source"] = "manual" if loc else "gps"
    if loc:
        d.update(loc)
    return d
