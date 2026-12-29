"""Returning-drone alert, and pushes / repeat limit for the analysis alerts."""

import time
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from analysis.pipeline import AnalysisPipeline
from core import drone_registry
from core import runtime_settings as rt
from core.config import Settings
from models.schemas import DetectionEvent, DroneData, NodePosition
from mqtt.alert_engine import AlertEngine, _duration
from mqtt.notifier import PushoverNotifier
from mqtt.subscriber import MQTTSubscriber

NOW = time.time()


@pytest.fixture(autouse=True)
def _clean():
    rt._overrides.clear()
    drone_registry._cache.clear()
    yield
    rt._overrides.clear()
    drone_registry._cache.clear()


def make_event(ts=NOW, node_id="KN-01"):
    return DetectionEvent(
        node_id=node_id, transport="wifi_beacon", rssi=-60,
        node_position=NodePosition(lat=40.0, lon=-100.0, alt=300.0),
        drone=DroneData(id="D1", id_type="serial_number", lat=40.001, lon=-100.0,
                        height_agl=10.0, speed_h=3.0, operator_id="OP-1"),
        ts=ts,
    )


def make_pool(fetchval=None, detection_count=5):
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={"detection_count": detection_count})
    conn.fetchval = AsyncMock(return_value=fetchval)

    @asynccontextmanager
    async def ctx():
        yield conn

    conn.transaction = MagicMock(side_effect=ctx)
    pool = MagicMock()
    pool.acquire = ctx
    return pool, conn


@pytest.fixture
def engine():
    e = AlertEngine(Settings())
    e._emit = AsyncMock()
    pool, _ = make_pool()
    with patch("mqtt.alert_engine.get_pool", new=AsyncMock(return_value=pool)):
        yield e


def emitted(engine):
    return [c.args[0] for c in engine._emit.await_args_list
            if c.args[0]["category"] == "returning_drone"]


# ── Returning drone ──────────────────────────────────────────────────────────

async def test_alerts_after_gap(engine):
    await engine.evaluate(make_event(), prev_seen=NOW - 3 * 3600)
    (a,) = emitted(engine)
    assert a["level"] == "medium"
    assert a["drone_id"] == "D1"
    assert "3 h" in a["description"]


@pytest.mark.parametrize("gap,count", [(899, 0), (900, 1)])
async def test_default_threshold(engine, gap, count):
    await engine.evaluate(make_event(), prev_seen=NOW - gap)
    assert len(emitted(engine)) == count


async def test_never_seen_drone_is_not_returning(engine):
    await engine.evaluate(make_event(), prev_seen=None)
    assert emitted(engine) == []


async def test_once_per_return(engine):
    await engine.evaluate(make_event(NOW), prev_seen=NOW - 3600)
    for i in range(1, 200, 20):
        await engine.evaluate(make_event(NOW + i, node_id="KN-02"), prev_seen=NOW + i - 20)
    assert len(emitted(engine)) == 1


async def test_late_queued_detection_does_not_fake_a_return(engine):
    """A reconnecting node's old detections move last_seen back in the DB."""
    await engine.evaluate(make_event(NOW), prev_seen=NOW - 5)
    await engine.evaluate(make_event(NOW - 1800, node_id="KN-02"), prev_seen=NOW)
    await engine.evaluate(make_event(NOW + 1), prev_seen=NOW - 1800)
    assert emitted(engine) == []


async def test_can_be_switched_off(engine):
    rt._overrides["alert_returning_drone_enabled"] = False
    await engine.evaluate(make_event(), prev_seen=NOW - 3600)
    assert emitted(engine) == []


async def test_gap_is_live_editable(engine):
    rt._overrides["alert_returning_drone_after_s"] = 7200
    await engine.evaluate(make_event(), prev_seen=NOW - 3600)
    assert emitted(engine) == []


def test_settings_exposed_and_bounded():
    keys = {e["key"] for e in rt.snapshot()["editable"]}
    assert {"alert_returning_drone_enabled", "alert_returning_drone_after_s"} <= keys
    assert rt._coerce("alert_returning_drone_after_s", "5") == 60


@pytest.mark.parametrize("s,text", [
    (60, "1 min"), (1200, "20 min"), (3600, "1 h"), (11100, "3 h 5 min"),
    (86400, "1 d"), (187200, "2 d 4 h"),
])
def test_duration(s, text):
    assert _duration(s) == text


async def test_subscriber_reads_last_seen_before_upsert():
    with patch("mqtt.subscriber.AlertEngine"), patch("mqtt.subscriber.AnalysisPipeline"), \
         patch("mqtt.subscriber.WSBroadcaster"):
        s = MQTTSubscriber(Settings())
    s.alert_engine.evaluate = AsyncMock()
    s.pipeline.process = AsyncMock()
    s.broadcaster.broadcast_detection = AsyncMock()
    pool, conn = make_pool(fetchval=123.0)
    with patch("mqtt.subscriber.get_pool", new=AsyncMock(return_value=pool)):
        await s._handle_detection(make_event().model_dump())
    assert s.alert_engine.evaluate.await_args.kwargs["prev_seen"] == 123.0
    calls = [(c[0], c.args[0]) for c in conn.mock_calls if c[0] in ("fetchval", "execute")]
    read = next(i for i, c in enumerate(calls) if c[0] == "fetchval")
    upsert = next(i for i, c in enumerate(calls) if "INSERT INTO drone_tracks" in c[1])
    assert read < upsert


# ── Threat score / position mismatch ─────────────────────────────────────────

@pytest.fixture
def push():
    n = PushoverNotifier(Settings(pushover_enabled=True, pushover_token="t", pushover_user="u"))
    n._send = AsyncMock(return_value=True)
    sent = []
    n.fire = sent.append
    with patch("mqtt.notifier.notifier", n), patch("mqtt.ws_broadcaster.WSBroadcaster") as ws:
        ws.return_value.broadcast_alert = AsyncMock()
        yield n, sent


def alert_conn():
    async def fetchrow(_sql, level, category, drone_id, node_id, title, desc, lat, lon):
        return dict(id=1, level=level, category=category, drone_id=drone_id,
                    node_id=node_id, title=title, description=desc, lat=lat, lon=lon)
    return MagicMock(fetchrow=AsyncMock(side_effect=fetchrow))


def mismatch():
    return MagicMock(mismatch_m=400.0, spoof_confidence=0.9, broadcast_lat=40.0,
                     broadcast_lon=-100.0, est_lat=40.01, est_lon=-100.0, quality="ok")


def threat(score=10):
    from analysis.threat_scoring import ThreatFactors
    t = ThreatFactors()
    t.score = score
    return t


async def test_threat_score_pushes(push):
    n, sent = push
    await AnalysisPipeline(Settings())._maybe_alert(alert_conn(), "D1", threat(80), None, True)
    assert [await c for c in sent] == [True]
    assert n._send.await_args.args[2] == 1          # high -> loud


async def test_position_mismatch_pushes_and_is_limited(push):
    _, sent = push
    p, conn = AnalysisPipeline(Settings()), alert_conn()
    with patch("analysis.pipeline.time.time") as clock:
        for t in (1000, 1001, 1059):
            clock.return_value = t
            await p._maybe_alert(conn, "D1", threat(), mismatch(), False)
        assert conn.fetchrow.await_count == 1
        await p._maybe_alert(conn, "D2", threat(), mismatch(), False)   # other drones unaffected
        assert conn.fetchrow.await_count == 2
        clock.return_value = 1061
        await p._maybe_alert(conn, "D1", threat(), mismatch(), False)
        assert conn.fetchrow.await_count == 3
    assert [await c for c in sent] == [True, True, False]   # third is inside the push cooldown


async def test_authorized_drone_does_not_push(push):
    _, sent = push
    drone_registry.set_cached("D1", "authorized")
    await AnalysisPipeline(Settings())._maybe_alert(alert_conn(), "D1", threat(80), None, True)
    assert [await c for c in sent] == [False]
