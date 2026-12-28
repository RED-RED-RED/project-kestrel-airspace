"""
analysis/unidentified.py
========================
Drones that broadcast Remote ID without a drone ID.

They can't be tracked by ID, so they are tracked by the address of the radio
that sent the broadcast, as contacts named UNID-<address>. A drone that changes
its address shows up as several contacts.

The same address with an ID shortly before is taken to be that drone: the
broadcast was only incomplete. And a contact appears only once an address has
been sending without an ID for a few seconds, so one bad packet doesn't count.
"""

from __future__ import annotations

PREFIX  = "UNID-"
ID_TYPE = "unidentified"

ID_MEMORY_S     = 30.0      # an address keeps the ID it last sent this long
CONFIRM_AFTER_S = 5.0       # time without an ID before it becomes a contact
MAX_GAP_S       = 60.0      # silence that starts the confirmation again
_FORGET_S       = 600.0


def is_unidentified(drone_id: str | None) -> bool:
    return (drone_id or "").startswith(PREFIX)


class Identifier:
    """Decides which drone or contact each detection belongs to."""

    def __init__(self):
        self._ids: dict[str, tuple[str, str | None, float]] = {}     # address -> id, id_type, ts
        self._without: dict[str, tuple[float, float]] = {}           # address -> first, latest ts

    def resolve(self, event) -> bool:
        """
        Give a detection without a drone ID one. False if it can't be placed
        yet and should be ignored.
        """
        drone, ts = event.drone, event.ts
        address = (event.src_addr or "").replace(":", "").upper()
        known_address = bool(address.strip("0"))
        if drone.id:
            if known_address:
                self._ids[address] = (drone.id, drone.id_type, ts)
                self._prune(ts)
            return True

        if known_address:
            known_id, id_type, at = self._ids.get(address, ("", None, 0.0))
            if known_id and abs(ts - at) <= ID_MEMORY_S:
                drone.id, drone.id_type = known_id, id_type
                return True
        else:
            address = event.node_id     # the radio didn't report an address

        first, latest = self._without.get(address, (ts, ts))
        if abs(ts - latest) > MAX_GAP_S:
            first = ts
        self._without[address] = (first, ts)
        self._prune(ts)
        if ts - first < CONFIRM_AFTER_S:
            return False
        drone.id, drone.id_type = PREFIX + address, ID_TYPE
        return True

    def now_identified(self, event) -> str | None:
        """The contact this detection's sender was shown as before it sent an ID."""
        address = (event.src_addr or "").replace(":", "").upper()
        if is_unidentified(event.drone.id) or address not in self._without:
            return None
        del self._without[address]
        return PREFIX + address

    def _prune(self, ts: float) -> None:
        if len(self._ids) > 1000:
            self._ids = {k: v for k, v in self._ids.items() if ts - v[2] < _FORGET_S}
        if len(self._without) > 1000:
            self._without = {k: v for k, v in self._without.items() if ts - v[1] < _FORGET_S}
