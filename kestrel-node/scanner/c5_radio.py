"""
scanner/c5_radio.py
===================
Serial client and signal measurements for an ESP32-C5 used as a cheap
2.4 / 5.8 GHz receiver.

The board runs ESPARGOS esp-sdr firmware, flashed separately from
https://espargos.net/espsdr/app/flash.html, and answers a line protocol over
USB (docs/protocol.md in https://github.com/ESPARGOS/esp-sdr). Only tuning,
gain and capture commands are sent; nothing here asks it to transmit.

A capture is a short snapshot (0.4 ms here) with gaps between captures, and
gain isn't calibrated, so levels are relative dB and only comparable with
other captures from the same board at the same frequency.
"""

from __future__ import annotations

import time
import zlib
from typing import Optional

import numpy as np

ESPRESSIF_VID, USB_JTAG_PID = 0x303A, 0x1001     # the C5's native USB port
BAUD = 2_000_000
SAMPLE_RATE = 20e6
_RATE_CODE = 2                                   # 20 MS/s in the esp-sdr protocol
SAMPLES = 8192                                   # 0.41 ms at 20 MS/s
INBAND_HZ = 16e6                                 # part of the span we measure
_FFT = 1024


class C5Error(Exception):
    pass


def find_port(serial_number: Optional[str] = None) -> str:
    """The C5's serial port, by board serial (its MAC) or the only one attached."""
    from serial.tools import list_ports
    boards = [p for p in list_ports.comports()
              if p.vid == ESPRESSIF_VID and p.pid == USB_JTAG_PID]
    found = ", ".join(f"{p.device} (serial {p.serial_number})" for p in boards) or "none"
    if serial_number:
        for p in boards:
            if (p.serial_number or "").lower() == serial_number.lower():
                return p.device
        raise C5Error(f"no ESP32 with serial {serial_number}. Connected: {found}")
    if len(boards) != 1:
        raise C5Error("no ESP32 found on USB" if not boards else
                      f"several ESP32s found, set serial or port for each: {found}")
    return boards[0].device


class C5Radio:
    def __init__(self, port: Optional[str] = None, serial_number: Optional[str] = None,
                 gain: str = "HARDWARE", conn=None):
        self.port = port
        self.serial_number = serial_number
        self.gain = str(gain).upper()
        self._conn = conn                        # injected by tests

    def open(self) -> None:
        if self._conn is None:
            import serial
            self.port = self.port or find_port(self.serial_number)
            try:
                self._conn = serial.Serial(self.port, BAUD, timeout=5, write_timeout=5)
            except (OSError, ValueError) as e:
                raise C5Error(f"can't open {self.port}: {e}") from e
        self._sync()
        info = self._cmd("INFO")
        if not info.startswith("C5SDR"):
            raise C5Error(f"not an ESP32-C5 running esp-sdr (it answered {info!r})")
        self._ok("GAIN HARDWARE" if self.gain == "HARDWARE" else f"GAIN MANUAL {self.gain}")

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.write(b"RELEASE\n")
                conn.close()
            except Exception:
                pass

    def tune(self, mhz: int) -> None:
        self._ok(f"FREQ {int(mhz)}")
        self.capture()                           # first burst after a retune is unsettled

    def capture(self) -> np.ndarray:
        """One snapshot as complex64."""
        head = self._cmd(f"CAP16 {SAMPLES} {_RATE_CODE}").split()
        if len(head) < 3 or head[0] != "DATA" or int(head[1]) != SAMPLES:
            raise C5Error(f"capture refused: {' '.join(head) or 'no answer'}")
        raw = self._conn.read(SAMPLES * 2)
        if len(raw) != SAMPLES * 2:
            raise C5Error(f"short capture: {len(raw)} of {SAMPLES * 2} bytes")
        if zlib.crc32(raw) & 0xFFFFFFFF != int(head[2], 16):
            raise C5Error("capture failed its CRC check")
        a = np.frombuffer(raw, dtype=np.int8).astype(np.float32).reshape(-1, 2)
        return (a[:, 0] - 1j * a[:, 1]).astype(np.complex64)     # sent as (I, -Q)

    def _cmd(self, text: str) -> str:
        self._conn.write(text.encode("ascii") + b"\n")
        return self._conn.readline().decode("ascii", "replace").strip()

    def _ok(self, text: str) -> None:
        answer = self._cmd(text)
        if not answer or answer.startswith("ERR"):
            raise C5Error(f"{text}: {answer or 'no answer'}")

    def _sync(self, timeout_s: float = 10.0) -> None:
        """Opening the port can reset the board, so discard output up to our marker."""
        conn, old = self._conn, self._conn.timeout
        conn.timeout = 0.2
        try:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                marker = f"SYNC {time.monotonic_ns()}".encode()
                conn.write(b"\nRELEASE\n" + marker + b"\n")
                end = time.monotonic() + 1
                while time.monotonic() < end:
                    if conn.readline().strip() == marker:
                        return
        finally:
            conn.timeout = old
        raise C5Error("no answer. Is esp-sdr firmware flashed on the board?")


# ── Measurements ─────────────────────────────────────────────────────────────

def floor_db(iq: np.ndarray, fs: float = SAMPLE_RATE) -> float:
    """
    Median in-band power (relative dB). A signal has to fill at least half of
    the 16 MHz window to move it, so narrow signals and the board's own clock
    spurs don't, while 20 MHz-wide video links (and Wi-Fi) do.
    """
    n = len(iq) // _FFT
    seg = iq[: n * _FFT].reshape(n, _FFT)
    seg = (seg - seg.mean(axis=1, keepdims=True)) * np.hanning(_FFT)
    power = (np.abs(np.fft.fft(seg, axis=1)) ** 2).mean(axis=0)
    f = np.abs(np.fft.fftfreq(_FFT, 1 / fs))
    return float(10 * np.log10(np.median(power[(f <= INBAND_HZ / 2) & (f > 0.3e6)]) + 1e-12))


def ofdm_score(iq: np.ndarray, spacing_hz: float = 15e3, fs: float = SAMPLE_RATE) -> float:
    """
    How strongly a capture shows LTE-style OFDM with this subcarrier spacing:
    about 0.1 for noise, towards 1 for a clean strong match.

    Each such symbol starts with a copy of its own tail (the cyclic prefix), so
    the signal correlates with itself one symbol (66.7 us at 15 kHz) later, for
    the prefix length, once per symbol. Wi-Fi symbols are 3.2 or 12.8 us and
    shouldn't. DJI's DroneID bursts use this layout (NDSS 2023, Schiller et al.);
    whether the video links of current models do is not confirmed. LTE in the
    5 GHz band (LAA) would match as well.
    """
    useful = fs / spacing_hz
    prefix = int(round(useful * 144 / 2048))     # LTE normal cyclic prefix
    period = int(round(useful * (1 + 144 / 2048)))
    x = iq - iq.mean()
    # delay by a fractional number of samples: 66.7 us isn't a whole number
    f = np.fft.fftfreq(len(x))
    late = np.fft.ifft(np.fft.fft(x) * np.exp(2j * np.pi * f * useful))
    n = len(x) - int(np.ceil(useful))
    if n < 2 * period:
        return 0.0
    a, b = x[:n], late[:n]
    corr = a * np.conj(b)
    corr = corr - corr.mean()                    # a steady tone correlates everywhere
    energy = (np.abs(a) ** 2 + np.abs(b) ** 2) / 2
    rows = n // period
    fold = lambda v: v[: rows * period].reshape(rows, period).sum(axis=0)
    window = np.ones(prefix)
    wrap = lambda v: np.convolve(np.concatenate([v, v[: prefix - 1]]), window, "valid")
    local = wrap(fold(energy))
    # never judge on a quiet stretch: a short packet would score high by chance
    return float(np.max(np.abs(wrap(fold(corr))) / (np.maximum(local, local.mean()) + 1e-9)))
