#!/usr/bin/env python3
"""Zero-dependency Code Health discovery scanner, batch planner, and ledger CLI.

Designed for recurring / nightly Antigravity Swarm sessions in ``d:\\ism\\code-health``.
All mutations to ``zones.json``, ``backlog.json``, ``metrics_history.jsonl``, and
``runs/`` are intended to be executed by the single-writer Swarm coordinator.
"""

from __future__ import annotations

import argparse
import ast
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

SKIP_DIRS = {
	"__pycache__",
	"node_modules",
	".git",
	".codegraph",
	"eval_results",
	"logs",
	".venv",
	"venv",
	".pytest_cache",
	"dist",
	"build",
}
SCAN_EXTS = {".py", ".js", ".css", ".html", ".md"}
VALID_CATEGORIES = {
	"security",
	"performance",
	"correctness",
	"file-size",
	"test-coverage",
	"hygiene",
}
VALID_SEVERITIES = {"critical", "high", "medium", "low"}
VALID_EFFORTS = {"small", "medium", "large"}
VALID_STATUSES = {"open", "in_progress", "awaiting_review", "fixed", "wontfix", "deferred"}

SEVERITY_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}
EFFORT_RANK = {"small": 3, "medium": 2, "large": 1}
CRITICALITY_WEIGHT = {"critical": 40, "high": 25, "medium": 15, "low": 5}

PRESETS: dict[str, dict[str, Any]] = {
	"eco": {
		"waves": 1,
		"auditors_per_wave": 1,
		"audit_zones": 1,
		"fix_tracks": 1,
		"max_frappe_fix_tracks": 1,
		"max_loc_per_fixer": 250,
		"max_items_per_fixer": 2,
		"verifiers": 1,
		"verifier_slots": [3],
		"deep_tracks": [],
		"final_integration_gate": False,
		"max_session_commits": 2,
		"max_session_loc": 300,
		"max_consecutive_failures": 2,
	},
	"standard": {
		"waves": 1,
		"auditors_per_wave": 1,
		"audit_zones": 2,
		"fix_tracks": 2,
		"max_frappe_fix_tracks": 2,
		"max_loc_per_fixer": 400,
		"max_items_per_fixer": 2,
		"verifiers": 1,
		"verifier_slots": [3],
		"deep_tracks": [],
		"final_integration_gate": False,
		"max_session_commits": 4,
		"max_session_loc": 800,
		"max_consecutive_failures": 2,
	},
	"audit-only": {
		"waves": 1,
		"auditors_per_wave": 2,
		"audit_zones": 3,
		"fix_tracks": 0,
		"max_frappe_fix_tracks": 0,
		"max_loc_per_fixer": 0,
		"max_items_per_fixer": 0,
		"verifiers": 1,
		"verifier_slots": [],
		"deep_tracks": [],
		"final_integration_gate": False,
		"max_session_commits": 0,
		"max_session_loc": 0,
		"max_consecutive_failures": 1,
	},
	"extended": {
		"waves": 2,
		"auditors_per_wave": 2,
		"audit_zones": 2,
		"fix_tracks": 4,
		"max_frappe_fix_tracks": 3,
		"max_loc_per_fixer": 400,
		"max_items_per_fixer": 2,
		"verifiers": 2,
		"verifier_slots": [4, 5],
		"deep_tracks": ["rfc-or-test"],
		"final_integration_gate": True,
		"max_session_commits": 8,
		"max_session_loc": 2000,
		"max_consecutive_failures": 2,
	},
	"overnight": {
		"waves": 4,
		"auditors_per_wave": 2,
		"audit_zones": 2,
		"fix_tracks": 4,
		"max_frappe_fix_tracks": 3,
		"max_loc_per_fixer": 450,
		"max_items_per_fixer": 3,
		"refactor_max_loc": 800,
		"sweeper_max_items": 6,
		"verifiers": 2,
		"verifier_slots": [4, 5],
		"deep_tracks": ["refactor", "static-or-test-sweeper", "rfc"],
		"final_integration_gate": True,
		"max_session_commits": 14,
		"max_session_loc": 3000,
		"max_consecutive_failures": 2,
	},
}

DEFAULT_THRESHOLDS = {
	"file_size_warning_loc": 800,
	"file_size_critical_loc": 1500,
	"test_file_size_critical_loc": 2500,
	"long_function_loc": 120,
	"agents_md_max_bytes": 24000,
}

N_PLUS_ONE_CALLS = {
	"frappe.get_doc",
	"frappe.db.get_value",
	"frappe.db.get_single_value",
	"frappe.db.exists",
	"frappe.db.count",
	"frappe.get_all",
	"frappe.db.get_all",
}
GET_ALL_CALLS = {
	"frappe.get_all",
	"frappe.db.get_all",
}
GET_LIST_CALLS = {
	"frappe.get_list",
	"frappe.db.get_list",
}
LIMIT_KWARGS = {"limit", "limit_page_length", "page_length"}
TODO_RE = re.compile(r"(?:#|//)\s*\b(FIXME|HACK|XXX)\b[:\s]*(.*)")
DIFF_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def default_repo_root() -> Path:
	return Path(__file__).resolve().parents[2]


def default_state_dir(repo_root: Path) -> Path:
	return repo_root / "code-health"


def utc_now_iso() -> str:
	return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_rel(path: str) -> str:
	return path.replace("\\", "/").lstrip("./").rstrip("/")


def is_test_path(rel_path: str) -> bool:
	norm = normalize_rel(rel_path).lower()
	parts = norm.split("/")
	name = parts[-1] if parts else ""
	if "tests" in parts or "testing" in parts:
		return True
	return name.startswith("test_") or name.endswith("_test.py") or name.endswith(".test.js")


def compute_fingerprint(rule: str, rel_path: str, symbol: str = "") -> str:
	raw = f"{rule.strip().lower()}|{normalize_rel(rel_path)}|{symbol.strip()}"
	return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def load_json(path: Path) -> dict[str, Any]:
	return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data: dict[str, Any]) -> None:
	path.parent.mkdir(parents=True, exist_ok=True)
	tmp = path.with_suffix(path.suffix + ".tmp")
	tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
	os.replace(tmp, path)


def run_git(repo_root: Path, args: list[str]) -> tuple[int, str]:
	try:
		proc = subprocess.run(
			["git", *args],
			cwd=str(repo_root),
			capture_output=True,
			text=True,
			encoding="utf-8",
			errors="replace",
			timeout=15,
			check=False,
		)
		return proc.returncode, proc.stdout.rstrip("\r\n")
	except (OSError, subprocess.SubprocessError):
		return 1, ""


def git_info(repo_root: Path) -> dict[str, Any]:
	rc_branch, branch = run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
	rc_sha, sha = run_git(repo_root, ["rev-parse", "HEAD"])
	rc_short, short_sha = run_git(repo_root, ["rev-parse", "--short", "HEAD"])
	rc_status, status_out = run_git(repo_root, ["status", "--porcelain"])
	dirty_files = [line[3:].strip() for line in status_out.splitlines() if line.strip()] if rc_status == 0 else []
	return {
		"available": rc_branch == 0 and rc_sha == 0,
		"branch": branch if rc_branch == 0 else None,
		"sha": sha if rc_sha == 0 else None,
		"short_sha": short_sha if rc_short == 0 else None,
		"dirty_files": dirty_files,
	}


def git_churn_for_paths(repo_root: Path, paths: list[str], since_commit: str | None) -> int:
	if not paths:
		return 0
	if since_commit:
		rc, out = run_git(repo_root, ["rev-list", "--count", f"{since_commit}..HEAD", "--", *paths])
		if rc == 0 and out.isdigit():
			return int(out)
	rc, out = run_git(repo_root, ["rev-list", "--count", "-n", "50", "HEAD", "--", *paths])
	if rc == 0 and out.isdigit():
		return int(out)
	return 0


def iter_zone_files(repo_root: Path, zone: dict[str, Any]) -> list[Path]:
	collected: list[Path] = []
	seen: set[Path] = set()
	for raw_entry in zone.get("paths", []):
		target = repo_root / raw_entry
		if not target.exists():
			continue
		if target.is_file():
			if target.suffix.lower() in SCAN_EXTS and not target.name.endswith((".min.js", ".min.css")):
				resolved = target.resolve()
				if resolved not in seen:
					seen.add(resolved)
					collected.append(target)
			continue
		for root, dirs, files in os.walk(target):
			dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
			for fname in sorted(files):
				if fname.endswith((".min.js", ".min.css", ".map")):
					continue
				fpath = Path(root) / fname
				if fpath.suffix.lower() not in SCAN_EXTS:
					continue
				resolved = fpath.resolve()
				if resolved not in seen:
					seen.add(resolved)
					collected.append(fpath)
	return collected


def validate_zones_disjoint(repo_root: Path, zones_data: dict[str, Any]) -> dict[str, Any]:
	file_owners: dict[str, list[str]] = defaultdict(list)
	missing_paths: list[dict[str, str]] = []
	zone_file_counts: dict[str, int] = {}

	for zone in zones_data.get("zones", []):
		zid = zone["id"]
		for raw_entry in zone.get("paths", []):
			if not (repo_root / raw_entry).exists():
				missing_paths.append({"zone": zid, "path": raw_entry})
		files = iter_zone_files(repo_root, zone)
		zone_file_counts[zid] = len(files)
		for fpath in files:
			rel = normalize_rel(str(fpath.relative_to(repo_root)))
			file_owners[rel].append(zid)

	overlaps = {rel: owners for rel, owners in file_owners.items() if len(owners) > 1}
	return {
		"ok": not overlaps and not missing_paths,
		"overlaps": overlaps,
		"missing_paths": missing_paths,
		"zone_file_counts": zone_file_counts,
		"total_mapped_files": len(file_owners),
	}


def dotted_name(node: ast.AST) -> str | None:
	parts: list[str] = []
	curr: ast.AST | None = node
	while isinstance(curr, ast.Attribute):
		parts.append(curr.attr)
		curr = curr.value
	if isinstance(curr, ast.Name):
		parts.append(curr.id)
		return ".".join(reversed(parts))
	return None


def is_dynamic_sql_expr(node: ast.AST) -> bool:
	if isinstance(node, ast.JoinedStr):
		return True
	if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mod, ast.Add)):
		return True
	if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
		return True
	return False


def is_true_constant(node: ast.AST) -> bool:
	return isinstance(node, ast.Constant) and node.value is True


class PythonFileAnalyzer(ast.NodeVisitor):
	def __init__(self, rel_path: str, zone_id: str, is_test: bool) -> None:
		self.rel_path = rel_path
		self.zone_id = zone_id
		self.is_test = is_test
		self.scope_stack: list[str] = []
		self.loop_depth_stack: list[int] = [0]
		self.findings: list[dict[str, Any]] = []
		self._seen_keys: set[tuple[str, str]] = set()

	def _current_scope(self) -> str:
		return ".".join(self.scope_stack) if self.scope_stack else "<module>"

	def _emit(
		self,
		rule: str,
		title: str,
		category: str,
		severity: str,
		line_hint: int,
		symbol: str,
		safe_for_auto_fix: bool,
		effort: str,
		evidence: str,
		proposed_fix: str,
	) -> None:
		key = (rule, symbol)
		if key in self._seen_keys:
			return
		self._seen_keys.add(key)
		self.findings.append(
			{
				"rule": rule,
				"fingerprint": compute_fingerprint(rule, self.rel_path, symbol),
				"title": title,
				"category": category,
				"severity": severity,
				"zone": self.zone_id,
				"files": [self.rel_path],
				"line_hint": line_hint,
				"symbol": symbol,
				"source": "static-scanner",
				"safe_for_auto_fix": safe_for_auto_fix,
				"estimated_effort": effort,
				"evidence": evidence,
				"proposed_fix": proposed_fix,
			}
		)

	def visit_ClassDef(self, node: ast.ClassDef) -> None:
		self.scope_stack.append(node.name)
		self.loop_depth_stack.append(0)
		self.generic_visit(node)
		self.loop_depth_stack.pop()
		self.scope_stack.pop()

	def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
		self.scope_stack.append(node.name)
		scope = self._current_scope()

		if not self.is_test:
			# Check @frappe.whitelist decorators (allow_guest inventory + missing methods=[...])
			for dec in node.decorator_list:
				if isinstance(dec, ast.Call):
					dname = dotted_name(dec.func)
					if dname == "frappe.whitelist":
						if any(kw.arg == "allow_guest" and is_true_constant(kw.value) for kw in dec.keywords):
							self._emit(
								rule="allow-guest-inventory",
								title=f"Guest-accessible endpoint `{scope}` in `{Path(self.rel_path).name}`",
								category="security",
								severity="medium",
								line_hint=node.lineno,
								symbol=scope,
								safe_for_auto_fix=False,
								effort="small",
								evidence=f"{self.rel_path}:{node.lineno} declares @frappe.whitelist(allow_guest=True) on {scope}.",
								proposed_fix="Audit rate limiting, input validation, and data-exposure boundaries; mark wontfix once verified safe.",
							)
						has_methods = any(kw.arg == "methods" or kw.arg is None for kw in dec.keywords)
						if not has_methods:
							self._emit(
								rule="whitelist-missing-methods",
								title=f"`@frappe.whitelist` missing `methods=[...]` on `{scope}` in `{Path(self.rel_path).name}`",
								category="security",
								severity="low",
								line_hint=node.lineno,
								symbol=scope,
								safe_for_auto_fix=False,
								effort="small",
								evidence=f"{self.rel_path}:{node.lineno} declares @frappe.whitelist on `{scope}` without explicit `methods=[...]` (GET requests do not commit and may expose state mutations).",
								proposed_fix="Specify explicit `methods=['GET']` or `methods=['POST']` after auditing callers; mark wontfix only if intentional.",
							)
				elif dotted_name(dec) == "frappe.whitelist":
					self._emit(
						rule="whitelist-missing-methods",
						title=f"`@frappe.whitelist` missing `methods=[...]` on `{scope}` in `{Path(self.rel_path).name}`",
						category="security",
						severity="low",
						line_hint=node.lineno,
						symbol=scope,
						safe_for_auto_fix=False,
						effort="small",
						evidence=f"{self.rel_path}:{node.lineno} declares bare @frappe.whitelist on `{scope}` without explicit `methods=[...]` (GET requests do not commit and may expose state mutations).",
						proposed_fix="Specify explicit `methods=['GET']` or `methods=['POST']` after auditing callers; mark wontfix only if intentional.",
					)

			# Check long function
			end_line = getattr(node, "end_lineno", None)
			if end_line is not None:
				fn_len = end_line - node.lineno + 1
				if fn_len > DEFAULT_THRESHOLDS["long_function_loc"]:
					self._emit(
						rule="long-function",
						title=f"Long function `{scope}` ({fn_len} LOC) in `{Path(self.rel_path).name}`",
						category="file-size",
						severity="medium" if fn_len < 220 else "high",
						line_hint=node.lineno,
						symbol=scope,
						safe_for_auto_fix=False,
						effort="medium",
						evidence=f"{self.rel_path}:{node.lineno}-{end_line} defines `{scope}` spanning {fn_len} lines.",
						proposed_fix="Extract cohesive pure helpers while preserving public behavior and adding unit tests first.",
					)

		self.loop_depth_stack.append(0)
		self.generic_visit(node)
		self.loop_depth_stack.pop()
		self.scope_stack.pop()

	def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
		self._visit_func(node)

	def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
		self._visit_func(node)

	def _visit_loop(self, node: ast.For | ast.AsyncFor | ast.While) -> None:
		self.loop_depth_stack[-1] += 1
		self.generic_visit(node)
		self.loop_depth_stack[-1] -= 1

	def visit_For(self, node: ast.For) -> None:
		self._visit_loop(node)

	def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
		self._visit_loop(node)

	def visit_While(self, node: ast.While) -> None:
		self._visit_loop(node)

	def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
		if not self.is_test:
			is_broad = node.type is None or (isinstance(node.type, ast.Name) and node.type.id in {"Exception", "BaseException"})
			is_noop_body = len(node.body) == 1 and (
				isinstance(node.body[0], ast.Pass)
				or (
					isinstance(node.body[0], ast.Expr)
					and isinstance(node.body[0].value, ast.Constant)
					and node.body[0].value.value is Ellipsis
				)
			)
			if is_broad and is_noop_body:
				scope = self._current_scope()
				self._emit(
					rule="swallowed-exception",
					title=f"Swallowed exception in `{scope}` ({Path(self.rel_path).name}:{node.lineno})",
					category="correctness",
					severity="medium",
					line_hint=node.lineno,
					symbol=f"{scope}:L{node.lineno}",
					safe_for_auto_fix=True,
					effort="small",
					evidence=f"{self.rel_path}:{node.lineno} catches broad exception and silently ignores it.",
					proposed_fix="Catch a specific exception type or log the failure via `frappe.log_error` / structured logger.",
				)
		self.generic_visit(node)

	def visit_Call(self, node: ast.Call) -> None:
		if not self.is_test:
			cname = dotted_name(node.func)
			scope = self._current_scope()

			# 1. Potential SQL injection via dynamic string formatting in *.db.sql(...)
			if cname and (cname == "frappe.db.sql" or cname.endswith(".db.sql")) and node.args:
				if is_dynamic_sql_expr(node.args[0]):
					self._emit(
						rule="sqli-candidate",
						title=f"Dynamic SQL query in `{scope}` ({Path(self.rel_path).name}:{node.lineno})",
						category="security",
						severity="high",
						line_hint=node.lineno,
						symbol=f"{scope}:sql",
						safe_for_auto_fix=False,
						effort="small",
						evidence=f"{self.rel_path}:{node.lineno} passes formatted/concatenated SQL expression to `{cname}`.",
						proposed_fix="Parameterize all dynamic values with `%s` / named placeholders (or Frappe QueryBuilder) and validate any dynamic identifiers against an allowlist.",
					)

			# 2. N+1 query candidate inside loop
			if cname in N_PLUS_ONE_CALLS and self.loop_depth_stack[-1] > 0:
				self._emit(
					rule="n-plus-one-candidate",
					title=f"Potential N+1 `{cname}` inside loop in `{scope}`",
					category="performance",
					severity="medium",
					line_hint=node.lineno,
					symbol=f"{scope}:{cname}",
					safe_for_auto_fix=True,
					effort="medium",
					evidence=f"{self.rel_path}:{node.lineno} calls `{cname}` inside a loop within `{scope}`.",
					proposed_fix="Batch-fetch records before the loop with `frappe.get_all(..., filters={'name': ['in', ids]})` or `frappe.get_cached_doc` where appropriate.",
				)

			# 3. Unbounded get_all (defaults to 0 / all rows)
			if cname in GET_ALL_CALLS:
				has_limit = any(kw.arg in LIMIT_KWARGS or kw.arg is None for kw in node.keywords)
				if not has_limit:
					self._emit(
						rule="unbounded-get-all",
						title=f"Unbounded `{cname}` without limit in `{scope}`",
						category="performance",
						severity="low",
						line_hint=node.lineno,
						symbol=f"{scope}:{cname}",
						safe_for_auto_fix=True,
						effort="small",
						evidence=f"{self.rel_path}:{node.lineno} calls `{cname}` without `limit` / `limit_page_length`.",
						proposed_fix="Add an explicit `limit_page_length` / `limit` or document why full-table retrieval is bounded by filters.",
					)

			# 4. Silent 20-row truncation in get_list (defaults to limit_page_length=20)
			if cname in GET_LIST_CALLS:
				has_limit = any(kw.arg in LIMIT_KWARGS or kw.arg is None for kw in node.keywords)
				if not has_limit:
					self._emit(
						rule="silent-get-list-truncation",
						title=f"Silent 20-row truncation risk in `{cname}` without page_length in `{scope}`",
						category="correctness",
						severity="high",
						line_hint=node.lineno,
						symbol=f"{scope}:{cname}",
						safe_for_auto_fix=True,
						effort="small",
						evidence=f"{self.rel_path}:{node.lineno} calls `{cname}` without `limit` / `limit_page_length` / `page_length` (Frappe defaults to 20 rows).",
						proposed_fix="Pass explicit `limit_page_length=0` (or bounded pagination) so results are not silently truncated at 20 rows.",
					)

			# 5. Manual frappe.db.commit() inside application code
			if cname and (cname == "frappe.db.commit" or cname.endswith(".db.commit")):
				self._emit(
					rule="manual-db-commit",
					title=f"Manual `{cname}()` in `{scope}` ({Path(self.rel_path).name}:{node.lineno})",
					category="correctness",
					severity="medium",
					line_hint=node.lineno,
					symbol=f"{scope}:db.commit",
					safe_for_auto_fix=False,
					effort="small",
					evidence=f"{self.rel_path}:{node.lineno} calls `{cname}()` inside `{scope}`, breaking Frappe request transaction atomicity and test rollback isolation.",
					proposed_fix="Remove manual commit and rely on Frappe's request/job transaction lifecycle unless explicitly required (e.g., background worker/webhook); mark wontfix with rationale if intentional.",
				)

			# 6. ignore_permissions=True audit inventory
			if any(kw.arg == "ignore_permissions" and is_true_constant(kw.value) for kw in node.keywords):
				self._emit(
					rule="ignore-permissions-audit",
					title=f"`ignore_permissions=True` usage in `{scope}` ({Path(self.rel_path).name})",
					category="security",
					severity="medium",
					line_hint=node.lineno,
					symbol=f"{scope}:ignore_permissions",
					safe_for_auto_fix=False,
					effort="small",
					evidence=f"{self.rel_path}:{node.lineno} passes `ignore_permissions=True` inside `{scope}`.",
					proposed_fix="Verify explicit authorization/ownership check precedes the privileged call; mark wontfix once audited safe.",
				)

		self.generic_visit(node)


def scan_file(repo_root: Path, fpath: Path, zone_id: str) -> tuple[int, list[dict[str, Any]], list[str]]:
	rel = normalize_rel(str(fpath.relative_to(repo_root)))
	is_test = is_test_path(rel)
	findings: list[dict[str, Any]] = []
	warnings: list[str] = []

	try:
		text = fpath.read_text(encoding="utf-8", errors="replace")
	except OSError as exc:
		return 0, [], [f"Could not read {rel}: {exc}"]

	lines = text.splitlines()
	loc = len(lines)

	# File-size checks
	if is_test:
		if loc > DEFAULT_THRESHOLDS["test_file_size_critical_loc"]:
			findings.append(
				{
					"rule": "file-size-critical",
					"fingerprint": compute_fingerprint("file-size-critical", rel, "<file>"),
					"title": f"Oversized test module `{Path(rel).name}` ({loc} LOC)",
					"category": "file-size",
					"severity": "low",
					"zone": zone_id,
					"files": [rel],
					"line_hint": 1,
					"symbol": "<file>",
					"source": "static-scanner",
					"safe_for_auto_fix": False,
					"estimated_effort": "medium",
					"evidence": f"{rel} has {loc} lines (threshold > {DEFAULT_THRESHOLDS['test_file_size_critical_loc']}).",
					"proposed_fix": "Split test classes by subdomain into sibling test modules.",
				}
			)
	else:
		if loc > DEFAULT_THRESHOLDS["file_size_critical_loc"]:
			findings.append(
				{
					"rule": "file-size-critical",
					"fingerprint": compute_fingerprint("file-size-critical", rel, "<file>"),
					"title": f"Critical file size `{Path(rel).name}` ({loc} LOC)",
					"category": "file-size",
					"severity": "high",
					"zone": zone_id,
					"files": [rel],
					"line_hint": 1,
					"symbol": "<file>",
					"source": "static-scanner",
					"safe_for_auto_fix": False,
					"estimated_effort": "large",
					"evidence": f"{rel} has {loc} lines (critical threshold > {DEFAULT_THRESHOLDS['file_size_critical_loc']}).",
					"proposed_fix": "Plan a scoped 1-file modularization extracting pure helpers while preserving all public re-exports.",
				}
			)
		elif loc > DEFAULT_THRESHOLDS["file_size_warning_loc"]:
			findings.append(
				{
					"rule": "file-size-warning",
					"fingerprint": compute_fingerprint("file-size-warning", rel, "<file>"),
					"title": f"Large file `{Path(rel).name}` ({loc} LOC)",
					"category": "file-size",
					"severity": "medium",
					"zone": zone_id,
					"files": [rel],
					"line_hint": 1,
					"symbol": "<file>",
					"source": "static-scanner",
					"safe_for_auto_fix": False,
					"estimated_effort": "medium",
					"evidence": f"{rel} has {loc} lines (warning threshold > {DEFAULT_THRESHOLDS['file_size_warning_loc']}).",
					"proposed_fix": "Consider extracting cohesive helper submodules once test coverage is verified.",
				}
			)

	# AST checks for Python
	if fpath.suffix.lower() == ".py":
		try:
			tree = ast.parse(text, filename=rel)
			analyzer = PythonFileAnalyzer(rel, zone_id, is_test)
			analyzer.visit(tree)
			findings.extend(analyzer.findings)
		except SyntaxError as exc:
			warnings.append(f"SyntaxError parsing {rel}: {exc}")

	# FIXME/HACK/XXX markers in non-test code
	if not is_test and fpath.suffix.lower() in {".py", ".js"}:
		for idx, line in enumerate(lines, start=1):
			m = TODO_RE.search(line)
			if m:
				tag, snippet = m.group(1), m.group(2).strip()[:120]
				findings.append(
					{
						"rule": "todo-marker",
						"fingerprint": compute_fingerprint("todo-marker", rel, f"{tag}:L{idx}"),
						"title": f"{tag} marker in `{Path(rel).name}:{idx}`",
						"category": "hygiene",
						"severity": "low",
						"zone": zone_id,
						"files": [rel],
						"line_hint": idx,
						"symbol": f"{tag}:L{idx}",
						"source": "static-scanner",
						"safe_for_auto_fix": False,
						"estimated_effort": "small",
						"evidence": f"{rel}:{idx}: {tag} {snippet}".strip(),
						"proposed_fix": "Resolve the underlying issue or remove obsolete comment.",
					}
				)
				break  # cap at 1 marker finding per file to keep noise low

	return loc, findings, warnings


def run_scan(
	repo_root: Path,
	zones_data: dict[str, Any],
	only_zone: str | None = None,
) -> dict[str, Any]:
	all_findings: list[dict[str, Any]] = []
	warnings: list[str] = []
	zone_summaries: dict[str, dict[str, Any]] = {}
	total_files = 0
	total_loc = 0
	files_over_800 = 0
	files_over_1500 = 0
	largest_files: list[tuple[int, str, str]] = []

	for zone in zones_data.get("zones", []):
		zid = zone["id"]
		if only_zone and zid != only_zone:
			continue
		files = iter_zone_files(repo_root, zone)
		z_loc = 0
		z_findings: list[dict[str, Any]] = []
		for fpath in files:
			loc, f_findings, f_warnings = scan_file(repo_root, fpath, zid)
			z_loc += loc
			total_files += 1
			total_loc += loc
			rel = normalize_rel(str(fpath.relative_to(repo_root)))
			largest_files.append((loc, rel, zid))
			if not is_test_path(rel):
				if loc > DEFAULT_THRESHOLDS["file_size_warning_loc"]:
					files_over_800 += 1
				if loc > DEFAULT_THRESHOLDS["file_size_critical_loc"]:
					files_over_1500 += 1
			z_findings.extend(f_findings)
			warnings.extend(f_warnings)

		churn = git_churn_for_paths(repo_root, zone.get("paths", []), zone.get("last_audited_commit"))
		rule_counts = Counter(item["rule"] for item in z_findings)
		zone_summaries[zid] = {
			"files": len(files),
			"loc": z_loc,
			"git_commits_since_audit": churn,
			"finding_count": len(z_findings),
			"findings_by_rule": dict(rule_counts),
		}
		all_findings.extend(z_findings)

	largest_files.sort(reverse=True)
	by_rule = Counter(item["rule"] for item in all_findings)
	by_category = Counter(item["category"] for item in all_findings)

	return {
		"scanned_at": utc_now_iso(),
		"git": git_info(repo_root),
		"totals": {
			"files": total_files,
			"loc": total_loc,
			"non_test_files_over_800": files_over_800,
			"non_test_files_over_1500": files_over_1500,
			"findings": len(all_findings),
		},
		"findings_by_rule": dict(by_rule),
		"findings_by_category": dict(by_category),
		"largest_files": [{"loc": l, "path": p, "zone": z} for l, p, z in largest_files[:15]],
		"zones": zone_summaries,
		"findings": all_findings,
		"warnings": warnings,
	}


def upsert_issues(
	backlog_data: dict[str, Any],
	zones_by_id: dict[str, dict[str, Any]],
	new_items: list[dict[str, Any]],
	run_id: str | None = None,
) -> dict[str, Any]:
	existing_fps = {item["fingerprint"]: item for item in backlog_data.get("items", []) if item.get("fingerprint")}
	added: list[str] = []
	skipped_duplicate: list[str] = []
	errors: list[str] = []
	next_id = int(backlog_data.get("next_id", 1))

	for raw in new_items:
		zone_id = raw.get("zone", "")
		if zone_id not in zones_by_id:
			errors.append(f"Unknown zone '{zone_id}' for issue '{raw.get('title')}'")
			continue
		category = str(raw.get("category", "hygiene")).lower()
		if category not in VALID_CATEGORIES:
			errors.append(f"Invalid category '{category}' for issue '{raw.get('title')}'")
			continue
		severity = str(raw.get("severity", "medium")).lower()
		if severity not in VALID_SEVERITIES:
			errors.append(f"Invalid severity '{severity}' for issue '{raw.get('title')}'")
			continue
		effort = str(raw.get("estimated_effort", "medium")).lower()
		if effort not in VALID_EFFORTS:
			effort = "medium"

		files = [normalize_rel(f) for f in raw.get("files", []) if f]
		primary_file = files[0] if files else zone_id
		rule = str(raw.get("rule") or category)
		symbol = str(raw.get("symbol") or raw.get("title", "")[:60])
		fp = raw.get("fingerprint") or compute_fingerprint(rule, primary_file, symbol)

		if fp in existing_fps:
			skipped_duplicate.append(existing_fps[fp]["id"])
			continue

		item_id = f"CH-{next_id:03d}"
		next_id += 1
		zone_meta = zones_by_id[zone_id]
		verification_cmd = raw.get("verification_cmd") or zone_meta.get("verification_cmd", "")

		record = {
			"id": item_id,
			"fingerprint": fp,
			"rule": rule,
			"title": str(raw["title"]).strip(),
			"category": category,
			"severity": severity,
			"zone": zone_id,
			"files": files,
			"line_hint": raw.get("line_hint"),
			"symbol": symbol,
			"source": str(raw.get("source") or "llm-audit"),
			"safe_for_auto_fix": bool(raw.get("safe_for_auto_fix", False)),
			"estimated_effort": effort,
			"status": "open",
			"discovered_at": utc_now_iso(),
			"discovered_run": run_id or raw.get("discovered_run") or "manual",
			"resolved_run": None,
			"commit": None,
			"branch": None,
			"evidence": str(raw.get("evidence", "")).strip(),
			"proposed_fix": str(raw.get("proposed_fix", "")).strip(),
			"verification_cmd": verification_cmd,
			"notes": [],
		}
		backlog_data["items"].append(record)
		existing_fps[fp] = record
		added.append(item_id)

	backlog_data["next_id"] = next_id
	return {"added": added, "skipped_duplicate": skipped_duplicate, "errors": errors}


def score_audit_zones(
	repo_root: Path,
	zones_data: dict[str, Any],
	backlog_data: dict[str, Any],
) -> list[dict[str, Any]]:
	now = dt.datetime.now(dt.timezone.utc)
	open_by_zone = Counter(
		item["zone"] for item in backlog_data.get("items", []) if item.get("status") == "open"
	)
	scored: list[dict[str, Any]] = []

	for zone in zones_data.get("zones", []):
		zid = zone["id"]
		crit = zone.get("criticality", "medium")
		cooldown = int(zone.get("cooldown_days", 7))
		last_at_raw = zone.get("last_audited_at")
		churn = git_churn_for_paths(repo_root, zone.get("paths", []), zone.get("last_audited_commit"))

		score = CRITICALITY_WEIGHT.get(crit, 15)
		reasons: list[str] = [f"criticality={crit}"]

		days_since: int | None = None
		if not last_at_raw:
			score += 100
			reasons.append("never-audited")
		else:
			try:
				last_dt = dt.datetime.fromisoformat(last_at_raw.replace("Z", "+00:00"))
				days_since = max(0, (now - last_dt).days)
			except ValueError:
				days_since = cooldown
			if days_since < cooldown and churn == 0:
				score -= 30
				reasons.append(f"in-cooldown({days_since}d/{cooldown}d)")
			else:
				age_bonus = min(days_since * 2, 40)
				score += age_bonus
				reasons.append(f"age={days_since}d")

		if churn > 0:
			churn_bonus = min(churn * 3, 45)
			score += churn_bonus
			reasons.append(f"git-churn={churn}")

		model_hint = "gemini-4-neon-high" if crit == "critical" else "gemini-4-neon-medium"
		scored.append(
			{
				"zone": zid,
				"repo_area": zone.get("repo_area"),
				"criticality": crit,
				"score": score,
				"days_since_audit": days_since,
				"git_commits_since_audit": churn,
				"open_backlog_count": open_by_zone.get(zid, 0),
				"recommended_auditor_model": model_hint,
				"paths": zone.get("paths", []),
				"reasons": reasons,
			}
		)

	scored.sort(key=lambda z: (-z["score"], z["zone"]))
	return scored


def _existing_rfc_ids(state_dir: Path | None) -> set[str]:
	if state_dir is None:
		return set()
	rfcs_dir = state_dir / "rfcs"
	if not rfcs_dir.exists():
		return set()
	ids: set[str] = set()
	for p in rfcs_dir.iterdir():
		if p.is_file() and p.suffix == ".md" and not p.name.startswith("_"):
			ids.add(p.stem.upper())
	return ids


def _item_priority_key(it: dict[str, Any]) -> tuple[int, int, int, str]:
	source_rank = 0 if it.get("source") != "static-scanner" else 1
	return (
		-SEVERITY_RANK.get(it.get("severity", "low"), 1),
		source_rank,
		-EFFORT_RANK.get(it.get("estimated_effort", "medium"), 2),
		it.get("id", ""),
	)


def _format_plan_item(it: dict[str, Any]) -> dict[str, Any]:
	return {
		"id": it["id"],
		"title": it["title"],
		"category": it["category"],
		"severity": it["severity"],
		"source": it.get("source", "llm-audit"),
		"files": it.get("files", []),
		"line_hint": it.get("line_hint"),
		"proposed_fix": it.get("proposed_fix", ""),
	}


def _select_rfc_track(
	backlog_data: dict[str, Any],
	zones_by_id: dict[str, dict[str, Any]],
	existing_rfcs: set[str],
	max_items: int = 2,
) -> dict[str, Any] | None:
	candidates = [
		it
		for it in backlog_data.get("items", [])
		if it.get("status") == "open"
		and it.get("safe_for_auto_fix") is False
		and it.get("severity") in {"critical", "high"}
		and it.get("category") != "file-size"
		and it.get("zone") in zones_by_id
		and str(it.get("id", "")).upper() not in existing_rfcs
	]
	if not candidates:
		return None
	candidates.sort(key=_item_priority_key)
	picked = candidates[:max_items]
	return {
		"worker": "architect",
		"kind": "rfc",
		"workspace": "inherit",
		"read_only_app_code": True,
		"bench_slot": None,
		"recommended_model": "gemini-4-neon-high",
		"output_dir": "code-health/rfcs",
		"items": [_format_plan_item(it) for it in picked],
	}


def _select_refactor_candidate(
	backlog_data: dict[str, Any],
	zones_by_id: dict[str, dict[str, Any]],
	excluded_zones: set[str],
) -> tuple[str, list[dict[str, Any]]] | None:
	candidates = [
		it
		for it in backlog_data.get("items", [])
		if it.get("status") == "open"
		and it.get("category") == "file-size"
		and it.get("zone") in zones_by_id
		and it.get("zone") not in excluded_zones
		and any(str(f).endswith(".py") for f in it.get("files", []))
	]
	if not candidates:
		return None
	# Prefer file-size-critical and items that already have human/auditor triage notes (split plans)
	candidates.sort(
		key=lambda it: (
			0 if it.get("rule") == "file-size-critical" else 1,
			0 if it.get("notes") else 1,
			-SEVERITY_RANK.get(it.get("severity", "low"), 1),
			it.get("id", ""),
		)
	)
	chosen = candidates[0]
	return chosen["zone"], [chosen]


def _select_test_hardening_candidate(
	backlog_data: dict[str, Any],
	zones_by_id: dict[str, dict[str, Any]],
	excluded_zones: set[str],
) -> tuple[str, list[dict[str, Any]]] | None:
	candidates = [
		it
		for it in backlog_data.get("items", [])
		if it.get("status") == "open"
		and it.get("category") == "test-coverage"
		and it.get("zone") in zones_by_id
		and it.get("zone") not in excluded_zones
	]
	if not candidates:
		return None
	candidates.sort(key=_item_priority_key)
	chosen = candidates[0]
	return chosen["zone"], [chosen]


def _select_static_sweeper_candidate(
	backlog_data: dict[str, Any],
	zones_by_id: dict[str, dict[str, Any]],
	excluded_zones: set[str],
	max_items: int = 6,
) -> tuple[str, list[dict[str, Any]]] | None:
	by_zone: dict[str, list[dict[str, Any]]] = defaultdict(list)
	for it in backlog_data.get("items", []):
		if (
			it.get("status") == "open"
			and it.get("safe_for_auto_fix") is True
			and it.get("source") == "static-scanner"
			and it.get("zone") in zones_by_id
			and it.get("zone") not in excluded_zones
		):
			by_zone[it["zone"]].append(it)
	if not by_zone:
		return None
	ranked: list[tuple[tuple[int, int, str], str, list[dict[str, Any]]]] = []
	for zid, items in by_zone.items():
		items.sort(key=_item_priority_key)
		top = items[0]
		ranked.append(
			(
				(-SEVERITY_RANK.get(top.get("severity", "low"), 1), -len(items), zid),
				zid,
				items[:max_items],
			)
		)
	ranked.sort(key=lambda e: e[0])
	return ranked[0][1], ranked[0][2]


def _build_auditor_assignments(
	selected_audits: list[dict[str, Any]],
	auditors_per_wave: int,
) -> list[dict[str, Any]]:
	if not selected_audits:
		return []
	worker_count = max(1, min(auditors_per_wave, len(selected_audits)))
	buckets: list[list[dict[str, Any]]] = [[] for _ in range(worker_count)]
	for idx, zone_entry in enumerate(selected_audits):
		buckets[idx % worker_count].append(zone_entry)

	assignments: list[dict[str, Any]] = []
	for idx, bucket in enumerate(buckets):
		worker_name = "auditor" if worker_count == 1 else f"auditor-{idx + 1}"
		has_critical = any(z.get("criticality") == "critical" for z in bucket)
		assignments.append(
			{
				"worker": worker_name,
				"workspace": "inherit",
				"recommended_model": "gemini-4-neon-high" if has_critical else "gemini-4-neon-medium",
				"zones": [z["zone"] for z in bucket],
				"zone_details": bucket,
			}
		)
	return assignments


def build_integration_gate_plan(
	zones_data: dict[str, Any],
	touched_zones: list[str],
	slot: int = 4,
) -> dict[str, Any]:
	zones_by_id = {z["id"]: z for z in zones_data.get("zones", [])}
	unknown_zones = [zid for zid in touched_zones if zid not in zones_by_id]
	frappe_modules: list[str] = []
	seen_mods: set[str] = set()
	agent_os_touched = False

	for zid in touched_zones:
		z = zones_by_id.get(zid)
		if not z:
			continue
		if z.get("repo_area") == "ism-agent-os" or not z.get("requires_bench_slot"):
			agent_os_touched = True
			continue
		cmd = z.get("verification_cmd", "")
		m = re.search(r"-Module\s+([^\s]+)", cmd)
		if m:
			for mod in m.group(1).split(","):
				mod = mod.strip()
				if mod and mod not in seen_mods:
					seen_mods.add(mod)
					frappe_modules.append(mod)

	frappe_cmd = None
	if frappe_modules:
		if "ism.tests.test_cross_track_seams" not in seen_mods:
			frappe_modules.append("ism.tests.test_cross_track_seams")
		frappe_cmd = (
			f"powershell -ExecutionPolicy Bypass -File scripts\\test-in-slot.ps1 "
			f"-Slot {slot} -Module {','.join(frappe_modules)}"
		)

	agent_os_cmd = (
		"python -m unittest discover -s ism-agent-os/tests -t ism-agent-os -v"
		if agent_os_touched
		else None
	)

	return {
		"touched_zones": touched_zones,
		"unknown_zones": unknown_zones,
		"bench_slot": slot if frappe_cmd else None,
		"frappe_modules": frappe_modules,
		"frappe_cmd": frappe_cmd,
		"agent_os_cmd": agent_os_cmd,
		"diff_gate_cmd": "python code-health/scripts/health_cli.py diff-gate --base main --json",
		"cli_test_cmd": "python -m unittest code-health/scripts/test_health_cli.py",
	}


def plan_next_batch(
	repo_root: Path,
	zones_data: dict[str, Any],
	backlog_data: dict[str, Any],
	preset: str,
	audit_zones_override: int | None = None,
	fix_tracks_override: int | None = None,
	wave: int = 1,
	exclude_zones: set[str] | None = None,
	state_dir: Path | None = None,
) -> dict[str, Any]:
	cfg = PRESETS[preset]
	n_audit = audit_zones_override if audit_zones_override is not None else int(cfg["audit_zones"])
	n_fix = fix_tracks_override if fix_tracks_override is not None else int(cfg["fix_tracks"])
	max_frappe_fix = (
		min(n_fix, int(cfg.get("max_frappe_fix_tracks", n_fix)))
		if fix_tracks_override is None
		else min(n_fix, 3)
	)
	max_items = int(cfg["max_items_per_fixer"])
	max_loc = int(cfg["max_loc_per_fixer"])
	total_waves = int(cfg.get("waves", 1))
	auditors_per_wave = int(cfg.get("auditors_per_wave", 1))
	verifier_slots_cfg = list(cfg.get("verifier_slots", [3]))
	deep_track_modes = list(cfg.get("deep_tracks", []))
	excluded = set(exclude_zones or set())

	zones_by_id = {z["id"]: z for z in zones_data.get("zones", [])}
	ranked_audits = [
		z for z in score_audit_zones(repo_root, zones_data, backlog_data) if z["zone"] not in excluded
	]
	selected_audits = ranked_audits[:n_audit]
	auditor_assignments = _build_auditor_assignments(selected_audits, auditors_per_wave)

	# Group open auto-fixable items by zone
	open_auto = [
		item
		for item in backlog_data.get("items", [])
		if item.get("status") == "open"
		and item.get("safe_for_auto_fix") is True
		and item.get("zone") in zones_by_id
		and item.get("zone") not in excluded
	]
	by_zone: dict[str, list[dict[str, Any]]] = defaultdict(list)
	for item in open_auto:
		by_zone[item["zone"]].append(item)

	zone_candidates: list[tuple[tuple[int, int, int, str], str, list[dict[str, Any]]]] = []
	for zid, items in by_zone.items():
		items.sort(key=_item_priority_key)
		top = items[0]
		sort_key = (
			-SEVERITY_RANK.get(top.get("severity", "low"), 1),
			0 if top.get("source") != "static-scanner" else 1,
			-EFFORT_RANK.get(top.get("estimated_effort", "medium"), 2),
			zid,
		)
		zone_candidates.append((sort_key, zid, items[:max_items]))

	zone_candidates.sort(key=lambda entry: entry[0])

	# Reserve optional wave-scheduled deep writer tracks (within Frappe slot budget)
	reserved_deep_writers: list[tuple[str, str, list[dict[str, Any]], int, str]] = []
	used_zones: set[str] = set(excluded)
	frappe_used = 0

	if n_fix > 0:
		# Wave 3 of overnight: 1 POLICY.md §4 file-size refactor track
		if "refactor" in deep_track_modes and wave == 3:
			ref_pick = _select_refactor_candidate(backlog_data, zones_by_id, used_zones)
			if ref_pick is not None:
				rzid, ritems = ref_pick
				needs_slot = bool(zones_by_id[rzid].get("requires_bench_slot"))
				if not needs_slot or frappe_used < max_frappe_fix:
					used_zones.add(rzid)
					if needs_slot:
						frappe_used += 1
					reserved_deep_writers.append(
						("refactor", rzid, ritems, int(cfg.get("refactor_max_loc", 800)), "gemini-4-neon-medium")
					)

		# Wave 2 of overnight: 1 static-debt or test-coverage sweeper track
		if "static-or-test-sweeper" in deep_track_modes and wave == 2:
			test_pick = _select_test_hardening_candidate(backlog_data, zones_by_id, used_zones)
			static_pick = _select_static_sweeper_candidate(
				backlog_data, zones_by_id, used_zones, max_items=int(cfg.get("sweeper_max_items", 6))
			)
			pick_kind = None
			pick_data = None
			if test_pick is not None and SEVERITY_RANK.get(test_pick[1][0].get("severity", "low"), 1) >= 2:
				pick_kind, pick_data = "test-hardening", test_pick
			elif static_pick is not None:
				pick_kind, pick_data = "static-sweeper", static_pick
			elif test_pick is not None:
				pick_kind, pick_data = "test-hardening", test_pick

			if pick_kind and pick_data is not None:
				szid, sitems = pick_data
				needs_slot = bool(zones_by_id[szid].get("requires_bench_slot"))
				if not needs_slot or frappe_used < max_frappe_fix:
					used_zones.add(szid)
					if needs_slot:
						frappe_used += 1
					reserved_deep_writers.append(
						(pick_kind, szid, sitems, max_loc, "gemini-4-hydrogen-medium")
					)

		# Wave 2 of extended: optional test-only hardening track
		if "rfc-or-test" in deep_track_modes and wave == 2:
			test_pick = _select_test_hardening_candidate(backlog_data, zones_by_id, used_zones)
			if test_pick is not None:
				tzid, titems = test_pick
				needs_slot = bool(zones_by_id[tzid].get("requires_bench_slot"))
				if not needs_slot or frappe_used < max_frappe_fix:
					used_zones.add(tzid)
					if needs_slot:
						frappe_used += 1
					reserved_deep_writers.append(
						("test-hardening", tzid, titems, max_loc, "gemini-4-hydrogen-medium")
					)

	# Pick remaining strictly disjoint semantic fix tracks, honoring max_frappe_fix_tracks
	chosen_entries: list[tuple[str, str, list[dict[str, Any]], int, str | None]] = []
	remaining_fix_slots = max(0, n_fix - len(reserved_deep_writers))

	for _, zid, items in zone_candidates:
		if len(chosen_entries) >= remaining_fix_slots:
			break
		if zid in used_zones:
			continue
		needs_slot = bool(zones_by_id[zid].get("requires_bench_slot"))
		if needs_slot and frappe_used >= max_frappe_fix:
			continue
		used_zones.add(zid)
		if needs_slot:
			frappe_used += 1
		chosen_entries.append(("semantic-fix", zid, items, max_loc, None))

	# Preserve standard/2-track tie-break: if 2 Frappe zones selected and an equally severe agent-os candidate exists, swap 2nd to save a bench slot
	if len(chosen_entries) == 2 and n_fix == 2 and not reserved_deep_writers:
		z0, z1 = chosen_entries[0][1], chosen_entries[1][1]
		if zones_by_id[z0].get("requires_bench_slot") and zones_by_id[z1].get("requires_bench_slot"):
			z1_sev = SEVERITY_RANK.get(chosen_entries[1][2][0].get("severity", "low"), 1)
			for _, zid, items in zone_candidates:
				if zid not in used_zones and not zones_by_id[zid].get("requires_bench_slot"):
					if SEVERITY_RANK.get(items[0].get("severity", "low"), 1) >= z1_sev:
						chosen_entries[1] = ("semantic-fix", zid, items, max_loc, None)
						break

	all_writer_entries: list[tuple[str, str, list[dict[str, Any]], int, str | None]] = [
		*chosen_entries,
		*reserved_deep_writers,
	]

	selected_fix_tracks: list[dict[str, Any]] = []
	next_slot = 1
	any_neon_fixer = False
	for idx, (track_kind, zid, items, track_max_loc, forced_model) in enumerate(all_writer_entries):
		worker_name = f"fixer-{chr(ord('a') + idx)}"
		zmeta = zones_by_id[zid]
		slot: int | None = None
		if zmeta.get("requires_bench_slot"):
			slot = next_slot
			next_slot += 1
		default_verify_slot = verifier_slots_cfg[0] if verifier_slots_cfg else 3
		verify_cmd = zmeta.get("verification_cmd", "").replace("{slot}", str(slot or default_verify_slot))

		if forced_model:
			model = forced_model
		else:
			needs_neon = any(
				it.get("category") in {"security", "performance", "file-size"} or it.get("estimated_effort") != "small"
				for it in items
			)
			model = "gemini-4-neon-medium" if needs_neon else "gemini-4-hydrogen-medium"
		if "neon" in model:
			any_neon_fixer = True

		selected_fix_tracks.append(
			{
				"worker": worker_name,
				"track_kind": track_kind,
				"workspace": "share",
				"zone": zid,
				"repo_area": zmeta.get("repo_area"),
				"bench_slot": slot,
				"max_loc": track_max_loc,
				"recommended_model": model,
				"allowed_paths": zmeta.get("paths", []),
				"verification_cmd": verify_cmd,
				"items": [_format_plan_item(it) for it in items],
			}
		)

	# Build read-only deep tracks (Architect RFCs)
	deep_tracks: list[dict[str, Any]] = []
	existing_rfcs = _existing_rfc_ids(state_dir)
	should_run_rfc = (
		("rfc" in deep_track_modes and wave in {1, 3})
		or ("rfc-or-test" in deep_track_modes and wave == 1)
	)
	if should_run_rfc:
		rfc_track = _select_rfc_track(backlog_data, zones_by_id, existing_rfcs, max_items=2)
		if rfc_track is not None:
			deep_tracks.append(rfc_track)

	# Assign verifiers (1 for eco/standard, up to 2 on slots 4 & 5 for extended/overnight)
	any_frappe_fixer = any(t["bench_slot"] is not None for t in selected_fix_tracks)
	verifiers_plan: list[dict[str, Any]] = []
	if selected_fix_tracks:
		n_verifiers = min(int(cfg.get("verifiers", 1)), len(selected_fix_tracks))
		v_buckets: list[list[dict[str, Any]]] = [[] for _ in range(n_verifiers)]
		for idx, track in enumerate(selected_fix_tracks):
			v_buckets[idx % n_verifiers].append(track)

		for idx, bucket in enumerate(v_buckets):
			v_name = "verifier" if n_verifiers == 1 else f"verifier-{idx + 1}"
			bucket_has_frappe = any(t["bench_slot"] is not None for t in bucket)
			v_slot = (
				verifier_slots_cfg[idx]
				if bucket_has_frappe and idx < len(verifier_slots_cfg)
				else (verifier_slots_cfg[0] if bucket_has_frappe and verifier_slots_cfg else None)
			)
			bucket_has_neon = any("neon" in t["recommended_model"] for t in bucket)
			verifiers_plan.append(
				{
					"worker": v_name,
					"workspace": "inherit",
					"bench_slot": v_slot,
					"recommended_model": "gemini-4-carbon-high" if bucket_has_neon else "gemini-4-neon-high",
					"assigned_fixers": [t["worker"] for t in bucket],
				}
			)

	verifier_model = "gemini-4-carbon-high" if any_neon_fixer else "gemini-4-neon-high"
	active_verifier_slots = [v["bench_slot"] for v in verifiers_plan if v["bench_slot"] is not None]
	primary_verifier_slot = active_verifier_slots[0] if active_verifier_slots else (verifier_slots_cfg[0] if any_frappe_fixer and verifier_slots_cfg else None)

	fallback_note = None
	if n_fix > len(selected_fix_tracks):
		fallback_note = (
			f"Requested {n_fix} fix track(s), found {len(selected_fix_tracks)} zone(s) with open "
			"eligible items. Run `scan --seed` first, run an `audit-only` night, or assign "
			"the remaining fixer slot to additive test-coverage hardening in a disjoint zone."
		)

	return {
		"preset": preset,
		"wave": wave,
		"total_waves": total_waves,
		"coordinator_model": "gemini-4-neon-high" if total_waves > 1 else "gemini-4-neon-medium",
		"monitor_model": "gemini-4-hydrogen-low",
		"verifier_model": verifier_model if selected_fix_tracks else None,
		"verifier_bench_slot": primary_verifier_slot,
		"verifier_bench_slots": active_verifier_slots,
		"verifiers": verifiers_plan,
		"auditor_assignments": auditor_assignments,
		"audit_tracks": selected_audits,
		"fix_tracks": selected_fix_tracks,
		"deep_tracks": deep_tracks,
		"final_integration_gate": bool(cfg.get("final_integration_gate", False)),
		"session_limits": {
			"max_waves": total_waves,
			"max_session_commits": int(cfg.get("max_session_commits", 4)),
			"max_session_loc": int(cfg.get("max_session_loc", 800)),
			"max_consecutive_failures": int(cfg.get("max_consecutive_failures", 2)),
		},
		"fallback_note": fallback_note,
	}


def append_metrics_snapshot(
	state_dir: Path,
	scan_result: dict[str, Any],
	backlog_data: dict[str, Any],
	zones_data: dict[str, Any],
) -> dict[str, Any]:
	status_counts = Counter(item.get("status", "open") for item in backlog_data.get("items", []))
	open_sev_counts = Counter(
		item.get("severity", "low")
		for item in backlog_data.get("items", [])
		if item.get("status") == "open"
	)
	audited_zones = sum(1 for z in zones_data.get("zones", []) if z.get("last_audited_at"))
	snapshot = {
		"timestamp": utc_now_iso(),
		"git_branch": scan_result["git"].get("branch"),
		"git_sha": scan_result["git"].get("short_sha"),
		"totals": scan_result["totals"],
		"findings_by_rule": scan_result["findings_by_rule"],
		"backlog_by_status": dict(status_counts),
		"open_by_severity": dict(open_sev_counts),
		"zones_audited": audited_zones,
		"zones_total": len(zones_data.get("zones", [])),
	}
	metrics_path = state_dir / "metrics_history.jsonl"
	with metrics_path.open("a", encoding="utf-8") as fh:
		fh.write(json.dumps(snapshot, ensure_ascii=False) + "\n")
	return snapshot


def next_run_id(runs_dir: Path) -> str:
	max_num = 0
	pattern = re.compile(r"_run-(\d+)\.md$")
	if runs_dir.exists():
		for fpath in runs_dir.iterdir():
			m = pattern.search(fpath.name)
			if m:
				max_num = max(max_num, int(m.group(1)))
	return f"run-{max_num + 1:03d}"


def cmd_preflight(args: argparse.Namespace, repo_root: Path, state_dir: Path) -> int:
	zones_data = load_json(state_dir / "zones.json")
	backlog_data = load_json(state_dir / "backlog.json")
	ginfo = git_info(repo_root)
	zone_check = validate_zones_disjoint(repo_root, zones_data)

	errors: list[str] = []
	warnings: list[str] = []

	branch = ginfo.get("branch")
	if not ginfo.get("available"):
		errors.append("Git repository metadata unavailable.")
	elif branch in {"main", "master", "HEAD", None} and not args.allow_main:
		errors.append(
			f"Current branch is '{branch}'. Create and check out a dedicated nightly branch "
			"(e.g., `git checkout -b nightly/YYYY-MM-DD`) before running autonomous ops."
		)

	dirty_non_state = [f for f in ginfo.get("dirty_files", []) if not f.startswith("code-health/")]
	if dirty_non_state and not args.allow_dirty:
		errors.append(f"Working tree has uncommitted non-ledger files: {dirty_non_state[:10]}")

	if not zone_check["ok"]:
		if zone_check["overlaps"]:
			errors.append(f"Overlapping zone paths detected: {zone_check['overlaps']}")
		if zone_check["missing_paths"]:
			errors.append(f"Missing zone paths detected: {zone_check['missing_paths']}")

	agents_md = repo_root / "ism-agent-os" / "rules" / "AGENTS.md"
	agents_bytes = agents_md.stat().st_size if agents_md.exists() else None
	if agents_bytes is not None and agents_bytes >= DEFAULT_THRESHOLDS["agents_md_max_bytes"]:
		errors.append(
			f"ism-agent-os/rules/AGENTS.md is {agents_bytes} bytes "
			f"(must be < {DEFAULT_THRESHOLDS['agents_md_max_bytes']})."
		)

	payload = {
		"ok": len(errors) == 0,
		"git": ginfo,
		"zone_validation": {
			"ok": zone_check["ok"],
			"total_zones": len(zones_data.get("zones", [])),
			"total_mapped_files": zone_check["total_mapped_files"],
			"overlaps": zone_check["overlaps"],
			"missing_paths": zone_check["missing_paths"],
		},
		"backlog_items": len(backlog_data.get("items", [])),
		"agents_md_bytes": agents_bytes,
		"errors": errors,
		"warnings": warnings,
	}

	if args.json:
		print(json.dumps(payload, indent=2))
	else:
		status_label = "PASS" if payload["ok"] else "FAIL"
		print(f"Preflight: {status_label}")
		print(f"  Branch: {branch} ({ginfo.get('short_sha')})")
		print(
			f"  Zones: {payload['zone_validation']['total_zones']} disjoint "
			f"({payload['zone_validation']['total_mapped_files']} mapped files)"
		)
		print(f"  Backlog items: {payload['backlog_items']}")
		if agents_bytes is not None:
			print(f"  ism-agent-os/rules/AGENTS.md: {agents_bytes} / {DEFAULT_THRESHOLDS['agents_md_max_bytes']} bytes")
		for err in errors:
			print(f"  ERROR: {err}", file=sys.stderr)

	return 0 if payload["ok"] else 1


def cmd_scan(args: argparse.Namespace, repo_root: Path, state_dir: Path) -> int:
	zones_data = load_json(state_dir / "zones.json")
	backlog_path = state_dir / "backlog.json"
	backlog_data = load_json(backlog_path)

	scan_result = run_scan(repo_root, zones_data, only_zone=args.zone)

	seed_summary = None
	if args.seed:
		zones_by_id = {z["id"]: z for z in zones_data.get("zones", [])}
		seed_summary = upsert_issues(backlog_data, zones_by_id, scan_result["findings"], run_id=args.run or "scan")
		save_json(backlog_path, backlog_data)

	metrics_snapshot = None
	if args.record_metrics:
		metrics_snapshot = append_metrics_snapshot(state_dir, scan_result, backlog_data, zones_data)

	output = {
		"totals": scan_result["totals"],
		"findings_by_rule": scan_result["findings_by_rule"],
		"findings_by_category": scan_result["findings_by_category"],
		"largest_files": scan_result["largest_files"][:10],
		"zones": scan_result["zones"],
		"warnings": scan_result["warnings"],
		"seed_summary": seed_summary,
		"metrics_recorded": metrics_snapshot is not None,
	}
	if args.include_findings:
		output["findings"] = scan_result["findings"]

	if args.json:
		print(json.dumps(output, indent=2))
	else:
		t = scan_result["totals"]
		print(
			f"Scanned {t['files']} files ({t['loc']:,} LOC) — "
			f"{t['findings']} static signals | "
			f">800 LOC: {t['non_test_files_over_800']} | >1500 LOC: {t['non_test_files_over_1500']}"
		)
		if scan_result["findings_by_rule"]:
			rules_str = ", ".join(f"{k}={v}" for k, v in sorted(scan_result["findings_by_rule"].items()))
			print(f"  Rules: {rules_str}")
		if seed_summary:
			print(
				f"  Seeded backlog: +{len(seed_summary['added'])} added, "
				f"{len(seed_summary['skipped_duplicate'])} deduplicated"
			)
		if metrics_snapshot:
			print("  Recorded metrics snapshot to metrics_history.jsonl")
	return 0


def cmd_next_batch(args: argparse.Namespace, repo_root: Path, state_dir: Path) -> int:
	zones_data = load_json(state_dir / "zones.json")
	backlog_data = load_json(state_dir / "backlog.json")
	exclude_set = {z.strip() for z in (args.exclude_zones or "").split(",") if z.strip()}
	plan = plan_next_batch(
		repo_root,
		zones_data,
		backlog_data,
		preset=args.preset,
		audit_zones_override=args.audit_zones,
		fix_tracks_override=args.fix_tracks,
		wave=args.wave,
		exclude_zones=exclude_set,
		state_dir=state_dir,
	)

	if args.json:
		print(json.dumps(plan, indent=2))
	else:
		print(f"Batch Plan (preset={plan['preset']}, wave={plan['wave']}/{plan['total_waves']}):")
		ver_str = (
			", ".join(f"{v['worker']}:{v['recommended_model']}@slot-{v['bench_slot']}" for v in plan["verifiers"])
			if plan["verifiers"]
			else str(plan["verifier_model"])
		)
		print(f"  Coordinator: {plan['coordinator_model']} | Monitor: {plan['monitor_model']} | Verifiers: {ver_str}")
		print("  Audit Track(s):")
		for a in plan["auditor_assignments"]:
			print(f"    - {a['worker']} ({a['recommended_model']}): {', '.join(a['zones'])}")
		print("  Fix Track(s):")
		if not plan["fix_tracks"]:
			print("    - (none selected)")
		for t in plan["fix_tracks"]:
			ids = ", ".join(i["id"] for i in t["items"])
			print(
				f"    - {t['worker']} [{t['track_kind']}] -> {t['zone']} (slot={t['bench_slot']}, "
				f"model={t['recommended_model']}, items=[{ids}], max_loc={t['max_loc']})"
			)
		if plan["deep_tracks"]:
			print("  Read-Only Deep Track(s):")
			for d in plan["deep_tracks"]:
				ids = ", ".join(i["id"] for i in d["items"])
				print(f"    - {d['worker']} [{d['kind']}] ({d['recommended_model']}): items=[{ids}] -> {d['output_dir']}")
		if plan["final_integration_gate"]:
			print("  Final Integration Gate: ENABLED (run `integration-gate --zones <touched> --slot 4` after final wave)")
		if plan["fallback_note"]:
			print(f"  Note: {plan['fallback_note']}")
	return 0


def cmd_integration_gate(args: argparse.Namespace, repo_root: Path, state_dir: Path) -> int:
	zones_data = load_json(state_dir / "zones.json")
	touched = [z.strip() for z in args.zones.split(",") if z.strip()]
	gate = build_integration_gate_plan(zones_data, touched, slot=args.slot)
	if args.json:
		print(json.dumps(gate, indent=2))
	else:
		print(f"Final Cross-Zone Integration Gate (zones={', '.join(gate['touched_zones'])}):")
		if gate["unknown_zones"]:
			print(f"  WARNING: Unknown zones ignored: {gate['unknown_zones']}", file=sys.stderr)
		if gate["frappe_cmd"]:
			print(f"  Frappe (slot-{gate['bench_slot']}): {gate['frappe_cmd']}")
		if gate["agent_os_cmd"]:
			print(f"  Agent OS: {gate['agent_os_cmd']}")
		print(f"  Diff Gate (ruff + Frappe semgrep): {gate['diff_gate_cmd']}")
		print(f"  CLI Self-Test: {gate['cli_test_cmd']}")
	return 0 if not gate["unknown_zones"] else 1


def win_to_wsl_path(path: Path) -> str:
	resolved = path.resolve()
	drive = resolved.drive
	if drive:
		letter = drive[0].lower()
		rest = resolved.as_posix()[len(drive) :]
		return f"/mnt/{letter}{rest}"
	return resolved.as_posix()


def parse_diff_changed_lines(diff_text: str) -> dict[str, set[int]]:
	"""Extract added/modified 1-based line numbers per repo-relative file from unified diff."""
	changed: dict[str, set[int]] = defaultdict(set)
	current_file: str | None = None
	for line in diff_text.splitlines():
		if line.startswith("+++ b/"):
			current_file = normalize_rel(line[6:].strip())
		elif line.startswith("+++ /dev/null"):
			current_file = None
		elif current_file and line.startswith("@@ "):
			m = DIFF_HUNK_RE.match(line)
			if m:
				start = int(m.group(1))
				count = int(m.group(2)) if m.group(2) is not None else 1
				if count > 0:
					changed[current_file].update(range(start, start + count))
	return dict(changed)


def collect_diff_targets(
	repo_root: Path,
	base_ref: str = "main",
	explicit_files: list[str] | None = None,
) -> tuple[list[str], dict[str, set[int] | None]]:
	"""Return (sorted_existing_rel_paths, changed_lines_map).

	A value of ``None`` in ``changed_lines_map`` means every line in that file is treated as changed
	(e.g., explicitly passed ``--files`` or newly untracked files).
	"""
	if explicit_files:
		rel_paths: list[str] = []
		seen: set[str] = set()
		for raw in explicit_files:
			p = Path(raw)
			full = p.resolve() if p.is_absolute() else (repo_root / p).resolve()
			if not full.is_file():
				continue
			try:
				rel = normalize_rel(str(full.relative_to(repo_root.resolve())))
			except ValueError:
				rel = normalize_rel(str(full))
			if rel not in seen:
				seen.add(rel)
				rel_paths.append(rel)
		rel_paths.sort()
		return rel_paths, {r: None for r in rel_paths}

	changed_lines: dict[str, set[int] | None] = {}

	def _merge_diff(git_args: list[str]) -> None:
		rc, out = run_git(repo_root, git_args)
		if rc != 0 or not out:
			return
		for rel, lines in parse_diff_changed_lines(out).items():
			existing = changed_lines.get(rel)
			if existing is None and rel in changed_lines:
				continue
			if rel not in changed_lines:
				changed_lines[rel] = set(lines)
			else:
				assert existing is not None
				existing.update(lines)

	if base_ref:
		_merge_diff(["diff", "-U0", "--diff-filter=ACMR", f"{base_ref}...HEAD"])
	_merge_diff(["diff", "-U0", "--cached", "--diff-filter=ACMR"])
	_merge_diff(["diff", "-U0", "--diff-filter=ACMR"])

	# Include untracked non-ignored files so newly created files are scanned too.
	rc_u, out_u = run_git(repo_root, ["ls-files", "--others", "--exclude-standard"])
	if rc_u == 0 and out_u:
		for raw_line in out_u.splitlines():
			rel = normalize_rel(raw_line.strip())
			if rel and (repo_root / rel).is_file():
				changed_lines[rel] = None

	existing_files = sorted(rel for rel in changed_lines if (repo_root / rel).is_file())
	filtered_map = {rel: changed_lines[rel] for rel in existing_files}
	return existing_files, filtered_map


def _is_line_changed(changed_lines_map: dict[str, set[int] | None], rel_path: str, line_no: int | None) -> bool:
	if rel_path not in changed_lines_map:
		return True
	lines = changed_lines_map[rel_path]
	if lines is None or line_no is None:
		return True
	return line_no in lines


def _run_ruff_diff_gate(
	repo_root: Path,
	py_files: list[str],
	changed_lines_map: dict[str, set[int] | None],
) -> dict[str, Any]:
	if not py_files:
		return {"status": "skipped", "reason": "no changed Python files", "files": [], "findings": [], "changed_line_count": 0}
	try:
		proc = subprocess.run(
			["ruff", "check", "--output-format=json", *py_files],
			cwd=repo_root,
			capture_output=True,
			text=True,
			timeout=60,
			check=False,
		)
	except FileNotFoundError:
		return {"status": "skipped", "reason": "ruff not found on PATH", "files": py_files, "findings": [], "changed_line_count": 0}
	except (OSError, subprocess.SubprocessError) as exc:
		return {"status": "error", "reason": str(exc), "files": py_files, "findings": [], "changed_line_count": 0}

	if proc.returncode not in (0, 1):
		return {
			"status": "error",
			"reason": (proc.stderr or proc.stdout).strip()[:400],
			"files": py_files,
			"findings": [],
			"changed_line_count": 0,
		}

	raw_items = json.loads(proc.stdout) if proc.stdout.strip() else []
	findings: list[dict[str, Any]] = []
	root_resolved = repo_root.resolve()
	for item in raw_items:
		fname = item.get("filename", "")
		try:
			rel = normalize_rel(str(Path(fname).resolve().relative_to(root_resolved)))
		except (OSError, ValueError):
			rel = normalize_rel(fname)
		line_no = (item.get("location") or {}).get("row")
		on_changed = _is_line_changed(changed_lines_map, rel, line_no)
		findings.append(
			{
				"tool": "ruff",
				"code": item.get("code"),
				"file": rel,
				"line": line_no,
				"message": item.get("message", ""),
				"on_changed_line": on_changed,
			}
		)
	changed_cnt = sum(1 for f in findings if f["on_changed_line"])
	return {
		"status": "pass" if changed_cnt == 0 else "fail",
		"files": py_files,
		"total_findings": len(findings),
		"changed_line_count": changed_cnt,
		"preexisting_count": len(findings) - changed_cnt,
		"findings": findings,
	}


def _resolve_wsl_semgrep(rules_dir_override: str | None = None) -> tuple[list[str] | None, str | None, str | None]:
	"""Return (cmd_prefix, rules_dir, error_or_skip_reason) for WSL Semgrep execution."""
	try:
		home_proc = subprocess.run(
			["wsl", "printenv", "HOME"],
			capture_output=True,
			text=True,
			timeout=15,
			check=False,
		)
	except FileNotFoundError:
		return None, None, "wsl not available"
	except (OSError, subprocess.SubprocessError) as exc:
		return None, None, f"wsl probe failed: {exc}"

	if home_proc.returncode != 0 or not home_proc.stdout.strip():
		return None, None, "could not resolve WSL HOME"
	wsl_home = home_proc.stdout.strip()

	cmd_prefix: list[str] | None = None
	for candidate in (
		[f"{wsl_home}/.local/bin/semgrep"],
		["semgrep"],
		[f"{wsl_home}/.local/bin/uvx", "semgrep"],
	):
		probe_target = candidate[0]
		probe = subprocess.run(
			["wsl", "test", "-x", probe_target] if probe_target.startswith("/") else ["wsl", "which", probe_target],
			capture_output=True,
			text=True,
			timeout=15,
			check=False,
		)
		if probe.returncode == 0:
			cmd_prefix = ["wsl", *candidate]
			break
	if not cmd_prefix:
		return None, None, "semgrep/uvx not installed in WSL"

	rules_dir = rules_dir_override or f"{wsl_home}/.cache/frappe-semgrep-rules/rules"
	rules_check = subprocess.run(["wsl", "test", "-d", rules_dir], capture_output=True, text=True, timeout=15, check=False)
	if rules_check.returncode != 0 and not rules_dir_override:
		clone_root = f"{wsl_home}/.cache/frappe-semgrep-rules"
		clone_proc = subprocess.run(
			["wsl", "git", "clone", "-q", "--depth", "1", "https://github.com/frappe/semgrep-rules.git", clone_root],
			capture_output=True,
			text=True,
			timeout=60,
			check=False,
		)
		if clone_proc.returncode != 0:
			return None, None, f"failed to clone frappe/semgrep-rules: {clone_proc.stderr.strip()[:200]}"
	elif rules_check.returncode != 0:
		return None, None, f"rules directory not found in WSL: {rules_dir}"

	return cmd_prefix, rules_dir, None


def _run_semgrep_diff_gate(
	repo_root: Path,
	frappe_files: list[str],
	changed_lines_map: dict[str, set[int] | None],
	rules_dir_override: str | None = None,
) -> dict[str, Any]:
	if not frappe_files:
		return {"status": "skipped", "reason": "no changed ism-frappe Python/JS files", "files": [], "findings": [], "changed_line_count": 0}

	cmd_prefix, rules_dir, err = _resolve_wsl_semgrep(rules_dir_override=rules_dir_override)
	if err or not cmd_prefix or not rules_dir:
		return {"status": "skipped", "reason": err or "semgrep unavailable", "files": frappe_files, "findings": [], "changed_line_count": 0}

	wsl_files = [win_to_wsl_path(repo_root / rel) for rel in frappe_files]
	wsl_root = win_to_wsl_path(repo_root).rstrip("/") + "/"
	try:
		proc = subprocess.run(
			[*cmd_prefix, "scan", "--config", rules_dir, "--json", "--quiet", "--metrics=off", *wsl_files],
			capture_output=True,
			text=True,
			timeout=120,
			check=False,
		)
	except (OSError, subprocess.SubprocessError) as exc:
		return {"status": "error", "reason": str(exc), "files": frappe_files, "findings": [], "changed_line_count": 0}

	if not proc.stdout.strip():
		return {
			"status": "error" if proc.returncode != 0 else "pass",
			"reason": proc.stderr.strip()[:400] if proc.returncode != 0 else None,
			"files": frappe_files,
			"total_findings": 0,
			"changed_line_count": 0,
			"preexisting_count": 0,
			"findings": [],
		}

	payload = json.loads(proc.stdout)
	findings: list[dict[str, Any]] = []
	for res in payload.get("results", []):
		raw_path = res.get("path", "")
		rel = normalize_rel(raw_path.removeprefix(wsl_root))
		line_no = (res.get("start") or {}).get("line")
		on_changed = _is_line_changed(changed_lines_map, rel, line_no)
		extra = res.get("extra") or {}
		findings.append(
			{
				"tool": "semgrep",
				"rule": res.get("check_id"),
				"severity": extra.get("severity", "WARNING"),
				"file": rel,
				"line": line_no,
				"message": extra.get("message", "").strip(),
				"on_changed_line": on_changed,
			}
		)

	changed_cnt = sum(1 for f in findings if f["on_changed_line"])
	return {
		"status": "pass" if changed_cnt == 0 else "fail",
		"rules_dir": rules_dir,
		"files": frappe_files,
		"total_findings": len(findings),
		"changed_line_count": changed_cnt,
		"preexisting_count": len(findings) - changed_cnt,
		"findings": findings,
	}


def cmd_diff_gate(args: argparse.Namespace, repo_root: Path, state_dir: Path) -> int:
	explicit = [f.strip() for f in args.files.split(",") if f.strip()] if args.files else None
	all_files, changed_lines_map = collect_diff_targets(repo_root, base_ref=args.base, explicit_files=explicit)
	py_files = [f for f in all_files if f.endswith(".py")]
	frappe_files = [f for f in all_files if f.startswith("ism-frappe/") and f.endswith((".py", ".js"))]

	ruff_res = (
		{"status": "skipped", "reason": "--skip-ruff", "files": [], "findings": [], "changed_line_count": 0}
		if args.skip_ruff
		else _run_ruff_diff_gate(repo_root, py_files, changed_lines_map)
	)
	semgrep_res = (
		{"status": "skipped", "reason": "--skip-semgrep", "files": [], "findings": [], "changed_line_count": 0}
		if args.skip_semgrep
		else _run_semgrep_diff_gate(repo_root, frappe_files, changed_lines_map, rules_dir_override=args.rules_dir)
	)

	def _tool_failed(res: dict[str, Any]) -> bool:
		if res.get("status") == "error":
			return True
		if args.strict:
			return res.get("total_findings", 0) > 0
		return res.get("changed_line_count", 0) > 0

	ok = not _tool_failed(ruff_res) and not _tool_failed(semgrep_res)
	report = {
		"ok": ok,
		"base": args.base if not explicit else None,
		"strict": args.strict,
		"changed_files": all_files,
		"ruff": ruff_res,
		"semgrep": semgrep_res,
	}

	if args.json:
		print(json.dumps(report, indent=2))
	else:
		print(f"Diff Gate ({'PASS' if ok else 'FAIL'}): {len(all_files)} changed file(s)")
		for label, res in (("ruff", ruff_res), ("semgrep", semgrep_res)):
			st = res.get("status")
			if st == "skipped":
				print(f"  [{label}] SKIPPED ({res.get('reason')})")
			elif st == "error":
				print(f"  [{label}] ERROR: {res.get('reason')}")
			else:
				print(
					f"  [{label}] {st.upper()} — {res.get('changed_line_count', 0)} on changed lines, "
					f"{res.get('preexisting_count', 0)} pre-existing in {len(res.get('files', []))} file(s)"
				)
				for f in res.get("findings", []):
					tag = "NEW" if f["on_changed_line"] else "OLD"
					code = f.get("code") or f.get("rule")
					print(f"    [{tag}] {f['file']}:{f['line']} {code}: {f['message']}")
	return 0 if ok else 1


def cmd_add_issue(args: argparse.Namespace, repo_root: Path, state_dir: Path) -> int:
	zones_data = load_json(state_dir / "zones.json")
	backlog_path = state_dir / "backlog.json"
	backlog_data = load_json(backlog_path)
	zones_by_id = {z["id"]: z for z in zones_data.get("zones", [])}

	if args.from_json:
		raw_payload = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
		incoming = raw_payload if isinstance(raw_payload, list) else [raw_payload]
	else:
		if not args.title or not args.zone:
			print("ERROR: --title and --zone are required when --from-json is not provided.", file=sys.stderr)
			return 2
		incoming = [
			{
				"title": args.title,
				"category": args.category,
				"severity": args.severity,
				"zone": args.zone,
				"files": [f.strip() for f in (args.files or "").split(",") if f.strip()],
				"line_hint": args.line_hint,
				"symbol": args.symbol or "",
				"source": args.source,
				"safe_for_auto_fix": args.safe_for_auto_fix,
				"estimated_effort": args.effort,
				"evidence": args.evidence or "",
				"proposed_fix": args.proposed_fix or "",
				"verification_cmd": args.verification_cmd or "",
			}
		]

	result = upsert_issues(backlog_data, zones_by_id, incoming, run_id=args.run)
	save_json(backlog_path, backlog_data)

	if args.json:
		print(json.dumps(result, indent=2))
	else:
		print(
			f"Added: {result['added']} | Skipped duplicates: {result['skipped_duplicate']} | "
			f"Errors: {len(result['errors'])}"
		)
		for err in result["errors"]:
			print(f"  ERROR: {err}", file=sys.stderr)
	return 0 if not result["errors"] else 1


def cmd_update_issue(args: argparse.Namespace, repo_root: Path, state_dir: Path) -> int:
	backlog_path = state_dir / "backlog.json"
	backlog_data = load_json(backlog_path)
	target = next((it for it in backlog_data.get("items", []) if it.get("id") == args.id), None)
	if not target:
		print(f"ERROR: Issue '{args.id}' not found.", file=sys.stderr)
		return 1

	if args.status:
		if args.status not in VALID_STATUSES:
			print(f"ERROR: Invalid status '{args.status}'.", file=sys.stderr)
			return 2
		target["status"] = args.status
	if args.resolved_run:
		target["resolved_run"] = args.resolved_run
	if args.commit:
		target["commit"] = args.commit
	if args.branch:
		target["branch"] = args.branch
	if args.safe_for_auto_fix is not None:
		target["safe_for_auto_fix"] = args.safe_for_auto_fix == "true"
	if args.note:
		target.setdefault("notes", []).append({"at": utc_now_iso(), "text": args.note})
	target["updated_at"] = utc_now_iso()

	save_json(backlog_path, backlog_data)
	if args.json:
		print(json.dumps(target, indent=2))
	else:
		print(f"Updated {target['id']}: status={target['status']}")
	return 0


def cmd_mark_audited(args: argparse.Namespace, repo_root: Path, state_dir: Path) -> int:
	zones_path = state_dir / "zones.json"
	zones_data = load_json(zones_path)
	target = next((z for z in zones_data.get("zones", []) if z.get("id") == args.zone), None)
	if not target:
		print(f"ERROR: Zone '{args.zone}' not found.", file=sys.stderr)
		return 1

	ginfo = git_info(repo_root)
	commit = args.commit or ginfo.get("sha")
	target["last_audited_at"] = utc_now_iso()
	target["last_audited_run"] = args.run
	target["last_audited_commit"] = commit
	target["audit_count"] = int(target.get("audit_count", 0)) + 1

	save_json(zones_path, zones_data)
	if args.json:
		print(json.dumps(target, indent=2))
	else:
		print(f"Marked zone '{target['id']}' audited in {args.run} (commit={commit or 'n/a'}).")
	return 0


def cmd_init_run(args: argparse.Namespace, repo_root: Path, state_dir: Path) -> int:
	runs_dir = state_dir / "runs"
	runs_dir.mkdir(parents=True, exist_ok=True)
	run_id = args.run_id or next_run_id(runs_dir)
	today = dt.date.today().isoformat()
	ginfo = git_info(repo_root)
	branch = ginfo.get("branch") or "unknown"
	base_sha = ginfo.get("short_sha") or "unknown"

	template_path = runs_dir / "_TEMPLATE.md"
	template = template_path.read_text(encoding="utf-8")
	content = (
		template.replace("{{RUN_ID}}", run_id)
		.replace("{{DATE}}", today)
		.replace("{{PRESET}}", args.preset)
		.replace("{{BRANCH}}", branch)
		.replace("{{BASE_SHA}}", base_sha)
		.replace("{{AUDIT_ZONES}}", args.audit_zones or "TBD")
		.replace("{{FIX_ZONES}}", args.fix_zones or "TBD")
	)

	out_path = runs_dir / f"{today}_{run_id}.md"
	if out_path.exists() and not args.force:
		print(f"ERROR: Run file already exists: {out_path}", file=sys.stderr)
		return 1
	out_path.write_text(content, encoding="utf-8")

	payload = {
		"run_id": run_id,
		"path": normalize_rel(str(out_path.relative_to(repo_root))),
		"branch": branch,
		"base_sha": base_sha,
		"preset": args.preset,
	}
	if args.json:
		print(json.dumps(payload, indent=2))
	else:
		print(f"Initialized {run_id}: {payload['path']}")
	return 0


def cmd_status(args: argparse.Namespace, repo_root: Path, state_dir: Path) -> int:
	zones_data = load_json(state_dir / "zones.json")
	backlog_data = load_json(state_dir / "backlog.json")
	ginfo = git_info(repo_root)
	due_zones = score_audit_zones(repo_root, zones_data, backlog_data)

	items = backlog_data.get("items", [])
	by_status = Counter(it.get("status", "open") for it in items)
	open_by_sev = Counter(it.get("severity", "low") for it in items if it.get("status") == "open")
	open_auto = sum(1 for it in items if it.get("status") == "open" and it.get("safe_for_auto_fix"))

	runs_dir = state_dir / "runs"
	run_files = sorted(
		p.name for p in runs_dir.iterdir() if p.is_file() and p.name.endswith(".md") and not p.name.startswith("_")
	) if runs_dir.exists() else []

	metrics_path = state_dir / "metrics_history.jsonl"
	latest_metric = None
	if metrics_path.exists():
		lines = [ln.strip() for ln in metrics_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
		if lines:
			latest_metric = json.loads(lines[-1])

	payload = {
		"branch": ginfo.get("branch"),
		"head_sha": ginfo.get("short_sha"),
		"backlog_total": len(items),
		"backlog_by_status": dict(by_status),
		"open_by_severity": dict(open_by_sev),
		"open_safe_for_auto_fix": open_auto,
		"zones_total": len(zones_data.get("zones", [])),
		"zones_audited": sum(1 for z in zones_data.get("zones", []) if z.get("last_audited_at")),
		"top_due_zones": due_zones[:5],
		"recent_runs": run_files[-5:],
		"latest_metric": latest_metric,
	}

	if args.json:
		print(json.dumps(payload, indent=2))
	else:
		print(f"Code Health Status — branch={payload['branch']} ({payload['head_sha']})")
		print(
			f"  Zones audited: {payload['zones_audited']}/{payload['zones_total']} | "
			f"Backlog: {payload['backlog_total']} total "
			f"(open={by_status.get('open', 0)}, auto-fixable={open_auto}, fixed={by_status.get('fixed', 0)}, "
			f"wontfix={by_status.get('wontfix', 0)})"
		)
		if open_by_sev:
			sev_str = ", ".join(f"{s}={open_by_sev.get(s, 0)}" for s in ("critical", "high", "medium", "low"))
			print(f"  Open by severity: {sev_str}")
		print("  Top due zones for next audit:")
		for z in due_zones[:5]:
			print(f"    - {z['zone']:24s} score={z['score']:3d} ({', '.join(z['reasons'])})")
		print(f"  Recorded runs: {len(run_files)} (latest: {run_files[-1] if run_files else 'none'})")
	return 0


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(description="ISM Code Health scanner and Swarm state CLI.")
	parser.add_argument("--root", type=Path, default=None, help="Override repository root path.")
	parser.add_argument("--state-dir", type=Path, default=None, help="Override code-health directory path.")
	sub = parser.add_subparsers(dest="command", required=True)

	p_pre = sub.add_parser("preflight", help="Verify non-main branch, zone disjointness, and repo invariants.")
	p_pre.add_argument("--allow-main", action="store_true")
	p_pre.add_argument("--allow-dirty", action="store_true")
	p_pre.add_argument("--json", action="store_true")

	p_scan = sub.add_parser("scan", help="Run zero-token deterministic AST & git-churn scan.")
	p_scan.add_argument("--zone", default=None, help="Limit scan to a single zone ID.")
	p_scan.add_argument("--seed", action="store_true", help="Upsert findings into backlog.json.")
	p_scan.add_argument("--record-metrics", action="store_true", help="Append snapshot to metrics_history.jsonl.")
	p_scan.add_argument("--run", default=None, help="Run ID to tag newly seeded items.")
	p_scan.add_argument("--include-findings", action="store_true", help="Include full findings array in JSON output.")
	p_scan.add_argument("--json", action="store_true")

	p_batch = sub.add_parser("next-batch", help="Select due audit zones and disjoint fix tracks.")
	p_batch.add_argument("--preset", choices=sorted(PRESETS.keys()), default="standard")
	p_batch.add_argument("--wave", type=int, default=1, help="Wave index (1-based) for multi-wave presets.")
	p_batch.add_argument("--audit-zones", type=int, default=None)
	p_batch.add_argument("--fix-tracks", type=int, default=None)
	p_batch.add_argument("--exclude-zones", default=None, help="Comma-separated zone IDs to exclude from this wave.")
	p_batch.add_argument("--json", action="store_true")

	p_gate = sub.add_parser("integration-gate", help="Build batched cross-zone regression gate commands.")
	p_gate.add_argument("--zones", required=True, help="Comma-separated zone IDs touched during the run.")
	p_gate.add_argument("--slot", type=int, default=4, help="Bench slot for Frappe cross-zone gate (default: 4).")
	p_gate.add_argument("--json", action="store_true")

	p_diff = sub.add_parser("diff-gate", help="Run diff-scoped ruff (Windows) + Frappe Semgrep (WSL) gate on changed files.")
	p_diff.add_argument("--base", default="main", help="Git base ref for branch diff (default: main).")
	p_diff.add_argument("--files", default=None, help="Comma-separated repo-relative files to scan explicitly.")
	p_diff.add_argument("--skip-ruff", action="store_true", help="Skip ruff check.")
	p_diff.add_argument("--skip-semgrep", action="store_true", help="Skip WSL Frappe Semgrep scan.")
	p_diff.add_argument("--rules-dir", default=None, help="Override WSL path to Frappe Semgrep rules directory.")
	p_diff.add_argument("--strict", action="store_true", help="Also fail on pre-existing findings in touched files.")
	p_diff.add_argument("--json", action="store_true")

	p_add = sub.add_parser("add-issue", help="Add one or more issues to backlog.json with deduplication.")
	p_add.add_argument("--from-json", default=None, help="Path to JSON file containing an issue object or list.")
	p_add.add_argument("--title", default=None)
	p_add.add_argument("--category", default="correctness", choices=sorted(VALID_CATEGORIES))
	p_add.add_argument("--severity", default="medium", choices=sorted(VALID_SEVERITIES))
	p_add.add_argument("--zone", default=None)
	p_add.add_argument("--files", default=None, help="Comma-separated repo-relative file paths.")
	p_add.add_argument("--line-hint", type=int, default=None)
	p_add.add_argument("--symbol", default=None)
	p_add.add_argument("--source", default="llm-audit")
	p_add.add_argument("--safe-for-auto-fix", action="store_true")
	p_add.add_argument("--effort", default="medium", choices=sorted(VALID_EFFORTS))
	p_add.add_argument("--evidence", default=None)
	p_add.add_argument("--proposed-fix", default=None)
	p_add.add_argument("--verification-cmd", default=None)
	p_add.add_argument("--run", default=None)
	p_add.add_argument("--json", action="store_true")

	p_upd = sub.add_parser("update-issue", help="Update an existing backlog issue's status or metadata.")
	p_upd.add_argument("--id", required=True)
	p_upd.add_argument("--status", choices=sorted(VALID_STATUSES), default=None)
	p_upd.add_argument("--resolved-run", default=None)
	p_upd.add_argument("--commit", default=None)
	p_upd.add_argument("--branch", default=None)
	p_upd.add_argument("--safe-for-auto-fix", choices=["true", "false"], default=None)
	p_upd.add_argument("--note", default=None)
	p_upd.add_argument("--json", action="store_true")

	p_aud = sub.add_parser("mark-audited", help="Record that a zone completed an LLM audit.")
	p_aud.add_argument("--zone", required=True)
	p_aud.add_argument("--run", required=True)
	p_aud.add_argument("--commit", default=None)
	p_aud.add_argument("--json", action="store_true")

	p_init = sub.add_parser("init-run", help="Create the next sequential run dossier in runs/.")
	p_init.add_argument("--preset", choices=sorted(PRESETS.keys()), default="standard")
	p_init.add_argument("--run-id", default=None)
	p_init.add_argument("--audit-zones", default=None)
	p_init.add_argument("--fix-zones", default=None)
	p_init.add_argument("--force", action="store_true")
	p_init.add_argument("--json", action="store_true")

	p_stat = sub.add_parser("status", help="Show backlog, zone rotation, and metrics dashboard.")
	p_stat.add_argument("--json", action="store_true")

	return parser


def main(argv: list[str] | None = None) -> int:
	parser = build_parser()
	args = parser.parse_args(argv)
	repo_root = (args.root or default_repo_root()).resolve()
	state_dir = (args.state_dir or default_state_dir(repo_root)).resolve()

	handlers = {
		"preflight": cmd_preflight,
		"scan": cmd_scan,
		"next-batch": cmd_next_batch,
		"integration-gate": cmd_integration_gate,
		"diff-gate": cmd_diff_gate,
		"add-issue": cmd_add_issue,
		"update-issue": cmd_update_issue,
		"mark-audited": cmd_mark_audited,
		"init-run": cmd_init_run,
		"status": cmd_status,
	}
	return handlers[args.command](args, repo_root, state_dir)


if __name__ == "__main__":
	raise SystemExit(main())
