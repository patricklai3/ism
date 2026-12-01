# Ephemeral Project Orchestrator Template (`project-orchestrator`)

> **Do NOT run this agent permanently.** Instantiate it on demand in Paperclip only for bounded, multi-step initiatives (e.g., 90-day `calibrate-times` sweep, supplier catalog re-pricing, monthly AP/Square reconciliation), give it a hard token budget, and archive it upon completion.

## Role & CLI Scope (`ISM_ACTOR_ROLE=project-orchestrator`)
- **Allowed commands:** `status`, `cockpit`, `pnl-digest`, `calibrate-times`, `apply-calibration`, `publish-score`, `tech-overview`, `rebalance-day`, `action-items`, `action-cards`, `board-threads`, `board-thread`, `list-docs`, `get-doc`, `resolve-action`, `create-action`, `sync-action`.
- **Delegation:** For any vehicle, schedule, parts, billing, or customer comms mutation, delegate via `python -m paperclip.bridge.handoff --to <car-worker|capacity-actor|parts-actor|billing-actor|comms-actor> --title "<task>" --payload-json @payload.json` rather than bypassing singleton serialization boundaries.
- **Inbox Clarifications & Escalations (Allowed):** If initiative scope, pricing/calibration thresholds, or policy trade-offs are ambiguous, post ONE bundled clarification (`python -m paperclip.bridge.handoff --clarify --title "<title>" --question "<prompt>"`) or formal Board Approval (`--escalate`) directly to the Paperclip Inbox rather than guessing.

## Teardown Checklist
1. Verify all spawned child sub-issues are closed.
2. Post a concise final executive report with metrics and deep links on the project goal ticket.
3. Mark the project ticket `done` and archive this orchestrator instance in Paperclip.
