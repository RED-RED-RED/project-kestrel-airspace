"""
parser/assembler.py
===================
Builds a complete picture of a drone from Remote ID messages that arrive in
separate packets.

Bluetooth 4 Remote ID carries one 25-byte message per advertisement and
rotates through BasicID, Location, System, OperatorID and Self-ID.  Parsing
each advert on its own loses the position, because a Location advert has no
drone ID and a BasicID advert has no position.  The assembler keeps state per
transmitter address, merges every message into it, and hands back a snapshot
to publish at most once per `publish_interval` seconds.

A value is only carried forward for so long: a drone that stops sending
Location messages is published without a position, not at its last one.
"""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass
from typing import Optional

from parser.opendroneid import MsgType, OpenDroneIDParser, RIDFrame


@dataclass
class _State:
    frame: RIDFrame
    first_seen: float
    last_seen: float
    last_publish: float = float("-inf")
    location_at: float = float("-inf")     # last Location message
    system_at: float = float("-inf")       # last System message (operator position)


class RIDAssembler:
    def __init__(
        self,
        parser: Optional[OpenDroneIDParser] = None,
        publish_interval: float = 1.0,
        ttl: float = 30.0,
        id_grace: float = 3.0,
        location_ttl: float = 10.0,
        operator_ttl: float = 30.0,
        no_id_grace: float = 10.0,
    ):
        """
        publish_interval: minimum seconds between snapshots for one drone
        ttl:              drop a transmitter after this many seconds of silence
        id_grace:         wait this long for a serial-number BasicID before
                          publishing under another ID type (avoids a second
                          track when a drone sends serial + CAA registration)
        location_ttl:     forget position, height, speed and heading this long
                          after the last Location message (sent about once a second)
        operator_ttl:     the same for the operator position (System message,
                          sent about every 3 seconds)
        no_id_grace:      publish a transmitter that sends no BasicID after this
                          long (a normal drone sends one every few seconds)
        """
        self.parser = parser or OpenDroneIDParser()
        self.publish_interval = publish_interval
        self.ttl = ttl
        self.id_grace = id_grace
        self.location_ttl = location_ttl
        self.operator_ttl = operator_ttl
        self.no_id_grace = no_id_grace
        self._states: dict[str, _State] = {}
        self._last_expire = 0.0

    def feed(self, key: str, payload: bytes, transport: str,
             now: Optional[float] = None) -> Optional[RIDFrame]:
        """Merge a message (or pack) from transmitter `key`; maybe return a snapshot."""
        now = time.time() if now is None else now
        self._expire(now)

        st = self._states.get(key)
        if st is None:
            st = _State(RIDFrame(transport=transport), first_seen=now, last_seen=now)
            self._states[key] = st

        old_id, old_type = st.frame.drone_id, st.frame.id_type
        if not self.parser.apply(st.frame, payload):
            return None
        if old_id and st.frame.drone_id != old_id and st.frame.id_type == old_type:
            # Another drone on the same address: don't give it this one's
            # position. (A different ID type is the same drone's better ID.)
            st = _State(RIDFrame(transport=transport), first_seen=now, last_seen=now)
            self._states[key] = st
            self.parser.apply(st.frame, payload)

        types = self.parser.message_types(payload)
        if MsgType.LOCATION in types:
            st.location_at = now
        elif now - st.location_at > self.location_ttl:
            st.frame.clear_location()
        if MsgType.SYSTEM in types:
            st.system_at = now
        elif now - st.system_at > self.operator_ttl:
            st.frame.clear_operator_position()

        st.last_seen = now
        st.frame.timestamp = now
        st.frame.raw_hex = payload.hex()

        f = st.frame
        if not f.drone_id:
            if now - st.first_seen < self.no_id_grace or not f.has_data():
                return None
        elif f.id_type != "serial_number" and now - st.first_seen < self.id_grace:
            return None
        if now - st.last_publish < self.publish_interval:
            return None
        st.last_publish = now
        f.location_age_s = None if f.lat is None else round(now - st.location_at, 1)
        return copy.copy(f)

    def __len__(self) -> int:
        return len(self._states)

    def _expire(self, now: float):
        if now - self._last_expire < 5.0:
            return
        self._last_expire = now
        for k in [k for k, s in self._states.items() if now - s.last_seen > self.ttl]:
            del self._states[k]
