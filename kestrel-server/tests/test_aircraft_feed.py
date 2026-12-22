"""
tests/test_aircraft_feed.py
===========================
GET /api/aircraft: aircraft.json shape, the feed key, and telling "no aircraft"
apart from "no receiver".
"""
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes import aircraft as route
from core.aircraft_store import AircraftStore
from core.config import Settings

AC = {"icao": "a1b2c3", "callsign": "UAL123", "lat": 41.5, "lon": -96.2, "alt_baro": 3500.0,
      "alt_geom": 3600.0, "gs": 220.0, "track": 90.0, "squawk": "1200", "vert_rate": -640.0,
      "on_ground": False, "seen": 1.0, "rssi": -12.3, "category": "A7"}


@pytest.fixture
def feed(monkeypatch):
    store = AircraftStore()
    settings = Settings(_env_file=None, api_key="", feed_key="")
    monkeypatch.setattr(route, "aircraft_store", store)
    monkeypatch.setattr(route, "get_settings", lambda: settings)
    app = FastAPI()
    app.include_router(route.router, prefix="/api/aircraft")
    return TestClient(app), store, settings


def test_shape(feed):
    client, store, _ = feed
    store.update("KN-02", [AC, {**AC, "icao": "ddeeff", "on_ground": True, "alt_baro": None}])
    body = client.get("/api/aircraft").json()
    assert body["nodes"] == ["KN-02"]
    air, ground = body["aircraft"]
    assert air["hex"] == "a1b2c3" and air["flight"] == "UAL123" and air["node"] == "KN-02"
    assert air["alt_baro"] == 3500 and air["baro_rate"] == -640 and air["category"] == "A7"
    assert ground["alt_baro"] == "ground"


def test_age_includes_time_held(feed):
    client, store, _ = feed
    store.update("KN-02", [AC])
    store._ac["a1b2c3"]["updated"] -= 20
    assert client.get("/api/aircraft").json()["aircraft"][0]["seen"] == pytest.approx(21, abs=0.5)


def test_quiet_sky_is_not_an_outage(feed):
    client, store, _ = feed
    assert client.get("/api/aircraft").status_code == 503       # no node reporting
    store.update("KN-02", [])                                   # receiver up, nothing overhead
    r = client.get("/api/aircraft")
    assert r.status_code == 200 and r.json()["aircraft"] == []
    store._nodes["KN-02"] = time.time() - 60                    # receiver stopped
    assert client.get("/api/aircraft").status_code == 503


def test_feed_key(feed):
    client, store, settings = feed
    store.update("KN-02", [AC])
    settings.feed_key = "feed"
    assert client.get("/api/aircraft").status_code == 401
    assert client.get("/api/aircraft", headers={"X-Api-Key": "wrong"}).status_code == 401
    assert client.get("/api/aircraft", headers={"X-Api-Key": "feed"}).status_code == 200
    settings.api_key = "main"
    assert client.get("/api/aircraft", headers={"X-Api-Key": "main"}).status_code == 200


def test_older_copy_from_another_node_does_not_win():
    s = AircraftStore()
    s.update("KN-01", [{"icao": "x", "lat": 1.0, "lon": 2.0, "seen": 0.5}])
    s.update("KN-02", [{"icao": "x", "lat": 9.0, "lon": 9.0, "seen": 25.0}])   # barely hears it
    assert s.current()[0]["node_id"] == "KN-01"
    s._ac["x"]["updated"] -= 30                                                # KN-01 loses it
    s.update("KN-02", [{"icao": "x", "lat": 1.1, "lon": 2.1, "seen": 2.0}])
    assert s.current()[0]["node_id"] == "KN-02"


def test_position_age_is_passed_on(feed):
    """A plane can be heard now with a position that is much older."""
    client, store, _ = feed
    store.update("KN-02", [{**AC, "seen_pos": 25.0}, {**AC, "icao": "0ld0de"}])
    store._ac["a1b2c3"]["updated"] -= 10
    new, old_node = client.get("/api/aircraft").json()["aircraft"]
    assert new["seen_pos"] == pytest.approx(35, abs=0.5)
    assert "seen_pos" not in old_node       # node not updated yet: readers fall back to "seen"


def test_fresher_position_wins_over_fresher_message():
    s = AircraftStore()
    s.update("KN-01", [{"icao": "x", "lat": 1.0, "lon": 2.0, "seen": 1.0, "seen_pos": 1.5}])
    s.update("KN-02", [{"icao": "x", "lat": 9.0, "lon": 9.0, "seen": 0.1, "seen_pos": 40.0}])
    assert s.current()[0]["node_id"] == "KN-01"
