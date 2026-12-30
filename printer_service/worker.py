import contextlib
import dataclasses
import logging
import queue
import threading
import time
from urllib.parse import quote_plus

import requests

from printer_service import consumables, imaging, runtime, status, test_preview
from printer_service.config import BrotherQlPrinterConfig, TscPrinterConfig
from printer_service.printers import UnsupportedSizeError, brother, device_lock, tsc

logger = logging.getLogger(__name__)

# 2000ms window to accumulate identical labels into a single print command
BATCH_WINDOW = 2

# Every job taken off print_queue is marked task_done() only once it is fully
# processed (printed, counted, confirmed), so unfinished_tasks == 0 means no job
# is queued or in flight (idle(), used before a service restart).
print_queue: queue.Queue = queue.Queue()


# Print job intake (mqtt._handle_message: image fetch, up to 35 s, then put()).
# A job being fetched isn't on print_queue yet, so idle() counts it here too;
# close_intake() stops new jobs before a service restart execs.
_intake = threading.Condition()
_intake_open = True
_intake_active = 0
_intake_stopped = False  # shutdown: new print jobs are refused (IntakeStopped)


class IntakeStopped(Exception):
    """The service is shutting down; the print job is not accepted."""


@contextlib.contextmanager
def intake():
    """Wrap receiving one print job (fetch + put). Waits while intake is closed; raises IntakeStopped on shutdown."""
    global _intake_active
    with _intake:
        while not _intake_open and not _intake_stopped:
            _intake.wait()
        if _intake_stopped:
            raise IntakeStopped()
        _intake_active += 1
    try:
        yield
    finally:
        with _intake:
            _intake_active -= 1
            _intake.notify_all()


def _idle_locked() -> bool:
    return _intake_active == 0 and print_queue.unfinished_tasks == 0


def idle() -> bool:
    """No print job being received, queued or in progress."""
    with _intake:
        return _idle_locked()


def close_intake() -> bool:
    """Stop accepting print jobs if idle; True = closed (reopen with open_intake), False = busy, still open."""
    global _intake_open
    with _intake:
        if not _idle_locked():
            return False
        _intake_open = False
        return True


def open_intake() -> None:
    global _intake_open
    with _intake:
        _intake_open = True
        _intake.notify_all()


def stop_intake() -> None:
    """Shutdown: refuse every new print job (also those waiting on a closed intake)."""
    global _intake_stopped
    with _intake:
        _intake_stopped = True
        _intake.notify_all()


class JobClaim:
    """Start / cancel race of a service-made job (test_print): exactly one side wins.

    The worker start()s it before printing; the waiter cancel()s it when it
    gives up. A cancelled job is skipped, so a timed-out test print never
    prints later.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._state = "queued"

    def _move(self, to: str) -> bool:
        with self._lock:
            if self._state != "queued":
                return False
            self._state = to
            return True

    def start(self) -> bool:
        return self._move("started")

    def cancel(self) -> bool:
        return self._move("cancelled")


def _claim(job: dict) -> bool:
    claim = job.get('claim')
    if claim is None or claim.start():
        return True
    logger.info("Skipping cancelled job (url=%s)", job['url'])
    return False


def _count_printed(labels: int, job_size: tuple[int, int], ribbon_mm: float = 0.0, media: dict | None = None) -> None:
    """Counters are an estimate: a failure here (e.g. a bad state file value) must
    never turn a printed label into a reported failure -- MSS would reprint it."""
    try:
        consumables.add_printed(labels, job_size, ribbon_mm, media)
    except Exception:
        logger.exception("Failed to count %d printed labels", labels)


# (connect, read) seconds for confirmPrint. Without it a hung MSS blocks the print
# worker (or the MQTT loop, for fetch failures) forever.
CONFIRM_TIMEOUT = (5, 15)


def failure_note(e: Exception) -> str:
    """Normalize a print failure to the confirmPrint `note` key (spec §7).

    Keys reuse the status snapshot's flag names so MSS needs one translation map.
    Raw exception detail is logged by the caller, never sent.
    """
    if isinstance(e, tsc.PrinterStatusError):
        return ",".join(tsc.status_flags(e.code, include_printing=False)) or "other_error"
    if isinstance(e, brother.BrotherStatusError):
        flags, turned_off = brother.error_flags(e.errors)
        if turned_off or not e.errors:
            flags = ["unreachable"] + flags
        return ",".join(flags) or "other_error"
    if isinstance(e, UnsupportedSizeError):
        return f"unsupported_size:{e.width}x{e.height}"
    if isinstance(e, tsc.BitmapSizeError):
        return "image_size_mismatch"
    if isinstance(e, OSError):  # socket errors/timeouts, no status reply, USBError
        return "unreachable"
    return "other_error"


def confirm_all(print_ids: list, status: int, note: str | None = None) -> None:
    cfg = runtime.config
    auth = (cfg.mss.auth.username, cfg.mss.auth.password)
    note_qs = f'&note={quote_plus(note)}' if note else ''
    for pid in print_ids:
        if pid:
            try:
                r = requests.post(
                    url=f'{cfg.mss.hostname}/api/confirmPrint?id={pid}&status={status}{note_qs}',
                    auth=auth,
                    timeout=CONFIRM_TIMEOUT,
                )
                # A rejected confirm (401, 5xx) used to be logged as "sent" -- MSS then
                # shows the job as pending forever while the log claims it was confirmed.
                r.raise_for_status()
                logger.debug("confirmPrint id=%s status=%d note=%r sent", pid, status, note)
            except Exception as e:
                logger.error("confirmPrint failed for id=%s status=%d: %s", pid, status, e)


def _notify(jobs: list, error: Exception | None) -> None:
    """Call each job's optional on_done(error) once (service-made jobs, e.g. test_print)."""
    seen = set()
    for j in jobs:
        on_done = j.get('on_done')
        if on_done and id(j) not in seen:
            seen.add(id(j))
            try:
                on_done(error)
            except Exception:  # one failing callback must not skip the others / the round
                logger.exception("on_done callback failed (url=%s)", j['url'])


@dataclasses.dataclass
class _Outcome:
    """Result of one print job of a worker round (a batch or a multi-column row).

    jobs[:printed] printed, the rest failed with `error`. Counting, confirmPrint
    and on_done happen in _finish_round, after the round's ESC!S check.
    """
    jobs: list
    printed: int = 0
    error: Exception | None = None
    # printed jobs -> (labels, ribbon_mm) consumed; None = count nothing (TEST_MODE)
    consumed: object = None
    media: dict | None = None


def _print_batch(batch: list) -> _Outcome | None:
    batch = [j for j in batch if _claim(j)]
    if not batch:
        return None
    job = batch[0]
    count = len(batch)
    print_ids = [j['print_id'] for j in batch]
    label_img, tsc_bitmap = job['image_data']
    cfg = runtime.config

    if count > 1:
        logger.debug("Printing batch of %d identical labels (url=%s)", count, job['url'])

    if test_preview.TEST_MODE:
        title = f"TEST batch x{count} {job['width']}x{job['height']} {job['url']}"
        test_preview.show_test_window(label_img, title)
        logger.info("TEST MODE: displayed %s", title)
        return _Outcome(batch, printed=count)

    # Each label is its own physical print job (see brother.print_labels /
    # tsc.print_batch): on_printed(i) reports label i as printed, so a jam partway
    # through a batch fails only the remaining labels instead of all-or-nothing.
    outcome = _Outcome(batch)

    def _on_printed(i: int) -> None:
        logger.info("Printed label %d/%d print_id=%s url=%s", i + 1, count, print_ids[i], job['url'])
        outcome.printed = i + 1

    is_brother = isinstance(cfg.printer, BrotherQlPrinterConfig)
    try:
        if is_brother:
            outcome.consumed = lambda n: (n, 0.0)
            with device_lock:
                brother.print_labels(label_img, count, cfg.printer.model, cfg.printer.identifier, on_printed=_on_printed)
        else:
            cmd_prefix = tsc.select_print_command(job['msg_rx'])
            media = tsc.media_of_command(cmd_prefix) if cmd_prefix else None
            if media:
                # Single-column: one label per row -> ribbon advances label height + gap (TSC).
                outcome.media = media
                outcome.consumed = lambda n: (n, n * (media['heightMm'] + media['gapMm']))
            with device_lock:
                tsc.print_batch(cfg.printer.address, cfg.printer.port, job['msg_rx'], tsc_bitmap, count, on_printed=_on_printed)
        logger.info("Batch complete: %d/%d labels printed (url=%s)", outcome.printed, count, job['url'])
    except Exception as e:
        outcome.error = e
        logger.error(
            "Error printing to %s after %d/%d labels (url=%s): %s",
            "Brother QL" if is_brother else "TSC", outcome.printed, count, job['url'], e,
        )
    return outcome


def _print_multi_column(jobs: list, mc_cfg: dict) -> _Outcome | None:
    jobs = [j for j in jobs if _claim(j)]
    if not jobs:
        return None
    # Dedupe so confirm_all doesn't POST /api/confirmPrint more than once per id.
    print_ids = list(dict.fromkeys(j['print_id'] for j in jobs if j['print_id']))
    cfg = runtime.config
    # The whole die-cut row feeds out: every column is a consumed label, blank
    # (unused) cells of a partial row included; the row uses ribbon once.
    media = tsc.media_of(mc_cfg['tspl_size'], mc_cfg['tspl_gap'])
    outcome = _Outcome(jobs, consumed=lambda n: (mc_cfg['cols'], media['heightMm'] + media['gapMm']), media=media)

    try:
        margin_px = mc_cfg.get('margin_px', 0)

        images = [j['image_data'][0] for j in jobs]
        if margin_px:
            # Shrink content onto a white border within each label's own cell, so a
            # few dots of physical column misalignment lands on blank margin instead
            # of bleeding past the die-cut cell into the printed gap.
            images = [imaging.inset_margin(img, margin_px) for img in images]

        if test_preview.TEST_MODE:
            # Pad preview with blank cells so it shows the full physical row.
            blank = imaging.Image.new('L', images[0].size, color=255)
            preview = images + [blank] * (mc_cfg['cols'] - len(images))
            composite_img, _ = imaging.compose_columns(preview, mc_cfg['gap_px'])
            out_path = f"test_multi_column_{int(time.time())}.png"
            composite_img.save(out_path)
            logger.info("TEST MODE: saved composite to %s", out_path)
            return _Outcome(jobs, printed=len(jobs))

        bitmaps = [imaging.to_bitmap_bytes(img) for img in images] if margin_px \
            else [j['image_data'][1] for j in jobs]

        with device_lock:
            tsc.print_multi_column(cfg.printer.address, cfg.printer.port, images, bitmaps, mc_cfg)
        outcome.printed = len(jobs)
        logger.info("Multi-column print OK: %d labels, print_ids=%s", len(print_ids), print_ids)
    except Exception as e:
        outcome.error = e
        logger.error("Error printing multi-column to TSC (print_ids=%s): %s", print_ids, e)
    return outcome


def _finish_round(outcomes: list) -> None:
    """One ESC!S check for the whole round (TSC), then count, confirm and notify.

    ESC!S is read once per worker round, after all its batches / its row: the
    TC300 hung when it got ESC!S every 10 s, and one ESC!S per batch was still
    one per distinct label. It decides only errors ESC!? can't see: if it
    reports one (or the printer stops answering), every job of the round that
    printed fails: no label of the round is known to have printed (TC300
    without ribbon: ESC!? says 0x00). A round where ESC!? already reported an
    error (PrinterStatusError with STATUS_ERROR_MASK bits, not a pause) sends
    no ESC!S: its per-label results stand (copies 1..k-1 printed before the
    error at copy k).

    Outside device_lock: confirmPrint (up to 20 s per id) and the state file
    write (fsync) must not hold up status probes or a restart. One counter
    update / state write per batch instead of per label.
    """
    cfg = runtime.config
    if (not test_preview.TEST_MODE and isinstance(cfg.printer, TscPrinterConfig)
            and any(o.printed for o in outcomes)
            and not any(isinstance(o.error, tsc.PrinterStatusError) and o.error.code & tsc.STATUS_ERROR_MASK
                        for o in outcomes)):
        try:
            with device_lock:
                tsc.verify_after_print(cfg.printer.address, cfg.printer.port)
        except Exception as e:
            logger.error("Post-print ESC!S check failed, failing every printed job of this round: %s", e)
            for o in outcomes:
                if o.printed:
                    o.printed = 0
                    o.error = o.error or e
    for o in outcomes:
        try:
            _confirm(o)
        except Exception:
            logger.exception("Failed to confirm print jobs (url=%s)", o.jobs[0]['url'])


def _confirm(o: _Outcome) -> None:
    job = o.jobs[0]
    if o.printed and o.consumed is not None:
        labels, ribbon_mm = o.consumed(o.printed)
        _count_printed(labels, (job['width'], job['height']), ribbon_mm, o.media)
    ok_ids = list(dict.fromkeys(j['print_id'] for j in o.jobs[:o.printed]))
    if ok_ids:
        confirm_all(ok_ids, status=1)
    if o.error is not None:
        failed_ids = [i for i in dict.fromkeys(j['print_id'] for j in o.jobs[o.printed:]) if i not in ok_ids]
        confirm_all(failed_ids, status=2, note=failure_note(o.error))
    _notify(o.jobs[:o.printed], None)
    _notify(o.jobs[o.printed:], o.error)


def _run_batch(print_fn, jobs: list, *args) -> _Outcome | None:
    """A crash in one batch fails that batch only; the round's other batches still print."""
    try:
        return print_fn(jobs, *args)
    except Exception as e:
        logger.exception("Print batch failed unexpectedly (url=%s)", jobs[0]['url'])
        return _Outcome(jobs, error=e)


def _multi_column_cfg(width: int, height: int) -> dict | None:
    # Multi-column tape layouts are TSC-only. Without this check a Brother config hit
    # tsc.print_multi_column for these sizes and failed on the missing printer address.
    if not isinstance(runtime.config.printer, TscPrinterConfig):
        return None
    return tsc.MULTI_COLUMN_SIZES.get((width, height))


def print_worker() -> None:
    # A job pulled off the queue during a batching window that belongs to a different
    # batch. It is processed first on the next iteration -- put() would send it to the
    # tail of the queue, behind everything that arrived in the meantime.
    held = None
    while True:
        taken = []  # jobs of this round, task_done() once processed; `held` counts in its own round
        try:
            if held is not None:
                job, held = held, None
            else:
                job = print_queue.get()
            taken.append(job)
            w, h = job['width'], job['height']
            mc_cfg = _multi_column_cfg(w, h)

            if mc_cfg:
                n_cols = mc_cfg['cols']
                batch = [job]
                deadline = time.monotonic() + tsc.MULTI_COLUMN_WINDOW
                while len(batch) < n_cols:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        next_job = print_queue.get(timeout=remaining)
                    except queue.Empty:
                        break
                    if next_job['width'] == w and next_job['height'] == h:
                        batch.append(next_job)
                        taken.append(next_job)
                    else:
                        held = next_job
                        break
                # Partial row: print only the received labels; remaining columns
                # stay blank (each BITMAP is placed at its own column offset after CLS).
                if len(batch) < n_cols:
                    logger.debug("Multi-column: partial row %d/%d cols", len(batch), n_cols)
                outcomes = [_run_batch(_print_multi_column, batch, mc_cfg)]
            else:
                # Group jobs by (url, width, height) instead of requeuing a mismatch
                # to the tail -- with interleaved jobs for several items (e.g. 2 copies
                # each, arriving round-robin), requeuing to the tail printed all first
                # copies, then all second copies, instead of each item's copies together.
                key = (job['url'], w, h)
                groups: dict = {key: [job]}
                deadline = time.monotonic() + BATCH_WINDOW
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        next_job = print_queue.get(timeout=remaining)
                    except queue.Empty:
                        break
                    if _multi_column_cfg(next_job['width'], next_job['height']):
                        # Multi-column sizes have no single-label TSPL command: grouped
                        # here they went to _print_batch and failed. Close this window and
                        # let the next iteration start a multi-column row with it.
                        held = next_job
                        break
                    next_key = (next_job['url'], next_job['width'], next_job['height'])
                    groups.setdefault(next_key, []).append(next_job)
                    taken.append(next_job)
                outcomes = [_run_batch(_print_batch, batch) for batch in groups.values()]
            _finish_round([o for o in outcomes if o is not None])
            # Printer state (flags, lifetime counters) likely changed -- probe and
            # publish the status snapshot now instead of at the next heartbeat.
            status.request_refresh()
        except Exception as e:
            logger.error("Print worker unhandled error: %s", e)
        finally:
            for _ in taken:
                print_queue.task_done()
