"""Spec §7: confirmPrint note keys (worker.failure_note)."""
import socket

import pytest

from printer_service import worker
from printer_service.printers import UnsupportedSizeError, brother, tsc


@pytest.mark.parametrize("code, note", [
    (0x01, "head_opened"),
    (0x02, "paper_jam"),
    (0x04, "out_of_paper"),
    (0x08, "out_of_ribbon"),
    (0x80, "other_error"),
    (0x11, "head_opened,pause"),
    # several bits -> comma-joined worst first (danger before info), printing dropped
    (0x0B, "out_of_ribbon,paper_jam,head_opened"),
    (0x8F | 0x10 | 0x20, "out_of_paper,out_of_ribbon,paper_jam,other_error,head_opened,pause"),
])
def test_tsc_status_bits(code, note):
    assert worker.failure_note(tsc.PrinterStatusError(code, "post_print")) == note


@pytest.mark.parametrize("exc", [
    OSError("no response to status query"),
    socket.timeout("timed out"),
    ConnectionRefusedError(),
    ConnectionResetError(),
])
def test_unreachable(exc):
    assert worker.failure_note(exc) == "unreachable"


def test_unsupported_size_from_tsc_and_brother():
    with pytest.raises(UnsupportedSizeError) as e:
        tsc.print_batch("127.0.0.1", 1, {"width": 123, "height": 45}, b"", 1)
    assert worker.failure_note(e.value) == "unsupported_size:123x45"
    with pytest.raises(UnsupportedSizeError) as e:
        brother.select_brother_label_size(7, 8)
    assert worker.failure_note(e.value) == "unsupported_size:7x8"


def test_image_fetch_failed(monkeypatch, tsc_config):
    """A failed image download confirms status 2 with note image_fetch_failed."""
    from types import SimpleNamespace

    from printer_service import mqtt

    confirmed = []
    monkeypatch.setattr(mqtt, "fetch_image", lambda url: (_ for _ in ()).throw(ValueError("404")))
    monkeypatch.setattr(worker, "confirm_all", lambda ids, status, note=None: confirmed.append((ids, status, note)))
    msg = SimpleNamespace(retain=False, payload=b'{"url": "https://mss/x.png", "width": 584, "height": 280, "printHistoryId": 7}')
    mqtt.message_handle(None, tsc_config, msg)
    assert confirmed == [([7], 2, "image_fetch_failed")]


@pytest.mark.parametrize("errors, note", [
    (["No media when printing"], "out_of_paper"),
    (["End of media (die-cut size only)"], "out_of_paper"),
    (["Media cannot be fed (also when the media end is detected)"], "out_of_paper"),
    (["Replace media error"], "replace_media"),
    (["Tape cutter jam"], "cutter_jam"),
    (["Cover opened while printing (Except QL-500)"], "head_opened"),
    (["Transmission / Communication error"], "communication_error"),
    (["Expansion buffer full error"], "communication_error"),
    (["Communication buffer full error (not used)"], "communication_error"),
    (["Main unit in use (QL-560/650TD/1050)"], "busy"),
    (["Fan doesn't work (QL-1050/1060N)"], "other_error"),
    (["System error"], "other_error"),
    (["something new"], "other_error"),
    (["Printer turned off"], "unreachable"),
    # several -> deduplicated, worst first
    (["Cover opened while printing (Except QL-500)", "End of media (die-cut size only)", "No media when printing"],
     "out_of_paper,head_opened"),
])
def test_brother_errors(errors, note):
    assert worker.failure_note(brother.BrotherStatusError(errors)) == note


def test_brother_error_flags_turned_off_is_not_a_flag():
    assert brother.error_flags(["Printer turned off", "Tape cutter jam"]) == (["cutter_jam"], True)


def test_anything_else_is_other_error():
    assert worker.failure_note(RuntimeError("Label 1/1 did not confirm printing")) == "other_error"


def test_paused_before_send_is_pause():
    assert worker.failure_note(tsc.PrinterStatusError(0x10, "pre_print")) == "pause"


def test_mis_sized_bitmap_is_image_size_mismatch(fake_tsc):
    with pytest.raises(tsc.BitmapSizeError) as e:
        tsc.print_batch("127.0.0.1", fake_tsc.port, {"width": 584, "height": 280}, b"\x00" * 10, 1)
    assert worker.failure_note(e.value) == "image_size_mismatch"
    assert fake_tsc.raw == []  # rejected before anything was sent


def test_retained_print_job_ignored(monkeypatch, tsc_config):
    from types import SimpleNamespace

    from printer_service import mqtt
    fetched = []
    monkeypatch.setattr(mqtt, "fetch_image", lambda url: fetched.append(url))
    mqtt.message_handle(None, tsc_config, SimpleNamespace(
        retain=True, payload=b'{"url": "https://mss/x.png", "width": 584, "height": 280}'))
    assert fetched == []
