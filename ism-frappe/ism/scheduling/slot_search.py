# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from datetime import date, datetime, timedelta
import math
from typing import Any, Dict, List, Optional, Tuple, Union

import frappe
from frappe import _
from frappe.utils import add_days, cint, getdate

from ism.scheduling.capacity import resolve_candidate_bays
from ism.scheduling.entry_queries import (
	VEHICLE_CONFLICT_FIELDS,
	entry_datetimes,
	extract_vehicle_identity,
	fetch_blocking_entries,
	fetch_leaves_by_employee,
	intervals_overlap,
	match_booking_conflict,
	peak_concurrent_overlaps,
	resolve_conflict_identities_batch,
	span_datetimes,
)
from ism.scheduling.shifts import (
	apply_leave_to_shift_window,
	get_technician_shift_window,
	is_interval_within_shift,
)
from ism.scheduling.skills import (
	is_technician_qualified,
	load_active_technician_profiles,
	parse_capabilities,
	split_capabilities_by_target,
)
from ism.scheduling.time_utils import (
	calculate_working_span,
	format_timedelta,
	get_shop_settings,
	normalize_date,
	to_timedelta,
)


class _SlotSearchContext:
	"""Single-batch scheduling snapshot for get_available_slots and find_next_available_slot."""

	def __init__(
		self,
		start_date: str | date | datetime,
		end_date: str | date | datetime,
		duration_minutes: int | float,
		*,
		required_tags: str | list[str] | None = None,
		service_bay: str | None = None,
		target_tech: str | None = None,
		exclude_entry: str | None = None,
		vehicle_identity: Any | None = None,
		required_skills: Any | None = None,
		required_capabilities: Any | None = None,
	) -> None:
		self.settings = get_shop_settings()
		self.op_start: timedelta = self.settings["operating_hours_start"]
		self.op_end: timedelta = self.settings["operating_hours_end"]
		self.bs_td: timedelta | None = self.settings["break_start"]
		self.be_td: timedelta | None = self.settings["break_end"]
		self.interval: int = int(self.settings["default_slot_interval"] or 30)
		self.enable_tech: Any = self.settings.get("enable_technician_capacity")
		self.holiday_list: str | None = self.settings.get("holiday_list")

		duration_val = float(duration_minutes or 0)
		if duration_val <= 0:
			duration_val = float(self.settings.get("default_diagnostic_duration") or 60)
		self.duration_val: float = duration_val

		self.start_dt = getdate(normalize_date(start_date) or start_date)
		self.end_dt = getdate(normalize_date(end_date) or end_date)
		self.service_bay = service_bay
		self.target_tech = target_tech
		self.exclude_entry = exclude_entry

		bay_from_caps, tech_from_caps = split_capabilities_by_target(required_capabilities)
		explicit_bay = parse_capabilities(required_tags)
		explicit_tech = parse_capabilities(required_skills)
		self.required_bay_capabilities: list[str] = sorted(set(bay_from_caps) | set(explicit_bay))
		self.required_capabilities: list[str] = sorted(set(tech_from_caps) | set(explicit_tech))
		self.required_skills: list[str] = list(self.required_capabilities)

		self.vehicle_identity = (
			extract_vehicle_identity(vehicle_identity) if vehicle_identity is not None else None
		)
		if self.vehicle_identity and not self.vehicle_identity.get("has_conflict_identity"):
			self.vehicle_identity = None

		self.valid_hours: bool = (
			self.op_start < self.op_end and self.interval > 0 and self.end_dt >= self.start_dt
		)
		self._has_holiday_doctype: bool = False
		self._holiday_min: str = str(self.start_dt)
		self._holiday_max: str = str(self.end_dt)
		self.holiday_dates: set[str] = set()
		self._extra_holidays: dict[str, bool] = {}

		self.candidate_bays: list[str] = []
		self._candidate_bay_set: set[str] = set()
		self.target_tech_valid: bool = True
		self.tech_ids: list[str] = []
		self._tech_id_set: set[str] = set()
		self.profiles: dict[str, dict[str, Any]] = {}
		self.leaves_by_emp: dict[str, list[dict[str, Any]]] = {}
		self.bay_intervals: dict[str, list[tuple[datetime, datetime, str]]] = {}
		self.tech_segments: dict[str, dict[str, list[tuple[timedelta, timedelta, str]]]] = {}
		self.unassigned_segments: dict[str, list[tuple[timedelta, timedelta, str]]] = {}
		self._base_shift_cache: dict[tuple[str, str], dict[str, Any] | None] = {}
		self._eff_shift_cache: dict[tuple[str, str], dict[str, Any] | None] = {}
		self.vehicle_intervals: list[tuple[datetime, datetime, str]] = []
		self.phone_intervals: list[tuple[datetime, datetime, str]] = []
		self._max_phone_concurrent: int = max(
			1, cint(self.settings.get("max_concurrent_bookings_per_phone") or 2)
		)

		if not self.valid_hours:
			return

		horizon_end_dt = add_days(self.end_dt, self._compute_horizon_buffer_days())
		self._holiday_max = str(horizon_end_dt)
		self._load_holidays(self._holiday_min, self._holiday_max)

		self.candidate_bays, _tags = resolve_candidate_bays(
			service_bay,
			set(self.required_bay_capabilities),
		)
		self._candidate_bay_set = set(self.candidate_bays)

		self._load_technicians(self.start_dt, horizon_end_dt)
		self._load_entries(self.start_dt, horizon_end_dt)

	def _compute_horizon_buffer_days(self) -> int:
		op_mins = int((self.op_end - self.op_start).total_seconds() // 60)
		if self.bs_td and self.be_td and self.be_td > self.bs_td:
			op_mins -= int((self.be_td - self.bs_td).total_seconds() // 60)
		daily_mins = max(60, op_mins)
		span_days_est = max(1, math.ceil(self.duration_val / daily_mins))
		return max(14, span_days_est * 3 + 7)

	def _load_holidays(self, start_str: str, end_str: str) -> None:
		if not self.holiday_list:
			return
		self._has_holiday_doctype = bool(frappe.db.exists("DocType", "Holiday"))
		if not self._has_holiday_doctype:
			return
		rows = frappe.get_all(
			"Holiday",
			filters=[
				["parent", "=", self.holiday_list],
				["holiday_date", ">=", start_str],
				["holiday_date", "<=", end_str],
			],
			pluck="holiday_date",
		)
		self.holiday_dates = {str(d) for d in rows if d}

	def is_holiday(self, target_date: Union[str, date, datetime]) -> bool:
		"""Check whether target_date is a configured shop holiday using preloaded snapshot."""
		if not self.holiday_list or not self._has_holiday_doctype:
			return False
		d_str = str(getdate(normalize_date(target_date) or target_date))
		if self._holiday_min <= d_str <= self._holiday_max:
			return d_str in self.holiday_dates
		if d_str not in self._extra_holidays:
			self._extra_holidays[d_str] = bool(
				frappe.db.exists("Holiday", {"parent": self.holiday_list, "holiday_date": d_str})
			)
		return self._extra_holidays[d_str]

	def _load_technicians(self, start_dt: date, horizon_end_dt: date) -> None:
		if self.target_tech:
			profiles = load_active_technician_profiles([self.target_tech])
			self.target_tech_valid = bool(self.target_tech in profiles)
			self.profiles = profiles
			self.tech_ids = [self.target_tech] if self.target_tech_valid else []
		elif self.enable_tech:
			self.profiles = load_active_technician_profiles()
			eligible_ids: list[str] = []
			for emp_id, profile in self.profiles.items():
				if self.required_capabilities and not is_technician_qualified(profile, self.required_capabilities):
					continue
				eligible_ids.append(emp_id)
			self.tech_ids = eligible_ids
		self._tech_id_set = set(self.tech_ids)
		if self.tech_ids:
			self.leaves_by_emp = fetch_leaves_by_employee(self.tech_ids, start_dt, horizon_end_dt)

	def _get_base_shift(self, emp_id: str, seg_date: str) -> Optional[Dict[str, Any]]:
		key = (emp_id, seg_date)
		if key not in self._base_shift_cache:
			self._base_shift_cache[key] = get_technician_shift_window(
				self.profiles.get(emp_id),
				seg_date,
				settings=self.settings,
			)
		return self._base_shift_cache[key]

	def _get_effective_shift(self, emp_id: str, seg_date: str) -> Optional[Dict[str, Any]]:
		key = (emp_id, seg_date)
		if key not in self._eff_shift_cache:
			base_shift = self._get_base_shift(emp_id, seg_date)
			self._eff_shift_cache[key] = apply_leave_to_shift_window(
				base_shift,
				self.leaves_by_emp.get(emp_id, ()),
				seg_date,
			)
		return self._eff_shift_cache[key]

	def _load_entries(self, start_dt: date, horizon_end_dt: date) -> None:
		if not self._candidate_bay_set and not self._tech_id_set and not self.vehicle_identity:
			return
		fields = VEHICLE_CONFLICT_FIELDS if self.vehicle_identity else None
		entries = fetch_blocking_entries(
			start_dt,
			horizon_end_dt,
			exclude_entry=self.exclude_entry,
			fields=fields,
		)
		match_kinds: List[Optional[str]] = [None] * len(entries)
		if self.vehicle_identity and entries:
			target_id, cand_ids = resolve_conflict_identities_batch(self.vehicle_identity, entries)
			match_kinds = [match_booking_conflict(target_id, cid) for cid in cand_ids]

		for idx, entry in enumerate(entries):
			entry_span_dt: Optional[Tuple[datetime, datetime]] = None
			bay = entry.get("service_bay")
			if bay and bay in self._candidate_bay_set:
				entry_span_dt = entry_datetimes(entry, is_holiday_fn=self.is_holiday)
				self.bay_intervals.setdefault(bay, []).append((entry_span_dt[0], entry_span_dt[1], entry["name"]))

			if match_kinds[idx]:
				if entry_span_dt is None:
					entry_span_dt = entry_datetimes(entry, is_holiday_fn=self.is_holiday)
				if match_kinds[idx] == "vehicle":
					self.vehicle_intervals.append((entry_span_dt[0], entry_span_dt[1], entry["name"]))
				else:
					self.phone_intervals.append((entry_span_dt[0], entry_span_dt[1], entry["name"]))

			tech = (entry.get("assigned_technician") or "").strip()
			if tech and tech in self._tech_id_set:
				ex_dur = entry.get("estimated_duration") or 0
				ex_span = calculate_working_span(
					entry.get("scheduled_date"),
					entry.get("scheduled_time"),
					ex_dur,
					is_holiday_fn=self.is_holiday,
				)
				by_date = self.tech_segments.setdefault(tech, {})
				for seg in ex_span["segments"]:
					by_date.setdefault(seg["date"], []).append((
						to_timedelta(seg["start_time"]),
						to_timedelta(seg["end_time"]),
						entry["name"],
					))
			elif not tech and self.enable_tech and not self.target_tech:
				ex_dur = entry.get("estimated_duration") or 0
				ex_span = calculate_working_span(
					entry.get("scheduled_date"),
					entry.get("scheduled_time"),
					ex_dur,
					is_holiday_fn=self.is_holiday,
				)
				for seg in ex_span["segments"]:
					self.unassigned_segments.setdefault(seg["date"], []).append((
						to_timedelta(seg["start_time"]),
						to_timedelta(seg["end_time"]),
						entry["name"],
					))

	def _eval_vehicle_availability(
		self,
		prop_start_dt: datetime,
		prop_end_dt: datetime,
	) -> Tuple[bool, Optional[str], Optional[str]]:
		for ex_s, ex_e, entry_name in self.vehicle_intervals:
			if intervals_overlap(prop_start_dt, prop_end_dt, ex_s, ex_e):
				return False, entry_name, "vehicle"
		if self.phone_intervals:
			overlapping_phone_spans: List[Tuple[datetime, datetime]] = []
			first_phone_entry: Optional[str] = None
			for ex_s, ex_e, entry_name in self.phone_intervals:
				if intervals_overlap(prop_start_dt, prop_end_dt, ex_s, ex_e):
					overlapping_phone_spans.append((ex_s, ex_e))
					if first_phone_entry is None:
						first_phone_entry = entry_name
			if (
				overlapping_phone_spans
				and peak_concurrent_overlaps(prop_start_dt, prop_end_dt, overlapping_phone_spans)
				> self._max_phone_concurrent
			):
				return False, first_phone_entry, "phone"
		return True, None, None

	def _eval_bay_capacity(
		self,
		prop_start_dt: datetime,
		prop_end_dt: datetime,
	) -> Tuple[int, bool, Optional[str], Optional[str]]:
		if self.service_bay:
			is_occupied = any(
				intervals_overlap(prop_start_dt, prop_end_dt, ex_s, ex_e)
				for ex_s, ex_e, _ in self.bay_intervals.get(self.service_bay, ())
			)
			if not is_occupied:
				return 1, True, None, self.service_bay
			return 0, False, _("Bay Busy"), self.service_bay

		avail_bays = [
			bay
			for bay in self.candidate_bays
			if not any(
				intervals_overlap(prop_start_dt, prop_end_dt, ex_s, ex_e)
				for ex_s, ex_e, _ in self.bay_intervals.get(bay, ())
			)
		]
		if not avail_bays:
			return 0, False, _("Bays Full"), None
		return len(avail_bays), True, None, avail_bays[0]

	def _eval_tech_capacity(
		self,
		span: Dict[str, Any],
		avail_bays_count: int,
	) -> Tuple[Optional[int], int, Optional[str], bool, Optional[str], Optional[str]]:
		tech_available = True
		tech_reason: Optional[str] = None
		conflict_entry: Optional[str] = None
		avail_techs_count: Optional[int] = None

		if self.target_tech:
			if not self.target_tech_valid:
				avail_techs_count = 0
				tech_available = False
				tech_reason = _("Tech Unavailable")
			elif self.required_skills and not is_technician_qualified(
				self.profiles.get(self.target_tech) or {},
				self.required_skills,
			):
				avail_techs_count = 0
				tech_available = False
				tech_reason = _("Unqualified")
			else:
				tech_by_date = self.tech_segments.get(self.target_tech, {})
				for seg in span["segments"]:
					seg_date = str(seg["date"])
					seg_start = to_timedelta(seg["start_time"])
					seg_end = to_timedelta(seg["end_time"])
					base_shift = self._get_base_shift(self.target_tech, seg_date)
					if not base_shift:
						avail_techs_count = 0
						tech_available = False
						tech_reason = _("Off Shift")
						break
					eff_shift = self._get_effective_shift(self.target_tech, seg_date)
					if not eff_shift:
						avail_techs_count = 0
						tech_available = False
						tech_reason = _("On Leave")
						break
					if not is_interval_within_shift(seg_start, seg_end, eff_shift):
						avail_techs_count = 0
						tech_available = False
						tech_reason = (
							_("On Leave")
							if is_interval_within_shift(seg_start, seg_end, base_shift)
							else _("Off Shift")
						)
						break
					for ex_s, ex_e, entry_name in tech_by_date.get(seg_date, ()):
						if intervals_overlap(seg_start, seg_end, ex_s, ex_e):
							conflict_entry = entry_name
							avail_techs_count = 0
							tech_available = False
							tech_reason = _("Tech Busy")
							break
					if not tech_available:
						break
				if tech_available:
					avail_techs_count = 1
		elif self.enable_tech:
			total_techs = len(self.tech_ids)
			if total_techs == 0:
				avail_techs_count = 0
				tech_available = False
				tech_reason = _("No Qualified Tech") if self.required_skills else _("Techs Full")
			else:
				min_available = total_techs
				for seg in span["segments"]:
					seg_date = str(seg["date"])
					seg_start = to_timedelta(seg["start_time"])
					seg_end = to_timedelta(seg["end_time"])
					qualified_free = 0
					for emp_id in self.tech_ids:
						eff_shift = self._get_effective_shift(emp_id, seg_date)
						if not is_interval_within_shift(seg_start, seg_end, eff_shift):
							continue
						emp_segs = self.tech_segments.get(emp_id, {}).get(seg_date, ())
						has_overlap = any(
							intervals_overlap(seg_start, seg_end, ex_s, ex_e)
							for ex_s, ex_e, _ in emp_segs
						)
						if has_overlap:
							continue
						qualified_free += 1
					unassigned_names = {
						entry_name
						for ex_s, ex_e, entry_name in self.unassigned_segments.get(seg_date, ())
						if intervals_overlap(seg_start, seg_end, ex_s, ex_e)
					}
					avail_in_seg = max(0, qualified_free - len(unassigned_names))
					if avail_in_seg < min_available:
						min_available = avail_in_seg
					if min_available == 0:
						break
				avail_techs_count = min_available
				if avail_techs_count == 0:
					tech_available = False
					tech_reason = _("Techs Full")

		if avail_techs_count is not None:
			eff_cap = min(avail_bays_count, avail_techs_count)
			if avail_techs_count < avail_bays_count:
				bottleneck: Optional[str] = "technician"
			elif avail_bays_count < avail_techs_count:
				bottleneck = "bay"
			else:
				bottleneck = "none"
		else:
			eff_cap = avail_bays_count
			bottleneck = None

		return avail_techs_count, eff_cap, bottleneck, tech_available, tech_reason, conflict_entry

	def slots_for_date(
		self,
		target_date: Union[str, date, datetime],
		*,
		include_all: bool = False,
		max_slots: Optional[int] = None,
	) -> List[Dict[str, Any]]:
		"""Build available (and optional unavailable) slot dicts for one date using preloaded data."""
		if not self.valid_hours:
			return []

		date_str = normalize_date(target_date) or str(target_date)
		slot_limit = cint(max_slots) if max_slots else 0
		step = timedelta(minutes=self.interval)
		curr_time = self.op_start
		slots: List[Dict[str, Any]] = []

		while curr_time < self.op_end:
			if self.bs_td and self.be_td and self.bs_td <= curr_time < self.be_td:
				if include_all:
					slots.append({
						"start_time": format_timedelta(curr_time),
						"available_bays": 0,
						"available_technicians": 0,
						"effective_capacity": 0,
						"bottleneck": "none",
						"is_available": False,
						"badge_label": _("Lunch"),
						"unavailable_reason": _("Shop closed for lunch break."),
						"bay_available": False,
						"technician_available": False,
						"is_multi_day": False,
						"spans_days": 1,
						"spans_lunch": True,
						"completion_date": date_str,
						"completion_time": format_timedelta(self.be_td),
					})
					if slot_limit and len(slots) >= slot_limit:
						break
				curr_time += step
				continue

			span = calculate_working_span(
				date_str,
				curr_time,
				self.duration_val,
				is_holiday_fn=self.is_holiday,
			)
			prop_start_dt, prop_end_dt = span_datetimes(span)
			avail_bays_count, bay_available, bay_reason, chosen_bay = self._eval_bay_capacity(
				prop_start_dt,
				prop_end_dt,
			)
			avail_techs_count, eff_cap, bottleneck, tech_available, tech_reason, conflict_entry = (
				self._eval_tech_capacity(span, avail_bays_count)
			)
			vehicle_available, veh_conflict_entry, veh_match_kind = self._eval_vehicle_availability(
				prop_start_dt,
				prop_end_dt,
			)

			is_slot_available = bool(
				eff_cap and eff_cap > 0 and bay_available and tech_available and vehicle_available
			)
			spans_days = span["spans_days"]
			is_multi = span["is_multi_day"]

			if is_slot_available:
				if is_multi:
					day_diff = spans_days - 1
					suffix = "Day" if day_diff == 1 else "Days"
					badge_label = f"+{day_diff} {suffix} ({eff_cap} open)"
				else:
					badge_label = f"{eff_cap} open"
				unavailable_reason = None
			elif not vehicle_available:
				conflict_entry = veh_conflict_entry or conflict_entry
				if veh_match_kind == "phone":
					badge_label = _("Phone Busy")
					unavailable_reason = _(
						"Phone number already has an overlapping appointment ({0}) during this time window."
					).format(veh_conflict_entry)
				else:
					badge_label = _("Vehicle Busy")
					unavailable_reason = _(
						"Vehicle is already booked in {0} during this time window."
					).format(veh_conflict_entry)
			elif not bay_available and not tech_available:
				badge_label = _("Bay & Tech Busy")
				unavailable_reason = _("Neither the selected bay nor the technician is available.")
			elif not tech_available:
				badge_label = tech_reason or _("Tech Busy")
				unavailable_reason = (
					_("Technician {0} is unavailable ({1}).").format(self.target_tech, badge_label)
					if self.target_tech
					else _("No technicians available in shop pool.")
				)
			elif not bay_available:
				badge_label = bay_reason or _("Bay Busy")
				unavailable_reason = (
					_("Service Bay {0} is occupied.").format(self.service_bay)
					if self.service_bay
					else _("No capable service bays available.")
				)
			else:
				badge_label = _("Full")
				unavailable_reason = _("Capacity full.")

			if include_all or is_slot_available:
				slots.append({
					"start_time": format_timedelta(curr_time),
					"available_bays": avail_bays_count,
					"available_technicians": avail_techs_count,
					"effective_capacity": eff_cap,
					"bottleneck": bottleneck,
					"is_available": is_slot_available,
					"badge_label": badge_label,
					"unavailable_reason": unavailable_reason,
					"conflict_entry": conflict_entry,
					"bay_available": bay_available,
					"technician_available": tech_available,
					"vehicle_available": vehicle_available,
					"is_multi_day": is_multi,
					"spans_days": spans_days,
					"spans_lunch": span.get("spans_lunch", False),
					"completion_date": str(span["completion_date"]),
					"completion_time": str(span["completion_time"]),
					"service_bay": chosen_bay,
				})
				if slot_limit and len(slots) >= slot_limit:
					break

			curr_time += step

		return slots


def search_day_slots(
	target_date: str | date | datetime,
	duration_minutes: int | float,
	*,
	required_tags: str | list[str] | None = None,
	service_bay: str | None = None,
	max_slots: int | None = None,
	technician: str | None = None,
	include_all: bool = False,
	exclude_entry: str | None = None,
	vehicle_identity: Any | None = None,
	required_skills: Any | None = None,
	required_capabilities: Any | None = None,
) -> list[dict[str, Any]]:
	"""Return slots for a single date using a single batched snapshot load."""
	ctx = _SlotSearchContext(
		start_date=target_date,
		end_date=target_date,
		duration_minutes=duration_minutes,
		required_tags=required_tags,
		service_bay=service_bay,
		target_tech=technician,
		exclude_entry=exclude_entry,
		vehicle_identity=vehicle_identity,
		required_skills=required_skills,
		required_capabilities=required_capabilities,
	)
	return ctx.slots_for_date(target_date, include_all=include_all, max_slots=max_slots)


def find_next_available_slot_batch(
	start_dt: date,
	max_days: int,
	duration_minutes: int | float,
	*,
	required_tags: str | list[str] | None = None,
	service_bay: str | None = None,
	technician: str | None = None,
	exclude_entry: str | None = None,
	vehicle_identity: Any | None = None,
	required_skills: Any | None = None,
	required_capabilities: Any | None = None,
) -> dict[str, Any] | None:
	"""Find the earliest non-holiday date after start_dt (up to max_days) with open slots."""
	if max_days <= 0:
		return None

	window_start = add_days(start_dt, 1)
	window_end = add_days(start_dt, max_days)
	ctx = _SlotSearchContext(
		start_date=window_start,
		end_date=window_end,
		duration_minutes=duration_minutes,
		required_tags=required_tags,
		service_bay=service_bay,
		target_tech=technician,
		exclude_entry=exclude_entry,
		vehicle_identity=vehicle_identity,
		required_skills=required_skills,
		required_capabilities=required_capabilities,
	)
	if not ctx.valid_hours:
		return None

	for offset in range(1, max_days + 1):
		target_dt = add_days(start_dt, offset)
		if ctx.is_holiday(target_dt):
			continue
		slots = ctx.slots_for_date(target_dt, include_all=False)
		if slots:
			return {
				"date": str(target_dt),
				"first_slot": slots[0],
				"slots_count": len(slots),
			}
	return None
