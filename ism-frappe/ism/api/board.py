# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Whitelisted REST API facade for Active-RO Shop Comms (/tech) & Cockpit (/cockpit)."""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime

from ism.api._validation import (
	coerce_bool,
	escape_like,
	optional_int,
	optional_str,
	parse_json_arg,
	require_str,
)
from ism.api.agent_serializers import build_ro_urls
from ism.board import cockpit_view, media_storage
from ism.board.contracts import (
	BOARD_STATUSES,
	CAPTURE_LOCKED_RO_STATUSES,
	parse_ro_from_thread_key,
)
from ism.board.gateways import (
	_as_system_user,
	_publish_board_event,
	assert_can_manage_board_actions,
	assert_can_manage_media_storage,
	resolve_actor_role,
)
from ism.board.projections import (
	recompute_thread_projection,
	resolve_thread_key,
)
from ism.board.serializers import (
	_parse_json_safe,
	_serialize_event,
	_serialize_thread,
)
from ism.permissions import (
	assert_can_access_ro,
	get_eligible_ro_names_for_employee,
	get_employee_for_user,
)
from ism.utils.vehicle_display import (
	build_vehicle_display_dict,
	get_vehicle_display_map,
)


def _get_event_fields() -> list[str]:
	return [
		"name",
		"thread",
		"thread_type",
		"repair_order",
		"event_timestamp",
		"creation",
		"actor_type",
		"actor_user",
		"intent_tag",
		"payload_type",
		"target_role",
		"body_text",
		"transcript",
		"confidence_score",
		"metadata_json",
		"media_attachments",
		"parent_event",
		"idempotency_key",
		"ai_status",
	]


def _fetch_exception_counts_map(thread_keys: list[str]) -> dict[str, int]:
	unique_keys = list(dict.fromkeys(k for k in thread_keys if k))
	if not unique_keys:
		return {}
	rows = frappe.db.sql(
		"""
		SELECT thread, COUNT(*) AS cnt
		FROM `tabShop Board Event`
		WHERE thread IN %s
		  AND IFNULL(payload_type, '') NOT IN ('STATE_MUTATION', 'ACTION_CARD')
		GROUP BY thread
		""",
		(tuple(unique_keys),),
		as_dict=True,
	)
	return {str(r["thread"]): cint(r["cnt"]) for r in rows if r.get("thread")}


def _get_ro_pin_state_safe(repair_order: str | None) -> dict[str, Any]:
	"""Seam 6 soft import: return non-sensitive PIN state for a Repair Order, never plaintext PIN."""
	absent_state = {
		"pin_feature_installed": False,
		"status": "Not Prompted",
		"has_pin": False,
		"can_reveal": False,
	}
	if not repair_order:
		return absent_state

	try:
		from ism.portal.pin_vault import get_ro_pin_state
	except ImportError:
		return absent_state

	state = get_ro_pin_state(repair_order)
	if not isinstance(state, dict):
		return absent_state

	result = dict(state)
	result.pop("pin", None)
	result.pop("plaintext_pin", None)
	result.setdefault("repair_order", repair_order)
	result.setdefault("pin_feature_installed", True)
	result.setdefault("status", "Not Prompted")
	result.setdefault("has_pin", False)
	result.setdefault("can_reveal", False)
	return result


def _get_ro_phone_key_state_safe(repair_order: str | None) -> dict[str, Any]:
	"""Soft import: return non-sensitive Tesla Phone Key state for Advisors/Managers, never invite_url."""
	absent_state = {
		"phone_key_feature_installed": False,
		"status": "Not Provided",
		"has_phone_key": False,
		"can_reveal": False,
	}
	if not repair_order:
		return absent_state

	try:
		from ism.portal.phone_key_vault import get_ro_phone_key_state
	except ImportError:
		return absent_state

	state = get_ro_phone_key_state(repair_order)
	if not isinstance(state, dict):
		return absent_state

	result = dict(state)
	result.pop("invite_url", None)
	result.pop("tesla_phone_key_url", None)
	result.setdefault("repair_order", repair_order)
	result.setdefault("phone_key_feature_installed", True)
	result.setdefault("status", "Not Provided")
	result.setdefault("has_phone_key", False)
	result.setdefault("can_reveal", False)
	return result


def _get_ro_summary(
	repair_order: str | None,
	include_pricing: bool = True,
) -> dict[str, Any] | None:
	if not repair_order or not frappe.db.exists("Repair Order", repair_order):
		return None
	fields = [
		"name",
		"status",
		"approval_status",
		"customer",
		"vehicle",
		"odometer_in",
		"odometer_out",
		"progress_percent",
		"manual_parts_hold",
		"vehicle_location",
	]
	if include_pricing:
		fields.extend(["payment_status", "grand_total", "deposit_amount", "outstanding_amount"])
	ro = frappe.db.get_value(
		"Repair Order",
		repair_order,
		fields,
		as_dict=True,
	)
	if not ro:
		return None
	v_info = (
		get_vehicle_display_map([ro.vehicle]).get(ro.vehicle)
		if ro.vehicle
		else build_vehicle_display_dict(None)
	) or build_vehicle_display_dict(None, fallback=ro.vehicle)

	svc_rows = frappe.get_all(
		"Repair Order Service",
		filters={"parent": ro.name, "parenttype": "Repair Order", "status": "Approved"},
		fields=["is_completed"],
	)
	approved_count = len(svc_rows)
	completed_count = sum(1 for s in svc_rows if cint(s.get("is_completed")))

	summary: dict[str, Any] = {
		"name": ro.name,
		"status": ro.status,
		"approval_status": ro.approval_status,
		"customer": ro.customer,
		"vehicle": ro.vehicle,
		"vehicle_display": v_info.get("display") or "",
		"vehicle_compact_display": v_info.get("compact_display") or "",
		"vehicle_color": v_info.get("color") or "",
		"license_plate": v_info.get("license_plate") or "",
		"vehicle_info": v_info,
		"odometer_in": ro.odometer_in,
		"odometer_out": ro.odometer_out,
		"approved_count": approved_count,
		"completed_count": completed_count,
		"progress_percent": flt(ro.progress_percent, 1),
		"manual_parts_hold": cint(ro.manual_parts_hold),
		"vehicle_location": ro.vehicle_location,
		"urls": build_ro_urls(ro.name),
	}
	if include_pricing:
		summary.update(
			{
				"payment_status": ro.payment_status,
				"grand_total": flt(ro.grand_total, 2),
				"deposit_amount": flt(ro.deposit_amount, 2),
				"outstanding_amount": flt(ro.outstanding_amount, 2),
			}
		)
	return summary


def _compute_capture_lock(ro_status: str | None) -> tuple[bool, str]:
	status = (ro_status or "").strip()
	if status in CAPTURE_LOCKED_RO_STATUSES:
		return False, f"Repair Order is {status} — thread is read-only."
	return True, ""


def _get_bound_request():
	try:
		req = getattr(frappe, "request", None)
		if req is None:
			return None
		getattr(req, "headers", None)
		return req
	except RuntimeError:
		return None


def _extract_uploaded_files() -> list[tuple[str, str, bytes]]:
	req = _get_bound_request()
	files_dict = getattr(req, "files", None) if req is not None else None
	if not files_dict:
		return []
	collected: list[tuple[str, str, bytes]] = []
	for field_key in files_dict.keys():
		for storage in files_dict.getlist(field_key):
			if storage is None:
				continue
			data_bytes = storage.read()
			if not data_bytes:
				continue
			collected.append(
				(
					getattr(storage, "filename", None) or "upload.bin",
					getattr(storage, "content_type", None) or getattr(storage, "mimetype", None) or "",
					data_bytes,
				)
			)
	return collected


# ---------------------------------------------------------------------------
# Whitelisted Shop Board Endpoints (Active-RO Only)
# ---------------------------------------------------------------------------


@frappe.whitelist(methods=["GET", "POST"])
def list_board_threads(
	status: str | None = "OPEN",
	assigned_only: Any = False,
	query: str | None = None,
	limit: int = 50,
) -> dict[str, Any]:
	"""List Active-RO Shop Board Threads (REPAIR_ORDER only; defaults to status='OPEN')."""
	actor_role = resolve_actor_role()
	caller_user = frappe.session.user

	safe_limit = optional_int(limit, "limit", min_val=1, max_val=200, default=50)
	clean_status = optional_str(status, "status") or "OPEN"
	only_assigned = coerce_bool(assigned_only, default=False)
	clean_query = optional_str(query, "query")

	conditions: list[str] = ["thread_type = 'REPAIR_ORDER'"]
	values: list[Any] = []

	status_upper = clean_status.upper()
	if status_upper != "ALL":
		if status_upper == "OPEN":
			conditions.append("board_status != 'CLOSED'")
		else:
			if clean_status not in BOARD_STATUSES:
				frappe.throw(
					_("Invalid status '{0}'. Expected OPEN, ALL, or one of: {1}.").format(
						clean_status, ", ".join(BOARD_STATUSES)
					),
					frappe.ValidationError,
				)
			conditions.append("board_status = %s")
			values.append(clean_status)

	if actor_role == "TECH":
		emp_name = get_employee_for_user(caller_user)
		eligible_ros = sorted(get_eligible_ro_names_for_employee(emp_name)) if emp_name else []
		if not eligible_ros:
			return {
				"ok": True,
				"actor_role": actor_role,
				"can_manage": False,
				"can_approve": False,
				"threads": [],
				"count": 0,
			}
		placeholders = ", ".join(["%s"] * len(eligible_ros))
		conditions.append(f"repair_order IN ({placeholders})")
		values.extend(eligible_ros)
	elif only_assigned:
		emp_name = get_employee_for_user(caller_user)
		if not emp_name:
			return {
				"ok": True,
				"actor_role": actor_role,
				"can_manage": actor_role == "MANAGER",
				"can_approve": actor_role == "MANAGER",
				"threads": [],
				"count": 0,
			}
		conditions.append("assigned_technician = %s")
		values.append(emp_name)

	has_vehicle_display_col = bool(frappe.db.has_column("Shop Board Thread", "vehicle_display"))
	if clean_query:
		like_val = f"%{escape_like(clean_query)}%"
		if has_vehicle_display_col:
			conditions.append(
				"(thread_key LIKE %s OR title LIKE %s OR repair_order LIKE %s OR vin LIKE %s "
				"OR vehicle_display LIKE %s OR customer LIKE %s OR bay LIKE %s OR last_event_preview LIKE %s)"
			)
			values.extend([like_val] * 8)
		else:
			conditions.append(
				"(thread_key LIKE %s OR title LIKE %s OR repair_order LIKE %s OR vin LIKE %s "
				"OR customer LIKE %s OR bay LIKE %s OR last_event_preview LIKE %s)"
			)
			values.extend([like_val] * 7)

	where_sql = " AND ".join(conditions)
	values.append(safe_limit)
	vehicle_display_select = ", vehicle_display" if has_vehicle_display_col else ""
	with _as_system_user():
		rows = frappe.db.sql(  # nosemgrep: frappe-sql-format-injection
			f"""
			SELECT name, thread_key, thread_type, title, repair_order, vehicle, vin{vehicle_display_select}, customer,
			       bay, assigned_technician, board_status, blocked_reason, blocked_since,
			       open_action_count, open_action_card_ids, last_event_at, last_event_preview,
			       projection_version
			FROM `tabShop Board Thread`
			WHERE {where_sql}
			ORDER BY
			    open_action_count DESC,
			    COALESCE(last_event_at, modified) DESC
			LIMIT %s
			""",
			tuple(values),
			as_dict=True,
		)
		vehicle_map = get_vehicle_display_map([r.get("vehicle") for r in rows if r.get("vehicle")])
		exc_count_map = _fetch_exception_counts_map(
			[r.get("thread_key") or r.get("name") for r in rows if r.get("thread_key") or r.get("name")]
		)

	threads = [
		_serialize_thread(
			r,
			vehicle_map=vehicle_map,
			exception_event_count=exc_count_map.get(str(r.get("thread_key") or r.get("name") or ""), 0),
		)
		for r in rows
	]
	return {
		"ok": True,
		"actor_role": actor_role,
		"can_manage": actor_role == "MANAGER",
		"can_approve": actor_role == "MANAGER",
		"threads": threads,
		"count": len(threads),
	}


@frappe.whitelist(methods=["GET", "POST"])
def get_board_thread(
	thread_key: str | None = None,
	repair_order: str | None = None,
	limit: int = 100,
	before_event: str | None = None,
) -> dict[str, Any]:
	"""Return an active-RO thread's projection, paginated chronological timeline, and PIN/Phone Key state."""
	actor_role = resolve_actor_role()
	caller_user = frappe.session.user
	safe_limit = optional_int(limit, "limit", min_val=1, max_val=500, default=100)
	clean_before = optional_str(before_event, "before_event")

	with _as_system_user():
		canonical_key = resolve_thread_key(
			thread_key=optional_str(thread_key, "thread_key"),
			repair_order=optional_str(repair_order, "repair_order"),
		)
		ro_candidate = parse_ro_from_thread_key(canonical_key) or optional_str(repair_order, "repair_order")
		assert_can_access_ro(ro_candidate, user=caller_user)

		thread_doc = frappe.get_doc("Shop Board Thread", canonical_key)
		if thread_doc.repair_order and thread_doc.repair_order != ro_candidate:
			assert_can_access_ro(thread_doc.repair_order, user=caller_user)

		event_fields = _get_event_fields()
		cols_sql = ", ".join(event_fields)

		conditions = [
			"thread = %s",
			"IFNULL(payload_type, '') NOT IN ('STATE_MUTATION', 'ACTION_CARD')",
		]
		values: list[Any] = [canonical_key]
		if clean_before:
			ref = frappe.db.get_value(
				"Shop Board Event",
				clean_before,
				["event_timestamp", "creation", "name"],
				as_dict=True,
			)
			if ref:
				conditions.append("(event_timestamp, creation, name) < (%s, %s, %s)")
				values.extend([ref.event_timestamp, ref.creation, ref.name])

		where_sql = " AND ".join(conditions)
		values.append(safe_limit + 1)
		raw_rows = frappe.db.sql(  # nosemgrep: frappe-sql-format-injection
			f"""
			SELECT {cols_sql}
			FROM `tabShop Board Event`
			WHERE {where_sql}
			ORDER BY event_timestamp DESC, creation DESC, name DESC
			LIMIT %s
			""",
			tuple(values),
			as_dict=True,
		)

		has_more = len(raw_rows) > safe_limit
		page_rows = raw_rows[:safe_limit]
		page_rows.reverse()  # Chronological ascending

		thread_vehicle_map = get_vehicle_display_map([thread_doc.vehicle]) if thread_doc.vehicle else {}
		exc_count = _fetch_exception_counts_map([canonical_key]).get(canonical_key, 0)
		serialized_thread = _serialize_thread(
			thread_doc,
			vehicle_map=thread_vehicle_map,
			exception_event_count=exc_count,
		)
		thread_vehicle_info = serialized_thread.get("vehicle_info")
		events = [
			_serialize_event(r, thread_vehicle_info=thread_vehicle_info)
			for r in page_rows
		]
		next_before_event = events[0]["name"] if (has_more and events) else None

		ro_for_pin = thread_doc.repair_order
		ro_summary = _get_ro_summary(ro_for_pin, include_pricing=(actor_role == "MANAGER"))
		can_post, read_only_reason = _compute_capture_lock((ro_summary or {}).get("status"))

	pin_state = _get_ro_pin_state_safe(ro_for_pin)
	phone_key_state = _get_ro_phone_key_state_safe(ro_for_pin)

	return {
		"ok": True,
		"actor_role": actor_role,
		"can_manage": actor_role == "MANAGER",
		"can_approve": actor_role == "MANAGER",
		"can_post": can_post,
		"read_only_reason": read_only_reason,
		"thread": serialized_thread,
		"events": events,
		"has_more": has_more,
		"next_before_event": next_before_event,
		"pin_state": pin_state,
		"phone_key_state": phone_key_state,
		"repair_order_summary": ro_summary,
	}


@frappe.whitelist(methods=["GET", "POST"])
def get_thread_delta(
	thread_key: str | None = None,
	repair_order: str | None = None,
	after_event: str | None = None,
	known_projection_version: int = 0,
) -> dict[str, Any]:
	"""Return incremental events and projection state for an active-RO thread."""
	actor_role = resolve_actor_role()
	caller_user = frappe.session.user
	known_ver = optional_int(known_projection_version, "known_projection_version", min_val=0, default=0)
	clean_after = optional_str(after_event, "after_event")

	with _as_system_user():
		canonical_key = resolve_thread_key(
			thread_key=optional_str(thread_key, "thread_key"),
			repair_order=optional_str(repair_order, "repair_order"),
		)
		ro_candidate = parse_ro_from_thread_key(canonical_key) or optional_str(repair_order, "repair_order")
		assert_can_access_ro(ro_candidate, user=caller_user)

		thread_doc = frappe.get_doc("Shop Board Thread", canonical_key)
		if thread_doc.repair_order and thread_doc.repair_order != ro_candidate:
			assert_can_access_ro(thread_doc.repair_order, user=caller_user)

		event_fields = _get_event_fields()
		cols_sql = ", ".join(event_fields)

		conditions = [
			"thread = %s",
			"IFNULL(payload_type, '') NOT IN ('STATE_MUTATION', 'ACTION_CARD')",
		]
		values: list[Any] = [canonical_key]
		if clean_after:
			ref = frappe.db.get_value(
				"Shop Board Event",
				clean_after,
				["event_timestamp", "creation", "name"],
				as_dict=True,
			)
			if ref:
				conditions.append("(event_timestamp, creation, name) > (%s, %s, %s)")
				values.extend([ref.event_timestamp, ref.creation, ref.name])

		where_sql = " AND ".join(conditions)
		raw_rows = frappe.db.sql(  # nosemgrep: frappe-sql-format-injection
			f"""
			SELECT {cols_sql}
			FROM `tabShop Board Event`
			WHERE {where_sql}
			ORDER BY event_timestamp ASC, creation ASC, name ASC
			LIMIT 200
			""",
			tuple(values),
			as_dict=True,
		)

		current_ver = cint(thread_doc.projection_version or 1)
		changed = current_ver > known_ver or bool(raw_rows)

		thread_vehicle_map = get_vehicle_display_map([thread_doc.vehicle]) if thread_doc.vehicle else {}
		exc_count = _fetch_exception_counts_map([canonical_key]).get(canonical_key, 0)
		serialized_thread = _serialize_thread(
			thread_doc,
			vehicle_map=thread_vehicle_map,
			exception_event_count=exc_count,
		)
		thread_vehicle_info = serialized_thread.get("vehicle_info")
		new_events = [
			_serialize_event(r, thread_vehicle_info=thread_vehicle_info)
			for r in raw_rows
		]

		ro_for_pin = thread_doc.repair_order
		ro_status = frappe.db.get_value("Repair Order", ro_for_pin, "status") if ro_for_pin else None
		can_post, read_only_reason = _compute_capture_lock(ro_status)

	pin_state = _get_ro_pin_state_safe(ro_for_pin)
	phone_key_state = _get_ro_phone_key_state_safe(ro_for_pin)

	return {
		"ok": True,
		"actor_role": actor_role,
		"can_manage": actor_role == "MANAGER",
		"can_post": can_post,
		"read_only_reason": read_only_reason,
		"thread_key": canonical_key,
		"projection_version": current_ver,
		"changed": changed,
		"thread": serialized_thread,
		"events": new_events,
		"pin_state": pin_state,
		"phone_key_state": phone_key_state,
	}


@frappe.whitelist(methods=["POST"])
def post_board_capture(
	thread_key: str | None = None,
	repair_order: str | None = None,
	text: str | None = None,
	intent_tag: str | None = None,
	metadata: dict[str, Any] | str | None = None,
	idempotency_key: str | None = None,
) -> dict[str, Any]:
	"""Append an immutable text/media capture event on an active RO thread and emit tech capture signal."""
	actor_role = resolve_actor_role()
	caller_user = frappe.session.user
	clean_text = optional_str(text, "text")
	clean_intent = optional_str(intent_tag, "intent_tag")
	clean_idem = optional_str(idempotency_key, "idempotency_key")
	parsed_meta = parse_json_arg(metadata, {}, label="metadata")
	if not isinstance(parsed_meta, dict):
		frappe.throw(_("metadata must be a JSON object."), frappe.ValidationError)

	uploaded = _extract_uploaded_files()

	with _as_system_user():
		canonical_key = resolve_thread_key(
			thread_key=optional_str(thread_key, "thread_key"),
			repair_order=optional_str(repair_order, "repair_order"),
		)
		ro_candidate = parse_ro_from_thread_key(canonical_key) or optional_str(repair_order, "repair_order")
		assert_can_access_ro(ro_candidate, user=caller_user)

		thread_doc = frappe.get_doc("Shop Board Thread", canonical_key)
		if thread_doc.repair_order and thread_doc.repair_order != ro_candidate:
			assert_can_access_ro(thread_doc.repair_order, user=caller_user)

		# Idempotency short-circuit before storing media or creating events
		if clean_idem:
			existing_name = frappe.db.get_value("Shop Board Event", {"idempotency_key": clean_idem}, "name")
			if existing_name:
				existing_doc = frappe.get_doc("Shop Board Event", existing_name)
				existing_thread = frappe.get_doc("Shop Board Thread", existing_doc.thread)
				if existing_thread.repair_order:
					assert_can_access_ro(existing_thread.repair_order, user=caller_user)
				return {
					"ok": True,
					"duplicate": True,
					"event": _serialize_event(existing_doc),
					"thread": _serialize_thread(existing_thread),
				}

		ro_status = (
			frappe.db.get_value("Repair Order", thread_doc.repair_order, "status")
			if thread_doc.repair_order
			else None
		)
		can_post, lock_reason = _compute_capture_lock(ro_status)
		if not can_post:
			frappe.throw(
				_(lock_reason or "Cannot post captures to a closed or cancelled Repair Order."),
				frappe.ValidationError,
			)

		if not clean_text and not uploaded:
			frappe.throw(
				_("Either text or at least one media file is required."),
				frappe.ValidationError,
			)

		stored_attachments: list[dict[str, Any]] = []
		for filename, content_type, data_bytes in uploaded:
			stored = media_storage.store_media_payload(
				filename=filename,
				content_type=content_type,
				data_bytes=data_bytes,
				thread_key=canonical_key,
				repair_order=thread_doc.repair_order,
				thread_name=thread_doc.name,
			)
			stored_attachments.append(stored)

		# Server-verified metadata (never trust client actor_type or file_refs)
		verified_meta = dict(parsed_meta)
		verified_meta.pop("actor_type", None)
		verified_meta.pop("media_attachments", None)
		verified_meta["verified_actor_role"] = actor_role
		verified_meta["verified_actor_user"] = caller_user
		verified_meta["media_count"] = len(stored_attachments)

		payload_type = "MEDIA_CAPTURE" if stored_attachments else "TEXT"

		try:
			ev = frappe.get_doc(
				{
					"doctype": "Shop Board Event",
					"thread": canonical_key,
					"thread_type": "REPAIR_ORDER",
					"repair_order": thread_doc.repair_order,
					"event_timestamp": now_datetime(),
					"actor_type": actor_role,
					"actor_user": caller_user,
					"intent_tag": clean_intent,
					"payload_type": payload_type,
					"target_role": "ALL",
					"body_text": clean_text or "",
					"metadata_json": json.dumps(verified_meta, default=str),
					"media_attachments": (
						json.dumps(stored_attachments, default=str) if stored_attachments else None
					),
					"resolution_state": "NONE",
					"idempotency_key": clean_idem,
					"ai_status": "NONE",
				}
			)
			ev.insert(ignore_permissions=True)
		except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
			if clean_idem:
				existing_rows = frappe.db.sql(
					"""
					SELECT *
					FROM `tabShop Board Event`
					WHERE `idempotency_key` = %s
					LIMIT 1
					LOCK IN SHARE MODE
					""",
					(clean_idem,),
					as_dict=True,
				)
				if existing_rows:
					existing_row = existing_rows[0]
					existing_thread_name = existing_row.get("thread")
					if existing_thread_name and existing_thread_name != thread_doc.name:
						thread_rows = frappe.db.sql(
							"""
							SELECT *
							FROM `tabShop Board Thread`
							WHERE `name` = %s
							LIMIT 1
							LOCK IN SHARE MODE
							""",
							(existing_thread_name,),
							as_dict=True,
						)
						existing_thread: Any = thread_rows[0] if thread_rows else thread_doc
					else:
						existing_thread = thread_doc
					existing_ro = (
						existing_thread.get("repair_order")
						if isinstance(existing_thread, dict)
						else getattr(existing_thread, "repair_order", None)
					)
					if existing_ro:
						assert_can_access_ro(existing_ro, user=caller_user)
					return {
						"ok": True,
						"duplicate": True,
						"event": _serialize_event(existing_row),
						"thread": _serialize_thread(existing_thread),
					}
			raise

		ro_name = thread_doc.repair_order or parse_ro_from_thread_key(canonical_key)
		if ev.actor_type == "TECH" and ro_name:
			from ism.signals import emit_tech_capture_signal

			emit_tech_capture_signal(
				ev,
				ro_name=ro_name,
				text=clean_text or "",
				media_refs=stored_attachments,
			)

		projection = recompute_thread_projection(canonical_key, publish=True)
		_publish_board_event(ev)

	return {
		"ok": True,
		"duplicate": False,
		"event": _serialize_event(ev),
		"thread": projection,
	}


@frappe.whitelist(methods=["GET"])
def get_media(event_name: str, file_ref: str):
	"""Authenticated streaming media proxy with file_ref IDOR validation and Range passthrough."""
	resolve_actor_role()
	caller_user = frappe.session.user
	clean_event = require_str(event_name, "event_name")
	clean_ref = require_str(file_ref, "file_ref")
	event_row = frappe.db.get_value(
		"Shop Board Event",
		clean_event,
		["name", "thread", "repair_order", "media_attachments"],
		as_dict=True,
	)
	if not event_row:
		frappe.throw(_("Board event not found."), frappe.PermissionError)
	ro_name = event_row.repair_order or parse_ro_from_thread_key(event_row.thread)
	assert_can_access_ro(ro_name, user=caller_user)

	media_refs = _parse_json_safe(event_row.media_attachments, [])
	req = _get_bound_request()
	range_header = req.headers.get("Range") if (req is not None and getattr(req, "headers", None)) else None
	with _as_system_user():
		stream_result = media_storage.stream_event_media(
			{"name": clean_event, "media_refs": media_refs},
			clean_ref,
			range_header=range_header,
			user=caller_user,
		)
	return media_storage.build_media_http_response(stream_result)


@frappe.whitelist(methods=["POST"])
def reveal_ro_pin(repair_order: str) -> dict[str, Any]:
	"""Seam 6 optional staff-only PIN-to-Drive reveal delegating to Project 4 pin_vault."""
	resolve_actor_role()
	clean_ro = require_str(repair_order, "repair_order")
	assert_can_access_ro(clean_ro, user=frappe.session.user)

	try:
		from ism.portal.pin_vault import get_ro_pin_for_staff
	except ImportError:
		return {
			"ok": True,
			"available": False,
			"pin_feature_installed": False,
			"repair_order": clean_ro,
		}

	res = get_ro_pin_for_staff(clean_ro, channel="Board")
	if isinstance(res, dict):
		return {
			"ok": True,
			"available": True,
			"pin_feature_installed": True,
			**res,
		}
	return {
		"ok": True,
		"available": False,
		"pin_feature_installed": True,
		"repair_order": clean_ro,
	}


@frappe.whitelist(methods=["POST"])
def reveal_ro_phone_key(repair_order: str) -> dict[str, Any]:
	"""Advisor/Manager-only Tesla Phone Key reveal delegating to ism.portal.phone_key_vault."""
	assert_can_manage_board_actions()
	clean_ro = require_str(repair_order, "repair_order")
	assert_can_access_ro(clean_ro, user=frappe.session.user)

	try:
		from ism.portal.phone_key_vault import get_ro_phone_key_for_staff
	except ImportError:
		return {
			"ok": True,
			"available": False,
			"phone_key_feature_installed": False,
			"repair_order": clean_ro,
		}

	res = get_ro_phone_key_for_staff(clean_ro, channel="Board")
	if isinstance(res, dict):
		return {
			"ok": True,
			"available": bool(res.get("available")),
			"phone_key_feature_installed": True,
			**res,
		}
	return {
		"ok": True,
		"available": False,
		"phone_key_feature_installed": True,
		"repair_order": clean_ro,
	}


# ---------------------------------------------------------------------------
# Manager / Advisor Only Cockpit & Storage Admin Endpoints
# ---------------------------------------------------------------------------


@frappe.whitelist(methods=["GET", "POST"])
def get_cockpit_dashboard(date: str | None = None) -> dict[str, Any]:
	"""Return merged executive & dispatch cockpit view (Manager / Advisor / System Manager ONLY)."""
	assert_can_manage_board_actions()
	clean_date = optional_str(date, "date")
	with _as_system_user():
		view = cockpit_view.get_cockpit_view(date=clean_date)
	return {"ok": True, **view}


@frappe.whitelist(methods=["POST"])
def test_media_storage() -> dict[str, Any]:
	"""Verify Google Drive media storage connectivity (ISM Manager / System Manager ONLY)."""
	assert_can_manage_media_storage()
	caller_user = frappe.session.user
	with _as_system_user():
		res = media_storage.test_google_drive_connection(user=caller_user)
	return {"ok": True, **res}


__all__ = [
	"get_board_thread",
	"get_cockpit_dashboard",
	"get_media",
	"get_thread_delta",
	"list_board_threads",
	"post_board_capture",
	"reveal_ro_phone_key",
	"reveal_ro_pin",
	"test_media_storage",
]
