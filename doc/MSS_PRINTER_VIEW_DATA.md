# Spec: data the printer service provides to MSS for the "Tiskárny" view

Status: draft — data collection. Implementing the view in MSS is out of scope, but the MSS changes the data depends on are listed in §10.

Prototype of the view: <https://claude.ai/code/artifact/e5e468ca-01ef-4088-9e34-8bd3c97ae31d>

Checked against `mss-backend` and `mss-frontend` (`main`, 2026-12-06). References `BE/…` and `FE/…` point into those repos.

## 1. The view

MSS already has a page `/printer` titled "Tiskárny" (columns ID, Název, Topic; inline edit; gated by `masterDataUpdate`, `FE/src/pages/printers/Printers.tsx`, `FE/src/App.tsx:338`). The view described here **extends that page**, it is not a new one.

A table of printers with filters (hall, status, model), a status legend and these columns:

| Column | Content |
|---|---|
| Tiskárna | `Printer.name` |
| Stav | primary status tag + optional secondary lines (severity, see §5) |
| Umístění | hall + area (sortable) |
| Spotřební materiál | labels on roll `n/total ks`, ribbon `n/total m` (TSC), or CMYK toner % (office printers) — bar colored ≥50 % `success`, ≥15 % `warning`, else `danger` |
| Model | printer model (sortable) |
| Akce | print history (expandable row), Restart, Tisk (test print) |

Expanded history row shows the last `PrintHistory` rows: `confirmedAt`, `Label.name`, `quantity`, `Item.serialNumber`. MSS today shows history on a separate paginated page `/printer/:id` (columns ID, Stav, Čas, Uživatel, Akce with preview and "Opakovat tisk", `FE/src/pages/print-history/PrintHistory.tsx:86-100`); the expanded row is a short preview of it, the page stays.

`getPrinters` takes no arguments (`BE/schema.graphql:290`). Status and model come from MQTT, not the DB, so filtering and sorting on them happen client-side (or in the resolver after merging).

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

Exists today: job publish to `topicName`, image fetch, print, `confirmPrint`. New: everything on `/status`, `/service`, `/cmd`, `/result`.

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
| `success / warning / danger / secondary / info` | PrimeReact `Tag` severity (`FE/src/components/item-tags/ItemTag.tsx:9-21`). |

"Roll" means the consumable (labels or ribbon) loaded in the printer.

## 3. Field ownership

| Field | Example | Source |
|---|---|---|
| `Printer.id`, `name`, `topicName` | `7`, `TSC-03`, `printer/eledio/lab/03` | **MSS** (exists). The service identifies itself by `topicName` (see §9). |
| `Printer.hall`, `Printer.area` | `Hala A`, `Osazování SMT` | **MSS**, new columns (§10) — printer doesn't know its location, MSS has no location concept today. |
| `model` | `TC300` | **Service** (status snapshot). TSC: `OUT GETSETTING$("SYSTEM","INFORMATION","MODEL")`. Brother: `config.printer.model`. |
| `flags`, `warnings` | `['head_opened']` → `[['success','Online'],['info','Otevřená hlava']]` | **Service** (see §5). MSS maps them to `Tag` severities and derives the primary tag. |
| offline duration | `Bez odezvy 14 min` | **Service** sends `lastSeen`; MSS computes duration. |
| labels left on roll | `812/1500` | **Estimated**: MSS holds `Printer.labelsCapacity` (new column), service reports consumption (see §6). |
| ribbon left on roll | `114/300 m` | **Estimated**, same as labels, `Printer.ribbonCapacityM`. TSC only. |
| toner CMYK | Konica Minolta C368 | **Not this service** — separate service (SNMP Printer-MIB `prtMarkerSuppliesLevel`), not implemented now. |
| `PrintHistory.confirmedAt` | `14:32` | **MSS**, new column. Today only `timestamp` = row creation (send time) exists (§7, §10). |
| `Label.name`, `Item.serialNumber` | `"AKM série, 40×20 mm"`, `AKM-772-410` | **MSS**, not linked to `PrintHistory` today. Recoverable only by parsing `labelUrl` (`/api/label?label=<id>&itemId=<id>&itemTypeId=<id>`, `BE/src/services/label.service.ts:232`) and joining `label` / item. Needs `PrintHistory.labelId` / `itemId` or a resolver (§10). |
| `quantity` | `120` | **MSS**, not stored on `PrintHistory` today. `printLabel` inserts `quantity` independent rows with identical `labelUrl` and no job id (`label.service.ts:236-241`). Needs `PrintHistory.printJobId` or `quantity` (§10). |
| `PrintHistory.note` | `paper_jam` | **Service** via `note` (see §7). |
| Restart / Tisk actions | buttons | **Service** — requires a new inbound command channel (see §8). |

## 4. Current state of the service (baseline)

- `printer_service/printers/tsc.py` `poll_health()` polls `ESC!?` every `health_poll_interval` (default 60 s) but only **logs** changes; nothing leaves the process.
- Known TSC status bits (`STATUS_BITS`): `head_opened` 0x01, `paper_jam` 0x02, `out_of_paper` 0x04, `out_of_ribbon` 0x08, `pause` 0x10, `printing` 0x20, `other_error` 0x80, plus "unreachable" on `OSError`.
- Brother QL: status (`errors[]`, `media_type`) is queried only right before a print, over USB. Brother QL printers are USB-only — no network (`tcp://`) Brother printers will be deployed.
- Outbound data today: only `POST /api/confirmPrint?id=&status=1|2&note=`, one call per printHistory row. `note` is `str(e)`.
- Single-column TSC and Brother confirm right after each label. Multi-column TSC confirms all ids of a composite only after the whole row prints, and jobs wait in the batching window first (`printer_service/worker.py:107-141`).
- One service instance = one printer; config has no printer identity besides `mqtt.topic`.
- Inbound: only the print topic is subscribed.

## 5. Status snapshot

### Transport

MQTT, reusing the existing broker connection (decided). Broker: `mqtts://mqtt.eledio.org:8883` (`BE/README.md:61`).

- Topic `<topicName>/status`, **retained**, QoS 1 (`<topicName>` = `mqtt.topic` = `Printer.topicName`).
- Published on every change and at least every `health_poll_interval` as heartbeat.
- Service liveness on a separate topic `<topicName>/service`, **retained**, QoS 1, so MSS can tell "service down" apart from "printer unreachable":
  - on every (re)connect: `{"topicName": "printer/eledio/lab/03", "serviceOnline": true, "serviceVersion": "0.1.0", "ts": "…"}`;
  - on graceful shutdown, before a clean disconnect: `{"topicName": "…", "serviceOnline": false, "ts": "…"}`;
  - MQTT Last Will (crash, network loss): `{"topicName": "…", "serviceOnline": false}` (no `ts`).
- The Last Will is on `/service`, not on `/status`: the broker fixes the will's payload at CONNECT, so a will on `/status` would replace the last heartbeat with a snapshot from connect time and lose its `ts` / `lastSeen`. On `/service` the last real snapshot stays retained on `/status`, and MSS computes "Bez odezvy N min" from `status.ts`. Similar to the O2 SIM worker's `simcard/status` will (`BE/src/services/simCard.service.ts:116-117`).

### How MSS reads it

The MSS backend runs only as Lambda functions (`BE/serverless.yml:84-115`); it has no long-running process and no MQTT subscriber. MSS reads statuses **on demand**: a new GraphQL resolver connects, subscribes to `<topicName>/status` and `<topicName>/service` of every `Printer` row in one connection (the topics have no common depth, see §9), collects the retained messages with a short timeout, disconnects and merges them with the `printer` rows by `topicName`. Precedent: `assertO2WorkerOnline` (`BE/src/services/simCard.service.ts:116-157`, 5 s timeout). The FE polls this resolver while the view is open; each load pays the retained-read latency.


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
    loop every health_poll_interval (heartbeat) and on change
        S->>P: ESC!? (TSC) / status request (Brother)
        P-->>S: status byte / errors[]
        S->>B: publish retained topicName/status (QoS 1)
    end
    loop while /printer is open (FE polling)
        F->>G: query printers with status
        G->>B: connect, subscribe topicName/status and topicName/service of each printer
        B-->>G: retained snapshots
        G->>G: wait ≤ timeout, disconnect, merge by topicName
        G-->>F: Printer rows + status
        F->>F: flags → Tag severity, lastSeen or status.ts → "Bez odezvy N min"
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
| `reachable` / `lastSeen` | last successful status query |
| `model`, `serial`, `firmware` | TSC `OUT "";GETSETTING$("SYSTEM","INFORMATION","MODEL"/"SERIAL"/"VERSION")` (`GETSETTING$` only returns data when wrapped in `OUT`), queried at startup. A key the printer doesn't answer is `null` and not asked again until restart (TC300 fw 2.13 on `tsc_03`: no serial). Brother: `model` from config, `serial` / `firmware` / `statusCode` `null` |
| `statusCode` | raw `ESC!?` byte (TSC) |
| `flags` | decoded error/state bits; Brother: normalized keys, see Brother mapping below |
| `warnings` | TSC `ESC!S` status byte #2: paper low (`A`), ribbon low (`B`) — firmware A2.08 EZD+ only |
| `since` | time the current status first appeared |
| `counters.labelsTotal` | TSC `OUT "";GETSETTING$("SYSTEM","RECORD","LABEL COUNTER")` (lifetime) |
| `counters.mileageM` | TSC `~!@` (lifetime, integer part). Unit not stated in the TSPL manual; `tsc_03` reports 60 at 1552 labels, consistent with metres — confirm on a known roll |
| `counters.labelsPrinted`, `counters.ribbonMm` | service-side monotonic counters, see §6 |
| `lastMediaChange` | last suspected roll change: time, cause, and service counters at that moment, see §6 |
| `lastMedia` | TSPL `SIZE`/`GAP` of the last printed job |

`serviceOnline` is not part of the status payload; its single source is `<topicName>/service`:

| Field (`/service`) | Meaning |
|---|---|
| `topicName` | as in status |
| `serviceOnline` | `true` while the service is connected, `false` after graceful shutdown or from the Last Will |
| `serviceVersion` | service version, only in the `true` message |
| `ts` | time of the (re)connect or shutdown; absent in the Last Will (fixed at CONNECT) |

### Severity mapping

Flags combine (e.g. `0x0B` = ribbon + jam + head open), so the service sends all flags; MSS picks the worst as the primary tag and lists the rest as secondary lines. Severities are PrimeReact `Tag` values. Order, worst first: `danger` > `warning` > `info` > `success`; offline (`secondary`) replaces everything else.

| Source | Severity | Suggested text |
|---|---|---|
| `0x00` normal, `0x20` printing | `success` | Online |
| `0x01` head_opened | `info` | Otevřená hlava |
| `0x10` pause | `info` | Pozastaveno |
| `ESC!S` paper low / ribbon low | `warning` | Docházejí štítky / páska |
| `0x04` out_of_paper, `0x08` out_of_ribbon | `danger` | Došlé štítky / páska (printing stopped) |
| `0x02` paper_jam, `0x80` other_error | `danger` | Zaseknutý papír / Chyba |
| no reply (`reachable: false`) | `secondary` | Offline + "Bez odezvy N min" from `lastSeen` |
| `serviceOnline: false` in `<topicName>/service` | `secondary` | Služba neběží + "Bez odezvy N min" from `status.ts` |

### Brother mapping

The service normalizes `brother_ql` `errors[]` strings (`brother_ql/reader.py`, `RESP_ERROR_INFORMATION_1_DEF` / `_2_DEF`) to flag keys, so MSS maps keys, not library strings:

| `brother_ql` string | Flag key | Severity | Suggested text |
|---|---|---|---|
| `No media when printing` | `out_of_paper` | `danger` | Došlé štítky |
| `End of media (die-cut size only)` | `out_of_paper` | `danger` | Došlé štítky |
| `Media cannot be fed (also when the media end is detected)` | `out_of_paper` | `danger` | Došlé štítky |
| `Replace media error` | `replace_media` | `danger` | Vyměňte štítky |
| `Tape cutter jam` | `cutter_jam` | `danger` | Zaseknutý nůž |
| `Cover opened while printing (Except QL-500)` | `head_opened` | `warning` | Otevřený kryt |
| `Printer turned off` | — (`reachable: false`) | `secondary` | Offline |
| `Transmission / Communication error`, `Expansion buffer full error`, `Communication buffer full error (not used)` | `communication_error` | `danger` | Chyba komunikace |
| `Main unit in use (QL-560/650TD/1050)` | `busy` | `info` | Zaneprázdněna |
| `Fan doesn't work (QL-1050/1060N)`, `System error`, others | `other_error` | `danger` | Chyba |

## 6. Consumables

Neither TSC nor Brother QL reports remaining labels or ribbon length. TSC reports only out / low (binary). The view's `n/total` is therefore an estimate:

- **MSS** stores roll capacity per printer: `Printer.labelsCapacity` (pcs) and `Printer.ribbonCapacityM`, entered when a roll is loaded. New columns (§10), edited on the existing `/printer` page.
- **Service** keeps persistent monotonic counters (never reset):
  - `labelsPrinted` += 1 per printed label. A multi-column print counts `cols` labels per row, including the blank cells of a partial row (unused columns stay blank, but the whole die-cut row is fed, so those stickers are consumed).
  - `ribbonMm` += (label height + gap) mm per printed **row**, not per label — a 6-up row uses ribbon once (TSC only).
  - Counters must survive service restart (persist to a small state file).
- **Roll change detection**: when `head_opened` → closed (`cause: "head_closed"`), `out_of_paper` clears (`"paper_restored"`) or `out_of_ribbon` clears (`"ribbon_restored"`), the service overwrites `lastMediaChange` in the status snapshot with the time, cause and current counter values, and persists it with the counters. No separate event stream — MSS does not have to listen to anything beyond the retained status.
- **MSS** stores the `lastMediaChange.ts` it has already handled (new column, §10). When the snapshot shows a newer one, the view asks the user to confirm the roll change (and its capacity). On confirmation MSS stores `lastMediaChange.counters` as the baseline for that roll in `Printer.labelsBaseline` / `ribbonBaselineMm` (new columns, §10). MSS has no background reader, so nothing happens automatically while the view is closed; the latest detection waits in the retained status.
- MSS computes `n = total − (counters.now − baseline)`, separately for labels and ribbon.
- Only the latest detection is kept. If several happen before MSS reads the status, the latest wins — which is the one that matters for the current roll. A head open without an actual roll change only produces a detection the user can dismiss; baseline stays as is.
- Lifetime counters (`labelsTotal`, `mileageM`) allow cross-checking the service's counters.

```mermaid
flowchart TD
    A["Printer state change<br/>head closed / paper restored / ribbon restored"] --> B["Service overwrites lastMediaChange<br/>{ts, cause, counters} and persists it"]
    B --> C["Retained topicName/status"]
    C --> D{"MSS reads status:<br/>lastMediaChange.ts > Printer.mediaChangeHandledAt?"}
    D -- no --> E["Show estimate<br/>n = capacity − (counters − baseline)"]
    D -- yes --> F["View asks user:<br/>new roll? capacity?"]
    F -- "confirm" --> G["Store baseline = lastMediaChange.counters<br/>capacity, mediaChangeHandledAt = ts"]
    F -- "dismiss (head open only)" --> H["mediaChangeHandledAt = ts<br/>baseline unchanged"]
    G --> E
    H --> E
```


## 7. Print history

MSS creates the `printHistory` row (`printerId, userId, labelUrl, width, height`, state `Created`) before it publishes the job (`BE/src/services/label.service.ts:194-213`, QoS 0, not retained). It does **not** link `Label.name`, `Item.serialNumber`, `quantity` or `confirmedAt` to the row — those need MSS changes (§3, §10).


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
    loop quantity times
        G->>D: insert printHistory (state Created, timestamp, labelUrl, …)<br/>new: labelId, itemId, printJobId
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
    C->>D: update state, note — new: confirmedAt = now
    F->>G: Printer.history
    G-->>F: rows, FE groups by printJobId and translates note
```

### Print time

`printHistory.timestamp` is set at row creation (send time, `BE/src/db/schema.ts:401`) and the confirm does not update it (`updatePrintHistoryState` sets only `state` and `note`, `BE/src/services/printer.service.ts:61-66`). MSS adds `confirmedAt`, set in `updatePrintHistoryState`. Its value is the time of the confirm call: for single-column jobs right after the label printed; for multi-column jobs after the whole row printed.

Rows a lost QoS-0 job leaves in state `Created` forever can be shown as "neodesláno / bez potvrzení".

### Failure reason

The failure reason travels in the `note` param of the existing call — **MSS side done** (`BE/src/index.ts:155,164-172`), no new param or status codes:

```
POST /api/confirmPrint?id=266&status=2&note=paper_jam
```

**Printer side — to do:** today `note` is the raw exception text (`str(e)`), e.g. `post_print: paper_jam` or `no response to status query`. Replace it with a normalized reason key; MSS translates it to Czech for display and groups by it. The FE today prints `note` raw after "Chyba " (`FE/src/pages/print-history/PrintHistory.tsx:88`), so it needs a key → text map (unknown keys shown as is):

| `note` | Source | Suggested text |
|---|---|---|
| `head_opened`, `paper_jam`, `out_of_paper`, `out_of_ribbon`, `pause`, `other_error` | `tsc.STATUS_BITS` of `PrinterStatusError` (several → comma-joined, worst first). A printer paused before the job is sent fails with `pause`; a pause after sending is confirmed as printed (the label prints on resume). | as in §5 |
| `unreachable` | TSC socket `OSError` / no status reply | Tiskárna nedostupná |
| `image_fetch_failed` | image download / conversion failed | Nepodařilo se stáhnout štítek |
| `unsupported_size:WxH` | no TSC / Brother command for the dimensions | Nepodporovaný rozměr WxH |
| `image_size_mismatch` | downloaded label image doesn't match the size the job declares (TSC bitmap check before sending) | Štítek má jiný rozměr než tiskárna |
| Brother flag keys | `BrotherStatusError`, mapped as in §5, joined | as in §5 |

Keys reuse the `flags` names from the status snapshot, so one map in MSS covers both. Raw exception detail stays in the service log. `status` stays 1 / 2; `worker.TSC_FAILURE_STATUS` (planned per-reason status codes) is dropped.

## 8. Commands (Restart, Tisk)

Service subscribes to `<topicName>/cmd`, replies on `<topicName>/result`. Field names follow the O2 SIM worker (`simcard/cmd` / `simcard/result`, `BE/src/services/simCard.service.ts:86-96,165-175`) so MSS can reuse its request/response code:

```json
{ "request_id": "b1f…", "cmd": "restart" }
{ "request_id": "b1f…", "status": "received", "ts": "…" }
{ "request_id": "b1f…", "status": "ok", "error": null, "ts": "…" }
```

`status`: `received` right after the command is accepted, then `ok` or `error` (with `error` text). MSS waits in the GraphQL resolver (Lambda) like the O2 flow (up to 25 s, `simCard.service.ts:81,186-230`); `received` without a final result within the timeout is shown as "odesláno, výsledek neznámý". No `received` within 5 s = service not running.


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
    G->>B: publish topicName/cmd {request_id, cmd}
    B->>S: cmd
    S->>B: topicName/result {request_id, status: received}
    alt no received within 5 s
        G-->>F: service not running
    end
    S->>P: ESC!C / test label / status poll
    S->>B: topicName/result {request_id, status: ok | error}
    B->>G: result
    alt final result within 25 s
        G-->>F: ok / error
    else timeout after received
        G-->>F: "odesláno, výsledek neznámý"
    end
```

| `cmd` | Behaviour |
|---|---|
| `restart` | TSC: `ESC!C` (restart without AUTO.BAS). Avoid `ESC!R` — it deletes files downloaded to printer memory. Brother: USB reset. Optional `target: "service"` restarts the service process (result `received` only). |
| `test_print` | prints a service-defined test label (printer name/topic + timestamp), so it exercises the same path as real jobs. TSC `SELFTEST` would skip the service and the label size config. Creates no `printHistory` row and sends no confirm. |
| `refresh_status` | immediate status poll + publish |

Commands must be authenticated by the broker ACL — only the MSS MQTT user (`MQTT_USERNAME`) may publish to `+/cmd`. MSS gates the buttons by a privilege (§10).

## 9. Config changes

None in the service. The print topic (`mqtt.topic`) identifies the printer: one service instance = one printer = one print topic = one `Printer.topicName`. `topicName` in payloads is that topic, and all new topics are derived from it: `<topicName>/status`, `<topicName>/service`, `<topicName>/cmd`, `<topicName>/result`.

Subtopics don't collide with print jobs: the service subscribes to `<topicName>` exactly, which does not match `<topicName>/cmd` — `cmd` gets its own subscription.

Requirements on `topicName` (MSS enforces none today: `text NOT NULL`, no unique, FE validates only `min(2)`):

- **Unique** — otherwise status → printer mapping is ambiguous and two services would consume the same jobs.
- Deployed topics (from `label-printer-ansible` host configs, 2026-12-06) follow `printer/eledio/<location path>/<nn>`:

  | Host | `topicName` |
  |---|---|
  | `brother_01` | `printer/eledio/manufacturing/packing/01` |
  | `brother_02` | `printer/eledio/manufacturing/packing/02` |
  | `tsc_01` | `printer/eledio/manufacturing/assembly/01` |
  | `tsc_02` | `printer/eledio/manufacturing/assembly/02` |
  | `tsc_03` | `printer/eledio/lab/03` |

  They are unique, but their depth differs (`lab/03` vs `manufacturing/packing/01`), so no single-level wildcard (`+`) covers them. MSS subscribes per printer to the `topicName`s from its `printer` table (exact, one connection). `printer/eledio/#` would also match print jobs and `cmd` / `result`, so it needs filtering and is not recommended.

When MSS deletes a printer (`printHistory` cascades), it publishes empty retained messages to `<topicName>/status` and `<topicName>/service` to clear them from the broker.

## 10. Required MSS changes

Not part of this service, listed so the data in §3–§8 can be used.

| Area | Change |
|---|---|
| `printer` table, `Printer` type, `PrinterUpdate` | `hall`, `area`; `labelsCapacity` (pcs), `ribbonCapacityM`; `mediaChangeHandledAt`; `labelsBaseline`, `ribbonBaselineMm`; unique constraint on `topicName` |
| `printHistory` table, `PrintHistory` type | `confirmedAt` (set in `updatePrintHistoryState`); `labelId`, `itemId` (or a resolver parsing `labelUrl`); `printJobId` or `quantity` for grouping copies of one `printLabel` call |
| GraphQL | resolver reading retained `<topicName>/status` and `<topicName>/service` for all printers (§5); mutation confirming a roll change (§6); mutations `restartPrinter`, `testPrint`, `refreshPrinterStatus` with the cmd/result wait (§8) |
| Privileges | privilege for Restart / Tisk (today `/printer` needs `masterDataUpdate`; no printer-operation privilege exists) |
| FE | severity → `Tag` mapping (§5), `note` / flag key → Czech text map (§7), roll-change confirmation, extended `/printer` page |
| Printer deletion | clear retained `<topicName>/status` and `<topicName>/service` (§9) |

## 11. Decisions

1. Transport: MQTT topics (no REST endpoints). MSS reads retained statuses on demand (no persistent subscriber).
2. Toner / office printers: separate service, not implemented now.
3. Brother QL: USB only, no network Brother printers — no "unknown" status state needed.
4. Last Will on `<topicName>/service`, not on `/status` (the will is fixed at CONNECT and would overwrite the last heartbeat); `serviceOnline` lives only on `/service`.
5. `note` and `flags` are English keys; MSS translates.
6. Naming follows MSS: `topicName`, `PrintHistory`, `PrintState`, `Tag` severities; commands follow the O2 SIM worker (`<topicName>/result`, `request_id`, `status: received|ok|error`).

### Open

1. Accept estimated consumables (exact remaining counts are not available from TSC / Brother QL).
2. Should a test print appear in print history (would need MSS to create the row, i.e. trigger it through `printLabel` instead of `cmd`)?
3. Which privilege gates Restart / Tisk.
4. Label description / serial number: new `printHistory` columns vs. parsing `labelUrl`.
5. Unverified: broker ACL for the MSS MQTT user (subscribe `<topicName>/status`, `/service`, `/result`, publish `<topicName>/cmd`), and that the `topicName` values in the MSS DB equal the deployed ones in §9. Verified on `tsc_03` (2026-12-06): the printer's MQTT user may publish `/status`, `/service`, `/result` and receive `/cmd`.
