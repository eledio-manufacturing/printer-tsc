# Spec: printer status, consumables and commands for the MSS "Tiskárny" view

Status: the printer service side (§4–§9) is implemented on branch `feat/mss-printer-status` (PR #11) and deployed on `tsc_03`. The MSS side is specified in §10 and not implemented yet.

Prototype of the view: <https://claude.ai/code/artifact/e5e468ca-01ef-4088-9e34-8bd3c97ae31d>

Checked against `mss-backend` `origin/main` 7aabd84 and `mss-frontend` `origin/main` 2210153 (2026-12-10). References `BE/…` and `FE/…` point into those repos.

## 1. The view

MSS already has a page `/printer` titled "Tiskárny" (columns ID, Název, Topic; inline edit; gated by `masterDataUpdate`, `FE/src/pages/printers/Printers.tsx`, `FE/src/App.tsx:343-345`). The view described here **extends that page**, it is not a new one.

A table of printers with filters (hall, status, model), a status legend and these columns:

| Column | Content |
|---|---|
| Tiskárna | `Printer.name` |
| Stav | primary status tag + optional secondary lines (severity, see §10.6) |
| Umístění | hall + area (sortable) |
| Spotřební materiál | labels on roll `n/total ks`, ribbon `n/total m` (TSC) — bar colored ≥50 % `success`, ≥15 % `warning`, else `danger`. CMYK toner % of office printers is out of scope (§11 decision 2) |
| Model | printer model (sortable) |
| Akce | print history (expandable row), Restart, Tisk (test print) |

The expanded row shows the last print jobs: time, `Label.name`, quantity, `Item.serialNumber`, state. The paginated page `/printer/:id` (`FE/src/pages/print-history/PrintHistory.tsx`) stays; the expanded row is a short preview of it.

Status and model come from MQTT, not the DB, so filtering and sorting on them happen client-side after merging (§10.3).

### Data flow

```mermaid
flowchart LR
    subgraph MSS
        FE["mss-frontend<br/>/printer (Tiskárny)"]
        GQL["mss-backend GraphQL<br/>(Lambda)"]
        CP["POST /api/confirmPrint<br/>(Lambda)"]
        DB[("printer<br/>printHistory")]
    end
    B{{"MQTT broker<br/>mqtt.eledio.org:8883"}}
    subgraph Line["One per printer"]
        SVC["printer-tsc service"]
        P["TSC / Brother QL printer"]
    end

    FE -- "GraphQL query / mutation" --> GQL
    GQL <--> DB
    GQL -- "publish job → topicName" --> B
    GQL -- "publish → topicName/cmd" --> B
    B -- "read retained topicName/status + /service<br/>wait topicName/result" --> GQL
    B -- "job, cmd" --> SVC
    SVC -- "publish retained topicName/status<br/>retained topicName/service (+ Last Will)<br/>publish topicName/result" --> B
    SVC <-- "TSPL / USB raster, ESC!? status" --> P
    SVC -- "status 1|2, note" --> CP
    CP --> DB
```

Existed before this spec: job publish to `topicName`, image fetch, print, `confirmPrint`. New: everything on `/status`, `/service`, `/cmd`, `/result`, and the MSS changes in §10.

## 2. Naming

Names in this spec are MSS identifiers (`BE/schema.graphql`, `BE/src/db/schema.ts`); new fields follow MSS camelCase.

| Name | Meaning in MSS |
|---|---|
| `Printer {id: Int!, name, topicName}` | table `printer` (`BE/src/db/schema.ts:380-387`). CRUD `getPrinters`, `getPrinter(id)`, `addPrinter`, `updatePrinter`, `deletePrinter`, input `PrinterUpdate`. |
| `topicName` | `Printer.topicName`, the MQTT topic MSS publishes jobs to. Same value as the service's `mqtt.topic`; the service identifies itself by it. `Printer.id` is an integer the service doesn't know. |
| `PrintHistory {id, printerId, state, timestamp, user, labelUrl, width, height, note}` | table `printHistory`, read via `Printer.history(limit, offset)`. `printHistoryId` in the job message = `PrintHistory.id`. |
| `state` / `PrintState` | `Created=0` (sent, not confirmed), `Done=1`, `Error=2`. `confirmPrint` takes it as REST param `status`. |
| `Label` | label **template** (`name, template, width, height`), not the physical label. |
| `Item.serialNumber` | serial number of the printed item. |
| `quantity` | `printLabel(…, quantity)` argument: number of copies of one print request. |
| print job | the copies one `printLabel` / `printLabelV2` / `repeatPrint` call sends; new `printHistory.printJobId` (§10.1). |
| `success / warning / danger / secondary / info` | PrimeReact `Tag` severity (`FE/src/components/item-tags/ItemTag.tsx:9-21`). |

"Roll" means the consumable (labels or ribbon) loaded in the printer.

## 3. Field ownership

| Field | Example | Source |
|---|---|---|
| `Printer.id`, `name`, `topicName` | `7`, `TSC-03`, `printer/eledio/lab/03` | **MSS** (exists). The service identifies itself by `topicName` (see §9). |
| `Printer.hall`, `Printer.area` | `Hala A`, `Osazování SMT` | **MSS**, new columns (§10.1) — the printer doesn't know its location, MSS has no location concept today. |
| `model` | `TC300` | **Service** (status snapshot). TSC: `OUT GETSETTING$("SYSTEM","INFORMATION","MODEL")`. Brother: `config.printer.model`. |
| `flags`, `warnings` | `['head_opened']` | **Service** (§5). MSS maps them to `Tag` severities and texts (§10.6) and derives the primary tag (§10.5). |
| offline duration | `Bez odezvy 14 min` | **Service** sends `ts` / `lastSeen`; MSS computes the duration (§10.5). |
| labels left on roll | `812/1500` | **Estimated**: MSS holds `Printer.labelsCapacity` and the roll baseline, the service reports consumption (§6, §10.7). |
| ribbon left on roll | `114/300 m` | **Estimated**, same as labels, `Printer.ribbonCapacityM`. TSC only. |
| `PrintHistory.confirmedAt` | `14:32` | **MSS**, new column set by `confirmPrint` (§7, §10.1). |
| `Label.name`, `Item.serialNumber` | `"AKM série, 40×20 mm"`, `AKM-772-410` | **MSS**, new FK columns `printHistory.labelId` / `itemId` (§10.1). |
| `quantity` | `120` | **MSS**, number of rows sharing a new `printHistory.printJobId` (§10.1). |
| `PrintHistory.note` | `paper_jam` | **Service** via `note` (§7). |
| Restart / Tisk actions | buttons | **Service** commands on `<topicName>/cmd` (§8), MSS mutations (§10.4). |

## 4. Service implementation

What the printer service does (branch `feat/mss-printer-status`):

- **Status** (§5): a status thread probes the printer every heartbeat interval (TSC: `health_poll_interval`, default 60 s; Brother: 60 s), right after each print batch and on `refresh_status`, and publishes the retained snapshot on `<topicName>/status` when it changes and at every heartbeat. Liveness is on the retained `<topicName>/service` with a Last Will.
- **Failure notes** (§7): `confirmPrint` failures carry a normalized key in `note`, never the raw exception text.
- **Consumables** (§6): persistent `labelsPrinted` / `ribbonMm` counters and roll-change detection, stored in `config/state.json` next to the config.
- **Commands** (§8): `<topicName>/cmd` (`restart`, `test_print`, `refresh_status`), replies on `<topicName>/result`. Retained commands are ignored.
- All printer I/O (print, status probe, commands) is serialized by one lock, so a status probe never interleaves with a print.
- One service instance = one printer; config has no printer identity besides `mqtt.topic`. No config fields were added.

Printer support:

| | TSC (TCP) | Brother QL over USB | Brother QL over network (`tcp://`) |
|---|---|---|---|
| Printing, `confirmPrint` | yes | yes | yes — the printer sends no status back, so every sent job is confirmed as printed |
| Status (`reachable`, `flags`) | `ESC!?` + errors from `ESC!S` | `brother_ql` status over USB | `reachable` only: a TCP connect to the print port (default 9100, nothing is sent); `flags` stay `[]` (printer errors are not visible) |
| `warnings` | `ESC!S` (firmware A2.08 EZD+ only) | `[]` | `[]` |
| `model` / `serial` / `firmware` | `GETSETTING$` | `model` from config, others `null` | same |
| `counters.labelsTotal`, `mileageM` | yes (if the printer answers) | `null` | `null` |
| `counters.labelsPrinted` | yes | yes | yes |
| `counters.ribbonMm`, `lastMedia` | yes | `0`, `null` | `0`, `null` |
| `restart` | `ESC!C` | USB reset | not supported (`error`) |

All deployed Brother printers (`brother_01`, `brother_02`) are on USB (§11 decision 3).

History: before this work the service only logged `ESC!?` changes, sent `note` as `str(e)` and subscribed only the print topic. The planned per-reason `confirmPrint` status codes (`worker.TSC_FAILURE_STATUS`) were dropped; `status` stays 1 / 2.

## 5. Status snapshot

### Transport

MQTT on the existing broker connection. Broker: `mqtts://mqtt.eledio.org:8883` (`BE/README.md:61`).

- Topic `<topicName>/status`, **retained**, QoS 1 (`<topicName>` = `mqtt.topic` = `Printer.topicName`).
- Published on every change and at least every heartbeat interval (§4). With `health_poll_interval: null` a TSC service has no heartbeat and publishes only on change.
- Service liveness on a separate topic `<topicName>/service`, **retained**, QoS 1, so MSS can tell "service down" apart from "printer unreachable":
  - on every (re)connect: `{"topicName": "printer/eledio/lab/03", "serviceOnline": true, "serviceVersion": "0.1.0", "ts": "…"}`;
  - on graceful shutdown, before a clean disconnect: `{"topicName": "…", "serviceOnline": false, "ts": "…"}`;
  - MQTT Last Will (crash, network loss): `{"topicName": "…", "serviceOnline": false}` (no `ts`).
  - The MQTT client id is fixed per topic, so a restarted or rebooted service takes its previous connection over and the broker sends that connection's will before the new `true`; a `serviceOnline: false` the running service still sees on its own `/service` is answered with `true` (MSS may see `false` then `true` within a second).
- The Last Will is on `/service`, not on `/status`: the broker fixes the will's payload at CONNECT, so a will on `/status` would replace the last heartbeat with a snapshot from connect time and lose its `ts` / `lastSeen`. On `/service` the last real snapshot stays retained on `/status`, and MSS computes "Bez odezvy N min" from `status.ts`. Similar to the O2 SIM worker's `simcard/status` will (`BE/src/services/simCard.service.ts:116-157`).
- After a reconnect the service publishes a fresh snapshot about 1 s after connecting, so a snapshot queued while offline never stays the retained one.

### How MSS reads it

The MSS backend runs only as Lambda functions (`BE/serverless.yml:84-115`); it has no long-running process and no MQTT subscriber. MSS reads statuses **on demand** (§10.3): one GraphQL query connects, subscribes to `<topicName>/status` and `<topicName>/service` of every printer in one connection, collects the retained messages, disconnects and merges them with the `printer` rows by `topicName`. The FE polls this query while the view is open.

```mermaid
sequenceDiagram
    autonumber
    participant P as Printer
    participant S as printer-tsc
    participant B as MQTT broker
    participant G as MSS GraphQL (Lambda)
    participant F as MSS frontend

    S->>B: connect, Last Will = topicName/service {serviceOnline:false}
    S->>B: publish retained topicName/service {serviceOnline:true, ts}
    loop every heartbeat interval and on change
        S->>P: ESC!? (TSC) / status request (Brother USB)
        P-->>S: status byte / errors[]
        S->>B: publish retained topicName/status (QoS 1)
    end
    loop every 30 s while /printer is open
        F->>G: getPrinterStatuses
        G->>B: connect, subscribe topicName/status and topicName/service of each printer
        B-->>G: retained messages
        G->>G: wait until all arrived or 2 s, disconnect, merge by topicName
        G-->>F: PrinterStatus list
        F->>F: derive primary tag, "Bez odezvy N min"
    end
    Note over S,B: service dies → broker publishes Last Will on topicName/service → serviceOnline:false, topicName/status keeps the last snapshot
```

### Payload

```json
{
  "topicName": "printer/eledio/lab/03",
  "ts": "2026-10-17T14:32:05Z",
  "serviceVersion": "0.1.0",
  "reachable": true,
  "lastSeen": "2026-10-17T14:32:05Z",
  "type": "tsc",
  "model": "TC300",
  "serial": null,
  "firmware": "2.13",
  "statusCode": 1,
  "flags": ["head_opened"],
  "warnings": ["ribbon_low"],
  "since": "2026-10-17T14:30:11Z",
  "counters": {
    "labelsTotal": 182340,
    "mileageM": 60,
    "labelsPrinted": 24688,
    "ribbonMm": 1986000
  },
  "lastMediaChange": {
    "ts": "2026-10-17T09:12:40Z",
    "cause": "head_closed",
    "counters": { "labelsPrinted": 24000, "ribbonMm": 1800000 }
  },
  "lastMedia": { "widthMm": 50, "heightMm": 25, "gapMm": 3 }
}
```

| Field | Meaning / source |
|---|---|
| `topicName` | `mqtt.topic` = `Printer.topicName` |
| `ts` | time of this snapshot (heartbeat). When `/service` says `serviceOnline: false`, the offline duration counts from here |
| `serviceVersion` | service version (also in `/service`) |
| `reachable` / `lastSeen` | result / time of the last successful status query. `lastSeen` survives a service restart (state file): after a restart the snapshot is `reachable: false` with the last known `lastSeen` until the printer answers. The saved value may be up to 10 min older than the real one (after a crash or power loss while the printer was reachable; see persistence below). `null` only if the printer was never seen |
| `type` | `tsc` or `brother_ql` (config) |
| `model`, `serial`, `firmware` | TSC `OUT "";GETSETTING$("SYSTEM","INFORMATION","MODEL"/"SERIAL"/"VERSION")` (`GETSETTING$` only returns data when wrapped in `OUT`), queried the first time the printer answers after a service start and in later detailed probes (after a print, `refresh_status`) until each is read; until then, and after a missed answer, the last known value from the state file. A key the printer doesn't answer 3 times in a row is `null` (if never known) and not asked again until restart (TC300 fw 2.13 on `tsc_03`: no serial). Brother: `model` from config, `serial` / `firmware` / `statusCode` `null` |
| `statusCode` | raw `ESC!?` byte (TSC) |
| `flags` | decoded error/state keys, worst first. TSC: `ESC!?` bits plus the errors of `ESC!S` (byte #4 A `out_of_paper`, B `paper_jam`, D / H `out_of_ribbon`, `` ` `` `head_opened`; byte #3 errors and a byte #1 "E" without a cause `other_error`). The TC300 (fw 2.13, `tsc_03`) with the ribbon missing reports only `ESC!S` "E@@@" → `other_error`; the same check runs once per print round (all labels the service prints from one 2 s batching window, or one multi-column row), so such a round fails with note `other_error` instead of being confirmed (an `ESC!S` error fails the round unless `ESC!?` shows the same error, see §7). `ESC!S` is rate-limited, because the TC300 hung when polled with `ESC!S` every 10 s: it is read on `refresh_status` (unless read under 10 s ago), once when the `ESC!?` error bits change, once more at the next probe after an unanswered read (unless a newer valid reading came in meanwhile), after a print batch / reconnect if the last read is 60 s old, and while in error at most every 5 min; in between the last `ESC!S` errors and `warnings` are kept. An `ESC!S`-only error therefore clears in the snapshot after the next print, `refresh_status` or within 5 min. A due `ESC!S` without a valid answer keeps the last errors (no false roll change); `ESC!S` is given up only by a printer that never answered it since the service started (firmware without it), which starts a new roll-change baseline. Brother: normalized keys, see Brother mapping below. During a printer restart (§8) the snapshot is `reachable: false, flags: ["restarting"]` until the printer answers or the restart times out |
| `warnings` | TSC `ESC!S` status byte #2: `paper_low`, `ribbon_low` |
| `since` | time the current `reachable` + `flags` combination first appeared |
| `counters.labelsTotal` | TSC `OUT "";GETSETTING$("SYSTEM","RECORD","LABEL COUNTER")` (lifetime), read with `mileageM` at most every 10 min and only after a print or on `refresh_status` / startup — the heartbeat sends only `ESC!?` (the TC300 hung when every heartbeat sent the extra queries). Last known value while the printer doesn't answer, also across a service restart |
| `counters.mileageM` | TSC `~!@` (lifetime, integer part). Unit: metres, measured on `tsc_03` (TC300 fw 2.13): printing 43 blank 76.2×25.4 mm labels (gap 3 mm, ~1.22 m) raised it from 60 to 62 and `labelsTotal` by 43; 62 m over 1597 labels is ~39 mm per label. Last known value while the printer doesn't answer, also across a service restart |
| `counters.labelsPrinted`, `counters.ribbonMm` | service-side monotonic counters, see §6 |
| `lastMediaChange` | last suspected roll change: time, cause and service counters at that moment, see §6 |
| `lastMedia` | TSPL `SIZE`/`GAP` of the last printed job (TSC) |

Persistence of the printer facts: `lastSeen`, `counters.labelsTotal` / `mileageM` and (TSC) `model` / `serial` / `firmware` are kept in the service state file (`config/state.json`, key `lastPrinter`). A reachable probe writes the file only when a fact other than `lastSeen` changed or the saved `lastSeen` is 10 min old; the printer becoming unreachable writes the exact `lastSeen`. This spares the SD card a write per heartbeat.

Brother values are listed in §4. `serviceOnline` is not part of the status payload; its single source is `<topicName>/service`:

| Field (`/service`) | Meaning |
|---|---|
| `topicName` | as in status |
| `serviceOnline` | `true` while the service is connected, `false` after graceful shutdown or from the Last Will |
| `serviceVersion` | service version, only in the `true` message |
| `ts` | time of the (re)connect or shutdown; absent in the Last Will (fixed at CONNECT) |

### Severity

Flags combine (e.g. `0x0B` = ribbon + jam + head open), so the service sends all flags; MSS picks the worst as the primary tag and lists the rest as secondary lines. Severity and Czech text of every key: §10.6. Derived states (service offline, unreachable): §10.5.

### Brother mapping

The service normalizes `brother_ql` `errors[]` strings (`brother_ql/reader.py`, `RESP_ERROR_INFORMATION_1_DEF` / `_2_DEF`) to flag keys, so MSS maps keys, not library strings:

| `brother_ql` string | Flag key |
|---|---|
| `No media when printing`, `End of media (die-cut size only)`, `Media cannot be fed (also when the media end is detected)` | `out_of_paper` |
| `Replace media error` | `replace_media` |
| `Tape cutter jam` | `cutter_jam` |
| `Cover opened while printing (Except QL-500)` | `head_opened` |
| `Printer turned off` | — (`reachable: false`) |
| `Transmission / Communication error`, `Expansion buffer full error`, `Communication buffer full error (not used)` | `communication_error` |
| `Main unit in use (QL-560/650TD/1050)` | `busy` |
| `Fan doesn't work (QL-1050/1060N)`, `System error`, others | `other_error` |

Measured on a QL-810W (USB, `tsc_03` Pi, 2026-12-19):
- Roll taken out, cover closed: the printer reports **no error** while idle; only `media_type: "No media"` shows it. The service reports that as `out_of_paper`, so the roll change is detected (`paper_restored`) once a roll is back.
- A job sent without a roll leaves the printer blinking red and answering no status query, even after a USB reset. Once it recovered when the roll was back; once it needed a power cycle. The service therefore does not send a job when the pre-print status says `No media`: the print fails at once with note `out_of_paper`. If the printer still ends up silent after a failed print while it is on USB, the service keeps that print's flags with `reachable: true` instead of reporting it unreachable.

## 6. Consumables

Neither TSC nor Brother QL reports remaining labels or ribbon length. TSC reports only out / low (binary). The view's `n/total` is therefore an estimate (accepted, §11 decision 10):

- **MSS** stores roll capacity per printer: `Printer.labelsCapacity` (pcs) and `Printer.ribbonCapacityM`, entered when a roll is loaded (§10.1, §10.7).
- **Service** keeps persistent monotonic counters (never reset):
  - `labelsPrinted` += 1 per printed label. A multi-column print counts `cols` labels per row, including the blank cells of a partial row (unused columns stay blank, but the whole die-cut row is fed, so those stickers are consumed).
  - `ribbonMm` += (label height + gap) mm per printed **row**, not per label — a 6-up row uses ribbon once (TSC only; Brother stays 0).
  - Counters survive a service restart (`config/state.json`). If that file is lost, the counters restart at 0; MSS detects this (§10.7).
- **Roll change detection**: when `head_opened` → closed (`cause: "head_closed"`), `out_of_paper` clears (`"paper_restored"`), `paper_jam` clears (`"paper_jam_cleared"`) or `out_of_ribbon` clears (`"ribbon_restored"`), the service overwrites `lastMediaChange` in the status snapshot with the time, cause and current counter values, and persists it with the counters. If several flags clear at once, the cause is `ribbon_restored` > `paper_restored` > `paper_jam_cleared` > `head_closed`. `paper_jam` counts because the TC300 (fw 2.13, `tsc_03`) reports label stock pulled out of the gap sensor — the end of a roll — as `paper_jam` (bit 0x02), not `out_of_paper`; a real jam cleared gives a false suggestion, which MSS dismisses ("Nebyla výměna"). No separate event stream — MSS reads only the retained status.
- **MSS** stores the `lastMediaChange.ts` it has already handled (`Printer.mediaChangeHandledAt`). When the snapshot shows a newer one, the view asks the user to confirm the roll change (and its capacity). On confirmation MSS stores `lastMediaChange.counters` as the baseline for that roll in `Printer.labelsBaseline` / `ribbonBaselineMm`. MSS has no background reader, so nothing happens while the view is closed; the latest detection waits in the retained status. Algorithm: §10.7.
- MSS computes `n = total − (counters.now − baseline)`, separately for labels and ribbon.
- Only the latest detection is kept. If several happen before MSS reads the status, the latest wins — which is the one that matters for the current roll. A head open without an actual roll change only produces a detection the user can dismiss; the baseline stays as is.
- Lifetime counters (`labelsTotal`, `mileageM`) allow cross-checking the service's counters. `labelsTotal` is not monotonic: `tsc_03` reported 1553, then 1550 after a power cycle (probably saved to flash only now and then).

```mermaid
flowchart TD
    A["Printer state change<br/>head closed / paper restored / ribbon restored"] --> B["Service overwrites lastMediaChange<br/>{ts, cause, counters} and persists it"]
    B --> C["Retained topicName/status"]
    C --> D{"MSS reads status:<br/>lastMediaChange.ts > Printer.mediaChangeHandledAt?"}
    D -- no --> E["Show estimate<br/>n = capacity − (counters − baseline)"]
    D -- yes --> F["View asks user:<br/>new roll? capacity?"]
    F -- "confirm" --> G["confirmPrinterMediaChange<br/>baseline = lastMediaChange.counters<br/>capacity, mediaChangeHandledAt = ts"]
    F -- "dismiss (head open only)" --> H["confirmPrinterMediaChange dismiss<br/>mediaChangeHandledAt = ts<br/>baseline unchanged"]
    G --> E
    H --> E
```

## 7. Print history

MSS creates the `printHistory` row (state `Created`) before it publishes the job (`BE/src/services/label.service.ts:188-225`, QoS 0, not retained). Every print path goes through `label.service.ts::printLabel` (mutations `printLabel` / `printLabelV2`, `addItems` / `addSnHolders` in `item.service.ts:555,603`, work operations in `workOperationType.service.ts:623`) or `repeatPrint`. §10.1 adds `labelId`, `itemId`, `printJobId` and `confirmedAt` to the row.

```mermaid
sequenceDiagram
    autonumber
    participant F as MSS frontend
    participant G as MSS GraphQL (Lambda)
    participant D as MSS DB
    participant B as MQTT broker
    participant S as printer-tsc
    participant P as Printer
    participant C as MSS REST (Lambda)

    F->>G: printLabel(itemId, label, printer, quantity)
    G->>G: printJobId = new uuid
    loop quantity times
        G->>D: insert printHistory (state Created, labelUrl, labelId, itemId, printJobId)
        G->>B: publish topicName {url, width, height, printHistoryId} (QoS 0)
    end
    B->>S: job
    S->>C: GET labelUrl (/api/label, image)
    S->>P: print (single / batched multi-column)
    alt printed
        S->>C: confirmPrint?id=…&status=1
    else failed
        S->>C: confirmPrint?id=…&status=2&note=paper_jam
    end
    C->>D: update state, note, confirmedAt = now
    F->>G: Printer.printJobs
    G-->>F: jobs grouped by printJobId, FE translates note
```

### Print time

`printHistory.timestamp` is set at row creation (send time, `BE/src/db/schema.ts:401`) and the confirm does not update it (`updatePrintHistoryState` sets only `state` and `note`, `BE/src/services/printer.service.ts:61-66`). MSS adds `confirmedAt`, set in `updatePrintHistoryState` (§10.1). Its value is the time of the confirm call: for single-column jobs right after the label printed; for multi-column jobs after the whole row printed.

Rows a lost QoS-0 job leaves in state `Created` forever can be shown as "neodesláno / bez potvrzení".

### Failure reason

The failure reason travels in the `note` param of the existing call (`BE/src/index.ts:168-196`), no new param or status codes:

```
POST /api/confirmPrint?id=266&status=2&note=paper_jam
```

`note` is a normalized key (several keys comma-joined, worst first). MSS translates it to Czech (§10.6) and can group by it. The FE today prints `note` raw after the state (`FE/src/pages/print-history/PrintHistory.tsx:86-88`). Rows confirmed before the service change hold raw exception text; unknown keys are shown as they are.

| `note` | Source |
|---|---|
| `head_opened`, `paper_jam`, `out_of_paper`, `out_of_ribbon`, `pause`, `other_error` | TSC status before or after the print (`PrinterStatusError`). A printer paused before the job is sent fails with `pause`; a pause after sending is confirmed as printed (the label prints on resume). `ESC!S` is checked once per print round (all labels printed from one 2 s batching window, or one multi-column row), after its last label, and decides only errors `ESC!?` can't see. An `ESC!?` error at copy k leaves copies 1..k-1 confirmed (no `ESC!S` is then sent; a `pause` is no error here). An `ESC!S` error whose bits `ESC!?` also shows came after the round's labels: they stay confirmed and the status shows the error; a cause-less "E" (`E@@@`, TC300 fw 2.13) counts as shown by any `ESC!?` error (the TC300's `ESC!S` for paper out / head open is unknown). Any other `ESC!S` error — `ESC!?` at no error (TC300 without ribbon) or at a different error with a known cause — fails every job of the round (none is known to have printed). |
| `unreachable` | TSC socket error / no status reply (also: no status poll answered after sending the label, or no `ESC!S` answer after the round, asked twice (0.5 s, then 2 s) — an empty reply counts as none once the printer has answered `ESC!S` since the service started; or no `ESC!?` answer when cross-checking an `ESC!S` error); Brother turned off or not found |
| `image_fetch_failed` | image download / conversion failed |
| `unsupported_size:WxH` | no TSC / Brother command for the dimensions (pixels) |
| `image_size_mismatch` | downloaded label image doesn't match the size the job declares (TSC bitmap check before sending) |
| Brother flag keys | `BrotherStatusError`, mapped as in §5 |

Keys reuse the `flags` names from the status snapshot, so one map in MSS covers both. Raw exception detail stays in the service log.

## 8. Commands (Restart, Tisk)

The service subscribes to `<topicName>/cmd` and replies on `<topicName>/result`. Field names follow the O2 SIM worker (`simcard/cmd` / `simcard/result`, `BE/src/services/simCard.service.ts:86-96,185-250`):

```json
{ "request_id": "b1f…", "cmd": "restart" }
{ "request_id": "b1f…", "status": "received", "ts": "…" }
{ "request_id": "b1f…", "status": "ok", "error": null, "ts": "…" }
```

- Commands must be published **non-retained** (QoS 1). The service ignores retained commands: a retained `restart` would repeat on every reconnect.
- `status`: `received` right after the command is accepted, then `ok` or `error` (with `error` text). Invalid JSON, a missing `request_id` or an unknown `cmd` give `error` without `received`.
- One command runs at a time: a command arriving while another one runs gets `error` `busy` without `received`. A `request_id` the service has already seen (QoS 1 redelivery) is ignored, no reply.
- The final result comes within 23 s of the command's arrival (one budget for all waits), under the 25 s MSS deadline — except a `test_print` already printing, whose real result may come later (MSS then shows `RECEIVED`). Errors are keys MSS translates (§10.6): `busy`, `unreachable`, `restart_timeout`, `unsupported_size:WxH` and the §7 note keys; only invalid commands, "test print not started within 15 s" and "test print outcome unknown" are plain text.
- MSS waits in the mutation (§10.4): no `received` within 5 s = service not running; `received` without a final result before the deadline = "odesláno, výsledek neznámý".

```mermaid
sequenceDiagram
    autonumber
    participant F as MSS frontend
    participant G as MSS GraphQL (Lambda)
    participant B as MQTT broker
    participant S as printer-tsc
    participant P as Printer

    F->>G: restartPrinter / testPrint / refreshPrinterStatus
    G->>B: subscribe topicName/result
    G->>B: publish topicName/cmd {request_id, cmd} (QoS 1, not retained)
    B->>S: cmd
    S->>B: topicName/result {request_id, status: received}
    alt no received within 5 s
        G-->>F: NO_RESPONSE
    end
    S->>P: ESC!C / test label / status poll
    S->>B: topicName/result {request_id, status: ok | error}
    B->>G: result
    alt final result before the deadline
        G-->>F: OK / ERROR
    else deadline after received
        G-->>F: RECEIVED ("odesláno, výsledek neznámý")
    end
```

| `cmd` | Behaviour | Final result within |
|---|---|---|
| `restart` | TSC: `ESC!C` (restart without AUTO.BAS; `ESC!R` is never used, it deletes files downloaded to printer memory). Brother: USB reset. Waits for a running print to release the printer; `error` `busy` after 5 s. Printer not answering / Brother not on USB → `error` `unreachable`. Then publishes `/status` with `flags: ["restarting"]`, probes every 2 s and sends `ok` once the printer answers again (an answer in the first 6 s counts only after the printer was seen down). No answer within 20 s (or by the end of the 23 s budget) → `error` `restart_timeout` and the status becomes plain unreachable. Print jobs wait for the restart to end. TC300 on `tsc_03` is back ~6 s after `ESC!C`; one of three restarts never came back and needed a power cycle. | ≤ 23 s |
| `restart` + `"target": "service"` | restarts the service process once no print job is being received (image download), queued or printing; it then stops accepting print jobs and restarts, so no label is cut off and no received job is lost (a job published during the restart is lost, as with any service restart). Only `received` is sent; the new process publishes `/service` with a new `ts`. Print jobs pending when the command arrives → `error` `busy` without `received`; still pending 10 s after `received` → `error` `busy` (MSS has returned `RECEIVED` by then). | `received` only |
| `test_print` | prints a service-made text label (topic, model, time) through the normal print path. Size: optional `"width"` / `"height"` in px in the command (both or none, integers 1..2218 = the largest side of any known label size; MSS can send the size of the loaded label, e.g. after a roll change to another label), else the last printed job's, else 584×280 px (TSC) / 696×271 px (Brother) when the service has printed nothing yet. A size the printer has no command for → `error` `unsupported_size:WxH`. Creates no `printHistory` row and sends no confirm (§11 decision 9). A failure gives `error` with a note key (§7), or "test print not started within 15 s" — the label is then cancelled and never prints later. A label already printing is waited for until its real result, so `error` never comes for a label that prints; that result may come after the MSS deadline (MSS shows `RECEIVED`). | ≤ 23 s if not started; started: when printed |
| `refresh_status` | immediate status probe (with `ESC!S` unless read under 10 s ago) + publish of `/status`, then `ok`; `error` `busy` if a print keeps the printer busy for 15 s (the last known state is published) | ≤ 15 s |

## 9. Config changes

None in the service. The print topic (`mqtt.topic`) identifies the printer: one service instance = one printer = one print topic = one `Printer.topicName`. `topicName` in payloads is that topic, and all new topics are derived from it: `<topicName>/status`, `<topicName>/service`, `<topicName>/cmd`, `<topicName>/result`.

Subtopics don't collide with print jobs: the service subscribes to `<topicName>` exactly, which does not match `<topicName>/cmd` — `cmd` gets its own subscription.

Requirements on `topicName` (MSS enforces none today: `text NOT NULL`, no unique, FE validates only `min(2)`):

- **Unique** — otherwise status → printer mapping is ambiguous and two services would consume the same jobs. MSS adds a unique constraint (§10.1).
- Deployed topics (from `label-printer-ansible` host configs, 2026-12-06) follow `printer/eledio/<location path>/<nn>`:

  | Host | `topicName` |
  |---|---|
  | `brother_01` | `printer/eledio/manufacturing/packing/01` |
  | `brother_02` | `printer/eledio/manufacturing/packing/02` |
  | `tsc_01` | `printer/eledio/manufacturing/assembly/01` |
  | `tsc_02` | `printer/eledio/manufacturing/assembly/02` |
  | `tsc_03` | `printer/eledio/lab/03` |

  They are unique, but their depth differs (`lab/03` vs `manufacturing/packing/01`), so no single-level wildcard (`+`) covers them. MSS subscribes per printer to the `topicName`s from its `printer` table (exact, one connection). `printer/eledio/#` would also match print jobs and `cmd` / `result`, so it needs filtering and is not recommended.

## 10. MSS implementation

Conventions followed: schema-first GraphQL (`schema.graphql` → `npm run codegen` → resolvers), English `"""descriptions"""`, Drizzle schema + generated SQL migrations (`npm run db-update:<stage>`) and hand-written ones (`npm run db-custom-migration <name>`), services in `src/services/*.service.ts`, permissions in `src/permissions/rules.ts`, Czech user-facing error messages with `extensions.code`.

### 10.1 Database

`BE/src/db/schema.ts`, `printerTable` — all new columns nullable, no defaults, so existing rows and the current code keep working:

```ts
export const printerTable = pgTable(
    "printer",
    {
        id: serial("id").primaryKey(),
        name: text("name").notNull(),
        topicName: text("topicName").notNull().unique(), // MQTT topic, also identifies the printer-tsc service
        hall: text("hall"),
        area: text("area"),
        labelsCapacity: integer("labelsCapacity"), // labels on a full roll (pcs)
        ribbonCapacityM: integer("ribbonCapacityM"), // ribbon on a full roll (m), TSC only
        labelsBaseline: integer("labelsBaseline"), // service counters.labelsPrinted when the current roll was loaded
        ribbonBaselineMm: integer("ribbonBaselineMm"), // service counters.ribbonMm when the current ribbon was loaded
        mediaChangeHandledAt: timestamp("mediaChangeHandledAt", {withTimezone: true}), // lastMediaChange.ts already confirmed or dismissed
    }
);
```

`printHistoryTable` — new columns:

```ts
        confirmedAt: timestamp("confirmedAt", {withTimezone: true}), // time of the confirmPrint call, null = not confirmed
        labelId: integer("labelId"),
        itemId: integer("itemId"),
        printJobId: uuid("printJobId"), // shared by the copies of one printLabel / repeatPrint call; null = row created before the column
    },
    (table) => ({
        // existing PrinterFk, UserFk
        LabelFk: foreignKey({
            columns: [table.labelId],
            foreignColumns: [labelTable.id],
        }).onDelete("set null"),
        ItemFk: foreignKey({
            columns: [table.itemId],
            foreignColumns: [itemTable.id],
        }).onDelete("set null"),
    })
```

`uuid` is added to the `drizzle-orm/pg-core` import. `on delete set null` keeps the history when a label or item is deleted; `printerId` keeps its existing cascade.

Writers:

| Code | Change |
|---|---|
| `label.service.ts::sendLabelToPrint` | takes `labelId`, `itemId`, `printJobId` and inserts them |
| `label.service.ts::printLabel` | `const printJobId = randomUUID()` once per call; passes `label.id`, `itemId` (may be null for an item-type-only print) and `printJobId` to every copy. Covers `printLabel`, `printLabelV2`, `addItems`, `addSnHolders` and work operations, which all call this function |
| `label.service.ts::repeatPrint` | one new `printJobId` per call; copies `labelId` / `itemId` from the source rows |
| `printer.service.ts::updatePrintHistoryState` | `.set({state, note, confirmedAt: new Date()})` |
| `printer.service.ts::updatePrinter` / `addPrinter` | write `hall`, `area`, `labelsCapacity`, `ribbonCapacityM` when present in the input (`undefined` = unchanged, `null` = cleared); catch the unique violation on `topicName` (Postgres `23505`) and throw `GraphQLError("Tiskárna s tímto topicem už existuje", {extensions: {code: "BAD_USER_INPUT"}})` |

`UserPrivileges` lives in the `user.privileges` jsonb column, so the new privilege `printerOperate` (§10.8) needs no schema change.

Migrations, in this order (numbers follow `origin/main`, whose last is `0083_add_active_customer`):

1. `0084_check_printer_topic_unique.sql` — custom (`npm run db-custom-migration check_printer_topic_unique`), run before the constraint so the failure says what to fix:

   ```sql
   DO $$
   BEGIN
       IF EXISTS (SELECT 1 FROM "printer" GROUP BY "topicName" HAVING count(*) > 1) THEN
           RAISE EXCEPTION 'printer.topicName has duplicates, fix them before the unique constraint: SELECT "topicName", array_agg(id) FROM "printer" GROUP BY 1 HAVING count(*) > 1';
       END IF;
   END $$;
   ```

   Run the `SELECT` on dev and prod before deploying; duplicates are resolved by hand (rename or delete the extra printer).
2. `0085_<generated>.sql` — `npm run db-update:<stage>` after the `schema.ts` change: the new `printer` and `printHistory` columns, the two foreign keys and `CONSTRAINT "printer_topicName_unique" UNIQUE("topicName")`. Check the SQL: all columns are new, none is a rename.
3. `0086_backfill_print_history_label_item.sql` — optional, custom. Fills old rows from `labelUrl` (`/api/label?label=<id>&itemId=<id|null>&itemTypeId=<id>`, `label.service.ts:240`); ids that no longer exist stay `null`:

   ```sql
   UPDATE "printHistory" ph SET "labelId" = l.id
   FROM "label" l
   WHERE ph."labelId" IS NULL AND l.id = substring(ph."labelUrl" from '[?&]label=(\d+)')::integer;

   UPDATE "printHistory" ph SET "itemId" = i.id
   FROM "item" i
   WHERE ph."itemId" IS NULL AND i.id = substring(ph."labelUrl" from '[?&]itemId=(\d+)')::integer;
   ```

   `printJobId` and `confirmedAt` are not backfilled: old rows are one-copy jobs, and their confirm time is unknown.
4. `0087_grant_printer_operate.sql` — custom, keeps today's access for the users who see `/printer` now (§10.8):

   ```sql
   UPDATE "user" SET "privileges" = coalesce("privileges", '{}'::jsonb) || '{"printerOperate": true}'::jsonb
   WHERE ("privileges"->>'masterDataUpdate')::boolean IS TRUE;
   ```

Rollback: the columns are nullable and unused by the old code, so the previous Lambda version runs on the new schema; dropping them is a separate, explicit migration.

### 10.2 GraphQL schema

Additions to `BE/schema.graphql`:

```graphql
"""Label printer. Print jobs are sent to it as MQTT messages on its topic."""
type Printer {
    id: Int!
    name: String!
    """MQTT topic the printer listens on; unique. The printer-tsc service publishes its state on <topicName>/status and <topicName>/service"""
    topicName: String!
    """Hall the printer stands in (free text)"""
    hall: String
    """Area within the hall (free text)"""
    area: String
    """Labels on a full roll (pcs); null = not tracked"""
    labelsCapacity: Int
    """Ribbon on a full roll (m), TSC only; null = not tracked"""
    ribbonCapacityM: Int
    """Service counter counters.labelsPrinted when the current label roll was loaded, set by confirmPrinterMediaChange"""
    labelsBaseline: Int
    """Service counter counters.ribbonMm when the current ribbon was loaded, set by confirmPrinterMediaChange"""
    ribbonBaselineMm: Int
    """Time of the last roll change detection (PrinterSnapshot.lastMediaChange.ts) the user confirmed or dismissed"""
    mediaChangeHandledAt: DateTime
    history(limit: Int, offset: Int): PrintHistoryPage
    """Print jobs (copies of one print call grouped by PrintHistory.printJobId), newest first"""
    printJobs(limit: Int, offset: Int): PrintJobPage
}

"""Record of one printed label"""
type PrintHistory {
    # existing fields unchanged
    """Time the printer confirmed the label (printed or failed); null = not confirmed yet"""
    confirmedAt: DateTime
    """Label template that was printed; null for old records or a deleted label"""
    labelId: Int
    label: Label
    """Item the label was printed for; null when printed for an item type only, for old records or a deleted item"""
    itemId: Int
    item: Item
    """Identifier shared by the copies sent by one printLabel / printLabelV2 / repeatPrint call; null for old records"""
    printJobId: String
}

"""Copies sent by one print call (PrintHistory rows with the same printJobId). An old record without printJobId is a job of its own."""
type PrintJob {
    """PrintHistory.printJobId; null for an old record"""
    printJobId: String
    """Time the first copy was sent"""
    timestamp: DateTime!
    """Time of the last confirm; null while no copy is confirmed"""
    confirmedAt: DateTime
    user: User
    label: Label
    item: Item
    """Number of copies"""
    quantity: Int!
    """Copies confirmed as printed (state 1)"""
    done: Int!
    """Copies confirmed as failed (state 2)"""
    failed: Int!
    """Distinct notes of the failed copies (keys of the printer service)"""
    notes: [String!]!
    """The copies, oldest first"""
    history: [PrintHistory!]!
}

type PrintJobPage {
    jobs: [PrintJob!]!
    totalRecords: Int
}

input PrinterUpdate {
    name: String!
    """MQTT topic the printer listens on; must be unique"""
    topicName: String!
    """Omitted = unchanged, null = cleared (same for the other optional fields)"""
    hall: String
    area: String
    labelsCapacity: Int
    ribbonCapacityM: Int
}

"""Live state of a printer, read from the retained MQTT messages of its printer-tsc service, see getPrinterStatuses"""
type PrinterStatus {
    printerId: Int!
    topicName: String!
    """Liveness of the service (<topicName>/service); null = no message, the service never connected with this topic"""
    service: PrinterService
    """Last status snapshot (<topicName>/status); null = no message"""
    snapshot: PrinterSnapshot
    """snapshot.lastMediaChange is newer than Printer.mediaChangeHandledAt: confirm or dismiss it with confirmPrinterMediaChange"""
    mediaChangePending: Boolean!
    """Estimated labels left: labelsCapacity - (counters.labelsPrinted - labelsBaseline); null without capacity, baseline or snapshot, or when the counter is below the baseline. Can be negative."""
    labelsLeft: Int
    """Estimated ribbon left (m), TSC only, computed like labelsLeft from counters.ribbonMm"""
    ribbonLeftM: Float
}

type PrinterService {
    """false after a graceful shutdown or from the Last Will (crash, network loss)"""
    online: Boolean!
    version: String
    """Time of the (re)connect or shutdown; null in the Last Will"""
    ts: DateTime
}

type PrinterSnapshot {
    """Time of the snapshot (heartbeat)"""
    ts: DateTime!
    """Last status query succeeded"""
    reachable: Boolean!
    """Time of the last successful status query; null = none since the service started"""
    lastSeen: DateTime
    """tsc or brother_ql"""
    type: String!
    model: String
    serial: String
    firmware: String
    """Raw ESC!? status byte (TSC)"""
    statusCode: Int
    """Error/state keys, worst first"""
    flags: [String!]!
    """paper_low, ribbon_low (TSC)"""
    warnings: [String!]!
    """Time the current reachable + flags combination first appeared"""
    since: DateTime!
    counters: PrinterCounters!
    """Last suspected roll change; null = none yet"""
    lastMediaChange: PrinterMediaChange
    """Media of the last printed job (TSC)"""
    lastMedia: PrinterMedia
}

type PrinterCounters {
    """Printer lifetime label counter (TSC); null = not reported"""
    labelsTotal: Int
    """Printer lifetime mileage in metres (TSC); null = not reported"""
    mileageM: Int
    """Labels printed by the service (never reset)"""
    labelsPrinted: Int!
    """Ribbon used by the service in mm (TSC, never reset)"""
    ribbonMm: Int!
}

type PrinterMediaChange {
    ts: DateTime!
    """head_closed, paper_restored, paper_jam_cleared or ribbon_restored"""
    cause: String!
    """Service counters at the change; labelsTotal and mileageM are null"""
    counters: PrinterCounters!
}

type PrinterMedia {
    widthMm: Float!
    heightMm: Float!
    gapMm: Float!
}

enum PrinterRestartTarget {
    """Restart the printer (TSC ESC!C, Brother USB reset)"""
    PRINTER
    """Restart the printer-tsc service process"""
    SERVICE
}

enum PrinterCommandStatus {
    """The service carried the command out"""
    OK
    """The service reports a failure, see PrinterCommandResult.error"""
    ERROR
    """The service accepted the command, the result did not arrive in time (always for restart of the SERVICE)"""
    RECEIVED
    """The service did not accept the command within 5 s (not running)"""
    NO_RESPONSE
}

type PrinterCommandResult {
    """request_id of the MQTT command"""
    requestId: String!
    status: PrinterCommandStatus!
    """Failure reported by the service (a note key or an English message), only with ERROR"""
    error: String
    """Time of the last message from the service"""
    ts: DateTime
}

type Query {
    """
    Live state of the printers (all, or the given ids) from MQTT: one broker connection reads the retained
    <topicName>/status and <topicName>/service messages of every printer. Takes about 2 s.
    """
    getPrinterStatuses(ids: [Int!]): [PrinterStatus!]!
}

type Mutation {
    """Restarts the printer or its service (MQTT command restart). Needs the privilege printerOperate."""
    restartPrinter(id: Int!, target: PrinterRestartTarget = PRINTER): PrinterCommandResult!
    """Prints a test label made by the service; it creates no print record. Needs the privilege printerOperate."""
    testPrint(id: Int!): PrinterCommandResult!
    """Makes the service probe the printer and publish its status now. Needs the privilege printerOperate."""
    refreshPrinterStatus(id: Int!): PrinterCommandResult!
    """
    Confirms a new roll: the baseline becomes the service counters at the roll change detection ts
    (PrinterSnapshot.lastMediaChange.ts), or the current counters when ts is null (roll changed without detection).
    labelsCapacity / ribbonCapacityM replace the stored capacity when given. dismiss = the detection was no roll
    change: only mediaChangeHandledAt is set. Needs the privilege printerOperate.
    """
    confirmPrinterMediaChange(id: Int!, ts: DateTime, labelsCapacity: Int, ribbonCapacityM: Int, dismiss: Boolean): Printer!
}

type UserPrivileges {
    """Operate printers: restart, test print, status refresh, roll changes, repeat print; see the Tiskárny page"""
    printerOperate: Boolean
}

input UserPrivilegesInp {
    printerOperate: Boolean
}
```

(`type Query` / `type Mutation` / `UserPrivileges` / `UserPrivilegesInp` blocks show only the added fields.) Field resolvers: `PrintHistory.label` (`gelLabel`), `PrintHistory.item` (item by id), `Printer.printJobs` (§10.9). `printJobs` groups in SQL:

```sql
SELECT coalesce("printJobId"::text, 'row-' || id) AS job, min("timestamp") AS "timestamp", max("confirmedAt") AS "confirmedAt",
       count(*) AS quantity, count(*) FILTER (WHERE state = 1) AS done, count(*) FILTER (WHERE state = 2) AS failed
FROM "printHistory" WHERE "printerId" = $1
GROUP BY job ORDER BY min("timestamp") DESC LIMIT $2 OFFSET $3
```

then loads the rows of the returned jobs in one query. `user`, `label`, `item` of a job are those of its first row (all copies share them).

### 10.3 Reading statuses (`getPrinterStatuses`)

New `src/services/printerStatus.service.ts` (MQTT helpers shared with §10.4):

1. Load the printers (`ids` or all). No printers → `[]` without connecting.
2. Connect once: `mqtt.connectAsync(MQTT_BROKER_URL, {username: MQTT_USERNAME, password: MQTT_PASSWORD, connectTimeout: 5_000, reconnectPeriod: 0})`, the same options as `connectToO2Broker` (`simCard.service.ts:101-113`). Not reachable → `GraphQLError("MQTT broker není dostupný", {extensions: {code: "EXTERNAL_ERROR", http: {status: 502}}})`.
3. Register the `message` handler first, then one `subscribeAsync` with `<topicName>/status` and `<topicName>/service` of every printer, QoS 1. A topic the broker refuses (granted QoS 128) is logged once (missing ACL) and treated as no message.
4. Collect until every subscribed topic delivered a message or `PRINTER_STATUS_TIMEOUT_MS = 2_000` after the SUBACK, whichever is first. The broker sends retained messages right after the SUBACK, so a printer whose topic has none simply never answers; 2 s covers the delivery of all retained messages without waiting long for those.
5. `unsubscribe` and `endAsync()` in `finally`, as in `simCard.service.ts:240-249`.
6. Merge per printer by the exact topic string (not by the payload's `topicName`):
   - Empty payload (cleared retained message) or invalid JSON → no message (log invalid JSON).
   - `/service`: `{online: serviceOnline, version: serviceVersion ?? null, ts: ts ?? null}`. No message → `service: null`.
   - `/status`: snapshot as received; missing optional keys → `null` / `[]`. No message → `snapshot: null`.
   - `mediaChangePending`, `labelsLeft`, `ribbonLeftM` from the DB row and the snapshot (§10.7).
7. Return one `PrinterStatus` per printer, in `getPrinters` order.

Results by case:

| Broker has | `service` | `snapshot` | FE shows (§10.5) |
|---|---|---|---|
| nothing | `null` | `null` | Neznámý stav — service never connected with this topic (wrong topic, not deployed) |
| `/service` true + `/status` | `online: true` | snapshot | flags |
| Last Will (`serviceOnline: false`, no `ts`) + `/status` | `online: false, ts: null` | last snapshot | Služba neběží, Bez odezvy since `snapshot.ts` |
| graceful shutdown + `/status` | `online: false, ts` | last snapshot | Služba neběží, Bez odezvy since `snapshot.ts` |
| `/service` only | set | `null` | service just started, first probe pending → Stav neznámý |

Lambda budget: the GraphQL endpoint is an API Gateway HTTP API that cuts requests off after 30 s (`simCard.service.ts:78-80`; the function timeout is 60 s, `serverless.yml:85`). The status read takes ≤ 5 s connect + 2 s collect.

### 10.4 Commands (`restartPrinter`, `testPrint`, `refreshPrinterStatus`)

Shared `sendPrinterCommand(printer, cmd, extra?)` in `printerStatus.service.ts`, modelled on `queryO2Command` (`simCard.service.ts:185-250`) but keeping the `received` message:

1. `deadline = start + PRINTER_COMMAND_TIMEOUT_MS (25_000)`, so the mutation ends before the 30 s API Gateway limit.
2. Connect (as §10.3), register the `message` handler, `subscribeAsync("<topicName>/result", {qos: 1})`. SUBACK 128 → `GraphQLError("Chybí oprávnění na MQTT topic …/result", {extensions: {code: "EXTERNAL_ERROR"}})`.
3. `requestId = randomUUID()`; `publishAsync("<topicName>/cmd", JSON.stringify({request_id: requestId, cmd, ...extra}), {qos: 1, retain: false})` — awaits the broker's PUBACK.
4. Ignore results with another `request_id`.
5. Wait for `received` up to `PRINTER_RECEIVED_TIMEOUT_MS = 5_000` after the publish. None → `{status: NO_RESPONSE}`. An `error` before `received` (invalid command, or `busy`: another command running / print jobs pending for a service restart) → `{status: ERROR, error}`.
6. `restart` with `target: "service"` → return `{status: RECEIVED}` right after `received`.
7. Otherwise wait for `ok` / `error` until the deadline: `ok` → `OK`, `error` → `ERROR` with `error`; deadline → `RECEIVED`.
8. `finally`: unsubscribe, `endAsync()`.

| Mutation | MQTT command |
|---|---|
| `restartPrinter(id, target: PRINTER)` | `{cmd: "restart"}` |
| `restartPrinter(id, target: SERVICE)` | `{cmd: "restart", target: "service"}` |
| `testPrint(id)` | `{cmd: "test_print"}` |
| `refreshPrinterStatus(id)` | `{cmd: "refresh_status"}`; the FE refetches `getPrinterStatuses` after `OK` |

Unknown printer id → `GraphQLError("Printer with ID … not found", {extensions: {code: "NOT_FOUND"}})`, as `updatePrinter`. The service-side times (§8) fit the deadline: every final result comes within 23 s of the command reaching the service, except a `test_print` that already started printing, which then ends as `RECEIVED`.

### 10.5 Derived status for the FE

The FE derives the primary tag per printer, first matching rule wins:

| # | Condition | Severity | Text | "Bez odezvy N min" from |
|---|---|---|---|---|
| 1 | `service == null && snapshot == null` | `secondary` | Neznámý stav | — |
| 2 | `service.online == false` | `secondary` | Služba neběží | `snapshot.ts`, else `service.ts`, else none |
| 3 | `snapshot == null`, or `now − snapshot.ts > 5 min` | `secondary` | Stav neznámý | `snapshot.ts` if set |
| 4a | `snapshot.reachable == false` and `"restarting"` in `snapshot.flags` | `info` | Restartuje se | — |
| 4 | `snapshot.reachable == false` | `secondary` | Offline | `snapshot.lastSeen` (persisted by the service, survives its restarts); `null` only if the printer was never seen → "Nikdy neodpověděla" |
| 5 | any `flags` / `warnings` | worst severity of all keys (§10.6) | text of the worst key | — |
| 6 | otherwise | `success` | Online | — |

- Rule 4: after a service restart while the printer is off, `lastSeen` is the persisted value, up to 10 min older than the real last answer (§5).
- Rule 3 catches a service that is connected but no longer publishes (hung status thread, heartbeat disabled); 5 min = 5 heartbeats at the 60 s default.
- Secondary lines: the remaining flags and warnings with their texts; with rules 2–4 the last known flags are not shown (they may be stale).
- Order, worst first: `danger` > `warning` > `info` > `success`; `secondary` (rules 1–4) replaces everything else.
- `mediaChangePending` adds a `warning` line "Potvrďte výměnu role" with a button (§10.7).
- Polling: `getPrinterStatuses` every 30 s while the page is open and the browser tab is visible, plus a refetch after every command. The service heartbeat is 60 s, so faster polling shows nothing new; each poll costs one Lambda call of about 2 s.

### 10.6 Keys, severities and texts

One FE map (e.g. `FE/src/pages/printers/printerKeys.ts`) used for `flags`, `warnings`, `note` and the media change cause. `note` may hold several keys comma-joined: split on `,`, translate each, join with `, `. An unknown key is shown as it is with severity `danger` in a note and `warning` in flags.

| Key | Where | Severity | Text |
|---|---|---|---|
| `printing` | flag (TSC) | `success` | Tiskne |
| `restarting` | flag (with `reachable: false`) | `info` | Restartuje se |
| `pause` | flag, note (TSC) | `info` | Pozastaveno |
| `head_opened` | flag, note | TSC `info`, Brother `warning` | TSC: Otevřená hlava; Brother: Otevřený kryt |
| `busy` | flag (Brother); command `error` (another command running, print in progress) | `info` | Zaneprázdněna; command: Tiskárna je zaneprázdněná, zkuste to znovu |
| `paper_low` | warning (TSC) | `warning` | Docházejí štítky |
| `ribbon_low` | warning (TSC) | `warning` | Dochází páska |
| `out_of_paper` | flag, note | `danger` | Došly štítky |
| `out_of_ribbon` | flag, note (TSC) | `danger` | Došla páska |
| `paper_jam` | flag, note (TSC) | `danger` | Zaseknutý papír nebo došly štítky (TC300 reports an empty roll this way) |
| `replace_media` | flag, note (Brother) | `danger` | Vyměňte štítky |
| `cutter_jam` | flag, note (Brother) | `danger` | Zaseknutý nůž |
| `communication_error` | flag, note (Brother) | `danger` | Chyba komunikace |
| `other_error` | flag, note | `danger` | Chyba tiskárny (zkontrolujte pásku) — the TC300 reports a missing ribbon only this way |
| `unreachable` | note; command `error` (restart) | `danger` | Tiskárna nedostupná |
| `image_fetch_failed` | note | `danger` | Nepodařilo se stáhnout štítek |
| `restart_timeout` | command `error` (restart) | `danger` | Tiskárna po restartu nenaběhla, zkontrolujte napájení |
| `unsupported_size:WxH` | note; command `error` (test_print) | `danger` | Nepodporovaný rozměr W×H px |
| `image_size_mismatch` | note | `danger` | Štítek má jiný rozměr než tiskárna |
| `head_closed` | `lastMediaChange.cause` | — | Zavřena hlava |
| `paper_restored` | `lastMediaChange.cause` | — | Doplněny štítky |
| `paper_jam_cleared` | `lastMediaChange.cause` | — | Odstraněna chyba papíru |
| `ribbon_restored` | `lastMediaChange.cause` | — | Doplněna páska |

Print history state column: `Created` → `info` "Odesláno" (older than 10 min: `warning` "Bez potvrzení"), `Done` → `success` "Vytištěno", `Error` → `danger` "Chyba" + translated note.

### 10.7 Roll change and consumables

Derived in `getPrinterStatuses` (DB row + snapshot):

- `mediaChangePending = lastMediaChange != null && (mediaChangeHandledAt == null || lastMediaChange.ts > mediaChangeHandledAt)`, compared as instants.
- `labelsLeft = labelsCapacity − (counters.labelsPrinted − labelsBaseline)` when all three are set and `counters.labelsPrinted ≥ labelsBaseline`; otherwise `null`. A counter below the baseline means the service lost its state file: the FE shows "neznámo" until the next roll confirmation.
- `ribbonLeftM = ribbonCapacityM − (counters.ribbonMm − ribbonBaselineMm) / 1000`, same conditions, only for `type == "tsc"`.

`confirmPrinterMediaChange(id, ts, labelsCapacity, ribbonCapacityM, dismiss)`:

1. Load the printer (`NOT_FOUND`). Validate capacities > 0 (`BAD_USER_INPUT`).
2. Read the printer's status with §10.3 (one printer). The baseline always comes from the broker, never from the client. No snapshot → `GraphQLError("Stav tiskárny není k dispozici", {extensions: {code: "EXTERNAL_ERROR"}})`.
3. With `ts`:
   - `snapshot.lastMediaChange?.ts != ts` → `GraphQLError("Detekce výměny role se mezitím změnila, načtěte stav znovu", {extensions: {code: "BAD_USER_INPUT"}})`.
   - `mediaChangeHandledAt ≥ ts` → return the printer unchanged (repeated click).
   - `dismiss` → set `mediaChangeHandledAt = ts` only.
   - else set `labelsBaseline = lastMediaChange.counters.labelsPrinted`, `ribbonBaselineMm = lastMediaChange.counters.ribbonMm`, `labelsCapacity = labelsCapacity ?? current`, `ribbonCapacityM = ribbonCapacityM ?? current`, `mediaChangeHandledAt = ts`.
4. Without `ts` (manual "Nová role", e.g. a roll changed without a detection): `dismiss` is not allowed (`BAD_USER_INPUT`); baseline = current `snapshot.counters`, capacities as above, `mediaChangeHandledAt = lastMediaChange?.ts ?? current` so an older pending detection is consumed too.
5. One `UPDATE … RETURNING`, return the printer.

Using the counters at the detection (not at the confirmation) counts the labels printed between the roll change and the confirmation against the new roll.

### 10.8 Privileges

New privilege `printerOperate`, independent of `masterDataUpdate`:

| Where | Change |
|---|---|
| `schema.graphql` | `printerOperate: Boolean` in `UserPrivileges` and `UserPrivilegesInp`; add "printers: printerOperate" to the `UserPrivileges` description, which lists the exceptions to `masterDataUpdate` |
| DB | none (`user.privileges` is jsonb); migration `0087` grants it to the users with `masterDataUpdate` |
| `src/permissions/rules.ts` | `restartPrinter`, `testPrint`, `refreshPrinterStatus`, `confirmPrinterMediaChange`: `hasPrivilege("printerOperate")`; `repeatPrint: or(hasPrivilege("masterDataUpdate"), hasPrivilege("printerOperate"))` (today it falls under `"*"` = `masterDataUpdate`). `getPrinterStatuses` needs only a login (`Query."*"`). `addPrinter` / `updatePrinter` / `deletePrinter` stay `masterDataUpdate` |
| FE `Users.tsx` | column + checkbox `printerOperate`, and add it to the `privileges` object of `updateUser` / `addUser` (`Users.tsx:83-121`) — that object replaces the whole jsonb, so a field missing there is dropped on save |
| FE fragments | `printerOperate` in `GetLoggedUser.graphql` and `GetUsers.graphql` |

Users get privileges through the Users page (`updateUser`, privilege `userUpdate`). In an operator session (394c705, `session.service.ts:14-23`) the privileges of the operator and the device account are merged, so a terminal account with `printerOperate` lets every operator logged in on it operate printers. No code change is needed for that.

### 10.9 Printer delete and topic change

`deletePrinter` (`printer.service.ts:107`): after the row is deleted (print history cascades), connect and publish an empty retained message (`""`, `{qos: 1, retain: true}`) to `<topicName>/status` and `<topicName>/service`; this removes them from the broker. A failure is logged and does not fail the mutation. `updatePrinter` does the same for the old topic when `topicName` changes. A service still running with that topic publishes them again; stop or reconfigure it first.

### 10.10 Broker ACL

Who configures the broker `mqtt.eledio.org` and its ACL is not recorded in `mss-backend`, `mss-frontend` or `label-printer-ansible`: unknown. MQTT ACL patterns (`+`, `#`) can't express "any depth ending in `/cmd`", so the rules are per prefix (MSS) and per printer (services). Mosquitto syntax:

```
# MSS (MQTT_USERNAME, "erp" in BE/README.md): jobs, commands, status reads, clearing retained topics
user erp
topic readwrite printer/#

# one user per printer service, here tsc_03
user tsc_03
topic read  printer/eledio/lab/03
topic read  printer/eledio/lab/03/cmd
topic write printer/eledio/lab/03/status
topic write printer/eledio/lab/03/service
topic write printer/eledio/lab/03/result
```

- A printer user must not write `<topicName>` (jobs) or `<topicName>/cmd`, and must not read other printers' topics. With one shared user for all printers this can't be enforced; per-printer users are required for that.
- The Last Will topic `<topicName>/service` needs write access too (the broker checks it at CONNECT), and read access: the service subscribes to it to overwrite a late Last Will.
- The client id is `printer-` + 15 hex characters (fixed per topic); a broker that restricts client ids must allow that pattern.
- MSS needs: write `<topicName>` and `<topicName>/cmd`, read `<topicName>/status`, `/service`, `/result`, write retained `/status` and `/service` (delete). Under `printer/#` this is one rule.

Verified on `tsc_03` (2026-12-06): the printer's MQTT user may publish `/status`, `/service`, `/result` and receive `/cmd`. Not verified: the MSS user's access to `/status`, `/service`, `/result`, `/cmd`, and that the `topicName` values in the MSS DB equal the deployed ones in §9.

### 10.11 Frontend

Page `/printer` (`Printers.tsx`):

- Route and menu: visible with `masterDataUpdate || printerOperate` (`App.tsx:190,343-345`). Inline edit, add and delete only with `masterDataUpdate`; Restart, Tisk, roll dialog and "Opakovat tisk" only with `printerOperate`.
- Queries: `getPrinters` (DB fields) once, `getPrinterStatuses` polled (§10.5), merged by `printerId`.
- Columns as in §1. Stav: primary `Tag` + secondary lines + "Bez odezvy N min". Spotřební materiál: `labelsLeft / labelsCapacity ks` and `ribbonLeftM / ribbonCapacityM m` with bars (≥ 50 % `success`, ≥ 15 % `warning`, else `danger`); `null` → "—". Model: `snapshot.model`.
- Inline edit adds Hala, Oblast, Kapacita štítků (ks), Kapacita pásky (m).
- Filters: hall (dropdown of the values in the table), status (primary severity: OK / Upozornění / Chyba / Offline), model; client-side.
- Legend: the severities with their meaning (Online, info, upozornění, chyba, offline / služba neběží).
- Akce: Restart (menu: tiskárna / služba, confirm dialog), Tisk (test print), Obnovit stav, history (expand). Result toast: `OK` success, `ERROR` error with the translated `error`, `RECEIVED` info "Odesláno, výsledek neznámý", `NO_RESPONSE` error "Služba tiskárny neodpovídá".
- Roll dialog, opened by the `mediaChangePending` line or a "Nová role" button: shows cause (§10.6) and time, capacity inputs prefilled from the printer; buttons "Nová role" (`confirmPrinterMediaChange(id, ts, capacities)`), "Nebyla výměna" (`dismiss: true`, only with a detection).

Expanded row: `Printer.printJobs(limit: 5)` — time, `label.name`, `quantity` (with `done` / `failed` when not all printed), `item.serialNumber`, state tag (§10.6) with translated `notes`, preview (`labelUrl` of the first copy).

Page `/printer/:id` (`PrintHistory.tsx`): switch to `printJobs` (paginated by jobs, so the copies of one job never split across pages), one row per job with Množství; the row expands to its copies with per-copy state, note, `confirmedAt` and "Opakovat tisk". Translate `note` (§10.6) instead of printing it raw.

`GET /api/label` stays public (338b192 restricted only template rendering), so the printer service and the label preview keep fetching images as before.

## 11. Decisions

1. Transport: MQTT topics (no REST endpoints). MSS reads retained statuses on demand (no persistent subscriber).
2. Toner / office printers: separate service, not implemented now.
3. Brother QL: deployed printers are USB only. Network (`tcp://`) Brother printing works, but with `reachable` only from a TCP connect (no flags), without restart and without confirm of real success (§4).
4. Last Will on `<topicName>/service`, not on `/status` (the will is fixed at CONNECT and would overwrite the last heartbeat); `serviceOnline` lives only on `/service`.
5. `note` and `flags` are English keys; MSS translates (§10.6).
6. Naming follows MSS: `topicName`, `PrintHistory`, `PrintState`, `Tag` severities; commands follow the O2 SIM worker (`<topicName>/result`, `request_id`, `status: received|ok|error`).
7. Label description / serial number: new nullable FK columns `printHistory.labelId` → `label.id` and `printHistory.itemId` → `item.id`, filled by `printLabel` / `printLabelV2` / `repeatPrint`. Optional one-off backfill of old rows from `labelUrl` (§10.1).
8. Grouping copies: `printHistory.printJobId`, one id shared by the rows of one print call. Quantity = row count of the group; state and note stay per copy.
9. Test print stays the service `test_print` command: no `printHistory` row, no confirm.
10. Consumables are estimated (exact remaining counts are not available from TSC / Brother QL).
11. Restart / Tisk privilege: new privilege `printerOperate` (`UserPrivileges` + `UserPrivilegesInp` + permission rules; stored in the `user.privileges` jsonb), independent of `masterDataUpdate`.
12. MSS implementation choices in §10, confirmed 2026-12-10: `printJobId` is set in `printLabel`, so every print path gets one (`repeatPrint`: new id per call, copies `labelId` / `itemId`); statuses come from a separate `getPrinterStatuses(ids)` query; history is grouped server-side (`Printer.printJobs`); command outcomes are a result enum, not GraphQL errors; `confirmPrinterMediaChange` reads counters from the broker, rejects a `ts` mismatch, is idempotent, `ts = null` starts a roll from the current counters; snapshots older than 5 min are stale; `printerOperate` also gates `confirmPrinterMediaChange` and `repeatPrint` (`masterDataUpdate` or `printerOperate`), `/printer` is visible with either privilege, editing stays `masterDataUpdate`, migration 0087 grants `printerOperate` to every `masterDataUpdate` user; a `topicName` change clears the old topic's retained messages; Czech texts and the 10 min "Bez potvrzení" rule as in §10.6.

### Open

1. Broker ACL (§10.10): who maintains it, whether the printers have per-printer users, and the MSS user's access to the new topics. The `topicName` values in the MSS DB must equal the deployed ones in §9.
