import logging
import os
import socket
import time
from urllib.parse import urlparse

from PIL import Image
import usb.core
from brother_ql.conversion import convert
from brother_ql.backends.helpers import send, status as query_status
from brother_ql.exceptions import BrotherQLError
from brother_ql.raster import BrotherQLRaster

from printer_service.printers import UnsupportedSizeError

logger = logging.getLogger(__name__)
# brother_ql logs every status request at INFO ("Sending instructions to the
# printer. Total: 403 bytes."): with the 60 s status heartbeat that is ~1440
# lines a day on the Pi's SD card. Its warnings and errors still come through.
logging.getLogger("brother_ql").setLevel(logging.WARNING)


# brother_ql error strings (brother_ql/reader.py RESP_ERROR_INFORMATION_1_DEF / _2_DEF)
# -> normalized flag keys shared with the TSC flags (spec §5 "Brother mapping").
# None = printer turned off, reported as reachable: false / note "unreachable".
# Anything not listed maps to "other_error".
ERROR_FLAGS: dict[str, str | None] = {
    "No media when printing": "out_of_paper",
    "End of media (die-cut size only)": "out_of_paper",
    "Media cannot be fed (also when the media end is detected)": "out_of_paper",
    "Replace media error": "replace_media",
    "Tape cutter jam": "cutter_jam",
    "Cover opened while printing (Except QL-500)": "head_opened",
    "Printer turned off": None,
    "Transmission / Communication error": "communication_error",
    "Expansion buffer full error": "communication_error",
    "Communication buffer full error (not used)": "communication_error",
    "Main unit in use (QL-560/650TD/1050)": "busy",
}

# Errors the printer reported for the last failed print, until a status query
# answers again. A QL-810W that failed a print ("No media when printing") blinks
# red and answers no status query, not even after a USB reset, until the operator
# fixes it; without this the snapshot would say "unreachable" instead of the cause.
_print_error_flags: list[str] = []

# Worst first (danger, then warning, then info).
FLAG_ORDER = ["out_of_paper", "replace_media", "cutter_jam", "communication_error", "other_error", "head_opened", "busy"]


def error_flags(errors: list[str]) -> tuple[list[str], bool]:
    """Map brother_ql error strings to (flag keys worst first, printer_turned_off)."""
    keys = set()
    turned_off = False
    for err in errors:
        key = ERROR_FLAGS.get(err, "other_error")
        if key is None:
            turned_off = True
        else:
            keys.add(key)
    return [k for k in FLAG_ORDER if k in keys], turned_off


class BrotherStatusError(RuntimeError):
    """Print aborted because the printer reported an error status before sending.

    Carries the raw error strings from brother_ql's status reply (e.g. "No media
    when printing", "Cover open") so callers can log the specific reason instead
    of only knowing "it failed".
    """

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__(", ".join(errors) if errors else "no response to status query")


BROTHER_LABEL_SIZES = {
    (165, 566): ("17x54", False),
    (165, 956): ("17x87", False),
    (202, 202): ("23x23", False),
    (306, 425): ("29x42", False),
    (306, 991): ("29x90", False),
    (413, 991): ("39x90", False),
    (425, 495): ("39x48", False),
    (578, 271): ("52x29", False),
    (696, 271): ("62x29", False),
    (696, 1109): ("62x100", False),
    (1392, 2218): ("62x100", True),
    (1164, 526): ("102x51", False),
    (1164, 1660): ("102x152", False),
}

DPI_600_UPSCALE = {
    (696, 1109): (1392, 2218),
    (1109, 696): (2218, 1392),
}


def select_brother_label_size(width: int, height: int) -> tuple[str, bool]:
    result = BROTHER_LABEL_SIZES.get((width, height)) or BROTHER_LABEL_SIZES.get((height, width))
    if result is None:
        raise UnsupportedSizeError(width, height, "Brother")
    return result


def _usb_ids(identifier: str) -> dict:
    """'usb://0x04f9:0x2015[/serial]' -> {'idVendor': 0x04f9, 'idProduct': 0x2015}."""
    vendor, _, product = identifier[len('usb://'):].partition('/')[0].partition(':')
    ids = {'idVendor': int(vendor, 16)}
    if product:
        ids['idProduct'] = int(product, 16)
    return ids


def check_usb_access(identifier: str) -> None:
    """Log at startup why a usb:// printer will not be usable, instead of at the first print.

    Only logs, never exits: the printer may be plugged in or the udev rule fixed later,
    and the print path reports the failure to MSS anyway.
    """
    if not identifier.startswith('usb://'):
        return
    try:
        dev = usb.core.find(**_usb_ids(identifier))
        if dev is None:
            logger.error("Brother USB: no device %s found (unplugged or powered off?)", identifier)
            return
        # Enumeration works without permissions; opening the device does not. Check the
        # device node directly so this has no side effect on the printer.
        node = f"/dev/bus/usb/{dev.bus:03d}/{dev.address:03d}"
        if os.path.exists(node) and not os.access(node, os.R_OK | os.W_OK):
            logger.error("Brother USB: no read/write access to %s (missing udev rule or group?)", node)
            return
        logger.info("Brother USB: device %s found", identifier)
    except usb.core.NoBackendError:
        logger.error("Brother USB: libusb not found (install libusb-1.0-0)")
        return
    except ValueError as e:
        logger.error("Brother USB: malformed identifier %r: %s", identifier, e)
        return
    except usb.core.USBError as e:
        logger.error("Brother USB: device lookup failed for %s: %s", identifier, e)
        return
    except Exception:
        logger.exception("Brother USB: unexpected error checking %s", identifier)
        return


def check_status(model: str, identifier: str) -> None:
    """Query the printer's status and raise if it explicitly reports an error.

    Raw send() succeeding doesn't mean the label prints (e.g. jam, cover open,
    out of media) — this catches that before the job is sent instead of
    silently reporting success. Network identifiers don't support the status
    command in brother_ql (SNMP-only, unimplemented there), so skip for those.

    The ESC i S status query itself is flaky over this printer's USB link
    (observed "Received no data" even when a normal print immediately after
    succeeds) — a failed *query* is not evidence the printer can't print, so
    it's only logged, not treated as a reason to abort. Only an actual error
    byte reported back by the printer aborts the job.
    """
    try:
        result, _raw = query_status(printer_model=model, printer_identifier=identifier)
    except NotImplementedError:
        logger.debug("Status check unsupported for identifier %s, skipping", identifier)
        return
    except BrotherQLError as e:
        logger.warning("Status check failed, proceeding without it: %s", e)
        return
    if result['errors']:
        raise BrotherStatusError(result['errors'])
    if result.get('media_type') == 'No media':
        # QL-810W without a roll reports no error, and a job sent anyway leaves it
        # blinking red and deaf to status queries -- once only a power cycle helped.
        raise BrotherStatusError(["No media when printing"])
    logger.debug("Pre-print status OK: phase=%s media=%s", result.get('phase_type'), result.get('media_type'))


def reset_usb(identifier: str) -> bool:
    """USB-reset the configured Brother printer and let it re-enumerate. False if not found."""
    dev = usb.core.find(**_usb_ids(identifier))
    if dev is None:
        return False
    dev.reset()
    time.sleep(1)  # device re-enumerates after reset; let it settle before reopening
    return True


# TCP connect timeout of the network (tcp://) reachability check.
TCP_CHECK_TIMEOUT = 2.0


def tcp_reachable(identifier: str, timeout: float = TCP_CHECK_TIMEOUT) -> bool:
    """'tcp://host[:port]' accepts a TCP connection (port 9100 by default, like brother_ql)."""
    url = urlparse(identifier)
    try:
        with socket.create_connection((url.hostname, url.port or 9100), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def query_flags(model: str, identifier: str) -> tuple[bool, list[str]] | None:
    """Background status query for the status snapshot: (reachable, flag keys).

    Network (tcp://): brother_ql has no status query there (SNMP-only), so
    reachable is a TCP connect to the print port (nothing is sent) and the flags
    stay empty -- without it a network printer was reported unreachable forever.
    Returns None when the identifier can't report status (other backends). The
    USB status query is flaky (see check_status), so a failed query resets the
    device -- same as print_labels does before every job -- and retries once
    before reporting the printer unreachable. Caller must hold device_lock.
    """
    if identifier.startswith('tcp://'):
        return tcp_reachable(identifier), []
    if not identifier.startswith('usb://'):
        return None
    try:
        if usb.core.find(**_usb_ids(identifier)) is None:
            return False, []
        for attempt in range(2):
            try:
                result, _raw = query_status(printer_model=model, printer_identifier=identifier)
                break
            except BrotherQLError as e:
                if attempt:
                    logger.debug("Brother status query failed after reset: %s", e)
                    if _print_error_flags:  # on USB, silent since a failed print: still in that error
                        return True, list(_print_error_flags)
                    return False, []
                if not reset_usb(identifier):
                    return False, []
    except Exception as e:  # USBError, no libusb backend, device vanished mid-query
        logger.debug("Brother status query failed: %s", e)
        return False, []
    _print_error_flags.clear()
    flags, turned_off = error_flags(result['errors'])
    if not result['errors'] and result.get('media_type') == 'No media':
        # QL-810W with the roll taken out and the cover closed reports no error
        # until a print fails; only the media fields show it.
        flags = ["out_of_paper"]
    return not turned_off, flags


def print_labels(label_img: Image.Image, count: int, model: str, identifier: str, on_printed=None) -> None:
    upscale_target = DPI_600_UPSCALE.get(label_img.size)
    if upscale_target:
        logger.debug("Upscaling image %s -> %s for 600dpi", label_img.size, upscale_target)
        label_img = label_img.resize(upscale_target, Image.Resampling.LANCZOS)
    label_size, dpi_600 = select_brother_label_size(*label_img.size)
    if identifier.startswith('usb://'):
        # Match the configured vendor:product, not just "any Brother device" -- the
        # vendor-only lookup could reset a different Brother device on the same host.
        reset_usb(identifier)
    check_status(model, identifier)
    # A single multi-image raster stream jams reliably on the trailing cut (reproduced
    # 2/2, with and without a blank trailing label appended -- not a software cut-command
    # distinction, see raster.py add_print()). Send each label as its own fully
    # independent job -- separate invalidate/initialize/cut cycle -- and stop as soon as
    # one doesn't confirm printing, so a jam doesn't silently eat the rest of the batch.
    for i in range(count):
        qlr = BrotherQLRaster(model)
        instructions = convert(qlr, [label_img], label_size, cut=True, dpi_600=dpi_600, compress=False, hq=True)
        result = send(instructions, printer_identifier=identifier, blocking=True)
        if not result['did_print']:
            if identifier.startswith('tcp://'):
                # brother_ql's network backend returns right after the write and never
                # reads a reply, so did_print is always False there -- treating that as a
                # failure reported every network label as failed although it printed.
                logger.info("Label %d/%d sent over network; print completion not verifiable", i + 1, count)
            else:
                errors = (result.get('printer_state') or {}).get('errors')
                if errors:
                    _print_error_flags[:] = error_flags(errors)[0] or ["other_error"]
                    raise BrotherStatusError(errors)
                raise RuntimeError(
                    f"Label {i + 1}/{count} did not confirm printing (printer_state={result['printer_state']})"
                )
        if on_printed:
            on_printed(i)
