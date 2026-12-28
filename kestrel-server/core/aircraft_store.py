"""
core/aircraft_store.py
======================
In-memory store of the current crewed-aircraft picture (ADS-B).

Aircraft update ~1 Hz per node and carry no history worth keeping, so they live
in memory with a short TTL rather than in TimescaleDB. Keyed by ICAO hex; when
several nodes hear an aircraft the freshest report wins, tagged with its node.

Single asyncio event loop (MQTT ingest + API read on the same loop), so no lock.
"""

import time


def _older(old: dict, new: dict, now: float) -> bool:
    """True if `new` is older than the copy we hold. Goes by position age when
    both nodes send it, otherwise by last message."""
    k = "seen_pos" if old.get("seen_pos") is not None and new.get("seen_pos") is not None else "seen"
    return (new.get(k) or 0) > (old.get(k) or 0) + now - old["updated"]


class AircraftStore:
    def __init__(self, ttl_s: float = 60.0):
        self.ttl_s = ttl_s
        self._ac: dict[str, dict] = {}   # icao -> aircraft dict + {node_id, updated}
        self._nodes: dict[str, float] = {}   # node_id -> last ADS-B report (even an empty one)

    def update(self, node_id: str, aircraft: list[dict]) -> None:
        now = time.time()
        self._nodes[node_id] = now
        for ac in aircraft:
            icao = ac.get("icao")
            if not icao:
                continue
            old = self._ac.get(icao)
            if old and old["node_id"] != node_id and _older(old, ac, now):
                continue            # another node heard it more recently
            self._ac[icao] = {**ac, "node_id": node_id, "updated": now}

    def current(self) -> list[dict]:
        """Live aircraft. Dropped once the position, not just the last message, expires."""
        now = time.time()
        self._ac = {k: v for k, v in self._ac.items()
                    if now - v["updated"] + (v.get("seen_pos") or 0.0) <= self.ttl_s}
        return list(self._ac.values())

    def reporting_nodes(self, within_s: float) -> list[str]:
        """Nodes whose ADS-B receiver reported this recently, aircraft or not."""
        now = time.time()
        return sorted(n for n, t in self._nodes.items() if now - t <= within_s)

    def clear(self) -> None:
        self._ac.clear()
        self._nodes.clear()


# Process-wide singleton.
aircraft_store = AircraftStore()
