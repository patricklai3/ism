---
name: ism-shop-executive
description: >-
  Produces daily shop intelligence reports covering bay occupancy, technician utilization,
  pending customer approvals, parts holds, and completed revenue. Use when a manager or
  owner asks for shop performance, bottlenecks, or end-of-day summaries.
---

# Shop Executive Intelligence

**NEVER run `--help`, `-h`, or `Get-ChildItem skills/`**. Use `python -m tools.cli --json <cmd> ...` (alias: `ism-agent-os`) directly with the exact flags below.

## 1. Gather Live Shop Telemetry & Cockpit View

1. Inspect computed gauges, coupled Bay × Technician bottlenecks, and state-aware Action Queue in JSON via `python -m tools.cli --json cockpit [--date <YYYY-MM-DD>]` (the web UI is served natively on Frappe at `/cockpit`).
2. Or run `python -m tools.cli --json batch --cmd "status --date <YYYY-MM-DD>" --cmd "tech-overview --date <YYYY-MM-DD>"` (or omit `--date` for today) to collect active bays, on-duty technicians, scheduled appointments, and utilization in one call.

## 2. Query Work-in-Progress, Action Queue, and Bottlenecks

1. Run `python -m tools.cli --json list-docs --doctype "Repair Order" --filter "status=not in:Closed / Released,Cancelled" --fields "name,customer,vehicle,status,approval_status,grand_total,outstanding_amount" --limit 50` (add `--filter "customer=<NAME>"` when querying a specific fleet or customer; use `--fields` / `--filter` directly instead of piping truncated output into Python).
2. Run `python -m tools.cli --json action-items --status Open` to surface synced irregularities, shortages, or escalations (including routine system events like portal approvals, PIN updates, Square payments, self-serve bookings/reschedules, and parts-ready notices, which belong in `/cockpit` and `action-items` rather than the exception-only `/board`). When handed one or more Shop Board `ACT-...` IDs (or drilling into active RO board cards), run `python -m tools.cli --json action-cards --action-item <ACT-1> [<ACT-2> ...]` (or `--repair-order <RO>`) for the single-request context bundle (RO summary, exception capture transcript, media links, and clearing conditions), or `python -m tools.cli --json board-threads --status OPEN` to scan active RO threads (with `exception_event_count`). Mark handled items done directly via `python -m tools.cli --json resolve-action --action-item <ID> [--notes <TEXT>]` (direct housekeeping, no extra confirmation click; idempotent if already auto-cleared), or snooze/dismiss via `python -m tools.cli --json sync-action`. Only call `python -m tools.cli --json board-post --repair-order <RO> --text <TEXT>` when sending a direct floor message to the technician. Use `python -m tools.cli --json vehicle-info --vehicle <VEH>` or `python -m tools.cli --json get-inspection --repair-order <RO>` when drilling into specific vehicle history or walkaround completion.
3. Group active Repair Orders into clear operational buckets:
   - **Pending Authorization**: Quotes awaiting customer signature.
   - **Waiting on Parts**: Vehicles stalled in bays or lot due to parts deficits.
   - **Authorized - In Progress**: Vehicles actively on lifts.
   - **Work Completed / Unpaid**: Finished jobs ready for billing and release.

## 3. Evening & Catch-Up Shop Health Scoring

When asked for an evening P&L / shop health run (or when `cockpit` shows `pnl_health` is `Stale`):

1. Run `python -m tools.cli --json batch --cmd "cockpit" --cmd "pnl-digest"` to pull exact server-computed P&L totals, Effective Labor Rate, realized parts margin, GL net profit, unbilled WIP, and next-open-day bookings.
2. Score `pnl_health` (`0–100`, grade `Healthy`/`Watch`/`Critical`) from server margins, ELR, parts margin %, and net profit, plus `tomorrow_readiness` (`0–100`) from next-day bookings vs. stock, open POs, and technician availability. Never recompute taxes or alter server totals.
3. Preview (`--dry-run`) `publish-score` for each health score (including Frappe P&L report `report_url`) and log concrete operational irregularities using `python -m tools.cli --dry-run create-action --dedup-key "<rule>:<target>" --source Agent ...` so all manager workstations sync cleanly after confirmation.

## 4. Periodic Operational Time Calibration

When asked to calibrate service package durations or review FRT accuracy (weekly or on demand):

1. Run `python -m tools.cli --json calibrate-times --output calibration_payload.json` (read-only; fetches completed RO time logs, runs local Bayesian + alternating ridge deconvolution using `rules/time_calibration.json`, and writes the apply payload).
2. Present concise Markdown tables for:
   - Proposed operational `calibrated_median_minutes` / `calibrated_sigma` updates vs. static billing FRT (`standard_labor_hours`, which calibration never modifies).
   - Proposed same-corner `Service Overlap Group` factor updates (respecting any `manual_overlap_factor` overrides).
   - `flagged_time_logs` skipped due to `needs_review=1`, `exclude_from_calibration=1`, or outlier ratios so the manager can fix timestamps or toggle flags directly on the `Repair Order Time Log`.
   - `drift_alerts` where operational time deviates significantly from billing FRT.
3. Preview writes via `python -m tools.cli --dry-run apply-calibration --payload-json @calibration_payload.json` (and optionally batch `--dry-run create-action --dedup-key "frt_drift:<PKG>" --source Agent --category Operations --title "FRT Drift Review: <PKG>" ...` for significant pricing drift so it surfaces on `/cockpit`).
4. Execute the live write only after explicit manager confirmation.

## 5. Present Executive Briefing

1. Format the report as concise Markdown tables with total dollar values, bay occupancy ratio, and top bottlenecks.
2. Highlight actionable next steps (for example: follow up on pending SMS approvals or expedite holds).
3. Never alter accounting totals or compute custom tax estimates; report exact server fields (`grand_total`, `outstanding_amount`).

## Verification

- Cross-check bay and appointment counts against `status` output before presenting totals.
