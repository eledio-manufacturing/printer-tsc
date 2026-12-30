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
import hashlib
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

# ESC!S cadence (TSC). tsc_03 hung when polled with ESC!S + GETSETTING$ + ~!@
# every 10 s, while ESC!? alone every 10 s ran for 10 days. ESC!S is read:
# on refresh_status; when the ESC!? error bits change (error appears / clears);
# in a detailed probe (after a print batch, on reconnect, back after being
# unreachable) if the last ESC!S is ESC_S_DETAIL_INTERVAL old; and while in
# error (ESC!? or the last ESC!S) every ESC_S_ERROR_INTERVAL. Between reads the
# probe reuses the last reading (tsc.last_extended), the print path's included.
ESC_S_DETAIL_INTERVAL = 60.0  # s
ESC_S_ERROR_INTERVAL = 300.0  # s
# refresh_status reuses an ESC!S reading younger than this (repeated clicks).
ESC_S_FRESH_INTERVAL = 10.0  # s

# Probe result key (popped before merging): ESC!S was due but gave no answer, so
# the flags may miss ESC!S-only errors; roll-change detection skips this reading.
_EXT_UNKNOWN = "_extUnknown"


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
_service_stopping = False  # serviceOnline false was published (graceful stop): don't heal it
_snapshot: dict = {}
_last_flags: list[str] | None = None  # flags of the last reachable reading, for roll-change detection
_probed = False  # a probe result was merged since startup (logs an unreachable printer at startup)
_restarting = False  # a restart command is waiting for the printer to come back (flag `restarting`)

# TSC capability memory (queries given up after tsc.UNSUPPORTED_AFTER misses)
# lives in tsc.py, shared with the post-print ESC!S check.
_tsc_info_done = False  # the printer answered since startup (first answer -> detailed probe)
_tsc_identity_read: set[str] = set()  # identity values read in this process
_counters_read_at: float | None = None  # monotonic time of the last lifetime counter read
_tsc_down = False  # the last probe found the printer unreachable (next answer -> detailed probe)
_last_esc_q_error: int | None = None  # ESC!? error bits of the last reachable probe
# The last due ESC!S got no answer: ask again at the next probe instead of
# keeping a stale reading for 60 / 300 s. Once only: a failed retry falls back
# to the normal schedule (the miss counter alone doesn't bound it -- a printer
# answering ESC!? in 0.5-2 s never counts a miss). Holds the monotonic time of
# the failed attempt; a valid reading after it (e.g. the post-print check's)
# cancels the retry.
_esc_s_retry: float | None = None
_esc_s_gave_up = False  # the probe has seen tsc give ESC!S up (flags baseline reset once)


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


def client_id(topic_name: str) -> str:
    """Fixed MQTT client id per topic (23 chars, MQTT 3.1.1 safe).

    A random id per start let the broker keep the previous connection of a
    hung or rebooted process until its keepalive ran out, then publish its
    Last Will (serviceOnline false, retained) over the new instance's true:
    MSS showed a running service as offline. With the same id the broker
    takes the old session over at CONNECT and sends its will first.
    """
    return "printer-" + hashlib.sha1(topic_name.encode()).hexdigest()[:15]


def publish_service(online: bool):
    """Publish `<topicName>/service` retained (QoS 1): true on (re)connect, false on graceful shutdown.

    Skipped while disconnected (see publish()).
    """
    global _service_stopping
    with _lock:
        if not online:
            _service_stopping = True
        if _client is None or not _client.is_connected():
            return None
        client, topic, topic_name = _client, _service_topic, _snapshot["topicName"]
    return client.publish(topic, service_payload(topic_name, online, now_iso()), qos=1, retain=True)


def on_service_message(client, userdata, msg) -> None:
    """Our own `<topicName>/service`: a serviceOnline false while running is overwritten with true.

    Covers any late Last Will of a previous connection (e.g. a broker that
    still delivers it after the takeover) whatever the order on the broker.
    Our own graceful false (shutdown) is left alone.
    """
    try:
        payload = json.loads(msg.payload)
    except ValueError:
        return  # empty payload: retained message cleared
    if not isinstance(payload, dict) or payload.get("serviceOnline") is not False:
        return
    with _lock:
        stopping = _service_stopping
    if stopping:
        return
    if msg.retain:  # delivered on subscribe: the false from before this connection (our true may not be stored yet)
        logger.info("%s retained serviceOnline false from before this connection, publishing true again", msg.topic)
    else:
        logger.warning("%s says serviceOnline false while running (late Last Will), publishing true again", msg.topic)
    publish_service(online=True)


def snapshot() -> dict:
    with _lock:
        return json.loads(json.dumps(_snapshot))


def update(fields: dict, detect_media_change: bool = True) -> None:
    """Merge probe results into the snapshot; bump `since` when the status changes.

    A reachable reading whose flags cleared head_opened / out_of_paper /
    out_of_ribbon (vs the last reachable reading) records a roll change, unless
    `detect_media_change` is False (flags incomplete: ESC!S due but unanswered).
    The printer facts of a reachable reading go to the state file (see
    consumables.LAST_SEEN_PERSIST_INTERVAL); becoming unreachable flushes lastSeen.
    """
    global _last_flags, _probed
    with _lock:
        if _restarting and fields.get("reachable") is False:
            fields = {**fields, "flags": ["restarting"]}
        if fields.get("reachable") and detect_media_change:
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


def probe_now(light: bool = False) -> bool:
    """Probe, merge and publish; the caller holds device_lock. Returns whether the printer answered.

    `light` (restart wait loop): ESC!? only, no ESC!S / identity, no roll-change
    detection; the next detailed probe fills them in.
    """
    _probe_and_merge(light=light)
    publish()
    return bool(snapshot().get("reachable"))


def _probe_and_merge(detail: bool = False, fresh: bool = False, light: bool = False) -> None:
    try:
        fields = _probe(detail, fresh=fresh, light=light)
    except Exception as e:
        logger.error("Status probe failed: %s", e)
        fields = {}
    update(fields, detect_media_change=not fields.pop(_EXT_UNKNOWN, False))


def request_refresh() -> None:
    """Ask the status thread to probe + publish now instead of at the next heartbeat."""
    _refresh.set()


def refresh(wait: float = 0, detail: bool = True, fresh: bool = False) -> bool:
    """Probe the printer and publish. Returns whether a probe ran.

    `detail` (startup, after a print, on reconnect) adds ESC!S (see
    ESC_S_DETAIL_INTERVAL) and the rate-limited lifetime counters; the plain
    heartbeat sends only ESC!?. `fresh` (refresh_status) always reads ESC!S.

    Never interrupts a print: waits up to `wait` seconds for device_lock, and if
    the printer stays busy publishes the last known state instead (returns False).
    """
    acquired = device_lock.acquire(timeout=wait) if wait > 0 else device_lock.acquire(blocking=False)
    if acquired:
        try:
            _probe_and_merge(detail, fresh)
        finally:
            device_lock.release()
    publish()
    return acquired


def _probe(detail: bool = False, fresh: bool = False, light: bool = False) -> dict:
    printer = runtime.config.printer
    if isinstance(printer, BrotherQlPrinterConfig):
        return _probe_brother(printer)
    return _probe_tsc(printer, detail, fresh, light)


def _probe_brother(printer) -> dict:
    result = brother.query_flags(printer.model, printer.identifier)
    if result is None:
        return {}
    reachable, flags = result
    if not reachable:
        return {"reachable": False, "flags": []}
    return {"reachable": True, "lastSeen": now_iso(), "flags": flags}


def _tsc_setting(address: str, port: int, name: str, app: str, sec: str, key: str) -> str | None:
    if tsc.unsupported(name):
        return None
    try:
        value = tsc.query_setting(address, port, app, sec, key, timeout=QUERY_TIMEOUT)
    except OSError as e:
        logger.debug("TSC %s query failed: %s", name, e)
        return None
    if value is None:
        tsc.mark_miss(address, port, name, f"{name} query", timeout=QUERY_TIMEOUT)
    else:
        tsc.mark_answered(name)
    return value


def _to_int(value: str | None) -> int | None:
    try:
        return int(float(value)) if value is not None else None
    except ValueError:
        return None


def _esc_s_retry_pending() -> bool:
    """The last due ESC!S failed and no valid reading came after it."""
    read_at = tsc.extended_read_at()
    return _esc_s_retry is not None and (read_at is None or read_at < _esc_s_retry)


def _esc_s_due(esc_q_error: int, detail: bool, fresh: bool) -> bool:
    """Whether this probe reads ESC!S (see ESC_S_DETAIL_INTERVAL / ESC_S_ERROR_INTERVAL)."""
    last, tried_at = tsc.last_extended()
    if _esc_s_retry_pending() or tried_at is None or esc_q_error != _last_esc_q_error:
        return True
    age = time.monotonic() - tried_at
    if fresh and age >= ESC_S_FRESH_INTERVAL:
        return True
    if detail and age >= ESC_S_DETAIL_INTERVAL:
        return True
    in_error = esc_q_error or (last is not None and tsc.extended_error_code(last))
    return bool(in_error) and age >= ESC_S_ERROR_INTERVAL


def _probe_tsc(printer, detail: bool = False, fresh: bool = False, light: bool = False) -> dict:
    """ESC!? every probe; ESC!S, identity and lifetime counters only when needed.

    ESC!S: see ESC_S_DETAIL_INTERVAL; its errors (TC300: an error ESC!? doesn't
    show) and warnings come from the last reading when it isn't read again.
    Identity: in detailed probes until read.
    Counters: in a detailed probe, at most every COUNTER_INTERVAL.
    """
    global _tsc_info_done, _counters_read_at, _tsc_down, _last_esc_q_error, _esc_s_retry, _esc_s_gave_up, _last_flags
    address, port = printer.address, printer.port
    try:
        code = tsc.query_status(address, port)
    except OSError as e:
        logger.debug("TSC status query failed: %s", e)
        _tsc_down = True
        return {"reachable": False, "statusCode": None, "flags": [], "warnings": []}

    fields: dict = {"reachable": True, "lastSeen": now_iso(), "statusCode": code}

    if light:
        detail = False  # _tsc_down stays set: the next normal probe is detailed
    elif not _tsc_info_done or _tsc_down:  # first answer since startup / since unreachable
        _tsc_info_done = True
        _tsc_down = False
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

    esc_q_error = code & tsc.STATUS_ERROR_MASK
    if light:
        fields[_EXT_UNKNOWN] = True
        last, _tried_at = tsc.last_extended()
        if last is not None and not tsc.unsupported("esc_s"):
            code |= tsc.extended_error_code(last)
        fields["flags"] = tsc.status_flags(code)
        return fields
    if not tsc.unsupported("esc_s"):
        # A due ESC!S that gets no answer keeps the last reading's errors: one
        # garbled reply must not clear an ESC!S-only error (and fake a roll change).
        if _esc_s_due(esc_q_error, detail, fresh):
            retrying = _esc_s_retry_pending()
            failed = tsc.read_extended(address, port, timeout=QUERY_TIMEOUT) is None
            _esc_s_retry = tsc.last_extended()[1] if failed and not retrying else None
            if failed:
                fields[_EXT_UNKNOWN] = True
        last, _tried_at = tsc.last_extended()
        if last is None:
            fields[_EXT_UNKNOWN] = True
        else:
            fields["warnings"] = tsc.warning_flags(last[1])
            code |= tsc.extended_error_code(last)
    if tsc.unsupported("esc_s") and not _esc_s_gave_up:
        # ESC!S just given up: its errors drop out of the flags. Start a new
        # roll-change baseline instead of reading that as e.g. ribbon_restored.
        _esc_s_gave_up = True
        _esc_s_retry = None
        with _lock:
            _last_flags = None
    _last_esc_q_error = esc_q_error
    fields["flags"] = tsc.status_flags(code)

    # Lifetime counters; a failed read keeps the last known value.
    now = time.monotonic()
    if detail and (_counters_read_at is None or now - _counters_read_at >= COUNTER_INTERVAL):
        _counters_read_at = now
        counters = {}
        labels_total = _to_int(_tsc_setting(address, port, "labelsTotal", "SYSTEM", "RECORD", "LABEL COUNTER"))
        if labels_total is not None:
            counters["labelsTotal"] = labels_total
        if not tsc.unsupported("mileage"):
            try:
                mileage = tsc.query_mileage(address, port, timeout=QUERY_TIMEOUT)
            except OSError:
                mileage = None
            if mileage is None:
                tsc.mark_miss(address, port, "mileage", "~!@ mileage query", timeout=QUERY_TIMEOUT)
            else:
                tsc.mark_answered("mileage")
                counters["mileageM"] = mileage
        fields["counters"] = counters
    return fields


def poll_health(interval: float | None) -> None:
    """Status thread: probe + publish at startup, every `interval` s and on request.

    `interval` None/0 disables the periodic heartbeat; the snapshot is then still
    published at startup, on (re)connect and after prints / commands.
    """
    requested = True  # startup -> detailed probe
    while True:
        # A requested probe waits for a running print instead of being dropped;
        # if the printer stays busy the request is re-armed.
        if not refresh(wait=REFRESH_WAIT if requested else 0, detail=requested) and requested:
            _refresh.set()
        requested = _refresh.wait(interval or None)  # requested (print, reconnect) -> detailed probe
        if requested:
            # Cleared before probing: a request arriving during the probe wakes the next round.
            _refresh.clear()


def heartbeat_interval(cfg: AppConfig) -> float | None:
    if isinstance(cfg.printer, BrotherQlPrinterConfig):
        return BROTHER_HEARTBEAT
    return cfg.printer.health_poll_interval
