"""Service-side consumable counters and roll-change detection (MSS printer view spec §6).

Neither TSC nor Brother reports remaining labels / ribbon, so the service keeps
monotonic counters that MSS turns into an estimate against the roll capacity:

- `labelsPrinted` += 1 per physically printed label (multi-column: `cols` per
  row, padding duplicates included).
- `ribbonMm` += label height + gap per printed row (TSC only).

Both survive restarts in a small JSON state file (`STATE_PATH`,
`config/state.json` next to `config/config.yaml`). It
also keeps the last detected roll change and the last printed media, both
published in the status snapshot, and the last known printer facts
(`lastPrinter`: lastSeen, lifetime counters, identity), so a snapshot after a
restart with the printer off still says when it was last seen.
"""
import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

# Next to config.yaml, resolved from the package location like config.CONFIG_PATH,
# so it doesn't depend on the working directory.
STATE_PATH = Path(__file__).resolve().parent.parent / "config" / "state.json"

# Flag cleared on a reachable reading -> roll-change cause, most specific first.
MEDIA_CHANGE_CAUSES = [
    ("out_of_ribbon", "ribbon_restored"),
    ("out_of_paper", "paper_restored"),
    # TC300 (fw 2.13) reports a missing label stock as paper_jam, not out_of_paper.
    ("paper_jam", "paper_jam_cleared"),
    ("head_opened", "head_closed"),
]

# lastSeen changes on every reachable probe; persisting it that often would
# write the SD card every heartbeat. It is written when another printer fact
# changes, when the saved value is this old, and when the printer becomes
# unreachable, so the saved lastSeen lags the real one by at most this.
LAST_SEEN_PERSIST_INTERVAL = 600.0  # s

PRINTER_FACTS = ("lastSeen", "labelsTotal", "mileageM", "model", "serial", "firmware")


def _default_state() -> dict:
    # lastJobSize: [width, height] px of the last printed job, the label size test_print uses.
    # lastPrinter: last known printer facts, see PRINTER_FACTS.
    return {"labelsPrinted": 0, "ribbonMm": 0.0, "lastMediaChange": None, "lastMedia": None, "lastJobSize": None,
            "lastPrinter": dict.fromkeys(PRINTER_FACTS)}


_lock = threading.Lock()
_state: dict = _default_state()
_saved_last_seen: str | None = None  # lastPrinter.lastSeen as last written to STATE_PATH


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value) -> bool:
    return (_is_int(value) or isinstance(value, float)) and value == value and value not in (float("inf"), float("-inf"))


def _is_iso(value) -> bool:
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        return True
    except (TypeError, ValueError):
        return False


# State file value checks: a hand-edited or damaged value (e.g. "labelsPrinted": null)
# used to raise in add_printed after a label had printed, reporting it failed.
_VALID = {
    "labelsPrinted": lambda v: _is_int(v) and v >= 0,
    "ribbonMm": lambda v: _is_number(v) and v >= 0,
    "lastMediaChange": lambda v: v is None or isinstance(v, dict),
    "lastMedia": lambda v: v is None or isinstance(v, dict),
    "lastJobSize": lambda v: v is None or (isinstance(v, list) and len(v) == 2 and all(_is_int(x) and x > 0 for x in v)),
    "lastPrinter": lambda v: v is None or isinstance(v, dict),
}
_VALID_FACT = {
    "lastSeen": lambda v: v is None or _is_iso(v),
    "labelsTotal": lambda v: v is None or _is_int(v),
    "mileageM": lambda v: v is None or _is_int(v),
    "model": lambda v: v is None or isinstance(v, str),
    "serial": lambda v: v is None or isinstance(v, str),
    "firmware": lambda v: v is None or isinstance(v, str),
}


def load() -> None:
    global _saved_last_seen
    try:
        with open(STATE_PATH) as f:
            loaded = json.load(f)
        if not isinstance(loaded, dict):
            raise ValueError("not a JSON object")
    except FileNotFoundError:
        logger.info("No consumables state at %s, counters start at 0", STATE_PATH)
        return
    except Exception as e:
        # Atomic writes make this unlikely; keep running but make it visible --
        # counters restarting at 0 shifts every MSS roll baseline.
        logger.error("Unreadable consumables state %s, counters start at 0: %s", STATE_PATH, e)
        return
    with _lock:
        for key in _state:
            if key not in loaded:
                continue
            if _VALID[key](loaded[key]):
                _state[key] = loaded[key]
            else:
                logger.warning("Ignoring invalid %s=%r in %s, using %r", key, loaded[key], STATE_PATH, _state[key])
        # Older state files have no lastPrinter, or one without some keys.
        facts = dict.fromkeys(PRINTER_FACTS)
        for key, value in (_state.get("lastPrinter") or {}).items():
            if key in _VALID_FACT and not _VALID_FACT[key](value):
                logger.warning("Ignoring invalid lastPrinter.%s=%r in %s", key, value, STATE_PATH)
                continue
            facts[key] = value
        _state["lastPrinter"] = facts
        _saved_last_seen = _state["lastPrinter"]["lastSeen"]
    logger.info("Consumables state loaded: labelsPrinted=%s ribbonMm=%s", _state["labelsPrinted"], _state["ribbonMm"])


def _save() -> None:
    """Write atomically (tmp + rename) so a crash never leaves a half-written file. Caller holds _lock."""
    global _saved_last_seen
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
        with open(tmp, "w") as f:
            json.dump(_state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE_PATH)
        _saved_last_seen = (_state.get("lastPrinter") or {}).get("lastSeen")
    except OSError as e:
        logger.error("Failed to persist consumables state to %s: %s", STATE_PATH, e)


def add_printed(labels: int, job_size: tuple[int, int], ribbon_mm: float = 0.0, media: dict | None = None) -> None:
    """Count physically printed labels / ribbon and remember the size / media of the job."""
    with _lock:
        _state["labelsPrinted"] += labels
        _state["ribbonMm"] += ribbon_mm
        _state["lastJobSize"] = list(job_size)
        if media is not None:
            _state["lastMedia"] = media
        _save()


def printer_facts() -> dict:
    """Last known printer facts (PRINTER_FACTS), None where never known."""
    with _lock:
        return {**dict.fromkeys(PRINTER_FACTS), **(_state.get("lastPrinter") or {})}


def _age_s(earlier: str | None, later: str) -> float:
    if earlier is None:
        return float("inf")
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return (datetime.strptime(later, fmt) - datetime.strptime(earlier, fmt)).total_seconds()


def record_printer_facts(facts: dict) -> None:
    """Remember the facts of a successful probe; persist per LAST_SEEN_PERSIST_INTERVAL."""
    with _lock:
        current = {**dict.fromkeys(PRINTER_FACTS), **(_state.get("lastPrinter") or {})}
        new = {**current, **{k: facts[k] for k in PRINTER_FACTS if k in facts}}
        _state["lastPrinter"] = new
        others_changed = any(new[k] != current[k] for k in PRINTER_FACTS if k != "lastSeen")
        if new["lastSeen"] is None:
            stale = False
        else:
            stale = _age_s(_saved_last_seen, new["lastSeen"]) >= LAST_SEEN_PERSIST_INTERVAL
        if others_changed or stale:
            _save()


def flush_last_seen() -> None:
    """Printer became unreachable: persist its exact lastSeen if not saved yet."""
    with _lock:
        if (_state.get("lastPrinter") or {}).get("lastSeen") != _saved_last_seen:
            _save()


def last_job_size() -> tuple[int, int] | None:
    with _lock:
        size = _state["lastJobSize"]
    return tuple(size) if size else None


def media_change_cause(prev_flags: list[str] | None, new_flags: list[str]) -> str | None:
    """Cause of a suspected roll change between two reachable status readings, or None."""
    if prev_flags is None:
        return None
    for flag, cause in MEDIA_CHANGE_CAUSES:
        if flag in prev_flags and flag not in new_flags:
            return cause
    return None


def record_media_change(cause: str) -> None:
    """Overwrite lastMediaChange with the time, cause and current counters; persist."""
    with _lock:
        _state["lastMediaChange"] = {
            "ts": _now_iso(),
            "cause": cause,
            "counters": _counters_locked(),
        }
        _save()
    logger.info("Suspected roll change (%s) at labelsPrinted=%s ribbonMm=%s",
                cause, _state["labelsPrinted"], round(_state["ribbonMm"]))


def _counters_locked() -> dict:
    return {"labelsPrinted": _state["labelsPrinted"], "ribbonMm": round(_state["ribbonMm"])}


def snapshot_fields() -> dict:
    """Fields merged into the status snapshot."""
    with _lock:
        return {
            "counters": _counters_locked(),
            "lastMediaChange": _state["lastMediaChange"],
            "lastMedia": _state["lastMedia"],
        }
