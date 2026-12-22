"""
api/routes/aircraft.py
======================
Read-only feed of the live ADS-B picture from every node, for other systems
(e.g. the KESTREL LIVE video wall).

The answer has the shape of a readsb / dump1090 aircraft.json, so anything that
reads one can read this. If no node is sending ADS-B it answers 503 rather than
an empty list: "no aircraft" and "no receiver" must not look the same.
"""

import time

from fastapi import APIRouter, Depends, Header, HTTPException, status

from core.aircraft_store import aircraft_store
from core.auth import key_matches
from core.config import get_settings

router = APIRouter()

NODE_FRESH_S = 30.0     # nodes report about once a second, even with no aircraft


async def require_feed_key(x_api_key: str = Header(default="")) -> None:
    """FEED_KEY opens this feed and nothing else. The main API key works too.
    With neither set the feed is open, like the rest of the API."""
    settings = get_settings()
    keys = (settings.feed_key, settings.api_key)
    if any(keys) and not key_matches(x_api_key, *keys):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing feed key",
            headers={"WWW-Authenticate": "ApiKey"},
        )


def to_feed(ac: dict, now: float) -> dict:
    """One stored aircraft -> aircraft.json fields (absent values left out)."""
    held = max(0.0, now - ac["updated"])
    seen_pos = ac.get("seen_pos")
    out = {
        "hex":       ac["icao"],
        "flight":    ac.get("callsign"),
        "lat":       ac.get("lat"),
        "lon":       ac.get("lon"),
        "alt_baro":  "ground" if ac.get("on_ground") else ac.get("alt_baro"),
        "alt_geom":  ac.get("alt_geom"),
        "gs":        ac.get("gs"),
        "track":     ac.get("track"),
        "baro_rate": ac.get("vert_rate"),
        "squawk":    ac.get("squawk"),
        "category":  ac.get("category"),
        "rssi":      ac.get("rssi"),
        # Age when the node reported it, plus how long we have held it
        "seen":      round((ac.get("seen") or 0.0) + held, 1),
        "seen_pos":  None if seen_pos is None else round(seen_pos + held, 1),
        "node":      ac.get("node_id"),
    }
    return {k: v for k, v in out.items() if v is not None}


@router.get("", dependencies=[Depends(require_feed_key)])
async def aircraft_feed():
    """Aircraft heard by any node in the last minute."""
    now = time.time()
    nodes = aircraft_store.reporting_nodes(NODE_FRESH_S)
    if not nodes:
        raise HTTPException(status_code=503, detail="No node is sending ADS-B")
    return {
        "now":      now,
        "source":   "Kestrel Airspace",
        "nodes":    nodes,
        "aircraft": [to_feed(ac, now) for ac in aircraft_store.current()],
    }
