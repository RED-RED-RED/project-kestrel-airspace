"""Outbound MQTT queue: outages, overflow, ordering, and message age."""

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import paho.mqtt.client as mqtt
import pytest

from config.settings import NodeConfig
from publisher import mqtt_client
from publisher.mqtt_client import MQTTPublisher

GPS = SimpleNamespace(lat=40.0, lon=-100.0, alt=300.0, has_fix=True, satellites=9,
                      signal=lambda: (12, 40))


@pytest.fixture
def make():
    made = []

    def _make(size=1000, rc=mqtt.MQTT_ERR_SUCCESS):
        cfg = NodeConfig()
        cfg.node_id = "KN-T"
        cfg.max_queue_size = size
        with patch("publisher.mqtt_client.mqtt.Client", return_value=MagicMock()):
            pub = MQTTPublisher(cfg)
        pub._client.publish.return_value = SimpleNamespace(rc=rc)
        made.append(pub)
        return pub

    yield _make
    for pub in made:
        pub._stop.set()


def start(pub):
    t = threading.Thread(target=pub._drain_queue, daemon=True)
    t.start()
    return t


def sent(pub):
    return [json.loads(c.args[1]) for c in pub._client.publish.call_args_list]


def wait_for(check, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        time.sleep(0.01)
    return False


def test_full_queue_drains_in_order_after_an_outage(make):
    """The worker used to block putting its message back into the full queue."""
    pub = make(size=5)
    worker = start(pub)
    pub._enqueue("t", {"n": 0})
    assert wait_for(lambda: not pub._q)         # the worker holds message 0
    for n in range(1, 6):
        pub._enqueue("t", {"n": n})
    time.sleep(1.2)                             # still offline, queue full
    assert worker.is_alive() and not sent(pub)
    pub._connected.set()
    assert wait_for(lambda: len(sent(pub)) == 6)
    assert [m["n"] for m in sent(pub)] == [0, 1, 2, 3, 4, 5]


def test_worker_stops_during_an_outage(make):
    pub = make()
    worker = start(pub)
    pub._enqueue("t", {})
    pub._stop.set()
    worker.join(timeout=3)
    assert not worker.is_alive()


def test_many_producers_never_raise_and_drops_are_counted(make):
    pub = make(size=3)
    errors = []

    def produce():
        try:
            for n in range(500):
                pub._enqueue("t", {"n": n})
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=produce) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(pub._q) == 3
    assert pub._dropped == 8 * 500 - 3


def test_overflow_drops_snapshots_before_detections(make):
    pub = make(size=3)
    pub._enqueue("detection", {"n": 1})
    pub.publish_aircraft([], GPS)
    pub._enqueue("detection", {"n": 2})
    pub._enqueue("detection", {"n": 3})
    assert [m.payload.get("n") for m in pub._q] == [1, 2, 3]
    pub._enqueue("detection", {"n": 4})         # no snapshot left: oldest goes
    assert [m.payload.get("n") for m in pub._q] == [2, 3, 4]


def test_old_snapshots_are_not_replayed_but_detections_are(make):
    pub = make()
    pub.publish_aircraft([], GPS)
    pub.send_heartbeat(GPS)
    pub._enqueue("detection", {"n": 1})
    for m in pub._q:
        m.queued_at -= mqtt_client.SNAPSHOT_MAX_AGE_S + 1
    pub.publish_aircraft([{"icao": "a1"}], GPS)
    pub._connected.set()
    start(pub)
    assert wait_for(lambda: len(sent(pub)) == 2)
    time.sleep(0.05)
    old, fresh = sent(pub)
    assert old["n"] == 1 and old["queued_s"] >= 61
    assert fresh["aircraft"] == [{"icao": "a1"}] and fresh["queued_s"] < 5


def test_qos0_is_retried_when_the_link_drops_mid_send(make):
    pub = make()
    pub._client.publish.side_effect = [SimpleNamespace(rc=mqtt.MQTT_ERR_NO_CONN),
                                       SimpleNamespace(rc=mqtt.MQTT_ERR_SUCCESS)]
    pub._enqueue("t", {"n": 1}, qos=0)
    pub._connected.set()
    start(pub)
    assert wait_for(lambda: len(sent(pub)) == 2)


def test_qos1_is_left_to_paho_when_the_link_drops_mid_send(make):
    pub = make(rc=mqtt.MQTT_ERR_NO_CONN)        # paho has queued it for resend
    pub._enqueue("t", {"n": 1}, qos=1)
    pub._connected.set()
    start(pub)
    time.sleep(0.8)
    assert len(sent(pub)) == 1


def test_bad_payload_does_not_kill_the_worker(make):
    pub = make()
    pub._enqueue("t", {"n": object()})
    pub._enqueue("t", {"n": 2})
    pub._connected.set()
    start(pub)
    assert wait_for(lambda: [m["n"] for m in sent(pub)] == [2])


def test_heartbeat_reports_queue_depth_and_drops(make):
    pub = make(size=2)
    for n in range(4):
        pub._enqueue("t", {"n": n})
    pub.send_heartbeat(GPS)
    assert pub._q[-1].payload["mqtt"] == {"queued": 2, "dropped": 2}
