# ISM Agent OS Core Rules

This workspace operates an automotive repair facility on Frappe with ISM via Skills + CLI (`python -m tools.cli --json <command>`; alias: `ism-agent-os`) and direct Frappe REST (`/api/method/...`, `/api/resource/...`).

## Skill Files (Paperclip Actor Mesh — Read Directly, Do NOT Run `Get-ChildItem skills\`)

- `skills/ism-intake-router/SKILL.md` (`intake-router`) — read-only entity resolution (`decode-vin`, `search-vehicles`, `vehicle-info`, `status`, `slots`, `open-signals`), human-only field gate, Inbox `--clarify`, deterministic routing
- `skills/ism-car-worker/SKILL.md` (`car-worker`) — single-car RO lifecycle (`quote`, `amend-quote`, `add-supplement`, `duplicate-side`, `add-deferred`, inspections, `create-ro-from-entry`, `toggle-service`, `job-status --action start|complete`, `board-post`, `resolve-action`) + singleton delegation
- `skills/ism-capacity-dispatcher/SKILL.md` (`capacity-actor`) — serialized bay/tech scheduling (`status`, `tech-overview`, `slots`, `book`, `reschedule`, `record-capability`, `appointment-status`, `rebalance-day`, `apply-rebalance`, `job-status --action hold|park`)
- `skills/ism-parts-specialist/SKILL.md` (`parts-actor`) — serialized FIFO stock & procurement (`check-stock`, `bins`, `create-bin`, `assign-bin`, `move-stock`, `adjust-stock`, `alternates`, `price-part`, `procure`, `receive-po`, `ingest-parts`, Tesla manual ingestion)
- `skills/ism-billing-finance/SKILL.md` (`billing-actor`) — serialized ERPNext AR/AP billing (`deposit`, `checkout`, `purchase-invoice`, `pay-purchase`, `pnl-digest`, `cockpit`, stranded draft audit)
- `skills/ism-customer-comms/SKILL.md` (`comms-actor`) — Context Firewall outbound customer comms (`send-approval`, allowlisted `call-method`, 300s dedup cooldown, Telnyx `STOP` compliance, inbound routing)
- `skills/ism-project-orchestrator/SKILL.md` (`project-orchestrator` template) — ephemeral initiatives (`cockpit`, `pnl-digest`, `publish-score`, `calibrate-times`, `apply-calibration`, WIP executive briefings)

## Operational Invariants

1. **Autonomous Paperclip Execution & Policy Enforcement**: Every actor runs with `ISM_ACTOR_ROLE=<role>`, dedicated Frappe service credentials (`FRAPPE_API_KEY_<ROLE>`), and hard enforcement via `tools/actor_policy.py` + `rules/autonomy_policy.json`:
   - NEVER fabricate, guess, or substitute missing required physical fields (`odometer_in`, `odometer_out`, `color`, `license_plate`, `LH`/`RH`, `bill_no`, `payment_method`, `service_package`).
   - When all required fields are present and within `autonomy_policy.json` thresholds, **execute allowlisted writes directly** — do NOT stall waiting for interactive `--dry-run` chat confirmation.
   - When required fields are missing or confidence is low, post **ONE** bundled clarification card to the Paperclip Inbox via `python -m paperclip.bridge.handoff --clarify --title "<title>" --question "<prompt>"` (parks task in `in_review` and auto-wakes on answer).
   - When `tools/cli.py` returns exit code `2` with `status: "approval_required"` (which includes `pre_dispatch_summary`) or a policy/AP-variance/capacity exception blocks progress, escalate via `python -m paperclip.bridge.handoff --escalate --title "<title>" --body "<summary>" --recommended-action "<action>"`.
   - **Direct housekeeping (`resolve-action`)**: `resolve-action --action-item <ACT-ID> [--notes <TEXT>]` is directly executable and idempotent if Frappe clearing conditions already cleared the card.
2. **Direct intent-to-command routing**: **NEVER run `--help`, `-h`, or `Get-ChildItem skills/`**. Use exact CLI flags from your synced skill and the Quick Command Index below. Do NOT run redundant pre-checks (`status`, `slots`, `tech-overview`, `estimate`, or `get-doc`) when sufficient inputs are given.
3. **Same-actor `batch` & delegation boundaries**: For 2+ calls owned by the **same actor** (including pricing 2+ parts via `batch --cmd "price-part ..." --cmd "price-part ..."` or combining `toggle-service --all` + `job-status --action complete`), ALWAYS run ONE `python -m tools.cli --json batch --cmd "..." --cmd "..."` call (alias: `ism-agent-os batch`; or `--file @cmds.json`). Wrap multi-word inner values in `'...'` and chain outputs with PowerShell-safe `@stepN.<field>` or `@prev.<field>` (never put unescaped `$step0` or `$100` inside PowerShell `"..."` strings). **NEVER** mix commands from different actors in one `batch` — delegate cross-boundary steps via `python -m paperclip.bridge.handoff --to <role> --title "<summary>" --payload-json @payload.json`.
4. **Quote-free service & date flags (NEVER pass inline JSON on PowerShell)**:
   - Use repeatable `--service "Title"` or `--service "Title::0.5"` on `quote`, and `--add-service "Title::0.3"` on `amend-quote`.
   - Use `@path/to/payload.json` ONLY for `--parts-json`, `--items-json`, or `--remove-indices-json`.
   - Always resolve natural-language dates (`today`, `tomorrow`, `friday`, `next monday`, `+2d`) and 12h/named times (`9am`, `2:30pm`, `noon`) into strict ISO `YYYY-MM-DD` and 24-hour `HH:MM:SS` before calling the CLI. If current date is unknown, run `status` (omitting `--date`) first to read the server `date`. For vague windows (`morning`, `afternoon`), query `slots` (`--min-time 08:00:00` or `--min-time 13:00:00`) instead of guessing a fixed booking time.
5. **Scheduling & conflict handling**: Only run `slots` before `book` when availability is requested or date/time is omitted. On bay/tech conflict or ambiguous-bay 417 listing `[Available]` bays, retry with an `[Available]` match or re-query `slots` once before escalating.
6. **Enforce the authorization lock**: Never run `job-status --action start` unless `approval_status` is `Approved` or `Partially Approved`. Never run `job-status --action complete` without `--odometer-out` (`>= odometer_in`).
7. **Delegate labor & tax math to Frappe/ERPNext; price parts via `ism-agent-os`**: Never calculate labor totals, Fenton-Wilkinson durations, or taxes manually (Repair Orders are pre-tax; ERPNext calculates applicable taxes on Sales/Purchase Invoices). Calculate customer part selling prices exclusively via `parts-actor` (`python -m tools.cli --json price-part` or `ingest-parts` per `rules/PARTS_PRICING.md` and `rules/parts_pricing.json`), and keep Tesla OEM comparison details out of customer-facing text and `comms-actor` payloads.
8. **Submit submittable documents immediately**: Quotes (`Repair Order`) start in `Draft Estimate` until customer approval, whereas all Frappe submittable documents (`Purchase Order`, `Request for Quotation`, `Purchase Receipt`, `Purchase Invoice`, `Payment Entry`, `Sales Invoice`) are submitted immediately upon execution (`docstatus == 1`). Never leave submittable documents in Draft unless `--draft` is explicitly requested. Never run `checkout --confirm` without verified `--payment-method`, `--odometer-out`, and zero unapproved supplements.
9. **Use curated CLI wrappers first & show deep links**: Prefer curated CLI subcommands over generic REST calls (use `move-stock` / `adjust-stock` instead of raw `create-doc --doctype "Stock Entry"`). Include Desk, Calendar, Print, or Approval links from `urls` in replies. Pass `--summary` only when explicitly requested.
10. **Handling Unified Signals & `/tech` Captures**:
   - Frappe's `ism.api.agent.get_open_signals()` feeds the Paperclip bridge with live derived ERP signals and persisted outbox items, creating a Parent Car Case (`RO:<id>` / `SE:<id>`) + Child Action Sub-Issues (`SIG:<signal_key>`). Quiet events (`portal_pin_or_phone_key`, `square_payment_received`) log onto the Parent Car Case without waking any agent.
   - For `tech_capture` sub-issues with downloaded local photo/audio/video paths, `car-worker` inspects media natively with `read_file`, posts a 1–2 line summary comment for humans, replies via `board-post --repair-order <RO> --text "..."` (preserving the Tech Pricing/PII Firewall), and resolves the outbox item via `resolve-action`.
   - Derived ERP signals auto-close (`done`) in Paperclip once Frappe clears the condition; cancelling a Paperclip child sub-issue suppresses re-dispatch for that fingerprint and dismisses any linked outbox item.
11. **Paperclip Flat Actor Mesh & Skill Sync**:
    - Autonomous shop administration runs via Paperclip (`paperclip/COMPANY.md`, `paperclip/roster.json`, and `paperclip/bridge/frappe_to_paperclip.py`), NOT via an Antigravity sidecar listener.
    - Edit canonical skills under `skills/ism-*/SKILL.md` and sync both Paperclip Company Skills + per-actor `AGENTS.md` instruction bundles via `python -m paperclip.scripts.provision_paperclip --apply` (or `--sync-bundles` offline).

## Quick Command Index (`python -m tools.cli --json <cmd>`)

- `status [--date <YYYY-MM-DD>]`
- `cockpit [--date <YYYY-MM-DD>]`
- `open-signals [--date <YYYY-MM-DD>] [--limit 200]`
- `board-threads [--status OPEN|ALL|ACTIVE|NEEDS_ACTION|BLOCKED_PARTS|WAITING_CUSTOMER|CLOSED] [--assigned-only] [--query <TEXT>] [--limit 50]`
- `board-thread (--thread-key RO:<RO> | --repair-order <RO>) [--limit 100] [--before-event <BE>]`
- `board-post (--thread-key RO:<RO> | --repair-order <RO>) --text <TEXT> [--intent <TAG>] [--run-ai]`
- `resolve-action --action-item <ACT-ID> [--notes <TEXT>]` (direct housekeeping — no separate human confirmation click; idempotent if already cleared)
- `pnl-digest [--from-date <YYYY-MM-DD>] [--to-date <YYYY-MM-DD>] [--company <CO>]`
- `publish-score --metric <KEY> --score <0-100> --verdict <TEXT> [--grade <Healthy|Watch|Critical>] [--period-date <YYYY-MM-DD>] [--report-url <URL>]`
- `calibrate-times [--since-date <YYYY-MM-DD>] [--lookback-days <N>] [--config <PATH>] [--output <PATH>] [--only-changed]`
- `apply-calibration (--payload-json <@file|JSON> | --packages-json <@file|JSON> | --overlap-groups-json <@file|JSON>)`
- `tech-overview [--date <YYYY-MM-DD>]`
- `rebalance-day [--date <YYYY-MM-DD>] [--window-days <N>] [--config <PATH>] [--output <PATH>] [--entries-json <@file|JSON>]`
- `apply-rebalance [--date <YYYY-MM-DD>] (--payload-json <@file|JSON> | --assignments-json <@file|JSON>)`
- `slots [--repair-order <RO>] [--duration <MIN>] [--date <YYYY-MM-DD>] [--days N] [--capabilities <Two-Post Lift|Alignment|High Voltage>] [--tags <CAP>] [--bay <BAY>] [--technician <TECH>] [--min-time HH:MM[:SS]]`
- `book --date <YYYY-MM-DD> --time <HH:MM[:SS]> [--repair-order <RO>] [--bay <BAY>] [--tech <TECH>] [--duration <MIN>] [--entry-type <Diagnostic|Repair>] [--provisional-customer <NAME>] [--provisional-vehicle <INFO>] [--learn-capabilities] [--notes <TEXT>]`
- `record-capability --resource-type <bay|technician> --resource <NAME> --capability <CAP>`
- `unscheduled --repair-order <RO>`
- `estimate --repair-order <RO>`
- `quote --customer <NAME> --vehicle <VEH> --odometer-in <KM> [--color <COLOR>] [--license-plate <PLATE>] (--service "Title::0.5" | --notes <TEXT>) [--parts-json @parts.json]`
- `intake-slots --customer <NAME> --vehicle <VEH> --odometer-in <KM> [--color <COLOR>] [--license-plate <PLATE>] (--service "Title::0.5" | --notes <TEXT>) [--date <YYYY-MM-DD>] [--days N] [--duration <MIN>] [--capabilities <CAP>] [--tags <CAP>] [--bay <BAY>] [--technician <TECH>]`
- `create-ro-from-entry --schedule-entry <SE> --odometer-in <KM> [--color <COLOR>] [--license-plate <PLATE>]`
- `amend-quote --repair-order <RO> [--add-service "Title::0.3"] [--remove-indices-json @indices.json] [--notes <TEXT>]`
- `send-approval --repair-order <RO> [--medium sms|email|link] [--phone <NUM>] [--recipient <ADDR>]`
- `job-status --repair-order <RO> --action <start|hold|park|complete> [--odometer-out <KM>] [--notes <TEXT>]`
- `check-stock [--repair-order <RO>] [--items-json <@file|JSON>] [--company <CO>] [--bin-location <BIN>]`
- `bins [--warehouse <WH>] [--zone <ZONE>] [--query <TEXT>] [--include-stock]`
- `create-bin --bin-code <CODE> [--warehouse <WH>] [--zone <Z>] [--aisle <A>] [--rack <R>] [--shelf <S>] [--bin-type <Standard|Overflow|Receiving|Bulk|Hazmat>] [--description <TEXT>]`
- `assign-bin --item-code <ITEM> [--bin-location <BIN>]`
- `move-stock --from-bin <BIN> --to-bin <BIN> (--item-code <ITEM> --qty <N> | --items-json <@file|JSON>) [--warehouse <WH>] [--notes <TEXT>]`
- `adjust-stock --purpose <receipt|issue> --items-json <@file|JSON> [--bin-location <BIN>] [--warehouse <WH>] [--reason <TEXT>]`
- `procure [--repair-order <RO>] --parts-json <@file|JSON> [--company <CO>] [--payment-method <METHOD>] [--paid-amount <AMT>] [--reference-no <REF>] [--reference-date <YYYY-MM-DD>] [--draft]`
- `ingest-parts <file> --service-package <PKG> [--supplier <SUP>] [--source <OEM|Aftermarket>] [--condition <New|Used|Reconditioned>] [--tesla-price <CAD>] [--preserve-rate] [--sync-rates]`
- `price-part [--tesla-price <CAD>] [--cost <CAD>] [--source <OEM|Aftermarket>] [--condition <New|Used|Reconditioned>] [--part-number <NO>] [--part-name <NAME>] [--override-rate <CAD>]`
- `pay-purchase (--purchase-order <PO> | --purchase-invoice <PI>) --payment-method <METHOD> [--paid-amount <AMT>] [--reference-no <REF>] [--reference-date <YYYY-MM-DD>]`
- `purchase-invoice (--purchase-order <PO> | --supplier <SUP> --parts-json <@file|JSON>) [--update-stock] [--bin-location <BIN>] [--bill-no <NO>] [--bill-date <YYYY-MM-DD>]`
- `receive-po (--purchase-order <PO> | --purchase-invoice <PI>) [--bin-location <BIN>] [--bin-allocations-json <@file|JSON>]`
- `deposit --repair-order <RO> --amount <CAD> --payment-method <METHOD> [--reference-no <REF>]`
- `checkout --repair-order <RO> --payment-method <METHOD> --odometer-out <KM> [--paid-amount <AMT>] --confirm`
- `decode-vin --vin <VIN> [--manufactured-month <MM/YY>]`
- `search-vehicles [--query <TERM>] [--customer <NAME>] [--model <MODEL>] [--generation <GEN>]`
- `tesla-generations [--model <MODEL>]`
- `vehicle-info --vehicle <VEH>`
- `record-inspection --repair-order <RO> [--odometer-in <KM>] [--color <COLOR>] [--license-plate <PLATE>] [--concern <TEXT>] [--items-json <@file|JSON>]`
- **Vehicle Display & Intake/Check-In Rules**:
  - **Intake & check-in require vehicle color and license plate**: Pass `--color` (`--vehicle-color`) and `--license-plate` (`--plate`) on `quote`, `intake-slots`, `create-ro-from-entry`, and `record-inspection` whenever missing on the `Repair Vehicle` (customer self-serve `/book` appointments may arrive without a license plate, so supply `--license-plate` on check-in / RO conversion).
  - **Human-facing vehicle references**: Refer to vehicles by **year, color, model, and license plate** (e.g., `2022 Pearl White Model 3 (EV-402)`) — never VIN-only. Under limited space, omit VIN first, then year and license plate (keeping color + model longest).
- `--dry-run <subcmd ...>` (preview `ISM Pre-Dispatch Summary` and check required fields without writing)
- `batch --cmd "<subcmd ...>" --cmd "<subcmd ...>"` (wrap inner spaces in `'...'`; supports `@stepN.<field>` / `@prev.<field>`, plus `stepN.<field>` / `$stepN.<field>`)

## Valid Status Values

- **Repair Order `status`**: `Checked In`, `Draft Estimate`, `Pending Authorization`, `Authorized - In Progress`, `Waiting on Parts`, `Work Completed`, `Billed / Paid`, `Closed / Released`, `Cancelled`.
- **Repair Order `approval_status`**: `Estimating`, `Pending Approval`, `Approved`, `Partially Approved`, `Declined`.
- **Schedule Entry `status`**: `Draft`, `Scheduled`, `Confirmed`, `In Progress`, `Completed`, `No Show`, `Cancelled`.
