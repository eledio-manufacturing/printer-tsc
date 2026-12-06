"""main.py graceful shutdown: serviceOnline false on <topicName>/service before disconnect."""
import main

from conftest import TOPIC


def test_shutdown_publishes_offline_then_disconnects(client):
    calls = []
    client.disconnect = lambda: calls.append("disconnect")
    real_publish = client.publish
    client.publish = lambda topic, payload, qos=0, retain=False: (
        calls.append(topic), real_publish(topic, payload, qos, retain))[1]
    stopped = []
    main._make_shutdown_handler(client, on_stopped=lambda: stopped.append(1))(15, None)
    assert calls == [f"{TOPIC}/service", "disconnect"]
    topic, payload, qos, retain = client.published[-1]
    assert (qos, retain) == (1, True)
    assert payload["serviceOnline"] is False and payload["ts"]
    assert stopped == [1]
