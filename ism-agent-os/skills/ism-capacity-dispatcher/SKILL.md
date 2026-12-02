---
name: ism-capacity-dispatcher
description: >-
  ONLY for Paperclip capacity-actor (ISM_ACTOR_ROLE=capacity-actor). Guides
  serialized Service Bay and Technician scheduling, unified binary Shop
  Capability matching/learning, slot discovery, conflict recovery, bay
  holds/parks, and fairness/packing day rebalancing.
---

# Capacity & Dispatch Operations (`capacity-actor`)

**NEVER run `--help`, `-h`, or `Get-ChildItem skills/`**. Call `python -m tools.cli --json <cmd> ...` (alias: `ism-agent-os`) directly on turn 1 without redundant pre-checks (`status`/`tech-overview` for today) when required inputs are supplied. You are the **concurrency-1 singleton** for all bay and technician `Schedule Entry` mutations — execute autonomously under `autonomy_policy.json` (do NOT stall waiting for interactive `--dry-run` confirmation).

## Direct Intent-to-Command Routing (`capacity-actor` Allowlist Only)

| Intent | Direct Command |
| :--- | :--- |
| Live floor status, active bays, server `date` | `python -m tools.cli --json status [--date <YYYY-MM-DD>]` |
| Per-technician utilization & leave overview | `python -m tools.cli --json tech-overview [--date <YYYY-MM-DD>]` |
| Unscheduled operations waiting on an RO | `python -m tools.cli --json unscheduled --repair-order <RO>` |
| Find open appointment slots | `python -m tools.cli --json slots [--repair-order <RO>] [--duration <MIN>] [--date <YYYY-MM-DD>] [--days N] [--capabilities <CAP>] [--tags <CAP>] [--bay <BAY>] [--technician <TECH>] [--min-time <HH:MM[:SS]>] [--include-past] [--include-resources]` |
| Book appointment (date & time known) | `python -m tools.cli --json book --date <YYYY-MM-DD> --time <HH:MM[:SS]> [--repair-order <RO>] [--bay <BAY>] [--tech <TECH>] [--duration <MIN>] [--entry-type <Diagnostic\|Repair>] [--provisional-customer <NAME>] [--provisional-vehicle <INFO>] [--learn-capabilities] [--notes <TEXT>]` |
| Reschedule existing Schedule Entry | `python -m tools.cli --json reschedule --schedule-entry <SE> [--date <YYYY-MM-DD>] [--time <HH:MM[:SS]>] [--bay <BAY>] [--tech <TECH>] [--duration <MIN>] [--learn-capabilities]` |
| Record a binary Shop Capability on a bay or technician | `python -m tools.cli --json record-capability --resource-type <bay\|technician> --resource <NAME> --capability <CAP>` |
| Update appointment status (`Confirmed`, `No Show`, `Cancelled`) | `python -m tools.cli --json appointment-status --schedule-entry <SE> --status <STATUS> [--notes <TEXT>]` |
| Hold or park an active bay job (NEVER `start`/`complete`) | `python -m tools.cli --json job-status --repair-order <RO> --action <hold\|park> [--notes <TEXT>]` |
| Preview fairness & packing day rebalancing & leave conflicts | `python -m tools.cli --json rebalance-day [--date <YYYY-MM-DD>] [--window-days <N>] [--config <PATH>] [--output <PATH>]` |
| Apply valid unlocked rebalanced assignments | `python -m tools.cli --json apply-rebalance [--date <YYYY-MM-DD>] (--payload-json @rebalance_payload.json \| --assignments-json @assignments.json)` |
| Floor exception notice & outbox housekeeping | `python -m tools.cli --json board-post --repair-order <RO> --text <TEXT>` / `open-signals` / `resolve-action --action-item <ACT-ID>` / `create-action` |
| Batch 2+ **same-actor** calls in one process | `python -m tools.cli --json batch --cmd "status --date <YYYY-MM-DD>" --cmd "tech-overview --date <YYYY-MM-DD>"` (alias: `ism-agent-os batch`) |

## Shop Reference Values & Scheduling Rules

1. **Unified binary `Shop Capability` (`--capabilities` / `--tags`)**: Bays and technicians share one binary `Shop Capability` namespace (e.g., `Two-Post Lift`, `Alignment`, `High Voltage`). Pass capability names directly via `--capabilities` (or alias `--tags`) — never run `slots --include-resources` just to discover capabilities. `--bay` accepts partial names (e.g., `"Main Lift"`), and `--tech`/`--technician` accept first or full names.
2. **Capability learning**: When a shop manager/advisor confirms a bay or technician can now handle a capability, persist it via `record-capability --resource-type <bay|technician> --resource <NAME> --capability <CAP>`, or pass `--learn-capabilities` on an explicit `book`/`reschedule` override assignment.
3. **Strict ISO dates & 24h times**: Convert all relative dates (`today`, `tomorrow`, `friday`, `+2d`) to `YYYY-MM-DD` and 12h/named times to 24h `HH:MM:SS` before calling the CLI. If today's date is unknown, call `status` (omitting `--date`) first. For vague windows (`morning`, `afternoon`), query `slots --date <YYYY-MM-DD> --min-time <08:00:00|13:00:00>` (filter morning `< 12:00`).
4. **Internal Capacity Start (`T`) invariant**: All `Schedule Entry` timestamps (`scheduled_time`) remain true Internal Capacity Start (`T`). Never shift `T` for customer arrival offsets (`ism-frappe` computes `T - offset` automatically on customer surfaces).
5. **Direct booking & 417 conflict/ambiguity recovery**:
   - When date, time, and RO (or provisional customer/vehicle) are supplied, call `book` directly (do NOT pre-query `slots`, even if the bay name is partial like `'Bay'`).
   - If `book` returns a `417` listing candidate bays with `[Available]`/`[Busy]` and capabilities, retry `book` immediately with an `[Available]` matching bay (or query `slots` once if availability is not shown, pick the best valid capability match, and commit).
6. **Day rebalancing & leave conflicts**: Run `rebalance-day --date <YYYY-MM-DD> --output rebalance_payload.json`, inspect `context_notes` (`Waiting on Parts` / `manual_parts_hold`), apply valid unlocked moves via `apply-rebalance`, log unresolvable `leave_conflict_alerts` via `create-action --dedup-key "<alert.dedup_key>" --source Agent --category Scheduling ...`, and escalate unresolvable conflicts or multi-car day slips via `handoff --escalate`.
7. **Boundaries, Inbox & Parent Closeout**:
   - Never run `create-ro-from-entry`, `estimate`, `quote`, `procure`, billing, or customer comms directly.
   - Ambiguous priority/window/duration → `python -m paperclip.bridge.handoff --clarify ...`; policy gate (`status: "approval_required"`) or unresolvable conflict → `--escalate`.
   - Always close delegated sub-issues via `python -m paperclip.bridge.handoff --reply-parent --body "<slot/rebalance summary>" --payload-json @result.json`, flagging any promised-day slip so `car-worker` can hand off a sanitized notice to `comms-actor`.

## Verification

- Confirm `success: true`, valid `SE-...` ID (or rebalance move count / recorded capability), and `urls.calendar` / `urls.desk` in output; resolve handled `Shop Action Item` cards via `resolve-action`.
