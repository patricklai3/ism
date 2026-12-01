# ISM Autonomous Shop Administration — Paperclip Company Specification

This Paperclip company runs a **flat Actor Mesh** (depth = 1 under the Human Board, zero permanent middle managers) connected to `ism-frappe` at `http://localhost:8000` (or an isolated test slot `http://wt1..5.localhost:8001..8005`).

## Topology Principles

1. **No Permanent Manager Layer:** Day-to-day shop operations are bounded, event-driven transactions. Machine-observable events (`Shop Action Item`, rebalance skew, Square payments, PO receipts) route deterministically from the bridge directly to the owning actor.
2. **Fast Human-Intake Router (`intake-router`):** Captures only information acquirable by humans (walk-ins, phone calls, paper supplier bills, tech `/board` notes, ad-hoc owner commands), asks at most 1 concise question if a mandatory physical field is missing, and dispatches clean tickets. Read-only in Frappe.
3. **1 Car Visit = 1 Parent Ticket (`car-worker`, `maxConcurrentRuns: 20`):** A single high-concurrency `Car Case Worker` handles `RO:<id>` and `SE:<id>` parent issues in parallel, with Paperclip keying each car's Antigravity `--conversation` per `issueId` for zero cross-car context pollution.
4. **Concurrency-1 Singleton Actors (Race & Firewall Boundaries):**
   - `capacity-actor` — Serializes all Service Bay & Technician `Schedule Entry` mutations.
   - `parts-actor` — Serializes stock reservations, storage bins, FIFO contention, and consolidated supplier POs.
   - `billing-actor` — Serializes AP (`Purchase Invoice`, `pay-purchase`) and AR (`deposit`, `Sales Invoice`, `checkout`) ERPNext ledger commits.
   - `comms-actor` — Structural **Context Firewall** for all outbound customer SMS/email (`Telnyx` / portal links / invoice delivery) with cooldown deduplication.
5. **Ephemeral Project Orchestrators:** Spawned on demand from `templates/project-orchestrator/AGENTS.md` for long-horizon initiatives (catalog re-pricing, 90-day labor calibration, monthly AP audits) and archived on completion.

## Ticket Naming & Peer Handoff Contract

- Parent Car Ticket: `RO:<ro_name>` (or `SE:<se_name>` before RO conversion; merged automatically on conversion).
- Rebalance Ticket: `REBALANCE:<YYYY-MM-DD>` (owned by `capacity-actor`).
- AP Bill Ticket: `AP:<supplier>:<bill_no>` (owned by `billing-actor`).
- Child Sub-Issue Handoff: When any actor hits a shared-resource or firewall boundary, use the shared handoff CLI (never raw `curl` or manual UUID lookups):
  - Delegate: `python -m paperclip.bridge.handoff --to <role> --title "<summary>" --payload-json @payload.json` (resolves UUID from `routing_map.json`, links `parentId=$PAPERCLIP_TASK_ID`, validates Context Firewall for `comms-actor`, and wakes the target actor).
  - Reply to parent: `python -m paperclip.bridge.handoff --reply-parent --body "<summary>" [--payload-json @result.json]` (comments on parent issue, closes current sub-issue, and wakes the parent owner).

## Per-Actor Frappe Attribution & Guardrails

Every actor runs with `ISM_ACTOR_ROLE=<role>`, authenticates to Frappe under its own service account (`agent-*@ism.local`), and is hard-enforced by `tools/actor_policy.py` + `rules/autonomy_policy.json`. In development (`ISM_AUTONOMY_MODE=autonomous`), monetary caps are `null` (uncapped auto-execute); required physical fields (`odometer_in`, `odometer_out`, `license_plate`, `color`, `LH`/`RH`, `bill_no`, `payment_method`) and the `comms-actor` Context Firewall are always strictly enforced.
