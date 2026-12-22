"""main.py graceful shutdown: serviceOnline false on <topicName>/service before disconnect."""
import threading
import time

import main
from printer_service import status

from conftest import TOPIC


def _wait(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end and not cond():
        time.sleep(0.01)
    return cond()


def test_shutdown_publishes_offline_then_disconnects(client):
    calls = []
    client.disconnect = lambda: calls.append("disconnect")
    real_publish = client.publish
    client.publish = lambda topic, payload, qos=0, retain=False: (
        calls.append(topic), real_publish(topic, payload, qos, retain))[1]
    stopped = []
    main._make_shutdown_handler(client, on_stopped=lambda: stopped.append(1))(15, None)
    assert _wait(lambda: stopped == [1])
    assert calls == [f"{TOPIC}/service", "disconnect"]
    topic, payload, qos, retain = client.published[-1]
    assert (qos, retain) == (1, True)
    assert payload["serviceOnline"] is False and payload["ts"]


def test_signal_handler_takes_no_lock(client):
    """The handler runs on the main thread, which may hold status._lock (paho loop): it must not block."""
    client.disconnect = lambda: None
    handler = main._make_shutdown_handler(client)
    with status._lock:  # the interrupted main thread holds it
        t = threading.Thread(target=handler, args=(15, None), daemon=True)
        t.start()
        t.join(1)
        assert not t.is_alive()  # returned without waiting for status._lock
        assert client.on(f"{TOPIC}/service") == []
    assert _wait(lambda: client.on(f"{TOPIC}/service"))  # published once the lock is free
    handler(2, None)  # a second signal is a no-op
    time.sleep(0.1)
    assert len(client.on(f"{TOPIC}/service")) == 1
