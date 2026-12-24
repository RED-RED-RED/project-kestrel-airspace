"""
ESP32-C5 sensor (scanner/c5.py, scanner/c5_radio.py): the serial client against
a fake board, the block detector replaying Tom's bench sweeps, and the scanner
publishing through to an rf_detection. No hardware.
"""
import threading
import zlib
from unittest.mock import MagicMock

import numpy as np
import pytest

from config.settings import NodeConfig, resolve_sdrs
from scanner import c5
from scanner.c5 import BandDetector, C5Scanner, band_steps
from scanner.c5_radio import C5Error, C5Radio, SAMPLES, floor_db, ofdm_score

rng = np.random.default_rng(7)


def noise(n=SAMPLES, sigma=3.0):
    return (sigma * (rng.normal(size=n) + 1j * rng.normal(size=n))).astype(np.complex64)


class FakeBoard:
    """Speaks the esp-sdr burst protocol. `level(mhz)` is the noise sigma there."""
    timeout = 5

    def __init__(self, level=lambda mhz: 3.0, info="C5SDR 6 burst 16380"):
        self.level, self.info = level, info
        self.mhz, self.out, self.corrupt, self.closed = 0, b"boot noise\n", False, False
        self.commands = []

    def write(self, data):
        for line in data.decode().split("\n"):
            if not line:
                continue
            self.commands.append(line)
            word, *args = line.split()
            if word == "SYNC":
                self.out += line.encode() + b"\n"
            elif word == "INFO":
                self.out += self.info.encode() + b"\n"
            elif word == "CAP16":
                x = noise(int(args[0]), self.level(self.mhz))
                iq = np.stack([x.real, -x.imag], -1).round().clip(-128, 127).astype(np.int8).tobytes()
                crc = zlib.crc32(iq) ^ (1 if self.corrupt else 0)
                self.out += f"DATA {args[0]} {crc:08x} 409\n".encode() + iq
            else:
                if word == "FREQ":
                    self.mhz = int(args[0])
                self.out += b"OK\n"

    def readline(self):
        line, sep, self.out = self.out.partition(b"\n")
        return line + sep

    def read(self, n):
        data, self.out = self.out[:n], self.out[n:]
        return data

    def close(self):
        self.closed = True


# ── Serial client ────────────────────────────────────────────────────────────

def test_open_tune_capture():
    board = FakeBoard()
    radio = C5Radio("fake", conn=board)
    radio.open()
    radio.tune(5800)
    assert board.mhz == 5800
    assert len(radio.capture()) == SAMPLES
    radio.close()
    assert board.closed


def test_only_receive_commands_are_sent():
    board = FakeBoard()
    radio = C5Radio("fake", conn=board)
    radio.open(); radio.tune(2440); radio.capture(); radio.close()
    assert {c.split()[0] for c in board.commands} <= {"SYNC", "INFO", "GAIN", "FREQ", "CAP16", "RELEASE"}


def test_wrong_board_and_bad_crc_are_errors():
    with pytest.raises(C5Error, match="S3SDR"):
        C5Radio("fake", conn=FakeBoard(info="S3SDR 6 burst 16380")).open()
    board = FakeBoard()
    radio = C5Radio("fake", conn=board)
    radio.open()
    board.corrupt = True
    with pytest.raises(C5Error, match="CRC"):
        radio.capture()


# ── Measurements ─────────────────────────────────────────────────────────────

def test_floor_follows_level_and_ignores_a_tone():
    quiet = floor_db(noise(sigma=3))
    assert floor_db(noise(sigma=9)) - quiet == pytest.approx(9.5, abs=1)
    tone = 60 * np.exp(2j * np.pi * 0.1 * np.arange(SAMPLES))
    assert floor_db(noise(sigma=3) + tone) - quiet < 1


def ofdm(fft, prefix, used, fs):
    """Random QPSK OFDM at sample rate fs, resampled to 20 MS/s."""
    symbols = []
    for _ in range(int(SAMPLES * fs / 20e6 / (fft + prefix)) + 3):
        s = np.zeros(fft, complex)
        k = np.r_[1:used + 1, fft - used:fft]
        s[k] = rng.choice([1, -1], len(k)) + 1j * rng.choice([1, -1], len(k))
        t = np.fft.ifft(s)
        symbols += [t[-prefix:], t]
    x = np.concatenate(symbols)
    spec, m = np.fft.fftshift(np.fft.fft(x)), int(round(len(x) * 20e6 / fs))
    pad = (m - len(x)) // 2
    x = np.fft.ifft(np.fft.ifftshift(np.pad(spec, (pad, m - len(x) - pad))))[:SAMPLES]
    return x / np.sqrt(np.mean(np.abs(x) ** 2)) * 20


def test_ofdm_score_separates_lte_like_from_wifi():
    lte = [ofdm_score(ofdm(1024, 72, 300, 15.36e6) + noise()) for _ in range(10)]
    wifi = [ofdm_score(ofdm(64, 16, 26, 20e6) + noise()) for _ in range(10)]
    empty = [ofdm_score(noise()) for _ in range(10)]
    assert min(lte) > 0.5
    assert max(wifi + empty) < 0.3


# ── Detector, on levels measured with an Avata 2 on the bench (Dec 2026) ─────

OFF = [[42.9, 42.6, 42.5, 42.7, 43.4, 42.6, 42.5, 46.4, 44.3, 46.2, 44.1, 42.4, 42.6, 42.2, 42.1, 41.7, 41.5, 41.4, 41.3, 41.2, 41.1, 41.3, 41.4, 41.4, 41.2, 41.3],
       [42.8, 42.8, 42.6, 42.7, 42.7, 43.2, 44.1, 46.4, 46.5, 46.9, 43.9, 42.7, 42.6, 42.7, 41.9, 41.8, 41.7, 41.5, 41.3, 41.3, 41.4, 41.3, 41.4, 41.4, 41.3, 41.3],
       [42.8, 42.5, 42.4, 42.8, 42.4, 42.7, 42.8, 45.4, 46.2, 46.7, 43.3, 42.5, 42.2, 42.4, 41.8, 41.7, 41.6, 41.3, 41.2, 41.6, 41.3, 41.5, 41.4, 41.3, 41.3, 41.3]]
ON = [[43.9, 43.0, 42.9, 43.2, 42.7, 43.4, 43.2, 45.5, 45.4, 44.6, 43.5, 44.3, 42.7, 46.8, 42.1, 44.2, 51.7, 43.1, 58.9, 56.9, 53.0, 52.9, 52.0, 46.9, 54.9, 43.4],
      [43.3, 42.9, 43.2, 43.0, 42.6, 42.6, 43.4, 44.4, 46.3, 46.0, 44.0, 43.2, 42.0, 42.1, 58.7, 55.4, 49.9, 56.5, 55.2, 54.2, 42.4, 54.4, 53.4, 48.1, 54.1, 41.4],
      [43.0, 43.1, 42.6, 43.1, 42.8, 43.8, 43.2, 43.8, 47.4, 45.2, 43.9, 42.3, 43.2, 43.2, 42.3, 43.4, 42.7, 57.6, 41.1, 56.9, 57.0, 46.5, 41.2, 41.3, 53.6, 42.6]]


def learned():
    det = BandDetector(band_steps("5g8"))
    for i in range(c5.LEARN_SWEEPS):
        assert det.update(OFF[i % 3], i) == []
    assert not det.learning
    return det


def test_bench_sweeps_drone_on_vs_off():
    det = learned()
    for i in range(30):
        assert det.update(OFF[i % 3], 100 + i) == []
    assert det.update(ON[0], 200) == []              # one sweep isn't enough
    blocks = det.update(ON[1], 210) or det.update(ON[2], 220)
    assert len(blocks) == 1
    assert 5790 <= blocks[0].low_mhz and blocks[0].high_mhz <= 5850
    assert blocks[0].rise_db > 8


def test_block_clears_after_the_drone_leaves():
    det = learned()
    for i in range(6):
        det.update(ON[i % 3], 200 + i)
    for i in range(c5.RECENT_SWEEPS):
        blocks = det.update(OFF[i % 3], 300 + i)
    assert blocks == []


def test_drone_in_view_is_not_learned_until_the_hold_limit():
    det = learned()
    for i in range(200):
        blocks = det.update(ON[i % 3], i)
    assert blocks                                    # still reported after 200 sweeps
    for i in range(200):
        blocks = det.update(ON[i % 3], 2 * c5.MAX_HOLD_S + i)
    assert blocks == []                              # permanent, so now background


def test_single_step_and_busy_steps_are_ignored():
    det = learned()
    spike = list(OFF[0]); spike[24] += 18
    assert not any(det.update(spike, 100 + i) for i in range(10))

    busy = BandDetector(band_steps("2g4"))           # Wi-Fi: levels swing by 9 dB
    for i in range(c5.LEARN_SWEEPS):
        busy.update([41 + 9 * (i % 3 == 0)] * 9, i)
    assert not any(busy.update([50] * 9, 100 + i) for i in range(10))


# ── Scanner ──────────────────────────────────────────────────────────────────

def test_scanner_publishes_below_the_alert_threshold(monkeypatch):
    monkeypatch.setattr(c5, "CAPTURES_PER_STEP", 1)
    drone = {"on": False}
    board = FakeBoard(level=lambda mhz: 12.0 if drone["on"] and 5800 <= mhz <= 5840 else 3.0)
    pub, stop = MagicMock(), threading.Event()
    scanner = C5Scanner(pub, MagicMock(), "KN-01", stop, bands=["5g8"])
    radio = C5Radio("fake", conn=board)
    radio.open()
    for _ in range(c5.LEARN_SWEEPS + 2):
        scanner._sweep(radio, "5g8")
    pub.publish_rf_detection.assert_not_called()
    drone["on"] = True
    for _ in range(3):
        scanner._sweep(radio, "5g8")
    signal = pub.publish_rf_detection.call_args.args[0]
    assert signal["signal_type"] == "wideband_rf" and signal["band"] == "5g8"
    assert 5800e6 <= signal["center_freq_hz"] <= 5840e6
    assert signal["confidence"] < 0.6                # server's rf_alert_min_confidence
    assert scanner.status()["detail"]["links_10m"] >= 1


def test_scanner_reports_down_and_retries(monkeypatch):
    stop, opens = threading.Event(), []

    class Broken:
        port = "fake"
        def open(self):
            opens.append(1)
            if len(opens) == 2:
                stop.set()
            raise C5Error("no ESP32 found on USB")
        def close(self): pass

    monkeypatch.setattr(c5, "RETRY_S", 0)
    scanner = C5Scanner(MagicMock(), MagicMock(), "KN-01", stop, radio=Broken())
    scanner.run()
    assert len(opens) == 2
    assert scanner.status()["state"] == "down"
    assert "no ESP32" in scanner.status()["error"]


def test_unusable_bands_are_reported():
    scanner = C5Scanner(MagicMock(), MagicMock(), "KN-01", threading.Event(), bands=["900"])
    scanner.run()
    assert scanner.status()["state"] == "down"


def test_settings_pass_the_port_through():
    cfg = NodeConfig()
    cfg.sdrs = [{"backend": "esp32c5", "port": "/dev/ttyACM1", "bands": ["5g8"]}, {"backend": "esp32c5"}]
    first, second = resolve_sdrs(cfg)
    assert first["port"] == "/dev/ttyACM1" and first["bands"] == ["5g8"]
    assert second["port"] is None
