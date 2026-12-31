"""First-ever detections reach the phone, and pushes name the drone."""

import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from analysis import rid_identity
from analysis.pipeline import AnalysisPipeline
from core import drone_registry
from core.config import Settings
from models.schemas import DetectionEvent, DroneData, NodePosition
from mqtt.alert_engine import AlertEngine
from mqtt.notifier import PushoverNotifier

SERIAL = "1581F8HGX265700A1Q0L"
ALERT_COLS = ("level", "category", "drone_id", "node_id", "title", "description", "lat", "lon", "ref_id")


@pytest.fixture(autouse=True)
def _known_model():
    index = rid_identity.PrefixIndex()
    index.add("1581", "DJI")
    index.add("1581F8HG", "DJI", "Matrice 4TD")
    drone_registry._cache.clear()
    with patch.object(rid_identity, "_index", index):
        yield
    drone_registry._cache.clear()


@pytest.fixture
def push():
    n = PushoverNotifier(Settings(pushover_enabled=True, pushover_token="t", pushover_user="u"))
    n._send = AsyncMock(return_value=True)
    pending = []
    n.fire = pending.append
    n.results = lambda: _drain(pending)
    with patch("mqtt.notifier.notifier", n), patch("mqtt.alert_engine.notifier", n), \
         patch("mqtt.ws_broadcaster.WSBroadcaster") as ws:
        ws.return_value.broadcast_alert = AsyncMock()
        yield n


async def _drain(pending):
    return [await c for c in pending]


def make_conn(track):
    """Answers like the real tables: an INSERT returns only alerts columns."""
    async def fetchrow(sql, *args):
        if "INSERT INTO alerts" in sql:
            return {"id": 1, "created_at": None, "acknowledged": False, **dict(zip(ALERT_COLS, args))}
        return track if "drone_tracks" in sql else None
    return MagicMock(fetchrow=AsyncMock(side_effect=fetchrow), execute=AsyncMock())


def make_event(drone_id=SERIAL, **drone):
    base = dict(id=drone_id, id_type="serial_number", lat=40.001, lon=-100.0,
                height_agl=10.0, speed_h=3.0, operator_id="OP-1")
    return DetectionEvent(
        node_id="KN-02", transport="wifi_beacon", rssi=-60, ts=time.time(),
        node_position=NodePosition(lat=40.0, lon=-100.0, alt=300.0),
        drone=DroneData(**{**base, **drone}))


async def evaluate(event, count=1, **kw):
    conn = make_conn({"detection_count": count})

    @asynccontextmanager
    async def ctx():
        yield conn

    engine = AlertEngine(Settings())
    engine.broadcaster.broadcast_alert = AsyncMock()
    with patch("mqtt.alert_engine.get_pool",
               new=AsyncMock(return_value=MagicMock(acquire=ctx))):
        await engine.evaluate(event, **kw)


async def test_first_detection_pushes_with_make_and_model(push):
    await evaluate(make_event())
    assert await push.results() == [True]
    title, body, priority = push._send.await_args.args
    assert "New drone detected" in title and priority == 0
    assert body.startswith("Drone: DJI Matrice 4TD\n") and SERIAL in body


async def test_only_the_first_detection_is_new(push):
    await evaluate(make_event(), count=2, prev_seen=time.time() - 1)
    assert await push.results() == []


async def test_first_detection_that_breaks_a_rule_pushes_once(push):
    """The louder alert wins; the new-drone one is inside the push cooldown."""
    await evaluate(make_event(height_agl=60.0, operator_id=""))
    assert await push.results() == [True, False]
    assert push._send.await_args.args[2] == 1


async def test_unknown_serial_pushes_without_a_name(push):
    await evaluate(make_event("HOMEBUILT-1"))
    assert await push.results() == [True]
    assert "Drone:" not in push._send.await_args.args[1]


async def test_threat_score_push_names_the_drone(push):
    track = {"drone_id": SERIAL, "make": "DJI", "model": "Matrice 4TD",
             "threat_score": None, "analysis_updated_at": None,
             "last_seen": datetime.now(timezone.utc)}
    pipeline = AnalysisPipeline(Settings())
    scored = MagicMock(score=80.0, level="high", to_dict=lambda: {})
    with patch.object(pipeline._scorer, "score", return_value=scored), \
         patch("analysis.pipeline._top_factors", return_value="x"):
        await pipeline._run(make_event(), make_conn(track))
    assert await push.results() == [True]
    assert push._send.await_args.args[1].startswith("Drone: DJI Matrice 4TD\n")
