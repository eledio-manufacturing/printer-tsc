"""Shared fixtures: fake TSC printer (TCP), fake MQTT client, isolated module state.

No real printer or broker is needed.
"""
import json
import socket
import threading
from types import SimpleNamespace

import pytest

from printer_service import consumables, runtime, status, worker
from printer_service.config import AppConfig
from printer_service.printers import tsc

TOPIC = "printers/tsc-a1"


class FakeTSC:
    """TCP server answering the TSPL immediate commands the service uses.

    `code` is the ESC!? status byte, `ext` the 4 ESC!S status bytes. Every byte
    received is kept in `raw`; anything that isn't a known query is a print job
    and lands in `prints`.
    """

    def __init__(self):
        self.code = 0x00
        self.ext = b"@@@@"
        self.settings = {"MODEL": "TC300", "SERIAL": "SN123", "VERSION": "V1.0 EZ", "LABEL COUNTER": "182340"}
        self.mileage = b"5321\r"
        self.prints: list[bytes] = []
        self.raw: list[bytes] = []
        self.restarts = 0
        self._srv = socket.socket()
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(16)
        self.port = self._srv.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self._srv.close()

    def _accept(self):
        while True:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        buf = b""
        printing = False
        received = b""
        conn.settimeout(3)
        try:
            while True:
                try:
                    data = conn.recv(65536)
                except (socket.timeout, OSError):
                    break
                if not data:
                    break
                received += data
                buf += data
                while not printing and buf:
                    if buf.startswith(b"\x1b!?"):
                        conn.sendall(bytes([self.code]))
                        buf = buf[3:]
                    elif buf.startswith(b"\x1b!S"):
                        conn.sendall(b"\x02" + self.ext + b"\x03\r\n")
                        buf = buf[3:]
                    elif buf.startswith(b"\x1b!C"):
                        self.restarts += 1
                        buf = buf[3:]
                    elif buf.startswith(b"~!@"):
                        conn.sendall(self.mileage)
                        buf = buf[3:]
                    elif buf.startswith(b"OUT "):
                        if b"\r\n" not in buf:
                            break
                        line, buf = buf.split(b"\r\n", 1)
                        key = line.decode().split('"')[-2]
                        if key in self.settings:
                            conn.sendall(self.settings[key].encode() + b"\r\n")
                    elif len(buf) < 3 and (b"\x1b!?".startswith(buf) or b"~!@".startswith(buf)):
                        break
                    else:
                        printing = True
        finally:
            self.raw.append(received)
            if printing:
                self.prints.append(buf)
            conn.close()


class FakeClient:
    """Records will_set / publish calls like paho's Client. `connected` drives is_connected()."""

    def __init__(self):
        self.published: list[tuple[str, dict, int, bool]] = []
        self.will = None
        self.connected = True

    def is_connected(self):
        return self.connected

    def will_set(self, topic, payload, qos=0, retain=False):
        self.will = (topic, json.loads(payload), qos, retain)

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, json.loads(payload), qos, retain))
        return SimpleNamespace(wait_for_publish=lambda timeout=None: None)

    def on(self, topic):
        return [p for t, p, _q, _r in self.published if t == topic]


@pytest.fixture
def fake_tsc():
    printer = FakeTSC()
    yield printer
    printer.close()


def make_config(printer: dict) -> AppConfig:
    auth = {"username": "u", "password": "p"}
    return AppConfig.model_validate({
        "mqtt": {"hostname": "localhost", "port": 8883, "topic": TOPIC, "auth": auth},
        "erp": {"hostname": "http://127.0.0.1:9", "auth": auth},
        "mss": {"hostname": "http://127.0.0.1:9", "auth": auth},
        "printer": printer,
    })


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Fresh consumables / status module state per test; state file under tmp_path."""
    monkeypatch.setattr(consumables, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(consumables, "_state", consumables._default_state())
    monkeypatch.setattr(consumables, "_saved_last_seen", None)
    monkeypatch.setattr(status, "_client", None)
    monkeypatch.setattr(status, "_topic", None)
    monkeypatch.setattr(status, "_snapshot", {})
    monkeypatch.setattr(status, "_last_flags", None)
    monkeypatch.setattr(status, "_probed", False)
    monkeypatch.setattr(status, "_restarting", False)
    monkeypatch.setattr(status, "_service_stopping", False)
    monkeypatch.setattr(tsc, "_unsupported", set())
    monkeypatch.setattr(tsc, "_misses", {})
    monkeypatch.setattr(tsc, "_ext_last", None)
    monkeypatch.setattr(tsc, "_ext_tried_at", None)
    monkeypatch.setattr(tsc, "_ext_read_at", None)
    monkeypatch.setattr(tsc, "ESC_S_RETRY_DELAY", 0.0)
    monkeypatch.setattr(status, "_tsc_info_done", False)
    monkeypatch.setattr(status, "_tsc_identity_read", set())
    monkeypatch.setattr(status, "_tsc_down", False)
    monkeypatch.setattr(status, "_last_esc_q_error", None)
    monkeypatch.setattr(status, "_esc_s_retry", None)
    monkeypatch.setattr(status, "_esc_s_gave_up", False)
    from printer_service.printers import brother
    monkeypatch.setattr(brother, "_print_error_flags", [])
    monkeypatch.setattr(status, "_counters_read_at", None)
    monkeypatch.setattr(status, "COUNTER_INTERVAL", 0.0)
    # ESC!S on every detailed / in-error probe, as before the cadence limits; tests of the
    # cadence set the real intervals.
    monkeypatch.setattr(status, "ESC_S_DETAIL_INTERVAL", 0.0)
    monkeypatch.setattr(status, "ESC_S_ERROR_INTERVAL", 0.0)
    monkeypatch.setattr(status, "ESC_S_FRESH_INTERVAL", 0.0)
    monkeypatch.setattr(status, "_refresh", threading.Event())
    # Short batching windows keep worker tests fast.
    monkeypatch.setattr(worker, "BATCH_WINDOW", 0.2)
    monkeypatch.setattr(tsc, "MULTI_COLUMN_WINDOW", 0.2)
    monkeypatch.setattr(runtime, "config", None)
    from printer_service import commands
    monkeypatch.setattr(commands, "_seen", commands.OrderedDict())
    monkeypatch.setattr(commands, "_busy", threading.Lock())
    monkeypatch.setattr(worker, "_intake", threading.Condition())
    monkeypatch.setattr(worker, "_intake_open", True)
    monkeypatch.setattr(worker, "_intake_active", 0)
    monkeypatch.setattr(worker, "_intake_stopped", False)


@pytest.fixture
def tsc_config(fake_tsc):
    cfg = make_config({"type": "tsc", "address": "127.0.0.1", "port": fake_tsc.port, "health_poll_interval": 60})
    runtime.config = cfg
    return cfg


@pytest.fixture
def client(tsc_config):
    c = FakeClient()
    status.init(c, tsc_config)
    return c


_worker_started = False


@pytest.fixture
def print_worker():
    """The real worker thread (started once; it loops forever on print_queue)."""
    global _worker_started
    if not _worker_started:
        threading.Thread(target=worker.print_worker, daemon=True).start()
        _worker_started = True
    return worker.print_queue
