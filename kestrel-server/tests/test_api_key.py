"""
tests/test_api_key.py
=====================
KESTREL_API_KEY: every /api route and the live WebSocket refuse callers without
it, and nothing changes when it isn't set.
"""
import os
import re
import subprocess
import sys

import pytest
import yaml
from pathlib import Path
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import main
from api.routes import websocket as ws_route
from core import auth
from core.config import Settings

KEY = "main-key"


@pytest.fixture
def client(monkeypatch):
    settings = Settings(_env_file=None, api_key=KEY, feed_key="feed-key")
    monkeypatch.setattr(auth, "get_settings", lambda: settings)
    monkeypatch.setattr(main.aircraft, "get_settings", lambda: settings)

    async def state():
        return {"drones": []}
    monkeypatch.setattr(ws_route, "_build_live_state", state)
    monkeypatch.setattr(ws_route, "AUTH_WAIT_S", 0.2)
    return TestClient(main.app), settings       # no "with": skips the DB/MQTT startup


def _refused(client, first=None):
    with client.websocket_connect("/ws") as ws:
        if first is not None:
            ws.send_text(first)
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    return e.value.code == ws_route.WS_UNAUTHORIZED


def test_every_api_route_needs_the_key(client):
    c, _ = client
    paths = [r for r in main.app.routes if getattr(r, "path", "").startswith("/api/")]
    assert len(paths) > 20
    for r in paths:
        url = r.path.replace("{", "").replace("}", "")
        for method in r.methods - {"HEAD", "OPTIONS"}:
            assert c.request(method, url).status_code == 401, (method, r.path)


def test_key_is_accepted_and_health_stays_open(client):
    c, _ = client
    assert c.get("/api/registry/categories", headers={"X-Api-Key": KEY}).status_code == 200
    assert c.get("/api/registry/categories", headers={"X-Api-Key": "wrong"}).status_code == 401
    assert c.get("/health").status_code == 200


def test_feed_key_opens_only_the_feed(client):
    c, _ = client
    h = {"X-Api-Key": "feed-key"}
    assert c.get("/api/aircraft", headers=h).status_code != 401
    assert c.get("/api/registry/categories", headers=h).status_code == 401
    assert _refused(c, '{"type":"auth","key":"feed-key"}')


def test_websocket_refuses_without_key(client):
    c, _ = client
    assert _refused(c)                                      # says nothing
    assert _refused(c, '{"type":"auth","key":"wrong"}')
    assert _refused(c, "ping")
    assert _refused(c, "[1]")


def test_websocket_accepts_key(client):
    c, _ = client
    with c.websocket_connect("/ws") as ws:
        ws.send_text('{"type":"auth","key":"main-key"}')
        assert ws.receive_json()["type"] == "live_state"
    with c.websocket_connect("/ws", headers={"X-Api-Key": KEY}) as ws:
        assert ws.receive_json()["type"] == "live_state"


def test_no_key_set_stays_open(client):
    c, settings = client
    settings.api_key = ""
    assert c.get("/api/registry/categories").status_code == 200
    with c.websocket_connect("/ws") as ws:
        assert ws.receive_json()["type"] == "live_state"


def test_compose_passes_the_keys_to_the_server():
    """The server reads API_KEY / FEED_KEY; docker/.env has the KESTREL_ names."""
    path = Path(__file__).parents[1] / "docker" / "docker-compose.yml"
    env = yaml.safe_load(path.read_text())["services"]["kestrel-server"]["environment"]
    assert env["API_KEY"] == "${KESTREL_API_KEY:-}"
    assert env["FEED_KEY"] == "${KESTREL_FEED_KEY:-}"


def test_websocket_recovers_when_the_database_comes_back(client, monkeypatch):
    c, settings = client
    settings.api_key = ""
    calls = []

    async def state():
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("database down")
        return {"drones": []}
    monkeypatch.setattr(ws_route, "_build_live_state", state)
    monkeypatch.setattr(ws_route, "RETRY_S", 0.01)
    with c.websocket_connect("/ws") as ws:
        assert ws.receive_json()["type"] == "live_state"
    assert len(calls) >= 3


@pytest.mark.parametrize("key,status", [("", 200), (KEY, 404)])
def test_api_browser_is_off_when_a_key_is_set(key, status):
    code = ("import main; from fastapi.testclient import TestClient; c = TestClient(main.app); "
            "print([c.get(p).status_code for p in ('/docs', '/redoc', '/openapi.json')])")
    out = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parents[1], text=True,
                         capture_output=True, check=True, env={**os.environ, "API_KEY": key})
    assert out.stdout.strip().endswith(str([status] * 3))


def test_compose_passes_pushover_settings_with_the_same_defaults():
    path = Path(__file__).parents[1] / "docker" / "docker-compose.yml"
    env = yaml.safe_load(path.read_text())["services"]["kestrel-server"]["environment"]
    example = (path.parent / ".env.example").read_text()
    names = set(re.findall(r"^#? ?(PUSHOVER_[A-Z_]+)=", example, re.M))
    assert names and names <= set(env)
    given = {n.lower(): re.fullmatch(r"\$\{" + n + r":-(.*)\}", env[n]).group(1) for n in names}
    defaults, ours = Settings(_env_file=None), Settings(_env_file=None, **given)
    for n in given:
        assert getattr(ours, n) == getattr(defaults, n), n
