# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
import json
from typing import Any

import frappe
from frappe import _
from frappe.utils import add_days, cint, get_datetime, now_datetime

from ism.scheduling.arrival_policy import (
	to_customer_arrival_datetime,
	to_internal_slot_start,
)
from ism.scheduling.capacity import (
	get_required_tags_for_packages,
	get_required_tags_for_repair_order,
)
from ism.scheduling.entry_queries import (
	build_holiday_checker,
	entry_datetimes,
	fetch_leaves_by_employee,
	find_conflicting_vehicle_entries,
	intervals_overlap,
	span_datetimes,
)
from ism.scheduling.shifts import (
	apply_leave_to_shift_window,
	get_technician_shift_window,
	is_interval_within_shift,
)
from ism.scheduling.skills import (
	get_required_capabilities_for_schedule_entry,
	get_required_skills_for_packages,
	get_required_skills_for_schedule_entry,
	is_technician_qualified,
	load_active_technician_profiles,
	parse_capabilities,
	split_capabilities_by_target,
)
from ism.scheduling.time_utils import (
	calculate_working_span,
	effective_end_time,
	format_timedelta,
	get_shop_settings,
	normalize_date,
	to_timedelta,
)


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


def get_required_skills_for_entry(schedule_entry: Any) -> list[str]:
	"""Derive technician-applicable required capabilities from required_capabilities_json, booked_packages_json, RO, or entry_type."""
	if isinstance(schedule_entry, str):
		se_name = schedule_entry.strip()
		if not se_name or not frappe.db.exists("Schedule Entry", se_name):
			return []
		fields = ["name", "entry_type", "repair_order", "booked_packages_json"]
		if frappe.db.has_column("Schedule Entry", "required_capabilities_json"):
			fields.append("required_capabilities_json")
		schedule_entry = frappe.db.get_value("Schedule Entry", se_name, fields, as_dict=True) or {}

	raw_snapshot = _get_entry_field(schedule_entry, "required_capabilities_json")
	if raw_snapshot:
		parsed_snapshot = parse_capabilities(raw_snapshot)
		if parsed_snapshot:
			_bay_caps, tech_caps = split_capabilities_by_target(parsed_snapshot)
			return tech_caps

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


def get_required_capabilities_for_entry(schedule_entry: Any) -> list[str]:
	"""Derive full unified required capabilities (bay + technician) for a Schedule Entry."""
	return get_required_capabilities_for_schedule_entry(schedule_entry)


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


def _throw_self_serve_error(
	message: str,
	reason_code: str,
	exc_cls=frappe.ValidationError,
) -> None:
	try:
		frappe.throw(message, exc_cls)
	except exc_cls as exc:
		exc.reason_code = reason_code
		raise


def _resolve_now(now_dt: datetime | str | None) -> datetime:
	if now_dt is None:
		dt = now_datetime()
	elif isinstance(now_dt, datetime):
		dt = now_dt
	else:
		dt = get_datetime(now_dt)
	if dt.tzinfo is not None:
		return dt.replace(tzinfo=None)
	return dt


def _validate_target_slot(
	target_date: str | date | datetime,
	customer_arrival_time: str,
	duration_minutes: int,
	*,
	settings: dict[str, Any],
	now_val: datetime,
	require_same_day: bool = True,
) -> tuple[str, str, Callable[[str | date | datetime], bool]]:
	"""Validate customer-supplied target_date + customer_arrival_time and return (iso_date, internal_start, holiday_fn)."""
	iso_date = normalize_date(target_date)
	if not iso_date:
		_throw_self_serve_error(_("A valid appointment date is required."), "invalid_date")

	offset_minutes = int(settings.get("customer_arrival_offset_minutes", 15))
	internal_start_time = to_internal_slot_start(customer_arrival_time, offset_minutes=offset_minutes)
	arrival_dt = to_customer_arrival_datetime(iso_date, internal_start_time, offset_minutes=offset_minutes)

	target_dt = date.fromisoformat(iso_date)
	today_date = now_val.date()
	horizon_days = max(1, int(settings.get("self_serve_horizon_days", 30)))
	max_date = today_date + timedelta(days=horizon_days)
	if target_dt < today_date or target_dt > max_date:
		_throw_self_serve_error(
			_("Selected appointment date is outside the available booking window."),
			"outside_horizon",
		)

	min_lead_minutes = max(0, int(settings.get("self_serve_min_lead_time_minutes", 120)))
	earliest_arrival_dt = now_val + timedelta(minutes=min_lead_minutes)
	if arrival_dt < earliest_arrival_dt:
		_throw_self_serve_error(
			_("Selected appointment time does not meet the minimum advance notice requirement."),
			"lead_time_not_met",
		)

	holiday_fn = build_holiday_checker(settings.get("holiday_list"), add_days(target_dt, -30))
	if holiday_fn(target_dt):
		_throw_self_serve_error(
			_("The shop is closed on the selected date."),
			"shop_holiday",
		)

	op_start: timedelta = settings["operating_hours_start"]
	op_end: timedelta = settings["operating_hours_end"]
	bs_td: timedelta | None = settings["break_start"]
	be_td: timedelta | None = settings["break_end"]
	interval: int = int(settings.get("default_slot_interval") or 30)

	if op_start >= op_end or interval <= 0:
		_throw_self_serve_error(
			_("Online scheduling is unavailable for the selected date."),
			"outside_operating_hours",
		)

	start_td = to_timedelta(internal_start_time)
	if start_td < op_start or start_td >= op_end:
		_throw_self_serve_error(
			_("Selected appointment time is outside shop operating hours."),
			"outside_operating_hours",
		)

	delta_seconds = int((start_td - op_start).total_seconds())
	if delta_seconds < 0 or delta_seconds % (interval * 60) != 0:
		_throw_self_serve_error(
			_("Selected appointment time is not an available appointment slot."),
			"invalid_slot_time",
		)

	if bs_td is not None and be_td is not None and bs_td <= start_td < be_td:
		_throw_self_serve_error(
			_("Selected appointment time is unavailable during the midday shop break."),
			"break_window",
		)

	if require_same_day:
		eff_end = effective_end_time(start_td, duration_minutes, bs_td, be_td)
		if eff_end > op_end:
			_throw_self_serve_error(
				_("Selected appointment time does not leave enough time within shop hours to complete this service."),
				"exceeds_operating_hours",
			)

	return iso_date, internal_start_time, holiday_fn


def _serialize_required_capabilities(reqs: Sequence[str]) -> str | None:
	caps = parse_capabilities(reqs)
	if not caps:
		return None
	return json.dumps(caps)


_serialize_required_skills = _serialize_required_capabilities


def _is_specific_tech_available_under_lock(
	emp_id: str,
	span: dict[str, Any],
	*,
	settings: dict[str, Any],
	required_skills: Sequence[str],
	current_blocking: Sequence[dict[str, Any]],
	active_techs: Sequence[str],
	enable_tech: bool,
	holiday_fn: Callable[[str | date | datetime], bool] | None = None,
) -> bool:
	"""Return True iff emp_id is active, capability-qualified, on-shift after AM/PM leave, and overlap-free."""
	if enable_tech and emp_id not in active_techs:
		return False
	emp_status = frappe.db.get_value("Employee", emp_id, "status")
	if emp_status != "Active":
		return False

	profile = load_active_technician_profiles([emp_id]).get(emp_id)
	if required_skills and (not profile or not is_technician_qualified(profile, required_skills)):
		return False

	seg_dates = [s["date"] for s in span["segments"]] or [span["start_date"]]
	leaves_by_emp = fetch_leaves_by_employee([emp_id], min(seg_dates), max(seg_dates))
	emp_leaves = leaves_by_emp.get(emp_id, ())
	for prop_seg in span["segments"]:
		seg_date = str(prop_seg["date"])
		raw_shift = get_technician_shift_window(profile, seg_date, settings=settings)
		eff_shift = apply_leave_to_shift_window(raw_shift, emp_leaves, seg_date)
		if not is_interval_within_shift(
			to_timedelta(prop_seg["start_time"]),
			to_timedelta(prop_seg["end_time"]),
			eff_shift,
		):
			return False

	prop_start_dt, prop_end_dt = span_datetimes(span)
	for ent in current_blocking:
		if (ent.get("assigned_technician") or "").strip() != emp_id:
			continue
		ex_start_dt, ex_end_dt = entry_datetimes(ent, is_holiday_fn=holiday_fn)
		if intervals_overlap(prop_start_dt, prop_end_dt, ex_start_dt, ex_end_dt):
			return False
	return True


def _count_max_unassigned_overlaps(
	span: dict[str, Any],
	current_blocking: Sequence[dict[str, Any]],
	holiday_fn: Callable[[str | date | datetime], bool] | None = None,
) -> int:
	"""Count max concurrent unassigned blocking entries overlapping any working segment of span."""
	unassigned_segs_by_date: dict[str, list[tuple[timedelta, timedelta, str]]] = {}
	for ent in current_blocking:
		if (ent.get("assigned_technician") or "").strip():
			continue
		e_span = calculate_working_span(
			ent.get("scheduled_date"),
			ent.get("scheduled_time"),
			ent.get("estimated_duration") or 0,
			is_holiday_fn=holiday_fn,
		)
		e_name = str(ent.get("name") or "")
		for s in e_span["segments"]:
			unassigned_segs_by_date.setdefault(str(s["date"]), []).append((
				to_timedelta(s["start_time"]),
				to_timedelta(s["end_time"]),
				e_name,
			))

	if not unassigned_segs_by_date:
		return 0

	max_overlap = 0
	for prop_seg in span["segments"]:
		seg_date = str(prop_seg["date"])
		seg_start = to_timedelta(prop_seg["start_time"])
		seg_end = to_timedelta(prop_seg["end_time"])
		names = {
			e_name
			for ex_s, ex_e, e_name in unassigned_segs_by_date.get(seg_date, ())
			if intervals_overlap(seg_start, seg_end, ex_s, ex_e)
		}
		if len(names) > max_overlap:
			max_overlap = len(names)
	return max_overlap


def _check_vehicle_availability_under_lock(
	target_entry: Any,
	iso_date: str,
	internal_start_time: str,
	duration_minutes: int,
	*,
	exclude_entry: str | None = None,
	holiday_fn: Callable[[str | date | datetime], bool] | None = None,
) -> None:
	"""Enforce no overlapping active appointment for the same vehicle or phone under active locks."""
	conflicts = find_conflicting_vehicle_entries(
		target_entry=target_entry,
		scheduled_date=iso_date,
		scheduled_time=internal_start_time,
		duration_minutes=duration_minutes,
		exclude_entry=exclude_entry,
		is_holiday_fn=holiday_fn,
		use_current_read=True,
	)
	if not conflicts:
		return
	match_kind = conflicts[0].get("_conflict_match_kind") or "vehicle"
	if match_kind == "phone":
		msg = _(
			"You have reached the maximum number of overlapping appointments allowed for this phone number. "
			"Please choose a different time."
		)
	else:
		msg = _(
			"This vehicle already has an overlapping appointment scheduled during the selected time. "
			"Please choose a different time."
		)
	_throw_self_serve_error(msg, "vehicle_conflict")


def _release_savepoint_safe(savepoint_name: str) -> None:
	if hasattr(frappe.db, "release_savepoint"):
		try:
			frappe.db.release_savepoint(savepoint_name)
		except Exception:
			pass


def _rollback_savepoint_safe(savepoint_name: str) -> None:
	"""Roll back to savepoint without masking the originating exception if DB rolled back the tx."""
	try:
		frappe.db.rollback(save_point=savepoint_name)
	except Exception:
		pass


def _is_snapshot_isolation_conflict(exc: Exception) -> bool:
	"""Return True for MariaDB ER_CHECKREAD (1020) snapshot-isolation conflict on locking read."""
	return isinstance(exc, frappe.QueryDeadlockError) and "1020" in str(exc)


def _can_safely_restart_read_transaction() -> bool:
	"""Return True iff the current DB transaction has zero writes, zero pending callbacks, and tx control enabled."""
	db = getattr(frappe, "db", None)
	if db is None:
		return False
	if getattr(db, "_disable_transaction_control", False):
		return False

	tx_writes = getattr(db, "transaction_writes", None)
	if tx_writes is None or cint(tx_writes) != 0:
		return False

	for cb_attr in ("before_commit", "after_commit", "before_rollback", "after_rollback"):
		cb = getattr(db, cb_attr, None)
		if cb is None:
			continue
		try:
			if len(cb) > 0:
				return False
		except TypeError:
			funcs = getattr(cb, "_functions", None)
			if funcs:
				return False

	for sp_attr in ("_savepoints", "savepoints"):
		if getattr(db, sp_attr, None):
			return False

	return True


def _build_action_item_content(event_type: str, payload: dict[str, Any]) -> tuple[str, str, str]:
	se_name = str(payload.get("schedule_entry") or "").strip()
	customer_display = str(payload.get("customer_display") or "Customer").strip()
	vehicle_display = str(payload.get("vehicle_display") or "").strip()
	sched_date = str(payload.get("scheduled_date") or "").strip()
	internal_start = str(payload.get("internal_start_time") or "").strip()
	cust_arrival = str(payload.get("customer_arrival_time") or "").strip()
	cust_display_dt = str(payload.get("customer_display_datetime") or "").strip()
	bay = str(payload.get("service_bay") or "").strip()

	custom_dedup = str(payload.get("dedup_key") or "").strip()

	if event_type == "self_serve_booking_created":
		dedup_key = custom_dedup or f"self_serve_booking:{se_name}"
		title = f"New Self-Serve Booking: {customer_display} ({se_name})" if se_name else f"New Self-Serve Booking: {customer_display}"
		lines = [
			f"Schedule Entry: {se_name}",
			f"Source: {payload.get('booking_source') or 'Website Self-Serve'}",
			f"Customer: {customer_display}",
		]
		if payload.get("phone"):
			lines.append(f"Phone: {payload['phone']}")
		if payload.get("email"):
			lines.append(f"Email: {payload['email']}")
		if vehicle_display:
			lines.append(f"Vehicle: {vehicle_display}")
		if payload.get("waiter_preference"):
			lines.append(f"Preference: {payload['waiter_preference']}")
		lines.append(f"Customer Drop-Off: {cust_display_dt or f'{sched_date} {cust_arrival}'}")
		lines.append(f"Internal Bay Start: {sched_date} {internal_start}")
		if bay:
			lines.append(f"Assigned Bay: {bay}")
		packages = payload.get("packages")
		if isinstance(packages, list) and packages:
			lines.append("Services: " + ", ".join(str(p) for p in packages))
		return title[:140], "\n".join(lines), dedup_key

	if event_type == "self_serve_appointment_rescheduled":
		rc = payload.get("reschedule_count", "")
		dedup_key = custom_dedup or f"self_serve_reschedule:{se_name}:{rc}"
		title = f"Appointment Rescheduled: {customer_display} ({se_name})" if se_name else f"Appointment Rescheduled: {customer_display}"
		prev_date = str(payload.get("previous_scheduled_date") or "").strip()
		prev_internal = str(payload.get("previous_internal_start_time") or "").strip()
		prev_cust = str(
			payload.get("previous_customer_display_datetime")
			or f"{prev_date} {payload.get('previous_customer_arrival_time') or ''}".strip()
		)
		lines = [
			f"Schedule Entry: {se_name}",
			f"Customer: {customer_display}",
		]
		if vehicle_display:
			lines.append(f"Vehicle: {vehicle_display}")
		lines.append(f"Previous Customer Drop-Off: {prev_cust}")
		lines.append(f"Previous Internal Bay Start: {prev_date} {prev_internal}")
		lines.append(f"New Customer Drop-Off: {cust_display_dt or f'{sched_date} {cust_arrival}'}")
		lines.append(f"New Internal Bay Start: {sched_date} {internal_start}")
		if bay:
			lines.append(f"Assigned Bay: {bay}")
		lines.append(f"Reschedule Count: {rc}")
		if payload.get("reason"):
			lines.append(f"Customer Reason: {payload['reason']}")
		return title[:140], "\n".join(lines), dedup_key

	dedup_key = custom_dedup or f"scheduling_event:{event_type}:{se_name}"
	title = f"Scheduling Event ({event_type}): {se_name or customer_display}"
	lines = [
		f"Event: {event_type}",
		f"Schedule Entry: {se_name}",
		f"Customer Drop-Off: {cust_display_dt or f'{sched_date} {cust_arrival}'}",
		f"Internal Bay Start: {sched_date} {internal_start}",
	]
	return title[:140], "\n".join(lines), dedup_key
