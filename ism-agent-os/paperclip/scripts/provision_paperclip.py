#!/usr/bin/env python3
"""Idempotent provisioner that loads the ISM Flat Actor Mesh and skills into a Paperclip instance."""

from __future__ import annotations

import argparse
import json
import os
import re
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

_SYNC_BEGIN_MARKER = (
	"<!-- BEGIN SYNCED SKILLS (managed by provision_paperclip.py — edit skills/*/SKILL.md, not here) -->"
)
_SYNC_END_MARKER = "<!-- END SYNCED SKILLS -->"
_SYNC_BLOCK_RE = re.compile(
	r"\n*<!-- BEGIN SYNCED SKILLS[^\n]*-->.*?<!-- END SYNCED SKILLS -->\s*",
	re.DOTALL,
)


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


def parse_skill_markdown(skill_path: Path) -> dict[str, Any]:
	"""Parse a SKILL.md file's YAML frontmatter (name, description) and body without external deps."""
	raw = skill_path.read_text(encoding="utf-8").replace("\r\n", "\n")
	if not raw.startswith("---\n"):
		raise ValueError(f"Skill file {skill_path} is missing opening YAML frontmatter fence.")
	end_idx = raw.find("\n---\n", 4)
	if end_idx == -1:
		if raw.endswith("\n---"):
			end_idx = len(raw) - 4
			body_start = len(raw)
		else:
			raise ValueError(f"Skill file {skill_path} is missing closing YAML frontmatter fence.")
	else:
		body_start = end_idx + 5

	frontmatter = raw[4:end_idx]
	body = raw[body_start:].strip()

	fields: dict[str, str] = {}
	lines = frontmatter.splitlines()
	idx = 0
	while idx < len(lines):
		line = lines[idx]
		if not line.strip() or line.lstrip().startswith("#"):
			idx += 1
			continue
		if ":" not in line or line[0].isspace():
			idx += 1
			continue
		key, val = line.split(":", 1)
		key = key.strip()
		val = val.strip()
		if val in (">", ">-", "|", "|-"):
			block_lines: list[str] = []
			idx += 1
			while idx < len(lines) and (lines[idx].startswith((" ", "\t")) or not lines[idx].strip()):
				block_lines.append(lines[idx].strip())
				idx += 1
			sep = "\n" if val.startswith("|") else " "
			fields[key] = sep.join(part for part in block_lines if part).strip()
			continue
		fields[key] = val.strip("\"'")
		idx += 1

	slug = str(fields.get("name") or skill_path.parent.name).strip()
	description = str(fields.get("description") or "").strip()
	if not slug:
		raise ValueError(f"Skill file {skill_path} is missing frontmatter 'name'.")
	if not description:
		raise ValueError(f"Skill file {skill_path} is missing frontmatter 'description'.")

	return {
		"slug": slug,
		"name": slug,
		"description": description,
		"markdown": raw.rstrip("\n") + "\n",
		"body": body,
		"abs_path": skill_path.resolve(),
	}


def collect_roster_skills(
	roster: Mapping[str, Any],
	*,
	paperclip_dir: Path = PAPERCLIP_DIR,
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
	"""Resolve all actor and catalog SKILL.md definitions referenced by roster.json."""
	by_slug: dict[str, dict[str, Any]] = {}
	role_to_slugs: dict[str, list[str]] = {}

	def _register(rel_path: str, role: str) -> str:
		skill_abs = (paperclip_dir / rel_path).resolve()
		if not skill_abs.is_file():
			raise FileNotFoundError(f"Skill file not found for role '{role}': {skill_abs}")
		parsed = parse_skill_markdown(skill_abs)
		slug = str(parsed["slug"])
		if slug not in by_slug:
			by_slug[slug] = {
				**parsed,
				"rel_path": rel_path,
				"roles": [role],
			}
		elif role not in by_slug[slug]["roles"]:
			by_slug[slug]["roles"].append(role)
		role_slugs = role_to_slugs.setdefault(role, [])
		if slug not in role_slugs:
			role_slugs.append(slug)
		return slug

	for actor in roster.get("actors") or []:
		role = str(actor["role"]).strip()
		role_to_slugs.setdefault(role, [])
		for rel_path in actor.get("skills") or []:
			_register(str(rel_path), role)

	for entry in roster.get("catalog_skills") or []:
		if isinstance(entry, Mapping):
			rel_path = str(entry.get("path") or "").strip()
			role = str(entry.get("role") or "catalog").strip()
			if rel_path:
				_register(rel_path, role)
		elif isinstance(entry, str) and entry.strip():
			_register(entry.strip(), "catalog")

	return (list(by_slug.values()), role_to_slugs)


def render_synced_skills_block(skill_specs: Sequence[Mapping[str, Any]]) -> str:
	"""Render the deterministic delimited skill section embedded into an actor AGENTS.md file."""
	if not skill_specs:
		return ""
	sections: list[str] = [_SYNC_BEGIN_MARKER, ""]
	for idx, spec in enumerate(skill_specs):
		if idx > 0:
			sections.append("\n---\n")
		sections.append(str(spec["body"]).strip())
	sections.extend(["", _SYNC_END_MARKER])
	return "\n".join(sections)


def sync_actor_instruction_bundles(
	roster: Mapping[str, Any],
	*,
	paperclip_dir: Path = PAPERCLIP_DIR,
	check_only: bool = False,
) -> list[dict[str, Any]]:
	"""Idempotently sync each actor's assigned SKILL.md content into its isolated AGENTS.md bundle."""
	skill_specs, role_to_slugs = collect_roster_skills(roster, paperclip_dir=paperclip_dir)
	specs_by_slug = {str(s["slug"]): s for s in skill_specs}

	targets: list[tuple[str, str]] = []
	for actor in roster.get("actors") or []:
		role = str(actor["role"]).strip()
		instr_rel = str(actor.get("instructions_path") or "").strip()
		if instr_rel:
			targets.append((role, instr_rel))
	for entry in roster.get("catalog_skills") or []:
		if isinstance(entry, Mapping):
			role = str(entry.get("role") or "").strip()
			instr_rel = str(entry.get("instructions_path") or "").strip()
			if role and instr_rel:
				targets.append((role, instr_rel))

	results: list[dict[str, Any]] = []
	for role, instr_rel in targets:
		instr_abs = (paperclip_dir / instr_rel).resolve()
		if not instr_abs.is_file():
			raise FileNotFoundError(f"Actor instructions file not found for role '{role}': {instr_abs}")
		slugs = role_to_slugs.get(role) or []
		assigned_specs = [specs_by_slug[s] for s in slugs if s in specs_by_slug]

		original = instr_abs.read_text(encoding="utf-8").replace("\r\n", "\n")
		base = _SYNC_BLOCK_RE.sub("", original).rstrip()
		block = render_synced_skills_block(assigned_specs)
		expected = f"{base}\n\n{block}\n" if block else f"{base}\n"

		if original == expected:
			status = "unchanged"
		elif check_only:
			status = "drifted"
		else:
			instr_abs.write_text(expected, encoding="utf-8", newline="\n")
			status = "updated"

		results.append(
			{
				"role": role,
				"instructions_path": instr_rel,
				"skills": slugs,
				"status": status,
			}
		)
	return results


def sync_company_skills(
	pc_client: PaperclipClient,
	company_id: str,
	skill_specs: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
	"""Idempotently upsert ISM skills into Paperclip's Company Skills Library."""
	existing_skills = pc_client.list_company_skills(company_id)
	by_slug = {
		str(s.get("slug") or "").strip(): s
		for s in existing_skills
		if isinstance(s, Mapping) and str(s.get("slug") or "").strip()
	}

	synced: dict[str, dict[str, Any]] = {}
	for spec in skill_specs:
		slug = str(spec["slug"])
		description = str(spec["description"])
		markdown = str(spec["markdown"])
		categories = ["ism", *sorted({str(r) for r in (spec.get("roles") or []) if str(r)})]
		existing = by_slug.get(slug)

		if not existing or not existing.get("id"):
			created = pc_client.create_company_skill(
				company_id,
				{
					"name": slug,
					"slug": slug,
					"description": description,
					"markdown": markdown,
					"categories": categories,
					"sharingScope": "company",
				},
			)
			skill_id = str(created.get("id") or "").strip()
			skill_key = str(created.get("key") or slug).strip()
			if not skill_id:
				raise PaperclipApiError(f"Paperclip did not return a skill id when creating '{slug}'.")
			synced[slug] = {"id": skill_id, "key": skill_key, "action": "created"}
			continue

		skill_id = str(existing["id"])
		skill_key = str(existing.get("key") or slug).strip()
		if existing.get("editable") is False:
			synced[slug] = {"id": skill_id, "key": skill_key, "action": "readonly"}
			continue

		action = "unchanged"
		existing_md = existing.get("markdown")
		if existing_md is None and hasattr(pc_client, "get_company_skill_file"):
			try:
				file_detail = pc_client.get_company_skill_file(company_id, skill_id, "SKILL.md")
				existing_md = file_detail.get("content")
			except PaperclipApiError:
				existing_md = None

		normalized_existing_md = (
			str(existing_md).replace("\r\n", "\n").rstrip("\n") + "\n"
			if isinstance(existing_md, str)
			else None
		)
		if normalized_existing_md != markdown:
			pc_client.update_company_skill_file(company_id, skill_id, "SKILL.md", markdown)
			action = "updated"

		existing_desc = str(existing.get("description") or "").strip()
		existing_cats = sorted(str(c) for c in (existing.get("categories") or []))
		if existing_desc != description or existing_cats != sorted(categories):
			pc_client.update_company_skill(
				company_id,
				skill_id,
				{
					"description": description,
					"categories": categories,
					"sharingScope": "company",
				},
			)
			action = "updated"

		synced[slug] = {"id": skill_id, "key": skill_key, "action": action}

	return synced


def expand_roster_agents(
	roster: Mapping[str, Any],
	env: Mapping[str, str],
	*,
	paperclip_dir: Path = PAPERCLIP_DIR,
) -> list[dict[str, Any]]:
	"""Expand roster.json actors (including pooled workers) into concrete Paperclip agent payloads."""
	adapter_type = (env.get("PAPERCLIP_ADAPTER_TYPE") or "antigravity_local").strip() or "antigravity_local"
	autonomy_mode = (env.get("ISM_AUTONOMY_MODE") or "autonomous").strip() or "autonomous"
	frappe_url = (env.get("FRAPPE_URL") or "http://localhost:8000").strip()
	frappe_site = (env.get("FRAPPE_SITE") or "").strip()
	env_file_path = str((paperclip_dir / ".env.paperclip").resolve())

	_, role_to_slugs = collect_roster_skills(roster, paperclip_dir=paperclip_dir)

	expanded: list[dict[str, Any]] = []
	for actor in roster.get("actors") or []:
		base_id = str(actor["id"]).strip()
		role = str(actor["role"]).strip()
		paperclip_role = str(actor.get("paperclip_role") or "general").strip()
		pool_size = max(1, int(actor.get("pool_size") or 1))
		instr_rel = str(actor["instructions_path"])
		instr_abs = (paperclip_dir / instr_rel).resolve()
		instr_text = instr_abs.read_text(encoding="utf-8") if instr_abs.is_file() else ""
		model_id = str(actor.get("model") or "gemini-4-hydrogen-medium").strip()
		skill_slugs = list(role_to_slugs.get(role) or [])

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
					"ism_skill_slugs": skill_slugs,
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
	sync_bundles: bool = True,
	client: PaperclipClient | None = None,
	runtime_dir: Path | None = None,
) -> dict[str, Any]:
	"""Upsert the ISM company, skills, and flat actor mesh into Paperclip and save routing_map.json."""
	env = load_paperclip_env(env_file)
	resolved_roster = roster_path or (PAPERCLIP_DIR / "roster.json")
	paperclip_dir = resolved_roster.parent
	roster = json.loads(resolved_roster.read_text(encoding="utf-8"))
	skill_specs, role_to_slugs = collect_roster_skills(roster, paperclip_dir=paperclip_dir)

	if not apply:
		bundle_status = sync_actor_instruction_bundles(
			roster,
			paperclip_dir=paperclip_dir,
			check_only=True,
		)
		agent_payloads = expand_roster_agents(roster, env, paperclip_dir=paperclip_dir)
		return {
			"mode": "dry_run",
			"paperclip_url": env.get("PAPERCLIP_URL", "http://localhost:3100"),
			"frappe_url": env.get("FRAPPE_URL", "http://localhost:8000"),
			"company": roster["company"],
			"skill_count": len(skill_specs),
			"skills": [
				{
					"slug": s["slug"],
					"roles": list(s["roles"]),
					"path": s["rel_path"],
				}
				for s in skill_specs
			],
			"bundle_sync": bundle_status,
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
					"skill_slugs": list(a["metadata"]["ism_skill_slugs"]),
					"budgetMonthlyCents": a["budgetMonthlyCents"],
				}
				for a in agent_payloads
			],
		}

	bundle_sync = (
		sync_actor_instruction_bundles(roster, paperclip_dir=paperclip_dir, check_only=False)
		if sync_bundles
		else []
	)
	agent_payloads = expand_roster_agents(roster, env, paperclip_dir=paperclip_dir)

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

	synced_skills: dict[str, dict[str, Any]] = {}
	if skill_specs and hasattr(pc_client, "list_company_skills"):
		synced_skills = sync_company_skills(pc_client, company_id, skill_specs)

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

		desired_slugs = role_to_slugs.get(ism_role) or []
		desired_keys = [
			str(synced_skills[s]["key"]) if s in synced_skills else s
			for s in desired_slugs
		]
		if desired_keys and hasattr(pc_client, "sync_agent_skills"):
			pc_client.sync_agent_skills(agent_id, desired_keys, mode="replace")

		routing_roles.setdefault(ism_role, []).append(agent_id)
		agent_records.append(
			{
				"slug": slug,
				"role": ism_role,
				"agent_id": agent_id,
				"action": action,
				"skills": desired_keys,
			}
		)

	out_dir = runtime_dir or (paperclip_dir / ".runtime")
	out_dir.mkdir(parents=True, exist_ok=True)
	routing_map = {
		"version": 1,
		"company_id": company_id,
		"paperclip_url": pc_client.config.base_url,
		"default_responsible_user_id": default_responsible_user_id or None,
		"roles": routing_roles,
		"skills": {
			slug: {"id": info["id"], "key": info["key"]}
			for slug, info in synced_skills.items()
		},
		"agents": agent_records,
	}
	routing_path = out_dir / "routing_map.json"
	routing_path.write_text(json.dumps(routing_map, indent=2) + "\n", encoding="utf-8")

	return {
		"mode": "applied",
		"company_id": company_id,
		"routing_map_path": str(routing_path),
		"bundle_sync": bundle_sync,
		"skills": [
			{"slug": slug, **info}
			for slug, info in synced_skills.items()
		],
		"agents": agent_records,
	}


def _build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(description="Provision ISM Flat Actor Mesh and skills into Paperclip.")
	parser.add_argument("--env-file", default=None, help="Path to .env.paperclip")
	parser.add_argument("--roster", default=None, help="Override path to roster.json")
	parser.add_argument(
		"--apply",
		action="store_true",
		help="Apply changes to Paperclip REST API (default: dry-run)",
	)
	parser.add_argument(
		"--sync-bundles",
		action="store_true",
		help="Sync skills/*/SKILL.md into paperclip/agents/*/AGENTS.md locally and exit without calling Paperclip API",
	)
	return parser


def main(argv: Sequence[str] | None = None) -> int:
	args = _build_parser().parse_args(list(argv) if argv is not None else None)
	try:
		roster_path = Path(args.roster).expanduser().resolve() if args.roster else (PAPERCLIP_DIR / "roster.json")
		if args.sync_bundles:
			roster = json.loads(roster_path.read_text(encoding="utf-8"))
			bundles = sync_actor_instruction_bundles(roster, paperclip_dir=roster_path.parent, check_only=False)
			print(json.dumps({"mode": "sync_bundles", "bundles": bundles}, indent=2))
			return 0
		result = provision_paperclip(
			roster_path=roster_path,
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
