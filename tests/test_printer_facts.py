"""Spec §5: lastSeen, lifetime counters and identity survive a service restart (state file)."""
import json
import logging

from printer_service import consumables, status
from printer_service.printers import tsc

from conftest import FakeClient, TOPIC


def saved():
    return json.loads(consumables.STATE_PATH.read_text())["lastPrinter"]


def restart(monkeypatch):
    """Wipe in-memory state like a new process, then load from disk."""
    monkeypatch.setattr(consumables, "_state", consumables._default_state())
    monkeypatch.setattr(consumables, "_saved_last_seen", None)
    monkeypatch.setattr(status, "_tsc_info_done", False)
    monkeypatch.setattr(status, "_tsc_identity_read", set())
    monkeypatch.setattr(status, "_probed", False)
    monkeypatch.setattr(status, "_last_flags", None)
    consumables.load()


def test_successful_probe_persists_facts(client, fake_tsc):
    status.refresh()
    facts = saved()
    assert facts["model"] == "TC300" and facts["serial"] == "SN123" and facts["firmware"] == "V1.0 EZ"
    assert facts["labelsTotal"] == 182340 and facts["mileageM"] == 5321
    assert facts["lastSeen"] == status.snapshot()["lastSeen"]


def test_unreachable_at_start_carries_last_known_facts(client, fake_tsc, tsc_config, monkeypatch, caplog):
    status.refresh()
    seen = status.snapshot()["lastSeen"]
    fake_tsc.close()
    restart(monkeypatch)
    c = FakeClient()
    status.init(c, tsc_config)
    with caplog.at_level(logging.WARNING, logger="printer_service.status"):
        status.refresh()
    payload = c.on(f"{TOPIC}/status")[-1]
    assert payload["reachable"] is False
    assert payload["lastSeen"] == seen
    assert payload["counters"]["labelsTotal"] == 182340 and payload["counters"]["mileageM"] == 5321
    assert payload["model"] == "TC300" and payload["serial"] == "SN123" and payload["firmware"] == "V1.0 EZ"
    assert "Printer unreachable" in caplog.text  # logged at startup, not only on a transition


def test_first_answer_after_restart_requeries_identity(client, fake_tsc, tsc_config, monkeypatch):
    status.refresh()
    restart(monkeypatch)
    status.init(FakeClient(), tsc_config)
    fake_tsc.settings["VERSION"] = "V2.0"
    status.refresh()
    assert status.snapshot()["firmware"] == "V2.0"
    assert saved()["firmware"] == "V2.0"


def test_last_seen_write_throttled(monkeypatch):
    writes = []
    real_save = consumables._save
    monkeypatch.setattr(consumables, "_save", lambda: (writes.append(1), real_save()))
    facts = {"model": "TC300", "labelsTotal": 10}
    consumables.record_printer_facts({**facts, "lastSeen": "2030-01-01T00:00:00Z"})
    assert len(writes) == 1  # first facts
    consumables.record_printer_facts({**facts, "lastSeen": "2030-01-01T00:01:00Z"})
    consumables.record_printer_facts({**facts, "lastSeen": "2030-01-01T00:09:59Z"})
    assert len(writes) == 1  # only lastSeen moved, < 10 min
    assert saved()["lastSeen"] == "2030-01-01T00:00:00Z"
    consumables.record_printer_facts({**facts, "lastSeen": "2030-01-01T00:10:00Z"})
    assert len(writes) == 2 and saved()["lastSeen"] == "2030-01-01T00:10:00Z"
    consumables.record_printer_facts({**facts, "labelsTotal": 11, "lastSeen": "2030-01-01T00:10:30Z"})
    assert len(writes) == 3  # another fact changed
    consumables.record_printer_facts({**facts, "labelsTotal": 11, "lastSeen": "2030-01-01T00:11:00Z"})
    assert len(writes) == 3
    consumables.flush_last_seen()  # became unreachable: exact lastSeen saved
    assert len(writes) == 4 and saved()["lastSeen"] == "2030-01-01T00:11:00Z"
    consumables.flush_last_seen()
    assert len(writes) == 4  # nothing new


def test_becoming_unreachable_flushes_last_seen(client, fake_tsc, monkeypatch):
    status.refresh()
    # pretend the saved lastSeen is older than the in-memory one (throttled)
    monkeypatch.setattr(consumables, "_saved_last_seen", "2000-01-01T00:00:00Z")
    fake_tsc.close()
    status.refresh()
    assert saved()["lastSeen"] == status.snapshot()["lastSeen"]


def test_old_state_file_without_printer_facts_loads(tsc_config, monkeypatch):
    consumables.STATE_PATH.write_text(json.dumps({
        "labelsPrinted": 7, "ribbonMm": 70.0, "lastMediaChange": None, "lastMedia": None, "lastJobSize": None,
    }))
    restart(monkeypatch)
    assert consumables.snapshot_fields()["counters"]["labelsPrinted"] == 7
    assert consumables.printer_facts() == dict.fromkeys(consumables.PRINTER_FACTS)
    snap = status.initial_snapshot(tsc_config)
    assert snap["lastSeen"] is None and snap["counters"]["labelsTotal"] is None and snap["model"] is None


def test_identity_miss_keeps_last_known_and_retries(client, fake_tsc, tsc_config, monkeypatch):
    status.refresh()
    restart(monkeypatch)
    status.init(FakeClient(), tsc_config)
    del fake_tsc.settings["MODEL"]  # tsc_03: MODEL unanswered once right after a service switch
    status.refresh()
    assert status.snapshot()["model"] == "TC300" and saved()["model"] == "TC300"  # not wiped to null
    assert not tsc.unsupported("model")
    fake_tsc.settings["MODEL"] = "TC310"
    status.refresh()  # next detailed probe asks again
    assert status.snapshot()["model"] == "TC310"


def test_identity_given_up_after_repeated_misses(client, fake_tsc):
    del fake_tsc.settings["SERIAL"]  # TC300 never answers SERIAL
    for _ in range(tsc.UNSUPPORTED_AFTER):
        status.refresh()
    assert tsc.unsupported("serial")
