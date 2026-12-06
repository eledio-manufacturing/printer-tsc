"""Service-side consumable counters and roll-change detection (MSS printer view spec §6).

Neither TSC nor Brother reports remaining labels / ribbon, so the service keeps
monotonic counters that MSS turns into an estimate against the roll capacity:

- `labelsPrinted` += 1 per physically printed label (multi-column: `cols` per
  row, padding duplicates included).
- `ribbonMm` += label height + gap per printed row (TSC only).

Both survive restarts in a small JSON state file (`STATE_PATH`,
`config/state.json` next to `config/config.yaml`). It
also keeps the last detected roll change and the last printed media, both
published in the status snapshot.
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
    ("head_opened", "head_closed"),
]

_lock = threading.Lock()
# lastJobSize: [width, height] px of the last printed job, the label size test_print uses.
_state: dict = {"labelsPrinted": 0, "ribbonMm": 0.0, "lastMediaChange": None, "lastMedia": None, "lastJobSize": None}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load() -> None:
    try:
        with open(STATE_PATH) as f:
            loaded = json.load(f)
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
            if key in loaded:
                _state[key] = loaded[key]
    logger.info("Consumables state loaded: labelsPrinted=%s ribbonMm=%s", _state["labelsPrinted"], _state["ribbonMm"])


def _save() -> None:
    """Write atomically (tmp + rename) so a crash never leaves a half-written file. Caller holds _lock."""
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
        with open(tmp, "w") as f:
            json.dump(_state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE_PATH)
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
