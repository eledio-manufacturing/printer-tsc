# printer-tsc — Service Documentation

## For non-programmers: how this all works

Think of it as a mail courier sitting next to the printer, waiting for envelopes.

1. **Where the print command comes from.** Somewhere in ERP or MSS, a
   user clicks "print label". That system sends a message onto a queue
   (MQTT — like a Slack channel, but for programs instead of people).
   The message doesn't contain the label image itself, just an address
   to download it from, and its size in pixels.
2. **Our program (`printer-tsc`) listens on that channel.** It runs
   continuously on a small computer next to the printer (typically a
   Raspberry Pi). As soon as a message arrives, it picks it up.
3. **It downloads the label image.** Either from ERP or from MSS,
   depending on where the job came from. If the exact same label was
   requested recently (within the last 5 seconds), the image isn't
   downloaded again — the previous copy is reused, saving time and
   server load.
4. **It converts the image into printer language.** A color/grayscale
   image is turned into pure black-and-white (the printer can't do
   shades of gray) and packed into the format the printer expects.
5. **It waits briefly and groups orders together.** If several copies
   of the same label arrive back to back (e.g. 5 copies), the program
   waits about 2 seconds, collects them, and sends them to the printer
   as one batch instead of printing each separately and scrambling the
   order. For small labels on a multi-column roll (6 labels side by
   side on one strip of tape), it waits up to about 2 seconds to fill
   a row; if fewer labels arrive, it prints just those and leaves the
   remaining positions in the row blank.
6. **It sends the job to the printer and verifies it actually printed.**
   The program doesn't just trust that the data was sent — it asks the
   printer "do you have paper? are you jammed? out of ribbon?". If
   there's a problem, it doesn't keep retrying forever — it tries once,
   and if that fails, it gives up and reports the failure (see step 7).
   A physical problem (no paper, a jam) needs a person at the printer
   to fix it.
7. **It reports the outcome back to MSS.** Whether the label printed
   successfully or the print failed (out of paper, jammed, printer not
   responding), the program sends that result back to MSS so it shows
   up in the print history — including *why* it failed, not just "it
   failed".

Two printer types are supported — TSC (industrial, over network/cable)
and Brother QL (smaller, over USB or network). For each printer type
and each label size, the code has a hard-coded definition of exactly
what the print command should look like (tape size, gap between
labels, image offset) — this is tuned by hand based on real test
prints, not computed automatically.

A special **test mode** can show a preview of the label on screen
instead of actually printing — used during development so tape and
paper aren't wasted on every test.

## What this service does

`printer-tsc` is a small daemon that listens on an MQTT topic for print jobs, downloads
a label image from one of two internal systems, converts it to a printer-native bitmap,
and sends it to a physical label printer — either a TSC (TSPL-protocol, raw TCP socket)
or a Brother QL (USB or TCP, via `brother_ql_next`). After each label prints (or fails
to), it reports the outcome back to MSS via HTTP.

It runs as a single long-lived process, typically on a small machine (e.g. a Raspberry
Pi) physically near the printer.

```
MQTT broker --publish--> printer-tsc --HTTP GET--> ERP or MSS (image)
                              |
                              v
                     TSC (TCP/TSPL) or Brother QL (USB/TCP)
                              |
                              v
                     HTTP POST /api/confirmPrint --> MSS
```

## Entry point and startup (`main.py`)

On startup:

1. Takes an exclusive `fcntl.flock` on `config/.printer-tsc.lock` (`_acquire_instance_lock`). If another instance already holds it, logs an error and exits with code 1 — two instances on one config would both consume every MQTT message and print each label twice. The kernel releases the lock when the process dies, so a crash leaves nothing stale. If the lock file exists but isn't writable (created by another user), it is opened read-only and locked anyway — `flock` excludes on a read-only fd too. Only if the lock file can't be opened at all (unwritable config dir) or `flock` fails for another reason (e.g. `ENOLCK`) does it log a warning and continue.
2. Loads and validates `config/config.yaml` into a Pydantic `AppConfig` (`printer_service/config.py`). The path is resolved relative to the project directory (`config.CONFIG_PATH`), not the working directory. If loading/validation fails, the process logs an error and exits with code 1 (so systemd `Restart=on-failure` and monitoring notice it).
3. Stores that config in `printer_service/runtime.py`'s module-level `config` variable — a process-wide singleton read by every other module (avoids threading config through every function call).
4. Applies `logging.level` (default `INFO`) to all logging, console included — under systemd the console goes to journald on the same SD card — and optionally configures rotating file logging (`_configure_file_logging`).
5. For a Brother `usb://` printer, `brother.check_usb_access` logs right away if libusb is missing, the device isn't found, or its `/dev/bus/usb/…` node isn't readable/writable (missing udev rule or group). It only logs, never exits: the printer can be plugged in or the permission fixed later.
6. Starts the background **print worker** thread (`worker.print_worker`) — this is the thread that actually talks to the printer.
7. `main.start()`: creates the MQTT client, sets its Last Will on `<topic>/service` (`status.init`), wires up callbacks and connects over TLS with `connect_async` — before any printer I/O, so a slow printer never delays receiving jobs. `on_connect` subscribes to the configured topic and the command topic, publishes `serviceOnline: true` to `<topic>/service` and asks for a fresh status snapshot 1 s later (`mqtt.RECONNECT_STATUS_DELAY`; see "Status snapshot"). SIGTERM / SIGINT publish `serviceOnline: false` and disconnect cleanly (`_make_shutdown_handler`). The signal handler only sets an event; a shutdown thread publishes and disconnects, because the handler runs on the main thread (the paho loop), which may hold `status._lock` or a paho lock at that moment. The shutdown thread first stops the print job intake (`worker.stop_intake()`: new print messages are refused and lost, like jobs published while the service is down) and waits up to `SHUTDOWN_PRINT_WAIT` (30 s) until `worker.idle()`: jobs already received are printed, counted and confirmed, so no BITMAP is cut mid-stream and no printed label stays unconfirmed. Jobs still pending after that are lost. (Holding `device_lock` instead blocked the worker's post-print check, and the printed label was never confirmed.) During a broker outage paho's reconnect overrides `disconnect()` and `loop_forever()` keeps running, so the thread calls `disconnect()` again every 0.5 s and exits the process (`os._exit(0)`) after `SHUTDOWN_GRACE` (5 s). A second signal exits at once.
8. Then starts the **status thread** (`status.poll_health`): probes the printer every heartbeat interval (TSC `health_poll_interval`, Brother fixed 60 s) and publishes the retained status snapshot (see "Status snapshot" below).
9. If `TEST_MODE=1` env var is set, opens a Tk preview window instead of driving a real printer (see Test mode below). Otherwise runs `client.loop_forever(retry_first_connection=True)` — a broker that isn't reachable yet at boot is retried with the reconnect backoff instead of crashing. The process's main loop is just the MQTT client loop; everything else happens in background threads and MQTT callback invocations.

Auto-reconnect to the MQTT broker is handled by `paho-mqtt`'s `reconnect_delay_set(1, 30)`. Thanks to `connect_async` + `retry_first_connection=True` this backoff also covers the **first** connection, so a broker or network that isn't up yet at boot is retried instead of crashing the process (plain `connect()` raises synchronously).

## Configuration (`printer_service/config.py`, `config/config.yaml`)

`config.yaml` is gitignored (per-deployment secrets); `config/config.example.yaml` is the checked-in template. Validated with Pydantic at startup — any missing/malformed field fails fast with a logged error.

Top-level sections:

- **`mqtt`**: broker hostname, port (TLS, typically 8883), topic to subscribe to, and basic-auth-style username/password.
- **`erp`**: hostname + auth for the ERP system — used when image `url` is relative.
- **`mss`**: hostname + auth for MSS — used when image `url` is an absolute `https://` URL, and always used for the `POST /api/confirmPrint` callback.
- **`printer`**: a discriminated union on `type`:
  - `type: tsc` — `address`, `port` (raw TCP/TSPL), `health_poll_interval` (seconds between status probes / snapshot heartbeats; `None`/`0` disables the periodic probe — the snapshot is then only published at startup, on connect, after prints and on commands).
  - `type: brother_ql` — `identifier` (a `usb://VID:PID` or `tcp://host:port` string understood by `brother_ql_next`), `model` (e.g. `QL-500`; validated at startup against `brother_ql`'s model list, so a typo fails config loading instead of the first print).
- **`logging`** (optional): `path` (file or directory — a directory gets `printer-tsc.log` appended), `level` (default `INFO`, case-insensitive, validated at startup; applies to console too), `max_bytes` (default 10 MB)/`backup_count` for log rotation. Omit for console-only logging.

## The print flow, end to end

### 1. MQTT message arrives (`printer_service/mqtt.py::message_handle`)

Expected JSON payload:

```json
{ "url": "...", "width": 106, "height": 106, "printHistoryId": 123 }
```

- `url`: either a relative path (fetched from ERP) or an absolute `https://` URL (fetched from MSS).
- `width` / `height`: the label's pixel dimensions — this is the key used everywhere downstream to decide which physical label size / TSPL command / Brother label size to use. These are **not** arbitrary; they must exactly match one of the hard-coded pixel-size tables in `printers/tsc.py` or `printers/brother.py`, or the print will fail with "no command for this size."
- `printHistoryId`: only meaningful (and only kept) when `url` starts with `https://` — it's the MSS print-history row this job should confirm/fail against. Jobs whose image comes from ERP have no MSS row to confirm, so `print_id` is `None` for those and no confirm POST is ever sent for them.

`message_handle` never lets an exception escape: paho re-raises callback exceptions by default, which would end `loop_forever()` and the process, so a malformed message (bad JSON, missing `url`, non-numeric `width`) is logged with its payload and dropped. Messages with the MQTT `retain` flag set are ignored — the broker replays a retained message on every (re)subscribe, so printing it would reprint the same label after every reconnect; live jobs always arrive with `retain=0`.

### 2. Image cache lookup (`printer_service/cache.py`)

Before fetching, `message_handle` checks an in-process cache keyed on `(url, width, height)`. This exists because the **same physical label is frequently requested more than once in a short window** (e.g. user reprints, retries, multiple copies) — the cache avoids re-downloading and re-converting the image each time.

- TTL is currently **5 seconds** (`cache.CACHE_TTL`) — a cache hit inside that window skips the HTTP fetch and the PCX/bitmap conversion entirely, going straight to the print queue.
- Cache is a plain in-memory dict guarded by a `threading.Lock` — lost on process restart, not shared across processes, not size-bounded. Every `cache_set` sweeps out entries older than the TTL, so with a 5 s TTL only a handful of entries exist at any time (before, expired entries were never removed and each unique URL stayed in memory for the life of the process).
- A cache miss fetches + converts the image (`imaging.fetch_image`), stores the result, and only *then* enqueues the job. If the fetch fails, a `confirmPrint?status=2&note=image_fetch_failed` is POSTed immediately (if there's a `print_id`) and the message is dropped — it never reaches the print queue.

### 3. Image fetch and conversion (`printer_service/imaging.py`)

`fetch_image(url)`:
- Picks ERP vs MSS auth based on whether `url` starts with `https://`. MSS credentials are only sent when the URL has the same scheme/host/port as `mss.hostname`; any other `https://` host is fetched without auth, since the URL comes from the MQTT message and must not be able to collect credentials.
- Uses `HTTP_TIMEOUT` (connect 5 s, read 30 s) and `raise_for_status()`: the fetch runs inside the MQTT callback, so a hung ERP/MSS would otherwise block the network loop indefinitely, and an HTML error page would otherwise surface only as Pillow's opaque "cannot identify image file".
- Downloads the raw bytes, writes to a tempfile (Pillow needs a real file/path for some format detection), opens with Pillow, converts to `L` (8-bit grayscale) mode, then deletes the tempfile.
- Converts to a 1-bit TSC bitmap via `to_bitmap_bytes`: convert to Pillow mode `'1'` (no dithering — labels are print/no-print, not photographic) and round-trip through a **PCX** file. The PCX round-trip isn't cosmetic — TSC's `BITMAP` command expects packed 1-bit-per-pixel row data, and going through PCX is the mechanism used to get Pillow's `'1'`-mode array into that exact packed byte layout via `.tobytes()`.
- Returns `(label_img: Image in 'L' mode, tsc_bitmap: bytes)` — both are cached and carried through the pipeline; Brother printing uses the grayscale image, TSC printing uses the pre-packed bitmap bytes.

Two more helpers used only for **multi-column** TSC printing (small labels ganged side-by-side on one tape run):
- `inset_margin(img, margin_px)`: shrinks the label content onto a white canvas of the same size, leaving a blank margin — absorbs a few dots of column-to-column physical misalignment so content doesn't bleed past the die-cut cell into the printed gap.
- `compose_columns(images, gap_px)`: composites several label images side by side with a gap between them, padding total width to a byte boundary. (In practice `worker._print_multi_column` currently prints each column as a separate `BITMAP` command at its own offset rather than using this composite — `compose_columns` is retained for the `TEST_MODE` preview path, which needs a single flattened image to save/show; for a partial row the preview is padded with white cells so it shows the full physical row.)

### 4. The print worker and batching (`printer_service/worker.py`)

All print jobs pass through a single `queue.Queue` (`worker.print_queue`) consumed by exactly one background thread (`print_worker`). Batching exists to solve two distinct problems:

**a) Ordinary batching (`BATCH_WINDOW = 2` seconds).** After pulling a job off the queue, the worker waits up to 2 seconds accumulating more jobs, **grouped by `(url, width, height)`**. If jobs for several different labels arrive interleaved (e.g. two copies each of labels A and B, arriving A,B,A,B), they're grouped so all of A's copies print together and all of B's print together — rather than requeuing a mismatched job to the tail of the queue, which used to cause exactly the interleaved A,B,A,B print order (see git history: `963299f fix(worker): group-by-key batching instead of requeue-to-tail`). Each group is handed to `_print_batch`. A job of a multi-column size arriving inside this window is not grouped (it has no single-label TSPL command and used to fail in `_print_batch`): the window closes and that job starts the next iteration as a multi-column row.

**b) Multi-column batching.** Some label sizes are configured in `tsc.MULTI_COLUMN_SIZES` as belonging to a physical multi-up tape layout (currently only `(106, 106)` pixels → a 6-column tape). For those (TSC configs only — a Brother config always takes the ordinary path), the worker instead waits up to `tsc.MULTI_COLUMN_WINDOW` (2s) trying to collect up to `n_cols` jobs of that same size and hands whatever arrived (1 to `n_cols` jobs) as-is to `_print_multi_column`, which builds one `BITMAP` command per label at its column's x-offset in a single TSPL print job (not a Python-side composited image — this keeps the gap/pitch used for confirming print math decoupled from the true physical tape pitch baked into `tspl_x`/pitch). A partial row is **not** padded: only the received labels get a `BITMAP`, in columns 0..k-1, and the remaining columns stay blank because `CLS` clears the buffer first (earlier versions repeated the last label to fill the row, printing unwanted duplicates). The whole row of stickers is still fed, so the unused ones are left blank on the tape. A job of a different size that ends the row early is held and processed first on the next iteration, not put back at the tail of the queue.

`_print_batch` (non-multi-column path):
- **TEST_MODE**: shows the image in a Tk window, confirms all `print_id`s with status 1, returns — no real printer touched.
- **Brother QL**: calls `brother.print_labels`, one physical print job per label in the batch (not a single multi-image raster job — a prior single-stream approach jammed reliably on the trailing cut). Each label that finishes is reported through an `on_printed(i)` callback, so a jam partway through a batch of N leaves the already-printed labels confirmed instead of all-or-nothing.
- **TSC**: same shape via `tsc.print_batch` — one `PRINT 1,1` TSPL job per label, each verified with `ESC!?` only.
- **One `ESC!S` per worker round** (TSC, `worker._finish_round`): a round is everything one iteration of `print_worker` prints — all batches of one batching window, or one multi-column row. After all of them, `tsc.verify_after_print` reads `ESC!S` once (section 5). It decides only errors `ESC!?` can't see:
  - If `ESC!?` already reported an error in the round (`PrinterStatusError` with error bits, e.g. paper out at copy k), no `ESC!S` is sent and the per-label results stand: copies 1..k-1 stay confirmed. A `pause` before a label is no error here: the round's `ESC!S` is still read.
  - If `ESC!S` reports an error whose bits `ESC!?` (queried once more) also shows, it came after the round's last `ESC!?`-verified label: nothing fails, the status snapshot reports it.
  - Any other `ESC!S` error — `ESC!?` at no error (TC300 without ribbon: `0x00` / `E@@@`) or at a different error (head opened after the round while `ESC!S` says `E@@@`) — or no answer makes **every job of the round that printed fail** (none counted, all confirmed with status 2): no label of the round is known to have printed, and a ribbon running out mid-round can get already printed labels reprinted. One `ESC!S` per batch was still one per distinct label (43 serial labels = 43 `ESC!S` within a minute).
- Then, per batch and **outside `device_lock`**: the printed labels are counted (one `consumables.add_printed` / state file write per batch) and confirmed with status 1 (`print_ids[:printed]`); on an exception the rest (`print_ids[printed:]`) get status 2 and a normalized reason key as `note` (`worker.failure_note`, see section 7). An unexpected exception in one batch (or a failing `on_done` callback) fails that batch only; the round's other batches still print and are confirmed. `confirmPrint` (up to 20 s per id) and the `fsync` no longer block status probes or a restart while holding the printer. A failing counter update is logged and never fails a printed label (`worker._count_printed`).
- Service-made jobs (`test_print`) carry a `worker.JobClaim`: the worker `start()`s it before printing and skips the job if the command already `cancel()`led it after its timeout.
- `print_queue.task_done()` is called once a job is fully processed (printed, counted, confirmed). `mqtt._handle_message` receives each job (image fetch, up to 35 s, then `put()`) inside `worker.intake()`. `worker.idle()` is true only when no job is being received, queued or printing; `worker.close_intake()` stops intake while idle (a job arriving then waits) and `open_intake()` reopens it (service `restart`).

`_print_multi_column` confirms all (deduplicated) `print_id`s in the row together — it's a single physical print job, so there's no meaningful partial-success point.

### 5. TSC printer protocol details (`printer_service/printers/tsc.py`)

**Label size table.** `select_print_command(data)` looks up the exact `(width, height)` pixel pair in `TSC_LABEL_SIZES` (TSPL `SIZE`, `GAP`, BITMAP x, y) and builds the command prefix (`DENSITY`/`SPEED`/`SIZE`/`GAP`/`CLS`/`BITMAP ...`); BITMAP width in bytes (`ceil(width/8)`) and height come from the pixel size. There is no fallback or generic path — an unrecognized `(width, height)` returns `None`, and `print_batch` raises `UnsupportedSizeError` (confirmed with note `unsupported_size:WxH`). A bitmap whose byte count doesn't match the declared size raises `BitmapSizeError` (note `image_size_mismatch`) before anything is sent. **Adding a new label size means adding an entry to `TSC_LABEL_SIZES`** (see `CLAUDE.md`'s "Adding a new TSC label size" section; TSPL parameter reference is `doc/TSPL_TSPL2_Programming.pdf`).

**Send throttling (`_send_throttled`, `SEND_CHUNK_SIZE=512`, `SEND_CHUNK_DELAY=0.05s`).** Sending the whole BITMAP payload in one `sendall()` was found (via repeated identical test prints) to intermittently corrupt/shift the printed image — content-independent, and only observed after moving from a switched Ethernet link to a direct Pi↔printer link. Working theory: a switch's store-and-forward behavior was incidentally pacing the data; without it, the host can burst faster than the printer's receive pipeline drains, corrupting data somewhere below the TCP layer (invisible to Ethernet error counters). Sending in small paced chunks emulates that pacing in software.

**Status verification (`send_and_verify` / `_send_and_verify_once`).** A successful TCP send does not mean the label printed — paper can run out mid-job, etc. So the flow is:
1. Open a connection, send `ESC ! ?` (`\x1b!?`), read one status byte. If it already reports an error condition (bit mask `STATUS_ERROR_MASK`), raise `PrinterStatusError` immediately — no point queuing a command against a printer that's already broken. The pause bit (`STATUS_PAUSE`, `0x10`) is refused too: a paused printer buffers the job, the post-print poll sees no error, and the label would be confirmed as printed while nothing came out.

   Before that, `print_batch` / `print_multi_column` check that the bitmap is exactly `ceil(width/8) * height` bytes for the label size (`_check_bitmap_size`). `BITMAP` has no terminator, so an image of a different size than the message claims would make the printer swallow `PRINT` and the next job as pixel data (too short) or parse leftover pixels as commands (too long). Such a job fails with a `ValueError` and never reaches the printer.
2. Send the actual print command (throttled).
3. Close that connection, then **poll status on fresh connections** every 0.25s until both the "printing" (`0x20`) and "pause" (`0x10`) bits clear, or a deadline (`2.0 + 1.5 * label_count` seconds) passes. Polls use new connections rather than the original socket because TSC firmware can close/reset the send socket at any point once printing starts — treating it as long-lived made an ordinary mid-print disconnect look like a fatal error. If no poll answered at all, one last `ESC!?` with the full timeout is sent; no answer → `OSError` (note `unreachable`). Before, such a label was confirmed as printed ("timed out while still printing"), and the TC300 hang starts exactly like this right after a BITMAP.
4. `ESC!S` is not read per label: the worker calls `tsc.verify_after_print` once per round (section 4). It ORs nothing into the per-label status; it raises `PrinterStatusError` (`post_print`) for an `ESC!S` error (`extended_error_code`: byte #4 A → `out_of_paper`, B → `paper_jam`, D / H → `out_of_ribbon`, `` ` `` → `head_opened`; byte #3 errors or a byte #1 "E" without a cause → `other_error`). The TC300 (fw 2.13) with the ribbon missing keeps `ESC!?` at `0x00`, prints nothing and blinks red; only `ESC!S` says `E@@@`, so without this the job was confirmed as printed and counted. An `ESC!S` error fails the round unless a fresh `ESC!?` shows the same error bits (see section 4); a cause-less "E" (`E@@@`) is covered by any `ESC!?` error, because the TC300's `ESC!S` for paper out / head open was never captured and paper out right after the last label must not fail (and reprint) a printed round (cost: a missing ribbon together with another `ESC!?` error right after the round is confirmed); no `ESC!?` answer to that cross-check fails it with `OSError` (`unreachable`), not with the `ESC!S` error (which may be a cached reading). The first `ESC!S` waits 0.5 s (`tsc.ESC_S_TIMEOUT`); an unanswered one is asked once more after 0.3 s with the full 2 s `ESC!?` timeout (`tsc.ESC_S_RETRY_TIMEOUT`, logged at INFO), so a printer still busy after the last label doesn't fail a printed round; the check counts one miss however many attempts. Still unanswered, the round fails if the last known reading shows an error (same `ESC!?` rule), or with `OSError` (`unreachable`) if the printer didn't answer. An empty / invalid reply passes only from a printer that never gave a valid `ESC!S` reply since the service started (firmware without `ESC!S`); a printer that did and now stays silent counts as not answering. If this round's miss gives `ESC!S` up, these checks still decide the round. Any failed `ESC!S` (invalid reply or socket error) counts as a miss of the shared capability memory (`tsc.mark_miss`): `ESC!S` is given up only after `tsc.UNSUPPORTED_AFTER` (3) misses in a row while `ESC!?` answers, and only by a printer that never gave a valid `ESC!S` reply since the service started (firmware without `ESC!S`); misses of one that did are not counted, so a busy printer never switches the ribbon check off. A valid reply is kept (`tsc.last_extended`) and reused by the status probe.
5. If the final status still carries an error bit, raise `PrinterStatusError` with `phase="post_print"`. If it timed out still showing "printing", log a warning but don't fail the job (ambiguous outcome, not a confirmed failure). If it timed out still paused, also log a warning and confirm the job: it is already in the printer buffer and prints on resume, so reporting a failure would get it reprinted as a duplicate.

Status byte bit meaning (`STATUS_BITS`): `head_opened`, `paper_jam`, `out_of_paper`, `out_of_ribbon`, `pause`, `printing`, `other_error` — combinable bitmask, e.g. `0x0B` = ribbon+jam+head. `pause`/`printing` alone are not failures.

**`PrinterStatusError`** carries the raw status byte and which phase (`pre_print`/`post_print`) it was detected in. `worker.failure_note` decodes it with `tsc.status_flags` into the comma-joined flag keys sent as the confirmPrint `note` (worst first, `tsc.FLAG_ORDER`). The MSS status stays `2`.

**Status queries for the snapshot** (used by `status.py`, see "Status snapshot"): `query_status` (`ESC!?`), `query_extended_status` (`ESC!S`, 4 status bytes; byte #2 gives `paper_low` / `ribbon_low`, firmware A2.08 EZD+ only), `query_setting` (`OUT "";GETSETTING$(app,sec,key)` — model, serial, firmware, `LABEL COUNTER`), `query_mileage` (`~!@`).

**Multi-column printing (`print_multi_column`)**: builds one `BITMAP` TSPL command per label, each at x-offset `tspl_x + i * pitch` (`pitch = label_w + gap_px`), concatenated into a single `SIZE`/`GAP`/`CLS`/multiple-`BITMAP`/`PRINT 1,1` command sent as one job — so the whole strip is one physical print, verified once via `send_and_verify` with `label_count` = number of labels actually sent, ≤ columns (affects the timeout deadline, not the pass/fail logic).

The one currently-configured multi-column size, `(106, 106)` px, is a 6-column tape (`ERT-AM009X009Z1`, 9mm sticker + 2.57mm gap) — the numeric constants in `MULTI_COLUMN_SIZES` (`gap_px=32`, `tspl_size`, `tspl_x=21`, `tspl_y=16`, `margin_px=7`) each carry an inline comment explaining a specific calibration mistake that produced that value (e.g. `tspl_y` was tuned up after QR-code top-edge clipping; `margin_px` absorbs physical column drift).

### 6. Brother QL printer details (`printer_service/printers/brother.py`)

- `BROTHER_LABEL_SIZES`: pixel-size table mapping `(width, height)` (checked in both orientations) to `brother_ql`'s label-size string + a `dpi_600` flag.
- `DPI_600_UPSCALE`: two known sizes get resized via Lanczos to a 2x pixel size before printing, to drive the printer at 600dpi instead of 300dpi for those specific label dimensions.
- USB device reset: for `usb://` identifiers, finds the device by the vendor and product ID from the identifier (`usb://0x04f9:0x2015` → `idVendor=0x04f9, idProduct=0x2015`; vendor only if no product is given) and calls `dev.reset()` before printing, then sleeps 1s for the device to re-enumerate (`reset_usb`, also used by the status query retry and the `restart` command).
- `ERROR_FLAGS` / `error_flags`: map `brother_ql` error strings to the normalized flag keys shared with TSC (`out_of_paper`, `replace_media`, `cutter_jam`, `head_opened`, `communication_error`, `busy`, `other_error`; "Printer turned off" means unreachable).
- `check_status`: queries printer status via `brother_ql`'s `status()` helper and raises `BrotherStatusError` only on an explicit error reported by the printer. Network (`tcp://`) identifiers don't support this status query in `brother_ql_next` (SNMP-only, unimplemented) so it's skipped for those. The query itself is known to be flaky over USB on this printer (`"Received no data"` even when printing right after works fine) — a failed *query* is only logged, never treated as a print-blocking failure; only an actual reported error byte aborts the job.
- `print_labels`: one independent raster job per label in the batch (own invalidate/initialize/cut cycle each) — a single multi-image raster stream was found to jam reliably on the trailing cut. Stops and raises as soon as one label's `send()` result reports `did_print: False` (as `BrotherStatusError` when the read-back printer state carries errors), so the worker's confirm logic only marks the labels that actually printed. Exception: `tcp://` identifiers. `brother_ql`'s network backend never reads a reply, so `did_print` is always `False` there; a completed write is treated as printed (logged as not verifiable) instead of failing every network label.

### 7. Confirming outcomes to MSS

Every successful or failed label eventually triggers `POST {mss.hostname}/api/confirmPrint?id={print_id}&status={1|2}[&note=...]`, using MSS basic auth. `status=1` = printed OK, `status=2` = failed (the only failure code). All confirms — from the worker and from a failed image fetch in `mqtt.py` — go through `worker.confirm_all`, which uses `CONFIRM_TIMEOUT` (connect 5 s, read 15 s) so a hung MSS cannot block the worker or the MQTT loop, and treats a non-2xx response as a failure (logged as an error, not as "sent"). A failed confirm is not retried. On failure `note` is a normalized reason key (`worker.failure_note`, spec `doc/MSS_PRINTER_VIEW_DATA.md` §7) that MSS translates and groups by; the raw exception text stays in the service log:

| `note` | Cause |
|---|---|
| `head_opened`, `paper_jam`, `out_of_paper`, `out_of_ribbon`, `pause`, `other_error` | TSC `PrinterStatusError` bits, several comma-joined worst first (a printer paused before the job is sent fails with `pause`) |
| `unreachable` | socket/USB `OSError`, no status reply, Brother "Printer turned off" |
| `image_fetch_failed` | image download / conversion failed (`mqtt.message_handle`) |
| `unsupported_size:WxH` | `UnsupportedSizeError`: no TSC command / Brother label for the pixel size |
| `image_size_mismatch` | `tsc.BitmapSizeError`: the downloaded image doesn't match the size the job declares |
| `out_of_paper`, `replace_media`, `cutter_jam`, `head_opened`, `communication_error`, `busy`, `other_error` | `BrotherStatusError`, mapped by `brother.error_flags` |
| `other_error` | any other exception |

A TSC that pauses *after* the job was sent is not a failure: the label is confirmed with status 1 (it prints on resume) and a warning is logged.

Jobs sourced from ERP (relative `url`, no `printHistoryId`) never get a confirm call — there's no MSS print-history row for them to update.

## Status snapshot (`printer_service/status.py`)

Implements spec `doc/MSS_PRINTER_VIEW_DATA.md` §5. MSS reads the printer state from a **retained** MQTT message on `<mqtt.topic>/status` (QoS 1), published on the existing broker connection:

- **When**: after every probe — at startup, every heartbeat (`health_poll_interval` for TSC, 60 s for Brother), right after each print batch (`status.request_refresh()` from the worker) and 1 s after every (re)connect. A requested probe (print batch, reconnect) waits up to `REFRESH_WAIT` (15 s) for a running print and is re-armed if the printer stays busy, instead of being dropped.
- **Nothing is published while disconnected** (`client.is_connected()` false): `/status`, `/service` and `/result` messages are skipped, not queued. paho would replay queued QoS 1 messages after the reconnect and leave an old snapshot retained. paho also replays messages that were in flight at the disconnect right after `on_connect` returns, so the post-connect snapshot is published from the status thread after `RECONNECT_STATUS_DELAY`, and it ends up as the retained one.
- **Service liveness** is a separate retained topic `<topic>/service` (QoS 1), so the status payload has no `serviceOnline`:
  - on every (re)connect: `{"topicName", "serviceOnline": true, "serviceVersion", "ts"}`;
  - on graceful shutdown (SIGTERM / SIGINT): `{"topicName", "serviceOnline": false, "ts"}`, then a clean disconnect;
  - as the MQTT Last Will (crash, network loss): `{"topicName", "serviceOnline": false}`.
  The broker fixes the will at CONNECT, so it can't carry a current snapshot. Keeping it off `/status` leaves the last real snapshot retained there, and MSS computes "Bez odezvy N min" from `status.ts`.
  The MQTT client id is fixed per topic (`status.client_id`, `printer-` + 15 hex of the topic's SHA-1): a new instance takes the previous connection over at CONNECT, so the broker publishes that connection's will before the new `true`. With a random id per start, a hung process (tsc_03, SD card failure, 2026-12-29) kept its connection until the keepalive ran out after the Pi's reboot, and its will (`false`, retained) landed over the new instance's `true`: MSS showed a running service as offline. The service also subscribes to its own `/service` (`status.on_service_message`) and answers a `serviceOnline: false` with `true` while it runs (not after its own graceful `false`). Two hosts on the same topic now take each other's connection over in a loop: misconfiguration, visible in the logs as constant reconnects.
- **Probe load** (TSC): the plain heartbeat sends only `ESC!?`, like `main`. A *detailed* probe — at startup, after a print batch, on reconnect, when the printer answers again after being unreachable, on `refresh_status` — may add `ESC!S`, and at most every `status.COUNTER_INTERVAL` (600 s) `LABEL COUNTER` / `~!@`. `ESC!S` is rate-limited (`status._esc_s_due`): on `refresh_status` unless the last read is under `ESC_S_FRESH_INTERVAL` (10 s) old; once more at the next probe after a due read failed (unless a valid reading, e.g. the post-print check's, came after the failure), then back to this schedule (a printer answering `ESC!?` in 0.5–2 s never counts a miss, so the miss counter alone didn't bound it); once when the `ESC!?` error bits change (an error appears, changes or clears); in a detailed probe only if the last `ESC!S` (status probe or print path) is `ESC_S_DETAIL_INTERVAL` (60 s) old; while in error (`ESC!?` or the last `ESC!S`) at most every `ESC_S_ERROR_INTERVAL` (300 s). Between reads the probe reuses the last `ESC!S` reading (`tsc.last_extended`), so an `ESC!S`-only error (TC300 without ribbon) stays in `flags` without asking every heartbeat; its clearing shows at the next `ESC!S` (after a print, on `refresh_status`, or within 5 min). Reason: `tsc_03` (TC300 fw 2.13) never hung on `main` (1.–6. 12.), but hung twice within days (network stack dead, link up, no ARP, power cycle needed) once every heartbeat sent `ESC!S` + `GETSETTING$` + `~!@`; both hangs started with these queries going unanswered, and `ESC!?` alone every 10 s ran 10 days. Before the rate limit, a printer in error got `ESC!?` + `ESC!S` on every heartbeat (every 10 s at `health_poll_interval: 10`). A query is given up only after `tsc.UNSUPPORTED_AFTER` (3) misses in a row, each counted only if `ESC!?` still answers right after it (`tsc.mark_miss`, shared with the post-print `ESC!S` check; `ESC!S` misses count only while it never gave a valid reply), so a hanging printer or one busy miss does not drop `ESC!S` / `~!@` / identity for good (tsc_03 once missed `MODEL` right after a service switch).
- **Probe**: TSC — `ESC!?` status byte → `statusCode` / `flags` (worst first, includes `pause` / `printing`), `ESC!S` → `warnings` and errors `ESC!?` misses merged into `flags` (same mapping as the post-print check; `statusCode` stays the raw `ESC!?` byte), `LABEL COUNTER` / `~!@` → `counters.labelsTotal` / `mileageM`; model / serial / firmware via `GETSETTING$` in detailed probes until each is read once; a miss keeps the last known value. Identity, counter and `ESC!S` queries use a 0.5 s timeout (`status.QUERY_TIMEOUT`; TC300 never answers `SERIAL`). A query the printer never answers (while `ESC!?` still does) is not retried until the service restarts. A due `ESC!S` that gets no valid answer keeps the last reading's errors and warnings, and that reading is skipped by roll-change detection (one garbled reply used to clear `out_of_ribbon` and record `ribbon_restored`). When `ESC!S` is given up, its errors drop out of `flags`; the first probe after that starts a new roll-change baseline instead of recording e.g. `ribbon_restored`. Brother — `brother.query_flags` over USB (reset + one retry on the flaky query), `errors[]` mapped to flag keys; "Printer turned off" or no device → `reachable: false`. Network Brother (`tcp://`): no status query exists there, so `reachable` is a TCP connect to the print port (default 9100, nothing sent) and `flags` stay `[]`. Model comes from config.
- **No interference with printing**: all printer I/O (worker prints, probes, commands) is serialized by `printers.device_lock`. The heartbeat probe never waits for the lock: if a print is in progress it republishes the last known state. `status.refresh()` returns whether a probe ran.
- `since` changes whenever `reachable` / `flags` / `warnings` change; status changes are logged, and so is a printer already unreachable at startup ("Printer unreachable").
- **Last known printer facts survive a restart**: `lastSeen`, `counters.labelsTotal` / `mileageM` and (TSC) `model` / `serial` / `firmware` are kept in `lastPrinter` of the state file. The first snapshot after startup carries them with `reachable: false`, so MSS can still show "Bez odezvy N min" when the printer is off; identity is queried again the first time the printer answers and replaces them. To spare the SD card, a reachable probe writes the file only when one of these facts other than `lastSeen` changed or the saved `lastSeen` is 10 min old (`consumables.LAST_SEEN_PERSIST_INTERVAL`); becoming unreachable writes the exact `lastSeen`. A saved `lastSeen` is therefore at most 10 min old (only after a crash or power loss while the printer was reachable).
- `counters.labelsPrinted` / `ribbonMm`, `lastMediaChange`, `lastMedia` come from `consumables.py` (below).

## Consumable counters (`printer_service/consumables.py`)

Implements spec §6. Neither printer reports remaining labels / ribbon, so the service keeps monotonic counters (never reset) and MSS estimates `n = capacity − (counters − baseline)`:

- `labelsPrinted` += 1 per physically printed label (TSC and Brother). A multi-column row counts `cols` labels: a partial row leaves its unused cells blank, but the whole die-cut row is fed, so those stickers are consumed too.
- `ribbonMm` += label height + gap (from the TSPL `SIZE` / `GAP` of the job) per printed **row** (TSC only). Kept as float, published rounded.
- Only labels that actually printed count (per-label `on_printed` callback, multi-column after the row succeeded); `TEST_MODE` counts nothing.
- `lastMedia` = `{widthMm, heightMm, gapMm}` of the last printed TSC job.
- **Roll-change detection** (in `status.update`): when a reachable reading no longer has a flag the previous reachable reading had — `out_of_ribbon` → `ribbon_restored`, `out_of_paper` → `paper_restored`, `paper_jam` → `paper_jam_cleared` (TC300 fw 2.13 reports an empty roll as `paper_jam`), `head_opened` → `head_closed` (most specific wins) — `lastMediaChange = {ts, cause, counters}` is overwritten. Only transitions seen by a probe count (a head open/close between two heartbeats is missed).
- **State file**: `config/state.json` next to `config/config.yaml`, resolved from the package location like `config.CONFIG_PATH` (gitignored). Written atomically (tmp + `os.replace`) after every change (once per print batch), loaded at startup. Deleting it restarts the counters at 0, which invalidates the roll baselines stored in MSS. Values of the wrong type (e.g. `"labelsPrinted": null`) are dropped with a warning on load and the default is used; before, such a value made the counter update fail after the label had printed, and the label was reported failed (and reprinted).

## Commands (`printer_service/commands.py`)

Implements spec §8. The service subscribes to `<mqtt.topic>/cmd` (QoS 1, its own subscription — the print topic is subscribed exactly and doesn't match it) and replies on `<mqtt.topic>/result`, using the O2 SIM worker's field names:

```json
{ "request_id": "b1f…", "cmd": "restart" }
{ "request_id": "b1f…", "status": "received", "ts": "…" }
{ "request_id": "b1f…", "status": "ok", "error": null, "ts": "…" }
```

Retained commands are ignored (a replay on every reconnect could loop a restart). `received` is published from the MQTT callback right after the command is accepted; the command then runs in its own thread and ends with `ok` or `error` (with `error` text). Invalid JSON, a missing `request_id` or an unknown `cmd` get a single `error` reply (`request_id: null` when it couldn't be read).

- **One command at a time**: a command arriving while another one runs gets a single `error: busy` (no `received`).
- **Duplicates**: a `request_id` among the last 64 (`SEEN_IDS`) is ignored without a reply (QoS 1 redelivery ran a command twice).
- **Time budget**: every command finishes within `COMMAND_BUDGET` (23 s from its arrival, 2 s under the MSS 25 s deadline), except a `test_print` that already started printing (see below).
- `handle` never raises into the paho loop, and a command that can't be started releases the one-command lock.
- **Errors**: `CommandError` texts as listed below; any other exception is mapped with `worker.failure_note` (e.g. `unreachable` for a socket error) instead of the raw exception text.

| `cmd` | Behaviour |
|---|---|
| `restart` | TSC: `ESC!C` (restart without AUTO.BAS; never `ESC!R`, which deletes downloaded files). Brother: USB reset. Waits up to `PRINTER_WAIT` = 5 s for a running print (`device_lock`), else `error: busy`. Printer not answering `ESC!C` / Brother not on USB → `error: unreachable`. Then it keeps `device_lock` (print jobs wait), publishes `/status` with `reachable: false, flags: ["restarting"]` and probes every 2 s (`RESTART_POLL`) with light probes (`status.probe_now(light=True)`: `ESC!?` only, no identity / `ESC!S`; a detailed probe is requested after the restart) and starts no probe that could end after the budget (`RESTART_PROBE_MAX` = 3 s); `ok` once the printer answers again (an answer before `RESTART_GRACE` = 6 s counts only after the printer was seen down, so the not-yet-rebooted printer isn't taken as back), `error: restart_timeout` after `RESTART_TIMEOUT` = 20 s or at the end of the command budget, after which the status is plain unreachable. With `"target": "service"` the process re-execs itself (`os.execv`) once `received` is delivered — no final result. It refuses with `error: busy` (no `received`) while a print job is being received (image fetch), queued or printing (`worker.idle()`), and after `received` waits up to `SERVICE_RESTART_WAIT` = 10 s for that; then it closes the print job intake (`worker.close_intake()`) and execs holding `device_lock`, so no BITMAP is cut mid-stream and no received job (and its confirmPrint) is lost. Still busy → `error: busy`. A job arriving after the intake closed waits and is lost with the exec, like any job published while the service is down; if the exec fails the intake reopens. |
| `test_print` | Service-made label (`TEST`, topic, local time) at the pixel size given in the command (optional `width` / `height`, both or none, integers 1..`MAX_TEST_SIZE` = 2218, the largest side of any known label size; else `error` without `received`), else the last printed job's (`lastJobSize` in the state file; before the first job TSC 584x280 / Brother 696x271), queued through the normal print path (batching, status verification, counters) with no `print_id`, so no confirmPrint. A size missing from the printer's label tables fails with `unsupported_size:WxH` before the label image is made. `ok` when it printed, `error` with the failure note key otherwise. Not started within `TEST_PRINT_WAIT` = 15 s → cancelled (it never prints later) and `error: test print not started within 15 s`. Started → the command waits for its real outcome (up to `TEST_PRINT_MAX` = 120 s, then `error: test print outcome unknown`), even past the MSS deadline: MSS then shows `RECEIVED`, but never gets `error` for a label that prints. |
| `refresh_status` | Immediate probe (with `ESC!S` unless read under 10 s ago) + status publish; waits up to 15 s for a running print, then `ok`, or `error: busy` if the printer stayed busy. |

Only the MSS MQTT user should be allowed to publish to `+/cmd` (broker ACL, not enforced by the service).

## Test mode

Setting `TEST_MODE=1` (or `true`) in the environment before starting the process switches every "print" into showing a Tk preview window instead of touching a real printer (or, for multi-column jobs, saving a composited PNG to disk). This lets the whole MQTT→fetch→convert→batch pipeline be exercised without hardware. Tk objects can only be touched from the main thread, so `test_preview.py` uses a thread-safe queue (`_test_ui_queue`) that worker threads push `(image, title)` onto, drained by a `root.after`-scheduled poll loop running on Tk's own main loop (started in `main.py` alongside `client.loop_start()`).

## Operational notes / known rough edges

- **Cache is per-process, in-memory, unbounded except by TTL** — restarting the service always re-fetches; very bursty distinct URLs are never evicted proactively, only lazily overwritten/ignored on next lookup after TTL expiry.
- **Label size tables are exhaustive hard-coded lists**, not computed from physical dimensions — every new label size/tape needs a code change and deploy in both `printers/tsc.py` (TSC) and `printers/brother.py` (Brother).
- **TSC gap-sensor calibration is stored on the printer itself**, independent of the `SIZE`/`GAP` sent per job — swapping tape rolls without recalibrating can silently truncate prints past the *old* tape's memorized length. `_tools/calibrate.py` is a one-off script to run after a tape swap: sends `SIZE`/`GAP`/`GAPDETECT` so the printer re-learns real physical length/gap from the sensor.
- **Failure granularity lives in `note`** — both TSC and Brother failures use MSS `status=2`; the reason is the normalized `note` key (section 7).
- **Tests**: `uv run pytest` runs `tests/` (pytest, dev dependency). They use a fake TSC TCP server, a fake MQTT client and a temp state file, so no printer or broker is needed. No linter is configured.
