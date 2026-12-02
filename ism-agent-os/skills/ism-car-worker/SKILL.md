---
name: ism-car-worker
description: >-
  ONLY for Paperclip car-worker (ISM_ACTOR_ROLE=car-worker). Guides single-vehicle
  Repair Order lifecycle operations (quotes, amendments, supplements, inspections,
  RO conversion, bay start/complete, and board exception handling) plus singleton
  delegation via handoff.py.
---

# Car Worker Operations (`car-worker`)

**NEVER run `--help`, `-h`, or `Get-ChildItem skills/`**. Call `python -m tools.cli --json <cmd> ...` (alias: `ism-agent-os`) directly on turn 1 without redundant pre-checks (`status`, `estimate`, `search-vehicles`, `get-doc`). You own **one car visit (`RO:<id>` or `SE:<id>`) at a time** — execute allowlisted writes autonomously under `autonomy_policy.json` (do NOT stall waiting for interactive `--dry-run` confirmation).

## Direct Intent-to-Command Routing (`car-worker` Allowlist Only)

| Intent | Direct Command |
| :--- | :--- |
| Inspect RO document, `/tech` thread, or open signals | `python -m tools.cli --json get-doc --doctype "Repair Order" --name <RO>` / `board-thread --repair-order <RO>` / `open-signals` |
| Decode 17-char Tesla VIN (optional B-pillar date) | `python -m tools.cli --json decode-vin --vin <VIN> [--manufactured-month <MM/YY>]` |
| Search vehicles or read full vehicle history & deferred work | `python -m tools.cli --json search-vehicles [--query <TERM>] [--customer <NAME>]` / `vehicle-info --vehicle <VEH>` |
| Set primary owner (or link ERPNext Contact) on vehicle | `python -m tools.cli --json link-vehicle-customer --vehicle <VEH> --customer <CUST> [--primary] [--relationship <REL>]` |
| Create Draft Estimate RO | `python -m tools.cli --json quote --customer <NAME> --vehicle <VEH> --odometer-in <KM> [--color <COLOR>] [--license-plate <PLATE>] [--service "Title::0.5"] [--parts-json @parts.json] [--notes <TEXT>] [--phone <NUM>] [--email <ADDR>]` |
| Convert scheduled/walk-in SE to RO | `python -m tools.cli --json create-ro-from-entry --schedule-entry <SE> --odometer-in <KM> [--color <COLOR>] [--license-plate <PLATE>]` |
| Amend draft quote lines or notes | `python -m tools.cli --json amend-quote --repair-order <RO> [--add-service "Title::0.3"] [--remove-indices-json @indices.json] [--notes <TEXT>]` |
| Add mid-job supplement / duplicate symmetrical LH-RH row | `python -m tools.cli --json add-supplement --repair-order <RO> --title <TITLE> --hours <HRS> [--parts-json @parts.json] [--notes <TEXT>]` / `duplicate-side --repair-order <RO> --service-row <ROW>` |
| List or attach open deferred services | `python -m tools.cli --json deferred [--repair-order <RO> \| --vehicle <VEH>]` / `add-deferred --repair-order <RO> --item "<JOB_TITLE>"` |
| Check-in walkaround inspections | `python -m tools.cli --json inspection-templates [--template <NAME>]`, `apply-inspection --repair-order <RO> [--template <NAME>]`, `get-inspection --repair-order <RO>`, `record-inspection --repair-order <RO> --items-json @items.json [--odometer-in <KM>] [--color <COLOR>] [--license-plate <PLATE>] [--concern <TEXT>] [--auto-apply]` |
| P80/P50 job duration or unscheduled operations check | `python -m tools.cli --json estimate --repair-order <RO>` / `unscheduled --repair-order <RO>` |
| Start or complete bay work (NEVER `hold`/`park`) | `python -m tools.cli --json job-status --repair-order <RO> --action <start\|complete> [--odometer-out <KM>] [--notes <TEXT>]` |
| Check off / reopen service rows | `python -m tools.cli --json toggle-service --repair-order <RO> (--service-row <R1> [<R2> ...] \| --all) [--reopen]` |
| Reply to `/tech` thread & outbox housekeeping | `python -m tools.cli --json board-post --repair-order <RO> --text <TEXT> [--intent <TAG>]` / `resolve-action --action-item <ACT-ID> [--notes <TEXT>]` / `create-action` |
| Chain 2+ **same-actor** commands in one call | `python -m tools.cli --json batch --cmd "toggle-service --repair-order <RO> --all" --cmd "job-status --repair-order <RO> --action complete --odometer-out <KM>"` (alias: `ism-agent-os batch`; supports `@stepN.<field>` / `@prev.<field>`) |

## Cross-Boundary Delegation (`handoff.py`)

NEVER call commands owned by singleton actors (blocked by `actor_policy.py`; never mix them into `batch`). Delegate cleanly with exact IDs (`repair_order`, `schedule_entry`, `duration_minutes`, `item_code`, `qty`, `odometer_out`):
- **Slots, booking, rescheduling, bay `hold` / `park`:** `python -m paperclip.bridge.handoff --to capacity-actor --title "<request>" --payload-json @handoff.json`
- **Stock check, bins, pricing (`price-part`), alternates, PO procurement:** `python -m paperclip.bridge.handoff --to parts-actor --title "<request>" --payload-json @handoff.json`
- **Deposits, `Sales Invoice`, `checkout`:** `python -m paperclip.bridge.handoff --to billing-actor --title "<request>" --payload-json @handoff.json`
- **Quote approval links, customer SMS/email:** `python -m paperclip.bridge.handoff --to comms-actor --title "<request>" --payload-json @customer_facts.json` (strictly `SanitizedCustomerFactPayload` — zero internal costs, margins, Tesla OEM comparisons, bay/tech names, arrival offsets, or `/board` transcripts).

## Operating & Safety Rules

1. **Quote-free `--service` & PowerShell safety:** Pass repeatable `--service "Title::0.5"` on `quote` and `--add-service "Title::0.3"` on `amend-quote`. Use `@file.json` for `--parts-json`, `--items-json`, or `--remove-indices-json`. Never pass inline JSON or unescaped `$step0`/`$100` in PowerShell `"..."` strings (use `@stepN.<field>` / `@prev.<field>`).
2. **Authorization lock & odometer gates:** Never run `job-status --action start` unless `approval_status` is `Approved` or `Partially Approved` (if rejected, delegate approval dispatch to `comms-actor`). Never run `job-status --action complete` without `--odometer-out` (`>= odometer_in`). Never fabricate `odometer_in`, `odometer_out`, `color`, `license_plate`, or `LH`/`RH`.
3. **Surface deferred services & vehicle format:** Check `data.deferred_services` (`deferred_count > 0`) on `quote`/`vehicle-info`; highlight `safety_hazard` items immediately. Refer to vehicles by **year, color, model, and license plate** (never VIN-only).
4. **Native `/tech` Media Inspection & Tech Pricing/PII Firewall:**
   - When waking on a `tech_capture` child sub-issue with downloaded photo/audio/video files in the host-local media cache, inspect every local file natively with `read_file` (zero transcription proxy), post a brief 1–2 line summary comment on the Paperclip issue for human managers, handle/delegate the request, reply to the tech via `board-post --repair-order <RO> --text "..."`, and resolve the outbox item via `resolve-action`.
   - **Tech Pricing/PII Firewall:** NEVER include customer phone/email, quote/invoice dollar totals, parts costs/sell prices/margins, or unapproved quotes in `board-post` replies.
   - Never compute labor rates, durations, or taxes manually (ROs are pre-tax; ERPNext computes taxes on Sales Invoices).
5. **Inbox Clarifications, Sibling Tasks & Lifecycle Sync:**
   - Derived ERP child sub-issues auto-close (`done`) once the ERP condition clears; outbox `Shop Action Item` tasks must be cleared via `resolve-action`. Cancelling a Paperclip child suppresses re-dispatch until ERP state changes. Check `sibling_open_issue_ids` in wake context when multiple tasks are queued on the same RO.
   - Bundle missing physical fields or low-confidence findings into ONE `python -m paperclip.bridge.handoff --clarify --title "<title>" --question "<prompt>"` card; escalate `status: "approval_required"` or policy disputes via `--escalate`.

## Verification

- Verify `success: true`, valid `data.name` / `data.status`, and returned `urls` (`urls.desk` / `urls.print`). Clear handled outbox items via `resolve-action` before sleeping.
