"""
analysis/flight_history.py
==========================
Reads flights out of the detections table a page at a time, so any range can be
listed however much history there is.

Flights are ordered by when they were last heard, newest first. A page works
back through time in windows and stops once it has enough flights, so only the
newest part of the range is read. The database does the grouping; it must split
flights exactly like analysis.flights.sessionize.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from analysis import flights as F

FIRST_WINDOW = timedelta(days=1)
MAX_WINDOW = timedelta(days=32)
SLOW_WINDOW_S = 1.0      # don't widen the window past one that took this long
BUDGET_S = 8.0           # answer with what was found so far after this long

_HAS_POSITION = """
    drone_lat IS NOT NULL AND drone_lon IS NOT NULL
    AND NOT (drone_lat = 0 AND drone_lon = 0)   -- "unknown" in older rows
"""

DET_COLS = """
    detected_at AS t, node_id, rssi, drone_id,
    drone_lat AS lat, drone_lon AS lon,
    alt_geo, alt_baro, height_agl, height_type, agl_m, speed_h, heading,
    operator_id, operator_lat, operator_lon, ua_type, description,
    node_lat, node_lon, node_alt
"""


def _last(col: str) -> str:
    return f"(array_agg({col} ORDER BY t DESC) FILTER (WHERE {col} IS NOT NULL))[1] AS {col}"


_SUMMARY = f"""
    min(t) AS start, max(t) AS "end", count(*)::int AS point_count,
    array_agg(DISTINCT node_id) FILTER (WHERE node_id IS NOT NULL) AS nodes,
    {_last('ua_type')}, {_last('operator_id')}, {_last('description')},
    coalesce(bool_or(operator_lat IS NOT NULL AND operator_lon IS NOT NULL
                     AND NOT (operator_lat = 0 AND operator_lon = 0)), FALSE) AS has_operator_loc
"""

_POINT_COLS = """drone_id, detected_at AS t, node_id, ua_type, operator_id,
                 description, operator_lat, operator_lon"""


# ── Page cursor ──────────────────────────────────────────────────────────────
# The next page holds flights sorting below (last heard, id).

def encode_cursor(key: tuple[datetime, str]) -> str:
    return f"{key[0].isoformat()}|{key[1]}"


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    """Raises ValueError if it isn't one of ours."""
    t, sep, ident = cursor.partition("|")
    if not sep:
        raise ValueError("bad cursor")
    return aware(datetime.fromisoformat(t)), ident


def aware(t: datetime) -> datetime:
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


# ── Finding where a flight really starts and ends ────────────────────────────

async def _edge(conn, drone_id: str, t: datetime, gap: timedelta, back: bool) -> datetime:
    """First (back) or last detection of the flight that includes time t."""
    span = max(gap * 12, timedelta(hours=1))
    while True:
        lo, hi = (t - span, t) if back else (t, t + span)
        times = [r["t"] for r in await conn.fetch(f"""
            SELECT DISTINCT detected_at AS t FROM detections
            WHERE drone_id = $1 AND detected_at BETWEEN $2 AND $3 AND {_HAS_POSITION}
            ORDER BY t {'DESC' if back else ''}
        """, drone_id, lo, hi)]
        edge = t
        for x in times:
            if abs(x - edge) > gap:
                return edge
            edge = x
        # Nothing for a whole gap before the far side of the span: that's it.
        if abs((lo if back else hi) - edge) > gap:
            return edge
        t, span = edge, min(span * 2, timedelta(days=1))


async def _summarize_between(conn, drone_id: str, start: datetime, end: datetime) -> dict:
    row = await conn.fetchrow(f"""
        SELECT {_SUMMARY} FROM (
            SELECT {_POINT_COLS} FROM detections
            WHERE drone_id = $1 AND detected_at BETWEEN $2 AND $3 AND {_HAS_POSITION}
        ) p
    """, drone_id, start, end)
    return {**dict(row), "drone_id": drone_id}


async def _window(conn, lo, key, ceil, gap, include, exclude) -> list[tuple]:
    """Flights last heard from lo up to the cursor key: [(sort key, summary row)]."""
    args = [lo, min(key[0] + gap + timedelta(seconds=1), ceil), gap]
    where = ""
    if include is not None:
        args.append(list(include))
        where += f" AND drone_id = ANY(${len(args)}::text[])"
    if exclude:
        args.append(list(exclude))
        where += f" AND drone_id <> ALL(${len(args)}::text[])"
    rows = await conn.fetch(f"""
        WITH p AS (
            SELECT {_POINT_COLS},
                   detected_at - lag(detected_at) OVER
                       (PARTITION BY drone_id ORDER BY detected_at) > $3::interval AS brk
            FROM detections
            WHERE detected_at >= $1 AND detected_at < $2 AND {_HAS_POSITION}{where}
        ), s AS (
            SELECT *, count(*) FILTER (WHERE brk) OVER
                       (PARTITION BY drone_id ORDER BY t) AS n
            FROM p
        )
        SELECT drone_id, {_SUMMARY} FROM s GROUP BY drone_id, n
    """, *args)
    out = []
    for r in rows:
        sort_key = (r["end"], r["drone_id"])
        if sort_key >= key:
            continue                      # still going at the cursor: on an earlier page
        d = dict(r)
        # A flight that touches the edge of what was read carries on past it.
        start, end = d["start"], d["end"]
        if start - lo <= gap:
            start = await _edge(conn, d["drone_id"], start, gap, back=True)
        if ceil - end <= gap:
            end = await _edge(conn, d["drone_id"], end, gap, back=False)
        if (start, end) != (d["start"], d["end"]):
            d = await _summarize_between(conn, d["drone_id"], start, end)
        out.append((sort_key, d))
    return out


async def page(conn, *, floor: datetime | None, ceil: datetime | None,
               cursor: tuple[datetime, str] | None, limit: int, gap_s: int, min_points: int,
               node: str | None = None, include=None, exclude=None) -> dict:
    """
    Flights heard between floor and ceil (None = no limit), newest first.
    include / exclude are drone_id sets. Returns {"rows", "next", "searched_to"};
    next is None when the range is finished. rows can be short, even empty, with
    next set: that much time was searched and there is more to go.
    """
    done = {"rows": [], "next": None, "searched_to": floor}
    if include is not None and not include:
        return done
    oldest = await conn.fetchval("SELECT min(detected_at) FROM detections")
    if oldest is None:
        return done
    floor = max(floor, oldest) if floor else oldest
    now = datetime.now(timezone.utc)
    ceil = ceil or now + timedelta(days=1)     # allow for a node clock running fast
    key = min(cursor, (ceil, "")) if cursor else (ceil, "")
    gap = timedelta(seconds=gap_s)

    found: list[tuple] = []
    width, began = FIRST_WINDOW, time.monotonic()
    while key > (floor, "") and len(found) < limit:
        lo = max(min(key[0], now) - width, floor)
        t0 = time.monotonic()
        batch = await _window(conn, lo, key, ceil, gap, include, exclude)
        batch = [(k, d) for k, d in batch if d["point_count"] >= min_points
                 and (not node or node in (d["nodes"] or []))]
        found += sorted(batch, key=lambda b: b[0], reverse=True)
        key = (lo, "")
        if time.monotonic() - t0 < SLOW_WINDOW_S:
            width = min(width * 2, MAX_WINDOW)
        if time.monotonic() - began > BUDGET_S:
            break

    if len(found) > limit:
        found = found[:limit]
        key = found[-1][0]
    more = key > (floor, "")
    return {"rows": [d for _, d in found],
            "next": encode_cursor(key) if more else None,
            "searched_to": key[0] if more else floor}


async def load(conn, drone_id: str, start_epoch: int, gap_s: int) -> list[dict]:
    """Every point of the flight that starts at (or within a gap of) start_epoch."""
    gap = timedelta(seconds=gap_s)
    try:
        t = datetime.fromtimestamp(start_epoch, timezone.utc)     # ids hold whole seconds
        first = await conn.fetchval(f"""
            SELECT min(detected_at) FROM detections
            WHERE drone_id = $1 AND detected_at BETWEEN $2 AND $3 AND {_HAS_POSITION}
        """, drone_id, t, t + gap)
    except (ValueError, OverflowError, OSError):
        return []
    if first is None:
        return []
    start = await _edge(conn, drone_id, first, gap, back=True)
    end = await _edge(conn, drone_id, first, gap, back=False)
    rows = await conn.fetch(f"""
        SELECT {DET_COLS} FROM detections
        WHERE drone_id = $1 AND detected_at BETWEEN $2 AND $3 AND {_HAS_POSITION}
        ORDER BY detected_at
    """, drone_id, start, end)
    return [F.clear_unknown(dict(r)) for r in rows]


async def storage(conn) -> dict:
    """Space the detections history takes, and whether anything deletes it."""
    try:
        size = await conn.fetchval("SELECT hypertable_size('detections')")
    except Exception:                          # plain PostgreSQL, no TimescaleDB
        size = None
    if size is None:
        size = await conn.fetchval("SELECT pg_total_relation_size('detections')")
    try:
        drop_after = await conn.fetchval("""
            SELECT config->>'drop_after' FROM timescaledb_information.jobs
            WHERE proc_name = 'policy_retention' AND hypertable_name = 'detections'
        """)
    except Exception:
        drop_after = None
    oldest = await conn.fetchval("SELECT min(detected_at) FROM detections")
    per_day = None
    if oldest is not None:
        days = (datetime.now(timezone.utc) - oldest).total_seconds() / 86400
        per_day = int(size / days) if days >= 1 else None
    return {"bytes": size, "oldest": oldest.isoformat() if oldest else None,
            "bytes_per_day": per_day, "deleted_after": drop_after}
