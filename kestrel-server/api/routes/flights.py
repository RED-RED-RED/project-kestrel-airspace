"""
api/routes/flights.py
====================
Flight history: detections grouped into sorties (see analysis/flights.py), with
per-flight detail, replay data, and KML/GPX/CSV export. RF-only (no-RID)
contacts have no path and are served separately for their own list.

Both lists come in pages: pass a response's `next` back as `cursor`, with the
same filters, to get the older part. `next` is null at the end of the range.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import psutil
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response

from core.config import get_settings
from db.database import get_pool
from analysis import flight_history as H
from analysis import flights as F
from analysis import rid_identity

log = logging.getLogger("flights-route")
router = APIRouter()
settings = get_settings()

_RANGES = {"1h": timedelta(hours=1), "6h": timedelta(hours=6), "24h": timedelta(hours=24),
           "7d": timedelta(days=7), "30d": timedelta(days=30), "90d": timedelta(days=90),
           "1y": timedelta(days=365), "all": None}


def _bounds(range_: str, start: datetime | None, end: datetime | None):
    """-> (range name, floor, ceil). start / end win over range; None = no limit."""
    if start or end:
        start, end = start and H.aware(start), end and H.aware(end)
        if start and end and start >= end:
            raise HTTPException(400, "start must be before end")
        return "custom", start, end
    name = range_ if range_ in _RANGES else "24h"
    span = _RANGES[name]
    return name, (datetime.now(timezone.utc) - span if span else None), None


def _cursor(cursor: str | None):
    if not cursor:
        return None
    try:
        return H.decode_cursor(cursor)
    except ValueError:
        raise HTTPException(400, "bad cursor")


async def _threat_map(conn, drone_ids: set[str]) -> dict:
    if not drone_ids:
        return {}
    rows = await conn.fetch("""
        SELECT drone_id, has_valid_rid, threat_score, threat_level, id_type
        FROM drone_tracks WHERE drone_id = ANY($1::text[])
    """, list(drone_ids))
    out = {}
    for r in rows:
        d = dict(r)
        # Resolve make/model from the serial against the CURRENT reference, so
        # historical flights re-match after a reference rebuild rather than
        # being stuck with whatever was stored when the drone was last seen.
        ident = rid_identity.enrich(d.get("id_type"), d["drone_id"])
        d["make"] = ident["make"]
        d["model"] = ident["model"]
        d["id_source"] = ident["id_source"]
        out[d["drone_id"]] = d
    return out


async def _drone_filter(conn, compliant: str, min_threat: float | None, search: str):
    """The filters that depend on the drone, not the flight, as drone_id sets
    -> (include or None for any, exclude)."""
    needle = search.strip().lower()
    if compliant not in ("yes", "no") and not min_threat and not needle:
        return None, set()
    include, valid = set(), set()
    for r in await conn.fetch(
            "SELECT drone_id, has_valid_rid, threat_score, id_type FROM drone_tracks"):
        if r["has_valid_rid"]:
            valid.add(r["drone_id"])
        if min_threat and (r["threat_score"] or 0) < min_threat:
            continue
        if needle:
            ident = rid_identity.enrich(r["id_type"], r["drone_id"])
            text = " ".join(x for x in (ident["make"], ident["model"], r["drone_id"]) if x)
            if needle not in text.lower():
                continue
        include.add(r["drone_id"])
    if compliant == "yes":
        return include & valid, set()
    exclude = valid if compliant == "no" else set()
    return (include - exclude, set()) if min_threat or needle else (None, exclude)


@router.get("")
async def list_flights(
    range: str = Query("24h"),              # a _RANGES key
    start: datetime | None = Query(None),   # custom range, instead of `range`
    end: datetime | None = Query(None),
    compliant: str = Query("all"),          # all | yes | no  (valid RID or not)
    node: str | None = Query(None),
    min_threat: float | None = Query(None),
    q: str = Query(""),                     # make / model / serial contains
    cursor: str | None = Query(None),
    limit: int = Query(200, ge=1, le=1000),
):
    name, floor, ceil = _bounds(range, start, end)
    after = _cursor(cursor)
    pool = await get_pool()
    async with pool.acquire() as conn:
        include, exclude = await _drone_filter(conn, compliant, min_threat, q)
        res = await H.page(conn, floor=floor, ceil=ceil, cursor=after, limit=limit,
                           gap_s=settings.flight_gap_s, min_points=settings.flight_min_points,
                           node=node, include=include, exclude=exclude)
        tmap = await _threat_map(conn, {d["drone_id"] for d in res["rows"]})
    out = [F.summary(d, tmap.get(d["drone_id"])) for d in res["rows"]]
    return {"range": name, "count": len(out), "flights": out, "next": res["next"],
            "searched_to": res["searched_to"].isoformat() if res["searched_to"] else None}


@router.get("/storage")
async def flight_storage():
    """Space the detection history takes. Nothing in KESTREL deletes it."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        out = await H.storage(conn)
    try:
        out["disk_free_bytes"] = psutil.disk_usage("/").free
    except OSError:
        out["disk_free_bytes"] = None
    return out


async def _load_flight(flight_id: str):
    drone_id, start = F.parse_flight_id(flight_id)
    if start is None:
        raise HTTPException(400, "bad flight id")
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await H.load(conn, drone_id, start, settings.flight_gap_s)
        tmap = await _threat_map(conn, {drone_id})
    if not rows:
        raise HTTPException(404, "flight not found")
    return F.detail(rows, tmap.get(drone_id))


@router.get("/rf-contacts")
async def rf_contact_history(
    range: str = Query("24h"),
    start: datetime | None = Query(None),
    end: datetime | None = Query(None),
    dark_only: bool = Query(True),
    cursor: str | None = Query(None),
    limit: int = Query(200, ge=1, le=1000),
):
    """No-RID / RF-only contacts over the range (no flight path — point only)."""
    name, floor, ceil = _bounds(range, start, end)
    after = _cursor(cursor)
    pool = await get_pool()
    async with pool.acquire() as conn:
        try:
            rows = await conn.fetch("""
                SELECT contact_id, first_seen, last_seen, signal_type, band,
                       center_freq_hz, best_rssi, last_rssi, confidence,
                       detecting_nodes, active_nodes, detection_count, correlated,
                       est_lat, est_lon, est_radius_m, threat_score, threat_level
                FROM rf_contacts
                WHERE ($1::bool IS FALSE OR correlated = FALSE)
                  AND ($2::timestamptz IS NULL OR last_seen >= $2)
                  AND ($3::timestamptz IS NULL OR first_seen < $3)
                  AND ($4::timestamptz IS NULL OR (last_seen, contact_id) < ($4, $5::text))
                ORDER BY last_seen DESC, contact_id DESC
                LIMIT $6
            """, dark_only, floor, ceil, *(after or (None, None)), limit + 1)
        except Exception as e:
            # rf_contacts may not exist yet on a fresh DB; degrade to empty.
            log.debug(f"rf-contacts history query failed: {e}")
            rows = []
    more, rows = len(rows) > limit, rows[:limit]
    def ser(r):
        d = dict(r)
        for k in ("first_seen", "last_seen"):
            if d.get(k) is not None:
                d[k] = d[k].isoformat()
        return d
    return {"range": name, "count": len(rows), "contacts": [ser(r) for r in rows],
            "next": H.encode_cursor((rows[-1]["last_seen"], rows[-1]["contact_id"])) if more else None}


@router.get("/{flight_id}")
async def flight_detail(flight_id: str):
    return await _load_flight(flight_id)


@router.get("/{flight_id}/export")
async def flight_export(flight_id: str, format: str = Query("gpx")):
    d = await _load_flight(flight_id)
    fmt = format.lower()
    safe = flight_id.replace("/", "_").replace("@", "_")
    if fmt == "csv":
        return Response(F.to_csv(d), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{safe}.csv"'})
    if fmt == "kml":
        return Response(F.to_kml(d), media_type="application/vnd.google-earth.kml+xml",
                        headers={"Content-Disposition": f'attachment; filename="{safe}.kml"'})
    if fmt == "gpx":
        return Response(F.to_gpx(d), media_type="application/gpx+xml",
                        headers={"Content-Disposition": f'attachment; filename="{safe}.gpx"'})
    raise HTTPException(400, "format must be gpx, kml or csv")
