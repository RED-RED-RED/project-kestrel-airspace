"""Paged flight history. The database tests need a scratch PostgreSQL (with or
without TimescaleDB) and are skipped without one:

    KESTREL_TEST_DB=postgresql://postgres@127.0.0.1:5432/scratch pytest tests/test_flight_history.py
"""

import os
import random
from datetime import datetime, timedelta, timezone

import asyncpg
import httpx
import pytest
from fastapi import FastAPI

from analysis import flight_history as H
from analysis import flights as F
from api.routes import flights as route
from db import database

DSN = os.environ.get("KESTREL_TEST_DB")
needs_db = pytest.mark.skipif(not DSN, reason="KESTREL_TEST_DB not set")
NOW = datetime.now(timezone.utc).replace(microsecond=0)
GAP, MIN = 300, 3


# ── No database ──────────────────────────────────────────────────────────────

def test_cursor_roundtrip_keeps_microseconds_and_odd_ids():
    key = (NOW + timedelta(microseconds=123456), "a|b@c")
    assert H.decode_cursor(H.encode_cursor(key)) == key
    for bad in ("junk", "junk|D1", "|"):
        with pytest.raises(ValueError):
            H.decode_cursor(bad)


def test_ranges():
    assert route._bounds("all", None, None) == ("all", None, None)
    name, floor, ceil = route._bounds("1y", None, None)
    assert name == "1y" and ceil is None and (NOW - floor).days in (364, 365)
    assert route._bounds("bogus", None, None)[0] == "24h"
    assert route._bounds("6h", NOW, None) == ("custom", NOW, None)
    with pytest.raises(route.HTTPException):
        route._bounds("all", NOW, NOW - timedelta(days=1))


# ── Database ─────────────────────────────────────────────────────────────────

@pytest.fixture
async def api(monkeypatch):
    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=3)
    async with pool.acquire() as c:
        for table in ("detections", "drone_tracks", "rf_contacts"):
            await c.execute(f"DROP TABLE IF EXISTS {table}")
    await database._create_schema(pool)
    monkeypatch.setattr(database, "_pool", pool)
    app = FastAPI()
    app.include_router(route.router, prefix="/f")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        c.pool = pool
        yield c
    await pool.close()


async def _add(api, drone, times, node="KN-01", lat=41.0, op=(None, None), valid=True, score=10.0):
    async with api.pool.acquire() as c:
        await c.executemany("""
            INSERT INTO detections (detected_at, node_id, transport, drone_id, drone_lat, drone_lon,
                                    operator_lat, operator_lon, ua_type)
            VALUES ($1, $2, 'bluetooth', $3, $4, $4, $5, $6, 'rotorcraft')
        """, [(t, node, drone, lat, *op) for t in times])
        await c.execute("""
            INSERT INTO drone_tracks (drone_id, has_valid_rid, threat_score)
            VALUES ($1, $2, $3) ON CONFLICT DO NOTHING
        """, drone, valid, score)


def _run(start, minutes, step=60):
    return [start + timedelta(seconds=s) for s in range(0, minutes * 60 + 1, step)]


async def _all(api, **params):
    """Every page -> (flights, number of pages)."""
    out, pages, cursor = [], 0, None
    while True:
        r = await api.get("/f", params={**params, **({"cursor": cursor} if cursor else {})})
        assert r.status_code == 200, r.text
        j = r.json()
        out += j["flights"]
        pages += 1
        cursor = j["next"]
        if not cursor:
            return out, pages
        assert pages < 500


@needs_db
@pytest.mark.parametrize("seed", range(4))
async def test_pages_match_grouping_everything_at_once(api, seed):
    rnd = random.Random(seed)
    rows = []
    for d in range(5):
        t = NOW - timedelta(days=100)
        while t < NOW - timedelta(minutes=1):
            times, nodes = [], rnd.choice([["A"], ["A", "B"]])
            for _ in range(rnd.randint(1, 60)):
                times.append(t)
                t += timedelta(seconds=rnd.choice([0, 1, 30, 299, 300]))
            times = [x for x in times if x < NOW]
            for n in nodes:
                await _add(api, f"D{d}", times, node=n)
                rows += [{"drone_id": f"D{d}", "t": x, "node_id": n} for x in times]
            t += timedelta(seconds=rnd.choice([301, 3600, 86400, 86400 * 9]))
    rows.sort(key=lambda r: (r["drone_id"], r["t"]))
    want = {}
    for s in F.sessionize(rows, GAP):
        if len(s) >= MIN:
            f = F.summarize(s)
            want[f["flight_id"]] = (f["end"], f["point_count"], f["detecting_nodes"])
    for limit in (1, 7, 1000):
        got, pages = await _all(api, range="all", limit=limit)
        assert len(got) == len(want)          # none twice
        assert {f["flight_id"]: (f["end"], f["point_count"], f["detecting_nodes"]) for f in got} == want
        assert [f["end"] for f in got] == sorted((f["end"] for f in got), reverse=True)
    for f in got[:10] + got[-10:]:
        d = (await api.get(f"/f/{f['flight_id']}")).json()
        assert (d["flight_id"], d["end"], len(d["path"])) == (f["flight_id"], f["end"], f["point_count"])


@needs_db
async def test_old_flight_lists_opens_and_exports(api):
    await _add(api, "OLD", _run(NOW - timedelta(days=400), 10), op=(41.1, -96.1))
    assert (await _all(api, range="1y"))[0] == []
    (f,), _ = await _all(api, range="all")
    assert f["has_operator_loc"] and f["ua_type"] == "rotorcraft"
    assert len((await api.get(f"/f/{f['flight_id']}")).json()["path"]) == 11
    r = await api.get(f"/f/{f['flight_id']}/export", params={"format": "gpx"})
    assert r.text.count("<trkpt") == 11
    assert (await api.get(f"/f/OLD@{int(NOW.timestamp())}")).status_code == 404
    assert (await api.get("/f/OLD@99999999999999999")).status_code == 404


@needs_db
async def test_flight_across_the_range_edge_is_whole(api):
    start = NOW - timedelta(hours=26)
    await _add(api, "LONG", _run(start, 180))                     # ends 23 h ago
    (f,), _ = await _all(api, range="24h")
    assert f["flight_id"] == F.flight_id_for("LONG", start) and f["point_count"] == 181
    # Custom range that ends, then one that starts, in the middle of it
    mid = start + timedelta(minutes=90)
    for p in ({"start": (mid - timedelta(days=1)).isoformat(), "end": mid.isoformat()},
              {"start": mid.isoformat(), "end": NOW.isoformat()},
              {"start": mid.isoformat(), "end": (mid + timedelta(minutes=20)).isoformat()}):
        (g,), _ = await _all(api, **p)
        assert (g["flight_id"], g["point_count"]) == (f["flight_id"], 181)
    assert (await _all(api, end=(start - timedelta(minutes=1)).isoformat()))[0] == []


@needs_db
async def test_filters_reach_flights_on_later_pages(api):
    for i in range(20):
        await _add(api, "COMMON", _run(NOW - timedelta(days=i, hours=2), 5))
    await _add(api, "Rare-1", _run(NOW - timedelta(days=200), 5), node="KN-02", valid=False, score=80.0)
    for p in ({"q": "rare"}, {"node": "KN-02"}, {"compliant": "no"}, {"min_threat": 70},
              {"q": "RARE", "compliant": "no", "min_threat": 40}):
        got, _ = await _all(api, range="all", limit=5, **p)
        assert [f["drone_id"] for f in got] == ["Rare-1"], p
    assert len((await _all(api, range="all", compliant="yes", limit=5))[0]) == 20
    assert (await _all(api, range="all", q="nothing"))[0] == []
    assert (await _all(api, range="all", q="rare", compliant="yes"))[0] == []


@needs_db
async def test_unknown_positions_and_stray_pings_are_not_flights(api):
    await _add(api, "ZERO", _run(NOW - timedelta(hours=1), 5), lat=0.0)
    await _add(api, "PING", _run(NOW - timedelta(hours=1), 1))
    assert (await _all(api, range="all"))[0] == []


@needs_db
async def test_empty_database(api):
    r = (await api.get("/f", params={"range": "all"})).json()
    assert r["flights"] == [] and r["next"] is None
    s = (await api.get("/f/storage")).json()
    assert s["oldest"] is None and s["bytes_per_day"] is None and s["bytes"] >= 0


@needs_db
async def test_storage(api):
    await _add(api, "OLD", _run(NOW - timedelta(days=50), 10))
    s = (await api.get("/f/storage")).json()
    assert s["bytes"] > 0 and s["bytes_per_day"] > 0 and s["disk_free_bytes"] > 0
    assert s["oldest"] == (NOW - timedelta(days=50)).isoformat()
    assert s["deleted_after"] is None
    async with api.pool.acquire() as c:
        try:
            await c.execute("SELECT add_retention_policy('detections', INTERVAL '30 days')")
        except asyncpg.UndefinedFunctionError:
            return
    assert (await api.get("/f/storage")).json()["deleted_after"] == "30 days"


@needs_db
async def test_rf_contact_pages(api):
    async with api.pool.acquire() as c:
        await c.executemany("""
            INSERT INTO rf_contacts (contact_id, first_seen, last_seen, signal_type, band, correlated)
            VALUES ($1, $2, $2, 'elrs', '915', FALSE)
        """, [(f"c{i}", NOW - timedelta(days=i // 2)) for i in range(25)])   # ties in pairs
    seen, cursor = [], None
    while True:
        j = (await api.get("/f/rf-contacts", params={
            "range": "all", "limit": 5, **({"cursor": cursor} if cursor else {})})).json()
        seen += [x["contact_id"] for x in j["contacts"]]
        cursor = j["next"]
        if not cursor:
            break
    assert len(seen) == 25 and len(set(seen)) == 25
    assert (await api.get("/f/rf-contacts", params={"cursor": "junk"})).status_code == 400
