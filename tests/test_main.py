"""main.py graceful shutdown: serviceOnline false on <topicName>/service before disconnect."""
import threading
import time

import pytest

import main
from printer_service import status, worker

from conftest import TOPIC


class _Exited(BaseException):
    """Stands in for os._exit, which never returns."""


@pytest.fixture
def exits(monkeypatch):
    """Fast shutdown timings; os._exit recorded instead of ending pytest."""
    calls = []

    def fake_exit(code):
        calls.append(code)
        raise _Exited

    monkeypatch.setattr(main.os, "_exit", fake_exit)
    monkeypatch.setattr(main, "SHUTDOWN_PRINT_WAIT", 0.3)
    monkeypatch.setattr(main, "SHUTDOWN_GRACE", 0.3)
    monkeypatch.setattr(main, "SHUTDOWN_RETRY", 0.05)
    yield calls
    time.sleep(0.5)  # let the shutdown thread reach its (fake) exit


def _wait(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end and not cond():
        time.sleep(0.01)
    return cond()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_shutdown_publishes_offline_then_disconnects(client, exits):
    calls = []
    client.disconnect = lambda: calls.append("disconnect")
    real_publish = client.publish
    client.publish = lambda topic, payload, qos=0, retain=False: (
        calls.append(topic), real_publish(topic, payload, qos, retain))[1]
    stopped = []
    main._make_shutdown_handler(client, on_stopped=lambda: stopped.append(1))(15, None)
    assert _wait(lambda: stopped == [1])
    assert calls[:2] == [f"{TOPIC}/service", "disconnect"]
    topic, payload, qos, retain = client.published[-1]
    assert (qos, retain) == (1, True)
    assert payload["serviceOnline"] is False and payload["ts"]


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_signal_handler_takes_no_lock(client, exits):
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


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_disconnect_retried_then_exit_when_loop_does_not_stop(client, exits):
    """Broker outage: paho's reconnect overrides disconnect(); SIGTERM must still end the process."""
    disconnects = []
    client.disconnect = lambda: disconnects.append(1)
    main._make_shutdown_handler(client)(15, None)
    assert _wait(lambda: exits == [0])
    assert len(disconnects) > 1  # asked again while the loop kept running


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_shutdown_waits_for_running_print(client, exits, monkeypatch):
    monkeypatch.setattr(main, "SHUTDOWN_PRINT_WAIT", 5.0)
    published = []
    client.disconnect = lambda: None
    with worker.intake():  # a print job in progress
        main._make_shutdown_handler(client)(15, None)
        time.sleep(0.3)
        published.extend(client.on(f"{TOPIC}/service"))
    assert published == []  # nothing happened while the print ran
    assert _wait(lambda: client.on(f"{TOPIC}/service"))


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_second_signal_exits_at_once(client, exits, monkeypatch):
    monkeypatch.setattr(main, "SHUTDOWN_PRINT_WAIT", 5.0)
    client.disconnect = lambda: None
    with worker.intake():  # first shutdown stuck waiting for a print job
        handler = main._make_shutdown_handler(client)
        handler(15, None)
        with pytest.raises(_Exited):
            handler(15, None)
    assert exits[0] == 128 + 15


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_sigterm_during_print_confirms_the_label_before_exit(client, tsc_config, fake_tsc, print_worker, exits,
                                                             monkeypatch):
    """The shutdown used to keep device_lock: the worker's post-print check then blocked and the
    printed label was never confirmed."""
    from PIL import Image
    from printer_service.printers import tsc
    monkeypatch.setattr(main, "SHUTDOWN_PRINT_WAIT", 10.0)
    events = []
    monkeypatch.setattr(worker, "confirm_all", lambda ids, status, note=None: events.append(("confirm", list(ids), status)))
    client.disconnect = lambda: events.append(("disconnect",))
    handler = main._make_shutdown_handler(client)
    real = tsc.print_batch

    def print_batch(*a, **k):
        handler(15, None)  # SIGTERM while the BITMAP is being sent
        time.sleep(0.3)
        return real(*a, **k)

    monkeypatch.setattr(tsc, "print_batch", print_batch)
    img = Image.new("1", (584, 280), 1)
    print_worker.put({"url": "sig", "width": 584, "height": 280, "print_id": "p1", "msg_rx": {"width": 584, "height": 280},
                      "image_data": (img, b"\x00" * tsc.bitmap_byte_count(584, 280))})
    assert _wait(lambda: exits, 15)
    assert len(fake_tsc.prints) == 1
    assert events[0] == ("confirm", ["p1"], 1)  # confirmed before the disconnect / exit
    assert ("disconnect",) in events[1:]


def test_print_job_refused_after_shutdown_started(tsc_config):
    from types import SimpleNamespace
    from printer_service import mqtt
    worker.stop_intake()
    mqtt.message_handle(None, tsc_config, SimpleNamespace(
        retain=False, payload=b'{"url": "https://x/y.png", "width": 584, "height": 280}'))
    assert worker.print_queue.unfinished_tasks == 0
