# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Derived Active-RO board projections and lock-free realtime sync listeners.

Board thread summaries are computed on read via bounded SQL aggregations over
``Repair Order``, ``Schedule Entry``, ``Shop Board Event``, and ``Shop Action Item``
without persisting a ``Shop Board Thread`` table or taking cross-DocType ``FOR UPDATE``
write locks.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any
from urllib.parse import quote

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from ism.board.contracts import (
	BLOCKED_BOARD_STATUSES,
	CLOSED_RO_STATUSES,
	BoardContractError,
	parse_ro_from_thread_key,
	ro_thread_key,
)
from ism.board.gateways import _get_event_name_by_idempotency_key
from ism.permissions import (
	_get_assigned_employees_for_ro,
	_get_enabled_users_for_employees,
	_is_ro_tech_ready,
	get_realtime_recipients_for_ro,
	is_ro_visible_to_user,
)
from ism.utils.vehicle_display import (
	build_vehicle_display_dict,
	get_vehicle_display_map,
)

_MAX_SAFE_PROJECTION_VERSION = (1 << 48) - 1


def _board_tables_ready() -> bool:
	return bool(
		getattr(frappe, "db", None)
		and frappe.db.table_exists("Repair Order")
		and frappe.db.table_exists("Shop Board Event")
	)


def _truncate(text: str | None, max_len: int = 140) -> str:
	if not text:
		return ""
	cleaned = " ".join(str(text).split())
	if len(cleaned) <= max_len:
		return cleaned
	return cleaned[: max_len - 3].rstrip() + "..."


def _compute_projection_version(
	*,
	board_status: str,
	blocked_reason: str,
	open_action_count: int,
	bay: str | None,
	assigned_technician: str | None,
	title: str,
	vehicle_display: str,
	last_event_name: str | None,
	last_event_at: Any,
	last_event_preview: str,
	exception_event_count: int,
) -> int:
	"""Return a deterministic JS-safe positive integer fingerprint of derived thread state."""
	signature = "|".join(
		(
			board_status,
			blocked_reason,
			str(open_action_count),
			bay or "",
			assigned_technician or "",
			title,
			vehicle_display,
			last_event_name or "",
			str(last_event_at or ""),
			last_event_preview,
			str(exception_event_count),
		)
	)
	digest = int(hashlib.blake2b(signature.encode("utf-8"), digest_size=6).hexdigest(), 16)
	return (digest % _MAX_SAFE_PROJECTION_VERSION) + 1


def ensure_thread_for_ro(ro_name: str) -> str:
	"""Validate ``ro_name`` exists as a Repair Order and return canonical ``RO:<ro_name>`` key."""
	thread_key = ro_thread_key(ro_name)
	canonical_ro = parse_ro_from_thread_key(thread_key)
	if not canonical_ro:
		raise BoardContractError(f"Invalid Repair Order name: {ro_name!r}.")

	if not frappe.db.exists("Repair Order", canonical_ro):
		frappe.throw(
			_("Repair Order {0} does not exist.").format(canonical_ro),
			frappe.DoesNotExistError,
		)
	return thread_key


def resolve_thread_key(thread_key: str | None = None, repair_order: str | None = None) -> str:
	"""Accept ONLY ``RO:<ro_name>`` or a valid ``Repair Order`` name; reject all non-RO keys."""
	if thread_key is not None and isinstance(thread_key, str) and thread_key.strip():
		key = thread_key.strip()
		if key.upper().startswith("SHOP:"):
			raise BoardContractError(
				f"Legacy singleton board thread '{key}' is no longer supported. Only RO:<repair_order> threads are allowed."
			)
		ro_from_key = parse_ro_from_thread_key(key)
		if ro_from_key:
			return ensure_thread_for_ro(ro_from_key)
		if frappe.db.exists("Repair Order", key):
			return ensure_thread_for_ro(key)
		raise BoardContractError(
			f"Invalid Shop Board thread_key '{key}'. Expected 'RO:<repair_order>' or a valid Repair Order name."
		)

	if repair_order is not None and isinstance(repair_order, str) and repair_order.strip():
		ro_clean = repair_order.strip()
		if ro_clean.upper().startswith("SHOP:"):
			raise BoardContractError(
				f"Legacy singleton board thread '{ro_clean}' is not a valid Repair Order."
			)
		return ensure_thread_for_ro(ro_clean)

	raise BoardContractError("Either thread_key (RO:<repair_order>) or repair_order is required.")


def _derive_ro_board_status(
	ro: dict[str, Any],
	open_action_count: int,
) -> tuple[str, str]:
	"""Derive deterministic Andon board_status and blocked_reason for a Repair Order thread."""
	ro_status = ro.get("status") or ""
	approval_status = ro.get("approval_status") or ""
	manual_parts_hold = cint(ro.get("manual_parts_hold") or 0)

	if ro_status in CLOSED_RO_STATUSES:
		return "CLOSED", ""

	if ro_status == "Waiting on Parts" or manual_parts_hold == 1:
		return "BLOCKED_PARTS", "Waiting on Parts"

	if open_action_count > 0:
		label = f"{open_action_count} open action item" + ("s" if open_action_count != 1 else "")
		return "NEEDS_ACTION", label

	if approval_status == "Pending Approval" or ro_status == "Pending Authorization":
		return "WAITING_CUSTOMER", "Waiting on Customer Approval"

	return "ACTIVE", ""


def _fetch_schedule_assignments_batch(ro_names: list[str]) -> dict[str, dict[str, Any]]:
	"""Return latest non-cancelled Schedule Entry bay & technician for each RO in a single query."""
	if not ro_names or not frappe.db.table_exists("Schedule Entry"):
		return {}
	rows = frappe.db.sql(
		"""
		SELECT `repair_order`, `service_bay`, `assigned_technician`
		FROM `tabSchedule Entry`
		WHERE `repair_order` IN %s
		  AND IFNULL(`status`, '') NOT IN ('Cancelled', 'No Show')
		ORDER BY `scheduled_date` DESC, `scheduled_time` DESC, `modified` DESC
		""",
		(tuple(ro_names),),
		as_dict=True,
	)
	assignments: dict[str, dict[str, Any]] = {}
	for row in rows:
		ro_id = row.get("repair_order")
		if ro_id and ro_id not in assignments:
			assignments[str(ro_id)] = row
	return assignments


def _fetch_open_action_aggregates_batch(ro_names: list[str]) -> dict[str, dict[str, Any]]:
	"""Aggregate open actionable Shop Action Items per Repair Order (lock-free)."""
	if not ro_names or not frappe.db.table_exists("Shop Action Item"):
		return {}
	now_ts = now_datetime()
	rows = frappe.db.sql(
		"""
		SELECT `reference_name` AS `repair_order`,
		       COUNT(*) AS `open_action_count`,
		       MIN(`creation`) AS `earliest_open_action_at`
		FROM `tabShop Action Item`
		WHERE `reference_doctype` = 'Repair Order'
		  AND `reference_name` IN %s
		  AND `status` IN ('Open', 'In Progress')
		  AND IFNULL(`source`, '') != 'Rule Snooze'
		  AND (`snoozed_until` IS NULL OR `snoozed_until` <= %s)
		  AND IFNULL(`dedup_key`, '') NOT LIKE 'portal:pin:%%'
		  AND IFNULL(`dedup_key`, '') NOT LIKE 'portal:phone_key:%%'
		  AND IFNULL(`dedup_key`, '') NOT LIKE 'square:payment:%%'
		  AND IFNULL(`dedup_key`, '') NOT LIKE 'square:payment_received:%%'
		GROUP BY `reference_name`
		""",
		(tuple(ro_names), now_ts),
		as_dict=True,
	)
	return {str(r["repair_order"]): r for r in rows if r.get("repair_order")}


def _fetch_board_event_aggregates_batch(ro_names: list[str]) -> dict[str, dict[str, Any]]:
	"""Return non-STATE_MUTATION event count and latest event per Repair Order (lock-free)."""
	if not ro_names or not frappe.db.table_exists("Shop Board Event"):
		return {}
	ro_tuple = tuple(ro_names)
	rows = frappe.db.sql(
		"""
		SELECT e.`repair_order`,
		       e.`name` AS `last_event_name`,
		       e.`event_timestamp`,
		       e.`creation`,
		       e.`body_text`,
		       e.`payload_type`,
		       latest.`cnt` AS `exception_event_count`
		FROM `tabShop Board Event` e
		INNER JOIN (
			SELECT `repair_order`,
			       COUNT(*) AS `cnt`,
			       MAX(`event_timestamp`) AS `max_ts`
			FROM `tabShop Board Event`
			WHERE `repair_order` IN %s
			  AND IFNULL(`payload_type`, '') != 'STATE_MUTATION'
			GROUP BY `repair_order`
		) latest
		  ON latest.`repair_order` = e.`repair_order`
		 AND latest.`max_ts` <=> e.`event_timestamp`
		WHERE e.`repair_order` IN %s
		  AND IFNULL(e.`payload_type`, '') != 'STATE_MUTATION'
		ORDER BY e.`event_timestamp` DESC, e.`creation` DESC, e.`name` DESC
		""",
		(ro_tuple, ro_tuple),
		as_dict=True,
	)
	aggregates: dict[str, dict[str, Any]] = {}
	for row in rows:
		ro_id = row.get("repair_order")
		if ro_id and ro_id not in aggregates:
			aggregates[str(ro_id)] = row
	return aggregates


def _fetch_ro_rows_batch(
	ro_names: list[str],
	*,
	lock_in_share_mode: bool = False,
) -> list[dict[str, Any]]:
	if not ro_names or not frappe.db.table_exists("Repair Order"):
		return []
	ro_tuple = tuple(ro_names)
	if lock_in_share_mode:
		return frappe.db.sql(
			"""
			SELECT `name`, `customer`, `vehicle`, `vehicle_display`, `status`,
			       `approval_status`, `manual_parts_hold`, `creation`, `modified`
			FROM `tabRepair Order`
			WHERE `name` IN %s
			LOCK IN SHARE MODE
			""",
			(ro_tuple,),
			as_dict=True,
		)
	return frappe.db.sql(
		"""
		SELECT `name`, `customer`, `vehicle`, `vehicle_display`, `status`,
		       `approval_status`, `manual_parts_hold`, `creation`, `modified`
		FROM `tabRepair Order`
		WHERE `name` IN %s
		""",
		(ro_tuple,),
		as_dict=True,
	)


def compute_thread_projections_for_ros(
	ro_names: list[str],
	*,
	ro_rows: list[dict[str, Any]] | None = None,
	lock_in_share_mode: bool = False,
) -> dict[str, dict[str, Any]]:
	"""Compute derived Active-RO board thread projections for a batch of Repair Orders."""
	unique_ros = list(dict.fromkeys(str(r).strip() for r in (ro_names or []) if r and str(r).strip()))
	if not unique_ros:
		return {}

	resolved_ro_rows = (
		list(ro_rows)
		if ro_rows is not None
		else _fetch_ro_rows_batch(unique_ros, lock_in_share_mode=lock_in_share_mode)
	)
	if not resolved_ro_rows:
		return {}

	present_ros = [str(r["name"]) for r in resolved_ro_rows if r.get("name")]
	if not present_ros:
		return {}

	vehicle_names = [str(r["vehicle"]) for r in resolved_ro_rows if r.get("vehicle")]
	vehicle_map = get_vehicle_display_map(vehicle_names) if vehicle_names else {}
	schedule_map = _fetch_schedule_assignments_batch(present_ros)
	action_map = _fetch_open_action_aggregates_batch(present_ros)
	event_map = _fetch_board_event_aggregates_batch(present_ros)

	projections: dict[str, dict[str, Any]] = {}
	for ro in resolved_ro_rows:
		ro_name = str(ro.get("name") or "").strip()
		if not ro_name:
			continue
		thread_key = ro_thread_key(ro_name)
		vehicle_name = ro.get("vehicle") or None
		stored_display = ro.get("vehicle_display") or ""
		v_info = (
			vehicle_map.get(vehicle_name)
			if vehicle_name and vehicle_name in vehicle_map
			else build_vehicle_display_dict(
				{"name": vehicle_name} if vehicle_name else None,
				fallback=stored_display or vehicle_name,
			)
		)
		vehicle_display = v_info.get("display") or stored_display or ""
		vin = v_info.get("vin") or None

		sched = schedule_map.get(ro_name) or {}
		bay = sched.get("service_bay") or None
		assigned_technician = sched.get("assigned_technician") or None

		title_parts = [ro_name]
		if vehicle_display:
			title_parts.append(vehicle_display)
		if bay:
			title_parts.append(bay)
		title = _truncate(" · ".join(title_parts), 140)

		action_info = action_map.get(ro_name) or {}
		open_action_count = cint(action_info.get("open_action_count") or 0)
		board_status, blocked_reason = _derive_ro_board_status(ro, open_action_count)

		if board_status in BLOCKED_BOARD_STATUSES:
			if board_status == "NEEDS_ACTION" and action_info.get("earliest_open_action_at"):
				blocked_since = action_info["earliest_open_action_at"]
			else:
				blocked_since = ro.get("modified") or ro.get("creation")
		else:
			blocked_since = None

		ev_info = event_map.get(ro_name) or {}
		last_event_name = ev_info.get("last_event_name") or None
		last_event_at = ev_info.get("event_timestamp") or None
		preview_src = ev_info.get("body_text") or ev_info.get("payload_type") or ""
		last_event_preview = _truncate(preview_src, 140) if ev_info else ""
		exception_event_count = cint(ev_info.get("exception_event_count") or 0)

		projection_version = _compute_projection_version(
			board_status=board_status,
			blocked_reason=blocked_reason,
			open_action_count=open_action_count,
			bay=bay,
			assigned_technician=assigned_technician,
			title=title,
			vehicle_display=vehicle_display,
			last_event_name=last_event_name,
			last_event_at=last_event_at,
			last_event_preview=last_event_preview,
			exception_event_count=exception_event_count,
		)

		projections[ro_name] = {
			"name": thread_key,
			"thread_key": thread_key,
			"thread_id": thread_key,
			"title": title,
			"repair_order": ro_name,
			"vehicle": vehicle_name,
			"vin": vin,
			"vehicle_display": vehicle_display,
			"vehicle_compact_display": v_info.get("compact_display") or vehicle_display,
			"vehicle_year": v_info.get("model_year"),
			"vehicle_model": v_info.get("model"),
			"color": v_info.get("color"),
			"vehicle_color": v_info.get("color"),
			"license_plate": v_info.get("license_plate"),
			"vehicle_info": v_info,
			"customer": ro.get("customer") or None,
			"bay": bay,
			"assigned_technician": assigned_technician,
			"board_status": board_status,
			"blocked_reason": blocked_reason,
			"blocked_since": str(blocked_since) if blocked_since else None,
			"open_action_count": open_action_count,
			"exception_event_count": exception_event_count,
			"last_event_at": str(last_event_at) if last_event_at else None,
			"last_event_preview": last_event_preview,
			"projection_version": projection_version,
			"board_url": f"/tech?ro={quote(ro_name, safe='')}&view=board",
			"_ro_modified": str(ro.get("modified") or ro.get("creation") or ""),
		}

	return projections


def _strip_internal_fields(payload: dict[str, Any]) -> dict[str, Any]:
	clean = dict(payload)
	clean.pop("_ro_modified", None)
	return clean


def get_thread_projection(
	thread_key: str,
	*,
	lock_in_share_mode: bool = False,
) -> dict[str, Any]:
	"""Derive the current thread projection for a single Repair Order (read-only)."""
	canonical_key = resolve_thread_key(thread_key=thread_key)
	ro_name = parse_ro_from_thread_key(canonical_key)
	if not ro_name:
		raise BoardContractError(f"Invalid Shop Board thread_key '{thread_key}'.")

	proj_map = compute_thread_projections_for_ros([ro_name], lock_in_share_mode=lock_in_share_mode)
	proj = proj_map.get(ro_name)
	if not proj:
		frappe.throw(
			_("Repair Order {0} does not exist.").format(ro_name),
			frappe.DoesNotExistError,
		)
	return _strip_internal_fields(proj)


def publish_thread_projection(payload: dict[str, Any]) -> None:
	"""Publish a derived Active-RO projection to Repair Order doc room and eligible user rooms."""
	ro_name = (payload.get("repair_order") or "").strip()
	if not ro_name:
		return
	frappe.publish_realtime(
		"ism_board_projection",
		payload,
		doctype="Repair Order",
		docname=ro_name,
		after_commit=True,
	)
	for recipient in get_realtime_recipients_for_ro(ro_name):
		frappe.publish_realtime(
			"ism_board_thread_summary",
			payload,
			user=recipient,
			after_commit=True,
		)


def recompute_thread_projection(thread_key: str, *, publish: bool = True) -> dict[str, Any]:
	"""Deterministically derive an active-RO thread's Andon projection and optionally publish realtime.

	Lock-free and write-free: never acquires ``FOR UPDATE`` or mutates MariaDB.
	"""
	payload = get_thread_projection(thread_key)
	if publish:
		publish_thread_projection(payload)
	return payload


def _publish_tech_queue_update_for_ro(doc: Any) -> None:
	"""Notify affected technicians' user rooms when an RO enters, leaves, or updates within tech eligibility."""
	before = doc.get_doc_before_save() if hasattr(doc, "get_doc_before_save") else None
	prev_ready = _is_ro_tech_ready(before) if before else False
	curr_ready = _is_ro_tech_ready(doc)

	# Never emit realtime pings to technicians while an RO remains unapproved or on parts hold.
	if not (curr_ready or prev_ready):
		return

	affected_emps: set[str] = set(_get_assigned_employees_for_ro(doc.name))
	for row in getattr(doc, "services", None) or []:
		emp = (getattr(row, "assigned_technician", None) or "").strip()
		if emp:
			affected_emps.add(emp)
	if before is not None:
		for row in getattr(before, "services", None) or []:
			emp = (getattr(row, "assigned_technician", None) or "").strip()
			if emp:
				affected_emps.add(emp)

	if not affected_emps:
		return

	for user_id in sorted(_get_enabled_users_for_employees(affected_emps)):
		frappe.publish_realtime(
			"ism_tech_queue_updated",
			{
				"kind": "REPAIR_ORDER",
				"repair_order": doc.name,
				"eligible": is_ro_visible_to_user(doc.name, user=user_id),
				"reason": "repair_order_updated",
			},
			user=user_id,
			after_commit=True,
		)


def _publish_tech_queue_update_for_schedule_entry(doc: Any, before: Any = None) -> None:
	"""Notify previous and current assigned technicians when a Schedule Entry changes or is superseded by an RO."""
	curr_tech = (doc.get("assigned_technician") or "").strip()
	prev_tech = (before.get("assigned_technician") or "").strip() if before else ""
	affected_emps = {emp for emp in (curr_tech, prev_tech) if emp}
	if not affected_emps:
		return

	current_ro = (doc.get("repair_order") or "").strip() or None
	for user_id in sorted(_get_enabled_users_for_employees(affected_emps)):
		ro_eligible = bool(current_ro and is_ro_visible_to_user(current_ro, user=user_id))
		frappe.publish_realtime(
			"ism_tech_queue_updated",
			{
				"kind": "SCHEDULE_ENTRY",
				"schedule_entry": doc.name,
				"superseded_by_ro": current_ro,
				"ro_eligible": ro_eligible,
				"reason": "schedule_entry_updated",
			},
			user=user_id,
			after_commit=True,
		)


def on_repair_order_update(doc: Any, method: str | None = None) -> None:
	"""Publish derived board projection realtime update and notify affected technicians when RO changes."""
	del method
	if _board_tables_ready() and getattr(doc, "name", None) and frappe.db.exists("Repair Order", doc.name):
		recompute_thread_projection(ro_thread_key(doc.name), publish=True)
	_publish_tech_queue_update_for_ro(doc)


def on_schedule_entry_update(doc: Any, method: str | None = None) -> None:
	"""Publish derived board projection update for linked RO(s) and notify affected tech queues."""
	del method
	before = doc.get_doc_before_save() if hasattr(doc, "get_doc_before_save") else None

	if _board_tables_ready():
		affected_ros: list[str] = []
		current_ro = doc.get("repair_order")
		if current_ro and frappe.db.exists("Repair Order", current_ro):
			affected_ros.append(str(current_ro))

		prev_ro = before.get("repair_order") if before else None
		if prev_ro and prev_ro != current_ro and frappe.db.exists("Repair Order", prev_ro):
			affected_ros.append(str(prev_ro))

		for ro_name in affected_ros:
			recompute_thread_projection(ro_thread_key(ro_name), publish=True)

	_publish_tech_queue_update_for_schedule_entry(doc, before=before)


def project_external_domain_event(
	event_type: str,
	payload: dict[str, Any],
	*,
	idempotency_key: str | None = None,
) -> str | None:
	"""Project an external/Track A domain event strictly onto an existing Repair Order.

	Returns ``None`` cleanly for non-RO events (e.g. unlinked provisional bookings stay in
	``Shop Action Item`` for ``/cockpit`` and Agent OS without creating any board event).
	"""
	if not _board_tables_ready():
		return None

	clean_idem = (
		idempotency_key.strip() if isinstance(idempotency_key, str) and idempotency_key.strip() else None
	)
	if clean_idem:
		existing = frappe.db.get_value("Shop Board Event", {"idempotency_key": clean_idem}, "name")
		if existing:
			return existing

	data = dict(payload or {})
	target_ro: str | None = None

	explicit_key = data.get("thread_key")
	if isinstance(explicit_key, str) and explicit_key.strip():
		ro_candidate = parse_ro_from_thread_key(explicit_key.strip())
		if ro_candidate and frappe.db.exists("Repair Order", ro_candidate):
			target_ro = ro_candidate
		else:
			return None
	elif data.get("repair_order") and frappe.db.exists("Repair Order", data["repair_order"]):
		target_ro = str(data["repair_order"]).strip()
	elif data.get("schedule_entry"):
		linked_ro = frappe.db.get_value("Schedule Entry", data["schedule_entry"], "repair_order")
		if linked_ro and frappe.db.exists("Repair Order", linked_ro):
			target_ro = str(linked_ro).strip()
		else:
			return None
	else:
		return None

	if not target_ro:
		return None

	target_thread_key = ensure_thread_for_ro(target_ro)

	summary = data.get("summary") or data.get("title") or event_type
	details = data.get("details")
	body_text = str(summary)
	if details:
		body_text = f"{body_text}\n{details}"

	metadata = {"event_type": event_type, **data}
	vehicle_name = frappe.db.get_value("Repair Order", target_ro, "vehicle")
	if vehicle_name:
		v_info = get_vehicle_display_map([vehicle_name]).get(vehicle_name)
		if isinstance(v_info, dict):
			metadata.setdefault("vehicle_display", v_info.get("display") or "")
			metadata.setdefault("vehicle_compact_display", v_info.get("compact_display") or "")
			metadata.setdefault("vehicle_year", v_info.get("model_year"))
			metadata.setdefault("vehicle_model", v_info.get("model"))
			metadata.setdefault("vehicle_color", v_info.get("color"))
			metadata.setdefault("license_plate", v_info.get("license_plate"))
			metadata.setdefault("vehicle_info", v_info)

	try:
		ev = frappe.get_doc(
			{
				"doctype": "Shop Board Event",
				"repair_order": target_ro,
				"event_timestamp": now_datetime(),
				"actor_type": "SYSTEM",
				"intent_tag": event_type,
				"payload_type": "STATE_MUTATION",
				"body_text": body_text,
				"metadata_json": json.dumps(metadata, default=str),
				"idempotency_key": clean_idem,
			}
		)
		ev.insert(ignore_permissions=True)
	except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
		if clean_idem:
			return _get_event_name_by_idempotency_key(clean_idem, lock_in_share_mode=True)
		return None

	recompute_thread_projection(target_thread_key, publish=True)
	return ev.name


def _publish_ro_projection_for_action_item(doc: Any) -> None:
	"""Publish a lock-free realtime projection update when an RO-linked Shop Action Item changes."""
	if not _board_tables_ready():
		return
	if getattr(doc, "reference_doctype", None) != "Repair Order":
		return
	ro_name = (getattr(doc, "reference_name", None) or "").strip()
	if not ro_name or not frappe.db.exists("Repair Order", ro_name):
		return
	thread_key = ro_thread_key(ro_name)
	try:
		recompute_thread_projection(thread_key, publish=True)
	except Exception:
		frappe.log_error(
			title=f"Shop Board Projection Broadcast Failed ({thread_key})",
			message=frappe.get_traceback(),
		)


def on_shop_action_item_after_insert(doc: Any, method: str | None = None) -> None:
	"""Broadcast derived RO Andon badge update when an action item is created (lock-free)."""
	del method
	_publish_ro_projection_for_action_item(doc)


def on_shop_action_item_on_update(doc: Any, method: str | None = None) -> None:
	"""Broadcast derived RO Andon badge update when an action item changes (lock-free)."""
	del method
	_publish_ro_projection_for_action_item(doc)


__all__ = [
	"compute_thread_projections_for_ros",
	"ensure_thread_for_ro",
	"get_thread_projection",
	"on_repair_order_update",
	"on_schedule_entry_update",
	"on_shop_action_item_after_insert",
	"on_shop_action_item_on_update",
	"project_external_domain_event",
	"publish_thread_projection",
	"recompute_thread_projection",
	"resolve_thread_key",
]
