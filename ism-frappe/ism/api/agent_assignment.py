# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Thin batched Agent API endpoints for off-server technician assignment rebalancing (ism-agent-os)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, get_url, getdate, now_datetime, today

from ism.api._validation import optional_str, parse_json_arg, require_str
from ism.api.agent_serializers import build_agent_envelope
from ism.permissions import require_manager_or_advisor
from ism.scheduling.assignment import (
	REBALANCEABLE_STATUSES,
	acquire_canonical_rebalance_locks,
	sync_entry_assignment_to_related,
)
from ism.scheduling.capacity import INACTIVE_WORK_STATUSES, NON_BLOCKING_ENTRY_STATUSES
from ism.scheduling.entry_queries import (
	build_holiday_checker,
	entry_datetimes,
	fetch_blocking_entries,
	intervals_overlap,
)
from ism.scheduling.shifts import (
	DAY_NAMES,
	apply_leave_to_shift_window,
	fetch_leaves_with_period,
	get_technician_shift_window,
	is_interval_within_shift,
)
from ism.scheduling.skills import (
	get_required_skills_for_schedule_entry,
	is_technician_qualified,
	load_active_technician_employee_ids,
	load_active_technician_profiles,
)
from ism.scheduling.time_utils import (
	calculate_working_span,
	get_shop_settings,
	normalize_date,
	normalize_time,
	to_timedelta,
)


def _fmt_dt(val: Any) -> str | None:
	if val is None or val == "":
		return None
	text = str(val).strip()
	return text or None


def _fmt_time(val: Any) -> str | None:
	if val is None or str(val).strip() == "":
		return None
	return normalize_time(val)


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


def _resolve_rebalance_profiles(
	emp_ids: Sequence[str],
	emp_name_map: dict[str, str] | None = None,
) -> tuple[dict[str, dict[str, Any]], bool]:
	"""Load active Technician Profiles, or synthesize generalist fallbacks when zero active profiles exist.

	Returns ``(profiles_by_emp_id, using_generalist_fallback)``. Strict profile/skill enforcement
	remains active whenever at least one active ``Technician Profile`` exists in the database.
	"""
	if not emp_ids:
		return ({}, False)

	profiles = load_active_technician_profiles(emp_ids)
	if profiles:
		return (profiles, False)

	has_profile_dt = bool(frappe.db.exists("DocType", "Technician Profile"))
	if has_profile_dt and frappe.db.exists("Technician Profile", {"is_active": 1}):
		return ({}, False)

	inactive_ids: set[str] = set()
	if has_profile_dt:
		rows = frappe.get_all(
			"Technician Profile",
			filters={"employee": ["in", list(emp_ids)], "is_active": 0},
			pluck="employee",
			ignore_permissions=True,
		)
		inactive_ids = {str(emp) for emp in rows if emp}

	names = emp_name_map or {}
	fallback_profiles: dict[str, dict[str, Any]] = {}
	for emp_id in emp_ids:
		if emp_id in inactive_ids:
			continue
		fallback_profiles[emp_id] = {
			"name": None,
			"employee": emp_id,
			"employee_name": names.get(emp_id) or emp_id,
			"is_active": 1,
			"assignment_tier": 1,
			"target_load_weight": 1.0,
			"daily_soft_cap_pct": None,
			"skills": {},
			"weekly_schedule": {},
		}
	return (fallback_profiles, True)


def _serialize_weekly_schedule(raw_schedule: Any) -> dict[str, dict[str, Any]]:
	out: dict[str, dict[str, Any]] = {}
	if not isinstance(raw_schedule, dict):
		return out
	for day in DAY_NAMES:
		row = raw_schedule.get(day)
		if not isinstance(row, dict):
			continue
		out[day] = {
			"day_of_week": day,
			"is_working_day": 1 if cint(row.get("is_working_day", 1)) else 0,
			"shift_start": _fmt_time(row.get("shift_start")),
			"shift_end": _fmt_time(row.get("shift_end")),
			"break_start": _fmt_time(row.get("break_start")),
			"break_end": _fmt_time(row.get("break_end")),
		}
	return out


def _compute_entries_frt_hours(entries: Sequence[dict[str, Any]]) -> dict[str, float]:
	"""Resolve fairness-eligible FRT hours per Schedule Entry (excluding Cancelled, No Show, comebacks)."""
	result: dict[str, float] = {}
	if not entries:
		return result

	ro_names: list[str] = []
	for se in entries:
		se_name = str(se.get("name") or "")
		if not se_name:
			continue
		status = (se.get("status") or "").strip()
		if status in INACTIVE_WORK_STATUSES or cint(se.get("is_comeback") or 0):
			result[se_name] = 0.0
			continue
		ro = (se.get("repair_order") or "").strip()
		if ro:
			ro_names.append(ro)

	unique_ros = list(dict.fromkeys(ro_names))
	ros_by_parent: dict[str, list[dict[str, Any]]] = {}
	ro_active_se_count: dict[str, int] = {}

	if unique_ros and frappe.db.exists("DocType", "Repair Order Service"):
		ros_fields = ["name", "parent", "status", "labor_hours"]
		if frappe.db.has_column("Repair Order Service", "schedule_entry"):
			ros_fields.append("schedule_entry")
		if frappe.db.has_column("Repair Order Service", "is_comeback"):
			ros_fields.append("is_comeback")

		ros_rows = frappe.get_all(
			"Repair Order Service",
			filters={"parent": ["in", unique_ros], "parenttype": "Repair Order"},
			fields=ros_fields,
			ignore_permissions=True,
			limit_page_length=0,
		)
		for row in ros_rows:
			parent = row.get("parent")
			if parent:
				ros_by_parent.setdefault(str(parent), []).append(dict(row))

		se_rows = frappe.get_all(
			"Schedule Entry",
			filters={
				"repair_order": ["in", unique_ros],
				"status": ["not in", list(INACTIVE_WORK_STATUSES)],
			},
			fields=["name", "repair_order"],
			ignore_permissions=True,
			limit_page_length=0,
		)
		for row in se_rows:
			ro = row.get("repair_order")
			if ro:
				ro_active_se_count[str(ro)] = ro_active_se_count.get(str(ro), 0) + 1

	for se in entries:
		se_name = str(se.get("name") or "")
		if not se_name or se_name in result:
			continue
		ro = (se.get("repair_order") or "").strip()
		fallback_hours = max(0.0, flt(se.get("estimated_duration") or 0.0) / 60.0)
		if not ro or ro not in ros_by_parent:
			result[se_name] = round(fallback_hours, 4)
			continue

		non_declined = [r for r in ros_by_parent[ro] if (r.get("status") or "").strip() != "Declined"]
		linked = [r for r in non_declined if (r.get("schedule_entry") or "").strip() == se_name]
		if linked:
			non_comeback = [r for r in linked if not cint(r.get("is_comeback") or 0)]
			if not non_comeback:
				result[se_name] = 0.0
				continue
			frt_sum = sum(max(0.0, flt(r.get("labor_hours") or 0.0)) for r in non_comeback)
			result[se_name] = round(frt_sum if frt_sum > 0 else fallback_hours, 4)
			continue

		if ro_active_se_count.get(ro, 0) == 1 and non_declined:
			non_comeback = [r for r in non_declined if not cint(r.get("is_comeback") or 0)]
			if not non_comeback:
				result[se_name] = 0.0
				continue
			frt_sum = sum(max(0.0, flt(r.get("labor_hours") or 0.0)) for r in non_comeback)
			result[se_name] = round(frt_sum if frt_sum > 0 else fallback_hours, 4)
			continue

		result[se_name] = round(fallback_hours, 4)

	return result


def detect_leave_conflicts_for_entries(
	entries: Sequence[dict[str, Any]],
	*,
	profiles: dict[str, dict[str, Any]],
	leaves_by_emp: dict[str, list[dict[str, Any]]],
	settings: dict[str, Any],
	is_holiday_fn: Any,
) -> list[dict[str, Any]]:
	"""Identify blocking Schedule Entries whose assigned technician has a shift/leave conflict on any working segment."""
	conflicts: list[dict[str, Any]] = []
	for entry in entries:
		tech = (entry.get("assigned_technician") or "").strip()
		if not tech or (entry.get("status") or "").strip() in NON_BLOCKING_ENTRY_STATUSES:
			continue
		emp_leaves = leaves_by_emp.get(tech)
		if not emp_leaves:
			continue

		profile = profiles.get(tech)
		span = calculate_working_span(
			entry.get("scheduled_date"),
			entry.get("scheduled_time") or "08:00:00",
			entry.get("estimated_duration") or 60,
			is_holiday_fn=is_holiday_fn,
		)
		conflict_dates: list[str] = []
		leave_names: list[str] = []
		for seg in span.get("segments") or ():
			seg_date = seg.get("date")
			if not seg_date:
				continue
			seg_leaves: list[dict[str, Any]] = []
			for lv in emp_leaves:
				f_str = normalize_date(lv.get("from_date")) or str(lv.get("from_date") or "")
				t_str = normalize_date(lv.get("to_date")) or str(lv.get("to_date") or "")
				if f_str and t_str and f_str <= seg_date <= t_str:
					seg_leaves.append(lv)
			if not seg_leaves:
				continue
			raw_shift = get_technician_shift_window(profile, seg_date, settings=settings)
			eff_shift = apply_leave_to_shift_window(raw_shift, seg_leaves, seg_date)
			if eff_shift == raw_shift:
				continue
			seg_start = to_timedelta(seg["start_time"])
			seg_end = to_timedelta(seg["end_time"])
			if is_interval_within_shift(seg_start, seg_end, eff_shift):
				continue
			if eff_shift is not None and raw_shift is not None:
				hit_am = eff_shift["start"] > raw_shift["start"] and seg_start < eff_shift["start"]
				hit_pm = eff_shift["end"] < raw_shift["end"] and seg_end > eff_shift["end"]
				if not (hit_am or hit_pm):
					continue
			if seg_date not in conflict_dates:
				conflict_dates.append(seg_date)
			for lv in seg_leaves:
				lv_name = str(lv.get("name") or "").strip()
				if lv_name and lv_name not in leave_names:
					leave_names.append(lv_name)

		if conflict_dates:
			conflicts.append(
				{
					"schedule_entry": str(entry["name"]),
					"repair_order": entry.get("repair_order") or None,
					"assigned_technician": tech,
					"scheduled_date": normalize_date(entry.get("scheduled_date")) or str(entry.get("scheduled_date") or ""),
					"scheduled_time": _fmt_time(entry.get("scheduled_time")),
					"status": (entry.get("status") or "").strip(),
					"assignment_locked": cint(entry.get("assignment_locked") or 0),
					"conflict_dates": conflict_dates,
					"leave_names": leave_names,
				}
			)
	return conflicts


@frappe.whitelist(methods=["GET"])
def get_rebalance_inputs(
	target_date: str | None = None,
	fairness_window_days: int = 7,
	include_summary: Any = False,
) -> dict[str, Any]:
	"""Return batched technician profiles, skills, leaves, fairness-window entries, and RO context for Agent OS."""
	require_manager_or_advisor(_("You do not have permission to read rebalance inputs."))
	frappe.has_permission("Schedule Entry", "read", throw=True)

	raw_date = optional_str(target_date, "target_date")
	iso_date = normalize_date(raw_date) if raw_date else today()
	t_date = getdate(iso_date)
	w_days = max(1, min(30, cint(fairness_window_days) or 7))
	window_start = add_days(t_date, -(w_days - 1))
	window_start_str = str(window_start)
	lookback_str = str(add_days(window_start, -14))

	shop = get_shop_settings()
	holiday_dates: list[str] = []
	holiday_list = shop.get("holiday_list")
	if holiday_list and frappe.db.exists("DocType", "Holiday"):
		h_rows = frappe.get_all(
			"Holiday",
			filters={"parent": holiday_list},
			fields=["holiday_date"],
			ignore_permissions=True,
			limit_page_length=0,
		)
		holiday_dates = sorted({str(r["holiday_date"]) for r in h_rows if r.get("holiday_date")})

	shop_hours = {
		"operating_hours_start": _fmt_time(shop.get("operating_hours_start")) or "08:00:00",
		"operating_hours_end": _fmt_time(shop.get("operating_hours_end")) or "17:00:00",
		"break_start": _fmt_time(shop.get("break_start")),
		"break_end": _fmt_time(shop.get("break_end")),
		"default_diagnostic_duration": max(15, cint(shop.get("default_diagnostic_duration") or 60)),
		"holiday_dates": holiday_dates,
	}

	# 1. Active Technician Skills
	skills_out: list[dict[str, Any]] = []
	if frappe.db.exists("DocType", "Technician Skill"):
		for row in frappe.get_all(
			"Technician Skill",
			filters={"is_active": 1},
			fields=["name", "scarcity_weight", "description"],
			order_by="name asc",
			ignore_permissions=True,
			limit_page_length=0,
		):
			skills_out.append(
				{
					"name": str(row["name"]),
					"scarcity_weight": max(0.1, flt(row.get("scarcity_weight") or 1.0)),
					"description": row.get("description") or "",
				}
			)

	# 2. Active Technician Employees + Profiles
	emp_ids = load_active_technician_employee_ids(settings=shop)
	emp_name_map: dict[str, str] = {}
	if emp_ids and frappe.db.exists("DocType", "Employee"):
		for row in frappe.get_all(
			"Employee",
			filters={"name": ["in", emp_ids]},
			fields=["name", "employee_name"],
			ignore_permissions=True,
			limit_page_length=0,
		):
			emp_name_map[str(row["name"])] = str(row.get("employee_name") or row["name"])

	profiles, generalist_fallback = _resolve_rebalance_profiles(emp_ids, emp_name_map)
	technicians_out: list[dict[str, Any]] = []
	for emp_id in sorted(profiles.keys()):
		prof = profiles[emp_id]
		skills_serialized = {
			skill_name: {
				"skill": skill_name,
				"max_difficulty": cint(comp.get("max_difficulty") or 0),
				"skill_role": str(comp.get("skill_role") or "Standard"),
			}
			for skill_name, comp in (prof.get("skills") or {}).items()
		}
		technicians_out.append(
			{
				"employee": emp_id,
				"employee_name": prof.get("employee_name") or emp_name_map.get(emp_id) or emp_id,
				"profile_name": prof.get("name"),
				"is_active": cint(prof.get("is_active", 1)),
				"assignment_tier": max(1, cint(prof.get("assignment_tier") or 1)),
				"target_load_weight": max(0.01, flt(prof.get("target_load_weight") or 1.0)),
				"daily_soft_cap_pct": (
					flt(prof["daily_soft_cap_pct"]) if prof.get("daily_soft_cap_pct") not in (None, "") else None
				),
				"skills": skills_serialized,
				"weekly_schedule": _serialize_weekly_schedule(prof.get("weekly_schedule")),
			}
		)

	# 3. Schedule Entries covering fairness window + target_date blocking entries
	se_fields = [
		"name",
		"repair_order",
		"entry_type",
		"service_bay",
		"assigned_technician",
		"scheduled_date",
		"scheduled_time",
		"estimated_duration",
		"completion_date",
		"completion_time",
		"status",
		"waiter_preference",
		"booked_packages_json",
		"creation",
		"modified",
	]
	for opt_col in ("assignment_locked", "assignment_mode", "assignment_reason", "is_comeback", "required_skills_json"):
		if frappe.db.has_column("Schedule Entry", opt_col):
			se_fields.append(opt_col)

	se = frappe.qb.DocType("Schedule Entry")
	window_rows = (
		frappe.qb.from_(se)
		.select(*(getattr(se, f) for f in se_fields))
		.where(se.status.notin(list(INACTIVE_WORK_STATUSES)))
		.where(se.scheduled_date <= iso_date)
		.where(
			(se.completion_date >= window_start_str)
			| (se.completion_date.isnull() & (se.scheduled_date >= lookback_str))
		)
		.orderby(se.scheduled_date)
		.orderby(se.scheduled_time)
		.orderby(se.name)
		.run(as_dict=True)
	)

	frt_map = _compute_entries_frt_hours(window_rows)
	is_holiday_fn = build_holiday_checker(holiday_list, min_date=window_start)

	max_date_str = iso_date
	target_day_rows: list[dict[str, Any]] = []
	target_ro_names: list[str] = []
	window_entries_out: list[dict[str, Any]] = []

	def _serialize_window_entry(
		row: dict[str, Any],
		sched_str: str,
		comp_str: str | None,
		reqs: list[list[Any]],
		frt_hours: float,
	) -> dict[str, Any]:
		return {
			"name": str(row["name"]),
			"repair_order": row.get("repair_order") or None,
			"entry_type": row.get("entry_type") or "",
			"service_bay": row.get("service_bay") or None,
			"assigned_technician": row.get("assigned_technician") or None,
			"scheduled_date": sched_str,
			"scheduled_time": _fmt_time(row.get("scheduled_time")) or "08:00:00",
			"estimated_duration": max(1, cint(row.get("estimated_duration") or 60)),
			"completion_date": comp_str or sched_str,
			"completion_time": _fmt_time(row.get("completion_time")),
			"status": (row.get("status") or "").strip(),
			"waiter_preference": (row.get("waiter_preference") or "Drop-Off").strip() or "Drop-Off",
			"assignment_locked": cint(row.get("assignment_locked") or 0),
			"assignment_mode": (row.get("assignment_mode") or "Auto").strip() or "Auto",
			"assignment_reason": row.get("assignment_reason") or "",
			"is_comeback": cint(row.get("is_comeback") or 0),
			"required_skills": reqs,
			"frt_hours": frt_hours,
			"creation": _fmt_dt(row.get("creation")),
			"modified": _fmt_dt(row.get("modified")),
		}

	for row in window_rows:
		se_name = str(row["name"])
		sched_str = normalize_date(row.get("scheduled_date")) or str(row.get("scheduled_date") or "")
		comp_raw = row.get("completion_date")
		comp_str = (normalize_date(comp_raw) or str(comp_raw)) if comp_raw else None
		if comp_str and comp_str > max_date_str:
			max_date_str = comp_str
		elif not comp_str and sched_str:
			span = calculate_working_span(
				sched_str,
				row.get("scheduled_time") or "08:00:00",
				row.get("estimated_duration") or 60,
				is_holiday_fn=is_holiday_fn,
			)
			derived_comp = normalize_date(span.get("completion_date")) or sched_str
			if derived_comp > max_date_str:
				max_date_str = derived_comp
			comp_str = derived_comp

		overlaps_target = bool(sched_str and sched_str <= iso_date and (comp_str or sched_str) >= iso_date)
		reqs: list[list[Any]] = []
		if overlaps_target:
			target_day_rows.append(row)
			reqs = (
				[]
				if generalist_fallback
				else [[s, d] for s, d in get_required_skills_for_schedule_entry(row)]
			)
			ro_name = (row.get("repair_order") or "").strip()
			if ro_name and ro_name not in target_ro_names:
				target_ro_names.append(ro_name)

		window_entries_out.append(
			_serialize_window_entry(row, sched_str, comp_str, reqs, flt(frt_map.get(se_name, 0.0)))
		)

	if max_date_str > iso_date:
		future_rows = (
			frappe.qb.from_(se)
			.select(*(getattr(se, f) for f in se_fields))
			.where(se.status.notin(list(INACTIVE_WORK_STATUSES)))
			.where(se.scheduled_date > iso_date)
			.where(se.scheduled_date <= max_date_str)
			.orderby(se.scheduled_date)
			.orderby(se.scheduled_time)
			.orderby(se.name)
			.run(as_dict=True)
		)
		for row in future_rows:
			sched_str = normalize_date(row.get("scheduled_date")) or str(row.get("scheduled_date") or "")
			comp_raw = row.get("completion_date")
			comp_str = (normalize_date(comp_raw) or str(comp_raw)) if comp_raw else None
			if not comp_str and sched_str:
				span = calculate_working_span(
					sched_str,
					row.get("scheduled_time") or "08:00:00",
					row.get("estimated_duration") or 60,
					is_holiday_fn=is_holiday_fn,
				)
				comp_str = normalize_date(span.get("completion_date")) or sched_str
			window_entries_out.append(_serialize_window_entry(row, sched_str, comp_str, [], 0.0))

	# 4. Approved Leave Applications across [window_start, max_date_str]
	profile_emp_ids = sorted(profiles.keys())
	leaves_by_emp = fetch_leaves_with_period(profile_emp_ids, window_start_str, max_date_str)
	leaves_out: list[dict[str, Any]] = []
	for emp_id in profile_emp_ids:
		for lv in leaves_by_emp.get(emp_id, ()):
			leaves_out.append(
				{
					"name": str(lv.get("name") or ""),
					"employee": emp_id,
					"from_date": normalize_date(lv.get("from_date")) or str(lv.get("from_date") or ""),
					"to_date": normalize_date(lv.get("to_date")) or str(lv.get("to_date") or ""),
					"half_day": cint(lv.get("half_day") or 0),
					"half_day_date": normalize_date(lv.get("half_day_date")) if lv.get("half_day_date") else None,
					"ism_half_day_period": lv.get("ism_half_day_period") or None,
				}
			)

	# 5. RO Context for target_date entries (sticky continuity + parts hold / operational context)
	ro_context: dict[str, dict[str, Any]] = {}
	if target_ro_names and frappe.db.exists("DocType", "Repair Order"):
		ro_fields = ["name", "status", "approval_status", "vehicle_location", "picked_up_at"]
		if frappe.db.has_column("Repair Order", "manual_parts_hold"):
			ro_fields.append("manual_parts_hold")
		ro_rows = frappe.get_all(
			"Repair Order",
			filters={"name": ["in", target_ro_names]},
			fields=ro_fields,
			ignore_permissions=True,
			limit_page_length=0,
		)
		services_by_ro: dict[str, list[dict[str, Any]]] = {}
		if frappe.db.exists("DocType", "Repair Order Service"):
			ros_fields = ["name", "parent", "idx", "service_title", "status", "labor_hours", "assigned_technician"]
			for opt in ("schedule_entry", "is_comeback", "original_technician"):
				if frappe.db.has_column("Repair Order Service", opt):
					ros_fields.append(opt)
			for s in frappe.get_all(
				"Repair Order Service",
				filters={"parent": ["in", target_ro_names], "parenttype": "Repair Order"},
				fields=ros_fields,
				order_by="parent asc, idx asc",
				ignore_permissions=True,
				limit_page_length=0,
			):
				if (s.get("status") or "").strip() == "Declined":
					continue
				services_by_ro.setdefault(str(s["parent"]), []).append(
					{
						"name": str(s["name"]),
						"service_title": s.get("service_title") or "",
						"status": (s.get("status") or "").strip(),
						"labor_hours": flt(s.get("labor_hours") or 0.0),
						"assigned_technician": s.get("assigned_technician") or None,
						"schedule_entry": s.get("schedule_entry") or None,
						"is_comeback": cint(s.get("is_comeback") or 0),
						"original_technician": s.get("original_technician") or None,
					}
				)

		prior_entries_by_ro: dict[str, list[dict[str, Any]]] = {}
		for pe in frappe.get_all(
			"Schedule Entry",
			filters={
				"repair_order": ["in", target_ro_names],
				"status": ["not in", list(INACTIVE_WORK_STATUSES)],
			},
			fields=[
				"name",
				"repair_order",
				"entry_type",
				"status",
				"assigned_technician",
				"scheduled_date",
				"scheduled_time",
				"modified",
			],
			order_by="scheduled_date desc, scheduled_time desc, modified desc",
			ignore_permissions=True,
			limit_page_length=0,
		):
			ro_key = str(pe.get("repair_order") or "")
			if ro_key:
				prior_entries_by_ro.setdefault(ro_key, []).append(
					{
						"name": str(pe["name"]),
						"entry_type": pe.get("entry_type") or "",
						"status": (pe.get("status") or "").strip(),
						"assigned_technician": pe.get("assigned_technician") or None,
						"scheduled_date": normalize_date(pe.get("scheduled_date")) or str(pe.get("scheduled_date") or ""),
						"scheduled_time": _fmt_time(pe.get("scheduled_time")),
						"modified": _fmt_dt(pe.get("modified")),
					}
				)

		for ro in ro_rows:
			r_name = str(ro["name"])
			ro_context[r_name] = {
				"name": r_name,
				"status": (ro.get("status") or "").strip(),
				"approval_status": (ro.get("approval_status") or "").strip(),
				"manual_parts_hold": cint(ro.get("manual_parts_hold") or 0),
				"vehicle_location": (ro.get("vehicle_location") or "").strip(),
				"picked_up_at": _fmt_dt(ro.get("picked_up_at")),
				"services": services_by_ro.get(r_name, []),
				"prior_entries": prior_entries_by_ro.get(r_name, []),
			}

	# 6. Pre-flagged Leave Conflicts on target_date
	leave_conflicts = detect_leave_conflicts_for_entries(
		target_day_rows,
		profiles=profiles,
		leaves_by_emp=leaves_by_emp,
		settings=shop,
		is_holiday_fn=is_holiday_fn,
	)

	data = {
		"date": iso_date,
		"server_now": _fmt_dt(now_datetime()),
		"fairness_window_days": w_days,
		"window_start_date": window_start_str,
		"shop_hours": shop_hours,
		"counts": {
			"technicians": len(technicians_out),
			"skills": len(skills_out),
			"leaves": len(leaves_out),
			"window_entries": len(window_entries_out),
			"target_day_entries": len(target_day_rows),
			"leave_conflicts": len(leave_conflicts),
		},
		"skills": skills_out,
		"technicians": technicians_out,
		"leaves": leaves_out,
		"window_entries": window_entries_out,
		"ro_context": ro_context,
		"leave_conflicts": leave_conflicts,
	}

	return build_agent_envelope(
		success=True,
		urls={"calendar": f"{get_url()}/app/schedule-entry/view/calendar/default"},
		data=data,
		message=_("Fetched rebalance inputs for {0}: {1} technicians, {2} target-day entries, {3} leave conflicts.").format(
			iso_date,
			len(technicians_out),
			len(target_day_rows),
			len(leave_conflicts),
		),
		include_summary=include_summary,
		summary_builder=lambda: (
			f"### Rebalance Inputs ({iso_date})\n"
			f"- **Technicians**: `{len(technicians_out)}` | **Target-Day Entries**: `{len(target_day_rows)}`\n"
			f"- **Leave Conflicts**: `{len(leave_conflicts)}` | **Window**: `{w_days}d`"
		),
	)


@frappe.whitelist(methods=["POST"])
def apply_rebalance_assignments(
	target_date: str,
	assignments: list[dict[str, Any]] | str,
	include_summary: Any = False,
) -> dict[str, Any]:
	"""Atomically apply Agent OS technician reassignments under canonical FOR UPDATE locks and hard-invariant checks.

	Never modifies `service_bay` or `scheduled_time`. Enforces lock status, rebalanceable status,
	skill qualification, shift/leave coverage, and zero time overlap under current reads.
	"""
	require_manager_or_advisor(_("You do not have permission to apply technician assignments."))
	frappe.has_permission("Schedule Entry", "write", throw=True)

	iso_date = normalize_date(require_str(target_date, "target_date"))
	if getdate(iso_date) < getdate(today()):
		frappe.throw(_("Cannot rebalance past date '{0}'.").format(iso_date), frappe.ValidationError)

	parsed = parse_json_arg(assignments, label="assignments")
	if not isinstance(parsed, list) or not parsed:
		frappe.throw(_("`assignments` must be a non-empty JSON array of objects."), frappe.ValidationError)

	validated: list[tuple[str, str, str]] = []
	seen_entries: set[str] = set()
	for idx, item in enumerate(parsed):
		if not isinstance(item, dict):
			frappe.throw(_("assignments[{0}] must be an object.").format(idx), frappe.ValidationError)
		se_name = str(item.get("schedule_entry") or "").strip()
		if not se_name:
			frappe.throw(_("assignments[{0}].schedule_entry is required.").format(idx), frappe.ValidationError)
		if se_name in seen_entries:
			frappe.throw(
				_("Duplicate schedule_entry '{0}' in assignments payload.").format(se_name),
				frappe.ValidationError,
			)
		seen_entries.add(se_name)

		to_tech = str(item.get("to_tech") or item.get("assigned_technician") or "").strip()
		if not to_tech:
			frappe.throw(_("assignments[{0}].to_tech is required.").format(idx), frappe.ValidationError)
		if not frappe.db.exists("Employee", to_tech):
			frappe.throw(
				_("Technician Employee '{0}' does not exist.").format(to_tech),
				frappe.DoesNotExistError,
			)

		reason = str(item.get("reason") or "Rebalanced by ISM Agent OS").strip()[:500]
		validated.append((se_name, to_tech, reason))

	shop = get_shop_settings()
	sp = f"ism_rebal_{frappe.generate_hash(length=8)}"
	frappe.db.savepoint(sp)
	try:
		acquire_canonical_rebalance_locks(iso_date, shop)

		active_emp_ids = load_active_technician_employee_ids(settings=shop)
		profiles, generalist_fallback = _resolve_rebalance_profiles(active_emp_ids)
		is_holiday_fn = build_holiday_checker(shop.get("holiday_list"), min_date=iso_date)

		fetched_rows: dict[str, dict[str, Any]] = {}
		max_comp_date = iso_date
		for se_name, _to_tech, _reason in validated:
			rows = frappe.db.sql(
				"""
				SELECT `name`, `status`, `repair_order`, `entry_type`, `service_bay`,
				       `assigned_technician`, `scheduled_date`, `scheduled_time`,
				       `estimated_duration`, `completion_date`, `completion_time`,
				       `booked_packages_json`, `assignment_locked`, `required_skills_json`
				FROM `tabSchedule Entry`
				WHERE `name` = %s
				LOCK IN SHARE MODE
				""",
				(se_name,),
				as_dict=True,
			)
			if rows:
				row = rows[0]
				fetched_rows[se_name] = row
				comp_raw = row.get("completion_date")
				if comp_raw:
					comp_s = normalize_date(comp_raw) or str(comp_raw)
					if comp_s > max_comp_date:
						max_comp_date = comp_s
				else:
					span = calculate_working_span(
						row.get("scheduled_date") or iso_date,
						row.get("scheduled_time") or "08:00:00",
						row.get("estimated_duration") or 60,
						is_holiday_fn=is_holiday_fn,
					)
					comp_s = normalize_date(span.get("completion_date")) or iso_date
					if comp_s > max_comp_date:
						max_comp_date = comp_s

		target_techs = sorted({t for _se, t, _r in validated})
		leaves_by_emp = fetch_leaves_with_period(target_techs, iso_date, max_comp_date)

		skipped: list[dict[str, Any]] = []
		eligible: list[tuple[str, str, str, dict[str, Any]]] = []

		for se_name, to_tech, reason in validated:
			row = fetched_rows.get(se_name)
			if not row:
				skipped.append({"schedule_entry": se_name, "to_tech": to_tech, "skip_reason": "not_found"})
				continue

			sched_str = normalize_date(row.get("scheduled_date")) or str(row.get("scheduled_date") or "")
			if sched_str != iso_date:
				skipped.append({"schedule_entry": se_name, "to_tech": to_tech, "skip_reason": "wrong_date"})
				continue

			if cint(row.get("assignment_locked") or 0) != 0:
				skipped.append({"schedule_entry": se_name, "to_tech": to_tech, "skip_reason": "locked"})
				continue

			status = (row.get("status") or "").strip()
			if status not in REBALANCEABLE_STATUSES:
				skipped.append(
					{"schedule_entry": se_name, "to_tech": to_tech, "skip_reason": "non_rebalanceable_status"}
				)
				continue

			from_tech = (row.get("assigned_technician") or "").strip() or None
			if from_tech == to_tech:
				skipped.append({"schedule_entry": se_name, "to_tech": to_tech, "skip_reason": "unchanged"})
				continue

			profile = profiles.get(to_tech)
			reqs = [] if generalist_fallback else get_required_skills_for_schedule_entry(row)
			if not profile or not is_technician_qualified(profile, reqs):
				skipped.append({"schedule_entry": se_name, "to_tech": to_tech, "skip_reason": "unqualified"})
				continue

			span = calculate_working_span(
				sched_str,
				row.get("scheduled_time") or "08:00:00",
				row.get("estimated_duration") or 60,
				is_holiday_fn=is_holiday_fn,
			)
			emp_leaves = leaves_by_emp.get(to_tech, ())
			shift_ok = True
			for seg in span.get("segments") or ():
				seg_date = seg["date"]
				if is_holiday_fn(seg_date):
					shift_ok = False
					break
				raw_shift = get_technician_shift_window(profile, seg_date, settings=shop)
				eff_shift = apply_leave_to_shift_window(raw_shift, emp_leaves, seg_date)
				if not is_interval_within_shift(
					to_timedelta(seg["start_time"]),
					to_timedelta(seg["end_time"]),
					eff_shift,
				):
					shift_ok = False
					break
			if not shift_ok:
				skipped.append(
					{"schedule_entry": se_name, "to_tech": to_tech, "skip_reason": "shift_or_leave_conflict"}
				)
				continue

			eligible.append((se_name, to_tech, reason, row))

		# Resolve the valid subset of planned moves to a fixed point in memory BEFORE
		# executing any DB writes so a later rejected move cannot leave an earlier move
		# double-booked on a technician that failed to vacate.
		candidate_windows: dict[str, tuple[datetime, datetime]] = {}
		blocking_by_entry: dict[str, list[tuple[str, datetime, datetime]]] = {}
		for se_name, to_tech, _reason, row in eligible:
			cand_start_dt, cand_end_dt = entry_datetimes(row, is_holiday_fn=is_holiday_fn)
			candidate_windows[se_name] = (cand_start_dt, cand_end_dt)
			target_blocking = fetch_blocking_entries(
				cand_start_dt.date().isoformat(),
				cand_end_dt.date().isoformat(),
				assigned_technician=to_tech,
				exclude_entry=se_name,
				use_current_read=True,
			)
			blocking_by_entry[se_name] = [
				(
					str(other.get("name") or ""),
					*entry_datetimes(other, is_holiday_fn=is_holiday_fn),
				)
				for other in target_blocking
			]

		surviving = list(eligible)
		planned_tech_by_entry = {se_name: to_tech for se_name, to_tech, _r, _row in surviving}
		while True:
			changed = False
			next_surviving: list[tuple[str, str, str, dict[str, Any]]] = []
			accepted_windows_by_tech: dict[str, list[tuple[datetime, datetime]]] = {}

			for candidate in surviving:
				se_name, to_tech, _reason, _row = candidate
				cand_start_dt, cand_end_dt = candidate_windows[se_name]
				has_overlap = False
				for other_name, ex_start_dt, ex_end_dt in blocking_by_entry[se_name]:
					if other_name in planned_tech_by_entry and planned_tech_by_entry[other_name] != to_tech:
						continue
					if intervals_overlap(cand_start_dt, cand_end_dt, ex_start_dt, ex_end_dt):
						has_overlap = True
						break
				if not has_overlap:
					for prev_start, prev_end in accepted_windows_by_tech.get(to_tech, ()):
						if intervals_overlap(cand_start_dt, cand_end_dt, prev_start, prev_end):
							has_overlap = True
							break
				if has_overlap:
					planned_tech_by_entry.pop(se_name, None)
					skipped.append({"schedule_entry": se_name, "to_tech": to_tech, "skip_reason": "schedule_overlap"})
					changed = True
					continue
				next_surviving.append(candidate)
				accepted_windows_by_tech.setdefault(to_tech, []).append((cand_start_dt, cand_end_dt))

			surviving = next_surviving
			if not changed:
				break

		applied: list[dict[str, Any]] = []
		for se_name, to_tech, reason, row in surviving:
			from_tech = (row.get("assigned_technician") or "").strip() or None
			frappe.db.set_value(
				"Schedule Entry",
				se_name,
				{
					"assigned_technician": to_tech,
					"assignment_mode": "Rebalanced",
					"assignment_reason": reason,
				},
			)
			sync_entry_assignment_to_related(
				se_name=se_name,
				ro_name=row.get("repair_order"),
				new_tech=to_tech,
				service_bay=row.get("service_bay"),
				scheduled_date=iso_date,
			)
			applied.append(
				{
					"schedule_entry": se_name,
					"repair_order": row.get("repair_order") or None,
					"from_tech": from_tech,
					"to_tech": to_tech,
					"reason": reason,
					"scheduled_time": _fmt_time(row.get("scheduled_time")),
				}
			)

		_release_savepoint_safe(sp)
	except Exception:
		_rollback_savepoint_safe(sp)
		raise

	if applied:
		try:
			# Broadcast calendar refresh to all connected /cockpit & Calendar sessions
			frappe.publish_realtime(  # nosemgrep
				"ism_calendar_update",
				{
					"date": iso_date,
					"rebalanced": True,
					"applied_count": len(applied),
				},
			)
		except Exception:
			pass

	return build_agent_envelope(
		success=True,
		urls={"calendar": f"{get_url()}/app/schedule-entry/view/calendar/default"},
		data={
			"date": iso_date,
			"applied_count": len(applied),
			"applied": applied,
			"skipped_count": len(skipped),
			"skipped": skipped,
		},
		message=_("Applied {0} technician assignment(s) for {1} ({2} skipped).").format(
			len(applied),
			iso_date,
			len(skipped),
		),
		include_summary=include_summary,
		summary_builder=lambda: (
			f"### Rebalance Assignments Applied ({iso_date})\n"
			f"- **Applied**: `{len(applied)}` | **Skipped**: `{len(skipped)}`"
		),
	)
