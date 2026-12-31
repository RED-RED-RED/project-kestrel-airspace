"""A node location set by hand: applied to what the node reports, and undone."""

import time
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from api.routes.nodes import NodeLocation, set_node_location
from core import node_location
from test_late_messages import POS, detection, rf, sub  # noqa: F401 (fixture)

HOME = {"lat": 41.25, "lon": -96.0, "alt": 330.0}


@pytest.fixture(autouse=True)
def _clean():
    node_location._saved.clear()
    yield
    node_location._saved.clear()


def by_hand(node_id="KN-01", since=None, **kw):
    node_location._saved[node_id] = {
        "manual": True, **HOME, "since": time.time() - 60 if since is None else since, **kw}


def heartbeat(gps):
    return {"node_id": "KN-01", "status": "online", "ts": time.time(), "v": 2,
            "gps": gps, "system": {}}


NO_FIX = {"lat": None, "lon": None, "alt": None, "fix": False, "sats": 0}


async def test_detection_and_rf_use_it(sub):
    by_hand()
    await sub._dispatch("kestrel/KN-01/detection", detection(node_position=NO_FIX))
    event = sub.pipeline.process.await_args.args[0]
    assert event.node_position.model_dump() == HOME

    await sub._dispatch("kestrel/KN-01/rf_detection", rf(node_position=NO_FIX))
    assert sub.alert_engine.evaluate_rf.await_args.args[0].node_position.lat == HOME["lat"]


async def test_low_aircraft_check_uses_it(sub):
    by_hand()
    await sub._dispatch("kestrel/KN-01/aircraft",
                        {"v": 2, "node_id": "KN-01", "ts": time.time(), "node_position": NO_FIX,
                         "aircraft": [{"icao": "a1", "alt_geom": 2000}]})
    args = sub.alert_engine.evaluate_aircraft.await_args.args
    assert args[1:4] == (HOME["lat"], HOME["lon"], HOME["alt"])
    assert args[4][0]["agl_ft"] == round(2000 - 330 * 3.28084)


async def test_other_nodes_and_gps_mode_are_untouched(sub):
    by_hand("KN-02")
    by_hand("KN-01", manual=False)
    await sub._dispatch("kestrel/KN-01/detection", detection())
    assert sub.pipeline.process.await_args.args[0].node_position.lat == POS["lat"]


async def test_heartbeat_stores_gps_but_shows_the_one_in_use(sub):
    by_hand()
    await sub._dispatch("kestrel/KN-01/heartbeat",
                        heartbeat({"lat": 40.0, "lon": -100.0, "alt": 1.0, "fix": True, "sats": 9}))
    stored = next(c.args for c in sub.conn.execute.await_args_list if "INTO nodes" in c.args[0])
    assert stored[3:6] == (40.0, -100.0, 1.0)
    gps = sub.broadcaster.broadcast_node_update.await_args.args[2]["gps"]
    assert (gps["lat"], gps["alt"], gps["fix"], gps["sats"]) == (HOME["lat"], HOME["alt"], True, 9)


def test_late_message_from_before_keeps_its_own_position():
    now = time.time()
    by_hand(since=now)
    m = {"node_id": "KN-01", "ts": now - 300, "node_position": dict(POS)}
    node_location.apply_to_message(m)
    assert m["node_position"] == POS
    m["node_position"] = dict(NO_FIX)           # had none: ours is better than nothing
    node_location.apply_to_message(m)
    assert m["node_position"] == HOME


def test_row_shows_both_positions():
    row = {"node_id": "KN-01", **POS}
    d = node_location.apply_to_row(dict(row))
    assert (d["location_source"], d["lat"], d["manual_position"]) == ("gps", POS["lat"], None)
    by_hand()
    d = node_location.apply_to_row(dict(row))
    assert (d["location_source"], d["lat"], d["gps_position"]) == ("manual", HOME["lat"], POS)


async def test_switching_to_gps_and_back_keeps_the_coordinates(sub):
    pool = AsyncMock(return_value=(await _pool(sub)))
    sub.conn.fetchval.return_value = 1
    with patch("core.node_location.get_pool", new=pool), \
         patch("api.routes.nodes.get_pool", new=pool):
        await set_node_location("KN-01", NodeLocation(source="manual", **HOME))
        assert node_location.manual("KN-01") == HOME
        await set_node_location("KN-01", NodeLocation(source="gps"))
    assert node_location.manual("KN-01") is None
    assert node_location.apply_to_row({"node_id": "KN-01"})["manual_position"] == HOME


async def _pool(sub):
    from mqtt import subscriber
    return await subscriber.get_pool()          # the fixture's stand-in


@pytest.mark.parametrize("bad", [
    {}, {"lat": 41.0}, {"lat": 0, "lon": 0}, {"lat": 91, "lon": 0}, {"lat": 41, "lon": -181},
    {"lat": float("nan"), "lon": 1}, {"lat": 41, "lon": -96, "alt": 99999},
])
def test_bad_coordinates_are_refused(bad):
    with pytest.raises(ValidationError):
        NodeLocation(source="manual", **bad)
