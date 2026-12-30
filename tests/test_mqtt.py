"""Reconnect behaviour: no stale retained /status, single disconnect log line, fast startup."""
import logging
import threading
import time
from types import SimpleNamespace

import main
from printer_service import mqtt, status

from conftest import TOPIC, FakeClient, make_config

STATUS_TOPIC = f"{TOPIC}/status"
SERVICE_TOPIC = f"{TOPIC}/service"
OK = SimpleNamespace(value=0)
LOST = SimpleNamespace(value=7)


def test_no_status_or_service_publish_while_disconnected(client):
    client.connected = False
    status.refresh()  # heartbeat during an outage
    status.publish()
    assert status.publish_service(online=True) is None
    assert client.published == []
    client.connected = True
    status.refresh()
    assert [t for t, *_ in client.published] == [STATUS_TOPIC]


class ReplayingClient(FakeClient):
    """Mimics paho's CONNACK handling: on_connect first, then replay of messages queued before."""

    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        self.stale: list[tuple] = []

    def subscribe(self, topics):
        pass

    def reconnect_with_replay(self):
        self.connected = True
        mqtt.on_connect(self, self.cfg, None, OK, None)
        for topic, payload, qos, retain in self.stale:  # replayed after the callback returns
            self.published.append((topic, payload, qos, retain))


def test_fresh_snapshot_is_last_status_after_reconnect(tsc_config, monkeypatch):
    monkeypatch.setattr(mqtt, "RECONNECT_STATUS_DELAY", 0.1)
    client = ReplayingClient(tsc_config)
    status.init(client, tsc_config)
    client.stale = [(STATUS_TOPIC, {"ts": "2000-01-01T00:00:00Z", "stale": True}, 1, True)]
    stop = threading.Event()

    def poll():  # the status thread: publish on request
        while not stop.is_set():
            if status._refresh.wait(0.05):
                status._refresh.clear()
                status.publish()

    t = threading.Thread(target=poll, daemon=True)
    t.start()
    try:
        client.reconnect_with_replay()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and len(client.on(STATUS_TOPIC)) < 2:
            time.sleep(0.02)
    finally:
        stop.set()
    statuses = client.on(STATUS_TOPIC)
    assert statuses[0].get("stale") is True  # replay came first
    assert "stale" not in statuses[-1] and statuses[-1]["ts"] > "2000"  # fresh snapshot is the retained one
    assert client.on(SERVICE_TOPIC)[0]["serviceOnline"] is True


def test_unexpected_disconnect_logged_once(tsc_config, client, caplog, monkeypatch):
    monkeypatch.setattr(mqtt, "_connected", False)
    fake = SimpleNamespace(subscribe=lambda topics: None, publish=client.publish, is_connected=lambda: True)
    mqtt.on_connect(fake, tsc_config, None, OK, None)
    with caplog.at_level(logging.WARNING, logger="printer_service.mqtt"):
        mqtt.on_disconnect(fake, tsc_config, None, LOST, None)  # keepalive path
        mqtt.on_disconnect(fake, tsc_config, None, LOST, None)  # socket error path, same disconnect
    assert [r.message for r in caplog.records].count(
        "MQTT: unexpected disconnect, will reconnect automatically") == 1


class StartupClient(FakeClient):
    """Records when connect() is called during main.start()."""

    def __init__(self):
        super().__init__()
        self.connected_at = None

    def message_callback_add(self, sub, callback):
        self.callbacks = getattr(self, "callbacks", {})
        self.callbacks[sub] = callback

    def user_data_set(self, userdata):
        pass

    def reconnect_delay_set(self, min_delay, max_delay):
        pass

    def connect_async(self, host, port):
        self.connected_at = time.monotonic()


def test_connect_not_delayed_by_unanswered_identity_query(fake_tsc, monkeypatch):
    from printer_service import runtime
    probes = []
    # keep the real status thread out of other tests; record that it starts after connect
    monkeypatch.setattr(status, "poll_health", lambda interval: probes.append(time.monotonic()))
    del fake_tsc.settings["SERIAL"]  # TC300: SERIAL GETSETTING$ never answers
    cfg = make_config({"type": "tsc", "address": "127.0.0.1", "port": fake_tsc.port, "health_poll_interval": 60})
    runtime.config = cfg
    client = StartupClient()
    started = time.monotonic()
    main.start(cfg, client)
    assert client.connected_at is not None and client.connected_at - started < 0.2
    assert fake_tsc.raw == []  # no printer I/O happened before connect
    time.sleep(0.1)
    assert probes and probes[0] >= client.connected_at  # status thread (printer probes) starts after connect


def test_unanswered_identity_query_uses_short_timeout(client, fake_tsc):
    del fake_tsc.settings["SERIAL"]
    started = time.monotonic()
    status.refresh()
    elapsed = time.monotonic() - started
    assert elapsed < 2 * status.QUERY_TIMEOUT + 0.5
    payload = client.on(STATUS_TOPIC)[-1]
    assert payload["serial"] is None and payload["model"] == "TC300"


def test_own_service_topic_subscribed_and_handled(tsc_config, monkeypatch):
    monkeypatch.setattr(status, "poll_health", lambda interval: None)
    client = StartupClient()
    main.start(tsc_config, client)
    assert client.callbacks[SERVICE_TOPIC] is status.on_service_message
    subscribed = []
    client.subscribe = subscribed.extend
    mqtt.on_connect(client, tsc_config, None, OK, None)
    assert (SERVICE_TOPIC, 1) in subscribed
