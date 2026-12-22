"""MSS commands on `<topicName>/cmd`, replies on `<topicName>/result` (MSS printer view spec §8).

Request:  {"request_id": "…", "cmd": "restart" | "test_print" | "refresh_status", "target"?: "service",
           "width"?: px, "height"?: px (test_print label size, both or none)}
Replies:  {"request_id": "…", "status": "received", "ts": "…"} right after the command is accepted,
          then {"request_id": "…", "status": "ok" | "error", "error": null | "<text>", "ts": "…"}.

Field names follow the O2 SIM worker (`simcard/cmd` / `simcard/result`) so MSS reuses its code.
Commands run in their own thread: they block on the printer, and publishing
from the paho callback thread while waiting for delivery would deadlock its loop.
One command runs at a time (another one meanwhile gets `error` "busy" without
`received`), and a request_id seen before (QoS 1 redelivery) is ignored.
"""
import json
import logging
import os
import sys
import threading
import time
from collections import OrderedDict
from datetime import datetime

from printer_service import consumables, imaging, runtime, status, worker
from printer_service.config import BrotherQlPrinterConfig
from printer_service.printers import UnsupportedSizeError, brother, device_lock, tsc

logger = logging.getLogger(__name__)

COMMANDS = ("restart", "test_print", "refresh_status")

# MSS waits up to 25 s for the final result; finish (or give up) before that.
# Every command shares one budget from its arrival, 2 s under the MSS deadline.
COMMAND_BUDGET = 23.0
PRINTER_WAIT = 5.0      # wait for a running print to release the printer (restart), else `busy`
# test_print must start (leave the batching window) within TEST_PRINT_WAIT, so
# a single label (send + ESC!? polls + ESC!S, ~8 s worst case) still ends within
# the budget. A started one is waited for until its real outcome (at most
# TEST_PRINT_MAX): its result may then come after the MSS deadline (MSS shows
# RECEIVED), but never an `error` for a label that then prints.
TEST_PRINT_WAIT = 15.0
TEST_PRINT_MAX = 120.0
SERVICE_RESTART_WAIT = 10.0  # restart of the service: wait for queued / running prints, else `busy`

# Restart: `ok` only once the printer answers again. TC300 is back ~6 s after
# ESC!C; one in three restarts on tsc_03 never came back (power cycle needed),
# which gives `error` "restart_timeout" within the MSS deadline.
RESTART_TIMEOUT = 20.0  # give up waiting for the printer
RESTART_POLL = 2.0      # probe interval while waiting
RESTART_GRACE = 6.0     # an answer this early counts only after the printer was seen down
RESTART_PROBE_MAX = 3.0  # worst case of one light probe (TSC: 2 s connect timeout); none starts later

# px, bound for test_print width / height: the largest side of any known label
# size (TSC, Brother, Brother 600 dpi). An unknown size within it fails with
# unsupported_size:WxH before the label image is made.
MAX_TEST_SIZE = max(max(size) for size in (*tsc.TSC_LABEL_SIZES, *tsc.MULTI_COLUMN_SIZES,
                                           *brother.BROTHER_LABEL_SIZES, *brother.DPI_600_UPSCALE.values()))

# request_ids of the last SEEN_IDS commands, to drop QoS 1 redeliveries.
SEEN_IDS = 64
_seen: OrderedDict = OrderedDict()
_busy = threading.Lock()  # held while a command runs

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


def _seen_before(request_id) -> bool:
    """Remember request_id; True if it was seen among the last SEEN_IDS commands."""
    key = json.dumps(request_id, sort_keys=True)
    if key in _seen:
        return True
    _seen[key] = None
    while len(_seen) > SEEN_IDS:
        _seen.popitem(last=False)
    return False


def handle(client, config, message) -> None:
    """paho callback for `<topicName>/cmd`.

    Never raises: paho re-raises callback exceptions, which would end the MQTT loop.
    """
    try:
        _handle(client, message)
    except Exception:
        logger.exception("Failed to handle command %r", message.payload[:500])


def _handle(client, message) -> None:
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
    if _seen_before(request_id):
        logger.warning("Ignoring duplicate command (QoS 1 redelivery): %s", msg)
        return
    deadline = time.monotonic() + COMMAND_BUDGET
    busy = _busy
    if not busy.acquire(blocking=False):
        logger.warning("Rejected command, another one is running: %s", msg)
        _reply(client, request_id, "error", "busy")
        return
    if cmd == "restart" and msg.get("target") == "service" and not worker.idle():
        busy.release()
        logger.warning("Rejected service restart, print jobs pending: %s", msg)
        _reply(client, request_id, "error", "busy")
        return
    try:
        logger.info("Command received: %s", msg)
        received = _reply(client, request_id, "received")
        threading.Thread(target=_run, args=(client, request_id, cmd, msg, received, deadline, busy),
                         daemon=True).start()
    except BaseException:
        busy.release()  # the command never runs: don't leave every later one `busy`
        raise


def _run(client, request_id, cmd: str, msg: dict, received, deadline: float, busy: threading.Lock) -> None:
    try:
        error = None
        try:
            if cmd == "restart" and msg.get("target") == "service":
                _restart_service(received, deadline)  # does not return; result is `received` only
            elif cmd == "restart":
                _restart_printer(deadline)
            elif cmd == "test_print":
                _test_print(request_id, _test_print_size(msg), deadline)
            elif cmd == "refresh_status":
                if not status.refresh(wait=min(status.REFRESH_WAIT, _remaining(deadline)), fresh=True):
                    raise CommandError("busy")
        except CommandError as e:
            logger.error("Command %s (request_id=%s) failed: %s", cmd, request_id, e)
            error = str(e)
        except Exception as e:
            # Raw exception text stays in the log; MSS gets a §7 key (e.g. unreachable).
            logger.error("Command %s (request_id=%s) failed: %s", cmd, request_id, e)
            error = worker.failure_note(e)
        _reply(client, request_id, "error" if error else "ok", error)
    finally:
        busy.release()


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


def _restart_printer(deadline: float) -> None:
    """TSC: ESC!C (never ESC!R, it deletes downloaded files). Brother: USB reset.

    Holds device_lock until the printer answers again: print jobs wait for the
    restart instead of failing against a rebooting printer.
    """
    printer = runtime.config.printer
    if not device_lock.acquire(timeout=min(PRINTER_WAIT, _remaining(deadline))):
        raise CommandError("busy")
    try:
        if isinstance(printer, BrotherQlPrinterConfig):
            if not brother.reset_usb(printer.identifier):
                raise CommandError("unreachable")
        else:
            tsc.restart(printer.address, printer.port)
        status.set_restarting(True)
        status.publish()
        try:
            back = _wait_until_back(deadline)
        finally:
            status.set_restarting(False)
            status.publish()
    finally:
        device_lock.release()
    status.request_refresh()  # the light probes skipped ESC!S / identity: detailed probe now
    if not back:
        raise CommandError("restart_timeout")


def _wait_until_back(deadline: float) -> bool:
    start = time.monotonic()
    end = min(start + RESTART_TIMEOUT, deadline)
    seen_down = False
    # No probe starts that could end after `end` (a dead TSC blocks its 2 s connect).
    while end - time.monotonic() >= RESTART_POLL + RESTART_PROBE_MAX:
        time.sleep(RESTART_POLL)
        if not status.probe_now(light=True):
            seen_down = True
        elif seen_down or time.monotonic() - start >= RESTART_GRACE:
            logger.info("Printer back %.0f s after restart", time.monotonic() - start)
            return True
    logger.error("Printer did not answer within %.0f s after restart", time.monotonic() - start)
    return False


def _restart_service(received, deadline: float) -> None:
    """Re-exec the service process after `received` is delivered to the broker.

    Waits until no print job is being received (image fetch), queued or printing,
    then closes the print job intake and keeps device_lock, so the exec never
    cuts a BITMAP mid-stream or drops a received job (and its confirmPrint);
    still busy after SERVICE_RESTART_WAIT -> `busy`. A job arriving after the
    intake closed waits in the MQTT thread and is lost with the exec, like any
    job published while the service is down (print topic QoS 0).
    """
    try:
        if received is not None:
            received.wait_for_publish(timeout=5)
    except Exception as e:
        logger.warning("`received` reply not confirmed before restart: %s", e)
    end = min(time.monotonic() + SERVICE_RESTART_WAIT, deadline)
    while True:
        if device_lock.acquire(timeout=max(0.0, end - time.monotonic())):
            if worker.close_intake():
                break  # device_lock stays held: no print starts before the exec
            device_lock.release()
        if time.monotonic() >= end:
            raise CommandError("busy")
        time.sleep(0.2)
    try:
        logger.warning("Restarting service process on MSS command")
        logging.shutdown()
        os.execv(sys.executable, [sys.executable] + sys.argv)
    except BaseException:
        worker.open_intake()  # exec failed: printing goes on in this process
        device_lock.release()
        raise


def _size_supported(printer, width: int, height: int) -> bool:
    """The printer's label tables know the size (same lookup as the print path)."""
    if isinstance(printer, BrotherQlPrinterConfig):
        try:
            brother.select_brother_label_size(*brother.DPI_600_UPSCALE.get((width, height), (width, height)))
        except UnsupportedSizeError:
            return False
        return True
    return (width, height) in tsc.TSC_LABEL_SIZES or (width, height) in tsc.MULTI_COLUMN_SIZES


def _test_print(request_id, size: tuple[int, int] | None = None, deadline: float | None = None) -> None:
    """Print a service-made label through the normal print path; no printHistory, no confirmPrint.

    Size: the command's `width` / `height` (MSS knows the loaded label), else the
    last printed job's, else DEFAULT_TEST_SIZE. An unknown size fails with
    `unsupported_size:WxH` like a real job. Not started within TEST_PRINT_WAIT
    -> cancelled (never prints later); started -> waited for its real outcome.
    """
    cfg = runtime.config
    if deadline is None:
        deadline = time.monotonic() + COMMAND_BUDGET
    width, height = size or consumables.last_job_size() or DEFAULT_TEST_SIZE[cfg.printer.type]
    if not _size_supported(cfg.printer, width, height):
        raise CommandError(f"unsupported_size:{width}x{height}")
    label_img = imaging.text_label(width, height, [
        "TEST",
        cfg.mqtt.topic,
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    ])
    done = threading.Event()
    outcome: dict = {}
    claim = worker.JobClaim()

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
        'claim': claim,
    })
    if not done.wait(min(TEST_PRINT_WAIT, _remaining(deadline))):
        # Not started yet: cancel, so the label never prints after MSS got `error`.
        if claim.cancel():
            raise CommandError(f"test print not started within {TEST_PRINT_WAIT:.0f} s")
        # Already printing: report its real outcome, even after the MSS deadline.
        if not done.wait(TEST_PRINT_MAX):
            raise CommandError("test print outcome unknown")
    if outcome["error"] is not None:
        raise CommandError(worker.failure_note(outcome["error"]))
