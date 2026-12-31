"""
tests/test_gps.py
=================
Unit tests for GPS auto-detection, UBX message construction and
parsing, and NMEA validation.

All tests run without real hardware — serial.Serial is mocked throughout.
"""

import struct
import threading
import time
from unittest.mock import MagicMock, patch, call

import pytest

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from publisher.gps import (
    GPSDaemon,
    _probe_port,
    build_ubx,
    build_ubx_cfg_enable,
    build_ubx_cfg_msg,
    detect_gps_port,
    is_valid_nmea,
    _ubx_checksum,
    UBX_SYNC1, UBX_SYNC2,
    UBX_CLASS_NAV, UBX_CLASS_CFG,
    UBX_CFG_MSG, UBX_CFG_PRT, UBX_CFG_VALSET, CFG_ITFM_ENABLE,
    UBX_NAV_STATUS, UBX_NAV_PVT,
    UBX_CLASS_MON, UBX_MON_RF,
)


# ── NMEA validation ────────────────────────────────────────────────────────

class TestNMEAValidation:

    def test_valid_gga(self):
        line = "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47"
        assert is_valid_nmea(line) is True

    def test_valid_rmc(self):
        line = "$GPRMC,220516,A,5133.82,N,00042.24,W,173.8,231.8,130694,004.2,W*70"
        assert is_valid_nmea(line) is True

    def test_empty_string(self):
        assert is_valid_nmea("") is False

    def test_no_dollar(self):
        assert is_valid_nmea("GPGGA,123519,4807.038,N") is False

    def test_ubx_binary_not_valid(self):
        assert is_valid_nmea("\xb5\x62garbage") is False

    def test_truncated_nmea(self):
        # Malformed sentence — unknown talker type that pynmea2 cannot parse
        assert is_valid_nmea("$XXXXX,not,valid,nmea,data") is False


# ── UBX frame construction ─────────────────────────────────────────────────

class TestUBXFrameConstruction:

    def test_build_ubx_sync_bytes(self):
        frame = build_ubx(0x06, 0x01, b"\xAA\xBB")
        assert frame[0] == UBX_SYNC1
        assert frame[1] == UBX_SYNC2

    def test_build_ubx_class_and_id(self):
        frame = build_ubx(0x06, 0x71, b"")
        assert frame[2] == 0x06
        assert frame[3] == 0x71

    def test_build_ubx_length_field(self):
        payload = b"\x01\x02\x03\x04"
        frame = build_ubx(0x01, 0x03, payload)
        length = struct.unpack_from("<H", frame, 4)[0]
        assert length == 4

    def test_build_ubx_empty_payload(self):
        frame = build_ubx(0x0A, 0x04, b"")
        # sync(2) + class(1) + id(1) + len(2) + checksum(2) = 8 bytes
        assert len(frame) == 8

    def test_build_ubx_checksum_is_correct(self):
        """Recompute checksum from frame and verify it matches."""
        frame = build_ubx(0x06, 0x01, b"\x01\x03\x01\x01\x01\x01\x01\x01")
        body  = frame[2:-2]
        ck_a, ck_b = _ubx_checksum(body)
        assert frame[-2] == ck_a
        assert frame[-1] == ck_b

    def test_cfg_msg_payload_size(self):
        """UBX-CFG-MSG payload should be 8 bytes: 2 ids + 6 rates."""
        frame = build_ubx_cfg_msg(UBX_CLASS_NAV, UBX_NAV_STATUS, rate=1)
        length = struct.unpack_from("<H", frame, 4)[0]
        assert length == 8

    def test_cfg_msg_encodes_class_and_id(self):
        frame = build_ubx_cfg_msg(0x01, 0x03, rate=1)
        payload_start = 6
        assert frame[payload_start]     == 0x01  # msg class
        assert frame[payload_start + 1] == 0x03  # msg id

    def test_cfg_msg_rate_applied_to_all_ports(self):
        frame = build_ubx_cfg_msg(0x01, 0x03, rate=5)
        payload = frame[6:-2]
        rates = payload[2:]   # skip class/id
        assert list(rates) == [5, 5, 5, 5, 5, 5]

    def test_enable_item_frame(self):
        """Byte for byte what pyubx2 builds for the same request."""
        assert build_ubx_cfg_enable(CFG_ITFM_ENABLE) == bytes.fromhex(
            "b562068a0900000100000d00411001f956")


# ── Port auto-detection ────────────────────────────────────────────────────

class TestPortAutoDetect:

    def _make_nmea_serial(self, nmea_line: str):
        """Build a mock serial.Serial that yields one NMEA line on readline()."""
        mock_ser = MagicMock()
        mock_ser.__enter__ = MagicMock(return_value=mock_ser)
        mock_ser.__exit__ = MagicMock(return_value=False)
        mock_ser.readline.return_value = (nmea_line + "\r\n").encode("ascii")
        return mock_ser

    def test_configured_port_tried_first(self):
        """Configured port is probed before falling through candidates."""
        gga = "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47"
        mock_ser = self._make_nmea_serial(gga)
        with patch("publisher.gps.serial.Serial", return_value=mock_ser):
            port, mode = detect_gps_port("/dev/ttyACM0", 9600, "usb")
        assert port == "/dev/ttyACM0"
        assert mode == "usb"

    def test_falls_through_to_next_candidate(self):
        """If first port fails, next candidate is tried."""
        gga = "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47"

        call_count = [0]
        def fake_serial(port, baud, timeout):
            call_count[0] += 1
            if "/dev/ttyACM0" in port:
                raise OSError("not found")
            m = MagicMock()
            m.__enter__ = MagicMock(return_value=m)
            m.__exit__  = MagicMock(return_value=False)
            m.readline.return_value = (gga + "\r\n").encode("ascii")
            return m

        with patch("publisher.gps.serial.Serial", side_effect=fake_serial):
            port, mode = detect_gps_port("/dev/ttyACM0", 9600, "usb")

        assert port == "/dev/ttyACM1"
        assert mode == "usb"

    def test_uart_port_detected_as_uart_mode(self):
        """UART fallback port returns mode='uart'."""
        gga = "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47"

        def fake_serial(port, baud, timeout):
            if port != "/dev/ttyAMA0":
                raise OSError("not found")
            m = MagicMock()
            m.__enter__ = MagicMock(return_value=m)
            m.__exit__  = MagicMock(return_value=False)
            m.readline.return_value = (gga + "\r\n").encode("ascii")
            return m

        with patch("publisher.gps.serial.Serial", side_effect=fake_serial):
            port, mode = detect_gps_port("/dev/ttyACM0", 9600, "usb")

        assert port == "/dev/ttyAMA0"
        assert mode == "uart"

    def test_no_port_found_raises(self):
        """RuntimeError when no candidate yields valid NMEA."""
        with patch("publisher.gps.serial.Serial", side_effect=OSError("not found")):
            with pytest.raises(RuntimeError, match="No GPS found"):
                detect_gps_port("/dev/ttyACM0", 9600, "usb")

    def test_non_nmea_port_raises_oserror_falls_through(self):
        """Port that raises OSError is skipped; next valid port is accepted."""
        gga = "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47"

        def fake_serial(port, baud, timeout):
            if port == "/dev/ttyACM0":
                raise OSError("device not found")
            m = MagicMock()
            m.__enter__ = MagicMock(return_value=m)
            m.__exit__  = MagicMock(return_value=False)
            m.readline.return_value = (gga + "\r\n").encode("ascii")
            return m

        with patch("publisher.gps.serial.Serial", side_effect=fake_serial):
            port, _ = detect_gps_port("/dev/ttyACM0", 9600, "usb")
        assert port == "/dev/ttyACM1"


# ── GPSDaemon UBX parsing ──────────────────────────────────────────────────

class TestGPSDaemonUBXParsing:

    def _daemon(self, tmp_path=None):
        return GPSDaemon()

    def test_nav_status_ok_state(self):
        d = self._daemon()
        # UBX-NAV-STATUS layout: iTOW(I4) gpsFix(B) flags(B) fixStat(B) flags2(B) ...
        # flags2 = 0b00001000 → bits 3-4 = spoofDetState=1 (ok)
        # Arguments: iTOW=0, gpsFix=3, flags=0, fixStat=0, flags2=0b00001000, ttff=0, msss=0
        payload = struct.pack("<IBBBBIi", 0, 3, 0, 0, 0b00001000, 0, 0)
        d._parse_nav_status(payload)
        assert d.spoofing_state == "ok"

    @staticmethod
    def _mon_rf(*jamming):
        blocks = b"".join(bytes([i, j]) + bytes(22) for i, j in enumerate(jamming))
        return bytes([0, len(jamming), 0, 0]) + blocks

    @pytest.mark.parametrize("raw,state", [(0, "unknown"), (1, "ok"), (2, "warning"), (3, "critical")])
    def test_mon_rf_jamming_state(self, raw, state):
        d = self._daemon()
        d._handle_ubx(UBX_CLASS_MON, UBX_MON_RF, self._mon_rf(raw))
        assert d.jamming_state == state

    def test_mon_rf_worst_band_counts(self):
        d = self._daemon()
        d._parse_mon_rf(self._mon_rf(1, 3))
        assert d.jamming_state == "critical"

    def test_mon_rf_short_or_empty_ignored(self):
        d = self._daemon()
        for payload in (b"", b"\x00\x01", self._mon_rf(), self._mon_rf(3)[:4]):
            d._parse_mon_rf(payload)
        assert d.jamming_state is None

    def test_rtk_status_is_not_jamming(self):
        """NAV-STATUS bits 6-7 are the RTK status, once misread as jamming."""
        d = self._daemon()
        payload = bytearray(16)
        payload[7] = 0b11000000
        d._parse_nav_status(bytes(payload))
        assert d.jamming_state is None

    def test_indicator_logged_on_change_only(self, caplog):
        d = self._daemon()
        with caplog.at_level("INFO", logger="gps"):
            for raw in (1, 2, 2, 2, 1, 1):
                d._parse_mon_rf(self._mon_rf(raw))
        assert [r.levelname for r in caplog.records] == ["WARNING", "INFO"]

    def test_unplugged_receiver_drops_jamming(self):
        d = self._daemon()
        d._parse_mon_rf(self._mon_rf(3))
        d._port_down("read error")
        assert d.jamming_state is None

    def test_init_turns_the_jamming_monitor_on(self):
        ser = MagicMock()
        with patch("publisher.gps.time.sleep"):
            self._daemon()._init_ublox(ser)
        sent = [c.args[0] for c in ser.write.call_args_list]
        assert build_ubx_cfg_enable(CFG_ITFM_ENABLE) in sent
        assert build_ubx_cfg_msg(UBX_CLASS_MON, UBX_MON_RF) in sent

    def test_nav_status_spoofing_detected(self):
        d = self._daemon()
        payload = bytearray(16)
        payload[7] = 0b00010000  # spoofDetState=2 (spoofing) → bits 3-4=0b10
        d._parse_nav_status(bytes(payload))
        assert d.spoofing_state == "spoofing"

    def test_nav_status_too_short_ignored(self):
        d = self._daemon()
        d._parse_nav_status(b"\x00" * 8)
        assert d.jamming_state  is None
        assert d.spoofing_state is None

# ── Heartbeat extras ───────────────────────────────────────────────────────

class TestGPSDaemonHeartbeatExtras:

    def test_heartbeat_extras_keys(self):
        d = GPSDaemon()
        extras = d.heartbeat_extras()
        assert "detected_port"   in extras
        assert "gps_mode"        in extras
        assert "jamming_state"   in extras
        assert "spoofing_state"  in extras

    def test_heartbeat_extras_defaults(self):
        d = GPSDaemon(port="/dev/ttyACM0", mode="usb")
        extras = d.heartbeat_extras()
        assert extras["detected_port"]   == "/dev/ttyACM0"
        assert extras["gps_mode"]        == "usb"
        assert extras["jamming_state"]   is None
        assert extras["spoofing_state"]  is None


# ── GPS config passthrough (Bug 1 regression) ──────────────────────────────

class TestGPSDaemonConfigPassthrough:
    """
    Verify that GPSDaemon correctly stores auto_detect and mode when passed
    explicitly — these are the values agent.py now forwards from NodeConfig.
    """

    def test_auto_detect_false_stored(self):
        """GPSDaemon stores auto_detect=False as passed from config."""
        d = GPSDaemon(port="/dev/ttyACM0", baud=38400, mode="usb", auto_detect=False)
        assert d.auto_detect is False

    def test_auto_detect_true_stored(self):
        """GPSDaemon stores auto_detect=True as passed from config."""
        d = GPSDaemon(port="/dev/ttyACM0", baud=38400, mode="usb", auto_detect=True)
        assert d.auto_detect is True

    def test_mode_usb_stored(self):
        """GPSDaemon stores mode='usb' as passed from config."""
        d = GPSDaemon(port="/dev/ttyACM0", baud=38400, mode="usb", auto_detect=False)
        assert d.mode == "usb"

    def test_mode_uart_stored(self):
        """GPSDaemon stores mode='uart' as passed from config."""
        d = GPSDaemon(port="/dev/ttyAMA0", baud=9600, mode="uart", auto_detect=False)
        assert d.mode == "uart"


# ── _probe_port UBX-CFG-PRT injection (Bug 2 regression) ──────────────────

class TestProbePortUBXCFGPRT:
    """
    Verify that _probe_port sends UBX-CFG-PRT before attempting to read NMEA,
    and that it correctly handles a NEO-M9N returning UBX binary before NMEA.
    """

    _GGA = "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47"

    def _make_serial(self, readline_returns):
        mock_ser = MagicMock()
        mock_ser.__enter__ = MagicMock(return_value=mock_ser)
        mock_ser.__exit__  = MagicMock(return_value=False)
        mock_ser.readline.side_effect = [
            (line + "\r\n").encode("ascii") if isinstance(line, str) else line
            for line in readline_returns
        ]
        return mock_ser

    def test_write_called_before_readline(self):
        """UBX-CFG-PRT write happens before the first readline attempt."""
        mock_ser = self._make_serial([self._GGA])
        with patch("publisher.gps.serial.Serial", return_value=mock_ser), \
             patch("publisher.gps.time.sleep"):
            _probe_port("/dev/ttyACM0", 38400)

        call_names = [c[0] for c in mock_ser.method_calls]
        assert "write" in call_names
        assert "readline" in call_names
        assert call_names.index("write") < call_names.index("readline")

    def test_write_sends_ubx_cfg_prt_for_usb_port(self):
        """Written frame is UBX-CFG-PRT with portID=3 and outProtoMask=3."""
        mock_ser = self._make_serial([self._GGA])
        with patch("publisher.gps.serial.Serial", return_value=mock_ser), \
             patch("publisher.gps.time.sleep"):
            _probe_port("/dev/ttyACM0", 38400)

        frame = mock_ser.write.call_args_list[0][0][0]
        assert frame[2] == UBX_CLASS_CFG
        assert frame[3] == UBX_CFG_PRT
        payload = frame[6:-2]
        port_id, _, _, _, _, in_proto, out_proto, _, _ = struct.unpack("<BBHIIHHHH", payload)
        assert port_id   == 3   # USB
        assert out_proto == 3   # UBX+NMEA

    def test_returns_true_when_nmea_follows_ubx_binary(self):
        """Returns True when NMEA appears after initial UBX binary garbage."""
        mock_ser = self._make_serial([
            b"\xb5\x62\x01\x03\x10\x00garbage_ubx_binary",  # UBX frame
            self._GGA,                                        # valid NMEA follows
        ])
        with patch("publisher.gps.serial.Serial", return_value=mock_ser), \
             patch("publisher.gps.time.sleep"):
            result = _probe_port("/dev/ttyACM0", 38400)

        assert result is True

    def test_reset_input_buffer_called_after_sleep(self):
        """Input buffer is flushed after the 500ms wait to clear UBX binary."""
        mock_ser = self._make_serial([self._GGA])
        with patch("publisher.gps.serial.Serial", return_value=mock_ser), \
             patch("publisher.gps.time.sleep"):
            _probe_port("/dev/ttyACM0", 38400)

        call_names = [c[0] for c in mock_ser.method_calls]
        assert "reset_input_buffer" in call_names
        assert call_names.index("reset_input_buffer") < call_names.index("readline")


# ── UBX-NAV-PVT parsing ────────────────────────────────────────────────────

def _make_pvt_payload(
    fix_type: int = 3,
    num_sv:   int = 8,
    lat_deg:  float = 51.477928,
    lon_deg:  float = -0.001545,
    alt_mm:   int   = 65_000,
) -> bytes:
    """
    Build a minimal 36-byte NAV-PVT payload with the fields used by
    _parse_nav_pvt.  Fields not relevant to the handler are zeroed.

    Layout (first 36 bytes only):
      offset  0: iTOW      U4   (zeroed)
      offset  4–19:        16 bytes reserved/other fields (zeroed)
      offset 20: fixType   U1
      offset 21: flags     U1   (zeroed)
      offset 22: flags2    U1   (zeroed)
      offset 23: numSV     U1
      offset 24: lon       I4   degrees × 1e-7
      offset 28: lat       I4   degrees × 1e-7
      offset 32: height    I4   mm above ellipsoid
    """
    buf = bytearray(36)
    buf[20] = fix_type
    buf[23] = num_sv
    struct.pack_into("<i", buf, 24, int(round(lon_deg * 1e7)))
    struct.pack_into("<i", buf, 28, int(round(lat_deg * 1e7)))
    struct.pack_into("<i", buf, 32, alt_mm)
    return bytes(buf)


class TestNavPVTParsing:

    def _daemon(self):
        return GPSDaemon()

    def test_fix_type_3_sets_has_fix_true(self):
        """fix_type=3 (3D fix) should set _has_fix=True."""
        d = self._daemon()
        d._parse_nav_pvt(_make_pvt_payload(fix_type=3))
        assert d.has_fix is True

    def test_fix_type_4_sets_has_fix_true(self):
        """fix_type=4 (GNSS+dead reck) also counts as a valid fix."""
        d = self._daemon()
        d._parse_nav_pvt(_make_pvt_payload(fix_type=4))
        assert d.has_fix is True

    def test_fix_type_0_sets_has_fix_false(self):
        """fix_type=0 (no fix) must leave _has_fix=False."""
        d = self._daemon()
        d._parse_nav_pvt(_make_pvt_payload(fix_type=0))
        assert d.has_fix is False

    def test_fix_type_2_sets_has_fix_false(self):
        """fix_type=2 (2D fix — below threshold 3) must not set a valid fix."""
        d = self._daemon()
        d._parse_nav_pvt(_make_pvt_payload(fix_type=2))
        assert d.has_fix is False

    def test_lat_lon_decoded_correctly(self):
        """lat/lon I4 fields (degrees × 1e-7) are decoded to float degrees."""
        d = self._daemon()
        lat, lon = 51.477928, -0.001545
        d._parse_nav_pvt(_make_pvt_payload(fix_type=3, lat_deg=lat, lon_deg=lon))
        assert abs(d.lat - lat) < 1e-6
        assert abs(d.lon - lon) < 1e-6

    def test_altitude_decoded_from_mm_to_metres(self):
        """Height field (mm) is converted to metres."""
        d = self._daemon()
        d._parse_nav_pvt(_make_pvt_payload(fix_type=3, alt_mm=65_432))
        assert abs(d.alt - 65.432) < 0.001

    def test_num_sv_stored(self):
        """numSV field is stored on the daemon instance."""
        d = self._daemon()
        d._parse_nav_pvt(_make_pvt_payload(fix_type=3, num_sv=12))
        assert d.satellites == 12

    def test_payload_too_short_is_ignored(self):
        """Payloads shorter than 36 bytes must not raise and must not set fix."""
        d = self._daemon()
        d._parse_nav_pvt(b"\x00" * 35)   # one byte too short
        assert d.has_fix is False

    def test_payload_empty_is_ignored(self):
        """Empty payload must not raise."""
        d = self._daemon()
        d._parse_nav_pvt(b"")
        assert d.has_fix is False

    def test_fix_acquired_sets_fix_event(self):
        """_fix_event is set when a valid fix arrives."""
        d = self._daemon()
        assert not d._fix_event.is_set()
        d._parse_nav_pvt(_make_pvt_payload(fix_type=3))
        assert d._fix_event.is_set()

    def test_lost_fix_clears_has_fix(self):
        """Losing fix (fix_type=0 after fix_type=3) sets _has_fix back to False."""
        d = self._daemon()
        d._parse_nav_pvt(_make_pvt_payload(fix_type=3))
        assert d.has_fix is True
        d._parse_nav_pvt(_make_pvt_payload(fix_type=0))
        assert d.has_fix is False


# ── _handle_ubx NAV-PVT dispatch ───────────────────────────────────────────

class TestHandleUBXDispatch:

    def _daemon(self):
        return GPSDaemon()

    def test_handle_ubx_dispatches_nav_pvt(self):
        """_handle_ubx routes class=0x01 id=0x07 to _parse_nav_pvt."""
        d = self._daemon()
        payload = _make_pvt_payload(fix_type=3, lat_deg=42.0, lon_deg=-71.0)
        with patch.object(d, "_parse_nav_pvt") as mock_pvt:
            d._handle_ubx(UBX_CLASS_NAV, UBX_NAV_PVT, payload)
        mock_pvt.assert_called_once_with(payload)

    def test_handle_ubx_dispatches_nav_status(self):
        """_handle_ubx still routes 0x01/0x03 to _parse_nav_status."""
        d = self._daemon()
        with patch.object(d, "_parse_nav_status") as mock_status:
            d._handle_ubx(UBX_CLASS_NAV, UBX_NAV_STATUS, b"\x00" * 16)
        mock_status.assert_called_once()

    def test_handle_ubx_unknown_message_is_silently_ignored(self):
        """Unknown UBX class/id combinations must not raise."""
        d = self._daemon()
        d._handle_ubx(0xFF, 0xFF, b"\x00" * 10)   # no exception expected


# ── NodeConfig default baud rate ───────────────────────────────────────────

class TestNodeConfigDefaults:

    def test_default_gps_baud_is_38400(self):
        """Default gps_baud must be 38400 to match NEO-M9N USB default."""
        from config.settings import NodeConfig
        cfg = NodeConfig()
        assert cfg.gps_baud == 38400


# ── Node altitude is always HAE (no MSL/HAE flip between sources) ───────────

import struct as _struct
from functools import reduce as _reduce
from publisher.gps import GPSDaemon, gga_alt_hae


def _gga(alt_msl="345.0", geo_sep="-27.1", qual="1"):
    body = f"GPGGA,123519,4132.400,N,09607.800,W,{qual},08,0.9,{alt_msl},M,{geo_sep},M,,"
    cs = _reduce(lambda a, c: a ^ ord(c), body, 0)
    return f"${body}*{cs:02X}"


def _nav_pvt(alt_hae_m, fix_type=3):
    p = bytearray(92)
    p[20] = fix_type
    p[23] = 12
    _struct.pack_into("<i", p, 24, int(-96.13 * 1e7))
    _struct.pack_into("<i", p, 28, int(41.54 * 1e7))
    _struct.pack_into("<i", p, 32, int(round(alt_hae_m * 1000)))
    return bytes(p)


def _daemon(tmp_path):
    return GPSDaemon(port="/dev/null")


class TestNodeAltitudeHAE:
    def test_gga_alt_converted_to_hae(self):
        import pynmea2
        alt, is_hae = gga_alt_hae(pynmea2.parse(_gga("345.0", "-27.1")))
        assert is_hae and alt == pytest.approx(317.9)

    def test_gga_without_geo_sep_is_msl(self):
        import pynmea2
        alt, is_hae = gga_alt_hae(pynmea2.parse(_gga("345.0", "")))
        assert not is_hae and alt == pytest.approx(345.0)

    def test_gga_alone_gives_hae(self, tmp_path):
        d = _daemon(tmp_path)
        d._parse_nmea(_gga("345.0", "-27.1"))
        assert d.alt == pytest.approx(317.9)

    def test_pvt_and_gga_agree_no_flip(self, tmp_path):
        # The bug: PVT (HAE) and GGA (MSL) alternated each second, ~27 m apart.
        d = _daemon(tmp_path)
        readings = []
        for _ in range(3):
            d._parse_nav_pvt(_nav_pvt(317.9));  readings.append(d.alt)
            d._parse_nmea(_gga("345.0", "-27.1")); readings.append(d.alt)
        assert max(readings) - min(readings) < 0.05

    def test_msl_only_gga_ignored_once_pvt_running(self, tmp_path):
        d = _daemon(tmp_path)
        d._parse_nav_pvt(_nav_pvt(317.9))
        d._parse_nmea(_gga("345.0", ""))         # no separation -> MSL only
        assert d.alt == pytest.approx(317.9)     # stays HAE

    def test_msl_only_gga_used_when_no_ubx(self, tmp_path):
        d = _daemon(tmp_path)                    # non-u-blox receiver: best available
        d._parse_nmea(_gga("345.0", ""))
        assert d.alt == pytest.approx(345.0)


# ── Satellites heard / signal strength (NMEA GSV) ──────────────────────────

def _nmea(body):
    return f"${body}*{_reduce(lambda a, c: a ^ ord(c), body, 0):02X}"


class TestGsvSignal:
    def test_not_reported(self, tmp_path):
        assert _daemon(tmp_path).signal() == (None, None)

    def test_group_counts_only_received_satellites(self, tmp_path):
        d = _daemon(tmp_path)
        d._parse_nmea(_nmea("GPGSV,2,1,06,02,45,100,22,05,30,200,,07,10,050,18,09,05,010,"))
        assert d.signal() == (None, None)        # group not complete yet
        d._parse_nmea(_nmea("GPGSV,2,2,06,12,60,300,31,15,20,120,"))
        assert d.signal() == (3, 31)
        assert d.satellites == 0 and not d.has_fix

    def test_constellations_add_up_with_signal_id(self, tmp_path):
        # NMEA 4.11 (NEO-M9N) appends a signal ID; PRN 02 exists in both systems
        d = _daemon(tmp_path)
        d._parse_nmea(_nmea("GPGSV,1,1,01,02,45,100,22,1"))
        d._parse_nmea(_nmea("GAGSV,1,1,01,02,45,100,27,7"))
        d._parse_nmea(_nmea("GLGSV,1,1,00,1"))
        assert d.signal() == (2, 27)

    def test_same_satellite_on_two_signals_counts_once(self, tmp_path):
        d = _daemon(tmp_path)
        d._parse_nmea(_nmea("GPGSV,1,1,01,02,45,100,22,1"))
        d._parse_nmea(_nmea("GPGSV,1,1,01,02,45,100,19,6"))
        assert d.signal() == (1, 22)

    def test_hears_nothing(self, tmp_path):
        d = _daemon(tmp_path)
        d._parse_nmea(_nmea("GPGSV,1,1,00"))
        assert d.signal() == (0, None)

    def test_group_with_missing_message_ignored(self, tmp_path):
        d = _daemon(tmp_path)
        d._parse_nmea(_nmea("GPGSV,3,1,09,02,45,100,22"))
        d._parse_nmea(_nmea("GPGSV,3,3,09,12,60,300,31"))
        assert d.signal() == (None, None)

    def test_old_report_dropped(self, tmp_path):
        d = _daemon(tmp_path)
        d._parse_nmea(_nmea("GPGSV,1,1,01,02,45,100,22"))
        with patch("publisher.gps.time.monotonic", return_value=time.monotonic() + 60):
            assert d.signal() == (None, None)

    def test_radio_status_carries_signal(self, tmp_path):
        d = _daemon(tmp_path)
        d._parse_nmea(_nmea("GPGSV,1,1,01,02,45,100,22"))
        detail = d.radio_status()["detail"]
        assert (detail["sats"], detail["sats_heard"], detail["cno_max"]) == (0, 1, 22)

    def test_nmea_receiver_losing_fix_clears_used_count(self, tmp_path):
        d = _daemon(tmp_path)
        d._parse_nmea(_gga())
        assert d.satellites == 8
        d._parse_nmea(_gga(qual="0"))
        assert d.satellites == 0 and not d.has_fix
