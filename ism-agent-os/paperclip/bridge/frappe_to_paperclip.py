#!/usr/bin/env python3
"""Standalone localhost Frappe <-> Paperclip unified signal bridge & human-intake ingress daemon."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import re
import signal
import sys
import threading
import time
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PAPERCLIP_DIR = Path(__file__).resolve().parents[1]
AGENT_OS_ROOT = PAPERCLIP_DIR.parent
if str(AGENT_OS_ROOT) not in sys.path:
	sys.path.insert(0, str(AGENT_OS_ROOT))

from tools.client import IsmAgentClient, IsmApiError
from tools.config import IsmConfig
from tools.event_poller import (
	bind_ticket,
	compute_rebalance_fingerprint,
	compute_signal_fingerprint,
	is_action_snoozed,
	is_agent_created_action,
	load_poller_state,
	prune_media_cache,
	resolve_bridge_data_dir,
	resolve_ticket,
	save_poller_state,
	unbind_ticket,
)
from tools.technician_assignment import (
	load_technician_assignment_config,
	run_rebalance_analysis,
)

from paperclip.bridge.paperclip_client import (
	PaperclipApiError,
	PaperclipClient,
	PaperclipConfig,
)
from paperclip.scripts.provision_paperclip import load_paperclip_env

LOGGER = logging.getLogger("ism_paperclip_bridge")

_OPEN_PAPERCLIP_STATUSES = frozenset({"todo", "in_progress", "in_review", "blocked", "backlog"})
_PRIORITY_RANK = {"urgent": 0, "high": 1, "medium": 2, "low": 3}
_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _env_float(env: Mapping[str, str], name: str, default: float) -> float:
	raw = str(env.get(name) or "").strip()
	if not raw:
		return default
	try:
		return max(0.5, float(raw))
	except ValueError:
		return default


def _env_int(env: Mapping[str, str], name: str, default: int) -> int:
	raw = str(env.get(name) or "").strip()
	if not raw:
		return default
	try:
		return int(raw)
	except ValueError:
		return default


def _safe_path_segment(value: Any, fallback: str = "item") -> str:
	cleaned = _SAFE_SEGMENT_RE.sub("_", str(value or "").strip()).strip("._")
	return (cleaned or fallback)[:96]


def _unwrap_doc(resp: Any) -> dict[str, Any]:
	if isinstance(resp, dict):
		data = resp.get("data")
		if isinstance(data, dict):
			return data
		return resp
	return {}


def _unwrap_signals_payload(resp: Any) -> tuple[list[dict[str, Any]], list[str], bool]:
	"""Extract ``(signals, closed_parent_keys, truncated)`` from an ``ism.api.agent.get_open_signals`` response."""
	if not isinstance(resp, Mapping):
		raise IsmApiError("Invalid get_open_signals response: expected JSON object.")
	if resp.get("success") is False:
		detail = resp.get("error") or resp.get("message") or "unknown error"
		raise IsmApiError(f"get_open_signals returned success=False: {detail}")

	payload: Any = resp
	if isinstance(resp.get("data"), Mapping):
		payload = resp["data"]
	elif isinstance(resp.get("message"), Mapping):
		msg = resp["message"]
		if msg.get("success") is False:
			detail = msg.get("error") or msg.get("message") or "unknown error"
			raise IsmApiError(f"get_open_signals returned success=False: {detail}")
		payload = msg.get("data") if isinstance(msg.get("data"), Mapping) else msg

	if not isinstance(payload, Mapping):
		raise IsmApiError("Invalid get_open_signals payload: expected JSON object.")
	if payload.get("success") is False:
		detail = payload.get("error") or payload.get("message") or "unknown error"
		raise IsmApiError(f"get_open_signals returned success=False: {detail}")

	raw_signals = payload.get("signals")
	if not isinstance(raw_signals, list):
		raise IsmApiError("Invalid get_open_signals payload: missing or non-list 'signals'.")

	signals = [dict(s) for s in raw_signals if isinstance(s, Mapping)]
	raw_closed = payload.get("closed_parent_keys")
	closed_keys = (
		list(dict.fromkeys(str(k).strip() for k in raw_closed if str(k or "").strip()))
		if isinstance(raw_closed, list)
		else []
	)
	truncated = bool(payload.get("truncated"))
	return (signals, closed_keys, truncated)


def _map_priority(frappe_priority: Any) -> str:
	val = str(frappe_priority or "").strip().lower()
	if val in ("critical", "urgent"):
		return "urgent"
	if val == "high":
		return "high"
	if val == "low":
		return "low"
	return "medium"


def _is_missing_method_error(exc: IsmApiError) -> bool:
	if getattr(exc, "status_code", 0) == 404:
		return True
	msg = f"{exc} {getattr(exc, 'details', '') or ''}".lower()
	return any(
		token in msg
		for token in ("has no attribute", "not whitelisted", "method not found", "does not exist")
	)


@dataclass(frozen=True)
class BridgeConfig:
	env_file: str | None
	frappe_url: str
	paperclip_url: str
	paperclip_company_id: str
	paperclip_api_token: str
	bridge_host: str
	bridge_port: int
	webhook_secret: str
	poll_interval_sec: float
	rebalance_poll_interval_sec: float
	rebalance_lookahead_days: int
	morning_rebalance_hour: int
	dry_run: bool
	data_dir: Path
	media_ttl_days: int = 7

	@classmethod
	def from_env(
		cls,
		*,
		env_file: str | Path | None = None,
		data_dir: str | Path | None = None,
		dry_run: bool = False,
	) -> BridgeConfig:
		env = load_paperclip_env(env_file)
		resolved_data = resolve_bridge_data_dir(data_dir)
		routing_path = resolved_data / "routing_map.json"
		company_id = str(env.get("PAPERCLIP_COMPANY_ID") or "").strip()
		if not company_id and routing_path.is_file():
			try:
				rm = json.loads(routing_path.read_text(encoding="utf-8"))
				company_id = str(rm.get("company_id") or "").strip()
			except (OSError, json.JSONDecodeError):
				pass

		return cls(
			env_file=str(Path(env_file).expanduser().resolve()) if env_file else None,
			frappe_url=str(env.get("FRAPPE_URL") or "http://localhost:8000").strip(),
			paperclip_url=str(env.get("PAPERCLIP_URL") or "http://localhost:3100").strip(),
			paperclip_company_id=company_id,
			paperclip_api_token=str(env.get("PAPERCLIP_API_TOKEN") or "").strip(),
			bridge_host=str(env.get("ISM_BRIDGE_HOST") or "127.0.0.1").strip() or "127.0.0.1",
			bridge_port=_env_int(env, "ISM_BRIDGE_PORT", 3190),
			webhook_secret=str(env.get("ISM_BRIDGE_WEBHOOK_SECRET") or "").strip(),
			poll_interval_sec=_env_float(env, "ISM_POLL_INTERVAL_SEC", 5.0),
			rebalance_poll_interval_sec=_env_float(env, "ISM_REBALANCE_POLL_INTERVAL_SEC", 60.0),
			rebalance_lookahead_days=max(0, _env_int(env, "ISM_REBALANCE_LOOKAHEAD_DAYS", 7)),
			morning_rebalance_hour=max(0, min(23, _env_int(env, "ISM_MORNING_REBALANCE_HOUR", 7))),
			dry_run=bool(dry_run),
			data_dir=resolved_data,
			media_ttl_days=max(1, _env_int(env, "ISM_MEDIA_CACHE_TTL_DAYS", 7)),
		)


class FrappePaperclipBridge:
	"""Polls unified ism-frappe signals and reconciles Paperclip Car Cases + child sub-issues."""

	def __init__(
		self,
		config: BridgeConfig,
		frappe_client: Any,
		paperclip_client: Any,
		routing_map: Mapping[str, Any] | None = None,
	) -> None:
		self.config = config
		self.frappe = frappe_client
		self.paperclip = paperclip_client
		self._routing_map = dict(routing_map) if routing_map is not None else self._load_routing_map()
		self._lock = threading.Lock()
		self.last_action_poll_at: str | None = None
		self.last_rebalance_poll_at: str | None = None

	def _load_routing_map(self) -> dict[str, Any]:
		path = self.config.data_dir / "routing_map.json"
		if path.is_file():
			try:
				data = json.loads(path.read_text(encoding="utf-8"))
				if isinstance(data, dict):
					return data
			except (OSError, json.JSONDecodeError):
				pass
		return {"company_id": self.config.paperclip_company_id, "roles": {}}

	@property
	def company_id(self) -> str:
		return str(self.config.paperclip_company_id or self._routing_map.get("company_id") or "").strip()

	def select_agent_for_role(self, role: str, state: dict[str, Any]) -> str | None:
		roles = self._routing_map.get("roles") or {}
		candidates = [str(a).strip() for a in (roles.get(role) or []) if str(a).strip()]
		if not candidates:
			return None
		if len(candidates) == 1:
			return candidates[0]
		cursors = state.setdefault("pool_cursor", {})
		idx = int(cursors.get(role) or 0) % len(candidates)
		cursors[role] = (idx + 1) % len(candidates)
		return candidates[idx]

	def _get_issue_status_safe(self, issue_id: str) -> str | None:
		if not issue_id or not hasattr(self.paperclip, "get_issue"):
			return None
		try:
			issue = self.paperclip.get_issue(issue_id)
		except PaperclipApiError as exc:
			if exc.status_code == 404:
				return "deleted"
			LOGGER.warning("Failed to inspect Paperclip issue %s: %s", issue_id, exc)
			return None
		except (OSError, ValueError, TypeError) as exc:
			LOGGER.warning("Failed to inspect Paperclip issue %s: %s", issue_id, exc)
			return None
		if not isinstance(issue, Mapping):
			return None
		status = str(issue.get("status") or "").strip().lower()
		return status or None

	def _resolve_frappe_action_safe(self, action_item: str, resolution_notes: str) -> bool:
		clean = str(action_item or "").strip()
		if not clean or self.config.dry_run or not hasattr(self.frappe, "resolve_shop_action_item"):
			return False
		try:
			self.frappe.resolve_shop_action_item(clean, resolution_notes=resolution_notes)
			return True
		except (IsmApiError, OSError, ValueError, TypeError) as exc:
			LOGGER.warning("Failed to resolve Frappe outbox item %s: %s", clean, exc)
			return False

	def _dismiss_frappe_action_safe(self, action_item: str, reason: str) -> bool:
		clean = str(action_item or "").strip()
		if not clean or self.config.dry_run:
			return False
		if hasattr(self.frappe, "dismiss_shop_action_item"):
			try:
				self.frappe.dismiss_shop_action_item(clean, reason=reason)
				return True
			except IsmApiError as exc:
				if not _is_missing_method_error(exc):
					LOGGER.warning("Failed to dismiss Frappe outbox item %s: %s", clean, exc)
					return False
			except (OSError, ValueError, TypeError) as exc:
				LOGGER.warning("Failed to dismiss Frappe outbox item %s: %s", clean, exc)
				return False
		return self._resolve_frappe_action_safe(clean, resolution_notes=reason)

	def _build_media_url(self, event_name: str, file_ref: str) -> str:
		if hasattr(self.frappe, "build_board_media_url"):
			return str(self.frappe.build_board_media_url(event_name, file_ref))
		qs = urllib.parse.urlencode({"event_name": str(event_name), "file_ref": str(file_ref)})
		return f"{self.config.frappe_url.rstrip('/')}/api/method/ism.api.board.get_media?{qs}"

	def _download_signal_media(self, sig: Mapping[str, Any]) -> list[dict[str, str]]:
		raw_refs = sig.get("media_refs") or []
		if not isinstance(raw_refs, Sequence) or isinstance(raw_refs, (str, bytes)):
			return []
		default_event = str(sig.get("board_event") or "").strip()
		ref_name = str(sig.get("reference_name") or sig.get("parent_key") or "general").strip()
		safe_ro = _safe_path_segment(ref_name.split(":", 1)[-1], fallback="general")
		safe_ev = _safe_path_segment(default_event or str(sig.get("signal_key") or "event"), fallback="event")
		dest_dir = self.config.data_dir / "media" / safe_ro / safe_ev

		downloaded: list[dict[str, str]] = []
		for item in raw_refs:
			if isinstance(item, Mapping):
				file_ref = str(
					item.get("file_ref") or item.get("file_url") or item.get("url") or item.get("name") or ""
				).strip()
				event_name = str(item.get("event_name") or default_event).strip()
				filename = str(item.get("filename") or item.get("file_name") or "").strip() or None
				content_type = str(item.get("content_type") or item.get("mime_type") or "").strip() or None
			elif isinstance(item, str):
				file_ref = item.strip()
				event_name = default_event
				filename = None
				content_type = None
			else:
				continue
			if not file_ref or not event_name:
				continue

			media_url = self._build_media_url(event_name, file_ref)
			record: dict[str, str] = {
				"event_name": event_name,
				"file_ref": file_ref,
				"url": media_url,
				"content_type": content_type or "",
			}
			if self.config.dry_run:
				record["local_path"] = str(dest_dir / _safe_path_segment(filename or Path(file_ref).name, "media"))
				downloaded.append(record)
				continue

			if hasattr(self.frappe, "download_board_media"):
				try:
					local_path = self.frappe.download_board_media(
						event_name,
						file_ref,
						dest_dir=dest_dir,
						filename=filename,
						content_type=content_type,
					)
					record["local_path"] = str(local_path)
				except (IsmApiError, OSError, ValueError, TypeError) as exc:
					LOGGER.warning("Failed to download board media (%s / %s): %s", event_name, file_ref, exc)
					record["error"] = str(exc)
			downloaded.append(record)
		return downloaded

	def _ensure_parent_car_case(
		self,
		parent_key: str,
		alias_keys: Sequence[str],
		sig: Mapping[str, Any],
		state: dict[str, Any],
	) -> tuple[str | None, str]:
		"""Ensure ONE Paperclip Car Case parent issue exists for ``parent_key`` (never wakes car-worker)."""
		all_keys = list(dict.fromkeys([parent_key, *(str(k).strip() for k in alias_keys if str(k or "").strip())]))
		issue_id, assignee = resolve_ticket(all_keys, data_dir=self.config.data_dir)
		if issue_id:
			if not self.config.dry_run and self._get_issue_status_safe(issue_id) == "deleted":
				unbind_ticket(all_keys, data_dir=self.config.data_dir)
			else:
				bind_ticket(all_keys, issue_id, assignee_agent_id=assignee, data_dir=self.config.data_dir)
				closed_parents = state.get("closed_parents")
				if isinstance(closed_parents, dict):
					closed_parents.pop(parent_key, None)
				return (issue_id, assignee)

		car_assignee = self.select_agent_for_role("car-worker", state) or ""
		if self.config.dry_run:
			return (f"dry-run:{parent_key}", car_assignee)
		if not self.company_id:
			LOGGER.error("Missing PAPERCLIP_COMPANY_ID / routing_map.json; run provision_paperclip.py --apply first.")
			return (None, "")

		meta = sig.get("metadata") if isinstance(sig.get("metadata"), Mapping) else {}
		vehicle_label = str(meta.get("vehicle_display") or meta.get("vehicle") or "").strip()
		customer_label = str(meta.get("customer") or "").strip()
		suffix = " — ".join(part for part in (vehicle_label, customer_label) if part)
		title = f"[{parent_key}] {suffix}" if suffix else f"[{parent_key}] Car Case"
		prefix_label = parent_key.split(":", 1)[0].lower()
		description = "\n".join(
			[
				f"### Car Case (`{parent_key}`)",
				f"- **Alias Keys:** {', '.join(f'`{k}`' for k in all_keys)}",
				f"- **Reference:** `{sig.get('reference_doctype') or ''}` `{sig.get('reference_name') or ''}`",
				"",
				(
					"Active action tasks for this vehicle visit are tracked as child sub-issues under this Car Case. "
					"Quiet operational updates (portal PIN/phone-key, successful Square payments) are appended here as comments."
				),
			]
		)
		payload: dict[str, Any] = {
			"title": title,
			"description": description,
			"priority": "medium",
			"status": "in_progress",
			"labels": list(dict.fromkeys(["car-case", "car-worker", prefix_label])),
			"metadata": {
				"ism_target_key": parent_key,
				"ism_role": "car-worker",
				"ism_issue_kind": "car_case",
				"ism_alias_keys": all_keys,
			},
		}
		if car_assignee:
			payload["assigneeAgentId"] = car_assignee

		try:
			created = self.paperclip.create_issue(self.company_id, payload)
		except PaperclipApiError as exc:
			LOGGER.error("Failed to create parent Car Case for %s: %s", parent_key, exc)
			return (None, "")

		created_id = str(created.get("id") or "").strip()
		if not created_id:
			return (None, "")

		bind_ticket(all_keys, created_id, assignee_agent_id=car_assignee, data_dir=self.config.data_dir)
		closed_parents = state.get("closed_parents")
		if isinstance(closed_parents, dict):
			closed_parents.pop(parent_key, None)
		return (created_id, car_assignee)

	def _format_parent_comment(self, sig: Mapping[str, Any]) -> str:
		title = str(sig.get("title") or sig.get("signal_kind") or "Shop Update").strip()
		details = str(sig.get("details") or "").strip()
		lines = [f"**{title}** (`{sig.get('signal_kind') or 'info'}`)"]
		if details:
			lines.append(details)
		act_item = str(sig.get("action_item") or "").strip()
		if act_item:
			lines.append(f"_Frappe outbox `{act_item}` logged quietly (no agent wakeup)._")
		return "\n\n".join(lines)

	def _format_task_body(self, sig: Mapping[str, Any], media_items: Sequence[Mapping[str, str]]) -> str:
		sig_key = str(sig.get("signal_key") or "").strip()
		sig_kind = str(sig.get("signal_kind") or "").strip()
		origin = str(sig.get("origin") or "derived").strip()
		owner_role = str(sig.get("owner_role") or "").strip()
		ref_dt = str(sig.get("reference_doctype") or "").strip()
		ref_name = str(sig.get("reference_name") or "").strip()
		act_item = str(sig.get("action_item") or "").strip()
		board_event = str(sig.get("board_event") or "").strip()
		details = str(sig.get("details") or "").strip()

		lines = [
			f"### Frappe Signal `{sig_key}` (`{sig_kind}` / `{origin}`)",
			f"- **Owner Role:** `{owner_role}`",
			f"- **Priority:** `{sig.get('priority') or 'Medium'}` | **Category:** `{sig.get('category') or 'General'}`",
		]
		if ref_dt or ref_name:
			lines.append(f"- **Reference:** `{ref_dt}` `{ref_name}`")
		if act_item:
			lines.append(f"- **Outbox Action Item:** `{act_item}`")
		if board_event:
			lines.append(f"- **Board Event:** `{board_event}`")
		if details:
			lines.extend(["", details])

		if media_items:
			lines.extend(["", "#### Downloaded Tech Media (Inspect Natively via `read_file`)"])
			for idx, m in enumerate(media_items, start=1):
				local_path = m.get("local_path") or ""
				media_url = m.get("url") or ""
				ctype = m.get("content_type") or ""
				label = f"Attachment {idx}" + (f" (`{ctype}`)" if ctype else "")
				if local_path:
					lines.append(f"- {label}: `{local_path}`")
				elif m.get("error"):
					lines.append(f"- {label}: _download failed ({m['error']})_")
				if media_url:
					lines.append(f"  - Frappe media link: {media_url}")

		if sig_kind == "tech_capture":
			ro_hint = ref_name or "<RO>"
			lines.extend(
				[
					"",
					"#### Tech Capture Checklist (`car-worker`)",
					"1. Inspect any downloaded photo/audio/video attachment natively using `read_file` on the local file path above (zero transcription pipeline).",
					"2. Post a brief 1–2 line summary comment on this issue for human managers.",
					"3. Handle the floor request or delegate cleanly via `handoff.py` (`parts-actor`, `capacity-actor`, `billing-actor`, `comms-actor`).",
					f"4. Reply to the technician via `python -m tools.cli --json board-post --repair-order {ro_hint} --text \"<tech-safe reply>\"` (preserve Tech Pricing/PII Firewall).",
				]
			)
			if act_item:
				lines.append(
					f"5. Resolve the Frappe outbox item: `python -m tools.cli --json resolve-action --action-item {act_item} --notes \"<summary>\"`."
				)
		elif act_item:
			lines.extend(
				[
					"",
					f"When handled, resolve the outbox item: `python -m tools.cli --json resolve-action --action-item {act_item} --notes \"<summary>\"`.",
				]
			)
		return "\n".join(lines)

	def _close_paperclip_issue_safe(self, issue_id: str, comment: str, metadata: Mapping[str, Any]) -> bool:
		if not issue_id or self.config.dry_run:
			return False
		status = self._get_issue_status_safe(issue_id)
		if status is None or status not in _OPEN_PAPERCLIP_STATUSES:
			return False
		try:
			self.paperclip.update_issue(issue_id, {"status": "done"})
			self.paperclip.add_comment(issue_id, comment, metadata=dict(metadata))
			return True
		except PaperclipApiError as exc:
			LOGGER.warning("Failed to auto-close Paperclip issue %s: %s", issue_id, exc)
			return False

	def _dispatch_to_paperclip(
		self,
		*,
		role: str,
		target_key: str,
		alias_keys: Sequence[str],
		existing_issue_id: str | None,
		existing_assignee: str,
		title: str,
		body: str,
		priority: str,
		wake_reason: str,
		state: dict[str, Any],
		parent_id: str | None = None,
		labels: Sequence[str] | None = None,
		metadata: Mapping[str, Any] | None = None,
		wake: bool = True,
	) -> tuple[bool, str | None, str]:
		assignee = existing_assignee or self.select_agent_for_role(role, state) or ""
		if self.config.dry_run:
			LOGGER.info(
				"[DRY-RUN] role=%s key=%s parent=%s issue=%s assignee=%s wake=%s reason=%s",
				role,
				target_key,
				parent_id or "<none>",
				existing_issue_id or "<new>",
				assignee or "<unassigned>",
				wake,
				wake_reason,
			)
			return (True, existing_issue_id or f"dry-run:{target_key}", assignee)

		if not self.company_id:
			LOGGER.error("Missing PAPERCLIP_COMPANY_ID / routing_map.json; run provision_paperclip.py --apply first.")
			return (False, None, assignee)

		try:
			if existing_issue_id:
				self.paperclip.add_comment(
					existing_issue_id,
					body,
					metadata={"source": "ism_frappe_bridge", "target_key": target_key, "role": role, **dict(metadata or {})},
				)
				issue_id = existing_issue_id
			else:
				issue_labels = list(dict.fromkeys(labels or [role, target_key.split(":", 1)[0].lower()]))
				payload: dict[str, Any] = {
					"title": title,
					"description": body,
					"priority": priority,
					"status": "todo",
					"labels": issue_labels,
					"metadata": {"ism_target_key": target_key, "ism_role": role, **dict(metadata or {})},
				}
				if parent_id:
					payload["parentId"] = parent_id
				if assignee:
					payload["assigneeAgentId"] = assignee
				created = self.paperclip.create_issue(self.company_id, payload)
				issue_id = str(created.get("id") or "").strip()
				if not issue_id:
					return (False, None, assignee)

			bind_ticket(alias_keys, issue_id, assignee_agent_id=assignee, data_dir=self.config.data_dir)
			if wake and assignee:
				self.paperclip.wake_agent(
					assignee,
					wake_reason=wake_reason,
					issue_id=issue_id,
					context={"target_key": target_key, "role": role, **dict(metadata or {})},
				)
			return (True, issue_id, assignee)
		except PaperclipApiError as exc:
			LOGGER.error("Paperclip dispatch failed for %s: %s", target_key, exc)
			return (False, None, assignee)

	def poll_signals(self, now: datetime | None = None, *, seed_only: bool = False) -> dict[str, Any]:
		"""Poll ``ism.api.agent.get_open_signals``, reconcile lifecycle state, and dispatch to Paperclip."""
		with self._lock:
			current_now = now or datetime.now()
			poll_limit = 500
			resp = self.frappe.get_open_signals(limit=poll_limit)
			signals, closed_parent_keys, payload_truncated = _unwrap_signals_payload(resp)
			truncated = payload_truncated or len(signals) >= poll_limit
			if truncated:
				LOGGER.warning(
					"get_open_signals response truncated (count=%d, limit=%d); skipping absence-based auto-close and pruning.",
					len(signals),
					poll_limit,
				)
			self.last_action_poll_at = current_now.isoformat(timespec="seconds")

			prune_media_cache(
				data_dir=self.config.data_dir,
				max_age_seconds=self.config.media_ttl_days * 86400,
				now_ts=current_now.timestamp(),
			)

			open_by_key: dict[str, tuple[dict[str, Any], str]] = {}
			snoozed_keys: set[str] = set()
			agent_ignored_keys: set[str] = set()

			for sig in signals:
				sig_key = str(sig.get("signal_key") or "").strip()
				if not sig_key:
					continue
				meta = sig.get("metadata") if isinstance(sig.get("metadata"), Mapping) else {}
				if is_action_snoozed(sig, current_now) or is_action_snoozed(meta, current_now):
					snoozed_keys.add(sig_key)
					continue
				act_item = str(sig.get("action_item") or "").strip()
				if act_item and is_agent_created_action(act_item, data_dir=self.config.data_dir):
					agent_ignored_keys.add(sig_key)
					continue
				fp = compute_signal_fingerprint(sig)
				open_by_key[sig_key] = (sig, fp)

			state = load_poller_state(data_dir=self.config.data_dir)
			active_signals: dict[str, dict[str, Any]] = dict(state.get("active_signals") or {})
			suppressed_signals: dict[str, str] = dict(state.get("suppressed_signals") or {})
			logged_comments: dict[str, str] = dict(state.get("logged_comments") or {})
			raw_closed_parents = state.get("closed_parents")
			closed_parents: dict[str, str] = raw_closed_parents if isinstance(raw_closed_parents, dict) else {}
			state["closed_parents"] = closed_parents
			raw_wake_pending = state.get("wake_pending")
			wake_pending: dict[str, bool] = (
				{str(k): True for k, v in raw_wake_pending.items() if str(k).strip() and v}
				if isinstance(raw_wake_pending, dict)
				else {}
			)
			seeded_fps: dict[str, str] = dict(state.get("seeded_fingerprints") or {})

			if seed_only:
				for sig_key, (_sig, fp) in open_by_key.items():
					seeded_fps[sig_key] = fp
				state["initialized"] = True
				state["seeded_fingerprints"] = seeded_fps
				save_poller_state(state, data_dir=self.config.data_dir)
				return {
					"seeded": len(open_by_key),
					"dispatched": 0,
					"quiet_comments": 0,
					"auto_closed": 0,
					"auto_closed_parents": 0,
					"cancelled_suppressed": 0,
				}

			state["initialized"] = True

			auto_closed = 0
			auto_closed_parents = 0
			cancelled_suppressed = 0
			quiet_comments = 0
			dispatched = 0

			car_worker_touched_parents: set[str] = set(wake_pending.keys())
			car_worker_top_wakes: list[tuple[str, dict[str, Any]]] = []

			# Phase 1: Reconcile previously active signals (auto-close cleared, detect cancelled)
			for sig_key, tracked in list(active_signals.items()):
				if not isinstance(tracked, Mapping):
					active_signals.pop(sig_key, None)
					continue
				issue_id = str(tracked.get("issue_id") or "").strip()
				tracked_parent = str(tracked.get("parent_key") or "").strip()
				is_tracked_car_worker = tracked.get("owner_role") == "car-worker"
				if sig_key not in open_by_key:
					if truncated or sig_key in snoozed_keys:
						continue
					if issue_id and self._close_paperclip_issue_safe(
						issue_id,
						"Auto-closed: ERP condition cleared in Frappe.",
						{"source": "ism_frappe_bridge", "auto_closed": True, "signal_key": sig_key},
					):
						auto_closed += 1
					active_signals.pop(sig_key, None)
					suppressed_signals.pop(sig_key, None)
					if is_tracked_car_worker and tracked_parent:
						car_worker_touched_parents.add(tracked_parent)
					continue

				if not issue_id or self.config.dry_run:
					continue
				prev_status = str(tracked.get("paperclip_status") or "").strip().lower()
				status = self._get_issue_status_safe(issue_id)
				if status is not None and isinstance(tracked, dict):
					tracked["paperclip_status"] = status
				cur_sig, cur_fp = open_by_key[sig_key]
				tracked_fp = str(tracked.get("fingerprint") or "")

				if (
					is_tracked_car_worker
					and tracked_parent
					and status in ("done", "cancelled", "deleted")
					and prev_status not in ("done", "cancelled", "deleted")
				):
					car_worker_touched_parents.add(tracked_parent)

				if status == "cancelled":
					active_signals.pop(sig_key, None)
					if not tracked_fp or cur_fp == tracked_fp:
						suppressed_signals[sig_key] = cur_fp
						act_item = str(cur_sig.get("action_item") or tracked.get("action_item") or "").strip()
						if act_item:
							self._dismiss_frappe_action_safe(act_item, reason="Cancelled in Paperclip")
						cancelled_suppressed += 1
					else:
						# ERP state materially changed after cancel -> clear suppression & re-trigger fresh
						suppressed_signals.pop(sig_key, None)
						unbind_ticket([f"SIG:{sig_key}"], data_dir=self.config.data_dir)
				elif status in ("done", "deleted") and cur_fp != tracked_fp:
					active_signals.pop(sig_key, None)
					unbind_ticket([f"SIG:{sig_key}"], data_dir=self.config.data_dir)

			# Prune stale suppression / seeded entries for conditions that cleared in Frappe
			if not truncated:
				for sig_key in list(suppressed_signals.keys()):
					if sig_key not in open_by_key and sig_key not in snoozed_keys:
						suppressed_signals.pop(sig_key, None)
				for sig_key in list(seeded_fps.keys()):
					if sig_key not in open_by_key and sig_key not in snoozed_keys:
						seeded_fps.pop(sig_key, None)

			# Phase 2: Dispatch open signals (quiet parent_comment vs actionable task)

			for sig_key, (sig, fp) in open_by_key.items():
				delivery_mode = str(sig.get("delivery_mode") or "task").strip().lower()
				signal_kind = str(sig.get("signal_kind") or "manual_action").strip()
				origin = str(sig.get("origin") or "derived").strip()
				parent_key = str(sig.get("parent_key") or "").strip()
				alias_keys = [str(k).strip() for k in (sig.get("alias_keys") or []) if str(k or "").strip()]
				act_item = str(sig.get("action_item") or "").strip() or None

				if delivery_mode == "parent_comment":
					if logged_comments.get(sig_key) == fp:
						continue
					if not parent_key:
						if act_item:
							self._resolve_frappe_action_safe(act_item, "Logged quietly on Paperclip Car Case")
						logged_comments[sig_key] = fp
						continue
					parent_issue_id, _ = self._ensure_parent_car_case(parent_key, alias_keys, sig, state)
					if not parent_issue_id:
						continue
					comment_body = self._format_parent_comment(sig)
					if not self.config.dry_run:
						try:
							self.paperclip.add_comment(
								parent_issue_id,
								comment_body,
								metadata={
									"source": "ism_frappe_bridge",
									"signal_key": sig_key,
									"signal_kind": signal_kind,
									"delivery_mode": "parent_comment",
									"quiet": True,
								},
							)
						except PaperclipApiError as exc:
							LOGGER.warning("Failed to append quiet comment on %s: %s", parent_issue_id, exc)
							continue
						if act_item:
							self._resolve_frappe_action_safe(act_item, "Logged quietly on Paperclip Car Case")
					logged_comments[sig_key] = fp
					quiet_comments += 1
					continue

				# delivery_mode == "task"
				if seeded_fps.get(sig_key) == fp:
					continue
				seeded_fps.pop(sig_key, None)

				if sig_key in suppressed_signals:
					if suppressed_signals[sig_key] == fp:
						continue
					# Fingerprint materially changed -> clear suppression and create fresh child issue
					suppressed_signals.pop(sig_key, None)
					unbind_ticket([f"SIG:{sig_key}"], data_dir=self.config.data_dir)

				tracked = active_signals.get(sig_key)
				if isinstance(tracked, Mapping) and str(tracked.get("fingerprint") or "") == fp:
					continue

				owner_role = str(sig.get("owner_role") or "").strip()
				if not owner_role:
					owner_role = "car-worker" if parent_key.startswith(("RO:", "SE:")) else "intake-router"

				parent_issue_id: str | None = None
				parent_assignee = ""
				if parent_key:
					parent_issue_id, parent_assignee = self._ensure_parent_car_case(parent_key, alias_keys, sig, state)

				child_ticket_key = f"SIG:{sig_key}"
				existing_child_id, existing_child_assignee = resolve_ticket([child_ticket_key], data_dir=self.config.data_dir)
				if existing_child_id and not self.config.dry_run:
					child_status = self._get_issue_status_safe(existing_child_id)
					if child_status == "cancelled":
						# Guard against stale ticket_map pointing to a cancelled issue
						if tracked and str(tracked.get("fingerprint") or "") == fp:
							suppressed_signals[sig_key] = fp
							if act_item:
								self._dismiss_frappe_action_safe(act_item, reason="Cancelled in Paperclip")
							cancelled_suppressed += 1
							continue
						unbind_ticket([child_ticket_key], data_dir=self.config.data_dir)
						existing_child_id = None
						existing_child_assignee = ""
					elif child_status in ("done", "deleted"):
						unbind_ticket([child_ticket_key], data_dir=self.config.data_dir)
						existing_child_id = None
						existing_child_assignee = ""

				media_items = self._download_signal_media(sig) if sig.get("media_refs") else []
				body = self._format_task_body(sig, media_items)
				mapped_priority = _map_priority(sig.get("priority"))
				raw_title = str(sig.get("title") or signal_kind).strip()
				title = raw_title if raw_title.startswith("[") else f"[{signal_kind}] {raw_title}"
				is_car_worker = owner_role == "car-worker"
				effective_assignee = existing_child_assignee or (parent_assignee if is_car_worker else "")

				ok, child_issue_id, assigned_agent = self._dispatch_to_paperclip(
					role=owner_role,
					target_key=child_ticket_key,
					alias_keys=[child_ticket_key],
					existing_issue_id=existing_child_id,
					existing_assignee=effective_assignee,
					title=title,
					body=body,
					priority=mapped_priority,
					wake_reason=f"frappe_signal:{signal_kind}:{sig_key}",
					state=state,
					parent_id=parent_issue_id,
					labels=[owner_role, signal_kind, origin],
					metadata={
						"ism_signal_key": sig_key,
						"ism_signal_kind": signal_kind,
						"ism_origin": origin,
						"ism_parent_key": parent_key,
						"ism_action_item": act_item,
						"ism_board_event": sig.get("board_event"),
						"ism_fingerprint": fp,
					},
					wake=not is_car_worker,
				)
				if not ok or not child_issue_id:
					continue

				entry = {
					"issue_id": child_issue_id,
					"fingerprint": fp,
					"action_item": act_item,
					"parent_key": parent_key,
					"parent_issue_id": parent_issue_id,
					"origin": origin,
					"owner_role": owner_role,
					"signal_kind": signal_kind,
					"priority": mapped_priority,
					"assignee_agent_id": assigned_agent,
					"paperclip_status": "todo",
				}
				active_signals[sig_key] = entry
				dispatched += 1

				if is_car_worker:
					if parent_key:
						car_worker_touched_parents.add(parent_key)
					else:
						car_worker_top_wakes.append((sig_key, entry))

			# Phase 3: Per-RO car-worker serialization guard (wake ONCE per parent_key on highest-priority open child)
			if not self.config.dry_run:
				for pkey in sorted(car_worker_touched_parents):
					open_car_children = [
						(sk, ent)
						for sk, ent in active_signals.items()
						if isinstance(ent, Mapping)
						and ent.get("owner_role") == "car-worker"
						and ent.get("parent_key") == pkey
						and ent.get("issue_id")
						and ent.get("paperclip_status") not in ("done", "cancelled", "deleted")
					]
					if not open_car_children:
						wake_pending.pop(pkey, None)
						continue
					if any(
						str(ent.get("paperclip_status") or "").strip().lower() == "in_progress"
						for _sk, ent in open_car_children
					):
						wake_pending.pop(pkey, None)
						continue
					open_car_children.sort(
						key=lambda pair: (
							_PRIORITY_RANK.get(str(pair[1].get("priority") or "medium"), 2),
							0 if pair[1].get("signal_kind") == "tech_capture" else 1,
							pair[0],
						)
					)
					primary_key, primary_ent = open_car_children[0]
					sibling_ids = [
						str(ent["issue_id"])
						for _sk, ent in open_car_children[1:]
						if str(ent.get("issue_id") or "").strip()
					]
					assignee = str(primary_ent.get("assignee_agent_id") or "").strip() or (
						self.select_agent_for_role("car-worker", state) or ""
					)
					if assignee:
						try:
							self.paperclip.wake_agent(
								assignee,
								wake_reason=f"frappe_signal:{primary_ent.get('signal_kind')}:{primary_key}",
								issue_id=str(primary_ent["issue_id"]),
								context={
									"signal_key": primary_key,
									"signal_kind": primary_ent.get("signal_kind"),
									"parent_key": pkey,
									"parent_issue_id": primary_ent.get("parent_issue_id"),
									"role": "car-worker",
									"sibling_open_issue_ids": sibling_ids,
								},
							)
							wake_pending.pop(pkey, None)
						except PaperclipApiError as exc:
							wake_pending[pkey] = True
							LOGGER.warning("Failed to wake car-worker for %s: %s", pkey, exc)

				seen_top_wakes = {sk for sk, _ent in car_worker_top_wakes}
				for sk, ent in active_signals.items():
					if (
						sk not in seen_top_wakes
						and isinstance(ent, dict)
						and ent.get("owner_role") == "car-worker"
						and not str(ent.get("parent_key") or "").strip()
						and ent.get("wake_pending")
						and ent.get("paperclip_status") not in ("done", "cancelled", "deleted", "in_progress")
					):
						car_worker_top_wakes.append((sk, ent))

				for sig_key, ent in car_worker_top_wakes:
					assignee = str(ent.get("assignee_agent_id") or "").strip()
					if assignee and ent.get("issue_id"):
						try:
							self.paperclip.wake_agent(
								assignee,
								wake_reason=f"frappe_signal:{ent.get('signal_kind')}:{sig_key}",
								issue_id=str(ent["issue_id"]),
								context={"signal_key": sig_key, "role": "car-worker"},
							)
							ent.pop("wake_pending", None)
						except PaperclipApiError as exc:
							ent["wake_pending"] = True
							LOGGER.warning("Failed to wake car-worker for %s: %s", sig_key, exc)

			# Phase 4: Auto-close parent Car Cases listed in closed_parent_keys (and any remaining open children)
			for pkey in closed_parent_keys:
				wake_pending.pop(pkey, None)
				for sig_key, ent in list(active_signals.items()):
					if isinstance(ent, Mapping) and str(ent.get("parent_key") or "").strip() == pkey:
						child_id = str(ent.get("issue_id") or "").strip()
						if child_id and self._close_paperclip_issue_safe(
							child_id,
							f"Auto-closed: Parent Car Case `{pkey}` closed in Frappe.",
							{"source": "ism_frappe_bridge", "auto_closed": True, "parent_key": pkey, "signal_key": sig_key},
						):
							auto_closed += 1
						active_signals.pop(sig_key, None)

				parent_id, _ = resolve_ticket([pkey], data_dir=self.config.data_dir)
				if not parent_id:
					continue
				if closed_parents.get(pkey) == parent_id:
					continue
				if self._close_paperclip_issue_safe(
					parent_id,
					f"Auto-closed: Parent Car Case `{pkey}` closed in Frappe.",
					{"source": "ism_frappe_bridge", "auto_closed": True, "parent_key": pkey},
				):
					auto_closed_parents += 1
				closed_parents[pkey] = parent_id

			state["active_signals"] = active_signals
			state["suppressed_signals"] = suppressed_signals
			state["logged_comments"] = logged_comments
			state["closed_parents"] = closed_parents
			state["wake_pending"] = wake_pending
			state["seeded_fingerprints"] = seeded_fps
			save_poller_state(state, data_dir=self.config.data_dir)
			return {
				"seeded": 0,
				"dispatched": dispatched,
				"quiet_comments": quiet_comments,
				"auto_closed": auto_closed,
				"auto_closed_parents": auto_closed_parents,
				"cancelled_suppressed": cancelled_suppressed,
			}

	def poll_action_items(self, now: datetime | None = None, *, seed_only: bool = False) -> dict[str, Any]:
		"""Backward-compatible alias for :meth:`poll_signals`."""
		return self.poll_signals(now=now, seed_only=seed_only)

	def poll_rebalance_signals(self, now: datetime | None = None, *, seed_only: bool = False) -> dict[str, Any]:
		with self._lock:
			current_now = now or datetime.now()
			self.last_rebalance_poll_at = current_now.isoformat(timespec="seconds")
			cfg = load_technician_assignment_config()
			state = load_poller_state(data_dir=self.config.data_dir)
			rebal_fps: dict[str, str] = dict(state.get("rebalance_fingerprints") or {})
			seeding = seed_only or not state.get("rebalance_initialized")

			today = current_now.date()
			today_iso = today.isoformat()
			is_morning_run = (
				current_now.hour >= self.config.morning_rebalance_hour
				and state.get("last_morning_rebalance_date") != today_iso
			)

			dirty = seeding
			dispatched = 0
			seeded = 0
			checked_dates = 0

			for offset in range(self.config.rebalance_lookahead_days + 1):
				iso_date = (today + timedelta(days=offset)).isoformat()
				dataset = self.frappe.get_rebalance_inputs(
					target_date=iso_date,
					fairness_window_days=cfg.fairness_window_days,
				)
				report = run_rebalance_analysis(dataset, config=cfg)
				checked_dates += 1

				changes = report.get("changes") or []
				leave_alerts = report.get("leave_conflict_alerts") or []
				has_leave = bool(leave_alerts) or any(
					isinstance(c, Mapping) and bool(c.get("leave_conflict_resolved")) for c in changes
				)
				exceeds_skew = bool(report.get("exceeds_skew_threshold"))
				check_skew = (offset <= 1) or (offset == 0 and is_morning_run)
				has_skew = check_skew and exceeds_skew and bool(changes)

				if not has_leave and not has_skew:
					if iso_date in rebal_fps:
						rebal_fps.pop(iso_date, None)
						dirty = True
					continue

				fp = compute_rebalance_fingerprint(iso_date, report)
				if seeding:
					rebal_fps[iso_date] = fp
					seeded += 1
					dirty = True
					continue
				if rebal_fps.get(iso_date) == fp:
					continue

				rebal_key = f"REBALANCE:{iso_date}"
				issue_id, assignee = resolve_ticket([rebal_key], data_dir=self.config.data_dir)
				body = (
					f"### Shop Capacity Rebalance Signal ({iso_date})\n"
					f"- **Suggested Moves:** `{len(changes)}`\n"
					f"- **Leave Conflict Alerts:** `{len(leave_alerts)}`\n"
					f"- **Skew Exceeded (>{cfg.auto_rebalance_skew_threshold_pct}%):** `{exceeds_skew}`\n\n"
					f"Run `python -m tools.cli --json rebalance-day --date {iso_date} --output rebalance_payload.json` "
					"and apply valid unlocked moves via `apply-rebalance`."
				)
				ok, _, _ = self._dispatch_to_paperclip(
					role="capacity-actor",
					target_key=rebal_key,
					alias_keys=[rebal_key],
					existing_issue_id=issue_id,
					existing_assignee=assignee,
					title=f"[REBALANCE:{iso_date}] Capacity / Leave Rebalance",
					body=body,
					priority="high" if has_leave else "medium",
					wake_reason=f"rebalance:{iso_date}",
					state=state,
				)
				if ok:
					rebal_fps[iso_date] = fp
					dirty = True
					dispatched += 1

			if seeding:
				state["rebalance_initialized"] = True
				dirty = True
			if is_morning_run:
				state["last_morning_rebalance_date"] = today_iso
				dirty = True
			if dirty:
				state["rebalance_fingerprints"] = rebal_fps
				save_poller_state(state, data_dir=self.config.data_dir)
			return {"checked_dates": checked_dates, "seeded": seeded, "dispatched": dispatched}

	def handle_human_intake(self, payload: Mapping[str, Any]) -> dict[str, Any]:
		"""Route human-acquirable input (walk-in, phone note, paper vendor bill) to intake-router."""
		with self._lock:
			state = load_poller_state(data_dir=self.config.data_dir)
			source = str(payload.get("source") or "human_intake").strip()
			text = str(payload.get("text") or payload.get("message") or "").strip()
			ref_key = str(payload.get("target_key") or f"INTAKE:{int(time.time())}").strip()
			if not text:
				return {"success": False, "error": "Field 'text' is required for human intake."}

			issue_id, assignee = resolve_ticket([ref_key], data_dir=self.config.data_dir)
			body = (
				f"### Human Intake Event (`{source}`)\n\n"
				f"{text}\n\n"
				f"Metadata:\n```json\n{json.dumps(payload.get('metadata') or {}, indent=2)}\n```"
			)
			ok, created_id, _ = self._dispatch_to_paperclip(
				role="intake-router",
				target_key=ref_key,
				alias_keys=[ref_key],
				existing_issue_id=issue_id,
				existing_assignee=assignee,
				title=f"[{ref_key}] {text[:72]}",
				body=body,
				priority=_map_priority(payload.get("priority") or "high"),
				wake_reason=f"human_intake:{source}",
				state=state,
			)
			save_poller_state(state, data_dir=self.config.data_dir)
			return {"success": ok, "issue_id": created_id, "target_key": ref_key}


def _verify_webhook_signature(secret: str, raw_body: bytes, header_sig: str) -> bool:
	if not secret:
		return True
	expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
	provided = header_sig.strip().removeprefix("sha256=")
	return hmac.compare_digest(expected, provided)


def start_ingress_http_server(bridge: FrappePaperclipBridge) -> ThreadingHTTPServer:
	"""Start the local HTTP push webhook & human-intake ingress server."""

	class BridgeHandler(BaseHTTPRequestHandler):
		def log_message(self, fmt: str, *args: Any) -> None:
			LOGGER.debug("HTTP %s", fmt % args)

		def _send_json(self, status: int, body: Mapping[str, Any]) -> None:
			encoded = json.dumps(body).encode("utf-8")
			self.send_response(status)
			self.send_header("Content-Type", "application/json")
			self.send_header("Content-Length", str(len(encoded)))
			self.end_headers()
			self.wfile.write(encoded)

		def do_GET(self) -> None:
			if self.path.rstrip("/") == "/health":
				self._send_json(
					200,
					{
						"ok": True,
						"frappe_url": bridge.config.frappe_url,
						"paperclip_url": bridge.config.paperclip_url,
						"company_id": bridge.company_id,
						"last_action_poll_at": bridge.last_action_poll_at,
						"last_rebalance_poll_at": bridge.last_rebalance_poll_at,
					},
				)
				return
			self._send_json(404, {"error": "not_found"})

		def do_POST(self) -> None:
			length = int(self.headers.get("Content-Length") or 0)
			raw = self.rfile.read(min(length, 1024 * 1024)) if length > 0 else b"{}"
			if not _verify_webhook_signature(
				bridge.config.webhook_secret,
				raw,
				str(self.headers.get("X-ISM-Signature") or ""),
			):
				self._send_json(401, {"error": "invalid_signature"})
				return

			try:
				payload = json.loads(raw.decode("utf-8")) if raw.strip() else {}
			except json.JSONDecodeError:
				self._send_json(400, {"error": "invalid_json"})
				return

			route = self.path.rstrip("/")
			if route == "/hooks/frappe":
				res = bridge.poll_signals()
				self._send_json(200, {"ok": True, "poll_result": res})
				return
			if route == "/intake":
				res = bridge.handle_human_intake(payload if isinstance(payload, Mapping) else {})
				self._send_json(200 if res.get("success") else 400, res)
				return
			self._send_json(404, {"error": "not_found"})

	server = ThreadingHTTPServer((bridge.config.bridge_host, bridge.config.bridge_port), BridgeHandler)
	thread = threading.Thread(target=server.serve_forever, name="ism-bridge-http", daemon=True)
	thread.start()
	LOGGER.info("Bridge HTTP ingress listening on http://%s:%s", bridge.config.bridge_host, bridge.config.bridge_port)
	return server


def _build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(description="Run the localhost Frappe <-> Paperclip bridge.")
	parser.add_argument("--env-file", default=None, help="Path to .env.paperclip")
	parser.add_argument("--data-dir", default=None, help="Override bridge runtime state directory")
	parser.add_argument("--once", action="store_true", help="Run one signal + rebalance poll cycle and exit")
	parser.add_argument("--dry-run", action="store_true", help="Log Paperclip dispatches without mutating Paperclip")
	parser.add_argument("--no-http", action="store_true", help="Disable the local HTTP ingress server")
	return parser


def main(argv: Sequence[str] | None = None) -> int:
	logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
	args = _build_parser().parse_args(list(argv) if argv is not None else None)
	cfg = BridgeConfig.from_env(env_file=args.env_file, data_dir=args.data_dir, dry_run=args.dry_run)
	frappe_cfg = IsmConfig.from_env(env_path=cfg.env_file)
	pc_cfg = PaperclipConfig(
		url=cfg.paperclip_url,
		api_token=cfg.paperclip_api_token,
		company_id=cfg.paperclip_company_id,
	)

	stop_event = threading.Event()

	def _handle_stop(_signum: int, _frame: Any) -> None:
		stop_event.set()

	signal.signal(signal.SIGINT, _handle_stop)
	signal.signal(signal.SIGTERM, _handle_stop)

	with IsmAgentClient(frappe_cfg) as frappe_client:
		pc_client = PaperclipClient(pc_cfg)
		bridge = FrappePaperclipBridge(cfg, frappe_client, pc_client)

		if args.once:
			sig_res = bridge.poll_signals()
			reb_res = bridge.poll_rebalance_signals()
			print(json.dumps({"signals": sig_res, "rebalance": reb_res}, indent=2))
			return 0

		http_server = None if args.no_http else start_ingress_http_server(bridge)
		next_rebalance = 0.0
		try:
			while not stop_event.is_set():
				try:
					bridge.poll_signals()
				except (IsmApiError, PaperclipApiError, OSError, ValueError) as exc:
					LOGGER.warning("Signal poll error: %s", exc)

				now_mono = time.monotonic()
				if now_mono >= next_rebalance:
					try:
						bridge.poll_rebalance_signals()
					except (IsmApiError, PaperclipApiError, OSError, ValueError) as exc:
						LOGGER.warning("Rebalance poll error: %s", exc)
					next_rebalance = now_mono + cfg.rebalance_poll_interval_sec

				stop_event.wait(cfg.poll_interval_sec)
		finally:
			if http_server is not None:
				http_server.shutdown()
				http_server.server_close()
	return 0


if __name__ == "__main__":
	sys.exit(main())
