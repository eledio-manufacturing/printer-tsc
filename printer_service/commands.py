"""MSS commands on `<topicName>/cmd`, replies on `<topicName>/result` (MSS printer view spec §8).

Request:  {"request_id": "…", "cmd": "restart" | "test_print" | "refresh_status", "target"?: "service",
           "width"?: px, "height"?: px (test_print label size, both or none)}
Replies:  {"request_id": "…", "status": "received", "ts": "…"} right after the command is accepted,
          then {"request_id": "…", "status": "ok" | "error", "error": null | "<text>", "ts": "…"}.

Field names follow the O2 SIM worker (`simcard/cmd` / `simcard/result`) so MSS reuses its code.
Commands run in their own thread: they block on the printer, and publishing
from the paho callback thread while waiting for delivery would deadlock its loop.
"""
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime

from printer_service import consumables, imaging, runtime, status, worker
from printer_service.config import BrotherQlPrinterConfig
from printer_service.printers import brother, device_lock, tsc

logger = logging.getLogger(__name__)

COMMANDS = ("restart", "test_print", "refresh_status")

# MSS waits up to 25 s for the final result; finish (or give up) before that.
PRINTER_WAIT = 15.0     # wait for a running print to release the printer (restart)
TEST_PRINT_WAIT = 20.0  # batching window + print + status verification

# Restart: `ok` only once the printer answers again. TC300 is back ~6 s after
# ESC!C; one in three restarts on tsc_03 never came back (power cycle needed),
# which gives `error` "restart_timeout" within the MSS deadline.
RESTART_TIMEOUT = 20.0  # give up waiting for the printer
RESTART_POLL = 2.0      # probe interval while waiting
RESTART_GRACE = 6.0     # an answer this early counts only after the printer was seen down

MAX_TEST_SIZE = 5000  # px, sanity bound for test_print width / height

# test_print label size when neither the command nor a printed job gives one (lastJobSize unknown).
DEFAULT_TEST_SIZE = {"tsc": (584, 280), "brother_ql": (696, 271)}


class CommandError(Exception):
    """Command rejected / failed; the message is sent as the result's `error` text."""

    def __init__(self, message: str, request_id=None):
        super().__init__(message)
        self.request_id = request_id


def cmd_topic(topic_name: str) -> str:
    return f"{topic_name}/cmd"


def result_topic(topic_name: str) -> str:
    return f"{topic_name}/result"


def result_payload(request_id, status_: str, error: str | None = None, ts: str | None = None) -> dict:
    payload = {"request_id": request_id, "status": status_}
    if status_ != "received":
        payload["error"] = error
    payload["ts"] = ts or status.now_iso()
    return payload


def parse(raw: bytes) -> tuple[object, str, dict]:
    """-> (request_id, cmd, message). Raises CommandError (with the request_id when known)."""
    try:
        msg = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise CommandError(f"invalid JSON: {e}") from None
    if not isinstance(msg, dict):
        raise CommandError("command must be a JSON object")
    request_id = msg.get("request_id")
    cmd = msg.get("cmd")
    if not request_id:
        raise CommandError("missing request_id")
    if cmd not in COMMANDS:
        raise CommandError(f"unknown cmd {cmd!r}", request_id)
    if cmd == "test_print":
        _test_print_size(msg, request_id)
    return request_id, cmd, msg


def _test_print_size(msg: dict, request_id=None) -> tuple[int, int] | None:
    """Optional label size of test_print in px (`width` + `height`, both or none)."""
    width, height = msg.get("width"), msg.get("height")
    if width is None and height is None:
        return None
    if not all(isinstance(v, int) and not isinstance(v, bool) and 0 < v <= MAX_TEST_SIZE for v in (width, height)):
        raise CommandError(f"width and height must both be integers 1..{MAX_TEST_SIZE} px", request_id)
    return width, height


def _reply(client, request_id, status_: str, error: str | None = None):
    topic = result_topic(runtime.config.mqtt.topic)
    payload = result_payload(request_id, status_, error)
    if not client.is_connected():
        # Don't queue it for replay after a reconnect; MSS has timed out by then.
        logger.warning("Command result dropped, MQTT disconnected: %s", payload)
        return None
    logger.info("Command result %s: %s", topic, payload)
    return client.publish(topic, json.dumps(payload), qos=1)


def handle(client, config, message) -> None:
    """paho callback for `<topicName>/cmd`."""
    if message.retain:
        # A retained command would be replayed on every (re)subscribe -- e.g. a
        # restart loop. MSS publishes commands with retain=0.
        logger.warning("Ignoring retained command: %r", message.payload[:500])
        return
    try:
        request_id, cmd, msg = parse(message.payload)
    except CommandError as e:
        logger.error("Rejected command %r: %s", message.payload, e)
        _reply(client, e.request_id, "error", str(e))
        return
    logger.info("Command received: %s", msg)
    received = _reply(client, request_id, "received")
    threading.Thread(target=_run, args=(client, request_id, cmd, msg, received), daemon=True).start()


def _run(client, request_id, cmd: str, msg: dict, received) -> None:
    try:
        if cmd == "restart" and msg.get("target") == "service":
            _restart_service(received)  # does not return; result is `received` only
        elif cmd == "restart":
            _restart_printer()
        elif cmd == "test_print":
            _test_print(request_id, _test_print_size(msg))
        elif cmd == "refresh_status":
            status.refresh(wait=status.REFRESH_WAIT)
    except Exception as e:
        logger.error("Command %s (request_id=%s) failed: %s", cmd, request_id, e)
        _reply(client, request_id, "error", str(e) or type(e).__name__)
        return
    _reply(client, request_id, "ok")


def _restart_printer() -> None:
    """TSC: ESC!C (never ESC!R, it deletes downloaded files). Brother: USB reset.

    Holds device_lock until the printer answers again: print jobs wait for the
    restart instead of failing against a rebooting printer.
    """
    printer = runtime.config.printer
    if not device_lock.acquire(timeout=PRINTER_WAIT):
        raise CommandError("printer busy printing")
    try:
        if isinstance(printer, BrotherQlPrinterConfig):
            if not brother.reset_usb(printer.identifier):
                raise CommandError("Brother printer not found on USB")
        else:
            tsc.restart(printer.address, printer.port)
        status.set_restarting(True)
        status.publish()
        try:
            back = _wait_until_back()
        finally:
            status.set_restarting(False)
            status.publish()
    finally:
        device_lock.release()
    if not back:
        raise CommandError("restart_timeout")


def _wait_until_back() -> bool:
    start = time.monotonic()
    seen_down = False
    while time.monotonic() - start < RESTART_TIMEOUT:
        time.sleep(RESTART_POLL)
        if not status.probe_now():
            seen_down = True
        elif seen_down or time.monotonic() - start >= RESTART_GRACE:
            logger.info("Printer back %.0f s after restart", time.monotonic() - start)
            return True
    logger.error("Printer did not answer within %.0f s after restart", RESTART_TIMEOUT)
    return False


def _restart_service(received) -> None:
    """Re-exec the service process after `received` is delivered to the broker."""
    try:
        if received is not None:
            received.wait_for_publish(timeout=5)
    except Exception as e:
        logger.warning("`received` reply not confirmed before restart: %s", e)
    logger.warning("Restarting service process on MSS command")
    logging.shutdown()
    os.execv(sys.executable, [sys.executable] + sys.argv)


def _test_print(request_id, size: tuple[int, int] | None = None) -> None:
    """Print a service-made label through the normal print path; no printHistory, no confirmPrint.

    Size: the command's `width` / `height` (MSS knows the loaded label), else the
    last printed job's, else DEFAULT_TEST_SIZE. An unknown size fails with
    `unsupported_size:WxH` like a real job.
    """
    cfg = runtime.config
    width, height = size or consumables.last_job_size() or DEFAULT_TEST_SIZE[cfg.printer.type]
    label_img = imaging.text_label(width, height, [
        "TEST",
        cfg.mqtt.topic,
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    ])
    done = threading.Event()
    outcome: dict = {}

    def on_done(error: Exception | None) -> None:
        outcome["error"] = error
        done.set()

    worker.print_queue.put({
        'url': f"test_print:{request_id}",  # unique -> never batched with real jobs' copies
        'width': width,
        'height': height,
        'print_id': None,  # no confirmPrint
        'msg_rx': {'width': width, 'height': height},
        'image_data': (label_img, imaging.to_bitmap_bytes(label_img)),
        'on_done': on_done,
    })
    if not done.wait(TEST_PRINT_WAIT):
        raise CommandError(f"test print not finished within {TEST_PRINT_WAIT:.0f} s")
    if outcome["error"] is not None:
        raise CommandError(worker.failure_note(outcome["error"]))
