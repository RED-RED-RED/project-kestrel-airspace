"""Messages that arrive late, out of order, or from a node with a wrong clock."""

import time
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from analysis.trilateration import NodeObservation, TrilaterationEngine
from core.aircraft_store import aircraft_store
from core.config import Settings
from models.schemas import DetectionEvent
from mqtt.alert_engine import AlertEngine
from mqtt.subscriber import MQTTSubscriber, _observed_at, _superseded

POS = {"lat": 40.0, "lon": -100.0, "alt": 300.0}


def detection(**kw):
    return {"node_id": "KN-01", "transport": "wifi_beacon", "band": "2.4", "rssi": -60,
            "node_position": POS, "ts": time.time(),
            "drone": {"id": "D1", "lat": 40.001, "lon": -100.0, "speed_h": 200.0}, **kw}


def rf(**kw):
    return {"node_id": "KN-01", "node_position": POS, "ts": time.time(),
            "signal": {"signal_type": "elrs_2g", "band": "2g4", "center_freq_hz": 2440000000,
                       "rssi": -55.0, "confidence": 0.9}, **kw}


@pytest.fixture
def sub():
    """Subscriber with a recording DB connection; set conn.fetchval for last_seen."""
    conn = AsyncMock()
    conn.fetchval.return_value = None
    conn.fetch.return_value = []
    conn.fetchrow.return_value = {
        "contact_id": "c", "signal_type": "elrs_2g", "band": "2g4", "best_rssi": -55.0,
        "last_rssi": -55.0, "detecting_nodes": ["KN-01"], "detection_count": 1,
        "correlated": False}

    @asynccontextmanager
    async def ctx():
        yield conn

    conn.transaction = MagicMock(side_effect=ctx)
    pool = MagicMock(acquire=ctx)
    with patch("mqtt.subscriber.AlertEngine", return_value=AsyncMock()), \
         patch("mqtt.subscriber.AnalysisPipeline", return_value=AsyncMock()), \
         patch("mqtt.subscriber.WSBroadcaster", return_value=AsyncMock()), \
         patch("mqtt.subscriber.get_pool", new=AsyncMock(return_value=pool)):
        s = MQTTSubscriber(Settings())
        s.conn = conn
        yield s


def sql(sub):
    return " ".join(c.args[0] for c in sub.conn.execute.await_args_list)


# ── When was it observed? ────────────────────────────────────────────────────

def test_queue_time_wins_over_the_node_clock():
    assert _observed_at({"ts": 5.0, "queued_s": 30.0}, now=1000.0) == 970.0
    assert _observed_at({"ts": 9999.0, "queued_s": 0.0}, now=1000.0) == 1000.0


def test_older_nodes_use_their_timestamp_but_never_the_future():
    assert _observed_at({"ts": 990.0}, now=1000.0) == 990.0
    assert _observed_at({"ts": 9999.0}, now=1000.0) == 1000.0


def test_superseded():
    now = time.time()
    assert _superseded(now - 10, now)
    assert not _superseded(now, now - 10)
    assert not _superseded(now, now)
    assert not _superseded(now, None)
    assert not _superseded(now, now + 86400)        # stored by a bad clock: heal


# ── Detections ───────────────────────────────────────────────────────────────

async def test_live_detection_updates_everything(sub):
    await sub._dispatch("kestrel/KN-01/detection", detection(ts=1.0, queued_s=0.1))
    assert "INSERT INTO detections" in sql(sub) and "INSERT INTO drone_tracks" in sql(sub)
    assert sub.alert_engine.evaluate.await_args.kwargs["late_s"] is None
    sub.pipeline.process.assert_awaited_once()
    sub.broadcaster.broadcast_detection.assert_awaited_once()


async def test_older_detection_keeps_the_current_track(sub):
    sub.conn.fetchval.return_value = time.time()
    await sub._dispatch("kestrel/KN-01/detection", detection(queued_s=20))
    assert "INSERT INTO detections" in sql(sub)         # history is still stored
    assert "INSERT INTO drone_tracks" not in sql(sub)
    assert "detection_count + 1" in sql(sub)


async def test_late_detection_is_history_only(sub):
    await sub._dispatch("kestrel/KN-01/detection", detection(queued_s=600))
    assert "INSERT INTO detections" in sql(sub)
    assert sub.alert_engine.evaluate.await_args.kwargs["late_s"] == pytest.approx(600, abs=2)
    sub.pipeline.process.assert_not_awaited()
    sub.broadcaster.broadcast_detection.assert_not_awaited()
    assert sub.get_detection_rate() == 0.0


async def test_band_is_stored(sub):
    await sub._dispatch("kestrel/KN-01/detection", detection(queued_s=0))
    insert = next(c for c in sub.conn.execute.await_args_list
                  if "INSERT INTO detections" in c.args[0])
    assert "band" in insert.args[0] and insert.args[-1] == "2.4"


async def _alerts(count=5, prev_ago=None, **kw):
    engine = AlertEngine(Settings())
    engine._emit = AsyncMock()
    conn = AsyncMock()
    conn.fetchrow.return_value = {"detection_count": count}

    @asynccontextmanager
    async def ctx():
        yield conn

    event = DetectionEvent(**detection(ts=time.time() - (kw.get("late_s") or 0)))
    prev = event.ts - prev_ago if prev_ago else None
    with patch("mqtt.alert_engine.get_pool",
               new=AsyncMock(return_value=MagicMock(acquire=ctx))):
        await engine.evaluate(event, prev_seen=prev, **kw)
    return {c.args[0]["category"]: c.args[0] for c in engine._emit.await_args_list}


async def test_late_detection_raises_no_alert_about_the_moment():
    assert "speed" in await _alerts()                   # 200 m/s, live
    assert await _alerts(late_s=600.0, prev_ago=5) == {}


async def test_new_and_returning_drones_are_still_reported_late():
    """Otherwise a drone first heard during an outage would never be announced."""
    new = await _alerts(count=1, late_s=600.0)
    assert set(new) == {"new_drone"}
    assert "Reported late: this was 10 min ago" in new["new_drone"]["description"]
    back = await _alerts(late_s=600.0, prev_ago=7200)
    assert set(back) == {"returning_drone"}
    assert "Reported late" in back["returning_drone"]["description"]


def test_older_observation_does_not_replace_a_newer_one_in_mlat():
    eng, now = TrilaterationEngine(), time.time()
    for ts, rssi in ((now, -50), (now - 5, -90)):
        eng.update("D1", 40.0, -100.0, NodeObservation("KN-01", 40.0, -100.0, 0.0, rssi, ts))
    assert eng._obs["D1"]["KN-01"].rssi == -50


# ── Heartbeats, aircraft, RF ─────────────────────────────────────────────────

async def test_late_heartbeat_is_history_only(sub):
    hb = {"node_id": "KN-01", "status": "online", "ts": 1.0, "queued_s": 300,
          "gps": {"fix": True}, "system": {}}
    await sub._dispatch("kestrel/KN-01/heartbeat", hb)
    assert "INSERT INTO node_health" in sql(sub)
    assert "nodes.last_seen <= to_timestamp($2)" in sql(sub)
    sub.alert_engine.evaluate_heartbeat.assert_not_awaited()
    sub.broadcaster.broadcast_node_update.assert_not_awaited()


async def test_late_aircraft_are_ignored_and_delay_adds_to_their_age(sub):
    aircraft_store.clear()
    msg = {"node_id": "KN-01", "node_position": POS, "ts": 1.0,
           "aircraft": [{"icao": "a1", "lat": 40.0, "lon": -100.0, "seen": 1.0, "seen_pos": 2.0}]}
    await sub._dispatch("kestrel/KN-01/aircraft", {**msg, "queued_s": 300})
    assert aircraft_store.current() == []
    sub.alert_engine.evaluate_aircraft.assert_not_awaited()
    await sub._dispatch("kestrel/KN-01/aircraft", {**msg, "queued_s": 10})
    (ac,) = aircraft_store.current()
    assert (ac["seen"], ac["seen_pos"]) == (11.0, 12.0)
    aircraft_store.clear()


async def test_older_rf_detection_keeps_the_current_contact(sub):
    sub.conn.fetchval.return_value = time.time()
    await sub._dispatch("kestrel/KN-01/rf_detection", rf(queued_s=20))
    sub.conn.fetchrow.assert_not_awaited()
    assert "detection_count + 1" in sql(sub)
    sub.alert_engine.evaluate_rf.assert_not_awaited()


async def test_late_rf_detection_raises_no_alert(sub):
    await sub._dispatch("kestrel/KN-01/rf_detection", rf(queued_s=600))
    sub.conn.fetchrow.assert_awaited_once()             # contact is recorded
    sub.alert_engine.evaluate_rf.assert_not_awaited()
    sub.broadcaster.broadcast_rf_detection.assert_not_awaited()


async def test_rf_correlation_uses_the_time_of_the_event(sub):
    await sub._dispatch("kestrel/KN-01/rf_detection", rf(queued_s=600))
    assert sub.conn.fetch.await_args.args[2] == pytest.approx(time.time() - 600, abs=2)
