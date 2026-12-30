# Printer TSC and Brother QL service

This service supports both TSC and Brother QL label printers.

See [DOCUMENTATION.md](DOCUMENTATION.md) for a detailed explanation of how the service works, including a non-programmer overview.

## Setup

```bash
uv sync
uv run main.py
uv run pytest    # tests, no printer or broker needed
```

## Configuration

Edit `config/config.yaml` to set up your printer.

### TSC Printer
```yaml
printer:
  type: tsc
  address: 192.168.1.1
  port: 9100
  health_poll_interval: 60  # seconds between status probes / <topic>/status heartbeats; default 60, set 0 to disable
```

### Brother QL Printer
```yaml
printer:
  type: brother_ql
  identifier: usb://0x04f9:0x2015  # or tcp://192.168.1.1:9100
  model: QL-500
```

### Logging

Optional `logging` block enables rotating file logging alongside console output:
```yaml
logging:
  path: /var/log/printer-tsc/service.log  # file or dir path (dir gets printer-tsc.log); omit = console only
  level: INFO
  max_bytes: 10485760   # rotate at 10MB
  backup_count: 5      # keep 5 rotated files
```

## MQTT topics

All derived from `mqtt.topic` (spec `doc/MSS_PRINTER_VIEW_DATA.md`):

| Topic | Direction | Content |
|---|---|---|
| `<topic>` | in | print jobs `{url, width, height, printHistoryId}` |
| `<topic>/status` | out, retained, QoS 1 | printer status snapshot (heartbeat every `health_poll_interval`, Brother 60 s) |
| `<topic>/service` | out, retained, QoS 1 | `serviceOnline: true` on connect, `false` on shutdown and as Last Will |
| `<topic>/cmd` | in, QoS 1 | MSS commands `{request_id, cmd: restart\|test_print\|refresh_status, target?}` |
| `<topic>/result` | out, QoS 1 | command replies `{request_id, status: received\|ok\|error, error, ts}` |

## State file

The service keeps its consumable counters (labels printed, ribbon used, last roll change) and the last known printer facts (last seen, lifetime counters, identity) in `config/state.json`, next to `config.yaml`. Keep it across deployments: deleting it restarts the counters at 0 and breaks the roll estimates in MSS.

## Change of printer name
* in the `config.yaml` (usually in the `/srv/printer/config/config.yaml`) edit mqtt topic
* keep prefix of topic `printer/`
* in the example above, there is printer name set as `test`
```
mqtt:
  topic: printer/test
```