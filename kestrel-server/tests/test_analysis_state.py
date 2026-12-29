"""Analysis reflects what is happening now: estimates, nodes, scores and RF links."""

import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from analysis import pipeline as pl
from analysis.pipeline import AnalysisPipeline
from analysis.rf_scoring import score_rf_contact
from analysis.threat_scoring import ThreatScorer
from analysis.trilateration import NodeObservation, TrilaterationEngine
from core.config import Settings
from models.schemas import DetectionEvent, RFDetectionEvent
from mqtt.alert_engine import AlertEngine
from mqtt.subscriber import _explains
from test_late_messages import sub        # noqa: F401  (a fixture)

T0 = time.time()
POS = {"lat": 40.0, "lon": -100.0, "alt": 300.0}


# ── Estimates: quality ───────────────────────────────────────────────────────

GOOD = [(40.0, -100.0), (40.01, -100.0), (40.0, -100.012)]
LINE = [(40.0, -100.0), (40.01, -100.0), (40.02, -100.0003)]


def estimate(spots, rssis=(-93, -96, -98)):
    e = TrilaterationEngine()
    for i, (lat, lon) in enumerate(spots):
        r = e.update("D1", 40.004, -100.004, NodeObservation(
            node_id=f"N{i}", node_lat=lat, node_lon=lon, node_alt=0.0, rssi=rssis[i], ts=time.time()))
    return r


def test_good_layout_is_not_flagged():
    assert estimate(GOOD).quality == "ok"


def test_nodes_in_a_line_are_flagged():
    assert estimate(LINE).quality == "poor_geometry"


def test_disagreeing_signals_are_flagged_and_the_raw_error_kept():
    r = estimate(GOOD, rssis=(-30, -30, -30))        # "10 m" from three nodes 1 km apart
    assert r.quality == "poor_fit"
    assert r.fit_error_m > 500 and r.est_radius_m == 500.0


@pytest.mark.parametrize("result", [
    SimpleNamespace(success=False, x=[0.0, 0.0], fun=1.0, message="maxiter"),
    SimpleNamespace(success=True, x=[float("nan"), 0.0], fun=1.0, message=""),
])
def test_failed_optimization_gives_no_estimate(result):
    with patch("scipy.optimize.minimize", return_value=result):
        assert estimate(GOOD) is None


def test_weak_estimate_counts_half():
    row = {"drone_id": "D1", "operator_id": "OP-12345"}
    ok, weak = (ThreatScorer().score(row, SimpleNamespace(mismatch_m=900.0, quality=q)).position_mismatch
                for q in ("ok", "poor_geometry"))
    assert weak == pytest.approx(ok / 2)


async def test_weak_mismatch_alerts_at_medium():
    p, sent = AnalysisPipeline(Settings()), []
    mlat = MagicMock(mismatch_m=900.0, spoof_confidence=0.9, broadcast_lat=40.0, broadcast_lon=-100.0,
                     est_lat=40.01, est_lon=-100.0, quality="poor_geometry")
    with patch.object(pl, "_insert_alert", AsyncMock(side_effect=lambda c, b, a: sent.append(a))):
        await p._maybe_alert(None, "D1", MagicMock(score=10), mlat, False)
    assert sent[0]["level"] == "medium" and "badly placed" in sent[0]["description"]


# ── Estimates: age ───────────────────────────────────────────────────────────

async def process(age_s):
    """One detection by a single node, with a stored estimate of this age."""
    p, conn = AnalysisPipeline(Settings()), AsyncMock()
    conn.fetchrow.return_value = {
        "drone_id": "D1", "survey_complete": False, "operator_id": "OP-12345", "pos_at": None,
        "mlat_mismatch_m": 900.0, "mlat_quality": "ok",
        "mlat_at": None if age_s is None else datetime.fromtimestamp(T0 - age_s, timezone.utc)}
    scores = []
    score = p._scorer.score
    p._scorer.score = lambda *a: scores.append(score(*a)) or scores[-1]
    await p.process(DetectionEvent(v=2, node_id="KN-01", transport="bluetooth", rssi=-60, ts=T0,
                                   node_position=POS, drone={"id": "D1", "lat": 40.0, "lon": -100.0}), conn)
    update = next(c.args[0] for c in conn.execute.await_args_list if "threat_score  " in c.args[0])
    return scores[0].position_mismatch, "mlat_lat = NULL" in update


async def test_recent_estimate_stays_in_the_score_and_on_the_card():
    factor, cleared = await process(10)
    assert factor > 0.9 and not cleared


@pytest.mark.parametrize("age_s", [31, 86400 * 21, None])       # None: from before mlat_at existed
async def test_old_estimate_is_dropped_from_both(age_s):
    assert await process(age_s) == (0.0, True)


# ── Nodes hearing a drone now ────────────────────────────────────────────────

def test_only_current_nodes_count():
    row = {"drone_id": "D1", "detecting_nodes": ["A", "B", "C"]}
    assert ThreatScorer().score({**row, "active_nodes": ["A"]}, None).single_node_only == 1.0
    assert ThreatScorer().score({**row, "active_nodes": ["A", "B", "C"]}, None).single_node_only == 0.0
    assert ThreatScorer().score(row, None).single_node_only == 0.0       # row from before


# ── Repeating the high score alert ───────────────────────────────────────────

def alerts(p, *steps, row=None):
    return [p._became_high("D1", score, T0 + t, row or {}) for t, score in steps]


def test_score_moving_around_the_threshold_alerts_once():
    p = AnalysisPipeline(Settings())
    assert alerts(p, (0, 65), (1, 71), (2, 68), (3, 72), (4, 61), (5, 75)) == [
        False, True, False, False, False, False]
    assert alerts(p, (6, 50), (7, 71)) == [False, True]


def test_high_drone_that_returns_alerts_again():
    p = AnalysisPipeline(Settings())
    assert alerts(p, (0, 80), (600, 80), (1499, 80), (2399, 80)) == [True, False, False, True]


def test_restart_does_not_repeat_the_alert():
    def row(ago):
        return {"threat_score": 80.0, "analysis_updated_at": datetime.fromtimestamp(T0 - ago, timezone.utc)}
    assert alerts(AnalysisPipeline(Settings()), (0, 80), row=row(5)) == [False]
    assert alerts(AnalysisPipeline(Settings()), (0, 80), row=row(5000)) == [True]


def test_drones_gone_for_long_are_forgotten():
    p = AnalysisPipeline(Settings())
    for i in range(1001):
        p._became_high(f"D{i}", 80, T0, {})
    p._became_high("late", 80, T0 + 5000, {})
    assert list(p._high_since_alert) == ["late"]


# ── RF links on several nodes ────────────────────────────────────────────────

def rf(signal_type="elrs_900", band="900", freq=915_000_000, node="KN-01"):
    return RFDetectionEvent(v=2, node_id=node, node_position=POS, ts=time.time(),
                            signal={"signal_type": signal_type, "band": band, "rssi": -60,
                                    "center_freq_hz": freq, "confidence": 0.9})


@pytest.mark.parametrize("event,other,same", [
    (rf(), {}, True),
    (rf(), {"center_freq_hz": 905_000_000}, True),                         # control links hop
    (rf(), {"est_lat": 41.0}, False),                                      # 110 km away
    (rf(), {"est_lat": None, "est_lon": None}, True),
    (rf("fpv_video_5g", "5g8", 5_800_000_000), {"center_freq_hz": 5_805_000_000}, True),
    (rf("fpv_video_5g", "5g8", 5_800_000_000), {"center_freq_hz": 5_700_000_000}, False),
    (rf("wideband_rf", "5g8", 5_800_000_000), {"center_freq_hz": 5_800_000_000}, False),   # maybe Wi-Fi
])
async def test_same_activity_on_two_nodes(sub, event, other, same):
    sub.conn.fetch.return_value = [{"last_node_id": "KN-02", "center_freq_hz": 915_000_000,
                                    "est_lat": 40.01, "est_lon": -100.0, **other}]
    nodes = await sub._nodes_hearing(sub.conn, event, "c1")
    assert nodes == (["KN-01", "KN-02"] if same else ["KN-01"])


def test_second_node_lets_a_900_mhz_link_alert():
    row = {"signal_type": "elrs_900", "band": "900", "correlated": False, "best_rssi": -60,
           "detecting_nodes": ["KN-01"], "detection_count": 20}
    assert score_rf_contact({**row, "active_nodes": ["KN-01"]}).level == "low"
    assert score_rf_contact({**row, "active_nodes": ["KN-01", "KN-02"]}).level == "medium"


# ── Possible Remote ID matches ───────────────────────────────────────────────

async def test_every_possible_match_is_counted(sub):
    sub.conn.fetch.return_value = [
        {"drone_id": "NEAR", "make": "DJI", "lat": 40.0, "lon": -100.0, "last_node_id": "KN-02"},
        {"drone_id": "NOPOS", "make": None, "lat": None, "lon": None, "last_node_id": "KN-01"}]
    near = await sub._rid_drones_near(sub.conn, rf())
    assert [(n["drone_id"], n["reason"]) for n in near] == [("NEAR", "nearby"), ("NOPOS", "same_node")]


@pytest.mark.parametrize("make,signal,explained", [
    ("DJI", "dji_ocusync", True), ("DJI", "elrs_2g", False),
    ("Autel", "dji_ocusync", False), (None, "elrs_2g", False)])
def test_what_a_make_explains(make, signal, explained):
    assert _explains({"make": make}, signal) is explained


# ── Uncertain links alert too ───────────────────────────────────────────────

@pytest.fixture
def heard():
    eng, sent = AlertEngine(Settings()), []

    async def emit(a):
        sent.append((a["category"], a["level"]))
    eng._emit = emit

    async def hear(event, t=0.0, active_s=70.0, correlated=False, explained=False):
        sent.clear()
        event = event.model_copy(update={"ts": T0 + t})
        threat = score_rf_contact({
            "signal_type": event.signal.signal_type, "band": event.signal.band, "best_rssi": -60,
            "correlated": correlated, "detection_count": 20, "active_nodes": ["KN-01"]})
        await eng.evaluate_rf(event, "c1", threat, correlated, "D1" if correlated else None,
                              active_s=active_s, explained=explained)
        return list(sent)
    return hear


UNCERTAIN = [("rf_uncertain", "medium")]


async def test_lasting_900_mhz_link_alerts_once_per_visit(heard):
    assert await heard(rf(), active_s=20) == []
    assert await heard(rf()) == UNCERTAIN
    assert await heard(rf(), t=800) == []
    assert await heard(rf(), t=1600) == []           # still there
    assert await heard(rf(), t=2600) == UNCERTAIN          # back after 15 minutes


async def test_link_near_a_compliant_drone(heard):
    link = rf("elrs_2g", "2g4", 2_440_000_000)
    assert await heard(link, correlated=True, explained=True) == []
    assert await heard(link, correlated=True) == UNCERTAIN


async def test_likely_meters_do_not_alert(heard):
    assert await heard(rf("lora_900")) == []


async def test_dark_24_ghz_link_still_alerts_as_before(heard):
    assert [c for c, _ in await heard(rf("elrs_2g", "2g4", 2_440_000_000), active_s=0)] == ["rf_no_rid"]
