# ISM Agent OS

`ism-agent-os` supplies the skills, operational rules, CLI, Python client, and ingestion utilities that turn any AI agent platform into the operating system for a Frappe site with `ism` installed over direct Frappe REST (`/api/method/*` and `/api/resource/*`).

## Supported Agent Platforms

- **Google Antigravity**: Load as a workspace plugin via `.agents/skills.json`, or open directly as a workspace (`AGENTS.md`, `rules/AGENTS.md`, `skills/*/SKILL.md`).
- **Custom Agents**: Use `tools/cli.py` (`ism-agent-os`) or `tools/client.py` (`IsmAgentClient`).

## Quick Start

1. Copy `.env.example` to `.env` and enter your Frappe site URL and `Service Advisor` API credentials:

   ```bash
   cp .env.example .env
   ```

2. Run the zero-dependency REST connection diagnostic:

   ```bash
   python -m tools.cli test
   ```

3. Optional: install the CLI entrypoint (`ism-agent-os`) in editable mode:

   ```bash
   pip install -e . --no-build-isolation
   ```

## Included Paperclip Actor Skills

- `skills/ism-intake-router/SKILL.md`: Read-only entity resolution, human-only physical field gate, Inbox clarification, and deterministic routing (`intake-router`).
- `skills/ism-car-worker/SKILL.md`: Single-car Repair Order lifecycle — quotes, amendments, supplements, deferred work, check-in inspections, bay start/complete, and singleton delegation (`car-worker`).
- `skills/ism-capacity-dispatcher/SKILL.md`: Serialized dual-resource bay & technician scheduling, unified binary `Shop Capability` matching/learning, 417 conflict recovery, bay holds/parks, and fairness/packing day rebalancing (`capacity-actor`).
- `skills/ism-parts-specialist/SKILL.md`: Serialized FIFO stock allocation, Tesla-offset pricing, catalog & Tesla manual ingestion, consolidated POs, stock receipts, and Storage Bins (`parts-actor`).
- `skills/ism-billing-finance/SKILL.md`: Serialized ERPNext AR billing (`deposit`, `checkout`), AP 3-way match (`purchase-invoice`, `pay-purchase`), and EOD reconciliation (`billing-actor`).
- `skills/ism-customer-comms/SKILL.md`: Context Firewall outbound customer SMS/email, `send-approval`, 300s dedup cooldown, Telnyx `STOP` compliance, and inbound routing (`comms-actor`).
- `skills/ism-project-orchestrator/SKILL.md`: Ephemeral shop-wide initiatives — cockpit/P&L health scoring, operational time calibration, and WIP executive briefings (`project-orchestrator` template).

## CLI & Direct Frappe REST

`tools/cli.py` (`ism-agent-os`) exposes curated shop subcommands (`quote`, `intake-slots`, `amend-quote`, `send-approval`, `slots`, `book`, `reschedule`, `record-capability`, `appointment-status`, `rebalance-day`, `apply-rebalance`, `create-ro-from-entry`, `estimate`, `status`, `cockpit`, `pnl-digest`, `publish-score`, `job-status`, `deposit`, `ingest-parts`, `price-part`, `alternates`, `fetch-tesla`, `tesla-generations`, `import-tesla`, `ingest-tesla`, `decode-vin`, `search-vehicles`, `vehicle-info`, `link-vehicle-customer`, `inspection-templates`, `apply-inspection`, `get-inspection`, `record-inspection`, `check-stock`, `procure`, `pay-purchase`, `purchase-invoice`, `tech-overview`, `unscheduled`, `receive-po`, `checkout`, `toggle-service`, `add-supplement`, `duplicate-side`, `deferred`, `add-deferred`, `action-items`, `open-signals`, `board-threads`, `board-thread`, `board-post`, `create-action`, `resolve-action`, `batch`) plus generic Frappe REST commands (`list-docs`, `get-doc`, `create-doc`, `update-doc`, `call-method`). Parts pricing rules and thresholds are configured in `rules/parts_pricing.json` and documented in `rules/PARTS_PRICING.md`.

All calls connect directly to Frappe REST endpoints (`/api/method/*` and `/api/resource/*`).
