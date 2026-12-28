"""Unknown is None, zero is a reading, and old readings stop being current."""

import json
import struct
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import serial

from parser.assembler import RIDAssembler
from parser.opendroneid import MsgType, OpenDroneIDParser
from publisher import gps as gps_mod
from publisher.gps import GPSDaemon
from scanner.wifi_nan import WiFiNANScanner
from test_bluetooth_hci import CAA, LAT, LON, MAC, SERIAL, _scanner as bt_scanner
from test_bluetooth_hci import basic_id, location, operator_id_empty, service_body
from test_gps import _gga, _nav_pvt, _nmea
from test_mqtt_queue import make, sent, start, wait_for  # noqa: F401  (make is a fixture)

ALTS = ("alt_baro", "alt_geo", "height_agl")
LOCATION = ("lat", "lon", *ALTS, "speed_h", "speed_v", "heading")


def system(lat=LAT, lon=LON):
    m = bytearray(25)
    m[0] = 0x42
    struct.pack_into("<i", m, 2, round(lat * 1e7))
    struct.pack_into("<i", m, 6, round(lon * 1e7))
    return bytes(m)


def pack(*msgs):
    return bytes([0xF2, 0x19, len(msgs)]) + b"".join(msgs)


def unknown_location():
    """Every field set to the standard's "unknown" marker."""
    m = bytearray(location(lat=0, lon=0))
    m[1] = (2 << 4) | 0b11                       # airborne, E/W bit, speed multiplier
    m[2], m[3], m[4] = 181, 255, 126             # direction 361, speeds unknown
    m[13:19] = bytes(6)
    return bytes(m)


def parse(*msgs):
    return OpenDroneIDParser().parse(pack(*msgs))


# ── Parser ───────────────────────────────────────────────────────────────────

def test_unknown_markers_are_none():
    f = parse(basic_id(1, SERIAL), unknown_location())[0]
    assert [getattr(f, k) for k in LOCATION] == [None] * len(LOCATION)
    assert f.status == "airborne"


def test_real_zeros_stay_zero():
    f = parse(basic_id(1, SERIAL), location(height=0, speed=0, heading=0))[0]
    assert (f.height_agl, f.speed_h, f.speed_v, f.heading) == (0.0, 0.0, 0.0, 0.0)
    f = parse(basic_id(1, SERIAL), location(lat=0.0, lon=-100.0))[0]   # on the equator
    assert (f.lat, f.lon) == (0.0, -100.0)


def test_operator_without_position():
    f = parse(basic_id(1, SERIAL), system(0, 0))[0]
    assert (f.operator_lat, f.operator_lon) == (None, None)
    assert parse(basic_id(1, SERIAL), system())[0].operator_lat == pytest.approx(LAT)


def test_impossible_position_is_unknown():
    assert parse(basic_id(1, SERIAL), location(lat=95.0))[0].lat is None


def test_pack_without_an_id_is_reported():
    for msgs in [(location(),), (basic_id(0, b""), location()), (system(),)]:
        f, = parse(*msgs)
        assert f.drone_id == "" and f.has_data()
    assert parse(basic_id(0, b"")) == []              # nothing in it at all
    assert len(OpenDroneIDParser().parse(location())) == 1    # single message


def test_message_types():
    p = OpenDroneIDParser
    assert p.message_types(location()) == {MsgType.LOCATION}
    assert p.message_types(pack(basic_id(1, SERIAL), system())) == {MsgType.BASIC_ID, MsgType.SYSTEM}
    assert p.message_types(b"\x01") == set()


# ── Assembler: ageing and identity ───────────────────────────────────────────

@pytest.fixture
def asm():
    return RIDAssembler(publish_interval=0.0)


def feed(a, msg, now):
    return a.feed(MAC, msg, "bluetooth", now=now)


def test_location_expires_while_the_id_keeps_coming(asm):
    feed(asm, basic_id(1, SERIAL), 0.0)
    feed(asm, location(), 1.0)
    s = feed(asm, basic_id(1, SERIAL), 6.0)
    assert s.lat == pytest.approx(LAT) and s.location_age_s == 5.0
    s = feed(asm, basic_id(1, SERIAL), 12.0)
    assert [getattr(s, k) for k in LOCATION] == [None] * len(LOCATION)
    assert s.status == "undeclared" and s.height_type == "" and s.location_age_s is None
    assert feed(asm, location(), 13.0).location_age_s == 0.0


def test_operator_position_expires_separately(asm):
    feed(asm, basic_id(1, SERIAL), 0.0)
    feed(asm, system(), 1.0)
    assert feed(asm, location(), 20.0).operator_lat == pytest.approx(LAT)
    s = feed(asm, location(), 32.0)
    assert s.operator_lat is None and s.lat == pytest.approx(LAT)


def test_position_withdrawn_by_the_drone_is_not_kept(asm):
    feed(asm, basic_id(1, SERIAL), 0.0)
    feed(asm, location(), 1.0)
    assert feed(asm, unknown_location(), 2.0).lat is None


def test_another_drone_on_the_same_address_starts_clean(asm):
    for t, m in enumerate([basic_id(1, SERIAL), location(), system()]):
        feed(asm, m, float(t))
    s = feed(asm, basic_id(1, b"OTHERSERIAL"), 3.0)
    assert s.drone_id == "OTHERSERIAL"
    assert (s.lat, s.height_agl, s.operator_lat) == (None, None, None)
    # ...and gets its own position when both come in one pack
    s = feed(asm, pack(basic_id(1, b"THIRD"), location(lat=41.0)), 4.0)
    assert (s.drone_id, s.lat) == ("THIRD", 41.0)


def test_a_better_id_for_the_same_drone_keeps_its_position(asm):
    feed(asm, basic_id(2, CAA), 0.0)
    feed(asm, location(), 0.5)
    s = feed(asm, basic_id(1, SERIAL), 1.0)
    assert s.drone_id == SERIAL.decode() and s.lat == pytest.approx(LAT)
    assert feed(asm, basic_id(2, CAA), 1.5).lat == pytest.approx(LAT)


def test_transmitter_that_never_sends_an_id_is_published_after_a_while(asm):
    assert feed(asm, location(), 0.0) is None
    assert feed(asm, location(), 9.0) is None
    s = feed(asm, location(), 10.0)
    assert s.drone_id == "" and s.lat == pytest.approx(LAT)
    assert feed(asm, basic_id(1, SERIAL), 11.0).drone_id == SERIAL.decode()


def test_blank_transmitter_is_never_published(asm):
    assert [feed(asm, basic_id(0, b""), float(t)) for t in (0, 11, 22)] == [None] * 3


# ── Scanners ─────────────────────────────────────────────────────────────────

def _wifi():
    pub = MagicMock()
    gps = SimpleNamespace(lat=None, lon=None, alt=None)
    return WiFiNANScanner("wlan1", pub, gps, "KN-T", threading.Event()), pub


def test_wifi_publishes_and_counts_frames_without_an_id():
    s, pub = _wifi()
    for addr in ("aa:aa:aa:00:00:01", "aa:aa:aa:00:00:01", "aa:aa:aa:00:00:02"):
        pkt = MagicMock()
        pkt.__getitem__.return_value.addr2 = addr
        with patch.object(s, "_extract_beacon_rid_payload", return_value=pack(location())):
            s._process_beacon(pkt)
    # The repeat within the dedup window is skipped, another address isn't
    calls = [c.kwargs for c in pub.publish_detection.call_args_list]
    assert [(c["frame"].drone_id, c["src_addr"]) for c in calls] == [
        ("", "aa:aa:aa:00:00:01"), ("", "aa:aa:aa:00:00:02")]
    assert s.status()["detail"]["no_id_10m"] == 2 and s.status()["detail"]["rid_10m"] == 0


def test_wifi_publishes_id_only_with_unknown_rssi():
    s, pub = _wifi()
    with patch.object(s, "_extract_beacon_rid_payload", return_value=pack(basic_id(1, SERIAL))), \
         patch.object(s, "_extract_rssi", return_value=None):
        s._process_beacon(MagicMock())
    kw = pub.publish_detection.call_args.kwargs
    assert kw["rssi"] is None and kw["frame"].lat is None and kw["node_lat"] is None


def test_bluetooth_publishes_id_only():
    s, pub, _ = bt_scanner()
    s._handle_rid(MAC, None, service_body(basic_id(1, SERIAL)))
    assert pub.publish_detection.call_args.kwargs["frame"].height_agl is None


# ── Payload ──────────────────────────────────────────────────────────────────

def test_payload_sends_null_for_unknown(make):
    pub = make()
    pub._connected.set()
    frame = parse(basic_id(1, SERIAL), operator_id_empty())[0]
    pub.publish_detection("KN-T", "bluetooth", frame, None, MAC, None, None, None)
    start(pub)
    assert wait_for(lambda: sent(pub))
    m = sent(pub)[0]
    assert m["v"] == 2 and m["rssi"] is None
    assert m["node_position"] == {"lat": None, "lon": None, "alt": None}
    d = m["drone"]
    assert all(d[k] is None for k in (*LOCATION, "operator_id", "operator_lat", "description"))


# ── GPS ──────────────────────────────────────────────────────────────────────

@pytest.fixture
def clock(monkeypatch):
    c = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(gps_mod.time, "monotonic", lambda: c.now)
    return c


@pytest.fixture
def gps(tmp_path):
    return GPSDaemon(port="/dev/null", survey_state_path=tmp_path / "survey.json")


def _rmc(status="A"):
    return _nmea(f"GPRMC,123519,{status},4132.400,N,09607.800,W,000.0,000.0,281226,,")


def test_no_position_before_the_first_fix(gps, clock):
    gps._parse_nmea(_gga(qual="0"))
    assert (gps.lat, gps.lon, gps.alt, gps.has_fix) == (None, None, None, False)


@pytest.mark.parametrize("feed_fix", [
    lambda g: g._parse_nmea(_gga()),
    lambda g: g._parse_nav_pvt(_nav_pvt(317.9)),
    lambda g: g._parse_nmea(_rmc()),
])
def test_fix_expires_when_the_receiver_goes_quiet(gps, clock, feed_fix):
    feed_fix(gps)
    assert gps.has_fix
    clock.now += 14
    assert gps.has_fix
    clock.now += 2
    assert not gps.has_fix and gps.satellites == 0
    assert gps.lat == pytest.approx(41.54, abs=1e-3)      # last position is kept


def test_open_but_silent_port_reports_down(gps, clock):
    gps._port_open, gps._last_rx = True, clock.now
    gps._parse_nmea(_gga())
    assert gps.radio_status()["state"] == "running"
    clock.now += 20
    st = gps.radio_status()
    assert st["state"] == "down" and st["error"] == "no data from the receiver"


def test_lost_fix_says_for_how_long(gps, clock):
    gps._port_open = True
    gps._parse_nmea(_gga())
    clock.now += 300
    gps._last_rx = clock.now
    gps._parse_nmea(_gga(qual="0"))
    st = gps.radio_status()
    assert st["state"] == "degraded" and "no fix for 5 min" in st["error"]


def test_rmc_only_receiver_keeps_updating(gps, clock):
    for _ in range(30):
        gps._parse_nmea(_rmc())
        clock.now += 1
    assert gps.has_fix
    gps._parse_nmea(_rmc("V"))
    assert not gps.has_fix


def test_rmc_does_not_override_gga(gps, clock):
    gps._parse_nmea(_gga(qual="0"))
    gps._parse_nmea(_rmc())
    assert not gps.has_fix


def test_unplugged_receiver_loses_the_fix_and_recovers(gps, monkeypatch):
    """The fix used to stay "true" forever, and some errors ended the thread."""
    stop = threading.Event()
    seen = []

    class Port:
        def __init__(self, *a, **k):
            self.data = (_gga() + "\r\n").encode()
            self.error = [serial.SerialException("unplugged"), OSError(5, "I/O error"),
                          RuntimeWarning("termios.error")][len(seen)]

        def __enter__(self): return self
        def __exit__(self, *a): return False

        def read(self, n):
            if not self.data:
                seen.append(gps.has_fix)
                raise self.error
            out, self.data = self.data[:n], self.data[n:]
            return out

        def readline(self):
            out, self.data = self.data, b""
            return out

    after = []

    def detect(*a):
        if seen:
            after.append((gps.has_fix, gps.radio_status()["state"]))
        if len(seen) == 3:
            stop.set()
            raise RuntimeError("none")
        return "/dev/x", "usb"

    monkeypatch.setattr(gps_mod, "detect_gps_port", detect)
    monkeypatch.setattr(gps_mod, "_probe_ublox", lambda *a: False)
    monkeypatch.setattr(gps_mod.serial, "Serial", Port)
    monkeypatch.setattr(gps_mod.time, "sleep", lambda s: None)
    gps.run(stop)
    assert seen == [True] * 3 and after == [(False, "down")] * 3
