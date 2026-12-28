"""Drones that send Remote ID without a drone ID (analysis/unidentified.py)."""

import time

import pytest

from analysis.threat_scoring import ThreatScorer
from analysis.unidentified import Identifier, is_unidentified
from core.config import Settings
from models.schemas import DetectionEvent
from mqtt import alert_engine
from mqtt.alert_engine import AlertEngine
from test_late_messages import sub, sql        # noqa: F401  (sub is a fixture)

A, B = "aa:bb:cc:00:00:01", "aa:bb:cc:00:00:02"
CONTACT_A = "UNID-AABBCC000001"
T0 = time.time()


def event(t=0.0, id="", addr=A, node="KN-01", **drone):
    return DetectionEvent(
        v=2, node_id=node, transport="wifi_beacon", rssi=-60, src_addr=addr,
        node_position={"lat": 40.0, "lon": -100.0, "alt": 300.0}, ts=T0 + t,
        drone={"id": id, "id_type": "serial_number" if id else "", "lat": 40.0, "lon": -100.0, **drone})


def resolve(idn, *a, **kw):
    e = event(*a, **kw)
    return e.drone.id if idn.resolve(e) else None


# ── Which contact ────────────────────────────────────────────────────────────

def test_contact_appears_once_it_keeps_sending_without_an_id():
    idn = Identifier()
    assert [resolve(idn, t) for t in (0, 3, 5, 8)] == [None, None, CONTACT_A, CONTACT_A]


def test_blank_id_counts_as_none():
    idn = Identifier()
    resolve(idn, 0, id="   ")
    assert resolve(idn, 6, id="   ") == CONTACT_A


def test_stray_broadcasts_far_apart_are_not_a_contact():
    idn = Identifier()
    assert [resolve(idn, t) for t in (0, 100, 200)] == [None] * 3


def test_incomplete_broadcast_belongs_to_the_drone_on_that_address():
    idn = Identifier()
    resolve(idn, 0, id="D1")
    e = event(20)
    assert idn.resolve(e) and (e.drone.id, e.drone.id_type) == ("D1", "serial_number")
    # ...but not once it has gone without its ID for a while
    assert [resolve(idn, t) for t in (40, 46)] == [None, CONTACT_A]


def test_each_address_is_its_own_contact():
    idn = Identifier()
    for t in (0, 6):
        ids = [resolve(idn, t, addr=x) for x in (A, B)]
    assert ids == [CONTACT_A, "UNID-AABBCC000002"]


@pytest.mark.parametrize("addr", ["", "00:00:00:00:00:00"])
def test_without_an_address_there_is_one_contact_per_node(addr):
    idn = Identifier()
    resolve(idn, 0, id="D1", addr=addr)        # says nothing about the others
    resolve(idn, 0, addr=addr)
    assert resolve(idn, 6, addr=addr) == "UNID-KN-01"


def test_contact_that_turns_out_to_have_an_id():
    idn = Identifier()
    resolve(idn, 0), resolve(idn, 6)
    e = event(7, id="D1")
    assert idn.resolve(e) and idn.now_identified(e) == CONTACT_A
    assert idn.now_identified(e) is None


# ── Storage ──────────────────────────────────────────────────────────────────

def payload(ago, id=""):
    return {"v": 2, "node_id": "KN-01", "transport": "wifi_beacon", "src_addr": A,
            "node_position": {"lat": 40.0, "lon": -100.0, "alt": 300.0},
            "ts": time.time() - ago, "queued_s": ago,
            "drone": {"id": id, "lat": 40.0, "lon": -100.0, "operator_id": "OP-12345"}}


async def test_contact_is_stored_and_later_linked_to_its_id(sub):
    await sub._dispatch("kestrel/KN-01/detection", payload(10))
    assert sql(sub) == ""
    await sub._dispatch("kestrel/KN-01/detection", payload(2))
    upsert = next(c.args for c in sub.conn.execute.call_args_list if "INSERT INTO drone_tracks" in c.args[0])
    assert CONTACT_A in upsert and "unidentified" in upsert
    await sub._dispatch("kestrel/KN-01/detection", payload(0, id="D1"))
    link = next(c.args for c in sub.conn.execute.call_args_list if "SET identified_as" in c.args[0])
    assert link[1:] == (CONTACT_A, "D1")


# ── Alerts and score ─────────────────────────────────────────────────────────

@pytest.fixture
def alerts(monkeypatch):
    eng = AlertEngine(Settings())
    sent = []

    async def emit(a):
        sent.append(a)
    eng._emit = emit
    now = [T0]
    monkeypatch.setattr(alert_engine.time, "time", lambda: now[0])

    async def hear(t, addr=A, prev_seen=None, node="KN-01", agl=5.0):
        now[0] = T0 + t
        e = event(t, id="UNID-" + addr.replace(":", "").upper(), node=node,
                  agl_m=agl, agl_src="rid", speed_h=45.0, operator_lat=41.0, operator_lon=-100.0)
        await eng.evaluate(e, prev_seen=prev_seen)
        got = [(a["category"], a["level"]) for a in sent]
        sent.clear()
        return got
    hear.sent = sent
    return hear


MEDIUM, HIGH = [("unidentified_drone", "medium")], [("unidentified_drone", "high")]


async def test_one_alert_then_another_when_it_climbs(alerts):
    assert await alerts(0) == MEDIUM           # and no speed, operator or new-drone alerts
    assert await alerts(1, prev_seen=T0) == []
    assert await alerts(2, prev_seen=T0 + 1, agl=35.0) == HIGH
    assert await alerts(3, prev_seen=T0 + 2, agl=5.0) == []
    assert await alerts(4, prev_seen=T0 + 3, agl=35.0) == []


async def test_changing_address_does_not_alert_each_time(alerts):
    assert await alerts(0, agl=50.0) == HIGH
    assert await alerts(60, addr=B, agl=50.0) == []
    assert await alerts(61, addr=B, node="KN-02", agl=50.0) == HIGH      # another place
    # One that was held back still alerts if it stays
    assert await alerts(100, addr="aa:bb:cc:00:00:03") == []
    assert await alerts(601, addr="aa:bb:cc:00:00:03", prev_seen=T0 + 600) == MEDIUM


async def test_contact_that_comes_back_alerts_again(alerts):
    assert await alerts(0) == MEDIUM
    assert await alerts(2000, prev_seen=T0) == MEDIUM


async def test_no_repeat_after_a_server_restart(alerts):
    assert await alerts(0, prev_seen=T0 - 5) == []
    assert await alerts(1, prev_seen=T0, agl=50.0) == HIGH


@pytest.mark.parametrize("agl,level", [(None, "medium"), (5.0, "medium"), (30.0, "high")])
def test_score_is_at_least_medium(agl, level):
    row = {"drone_id": CONTACT_A, "operator_id": "OP-12345", "ua_type": "helicopter_or_mr",
           "agl_m": agl, "description": "x"}
    assert ThreatScorer().score(row, None).level == level
    assert ThreatScorer().score({**row, "drone_id": "D1"}, None).level == "low"


def test_is_unidentified():
    assert is_unidentified(CONTACT_A) and not is_unidentified("1581F") and not is_unidentified(None)
