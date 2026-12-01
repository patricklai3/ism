"""Validation tests ensuring skills, rules, CLI references, policy boundaries, and manifests stay consistent."""

from __future__ import annotations

import argparse
import json
import re
import unittest
from pathlib import Path

from paperclip.scripts.provision_paperclip import (
	collect_roster_skills,
	sync_actor_instruction_bundles,
)
from tools import actor_policy, cli, cli_validation

REPO_ROOT = Path(__file__).resolve().parent.parent
PAPERCLIP_DIR = REPO_ROOT / "paperclip"
_CLI_REF_RE = re.compile(r"(?:ism-agent-os|tools\.cli(?:\s+--[a-z-]+)*)\s+([a-z][a-z-]*)")
_BACKTICK_CODE_RE = re.compile(r"`([^`\n]+)`")
_BATCH_CMD_RE = re.compile(r'--cmd\s+"([^"]+)"')
_JOB_ACTION_RE = re.compile(r"--action\s+(?:<([^>]+)>|([a-z|]+))")
_CLI_FLAG_RE = re.compile(r"--[a-z][a-z0-9-]*")
_QUICK_INDEX_CMD_RE = re.compile(r"^- `([a-z][a-z-]*)(\s+.*)?`")


def _known_cli_subcommands() -> set[str]:
	parser = cli._build_parser()
	commands: set[str] = set()
	for action in parser._actions:
		if isinstance(action, argparse._SubParsersAction):
			commands.update(action.choices.keys())
	return commands


def _known_cli_flags_by_subcommand() -> tuple[dict[str, set[str]], dict[str, argparse.ArgumentParser]]:
	parser = cli._build_parser()
	global_flags: set[str] = set()
	subparsers: dict[str, argparse.ArgumentParser] = {}
	for action in parser._actions:
		if isinstance(action, argparse._SubParsersAction):
			subparsers = action.choices
		else:
			for opt in action.option_strings:
				if opt.startswith("--"):
					global_flags.add(opt)

	cmd_flags: dict[str, set[str]] = {}
	for cmd, sub in subparsers.items():
		flags = set(global_flags)
		for action in sub._actions:
			for opt in action.option_strings:
				if opt.startswith("--"):
					flags.add(opt)
		cmd_flags[cmd] = flags
	return cmd_flags, subparsers


def _extract_cli_invocations(markdown_text: str) -> list[tuple[str, str]]:
	"""Extract (command, full_snippet) pairs from inline CLI invocations, expanding batch --cmd steps."""
	found: list[tuple[str, str]] = []
	for snippet in _BACKTICK_CODE_RE.findall(markdown_text):
		match = re.search(r"(?:ism-agent-os|tools\.cli(?:\s+--[a-z-]+)*)\s+([a-z][a-z-]*)(.*)", snippet)
		if not match:
			continue
		cmd = match.group(1)
		rest = match.group(2)
		if cmd == "batch":
			for inner in _BATCH_CMD_RE.findall(rest):
				inner_parts = inner.strip().split()
				if inner_parts:
					found.append((inner_parts[0], inner.strip()))
		else:
			found.append((cmd, f"{cmd}{rest}"))
	return found


class TestSkillsAndConfigs(unittest.TestCase):
	def test_all_skills_have_valid_frontmatter_and_cli_refs(self) -> None:
		skills_dir = REPO_ROOT / "skills"
		skill_dirs = [d for d in skills_dir.iterdir() if d.is_dir()]
		self.assertGreaterEqual(len(skill_dirs), 7)

		known_commands = _known_cli_subcommands()
		for skill_dir in skill_dirs:
			skill_md = skill_dir / "SKILL.md"
			self.assertTrue(skill_md.is_file(), f"Missing SKILL.md in {skill_dir}")
			text = skill_md.read_text(encoding="utf-8")
			self.assertTrue(text.startswith("---\n"), f"{skill_md} missing YAML frontmatter")

			end_idx = text.find("\n---", 4)
			self.assertGreater(end_idx, 4, f"{skill_md} missing closing frontmatter fence")
			frontmatter = text[4:end_idx]
			self.assertIn(f"name: {skill_dir.name}", frontmatter)
			self.assertIn("description:", frontmatter)

			cli_refs = _CLI_REF_RE.findall(text)
			self.assertTrue(cli_refs, f"{skill_md} should reference at least one CLI subcommand")
			for cmd in cli_refs:
				self.assertIn(cmd, known_commands, f"{skill_md} references unknown CLI command '{cmd}'")

	def test_rules_file_valid_and_within_size_budget(self) -> None:
		rules_path = REPO_ROOT / "rules" / "AGENTS.md"
		self.assertTrue(rules_path.is_file())
		raw = rules_path.read_bytes()
		self.assertLess(len(raw), 24000)
		text = raw.decode("utf-8")
		self.assertFalse(text.startswith("---"), "Plugin rules/AGENTS.md must not include frontmatter")

		known_commands = _known_cli_subcommands()
		for cmd in _CLI_REF_RE.findall(text):
			self.assertIn(cmd, known_commands, f"rules/AGENTS.md references unknown CLI command '{cmd}'")

	def test_platform_adapters_and_readme_have_valid_cli_refs(self) -> None:
		known_commands = _known_cli_subcommands()
		for rel in ("AGENTS.md", "README.md"):
			path = REPO_ROOT / rel
			self.assertTrue(path.is_file(), f"Missing platform file: {rel}")
			text = path.read_text(encoding="utf-8")
			for cmd in _CLI_REF_RE.findall(text):
				self.assertIn(cmd, known_commands, f"{rel} references unknown CLI command '{cmd}'")

	def test_json_manifests_are_valid(self) -> None:
		for rel in ("plugin.json", ".agents/skills.json", "paperclip/roster.json", "rules/autonomy_policy.json"):
			path = REPO_ROOT / rel
			self.assertTrue(path.is_file(), f"Missing JSON config: {rel}")
			data = json.loads(path.read_text(encoding="utf-8"))
			self.assertIsInstance(data, dict)

	def test_no_stale_legacy_protocol_references_in_ism_agent_os(self) -> None:
		token = "mc" + "p"
		offenders: list[str] = []
		for path in sorted(REPO_ROOT.rglob("*")):
			if not path.is_file():
				continue
			if any(part in ("__pycache__", ".codegraph", ".git") for part in path.parts):
				continue
			if path.name in (".env", "test_bench_isolation_hook.py", "test_write_gate_hook.py"):
				continue
			try:
				text = path.read_text(encoding="utf-8")
			except UnicodeDecodeError:
				continue
			if token in text.lower() or token in path.name.lower():
				offenders.append(path.relative_to(REPO_ROOT).as_posix())
		self.assertEqual(offenders, [], f"Stale protocol references found in: {offenders}")

	def test_direct_routing_and_batch_guidance_in_skills_and_rules(self) -> None:
		rules_text = (REPO_ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
		self.assertNotIn("Always run `ism-agent-os slots` before `ism-agent-os book`", rules_text)
		self.assertIn("ism-agent-os batch", rules_text)
		self.assertNotIn("<YYYY-MM-DD|tomorrow|monday>", rules_text)
		self.assertIn("YYYY-MM-DD", rules_text)

		expected_skills = (
			"ism-intake-router",
			"ism-car-worker",
			"ism-capacity-dispatcher",
			"ism-parts-specialist",
			"ism-billing-finance",
			"ism-customer-comms",
			"ism-project-orchestrator",
		)
		for skill_name in expected_skills:
			skill_text = (REPO_ROOT / "skills" / skill_name / "SKILL.md").read_text(encoding="utf-8")
			self.assertIn("Direct Intent-to-Command Routing", skill_text)
			self.assertIn("ism-agent-os batch", skill_text)
			self.assertNotIn("<YYYY-MM-DD|tomorrow|monday>", skill_text)
			self.assertNotIn("<YYYY-MM-DD\\|tomorrow\\|monday>", skill_text)

	def test_all_skills_mapped_in_roster(self) -> None:
		roster = json.loads((PAPERCLIP_DIR / "roster.json").read_text(encoding="utf-8"))
		specs, _ = collect_roster_skills(roster, paperclip_dir=PAPERCLIP_DIR)
		roster_slugs = {str(s["slug"]) for s in specs}
		disk_slugs = {d.name for d in (REPO_ROOT / "skills").iterdir() if d.is_dir()}
		self.assertEqual(roster_slugs, disk_slugs)

	def test_actor_instruction_bundles_are_in_sync_with_skills(self) -> None:
		roster = json.loads((PAPERCLIP_DIR / "roster.json").read_text(encoding="utf-8"))
		status = sync_actor_instruction_bundles(roster, paperclip_dir=PAPERCLIP_DIR, check_only=True)
		self.assertEqual(len(status), 7)
		drifted = [entry for entry in status if entry["status"] != "unchanged"]
		self.assertEqual(
			drifted,
			[],
			f"Actor AGENTS.md bundles drifted from skills/*/SKILL.md (run provision_paperclip --sync-bundles): {drifted}",
		)

	def test_no_legacy_interactive_confirmation_gates_in_skills(self) -> None:
		forbidden_phrases = (
			"wait for explicit user confirmation",
			"wait for explicit operator confirmation",
			"wait for explicit manager confirmation",
			"### ism pre-dispatch summary",
		)
		for skill_md in sorted((REPO_ROOT / "skills").glob("*/SKILL.md")):
			lowered = skill_md.read_text(encoding="utf-8").lower()
			for phrase in forbidden_phrases:
				self.assertNotIn(
					phrase,
					lowered,
					f"{skill_md.relative_to(REPO_ROOT)} still contains legacy interactive gate '{phrase}'",
				)

	def test_paperclip_skills_strictly_obey_autonomy_policy(self) -> None:
		roster = json.loads((PAPERCLIP_DIR / "roster.json").read_text(encoding="utf-8"))
		policy = json.loads((REPO_ROOT / "rules" / "autonomy_policy.json").read_text(encoding="utf-8"))
		actors_policy = policy["actors"]

		targets: list[tuple[str, list[Path]]] = []
		for actor in roster["actors"]:
			role = str(actor["role"])
			paths = [(PAPERCLIP_DIR / str(actor["instructions_path"])).resolve()]
			for rel in actor.get("skills") or []:
				paths.append((PAPERCLIP_DIR / str(rel)).resolve())
			targets.append((role, paths))
		for entry in roster.get("catalog_skills") or []:
			role = str(entry["role"])
			paths = [(PAPERCLIP_DIR / str(entry["path"])).resolve()]
			if entry.get("instructions_path"):
				paths.append((PAPERCLIP_DIR / str(entry["instructions_path"])).resolve())
			targets.append((role, paths))

		for role, paths in targets:
			self.assertIn(role, actors_policy, f"Role '{role}' missing from autonomy_policy.json")
			allowed = set(actors_policy[role]["allowed_commands"])
			constraints = actors_policy[role].get("command_constraints") or {}

			for path in paths:
				text = path.read_text(encoding="utf-8")
				invocations = _extract_cli_invocations(text)
				self.assertTrue(invocations, f"Expected CLI invocations in {path}")
				for cmd, snippet in invocations:
					self.assertIn(
						cmd,
						allowed,
						f"{path.relative_to(REPO_ROOT)} references command '{cmd}' blocked for role '{role}': `{snippet}`",
					)
					if cmd == "job-status" and "job-status" in constraints:
						allowed_actions = set(constraints["job-status"]["action"])
						action_match = _JOB_ACTION_RE.search(snippet)
						self.assertIsNotNone(action_match, f"job-status missing --action in {path}: `{snippet}`")
						raw_actions = (action_match.group(1) or action_match.group(2) or "").replace("\\", "")
						for act in raw_actions.split("|"):
							self.assertIn(
								act.strip(),
								allowed_actions,
								f"{path.relative_to(REPO_ROOT)} references job-status action '{act}' blocked for '{role}'",
							)
					if cmd == "call-method" and "call-method" in constraints:
						prefixes = tuple(constraints["call-method"]["method_prefixes"])
						parts = snippet.split()
						if len(parts) >= 2 and not parts[1].startswith("<"):
							self.assertTrue(
								any(parts[1].startswith(p) for p in prefixes),
								f"{path.relative_to(REPO_ROOT)} call-method '{parts[1]}' violates '{role}' prefixes",
							)
					if role == "parts-actor" and cmd == "procure":
						self.assertNotIn(
							"--payment-method",
							snippet,
							f"parts-actor skill must delegate payments to billing-actor: `{snippet}`",
						)

	def test_documented_cli_flags_exist_in_parser(self) -> None:
		cmd_flags, _ = _known_cli_flags_by_subcommand()
		rules_path = REPO_ROOT / "rules" / "AGENTS.md"
		rules_text = rules_path.read_text(encoding="utf-8")

		# 1. Validate Quick Command Index bullets in rules/AGENTS.md
		checked_index_cmds = 0
		for line_no, line in enumerate(rules_text.splitlines(), start=1):
			m = _QUICK_INDEX_CMD_RE.match(line.strip())
			if not m:
				continue
			cmd, rest = m.group(1), m.group(2) or ""
			self.assertIn(cmd, cmd_flags, f"rules/AGENTS.md:{line_no} references unknown command '{cmd}'")
			checked_index_cmds += 1
			for flag in _CLI_FLAG_RE.findall(rest):
				self.assertIn(
					flag,
					cmd_flags[cmd],
					f"rules/AGENTS.md:{line_no} documents unknown flag '{flag}' for '{cmd}'",
				)
		self.assertGreaterEqual(checked_index_cmds, 25)

		# 2. Validate inline CLI invocations across rules/AGENTS.md and skills/*/SKILL.md
		doc_paths = [rules_path] + sorted((REPO_ROOT / "skills").glob("*/SKILL.md"))
		for doc_path in doc_paths:
			text = doc_path.read_text(encoding="utf-8")
			for cmd, snippet in _extract_cli_invocations(text):
				if cmd not in cmd_flags:
					# Skip placeholder tokens like `batch --cmd "..."` in rules/AGENTS.md
					self.assertTrue(
						cmd.startswith(("...", "<")),
						f"{doc_path.relative_to(REPO_ROOT)} references unknown command '{cmd}' in `{snippet}`",
					)
					continue
				for flag in _CLI_FLAG_RE.findall(snippet):
					self.assertIn(
						flag,
						cmd_flags[cmd],
						f"{doc_path.relative_to(REPO_ROOT)} documents unknown flag '{flag}' for '{cmd}' in `{snippet}`",
					)

	def test_policy_and_gate_parity_across_policy_validation_and_rules(self) -> None:
		policy = json.loads((REPO_ROOT / "rules" / "autonomy_policy.json").read_text(encoding="utf-8"))
		rules_text = (REPO_ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
		cmd_flags, subparsers = _known_cli_flags_by_subcommand()

		known_classified = (
			cli_validation.READ_ONLY_COMMANDS
			| cli_validation.DIRECT_HOUSEKEEPING_COMMANDS
			| set(cli_validation.WRITE_COMMAND_META.keys())
		)

		for role, cfg in policy["actors"].items():
			allowed = set(cfg["allowed_commands"])
			for cmd in allowed:
				self.assertIn(cmd, cmd_flags, f"autonomy_policy actor '{role}' allows unknown CLI command '{cmd}'")
				self.assertIn(
					cmd,
					known_classified,
					f"autonomy_policy command '{cmd}' for '{role}' missing from cli_validation classifications",
				)
			if int(cfg.get("concurrency", 0)) == 0:
				self.assertTrue(
					allowed.issubset(cli_validation.READ_ONLY_COMMANDS),
					f"Zero-concurrency actor '{role}' must be strictly read-only",
				)
			else:
				for hk_cmd in cli_validation.DIRECT_HOUSEKEEPING_COMMANDS:
					self.assertIn(
						hk_cmd,
						allowed,
						f"Write actor '{role}' missing direct housekeeping command '{hk_cmd}'",
					)

			constraints = cfg.get("command_constraints") or {}
			if "job-status" in constraints:
				job_sub = subparsers["job-status"]
				action_choices: set[str] = set()
				for act in job_sub._actions:
					if "--action" in act.option_strings and act.choices:
						action_choices.update(str(c) for c in act.choices)
				for val in constraints["job-status"].get("action", []):
					self.assertIn(
						val,
						action_choices,
						f"autonomy_policy job-status constraint '{val}' for '{role}' not in parser choices",
					)

		for shadow_cmd in actor_policy._SHADOW_SAFE_COMMANDS:
			self.assertIn(shadow_cmd, cmd_flags)
			self.assertNotIn(shadow_cmd, cli_validation.READ_ONLY_COMMANDS)

		# Parity with rules/AGENTS.md documentation
		self.assertIn("rules/autonomy_policy.json", rules_text)
		self.assertIn("tools/actor_policy.py", rules_text)
		for hk_cmd in cli_validation.DIRECT_HOUSEKEEPING_COMMANDS:
			self.assertIn(hk_cmd, rules_text)
		cooldown = int(policy["thresholds"]["comms_dedup_cooldown_seconds"])
		self.assertIn(f"{cooldown}s dedup cooldown", rules_text)


if __name__ == "__main__":
	unittest.main()
