#!/usr/bin/env python3
"""Idempotent provisioner that loads the ISM Flat Actor Mesh into a Paperclip instance."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

PAPERCLIP_DIR = Path(__file__).resolve().parents[1]
AGENT_OS_ROOT = PAPERCLIP_DIR.parent
if str(AGENT_OS_ROOT) not in sys.path:
	sys.path.insert(0, str(AGENT_OS_ROOT))

from paperclip.bridge.paperclip_client import (
	PaperclipApiError,
	PaperclipClient,
	PaperclipConfig,
)
from tools.config import _parse_dotenv


def load_paperclip_env(env_file: str | Path | None = None) -> dict[str, str]:
	"""Load .env.paperclip (if present) merged with process environment variables."""
	merged: dict[str, str] = {}
	candidates: list[Path] = []
	if env_file:
		candidates.append(Path(env_file).expanduser().resolve())
	else:
		default_env = PAPERCLIP_DIR / ".env.paperclip"
		if default_env.is_file():
			candidates.append(default_env)
		root_env = AGENT_OS_ROOT / ".env"
		if root_env.is_file():
			candidates.insert(0, root_env)

	for path in candidates:
		if path.is_file():
			merged.update(_parse_dotenv(path))

	for k, v in os.environ.items():
		if v != "":
			merged[k] = v
	return merged


def expand_roster_agents(
	roster: Mapping[str, Any],
	env: Mapping[str, str],
) -> list[dict[str, Any]]:
	"""Expand roster.json actors (including pooled workers) into concrete Paperclip agent payloads."""
	adapter_type = (env.get("PAPERCLIP_ADAPTER_TYPE") or "antigravity_local").strip() or "antigravity_local"
	autonomy_mode = (env.get("ISM_AUTONOMY_MODE") or "autonomous").strip() or "autonomous"
	frappe_url = (env.get("FRAPPE_URL") or "http://localhost:8000").strip()
	frappe_site = (env.get("FRAPPE_SITE") or "").strip()
	env_file_path = str((PAPERCLIP_DIR / ".env.paperclip").resolve())

	expanded: list[dict[str, Any]] = []
	for actor in roster.get("actors") or []:
		base_id = str(actor["id"]).strip()
		role = str(actor["role"]).strip()
		paperclip_role = str(actor.get("paperclip_role") or "general").strip()
		pool_size = max(1, int(actor.get("pool_size") or 1))
		instr_rel = str(actor["instructions_path"])
		instr_abs = (PAPERCLIP_DIR / instr_rel).resolve()
		instr_text = instr_abs.read_text(encoding="utf-8") if instr_abs.is_file() else ""
		model_id = str(actor.get("model") or "gemini-4-hydrogen-medium").strip()

		env_suffix = role.upper().replace("-", "_")
		actor_env: dict[str, str] = {
			"ISM_ACTOR_ROLE": role,
			"ISM_AUTONOMY_MODE": autonomy_mode,
			"ISM_AGENT_OS_ROOT": str(AGENT_OS_ROOT),
			"ISM_PAPERCLIP_ENV_FILE": env_file_path,
			"FRAPPE_URL": frappe_url,
		}
		if frappe_site:
			actor_env["FRAPPE_SITE"] = frappe_site
		actor_key = (env.get(f"FRAPPE_API_KEY_{env_suffix}") or "").strip()
		actor_secret = (env.get(f"FRAPPE_API_SECRET_{env_suffix}") or "").strip()
		if actor_key and actor_secret:
			actor_env[f"FRAPPE_API_KEY_{env_suffix}"] = actor_key
			actor_env[f"FRAPPE_API_SECRET_{env_suffix}"] = actor_secret

		interval_sec = int(actor.get("heartbeat_interval_sec") or 0)
		for idx in range(1, pool_size + 1):
			slug = f"{base_id}-{idx}" if pool_size > 1 else base_id
			display_name = f"{actor['name']} {idx}" if pool_size > 1 else str(actor["name"])
			instance_env = dict(actor_env)
			instance_env["ISM_ACTOR_INSTANCE"] = slug
			typed_env = {k: {"type": "plain", "value": v} for k, v in instance_env.items()}

			payload: dict[str, Any] = {
				"name": display_name,
				"role": paperclip_role,
				"title": str(actor.get("description") or display_name)[:120],
				"reportsTo": None,  # Flat depth-1 mesh under Human Board (zero middle managers)
				"capabilities": str(actor.get("description") or ""),
				"adapterType": adapter_type,
				"adapterConfig": {
					"cwd": str(AGENT_OS_ROOT),
					"command": "agy",
					"model": model_id,
					"graceSec": 15,
					"timeoutSec": 0,
					"dangerouslySkipPermissions": True,
					"instructionsFilePath": str(instr_abs),
					"instructionsBundleMode": "external",
					"env": typed_env,
				},
				"runtimeConfig": {
					"heartbeat": {
						"enabled": interval_sec > 0,
						"intervalSec": interval_sec if interval_sec > 0 else 3600,
						"wakeOnDemand": True,
						"maxConcurrentRuns": int(actor.get("max_concurrency") or 1),
					}
				},
				"budgetMonthlyCents": int(float(actor.get("monthly_budget_usd") or 20) * 100),
				"metadata": {
					"ism_actor_role": role,
					"ism_actor_slug": slug,
					"ism_frappe_user": actor.get("frappe_user"),
					"ism_model_tier": actor.get("model_tier"),
					"instructions_preview_chars": len(instr_text),
				},
			}
			expanded.append(payload)
	return expanded


def provision_paperclip(
	*,
	roster_path: Path | None = None,
	env_file: str | Path | None = None,
	apply: bool = False,
	client: PaperclipClient | None = None,
	runtime_dir: Path | None = None,
) -> dict[str, Any]:
	"""Upsert the ISM company and flat actor mesh into Paperclip and save routing_map.json."""
	env = load_paperclip_env(env_file)
	resolved_roster = roster_path or (PAPERCLIP_DIR / "roster.json")
	roster = json.loads(resolved_roster.read_text(encoding="utf-8"))
	agent_payloads = expand_roster_agents(roster, env)

	if not apply:
		return {
			"mode": "dry_run",
			"paperclip_url": env.get("PAPERCLIP_URL", "http://localhost:3100"),
			"frappe_url": env.get("FRAPPE_URL", "http://localhost:8000"),
			"company": roster["company"],
			"agent_count": len(agent_payloads),
			"agents": [
				{
					"slug": a["metadata"]["ism_actor_slug"],
					"role": a["metadata"]["ism_actor_role"],
					"paperclipRole": a["role"],
					"adapterType": a["adapterType"],
					"model": a["adapterConfig"]["model"],
					"maxConcurrentRuns": a["runtimeConfig"]["heartbeat"]["maxConcurrentRuns"],
					"frappe_user": a["metadata"]["ism_frappe_user"],
					"budgetMonthlyCents": a["budgetMonthlyCents"],
				}
				for a in agent_payloads
			],
		}

	pc_client = client or PaperclipClient(
		PaperclipConfig(
			url=env.get("PAPERCLIP_URL", "http://localhost:3100"),
			api_token=env.get("PAPERCLIP_API_TOKEN", ""),
			company_id=env.get("PAPERCLIP_COMPANY_ID", ""),
		)
	)

	company_spec = roster["company"]
	company_id = (env.get("PAPERCLIP_COMPANY_ID") or "").strip()
	default_responsible_user_id = (env.get("PAPERCLIP_DEFAULT_USER_ID") or "").strip()
	if not company_id:
		existing_companies = pc_client.list_companies()
		match = next(
			(
				c
				for c in existing_companies
				if c.get("slug") == company_spec["slug"] or c.get("name") == company_spec["name"]
			),
			None,
		)
		if match and match.get("id"):
			company_id = str(match["id"])
			if not default_responsible_user_id:
				default_responsible_user_id = str(match.get("defaultResponsibleUserId") or "").strip()
		else:
			created = pc_client.create_company(
				{
					"name": company_spec["name"],
					"slug": company_spec["slug"],
					"description": company_spec.get("description", ""),
				}
			)
			company_id = str(created.get("id") or "")
			if not default_responsible_user_id:
				default_responsible_user_id = str(created.get("defaultResponsibleUserId") or "").strip()
			if not company_id:
				raise PaperclipApiError("Paperclip did not return a company id on creation.")
	elif not default_responsible_user_id and hasattr(pc_client, "get_company"):
		try:
			company_obj = pc_client.get_company(company_id)
			default_responsible_user_id = str(company_obj.get("defaultResponsibleUserId") or "").strip()
		except PaperclipApiError:
			pass

	existing_agents = pc_client.list_agents(company_id)
	by_slug: dict[str, dict[str, Any]] = {}
	by_name: dict[str, dict[str, Any]] = {}
	for ag in existing_agents:
		meta = ag.get("metadata") if isinstance(ag.get("metadata"), Mapping) else {}
		slug = str(meta.get("ism_actor_slug") or ag.get("slug") or ag.get("urlKey") or "").strip()
		if slug:
			by_slug[slug] = ag
		ag_name = str(ag.get("name") or "").strip()
		if ag_name:
			by_name[ag_name] = ag

	routing_roles: dict[str, list[str]] = {}
	agent_records: list[dict[str, Any]] = []

	for payload in agent_payloads:
		slug = str(payload["metadata"]["ism_actor_slug"])
		ism_role = str(payload["metadata"]["ism_actor_role"])
		existing = by_slug.get(slug) or by_name.get(str(payload["name"]))
		if existing and existing.get("id"):
			saved = pc_client.update_agent(str(existing["id"]), payload)
			action = "updated"
			agent_id = str(saved.get("id") or existing["id"])
		else:
			saved = pc_client.create_agent(company_id, payload)
			action = "created"
			agent_id = str(saved.get("id") or "")

		routing_roles.setdefault(ism_role, []).append(agent_id)
		agent_records.append({"slug": slug, "role": ism_role, "agent_id": agent_id, "action": action})

	out_dir = runtime_dir or (PAPERCLIP_DIR / ".runtime")
	out_dir.mkdir(parents=True, exist_ok=True)
	routing_map = {
		"version": 1,
		"company_id": company_id,
		"paperclip_url": pc_client.config.base_url,
		"default_responsible_user_id": default_responsible_user_id or None,
		"roles": routing_roles,
		"agents": agent_records,
	}
	routing_path = out_dir / "routing_map.json"
	routing_path.write_text(json.dumps(routing_map, indent=2) + "\n", encoding="utf-8")

	return {
		"mode": "applied",
		"company_id": company_id,
		"routing_map_path": str(routing_path),
		"agents": agent_records,
	}


def _build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(description="Provision ISM Flat Actor Mesh into Paperclip.")
	parser.add_argument("--env-file", default=None, help="Path to .env.paperclip")
	parser.add_argument("--roster", default=None, help="Override path to roster.json")
	parser.add_argument("--apply", action="store_true", help="Apply changes to Paperclip REST API (default: dry-run)")
	return parser


def main(argv: Sequence[str] | None = None) -> int:
	args = _build_parser().parse_args(list(argv) if argv is not None else None)
	try:
		result = provision_paperclip(
			roster_path=Path(args.roster).expanduser().resolve() if args.roster else None,
			env_file=args.env_file,
			apply=bool(args.apply),
		)
	except (OSError, ValueError, PaperclipApiError) as exc:
		print(json.dumps({"success": False, "error": str(exc)}, indent=2), file=sys.stderr)
		return 1
	print(json.dumps(result, indent=2))
	return 0


if __name__ == "__main__":
	sys.exit(main())
