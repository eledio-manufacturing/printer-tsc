# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
uv sync          # install dependencies
uv run main.py   # run the service
```

```bash
uv run pytest    # run the test suite (tests/, no printer or broker needed)
```

No linter configured.

## Architecture

`main.py` is a thin entrypoint (config load + MQTT/worker wiring). Logic lives in the `printer_service/` package:

- `config.py` — Pydantic `AppConfig` schema + `get_config()` loader
- `runtime.py` — process-wide `config` singleton, set once by `main.py`
- `mqtt.py` — MQTT callbacks + `message_handle()`
- `worker.py` — print queue, batching/multi-column windows, dispatch to printer backend
- `imaging.py` — image fetch + PCX/bitmap conversion, multi-column compositing
- `status.py` — retained status snapshot on `<topic>/status`, service liveness on `<topic>/service` (+ Last Will there), status thread `poll_health()` (probe + publish)
- `consumables.py` — persistent `labelsPrinted` / `ribbonMm` counters + roll-change detection + last known printer facts (`lastSeen`, lifetime counters, identity; `lastSeen` writes throttled to 10 min), state in `config/state.json` (gitignored)
- `commands.py` — `<topic>/cmd` handler (`restart`, `test_print`, `refresh_status`), replies on `<topic>/result`
- `cache.py` — TTL image cache
- `printers/__init__.py` — `device_lock` (serializes all printer I/O across worker, status thread, commands), `UnsupportedSizeError`
- `printers/tsc.py` — TSPL label-size table + `select_print_command()`, status queries (`ESC!?`, `ESC!S`, `GETSETTING$`, `~!@`)
- `printers/brother.py` — Brother QL label-size table + send
- `test_preview.py` — `TEST_MODE` Tk preview window (lazy-imports tkinter)

Subscribes to an MQTT topic, receives print jobs, downloads the label image, and sends it to either a TSC or Brother QL printer.

### Print flow

1. MQTT message arrives: `{ url, width, height, printHistoryId? }`
2. Image fetched from ERP (relative URL) or MSS (absolute `https://` URL) with HTTP Basic Auth
3. Image converted to 1-bit PCX via Pillow, stored in a tempfile, then deleted
4. Dispatched to printer based on `config.printer.type`:
   - **TSC**: raw TCP socket on `address:port`; TSPL/TSPL2 command built by `printer_service/printers/tsc.py`'s `select_print_command()` from the `TSC_LABEL_SIZES` table (`SIZE`/`GAP`/BITMAP x,y per known `(width, height)` pixel dimension; BITMAP width/height derived from the pixel size)
   - **Brother QL**: USB or TCP via `brother_ql_next`; label size from config
5. On success/failure, `POST /api/confirmPrint?id=&status=` to MSS (status 1 = ok, 2 = error); failures carry a normalized `note` key from `worker.failure_note()` (spec §7), never raw exception text

### Configuration

`config/config.yaml` (gitignored, template at `config/config.example.yaml`). Validated at startup with Pydantic `AppConfig`. Printer type uses a discriminated union on `type: tsc | brother_ql`.

MQTT uses TLS (`port: 8883`). Auto-reconnect is enabled via `reconnect_delay_set(1, 30)`. Besides the print topic the service publishes `<topic>/status` and `<topic>/service` (both retained; the Last Will is on `/service`), subscribes `<topic>/cmd` and replies on `<topic>/result`; spec: `doc/MSS_PRINTER_VIEW_DATA.md`.

Optional `logging` block (`path`, `level`, `max_bytes`, `backup_count`) enables rotating file logging alongside console (`RotatingFileHandler`). `path` may be a file or a directory (dir gets `printer-tsc.log`); omit for console-only. Wired in `main.py`'s `_configure_file_logging()`.

### Adding a new TSC label size

Add an entry to `TSC_LABEL_SIZES` in `printer_service/printers/tsc.py`: key = pixel `(width, height)` from the incoming message, value = TSPL `SIZE`, `GAP`, BITMAP x, BITMAP y. BITMAP width (bytes) and height come from the pixel size. Reference: `doc/TSPL_TSPL2_Programming.pdf`.
