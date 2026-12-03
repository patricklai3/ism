# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

import json
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional, Sequence, Union

import frappe
from frappe import _
from frappe.utils import add_days, cint, getdate

from ism.permissions import is_technician_scoped_user
from ism.scheduling.allocation_helpers import (
	_find_conflicting_bay_entries as _find_conflicting_bay_entries,
	_find_conflicting_vehicle_entries as _find_conflicting_vehicle_entries,
	_find_nearest_alternative_slots as _find_nearest_alternative_slots,
	_format_services_summary as _format_services_summary,
	_normalize_optional_tech as _normalize_optional_tech,
	_release_savepoint_safe as _release_savepoint_safe,
	_rollback_savepoint_safe as _rollback_savepoint_safe,
	_sync_allocated_ro_services as _sync_allocated_ro_services,
	_throw_inactive_bay_error as _throw_inactive_bay_error,
	build_conflict_feedback as build_conflict_feedback,
	resolve_service_bay_identifier as resolve_service_bay_identifier,
	resolve_technician_identifier as resolve_technician_identifier,
)
from ism.scheduling.assignment import plan_multi_service_split, select_technician_for_slot
from ism.scheduling.capacity import (
	INACTIVE_WORK_STATUSES,
	NON_BLOCKING_ENTRY_STATUSES,
	parse_required_tags as _parse_required_tags,
	resolve_candidate_bays,
)
from ism.scheduling.checkin_service import (
	_create_repair_order_from_schedule_entry,
	_resolve_provisional_customer_for_entry as _resolve_provisional_customer_for_entry,
	_resolve_provisional_vehicle_for_entry as _resolve_provisional_vehicle_for_entry,
)
from ism.scheduling.entry_queries import (
	build_holiday_checker,
	entry_datetimes,
	extract_vehicle_identity,
	fetch_blocking_entries,
	find_conflicting_bay_entries,
	find_conflicting_vehicle_entries,
	intervals_overlap,
	span_datetimes,
)
from ism.scheduling.self_serve_helpers import (
	_can_safely_restart_read_transaction,
	_is_snapshot_isolation_conflict,
)
from ism.scheduling.skills import (
	get_required_capabilities_for_repair_order,
	get_required_capabilities_for_schedule_entry,
	get_required_skills_for_repair_order,
	is_technician_qualified,
	learn_capabilities_for_assignment,
	load_active_technician_profiles,
	parse_capabilities,
	split_capabilities_by_target,
)
from ism.scheduling.slot_search import (
	find_next_available_slot_batch,
	search_day_slots,
)
from ism.scheduling.time_utils import (
	calculate_working_span as _calculate_working_span,
	effective_end_time as _effective_end_time,
	format_timedelta,
	get_shop_settings,
	normalize_date,
	normalize_time,
	to_timedelta,
)
from ism.utils.demo_mode import is_demo_mode


def _ensure_schedule_read_permission(include_bays: bool = False) -> None:
	frappe.has_permission("Schedule Entry", "read", throw=True)
	if include_bays:
		frappe.has_permission("Service Bay", "read", throw=True)


@frappe.whitelist()
def effective_end_time(
	start_time: Union[str, time, timedelta],
	duration_minutes: Union[int, float],
	break_start: Union[str, time, timedelta, None] = None,
	break_end: Union[str, time, timedelta, None] = None,
) -> timedelta:
	"""Calculate clock-time end of an appointment, accounting for lunch break window."""
	_ensure_schedule_read_permission()
	return _effective_end_time(start_time, duration_minutes, break_start, break_end)


@frappe.whitelist()
def calculate_working_span(
	start_date: Union[str, date, datetime],
	start_time: Union[str, time, timedelta],
	duration_minutes: Union[int, float],
) -> Dict[str, Any]:
	"""Calculate active working segments and completion datetime across lunch, overnight, and holidays."""
	_ensure_schedule_read_permission()
	norm_date = normalize_date(start_date) or start_date
	norm_time = normalize_time(start_time) or start_time
	settings = get_shop_settings()
	holiday_fn = build_holiday_checker(settings.get("holiday_list"), norm_date)
	return _calculate_working_span(
		norm_date,
		norm_time,
		duration_minutes,
		is_holiday_fn=holiday_fn,
	)


def _check_bay_availability(
	service_bay: str,
	date: str,
	start_time: Union[str, time, timedelta],
	duration_minutes: Union[int, float],
	exclude_entry: Optional[str] = None,
	use_current_read: bool = False,
) -> bool:
	"""Internal unguarded helper checking physical bay availability for a time window."""
	if not service_bay or not isinstance(service_bay, str) or not date:
		return False
	if exclude_entry is not None and not isinstance(exclude_entry, str):
		frappe.throw(_("Invalid exclude_entry identifier."), frappe.ValidationError)

	service_bay = resolve_service_bay_identifier(service_bay)
	date = normalize_date(date) or date
	start_time = normalize_time(start_time) or start_time
	settings = get_shop_settings()
	holiday_fn = build_holiday_checker(settings.get("holiday_list"), add_days(getdate(date), -30))

	conflicts = find_conflicting_bay_entries(
		service_bay=service_bay,
		scheduled_date=date,
		scheduled_time=start_time,
		duration_minutes=duration_minutes,
		exclude_entry=exclude_entry,
		fields=[
			"name",
			"scheduled_date",
			"scheduled_time",
			"estimated_duration",
			"completion_date",
			"completion_time",
		],
		is_holiday_fn=holiday_fn,
		use_current_read=bool(cint(use_current_read)),
	)
	return not conflicts


@frappe.whitelist()
def check_bay_availability(
	service_bay: str,
	date: str,
	start_time: str | time | timedelta,
	duration_minutes: int | float,
	exclude_entry: str | None = None,
	use_current_read: bool = False,
) -> bool:
	"""Check if service_bay is available for proposed date, start_time, and duration.

	Uses multi-day continuous span awareness across lunch breaks and overnight holds.
	Returns True if bay is free, False if an overlap collision exists.
	"""
	_ensure_schedule_read_permission(include_bays=True)
	return _check_bay_availability(
		service_bay=service_bay,
		date=date,
		start_time=start_time,
		duration_minutes=duration_minutes,
		exclude_entry=exclude_entry,
		use_current_read=use_current_read,
	)


@frappe.whitelist()
def check_vehicle_availability(
	date: str,
	start_time: Union[str, time, timedelta],
	duration_minutes: Union[int, float],
	repair_vehicle: Optional[str] = None,
	repair_order: Optional[str] = None,
	provisional_phone: Optional[str] = None,
	provisional_license_plate: Optional[str] = None,
	provisional_vin_or_plate: Optional[str] = None,
	exclude_entry: Optional[str] = None,
) -> bool:
	"""Check if a vehicle or phone number has no overlapping active Schedule Entries during the window."""
	_ensure_schedule_read_permission()
	if not getattr(frappe.flags, "ignore_permissions", False) and is_technician_scoped_user():
		frappe.throw(
			_("Technicians do not have permission to check shop-wide vehicle availability."),
			frappe.PermissionError,
		)
	if not date or not isinstance(date, str):
		return False
	if exclude_entry is not None and not isinstance(exclude_entry, str):
		frappe.throw(_("Invalid exclude_entry identifier."), frappe.ValidationError)

	clean_vehicle = _validate_optional_str(repair_vehicle, "Repair Vehicle")
	clean_ro = _validate_optional_str(repair_order, "Repair Order")
	clean_phone = _validate_optional_str(provisional_phone, "Provisional Phone")
	clean_plate = _validate_optional_str(provisional_license_plate, "Provisional License Plate")
	clean_vp = _validate_optional_str(provisional_vin_or_plate, "Provisional VIN or Plate")

	if clean_ro and frappe.db.exists("Repair Order", clean_ro):
		frappe.has_permission("Repair Order", "read", doc=clean_ro, throw=True)
	if clean_vehicle and frappe.db.exists("Repair Vehicle", clean_vehicle):
		frappe.has_permission("Repair Vehicle", "read", doc=clean_vehicle, throw=True)

	target = {
		"repair_vehicle": clean_vehicle,
		"repair_order": clean_ro,
		"provisional_phone": clean_phone,
		"provisional_license_plate": clean_plate,
		"provisional_vin_or_plate": clean_vp,
	}
	norm_date = normalize_date(date) or date
	norm_time = normalize_time(start_time) or start_time
	settings = get_shop_settings()
	holiday_fn = build_holiday_checker(settings.get("holiday_list"), add_days(getdate(norm_date), -30))

	conflicts = find_conflicting_vehicle_entries(
		target_entry=target,
		scheduled_date=norm_date,
		scheduled_time=norm_time,
		duration_minutes=duration_minutes,
		exclude_entry=exclude_entry,
		is_holiday_fn=holiday_fn,
	)
	return not conflicts


@frappe.whitelist()
def get_available_bays(
	date: str,
	start_time: Union[str, time, timedelta],
	duration_minutes: Union[int, float],
	required_tags: Optional[Union[str, List[str]]] = None,
	use_current_read: bool = False,
) -> List[Dict[str, Any]]:
	"""Return active Service Bays matching required equipment tags and free during interval."""
	_ensure_schedule_read_permission(include_bays=True)
	if not date:
		return []
	date = normalize_date(date) or date
	start_time = normalize_time(start_time) or start_time

	required_tags_set = set(_parse_required_tags(required_tags))
	candidate_bays, tags_by_bay = resolve_candidate_bays(None, required_tags_set)
	if not candidate_bays:
		return []

	settings = get_shop_settings()
	holiday_fn = build_holiday_checker(settings.get("holiday_list"), add_days(getdate(date), -30))
	span = _calculate_working_span(date, start_time, duration_minutes, is_holiday_fn=holiday_fn)
	prop_start_dt, prop_end_dt = span_datetimes(span)

	entries = fetch_blocking_entries(
		span["start_date"],
		span["completion_date"],
		service_bays=candidate_bays,
		fields=[
			"service_bay",
			"scheduled_date",
			"scheduled_time",
			"estimated_duration",
			"completion_date",
			"completion_time",
		],
		use_current_read=bool(cint(use_current_read)),
	)
	occupied_bays = set()
	for entry in entries:
		bay = entry.get("service_bay")
		if not bay or bay in occupied_bays:
			continue
		ex_start_dt, ex_end_dt = entry_datetimes(entry, is_holiday_fn=holiday_fn)
		if intervals_overlap(prop_start_dt, prop_end_dt, ex_start_dt, ex_end_dt):
			occupied_bays.add(bay)

	return [
		{"bay_name": bay_name, "equipment_tags": tags_by_bay.get(bay_name, [])}
		for bay_name in candidate_bays
		if bay_name not in occupied_bays
	]


@frappe.whitelist(methods=["GET", "POST"])
def auto_assign_bay(
	date: str,
	start_time: Union[str, time, timedelta],
	duration_minutes: Union[int, float],
	required_tags: Optional[Union[str, List[str]]] = None,
	required_skills: Optional[Any] = None,
) -> str:
	"""Auto-assign first available capable Service Bay using earliest-fit strategy.

	Raises ValidationError if technician capacity exhausted or no capable bay available.
	"""
	_ensure_schedule_read_permission(include_bays=True)
	date = normalize_date(date) or date
	start_time = normalize_time(start_time) or start_time
	settings = get_shop_settings()
	if settings.get("enable_technician_capacity"):
		try:
			from ism.api.technician_availability import _get_technician_pool_availability

			pool = _get_technician_pool_availability(
				date,
				start_time,
				duration_minutes,
				required_skills=required_skills,
			)
			if not pool.get("is_available"):
				frappe.throw(
					_("Technician pool capacity exhausted for the selected time window on {0}.").format(date),
					frappe.ValidationError,
				)
		except ImportError:
			pass

	bays = get_available_bays(date, start_time, duration_minutes, required_tags)
	if not bays:
		frappe.throw(
			_("No available service bay with required equipment for the selected time window."),
			frappe.ValidationError,
		)
	return bays[0]["bay_name"]


@frappe.whitelist(methods=["GET", "POST"])
def get_available_slots(
	date: str,
	duration_minutes: Union[int, float],
	required_tags: Optional[Union[str, List[str]]] = None,
	service_bay: Optional[str] = None,
	max_slots: Optional[int] = None,
	technician: Optional[str] = None,
	assigned_technician: Optional[str] = None,
	include_all: Union[int, bool] = 0,
	repair_order: Optional[str] = None,
	repair_vehicle: Optional[str] = None,
	exclude_entry: Optional[str] = None,
	required_skills: Optional[Any] = None,
) -> List[Dict[str, Any]]:
	"""Return available slot dicts for date and duration across operating hours.

	Supports multi-day working spans, skill & technician filtering, vehicle overlap filtering, and include_all unavailable reasons.
	"""
	_ensure_schedule_read_permission(include_bays=True)
	if not getattr(frappe.flags, "ignore_permissions", False) and is_technician_scoped_user():
		frappe.throw(
			_("Technicians do not have permission to access shop-wide slot availability."),
			frappe.PermissionError,
		)
	norm_date = normalize_date(date) or date
	resolved_bay = resolve_service_bay_identifier(service_bay)
	resolved_tech = resolve_technician_identifier(technician) if technician is not None else None
	if not resolved_tech and assigned_technician is not None:
		resolved_tech = resolve_technician_identifier(assigned_technician)

	clean_ro = _validate_optional_str(repair_order, "Repair Order")
	clean_veh = _validate_optional_str(repair_vehicle, "Repair Vehicle")
	clean_excl = _validate_optional_str(exclude_entry, "Exclude Entry")
	if clean_ro and frappe.db.exists("Repair Order", clean_ro):
		frappe.has_permission("Repair Order", "read", doc=clean_ro, throw=True)
	if clean_veh and frappe.db.exists("Repair Vehicle", clean_veh):
		frappe.has_permission("Repair Vehicle", "read", doc=clean_veh, throw=True)
	veh_identity = (
		{"repair_order": clean_ro, "repair_vehicle": clean_veh}
		if (clean_ro or clean_veh)
		else None
	)

	resolved_skills = (
		parse_capabilities(required_skills)
		if required_skills is not None
		else (get_required_skills_for_repair_order(clean_ro) if clean_ro else None)
	)

	return search_day_slots(
		target_date=norm_date,
		duration_minutes=duration_minutes,
		required_tags=required_tags,
		service_bay=resolved_bay,
		max_slots=max_slots,
		technician=resolved_tech,
		include_all=bool(cint(include_all)),
		exclude_entry=clean_excl,
		vehicle_identity=veh_identity,
		required_skills=resolved_skills,
	)


@frappe.whitelist()
def is_holiday(date: Union[str, datetime, date]) -> Dict[str, Any]:
	"""Check if a given date is a holiday according to ISM Settings -> holiday_list."""
	_ensure_schedule_read_permission()
	settings = get_shop_settings()
	holiday_list = settings.get("holiday_list")
	if not holiday_list or not date:
		return {"is_holiday": False, "description": None}

	target_date = normalize_date(date) if date else None
	if not target_date:
		return {"is_holiday": False, "description": None}
	if frappe.db.exists("DocType", "Holiday"):
		holiday = frappe.db.get_value(
			"Holiday",
			{"parent": holiday_list, "holiday_date": target_date},
			["description"],
			as_dict=True,
		)
		if holiday:
			return {
				"is_holiday": True,
				"description": holiday.get("description") or _("Holiday"),
			}

	return {"is_holiday": False, "description": None}


@frappe.whitelist()
def get_calendar_events(*args, **kwargs):
	"""Re-export get_calendar_events from scheduling_views without circular imports."""
	_ensure_schedule_read_permission()
	from ism.api.scheduling_views import get_calendar_events as _get_events

	return _get_events(*args, **kwargs)


@frappe.whitelist(methods=["GET", "POST"])
def find_next_available_slot(
	from_date: Optional[str] = None,
	duration_minutes: Union[int, float] = 60,
	required_tags: Optional[Union[str, List[str]]] = None,
	service_bay: Optional[str] = None,
	technician: Optional[str] = None,
	assigned_technician: Optional[str] = None,
	repair_order: Optional[str] = None,
	repair_vehicle: Optional[str] = None,
	exclude_entry: Optional[str] = None,
	required_skills: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
	"""Search forward from from_date up to scheduling_horizon_days for the earliest date with available slots."""
	_ensure_schedule_read_permission(include_bays=True)
	if not getattr(frappe.flags, "ignore_permissions", False) and is_technician_scoped_user():
		frappe.throw(
			_("Technicians do not have permission to access shop-wide slot availability."),
			frappe.PermissionError,
		)
	norm_from = normalize_date(from_date) if from_date else None
	resolved_bay = resolve_service_bay_identifier(service_bay)
	resolved_tech = resolve_technician_identifier(technician) if technician is not None else None
	if not resolved_tech and assigned_technician is not None:
		resolved_tech = resolve_technician_identifier(assigned_technician)

	clean_ro = _validate_optional_str(repair_order, "Repair Order")
	clean_veh = _validate_optional_str(repair_vehicle, "Repair Vehicle")
	clean_excl = _validate_optional_str(exclude_entry, "Exclude Entry")
	if clean_ro and frappe.db.exists("Repair Order", clean_ro):
		frappe.has_permission("Repair Order", "read", doc=clean_ro, throw=True)
	if clean_veh and frappe.db.exists("Repair Vehicle", clean_veh):
		frappe.has_permission("Repair Vehicle", "read", doc=clean_veh, throw=True)
	veh_identity = (
		{"repair_order": clean_ro, "repair_vehicle": clean_veh}
		if (clean_ro or clean_veh)
		else None
	)

	resolved_skills = (
		parse_capabilities(required_skills)
		if required_skills is not None
		else (get_required_skills_for_repair_order(clean_ro) if clean_ro else None)
	)

	settings = get_shop_settings()
	horizon = settings.get("scheduling_horizon_days") or 30
	max_days = min(int(horizon), 30)
	start_dt = getdate(norm_from) if norm_from else getdate()

	return find_next_available_slot_batch(
		start_dt=start_dt,
		max_days=max_days,
		duration_minutes=duration_minutes,
		required_tags=required_tags,
		service_bay=resolved_bay,
		technician=resolved_tech,
		exclude_entry=clean_excl,
		vehicle_identity=veh_identity,
		required_skills=resolved_skills,
	)


@frappe.whitelist()
def get_unscheduled_services(repair_order: str) -> List[Dict[str, Any]]:
	"""Return services on Repair Order that are not yet allocated to an active Schedule Entry."""
	_ensure_schedule_read_permission()
	frappe.has_permission("Repair Order", "read", throw=True)
	if not repair_order or not isinstance(repair_order, str) or not frappe.db.exists("Repair Order", repair_order):
		return []
	frappe.has_permission("Repair Order", "read", doc=repair_order, throw=True)

	has_se_field = frappe.db.has_column("Repair Order Service", "schedule_entry")
	fields = [
		"name",
		"service_package",
		"service_title",
		"labor_hours",
		"is_supplement",
		"status",
		"assigned_technician",
	]
	if has_se_field:
		fields.append("schedule_entry")

	services = frappe.get_all(
		"Repair Order Service",
		filters={"parent": repair_order},
		fields=fields,
		order_by="idx asc, creation asc",
	)

	linked_se_names = list({s.get("schedule_entry") for s in services if has_se_field and s.get("schedule_entry")})
	se_status_map: Dict[str, str] = {}
	if linked_se_names:
		for row in frappe.get_all(
			"Schedule Entry",
			filters={"name": ["in", linked_se_names]},
			fields=["name", "status"],
		):
			se_status_map[row["name"]] = row.get("status") or ""

	unscheduled = []
	for s in services:
		if s.get("status") == "Declined":
			continue

		se_name = s.get("schedule_entry") if has_se_field else None
		if se_name and se_status_map.get(se_name) not in INACTIVE_WORK_STATUSES:
			continue

		title = s.get("service_title") or s.get("service_package") or _("Service")
		hours = float(s.get("labor_hours") or 0)
		mins = round(hours * 60)
		unscheduled.append({
			"name": s["name"],
			"service_title": title,
			"labor_hours": hours,
			"labor_minutes": mins,
			"is_supplement": int(s.get("is_supplement") or 0),
			"status": s.get("status"),
			"assigned_technician": s.get("assigned_technician"),
		})

	return unscheduled


def _get_shop_break_window_for_start(scheduled_time: str) -> Optional[tuple[timedelta, timedelta]]:
	"""Return (break_start, break_end) if scheduled_time falls inside the configured shop break."""
	settings = get_shop_settings()
	op_start = settings.get("operating_hours_start")
	op_end = settings.get("operating_hours_end")
	bs_td = settings.get("break_start")
	be_td = settings.get("break_end")
	if bs_td and be_td and op_start and op_end and op_start < bs_td < be_td < op_end:
		req_time_td = to_timedelta(scheduled_time)
		if bs_td <= req_time_td < be_td:
			return bs_td, be_td
	return None


def _validate_optional_str(value: Any, field_label: str) -> Optional[str]:
	if value is None:
		return None
	if not isinstance(value, str):
		frappe.throw(_("{0} must be a string.").format(field_label), frappe.ValidationError)
	return value


def _is_truthy_flag(value: Any) -> bool:
	if isinstance(value, bool):
		return value
	if isinstance(value, (int, float)):
		return bool(value)
	if isinstance(value, str):
		lowered = value.strip().lower()
		if lowered in ("1", "true", "yes"):
			return True
		if lowered in ("", "0", "false", "no", "none", "null"):
			return False
	frappe.throw(_("Invalid boolean flag value."), frappe.ValidationError)


def _parse_selected_services(selected_services: Any) -> List[str]:
	if selected_services is None or selected_services == "":
		return []
	if isinstance(selected_services, str):
		stripped = selected_services.strip()
		if not stripped:
			return []
		if stripped.startswith(("[", "{")):
			try:
				parsed = frappe.parse_json(stripped)
			except Exception:
				frappe.throw(_("Invalid selected_services JSON payload."), frappe.ValidationError)
			if not isinstance(parsed, list):
				frappe.throw(_("selected_services must be a list of service IDs."), frappe.ValidationError)
			raw_items: Any = parsed
		else:
			try:
				parsed = frappe.parse_json(stripped)
			except Exception:
				return [s.strip() for s in stripped.split(",") if s.strip()]
			if isinstance(parsed, list):
				raw_items = parsed
			else:
				frappe.throw(_("selected_services must be a list of service IDs."), frappe.ValidationError)
	elif isinstance(selected_services, (list, tuple)):
		raw_items = selected_services
	else:
		frappe.throw(_("selected_services must be a list of service IDs."), frappe.ValidationError)

	result: List[str] = []
	for item in raw_items:
		if not isinstance(item, str) or not item.strip():
			frappe.throw(
				_("Each item in selected_services must be a non-empty string."),
				frappe.ValidationError,
			)
		result.append(item.strip())
	return result


def _serialize_required_capabilities(reqs: Sequence[str]) -> str | None:
	caps = parse_capabilities(reqs)
	if not caps:
		return None
	return json.dumps(caps)


def _resolve_allocation_required_capabilities(
	required_capabilities: Any | None,
	required_skills: Any | None,
	repair_order: str | None,
	selected_services: Sequence[str],
	entry_type: str,
) -> tuple[list[str], list[str]]:
	"""Return (all_required_capabilities, technician_required_capabilities) for allocation."""
	if required_capabilities is not None or required_skills is not None:
		combined = sorted(set(parse_capabilities(required_capabilities)) | set(parse_capabilities(required_skills)))
		_bay_caps, tech_from_all = split_capabilities_by_target(combined)
		explicit_tech = parse_capabilities(required_skills)
		return combined, sorted(set(tech_from_all) | set(explicit_tech))
	if repair_order:
		ro_all = get_required_capabilities_for_repair_order(
			repair_order,
			selected_service_names=selected_services or None,
		)
		if ro_all:
			_bay_caps, ro_tech = split_capabilities_by_target(ro_all)
			return ro_all, ro_tech
	if entry_type:
		et_all = get_required_capabilities_for_schedule_entry({"entry_type": entry_type})
		_bay_caps, et_tech = split_capabilities_by_target(et_all)
		return et_all, et_tech
	return [], []


def _lock_schedule_entry_row(schedule_entry_name: str) -> dict[str, Any]:
	"""Acquire FOR UPDATE current-read lock on a Schedule Entry row and return the full row dict."""
	rows = frappe.db.sql(
		"""
		SELECT *
		FROM `tabSchedule Entry`
		WHERE `name` = %s
		ORDER BY `name` ASC
		FOR UPDATE
		""",
		(schedule_entry_name,),
		as_dict=True,
	)
	if not rows:
		frappe.throw(
			_("Schedule Entry {0} does not exist.").format(schedule_entry_name),
			frappe.DoesNotExistError,
		)
	return rows[0]


def _acquire_canonical_allocation_locks(
	schedule_entry_name: Optional[str],
	settings: Dict[str, Any],
	*,
	force_lock_employee: str | None = None,
	lock_schedule_entry: bool = True,
) -> List[str]:
	"""Acquire canonical ISM lock order: Schedule Entry -> Service Bay -> active technician Employee."""
	if schedule_entry_name and lock_schedule_entry:
		frappe.db.sql(
			"""
			SELECT *
			FROM `tabSchedule Entry`
			WHERE `name` = %s
			ORDER BY `name` ASC
			FOR UPDATE
			""",
			(schedule_entry_name,),
			as_dict=True,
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
		emp = frappe.qb.DocType("Employee")
		if cint(settings.get("enable_technician_capacity")) and frappe.db.has_column("Employee", "is_shop_technician"):
			rows = (
				frappe.qb.from_(emp)
				.select(emp.name)
				.where(emp.status == "Active")
				.where(emp.is_shop_technician == 1)
				.orderby(emp.name)
				.for_update()
				.run(as_dict=True)
			)
			locked_ids = [r["name"] for r in rows]
			if force_lock_employee and force_lock_employee not in locked_ids:
				(
					frappe.qb.from_(emp)
					.select(emp.name)
					.where(emp.name == force_lock_employee)
					.for_update()
					.run()
				)
			return locked_ids
		if force_lock_employee:
			(
				frappe.qb.from_(emp)
				.select(emp.name)
				.where(emp.name == force_lock_employee)
				.for_update()
				.run()
			)
	return []


def _next_working_start_after_span(
	span: Dict[str, Any],
	settings: Dict[str, Any],
	holiday_fn: Any,
) -> tuple[str, str]:
	"""Compute the next valid working (date, time) immediately after a completed span."""
	op_start: timedelta = settings["operating_hours_start"]
	op_end: timedelta = settings["operating_hours_end"]
	bs_td: Optional[timedelta] = settings.get("break_start")
	be_td: Optional[timedelta] = settings.get("break_end")

	cur_dt = getdate(span["completion_date"])
	cur_td = to_timedelta(span["completion_time"])

	if bs_td and be_td and bs_td <= cur_td < be_td:
		cur_td = be_td

	if cur_td >= op_end or cur_td < op_start:
		cur_dt = add_days(cur_dt, 1)
		while holiday_fn(cur_dt):
			cur_dt = add_days(cur_dt, 1)
		cur_td = op_start

	return str(cur_dt), format_timedelta(cur_td)


def _get_tags_for_ro_services(repair_order: str, service_names: Sequence[str]) -> list[str]:
	if not repair_order or not service_names or not frappe.db.exists("DocType", "Repair Order Service"):
		return []
	all_caps = get_required_capabilities_for_repair_order(
		repair_order,
		selected_service_names=list(service_names),
	)
	bay_caps, _tech_caps = split_capabilities_by_target(all_caps)
	return bay_caps


def _build_entry_result_dict(doc: Any, extra_warnings: Optional[Sequence[str]] = None) -> Dict[str, Any]:
	result: Dict[str, Any] = {
		"name": doc.name,
		"status": doc.status,
		"scheduled_date": str(doc.scheduled_date),
		"scheduled_time": str(doc.scheduled_time),
		"completion_date": str(getattr(doc, "completion_date", None) or doc.scheduled_date),
		"completion_time": str(getattr(doc, "completion_time", None) or doc.scheduled_time),
		"service_bay": doc.service_bay,
		"assigned_technician": doc.assigned_technician,
		"assignment_mode": getattr(doc, "assignment_mode", None),
		"assignment_locked": cint(getattr(doc, "assignment_locked", 0)),
		"assignment_reason": getattr(doc, "assignment_reason", None),
	}
	warnings = list(getattr(doc.flags, "scheduling_warnings", None) or [])
	if extra_warnings:
		for w in extra_warnings:
			if w not in warnings:
				warnings.append(w)
	if warnings:
		result["warnings"] = warnings
	return result


@frappe.whitelist(methods=["POST"])
def allocate_schedule_entry(
	repair_order: str | None = None,
	entry_type: str = "Diagnostic",
	scheduled_date: str = "",
	scheduled_time: str = "",
	estimated_duration: int | float = 60,
	service_bay: str | None = None,
	assigned_technician: str | None = None,
	notes: str | None = None,
	selected_services: str | list[str] | None = None,
	schedule_entry_name: str | None = None,
	provisional_customer_name: str | None = None,
	provisional_vehicle_info: str | None = None,
	allow_technician_overlap: int | bool = 0,
	clear_bay: int | bool = False,
	auto_split_services: int | bool = 1,
	required_skills: Any | None = None,
	required_capabilities: Any | None = None,
	learn_capabilities: int | bool = False,
) -> dict[str, Any]:
	"""Create or update a Schedule Entry, auto-assigning a qualified technician (or splitting multi-service ROs)."""
	clean_entry_name = _validate_optional_str(schedule_entry_name, "Schedule Entry identifier")
	clean_entry_name = clean_entry_name.strip() if clean_entry_name is not None else None
	is_update = bool(clean_entry_name)
	if is_update:
		frappe.has_permission("Schedule Entry", "write", throw=True)
	else:
		frappe.has_permission("Schedule Entry", "create", throw=True)

	clean_ro = _validate_optional_str(repair_order, "Repair Order identifier")
	repair_order = (clean_ro.strip() or None) if clean_ro is not None else None
	if not isinstance(entry_type, str) or not entry_type.strip():
		frappe.throw(_("Entry Type must be a non-empty string."), frappe.ValidationError)
	if not isinstance(scheduled_date, str):
		frappe.throw(_("Scheduled Date must be a string."), frappe.ValidationError)
	if not isinstance(scheduled_time, str):
		frappe.throw(_("Scheduled Time must be a string."), frappe.ValidationError)
	notes = _validate_optional_str(notes, "Notes")
	provisional_customer_name = _validate_optional_str(
		provisional_customer_name,
		"Provisional Customer Name",
	)
	provisional_vehicle_info = _validate_optional_str(
		provisional_vehicle_info,
		"Provisional Vehicle Info",
	)
	if service_bay is not None and not isinstance(service_bay, str):
		frappe.throw(_("Service Bay must be a string."), frappe.ValidationError)

	if isinstance(estimated_duration, bool):
		frappe.throw(_("Estimated Duration must be a number."), frappe.ValidationError)
	try:
		duration_int = int(float(estimated_duration))
	except (TypeError, ValueError, OverflowError):
		frappe.throw(_("Estimated Duration must be a number."), frappe.ValidationError)

	parsed_services = _parse_selected_services(selected_services)
	allow_overlap = _is_truthy_flag(allow_technician_overlap)
	clear_bay_flag = _is_truthy_flag(clear_bay)
	auto_split_flag = _is_truthy_flag(auto_split_services)
	learn_caps_flag = _is_truthy_flag(learn_capabilities)

	doc = None
	if is_update:
		for attempt in range(2):
			try:
				locked_row = _lock_schedule_entry_row(clean_entry_name)
				doc = frappe.get_doc("Schedule Entry", clean_entry_name)
				doc.update(locked_row)
				doc._original_modified = locked_row.get("modified")
				doc._doc_before_save = None
				doc._last_span_key = None
				doc.check_permission("write")
				break
			except Exception as exc:
				if (
					attempt == 0
					and _is_snapshot_isolation_conflict(exc)
					and _can_safely_restart_read_transaction()
				):
					frappe.db.rollback()
					if hasattr(frappe, "clear_document_cache"):
						frappe.clear_document_cache("Schedule Entry", clean_entry_name)
					continue
				raise

		if doc.status in NON_BLOCKING_ENTRY_STATUSES:
			frappe.throw(
				_("Schedule Entry {0} is {1} and cannot be modified.").format(clean_entry_name, doc.status),
				frappe.ValidationError,
			)
		if repair_order and doc.repair_order and repair_order != doc.repair_order:
			frappe.throw(
				_(
					"Schedule Entry {0} is already linked to Repair Order {1} and cannot be reassigned to {2}."
				).format(clean_entry_name, doc.repair_order, repair_order),
				frappe.ValidationError,
			)

	if repair_order:
		if not frappe.db.exists("Repair Order", repair_order):
			frappe.throw(_("Repair Order {0} does not exist.").format(repair_order), frappe.DoesNotExistError)
		frappe.has_permission("Repair Order", "read", doc=repair_order, throw=True)
		if parsed_services:
			frappe.has_permission("Repair Order", "write", doc=repair_order, throw=True)

	effective_ro = repair_order or (doc.repair_order if is_update else None)
	scheduled_date = normalize_date(scheduled_date) or scheduled_date
	scheduled_time = normalize_time(scheduled_time) or scheduled_time
	resolved_all_caps, resolved_skills = _resolve_allocation_required_capabilities(
		required_capabilities=required_capabilities,
		required_skills=required_skills,
		repair_order=effective_ro,
		selected_services=parsed_services,
		entry_type=entry_type,
	)
	caps_json = _serialize_required_capabilities(resolved_all_caps)

	explicit_clear_bay = clear_bay_flag or (service_bay is not None and service_bay.strip() == "")
	resolved_bay: Optional[str] = None
	if not explicit_clear_bay and service_bay is not None:
		frappe.has_permission("Service Bay", "read", throw=True)
		resolved_bay = resolve_service_bay_identifier(service_bay)
		if resolved_bay is None:
			explicit_clear_bay = True

	effective_bay = (
		None
		if explicit_clear_bay
		else (resolved_bay if resolved_bay is not None else (doc.service_bay if is_update else None))
	)
	if effective_bay and is_update and resolved_bay is None:
		bay_active = frappe.db.get_value("Service Bay", effective_bay, "is_active")
		if bay_active is not None and not cint(bay_active):
			_throw_inactive_bay_error(effective_bay)

	target_tech = resolve_technician_identifier(assigned_technician)
	is_manual_override = bool(target_tech)
	preserve_locked_assignment = bool(
		is_update
		and not is_manual_override
		and cint(getattr(doc, "assignment_locked", 0)) == 1
		and getattr(doc, "assigned_technician", None)
	)
	if preserve_locked_assignment:
		target_tech = doc.assigned_technician
	extra_warnings: List[str] = []

	tech_check = None
	if target_tech and scheduled_date and scheduled_time and not allow_overlap:
		try:
			from ism.api.technician_availability import _check_technician_availability

			tech_check = _check_technician_availability(
				employee=target_tech,
				date=scheduled_date,
				start_time=scheduled_time,
				duration_minutes=duration_int,
				exclude_entry=clean_entry_name if is_update else None,
			)
			if tech_check.get("on_leave"):
				return build_conflict_feedback(
					conflict_type="technician_on_leave",
					message=_("Technician '{0}' is on approved leave during this work window.").format(target_tech),
					scheduled_date=scheduled_date,
					scheduled_time=scheduled_time,
					duration_minutes=duration_int,
					service_bay=effective_bay,
					technician=target_tech,
					repair_order=effective_ro,
					schedule_entry_name=clean_entry_name,
					required_skills=resolved_skills,
				)
			if tech_check.get("off_shift") or tech_check.get("reason") == "off_shift":
				extra_warnings.append(
					_("Assigned technician '{0}' is outside their configured weekly shift during this time window.").format(
						target_tech
					)
				)
		except ImportError:
			tech_check = None

	if is_manual_override and resolved_skills:
		prof = load_active_technician_profiles([target_tech]).get(target_tech)
		if prof and not is_technician_qualified(prof, resolved_skills):
			extra_warnings.append(
				_("Assigned technician '{0}' does not hold all required capabilities for this job (manual override).").format(
					target_tech
				)
			)

	if scheduled_date and scheduled_time:
		break_window = _get_shop_break_window_for_start(scheduled_time)
		if break_window:
			bs_td, be_td = break_window
			return build_conflict_feedback(
				conflict_type="shop_break",
				message=_(
					"Requested start time {0} falls within the shop lunch break ({1}–{2}). "
					"Please choose an available alternative slot."
				).format(str(scheduled_time)[:5], format_timedelta(bs_td), format_timedelta(be_td)),
				scheduled_date=scheduled_date,
				scheduled_time=scheduled_time,
				duration_minutes=duration_int,
				service_bay=effective_bay,
				technician=target_tech,
				repair_order=effective_ro,
				schedule_entry_name=clean_entry_name,
				required_skills=resolved_skills,
			)

	if tech_check and tech_check.get("conflicts"):
		conflict_names = ", ".join(c.get("name") for c in tech_check["conflicts"] if c.get("name"))
		return build_conflict_feedback(
			conflict_type="technician_conflict",
			message=_(
				"Technician '{0}' already has an overlapping allocation ({1}) during this work window. "
				"Confirm double-booking to proceed."
			).format(target_tech, conflict_names),
			scheduled_date=scheduled_date,
			scheduled_time=scheduled_time,
			duration_minutes=duration_int,
			service_bay=effective_bay,
			technician=target_tech,
			repair_order=effective_ro,
			schedule_entry_name=clean_entry_name,
			conflicting_entries=list(tech_check["conflicts"]),
			required_skills=resolved_skills,
			warnings=extra_warnings or None,
		)

	if effective_bay and scheduled_date and scheduled_time:
		bay_conflicts = _find_conflicting_bay_entries(
			service_bay=effective_bay,
			scheduled_date=scheduled_date,
			scheduled_time=scheduled_time,
			duration_minutes=duration_int,
			exclude_entry=clean_entry_name if is_update else None,
		)
		if bay_conflicts:
			c0 = bay_conflicts[0]
			return build_conflict_feedback(
				conflict_type="bay_conflict",
				message=_("Service Bay '{0}' is already occupied by {1} during {2} {3}.").format(
					effective_bay, c0["name"], scheduled_date, str(scheduled_time)[:5]
				),
				scheduled_date=scheduled_date,
				scheduled_time=scheduled_time,
				duration_minutes=duration_int,
				service_bay=effective_bay,
				technician=target_tech,
				repair_order=effective_ro,
				schedule_entry_name=clean_entry_name,
				conflicting_entries=bay_conflicts,
				required_skills=resolved_skills,
			)

	from ism.utils.provisional_vehicle import (
		build_provisional_vehicle_json,
		merge_provisional_vehicle_json,
	)

	effective_prov_json = (
		merge_provisional_vehicle_json(
			getattr(doc, "provisional_vehicle_json", None),
			{"info": provisional_vehicle_info},
		)
		if (is_update and provisional_vehicle_info is not None)
		else (
			getattr(doc, "provisional_vehicle_json", None)
			if is_update
			else build_provisional_vehicle_json(info=provisional_vehicle_info)
		)
	)
	target_vehicle_payload: dict[str, Any] = {
		"repair_order": effective_ro,
		"customer": doc.customer if is_update else None,
		"repair_vehicle": doc.repair_vehicle if is_update else None,
		"provisional_customer_name": (
			provisional_customer_name
			if provisional_customer_name is not None
			else (doc.provisional_customer_name if is_update else None)
		),
		"provisional_phone": getattr(doc, "provisional_phone", None) if is_update else None,
		"provisional_email": getattr(doc, "provisional_email", None) if is_update else None,
		"provisional_vehicle_json": effective_prov_json,
	}
	target_vehicle_identity = extract_vehicle_identity(target_vehicle_payload)

	if scheduled_date and scheduled_time and target_vehicle_identity.get("has_conflict_identity"):
		veh_conflicts = _find_conflicting_vehicle_entries(
			target_entry=target_vehicle_identity,
			scheduled_date=scheduled_date,
			scheduled_time=scheduled_time,
			duration_minutes=duration_int,
			exclude_entry=clean_entry_name if is_update else None,
		)
		if veh_conflicts:
			c0 = veh_conflicts[0]
			bay_info = f" ({c0['service_bay']})" if c0.get("service_bay") else ""
			if c0.get("conflict_match_kind") == "phone" and not target_vehicle_identity.get("repair_vehicle"):
				msg = _(
					"Phone number already has an overlapping appointment ({0}{1}) during {2} {3}."
				).format(c0["name"], bay_info, scheduled_date, str(scheduled_time)[:5])
			else:
				msg = _(
					"Vehicle is already booked in {0}{1} during {2} {3}."
				).format(c0["name"], bay_info, scheduled_date, str(scheduled_time)[:5])
			return build_conflict_feedback(
				conflict_type="vehicle_conflict",
				message=msg,
				scheduled_date=scheduled_date,
				scheduled_time=scheduled_time,
				duration_minutes=duration_int,
				service_bay=effective_bay,
				technician=target_tech,
				repair_order=effective_ro,
				schedule_entry_name=clean_entry_name,
				conflicting_entries=veh_conflicts,
				vehicle_identity=target_vehicle_identity,
				required_skills=resolved_skills,
			)

	items_summary = _format_services_summary(parsed_services, effective_ro)
	settings = get_shop_settings()
	enable_tech = cint(settings.get("enable_technician_capacity"))
	target_status = (doc.status if is_update else "Scheduled") or "Scheduled"
	should_auto_assign = (
		not is_manual_override
		and not preserve_locked_assignment
		and enable_tech == 1
		and target_status not in NON_BLOCKING_ENTRY_STATUSES
		and bool(scheduled_date)
		and bool(scheduled_time)
	)

	if preserve_locked_assignment:
		assignment_mode = getattr(doc, "assignment_mode", None) or "Manual Override"
		assignment_locked = 1
		assignment_reason = getattr(doc, "assignment_reason", None) or ""
	else:
		assignment_mode = "Manual Override" if is_manual_override else ("Auto" if should_auto_assign else "Unassigned")
		assignment_locked = 1 if is_manual_override else 0
		assignment_reason = "Manual override by staff" if is_manual_override else ""

	sp = f"ism_alloc_{frappe.generate_hash(length=8)}"
	frappe.db.savepoint(sp)
	try:
		active_techs: List[str] = []
		if should_auto_assign:
			active_techs = _acquire_canonical_allocation_locks(
				None if is_update else clean_entry_name,
				settings,
				lock_schedule_entry=not is_update,
			)
			if not (is_demo_mode() and not active_techs):
				selection = select_technician_for_slot(
					scheduled_date=scheduled_date,
					scheduled_time=scheduled_time,
					duration_minutes=duration_int,
					required_skills=resolved_skills,
					repair_order=effective_ro,
					entry_type=entry_type,
					waiter_preference=(getattr(doc, "waiter_preference", None) or "Drop-Off") if is_update else "Drop-Off",
					is_comeback=bool(cint(getattr(doc, "is_comeback", 0))) if is_update else False,
					exclude_entry=clean_entry_name if is_update else None,
					candidate_employee_ids=active_techs,
					settings=settings,
					use_current_read=True,
				)

				# Multi-service auto-split when no single technician holds all required skills
				if not is_update and auto_split_flag and selection.get("needs_split") and effective_ro:
					groups = plan_multi_service_split(
						effective_ro,
						selected_service_names=parsed_services or None,
					)
					if len(groups) > 1:
						holiday_fn = build_holiday_checker(
							settings.get("holiday_list"),
							add_days(getdate(scheduled_date), -30),
						)
						cur_date = scheduled_date
						cur_time = scheduled_time
						split_results: List[Dict[str, Any]] = []

						for g_idx, grp in enumerate(groups):
							grp_svcs = list(grp.get("service_names") or [])
							grp_reqs = list(grp.get("required_capabilities") or [])
							grp_dur = max(15, int(grp.get("estimated_minutes") or 60))
							grp_tags = _get_tags_for_ro_services(effective_ro, grp_svcs)
							grp_all_caps = sorted(set(grp_reqs) | set(grp_tags))

							avail_bays = get_available_bays(
								cur_date,
								cur_time,
								grp_dur,
								required_tags=grp_tags or None,
								use_current_read=True,
							)
							avail_bay_names = [b["bay_name"] for b in avail_bays]
							if g_idx == 0 and effective_bay and effective_bay in avail_bay_names:
								grp_bay = effective_bay
							elif avail_bay_names:
								grp_bay = avail_bay_names[0]
							else:
								grp_bay = effective_bay if g_idx == 0 else None

							grp_sel = select_technician_for_slot(
								scheduled_date=cur_date,
								scheduled_time=cur_time,
								duration_minutes=grp_dur,
								required_capabilities=grp_reqs,
								repair_order=effective_ro,
								entry_type=entry_type,
								candidate_employee_ids=active_techs,
								settings=settings,
								use_current_read=True,
							)
							grp_tech = grp_sel.get("assigned_technician")
							grp_mode = grp_sel.get("assignment_mode") or ("Auto" if grp_tech else "Unassigned")
							grp_reason = grp_sel.get("assignment_reason") or ""
							grp_caps_json = _serialize_required_capabilities(grp_all_caps)
							grp_summary = _format_services_summary(grp_svcs, effective_ro)

							split_doc = frappe.get_doc({
								"doctype": "Schedule Entry",
								"repair_order": effective_ro,
								"entry_type": entry_type,
								"scheduled_date": cur_date,
								"scheduled_time": cur_time,
								"estimated_duration": grp_dur,
								"service_bay": grp_bay,
								"assigned_technician": grp_tech,
								"assignment_mode": grp_mode,
								"assignment_locked": 0,
								"assignment_reason": grp_reason,
								"required_capabilities_json": grp_caps_json,
								"provisional_customer_name": provisional_customer_name or None,
								"provisional_vehicle_json": build_provisional_vehicle_json(info=provisional_vehicle_info),
								"notes": notes or None,
								"items_summary": grp_summary,
								"status": "Scheduled",
							})
							split_doc.insert()

							_sync_allocated_ro_services(
								repair_order=effective_ro,
								schedule_entry_name=split_doc.name,
								service_names=grp_svcs,
								assigned_technician=split_doc.assigned_technician,
							)

							entry_dict = _build_entry_result_dict(split_doc)
							entry_dict["service_names"] = grp_svcs
							entry_dict["required_capabilities"] = grp_all_caps
							split_results.append(entry_dict)

							span = _calculate_working_span(
								cur_date,
								cur_time,
								grp_dur,
								is_holiday_fn=holiday_fn,
							)
							cur_date, cur_time = _next_working_start_after_span(span, settings, holiday_fn)

						_release_savepoint_safe(sp)
						primary = dict(split_results[0])
						primary["split_entries"] = split_results
						return primary

				target_tech = selection.get("assigned_technician")
				assignment_mode = selection.get("assignment_mode") or ("Auto" if target_tech else "Unassigned")
				assignment_locked = 0
				assignment_reason = selection.get("assignment_reason") or ""
		elif target_tech and scheduled_date and scheduled_time and not allow_overlap:
			_acquire_canonical_allocation_locks(
				None if is_update else clean_entry_name,
				settings,
				force_lock_employee=target_tech,
				lock_schedule_entry=not is_update,
			)
			from ism.api.technician_availability import _check_technician_availability

			recheck = _check_technician_availability(
				employee=target_tech,
				date=scheduled_date,
				start_time=scheduled_time,
				duration_minutes=duration_int,
				exclude_entry=clean_entry_name if is_update else None,
				use_current_read=True,
			)
			if recheck.get("on_leave"):
				_rollback_savepoint_safe(sp)
				return build_conflict_feedback(
					conflict_type="technician_on_leave",
					message=_("Technician '{0}' is on approved leave during this work window.").format(target_tech),
					scheduled_date=scheduled_date,
					scheduled_time=scheduled_time,
					duration_minutes=duration_int,
					service_bay=effective_bay,
					technician=target_tech,
					repair_order=effective_ro,
					schedule_entry_name=clean_entry_name,
					required_skills=resolved_skills,
				)
			if recheck.get("off_shift") or recheck.get("reason") == "off_shift":
				off_shift_msg = _(
					"Assigned technician '{0}' is outside their configured weekly shift during this time window."
				).format(target_tech)
				if off_shift_msg not in extra_warnings:
					extra_warnings.append(off_shift_msg)
			if recheck.get("conflicts"):
				_rollback_savepoint_safe(sp)
				conflict_names = ", ".join(c.get("name") for c in recheck["conflicts"] if c.get("name"))
				return build_conflict_feedback(
					conflict_type="technician_conflict",
					message=_(
						"Technician '{0}' already has an overlapping allocation ({1}) during this work window. "
						"Confirm double-booking to proceed."
					).format(target_tech, conflict_names),
					scheduled_date=scheduled_date,
					scheduled_time=scheduled_time,
					duration_minutes=duration_int,
					service_bay=effective_bay,
					technician=target_tech,
					repair_order=effective_ro,
					schedule_entry_name=clean_entry_name,
					conflicting_entries=list(recheck["conflicts"]),
					required_skills=resolved_skills,
					warnings=extra_warnings or None,
				)

		if learn_caps_flag and resolved_all_caps:
			learn_bay = (
				(None if explicit_clear_bay else (resolved_bay if resolved_bay is not None else doc.service_bay))
				if is_update
				else effective_bay
			)
			learn_capabilities_for_assignment(
				service_bay=learn_bay,
				assigned_technician=target_tech,
				required_capabilities=resolved_all_caps,
			)

		if is_update:
			if repair_order:
				doc.repair_order = repair_order
			doc.entry_type = entry_type
			doc.scheduled_date = scheduled_date
			doc.scheduled_time = scheduled_time
			doc.estimated_duration = duration_int
			if explicit_clear_bay:
				doc.service_bay = None
			elif resolved_bay is not None:
				doc.service_bay = resolved_bay
			doc.assigned_technician = target_tech
			if hasattr(doc, "assignment_mode"):
				doc.assignment_mode = assignment_mode
			if hasattr(doc, "assignment_locked"):
				doc.assignment_locked = assignment_locked
			if hasattr(doc, "assignment_reason"):
				doc.assignment_reason = assignment_reason
			if hasattr(doc, "required_capabilities_json"):
				doc.required_capabilities_json = caps_json
			if notes is not None:
				doc.notes = notes or None
			if provisional_customer_name is not None:
				doc.provisional_customer_name = provisional_customer_name
			if provisional_vehicle_info is not None:
				doc.provisional_vehicle_json = merge_provisional_vehicle_json(
					getattr(doc, "provisional_vehicle_json", None),
					{"info": provisional_vehicle_info},
				)
			if items_summary:
				doc.items_summary = items_summary
			doc.save()
		else:
			doc_payload: dict[str, Any] = {
				"doctype": "Schedule Entry",
				"repair_order": effective_ro,
				"entry_type": entry_type,
				"scheduled_date": scheduled_date,
				"scheduled_time": scheduled_time,
				"estimated_duration": duration_int,
				"service_bay": effective_bay,
				"assigned_technician": target_tech,
				"assignment_mode": assignment_mode,
				"assignment_locked": assignment_locked,
				"assignment_reason": assignment_reason,
				"required_capabilities_json": caps_json,
				"provisional_customer_name": provisional_customer_name or None,
				"provisional_vehicle_json": build_provisional_vehicle_json(info=provisional_vehicle_info),
				"notes": notes or None,
				"items_summary": items_summary,
				"status": "Scheduled",
			}
			doc = frappe.get_doc(doc_payload)
			doc.insert()

		_sync_allocated_ro_services(
			repair_order=effective_ro,
			schedule_entry_name=doc.name,
			service_names=parsed_services,
			assigned_technician=doc.assigned_technician,
		)
	except frappe.ValidationError as exc:
		_rollback_savepoint_safe(sp)
		err_msg = str(exc)
		lowered_err = err_msg.lower()
		reason_code = getattr(exc, "reason_code", None)
		if reason_code == "vehicle_conflict" or any(
			tok in lowered_err for tok in ("occupied", "capacity", "exhausted", "overlap", "leave", "available", "already booked")
		):
			if reason_code == "vehicle_conflict" or "already booked" in lowered_err or "phone number" in lowered_err:
				c_type = "vehicle_conflict"
			elif "bay" in lowered_err:
				c_type = "bay_conflict"
			else:
				c_type = "technician_pool_exhausted"
			return build_conflict_feedback(
				conflict_type=c_type,
				message=err_msg,
				scheduled_date=scheduled_date,
				scheduled_time=scheduled_time,
				duration_minutes=duration_int,
				service_bay=effective_bay,
				technician=target_tech,
				repair_order=effective_ro,
				schedule_entry_name=clean_entry_name,
				vehicle_identity=target_vehicle_identity,
				required_skills=resolved_skills,
			)
		raise
	except Exception:
		_rollback_savepoint_safe(sp)
		raise
	else:
		_release_savepoint_safe(sp)

	return _build_entry_result_dict(doc, extra_warnings=extra_warnings)


@frappe.whitelist(methods=["POST"])
def create_repair_order_from_schedule_entry(
	schedule_entry: str,
	odometer_in: Optional[int] = None,
	vehicle_color: Optional[str] = None,
	license_plate: Optional[str] = None,
) -> Dict[str, Any]:
	"""Create a new Repair Order from a pre-intake Schedule Entry.

	Carries forward Schedule Entry notes into Repair Order customer_concern,
	enforces vehicle color and license plate on check-in, and links the records together.
	"""
	return _create_repair_order_from_schedule_entry(
		schedule_entry=schedule_entry,
		odometer_in=odometer_in,
		vehicle_color=vehicle_color,
		license_plate=license_plate,
	)
