"""Spec §5: status snapshot on <topicName>/status."""
import threading
import time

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
    monkeypatch.setattr(status, "_probe", lambda detail=False: probes.append(1) or {})
    with device_lock:
        status.refresh()
    assert probes == [] and len(client.on(STATUS_TOPIC)) == 1
    status.refresh()
    assert probes == [1]


class _Stop(Exception):
    pass


def _run_poll(monkeypatch, interval, calls_needed):
    calls = []

    def fake_refresh(wait=0, detail=True):
        calls.append(detail)
        if len(calls) >= calls_needed:
            raise _Stop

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
    status._mark_unsupported("127.0.0.1", fake_tsc.port, "mileage", "~!@")
    assert "mileage" not in status._tsc_unsupported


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
