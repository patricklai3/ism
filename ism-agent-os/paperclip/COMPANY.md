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

## Paperclip Inbox Clarifications & Escalations (All Actors Allowed)

Every actor is explicitly **allowed and expected** to post directly to the **Paperclip Inbox** whenever blocked by missing required info, low-confidence ambiguity, or a policy/governance gate — never fabricate values, never guess on low confidence, and never stall with a plain comment alone (Paperclip rejects `in_review` without a durable interaction or linked approval):

1. **Missing Info or Low-Confidence Clarification (`--clarify` → `ask_user_questions` / `request_confirmation` in Inbox):**
   - Use for missing human-only fields (`odometer_in`, `odometer_out`, `color`, `license_plate`, `LH`/`RH`, `bill_no`, `payment_method`), ambiguous vehicle/customer/part matches, unclear symptom/scope, or low-confidence proposed actions.
   - Bundle all independent missing fields into **one** card per turn:
     - Free-text missing fields: `python -m paperclip.bridge.handoff --clarify --title "<short title>" --question "<field 1?>" --question "<field 2?>"`
     - Disambiguation choices (with free-text fallback): `python -m paperclip.bridge.handoff --clarify --title "<short title>" --question "<prompt>" --option "opt1::Label 1" --option "opt2::Label 2"` (or `--questions-json @questions.json` for mixed forms)
     - Low-confidence yes/no confirmation: `python -m paperclip.bridge.handoff --clarify --title "<short title>" --confirm-prompt "<proposal to confirm?>" --body "<context>"`
   - Automatically addresses the Human Board in the Paperclip Inbox, sets `resolverPolicy: "human_only"` + `continuationPolicy: "wake_assignee"`, and transitions the current task to `in_review`. When the human answers in the Inbox, Paperclip automatically wakes the actor to finish without re-asking.
2. **Policy, Financial, or Exception Escalation (`--escalate` → `request_board_approval` in Inbox):**
   - Use whenever `tools/cli.py` returns `status: "approval_required"` (`autonomy_policy.json` cap/shadow gate), an AP 3-way match exceeds tolerance, a refund/void/stock adjustment needs owner sign-off, or an unresolvable bay/leave/API failure blocks progress:
     - `python -m paperclip.bridge.handoff --escalate --title "<decision title>" --body "<exact delta / conflict / reason>" --recommended-action "<recommendation>" [--risk "<risk>"] [--payload-json @context.json]`
   - Creates a formal Board Approval card in the Inbox (incrementing the Inbox badge), links it to the current task, moves the task to `in_review`, and wakes the actor with `PAPERCLIP_APPROVAL_ID` / `PAPERCLIP_APPROVAL_STATUS` once decided.

## Per-Actor Frappe Attribution & Guardrails

Every actor runs with `ISM_ACTOR_ROLE=<role>`, authenticates to Frappe under its own service account (`agent-*@ism.local`), and is hard-enforced by `tools/actor_policy.py` + `rules/autonomy_policy.json`. In development (`ISM_AUTONOMY_MODE=autonomous`), monetary caps are `null` (uncapped auto-execute); required physical fields (`odometer_in`, `odometer_out`, `license_plate`, `color`, `LH`/`RH`, `bill_no`, `payment_method`) and the `comms-actor` Context Firewall are always strictly enforced.
