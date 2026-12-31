"""
api/routes/nodes.py — Node management endpoints
api/routes/alerts.py — Alert management endpoints
(Combined file for brevity)
"""

# ---- nodes.py ----

import json
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, model_validator

from core import node_location
from db.database import get_pool
from models.schemas import known_position

router = APIRouter()


@router.get("")
async def list_nodes():
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT node_id, site_name, status, last_seen,
                   lat, lon, alt, gps_fix, satellites,
                   cpu_pct, mem_pct, disk_pct, temp_c, uptime_s,
                   radios, radio_status, radio_status_at
            FROM nodes ORDER BY node_id
        """)
    return [_decode(dict(r)) for r in rows]


def _decode(d: dict) -> dict:
    if isinstance(d.get("radio_status"), str):      # JSONB arrives as text
        d["radio_status"] = json.loads(d["radio_status"])
    return node_location.apply_to_row(d)


class NodeLocation(BaseModel):
    """source "gps" uses the node's own GPS; "manual" needs lat and lon. alt is
    in metres; without it, heights above ground can't be estimated."""
    source: Literal["gps", "manual"]
    lat: Optional[float] = Field(None, ge=-90, le=90, allow_inf_nan=False)
    lon: Optional[float] = Field(None, ge=-180, le=180, allow_inf_nan=False)
    alt: Optional[float] = Field(None, ge=-500, le=9000, allow_inf_nan=False)

    @model_validator(mode="after")
    def _has_position(self):
        if self.source == "manual" and known_position(self.lat, self.lon) == (None, None):
            raise ValueError("lat and lon are required")
        return self


@router.put("/{node_id}/location")
async def set_node_location(node_id: str, body: NodeLocation):
    """Choose between the node's GPS and a location set by hand. Applies to
    everything the node reports from now on."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        if not await conn.fetchval("SELECT 1 FROM nodes WHERE node_id = $1", node_id):
            raise HTTPException(status_code=404, detail="Node not found")
    if body.source == "manual":
        await node_location.set_manual(node_id, body.lat, body.lon, body.alt)
    else:
        await node_location.use_gps(node_id)
    return {"node_id": node_id, "location_source": body.source,
            "manual_position": node_location.manual(node_id)}


@router.get("/{node_id}")
async def get_node(node_id: str):
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM nodes WHERE node_id = $1", node_id)
    if not row:
        raise HTTPException(status_code=404, detail="Node not found")
    return _decode(dict(row))


@router.get("/{node_id}/detections")
async def node_detections(node_id: str, limit: int = 100):
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT detected_at, drone_id, transport, rssi,
                   drone_lat, drone_lon, alt_baro, agl_m, agl_src, speed_h, status
            FROM detections
            WHERE node_id = $1
            ORDER BY detected_at DESC
            LIMIT $2
        """, node_id, limit)
    return [dict(r) for r in rows]
