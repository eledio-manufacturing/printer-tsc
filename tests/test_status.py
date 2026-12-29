"""Spec §5: status snapshot on <topicName>/status."""
import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from printer_service import status
from printer_service.printers import device_lock

from conftest import TOPIC

SPEC_KEYS = ["topicName", "ts", "serviceVersion", "reachable", "lastSeen", "type", "model",
             "serial", "firmware", "statusCode", "flags", "warnings", "since", "counters", "lastMediaChange",
             "lastMedia"]
STATUS_TOPIC = f"{TOPIC}/status"
SERVICE_TOPIC = f"{TOPIC}/service"


def last_status(client):
    return client.on(STATUS_TOPIC)[-1]


def test_last_will_on_service_topic(client):
    topic, payload, qos, retain = client.will
    assert (topic, qos, retain) == (SERVICE_TOPIC, 1, True)
    assert payload == {"topicName": TOPIC, "serviceOnline": False}


def test_publish_service_online_and_offline(client):
    status.publish_service(online=True)
    topic, payload, qos, retain = client.published[-1]
    assert (topic, qos, retain) == (SERVICE_TOPIC, 1, True)
    assert payload == {"topicName": TOPIC, "serviceOnline": True, "serviceVersion": status.SERVICE_VERSION,
                       "ts": payload["ts"]}
    assert payload["ts"]
    status.publish_service(online=False)
    topic, payload, qos, retain = client.published[-1]
    assert (topic, qos, retain) == (SERVICE_TOPIC, 1, True)
    assert payload == {"topicName": TOPIC, "serviceOnline": False, "ts": payload["ts"]}


def test_client_id_fixed_per_topic():
    a = status.client_id(TOPIC)
    assert a == status.client_id(TOPIC) and a != status.client_id(TOPIC + "x")
    assert len(a) <= 23 and all(c.isalnum() or c == "-" for c in a)


def _service_msg(payload, retain=False):
    return SimpleNamespace(topic=SERVICE_TOPIC, payload=payload, retain=retain)


def test_late_last_will_on_service_is_overwritten(client):
    status.on_service_message(None, None, _service_msg(b'{"topicName": "t", "serviceOnline": false}'))
    topic, payload, qos, retain = client.published[-1]
    assert (topic, qos, retain) == (SERVICE_TOPIC, 1, True) and payload["serviceOnline"] is True


def test_retained_offline_on_subscribe_is_overwritten_quietly(client, caplog):
    status.on_service_message(None, None, _service_msg(b'{"serviceOnline": false, "ts": "x"}', retain=True))
    assert client.published[-1][1]["serviceOnline"] is True
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_service_true_or_garbage_is_left_alone(client):
    for raw in (b'{"serviceOnline": true}', b"", b"not json", b"[]"):
        status.on_service_message(None, None, _service_msg(raw))
    assert client.published == []


def test_own_graceful_offline_is_not_healed(client):
    status.publish_service(online=False)
    n = len(client.published)
    status.on_service_message(None, None, _service_msg(b'{"serviceOnline": false}'))
    assert len(client.published) == n


def test_status_publish_never_touches_will_or_service(client):
    will = client.will
    status.refresh()
    assert client.will == will
    assert client.on(SERVICE_TOPIC) == []


def test_publish_retained_qos1_with_spec_shape(client, fake_tsc):
    fake_tsc.ext = b"@C@@"  # ESC!S byte #2: paper low + ribbon low
    status.refresh()
    topic, payload, qos, retain = client.published[-1]
    assert (topic, qos, retain) == (STATUS_TOPIC, 1, True)
    assert list(payload) == SPEC_KEYS
    assert payload["topicName"] == TOPIC
    assert "serviceOnline" not in payload
    assert payload["serviceVersion"] == status.SERVICE_VERSION
    assert payload["reachable"] is True and payload["lastSeen"]
    assert payload["type"] == "tsc"
    assert (payload["model"], payload["serial"], payload["firmware"]) == ("TC300", "SN123", "V1.0 EZ")
    assert payload["statusCode"] == 0 and payload["flags"] == []
    assert payload["warnings"] == ["paper_low", "ribbon_low"]
    assert payload["counters"] == {"labelsTotal": 182340, "mileageM": 5321, "labelsPrinted": 0, "ribbonMm": 0}
    assert payload["lastMediaChange"] is None and payload["lastMedia"] is None


def test_flags_decoded_worst_first(client, fake_tsc):
    fake_tsc.code = 0x0B | 0x20
    status.refresh()
    payload = last_status(client)
    assert payload["statusCode"] == 0x2B
    assert payload["flags"] == ["out_of_ribbon", "paper_jam", "head_opened", "printing"]


def test_change_bumps_since_and_publishes(client, fake_tsc, monkeypatch):
    status.refresh()
    first = last_status(client)
    monkeypatch.setattr(status, "now_iso", lambda: "2030-01-01T00:00:00Z")
    status.refresh()
    assert last_status(client)["since"] == first["since"]  # unchanged status keeps since
    fake_tsc.code = 0x04
    n = len(client.published)
    status.refresh()
    assert len(client.published) == n + 1
    assert last_status(client)["since"] == "2030-01-01T00:00:00Z"
    assert last_status(client)["flags"] == ["out_of_paper"]


def test_unreachable(client, fake_tsc):
    status.refresh()
    fake_tsc.close()
    status.refresh()
    payload = last_status(client)
    assert payload["reachable"] is False and payload["flags"] == [] and payload["statusCode"] is None
    assert payload["lastSeen"]  # last successful query kept


def test_busy_printer_heartbeat_does_not_probe(client, monkeypatch):
    probes = []
    monkeypatch.setattr(status, "_probe", lambda detail=False, **kw: probes.append(1) or {})
    with device_lock:
        status.refresh()
    assert probes == [] and len(client.on(STATUS_TOPIC)) == 1
    status.refresh()
    assert probes == [1]


class _Stop(Exception):
    pass


def _run_poll(monkeypatch, interval, calls_needed):
    calls = []

    def fake_refresh(wait=0, detail=True, fresh=False):
        calls.append(detail)
        if len(calls) >= calls_needed:
            raise _Stop
        return True

    monkeypatch.setattr(status, "refresh", fake_refresh)
    errors = []

    def run():
        try:
            status.poll_health(interval)
        except _Stop:
            pass
        except Exception as e:  # pragma: no cover
            errors.append(e)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, calls, errors


def test_heartbeat_every_interval(monkeypatch):
    t, calls, errors = _run_poll(monkeypatch, 0.05, 3)
    t.join(2)
    assert not t.is_alive() and not errors and len(calls) == 3


def test_request_refresh_wakes_poll_without_interval(monkeypatch):
    t, calls, _ = _run_poll(monkeypatch, None, 2)
    time.sleep(0.2)
    assert len(calls) == 1  # startup probe only, no periodic heartbeat when disabled
    status.request_refresh()
    t.join(2)
    assert calls == [True, True]  # a requested probe (print, reconnect) is detailed


def test_heartbeat_is_light_after_the_startup_probe(monkeypatch):
    t, calls, errors = _run_poll(monkeypatch, 0.05, 3)
    t.join(2)
    # startup detailed, plain heartbeats light (a stray request_refresh from another test's
    # print worker may make one of them detailed)
    assert calls[0] is True and False in calls[1:]


def test_light_probe_sends_only_esc_q(client, fake_tsc):
    status.refresh()  # startup: identity, ESC!S, counters
    fake_tsc.raw.clear()
    status.refresh(detail=False)
    time.sleep(0.2)
    assert [r for r in fake_tsc.raw if r] == [b"\x1b!?"]


def test_esc_s_kept_while_it_reports_an_error(client, fake_tsc):
    status.refresh()
    fake_tsc.ext = b"E@@@"  # error ESC!? doesn't show
    status.refresh()  # detailed probe finds it
    assert last_status(client)["flags"] == ["other_error"]
    status.refresh(detail=False)
    assert last_status(client)["flags"] == ["other_error"]  # still asked: not dropped by a light probe
    fake_tsc.ext = b"@@@@"
    status.refresh(detail=False)
    assert last_status(client)["flags"] == []


def test_counters_rate_limited(client, fake_tsc, monkeypatch):
    monkeypatch.setattr(status, "COUNTER_INTERVAL", 600.0)
    status.refresh()
    fake_tsc.settings["LABEL COUNTER"] = "182341"
    status.refresh()
    assert last_status(client)["counters"]["labelsTotal"] == 182340  # read again only after 10 min


def test_unanswered_query_of_a_hanging_printer_is_not_marked_unsupported(client, fake_tsc, monkeypatch):
    from printer_service.printers import tsc
    monkeypatch.setattr(tsc, "query_mileage", lambda *a, **k: None)
    monkeypatch.setattr(tsc, "query_status", lambda *a, **k: (_ for _ in ()).throw(OSError("timed out")))
    tsc.mark_miss("127.0.0.1", fake_tsc.port, "mileage", "~!@")
    assert not tsc.unsupported("mileage")


def test_heartbeat_interval_per_printer(tsc_config):
    from conftest import make_config
    assert status.heartbeat_interval(tsc_config) == 60
    brother_cfg = make_config({"type": "brother_ql", "identifier": "usb://0x04f9:0x2015", "model": "QL-500"})
    assert status.heartbeat_interval(brother_cfg) == status.BROTHER_HEARTBEAT


def test_brother_snapshot(monkeypatch):
    from printer_service import runtime
    from printer_service.printers import brother
    from conftest import FakeClient, make_config

    cfg = make_config({"type": "brother_ql", "identifier": "usb://0x04f9:0x2015", "model": "QL-500"})
    runtime.config = cfg
    client = FakeClient()
    status.init(client, cfg)
    monkeypatch.setattr(brother, "query_flags", lambda model, ident: (True, ["out_of_paper"]))
    status.refresh()
    payload = client.on(STATUS_TOPIC)[-1]
    assert payload["type"] == "brother_ql" and payload["model"] == "QL-500"
    assert payload["reachable"] is True and payload["flags"] == ["out_of_paper"]
    monkeypatch.setattr(brother, "query_flags", lambda model, ident: (False, []))
    status.refresh()
    assert client.on(STATUS_TOPIC)[-1]["reachable"] is False


@pytest.mark.parametrize("errors, expected", [
    ([], (True, [])),
    (["Printer turned off"], (False, [])),
    (["Main unit in use (QL-560/650TD/1050)"], (True, ["busy"])),
])
def test_brother_query_flags(monkeypatch, errors, expected):
    from printer_service.printers import brother
    monkeypatch.setattr(brother.usb.core, "find", lambda **kw: object())
    monkeypatch.setattr(brother, "query_status", lambda **kw: ({"errors": errors}, b""))
    assert brother.query_flags("QL-500", "usb://0x04f9:0x2015") == expected


def test_brother_idle_without_roll_is_out_of_paper(monkeypatch):
    from printer_service.printers import brother
    monkeypatch.setattr(brother.usb.core, "find", lambda **kw: object())
    monkeypatch.setattr(brother, "query_status", lambda **kw: ({"errors": [], "media_type": "No media"}, b""))
    assert brother.query_flags("QL-810W", "usb://0x04f9:0x209c") == (True, ["out_of_paper"])


def test_brother_silent_after_failed_print_keeps_the_print_error(monkeypatch):
    from brother_ql.exceptions import BrotherQLError
    from printer_service.printers import brother
    monkeypatch.setattr(brother, "_print_error_flags", [])
    monkeypatch.setattr(brother.usb.core, "find", lambda **kw: object())
    monkeypatch.setattr(brother, "reset_usb", lambda ident: True)
    monkeypatch.setattr(brother, "check_status", lambda model, ident: None)
    monkeypatch.setattr(brother, "convert", lambda *a, **k: b"")
    monkeypatch.setattr(brother, "send", lambda *a, **k: {
        "did_print": False, "printer_state": {"errors": ["No media when printing"]}})
    with pytest.raises(brother.BrotherStatusError):
        brother.print_labels(Image.new("1", (696, 1109)), 1, "QL-810W", "usb://0x04f9:0x209c")

    def silent(**kw):
        raise BrotherQLError("Received no data.")
    monkeypatch.setattr(brother, "query_status", silent)
    assert brother.query_flags("QL-810W", "usb://0x04f9:0x209c") == (True, ["out_of_paper"])  # not "unreachable"
    monkeypatch.setattr(brother, "query_status", lambda **kw: ({"errors": [], "media_type": "Die-cut labels"}, b""))
    assert brother.query_flags("QL-810W", "usb://0x04f9:0x209c") == (True, [])  # fixed: answers again
    monkeypatch.setattr(brother, "query_status", silent)
    assert brother.query_flags("QL-810W", "usb://0x04f9:0x209c") == (False, [])  # plain silence: unreachable


def test_brother_print_refused_without_roll(monkeypatch):
    from printer_service.printers import brother
    sent = []
    monkeypatch.setattr(brother, "query_status", lambda **kw: ({"errors": [], "media_type": "No media"}, b""))
    monkeypatch.setattr(brother, "reset_usb", lambda ident: True)
    monkeypatch.setattr(brother, "send", lambda *a, **k: sent.append(1))
    with pytest.raises(brother.BrotherStatusError) as e:
        brother.print_labels(Image.new("1", (696, 1109)), 1, "QL-810W", "usb://0x04f9:0x209c")
    assert e.value.errors == ["No media when printing"] and sent == []  # nothing sent: the printer would hang


def test_brother_query_flags_no_device(monkeypatch):
    from printer_service.printers import brother
    monkeypatch.setattr(brother.usb.core, "find", lambda **kw: None)
    assert brother.query_flags("QL-500", "usb://0x04f9:0x2015") == (False, [])


def test_brother_usb_lookup_matches_configured_vendor_product(monkeypatch):
    from printer_service.printers import brother
    finds = []
    monkeypatch.setattr(brother.usb.core, "find", lambda **kw: finds.append(kw))
    assert brother.query_flags("QL-500", "usb://0x04f9:0x2015") == (False, [])
    assert brother.reset_usb("usb://0x04f9:0x2015") is False
    assert finds == [{"idVendor": 0x04f9, "idProduct": 0x2015}] * 2


@pytest.mark.parametrize("ext, flags", [
    (b"E@@@", ["other_error"]),       # TC300 fw 2.13, ribbon missing: error without a cause
    (b"E@@D", ["out_of_ribbon"]),
    (b"E@@H", ["out_of_ribbon"]),     # ribbon jam
    (b"E@@A", ["out_of_paper"]),
    (b"E@@B", ["paper_jam"]),
    (b"E@@`", ["head_opened"]),
    (b"E@A@", ["other_error"]),       # print head overheat
    (b"@@@@", []),
])
def test_esc_s_errors_reach_flags_when_esc_q_says_normal(client, fake_tsc, ext, flags):
    fake_tsc.ext = ext  # ESC!? stays 0x00
    status.refresh()
    payload = last_status(client)
    assert payload["statusCode"] == 0 and payload["flags"] == flags


def test_brother_ql_info_logs_silenced():
    import logging
    from printer_service.printers import brother  # noqa: F401  (sets the level on import)
    assert not logging.getLogger("brother_ql.backends.helpers").isEnabledFor(logging.INFO)
    assert logging.getLogger("brother_ql.backends.helpers").isEnabledFor(logging.WARNING)


def esc_s_sent(fake):
    time.sleep(0.1)  # the fake server records a connection when it closes
    return sum(r.count(b"\x1b!S") for r in fake.raw)


@pytest.fixture
def real_cadence(monkeypatch):
    monkeypatch.setattr(status, "ESC_S_DETAIL_INTERVAL", 60.0)
    monkeypatch.setattr(status, "ESC_S_ERROR_INTERVAL", 300.0)
    monkeypatch.setattr(status, "ESC_S_FRESH_INTERVAL", 10.0)


def test_light_heartbeats_in_error_do_not_repeat_esc_s(client, fake_tsc, real_cadence, monkeypatch):
    """tsc_03 hung with ESC!S every 10 s: an error must not turn every heartbeat into ESC!? + ESC!S."""
    from printer_service.printers import tsc
    status.refresh()  # startup
    fake_tsc.code = 0x04
    status.refresh(detail=False)  # error appears: one ESC!S for the cause
    n = esc_s_sent(fake_tsc)
    for _ in range(5):
        status.refresh(detail=False)
    assert esc_s_sent(fake_tsc) == n
    assert last_status(client)["flags"] == ["out_of_paper"]
    monkeypatch.setattr(tsc, "_ext_tried_at", time.monotonic() - status.ESC_S_ERROR_INTERVAL)
    status.refresh(detail=False)  # still in error after ESC_S_ERROR_INTERVAL: asked again
    assert esc_s_sent(fake_tsc) == n + 1
    fake_tsc.code = 0x00
    status.refresh(detail=False)  # error clears: confirmed by one ESC!S
    assert esc_s_sent(fake_tsc) == n + 2 and last_status(client)["flags"] == []


def test_esc_s_only_error_kept_by_light_heartbeats_without_asking(client, fake_tsc, real_cadence):
    fake_tsc.ext = b"E@@@"  # TC300 without ribbon: ESC!? 0x00
    status.refresh()
    n = esc_s_sent(fake_tsc)
    for _ in range(3):
        status.refresh(detail=False)
    assert last_status(client)["flags"] == ["other_error"] and esc_s_sent(fake_tsc) == n


def test_detailed_probes_debounced_refresh_status_asks_unless_just_read(client, fake_tsc, real_cadence, monkeypatch):
    from printer_service.printers import tsc
    status.refresh()
    n = esc_s_sent(fake_tsc)
    status.refresh(detail=True)  # after a print batch / on reconnect, right after the last ESC!S
    assert esc_s_sent(fake_tsc) == n
    status.refresh(fresh=True)  # refresh_status within ESC_S_FRESH_INTERVAL: reuses the reading
    assert esc_s_sent(fake_tsc) == n
    monkeypatch.setattr(tsc, "_ext_tried_at", time.monotonic() - status.ESC_S_FRESH_INTERVAL)
    status.refresh(fresh=True)
    status.refresh(fresh=True)  # repeated clicks: one ESC!S
    assert esc_s_sent(fake_tsc) == n + 1


def test_garbled_esc_s_keeps_its_errors_and_fakes_no_roll_change(client, fake_tsc):
    from printer_service import consumables
    fake_tsc.ext = b"@@@D"  # byte #4 D: ribbon empty
    status.refresh()
    assert last_status(client)["flags"] == ["out_of_ribbon"]
    fake_tsc.ext = b""  # garbled / missing reply
    status.refresh()
    assert last_status(client)["flags"] == ["out_of_ribbon"]
    assert consumables.snapshot_fields()["lastMediaChange"] is None
    fake_tsc.ext = b"@@@@"
    status.refresh()
    assert last_status(client)["flags"] == []
    assert consumables.snapshot_fields()["lastMediaChange"]["cause"] == "ribbon_restored"


def test_one_missed_esc_s_reply_does_not_disable_the_post_print_check(fake_tsc):
    from printer_service.printers import tsc
    fake_tsc.ext = b""
    tsc.read_extended("127.0.0.1", fake_tsc.port)
    assert not tsc.unsupported("esc_s")
    fake_tsc.ext = b"E@@@"
    with pytest.raises(tsc.PrinterStatusError):  # ribbon missing still caught
        tsc.verify_after_print("127.0.0.1", fake_tsc.port)
    fake_tsc.ext = b""
    for _ in range(tsc.UNSUPPORTED_AFTER):
        tsc.read_extended("127.0.0.1", fake_tsc.port)
    assert not tsc.unsupported("esc_s")  # answered ESC!S before: misses never give it up


def test_network_brother_reachable_by_tcp_connect(fake_tsc):
    from printer_service.printers import brother
    assert brother.query_flags("QL-820NWB", f"tcp://127.0.0.1:{fake_tsc.port}") == (True, [])
    time.sleep(0.1)
    assert fake_tsc.prints == [] and [r for r in fake_tsc.raw if r] == []  # nothing sent
    fake_tsc.close()
    assert brother.query_flags("QL-820NWB", f"tcp://127.0.0.1:{fake_tsc.port}") == (False, [])


def test_requested_refresh_retried_while_printer_busy(monkeypatch):
    calls = []

    def fake_refresh(wait=0, detail=True, fresh=False):
        calls.append((wait, detail))
        if len(calls) >= 3:
            raise _Stop
        return len(calls) != 2  # the requested probe finds the printer busy

    monkeypatch.setattr(status, "refresh", fake_refresh)
    t = threading.Thread(target=lambda: pytest.raises(_Stop, status.poll_health, None), daemon=True)
    t.start()
    time.sleep(0.1)
    status.request_refresh()
    t.join(2)
    assert not t.is_alive()
    assert calls[1] == (status.REFRESH_WAIT, True)  # waits for the print instead of skipping
    assert calls[2][1] is True  # re-armed: probed once the printer is free


def test_refresh_reports_whether_it_probed(client):
    with device_lock:
        assert status.refresh() is False
    assert status.refresh() is True


def test_failed_due_esc_s_retried_at_the_next_probe(client, fake_tsc, real_cadence):
    status.refresh()
    fake_tsc.ext = b"@@@D"
    fake_tsc.code = 0x01  # head opened: ESC!? error appears -> ESC!S due
    fake_tsc.ext = b""  # ... but garbled
    status.refresh(detail=False)
    n = esc_s_sent(fake_tsc)
    fake_tsc.ext = b"@@@D"
    status.refresh(detail=False)  # not 60 / 300 s later: next probe
    assert esc_s_sent(fake_tsc) == n + 1
    assert last_status(client)["flags"] == ["out_of_ribbon", "head_opened"]


def test_giving_up_esc_s_fakes_no_roll_change(client, fake_tsc):
    from printer_service import consumables
    from printer_service.printers import tsc
    fake_tsc.ext = b""  # firmware without ESC!S: never a valid reply
    for _ in range(tsc.UNSUPPORTED_AFTER + 1):
        status.refresh()
    assert tsc.unsupported("esc_s") and last_status(client)["flags"] == []
    assert consumables.snapshot_fields()["lastMediaChange"] is None  # not ribbon_restored
    fake_tsc.code = 0x01
    status.refresh()
    fake_tsc.code = 0x00
    status.refresh()
    assert consumables.snapshot_fields()["lastMediaChange"]["cause"] == "head_closed"  # detection goes on


def test_light_probe_sends_only_esc_q_even_after_unreachable(client, fake_tsc, monkeypatch):
    status.refresh()
    monkeypatch.setattr(status, "_tsc_down", True)  # e.g. down during a restart
    fake_tsc.raw.clear()
    assert status.probe_now(light=True) is True
    time.sleep(0.1)
    assert [r for r in fake_tsc.raw if r] == [b"\x1b!?"]
    assert status._tsc_down  # the next normal probe is detailed


def test_post_print_esc_s_unanswered(fake_tsc):
    from printer_service.printers import tsc
    fake_tsc.ext = b"E@@@"
    tsc.read_extended("127.0.0.1", fake_tsc.port)  # known: ribbon missing
    fake_tsc.ext = b""  # garbled twice
    with pytest.raises(tsc.PrinterStatusError):
        tsc.verify_after_print("127.0.0.1", fake_tsc.port)
    tsc._ext_last = b"@@@@"
    with pytest.raises(OSError):  # garbled / silent from a printer that answered ESC!S before: no answer
        tsc.verify_after_print("127.0.0.1", fake_tsc.port)
    tsc._ext_last = None
    tsc._misses.clear()
    tsc.verify_after_print("127.0.0.1", fake_tsc.port)  # never answered ESC!S: old firmware, passes
    tsc._misses.clear()
    tsc._unsupported.clear()
    fake_tsc.close()
    with pytest.raises(OSError):  # no answer at all is not "no error"
        tsc.verify_after_print("127.0.0.1", fake_tsc.port)


def test_label_not_confirmed_when_no_poll_answers(fake_tsc, monkeypatch):
    from printer_service.printers import tsc
    monkeypatch.setattr(tsc, "query_status", lambda *a, **k: (_ for _ in ()).throw(OSError("timed out")))
    with pytest.raises(OSError):
        tsc.send_and_verify("127.0.0.1", fake_tsc.port, b"PRINT 1,1\r\n", label_count=1)


def test_failed_esc_s_retried_once_not_every_heartbeat(client, fake_tsc, real_cadence, monkeypatch):
    """A printer answering ESC!? in 0.5-2 s never counts a miss: the retry itself must be bounded."""
    from printer_service.printers import tsc
    real_q = tsc.query_status

    def slow_esc_q(address, port, timeout=2.0):
        if timeout < 2.0:  # the 0.5 s miss cross-check times out
            raise TimeoutError("timed out")
        return real_q(address, port, timeout)

    attempts = []

    def silent_esc_s(*a, **k):
        attempts.append(1)
        raise tsc.ExtendedStatusUnsupported("invalid ESC!S reply b''")

    monkeypatch.setattr(tsc, "query_status", slow_esc_q)
    monkeypatch.setattr(tsc, "query_extended_status", silent_esc_s)
    for _ in range(20):
        status.refresh(detail=False)
    assert len(attempts) <= 2


def test_silent_post_print_round_counts_one_miss(fake_tsc, monkeypatch):
    from printer_service.printers import tsc
    monkeypatch.setattr(tsc, "query_extended_status",
                        lambda *a, **k: (_ for _ in ()).throw(tsc.ExtendedStatusUnsupported("invalid ESC!S reply b''")))
    tsc.verify_after_print("127.0.0.1", fake_tsc.port)
    assert tsc._misses == {"esc_s": 1} and not tsc.unsupported("esc_s")


def test_missed_post_print_check_still_fails_a_known_error(fake_tsc, monkeypatch):
    from printer_service.printers import tsc
    fake_tsc.ext = b"E@@@"
    with pytest.raises(tsc.PrinterStatusError):
        tsc.verify_after_print("127.0.0.1", fake_tsc.port)  # known: ribbon missing
    monkeypatch.setattr(tsc, "_misses", {"esc_s": tsc.UNSUPPORTED_AFTER - 1})
    monkeypatch.setattr(tsc, "query_extended_status",
                        lambda *a, **k: (_ for _ in ()).throw(ConnectionResetError("reset")))
    with pytest.raises(tsc.PrinterStatusError):  # the round still fails on the known error
        tsc.verify_after_print("127.0.0.1", fake_tsc.port)
    assert not tsc.unsupported("esc_s")  # answered before: not given up


def _slow_esc_s(monkeypatch, delay):
    """ESC!S that answers only after `delay` s (printer busy right after a print)."""
    from printer_service.printers import tsc
    real = tsc.query_extended_status

    def q(address, port, timeout=2.0):
        if delay > timeout:
            time.sleep(timeout)
            raise tsc.ExtendedStatusUnsupported("invalid ESC!S reply b''")
        return real(address, port, timeout=timeout)

    monkeypatch.setattr(tsc, "query_extended_status", q)


def test_slow_post_print_esc_s_answered_by_the_longer_retry(fake_tsc, monkeypatch):
    from printer_service.printers import tsc
    assert tsc.read_extended("127.0.0.1", fake_tsc.port) == b"@@@@"  # answered ESC!S before
    _slow_esc_s(monkeypatch, 0.7)
    tsc.verify_after_print("127.0.0.1", fake_tsc.port)  # no OSError: the round stays printed


def test_slow_esc_s_never_switches_the_ribbon_check_off(fake_tsc, monkeypatch):
    from printer_service.printers import tsc
    assert tsc.read_extended("127.0.0.1", fake_tsc.port) == b"@@@@"
    _slow_esc_s(monkeypatch, 3.0)  # busier than both attempts wait
    for _ in range(tsc.UNSUPPORTED_AFTER):
        with pytest.raises(OSError) as e:
            tsc.verify_after_print("127.0.0.1", fake_tsc.port)
        assert not isinstance(e.value, tsc.PrinterStatusError)
    assert not tsc.unsupported("esc_s")
    monkeypatch.undo()
    fake_tsc.ext = b"E@@@"  # ribbon removed later: still caught
    with pytest.raises(tsc.PrinterStatusError):
        tsc.verify_after_print("127.0.0.1", fake_tsc.port)


def test_esc_s_only_error_not_masked_by_another_esc_q_error(fake_tsc):
    from printer_service.printers import tsc
    fake_tsc.ext = b"E@@@"  # ribbon missing: other_error only on ESC!S
    fake_tsc.code = 0x00
    with pytest.raises(tsc.PrinterStatusError):
        tsc.verify_after_print("127.0.0.1", fake_tsc.port)
    fake_tsc.ext = b"E@A@"  # head overheat (byte #3 cause) is not covered by a paper out on ESC!?
    fake_tsc.code = 0x04
    with pytest.raises(tsc.PrinterStatusError):
        tsc.verify_after_print("127.0.0.1", fake_tsc.port)
    fake_tsc.ext = b"@@@A"  # paper out on both: came after the labels, they stay confirmed
    fake_tsc.code = 0x04
    tsc.verify_after_print("127.0.0.1", fake_tsc.port)


@pytest.mark.parametrize("esc_q", [0x04, 0x01])  # paper out / head opened right after the last label
def test_causeless_esc_s_error_covered_by_any_esc_q_error(fake_tsc, esc_q):
    """TC300 ESC!S for paper out / head open never captured: a cause-less "E@@@" must not fail a printed round."""
    from printer_service.printers import tsc
    fake_tsc.ext = b"E@@@"
    fake_tsc.code = esc_q
    tsc.verify_after_print("127.0.0.1", fake_tsc.port)


def test_silent_printer_after_a_cached_esc_s_error_is_unreachable(fake_tsc, monkeypatch):
    from printer_service.printers import tsc
    fake_tsc.ext = b"E@@@"
    tsc.read_extended("127.0.0.1", fake_tsc.port)  # cached: ribbon missing
    monkeypatch.setattr(tsc, "query_extended_status",
                        lambda *a, **k: (_ for _ in ()).throw(TimeoutError("timed out")))
    monkeypatch.setattr(tsc, "query_status", lambda *a, **k: (_ for _ in ()).throw(TimeoutError("timed out")))
    with pytest.raises(OSError) as e:
        tsc.verify_after_print("127.0.0.1", fake_tsc.port)
    assert not isinstance(e.value, tsc.PrinterStatusError)  # note unreachable, not the cached error


def test_esc_s_retry_dropped_after_a_newer_post_print_reading(client, fake_tsc, real_cadence):
    from printer_service.printers import tsc
    status.refresh()
    fake_tsc.code = 0x01  # head opened: ESC!? error appears -> ESC!S due
    fake_tsc.ext = b""  # ... but garbled: retry armed
    status.refresh(detail=False)
    fake_tsc.ext = b"@@@@"
    tsc.verify_after_print("127.0.0.1", fake_tsc.port)  # a print round reads ESC!S fine
    n = esc_s_sent(fake_tsc)
    status.refresh(detail=False)
    assert esc_s_sent(fake_tsc) == n  # the newer reading stands, no extra ESC!S
