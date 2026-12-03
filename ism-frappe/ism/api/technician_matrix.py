# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Whitelisted REST endpoints for the Technician Capability & Shift Matrix."""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, today

from ism.api._validation import coerce_bool, optional_str, require_int, require_str
from ism.permissions import is_manager_or_advisor, require_manager_or_advisor
from ism.scheduling.shifts import DAY_NAMES
from ism.scheduling.skills import (
	load_active_technician_profiles,
	parse_capabilities,
	parse_weekly_schedule,
	record_capability as _record_capability_impl,
)
from ism.scheduling.time_utils import (
	normalize_date,
	normalize_time,
)

_MATRIX_WRITE_ROLES: frozenset[str] = frozenset({"System Manager", "ISM Manager"})
_VALID_DAYS_OF_WEEK: tuple[str, ...] = DAY_NAMES


def _assert_manager_or_advisor() -> None:
	"""Allow Administrator, System Manager, ISM Manager, or ISM Service Advisor; deny Guest & Technicians."""
	user = (getattr(frappe.session, "user", None) or "").strip()
	if not user or user == "Guest":
		frappe.throw(_("Authentication is required."), frappe.PermissionError)
	if not is_manager_or_advisor(user):
		frappe.throw(
			_("You do not have permission to access the Technician Capability Matrix."),
			frappe.PermissionError,
		)


def _assert_matrix_manager() -> None:
	"""Allow Administrator, System Manager, or ISM Manager for matrix mutations."""
	user = (getattr(frappe.session, "user", None) or "").strip()
	if not user or user == "Guest":
		frappe.throw(_("Authentication is required."), frappe.PermissionError)
	if user == "Administrator":
		return
	roles = set(frappe.get_roles(user) or [])
	if not (roles & _MATRIX_WRITE_ROLES):
		frappe.throw(
			_("Only ISM Manager or System Manager may modify the Technician Capability Matrix."),
			frappe.PermissionError,
		)


def _fmt_time_or_none(val: Any) -> str | None:
	if val is None or str(val).strip() == "":
		return None
	return normalize_time(val)


def _format_weekly_schedule_rows(raw_schedule: Any) -> list[dict[str, Any]]:
	"""Serialize weekly_schedule dict/list in canonical Monday..Sunday order."""
	parsed = parse_weekly_schedule(raw_schedule)
	ordered: list[dict[str, Any]] = []
	for day in _VALID_DAYS_OF_WEEK:
		row = parsed.get(day)
		if not row:
			continue
		is_working = bool(row.get("is_working", True))
		ordered.append({
			"day_of_week": day,
			"is_working": is_working,
			"start_time": row.get("start_time"),
			"end_time": row.get("end_time"),
			"break_start": row.get("break_start"),
			"break_end": row.get("break_end"),
		})
	return ordered


def _serialize_employee_tech_summary(emp_id: str) -> dict[str, Any]:
	"""Return strictly whitelisted non-PII technician fields from Employee."""
	row = frappe.db.get_value(
		"Employee",
		emp_id,
		["name", "employee_name", "is_shop_technician", "capabilities_json", "weekly_schedule_json"],
		as_dict=True,
	)
	if not row:
		frappe.throw(_("Employee '{0}' does not exist.").format(emp_id), frappe.DoesNotExistError)
	caps = parse_capabilities(row.get("capabilities_json"))
	weekly_dict = parse_weekly_schedule(row.get("weekly_schedule_json"))
	return {
		"employee": str(row["name"]),
		"employee_name": str(row.get("employee_name") or row["name"]),
		"is_shop_technician": 1 if cint(row.get("is_shop_technician")) else 0,
		"is_active": 1 if cint(row.get("is_shop_technician")) else 0,
		"capabilities": caps,
		"weekly_schedule": _format_weekly_schedule_rows(weekly_dict),
		"weekly_schedule_map": weekly_dict,
	}


@frappe.whitelist(methods=["GET"])
def get_assignment_matrix(target_date: str | None = None) -> dict[str, Any]:
	"""Return the Binary Technician Capability & Shift Matrix (whitelisted non-PII Employee projection)."""
	_assert_manager_or_advisor()

	raw_date = optional_str(target_date, "target_date")
	iso_date = normalize_date(raw_date) if raw_date else today()

	capabilities_raw = (
		frappe.get_all(
			"Shop Capability",
			filters={"is_active": 1, "applies_to": ["in", ["Technician", "Both"]]},
			fields=["name", "applies_to"],
			order_by="name asc",
			ignore_permissions=True,
		)
		if frappe.db.exists("DocType", "Shop Capability")
		else []
	)
	capabilities = [
		{
			"name": str(row["name"]),
			"applies_to": str(row.get("applies_to") or "Both"),
		}
		for row in capabilities_raw
	]

	profiles = load_active_technician_profiles()
	technicians: list[dict[str, Any]] = []
	for emp_id, profile in profiles.items():
		caps = list(profile.get("capabilities") or [])
		weekly_rows = _format_weekly_schedule_rows(profile.get("weekly_schedule") or {})
		technicians.append({
			"employee": emp_id,
			"employee_name": profile.get("employee_name") or emp_id,
			"is_active": 1,
			"capabilities": caps,
			"cells": {cap: True for cap in caps},
			"weekly_schedule": weekly_rows,
		})

	technicians.sort(key=lambda t: (str(t["employee_name"]).lower(), str(t["employee"])))

	return {
		"ok": True,
		"date": iso_date,
		"capabilities": capabilities,
		"technicians": technicians,
	}


@frappe.whitelist(methods=["POST"])
def save_matrix_cell(
	employee: str,
	capability: str,
	enabled: int | bool = 1,
) -> dict[str, Any]:
	"""Toggle a single binary (employee, capability) cell on Employee.capabilities_json."""
	_assert_matrix_manager()

	emp_id = require_str(employee, "employee")
	cap_name = require_str(capability, "capability")
	if not frappe.db.exists("Employee", emp_id):
		frappe.throw(_("Employee '{0}' does not exist.").format(emp_id), frappe.DoesNotExistError)
	if not frappe.db.exists("Shop Capability", cap_name):
		frappe.throw(_("Shop Capability '{0}' does not exist.").format(cap_name), frappe.DoesNotExistError)

	if isinstance(enabled, bool):
		enabled_bool = enabled
	else:
		enabled_int = require_int(enabled, "enabled")
		if enabled_int not in (0, 1):
			frappe.throw(_("enabled must be 0 or 1."), frappe.ValidationError)
		enabled_bool = bool(enabled_int)

	raw_caps = frappe.db.get_value("Employee", emp_id, "capabilities_json")
	caps_set = set(parse_capabilities(raw_caps))
	if enabled_bool:
		caps_set.add(cap_name)
	else:
		caps_set.discard(cap_name)

	sorted_caps = sorted(caps_set)
	frappe.db.set_value("Employee", emp_id, "capabilities_json", json.dumps(sorted_caps))

	return {
		"ok": True,
		"employee": emp_id,
		"capability": cap_name,
		"enabled": 1 if enabled_bool else 0,
		"capabilities": sorted_caps,
		"profile": _serialize_employee_tech_summary(emp_id),
	}


@frappe.whitelist(methods=["POST"])
def update_technician_profile(
	employee: str,
	weekly_schedule: Any | None = None,
	capabilities: Any | None = None,
	is_shop_technician: int | bool | None = None,
) -> dict[str, Any]:
	"""Update a shop technician Employee's weekly_schedule_json, capabilities_json, and/or is_shop_technician."""
	_assert_matrix_manager()

	emp_id = require_str(employee, "employee")
	if not frappe.db.exists("Employee", emp_id):
		frappe.throw(_("Employee '{0}' does not exist.").format(emp_id), frappe.DoesNotExistError)

	updates: dict[str, Any] = {}

	if is_shop_technician is not None and str(is_shop_technician).strip() != "":
		if isinstance(is_shop_technician, bool):
			updates["is_shop_technician"] = 1 if is_shop_technician else 0
		else:
			val = require_int(is_shop_technician, "is_shop_technician")
			if val not in (0, 1):
				frappe.throw(_("is_shop_technician must be 0 or 1."), frappe.ValidationError)
			updates["is_shop_technician"] = val

	if capabilities is not None:
		parsed_caps = parse_capabilities(capabilities)
		updates["capabilities_json"] = json.dumps(parsed_caps)

	if weekly_schedule is not None:
		parsed_schedule = weekly_schedule
		if isinstance(weekly_schedule, str):
			text = weekly_schedule.strip()
			if not text:
				parsed_schedule = {}
			else:
				try:
					parsed_schedule = json.loads(text)
				except (TypeError, ValueError):
					frappe.throw(_("weekly_schedule must be valid JSON."), frappe.ValidationError)

		if not isinstance(parsed_schedule, (list, dict)):
			frappe.throw(
				_("weekly_schedule must be a list of day schedule objects or a weekday-keyed dict."),
				frappe.ValidationError,
			)

		normalized_map: dict[str, dict[str, Any]] = {}
		items_iter: list[tuple[str, dict[str, Any]]] = []
		if isinstance(parsed_schedule, list):
			for idx, item in enumerate(parsed_schedule, start=1):
				if not isinstance(item, dict):
					frappe.throw(
						_("weekly_schedule entry #{0} must be an object.").format(idx),
						frappe.ValidationError,
					)
				day = str(item.get("day_of_week") or item.get("day") or "").strip()
				if day not in _VALID_DAYS_OF_WEEK:
					frappe.throw(
						_("Invalid day_of_week '{0}' at weekly_schedule entry #{1}.").format(day, idx),
						frappe.ValidationError,
					)
				items_iter.append((day, item))
		else:
			for day_key, item in parsed_schedule.items():
				day = str(day_key or "").strip()
				if day not in _VALID_DAYS_OF_WEEK:
					frappe.throw(
						_("Invalid weekday '{0}' in weekly_schedule.").format(day),
						frappe.ValidationError,
					)
				if not isinstance(item, dict):
					frappe.throw(
						_("weekly_schedule['{0}'] must be an object.").format(day),
						frappe.ValidationError,
					)
				items_iter.append((day, item))

		for day, item in items_iter:
			raw_working = item.get("is_working") if "is_working" in item else item.get("is_working_day", 1)
			is_working = bool(cint(raw_working))
			raw_start = item.get("start_time") if item.get("start_time") not in (None, "") else item.get("shift_start")
			raw_end = item.get("end_time") if item.get("end_time") not in (None, "") else item.get("shift_end")
			normalized_map[day] = {
				"is_working": is_working,
				"start_time": _fmt_time_or_none(raw_start) if is_working else None,
				"end_time": _fmt_time_or_none(raw_end) if is_working else None,
				"break_start": _fmt_time_or_none(item.get("break_start")) if is_working else None,
				"break_end": _fmt_time_or_none(item.get("break_end")) if is_working else None,
			}
		updates["weekly_schedule_json"] = json.dumps(normalized_map)

	if updates:
		frappe.db.set_value("Employee", emp_id, updates)

	return {
		"ok": True,
		"employee": emp_id,
		"profile": _serialize_employee_tech_summary(emp_id),
	}


@frappe.whitelist(methods=["POST"])
def record_capability(
	resource_type: str,
	resource_name: str,
	capability: str,
	include_summary: Any = False,
) -> dict[str, Any]:
	"""Idempotently record a binary Shop Capability on a Service Bay or shop technician Employee."""
	require_manager_or_advisor(_("You do not have permission to record shop capabilities."))
	res_type = require_str(resource_type, "resource_type")
	res_name = require_str(resource_name, "resource_name")
	cap_name = require_str(capability, "capability")
	result = _record_capability_impl(res_type, res_name, cap_name)
	if coerce_bool(include_summary):
		caps_text = ", ".join(result.get("capabilities") or []) or "None"
		result["summary_card"] = (
			f"Recorded capability `{result['capability']}` on {result['resource_type']} "
			f"`{result['resource_name']}` (capabilities: {caps_text})."
		)
	return result


@frappe.whitelist(methods=["POST"])
def toggle_assignment_lock(schedule_entry: str, locked: int) -> dict[str, Any]:
	"""Toggle Schedule Entry.assignment_locked (0 or 1) for a Manager or Service Advisor."""
	_assert_manager_or_advisor()

	se_name = require_str(schedule_entry, "schedule_entry")
	if not frappe.db.exists("Schedule Entry", se_name):
		frappe.throw(_("Schedule Entry '{0}' does not exist.").format(se_name), frappe.DoesNotExistError)

	if isinstance(locked, bool):
		locked_int = 1 if locked else 0
	else:
		locked_int = require_int(locked, "locked")
		if locked_int not in (0, 1):
			frappe.throw(_("locked must be 0 or 1."), frappe.ValidationError)

	doc = frappe.get_doc("Schedule Entry", se_name)
	doc.assignment_locked = locked_int
	doc.flags.ignore_validate = True
	doc.save(ignore_permissions=True)

	try:
		frappe.publish_realtime(
			"ism_calendar_update",
			{
				"schedule_entry": se_name,
				"bay": doc.service_bay,
				"date": str(doc.scheduled_date) if doc.scheduled_date else None,
			},
		)
	except Exception:
		pass

	return {
		"ok": True,
		"schedule_entry": se_name,
		"assignment_locked": locked_int,
	}
