"""
models/schemas.py
=================
Pydantic v2 models for API request/response validation and serialization.
"""

from datetime import datetime
from typing import Optional
from pydantic import BaseModel, ConfigDict, field_validator, model_validator


# ------------------------------------------------------------------ #
# Unknown values
# ------------------------------------------------------------------ #
# None means "not reported"; 0.0 is a measurement. Nodes sending payload v2 or
# later follow that. Older ones send 0.0 for both, so an exact 0.0 altitude or
# height from them is read as unknown. A position of exactly 0,0 is unknown from
# any node: that is how Remote ID itself encodes "no value".

def known_position(lat, lon):
    """(lat, lon), or (None, None) if either is missing or both are 0."""
    if lat is None or lon is None or (lat == 0 and lon == 0):
        return None, None
    return lat, lon


# ------------------------------------------------------------------ #
# Node models
# ------------------------------------------------------------------ #

class NodePosition(BaseModel):
    lat: Optional[float] = None
    lon: Optional[float] = None
    alt: Optional[float] = None

    @model_validator(mode="after")
    def _unknown(self):
        self.lat, self.lon = known_position(self.lat, self.lon)
        return self


class NodeEvent(BaseModel):
    """What every message about something a node observed has in common."""
    v: int = 1                             # payload version, see "Unknown values"
    node_id: str
    node_position: NodePosition
    ts: float

    @model_validator(mode="after")
    def _older_node_altitude(self):
        if self.v < 2 and self.node_position.alt == 0.0:
            self.node_position.alt = None
        return self


class Aircraft(BaseModel):
    """One crewed aircraft from ADS-B (dump1090 via the node)."""
    icao: Optional[str] = None
    callsign: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    alt_baro: Optional[float] = None       # ft, pressure
    alt_geom: Optional[float] = None       # ft, geometric (GNSS) — preferred for AGL
    gs: Optional[float] = None             # kt
    track: Optional[float] = None          # deg
    squawk: Optional[str] = None
    vert_rate: Optional[float] = None      # ft/min
    on_ground: bool = False
    seen: Optional[float] = None           # s since last message
    seen_pos: Optional[float] = None       # s since last position (older nodes don't send it)
    rssi: Optional[float] = None
    category: Optional[str] = None         # emitter category, e.g. A7 = helicopter


class AircraftReport(NodeEvent):
    """kestrel/<node>/aircraft — the node's current ADS-B picture (per poll)."""
    aircraft: list[Aircraft] = []
    count: int = 0


class NodeHeartbeat(BaseModel):
    """Parsed from MQTT kestrel/<node_id>/heartbeat"""
    v: int = 1
    node_id: str
    status: str
    ts: float
    gps: dict
    system: dict
    radios:         list[str] = []
    jamming_state:  Optional[str] = None   # GPS jamming indicator from UBX-NAV-STATUS
    spoofing_state: Optional[str] = None   # GPS spoofing indicator from UBX-NAV-STATUS
    # Live per-radio health (node scanner/health.py). Present on the full
    # status heartbeats (about once a minute, or on any state change).
    radio_status:   Optional[list[dict]] = None

    def model_post_init(self, __context) -> None:
        g = self.gps
        g["lat"], g["lon"] = known_position(g.get("lat"), g.get("lon"))
        if self.v < 2 and g.get("alt") == 0.0:
            g["alt"] = None
        # Newer nodes carry GPS jamming/spoofing/survey in the GPS radio entry.
        for r in self.radio_status or []:
            if r.get("id") == "gps":
                d = r.get("detail") or {}
                self.jamming_state  = self.jamming_state  or d.get("jamming")
                self.spoofing_state = self.spoofing_state or d.get("spoofing")
                if "survey" in d and "survey_complete" not in self.gps:
                    self.gps["survey_complete"] = bool(d["survey"])


class NodeOut(BaseModel):
    node_id: str
    site_name: Optional[str] = None
    status: str
    last_seen: Optional[datetime] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    alt: Optional[float] = None
    gps_fix: bool = False
    satellites: int = 0
    cpu_pct: Optional[float] = None
    mem_pct: Optional[float] = None
    disk_pct: Optional[float] = None
    temp_c: Optional[float] = None
    uptime_s: Optional[int] = None
    radios: list[str] = []
    radio_status: Optional[list[dict]] = None

    model_config = ConfigDict(from_attributes=True)


# ------------------------------------------------------------------ #
# Detection / drone models
# ------------------------------------------------------------------ #

class DroneData(BaseModel):
    id: str
    id_type: Optional[str] = None
    ua_type: Optional[str] = None
    status: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    location_age_s: Optional[float] = None # how old lat/lon already was when published
    alt_baro: Optional[float] = None
    alt_geo: Optional[float] = None
    height_agl: Optional[float] = None
    height_type: Optional[str] = None      # "takeoff" | "ground" (RID HeightType); None from older nodes
    agl_m: Optional[float] = None          # resolved AGL, set server-side (analysis/agl.py)
    agl_src: Optional[str] = None          # "rid" | "est"
    speed_h: Optional[float] = None
    speed_v: Optional[float] = None
    heading: Optional[float] = None
    operator_id: Optional[str] = None
    operator_lat: Optional[float] = None
    operator_lon: Optional[float] = None
    description: Optional[str] = None

    @field_validator("id")
    @classmethod
    def _blank_id(cls, v: str) -> str:
        return v if v.strip() else ""      # none sent, see analysis/unidentified.py

    @field_validator("ua_type", "operator_id", "description")
    @classmethod
    def _blank_is_unknown(cls, v: Optional[str]) -> Optional[str]:
        return v if v and v.strip() else None

    @model_validator(mode="after")
    def _unknown(self):
        self.lat, self.lon = known_position(self.lat, self.lon)
        self.operator_lat, self.operator_lon = known_position(self.operator_lat, self.operator_lon)
        return self

    @property
    def has_location(self) -> bool:
        """True if any part of a Remote ID Location message is present."""
        return any(v is not None for v in (
            self.lat, self.alt_baro, self.alt_geo, self.height_agl,
            self.speed_h, self.speed_v, self.heading))


class DetectionEvent(NodeEvent):
    """Parsed from MQTT kestrel/<node_id>/detection"""
    transport: str
    band: Optional[str] = None
    rssi: Optional[int] = None             # dBm, None if the radio didn't report it
    src_addr: Optional[str] = None
    drone: DroneData

    @model_validator(mode="after")
    def _older_node_values(self):
        d = self.drone
        if self.rssi == 0:                 # older Wi-Fi scanners' "unavailable"
            self.rssi = None
        if self.v < 2:
            for k in ("alt_baro", "alt_geo", "height_agl"):
                if getattr(d, k) == 0.0:
                    setattr(d, k, None)
            # No Location message yet: speed and heading are placeholders too
            if (d.lat is None and d.alt_baro is None and d.alt_geo is None
                    and d.height_agl is None
                    and not d.speed_h and not d.speed_v and not d.heading):
                d.speed_h = d.speed_v = d.heading = None
        return self


class DetectionOut(BaseModel):
    id: int
    detected_at: datetime
    node_id: str
    transport: str
    band: Optional[str] = None
    rssi: Optional[int] = None
    drone_id: str
    drone_lat: Optional[float] = None
    drone_lon: Optional[float] = None
    alt_baro: Optional[float] = None
    height_agl: Optional[float] = None
    agl_m: Optional[float] = None
    agl_src: Optional[str] = None
    speed_h: Optional[float] = None
    heading: Optional[float] = None
    status: Optional[str] = None
    operator_id: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class DroneTrackOut(BaseModel):
    drone_id: str
    first_seen: datetime
    last_seen: datetime
    last_node_id: Optional[str] = None
    last_transport: Optional[str] = None
    last_rssi: Optional[int] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    alt_baro: Optional[float] = None
    alt_geo: Optional[float] = None
    height_agl: Optional[float] = None
    agl_m: Optional[float] = None
    agl_src: Optional[str] = None
    speed_h: Optional[float] = None
    speed_v: Optional[float] = None
    heading: Optional[float] = None
    status: Optional[str] = None
    id_type: Optional[str] = None
    ua_type: Optional[str] = None
    operator_id: Optional[str] = None
    operator_lat: Optional[float] = None
    operator_lon: Optional[float] = None
    description: Optional[str] = None
    has_valid_rid: bool = False
    detection_count: int = 0
    detecting_nodes: list[str] = []

    model_config = ConfigDict(from_attributes=True)


# ------------------------------------------------------------------ #
# RF contact models (SDR-detected links, no Remote ID decode)
# ------------------------------------------------------------------ #

class RFSignal(BaseModel):
    """One classified RF emission from the SDR scanner."""
    signal_type: str                        # elrs_2g | elrs_900 | crossfire_900 |
                                            # dji_ocusync | fpv_video_analog | fpv_video_5g |
                                            # lora_900 | video_1g2 | wideband_rf | unknown
    band: str                               # 2g4 | 5g8 | 900 | 1g2 | 433
    center_freq_hz: int
    bandwidth_hz: Optional[int] = None
    rssi: float                             # dBm
    snr_db: Optional[float] = None
    confidence: float = 0.0                 # 0..1 classifier confidence
    hop_rate_hz: Optional[float] = None     # FHSS hop rate, if measured
    burst_rate_hz: Optional[float] = None   # bursts/sec, if measured


class RFDetectionEvent(NodeEvent):
    """Parsed from MQTT kestrel/<node_id>/rf_detection."""
    signal: RFSignal
    # Stable key for one emitter as seen by one node. The node sets it so repeated
    # detections update a single contact instead of creating new ones.
    contact_key: Optional[str] = None


class RFContactOut(BaseModel):
    contact_id: str                         # "<node_id>:<signal_type>:<band>" unless node overrides
    first_seen: datetime
    last_seen: datetime
    signal_type: str
    band: str
    center_freq_hz: Optional[int] = None
    bandwidth_hz: Optional[int] = None
    last_rssi: Optional[float] = None
    best_rssi: Optional[float] = None
    confidence: Optional[float] = None
    hop_rate_hz: Optional[float] = None
    detecting_nodes: list[str] = []
    detection_count: int = 0
    # Correlation with Remote ID
    correlated: bool = False                # a Remote ID drone is nearby: a possible match
    correlation_reason: Optional[str] = None   # "nearby" | "same_node"
    correlation_count: Optional[int] = None    # how many drones it could be
    correlated_drone_id: Optional[str] = None
    compliant: Optional[bool] = None        # None = unknown (incl. a possible match), False = dark
    # Rough position (RSSI-weighted centroid of detecting nodes; not MLAT-grade)
    est_lat: Optional[float] = None
    est_lon: Optional[float] = None
    est_radius_m: Optional[float] = None
    threat_score: Optional[float] = None
    threat_level: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


# ------------------------------------------------------------------ #
# Alert models
# ------------------------------------------------------------------ #

class AlertOut(BaseModel):
    id: int
    created_at: datetime
    level: str
    category: str
    drone_id: Optional[str] = None
    node_id: Optional[str] = None
    title: str
    description: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    acknowledged: bool = False
    acknowledged_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class AcknowledgeAlert(BaseModel):
    acknowledged: bool = True


# ------------------------------------------------------------------ #
# WebSocket push models
# ------------------------------------------------------------------ #

class WSMessage(BaseModel):
    """Envelope for all WebSocket push messages."""
    type: str    # "live_state" | "alert" | "node_update"
    payload: dict


class LiveState(BaseModel):
    """Full live state pushed to KESTREL dashboard clients every N ms."""
    drones: list[DroneTrackOut]
    nodes: list[NodeOut]
    recent_alerts: list[AlertOut]
    rf_contacts: list[RFContactOut] = []
    detection_rate: float   # detections per minute (rolling 5 min)
    ts: float
