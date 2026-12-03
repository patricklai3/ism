# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from collections.abc import Sequence
from datetime import time, timedelta
from typing import Any
from urllib.parse import quote

import frappe
from frappe import _
from frappe.utils import add_days, cint, get_url, getdate

from ism.scheduling.capacity import ShopCapacityWindow, load_bay_tags_map
from ism.scheduling.entry_queries import (
	build_holiday_checker,
	find_conflicting_bay_entries,
	find_conflicting_vehicle_entries,
)
from ism.scheduling.time_utils import get_shop_settings


def _normalize_optional_tech(technician: str | None) -> str | None:
	if technician is None:
		return None
	if not isinstance(technician, str):
		frappe.throw(_("Technician must be a string."), frappe.ValidationError)
	text = technician.strip()
	if not text or text.lower() in ("none", "null", "unassigned"):
		return None
	return text


def _throw_inactive_bay_error(bay_name: str) -> None:
	frappe.throw(
		_("Service Bay '{0}' is inactive / offline and cannot be scheduled.").format(bay_name),
		frappe.ValidationError,
	)


def resolve_service_bay_identifier(
	service_bay: str | None,
	*,
	allow_inactive: bool = False,
) -> str | None:
	"""Resolve a Service Bay by exact ID, bay_name, or unambiguous case-insensitive match."""
	if service_bay is None:
		return None
	if not isinstance(service_bay, str):
		frappe.throw(_("Service Bay must be a string."), frappe.ValidationError)
	text = service_bay.strip()
	if not text or text.lower() in ("none", "null"):
		return None

	exact_doc = frappe.db.get_value("Service Bay", text, ["name", "is_active"], as_dict=True)
	if exact_doc:
		if not allow_inactive and not cint(exact_doc.get("is_active")):
			_throw_inactive_bay_error(exact_doc["name"])
		return exact_doc["name"]

	bays = frappe.get_all("Service Bay", fields=["name", "bay_name", "is_active"], order_by="is_active desc, name asc")
	lowered = text.lower()

	# Prefer active bays on exact case-insensitive match, rejecting inactive-only matches unless allowed
	exact_matches = [
		b for b in bays
		if (b.get("name") or "").lower() == lowered or (b.get("bay_name") or "").lower() == lowered
	]
	if exact_matches:
		active_exact = [b for b in exact_matches if cint(b.get("is_active"))]
		if active_exact:
			if len(active_exact) == 1:
				return active_exact[0]["name"]
		elif len(exact_matches) == 1:
			if not allow_inactive:
				_throw_inactive_bay_error(exact_matches[0]["name"])
			return exact_matches[0]["name"]

	partial_matches = [
		b for b in bays
		if lowered in (b.get("name") or "").lower() or lowered in (b.get("bay_name") or "").lower()
	]
	active_partial = [b for b in partial_matches if cint(b.get("is_active"))]
	if not active_partial and partial_matches and not allow_inactive:
		if len(partial_matches) == 1:
			_throw_inactive_bay_error(partial_matches[0]["name"])
		frappe.throw(
			_("Service Bay '{0}' matches only inactive / offline bays and cannot be scheduled.").format(text),
			frappe.ValidationError,
		)
	candidates = active_partial or partial_matches

	if len(candidates) == 1:
		return candidates[0]["name"]
	if len(candidates) > 1:
		top_candidates = candidates[:5]
		active_names = [c["name"] for c in top_candidates if cint(c.get("is_active"))]
		tags_by_bay = load_bay_tags_map(active_names)
		formatted = []
		for c in top_candidates:
			bay_id = c["name"]
			tags = sorted(tags_by_bay.get(bay_id) or [])
			formatted.append(f"{bay_id} [{', '.join(tags)}]" if tags else bay_id)
		opts = ", ".join(formatted)
		frappe.throw(
			_("Ambiguous Service Bay '{0}'. Matching bays: {1}.").format(text, opts),
			frappe.ValidationError,
		)

	available = ", ".join(b["name"] for b in bays if cint(b.get("is_active")))
	msg = _("Service Bay '{0}' does not exist.").format(text)
	if available:
		msg += " " + _("Available bays: {0}.").format(available)
	frappe.throw(msg, frappe.DoesNotExistError)


def resolve_technician_identifier(technician: str | None) -> str | None:
	"""Resolve a technician by Employee ID or employee_name (exact or unambiguous partial)."""
	cleaned = _normalize_optional_tech(technician)
	if not cleaned:
		return None

	if frappe.db.exists("Employee", cleaned):
		return cleaned

	emp_fields = ["name", "employee_name"]
	has_shop_tech = frappe.db.has_column("Employee", "is_shop_technician")
	if has_shop_tech:
		emp_fields.append("is_shop_technician")
	employees = frappe.get_all(
		"Employee",
		filters={"status": "Active"},
		fields=emp_fields,
		order_by="employee_name asc",
	)
	lowered = cleaned.lower()

	def _prefer_shop_tech(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
		if not has_shop_tech or len(rows) <= 1:
			return rows
		techs = [r for r in rows if cint(r.get("is_shop_technician") or 0) == 1]
		return techs or rows

	exact = _prefer_shop_tech([e for e in employees if (e.get("employee_name") or "").lower() == lowered])
	if len(exact) == 1:
		return exact[0]["name"]
	if len(exact) > 1:
		opts = ", ".join(f"{e['employee_name']} ({e['name']})" for e in exact[:5])
		frappe.throw(_("Ambiguous Technician '{0}'. Matching employees: {1}.").format(cleaned, opts), frappe.ValidationError)

	partial = _prefer_shop_tech([e for e in employees if lowered in (e.get("employee_name") or "").lower()])
	if len(partial) == 1:
		return partial[0]["name"]
	if len(partial) > 1:
		opts = ", ".join(f"{e['employee_name']} ({e['name']})" for e in partial[:5])
		frappe.throw(_("Ambiguous Technician '{0}'. Matching employees: {1}.").format(cleaned, opts), frappe.ValidationError)

	frappe.throw(_("Technician '{0}' does not exist.").format(cleaned), frappe.DoesNotExistError)


def _format_services_summary(selected_services: list[str], repair_order: str | None) -> str | None:
	if not (selected_services and repair_order):
		return None

	rows = frappe.get_all(
		"Repair Order Service",
		filters={"parent": repair_order, "name": ["in", selected_services]},
		fields=["name", "service_title", "service_package", "labor_hours", "is_supplement"],
		order_by="idx asc",
	)
	by_name = {r["name"]: r for r in rows}
	lines = []
	for svc_name in selected_services:
		svc = by_name.get(svc_name)
		if not svc:
			continue
		stitle = svc.get("service_title") or svc.get("service_package") or "Service"
		supp_badge = " [Supplement]" if svc.get("is_supplement") else ""
		shours = float(svc.get("labor_hours") or 0)
		lines.append(f"- {stitle}{supp_badge} ({shours:.1f} hrs)")
	return "\n".join(lines) if lines else None


def _find_conflicting_bay_entries(
	service_bay: str,
	scheduled_date: str,
	scheduled_time: str | time | timedelta,
	duration_minutes: int | float,
	exclude_entry: str | None = None,
) -> list[dict[str, Any]]:
	"""Return blocking Schedule Entry records overlapping the proposed bay window."""
	settings = get_shop_settings()
	holiday_fn = build_holiday_checker(
		settings.get("holiday_list"),
		add_days(getdate(scheduled_date), -30),
	)
	entries = find_conflicting_bay_entries(
		service_bay=service_bay,
		scheduled_date=scheduled_date,
		scheduled_time=scheduled_time,
		duration_minutes=duration_minutes,
		exclude_entry=exclude_entry,
		is_holiday_fn=holiday_fn,
	)
	base_url = get_url()
	return [
		{
			"name": entry["name"],
			"repair_order": entry.get("repair_order"),
			"service_bay": entry.get("service_bay"),
			"assigned_technician": entry.get("assigned_technician"),
			"scheduled_date": str(entry.get("scheduled_date")),
			"scheduled_time": str(entry.get("scheduled_time"))[:5],
			"completion_date": str(entry.get("completion_date") or entry.get("scheduled_date")),
			"completion_time": str(entry.get("completion_time") or "")[:5],
			"status": entry.get("status"),
			"desk_url": f"{base_url}/app/schedule-entry/{quote(entry['name'], safe='')}",
		}
		for entry in entries
	]


def _find_conflicting_vehicle_entries(
	target_entry: Any,
	scheduled_date: str,
	scheduled_time: str | time | timedelta,
	duration_minutes: int | float,
	exclude_entry: str | None = None,
) -> list[dict[str, Any]]:
	"""Return blocking Schedule Entry records overlapping the proposed window for the same vehicle or phone."""
	settings = get_shop_settings()
	holiday_fn = build_holiday_checker(
		settings.get("holiday_list"),
		add_days(getdate(scheduled_date), -30),
	)
	entries = find_conflicting_vehicle_entries(
		target_entry=target_entry,
		scheduled_date=scheduled_date,
		scheduled_time=scheduled_time,
		duration_minutes=duration_minutes,
		exclude_entry=exclude_entry,
		is_holiday_fn=holiday_fn,
	)
	base_url = get_url()
	return [
		{
			"name": entry["name"],
			"repair_order": entry.get("repair_order"),
			"repair_vehicle": entry.get("repair_vehicle"),
			"service_bay": entry.get("service_bay"),
			"assigned_technician": entry.get("assigned_technician"),
			"scheduled_date": str(entry.get("scheduled_date")),
			"scheduled_time": str(entry.get("scheduled_time"))[:5],
			"completion_date": str(entry.get("completion_date") or entry.get("scheduled_date")),
			"completion_time": str(entry.get("completion_time") or "")[:5],
			"status": entry.get("status"),
			"conflict_match_kind": entry.get("_conflict_match_kind") or "vehicle",
			"desk_url": f"{base_url}/app/schedule-entry/{quote(entry['name'], safe='')}",
		}
		for entry in entries
	]


def _find_nearest_alternative_slots(
	scheduled_date: str,
	scheduled_time: str,
	duration_minutes: int | float,
	service_bay: str | None = None,
	technician: str | None = None,
	max_alternatives: int = 5,
	vehicle_identity: Any | None = None,
	exclude_entry: str | None = None,
	required_skills: Any | None = None,
) -> list[dict[str, Any]]:
	"""Find nearest open alternative slots on the requested date or subsequent days."""
	try:
		req_dt = getdate(scheduled_date)
	except Exception:
		req_dt = getdate()

	req_hhmm = str(scheduled_time)[:5]
	end_dt = add_days(req_dt, 7)
	window = ShopCapacityWindow(
		start_date=req_dt,
		end_date=end_dt,
		skip_holidays=True,
		exclude_entry=exclude_entry,
		vehicle_identity=vehicle_identity,
		required_skills=required_skills,
	)

	alternatives: list[dict[str, Any]] = []
	for cur_dt in window.iter_dates():
		day_slots = window.slots_for_date(cur_dt, duration_minutes)
		if not day_slots:
			continue
		if cur_dt == req_dt:
			later = [s for s in day_slots if (s.get("start_time") or "") >= req_hhmm]
			earlier = [s for s in day_slots if (s.get("start_time") or "") < req_hhmm]
			ordered = later + earlier
		else:
			ordered = day_slots

		for slot in ordered:
			avail_bays = slot.get("available_bay_ids") or []
			avail_techs = slot.get("available_technician_ids") or []
			if technician and avail_techs and technician not in avail_techs:
				continue
			preferred_bay = service_bay if (service_bay and service_bay in avail_bays) else (avail_bays[0] if avail_bays else None)
			alternatives.append({
				"date": str(cur_dt),
				"start_time": slot.get("start_time"),
				"service_bay": preferred_bay,
				"available_bay_ids": avail_bays,
				"available_technician_ids": avail_techs,
				"effective_capacity": slot.get("effective_capacity"),
			})
			if len(alternatives) >= max_alternatives:
				return alternatives

	# If technician-specific search yielded nothing, retry without technician filter
	if technician and not alternatives:
		return _find_nearest_alternative_slots(
			scheduled_date=scheduled_date,
			scheduled_time=scheduled_time,
			duration_minutes=duration_minutes,
			service_bay=service_bay,
			technician=None,
			max_alternatives=max_alternatives,
			vehicle_identity=vehicle_identity,
			exclude_entry=exclude_entry,
			required_skills=required_skills,
		)
	return alternatives


def build_conflict_feedback(
	conflict_type: str,
	message: str,
	scheduled_date: str,
	scheduled_time: str,
	duration_minutes: int | float,
	service_bay: str | None = None,
	technician: str | None = None,
	repair_order: str | None = None,
	schedule_entry_name: str | None = None,
	conflicting_entries: list[dict[str, Any]] | None = None,
	vehicle_identity: Any | None = None,
	required_skills: Any | None = None,
	warnings: Sequence[str] | None = None,
) -> dict[str, Any]:
	"""Build structured conflict response with deep links, resource IDs, and nearest alternatives."""
	base_url = get_url()
	urls: dict[str, str] = {
		"calendar": f"{base_url}/app/schedule-entry/view/calendar",
	}
	if repair_order:
		urls["repair_order"] = f"{base_url}/app/repair-order/{quote(repair_order, safe='')}"
	if schedule_entry_name:
		urls["schedule_entry"] = f"{base_url}/app/schedule-entry/{quote(schedule_entry_name, safe='')}"
	if service_bay:
		urls["service_bay"] = f"{base_url}/app/service-bay/{quote(service_bay, safe='')}"
	if technician:
		urls["technician"] = f"{base_url}/app/employee/{quote(technician, safe='')}"

	conflicts = conflicting_entries or []
	for item in conflicts:
		if item.get("name") and "desk_url" not in item:
			item["desk_url"] = f"{base_url}/app/schedule-entry/{quote(item['name'], safe='')}"
	if conflicts and conflicts[0].get("name"):
		urls["conflicting_entry"] = f"{base_url}/app/schedule-entry/{quote(conflicts[0]['name'], safe='')}"

	alt_vehicle_identity = vehicle_identity
	if alt_vehicle_identity is None and repair_order:
		alt_vehicle_identity = {"repair_order": repair_order}

	alternatives = _find_nearest_alternative_slots(
		scheduled_date=scheduled_date,
		scheduled_time=scheduled_time,
		duration_minutes=duration_minutes,
		service_bay=None if conflict_type == "bay_conflict" else service_bay,
		technician=None if conflict_type in ("technician_conflict", "technician_on_leave") else technician,
		vehicle_identity=alt_vehicle_identity,
		exclude_entry=schedule_entry_name,
		required_skills=required_skills,
	)

	feedback: dict[str, Any] = {
		"status": "conflict",
		"conflict": True,
		"conflict_type": conflict_type,
		"message": message,
		"requested_date": str(scheduled_date),
		"requested_time": str(scheduled_time)[:5],
		"service_bay": service_bay,
		"assigned_technician": technician,
		"repair_order": repair_order,
		"resources": {
			"service_bay": service_bay,
			"technician": technician,
			"repair_order": repair_order,
		},
		"conflicting_entries": conflicts,
		"urls": urls,
		"alternative_slots": alternatives,
	}
	if warnings:
		feedback["warnings"] = list(warnings)
	return feedback


def _release_savepoint_safe(savepoint_name: str) -> None:
	if hasattr(frappe.db, "release_savepoint"):
		try:
			frappe.db.release_savepoint(savepoint_name)
		except Exception:
			pass


def _rollback_savepoint_safe(savepoint_name: str) -> None:
	try:
		frappe.db.rollback(save_point=savepoint_name)
	except Exception:
		pass


def _sync_allocated_ro_services(
	repair_order: str | None,
	schedule_entry_name: str,
	service_names: Sequence[str],
	assigned_technician: str | None,
) -> None:
	"""Link selected Repair Order Service rows to schedule_entry and sync assigned_technician."""
	if not repair_order or not frappe.db.exists("DocType", "Repair Order Service"):
		return
	has_se_col = frappe.db.has_column("Repair Order Service", "schedule_entry")
	if not has_se_col:
		return

	if service_names:
		update_vals: dict[str, Any] = {"schedule_entry": schedule_entry_name}
		if assigned_technician is not None:
			update_vals["assigned_technician"] = assigned_technician
		frappe.db.set_value(
			"Repair Order Service",
			{"parent": repair_order, "parenttype": "Repair Order", "name": ["in", list(service_names)]},
			update_vals,
			update_modified=False,
		)
	elif assigned_technician is not None:
		frappe.db.set_value(
			"Repair Order Service",
			{"parent": repair_order, "parenttype": "Repair Order", "schedule_entry": schedule_entry_name},
			"assigned_technician",
			assigned_technician,
			update_modified=False,
		)
