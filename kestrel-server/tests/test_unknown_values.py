"""Unknown is None, zero is a reading. Includes what older nodes send."""

import time

import pytest

from analysis import flights
from analysis.pipeline import AnalysisPipeline
from analysis.threat_scoring import ThreatScorer
from analysis.trilateration import NodeObservation, TrilaterationEngine
from core.aircraft_store import AircraftStore
from core.config import Settings
from models.schemas import AircraftReport, DetectionEvent, NodeHeartbeat, RFDetectionEvent
from test_late_messages import sub, sql        # noqa: F401  (sub is a fixture)
from test_low_aircraft import NODE, NODE_FT, _ac, _engine

POS = {"lat": 40.0, "lon": -100.0, "alt": 300.0}
NO_POS = {"lat": 0.0, "lon": 0.0, "alt": 0.0}
OLD_ID_ONLY = {"id": "D1", "ua_type": "", "status": "undeclared", "lat": 0.0, "lon": 0.0,
               "alt_baro": 0.0, "alt_geo": 0.0, "height_agl": 0.0, "speed_h": 0.0,
               "speed_v": 0.0, "heading": 0.0, "operator_id": "", "operator_lat": 0.0,
               "operator_lon": 0.0, "description": ""}


def event(drone, v=2, pos=POS, rssi=-60, **kw):
    return DetectionEvent(v=v, node_id="KN-01", transport="bluetooth", rssi=rssi,
                          node_position=pos, drone={"id": "D1", **drone}, ts=time.time(), **kw)


# ── Reading payloads ─────────────────────────────────────────────────────────

def test_older_node_id_only_message_is_all_unknown():
    d = event(OLD_ID_ONLY, v=1).drone
    assert not d.has_location
    assert (d.lat, d.height_agl, d.speed_h, d.heading, d.operator_lat) == (None,) * 5
    assert (d.ua_type, d.operator_id, d.description) == (None, None, None)


def test_older_node_with_a_position_keeps_speed_and_heading_zero():
    d = event({**OLD_ID_ONLY, "lat": 40.0, "lon": -100.0, "alt_geo": 320.0}, v=1).drone
    assert (d.lat, d.speed_h, d.heading, d.height_agl) == (40.0, 0.0, 0.0, None)


def test_current_node_zeros_are_readings():
    d = event({"lat": 0.0, "lon": -100.0, "height_agl": 0.0, "alt_geo": 0.0, "speed_h": 0.0}).drone
    assert (d.lat, d.height_agl, d.alt_geo, d.speed_h) == (0.0, 0.0, 0.0, 0.0)


@pytest.mark.parametrize("v", [1, 2])
def test_zero_zero_is_no_position_from_any_node(v):
    e = event({"lat": 0.0, "lon": 0.0, "operator_lat": 0.0, "operator_lon": 0.0}, v=v, pos=NO_POS)
    assert (e.drone.lat, e.drone.operator_lon, e.node_position.lat) == (None, None, None)
    assert e.node_position.alt == (None if v == 1 else 0.0)


def test_node_position_is_treated_the_same_everywhere():
    base = {"node_id": "KN-01", "node_position": NO_POS, "ts": 1.0}
    rf = RFDetectionEvent(**base, signal={"signal_type": "elrs_2g", "band": "2g4", "rssi": -50,
                                          "center_freq_hz": 2.44e9, "confidence": 0.9})
    hb = NodeHeartbeat(node_id="KN-01", status="online", ts=1.0, system={}, gps={**NO_POS, "fix": False})
    assert (rf.node_position.lat, rf.node_position.alt) == (None, None)
    assert AircraftReport(**base).node_position.lat is None
    assert (hb.gps["lat"], hb.gps["alt"]) == (None, None)


# ── Analysis ─────────────────────────────────────────────────────────────────

def _observe(engine, lat, lon, nodes=("A", "B", "C")):
    spots = {"A": (40.0, -100.0), "B": (40.01, -100.0), "C": (40.0, -100.01)}
    for n in nodes:
        r = engine.update("D1", lat, lon, NodeObservation(
            node_id=n, node_lat=spots[n][0], node_lon=spots[n][1], node_alt=0.0,
            rssi=-70, ts=time.time()))
    return r


def test_mlat_without_a_broadcast_position_is_not_a_mismatch():
    r = _observe(TrilaterationEngine(), None, None)
    assert r is not None and r.est_lat is not None
    assert (r.mismatch_m, r.spoof_confidence) == (None, None)
    f = ThreatScorer().score({"drone_id": "D1", "operator_id": "OP-12345"}, r)
    assert f.position_mismatch == 0.0
    r = _observe(TrilaterationEngine(), 40.5, -100.5)
    assert r.mismatch_m > 250 and r.spoof_confidence > 0.6


@pytest.mark.parametrize("kw", [{"rssi": None}, {"rssi": 0}, {"pos": NO_POS}])
async def test_no_ranging_without_signal_strength_or_node_position(sub, kw):
    p = AnalysisPipeline(Settings())
    calls = []
    p._trilat.update = lambda **k: calls.append(k)
    sub.conn.fetchrow.return_value = {"drone_id": "D1", "threat_score": None, "pos_at": None, "survey_complete": False,
                                      "detecting_nodes": ["KN-01"], "operator_id": "OP-12345"}
    await p.process(event({"lat": 40.0, "lon": -100.0}, **kw), sub.conn)
    assert calls == []
    await p.process(event({"lat": 40.0, "lon": -100.0}), sub.conn)
    assert len(calls) == 1


def test_old_history_rows():
    row = {"height_agl": 0.0, "alt_geo": 360.0, "node_alt": 300.0}
    assert flights._agl(row) == 60.0
    assert flights._agl({"height_agl": 0.0, "alt_geo": 0.0, "node_alt": 0.0}) is None
    r = flights.clear_unknown({"operator_lat": 0.0, "operator_lon": 0.0,
                               "node_lat": 40.0, "node_lon": -100.0})
    assert (r["operator_lat"], r["node_lat"]) == (None, 40.0)


# ── Aircraft ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("node,ac,alerts", [
    ({}, {}, 1),
    ({"lat": None, "lon": None}, {}, 0),
    ({"alt_m": None}, {}, 0),
    ({}, {"seen": 0.2, "seen_pos": 45.0}, 0),
    ({}, {"seen": 45.0}, 0),                      # node on older code
    ({}, {"seen": 0.2, "seen_pos": 5.0}, 1),
])
async def test_low_aircraft_needs_a_node_position_and_a_recent_one(node, ac, alerts):
    eng, emitted = _engine()
    n = {**NODE, **node}
    await eng.evaluate_aircraft(n["node_id"], n["lat"], n["lon"], n["alt_m"],
                                [_ac(alt_geom=NODE_FT + 200, **ac)])
    assert len(emitted) == alerts


def test_aircraft_expires_by_position_age(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("core.aircraft_store.time.time", lambda: now[0])
    s = AircraftStore(ttl_s=60)
    s.update("KN-01", [{"icao": "a", "lat": 40.0, "lon": -100.0, "seen": 0.1, "seen_pos": 25.0},
                       {"icao": "b", "lat": 40.0, "lon": -100.0, "seen": 0.1, "seen_pos": 1.0}])
    now[0] += 40
    assert [a["icao"] for a in s.current()] == ["b"]


# ── RF correlation without positions ─────────────────────────────────────────

@pytest.mark.parametrize("track,node_pos,match", [
    ({"lat": None, "lon": None, "last_node_id": "KN-01"}, POS, True),      # same node hears both
    ({"lat": None, "lon": None, "last_node_id": "KN-02"}, POS, False),
    ({"lat": 40.0, "lon": -100.0, "last_node_id": "KN-01"}, NO_POS, True),
    ({"lat": 41.0, "lon": -100.0, "last_node_id": "KN-01"}, POS, False),   # known to be far away
])
async def test_rf_correlation(sub, track, node_pos, match):
    sub.conn.fetch.return_value = [{"drone_id": "D1", **track}]
    e = RFDetectionEvent(v=2, node_id="KN-01", node_position=node_pos, ts=time.time(),
                         signal={"signal_type": "elrs_2g", "band": "2g4", "rssi": -50,
                                 "center_freq_hz": 2.44e9, "confidence": 0.9})
    correlated, _ = await sub._correlate_rf(sub.conn, e)
    assert correlated is match
