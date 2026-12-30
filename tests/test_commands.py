"""Spec §8: <topicName>/cmd -> <topicName>/result."""
import json
import time
from types import SimpleNamespace

import pytest

from printer_service import commands, consumables
from printer_service.printers import device_lock

from conftest import TOPIC

RESULT_TOPIC = f"{TOPIC}/result"


def test_topics():
    assert commands.cmd_topic(TOPIC) == f"{TOPIC}/cmd"
    assert commands.result_topic(TOPIC) == RESULT_TOPIC


def test_result_payload_shapes():
    assert commands.result_payload("r1", "received", ts="T") == {"request_id": "r1", "status": "received", "ts": "T"}
    assert commands.result_payload("r1", "ok", ts="T") == {"request_id": "r1", "status": "ok", "error": None, "ts": "T"}
    assert commands.result_payload("r1", "error", "boom", ts="T") == \
        {"request_id": "r1", "status": "error", "error": "boom", "ts": "T"}


@pytest.mark.parametrize("cmd", ["restart", "test_print", "refresh_status"])
def test_parse_ok(cmd):
    raw = json.dumps({"request_id": "b1f", "cmd": cmd, "target": "printer"}).encode()
    request_id, parsed_cmd, msg = commands.parse(raw)
    assert (request_id, parsed_cmd, msg["target"]) == ("b1f", cmd, "printer")


@pytest.mark.parametrize("raw, request_id, text", [
    (b"not json", None, "invalid JSON"),
    (b"\xff\xfe", None, "invalid JSON"),
    (b"[1, 2]", None, "JSON object"),
    (b'{"cmd": "restart"}', None, "missing request_id"),
    (b'{"request_id": "x", "cmd": "selftest"}', "x", "unknown cmd"),
    (b'{"request_id": "x"}', "x", "unknown cmd"),
])
def test_parse_rejects(raw, request_id, text):
    with pytest.raises(commands.CommandError) as e:
        commands.parse(raw)
    assert e.value.request_id == request_id and text in str(e.value)


def send(client, cfg, payload, timeout=25):
    """Deliver a cmd like paho would; wait for the final (non-received) result."""
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    n = len(client.on(RESULT_TOPIC))
    commands.handle(client, cfg, SimpleNamespace(retain=False, payload=raw))
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        results = client.on(RESULT_TOPIC)[n:]
        if results and results[-1]["status"] != "received":
            return results
        time.sleep(0.05)
    return client.on(RESULT_TOPIC)[n:]


def test_results_are_qos1_not_retained(client, tsc_config):
    send(client, tsc_config, {"request_id": "q", "cmd": "refresh_status"})
    for topic, _p, qos, retain in client.published:
        if topic == RESULT_TOPIC:
            assert (qos, retain) == (1, False)


def test_refresh_status(client, tsc_config):
    n_status = len(client.on(f"{TOPIC}/status"))
    results = send(client, tsc_config, {"request_id": "r-1", "cmd": "refresh_status"})
    assert [(r["request_id"], r["status"]) for r in results] == [("r-1", "received"), ("r-1", "ok")]
    assert results[-1]["error"] is None and results[-1]["ts"]
    assert len(client.on(f"{TOPIC}/status")) == n_status + 1


@pytest.fixture(autouse=True)
def command_finished():
    """Let a command still running at the end of a test finish before the next test resets the config."""
    yield
    busy = commands._busy
    if busy.acquire(timeout=5):
        busy.release()


@pytest.fixture(autouse=True)
def fast_restart(monkeypatch):
    monkeypatch.setattr(commands, "RESTART_POLL", 0.05)
    monkeypatch.setattr(commands, "RESTART_GRACE", 0.2)
    monkeypatch.setattr(commands, "RESTART_TIMEOUT", 1.0)
    monkeypatch.setattr(commands, "RESTART_PROBE_MAX", 0.05)


def test_restart_tsc_sends_esc_c_never_esc_r(client, tsc_config, fake_tsc):
    results = send(client, tsc_config, {"request_id": "r-2", "cmd": "restart"})
    assert [r["status"] for r in results] == ["received", "ok"]
    time.sleep(0.2)
    assert fake_tsc.restarts == 1
    assert not any(b"\x1b!R" in raw for raw in fake_tsc.raw)


def _unreachable_then(monkeypatch, down: int | None):
    """Probe answers unreachable `down` times, then the real (fake) printer; None = never comes back."""
    from printer_service import status
    real, calls = status._probe, []

    def probe(detail=False, **kw):
        calls.append(1)
        if down is None or len(calls) <= down:
            return {"reachable": False, "statusCode": None, "flags": [], "warnings": []}
        return real(detail, **kw)
    monkeypatch.setattr(status, "_probe", probe)


def test_restart_ok_only_when_printer_back(client, tsc_config, monkeypatch):
    _unreachable_then(monkeypatch, down=3)
    results = send(client, tsc_config, {"request_id": "r-b", "cmd": "restart"})
    assert [r["status"] for r in results] == ["received", "ok"]
    snaps = client.on(f"{TOPIC}/status")
    assert {"reachable": False, "flags": ["restarting"]}.items() <= snaps[0].items()
    assert all(s["flags"] == ["restarting"] for s in snaps if not s["reachable"])
    assert snaps[-1]["reachable"] is True and snaps[-1]["flags"] == []


def test_restart_timeout_when_printer_never_back(client, tsc_config, monkeypatch):
    _unreachable_then(monkeypatch, down=None)
    results = send(client, tsc_config, {"request_id": "r-t", "cmd": "restart"})
    assert results[-1] == {**results[-1], "status": "error", "error": "restart_timeout"}
    last = client.on(f"{TOPIC}/status")[-1]
    assert last["reachable"] is False and last["flags"] == []  # plain Offline once the window ends


def test_restart_holds_printer_for_prints(client, tsc_config, monkeypatch):
    _unreachable_then(monkeypatch, down=4)
    commands.handle(client, tsc_config, SimpleNamespace(retain=False, payload=b'{"request_id": "r-l", "cmd": "restart"}'))
    time.sleep(0.1)
    assert not device_lock.acquire(blocking=False)  # a print job would wait for the restart
    send(client, tsc_config, {"request_id": "r-l2", "cmd": "refresh_status"})
    assert device_lock.acquire(timeout=2)
    device_lock.release()


def test_restart_waits_for_print_then_errors(client, tsc_config, monkeypatch):
    monkeypatch.setattr(commands, "PRINTER_WAIT", 0.2)
    with device_lock:
        results = send(client, tsc_config, {"request_id": "r-3", "cmd": "restart"})
    assert results[-1] == {**results[-1], "status": "error", "error": "busy"}


def test_restart_brother_usb_reset(monkeypatch):
    from printer_service import runtime, status
    from printer_service.printers import brother
    from conftest import FakeClient, make_config

    cfg = make_config({"type": "brother_ql", "identifier": "usb://0x04f9:0x2015", "model": "QL-500"})
    runtime.config = cfg
    client = FakeClient()
    status.init(client, cfg)
    resets = []
    monkeypatch.setattr(brother, "reset_usb", lambda ident: resets.append(ident) or True)
    monkeypatch.setattr(brother, "query_flags", lambda model, ident: (True, []))  # back after the reset
    assert [r["status"] for r in send(client, cfg, {"request_id": "b", "cmd": "restart"})] == ["received", "ok"]
    assert resets == ["usb://0x04f9:0x2015"]
    monkeypatch.setattr(brother, "reset_usb", lambda ident: False)
    assert send(client, cfg, {"request_id": "b2", "cmd": "restart"})[-1]["status"] == "error"


class _Execd(BaseException):
    """Stands in for os.execv, which never returns."""


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_restart_service_received_only_then_exec(client, tsc_config, monkeypatch):
    execs = []

    def fake_execv(exe, argv):
        execs.append((exe, argv))
        raise _Execd

    monkeypatch.setattr(commands.os, "execv", fake_execv)
    monkeypatch.setattr(commands.logging, "shutdown", lambda: None)
    commands.handle(client, tsc_config, SimpleNamespace(
        retain=False, payload=b'{"request_id": "s", "cmd": "restart", "target": "service"}'))
    end = time.monotonic() + 5
    while not execs and time.monotonic() < end:
        time.sleep(0.05)
    assert execs
    time.sleep(0.2)
    assert [r["status"] for r in client.on(RESULT_TOPIC)] == ["received"]


def test_test_print_goes_through_print_path_without_confirm(client, tsc_config, fake_tsc, print_worker, monkeypatch):
    from printer_service import worker
    confirms = []
    real_confirm = worker.confirm_all
    monkeypatch.setattr(worker, "confirm_all", lambda ids, status, note=None: (
        confirms.extend(i for i in ids if i), real_confirm(ids, status, note)))
    consumables.add_printed(0, (584, 280))  # last job size -> test label size
    results = send(client, tsc_config, {"request_id": "t-1", "cmd": "test_print"})
    assert [r["status"] for r in results] == ["received", "ok"]
    assert len(fake_tsc.prints) == 1 and b"SIZE 50 mm,25 mm" in fake_tsc.prints[0]
    assert confirms == []  # no printHistory id -> no confirmPrint
    assert consumables.snapshot_fields()["counters"]["labelsPrinted"] == 1


def test_test_print_failure_reports_note(client, tsc_config, fake_tsc, print_worker):
    fake_tsc.code = 0x04
    results = send(client, tsc_config, {"request_id": "t-2", "cmd": "test_print"})
    assert results[-1]["status"] == "error" and results[-1]["error"] == "out_of_paper"


def test_unknown_cmd_single_error(client, tsc_config):
    commands.handle(client, tsc_config, SimpleNamespace(retain=False, payload=b'{"request_id": "u", "cmd": "bogus"}'))
    time.sleep(0.1)
    results = client.on(RESULT_TOPIC)
    assert len(results) == 1
    assert results[0]["request_id"] == "u" and results[0]["status"] == "error" and "bogus" in results[0]["error"]


def test_invalid_json_error_with_null_request_id(client, tsc_config):
    commands.handle(client, tsc_config, SimpleNamespace(retain=False, payload=b"{"))
    assert client.on(RESULT_TOPIC)[-1]["request_id"] is None
    assert client.on(RESULT_TOPIC)[-1]["status"] == "error"


def test_text_label_has_ink():
    from printer_service import imaging
    img = imaging.text_label(106, 106, ["TEST", TOPIC, "2026-12-06 12:00:00"])
    assert img.size == (106, 106) and img.getextrema()[0] == 0


def test_mqtt_subscribes_cmd_separately(tsc_config, client):
    from printer_service import mqtt
    subs = []
    fake = SimpleNamespace(subscribe=lambda topics: subs.append(topics), will_set=client.will_set,
                           publish=client.publish)
    mqtt.on_connect(fake, tsc_config, None, SimpleNamespace(value=0), None)
    assert subs == [[(TOPIC, 0), (f"{TOPIC}/cmd", 1), (f"{TOPIC}/service", 1)]]


def test_on_connect_publishes_service_online(tsc_config, client):
    from printer_service import mqtt
    fake = SimpleNamespace(subscribe=lambda topics: None, publish=client.publish)
    mqtt.on_connect(fake, tsc_config, None, SimpleNamespace(value=0), None)
    topics = [(t, q, r) for t, _p, q, r in client.published]
    assert topics == [(f"{TOPIC}/service", 1, True)]  # status follows after paho's replay, see test_mqtt.py
    assert client.on(f"{TOPIC}/service")[-1]["serviceOnline"] is True


def test_results_dropped_while_disconnected(client, tsc_config):
    client.connected = False
    commands.handle(client, tsc_config, SimpleNamespace(retain=False, payload=b'{"request_id": "d", "cmd": "bogus"}'))
    assert client.on(RESULT_TOPIC) == []


def test_retained_command_ignored(client, tsc_config, fake_tsc):
    commands.handle(client, tsc_config, SimpleNamespace(
        retain=True, payload=b'{"request_id": "old", "cmd": "restart"}'))
    time.sleep(0.2)
    assert client.on(RESULT_TOPIC) == [] and fake_tsc.restarts == 0


def test_test_print_fails_when_only_esc_s_reports_the_error(client, tsc_config, fake_tsc, print_worker):
    """TC300 without ribbon: ESC!? 0x00, ESC!S "E@@@", nothing printed -> no false ok, nothing counted."""
    fake_tsc.ext = b"E@@@"
    results = send(client, tsc_config, {"request_id": "nr", "cmd": "test_print"})
    assert results[-1] == {**results[-1], "status": "error", "error": "other_error"}
    assert consumables.snapshot_fields()["counters"] == {"labelsPrinted": 0, "ribbonMm": 0}


def test_test_print_size_from_command_wins(client, tsc_config, fake_tsc, print_worker):
    consumables.add_printed(0, (584, 280))  # last job: 50x25 mm
    results = send(client, tsc_config, {"request_id": "ts-1", "cmd": "test_print", "width": 880, "height": 280})
    assert [r["status"] for r in results] == ["received", "ok"]
    assert b"SIZE 76.2 mm,25.4 mm" in fake_tsc.prints[-1]
    assert consumables.last_job_size() == (880, 280)  # the new roll's size is now the default


def test_test_print_unknown_size_fails_like_a_job(client, tsc_config, fake_tsc, print_worker):
    results = send(client, tsc_config, {"request_id": "ts-2", "cmd": "test_print", "width": 123, "height": 45})
    assert results[-1] == {**results[-1], "status": "error", "error": "unsupported_size:123x45"}


@pytest.mark.parametrize("extra", [{"width": 880}, {"height": 280}, {"width": "880", "height": 280},
                                   {"width": 0, "height": 280}, {"width": True, "height": 280}])
def test_test_print_bad_size_rejected_without_received(client, tsc_config, extra):
    results = send(client, tsc_config, {"request_id": "ts-3", "cmd": "test_print", **extra})
    assert len(results) == 1 and results[0]["status"] == "error" and "width and height" in results[0]["error"]


def test_refresh_status_busy_when_printer_stays_busy(client, tsc_config, monkeypatch):
    from printer_service import status
    monkeypatch.setattr(status, "REFRESH_WAIT", 0.2)
    with device_lock:
        results = send(client, tsc_config, {"request_id": "rb", "cmd": "refresh_status"})
    assert results[-1] == {**results[-1], "status": "error", "error": "busy"}


def test_duplicate_request_id_ignored(client, tsc_config):
    assert [r["status"] for r in send(client, tsc_config, {"request_id": "d1", "cmd": "refresh_status"})] == \
        ["received", "ok"]
    commands.handle(client, tsc_config, SimpleNamespace(retain=False, payload=b'{"request_id": "d1", "cmd": "refresh_status"}'))
    time.sleep(0.3)
    assert [r["request_id"] for r in client.on(RESULT_TOPIC)] == ["d1", "d1"]  # QoS 1 redelivery: no second run


def test_second_command_while_one_runs_is_busy(client, tsc_config, monkeypatch):
    _unreachable_then(monkeypatch, down=None)  # restart runs until RESTART_TIMEOUT
    commands.handle(client, tsc_config, SimpleNamespace(retain=False, payload=b'{"request_id": "c1", "cmd": "restart"}'))
    time.sleep(0.1)
    results = send(client, tsc_config, {"request_id": "c2", "cmd": "test_print"}, timeout=1)
    assert results == [{**results[0], "request_id": "c2", "status": "error", "error": "busy"}]  # no received


def test_test_print_size_bound_and_unknown_size_makes_no_image(client, tsc_config, monkeypatch):
    from printer_service import imaging
    assert commands.MAX_TEST_SIZE == 2218  # largest known label side (Brother 62x100 at 600 dpi)
    results = send(client, tsc_config, {"request_id": "big", "cmd": "test_print", "width": 5000, "height": 5000})
    assert len(results) == 1 and "width and height" in results[0]["error"]
    made = []
    monkeypatch.setattr(imaging, "text_label", lambda *a, **k: made.append(a))
    results = send(client, tsc_config, {"request_id": "unk", "cmd": "test_print", "width": 2000, "height": 2000})
    assert results[-1] == {**results[-1], "status": "error", "error": "unsupported_size:2000x2000"}
    assert made == []


def test_timed_out_test_print_never_prints_later(client, tsc_config, fake_tsc, print_worker, monkeypatch):
    monkeypatch.setattr(commands, "TEST_PRINT_WAIT", 0.05)  # gives up within the worker's batching window
    results = send(client, tsc_config, {"request_id": "late", "cmd": "test_print"})
    assert results[-1]["status"] == "error" and "not started" in results[-1]["error"]
    time.sleep(1.0)
    assert fake_tsc.prints == []


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_restart_service_refused_while_prints_pending(client, tsc_config, monkeypatch):
    from printer_service import worker
    execs = []
    monkeypatch.setattr(commands.os, "execv", lambda exe, argv: execs.append(1))
    monkeypatch.setattr(worker, "idle", lambda: False)
    results = send(client, tsc_config, {"request_id": "sb", "cmd": "restart", "target": "service"}, timeout=1)
    assert results == [{**results[0], "status": "error", "error": "busy"}] and execs == []


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_restart_service_execs_holding_the_printer(client, tsc_config, monkeypatch):
    locked = []

    def fake_execv(exe, argv):
        locked.append(device_lock.locked())
        raise _Execd

    monkeypatch.setattr(commands.os, "execv", fake_execv)
    monkeypatch.setattr(commands.logging, "shutdown", lambda: None)
    commands.handle(client, tsc_config, SimpleNamespace(
        retain=False, payload=b'{"request_id": "sl", "cmd": "restart", "target": "service"}'))
    end = time.monotonic() + 5
    while not locked and time.monotonic() < end:
        time.sleep(0.05)
    assert locked == [True]  # no BITMAP cut mid-stream by the exec
    time.sleep(0.1)
    assert device_lock.acquire(timeout=1)  # released again because the (fake) exec failed
    device_lock.release()
    assert commands._busy.acquire(timeout=1)
    commands._busy.release()
    time.sleep(0.2)  # let the command thread end (with _Execd) inside this test's warning filter


def test_restart_unreachable_printer_reports_key_not_raw_error(client, tsc_config, fake_tsc):
    fake_tsc.close()
    results = send(client, tsc_config, {"request_id": "ru", "cmd": "restart"})
    assert results[-1] == {**results[-1], "status": "error", "error": "unreachable"}


def test_restart_result_within_the_command_budget(client, tsc_config, monkeypatch):
    _unreachable_then(monkeypatch, down=None)
    monkeypatch.setattr(commands, "RESTART_TIMEOUT", 20.0)
    monkeypatch.setattr(commands, "COMMAND_BUDGET", 0.8)
    start = time.monotonic()
    results = send(client, tsc_config, {"request_id": "rt", "cmd": "restart"})
    assert results[-1]["error"] == "restart_timeout" and time.monotonic() - start < 1.5


def test_restart_service_busy_while_image_fetched(client, tsc_config):
    from printer_service import worker
    with worker.intake():  # mqtt._handle_message fetching an image
        results = send(client, tsc_config, {"request_id": "sf", "cmd": "restart", "target": "service"}, timeout=1)
    assert results == [{**results[0], "status": "error", "error": "busy"}]


def test_started_test_print_reports_its_real_outcome(client, tsc_config, fake_tsc, print_worker, monkeypatch):
    from printer_service.printers import tsc
    monkeypatch.setattr(commands, "TEST_PRINT_WAIT", 0.3)  # starts after the 0.2 s window, prints longer
    real = tsc.print_batch
    monkeypatch.setattr(tsc, "print_batch", lambda *a, **k: (time.sleep(0.6), real(*a, **k))[1])
    results = send(client, tsc_config, {"request_id": "slow", "cmd": "test_print"})
    assert results[-1]["status"] == "ok" and len(fake_tsc.prints) == 1  # not `error` for a printed label


def test_restart_starts_no_probe_past_the_budget(client, tsc_config, monkeypatch):
    from printer_service import status
    monkeypatch.setattr(commands, "RESTART_PROBE_MAX", 0.4)
    monkeypatch.setattr(commands, "RESTART_TIMEOUT", 20.0)
    monkeypatch.setattr(commands, "COMMAND_BUDGET", 1.0)
    monkeypatch.setattr(status, "probe_now", lambda light=False: (time.sleep(0.4), False)[1])  # dead printer
    start = time.monotonic()
    results = send(client, tsc_config, {"request_id": "rp", "cmd": "restart"})
    assert results[-1]["error"] == "restart_timeout" and time.monotonic() - start < 1.1


def test_handle_never_leaks_busy(client, tsc_config, monkeypatch):
    class Boom:
        def __init__(self, *a, **k):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(commands.threading, "Thread", Boom)
    commands.handle(client, tsc_config, SimpleNamespace(retain=False, payload=b'{"request_id": "h1", "cmd": "refresh_status"}'))
    assert commands._busy.acquire(blocking=False)  # not leaked (and handle didn't raise into paho)
    commands._busy.release()
