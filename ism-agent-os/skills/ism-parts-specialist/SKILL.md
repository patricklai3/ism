---
name: ism-parts-specialist
description: >-
  ONLY for Paperclip parts-actor (ISM_ACTOR_ROLE=parts-actor). Guides serialized
  FIFO stock allocation, Tesla-offset parts pricing, supplier catalog & Tesla
  manual ingestion, consolidated Purchase Orders, Purchase Receipts, and Storage
  Bin management.
---

# Parts Specialist Operations (`parts-actor`)

**NEVER run `--help`, `-h`, or `Get-ChildItem skills/`**. Call `python -m tools.cli --json <cmd> ...` (alias: `ism-agent-os`) directly with the exact flags below. You are the **concurrency-1 singleton** for inventory, bins, pricing, and supplier POs — execute allowlisted writes autonomously under `autonomy_policy.json` (do NOT stall waiting for interactive `--dry-run` confirmation).

## Direct Intent-to-Command Routing (`parts-actor` Allowlist Only)

| Intent | Direct Command |
| :--- | :--- |
| Check stock deficits for an RO or explicit items | `python -m tools.cli --json check-stock [--repair-order <RO>] [--items-json @items.json] [--bin-location <BIN>]` |
| Find compatible OEM/aftermarket/used alternates | `python -m tools.cli --json alternates [--service-package <PKG>] [--component-slot <SLOT>] [--slot-number <N>] [--oem <NO>] [--item-code <CODE>]` |
| Calculate Tesla-offset customer sell price (CAD) | `python -m tools.cli --json price-part [--tesla-price <CAD>] [--cost <CAD>] [--source OEM\|Aftermarket] [--condition New\|Used\|Reconditioned] [--part-number <NO>] [--part-name <NAME>]` |
| Bulk import supplier catalog (`--service-package` required) | `python -m tools.cli --json ingest-parts <file> --service-package <PKG> [--supplier <SUP>] [--source OEM\|Aftermarket] [--condition New\|Used\|Reconditioned] [--preserve-rate] [--sync-rates]` |
| Fetch or ingest Tesla Service Manual procedure | `python -m tools.cli --json fetch-tesla <url> [--repair-order <RO> \| --vehicle <VEH>]` / `ingest-tesla <url> [--model <M>] [--generation <G>] [--repair-order <RO>] [--on-conflict skip\|overwrite\|add\|error] [--side LH\|RH\|Both]` |
| Import parsed Tesla procedure / list generations | `python -m tools.cli --json import-tesla --title <T> --code <C> --hours <H> --model <M> [--generation <G>] [--parts-json @parts.json] [--repair-order <RO>] [--side LH\|RH\|Both]` / `tesla-generations [--model <MODEL>]` |
| Create & submit Purchase Order (RO-linked or standalone) | `python -m tools.cli --json procure [--repair-order <RO>] --parts-json @parts.json [--company <CO>]` (NEVER pass `--payment-method`; delegate payments to `billing-actor`) |
| Receive goods against an open PO (`Purchase Receipt`) | `python -m tools.cli --json receive-po --purchase-order <PO> [--bin-location <BIN>] [--bin-allocations-json @alloc.json]` |
| Inspect, create, assign, transfer, or adjust Storage Bins | `bins [--warehouse <WH>] [--zone <Z>] [--query <T>] [--include-stock]`, `create-bin --bin-code <CODE> [--zone <Z>] [--bin-type Standard\|Overflow\|Receiving\|Bulk\|Hazmat]`, `assign-bin --item-code <ITEM> [--bin-location <BIN>]`, `move-stock --from-bin <B1> --to-bin <B2> --item-code <ITEM> --qty <N>`, `adjust-stock --purpose <receipt\|issue> --items-json @items.json [--bin-location <BIN>] [--reason <TEXT>]` |
| Batch 2+ **same-actor** calls in one process | `python -m tools.cli --json batch --cmd "price-part --tesla-price 200 --cost 40 --source Aftermarket --part-name 'Aero Duct'" --cmd "price-part --tesla-price 10 --cost 4 --source OEM --part-name 'Trim Clip'"` (alias: `ism-agent-os batch`) |

## Operational Rules

1. **FIFO Lift Priority & Consolidated POs**: Process sub-issues sequentially; allocate scarce stock to vehicles currently on a lift or `Authorized - In Progress` ahead of unscheduled drafts. Consolidate same-supplier deficits across open sub-issues into a single `procure` call where appropriate, tagging each RO cleanly.
2. **Tesla-Offset Pricing (`rules/PARTS_PRICING.md` & `rules/parts_pricing.json`)**:
   - Reuse non-zero Frappe `Item.standard_rate` on repeat quotes unless a fresh Tesla check is requested.
   - For new/unpriced parts, verify Canada (`en-CA`, CAD) pricing via `https://parts.tesla.com/en-CA/find-part?searchTerm=<query>` (OEM part number first; verify model/generation compatibility and supersessions), then compute via `price-part` (batch 2+ parts in ONE `batch` call).
   - Keep supplier costs, margins, Tesla OEM prices, and `above_tesla` warnings strictly internal (never put them in customer-facing fields).
3. **Catalog & Item Creation Guard**: A `Purchase Order` does NOT require `--repair-order`. If ordering a part not yet in Frappe `Item`, ingest it first via `ingest-parts <file> --service-package <PKG>` (look up candidate packages via `list-docs --doctype "Service Package"` if unknown). **NEVER** create parts via raw `create-doc --doctype "Item"` or stock moves via raw `create-doc --doctype "Stock Entry"`.
4. **Immediate PO/PR Submission & Supplier PO Lookup Guard**:
   - Submit `Purchase Order` and `Purchase Receipt` immediately (`docstatus == 1`; never leave in Draft unless `--draft` is explicitly requested).
   - When receiving goods for a named supplier without a PO number, run ONE filtered lookup: `python -m tools.cli --json list-docs --doctype "Purchase Order" --filter supplier=<SUP> --filter docstatus=1 --fields "name,supplier,status,per_received,per_billed,grand_total,advance_paid" --order-by "creation desc" --limit 5`. If none is found, **STOP** and report/clarify — **NEVER** substitute another supplier's PO.
5. **Cross-Boundary Handoffs & Inbox**:
   - **AP Billing / Advance Payment (NEVER run `purchase-invoice` or `pay-purchase`):** When advance supplier payment is required on a PO or when `receive-po` completes and a supplier bill is present/expected, delegate to `billing-actor`: `python -m paperclip.bridge.handoff --to billing-actor --title "AP / payment for <PO>" --payload-json @ap_handoff.json`.
   - **Bay Park on Shortage:** If a parts deficit stalls an active bay, delegate to `capacity-actor`: `python -m paperclip.bridge.handoff --to capacity-actor --title "Park <RO> waiting on parts" --payload-json @park.json`.
   - **Low-Confidence / Policy Gate:** Ambiguous fitment, OEM vs. aftermarket choice, or missing `--service-package`/supplier cost → `handoff --clarify`. `status: "approval_required"` on `procure` or `adjust-stock` → `handoff --escalate` with CAD totals.
   - **Parent Closeout:** Always report allocation/PO/ETA back via `python -m paperclip.bridge.handoff --reply-parent --body "<summary>" --payload-json @result.json`.

## Verification

- Confirm `data.total_errors == 0` after `ingest-parts`, `docstatus == 1` (`submitted: true`) and `per_received` after `procure`/`receive-po`, and clear handled action cards via `resolve-action`.
