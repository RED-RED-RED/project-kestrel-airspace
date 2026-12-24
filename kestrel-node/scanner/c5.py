"""
scanner/c5.py
=============
Looks for drone video links on 2.4 and 5.8 GHz with an ESP32-C5 (c5_radio.py).

How it decides
--------------
The board steps across each band and measures the background level at every
step. A video link is tens of MHz wide, so it lifts a block of neighbouring
steps. Each step is compared with its own recent history, and a block that
stays up over several sweeps is published as a "wideband_rf" contact.

What it can't do: tell a drone from other wide signals. Busy Wi-Fi lifts the
same steps. Confidence is therefore capped below the server's alert threshold
(rf_alert_min_confidence, 0.6): contacts show on the dashboard but don't raise
alerts. The OFDM score logged with each contact is there to find out whether
signal structure can separate the two; nothing acts on it yet.

Bench tool, also for Windows (stop the node agent first, one client at a time):
  python -m scanner.c5 --port COM9 --sweeps 5 --save drone_on.npz
"""

from __future__ import annotations

import argparse
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Optional

import numpy as np

from scanner.c5_radio import C5Error, C5Radio, floor_db, ofdm_score
from scanner.health import RadioHealth, flag_quiet

log = logging.getLogger("c5")

# (first, last, step) in MHz
BAND_PLAN = {"2g4": (2400, 2480, 10), "5g8": (5725, 5850, 5)}

CAPTURES_PER_STEP = 8
# A link is only on in part of the captures, so take a level that a quarter of
# them exceed; the middle one flips between "on" and "off" from sweep to sweep.
STEP_PERCENTILE = 75

MIN_RISE_DB = 6.0
SPREAD_FACTOR = 2.0          # steps that are often busy need a bigger rise
LEARN_SWEEPS = 30            # before anything is reported
HISTORY_SWEEPS = 720
RECENT_SWEEPS = 5
MIN_HITS = 2                 # of the recent sweeps, for a step to count as raised
MIN_BLOCK_MHZ = 15
MAX_HOLD_S = 1800            # signals on a band for this long become background
RETRY_S = 10.0
NOISE_DBM = -95.0            # thermal noise in 20 MHz plus a typical noise figure
MAX_CONFIDENCE = 0.55        # keep below the server's rf_alert_min_confidence


@dataclass
class Block:
    low_mhz: int             # first and last raised step
    high_mhz: int
    rise_db: float
    confidence: float

    @property
    def center_mhz(self) -> float:
        return (self.low_mhz + self.high_mhz) / 2


class BandDetector:
    """Learns the normal level at each step of one band and finds raised blocks."""

    def __init__(self, steps: list[int], learn_sweeps: int = LEARN_SWEEPS):
        self.steps = steps
        self.step_mhz = steps[1] - steps[0]
        self.learn_sweeps = learn_sweeps
        self._history = [deque(maxlen=HISTORY_SWEEPS) for _ in steps]
        self._recent: deque = deque(maxlen=RECENT_SWEEPS)     # rise per step, 0 = no hit
        self._active_since: Optional[float] = None
        self._learn_until = float("-inf")

    @property
    def learning(self) -> bool:
        return len(self._history[0]) < self.learn_sweeps

    def update(self, floors: list[float], now: float) -> list[Block]:
        """Feed one sweep (a level per step); returns the raised blocks."""
        if self.learning:
            self._remember(floors, set())
            return []
        rises = []
        for level, hist in zip(floors, self._history):
            mid, high = np.percentile(hist, [50, 90])
            rise = level - mid
            rises.append(rise if rise >= max(MIN_RISE_DB, SPREAD_FACTOR * (high - mid)) else 0.0)
        self._recent.append(rises)

        blocks, held = [], set()
        for idx in self._runs():
            blocks.append(self._block(idx))
            held.update(range(idx[0], idx[-1] + 1))
        # A link in progress must not teach us that it's normal, unless it
        # never goes away.
        if not blocks:
            self._active_since = None
        elif self._active_since is None:
            self._active_since = now
        elif now - self._active_since >= MAX_HOLD_S:
            # Learn it for a while, not just until the block first drops out:
            # a half-learned signal would come back and be held off again.
            self._learn_until = now + MAX_HOLD_S
            self._active_since = None
        self._remember(floors, set() if now < self._learn_until else held)
        return blocks

    def _remember(self, floors, skip):
        for i, (level, hist) in enumerate(zip(floors, self._history)):
            if i not in skip:
                hist.append(level)

    def _runs(self) -> list[list[int]]:
        """Groups of raised steps, allowing one missed step inside a group."""
        hits = (np.array(self._recent) > 0).sum(axis=0)
        runs: list[list[int]] = []
        for i in np.flatnonzero(hits >= MIN_HITS):
            if runs and i - runs[-1][-1] <= 2:
                runs[-1].append(int(i))
            else:
                runs.append([int(i)])
        return [r for r in runs if len(r) * self.step_mhz >= MIN_BLOCK_MHZ]

    def _block(self, idx: list[int]) -> Block:
        recent = np.array(self._recent)[:, idx]
        rise = float(np.median(recent[recent > 0]))
        seen = float((recent > 0).mean())
        return Block(self.steps[idx[0]], self.steps[idx[-1]], rise,
                     min(MAX_CONFIDENCE, 0.3 + 0.15 * seen + 0.01 * rise))


class C5Scanner:
    """Node scanner thread. Same shape as SDRScanner: run(), status()."""

    def __init__(self, publisher, gps, node_id: str, stop_event: threading.Event,
                 port: Optional[str] = None, serial: Optional[str] = None,
                 bands: Optional[list[str]] = None, radio: Optional[C5Radio] = None):
        self.publisher = publisher
        self.gps = gps
        self.node_id = node_id
        self.stop_event = stop_event
        self.port = port
        self.serial = serial
        self._radio = radio                      # injected by tests
        self.bands = [b for b in (bands or BAND_PLAN) if b in BAND_PLAN]
        self.detectors = {b: BandDetector(band_steps(b)) for b in self.bands}
        self._active: set[str] = set()
        self.health = RadioHealth(
            f"sdr_c5_{serial or port or '-'.join(self.bands)}", "sdr", "ESP32-C5",
            backend="esp32c5", serial=serial, port=port, bands=self.bands)

    def status(self) -> dict:
        snap = self.health.snapshot({"captures_per_min": "captures", "links_10m": "links"})
        return flag_quiet(snap, "captures_per_min", "no captures in the last minute")

    def run(self):
        if not self.bands:
            log.error("ESP32-C5 has no usable bands (2g4, 5g8). Scanner exiting.")
            self.health.down("no usable bands configured (2g4, 5g8)")
            return
        while not self.stop_event.is_set():
            radio = self._radio or C5Radio(self.port, self.serial)
            try:
                radio.open()
                self.health.set(port=radio.port)
                self.health.running()
                log.info(f"ESP32-C5 open on {radio.port}: bands {', '.join(self.bands)}. "
                         f"Learning background levels for {LEARN_SWEEPS} sweeps")
                while not self.stop_event.is_set():
                    for band in self.bands:
                        self._sweep(radio, band)
            except (C5Error, OSError, ValueError) as e:     # pyserial errors are OSErrors
                if self.health.state != "down":
                    log.error(f"ESP32-C5: {e}. Retrying every {RETRY_S:.0f} s")
                self.health.down(str(e))
            finally:
                radio.close()
            self.stop_event.wait(RETRY_S)

    def _sweep(self, radio: C5Radio, band: str):
        det = self.detectors[band]
        floors, loudest = [], []
        for mhz in det.steps:
            if self.stop_event.is_set():
                return
            level, captures = measure_step(radio, mhz)
            self.health.count("captures", len(captures))
            floors.append(level)
            loudest.append(max(captures, key=lambda c: float(np.vdot(c, c).real)))
        was_learning = det.learning
        blocks = det.update(floors, time.monotonic())
        if was_learning and not det.learning:
            log.info(f"ESP32-C5 {band}: background learned, now detecting")
        if not blocks and band in self._active:
            self._active.discard(band)
            log.info(f"Wideband signal on {band} gone")
        if blocks:
            # one contact per band, so report the strongest block
            best = max(blocks, key=lambda b: b.rise_db)
            near = min(range(len(det.steps)), key=lambda i: abs(det.steps[i] - best.center_mhz))
            self._publish(band, det, best, ofdm_score(loudest[near]))

    def _publish(self, band: str, det: BandDetector, block: Block, ofdm: float):
        signal = {
            "signal_type": "wideband_rf",
            "band": band,
            "center_freq_hz": int(block.center_mhz * 1e6),
            "bandwidth_hz": int((block.high_mhz - block.low_mhz + det.step_mhz) * 1e6),
            "rssi": round(NOISE_DBM + block.rise_db, 1),      # estimate, gain isn't calibrated
            "snr_db": round(block.rise_db, 1),
            "confidence": round(block.confidence, 2),
        }
        self.publisher.publish_rf_detection(signal, self.gps)
        self.health.count("links")
        level = log.debug if band in self._active else log.info
        level(f"Wideband signal {block.low_mhz}-{block.high_mhz} MHz, "
              f"+{block.rise_db:.0f} dB, ofdm15k={ofdm:.2f} (possible drone video, or Wi-Fi)")
        self._active.add(band)


def band_steps(band: str) -> list[int]:
    first, last, step = BAND_PLAN[band]
    return list(range(first, last + 1, step))


def measure_step(radio: C5Radio, mhz: int) -> tuple[float, list[np.ndarray]]:
    radio.tune(mhz)
    captures = [radio.capture() for _ in range(CAPTURES_PER_STEP)]
    return float(np.percentile([floor_db(c) for c in captures], STEP_PERCENTILE)), captures


# ── Bench tool ───────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description="Sweep with an ESP32-C5 and save raw captures")
    ap.add_argument("--port", help="e.g. COM9 or /dev/ttyACM1; default: the only ESP32 attached")
    ap.add_argument("--bands", nargs="+", choices=list(BAND_PLAN), default=list(BAND_PLAN))
    ap.add_argument("--sweeps", type=int, default=5)
    ap.add_argument("--save", help=".npz file for the raw captures")
    a = ap.parse_args()

    radio = C5Radio(a.port)
    saved = {}
    try:
        radio.open()
        print(f"ESP32-C5 on {radio.port}")
        for sweep in range(a.sweeps):
            t0 = time.monotonic()
            for band in a.bands:
                for mhz in band_steps(band):
                    level, caps = measure_step(radio, mhz)
                    score = max(ofdm_score(c) for c in caps)
                    print(f"sweep {sweep + 1}  {mhz} MHz  level {level:5.1f} dB  ofdm15k {score:.2f}")
                    if a.save:
                        iq = np.stack(caps)
                        saved[f"s{sweep}_{mhz}"] = np.stack([iq.real, iq.imag], -1).astype(np.int16)
            print(f"sweep {sweep + 1} took {time.monotonic() - t0:.1f} s")
    except (C5Error, OSError) as e:
        raise SystemExit(f"ESP32-C5: {e}")
    except KeyboardInterrupt:
        print("Stopped early.")
    finally:
        radio.close()
        if saved:
            np.savez_compressed(a.save, **saved)
            print(f"Saved {len(saved)} steps to {a.save}")


if __name__ == "__main__":
    main()
