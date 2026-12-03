# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Wire-format serializers for derived Active-RO Shop Board threads & events."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

from frappe.utils import cint

from ism.board.contracts import parse_ro_from_thread_key, ro_thread_key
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


def _serialize_thread(
	row: dict[str, Any] | Any,
	*,
	vehicle_map: dict[str, dict[str, Any]] | None = None,
	exception_event_count: int | None = None,
) -> dict[str, Any]:
	get = row.get if isinstance(row, dict) else lambda k, d=None: getattr(row, k, d)
	raw_key = get("thread_key") or get("thread_id") or get("name")
	ro_name = get("repair_order") or parse_ro_from_thread_key(raw_key)
	thread_key = raw_key or (ro_thread_key(ro_name) if ro_name else None)
	vehicle_name = get("vehicle")
	vin = get("vin")
	stored_display = get("vehicle_display")
	v_info: dict[str, Any] | None = (
		get("vehicle_info") if isinstance(get("vehicle_info"), dict) else None
	)
	if not v_info and vehicle_name:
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
	board_url = f"/tech?ro={quote(str(ro_name), safe='')}&view=board" if ro_name else None
	return {
		"name": thread_key,
		"thread_key": thread_key,
		"thread_id": thread_key,
		"title": get("title"),
		"repair_order": ro_name,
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
		"exception_event_count": exc_count,
		"last_event_at": str(get("last_event_at")) if get("last_event_at") else None,
		"last_event_preview": get("last_event_preview") or "",
		"projection_version": cint(get("projection_version") or 1),
		"board_url": board_url,
	}


def _serialize_event(
	row: dict[str, Any] | Any,
	*,
	thread_vehicle_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
	get = row.get if isinstance(row, dict) else lambda k, d=None: getattr(row, k, d)
	ev_name = get("name")
	ro_name = get("repair_order")
	computed_thread = (
		ro_thread_key(str(ro_name))
		if ro_name
		else (get("thread_id") or get("thread"))
	)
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
	metadata = _parse_json_safe(get("metadata_json"), {})
	if isinstance(metadata, dict) and thread_vehicle_info and (
		metadata.get("vin") or metadata.get("repair_order") or ro_name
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
		"thread": computed_thread,
		"thread_id": computed_thread,
		"repair_order": ro_name,
		"event_timestamp": str(get("event_timestamp")) if get("event_timestamp") else None,
		"actor_type": get("actor_type"),
		"actor_user": get("actor_user"),
		"intent_tag": get("intent_tag"),
		"payload_type": payload_type,
		"body_text": get("body_text") or "",
		"metadata": metadata,
		"media_attachments": media_list,
		"idempotency_key": get("idempotency_key"),
	}
