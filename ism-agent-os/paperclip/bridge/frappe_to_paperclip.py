#!/usr/bin/env python3
"""Standalone localhost Frappe <-> Paperclip event bridge & human-intake ingress daemon."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import signal
import sys
import threading
import time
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
	compute_action_fingerprint,
	compute_rebalance_fingerprint,
	is_action_snoozed,
	is_agent_created_action,
	load_poller_state,
	resolve_bridge_data_dir,
	resolve_ticket,
	save_poller_state,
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

_BILLING_KEYWORDS = ("ap_receiving", "purchase invoice", "sales invoice", "payment", "square", "billing", "deposit", "checkout", "vendor bill")
_PARTS_KEYWORDS = ("parts", "procurement", "stock", "purchase order", "supplier", "bin")
_CAPACITY_KEYWORDS = ("schedule", "dispatch", "rebalance", "leave", "bay conflict", "capacity")
_COMMS_KEYWORDS = ("sms opt", "comms", "inbound sms", "delivery failure")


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


def _unwrap_items(resp: Any) -> list[dict[str, Any]]:
	if isinstance(resp, list):
		return [r for r in resp if isinstance(r, dict)]
	if isinstance(resp, dict):
		data = resp.get("data")
		if isinstance(data, list):
			return [r for r in data if isinstance(r, dict)]
		if isinstance(data, dict):
			for key in ("items", "action_items", "results"):
				val = data.get(key)
				if isinstance(val, list):
					return [r for r in val if isinstance(r, dict)]
		for key in ("items", "action_items", "results", "message"):
			val = resp.get(key)
			if isinstance(val, list):
				return [r for r in val if isinstance(r, dict)]
	return []


def _unwrap_doc(resp: Any) -> dict[str, Any]:
	if isinstance(resp, dict):
		data = resp.get("data")
		if isinstance(data, dict):
			return data
		return resp
	return {}


def classify_action_role(item: Mapping[str, Any]) -> str:
	"""Deterministically route a Shop Action Item to its owning Paperclip actor role (zero LLM tokens)."""
	ref_dt = str(item.get("reference_doctype") or "").strip()
	thread_key = str(item.get("thread_key") or "").strip().upper()
	haystack = " ".join(
		str(item.get(k) or "")
		for k in ("category", "source", "title", "details", "dedup_key", "thread_key")
	).lower()

	if thread_key.startswith("SHOP:AP_RECEIVING") or ref_dt in ("Purchase Invoice", "Sales Invoice", "Payment Entry"):
		return "billing-actor"
	if thread_key.startswith("SHOP:DISPATCH"):
		return "capacity-actor"
	if thread_key.startswith("SHOP:INTAKE"):
		return "intake-router"

	if ref_dt in ("Repair Order", "Schedule Entry"):
		return "car-worker"

	if any(kw in haystack for kw in _BILLING_KEYWORDS):
		return "billing-actor"
	if any(kw in haystack for kw in _PARTS_KEYWORDS):
		return "parts-actor"
	if any(kw in haystack for kw in _CAPACITY_KEYWORDS):
		return "capacity-actor"
	if any(kw in haystack for kw in _COMMS_KEYWORDS):
		return "comms-actor"
	return "intake-router"


def _map_priority(frappe_priority: Any) -> str:
	val = str(frappe_priority or "").strip().lower()
	if val in ("critical", "urgent"):
		return "urgent"
	if val == "high":
		return "high"
	if val == "low":
		return "low"
	return "medium"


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
			poll_interval_sec=_env_float(env, "ISM_POLL_INTERVAL_SEC", 8.0),
			rebalance_poll_interval_sec=_env_float(env, "ISM_REBALANCE_POLL_INTERVAL_SEC", 60.0),
			rebalance_lookahead_days=max(0, _env_int(env, "ISM_REBALANCE_LOOKAHEAD_DAYS", 7)),
			morning_rebalance_hour=max(0, min(23, _env_int(env, "ISM_MORNING_REBALANCE_HOUR", 7))),
			dry_run=bool(dry_run),
			data_dir=resolved_data,
		)


class FrappePaperclipBridge:
	"""Polls ism-frappe signals and bridges them deterministically into Paperclip issues + wakeups."""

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

	def resolve_item_ticket(self, item: Mapping[str, Any]) -> tuple[str, list[str], str | None, str]:
		"""Resolve canonical group key, alias keys, existing Paperclip issue_id, and assignee."""
		ref_dt = str(item.get("reference_doctype") or "").strip()
		ref_name = str(item.get("reference_name") or "").strip()
		data_dir = self.config.data_dir

		if ref_dt == "Schedule Entry" and ref_name:
			keys = [f"SE:{ref_name}"]
			issue_id, assignee = resolve_ticket(keys, data_dir=data_dir)
			ro_name = ""
			if issue_id is None:
				try:
					doc = _unwrap_doc(self.frappe.get_document("Schedule Entry", ref_name))
				except (IsmApiError, OSError, ValueError, TypeError):
					doc = {}
				ro_name = str(doc.get("repair_order") or "").strip()
				if ro_name:
					keys.append(f"RO:{ro_name}")
					issue_id, assignee = resolve_ticket(keys, data_dir=data_dir)
			group_key = f"RO:{ro_name}" if ro_name else f"SE:{ref_name}"
			return (group_key, list(dict.fromkeys(keys)), issue_id, assignee)

		if ref_dt == "Repair Order" and ref_name:
			keys = [f"RO:{ref_name}"]
			issue_id, assignee = resolve_ticket(keys, data_dir=data_dir)
			if issue_id is None:
				try:
					doc = _unwrap_doc(self.frappe.get_document("Repair Order", ref_name))
				except (IsmApiError, OSError, ValueError, TypeError):
					doc = {}
				origin_se = str(doc.get("origin_schedule_entry") or "").strip()
				if origin_se:
					keys.append(f"SE:{origin_se}")
				for row in (doc.get("schedule_entries") or []):
					if isinstance(row, Mapping):
						se_val = str(row.get("schedule_entry") or "").strip()
						if se_val:
							keys.append(f"SE:{se_val}")
				keys = list(dict.fromkeys(keys))
				issue_id, assignee = resolve_ticket(keys, data_dir=data_dir)
			return (f"RO:{ref_name}", keys, issue_id, assignee)

		act_key = f"ACT:{item.get('name') or ''}"
		issue_id, assignee = resolve_ticket([act_key], data_dir=data_dir)
		return (act_key, [act_key], issue_id, assignee)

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
	) -> tuple[bool, str | None]:
		assignee = existing_assignee or self.select_agent_for_role(role, state) or ""
		if self.config.dry_run:
			LOGGER.info(
				"[DRY-RUN] role=%s key=%s issue=%s assignee=%s reason=%s",
				role,
				target_key,
				existing_issue_id or "<new>",
				assignee or "<unassigned>",
				wake_reason,
			)
			return (True, existing_issue_id or f"dry-run:{target_key}")

		if not self.company_id:
			LOGGER.error("Missing PAPERCLIP_COMPANY_ID / routing_map.json; run provision_paperclip.py --apply first.")
			return (False, None)

		try:
			if existing_issue_id:
				self.paperclip.add_comment(
					existing_issue_id,
					body,
					metadata={"source": "ism_frappe_bridge", "target_key": target_key, "role": role},
				)
				issue_id = existing_issue_id
			else:
				payload: dict[str, Any] = {
					"title": title,
					"description": body,
					"priority": priority,
					"status": "todo",
					"labels": [role, target_key.split(":", 1)[0].lower()],
					"metadata": {"ism_target_key": target_key, "ism_role": role},
				}
				if assignee:
					payload["assigneeAgentId"] = assignee
				created = self.paperclip.create_issue(self.company_id, payload)
				issue_id = str(created.get("id") or "").strip()
				if not issue_id:
					return (False, None)

			bind_ticket(alias_keys, issue_id, assignee_agent_id=assignee, data_dir=self.config.data_dir)
			if assignee:
				self.paperclip.wake_agent(
					assignee,
					wake_reason=wake_reason,
					issue_id=issue_id,
					context={"target_key": target_key, "role": role},
				)
			return (True, issue_id)
		except PaperclipApiError as exc:
			LOGGER.error("Paperclip dispatch failed for %s: %s", target_key, exc)
			return (False, None)

	def poll_action_items(self, now: datetime | None = None, *, seed_only: bool = False) -> dict[str, Any]:
		with self._lock:
			current_now = now or datetime.now()
			resp = self.frappe.list_shop_action_items(status="Open", limit=100)
			all_open = _unwrap_items(resp)
			self.last_action_poll_at = current_now.isoformat(timespec="seconds")

			open_names = {str(it.get("name") or "").strip() for it in all_open if it.get("name")}
			eligible: list[tuple[dict[str, Any], str]] = []
			snoozed_names: set[str] = set()
			for item in all_open:
				name = str(item.get("name") or "").strip()
				if not name:
					continue
				if str(item.get("source") or "").strip() == "Rule Snooze":
					continue
				if is_action_snoozed(item, current_now):
					snoozed_names.add(name)
					continue
				if is_agent_created_action(name, data_dir=self.config.data_dir):
					continue
				eligible.append((item, compute_action_fingerprint(item)))

			state = load_poller_state(data_dir=self.config.data_dir)
			if seed_only or not state.get("initialized"):
				state["action_fingerprints"] = {str(item["name"]): fp for item, fp in eligible}
				state["initialized"] = True
				save_poller_state(state, data_dir=self.config.data_dir)
				return {"seeded": len(eligible), "dispatched": 0}

			fps: dict[str, str] = dict(state.get("action_fingerprints") or {})
			pruned = False
			for existing_name in list(fps.keys()):
				if existing_name not in open_names and existing_name not in snoozed_names:
					fps.pop(existing_name, None)
					pruned = True

			pending = [(item, fp) for item, fp in eligible if fps.get(str(item["name"])) != fp]
			if not pending:
				if pruned:
					state["action_fingerprints"] = fps
					save_poller_state(state, data_dir=self.config.data_dir)
				return {"seeded": 0, "dispatched": 0}

			bundles: dict[str, dict[str, Any]] = {}
			for item, fp in pending:
				role = classify_action_role(item)
				target_key, alias_keys, issue_id, assignee = self.resolve_item_ticket(item)
				bucket = f"ISSUE:{issue_id}" if issue_id else f"KEY:{role}:{target_key}"
				if bucket not in bundles:
					bundles[bucket] = {
						"role": role,
						"target_key": target_key,
						"alias_keys": [],
						"issue_id": issue_id,
						"assignee": assignee,
						"items": [],
						"fps": [],
					}
				b = bundles[bucket]
				for ak in alias_keys:
					if ak not in b["alias_keys"]:
						b["alias_keys"].append(ak)
				b["items"].append(item)
				b["fps"].append((str(item["name"]), fp))

			dispatched = 0
			for b in bundles.values():
				act_ids = [str(it.get("name") or "") for it in b["items"]]
				lines = [
					f"### Frappe Shop Action Bundle ({b['target_key']})",
					f"- **Routed Role:** `{b['role']}`",
					f"- **Action Items:** {', '.join(f'`{a}`' for a in act_ids)}",
					"",
				]
				for it in b["items"]:
					lines.append(
						f"- `{it.get('name')}` [{it.get('priority', 'Medium')}] "
						f"**{it.get('title', 'Action Item')}** "
						f"({it.get('reference_doctype') or 'General'} {it.get('reference_name') or ''}): "
						f"{str(it.get('details') or '')[:300]}"
					)
				lines.append("")
				lines.append(
					f"Run `python -m tools.cli --json action-cards --action-item {' '.join(act_ids)}` "
					"to fetch full context and resolve."
				)
				top_priority = _map_priority(b["items"][0].get("priority"))
				ok, _ = self._dispatch_to_paperclip(
					role=b["role"],
					target_key=b["target_key"],
					alias_keys=b["alias_keys"],
					existing_issue_id=b["issue_id"],
					existing_assignee=b["assignee"],
					title=f"[{b['target_key']}] {b['items'][0].get('title') or 'Shop Action'}",
					body="\n".join(lines),
					priority=top_priority,
					wake_reason=f"frappe_action_items:{b['target_key']}",
					state=state,
				)
				if ok:
					for act_name, fp in b["fps"]:
						fps[act_name] = fp
					dispatched += 1

			state["action_fingerprints"] = fps
			save_poller_state(state, data_dir=self.config.data_dir)
			return {"seeded": 0, "dispatched": dispatched}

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
				ok, _ = self._dispatch_to_paperclip(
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
			ok, created_id = self._dispatch_to_paperclip(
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
				res = bridge.poll_action_items()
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
	parser.add_argument("--once", action="store_true", help="Run one action + rebalance poll cycle and exit")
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
			act_res = bridge.poll_action_items()
			reb_res = bridge.poll_rebalance_signals()
			print(json.dumps({"action_items": act_res, "rebalance": reb_res}, indent=2))
			return 0

		http_server = None if args.no_http else start_ingress_http_server(bridge)
		next_rebalance = 0.0
		try:
			while not stop_event.is_set():
				try:
					bridge.poll_action_items()
				except (IsmApiError, PaperclipApiError, OSError, ValueError) as exc:
					LOGGER.warning("Action poll error: %s", exc)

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
