# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe.utils import cint

from ism.scheduling.capacity import (
	get_required_tags_for_packages,
	get_required_tags_for_repair_order,
)
from ism.scheduling.skills import (
	get_required_skills_for_packages,
	get_required_skills_for_schedule_entry,
	normalize_skill_requirements,
)
from ism.scheduling.time_utils import format_timedelta, get_shop_settings


def _get_entry_field(entry: Any, fieldname: str, default: Any = None) -> Any:
	if isinstance(entry, dict):
		return entry.get(fieldname, default)
	return getattr(entry, fieldname, default)


def get_required_tags_for_entry(schedule_entry: Any) -> list[str]:
	"""Derive required equipment tags from booked packages or linked Repair Order."""
	raw_json = _get_entry_field(schedule_entry, "booked_packages_json")
	pkg_ids: list[str] = []
	if raw_json:
		try:
			parsed = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
		except (TypeError, ValueError):
			parsed = []
		if isinstance(parsed, list):
			pkg_ids = [
				str(item.get("package_id")).strip()
				for item in parsed
				if isinstance(item, dict) and item.get("package_id")
			]
	if pkg_ids:
		return get_required_tags_for_packages(list(dict.fromkeys(pkg_ids)))

	repair_order = _get_entry_field(schedule_entry, "repair_order")
	if repair_order:
		return get_required_tags_for_repair_order(repair_order)
	return []


def get_required_skills_for_entry(schedule_entry: Any) -> list[tuple[str, int]]:
	"""Derive required (skill, difficulty) pairs from required_skills_json, booked_packages_json, RO, or entry_type."""
	if isinstance(schedule_entry, str):
		se_name = schedule_entry.strip()
		if not se_name or not frappe.db.exists("Schedule Entry", se_name):
			return []
		fields = ["name", "entry_type", "repair_order", "booked_packages_json"]
		if frappe.db.has_column("Schedule Entry", "required_skills_json"):
			fields.append("required_skills_json")
		schedule_entry = frappe.db.get_value("Schedule Entry", se_name, fields, as_dict=True) or {}

	raw_snapshot = _get_entry_field(schedule_entry, "required_skills_json")
	if raw_snapshot:
		parsed_snapshot = normalize_skill_requirements(raw_snapshot)
		if parsed_snapshot:
			return parsed_snapshot

	raw_json = _get_entry_field(schedule_entry, "booked_packages_json")
	pkg_ids: list[str] = []
	if raw_json:
		try:
			parsed = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
		except (TypeError, ValueError):
			parsed = []
		if isinstance(parsed, list):
			for item in parsed:
				if isinstance(item, str) and item.strip():
					pkg_ids.append(item.strip())
				elif isinstance(item, dict):
					pid = (
						item.get("package_id")
						or item.get("name")
						or item.get("service_package")
						or item.get("package_name")
					)
					if pid and str(pid).strip():
						pkg_ids.append(str(pid).strip())
	if pkg_ids:
		return get_required_skills_for_packages(list(dict.fromkeys(pkg_ids)))

	return get_required_skills_for_schedule_entry(schedule_entry)


def get_self_serve_policy() -> dict[str, Any]:
	"""Return cached self-serve policy snapshot from get_shop_settings()."""
	settings = get_shop_settings()
	return {
		"customer_arrival_offset_minutes": int(settings.get("customer_arrival_offset_minutes", 15)),
		"reschedule_cutoff_hours": int(settings.get("reschedule_cutoff_hours", 24)),
		"max_self_reschedules": int(settings.get("max_self_reschedules", 2)),
		"max_concurrent_bookings_per_phone": int(settings.get("max_concurrent_bookings_per_phone", 2)),
		"self_serve_default_entry_type": settings.get("self_serve_default_entry_type") or "Diagnostic",
		"self_serve_min_lead_time_minutes": int(settings.get("self_serve_min_lead_time_minutes", 120)),
		"self_serve_horizon_days": int(settings.get("self_serve_horizon_days", 30)),
		"enable_waiter_preference": 1 if cint(settings.get("enable_waiter_preference", 1)) else 0,
		"operating_hours_start": format_timedelta(settings["operating_hours_start"]),
		"operating_hours_end": format_timedelta(settings["operating_hours_end"]),
		"default_slot_interval": int(settings.get("default_slot_interval") or 30),
		"default_diagnostic_duration": int(settings.get("default_diagnostic_duration") or 60),
	}
