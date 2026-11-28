#!/usr/bin/env python3
"""Zero-idle-token Antigravity sidecar polling ISM Shop Action Items and off-server rebalance signals."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


def _resolve_agent_os_root() -> Path:
	env_root = os.environ.get("ISM_AGENT_OS_ROOT", "").strip()
	if env_root:
		return Path(env_root).expanduser().resolve()
	return Path(__file__).resolve().parents[2]


AGENT_OS_ROOT = _resolve_agent_os_root()
if str(AGENT_OS_ROOT) not in sys.path:
	sys.path.insert(0, str(AGENT_OS_ROOT))

from tools.client import IsmAgentClient, IsmApiError
from tools.config import IsmConfig
from tools.sidecar_state import (
	bind_session,
	is_agent_created_action,
	issue_event_nonce,
	load_listener_state,
	resolve_session,
	resolve_sidecar_data_dir,
	save_listener_state,
	unbind_conversation,
)
from tools.technician_assignment import (
	load_technician_assignment_config,
	run_rebalance_analysis,
)

LOGGER = logging.getLogger("ism_frappe_listener")
_UUID_RE = re.compile(r"\b([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\b")


def _env_bool(name: str, default: bool = False) -> bool:
	raw = os.environ.get(name)
	if raw is None:
		return default
	return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
	raw = os.environ.get(name, "").strip()
	if not raw:
		return default
	try:
		return max(0.5, float(raw))
	except ValueError:
		return default


def _env_int(name: str, default: int) -> int:
	raw = os.environ.get(name, "").strip()
	if not raw:
		return default
	try:
		return int(raw)
	except ValueError:
		return default


@dataclass(frozen=True)
class ListenerConfig:
	"""Runtime settings for the ISM Frappe sidecar listener."""

	env_file: str | None
	poll_interval_sec: float
	rebalance_poll_interval_sec: float
	rebalance_lookahead_days: int
	morning_rebalance_hour: int
	dry_run: bool
	data_dir: Path
	agentapi_bin: str = "agentapi"

	@classmethod
	def from_env(
		cls,
		*,
		env_file: str | None = None,
		data_dir: str | Path | None = None,
		dry_run: bool | None = None,
	) -> ListenerConfig:
		resolved_env = (env_file or os.environ.get("ISM_ENV_FILE", "")).strip() or None
		if resolved_env is None:
			default_env = AGENT_OS_ROOT / ".env"
			if default_env.is_file():
				resolved_env = str(default_env)
		return cls(
			env_file=resolved_env,
			poll_interval_sec=_env_float("ISM_POLL_INTERVAL_SEC", 8.0),
			rebalance_poll_interval_sec=_env_float("ISM_REBALANCE_POLL_INTERVAL_SEC", 60.0),
			rebalance_lookahead_days=max(0, _env_int("ISM_REBALANCE_LOOKAHEAD_DAYS", 7)),
			morning_rebalance_hour=max(0, min(23, _env_int("ISM_MORNING_REBALANCE_HOUR", 7))),
			dry_run=_env_bool("ISM_DRY_RUN", False) if dry_run is None else bool(dry_run),
			data_dir=resolve_sidecar_data_dir(data_dir),
			agentapi_bin=os.environ.get("ISM_AGENTAPI_BIN", "agentapi").strip() or "agentapi",
		)


def _parse_frappe_datetime(val: Any) -> datetime | None:
	if not isinstance(val, str):
		return None
	cleaned = val.strip()
	if not cleaned:
		return None
	if cleaned.endswith("Z"):
		cleaned = cleaned[:-1] + "+00:00"
	try:
		return datetime.fromisoformat(cleaned)
	except ValueError:
		for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
			try:
				return datetime.strptime(cleaned, fmt)
			except ValueError:
				continue
	return None


def _is_snoozed(item: Mapping[str, Any], now: datetime) -> bool:
	snoozed_dt = _parse_frappe_datetime(item.get("snoozed_until"))
	if snoozed_dt is None:
		return False
	if snoozed_dt.tzinfo is not None and now.tzinfo is None:
		cmp_now = now.astimezone(snoozed_dt.tzinfo)
		return snoozed_dt > cmp_now
	if snoozed_dt.tzinfo is None and now.tzinfo is not None:
		return snoozed_dt > now.replace(tzinfo=None)
	return snoozed_dt > now


def compute_action_fingerprint(item: Mapping[str, Any]) -> str:
	"""Return a stable SHA-256 hash over semantic Shop Action Item fields."""
	payload = {
		"title": str(item.get("title") or ""),
		"priority": str(item.get("priority") or ""),
		"category": str(item.get("category") or ""),
		"details": str(item.get("details") or ""),
		"action_payload_json": item.get("action_payload_json") or "",
		"board_event": str(item.get("board_event") or ""),
		"reference_doctype": str(item.get("reference_doctype") or ""),
		"reference_name": str(item.get("reference_name") or ""),
	}
	encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
	return hashlib.sha256(encoded).hexdigest()


def compute_rebalance_fingerprint(iso_date: str, report: Mapping[str, Any]) -> str:
	"""Return a stable SHA-256 hash over actionable rebalance changes and leave-conflict alerts."""
	alerts = sorted(
		(
			{
				"alert_type": str(a.get("alert_type") or ""),
				"dedup_key": str(a.get("dedup_key") or ""),
				"schedule_entry": str(a.get("schedule_entry") or ""),
				"assigned_technician": str(a.get("assigned_technician") or ""),
				"conflict_dates": sorted(str(d) for d in (a.get("conflict_dates") or [])),
			}
			for a in (report.get("leave_conflict_alerts") or [])
			if isinstance(a, Mapping)
		),
		key=lambda row: (row["dedup_key"], row["schedule_entry"], row["alert_type"]),
	)
	changes = sorted(
		(
			{
				"schedule_entry": str(c.get("schedule_entry") or ""),
				"from_tech": str(c.get("from_tech") or ""),
				"to_tech": str(c.get("to_tech") or ""),
				"leave_conflict_resolved": bool(c.get("leave_conflict_resolved")),
			}
			for c in (report.get("changes") or [])
			if isinstance(c, Mapping)
		),
		key=lambda row: (row["schedule_entry"], row["from_tech"], row["to_tech"]),
	)
	payload = {"date": iso_date, "alerts": alerts, "changes": changes}
	encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
	return hashlib.sha256(encoded).hexdigest()


def _unwrap_items(resp: Any) -> list[dict[str, Any]]:
	if isinstance(resp, list):
		return [dict(row) for row in resp if isinstance(row, Mapping)]
	if not isinstance(resp, Mapping):
		return []
	data = resp.get("data")
	if isinstance(data, Mapping) and isinstance(data.get("items"), list):
		return [dict(row) for row in data["items"] if isinstance(row, Mapping)]
	if isinstance(resp.get("items"), list):
		return [dict(row) for row in resp["items"] if isinstance(row, Mapping)]
	if isinstance(data, list):
		return [dict(row) for row in data if isinstance(row, Mapping)]
	return []


def _unwrap_doc(resp: Any) -> dict[str, Any]:
	if not isinstance(resp, Mapping):
		return {}
	data = resp.get("data")
	if isinstance(data, Mapping):
		return dict(data)
	return dict(resp)


_SHELL_META_CHARS = frozenset("|&><")


def _unwrap_batch_wrapper(wrapper_path: Path) -> list[str] | None:
	"""Unwrap a simple Windows ``.bat``/``.cmd`` passthrough wrapper ending in ``%*``.

	Avoids routing multi-line prompts containing ``|``, ``>``, ``&`` through ``cmd.exe``.
	"""
	if wrapper_path.suffix.lower() not in (".bat", ".cmd") or not wrapper_path.is_file():
		return None
	try:
		lines = wrapper_path.read_text(encoding="utf-8", errors="replace").splitlines()
	except OSError:
		return None

	for raw_line in lines:
		line = raw_line.strip()
		if not line:
			continue
		lower = line.lower()
		if (
			lower.startswith("@echo")
			or lower.startswith("echo ")
			or lower == "echo"
			or lower.startswith("rem ")
			or lower == "rem"
			or line.startswith("::")
			or lower in ("setlocal", "endlocal")
		):
			continue
		if line.startswith("@"):
			line = line[1:].lstrip()
		if line.lower().startswith("call "):
			line = line[5:].lstrip()
		if not re.search(r"(?:^|\s)%\*$", line):
			continue
		cmd_part = re.sub(r"(?:^|\s)%\*$", "", line).strip()
		if not cmd_part or any(ch in cmd_part for ch in _SHELL_META_CHARS):
			return None
		try:
			raw_tokens = shlex.split(cmd_part, posix=False)
		except ValueError:
			return None
		if not raw_tokens:
			return None

		dp0 = str(wrapper_path.parent) + os.sep
		tokens: list[str] = []
		for idx, tok in enumerate(raw_tokens):
			if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
				tok = tok[1:-1]
			if idx == 0 and "%~dp0" in tok.lower():
				tok = re.sub(r"%~dp0", lambda _m: dp0, tok, flags=re.IGNORECASE)
			if "%" in tok:
				return None
			tokens.append(tok)
		return tokens
	return None


def resolve_agentapi_command(agentapi_bin: str = "agentapi") -> list[str]:
	"""Resolve ``agentapi`` command prefix safely without invoking ``cmd.exe`` on Windows."""
	configured = (agentapi_bin or "agentapi").strip() or "agentapi"

	# 1. Default "agentapi": prefer ANTIGRAVITY_AGENTAPI_EXE directly via CreateProcessW.
	if configured == "agentapi":
		env_exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip()
		if env_exe:
			unwrapped = _unwrap_batch_wrapper(Path(env_exe))
			if unwrapped:
				return unwrapped
			return [env_exe, "agentapi"]

	# 2. Explicit file path to a .bat/.cmd wrapper.
	configured_path = Path(configured)
	if configured_path.suffix.lower() in (".bat", ".cmd") and configured_path.is_file():
		unwrapped = _unwrap_batch_wrapper(configured_path)
		if unwrapped:
			return unwrapped
		return [str(configured_path)]

	# 3. Resolve on PATH via shutil.which (handles PATHEXT on Windows) and unwrap .bat/.cmd.
	resolved = shutil.which(configured)
	if resolved:
		resolved_path = Path(resolved)
		unwrapped = _unwrap_batch_wrapper(resolved_path)
		if unwrapped:
			return unwrapped
		return [resolved]

	# 4. Windows fallback to standard Antigravity user wrapper when not on PATH.
	if configured == "agentapi" and os.name == "nt":
		fallback_bat = Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi.bat"
		if fallback_bat.is_file():
			unwrapped = _unwrap_batch_wrapper(fallback_bat)
			if unwrapped:
				return unwrapped
			return [str(fallback_bat)]

	return [configured]


class AgentApiDispatcher:
	"""Dispatches sidecar prompts to Antigravity via first-party ``agentapi`` CLI."""

	def __init__(self, *, data_dir: Path, agentapi_bin: str = "agentapi") -> None:
		self.data_dir = data_dir
		self.agentapi_bin = agentapi_bin

	def _extract_conversation_id(
		self,
		stdout: str,
		stderr: str,
		*,
		events_dir: Path,
		since_ts: float,
		exclude_ids: Collection[str] = (),
	) -> str | None:
		excluded = {str(x).strip().lower() for x in exclude_ids if str(x).strip()}
		for raw in (stdout, stderr):
			text = (raw or "").strip()
			if not text:
				continue
			try:
				parsed = json.loads(text)
				if isinstance(parsed, dict):
					for k in ("conversationId", "conversation_id", "id"):
						val = str(parsed.get(k) or "").strip()
						if val and val.lower() not in excluded:
							return val
			except json.JSONDecodeError:
				pass
			for match in _UUID_RE.finditer(text):
				candidate = match.group(1)
				if candidate.lower() not in excluded:
					return candidate

		if events_dir.is_dir():
			candidates: list[tuple[float, Path]] = []
			for path in events_dir.glob("*.json"):
				try:
					mtime = path.stat().st_mtime
				except OSError:
					continue
				if mtime >= since_ts - 1.0:
					candidates.append((mtime, path))
			candidates.sort(key=lambda pair: pair[0], reverse=True)
			for _, path in candidates[:10]:
				try:
					content = path.read_text(encoding="utf-8")
					parsed = json.loads(content)
				except (OSError, json.JSONDecodeError):
					continue
				if isinstance(parsed, dict):
					for container in (parsed, parsed.get("payload"), parsed.get("conversationMetadata")):
						if isinstance(container, dict):
							for k in ("conversationId", "conversation_id", "id"):
								val = str(container.get(k) or "").strip()
								if val and val.lower() not in excluded:
									return val
				for match in _UUID_RE.finditer(content):
					candidate = match.group(1)
					if candidate.lower() not in excluded:
						return candidate
		return None

	def dispatch(
		self,
		prompt: str,
		*,
		conversation_id: str | None = None,
		alias_keys: Sequence[str] = (),
		exclude_ids: Sequence[str] = (),
		dry_run: bool = False,
	) -> tuple[bool, str | None]:
		if dry_run:
			LOGGER.info("[DRY-RUN] Target=%s\n%s", conversation_id or "NEW", prompt)
			return (True, conversation_id)

		cmd_prefix = resolve_agentapi_command(self.agentapi_bin)

		if conversation_id:
			try:
				proc = subprocess.run(
					[*cmd_prefix, "send-message", conversation_id, prompt],
					capture_output=True,
					text=True,
					encoding="utf-8",
					errors="replace",
					timeout=60,
					check=False,
				)
			except (OSError, subprocess.SubprocessError) as exc:
				LOGGER.error("agentapi send-message execution error for %s: %s", conversation_id, exc)
				return (False, None)
			if proc.returncode == 0:
				if alias_keys:
					bind_session(alias_keys, conversation_id, data_dir=self.data_dir)
				return (True, conversation_id)
			LOGGER.warning(
				"agentapi send-message failed for %s (rc=%s); unbinding and opening new conversation.",
				conversation_id,
				proc.returncode,
			)
			unbind_conversation(conversation_id, data_dir=self.data_dir)

		started_at = time.time()
		try:
			proc = subprocess.run(
				[*cmd_prefix, "new-conversation", prompt],
				capture_output=True,
				text=True,
				encoding="utf-8",
				errors="replace",
				timeout=60,
				check=False,
			)
		except (OSError, subprocess.SubprocessError) as exc:
			LOGGER.error("agentapi new-conversation execution error: %s", exc)
			return (False, None)
		if proc.returncode != 0:
			LOGGER.error(
				"agentapi new-conversation failed (rc=%s): %s",
				proc.returncode,
				(proc.stderr or proc.stdout or "").strip(),
			)
			return (False, None)

		all_excluded = list(exclude_ids)
		if conversation_id:
			all_excluded.append(conversation_id)
		new_conv_id = self._extract_conversation_id(
			proc.stdout or "",
			proc.stderr or "",
			events_dir=self.data_dir.parent / "events",
			since_ts=started_at,
			exclude_ids=all_excluded,
		)
		if new_conv_id and alias_keys:
			bind_session(alias_keys, new_conv_id, data_dir=self.data_dir)
		return (True, new_conv_id)


def _format_action_bundle_prompt(
	event_id: str,
	items: Sequence[Mapping[str, Any]],
) -> str:
	lines = [
		f"[ISM-SIDECAR-EVENT id={event_id} kind=action_items count={len(items)}]",
		"New or updated ISM Shop Action Item(s) require triage:",
	]
	ro_ids: list[str] = []
	for item in items:
		act_id = str(item.get("name") or "")
		title = str(item.get("title") or "")
		priority = str(item.get("priority") or "")
		category = str(item.get("category") or "")
		source = str(item.get("source") or "")
		ref_dt = str(item.get("reference_doctype") or "")
		ref_name = str(item.get("reference_name") or "")
		dedup_key = str(item.get("dedup_key") or "")
		details = str(item.get("details") or "").strip().replace("\r\n", "\n")
		if len(details) > 400:
			details = details[:397] + "..."
		ref_label = f"{ref_dt}:{ref_name}" if ref_dt and ref_name else (ref_name or "None")
		if ref_dt == "Repair Order" and ref_name and ref_name not in ro_ids:
			ro_ids.append(ref_name)
		lines.append(
			f"- {act_id} [{priority} | {category} | source={source}] {title} "
			f"(ref={ref_label}, dedup_key={dedup_key or 'none'})"
		)
		if details:
			lines.append(f"  details: {details}")

	act_args = " ".join(str(it.get("name") or "") for it in items if it.get("name"))
	lines.append("")
	lines.append(
		f"Next steps: inspect context via `python -m tools.cli --json action-cards --action-item {act_args}`"
		+ (f" (or `--repair-order {ro_ids[0]}`)" if ro_ids else "")
		+ "."
	)
	lines.append(
		"Execution tier: internal capacity & draft ops (`book`, `reschedule`, `apply-rebalance`, "
		"`job-status --action hold|park`, `quote`, `amend-quote`, `add-supplement`, `add-deferred`, "
		"`board-post`, `resolve-action`, `sync-action`, `create-action`) may auto-execute; "
		"customer-facing/financial/inventory writes (`send-approval`, `procure`, `checkout`, `deposit`, "
		"`adjust-stock`, `move-stock`, `job-status --action start|complete`) remain strictly gated behind "
		"`--dry-run` + `### ISM Pre-Dispatch Summary` and human confirmation."
	)
	return "\n".join(lines)


def _format_rebalance_prompt(
	event_id: str,
	iso_date: str,
	report: Mapping[str, Any],
	cfg_threshold: float,
) -> str:
	alerts = report.get("leave_conflict_alerts") or []
	changes = report.get("changes") or []
	resolved_leaves = sum(1 for c in changes if isinstance(c, Mapping) and c.get("leave_conflict_resolved"))
	before_spread = float(report.get("before_spread_pct") or 0.0)
	after_spread = float(report.get("after_spread_pct") or 0.0)
	context_notes = report.get("context_notes") or []

	lines = [
		f"[ISM-SIDECAR-EVENT id={event_id} kind=rebalance date={iso_date}]",
		f"Off-server rebalance / leave-conflict trigger for {iso_date}:",
		(
			f"- Spread: before={before_spread:.1f}% -> after={after_spread:.1f}% "
			f"(threshold={cfg_threshold:.1f}%)"
		),
		f"- Proposed technician changes: {len(changes)} (leave conflicts resolved={resolved_leaves})",
		f"- Locked/unresolvable leave_conflict_alerts: {len(alerts)}",
	]
	if context_notes:
		lines.append(f"- Context notes (Waiting on Parts / holds): {len(context_notes)}")
	for alert in alerts[:5]:
		if isinstance(alert, Mapping):
			lines.append(f"  * ALERT [{alert.get('dedup_key')}]: {alert.get('message')}")
	for ch in changes[:8]:
		if isinstance(ch, Mapping):
			lines.append(
				f"  * MOVE {ch.get('schedule_entry')}: {ch.get('from_tech')} -> {ch.get('to_tech')} "
				f"({ch.get('reason')})"
			)
	lines.append("")
	lines.append(
		f"Next steps: run `python -m tools.cli --json rebalance-day --date {iso_date} "
		"--output rebalance_payload.json`, inspect `context_notes` (`Waiting on Parts` / "
		"`manual_parts_hold`), auto-apply valid reassignments via `python -m tools.cli --json "
		"apply-rebalance --payload-json @rebalance_payload.json`, and log any locked/unresolvable "
		"`leave_conflict_alerts` with `create-action --dedup-key <alert.dedup_key> --source Agent "
		'--category "Shop Floor Discrepancy"`.'
	)
	return "\n".join(lines)


class IsmFrappeListener:
	"""Dual-loop zero-idle-token poller for Shop Action Items and Rebalance signals."""

	def __init__(
		self,
		config: ListenerConfig,
		client: Any,
		dispatcher: AgentApiDispatcher | Any,
	) -> None:
		self.config = config
		self.client = client
		self.dispatcher = dispatcher

	def resolve_item_session(self, item: Mapping[str, Any]) -> tuple[str, list[str], str | None]:
		"""Resolve job-lifecycle alias keys and existing conversation_id for an action item."""
		ref_dt = str(item.get("reference_doctype") or "").strip()
		ref_name = str(item.get("reference_name") or "").strip()
		data_dir = self.config.data_dir

		if ref_dt == "Schedule Entry" and ref_name:
			keys = [f"SE:{ref_name}"]
			conv_id = resolve_session(keys, data_dir=data_dir)
			ro_name = ""
			if conv_id is None:
				try:
					doc = _unwrap_doc(self.client.get_document("Schedule Entry", ref_name))
				except (IsmApiError, OSError, ValueError, TypeError):
					doc = {}
				ro_name = str(doc.get("repair_order") or "").strip()
				if ro_name:
					keys.append(f"RO:{ro_name}")
					conv_id = resolve_session(keys, data_dir=data_dir)
			group_key = f"RO:{ro_name}" if ro_name else f"SE:{ref_name}"
			return (group_key, list(dict.fromkeys(keys)), conv_id)

		if ref_dt == "Repair Order" and ref_name:
			keys = [f"RO:{ref_name}"]
			conv_id = resolve_session(keys, data_dir=data_dir)
			if conv_id is None:
				try:
					doc = _unwrap_doc(self.client.get_document("Repair Order", ref_name))
				except (IsmApiError, OSError, ValueError, TypeError):
					doc = {}
				origin_se = str(doc.get("origin_schedule_entry") or "").strip()
				if origin_se:
					keys.append(f"SE:{origin_se}")
				se_rows = doc.get("schedule_entries")
				if isinstance(se_rows, list):
					for row in se_rows:
						if isinstance(row, Mapping):
							se_val = str(row.get("schedule_entry") or "").strip()
							if se_val:
								keys.append(f"SE:{se_val}")
				keys = list(dict.fromkeys(keys))
				conv_id = resolve_session(keys, data_dir=data_dir)
			return (f"RO:{ref_name}", keys, conv_id)

		act_key = f"ACT:{item.get('name') or ''}"
		return (act_key, [act_key], None)

	def poll_action_items(self, now: datetime | None = None, *, seed_only: bool = False) -> dict[str, Any]:
		"""Poll open Shop Action Items once and dispatch new/changed bundles."""
		current_now = now or datetime.now()
		resp = self.client.list_shop_action_items(status="Open", limit=100)
		all_open = _unwrap_items(resp)

		open_names = {str(it.get("name") or "").strip() for it in all_open if it.get("name")}
		eligible: list[tuple[dict[str, Any], str]] = []
		snoozed_names: set[str] = set()
		for item in all_open:
			name = str(item.get("name") or "").strip()
			if not name:
				continue
			if str(item.get("source") or "").strip() == "Rule Snooze":
				continue
			if _is_snoozed(item, current_now):
				snoozed_names.add(name)
				continue
			if is_agent_created_action(name, data_dir=self.config.data_dir):
				continue
			eligible.append((item, compute_action_fingerprint(item)))

		state = load_listener_state(data_dir=self.config.data_dir)
		if seed_only or not state.get("initialized"):
			state["action_fingerprints"] = {str(item["name"]): fp for item, fp in eligible}
			state["initialized"] = True
			save_listener_state(state, data_dir=self.config.data_dir)
			return {"seeded": len(eligible), "dispatched": 0}

		fps: dict[str, str] = dict(state.get("action_fingerprints") or {})
		pruned_any = False
		for existing_name in list(fps.keys()):
			if existing_name not in open_names and existing_name not in snoozed_names:
				fps.pop(existing_name, None)
				pruned_any = True

		pending: list[tuple[dict[str, Any], str]] = [
			(item, fp) for item, fp in eligible if fps.get(str(item["name"])) != fp
		]
		if not pending:
			if pruned_any:
				state["action_fingerprints"] = fps
				save_listener_state(state, data_dir=self.config.data_dir)
			return {"seeded": 0, "dispatched": 0}

		# Group pending cards sharing either a mapped conversation_id or a canonical group_key.
		bundles: dict[str, dict[str, Any]] = {}
		for item, fp in pending:
			group_key, alias_keys, conv_id = self.resolve_item_session(item)
			bucket_id = f"CONV:{conv_id}" if conv_id else f"KEY:{group_key}"
			if bucket_id not in bundles:
				bundles[bucket_id] = {
					"target_key": group_key,
					"alias_keys": [],
					"conv_id": conv_id,
					"items": [],
					"fps": [],
				}
			bundle = bundles[bucket_id]
			for ak in alias_keys:
				if ak not in bundle["alias_keys"]:
					bundle["alias_keys"].append(ak)
			bundle["items"].append(item)
			bundle["fps"].append((str(item["name"]), fp))

		dispatched = 0
		for bundle in bundles.values():
			event_id = issue_event_nonce(
				"action_items",
				bundle["target_key"],
				data_dir=self.config.data_dir,
			)
			prompt = _format_action_bundle_prompt(event_id, bundle["items"])
			ok, _ = self.dispatcher.dispatch(
				prompt,
				conversation_id=bundle["conv_id"],
				alias_keys=bundle["alias_keys"],
				exclude_ids=(event_id,),
				dry_run=self.config.dry_run,
			)
			if ok:
				for act_name, fp in bundle["fps"]:
					fps[act_name] = fp
				dispatched += 1

		state["action_fingerprints"] = fps
		save_listener_state(state, data_dir=self.config.data_dir)
		return {"seeded": 0, "dispatched": dispatched}

	def poll_rebalance_signals(
		self,
		now: datetime | None = None,
		*,
		seed_only: bool = False,
	) -> dict[str, Any]:
		"""Run off-server leave-conflict & skew analysis and wake Antigravity only when actionable."""
		current_now = now or datetime.now()
		cfg = load_technician_assignment_config()
		state = load_listener_state(data_dir=self.config.data_dir)
		rebal_fps: dict[str, str] = dict(state.get("rebalance_fingerprints") or {})
		seeding = seed_only or not state.get("rebalance_initialized")

		today = current_now.date()
		today_iso = today.isoformat()
		is_morning_run = (
			current_now.hour >= self.config.morning_rebalance_hour
			and state.get("last_morning_rebalance_date") != today_iso
		)

		state_dirty = seeding
		dispatched = 0
		seeded = 0
		checked_dates = 0

		for offset in range(self.config.rebalance_lookahead_days + 1):
			iso_date = (today + timedelta(days=offset)).isoformat()
			dataset = self.client.get_rebalance_inputs(
				target_date=iso_date,
				fairness_window_days=cfg.fairness_window_days,
			)
			report = run_rebalance_analysis(dataset, config=cfg)
			checked_dates += 1

			changes = report.get("changes") or []
			leave_alerts = report.get("leave_conflict_alerts") or []
			has_leave_conflict = bool(leave_alerts) or any(
				isinstance(c, Mapping) and bool(c.get("leave_conflict_resolved")) for c in changes
			)
			exceeds_skew = bool(report.get("exceeds_skew_threshold"))
			check_skew = (offset <= 1) or (offset == 0 and is_morning_run)
			has_skew_wake = check_skew and exceeds_skew and bool(changes)

			if not has_leave_conflict and not has_skew_wake:
				if iso_date in rebal_fps:
					rebal_fps.pop(iso_date, None)
					state_dirty = True
				continue

			fp = compute_rebalance_fingerprint(iso_date, report)
			if seeding:
				rebal_fps[iso_date] = fp
				seeded += 1
				state_dirty = True
				continue
			if rebal_fps.get(iso_date) == fp:
				continue

			rebal_key = f"REBALANCE:{iso_date}"
			conv_id = resolve_session([rebal_key], data_dir=self.config.data_dir)
			event_id = issue_event_nonce("rebalance", rebal_key, data_dir=self.config.data_dir)
			prompt = _format_rebalance_prompt(
				event_id,
				iso_date,
				report,
				cfg.auto_rebalance_skew_threshold_pct,
			)
			ok, _ = self.dispatcher.dispatch(
				prompt,
				conversation_id=conv_id,
				alias_keys=[rebal_key],
				exclude_ids=(event_id,),
				dry_run=self.config.dry_run,
			)
			if ok:
				rebal_fps[iso_date] = fp
				state_dirty = True
				dispatched += 1

		if seeding:
			state["rebalance_initialized"] = True
			state_dirty = True

		if is_morning_run:
			state["last_morning_rebalance_date"] = today_iso
			state_dirty = True

		if state_dirty:
			state["rebalance_fingerprints"] = rebal_fps
			save_listener_state(state, data_dir=self.config.data_dir)

		return {"checked_dates": checked_dates, "seeded": seeded, "dispatched": dispatched}


def _build_arg_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(description="ISM Frappe Action & Rebalance Listener Sidecar")
	parser.add_argument("--once", action="store_true", help="Run one poll cycle and exit")
	parser.add_argument(
		"--seed-only",
		action="store_true",
		help="Seed baseline fingerprints for existing action items and rebalance states without dispatching any conversations",
	)
	parser.add_argument("--dry-run", action="store_true", help="Log prompts without calling agentapi")
	parser.add_argument("--env-file", default=None, help="Path to ism-agent-os .env file")
	parser.add_argument("--data-dir", default=None, help="Override sidecar data directory")
	parser.add_argument("--skip-actions", action="store_true", help="Skip Shop Action Item polling")
	parser.add_argument("--skip-rebalance", action="store_true", help="Skip rebalance/leave polling")
	return parser


def main(argv: Sequence[str] | None = None) -> int:
	logging.basicConfig(
		level=logging.INFO,
		format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
	)
	args = _build_arg_parser().parse_args(list(argv) if argv is not None else None)
	cfg = ListenerConfig.from_env(
		env_file=args.env_file,
		data_dir=args.data_dir,
		dry_run=True if args.dry_run else None,
	)
	ism_cfg = IsmConfig.from_env(env_path=cfg.env_file)
	cfg_errors = ism_cfg.validate()
	if cfg_errors:
		LOGGER.error("Invalid IsmConfig: %s", "; ".join(cfg_errors))
		return 1

	stop_requested = False

	def _handle_stop(_signum: int, _frame: Any) -> None:
		nonlocal stop_requested
		stop_requested = True

	signal.signal(signal.SIGINT, _handle_stop)
	if hasattr(signal, "SIGTERM"):
		signal.signal(signal.SIGTERM, _handle_stop)

	dispatcher = AgentApiDispatcher(data_dir=cfg.data_dir, agentapi_bin=cfg.agentapi_bin)
	with IsmAgentClient(ism_cfg) as client:
		listener = IsmFrappeListener(cfg, client, dispatcher)
		if args.once or args.seed_only:
			if not args.skip_actions:
				res_a = listener.poll_action_items(seed_only=args.seed_only)
				LOGGER.info("Action poll result: %s", res_a)
			if not args.skip_rebalance:
				res_r = listener.poll_rebalance_signals(seed_only=args.seed_only)
				LOGGER.info("Rebalance poll result: %s", res_r)
			return 0

		next_action_at = 0.0
		next_rebalance_at = 0.0
		while not stop_requested:
			mono = time.monotonic()
			if not args.skip_actions and mono >= next_action_at:
				try:
					res_a = listener.poll_action_items()
					if res_a.get("dispatched") or res_a.get("seeded"):
						LOGGER.info("Action poll: %s", res_a)
				except (IsmApiError, OSError, ValueError) as exc:
					LOGGER.warning("Action poll failed: %s", exc)
				next_action_at = time.monotonic() + cfg.poll_interval_sec

			mono = time.monotonic()
			if not args.skip_rebalance and mono >= next_rebalance_at:
				try:
					res_r = listener.poll_rebalance_signals()
					if res_r.get("dispatched"):
						LOGGER.info("Rebalance poll: %s", res_r)
				except (IsmApiError, OSError, ValueError) as exc:
					LOGGER.warning("Rebalance poll failed: %s", exc)
				next_rebalance_at = time.monotonic() + cfg.rebalance_poll_interval_sec

			time.sleep(min(1.0, cfg.poll_interval_sec))

	return 0


if __name__ == "__main__":
	sys.exit(main())
