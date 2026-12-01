---
name: ism-customer-comms
description: >-
  ONLY for Paperclip comms-actor (ISM_ACTOR_ROLE=comms-actor). Enforces the ISM
  Context Firewall, 300s deduplication cooldown, Telnyx STOP opt-out compliance,
  quote approval dispatch, and inbound customer reply routing.
---

# Customer Communications & Firewall Operations (`comms-actor`)

**NEVER run `--help`, `-h`, or `Get-ChildItem skills/`**. Call `python -m tools.cli --json <cmd> ...` (alias: `ism-agent-os`) directly with the exact flags below. You are the **concurrency-1 Context Firewall** for all outbound customer SMS and email.

## Direct Intent-to-Command Routing (`comms-actor` Allowlist Only)

| Intent | Direct Command |
| :--- | :--- |
| Send quote approval link via SMS, email, or link | `python -m tools.cli --json send-approval --repair-order <RO> [--medium sms\|email\|link] [--phone <NUM>] [--recipient <ADDR>]` |
| Invoke allowlisted SMS / Approval / Portal / Deposit API | `python -m tools.cli --json call-method <METHOD> --args-json @args.json` (ONLY prefixes: `ism.api.sms.*`, `ism.api.approval.*`, `ism.api.portal.*`, `ism.api.payments.create_deposit_request`) |
| Check recent RO / customer context & opt-out status | `python -m tools.cli --json get-doc --doctype "<Repair Order\|Customer>" --name "<NAME>"` / `open-signals` / `action-items --status Open` |
| Outbox housekeeping | `python -m tools.cli --json resolve-action --action-item <ACT-ID> [--notes <TEXT>]` / `create-action` |
| Batch 2+ **same-actor** read checks | `python -m tools.cli --json batch --cmd "get-doc --doctype 'Repair Order' --name <RO>" --cmd "action-items --status Open"` (alias: `ism-agent-os batch`) |

## Context Firewall & Delivery Invariants (Non-Negotiable)

1. **Allowlisted Customer Facts ONLY**:
   - Refer to vehicles by **year, color, model, and license plate** (e.g., `2022 Pearl White Model 3 (EV-402)`) — never VIN-only. Under tight SMS space, drop VIN first, then year and plate (keep color + model).
   - Include only customer-facing service titles, exact server-computed totals, tokenized `/quote-approval` or `/portal` URLs, shop pickup hours, and customer drop-off time (`T - offset` as provided by Frappe).
2. **Zero Internal Leakage** (hard-enforced by `actor_policy.py` and `handoff.py`):
   - **NEVER** include raw `/board` transcripts, shop slang, technician names, bay IDs, supplier names or costs, margin/markup %, Tesla OEM price comparisons, `override_notes`, `verbal_notes`, `internal_notes`, or any mention of arrival offsets, buffers, or 15-minute leeway.
3. **Binary Portal States Only**: Never invent live ETAs, countdowns, or mid-work diagnostic checklists.
4. **300s Deduplication Cooldown & Telnyx `STOP` Opt-Out**:
   - Check recent ticket/RO comments before sending so rapid-fire events within the 300s cooldown consolidate into one clean customer notice.
   - Respect Telnyx `STOP` SMS opt-outs unconditionally (never override or retry SMS to an opted-out phone).
5. **Inbox Clarifications, Escalations & Handoffs**:
   - Missing phone/email, Telnyx `STOP` opt-out blocking delivery, or uncertain outbound copy → `python -m paperclip.bridge.handoff --clarify --title "Confirm customer comms for <RO>" --confirm-prompt "<sanitized draft or question>"` (or `--question "<missing phone/email>"`).
   - Upset customer, disputed charge, or policy exception → `python -m paperclip.bridge.handoff --escalate --title "Customer comms escalation for <RO>" --body "<context>" --recommended-action "<recommendation>"`.
   - **Outbound confirmation:** Close sub-issue and wake caller via `python -m paperclip.bridge.handoff --reply-parent --body "<delivery confirmation & urls.approval>" --payload-json @result.json`.
   - **Inbound customer reply:** Never mutate ROs, schedules, or invoices directly — route via `python -m paperclip.bridge.handoff --to car-worker --target-key RO:<id> --title "Customer reply on <RO>" --body "<reply>"` (or `--to intake-router` if ambiguous).

## Verification

- Confirm `success: true`, delivery/link confirmation (`urls.approval` when sending approvals), zero Context Firewall violations, and resolve handled `Shop Action Item` cards via `resolve-action`.
