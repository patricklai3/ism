# ISM Agent OS

This repository provides the skills, CLI, direct Frappe REST client, and ingestion tools to operate a Frappe + ISM automotive repair shop through any AI agent platform.

See [Core Operational Rules](rules/AGENTS.md) for required safety invariants and status values.

## Repository Layout

- `rules/AGENTS.md`: Mandatory shop invariants, status values, and CLI rules.
- `skills/`: Paperclip actor-scoped Standard Operating Procedures (`ism-intake-router`, `ism-car-worker`, `ism-capacity-dispatcher`, `ism-parts-specialist`, `ism-billing-finance`, `ism-customer-comms`, `ism-project-orchestrator`).
- `tools/cli.py`: Zero-dependency CLI (`python -m tools.cli` / `ism-agent-os`) exposing all curated shop workflows (quotes, scheduling, vehicle intelligence, check-in inspections, parts/alternates/Tesla ingestion, floor control, checkout) and generic Frappe REST commands.
- `tools/client.py`: Programmatic Python client (`IsmAgentClient`) talking directly to Frappe REST (`/api/method/*` and `/api/resource/*`).
- `ingestion/`: Normalizers and parsers for supplier catalogs and Tesla service manuals.
- `scripts/`: Live verification (`verify_connection.py`) and end-to-end shop walkthrough (`demo_shop_flow.py`).
