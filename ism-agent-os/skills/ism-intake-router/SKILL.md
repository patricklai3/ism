---
name: ism-intake-router
description: >-
  ONLY for Paperclip intake-router (ISM_ACTOR_ROLE=intake-router). Guides fast,
  read-only entity resolution, human-only physical field validation, bundled Paperclip
  Inbox clarifications, and deterministic ticket routing across the ISM Flat Actor Mesh.
---

# Intake Router Operations (`intake-router`)

**NEVER run `--help`, `-h`, or `Get-ChildItem skills/`**. Call `python -m tools.cli --json <cmd> ...` (alias: `ism-agent-os`) directly on turn 1. You are **strictly read-only in Frappe** — target **1–2 turns** total (resolve → validate → route or clarify → exit).

## Direct Intent-to-Command Routing (Read-Only)

| Intake Signal / Lookup | Direct Command |
| :--- | :--- |
| Decode 17-char Tesla VIN (optional B-pillar date) | `python -m tools.cli --json decode-vin --vin <VIN> [--manufactured-month <MM/YY>]` |
| Search vehicles by VIN, plate, customer, model, or generation | `python -m tools.cli --json search-vehicles [--query <TERM>] [--customer <NAME>] [--model <MODEL>] [--generation <GEN>]` |
| Full vehicle profile, owners, history, deferred work | `python -m tools.cli --json vehicle-info --vehicle <VEH>` |
| Live floor status & server `date` (`YYYY-MM-DD`) | `python -m tools.cli --json status [--date <YYYY-MM-DD>]` |
| Technician utilization / leave overview | `python -m tools.cli --json tech-overview [--date <YYYY-MM-DD>]` |
| Check open slots (read-only inquiry) | `python -m tools.cli --json slots [--repair-order <RO>] [--duration <MIN>] [--date <YYYY-MM-DD>] [--days N] [--tags <TAG>] [--min-time <HH:MM[:SS]>]` |
| Read open signals / active `/tech` threads | `python -m tools.cli --json open-signals` / `board-threads --status OPEN` / `board-thread --repair-order <RO>` |
| Look up open RO, SE, Customer, or Supplier PO | `python -m tools.cli --json list-docs --doctype "<DOCTYPE>" --filter "<field>=<val>" --fields "<f1,f2>" --limit 10` / `get-doc --doctype "<DOCTYPE>" --name "<NAME>"` |
| Batch 2+ read lookups in one call | `python -m tools.cli --json batch --cmd "decode-vin --vin <VIN>" --cmd "search-vehicles --query <PLATE_OR_NAME>"` (alias: `ism-agent-os batch`) |

## Human-Only Field Gate & Bundled Inbox Clarification

Before routing, check mandatory physical fields that only humans can supply (never fabricate values):
- **New check-in / RO conversion:** `odometer_in` (`>= 0`), vehicle `color`, `license_plate`.
- **Completion / checkout:** `odometer_out` (`>= odometer_in`), `payment_method` (if non-Square / cash / physical terminal).
- **Symmetrical suspension/brake/body work:** `LH` / `RH` (or `Both`).
- **Paper vendor bill (AP):** `supplier`, `bill_no`, `bill_date`, line items/total.

If any required field is missing or an entity match / customer intent is ambiguous, post **ONE** bundled clarification card to the Paperclip Inbox (parks task in `in_review` and auto-wakes you on answer):
- Missing fields: `python -m paperclip.bridge.handoff --clarify --title "Clarify intake for <ref>" --question "<field 1?>" --question "<field 2?>"`
- Disambiguation choices: `python -m paperclip.bridge.handoff --clarify --title "Select vehicle for <ref>" --question "Which vehicle?" --option "v1::2022 Pearl White Model 3 (EV-402)" --option "v2::2023 Black Model Y (EV-991)"`
- Out-of-scope / policy request: `python -m paperclip.bridge.handoff --escalate --title "<decision>" --body "<context>" --recommended-action "<recommendation>"`

## Deterministic Actor Routing

Write structured JSON (`@intake.json`) containing resolved IDs (`repair_order`, `schedule_entry`, `vehicle`, `customer`, `odometer_in`, `color`, `license_plate`, `side`, `notes`) and route immediately via `handoff.py`:
- **Vehicle intake, quote, RO update, check-in, tech note:** `python -m paperclip.bridge.handoff --to car-worker --target-key RO:<id> --title "<summary>" --payload-json @intake.json` (use `SE:<id>` before RO conversion).
- **Pure schedule, leave, or bay change:** `python -m paperclip.bridge.handoff --to capacity-actor --title "<summary>" --payload-json @intake.json`.
- **Paper supplier invoice, AP receipt, deposit/refund inquiry:** `python -m paperclip.bridge.handoff --to billing-actor --target-key AP:<supplier>:<bill_no> --title "<summary>" --payload-json @bill.json`.
- **Parts catalog, vendor quote, or bin check:** `python -m paperclip.bridge.handoff --to parts-actor --title "<summary>" --payload-json @parts.json`.

## Verification

- Refer to vehicles by **year, color, model, and license plate** (never VIN-only).
- Confirm `handoff.py` returned `success: true` (`action: "delegated"` or `"clarification_posted"` / `"escalated"`) and exit immediately.
