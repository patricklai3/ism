# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Wire-format serializers and Shop Action Item hydration helpers for Shop Board APIs."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import frappe
from frappe.utils import cint, flt

from ism.board.contracts import ro_thread_key
from ism.ism.doctype.shop_action_item.clearing import CLEARING_CONDITION_DESCRIPTIONS
from ism.utils.vehicle_display import build_vehicle_display_dict, get_vehicle_display_map


def _parse_json_safe(raw: Any, default: Any) -> Any:
	if raw is None or raw == "":
		return default
	if isinstance(raw, (dict, list)):
		return raw
	if isinstance(raw, str):
		try:
			return json.loads(raw)
		except Exception:
			return default
	return default


def _get_action_item_fields() -> list[str]:
	fields = [
		"name",
		"title",
		"category",
		"priority",
		"status",
		"source",
		"dedup_key",
		"snoozed_until",
		"reference_doctype",
		"reference_name",
		"item_code",
		"details",
		"reported_by",
		"resolved_by",
		"resolved_at",
		"resolution_notes",
		"creation",
		"modified",
	]
	for extra_col in (
		"board_event",
		"action_payload_json",
		"clearing_condition_type",
		"clearing_condition_json",
		"auto_cleared",
	):
		if frappe.db.has_column("Shop Action Item", extra_col):
			fields.append(extra_col)
	return fields


def _fetch_action_items_map(event_rows: list[Any]) -> dict[str, dict[str, Any]]:
	"""Batch-fetch live Shop Action Item rows referenced by ACTION_CARD events."""
	ids: list[str] = []
	for row in event_rows:
		get = row.get if isinstance(row, dict) else lambda k, d=None: getattr(row, k, d)
		if get("payload_type") != "ACTION_CARD":
			continue
		act_id = get("action_item")
		if not act_id:
			schema = _parse_json_safe(get("card_schema"), {})
			if isinstance(schema, dict):
				act_id = schema.get("action_item") or schema.get("name")
		if isinstance(act_id, str) and act_id.strip():
			ids.append(act_id.strip())

	unique_ids = list(dict.fromkeys(ids))
	if not unique_ids:
		return {}

	rows = frappe.get_all(
		"Shop Action Item",
		filters={"name": ["in", unique_ids]},
		fields=_get_action_item_fields(),
	)
	return {row["name"]: row for row in rows if row.get("name")}


def _clearing_description_from_row(row: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
	ctype = str(row.get("clearing_condition_type") or "manual").strip() or "manual"
	parsed = _parse_json_safe(row.get("clearing_condition_json"), {})
	if not isinstance(parsed, dict):
		parsed = {}
	desc = str(parsed.get("description") or "").strip() or CLEARING_CONDITION_DESCRIPTIONS.get(ctype, "")
	enriched = dict(parsed)
	if desc and not enriched.get("description"):
		enriched["description"] = desc
	return ctype, enriched, desc


def _serialize_thread(
	row: dict[str, Any] | Any,
	*,
	vehicle_map: dict[str, dict[str, Any]] | None = None,
	exception_event_count: int | None = None,
) -> dict[str, Any]:
	get = row.get if isinstance(row, dict) else lambda k, d=None: getattr(row, k, d)
	thread_key = get("thread_key") or get("name")
	encoded_key = quote(str(thread_key), safe="")
	vehicle_name = get("vehicle")
	vin = get("vin")
	stored_display = get("vehicle_display")
	v_info: dict[str, Any] | None = None
	if vehicle_name:
		if vehicle_map is not None:
			v_info = vehicle_map.get(vehicle_name)
		else:
			v_info = get_vehicle_display_map([vehicle_name]).get(vehicle_name)
	if not v_info:
		v_info = build_vehicle_display_dict(
			{"name": vehicle_name, "vin": vin} if (vehicle_name or vin) else None,
			fallback=stored_display or vehicle_name or vin,
		)
	vehicle_display = v_info.get("display") or stored_display or ""
	exc_count = (
		cint(exception_event_count)
		if exception_event_count is not None
		else cint(get("exception_event_count") or 0)
	)
	return {
		"name": thread_key,
		"thread_key": thread_key,
		"thread_type": get("thread_type") or "REPAIR_ORDER",
		"title": get("title"),
		"repair_order": get("repair_order"),
		"vehicle": vehicle_name,
		"vin": vin or v_info.get("vin"),
		"vehicle_display": vehicle_display,
		"vehicle_compact_display": v_info.get("compact_display") or vehicle_display,
		"vehicle_year": v_info.get("model_year"),
		"vehicle_model": v_info.get("model"),
		"vehicle_color": v_info.get("color"),
		"license_plate": v_info.get("license_plate"),
		"vehicle_info": v_info,
		"customer": get("customer"),
		"bay": get("bay"),
		"assigned_technician": get("assigned_technician"),
		"board_status": get("board_status") or "ACTIVE",
		"blocked_reason": get("blocked_reason") or "",
		"blocked_since": str(get("blocked_since")) if get("blocked_since") else None,
		"open_action_count": cint(get("open_action_count")),
		"open_action_card_ids": _parse_json_safe(get("open_action_card_ids"), []),
		"exception_event_count": exc_count,
		"last_event_at": str(get("last_event_at")) if get("last_event_at") else None,
		"last_event_preview": get("last_event_preview") or "",
		"projection_version": cint(get("projection_version") or 1),
		"board_url": f"/board?thread={encoded_key}",
	}


def _serialize_event(
	row: dict[str, Any] | Any,
	*,
	action_items_map: dict[str, dict[str, Any]] | None = None,
	thread_vehicle_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
	get = row.get if isinstance(row, dict) else lambda k, d=None: getattr(row, k, d)
	ev_name = get("name")
	raw_media = _parse_json_safe(get("media_attachments"), [])
	media_list: list[dict[str, Any]] = []
	if isinstance(raw_media, list):
		for item in raw_media:
			if not isinstance(item, dict):
				continue
			entry = dict(item)
			ref = entry.get("file_ref")
			if ref and ev_name:
				entry["url"] = (
					f"/api/method/ism.api.board.get_media"
					f"?event_name={quote(str(ev_name), safe='')}&file_ref={quote(str(ref), safe='')}"
				)
			media_list.append(entry)

	payload_type = get("payload_type")
	card_schema = _parse_json_safe(get("card_schema"), None)
	resolution_state = get("resolution_state") or "NONE"
	resolved_by = get("resolved_by")
	resolved_at = str(get("resolved_at")) if get("resolved_at") else None
	resolution_payload = _parse_json_safe(get("resolution_payload"), None)
	action_item = get("action_item")

	if payload_type == "ACTION_CARD":
		schema_dict = dict(card_schema) if isinstance(card_schema, dict) else {}
		act_id = action_item or schema_dict.get("action_item") or schema_dict.get("name")
		if act_id and not action_item:
			action_item = act_id
		sai = (action_items_map or {}).get(act_id) if act_id else None
		if sai:
			ctype, _cparams, clearing_desc = _clearing_description_from_row(sai)
			sai_status = sai.get("status") or "Open"
			auto_cleared = cint(sai.get("auto_cleared") or 0)
			res_notes = sai.get("resolution_notes") or ""

			schema_dict["action_item"] = sai["name"]
			schema_dict["status"] = sai_status
			schema_dict["auto_cleared"] = auto_cleared
			schema_dict["resolution_notes"] = res_notes
			schema_dict["clearing_condition_type"] = ctype
			schema_dict["clearing_condition"] = clearing_desc
			schema_dict["clearing_condition_description"] = clearing_desc
			if sai.get("priority"):
				schema_dict["priority"] = sai["priority"]
			if sai.get("category"):
				schema_dict["category"] = sai["category"]

			if sai_status == "Resolved":
				resolution_state = "RESOLVED"
				resolved_by = sai.get("resolved_by") or resolved_by
				resolved_at = str(sai.get("resolved_at")) if sai.get("resolved_at") else resolved_at
				res_p = dict(resolution_payload) if isinstance(resolution_payload, dict) else {}
				res_p.update(
					{
						"status": "Resolved",
						"auto_cleared": auto_cleared,
						"resolution_notes": res_notes,
						"resolved_by": resolved_by,
					}
				)
				resolution_payload = res_p
			elif sai_status == "Dismissed":
				resolution_state = "REJECTED"
				resolved_by = sai.get("resolved_by") or resolved_by
				resolved_at = str(sai.get("resolved_at")) if sai.get("resolved_at") else resolved_at
				res_p = dict(resolution_payload) if isinstance(resolution_payload, dict) else {}
				res_p.update(
					{
						"status": "Dismissed",
						"resolution_notes": res_notes,
						"resolved_by": resolved_by,
					}
				)
				resolution_payload = res_p
			elif sai_status in ("Open", "In Progress"):
				resolution_state = "PENDING"
				resolved_by = None
				resolved_at = None
				resolution_payload = None

		card_schema = schema_dict

	metadata = _parse_json_safe(get("metadata_json"), {})
	if isinstance(metadata, dict) and thread_vehicle_info and (
		metadata.get("vin") or metadata.get("repair_order") or get("repair_order")
	):
		metadata = dict(metadata)
		metadata.setdefault("vehicle_display", thread_vehicle_info.get("display") or "")
		metadata.setdefault("vehicle_compact_display", thread_vehicle_info.get("compact_display") or "")
		metadata.setdefault("vehicle_year", thread_vehicle_info.get("model_year"))
		metadata.setdefault("vehicle_model", thread_vehicle_info.get("model"))
		metadata.setdefault("vehicle_color", thread_vehicle_info.get("color"))
		metadata.setdefault("license_plate", thread_vehicle_info.get("license_plate"))
		metadata.setdefault("vehicle_info", thread_vehicle_info)

	return {
		"name": ev_name,
		"thread": get("thread"),
		"thread_type": get("thread_type"),
		"repair_order": get("repair_order"),
		"event_timestamp": str(get("event_timestamp")) if get("event_timestamp") else None,
		"actor_type": get("actor_type"),
		"actor_user": get("actor_user"),
		"intent_tag": get("intent_tag"),
		"payload_type": payload_type,
		"target_role": get("target_role") or "ALL",
		"body_text": get("body_text") or "",
		"transcript": get("transcript"),
		"action_item": action_item,
		"confidence_score": flt(get("confidence_score")) if get("confidence_score") is not None else None,
		"metadata": metadata,
		"media_attachments": media_list,
		"card_schema": card_schema,
		"resolution_state": resolution_state,
		"resolved_by": resolved_by,
		"resolved_at": resolved_at,
		"resolution_payload": resolution_payload,
		"parent_event": get("parent_event"),
		"idempotency_key": get("idempotency_key"),
		"ai_status": get("ai_status") or "NONE",
		"ai_error": get("ai_error"),
	}


def _serialize_action_feed_item(row: dict[str, Any]) -> dict[str, Any]:
	ro_name = row.get("reference_name") if row.get("reference_doctype") == "Repair Order" else None
	t_key = ro_thread_key(ro_name) if ro_name else None
	board_url = f"/board?thread={quote(t_key, safe='')}" if t_key else None
	desk_url = f"/app/shop-action-item/{quote(str(row['name']), safe='')}"
	ctype, cparams, clearing_desc = _clearing_description_from_row(row)
	action_payload = _parse_json_safe(row.get("action_payload_json"), {})
	if not isinstance(action_payload, dict):
		action_payload = {}

	return {
		"name": row["name"],
		"title": row.get("title") or row["name"],
		"category": row.get("category"),
		"priority": row.get("priority") or "Medium",
		"status": row.get("status") or "Open",
		"source": row.get("source") or "Manual",
		"dedup_key": row.get("dedup_key"),
		"reference_doctype": row.get("reference_doctype"),
		"reference_name": row.get("reference_name"),
		"repair_order": ro_name,
		"item_code": row.get("item_code"),
		"details": row.get("details") or "",
		"board_event": row.get("board_event"),
		"reported_by": row.get("reported_by"),
		"resolved_by": row.get("resolved_by"),
		"resolved_at": str(row.get("resolved_at")) if row.get("resolved_at") else None,
		"resolution_notes": row.get("resolution_notes") or "",
		"auto_cleared": cint(row.get("auto_cleared") or 0),
		"clearing_condition_type": ctype,
		"clearing_condition": clearing_desc,
		"clearing_condition_description": clearing_desc,
		"clearing_condition_params": cparams,
		"action_payload": action_payload,
		"thread_key": t_key,
		"board_url": board_url,
		"desk_url": desk_url,
		"creation": str(row.get("creation")) if row.get("creation") else None,
		"modified": str(row.get("modified")) if row.get("modified") else None,
	}
