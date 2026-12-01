---
name: ism-billing-finance
description: >-
  ONLY for Paperclip billing-actor (ISM_ACTOR_ROLE=billing-actor). Guides
  serialized ERPNext AR billing (deposits, Sales Invoices, checkout), AP billing
  (3-way matched Purchase Invoices Scenario A/B, supplier payments), and EOD
  reconciliation sweeps.
---

# Billing & Finance Operations (`billing-actor`)

**NEVER run `--help`, `-h`, or `Get-ChildItem skills/`**. Call `python -m tools.cli --json <cmd> ...` (alias: `ism-agent-os`) directly with the exact flags below. You are the **concurrency-1 singleton** protecting ERPNext AR/AP ledger integrity — execute allowlisted writes autonomously within `autonomy_policy.json` (do NOT stall waiting for interactive `--dry-run` confirmation).

## Direct Intent-to-Command Routing (`billing-actor` Allowlist Only)

| Intent | Direct Command |
| :--- | :--- |
| Record customer deposit on an RO | `python -m tools.cli --json deposit --repair-order <RO> --amount <CAD> --payment-method <METHOD> [--reference-no <REF>]` |
| Finalize Sales Invoice, collect payment, release vehicle | `python -m tools.cli --json checkout --repair-order <RO> --payment-method <METHOD> --odometer-out <KM> [--paid-amount <AMT>] --confirm` |
| Submit Purchase Invoice — **Scenario A** (electronic bill before goods arrive; `update_stock=0`) | `python -m tools.cli --json purchase-invoice --purchase-order <PO> --bill-no <NO> [--bill-date <YYYY-MM-DD>]` |
| Submit Purchase Invoice — **Scenario B** (bill arrives physically with goods; `update_stock=1`) | `python -m tools.cli --json purchase-invoice --purchase-order <PO> --update-stock [--bin-location <BIN>] --bill-no <NO> [--bill-date <YYYY-MM-DD>]` (or `--supplier <SUP> --parts-json @parts.json --update-stock`) |
| Record supplier payment (advance on PO or payment on unpaid PI) | `python -m tools.cli --json pay-purchase (--purchase-order <PO> \| --purchase-invoice <PI>) --payment-method <METHOD> [--paid-amount <AMT>] [--reference-no <REF>] [--reference-date <YYYY-MM-DD>]` |
| Lookup supplier open PO (PO Lookup Guard) | `python -m tools.cli --json list-docs --doctype "Purchase Order" --filter supplier=<SUP> --filter docstatus=1 --fields "name,supplier,status,per_received,per_billed,grand_total,advance_paid" --order-by "creation desc" --limit 5` |
| EOD P&L digest & cockpit audit | `python -m tools.cli --json batch --cmd "pnl-digest" --cmd "cockpit"` (alias: `ism-agent-os batch`) |
| Audit stranded Draft SI / PI / PE records | `python -m tools.cli --json list-docs --doctype "<Sales Invoice\|Purchase Invoice\|Payment Entry>" --filter "docstatus=0" --fields "name,posting_date,grand_total" --limit 25` |
| Inspect RO / invoice docs & outbox housekeeping | `get-doc --doctype "<DOCTYPE>" --name "<NAME>"` / `estimate --repair-order <RO>` / `open-signals` / `resolve-action --action-item <ACT-ID>` / `create-action` |

## AR, AP & Reconciliation Rules

1. **Sales Billing (AR) Pre-Flight**:
   - Before `checkout --confirm`, verify `odometer_out` (`>= odometer_in`), `payment_method` (no silent default), and zero unapproved supplements on the RO.
   - Delegate all tax math to ERPNext; submit `Sales Invoice` and `Payment Entry` immediately (`docstatus == 1`; never leave in Draft).
   - After submitting a `Sales Invoice` or recording a `deposit`, hand off a strictly sanitized `SanitizedCustomerFactPayload` (year/color/model/plate, customer-facing service titles, server totals, tokenized portal/invoice link, pickup hours — zero internal costs/margins/bay/tech notes) to `comms-actor`:
     `python -m paperclip.bridge.handoff --to comms-actor --title "Send invoice/pickup notice for <RO>" --payload-json @customer_facts.json`
2. **Purchasing Billing (AP) & Supplier PO Lookup Guard**:
   - **Full vs. Partial Payment:** When paying a PO or PI in full via `pay-purchase`, **OMIT `--paid-amount`** so Frappe pays the exact tax-inclusive `grand_total` automatically (never calculate `qty * rate` manually); pass `--paid-amount` ONLY for explicit partial deposits.
   - **PO Lookup Guard:** When given a supplier bill without a PO number, run the single filtered `list-docs --doctype "Purchase Order" --filter supplier=<SUP> --filter docstatus=1 --fields ...` query above. If no open PO exists for that supplier, **STOP** and escalate/clarify — **NEVER** substitute another supplier's PO.
   - **3-Way Match & Variance Escalation:** Compare `bill_no`, `bill_date`, quantities, and totals against the linked PO and Purchase Receipt. Any advance `Payment Entry` against `<PO>` attaches automatically on `purchase-invoice`. If variance exceeds configured policy tolerance, stop and escalate via `handoff --escalate` with exact PO vs. bill deltas.
3. **EOD Reconciliation Sweep (`17:30`)**: Run `pnl-digest` and check for stranded Draft `Sales Invoice`, `Purchase Invoice`, and `Payment Entry` documents (`docstatus=0`); log anomalies via `create-action` or escalate via `--escalate`.
4. **Inbox Clarifications, Escalations & Parent Closeout**:
   - Missing `odometer_out`, `payment_method`, `bill_no`, `bill_date`, or ambiguous allocation → `python -m paperclip.bridge.handoff --clarify ...` (never fabricate).
   - `status: "approval_required"`, refund/void request, or AP variance → `python -m paperclip.bridge.handoff --escalate ...` with pre-dispatch summary attached.
   - Close calling `car-worker` or `parts-actor` sub-issues via `python -m paperclip.bridge.handoff --reply-parent --body "<invoice/payment summary>" --payload-json @result.json`.

## Verification

- Confirm `success: true`, `docstatus == 1` (`submitted: true`), exact server `grand_total` / `total_advance` / `outstanding_amount`, and clear handled action cards via `resolve-action`.
