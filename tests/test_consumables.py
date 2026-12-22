"""Spec §6: service counters, persistence, roll-change detection."""
import json
import threading
import time

import pytest
from PIL import Image

from printer_service import consumables, imaging, status, worker

from conftest import TOPIC


def _job(w, h, url):
    img = Image.new("L", (w, h), 255)
    return {"url": url, "width": w, "height": h, "print_id": None, "msg_rx": {"width": w, "height": h},
            "image_data": (img, imaging.to_bitmap_bytes(img))}


def _wait(cond, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def counters():
    return consumables.snapshot_fields()["counters"]


def test_single_column_counts_label_and_ribbon_per_label(tsc_config, fake_tsc, print_worker):
    for _ in range(3):
        print_worker.put(_job(584, 280, "a"))  # SIZE 50 mm,25 mm / GAP 3 mm
    assert _wait(lambda: counters()["labelsPrinted"] == 3)
    assert counters() == {"labelsPrinted": 3, "ribbonMm": 3 * 28}
    assert consumables.snapshot_fields()["lastMedia"] == {"widthMm": 50, "heightMm": 25, "gapMm": 3}
    assert len(fake_tsc.prints) == 3


def test_multi_column_partial_row_counts_blank_cells_and_ribbon_per_row(tsc_config, fake_tsc, print_worker):
    for i in range(4):
        print_worker.put(_job(106, 106, f"m{i}"))  # 6-col tape: 4 labels + 2 blank cells
    assert _wait(lambda: counters()["labelsPrinted"] == 6)
    time.sleep(0.5)
    assert counters() == {"labelsPrinted": 6, "ribbonMm": round(9.5 + 2.57)}  # whole row consumed, one row of ribbon
    assert consumables.snapshot_fields()["lastMedia"] == {"widthMm": 71.95, "heightMm": 9.5, "gapMm": 2.57}
    assert len(fake_tsc.prints) == 1
    assert fake_tsc.prints[0].count(b"BITMAP ") == 4  # blank cells aren't printed, just fed


def test_failed_print_counts_nothing(tsc_config, fake_tsc, print_worker):
    fake_tsc.code = 0x04
    print_worker.put(_job(584, 280, "fail"))
    assert _wait(lambda: any(r for r in fake_tsc.raw))
    time.sleep(0.5)
    assert counters() == {"labelsPrinted": 0, "ribbonMm": 0}


def test_print_requests_status_refresh(tsc_config, fake_tsc, print_worker):
    print_worker.put(_job(584, 280, "r"))
    assert _wait(status._refresh.is_set)


def test_ribbon_fraction_accumulates():
    for _ in range(10):
        consumables.add_printed(6, (106, 106), 12.07)
    assert counters() == {"labelsPrinted": 60, "ribbonMm": 121}  # 120.7 rounded, not 10 * 12


def test_persistence_across_restart(monkeypatch):
    consumables.add_printed(5, (584, 280), 140.0, {"widthMm": 50, "heightMm": 25, "gapMm": 3})
    consumables.record_media_change("paper_restored")
    saved = json.loads(consumables.STATE_PATH.read_text())
    assert saved["labelsPrinted"] == 5 and saved["lastJobSize"] == [584, 280]
    # simulate a restart: wipe memory, load from disk
    monkeypatch.setattr(consumables, "_state", {
        "labelsPrinted": 0, "ribbonMm": 0.0, "lastMediaChange": None, "lastMedia": None, "lastJobSize": None,
    })
    consumables.load()
    fields = consumables.snapshot_fields()
    assert fields["counters"] == {"labelsPrinted": 5, "ribbonMm": 140}
    assert fields["lastMediaChange"]["cause"] == "paper_restored"
    assert fields["lastMedia"] == {"widthMm": 50, "heightMm": 25, "gapMm": 3}
    assert consumables.last_job_size() == (584, 280)
    consumables.add_printed(1, (584, 280), 28.0)
    assert counters()["labelsPrinted"] == 6  # monotonic after restart


def test_missing_or_corrupt_state_starts_at_zero():
    consumables.load()  # no file
    assert counters() == {"labelsPrinted": 0, "ribbonMm": 0}
    consumables.STATE_PATH.write_text("{not json")
    consumables.load()
    assert counters() == {"labelsPrinted": 0, "ribbonMm": 0}


@pytest.mark.parametrize("prev, new, cause", [
    (["head_opened"], [], "head_closed"),
    (["out_of_paper"], [], "paper_restored"),
    (["out_of_ribbon"], [], "ribbon_restored"),
    (["paper_jam"], [], "paper_jam_cleared"),
    (["paper_jam", "head_opened"], [], "paper_jam_cleared"),
    (["out_of_paper", "paper_jam"], [], "paper_restored"),
    (["out_of_ribbon", "out_of_paper", "head_opened"], [], "ribbon_restored"),  # most specific wins
    (["out_of_paper", "head_opened"], ["head_opened"], "paper_restored"),
    (["head_opened"], ["head_opened"], None),
    ([], ["out_of_paper"], None),
    (None, [], None),  # first reading after start
])
def test_media_change_cause(prev, new, cause):
    assert consumables.media_change_cause(prev, new) == cause


def test_roll_change_from_probes_latest_wins(client, fake_tsc):
    consumables.add_printed(10, (584, 280), 280.0)
    fake_tsc.code = 0x04
    status.refresh()
    fake_tsc.code = 0x00
    status.refresh()
    lmc = client.on(f"{TOPIC}/status")[-1]["lastMediaChange"]
    assert lmc["cause"] == "paper_restored"
    assert lmc["counters"] == {"labelsPrinted": 10, "ribbonMm": 280}
    assert lmc["ts"]

    consumables.add_printed(2, (584, 280), 56.0)
    fake_tsc.code = 0x01
    status.refresh()
    fake_tsc.code = 0x00
    status.refresh()
    lmc = client.on(f"{TOPIC}/status")[-1]["lastMediaChange"]
    assert lmc["cause"] == "head_closed"
    assert lmc["counters"] == {"labelsPrinted": 12, "ribbonMm": 336}
    assert json.loads(consumables.STATE_PATH.read_text())["lastMediaChange"] == lmc  # persisted


def test_unreachable_reading_does_not_reset_detection(client, fake_tsc, monkeypatch):
    real_query = status.tsc.query_status
    down = {"on": False}

    def query(*a, **k):
        if down["on"]:
            raise OSError("down")
        return real_query(*a, **k)

    monkeypatch.setattr(status.tsc, "query_status", query)
    fake_tsc.code = 0x08
    status.refresh()
    down["on"] = True
    status.refresh()
    assert client.on(f"{TOPIC}/status")[-1]["reachable"] is False
    down["on"] = False
    fake_tsc.code = 0x00
    status.refresh()
    assert consumables.snapshot_fields()["lastMediaChange"]["cause"] == "ribbon_restored"


def test_default_state_path_next_to_config():
    """Fresh interpreter: the autouse fixture patches STATE_PATH in this process."""
    import subprocess
    import sys
    code = ("from printer_service import config, consumables; "
            "print(consumables.STATE_PATH.is_absolute(), consumables.STATE_PATH.parent == config.CONFIG_PATH.parent)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         cwd="/", env={"PYTHONPATH": str(consumables.Path(consumables.__file__).resolve().parents[1])})
    assert out.stdout.split() == ["True", "True"]


def _record_confirms(monkeypatch):
    from printer_service.printers import device_lock
    confirms = []
    monkeypatch.setattr(worker, "confirm_all", lambda ids, status, note=None: confirms.append(
        (list(ids), status, note, device_lock.locked())))
    return confirms


def _job_id(w, h, url, pid):
    return {**_job(w, h, url), "print_id": pid}


def test_esc_s_once_per_batch_and_its_error_fails_the_whole_batch(tsc_config, fake_tsc, print_worker, monkeypatch):
    confirms = _record_confirms(monkeypatch)
    for i in range(3):
        print_worker.put(_job_id(584, 280, "b", f"ok{i}"))
    assert _wait(lambda: confirms)
    time.sleep(0.2)
    assert sum(r.count(b"\x1b!S") for r in fake_tsc.raw) == 1  # not one per label
    assert confirms == [(["ok0", "ok1", "ok2"], 1, None, False)]

    confirms.clear()
    fake_tsc.ext = b"E@@@"  # TC300 without ribbon: ESC!? 0x00, nothing printed
    for i in range(3):
        print_worker.put(_job_id(584, 280, "c", f"nr{i}"))
    assert _wait(lambda: confirms)
    assert confirms == [(["nr0", "nr1", "nr2"], 2, "other_error", False)]
    assert counters()["labelsPrinted"] == 3  # only the first batch counted


def test_confirm_and_state_write_outside_device_lock_once_per_batch(tsc_config, fake_tsc, print_worker, monkeypatch):
    confirms = _record_confirms(monkeypatch)
    saves = []
    real_save = consumables._save
    monkeypatch.setattr(consumables, "_save", lambda: (saves.append(1), real_save()))
    for i in range(3):
        print_worker.put(_job_id(584, 280, "s", f"id{i}"))
    assert _wait(lambda: confirms)
    assert all(locked is False for *_x, locked in confirms)
    assert len(saves) == 1 and counters()["labelsPrinted"] == 3


def test_counter_failure_never_fails_a_printed_label(tsc_config, fake_tsc, print_worker, monkeypatch):
    confirms = _record_confirms(monkeypatch)
    monkeypatch.setattr(consumables, "add_printed", lambda *a, **k: 1 / 0)
    print_worker.put(_job_id(584, 280, "z", "p1"))
    assert _wait(lambda: confirms)
    assert confirms == [(["p1"], 1, None, False)]


def test_invalid_state_values_dropped_on_load(caplog):
    consumables.STATE_PATH.write_text(json.dumps({
        "labelsPrinted": None, "ribbonMm": "12", "lastJobSize": [584], "lastMedia": {"widthMm": 50},
        "lastPrinter": {"lastSeen": "yesterday", "model": "TC300", "labelsTotal": "x"},
    }))
    consumables.load()
    assert counters() == {"labelsPrinted": 0, "ribbonMm": 0}
    assert consumables.last_job_size() is None
    assert consumables.snapshot_fields()["lastMedia"] == {"widthMm": 50}
    facts = consumables.printer_facts()
    assert facts["model"] == "TC300" and facts["lastSeen"] is None and facts["labelsTotal"] is None
    assert "Ignoring invalid labelsPrinted" in caplog.text
    consumables.add_printed(1, (584, 280), 28.0)  # used to raise TypeError after the label printed
    assert counters()["labelsPrinted"] == 1


def test_one_esc_s_per_round_across_distinct_labels(tsc_config, fake_tsc, print_worker, monkeypatch):
    """43 serial labels = 43 URLs: one ESC!S per worker round, not per distinct label."""
    confirms = _record_confirms(monkeypatch)
    for i in range(3):
        print_worker.put(_job_id(584, 280, f"serial{i}", f"s{i}"))
    assert _wait(lambda: len(confirms) == 3)
    time.sleep(0.2)
    assert sum(r.count(b"\x1b!S") for r in fake_tsc.raw) == 1
    assert sorted(c[0][0] for c in confirms) == ["s0", "s1", "s2"] and all(c[1] == 1 for c in confirms)

    confirms.clear()
    fake_tsc.ext = b"E@@@"
    for i in range(3):
        print_worker.put(_job_id(584, 280, f"bad{i}", f"b{i}"))
    assert _wait(lambda: len(confirms) == 3)
    assert all(c[1:3] == (2, "other_error") for c in confirms)  # every job of the round fails


def test_crash_in_one_batch_does_not_drop_the_round(tsc_config, fake_tsc, print_worker, monkeypatch):
    confirms = _record_confirms(monkeypatch)
    real = worker._print_batch

    def flaky(batch):
        if batch[0]["url"] == "boom":
            raise RuntimeError("unexpected")
        return real(batch)

    monkeypatch.setattr(worker, "_print_batch", flaky)
    bad = {**_job_id(584, 280, "boom", "x1"), "on_done": lambda e: 1 / 0}  # failing callback too
    print_worker.put(bad)
    print_worker.put(_job_id(584, 280, "fine", "x2"))
    assert _wait(lambda: len(confirms) == 2)
    assert sorted((c[0], c[1]) for c in confirms) == [(["x1"], 2), (["x2"], 1)]
    assert worker.idle()


def test_intake_counts_as_busy_and_closes():
    with worker.intake():
        assert not worker.idle() and not worker.close_intake()
    assert worker.close_intake()  # idle: closed
    entered = []

    def receive():
        with worker.intake():
            entered.append(1)

    t = threading.Thread(target=receive, daemon=True)
    t.start()
    time.sleep(0.2)
    assert entered == []  # a job arriving after close waits
    worker.open_intake()
    t.join(1)
    assert entered == [1]


def _after_label(monkeypatch, n, action):
    """Run `action(i)` around the i-th label's send_and_verify (1-based); it may raise instead of printing."""
    from printer_service.printers import tsc
    real, calls = tsc.send_and_verify, []

    def send_and_verify(address, port, cmd, label_count, timeout=2.0):
        calls.append(1)
        if len(calls) == n:
            return action(lambda: real(address, port, cmd, label_count, timeout))
        return real(address, port, cmd, label_count, timeout)

    monkeypatch.setattr(tsc, "send_and_verify", send_and_verify)


def test_paper_out_at_copy_k_keeps_earlier_copies_confirmed(tsc_config, fake_tsc, print_worker, monkeypatch):
    """Spec §7: an ESC!? error at copy k leaves copies 1..k-1 confirmed; no round ESC!S overrides that."""
    from printer_service.printers import tsc
    confirms = _record_confirms(monkeypatch)

    def paper_out(_print):
        fake_tsc.code, fake_tsc.ext = 0x04, b"@@@A"
        raise tsc.PrinterStatusError(0x04, "post_print")

    _after_label(monkeypatch, 3, paper_out)
    for i in range(3):
        print_worker.put(_job_id(584, 280, "same", f"p{i}"))
    assert _wait(lambda: sum(len(c[0]) for c in confirms) >= 3)
    time.sleep(0.2)
    assert confirms == [(["p0", "p1"], 1, None, False), (["p2"], 2, "out_of_paper", False)]
    assert sum(r.count(b"\x1b!S") for r in fake_tsc.raw) == 0
    assert counters()["labelsPrinted"] == 2


def test_error_after_the_last_label_seen_by_esc_q_fails_nothing(tsc_config, fake_tsc, print_worker, monkeypatch):
    """Paper runs out right after the round's last label: ESC!S and ESC!? both report it."""
    confirms = _record_confirms(monkeypatch)

    def then_paper_out(do_print):
        do_print()
        fake_tsc.code, fake_tsc.ext = 0x04, b"@@@A"

    _after_label(monkeypatch, 3, then_paper_out)
    for i in range(3):
        print_worker.put(_job_id(584, 280, "same", f"q{i}"))
    assert _wait(lambda: confirms)
    time.sleep(0.2)
    assert confirms == [(["q0", "q1", "q2"], 1, None, False)]


@pytest.mark.parametrize("pre_code, skipped", [(0x01, True), (0x10, False)])
def test_only_an_esc_q_error_mid_round_skips_the_round_esc_s(tsc_config, fake_tsc, monkeypatch, pre_code, skipped):
    from printer_service.printers import tsc
    confirms = _record_confirms(monkeypatch)
    fake_tsc.ext = b"E@@@"  # ribbon missing all along, ESC!? 0x00
    jobs = [_job_id(584, 280, "u", f"p{i}") for i in range(3)]
    worker._finish_round([worker._Outcome(jobs, printed=2, error=tsc.PrinterStatusError(pre_code, "pre_print"))])
    esc_s = sum(r.count(b"\x1b!S") for r in fake_tsc.raw)
    if skipped:  # head opened at copy 3: copies 1-2 stand
        assert esc_s == 0 and confirms[0][:2] == (["p0", "p1"], 1)
    else:  # a pause says nothing about the ribbon: ESC!S decides, the round fails
        assert esc_s >= 1 and not any(status == 1 for _ids, status, *_ in confirms)
