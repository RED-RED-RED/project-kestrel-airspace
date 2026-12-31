"""
main.py
=======
KESTREL Platform — FastAPI application entry point.

Starts:
  - FastAPI app with REST + WebSocket endpoints
  - MQTT subscriber (background task consuming from all nodes)
  - TimescaleDB connection pool

Run locally:
  uvicorn main:app --host 0.0.0.0 --port 8000 --reload

Production (via Docker Compose):
  See docker/docker-compose.yml
"""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from api.routes import aircraft, detections, nodes, alerts, websocket, analysis, rf, system, flights, notify, registry, settings as settings_route
from banner import BANNER
from core.auth import require_api_key
from core.config import get_settings
from db.database import init_db, close_db
from mqtt.subscriber import MQTTSubscriber

log = logging.getLogger("server")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)

settings = get_settings()


# ------------------------------------------------------------------ #
# Lifespan: startup / shutdown
# ------------------------------------------------------------------ #

@asynccontextmanager
async def lifespan(app: FastAPI):
    for line in BANNER.splitlines():
        log.info(line)
    log.info("KESTREL server starting…")

    # Initialize TimescaleDB schema
    await init_db()
    log.info("Database ready.")

    # Load runtime setting overrides (GUI-editable config) from the DB
    from core.runtime_settings import load_overrides
    await load_overrides()

    # Node locations set by hand, before any node message is handled
    from core import node_location
    await node_location.load()

    # Seed + load the Remote ID make/model reference (CTA-2063-A identity)
    from analysis import rid_identity
    await rid_identity.seed_if_empty()

    # Load drone-registry category annotations (drive alert suppress/escalate)
    from core import drone_registry
    await drone_registry.load_cache()

    # Start MQTT subscriber as a background task
    mqtt = MQTTSubscriber(settings)
    mqtt_task = asyncio.create_task(mqtt.run(), name="mqtt-subscriber")
    app.state.mqtt = mqtt
    log.info(f"MQTT subscriber connecting to {settings.mqtt_host}:{settings.mqtt_port}")

    # Sample the server's own health into node_health for the System tab
    from core.server_health import run_sampler
    health_task = asyncio.create_task(
        run_sampler(settings.server_health_interval_s), name="server-health")

    # Mark nodes offline when heartbeats stop and no LWT arrives
    from core.node_watchdog import run_watchdog
    watchdog_task = asyncio.create_task(
        run_watchdog(mqtt.alert_engine, mqtt.broadcaster), name="node-watchdog")

    yield  # Server is running

    log.info("Shutting down…")
    for task in (mqtt_task, health_task, watchdog_task):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    await close_db()
    log.info("Server stopped.")


# ------------------------------------------------------------------ #
# App
# ------------------------------------------------------------------ #

# The API browser (/docs) lists every endpoint, so it's only served without a key
_docs = {"docs_url": None, "redoc_url": None, "openapi_url": None} if settings.api_key else {}

app = FastAPI(
    title="KESTREL Platform",
    description="Multi-node Remote ID detection and aggregation API",
    version="1.0.0",
    lifespan=lifespan,
    **_docs,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],   # Restrict in production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# REST routes — protected by API key when KESTREL_API_KEY is set
_auth = [Depends(require_api_key)]
app.include_router(detections.router, prefix="/api/detections", tags=["detections"], dependencies=_auth)
app.include_router(nodes.router,      prefix="/api/nodes",      tags=["nodes"],       dependencies=_auth)
app.include_router(alerts.router,     prefix="/api/alerts",     tags=["alerts"],      dependencies=_auth)
app.include_router(analysis.router,      prefix="/api/analysis",      tags=["analysis"],      dependencies=_auth)
app.include_router(rf.router,             prefix="/api/rf",            tags=["rf"],            dependencies=_auth)
app.include_router(system.router,         prefix="/api/system",        tags=["system"],        dependencies=_auth)
app.include_router(flights.router,        prefix="/api/flights",       tags=["flights"],       dependencies=_auth)
app.include_router(notify.router,         prefix="/api/notify",        tags=["notify"],        dependencies=_auth)
app.include_router(registry.router,       prefix="/api/registry",      tags=["registry"],      dependencies=_auth)
app.include_router(settings_route.router,  prefix="/api/settings",      tags=["settings"],      dependencies=_auth)

# Aircraft feed for other systems: has its own key (FEED_KEY)
app.include_router(aircraft.router,       prefix="/api/aircraft",      tags=["aircraft"])

# WebSocket: same API key, checked in the route (a browser can't send it as a header)
app.include_router(websocket.router, tags=["websocket"])


@app.get("/health")
async def health():
    import psutil
    from db.database import _pool

    cpu  = psutil.cpu_percent(interval=None)
    mem  = psutil.virtual_memory()
    disk = psutil.disk_usage("/")

    db_ok = False
    mqtt_ok = False
    node_count = 0
    online_count = 0
    try:
        if _pool:
            async with _pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
                db_ok = True
                # MQTT health: any node heartbeat in last 2 minutes
                last_hb = await conn.fetchval(
                    "SELECT MAX(last_seen) FROM nodes WHERE last_seen > NOW() - INTERVAL '2 minutes'"
                )
                mqtt_ok = last_hb is not None
                node_count   = await conn.fetchval("SELECT COUNT(*) FROM nodes")
                online_count = await conn.fetchval("SELECT COUNT(*) FROM nodes WHERE status = 'online'")
    except Exception:
        pass

    return {
        "status": "ok",
        "version": "1.0.0",
        "cpu_pct":      round(cpu, 1),
        "mem_pct":      round(mem.percent, 1),
        "disk_pct":     round(disk.percent, 1),
        "db":           "ok"   if db_ok   else "error",
        "mqtt":         "ok"   if mqtt_ok else "warn",
        "nodes_total":  node_count,
        "nodes_online": online_count,
    }
