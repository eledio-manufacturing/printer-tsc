import logging
import queue
import time
from urllib.parse import quote_plus

import requests

from printer_service import consumables, imaging, runtime, status, test_preview
from printer_service.config import BrotherQlPrinterConfig
from printer_service.printers import UnsupportedSizeError, brother, device_lock, tsc

logger = logging.getLogger(__name__)

# 2000ms window to accumulate identical labels into a single print command
BATCH_WINDOW = 2

print_queue: queue.Queue = queue.Queue()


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
                requests.post(
                    url=f'{cfg.mss.hostname}/api/confirmPrint?id={pid}&status={status}{note_qs}',
                    auth=auth,
                )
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
            on_done(error)


def _print_batch(batch: list) -> None:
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
        confirm_all(print_ids, status=1)
        _notify(batch, None)
        return

    if isinstance(cfg.printer, BrotherQlPrinterConfig):
        # Each label is its own physical print job (see brother.print_labels) -- confirm
        # print_ids[i] as soon as that specific label is done instead of waiting for the
        # whole batch, so a jam partway through doesn't leave already-printed labels
        # unconfirmed.
        confirmed = 0

        def _on_printed(i: int) -> None:
            nonlocal confirmed
            logger.info("Printed label %d/%d print_id=%s url=%s", i + 1, count, print_ids[i], job['url'])
            consumables.add_printed(1, (job['width'], job['height']))
            confirm_all([print_ids[i]], status=1)
            confirmed = i + 1

        try:
            with device_lock:
                brother.print_labels(label_img, count, cfg.printer.model, cfg.printer.identifier, on_printed=_on_printed)
            logger.info("Batch complete: %d/%d labels printed (url=%s)", confirmed, count, job['url'])
            _notify(batch, None)
        except Exception as e:
            logger.error(
                "Error printing to Brother QL after %d/%d labels (url=%s): %s",
                confirmed, count, job['url'], e,
            )
            confirm_all(print_ids[confirmed:], status=2, note=failure_note(e))
            _notify(batch[:confirmed], None)
            _notify(batch[confirmed:], e)
    else:
        confirmed = 0
        cmd_prefix = tsc.select_print_command(job['msg_rx'])
        media = tsc.media_of_command(cmd_prefix) if cmd_prefix else None

        def _on_printed(i: int) -> None:
            nonlocal confirmed
            logger.info("Printed label %d/%d print_id=%s url=%s", i + 1, count, print_ids[i], job['url'])
            # Single-column: one label per row -> ribbon advances label height + gap.
            consumables.add_printed(1, (job['width'], job['height']), media['heightMm'] + media['gapMm'], media)
            confirm_all([print_ids[i]], status=1)
            confirmed = i + 1

        try:
            with device_lock:
                tsc.print_batch(cfg.printer.address, cfg.printer.port, job['msg_rx'], tsc_bitmap, count, on_printed=_on_printed)
            logger.info("Batch complete: %d/%d labels printed (url=%s)", confirmed, count, job['url'])
            _notify(batch, None)
        except Exception as e:
            logger.error(
                "Error printing to TSC after %d/%d labels (url=%s): %s",
                confirmed, count, job['url'], e,
            )
            confirm_all(print_ids[confirmed:], status=2, note=failure_note(e))
            _notify(batch[:confirmed], None)
            _notify(batch[confirmed:], e)


def _print_multi_column(jobs: list, mc_cfg: dict) -> None:
    # jobs may contain the same job repeated (batch padded to n_cols) -> dedupe
    # so confirm_all doesn't POST /api/confirmPrint more than once per id.
    print_ids = list(dict.fromkeys(j['print_id'] for j in jobs if j['print_id']))
    cfg = runtime.config

    try:
        margin_px = mc_cfg.get('margin_px', 0)

        images = [j['image_data'][0] for j in jobs]
        if margin_px:
            # Shrink content onto a white border within each label's own cell, so a
            # few dots of physical column misalignment lands on blank margin instead
            # of bleeding past the die-cut cell into the printed gap.
            images = [imaging.inset_margin(img, margin_px) for img in images]

        if test_preview.TEST_MODE:
            composite_img, _ = imaging.compose_columns(images, mc_cfg['gap_px'])
            out_path = f"test_multi_column_{int(time.time())}.png"
            composite_img.save(out_path)
            logger.info("TEST MODE: saved composite to %s", out_path)
            confirm_all(print_ids, status=1)
            _notify(jobs, None)
            return

        bitmaps = [imaging.to_bitmap_bytes(img) for img in images] if margin_px \
            else [j['image_data'][1] for j in jobs]

        with device_lock:
            tsc.print_multi_column(cfg.printer.address, cfg.printer.port, images, bitmaps, mc_cfg)
        # Every column is printed, padding duplicates included; the row uses ribbon once.
        media = tsc.media_of(mc_cfg['tspl_size'], mc_cfg['tspl_gap'])
        consumables.add_printed(len(jobs), (jobs[0]['width'], jobs[0]['height']), media['heightMm'] + media['gapMm'], media)
        logger.info("Multi-column print OK: %d labels, print_ids=%s", len(print_ids), print_ids)
        confirm_all(print_ids, status=1)
        _notify(jobs, None)
    except Exception as e:
        logger.error("Error printing multi-column to TSC (print_ids=%s): %s", print_ids, e)
        confirm_all(print_ids, status=2, note=failure_note(e))
        _notify(jobs, e)


def print_worker() -> None:
    while True:
        try:
            job = print_queue.get()
            w, h = job['width'], job['height']
            mc_cfg = tsc.MULTI_COLUMN_SIZES.get((w, h))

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
                        if next_job['width'] == w and next_job['height'] == h:
                            batch.append(next_job)
                        else:
                            print_queue.put(next_job)
                            break
                    except queue.Empty:
                        break
                # Pad to n_cols by repeating last label
                while len(batch) < n_cols:
                    batch.append(batch[-1])
                if len(batch) > len(set(j['url'] for j in batch)):
                    logger.debug("Multi-column: padded to %d cols (%d unique labels)", n_cols, len(set(j['url'] for j in batch)))
                _print_multi_column(batch, mc_cfg)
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
                    next_key = (next_job['url'], next_job['width'], next_job['height'])
                    groups.setdefault(next_key, []).append(next_job)
                for batch in groups.values():
                    _print_batch(batch)
            # Printer state (flags, lifetime counters) likely changed -- probe and
            # publish the status snapshot now instead of at the next heartbeat.
            status.request_refresh()
        except Exception as e:
            logger.error("Print worker unhandled error: %s", e)
