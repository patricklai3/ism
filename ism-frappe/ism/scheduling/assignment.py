# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Hard-invariant technician assignment picker, RO lock trigger, and multi-service RO splitter.

Rolling fairness ledgers, multi-objective scoring, and schedule rebalancing live in
`ism-agent-os` (`tools/technician_assignment.py`), connected via `ism.api.agent_assignment`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta
from itertools import combinations
from typing import Any, Optional, Union

import frappe
from frappe.utils import cint, flt, getdate

from ism.ism.doctype.schedule_entry.schedule_entry import sync_repair_order_schedule_entries
from ism.scheduling.capacity import INACTIVE_WORK_STATUSES, NON_BLOCKING_ENTRY_STATUSES
from ism.scheduling.entry_queries import (
	build_holiday_checker,
	entry_datetimes,
	fetch_blocking_entries,
	intervals_overlap,
	span_datetimes,
)
from ism.scheduling.shifts import (
	apply_leave_to_shift_window,
	fetch_leaves_with_period,
	get_technician_shift_window,
	is_interval_within_shift,
)
from ism.scheduling.skills import (
	get_required_skills_for_repair_order,
	get_required_skills_for_schedule_entry,
	is_technician_qualified,
	load_active_technician_employee_ids,
	load_active_technician_profiles,
	load_package_skills_map,
	normalize_skill_requirements,
	worst_skill_role,
)
from ism.scheduling.time_utils import (
	calculate_working_span,
	get_shop_settings,
	normalize_date,
	normalize_time,
	to_timedelta,
)

REBALANCEABLE_STATUSES: tuple[str, ...] = ("Draft", "Scheduled", "Confirmed")

LOCK_RO_STATUSES: tuple[str, ...] = (
	"Checked In",
	"Authorized - In Progress",
	"Work Completed",
	"Billed / Paid",
	"Closed / Released",
)

LOCK_RO_APPROVAL_STATUSES: tuple[str, ...] = ("Approved", "Partially Approved")


def acquire_canonical_rebalance_locks(target_date: str, settings: dict[str, Any]) -> None:
	"""Acquire ISM canonical lock order: Schedule Entry -> Service Bay -> Employee (ORDER BY name ASC)."""
	frappe.db.sql(
		"""
		SELECT `name`
		FROM `tabSchedule Entry`
		WHERE `scheduled_date` <= %s
		  AND (`completion_date` >= %s OR `completion_date` IS NULL)
		  AND `status` NOT IN %s
		ORDER BY `name` ASC
		FOR UPDATE
		""",
		(target_date, target_date, tuple(NON_BLOCKING_ENTRY_STATUSES)),
	)

	if frappe.db.exists("DocType", "Service Bay"):
		sb = frappe.qb.DocType("Service Bay")
		(
			frappe.qb.from_(sb)
			.select(sb.name)
			.where(sb.is_active == 1)
			.orderby(sb.name)
			.for_update()
			.run()
		)

	if frappe.db.exists("DocType", "Employee"):
		designation = (settings.get("technician_designation") or "Technician").strip()
		emp = frappe.qb.DocType("Employee")
		(
			frappe.qb.from_(emp)
			.select(emp.name)
			.where(emp.designation == designation)
			.where(emp.status == "Active")
			.orderby(emp.name)
			.for_update()
			.run()
		)


def sync_entry_assignment_to_related(
	se_name: str,
	ro_name: str | None,
	new_tech: str,
	service_bay: str | None,
	scheduled_date: str,
) -> None:
	"""Sync reassigned technician to linked Repair Order Service rows, RO schedule table, board thread, and realtime."""
	if ro_name:
		if (
			frappe.db.exists("DocType", "Repair Order Service")
			and frappe.db.has_column("Repair Order Service", "schedule_entry")
		):
			frappe.db.set_value(
				"Repair Order Service",
				{"parent": ro_name, "parenttype": "Repair Order", "schedule_entry": se_name},
				"assigned_technician",
				new_tech,
				update_modified=False,
			)
		sync_repair_order_schedule_entries(ro_name)

		if (
			frappe.db.exists("DocType", "Shop Board Thread")
			and frappe.db.has_column("Shop Board Thread", "assigned_technician")
		):
			thread_name = frappe.db.get_value("Shop Board Thread", {"repair_order": ro_name}, "name")
			if thread_name:
				frappe.db.set_value(
					"Shop Board Thread",
					thread_name,
					"assigned_technician",
					new_tech,
					update_modified=False,
				)

	try:
		# Broadcast calendar refresh to all connected /cockpit & Calendar sessions
		frappe.publish_realtime(  # nosemgrep
			"ism_calendar_update",
			{"schedule_entry": se_name, "bay": service_bay, "date": scheduled_date},
		)
	except Exception:
		pass


def on_repair_order_lock_assignments(doc: Any, method: str | None = None) -> None:
	"""Lock non-cancelled linked Schedule Entry rows when RO checks in, authorizes, or is picked up."""
	if not doc or not getattr(doc, "name", None):
		return
	if not frappe.db.has_column("Schedule Entry", "assignment_locked"):
		return

	status = (getattr(doc, "status", None) or "").strip()
	approval_status = (getattr(doc, "approval_status", None) or "").strip()
	picked_up_at = getattr(doc, "picked_up_at", None)

	should_lock = (
		status in LOCK_RO_STATUSES
		or approval_status in LOCK_RO_APPROVAL_STATUSES
		or bool(picked_up_at)
	)
	if not should_lock:
		return

	entry_names = frappe.get_all(
		"Schedule Entry",
		filters={
			"repair_order": doc.name,
			"status": ["not in", ["Cancelled", "No Show"]],
			"assignment_locked": 0,
		},
		pluck="name",
		ignore_permissions=True,
	)
	if not entry_names:
		return

	frappe.db.set_value(
		"Schedule Entry",
		{"name": ["in", entry_names]},
		"assignment_locked",
		1,
		update_modified=False,
	)


def _resolve_sticky_candidates(
	*,
	repair_order: Optional[str],
	is_comeback: bool,
	original_technician: Optional[str],
	exclude_entry: Optional[str],
) -> list[tuple[str, str, str]]:
	"""Return ordered sticky continuity candidates as [(sticky_type, label, employee_id), ...].

	Priority:
	1. Comeback / Rework (is_comeback + original_technician)
	2. Parts-Hold Resume (RO on/after Waiting on Parts or prior non-Diagnostic repair work)
	3. Diagnostic -> Repair follow-up (prior Completed/In Progress Diagnostic Schedule Entry)
	"""
	candidates: list[tuple[str, str, str]] = []
	seen_techs: set[str] = set()

	def _add(sticky_type: str, label: str, emp_id: Optional[str]) -> None:
		clean = (emp_id or "").strip()
		if clean and clean not in seen_techs:
			seen_techs.add(clean)
			candidates.append((sticky_type, label, clean))

	if is_comeback and original_technician:
		_add("comeback", "Comeback Rework", original_technician)

	ro_name = (repair_order or "").strip()
	if not ro_name or not frappe.db.exists("Repair Order", ro_name):
		return candidates

	ro_fields = ["name", "status"]
	if frappe.db.has_column("Repair Order", "manual_parts_hold"):
		ro_fields.append("manual_parts_hold")
	ro_meta = frappe.db.get_value("Repair Order", ro_name, ro_fields, as_dict=True) or {}

	ros_rows: list[dict[str, Any]] = []
	if frappe.db.exists("DocType", "Repair Order Service"):
		ros_fields = ["name", "status", "assigned_technician"]
		if frappe.db.has_column("Repair Order Service", "is_comeback"):
			ros_fields.append("is_comeback")
		if frappe.db.has_column("Repair Order Service", "original_technician"):
			ros_fields.append("original_technician")
		if frappe.db.has_column("Repair Order Service", "schedule_entry"):
			ros_fields.append("schedule_entry")
		ros_rows = frappe.get_all(
			"Repair Order Service",
			filters={"parent": ro_name, "parenttype": "Repair Order"},
			fields=ros_fields,
			order_by="idx asc",
			ignore_permissions=True,
		)
		ros_rows = [r for r in ros_rows if (r.get("status") or "").strip() != "Declined"]

	for row in ros_rows:
		if cint(row.get("is_comeback") or 0) and (row.get("original_technician") or "").strip():
			_add("comeback", "Comeback Rework", row.get("original_technician"))

	se_filters: dict[str, Any] = {
		"repair_order": ro_name,
		"status": ["not in", list(INACTIVE_WORK_STATUSES)],
	}
	if exclude_entry:
		se_filters["name"] = ["!=", exclude_entry]
	prior_entries = frappe.get_all(
		"Schedule Entry",
		filters=se_filters,
		fields=["name", "entry_type", "status", "assigned_technician", "scheduled_date", "scheduled_time", "modified"],
		order_by="scheduled_date desc, scheduled_time desc, modified desc",
		ignore_permissions=True,
	)

	ro_status = (ro_meta.get("status") or "").strip()
	is_parts_hold = ro_status == "Waiting on Parts" or cint(ro_meta.get("manual_parts_hold") or 0) == 1

	prior_diag_entries = [
		e
		for e in prior_entries
		if (e.get("entry_type") or "").strip() == "Diagnostic"
		and (e.get("status") or "").strip() in ("Completed", "In Progress")
		and (e.get("assigned_technician") or "").strip()
	]
	prior_non_diag_work = [
		e
		for e in prior_entries
		if (e.get("entry_type") or "").strip() != "Diagnostic"
		and (e.get("status") or "").strip() in ("Completed", "In Progress")
		and (e.get("assigned_technician") or "").strip()
	]
	ros_techs = [
		(r.get("assigned_technician") or "").strip()
		for r in ros_rows
		if (r.get("assigned_technician") or "").strip()
	]

	if is_parts_hold:
		for e in prior_entries:
			if (e.get("assigned_technician") or "").strip():
				_add("parts_hold_resume", "Parts-Hold Resume", e.get("assigned_technician"))
				break
		if ros_techs:
			_add("parts_hold_resume", "Parts-Hold Resume", ros_techs[0])
	elif prior_non_diag_work:
		_add("parts_hold_resume", "Parts-Hold Resume", prior_non_diag_work[0].get("assigned_technician"))
	elif ros_techs and not prior_diag_entries:
		_add("parts_hold_resume", "Parts-Hold Resume", ros_techs[0])

	if prior_diag_entries:
		_add("diagnostic_followup", "Diagnostic -> Repair", prior_diag_entries[0].get("assigned_technician"))

	return candidates


def _extract_ro_service_items(
	repair_order: Any,
	selected_service_names: Optional[Sequence[str]] = None,
) -> list[dict[str, Any]]:
	"""Load non-declined Repair Order Service rows with resolved per-service required skills."""
	if not repair_order:
		return []

	selected_set = (
		{str(n).strip() for n in selected_service_names if str(n or "").strip()}
		if selected_service_names is not None
		else None
	)

	if isinstance(repair_order, str):
		ro_name = repair_order.strip()
		if not ro_name or not frappe.db.exists("DocType", "Repair Order Service"):
			return []
		fields = ["name", "service_package", "service_title", "status", "labor_hours"]
		if frappe.db.has_column("Repair Order Service", "required_skill"):
			fields.append("required_skill")
		if frappe.db.has_column("Repair Order Service", "difficulty_level"):
			fields.append("difficulty_level")
		raw_rows = frappe.get_all(
			"Repair Order Service",
			filters={"parent": ro_name, "parenttype": "Repair Order"},
			fields=fields,
			order_by="idx asc",
			ignore_permissions=True,
		)
	else:
		raw_services = (
			repair_order.get("services")
			if isinstance(repair_order, Mapping)
			else getattr(repair_order, "services", None)
		) or []
		raw_rows = []
		for idx, r in enumerate(raw_services):
			if isinstance(r, Mapping):
				raw_rows.append(dict(r))
			else:
				raw_rows.append({
					"name": getattr(r, "name", None) or f"row_{idx}",
					"service_package": getattr(r, "service_package", None),
					"service_title": getattr(r, "service_title", None),
					"status": getattr(r, "status", None),
					"labor_hours": getattr(r, "labor_hours", None),
					"required_skill": getattr(r, "required_skill", None),
					"difficulty_level": getattr(r, "difficulty_level", None),
				})

	filtered = [
		row
		for row in raw_rows
		if (row.get("status") or "").strip() != "Declined"
		and (selected_set is None or str(row.get("name") or "") in selected_set)
	]
	if not filtered:
		return []

	pkg_names = [
		str(row["service_package"]).strip()
		for row in filtered
		if not (row.get("required_skill") or "").strip() and row.get("service_package")
	]
	pkg_map = load_package_skills_map(pkg_names) if pkg_names else {}

	items: list[dict[str, Any]] = []
	for idx, row in enumerate(filtered):
		req_skill = (row.get("required_skill") or "").strip()
		if req_skill:
			row_reqs = normalize_skill_requirements([(req_skill, row.get("difficulty_level") or 1)])
		elif row.get("service_package"):
			row_reqs = list(pkg_map.get(str(row["service_package"]).strip(), ()))
		else:
			row_reqs = []

		labor_hrs = flt(row.get("labor_hours") or 0.0)
		est_mins = max(15, int(round(labor_hrs * 60.0))) if labor_hrs > 0 else 60

		items.append({
			"idx": idx,
			"name": str(row.get("name") or f"row_{idx}"),
			"service_package": row.get("service_package"),
			"service_title": row.get("service_title") or row.get("service_package") or "",
			"required_skills": row_reqs,
			"estimated_minutes": est_mins,
		})
	return items


def plan_multi_service_split(
	repair_order: str,
	selected_service_names: Optional[Sequence[str]] = None,
) -> list[dict[str, Any]]:
	"""Partition RO services into minimal skill-compatible groups (each satisfiable by >= 1 active tech)."""
	items = _extract_ro_service_items(repair_order, selected_service_names=selected_service_names)
	if not items:
		return []

	shop = get_shop_settings()
	active_emp_ids = load_active_technician_employee_ids(settings=shop)
	profiles = load_active_technician_profiles(active_emp_ids)
	emp_ids = sorted(profiles.keys())

	def _qualified_for(reqs: Sequence[tuple[str, int]]) -> list[str]:
		return [e for e in emp_ids if is_technician_qualified(profiles[e], reqs)]

	def _build_group(group_items: list[dict[str, Any]], group_index: int) -> dict[str, Any]:
		ordered = sorted(group_items, key=lambda x: x["idx"])
		combined: list[tuple[str, int]] = []
		for it in ordered:
			combined.extend(it["required_skills"])
		union_reqs = normalize_skill_requirements(combined)
		qual = _qualified_for(union_reqs)
		return {
			"group_index": group_index,
			"service_names": [it["name"] for it in ordered],
			"required_skills": union_reqs,
			"estimated_minutes": sum(int(it["estimated_minutes"]) for it in ordered),
			"qualified_technicians": qual,
			"assignable": bool(qual),
		}

	all_reqs = normalize_skill_requirements([pair for it in items for pair in it["required_skills"]])
	if _qualified_for(all_reqs):
		return [_build_group(items, 1)]

	assignable_items: list[dict[str, Any]] = []
	unassignable_items: list[dict[str, Any]] = []
	item_qual: dict[int, set[str]] = {}
	for it in items:
		qual = set(_qualified_for(it["required_skills"]))
		if qual:
			assignable_items.append(it)
			item_qual[it["idx"]] = qual
		else:
			unassignable_items.append(it)

	groups_raw: list[list[dict[str, Any]]] = []

	if assignable_items:
		assignable_indices = {it["idx"] for it in assignable_items}
		by_idx = {it["idx"]: it for it in assignable_items}

		tech_cover: dict[str, set[int]] = {}
		for e in emp_ids:
			covered = {idx for idx in assignable_indices if e in item_qual[idx]}
			if covered:
				tech_cover[e] = covered

		best_pair: Optional[tuple[str, str]] = None
		for t1, t2 in combinations(sorted(tech_cover.keys()), 2):
			if (tech_cover[t1] | tech_cover[t2]) == assignable_indices:
				best_pair = (t1, t2)
				break

		if best_pair is not None:
			t1, _t2 = best_pair
			g1_idxs = sorted(tech_cover[t1])
			g2_idxs = sorted(assignable_indices - tech_cover[t1])
			if g1_idxs:
				groups_raw.append([by_idx[i] for i in g1_idxs])
			if g2_idxs:
				groups_raw.append([by_idx[i] for i in g2_idxs])
		else:
			uncovered = set(assignable_indices)
			while uncovered:
				best_tech = max(
					sorted(tech_cover.keys()),
					key=lambda e: (len(tech_cover[e] & uncovered), -profiles[e]["assignment_tier"]),
				)
				chunk = sorted(tech_cover[best_tech] & uncovered)
				if not chunk:
					break
				groups_raw.append([by_idx[i] for i in chunk])
				uncovered -= set(chunk)

	for it in unassignable_items:
		groups_raw.append([it])

	groups_raw.sort(key=lambda grp: min(it["idx"] for it in grp))
	return [_build_group(grp, idx) for idx, grp in enumerate(groups_raw, start=1)]


def _entry_day_minutes(entry: dict[str, Any], target_date_str: str, is_holiday_fn: Any = None) -> int:
	"""Return scheduled working minutes an entry occupies on target_date_str."""
	sched_str = normalize_date(entry.get("scheduled_date")) or str(entry.get("scheduled_date") or "")
	comp_raw = entry.get("completion_date")
	comp_str = (normalize_date(comp_raw) or str(comp_raw)) if comp_raw else sched_str
	if not sched_str or comp_str < target_date_str or sched_str > target_date_str:
		return 0

	dur_mins = max(0.0, flt(entry.get("estimated_duration") or 0.0))
	if sched_str == target_date_str and comp_str == target_date_str:
		return round(dur_mins)

	span = calculate_working_span(
		sched_str,
		entry.get("scheduled_time") or "08:00:00",
		dur_mins or 60.0,
		is_holiday_fn=is_holiday_fn,
	)
	day_mins = sum(
		flt(seg.get("duration") or 0.0)
		for seg in (span.get("segments") or ())
		if seg.get("date") == target_date_str
	)
	return round(day_mins)


def _select_technician_with_context(
	*,
	scheduled_date: Union[str, date, datetime],
	scheduled_time: Union[str, time, timedelta],
	duration_minutes: Union[int, float],
	required_skills: Optional[Sequence[tuple[str, int]]] = None,
	repair_order: Optional[str] = None,
	entry_type: Optional[str] = None,
	waiter_preference: str = "Drop-Off",
	is_comeback: bool = False,
	original_technician: Optional[str] = None,
	exclude_entry: Optional[str] = None,
	candidate_employee_ids: Optional[Sequence[str]] = None,
	settings: Optional[dict[str, Any]] = None,
	profiles_override: Optional[dict[str, dict[str, Any]]] = None,
	all_profiles_override: Optional[dict[str, dict[str, Any]]] = None,
	leaves_override: Optional[dict[str, list[dict[str, Any]]]] = None,
	blocking_entries_override: Optional[list[dict[str, Any]]] = None,
	is_holiday_fn_override: Any = None,
	use_current_read: bool = False,
) -> dict[str, Any]:
	"""Deterministic live initial picker: Hard Feasibility Gate -> Sticky Continuity -> Least-Loaded Qualified."""
	del waiter_preference  # Soft waiter packing heuristics live in ism-agent-os
	shop = settings if settings is not None else get_shop_settings()
	iso_date = normalize_date(scheduled_date) or str(getdate(scheduled_date))
	norm_time = normalize_time(scheduled_time) or "08:00:00"
	dur_mins = max(1.0, flt(duration_minutes or shop.get("default_diagnostic_duration") or 60.0))

	if required_skills is not None:
		reqs = normalize_skill_requirements(required_skills)
	else:
		reqs = get_required_skills_for_repair_order(repair_order) if repair_order else []
		if not reqs and entry_type:
			reqs = get_required_skills_for_schedule_entry({"entry_type": entry_type})

	is_holiday_fn = (
		is_holiday_fn_override
		if is_holiday_fn_override is not None
		else build_holiday_checker(shop.get("holiday_list"), min_date=iso_date)
	)
	span = calculate_working_span(iso_date, norm_time, dur_mins, is_holiday_fn=is_holiday_fn)
	segments = span.get("segments") or []
	prop_start_dt, prop_end_dt = span_datetimes(span)
	span_dates = sorted({seg["date"] for seg in segments}) if segments else [iso_date]
	min_span_date, max_span_date = span_dates[0], span_dates[-1]

	if all_profiles_override is not None:
		all_active_profiles = all_profiles_override
	else:
		all_emp_ids = load_active_technician_employee_ids(settings=shop)
		all_active_profiles = load_active_technician_profiles(all_emp_ids)

	if profiles_override is not None:
		profiles = profiles_override
	elif candidate_employee_ids is not None:
		cand_emp_ids = load_active_technician_employee_ids(employee_ids=candidate_employee_ids, settings=shop)
		profiles = load_active_technician_profiles(cand_emp_ids)
	else:
		profiles = all_active_profiles

	emp_list = sorted(profiles.keys())

	needs_split = False
	if repair_order and reqs:
		if not any(is_technician_qualified(p, reqs) for p in all_active_profiles.values()):
			ro_items = _extract_ro_service_items(repair_order)
			if len(ro_items) > 1:
				needs_split = True

	if not emp_list:
		return {
			"assigned_technician": None,
			"assignment_mode": "Unassigned",
			"assignment_reason": "Unassigned: no active technician profiles available",
			"reason_details": {
				"stage": "hard_gate",
				"required_skills": reqs,
				"feasible_count": 0,
				"excluded": {},
				"needs_split": needs_split,
			},
			"needs_split": needs_split,
		}

	leaves_by_emp = (
		leaves_override
		if leaves_override is not None
		else fetch_leaves_with_period(emp_list, min_span_date, max_span_date)
	)

	if blocking_entries_override is not None:
		blocking_entries = [
			e
			for e in blocking_entries_override
			if (not exclude_entry or str(e.get("name") or "") != exclude_entry)
			and (e.get("status") or "").strip() not in NON_BLOCKING_ENTRY_STATUSES
		]
	else:
		blocking_entries = fetch_blocking_entries(
			min_span_date,
			max_span_date,
			assigned_technicians=emp_list,
			exclude_entry=exclude_entry,
			fields=(
				"name",
				"repair_order",
				"entry_type",
				"assigned_technician",
				"scheduled_date",
				"scheduled_time",
				"estimated_duration",
				"completion_date",
				"completion_time",
				"status",
			),
			use_current_read=use_current_read,
		)

	entries_by_emp: dict[str, list[dict[str, Any]]] = {e: [] for e in emp_list}
	for entry in blocking_entries:
		tech = str(entry.get("assigned_technician") or "")
		if tech not in entries_by_emp:
			continue
		ex_start_dt, ex_end_dt = entry_datetimes(entry, is_holiday_fn=is_holiday_fn)
		entries_by_emp[tech].append({
			"entry": entry,
			"start_dt": ex_start_dt,
			"end_dt": ex_end_dt,
		})

	# --- 1. Hard Feasibility Gate ---
	feasible_ids: list[str] = []
	excluded_reasons: dict[str, str] = {}

	for emp_id in emp_list:
		profile = profiles[emp_id]
		if not is_technician_qualified(profile, reqs):
			excluded_reasons[emp_id] = "unqualified"
			continue

		emp_leaves = leaves_by_emp.get(emp_id, ())
		shift_ok = True
		shift_reason = ""
		for seg in segments:
			seg_date = seg["date"]
			if is_holiday_fn(seg_date):
				shift_ok = False
				shift_reason = "holiday"
				break
			raw_shift = get_technician_shift_window(profile, seg_date, settings=shop)
			eff_shift = apply_leave_to_shift_window(raw_shift, emp_leaves, seg_date)
			if not is_interval_within_shift(
				to_timedelta(seg["start_time"]),
				to_timedelta(seg["end_time"]),
				eff_shift,
			):
				shift_ok = False
				shift_reason = "shift_or_leave"
				break

		if not shift_ok:
			excluded_reasons[emp_id] = shift_reason
			continue

		has_overlap = any(
			intervals_overlap(prop_start_dt, prop_end_dt, item["start_dt"], item["end_dt"])
			for item in entries_by_emp[emp_id]
		)
		if has_overlap:
			excluded_reasons[emp_id] = "schedule_overlap"
			continue

		feasible_ids.append(emp_id)

	if not feasible_ids:
		reason_msg = (
			"Unassigned: multi-service RO requires split across technicians"
			if needs_split
			else "Unassigned: no qualified technician available for slot"
		)
		return {
			"assigned_technician": None,
			"assignment_mode": "Unassigned",
			"assignment_reason": reason_msg,
			"reason_details": {
				"stage": "hard_gate",
				"required_skills": reqs,
				"feasible_count": 0,
				"excluded": excluded_reasons,
				"needs_split": needs_split,
			},
			"needs_split": needs_split,
		}

	# --- 2. Sticky Continuity ---
	sticky_candidates = _resolve_sticky_candidates(
		repair_order=repair_order,
		is_comeback=bool(is_comeback),
		original_technician=original_technician,
		exclude_entry=exclude_entry,
	)
	sticky_bypassed: list[dict[str, str]] = []
	feasible_set = set(feasible_ids)

	for sticky_type, sticky_label, sticky_tech in sticky_candidates:
		if sticky_tech in feasible_set:
			tech_name = profiles[sticky_tech].get("employee_name") or sticky_tech
			return {
				"assigned_technician": sticky_tech,
				"assignment_mode": "Sticky Continuity",
				"assignment_reason": f"Sticky Continuity ({sticky_label}) -> {tech_name}",
				"reason_details": {
					"stage": "sticky_continuity",
					"sticky_type": sticky_type,
					"sticky_label": sticky_label,
					"sticky_tech": sticky_tech,
					"sticky_bypassed": sticky_bypassed,
					"required_skills": reqs,
					"feasible_count": len(feasible_ids),
					"needs_split": needs_split,
				},
				"needs_split": needs_split,
			}
		sticky_bypassed.append({
			"sticky_type": sticky_type,
			"sticky_tech": sticky_tech,
			"reason": excluded_reasons.get(sticky_tech, "not_in_candidate_pool"),
		})

	# --- 3. Deterministic Least-Loaded Qualified Tech (Primary before Backup) ---
	primary_ids = [
		emp_id
		for emp_id in feasible_ids
		if worst_skill_role(profiles[emp_id], reqs) in ("Preferred", "Standard")
	]
	if primary_ids:
		active_pool = primary_ids
		role_group = "Primary"
	else:
		active_pool = feasible_ids
		role_group = "Backup"

	day_minutes_by_emp: dict[str, int] = {}
	for emp_id in active_pool:
		day_minutes_by_emp[emp_id] = sum(
			_entry_day_minutes(item["entry"], iso_date, is_holiday_fn=is_holiday_fn)
			for item in entries_by_emp[emp_id]
		)

	ranked = sorted(
		active_pool,
		key=lambda emp_id: (day_minutes_by_emp[emp_id], emp_id),
	)
	winner_id = ranked[0]
	winner_mins = day_minutes_by_emp[winner_id]
	tech_name = profiles[winner_id].get("employee_name") or winner_id

	return {
		"assigned_technician": winner_id,
		"assignment_mode": "Auto",
		"assignment_reason": f"Initial pick ({role_group}, {winner_mins}m booked today) -> {tech_name}",
		"reason_details": {
			"stage": "least_loaded",
			"role_group": role_group,
			"day_minutes": winner_mins,
			"required_skills": reqs,
			"sticky_bypassed": sticky_bypassed,
			"feasible_count": len(feasible_ids),
			"needs_split": needs_split,
		},
		"needs_split": needs_split,
	}


def select_technician_for_slot(
	*,
	scheduled_date: Union[str, date, datetime],
	scheduled_time: Union[str, time, timedelta],
	duration_minutes: Union[int, float],
	required_skills: Optional[Sequence[tuple[str, int]]] = None,
	repair_order: Optional[str] = None,
	entry_type: Optional[str] = None,
	waiter_preference: str = "Drop-Off",
	is_comeback: bool = False,
	original_technician: Optional[str] = None,
	exclude_entry: Optional[str] = None,
	candidate_employee_ids: Optional[Sequence[str]] = None,
	settings: Optional[dict[str, Any]] = None,
	use_current_read: bool = False,
) -> dict[str, Any]:
	"""Run deterministic live technician picker (hard gate -> sticky -> least-loaded qualified)."""
	return _select_technician_with_context(
		scheduled_date=scheduled_date,
		scheduled_time=scheduled_time,
		duration_minutes=duration_minutes,
		required_skills=required_skills,
		repair_order=repair_order,
		entry_type=entry_type,
		waiter_preference=waiter_preference,
		is_comeback=is_comeback,
		original_technician=original_technician,
		exclude_entry=exclude_entry,
		candidate_employee_ids=candidate_employee_ids,
		settings=settings,
		use_current_read=use_current_read,
	)
