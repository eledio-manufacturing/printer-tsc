"""Printer status snapshot, published retained to `<topicName>/status` (MSS printer view spec §5).

One snapshot per service instance (= one printer). The status thread
(`poll_health`) probes the printer every heartbeat interval, or right away when
`request_refresh()` is called (after a print, on a command), and publishes the
snapshot after every probe.

Service liveness has its own retained topic `<topicName>/service`, so MSS can
tell "service down" from "printer unreachable": `serviceOnline: true` on every
(re)connect, `false` on graceful shutdown, and the same `false` payload as the
MQTT Last Will. The broker fixes the will at CONNECT; keeping it off `/status`
means the last real snapshot (its `ts` / `lastSeen`) survives a crash and MSS
computes the offline duration from `status.ts`.
"""
import json
import logging
import threading
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path

from printer_service import consumables, runtime
from printer_service.config import AppConfig, BrotherQlPrinterConfig
from printer_service.printers import brother, device_lock, tsc

logger = logging.getLogger(__name__)

# Brother config has no health_poll_interval (spec §9: no new config fields).
BROTHER_HEARTBEAT = 60.0

# Socket timeout for identity / counter / ESC!S queries. Some keys never get a
# reply (TC300: SERIAL), and each probe holds device_lock while it waits.
QUERY_TIMEOUT = 0.5

# Lifetime counters (LABEL COUNTER, ~!@) are read at most this often, and only
# in a detailed probe. tsc_03 (TC300 fw 2.13) hung twice within days once every
# heartbeat sent these queries; the production printers only ever got ESC!?.
COUNTER_INTERVAL = 600.0  # s

# How long an explicit refresh (refresh_status command) waits for a print in
# progress to release the printer before publishing the last known state.
REFRESH_WAIT = 15.0


def _read_version() -> str | None:
    try:
        with open(Path(__file__).resolve().parents[1] / "pyproject.toml", "rb") as f:
            return tomllib.load(f)["project"]["version"]
    except Exception:
        return None


SERVICE_VERSION = _read_version()

_lock = threading.Lock()  # guards _snapshot / _client / _topic
_refresh = threading.Event()
_client = None
_topic: str | None = None
_service_topic: str | None = None
_snapshot: dict = {}
_last_flags: list[str] | None = None  # flags of the last reachable reading, for roll-change detection
_probed = False  # a probe result was merged since startup (logs an unreachable printer at startup)
_restarting = False  # a restart command is waiting for the printer to come back (flag `restarting`)

# TSC capability memory: queries that never answered aren't retried on every
# probe (each costs a socket timeout while holding device_lock). A query is
# given up only after UNSUPPORTED_AFTER misses in a row while ESC!? answers:
# tsc_03 once missed MODEL right after a print / service switch.
UNSUPPORTED_AFTER = 3
_tsc_unsupported: set[str] = set()
_tsc_misses: dict[str, int] = {}
_tsc_info_done = False  # the printer answered since startup (first answer -> detailed probe)
_tsc_identity_read: set[str] = set()  # identity values read in this process
_counters_read_at: float | None = None  # monotonic time of the last lifetime counter read
_ext_error = False  # the last ESC!S reported an error: keep asking until it clears


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def status_topic(topic_name: str) -> str:
    return f"{topic_name}/status"


def service_topic(topic_name: str) -> str:
    return f"{topic_name}/service"


def service_payload(topic_name: str, online: bool, ts: str | None = None) -> bytes:
    """`<topicName>/service` payload. The Last Will (ts=None) carries no time: it is fixed at CONNECT."""
    payload: dict = {"topicName": topic_name, "serviceOnline": online}
    if online:
        payload["serviceVersion"] = SERVICE_VERSION
    if ts is not None:
        payload["ts"] = ts
    return json.dumps(payload).encode()


def initial_snapshot(cfg: AppConfig) -> dict:
    """Unreachable until the first probe answers, with the last known printer facts from the state file."""
    is_brother = isinstance(cfg.printer, BrotherQlPrinterConfig)
    known = consumables.printer_facts()
    return {
        "topicName": cfg.mqtt.topic,
        "serviceVersion": SERVICE_VERSION,
        "reachable": False,
        "lastSeen": known["lastSeen"],
        "type": cfg.printer.type,
        "model": cfg.printer.model if is_brother else known["model"],
        "serial": None if is_brother else known["serial"],
        "firmware": None if is_brother else known["firmware"],
        "statusCode": None,
        "flags": [],
        "warnings": [],
        "since": now_iso(),
        "counters": {"labelsTotal": known["labelsTotal"], "mileageM": known["mileageM"],
                     "labelsPrinted": 0, "ribbonMm": 0},
        "lastMediaChange": None,
        "lastMedia": None,
    }


def build_payload(snapshot: dict, ts: str) -> bytes:
    """§5 payload, keys in spec order; service counters / media from consumables."""
    service = consumables.snapshot_fields()
    payload = {
        "topicName": snapshot["topicName"],
        "ts": ts,
        **{k: v for k, v in snapshot.items() if k != "topicName"},
    }
    payload["counters"] = {**snapshot["counters"], **service["counters"]}
    payload["lastMediaChange"] = service["lastMediaChange"]
    payload["lastMedia"] = service["lastMedia"]
    return json.dumps(payload).encode()


def init(client, cfg: AppConfig) -> None:
    """Bind the MQTT client and set the Last Will on `<topicName>/service`. Call before client.connect()."""
    global _client, _topic, _service_topic, _snapshot
    with _lock:
        _client = client
        _topic = status_topic(cfg.mqtt.topic)
        _service_topic = service_topic(cfg.mqtt.topic)
        _snapshot = initial_snapshot(cfg)
    client.will_set(_service_topic, service_payload(cfg.mqtt.topic, online=False), qos=1, retain=True)


def publish_service(online: bool):
    """Publish `<topicName>/service` retained (QoS 1): true on (re)connect, false on graceful shutdown.

    Skipped while disconnected (see publish()).
    """
    with _lock:
        if _client is None or not _client.is_connected():
            return None
        client, topic, topic_name = _client, _service_topic, _snapshot["topicName"]
    return client.publish(topic, service_payload(topic_name, online, now_iso()), qos=1, retain=True)


def snapshot() -> dict:
    with _lock:
        return json.loads(json.dumps(_snapshot))


def update(fields: dict) -> None:
    """Merge probe results into the snapshot; bump `since` when the status changes.

    A reachable reading whose flags cleared head_opened / out_of_paper /
    out_of_ribbon (vs the last reachable reading) records a roll change. The
    printer facts of a reachable reading go to the state file (see
    consumables.LAST_SEEN_PERSIST_INTERVAL); becoming unreachable flushes lastSeen.
    """
    global _last_flags, _probed
    with _lock:
        if _restarting and fields.get("reachable") is False:
            fields = {**fields, "flags": ["restarting"]}
        if fields.get("reachable"):
            cause = consumables.media_change_cause(_last_flags, fields["flags"])
            _last_flags = fields["flags"]
            if cause:
                consumables.record_media_change(cause)
        before = (_snapshot.get("reachable"), _snapshot.get("flags"), _snapshot.get("warnings"))
        for key, value in fields.items():
            if key == "counters":
                _snapshot["counters"] = {**_snapshot["counters"], **value}
            else:
                _snapshot[key] = value
        after = (_snapshot.get("reachable"), _snapshot.get("flags"), _snapshot.get("warnings"))
        if after != before:
            _snapshot["since"] = now_iso()
        if fields.get("reachable"):
            consumables.record_printer_facts({
                "lastSeen": _snapshot["lastSeen"], "model": _snapshot["model"], "serial": _snapshot["serial"],
                "firmware": _snapshot["firmware"], "labelsTotal": _snapshot["counters"].get("labelsTotal"),
                "mileageM": _snapshot["counters"].get("mileageM"),
            })
        elif "reachable" in fields and before[0]:
            consumables.flush_last_seen()
        # The first probe also logs: a printer already off at startup is no transition.
        log_it = after != before or (not _probed and "reachable" in fields)
        if "reachable" in fields:
            _probed = True
    if log_it:
        reachable, flags, warnings = after
        if not reachable:
            logger.warning("Printer restarting" if "restarting" in flags else "Printer unreachable")
        else:
            level = logger.warning if flags and flags != ["printing"] else logger.info
            level("Printer status: flags=%s warnings=%s", flags or ["normal"], warnings)


def publish() -> None:
    """Publish the snapshot retained (QoS 1) to `<topicName>/status`.

    Skipped while disconnected: paho would queue the QoS 1 message and replay it
    after the reconnect, overwriting the fresh retained snapshot with an old one.
    on_connect has a fresh snapshot published instead.
    """
    with _lock:
        if _client is None or not _client.is_connected():
            return
        payload = build_payload(_snapshot, ts=now_iso())
        client, topic = _client, _topic
    client.publish(topic, payload, qos=1, retain=True)


def set_restarting(on: bool) -> None:
    """Start / end a printer restart window (spec §5 flag `restarting`).

    Start: the snapshot turns `reachable: false, flags: ["restarting"]` right
    away (the printer drops off the network on ESC!C), and every unreachable
    reading keeps that flag. End: an answering printer has already replaced the
    flag with its real ones; a printer still down becomes plain unreachable.
    """
    global _restarting
    with _lock:
        _restarting = on
    if on:
        update({"reachable": False, "flags": [], "warnings": []})
    elif "restarting" in snapshot().get("flags", []):
        update({"flags": []})


def probe_now() -> bool:
    """Probe, merge and publish; the caller holds device_lock. Returns whether the printer answered."""
    _probe_and_merge()
    publish()
    return bool(snapshot().get("reachable"))


def _probe_and_merge(detail: bool = False) -> None:
    try:
        fields = _probe(detail)
    except Exception as e:
        logger.error("Status probe failed: %s", e)
        fields = {}
    update(fields)


def request_refresh() -> None:
    """Ask the status thread to probe + publish now instead of at the next heartbeat."""
    _refresh.set()


def refresh(wait: float = 0, detail: bool = True) -> None:
    """Probe the printer and publish.

    `detail` (startup, after a print, on a command) adds ESC!S and the
    rate-limited lifetime counters; the plain heartbeat sends only ESC!?.

    Never interrupts a print: waits up to `wait` seconds for device_lock, and if
    the printer stays busy publishes the last known state instead.
    """
    acquired = device_lock.acquire(timeout=wait) if wait > 0 else device_lock.acquire(blocking=False)
    if acquired:
        try:
            _probe_and_merge(detail)
        finally:
            device_lock.release()
    publish()


def _probe(detail: bool = False) -> dict:
    printer = runtime.config.printer
    if isinstance(printer, BrotherQlPrinterConfig):
        return _probe_brother(printer)
    return _probe_tsc(printer, detail)


def _probe_brother(printer) -> dict:
    result = brother.query_flags(printer.model, printer.identifier)
    if result is None:
        return {}
    reachable, flags = result
    if not reachable:
        return {"reachable": False, "flags": []}
    return {"reachable": True, "lastSeen": now_iso(), "flags": flags}


def _mark_unsupported(address: str, port: int, name: str, what: str) -> None:
    """Count a miss of `name`; stop asking after UNSUPPORTED_AFTER in a row.

    A miss counts only if the printer still answers ESC!?: a hanging printer
    stops answering everything, and remembering that as "unsupported" would
    drop the query for good once it recovers.
    """
    try:
        tsc.query_status(address, port, timeout=QUERY_TIMEOUT)
    except OSError:
        logger.debug("TSC %s query unanswered and ESC!? too; not counted", name)
        return
    _tsc_misses[name] = _tsc_misses.get(name, 0) + 1
    if _tsc_misses[name] < UNSUPPORTED_AFTER:
        logger.debug("TSC printer didn't answer %s (%d/%d)", what, _tsc_misses[name], UNSUPPORTED_AFTER)
        return
    logger.info("TSC printer doesn't answer %s, not asking again", what)
    _tsc_unsupported.add(name)


def _answered(name: str) -> None:
    _tsc_misses.pop(name, None)


def _tsc_setting(address: str, port: int, name: str, app: str, sec: str, key: str) -> str | None:
    if name in _tsc_unsupported:
        return None
    try:
        value = tsc.query_setting(address, port, app, sec, key, timeout=QUERY_TIMEOUT)
    except OSError as e:
        logger.debug("TSC %s query failed: %s", name, e)
        return None
    if value is None:
        _mark_unsupported(address, port, name, f"{name} query")
    else:
        _answered(name)
    return value


def _to_int(value: str | None) -> int | None:
    try:
        return int(float(value)) if value is not None else None
    except ValueError:
        return None


def _probe_tsc(printer, detail: bool = False) -> dict:
    """ESC!? every probe; ESC!S, identity and lifetime counters only when needed.

    ESC!S runs in a detailed probe, when ESC!? reports an error (for the cause)
    and while the last ESC!S reported one (TC300: an error ESC!? doesn't show).
    Without it the probe keeps the last warnings. Identity: in detailed probes until read.
    Counters: in a detailed probe, at most every COUNTER_INTERVAL.
    """
    global _tsc_info_done, _counters_read_at, _ext_error
    address, port = printer.address, printer.port
    try:
        code = tsc.query_status(address, port)
    except OSError as e:
        logger.debug("TSC status query failed: %s", e)
        return {"reachable": False, "statusCode": None, "flags": [], "warnings": []}

    fields: dict = {"reachable": True, "lastSeen": now_iso(), "statusCode": code}

    if not _tsc_info_done:  # first answer since startup
        _tsc_info_done = True
        detail = True
    if detail:
        # Identity until each value is read once (or given up); a miss keeps
        # the last known value instead of publishing null.
        for name, key in (("model", "MODEL"), ("serial", "SERIAL"), ("firmware", "VERSION")):
            if name not in _tsc_identity_read:
                value = _tsc_setting(address, port, name, "SYSTEM", "INFORMATION", key)
                if value is not None:
                    fields[name] = value
                    _tsc_identity_read.add(name)

    if "esc_s" not in _tsc_unsupported and (detail or code & tsc.STATUS_ERROR_MASK or _ext_error):
        try:
            ext = tsc.query_extended_status(address, port, timeout=QUERY_TIMEOUT)
            fields["warnings"] = tsc.warning_flags(ext[1])
            _answered("esc_s")
            ext_code = tsc.extended_error_code(ext)
            _ext_error = bool(ext_code)
            code |= ext_code
        except tsc.ExtendedStatusUnsupported as e:
            _mark_unsupported(address, port, "esc_s", f"ESC!S ({e}), no paper/ribbon low warnings")
        except OSError as e:
            logger.debug("TSC ESC!S query failed: %s", e)
    fields["flags"] = tsc.status_flags(code)

    # Lifetime counters; a failed read keeps the last known value.
    now = time.monotonic()
    if detail and (_counters_read_at is None or now - _counters_read_at >= COUNTER_INTERVAL):
        _counters_read_at = now
        counters = {}
        labels_total = _to_int(_tsc_setting(address, port, "labelsTotal", "SYSTEM", "RECORD", "LABEL COUNTER"))
        if labels_total is not None:
            counters["labelsTotal"] = labels_total
        if "mileage" not in _tsc_unsupported:
            try:
                mileage = tsc.query_mileage(address, port, timeout=QUERY_TIMEOUT)
            except OSError:
                mileage = None
            if mileage is None:
                _mark_unsupported(address, port, "mileage", "~!@ mileage query")
            else:
                _answered("mileage")
                counters["mileageM"] = mileage
        fields["counters"] = counters
    return fields


def poll_health(interval: float | None) -> None:
    """Status thread: probe + publish at startup, every `interval` s and on request.

    `interval` None/0 disables the periodic heartbeat; the snapshot is then still
    published at startup, on (re)connect and after prints / commands.
    """
    detail = True  # startup
    while True:
        refresh(detail=detail)
        detail = _refresh.wait(interval or None)  # requested (print, reconnect) -> detailed probe
        _refresh.clear()


def heartbeat_interval(cfg: AppConfig) -> float | None:
    if isinstance(cfg.printer, BrotherQlPrinterConfig):
        return BROTHER_HEARTBEAT
    return cfg.printer.health_poll_interval
