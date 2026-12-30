import logging
import re
import socket
import time

from printer_service.printers import UnsupportedSizeError

logger = logging.getLogger(__name__)

# 2000ms window to collect labels for multi-column compositing
MULTI_COLUMN_WINDOW = 2

# ESC!? status byte, bits combine (e.g. 0x0B = ribbon+jam+head).
# pause(0x10)/printing(0x20) are not failures on their own.
STATUS_BITS = {
    0x01: "head_opened",
    0x02: "paper_jam",
    0x04: "out_of_paper",
    0x08: "out_of_ribbon",
    0x10: "pause",
    0x20: "printing",
    0x80: "other_error",
}
STATUS_ERROR_MASK = 0x01 | 0x02 | 0x04 | 0x08 | 0x80
STATUS_PAUSE = 0x10

# Flag keys worst first (MSS Tag severity: danger before info), used to order the
# comma-joined confirmPrint note and the status snapshot's flags.
FLAG_ORDER = ["out_of_paper", "out_of_ribbon", "paper_jam", "other_error", "head_opened", "pause", "printing"]


def status_flags(code: int, include_printing: bool = True) -> list[str]:
    """Decode an ESC!? status byte into flag keys, worst first."""
    names = {name for bit, name in STATUS_BITS.items() if code & bit}
    if not include_printing:
        names.discard("printing")
    return [name for name in FLAG_ORDER if name in names]


class BitmapSizeError(ValueError):
    """Downloaded label image doesn't match the pixel size the job declares (note image_size_mismatch)."""


class PrinterStatusError(RuntimeError):
    """Print failed due to a detected printer status, not just a socket error.

    Carries the raw status byte so callers can branch on the specific reason
    (out_of_paper vs paper_jam vs head_opened, ...) instead of only knowing
    "it failed" — mapped to the normalized confirmPrint note by worker.failure_note.
    """

    def __init__(self, code: int, phase: str):
        self.code = code
        self.phase = phase  # "pre_print" or "post_print"
        super().__init__(f"{phase}: {describe_status(code)}")

# Chunk size / inter-chunk delay for sending BITMAP payloads. Label data can
# intermittently shift a few pixels partway through printing -- confirmed via
# repeated identical test prints to be content-independent (same bytes at the
# same offsets printed clean on one run, corrupted on another) and to only
# show up once the printer was moved from a switched connection to a direct
# Pi<->printer Ethernet link. Working theory: a switch's store-and-forward
# buffering naturally paces/spaces frames; without one, the host can burst
# data faster than the printer's embedded receive/print pipeline drains it,
# and something downstream of TCP (so invisible to Ethernet-level error
# counters) intermittently drops or misaligns bytes under that burst.
# Pacing the writes in software emulates what the switch used to do.
SEND_CHUNK_SIZE = 512
SEND_CHUNK_DELAY = 0.05

# Single-label pixel size -> multi-column strip config.
# tspl_size / tspl_gap: physical dimensions of the full composite strip (fill in when known).
# tspl_x / tspl_y: BITMAP dot offsets (same as single-label entry).
MULTI_COLUMN_SIZES: dict[tuple[int, int], dict] = {
    (106, 106): {
        'cols': 6,
        'gap_px': 32,       # ERT-AM009X009Z1 tape: 9mm sticker + 2.57mm gap = 11.57mm pitch.
                            # At 300dpi (12 dots/mm per TSPL doc), pitch = 139 dots.
                            # gap_px = pitch - label_w(106) = 32. (30 was too small -> pitch
                            # short by ~5 dots/col, drifting labels left of their die-cut cell,
                            # worse each column -> QR/text past cell edge on later labels.)
        'tspl_size': '71.95 mm,9.5 mm', # width: measured total (SIZE clips print buffer if too small —
                                        # 66.85mm content-only broke printing, so declare full length).
        'tspl_gap': '2.57 mm,0',
        'tspl_x': 21,
        'tspl_y': 16,       # real cause of earlier bottom-clip was a stale gap-sensor calibration
                            # (see calibrate.py), not this offset. Post-calibration, plenty of
                            # spare blank space below the text (real usable height > assumed), but
                            # tspl_y=6 left ~no top margin -> QR top edge clipped. Pushed down;
                            # re-check photo, tune further if top/bottom margin still uneven.
        'margin_px': 7,     # ~0.58mm blank buffer on each side of content, absorbs drift so
                            # bitmap edge doesn't bleed past the die-cut cell into the gap.
                            # Tune up if black edge bleed still seen, down if content looks
                            # too shrunk on real prints.
    },
}


# Single-label pixel size (width, height) -> (TSPL SIZE, TSPL GAP, BITMAP x, BITMAP y).
# BITMAP width/height are derived from the pixel size in select_print_command, so
# they always match the bitmap bytes that print_batch checks and sends.
TSC_LABEL_SIZES: dict[tuple[int, int], tuple[str, str, int, int]] = {
    (256, 100): ("22 mm,10 mm", "2 mm,0", 2, 9),
    (584, 280): ("50 mm,25 mm", "3 mm,0", 3, 7),
    (824, 320): ("70 mm,30 mm", "3 mm,0", 1, 17),
    (584, 340): ("50 mm,30 mm", "3 mm,0", 3, 30),
    (880, 280): ("76.2 mm,25.4 mm", "3 mm,0", 10, 10),
    (280, 130): ("25.4 mm,12.7 mm", "3 mm,0", 10, 10),
    (104, 100): ("9 mm,9 mm", "2.8 mm,0", 1, 6),
    (528, 340): ("45 mm,30 mm", "3 mm,0", 2, 30),
}


def bitmap_byte_count(width: int, height: int) -> int:
    """Bytes a TSPL BITMAP of width x height dots consumes (rows padded to whole bytes)."""
    return (width + 7) // 8 * height


def select_print_command(data):
    """
    Create first part of command for printer
    :param data: dict received from mqtt
    :return: TSPL prefix ending with the BITMAP header, or None for an unknown size
    """
    if "width" not in data or "height" not in data:
        return None
    width, height = int(data["width"]), int(data["height"])
    entry = TSC_LABEL_SIZES.get((width, height))
    if entry is None:
        return None
    size, gap, x, y = entry
    return (
        f"DENSITY 13\r\nSPEED 1\r\nSIZE {size}\r\nGAP {gap}\r\nCLS\r\n"
        f"BITMAP {x},{y},{(width + 7) // 8},{height},0,"
    )


def _mm(value: str) -> float | int:
    num = float(value)
    return int(num) if num.is_integer() else num


def media_of(size: str, gap: str) -> dict:
    """TSPL SIZE / GAP arguments ("50 mm,25 mm", "3 mm,0") -> lastMedia dict in mm."""
    width, height = (re.match(r"\s*([\d.]+)", part).group(1) for part in size.split(","))
    gap_mm = re.match(r"\s*([\d.]+)", gap).group(1)
    return {"widthMm": _mm(width), "heightMm": _mm(height), "gapMm": _mm(gap_mm)}


def media_of_command(cmd_prefix: str) -> dict:
    """lastMedia dict from a select_print_command() prefix."""
    size = re.search(r"SIZE ([^\r\n]+)", cmd_prefix).group(1)
    gap = re.search(r"GAP ([^\r\n]+)", cmd_prefix).group(1)
    return media_of(size, gap)


def describe_status(code: int) -> str:
    if code == 0:
        return "normal"
    flags = [name for bit, name in STATUS_BITS.items() if code & bit]
    return ",".join(flags) if flags else f"unknown(0x{code:02x})"


def query_status(address: str, port: int, timeout: float = 2.0) -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect((address, port))
        s.sendall(b"\x1b!?")
        data = s.recv(1)
    finally:
        s.close()
    if not data:
        raise OSError("no response to status query")
    return data[0]


def send_and_verify(address: str, port: int, cmd: bytes, label_count: int, timeout: float = 2.0) -> None:
    """Send a print command and verify it printed cleanly.

    A status error (jam, out of paper, head opened, ...) or the printer being
    unreachable both need a physical fix -- raise immediately instead of
    blocking the whole print queue waiting for it to clear, so the caller can
    give up the label and report the failure (with reason) to MSS right away.

    Verifies with ESC!? only; the caller reads ESC!S once per worker round
    (verify_after_print).
    """
    _send_and_verify_once(address, port, cmd, label_count, timeout)


def _send_throttled(s: socket.socket, data: bytes, chunk_size: int = SEND_CHUNK_SIZE, delay: float = SEND_CHUNK_DELAY) -> None:
    """Send data in small chunks with a pause between them.

    A plain sendall() of the whole BITMAP payload lets the OS/NIC burst it out
    as fast as the link allows -- some TSC print servers can't keep up and
    corrupt/misalign the data partway through. Pacing the writes keeps the
    printer's receive buffer from being overrun.
    """
    for i in range(0, len(data), chunk_size):
        s.sendall(data[i:i + chunk_size])
        if delay and i + chunk_size < len(data):
            time.sleep(delay)


def _send_and_verify_once(address: str, port: int, cmd: bytes, label_count: int, timeout: float = 2.0) -> None:
    """Send a print command, then poll status on fresh connections until done.

    Raw TCP send succeeding does not mean the label actually printed (e.g. paper runs
    out mid-job) — polling ESC!? catches that instead of silently reporting success.
    The polls use their own short-lived connections (like query_status) rather than
    reusing the send socket: TSC firmware can close/reset that socket at any point
    once it starts printing, so treating that socket as long-lived for the poll
    loop made an ordinary mid-print disconnect look like a fatal error.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect((address, port))

        s.sendall(b"\x1b!?")
        pre_data = s.recv(1)
        if not pre_data:
            raise OSError("no response to pre-print status query")
        pre = pre_data[0]
        # A paused printer accepts the job into its buffer and the post-print poll sees
        # no error bit, so the label was confirmed as printed while nothing came out
        # (it prints later, on resume -- often after the operator already reprinted).
        if pre & (STATUS_ERROR_MASK | STATUS_PAUSE):
            raise PrinterStatusError(pre, "pre_print")

        _send_throttled(s, cmd)
    finally:
        s.close()

    code = 0x20  # assume still printing until polled otherwise
    answered = False
    deadline = time.monotonic() + 2.0 + 1.5 * label_count
    while time.monotonic() < deadline:
        time.sleep(0.25)
        try:
            code = query_status(address, port, timeout=timeout)
        except OSError:
            # Refused / no reply / reset are all normal while the head is
            # actively printing -- keep polling until the outer deadline
            # instead of treating an ordinary mid-print disconnect as fatal.
            continue
        answered = True
        # Pause reports 0x10 without the printing bit, so a mid-job pause used to end
        # the poll and confirm silently. Keep polling: the operator may resume in time.
        if not (code & (0x20 | STATUS_PAUSE)):
            break
    if not answered:
        # No poll answered at all: the TC300 hang (network stack dead) starts like
        # this right after a BITMAP. One last query with the full timeout, then the
        # label counts as not printed (note unreachable) instead of confirmed.
        code = query_status(address, port, timeout=timeout)
    if code & STATUS_ERROR_MASK:
        raise PrinterStatusError(code, "post_print")
    if code & 0x20:
        logger.warning("TSC status poll timed out while still printing (label_count=%d)", label_count)
    elif code & STATUS_PAUSE:
        # Not a failure: the job is already in the printer buffer and prints on resume.
        # Reporting status 2 here would get it reprinted -- a duplicate label.
        logger.warning("TSC printer paused after job sent; label confirmed, prints on resume")


# ESC!S status byte #2 (warning) bits, firmware A2.08 EZD+ only.
WARNING_BITS = {
    0x01: "paper_low",
    0x02: "ribbon_low",
}


def warning_flags(byte2: int) -> list[str]:
    return [name for bit, name in WARNING_BITS.items() if byte2 & bit]


# ESC!S byte #4 (error) bits as ESC!? bits: A paper empty, B paper jam,
# D ribbon empty, H ribbon jam, ` (0x60) print head open.
EXT_ERROR4_BITS = {0x01: 0x04, 0x02: 0x02, 0x04: 0x08, 0x08: 0x08, 0x20: 0x01}
EXT_MESSAGE_ERROR = 0x45  # byte #1 "E": printer error
ESC_S_TIMEOUT = 0.5
ESC_S_RETRY_DELAY = 0.3  # pause before verify_after_print asks an unanswered ESC!S again
# verify_after_print's second ESC!S waits as long as ESC!?: a printer still busy
# right after the last label must not fail (and reprint) a whole printed round.
ESC_S_RETRY_TIMEOUT = 2.0

# TSC capability memory: queries that never answered aren't retried on every
# probe (each costs a socket timeout while holding device_lock). A query is
# given up only after UNSUPPORTED_AFTER misses in a row while ESC!? answers:
# tsc_03 once missed MODEL right after a print / service switch. Shared by the
# status probes (status.py) and the post-print ESC!S check: one missed ESC!S
# reply after a print used to switch that check off until restart.
UNSUPPORTED_AFTER = 3
_unsupported: set[str] = set()
_misses: dict[str, int] = {}

# Last valid ESC!S reply (4 status bytes) and the monotonic time of the last
# ESC!S attempt, from the print path or a status probe. The status probe
# reuses the reading instead of asking again (status.ESC_S_*_INTERVAL).
_ext_last: bytes | None = None
_ext_tried_at: float | None = None
_ext_read_at: float | None = None  # monotonic time of the last valid ESC!S reply


class ExtendedStatusUnsupported(OSError):
    """The printer answered ESC!S with nothing valid (firmware before V6.29 EZ)."""


def unsupported(name: str) -> bool:
    """`name` was given up (UNSUPPORTED_AFTER misses in a row); don't ask again until restart."""
    return name in _unsupported


def mark_miss(address: str, port: int, name: str, what: str, timeout: float = ESC_S_TIMEOUT) -> None:
    """Count a miss of `name`; stop asking after UNSUPPORTED_AFTER in a row.

    A miss counts only if the printer still answers ESC!?: a hanging printer
    stops answering everything, and remembering that as "unsupported" would
    drop the query for good once it recovers.
    """
    try:
        query_status(address, port, timeout=timeout)
    except OSError:
        logger.debug("TSC %s query unanswered and ESC!? too; not counted", name)
        return
    _misses[name] = _misses.get(name, 0) + 1
    if _misses[name] < UNSUPPORTED_AFTER:
        logger.debug("TSC printer didn't answer %s (%d/%d)", what, _misses[name], UNSUPPORTED_AFTER)
        return
    logger.info("TSC printer doesn't answer %s, not asking again", what)
    _unsupported.add(name)


def mark_answered(name: str) -> None:
    _misses.pop(name, None)


def _miss_esc_s(address: str, port: int, e: OSError, timeout: float) -> None:
    # Only firmware without ESC!S is given up: a printer that gave a valid reply
    # and then misses is busy / slow, and giving up would switch the ribbon
    # check off until restart.
    if _ext_last is not None:
        logger.info("TSC ESC!S missed (%s), answered before: not counted", e)
        return
    mark_miss(address, port, "esc_s", f"ESC!S ({e}), errors from ESC!? only, no paper/ribbon low warnings", timeout)


def _read_ext(address: str, port: int, timeout: float, count_miss: bool = True) -> bytes:
    """ESC!S with the bookkeeping of read_extended; raises OSError when unanswered.

    Any failure (invalid reply, socket error) counts as a miss (mark_miss, only
    while ESC!? answers), so repeated failures end in "unsupported" instead of
    an ESC!S on every probe. A valid reply is kept for last_extended().
    """
    global _ext_last, _ext_tried_at, _ext_read_at
    _ext_tried_at = time.monotonic()
    try:
        ext = query_extended_status(address, port, timeout=timeout)
    except OSError as e:
        logger.info("TSC ESC!S due but unanswered: %s", e)
        if count_miss:
            _miss_esc_s(address, port, e, timeout)
        raise
    mark_answered("esc_s")
    _ext_last = ext
    _ext_read_at = time.monotonic()
    return ext


def read_extended(address: str, port: int, timeout: float = ESC_S_TIMEOUT) -> bytes | None:
    """ESC!S status bytes, or None when unknown (given up, no / invalid reply, socket error).

    Caller holds device_lock.
    """
    if unsupported("esc_s"):
        return None
    try:
        return _read_ext(address, port, timeout)
    except OSError:
        return None


def _fail_unless_esc_q_error(ext: bytes, address: str, port: int) -> None:
    """An ESC!S error fails the round unless ESC!? shows the same error bits.

    Every label of the round passed its ESC!? check, so an error ESC!? also
    shows (paper out right after the last label) came after them: the labels
    stay confirmed and the status snapshot reports the error. Only an error
    ESC!? can't see (TC300 without ribbon: ESC!? 0x00, ESC!S "E@@@") means
    nothing of the round printed -- also when ESC!? shows another error (head
    opened after the round). ESC!? unanswered -> the round fails as
    unreachable (OSError), not as the ESC!S error: that may be a cached reading.

    An "E" without a cause (TC300 fw 2.13) is covered by any ESC!? error: what
    the TC300 sends in ESC!S for paper out / head open was never captured, and
    if it is the same cause-less "E@@@" as for the missing ribbon, paper out
    right after the last label would fail a printed round (reprint). The cost:
    a missing ribbon together with another ESC!? error right after the round
    is confirmed (and the TC300 reported a missing ribbon only once anyway).
    """
    code = extended_error_code(ext)
    try:
        esc_q = query_status(address, port)
    except OSError as e:
        raise OSError(f"no ESC!? reply to cross-check ESC!S error {describe_status(code)}: {e}") from e
    covered = esc_q & STATUS_ERROR_MASK if _causeless(ext) else not code & ~esc_q & STATUS_ERROR_MASK
    if covered:
        logger.warning("ESC!S error %s also on ESC!? (0x%02x): it came after the round's labels, they stay confirmed",
                       describe_status(code), esc_q)
        return
    raise PrinterStatusError(code, "post_print")


def verify_after_print(address: str, port: int) -> None:
    """Post-print ESC!S check, once per worker round; raises when the round must fail.

    TC300 (fw 2.13) with the ribbon missing: ESC!? stays 0x00 while the
    printer is in error and prints nothing; only ESC!S reports it.
    An ESC!S error fails the round only when ESC!? shows none
    (_fail_unless_esc_q_error).
    An unanswered ESC!S is asked once more (ESC_S_RETRY_TIMEOUT); still unanswered, the round fails
    if the last known reading shows an error (PrinterStatusError) or the
    printer didn't answer at all (OSError -> unreachable). An empty / invalid
    reply passes only from a printer that never gave a valid ESC!S reply in
    this process (firmware without ESC!S, given up after UNSUPPORTED_AFTER
    misses); from one that did, it counts as no answer. Caller holds device_lock.
    """
    if unsupported("esc_s"):
        return
    error: OSError | None = None
    for attempt in range(2):
        if attempt:
            time.sleep(ESC_S_RETRY_DELAY)
        try:
            ext = _read_ext(address, port, ESC_S_RETRY_TIMEOUT if attempt else ESC_S_TIMEOUT, count_miss=False)
        except OSError as e:
            error = e
            continue
        if extended_error_code(ext) & STATUS_ERROR_MASK:
            _fail_unless_esc_q_error(ext, address, port)
        return
    # One miss per round, however many attempts: two back-to-back misses used
    # to give ESC!S up after one silent round and one more miss. A give-up here
    # still lets the known-error / unreachable checks below decide this round.
    _miss_esc_s(address, port, error, ESC_S_TIMEOUT)
    known = extended_error_code(_ext_last) if _ext_last is not None else 0
    if known & STATUS_ERROR_MASK:
        _fail_unless_esc_q_error(_ext_last, address, port)
        return
    # query_extended_status turns a silent printer (read timeout) into
    # ExtendedStatusUnsupported too; a printer that answered ESC!S before has it.
    if not isinstance(error, ExtendedStatusUnsupported) or _ext_last is not None:
        raise OSError(f"no ESC!S reply after print: {error}")


def last_extended() -> tuple[bytes | None, float | None]:
    """(last valid ESC!S status bytes, monotonic time of the last ESC!S attempt); None = never."""
    return _ext_last, _ext_tried_at


def extended_read_at() -> float | None:
    """Monotonic time of the last valid ESC!S reply (print path or probe); None = never."""
    return _ext_read_at


def extended_error_code(ext: bytes) -> int:
    """Errors of the 4 ESC!S status bytes as an ESC!? code (0 = no error).

    Byte #3 errors (head / motor overheat, head error, cutter jam, memory) and
    an "E" message without a cause (TC300 fw 2.13 with the ribbon missing)
    map to other_error (0x80).
    """
    message, _warning, error3, error4 = ext
    code = 0
    for bit, status_bit in EXT_ERROR4_BITS.items():
        if error4 & bit:
            code |= status_bit
    if error3 & 0x3F:
        code |= 0x80
    if message == EXT_MESSAGE_ERROR and not code:
        code |= 0x80
    return code


def _causeless(ext: bytes) -> bool:
    """ESC!S "E" message with no error cause in bytes #3 / #4 (TC300 fw 2.13 "E@@@")."""
    message, _warning, error3, error4 = ext
    return message == EXT_MESSAGE_ERROR and not error3 & 0x3F and not any(error4 & bit for bit in EXT_ERROR4_BITS)


def _read_line(s: socket.socket, terminators: bytes = b"\r\n", limit: int = 256) -> bytes:
    """Read until a terminator byte, EOF, timeout or `limit` bytes; return what arrived."""
    buf = b""
    try:
        while len(buf) < limit:
            chunk = s.recv(1)
            if not chunk or chunk in terminators:
                break
            buf += chunk
    except socket.timeout:
        pass
    return buf


def _query(address: str, port: int, cmd: bytes, timeout: float, reader) -> bytes:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect((address, port))
        s.sendall(cmd)
        return reader(s)
    finally:
        s.close()


def query_extended_status(address: str, port: int, timeout: float = 2.0) -> bytes:
    """ESC!S: returns the 4 status bytes (message, warning, error, error).

    Reply is <STX>[4 bytes]<ETX><CR><LF>. Raises OSError when the firmware doesn't
    answer (ESC!S needs V6.29 EZ+).
    """
    def reader(s):
        data = b""
        try:
            while len(data) < 8:
                chunk = s.recv(8 - len(data))
                if not chunk:
                    break
                data += chunk
        except socket.timeout:
            pass
        return data

    data = _query(address, port, b"\x1b!S", timeout, reader)
    start = data.find(b"\x02")
    if start < 0 or len(data) < start + 6 or data[start + 5] != 0x03:
        raise ExtendedStatusUnsupported(f"invalid ESC!S reply {data!r}")
    return data[start + 1:start + 5]


def restart(address: str, port: int, timeout: float = 2.0) -> None:
    """ESC!C: restart the printer without running AUTO.BAS (V5.23 EZ+).

    Never ESC!R -- it deletes files downloaded to printer memory.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect((address, port))
        s.sendall(b"\x1b!C")
    finally:
        s.close()


def query_setting(address: str, port: int, app: str, sec: str, key: str, timeout: float = 2.0) -> str | None:
    """OUT GETSETTING$(app, sec, key): GETSETTING$ only returns data when wrapped in OUT.

    Returns None when the printer sends nothing back (unsupported key / old firmware).
    """
    cmd = f'OUT "";GETSETTING$("{app}","{sec}","{key}")\r\n'.encode()
    value = _query(address, port, cmd, timeout, _read_line).decode(errors="replace").strip()
    return value or None


def query_mileage(address: str, port: int, timeout: float = 2.0) -> int | None:
    """~!@: integer part of the printer's lifetime mileage, terminated by 0x0D."""
    value = _query(address, port, b"~!@", timeout, _read_line).decode(errors="replace").strip()
    try:
        return int(float(value))
    except ValueError:
        return None


def _check_bitmap_size(bitmap: bytes, width: int, height: int) -> None:
    # BITMAP has no terminator: the printer reads exactly width_bytes*height bytes as
    # image data. A downloaded image of a different size than the message claims would
    # leave the printer swallowing PRINT and the next job as pixels (too short) or
    # parsing leftover pixels as commands (too long).
    expected = bitmap_byte_count(width, height)
    if len(bitmap) != expected:
        raise BitmapSizeError(
            f"Image does not match label size {width}x{height} px "
            f"(bitmap {len(bitmap)} B, expected {expected} B)"
        )


def print_batch(address: str, port: int, msg_rx: dict, tsc_bitmap: bytes, count: int, on_printed=None) -> None:
    cmd_prefix = select_print_command(msg_rx)
    if not cmd_prefix:
        raise UnsupportedSizeError(msg_rx.get('width'), msg_rx.get('height'), "TSC")
    _check_bitmap_size(tsc_bitmap, int(msg_rx['width']), int(msg_rx['height']))
    # One PRINT 1,1 job per label (own status verification) instead of a single
    # PRINT 1,count job, so a jam partway through leaves earlier labels confirmed
    # instead of failing the whole batch -- same reasoning as brother.print_labels.
    cmd = cmd_prefix.encode() + tsc_bitmap + b"\r\nPRINT 1,1\r\n"
    # ESC!S is not read here: the worker reads it once per round, after all
    # its batches (verify_after_print). The TC300 hung when it got ESC!S every
    # 10 s; one ESC!S per batch still meant one per distinct label.
    for i in range(count):
        send_and_verify(address, port, cmd, label_count=1)
        if on_printed:
            on_printed(i)


def print_multi_column(address: str, port: int, images: list, bitmaps: list, mc_cfg: dict) -> None:
    label_w, label_h = images[0].size
    w_bytes = (label_w + 7) // 8
    # Every column uses the first image's BITMAP header; a differently sized image
    # would desync the printer's parser (see _check_bitmap_size).
    for img, bmp in zip(images, bitmaps):
        if img.size != (label_w, label_h):
            raise BitmapSizeError(f"Multi-column images differ in size: {img.size} vs {(label_w, label_h)}")
        _check_bitmap_size(bmp, label_w, label_h)
    pitch = label_w + mc_cfg['gap_px']

    # One BITMAP command per label, each at its own physical x offset — no
    # Python-side canvas compositing, so no dependency on gap_px matching
    # the real print pitch (only tspl_x/pitch need to match the tape).
    bitmap_cmds = [
        f"BITMAP {mc_cfg['tspl_x'] + i * pitch},{mc_cfg['tspl_y']},{w_bytes},{label_h},0,".encode()
        + bmp
        for i, bmp in enumerate(bitmaps)
    ]
    tspl_prefix = (
        f"DENSITY 13\r\nSPEED 1\r\n"
        f"SIZE {mc_cfg['tspl_size']}\r\n"
        f"GAP {mc_cfg['tspl_gap']}\r\n"
        f"CLS\r\n"
    ).encode()
    cmd = tspl_prefix + b"\r\n".join(bitmap_cmds) + b"\r\nPRINT 1,1\r\n"

    send_and_verify(address, port, cmd, label_count=len(bitmaps))
