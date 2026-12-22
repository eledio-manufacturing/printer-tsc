"""main.py graceful shutdown: serviceOnline false on <topicName>/service before disconnect."""
import threading
import time

import pytest

import main
from printer_service import status
from printer_service.printers import device_lock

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
    if device_lock.locked():  # in production the process is gone with it
        device_lock.release()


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
    with device_lock:  # a BITMAP is being sent
        main._make_shutdown_handler(client)(15, None)
        time.sleep(0.3)
        published.extend(client.on(f"{TOPIC}/service"))
    assert published == []  # nothing happened while the print ran
    assert _wait(lambda: client.on(f"{TOPIC}/service"))


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_second_signal_exits_at_once(client, exits, monkeypatch):
    monkeypatch.setattr(main, "SHUTDOWN_PRINT_WAIT", 5.0)
    client.disconnect = lambda: None
    with device_lock:  # first shutdown stuck waiting for a print
        handler = main._make_shutdown_handler(client)
        handler(15, None)
        with pytest.raises(_Exited):
            handler(15, None)
    assert exits[0] == 128 + 15
