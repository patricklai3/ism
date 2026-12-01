# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Unified Frappe signal registry, live ERP derived evaluators, outbox helpers, and Paperclip bridge nudge."""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

import frappe
import requests
from frappe.utils import add_days, add_to_date, cint, flt, get_datetime, getdate, now_datetime, today

DEAD_LIFT_MINUTES_THRESHOLD = 30
COLD_QUOTE_MINUTES_THRESHOLD = 120
STRANDED_DRAFT_MINUTES_THRESHOLD = 60
STALE_PAYMENT_MINUTES_THRESHOLD = 60
CLOSED_PARENT_LOOKBACK_DAYS = 7

_PRIORITY_ORDER: dict[str, int] = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}
_VALID_PRIORITIES: frozenset[str] = frozenset(_PRIORITY_ORDER.keys())
_CLOSED_RO_STATUSES: tuple[str, ...] = ("Closed / Released", "Cancelled")
_TERMINAL_SE_STATUSES: tuple[str, ...] = ("Cancelled", "No Show")
_VALID_OWNER_ROLES: frozenset[str] = frozenset(
	{
		"",
		"car-worker",
		"parts-actor",
		"capacity-actor",
		"billing-actor",
		"comms-actor",
		"intake-router",
	}
)
_INSPECTION_ALERT_STATUSES: frozenset[str] = frozenset({"Fail", "Attention"})


@dataclass(frozen=True)
class SignalSpec:
	"""Static routing and delivery specification for a registered signal kind."""

	owner_role: str
	delivery_mode: str  # "task" | "parent_comment"
	default_priority: str  # "Critical" | "High" | "Medium" | "Low"
	default_category: str
	origin: str  # "derived" | "outbox"


SIGNAL_REGISTRY: dict[str, SignalSpec] = {
	# Derived ERP signals (evaluated live on read — never persisted as Shop Action Items)
	"quote_needed": SignalSpec("car-worker", "task", "High", "Quote / Supplement", "derived"),
	"quote_cold": SignalSpec("comms-actor", "task", "Medium", "Customer Comms", "derived"),
	"parts_deficit": SignalSpec("parts-actor", "task", "High", "Inventory / Parts", "derived"),
	"parts_ready": SignalSpec("car-worker", "task", "High", "Inventory / Parts", "derived"),
	"dead_lift": SignalSpec("capacity-actor", "task", "Critical", "Shop Floor Discrepancy", "derived"),
	"unscheduled_ro": SignalSpec("capacity-actor", "task", "Medium", "General", "derived"),
	"checkout_ready": SignalSpec("billing-actor", "task", "Medium", "General", "derived"),
	"overdue_po": SignalSpec("parts-actor", "task", "High", "Reordering", "derived"),
	"low_stock_reorder": SignalSpec("parts-actor", "task", "Medium", "Reordering", "derived"),
	"stranded_draft_ledger": SignalSpec("billing-actor", "task", "Medium", "General", "derived"),
	"stale_pending_payment": SignalSpec("billing-actor", "task", "High", "General", "derived"),
	# Actionable persisted outbox signals (Shop Action Item)
	"tech_capture": SignalSpec("car-worker", "task", "High", "Shop Floor Discrepancy", "outbox"),
	"portal_quote_decision": SignalSpec("car-worker", "task", "Medium", "Quote / Supplement", "outbox"),
	"self_serve_booking": SignalSpec("intake-router", "task", "Medium", "General", "outbox"),
	"self_serve_reschedule": SignalSpec("capacity-actor", "task", "Medium", "General", "outbox"),
	"square_payment_exception": SignalSpec("billing-actor", "task", "Critical", "General", "outbox"),
	"sms_inbound": SignalSpec("comms-actor", "task", "Medium", "Customer Comms", "outbox"),
	"sms_opt_out": SignalSpec("comms-actor", "task", "High", "Customer Comms", "outbox"),
	"sms_delivery_failed": SignalSpec("comms-actor", "task", "High", "Customer Comms", "outbox"),
	"desk_inspection_findings": SignalSpec("car-worker", "task", "High", "Shop Floor Discrepancy", "outbox"),
	"manual_action": SignalSpec("intake-router", "task", "High", "General", "outbox"),
	# Quiet informational outbox signals (logged onto Parent Car Case without task/wakeup)
	"portal_pin_or_phone_key": SignalSpec("", "parent_comment", "Low", "General", "outbox"),
	"square_payment_received": SignalSpec("", "parent_comment", "Medium", "General", "outbox"),
}

_DEDUP_PREFIX_TO_KIND: tuple[tuple[str, str], ...] = (
	("tech_capture:", "tech_capture"),
	("portal:approval:", "portal_quote_decision"),
	("portal:pin:", "portal_pin_or_phone_key"),
	("portal:phone_key:", "portal_pin_or_phone_key"),
	("self_serve_booking:", "self_serve_booking"),
	("self_serve_reschedule:", "self_serve_reschedule"),
	("square:payment_received:", "square_payment_received"),
	("square:", "square_payment_exception"),
	("sms:inbound:", "sms_inbound"),
	("sms:opt_out:", "sms_opt_out"),
	("sms:delivery_failed:", "sms_delivery_failed"),
	("desk_inspection:", "desk_inspection_findings"),
	("parts_ready:", "parts_ready"),
)


def _parse_dt(val: Any) -> datetime | None:
	if not val:
		return None
	if isinstance(val, datetime):
		return val.replace(tzinfo=None) if val.tzinfo is not None else val
	try:
		dt = get_datetime(val)
		if dt is None:
			return None
		return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt
	except Exception:
		return None


def _minutes_between(older_val: Any, ref_dt: datetime) -> int:
	dt = _parse_dt(older_val)
	if dt is None:
		return 0
	return max(0, int((ref_dt - dt).total_seconds() // 60))


def _format_age(minutes: int) -> str:
	m = max(0, int(minutes))
	if m < 60:
		return f"{m}m"
	hours, rem = divmod(m, 60)
	if hours < 24:
		return f"{hours}h {rem}m" if rem else f"{hours}h"
	days, rem_h = divmod(hours, 24)
	return f"{days}d {rem_h}h" if rem_h else f"{days}d"


def _format_cad(amount: Any) -> str:
	return f"${flt(amount):.2f}"


def _parse_json_dict(raw: Any) -> dict[str, Any]:
	if isinstance(raw, dict):
		return dict(raw)
	if isinstance(raw, str) and raw.strip():
		try:
			parsed = json.loads(raw)
			if isinstance(parsed, dict):
				return parsed
		except Exception:
			return {}
	return {}


def _parse_json_list(raw: Any) -> list[Any]:
	if isinstance(raw, list):
		return list(raw)
	if isinstance(raw, str) and raw.strip():
		try:
			parsed = json.loads(raw)
			if isinstance(parsed, list):
				return parsed
		except Exception:
			return []
	return []


def _compute_fingerprint(payload: dict[str, Any]) -> str:
	canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
	return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _resolve_bridge_webhook_url(raw_url: str) -> str | None:
	cleaned = (raw_url or "").strip()
	if not cleaned:
		return None
	parsed = urlparse(cleaned)
	if parsed.scheme not in ("http", "https") or not parsed.netloc:
		return None
	trimmed = cleaned.rstrip("/")
	if trimmed.endswith("/hooks/frappe"):
		return trimmed
	return f"{trimmed}/hooks/frappe"


def nudge_paperclip_bridge(reason: str = "signal_updated") -> None:
	"""Best-effort after_commit HTTP POST nudge to the Paperclip bridge (never fails a Frappe tx)."""
	try:
		conf = getattr(frappe, "conf", None) or {}
		target_url = _resolve_bridge_webhook_url(str(conf.get("ism_paperclip_bridge_url") or ""))
		if not target_url:
			return
		secret = str(conf.get("ism_paperclip_webhook_secret") or "").strip()
		clean_reason = (reason or "signal_updated").strip() or "signal_updated"

		def _send_nudge() -> None:
			try:
				body = json.dumps(
					{"reason": clean_reason, "emitted_at": now_datetime().isoformat()},
					separators=(",", ":"),
				).encode("utf-8")
				headers = {"Content-Type": "application/json"}
				if secret:
					digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
					headers["X-ISM-Signature"] = f"sha256={digest}"
				requests.post(
					target_url,
					data=body,
					headers=headers,
					timeout=1.0,
					allow_redirects=False,
				)
			except (requests.RequestException, OSError, ValueError, TypeError) as exc:
				frappe.logger("ism.signals").warning(
					"Paperclip bridge nudge failed (reason=%s, url=%s): %s",
					clean_reason,
					target_url,
					exc,
				)
			except Exception as exc:
				frappe.logger("ism.signals").warning(
					"Unexpected error in Paperclip bridge nudge (reason=%s, url=%s): %s",
					clean_reason,
					target_url,
					exc,
				)

		after_commit = getattr(getattr(frappe, "db", None), "after_commit", None)
		if after_commit is not None and hasattr(after_commit, "add"):
			after_commit.add(_send_nudge)
		else:
			_send_nudge()
	except Exception as exc:
		frappe.logger("ism.signals").warning(
			"Failed to schedule Paperclip bridge nudge (reason=%s): %s",
			reason,
			exc,
		)


def upsert_system_action_item(
	signal_kind: str,
	*,
	title: str,
	details: str = "",
	reference_doctype: str | None = None,
	reference_name: str | None = None,
	dedup_key: str | None = None,
	priority: str | None = None,
	category: str | None = None,
	source: str = "Agent",
	board_event: str | None = None,
	item_code: str | None = None,
	action_payload: dict[str, Any] | None = None,
	reported_by: str | None = None,
	nudge: bool = True,
) -> str | None:
	"""Create or update a deduplicated outbox Shop Action Item and optionally nudge Paperclip bridge."""
	spec = SIGNAL_REGISTRY.get(signal_kind)
	if spec is None:
		raise ValueError(f"Unknown signal_kind: {signal_kind}")
	if not frappe.db.exists("DocType", "Shop Action Item"):
		return None

	clean_title = (title or "").strip()[:140]
	if not clean_title:
		return None

	clean_priority = (priority or "").strip() or spec.default_priority
	if clean_priority not in _VALID_PRIORITIES:
		clean_priority = spec.default_priority
	clean_category = (category or "").strip() or spec.default_category
	clean_source = (source or "").strip() or "Agent"
	clean_details = (details or "").strip() or None
	clean_dedup = (dedup_key or "").strip() or None
	clean_ref_dt = (reference_doctype or "").strip() or None
	clean_ref_name = (reference_name or "").strip() or None
	if not (clean_ref_dt and clean_ref_name):
		clean_ref_dt = None
		clean_ref_name = None
	clean_board_event = (board_event or "").strip() or None
	clean_item_code = (item_code or "").strip() or None

	session_user = getattr(getattr(frappe, "session", None), "user", None)
	resolved_reporter = (reported_by or "").strip() or (
		session_user if session_user and session_user != "Guest" else "Administrator"
	)

	payload_dict = dict(action_payload or {})
	payload_dict["signal_kind"] = signal_kind
	payload_dict.setdefault("owner_role", spec.owner_role)
	payload_dict.setdefault("delivery_mode", spec.delivery_mode)
	payload_json = json.dumps(payload_dict, sort_keys=True, default=str)

	existing_name = None
	if clean_dedup:
		existing_name = frappe.db.get_value(
			"Shop Action Item",
			{"dedup_key": clean_dedup, "status": ["in", ["Open", "In Progress"]]},
			"name",
		)

	if existing_name:
		doc = frappe.get_doc("Shop Action Item", existing_name)
		doc.title = clean_title
		doc.category = clean_category
		doc.priority = clean_priority
		doc.source = clean_source
		doc.reference_doctype = clean_ref_dt
		doc.reference_name = clean_ref_name
		doc.item_code = clean_item_code
		doc.details = clean_details
		if clean_board_event is not None:
			doc.board_event = clean_board_event
		doc.action_payload_json = payload_json
		doc.save(ignore_permissions=True)
		action_name = doc.name
	else:
		doc = frappe.new_doc("Shop Action Item")
		doc.title = clean_title
		doc.category = clean_category
		doc.priority = clean_priority
		doc.status = "Open"
		doc.source = clean_source
		doc.reference_doctype = clean_ref_dt
		doc.reference_name = clean_ref_name
		doc.item_code = clean_item_code
		doc.dedup_key = clean_dedup
		doc.board_event = clean_board_event
		doc.reported_by = resolved_reporter
		doc.details = clean_details
		doc.action_payload_json = payload_json
		doc.insert(ignore_permissions=True)
		action_name = doc.name

	if nudge:
		nudge_paperclip_bridge(reason=signal_kind)
	return action_name


def emit_tech_capture_signal(
	event_doc: Any,
	*,
	ro_name: str,
	text: str = "",
	media_refs: list | None = None,
) -> str | None:
	"""Emit a persisted tech_capture outbox signal for a technician /tech board capture."""
	event_name = (getattr(event_doc, "name", None) or "").strip()
	clean_ro = (ro_name or "").strip()
	if not event_name or not clean_ro:
		return None

	actor_user = (getattr(event_doc, "actor_user", None) or "").strip()
	clean_text = (text or "").strip()
	refs = [dict(r) for r in (media_refs or []) if isinstance(r, dict)]

	if clean_text and refs:
		title = f"Tech capture ({len(refs)} media) on {clean_ro}: {clean_text[:70]}"
	elif refs:
		title = f"Tech media capture ({len(refs)} file(s)) on {clean_ro}"
	elif clean_text:
		title = f"Tech message on {clean_ro}: {clean_text[:80]}"
	else:
		title = f"Tech update on {clean_ro}"

	detail_lines = [f"Repair Order: {clean_ro}", f"Board Event: {event_name}"]
	if actor_user:
		detail_lines.append(f"Technician: {actor_user}")
	if clean_text:
		detail_lines.append(f"Message: {clean_text[:1000]}")
	if refs:
		labels = [str(r.get("filename") or r.get("file_ref") or "media") for r in refs]
		detail_lines.append(f"Media ({len(refs)}): {', '.join(labels[:5])}")

	return upsert_system_action_item(
		"tech_capture",
		title=title,
		details="\n".join(detail_lines),
		reference_doctype="Repair Order",
		reference_name=clean_ro,
		dedup_key=f"tech_capture:{event_name}",
		board_event=event_name,
		action_payload={
			"signal_kind": "tech_capture",
			"event_name": event_name,
			"media_refs": refs,
			"actor_user": actor_user,
		},
		reported_by=actor_user or None,
		nudge=True,
	)


def on_repair_order_inspection_findings(doc: Any, method: str | None = None) -> None:
	"""Doc hook on Repair Order save: emit deduped desk_inspection_findings when Red/Yellow items exist."""
	del method
	try:
		if not doc or not getattr(doc, "name", None):
			return
		if (getattr(doc, "status", None) or "").strip() in _CLOSED_RO_STATUSES:
			return

		inspection_rows = getattr(doc, "inspection_items", None) or []
		findings: list[dict[str, str]] = []
		fail_count = 0
		attention_count = 0
		for row in inspection_rows:
			status = (getattr(row, "status", None) or "").strip()
			if status not in _INSPECTION_ALERT_STATUSES:
				continue
			if status == "Fail":
				fail_count += 1
			else:
				attention_count += 1
			findings.append(
				{
					"description": (getattr(row, "inspection_description", None) or "").strip(),
					"status": status,
					"condition": (getattr(row, "condition", None) or "").strip(),
					"notes": (getattr(row, "notes", None) or "").strip(),
				}
			)

		if not findings:
			return

		digest = _compute_fingerprint({"ro": doc.name, "findings": findings})
		dedup_key = f"desk_inspection:{doc.name}"
		existing_row = frappe.db.get_value(
			"Shop Action Item",
			{"dedup_key": dedup_key, "status": ["in", ["Open", "In Progress"]]},
			["name", "action_payload_json"],
			as_dict=True,
		)
		if existing_row:
			existing_payload = _parse_json_dict(existing_row.get("action_payload_json"))
			if existing_payload.get("findings_digest") == digest:
				return

		summary_parts: list[str] = []
		if fail_count:
			summary_parts.append(f"{fail_count} Red (Fail)")
		if attention_count:
			summary_parts.append(f"{attention_count} Yellow (Attention)")
		title = f"Inspection Findings ({', '.join(summary_parts)}) — {doc.name}"
		lines = [f"Repair Order: {doc.name}"]
		for f in findings[:10]:
			tag = "RED" if f["status"] == "Fail" else "YELLOW"
			extra = " — ".join(part for part in (f["condition"], f["notes"]) if part)
			lines.append(f"- [{tag}] {f['description']}" + (f": {extra}" if extra else ""))
		if len(findings) > 10:
			lines.append(f"(+{len(findings) - 10} more finding(s))")

		upsert_system_action_item(
			"desk_inspection_findings",
			title=title,
			details="\n".join(lines),
			reference_doctype="Repair Order",
			reference_name=doc.name,
			dedup_key=dedup_key,
			priority="High" if fail_count > 0 else "Medium",
			action_payload={
				"findings_digest": digest,
				"fail_count": fail_count,
				"attention_count": attention_count,
				"findings": findings[:20],
			},
			nudge=True,
		)
	except Exception:
		frappe.log_error(
			title=f"Desk Inspection Findings Signal Failed ({getattr(doc, 'name', '')})",
			message=frappe.get_traceback(),
		)


def _infer_outbox_signal_kind(row: dict[str, Any], payload: dict[str, Any]) -> str:
	explicit = str(payload.get("signal_kind") or "").strip()
	if explicit and explicit in SIGNAL_REGISTRY:
		return explicit
	dedup_key = str(row.get("dedup_key") or "").strip().lower()
	for prefix, kind in _DEDUP_PREFIX_TO_KIND:
		if dedup_key.startswith(prefix):
			return kind
	return "manual_action"


def _resolve_manual_owner_role(row: dict[str, Any], payload: dict[str, Any]) -> str:
	explicit_role = str(payload.get("owner_role") or "").strip()
	if explicit_role and explicit_role in _VALID_OWNER_ROLES:
		return explicit_role

	ref_dt = str(row.get("reference_doctype") or "").strip()
	category = str(row.get("category") or "").strip()
	if ref_dt in ("Sales Invoice", "Purchase Invoice", "Payment Entry", "ISM Payment Transaction"):
		return "billing-actor"
	if ref_dt in ("Purchase Order", "Purchase Receipt", "Item"):
		return "parts-actor"
	if category in ("Inventory / Parts", "Reordering"):
		return "parts-actor"
	if category == "Customer Comms":
		return "comms-actor"
	if ref_dt == "Repair Order":
		return "car-worker"
	if ref_dt == "Schedule Entry":
		return "capacity-actor"
	if category == "Quote / Supplement":
		return "car-worker"
	if category == "Shop Floor Discrepancy":
		return "capacity-actor"
	return "intake-router"


def _build_parent_alias_resolver(
	ro_names: set[str],
	se_names: set[str],
) -> tuple[dict[str, list[str]], dict[str, str]]:
	"""Batch-load RO <-> Schedule Entry linkages for parent_key and alias_keys resolution."""
	se_to_ro: dict[str, str] = {}
	ro_to_ses: dict[str, set[str]] = {}

	if se_names and frappe.db.exists("DocType", "Schedule Entry"):
		for row in frappe.get_all(
			"Schedule Entry",
			filters={"name": ["in", sorted(se_names)]},
			fields=["name", "repair_order"],
			limit_page_length=0,
		):
			se_id = str(row.get("name") or "").strip()
			ro_id = str(row.get("repair_order") or "").strip()
			if se_id and ro_id:
				se_to_ro[se_id] = ro_id
				ro_names.add(ro_id)

	if ro_names and frappe.db.exists("DocType", "Schedule Entry"):
		for row in frappe.get_all(
			"Schedule Entry",
			filters={"repair_order": ["in", sorted(ro_names)]},
			fields=["name", "repair_order"],
			limit_page_length=0,
		):
			se_id = str(row.get("name") or "").strip()
			ro_id = str(row.get("repair_order") or "").strip()
			if se_id and ro_id:
				se_to_ro[se_id] = ro_id
				ro_to_ses.setdefault(ro_id, set()).add(se_id)

	ro_aliases: dict[str, list[str]] = {}
	for ro_id in ro_names:
		aliases = [f"RO:{ro_id}"]
		for se_id in sorted(ro_to_ses.get(ro_id, set())):
			aliases.append(f"SE:{se_id}")
		ro_aliases[ro_id] = aliases
	return ro_aliases, se_to_ro


def _make_signal(
	*,
	signal_key: str,
	signal_kind: str,
	origin: str,
	delivery_mode: str,
	owner_role: str,
	parent_key: str,
	alias_keys: list[str],
	title: str,
	details: str,
	priority: str,
	category: str,
	reference_doctype: str | None,
	reference_name: str | None,
	action_item: str | None,
	board_event: str | None,
	media_refs: list[dict[str, Any]],
	fingerprint_basis: dict[str, Any],
	metadata: dict[str, Any],
) -> dict[str, Any]:
	return {
		"signal_key": signal_key,
		"signal_kind": signal_kind,
		"origin": origin,
		"delivery_mode": delivery_mode,
		"owner_role": owner_role,
		"parent_key": parent_key,
		"alias_keys": list(alias_keys),
		"title": title,
		"details": details,
		"priority": priority,
		"category": category,
		"reference_doctype": reference_doctype,
		"reference_name": reference_name,
		"action_item": action_item,
		"board_event": board_event,
		"media_refs": list(media_refs),
		"fingerprint": _compute_fingerprint(fingerprint_basis),
		"metadata": metadata,
	}


def _evaluate_ro_derived_signals(
	active_ros: list[dict[str, Any]],
	schedule_entries: list[dict[str, Any]],
	target_date: str,
	ref_now: datetime,
) -> list[dict[str, Any]]:
	"""Evaluate the 7 live RO operational derived rules from cockpit snapshot data."""
	ro_active_bay: dict[str, str] = {}
	ro_today_booked: set[str] = set()
	for entry in schedule_entries:
		if not isinstance(entry, dict) or str(entry.get("scheduled_date") or "") != target_date:
			continue
		ro_id = entry.get("repair_order")
		st = str(entry.get("status") or "")
		if ro_id and st not in ("Cancelled", "No Show"):
			ro_today_booked.add(str(ro_id))
		if ro_id and st == "In Progress" and entry.get("service_bay"):
			ro_active_bay[str(ro_id)] = str(entry["service_bay"])

	raw_signals: list[dict[str, Any]] = []
	for ro in active_ros:
		if not isinstance(ro, dict):
			continue
		ro_name = str(ro.get("name") or "").strip()
		if not ro_name:
			continue
		ro_status = str(ro.get("status") or "")
		approval_status = str(ro.get("approval_status") or "")
		customer = str(ro.get("customer") or "Customer")
		vehicle = str(ro.get("vehicle_display") or ro.get("vehicle") or "Vehicle")
		parts_summary = ro.get("parts_summary") if isinstance(ro.get("parts_summary"), dict) else {}
		in_bay = (ro.get("vehicle_location") == "In Bay / Being Serviced") or (ro_name in ro_active_bay)

		# 1. quote_needed
		if ro_status in ("Checked In", "Draft Estimate"):
			svc_count = cint(ro.get("total_services") or 0)
			age_min = _minutes_between(ro.get("creation"), ref_now)
			raw_signals.append(
				{
					"signal_key": f"quote_needed:{ro_name}",
					"signal_kind": "quote_needed",
					"ro_name": ro_name,
					"priority": "High",
					"title": f"Build & Send Quote — {ro_name}",
					"details": f"{customer} · {vehicle} · {svc_count} service(s) ({ro_status})",
					"reference_doctype": "Repair Order",
					"reference_name": ro_name,
					"fingerprint_basis": {
						"signal_key": f"quote_needed:{ro_name}",
						"status": ro_status,
						"total_services": svc_count,
					},
					"metadata": {"ro_status": ro_status, "total_services": svc_count, "age_minutes": age_min},
				}
			)

		# 2. quote_cold
		if ro_status == "Pending Authorization":
			wait_min = _minutes_between(ro.get("approval_sent_at") or ro.get("modified"), ref_now)
			if wait_min >= COLD_QUOTE_MINUTES_THRESHOLD:
				prio = "High" if wait_min >= COLD_QUOTE_MINUTES_THRESHOLD * 2 else "Medium"
				raw_signals.append(
					{
						"signal_key": f"quote_cold:{ro_name}",
						"signal_kind": "quote_cold",
						"ro_name": ro_name,
						"priority": prio,
						"title": f"Follow Up Quote — {ro_name}",
						"details": f"{customer} · {vehicle} · {_format_cad(ro.get('grand_total'))} waiting {_format_age(wait_min)}",
						"reference_doctype": "Repair Order",
						"reference_name": ro_name,
						"fingerprint_basis": {
							"signal_key": f"quote_cold:{ro_name}",
							"priority": prio,
							"grand_total": round(flt(ro.get("grand_total")), 2),
							"approval_sent_at": str(ro.get("approval_sent_at") or ""),
						},
						"metadata": {
							"wait_minutes": wait_min,
							"grand_total": flt(ro.get("grand_total"), 2),
						},
					}
				)

		# 3. parts_deficit
		if (
			approval_status in ("Approved", "Partially Approved")
			and ro_status not in ("Work Completed", "Billed / Paid", "Closed / Released", "Cancelled")
			and parts_summary.get("has_uncovered_deficit")
		):
			deficits = parts_summary.get("deficit_items") or []
			uncovered_pairs = sorted(
				(str(d.get("item_code") or ""), round(flt(d.get("uncovered_qty")), 3))
				for d in deficits
				if flt(d.get("uncovered_qty")) > 0
			)
			uncovered_labels = [f"{code} x{qty:g}" for code, qty in uncovered_pairs]
			parts_text = ", ".join(uncovered_labels[:3])
			if len(uncovered_labels) > 3:
				parts_text += f" (+{len(uncovered_labels) - 3} more)"
			prio = "Critical" if (in_bay or ro_name in ro_today_booked) else "High"
			raw_signals.append(
				{
					"signal_key": f"parts_deficit:{ro_name}",
					"signal_kind": "parts_deficit",
					"ro_name": ro_name,
					"priority": prio,
					"title": f"Order Missing Parts — {ro_name}",
					"details": f"{customer} · {vehicle} · Need: {parts_text or 'stock part'}",
					"reference_doctype": "Repair Order",
					"reference_name": ro_name,
					"fingerprint_basis": {
						"signal_key": f"parts_deficit:{ro_name}",
						"priority": prio,
						"uncovered": uncovered_pairs,
					},
					"metadata": {"deficit_items": deficits, "in_bay": in_bay},
				}
			)

		# 4. parts_ready
		if (
			ro_status == "Waiting on Parts"
			and parts_summary.get("all_parts_ready")
			and not cint(ro.get("manual_parts_hold") or 0)
		):
			raw_signals.append(
				{
					"signal_key": f"parts_ready:{ro_name}",
					"signal_kind": "parts_ready",
					"ro_name": ro_name,
					"priority": "High",
					"title": f"Parts Ready: Resume {ro_name}",
					"details": f"{customer} · {vehicle} · Stock covers approved parts",
					"reference_doctype": "Repair Order",
					"reference_name": ro_name,
					"fingerprint_basis": {
						"signal_key": f"parts_ready:{ro_name}",
						"status": ro_status,
						"required_count": cint(parts_summary.get("required_count") or 0),
					},
					"metadata": {"ro_status": ro_status},
				}
			)

		# 5. dead_lift
		if in_bay and ro_status in ("Waiting on Parts", "Pending Authorization"):
			picked_dt = _parse_dt(ro.get("picked_up_at"))
			mod_dt = _parse_dt(ro.get("modified"))
			if picked_dt and mod_dt:
				stall_anchor = picked_dt if picked_dt >= mod_dt else mod_dt
			else:
				stall_anchor = picked_dt or mod_dt
			stalled_min = max(0, int((ref_now - stall_anchor).total_seconds() // 60)) if stall_anchor else 0
			if stalled_min >= DEAD_LIFT_MINUTES_THRESHOLD:
				bay_label = ro_active_bay.get(ro_name) or "Bay"
				raw_signals.append(
					{
						"signal_key": f"dead_lift:{ro_name}",
						"signal_kind": "dead_lift",
						"ro_name": ro_name,
						"priority": "Critical",
						"title": f"Dead Lift ({_format_age(stalled_min)}) — Park {ro_name}",
						"details": f"{bay_label} blocked · {vehicle} · {ro_status}",
						"reference_doctype": "Repair Order",
						"reference_name": ro_name,
						"fingerprint_basis": {
							"signal_key": f"dead_lift:{ro_name}",
							"bay": bay_label,
							"status": ro_status,
						},
						"metadata": {"bay": bay_label, "stalled_minutes": stalled_min, "ro_status": ro_status},
					}
				)

		# 6. unscheduled_ro
		if (
			approval_status in ("Approved", "Partially Approved")
			and ro_status
			not in ("Authorized - In Progress", "Work Completed", "Billed / Paid", "Closed / Released", "Cancelled")
			and cint(ro.get("unscheduled_approved_services") or 0) > 0
			and not ro.get("has_active_or_future_booking")
		):
			unsched = cint(ro.get("unscheduled_approved_services") or 0)
			raw_signals.append(
				{
					"signal_key": f"unscheduled_ro:{ro_name}",
					"signal_kind": "unscheduled_ro",
					"ro_name": ro_name,
					"priority": "Medium",
					"title": f"Schedule Approved RO — {ro_name}",
					"details": f"{customer} · {vehicle} · {unsched} unscheduled service(s)",
					"reference_doctype": "Repair Order",
					"reference_name": ro_name,
					"fingerprint_basis": {
						"signal_key": f"unscheduled_ro:{ro_name}",
						"unscheduled_approved_services": unsched,
						"status": ro_status,
					},
					"metadata": {"unscheduled_approved_services": unsched},
				}
			)

		# 7. checkout_ready
		if ro_status == "Work Completed":
			raw_out = ro.get("outstanding_amount")
			balance = flt(raw_out) if raw_out is not None else flt(ro.get("grand_total"))
			released = cint(ro.get("vehicle_released") or 0)
			if balance > 0.01 or not released:
				raw_signals.append(
					{
						"signal_key": f"checkout_ready:{ro_name}",
						"signal_kind": "checkout_ready",
						"ro_name": ro_name,
						"priority": "Medium",
						"title": f"Checkout & Release — {ro_name}",
						"details": f"{customer} · {vehicle} · Balance {_format_cad(balance)}",
						"reference_doctype": "Repair Order",
						"reference_name": ro_name,
						"fingerprint_basis": {
							"signal_key": f"checkout_ready:{ro_name}",
							"outstanding_amount": round(balance, 2),
							"vehicle_released": released,
						},
						"metadata": {"balance": round(balance, 2), "vehicle_released": released},
					}
				)

	return raw_signals


def _evaluate_overdue_po_signals(target_date: str) -> list[dict[str, Any]]:
	"""Sweep submitted Purchase Orders past schedule_date with per_received < 100."""
	if not frappe.db.exists("DocType", "Purchase Order"):
		return []
	fields = ["name", "supplier", "supplier_name", "schedule_date", "per_received", "grand_total", "status"]
	has_ro_col = frappe.db.has_column("Purchase Order", "repair_order")
	if has_ro_col:
		fields.append("repair_order")

	rows = frappe.get_all(
		"Purchase Order",
		filters={
			"docstatus": 1,
			"status": ["not in", ["Closed", "Cancelled", "Completed"]],
			"schedule_date": ["<", target_date],
			"per_received": ["<", 100],
		},
		fields=fields,
		order_by="schedule_date asc, name asc",
		limit_page_length=200,
	)
	target_d = getdate(target_date)
	results: list[dict[str, Any]] = []
	for po in rows:
		po_name = str(po["name"])
		sched_str = str(po.get("schedule_date") or "")
		overdue_days = max(1, (target_d - getdate(po["schedule_date"])).days) if po.get("schedule_date") else 1
		per_recv = round(flt(po.get("per_received")), 1)
		supplier_label = str(po.get("supplier_name") or po.get("supplier") or "Supplier")
		ro_link = str(po.get("repair_order") or "").strip() if has_ro_col else ""
		results.append(
			{
				"signal_key": f"overdue_po:{po_name}",
				"signal_kind": "overdue_po",
				"ro_name": "",
				"priority": "High",
				"title": f"Overdue PO ({overdue_days}d) — {po_name}",
				"details": (
					f"{supplier_label} · Due {sched_str} · {per_recv}% received"
					+ (f" · Linked {ro_link}" if ro_link else "")
				),
				"reference_doctype": "Purchase Order",
				"reference_name": po_name,
				"fingerprint_basis": {
					"signal_key": f"overdue_po:{po_name}",
					"schedule_date": sched_str,
					"per_received": per_recv,
				},
				"metadata": {
					"supplier": po.get("supplier"),
					"schedule_date": sched_str,
					"overdue_days": overdue_days,
					"per_received": per_recv,
					"repair_order": ro_link or None,
				},
			}
		)
	return results


def _evaluate_low_stock_reorder_signals() -> list[dict[str, Any]]:
	"""Sweep active stock items below warehouse_reorder_level with no open PO coverage."""
	if not (frappe.db.exists("DocType", "Item Reorder") and frappe.db.exists("DocType", "Bin")):
		return []

	reorder_rows = frappe.db.sql(
		"""
		SELECT ir.parent AS item_code,
			   i.item_name,
			   ir.warehouse,
			   ir.warehouse_reorder_level,
			   ir.warehouse_reorder_qty,
			   IFNULL(b.actual_qty, 0) AS actual_qty
		FROM `tabItem Reorder` ir
		INNER JOIN `tabItem` i ON i.name = ir.parent
		LEFT JOIN `tabBin` b ON b.item_code = ir.parent AND b.warehouse = ir.warehouse
		WHERE i.is_stock_item = 1
		  AND IFNULL(i.disabled, 0) = 0
		  AND IFNULL(ir.warehouse_reorder_level, 0) > 0
		  AND IFNULL(b.actual_qty, 0) < ir.warehouse_reorder_level
		ORDER BY ir.parent ASC, ir.warehouse ASC
		""",
		as_dict=True,
	)
	if not reorder_rows:
		return []

	candidate_codes = sorted({str(r["item_code"]) for r in reorder_rows if r.get("item_code")})
	open_po_qty_by_item: dict[str, float] = {}
	if candidate_codes and frappe.db.exists("DocType", "Purchase Order Item"):
		po_rows = frappe.db.sql(
			"""
			SELECT poi.item_code,
				   SUM(GREATEST(IFNULL(poi.qty, 0) - IFNULL(poi.received_qty, 0), 0)) AS open_qty
			FROM `tabPurchase Order Item` poi
			INNER JOIN `tabPurchase Order` po ON po.name = poi.parent
			WHERE po.docstatus = 1
			  AND IFNULL(po.status, '') NOT IN ('Closed', 'Cancelled', 'Completed')
			  AND poi.item_code IN %(codes)s
			GROUP BY poi.item_code
			""",
			{"codes": tuple(candidate_codes)},
			as_dict=True,
		)
		for row in po_rows:
			open_po_qty_by_item[str(row["item_code"])] = flt(row.get("open_qty"))

	grouped: dict[str, list[dict[str, Any]]] = {}
	for row in reorder_rows:
		code = str(row["item_code"])
		if open_po_qty_by_item.get(code, 0.0) > 1e-6:
			continue
		grouped.setdefault(code, []).append(row)

	results: list[dict[str, Any]] = []
	for code, rows in sorted(grouped.items()):
		first = rows[0]
		item_name = str(first.get("item_name") or code)
		total_actual = round(sum(flt(r.get("actual_qty")) for r in rows), 3)
		max_reorder = round(max(flt(r.get("warehouse_reorder_level")) for r in rows), 3)
		suggested_qty = round(sum(flt(r.get("warehouse_reorder_qty")) for r in rows), 3)
		warehouses = [str(r.get("warehouse") or "") for r in rows if r.get("warehouse")]
		results.append(
			{
				"signal_key": f"low_stock_reorder:{code}",
				"signal_kind": "low_stock_reorder",
				"ro_name": "",
				"priority": "Medium",
				"title": f"Low Stock Reorder — {code}",
				"details": (
					f"{item_name} · On hand {total_actual:g} < reorder level {max_reorder:g} "
					f"(no open PO coverage)"
				),
				"reference_doctype": "Item",
				"reference_name": code,
				"fingerprint_basis": {
					"signal_key": f"low_stock_reorder:{code}",
					"actual_qty": total_actual,
					"reorder_level": max_reorder,
				},
				"metadata": {
					"item_code": code,
					"item_name": item_name,
					"actual_qty": total_actual,
					"reorder_level": max_reorder,
					"reorder_qty": suggested_qty,
					"warehouses": warehouses,
				},
			}
		)
	return results


def _evaluate_stranded_draft_ledger_signals(ref_now: datetime) -> list[dict[str, Any]]:
	"""Sweep Draft Sales Invoice, Purchase Invoice, and Payment Entry older than 60 minutes."""
	cutoff = add_to_date(ref_now, minutes=-STRANDED_DRAFT_MINUTES_THRESHOLD)
	results: list[dict[str, Any]] = []

	ledger_specs = (
		("Sales Invoice", "customer", "grand_total"),
		("Purchase Invoice", "supplier", "grand_total"),
		("Payment Entry", "party", "paid_amount"),
	)
	draft_batches: list[tuple[str, str, str, bool, list[dict[str, Any]]]] = []
	draft_si_names: list[str] = []
	draft_pe_names: list[str] = []

	for dt, party_field, amount_field in ledger_specs:
		if not frappe.db.exists("DocType", dt):
			continue
		has_ro_col = frappe.db.has_column(dt, "repair_order")
		fields = ["name", "creation", "modified", party_field, amount_field]
		if has_ro_col:
			fields.append("repair_order")
		rows = frappe.get_all(
			dt,
			filters={"docstatus": 0, "creation": ["<=", cutoff]},
			fields=fields,
			order_by="creation asc, name asc",
			limit_page_length=100,
		)
		if not rows:
			continue
		draft_batches.append((dt, party_field, amount_field, has_ro_col, rows))
		if dt == "Sales Invoice":
			for row in rows:
				if not (has_ro_col and str(row.get("repair_order") or "").strip()):
					draft_si_names.append(str(row["name"]))
		elif dt == "Payment Entry":
			for row in rows:
				if not (has_ro_col and str(row.get("repair_order") or "").strip()):
					draft_pe_names.append(str(row["name"]))

	pe_si_refs: list[tuple[str, str]] = []
	if draft_pe_names and frappe.db.exists("DocType", "Payment Entry Reference"):
		for row in frappe.get_all(
			"Payment Entry Reference",
			filters={"parent": ["in", draft_pe_names], "reference_doctype": "Sales Invoice"},
			fields=["parent", "reference_name"],
			limit_page_length=0,
		):
			if row.get("parent") and row.get("reference_name"):
				pe_si_refs.append((str(row["parent"]), str(row["reference_name"])))

	relevant_si_names = sorted(set(draft_si_names) | {ref_si for _, ref_si in pe_si_refs})
	ro_by_si: dict[str, str] = {}
	if (
		relevant_si_names
		and frappe.db.exists("DocType", "Repair Order")
		and frappe.db.has_column("Repair Order", "sales_invoice")
	):
		for row in frappe.get_all(
			"Repair Order",
			filters={"sales_invoice": ["in", relevant_si_names]},
			fields=["name", "sales_invoice"],
			limit_page_length=0,
		):
			if row.get("sales_invoice"):
				ro_by_si[str(row["sales_invoice"])] = str(row["name"])

	pe_si_links: dict[str, str] = {}
	for parent_pe, ref_si in pe_si_refs:
		if ref_si in ro_by_si:
			pe_si_links[parent_pe] = ro_by_si[ref_si]

	for dt, party_field, amount_field, has_ro_col, rows in draft_batches:
		for row in rows:
			doc_name = str(row["name"])
			ro_name = str(row.get("repair_order") or "").strip() if has_ro_col else ""
			if not ro_name and dt == "Sales Invoice":
				ro_name = ro_by_si.get(doc_name, "")
			elif not ro_name and dt == "Payment Entry":
				ro_name = pe_si_links.get(doc_name, "")
			age_min = _minutes_between(row.get("creation"), ref_now)
			party = str(row.get(party_field) or "Unknown")
			amount = flt(row.get(amount_field), 2)
			results.append(
				{
					"signal_key": f"stranded_draft_ledger:{dt}:{doc_name}",
					"signal_kind": "stranded_draft_ledger",
					"ro_name": ro_name,
					"priority": "Medium",
					"title": f"Stranded Draft {dt} — {doc_name}",
					"details": (
						f"{party} · {_format_cad(amount)} · Draft for {_format_age(age_min)}"
						+ (f" · {ro_name}" if ro_name else "")
					),
					"reference_doctype": dt,
					"reference_name": doc_name,
					"fingerprint_basis": {
						"signal_key": f"stranded_draft_ledger:{dt}:{doc_name}",
						"amount": amount,
						"ro_name": ro_name,
					},
					"metadata": {
						"doctype": dt,
						"party": party,
						"amount": amount,
						"age_minutes": age_min,
						"repair_order": ro_name or None,
					},
				}
			)
	return results


def _evaluate_stale_pending_payment_signals(ref_now: datetime) -> list[dict[str, Any]]:
	"""Sweep Pending/Initiated Square ISM Payment Transactions older than 60 minutes."""
	if not frappe.db.exists("DocType", "ISM Payment Transaction"):
		return []
	cutoff = add_to_date(ref_now, minutes=-STALE_PAYMENT_MINUTES_THRESHOLD)
	rows = frappe.get_all(
		"ISM Payment Transaction",
		filters={"status": ["in", ["Pending", "Initiated"]], "creation": ["<=", cutoff]},
		fields=[
			"name",
			"repair_order",
			"customer",
			"payment_intent",
			"status",
			"amount",
			"square_payment_id",
			"creation",
		],
		order_by="creation asc, name asc",
		limit_page_length=100,
	)
	results: list[dict[str, Any]] = []
	for tx in rows:
		tx_name = str(tx["name"])
		ro_name = str(tx.get("repair_order") or "").strip()
		age_min = _minutes_between(tx.get("creation"), ref_now)
		amount = flt(tx.get("amount"), 2)
		status = str(tx.get("status") or "Pending")
		results.append(
			{
				"signal_key": f"stale_pending_payment:{tx_name}",
				"signal_kind": "stale_pending_payment",
				"ro_name": ro_name,
				"priority": "High",
				"title": f"Stale Pending Square Payment — {tx_name}",
				"details": (
					f"{ro_name or 'No RO'} · {tx.get('payment_intent') or 'Payment'} · "
					f"{_format_cad(amount)} · {status} for {_format_age(age_min)}"
				),
				"reference_doctype": "ISM Payment Transaction",
				"reference_name": tx_name,
				"fingerprint_basis": {
					"signal_key": f"stale_pending_payment:{tx_name}",
					"status": status,
					"amount": amount,
					"square_payment_id": str(tx.get("square_payment_id") or ""),
				},
				"metadata": {
					"transaction": tx_name,
					"repair_order": ro_name or None,
					"payment_intent": tx.get("payment_intent"),
					"status": status,
					"amount": amount,
					"square_payment_id": tx.get("square_payment_id"),
					"age_minutes": age_min,
				},
			}
		)
	return results


def _collect_closed_parent_keys(ref_now: datetime) -> list[str]:
	"""Return RO:<id> and standalone terminal SE:<id> keys closed/cancelled in the last 7 days."""
	cutoff = add_days(ref_now, -CLOSED_PARENT_LOOKBACK_DAYS)
	keys: set[str] = set()

	if frappe.db.exists("DocType", "Repair Order"):
		for row in frappe.get_all(
			"Repair Order",
			filters={"status": ["in", list(_CLOSED_RO_STATUSES)], "modified": [">=", cutoff]},
			fields=["name"],
			limit_page_length=500,
		):
			if row.get("name"):
				keys.add(f"RO:{row['name']}")

	if frappe.db.exists("DocType", "Schedule Entry"):
		for row in frappe.get_all(
			"Schedule Entry",
			filters={"status": ["in", list(_TERMINAL_SE_STATUSES)], "modified": [">=", cutoff]},
			fields=["name", "repair_order"],
			limit_page_length=500,
		):
			if row.get("name") and not (row.get("repair_order") or "").strip():
				keys.add(f"SE:{row['name']}")

	return sorted(keys)


def _fetch_board_event_media_map(event_names: set[str]) -> dict[str, list[dict[str, Any]]]:
	if not event_names or not frappe.db.exists("DocType", "Shop Board Event"):
		return {}
	rows = frappe.get_all(
		"Shop Board Event",
		filters={"name": ["in", sorted(event_names)]},
		fields=["name", "media_attachments"],
		limit_page_length=0,
	)
	out: dict[str, list[dict[str, Any]]] = {}
	for row in rows:
		parsed = [m for m in _parse_json_list(row.get("media_attachments")) if isinstance(m, dict)]
		out[str(row["name"])] = parsed
	return out


def get_open_signals_payload(
	*,
	date: str | None = None,
	limit: int = 200,
) -> dict[str, Any]:
	"""Assemble the unified derived + outbox open signals feed and closed_parent_keys."""
	from ism.api.agent_monitoring import get_cockpit_snapshot as _get_cockpit_snapshot_impl

	snapshot_env = _get_cockpit_snapshot_impl(date=date, include_summary=False)
	snap = snapshot_env.get("data") if isinstance(snapshot_env, dict) else {}
	if not isinstance(snap, dict):
		snap = {}

	target_date = str(snap.get("date") or today())
	ref_now = _parse_dt(snap.get("server_now")) or now_datetime()
	active_ros = snap.get("active_repair_orders") if isinstance(snap.get("active_repair_orders"), list) else []
	schedule_entries = snap.get("schedule_entries") if isinstance(snap.get("schedule_entries"), list) else []
	raw_actions = snap.get("action_items") if isinstance(snap.get("action_items"), list) else []

	derived_raw: list[dict[str, Any]] = []
	derived_raw.extend(_evaluate_ro_derived_signals(active_ros, schedule_entries, target_date, ref_now))
	derived_raw.extend(_evaluate_overdue_po_signals(target_date))
	derived_raw.extend(_evaluate_low_stock_reorder_signals())
	derived_raw.extend(_evaluate_stranded_draft_ledger_signals(ref_now))
	derived_raw.extend(_evaluate_stale_pending_payment_signals(ref_now))

	# Filter open / in-progress unsnoozed outbox items
	open_outbox_rows: list[dict[str, Any]] = []
	for row in raw_actions:
		if not isinstance(row, dict):
			continue
		if str(row.get("status") or "") not in ("Open", "In Progress"):
			continue
		if str(row.get("source") or "") == "Rule Snooze":
			continue
		snooze_dt = _parse_dt(row.get("snoozed_until"))
		if snooze_dt and snooze_dt > ref_now:
			continue
		open_outbox_rows.append(row)

	# Collect all RO and SE references for one batched alias lookup
	ro_names: set[str] = set()
	se_names: set[str] = set()
	fallback_media_events: set[str] = set()

	for d in derived_raw:
		if d.get("ro_name"):
			ro_names.add(str(d["ro_name"]))

	outbox_parsed: list[tuple[dict[str, Any], dict[str, Any], str]] = []
	for row in open_outbox_rows:
		payload = _parse_json_dict(row.get("action_payload_json"))
		kind = _infer_outbox_signal_kind(row, payload)
		outbox_parsed.append((row, payload, kind))
		ref_dt = str(row.get("reference_doctype") or "").strip()
		ref_name = str(row.get("reference_name") or "").strip()
		if ref_dt == "Repair Order" and ref_name:
			ro_names.add(ref_name)
		elif ref_dt == "Schedule Entry" and ref_name:
			se_names.add(ref_name)
		elif payload.get("repair_order"):
			ro_names.add(str(payload["repair_order"]).strip())
		if kind == "tech_capture" and row.get("board_event") and not payload.get("media_refs"):
			fallback_media_events.add(str(row["board_event"]))

	ro_aliases, se_to_ro = _build_parent_alias_resolver(ro_names, se_names)
	event_media_map = _fetch_board_event_media_map(fallback_media_events)

	def _resolve_parent(ro_id: str | None, se_id: str | None = None) -> tuple[str, list[str]]:
		clean_ro = (ro_id or "").strip()
		clean_se = (se_id or "").strip()
		if not clean_ro and clean_se:
			clean_ro = se_to_ro.get(clean_se, "")
		if clean_ro:
			aliases = list(ro_aliases.get(clean_ro, [f"RO:{clean_ro}"]))
			if clean_se and f"SE:{clean_se}" not in aliases:
				aliases.append(f"SE:{clean_se}")
			return f"RO:{clean_ro}", aliases
		if clean_se:
			return f"SE:{clean_se}", [f"SE:{clean_se}"]
		return "", []

	signals: list[dict[str, Any]] = []
	emitted_derived_keys: set[str] = set()

	for d in derived_raw:
		kind = d["signal_kind"]
		spec = SIGNAL_REGISTRY[kind]
		parent_key, alias_keys = _resolve_parent(d.get("ro_name"))
		sig = _make_signal(
			signal_key=d["signal_key"],
			signal_kind=kind,
			origin="derived",
			delivery_mode=spec.delivery_mode,
			owner_role=spec.owner_role,
			parent_key=parent_key,
			alias_keys=alias_keys,
			title=d["title"],
			details=d["details"],
			priority=d["priority"],
			category=spec.default_category,
			reference_doctype=d["reference_doctype"],
			reference_name=d["reference_name"],
			action_item=None,
			board_event=None,
			media_refs=[],
			fingerprint_basis=d["fingerprint_basis"],
			metadata=d["metadata"],
		)
		emitted_derived_keys.add(sig["signal_key"])
		signals.append(sig)

	for row, payload, kind in outbox_parsed:
		sai_name = str(row.get("name") or "").strip()
		signal_key = str(row.get("dedup_key") or "").strip() or f"sai:{sai_name}"
		if signal_key in emitted_derived_keys:
			continue

		spec = SIGNAL_REGISTRY.get(kind, SIGNAL_REGISTRY["manual_action"])
		owner_role = (
			_resolve_manual_owner_role(row, payload)
			if kind == "manual_action"
			else spec.owner_role
		)
		delivery_mode = spec.delivery_mode

		ref_dt = str(row.get("reference_doctype") or "").strip() or None
		ref_name = str(row.get("reference_name") or "").strip() or None
		ro_id = ref_name if ref_dt == "Repair Order" else (str(payload.get("repair_order") or "").strip() or None)
		se_id = ref_name if ref_dt == "Schedule Entry" else None
		parent_key, alias_keys = _resolve_parent(ro_id, se_id)

		board_event = str(row.get("board_event") or payload.get("event_name") or "").strip() or None
		media_refs: list[dict[str, Any]] = []
		if isinstance(payload.get("media_refs"), list):
			media_refs = [dict(m) for m in payload["media_refs"] if isinstance(m, dict)]
		elif kind == "tech_capture" and board_event and board_event in event_media_map:
			media_refs = event_media_map[board_event]

		priority = str(row.get("priority") or "").strip() or spec.default_priority
		if priority not in _VALID_PRIORITIES:
			priority = spec.default_priority
		category = str(row.get("category") or "").strip() or spec.default_category
		title = str(row.get("title") or sai_name)
		details = str(row.get("details") or "").strip()

		metadata = dict(payload)
		metadata.update(
			{
				"source": row.get("source"),
				"status": row.get("status"),
				"item_code": row.get("item_code"),
				"reported_by": row.get("reported_by"),
				"desk_url": row.get("desk_url"),
			}
		)

		signals.append(
			_make_signal(
				signal_key=signal_key,
				signal_kind=kind,
				origin="outbox",
				delivery_mode=delivery_mode,
				owner_role=owner_role,
				parent_key=parent_key,
				alias_keys=alias_keys,
				title=title,
				details=details,
				priority=priority,
				category=category,
				reference_doctype=ref_dt,
				reference_name=ref_name,
				action_item=sai_name,
				board_event=board_event,
				media_refs=media_refs,
				fingerprint_basis={
					"signal_key": signal_key,
					"signal_kind": kind,
					"action_item": sai_name,
					"title": title,
					"details": details,
					"priority": priority,
					"reference_doctype": ref_dt,
					"reference_name": ref_name,
					"board_event": board_event,
					"media_refs": media_refs,
				},
				metadata=metadata,
			)
		)

	signals.sort(
		key=lambda s: (
			0 if s["delivery_mode"] == "task" else 1,
			_PRIORITY_ORDER.get(s["priority"], 9),
			0 if s["origin"] == "outbox" else 1,
			str(s["signal_key"]),
		)
	)
	safe_limit = max(1, min(500, cint(limit or 200)))
	return {
		"date": target_date,
		"generated_at": ref_now.isoformat(),
		"signals": signals[:safe_limit],
		"closed_parent_keys": _collect_closed_parent_keys(ref_now),
	}


__all__ = [
	"COLD_QUOTE_MINUTES_THRESHOLD",
	"DEAD_LIFT_MINUTES_THRESHOLD",
	"SIGNAL_REGISTRY",
	"STALE_PAYMENT_MINUTES_THRESHOLD",
	"STRANDED_DRAFT_MINUTES_THRESHOLD",
	"SignalSpec",
	"emit_tech_capture_signal",
	"get_open_signals_payload",
	"nudge_paperclip_bridge",
	"on_repair_order_inspection_findings",
	"upsert_system_action_item",
]
