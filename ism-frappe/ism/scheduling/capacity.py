# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta
from typing import Any

import frappe
from frappe.query_builder.functions import Coalesce
from frappe.utils import add_days, cint, getdate

from ism.scheduling.shifts import (
	apply_leave_to_shift_window,
	get_technician_shift_window,
	is_interval_within_shift,
)
from ism.scheduling.skills import (
	get_required_capabilities_for_packages,
	get_required_capabilities_for_repair_order,
	is_technician_qualified,
	load_active_technician_profiles,
	load_bay_capabilities_map,
	load_package_capabilities_map,
	parse_capabilities,
	split_capabilities_by_target,
)
from ism.scheduling.time_utils import (
	calculate_working_span,
	effective_end_time,
	format_timedelta,
	get_shop_settings,
	to_timedelta,
)

# Entries in these states release both bay and technician capacity.
NON_BLOCKING_ENTRY_STATUSES: tuple[str, ...] = ("Cancelled", "Completed", "No Show")

# Entries in these states never represent worked technician hours on the shop floor.
INACTIVE_WORK_STATUSES: tuple[str, ...] = ("Cancelled", "No Show")


def parse_required_tags(required_tags: str | Sequence[str] | None) -> list[str]:
	"""Parse required bay capabilities/tags from JSON string, CSV string, or iterable."""
	return parse_capabilities(required_tags)


def format_required_tags(tags: str | Iterable[str] | None) -> str:
	"""Format required capabilities/tags as a sorted, deduplicated comma-separated string."""
	return ", ".join(parse_capabilities(tags))


def load_bay_tags_map(bay_names: Sequence[str]) -> dict[str, list[str]]:
	"""Fetch Service Bay capabilities_json grouped by Service Bay in a single query."""
	return load_bay_capabilities_map(bay_names)


def load_package_tags_map(package_names: Sequence[str]) -> dict[str, list[str]]:
	"""Fetch bay-applicable required capabilities grouped by Service Package in a single query."""
	pkg_caps = load_package_capabilities_map(package_names)
	out: dict[str, list[str]] = {}
	for pkg, caps in pkg_caps.items():
		bay_caps, _tech_caps = split_capabilities_by_target(caps)
		out[pkg] = bay_caps
	return out


def get_required_tags_for_packages(package_names: Sequence[str]) -> list[str]:
	"""Return sorted deduplicated union of bay-applicable capabilities across Service Packages."""
	all_caps = get_required_capabilities_for_packages(package_names)
	bay_caps, _tech_caps = split_capabilities_by_target(all_caps)
	return bay_caps


def get_required_tags_for_repair_order(repair_order: Any) -> list[str]:
	"""Derive sorted deduplicated bay-applicable required capabilities for a Repair Order or RO name."""
	all_caps = get_required_capabilities_for_repair_order(repair_order)
	bay_caps, _tech_caps = split_capabilities_by_target(all_caps)
	return bay_caps


def resolve_candidate_bays(
	service_bay: str | None,
	required_tags_set: set[str],
) -> tuple[list[str], dict[str, list[str]]]:
	"""Return matching bay IDs and their capabilities without N+1 queries."""
	if service_bay:
		return [service_bay], load_bay_capabilities_map([service_bay])

	active_bays = frappe.get_all(
		"Service Bay",
		filters={"is_active": 1},
		pluck="name",
		order_by="name asc",
	)
	if not active_bays:
		return [], {}

	caps_by_bay = load_bay_capabilities_map(list(active_bays))
	# Prefer dedicated single-purpose bays over multi-capability bays to preserve scarce capacity.
	matching = sorted(
		(b for b in active_bays if required_tags_set.issubset(set(caps_by_bay.get(b, [])))),
		key=lambda b: (len(caps_by_bay.get(b, [])), b),
	)
	return matching, {b: caps_by_bay.get(b, []) for b in matching}


class ShopCapacityWindow:
	"""Batch-loaded scheduling snapshot over a date range for fast multi-day slot search."""

	def __init__(
		self,
		start_date: str | date | datetime,
		end_date: str | date | datetime,
		required_tags: str | list[str] | None = None,
		service_bay: str | None = None,
		skip_holidays: bool = False,
		exclude_entry: str | None = None,
		vehicle_identity: Any | None = None,
		required_skills: Any | None = None,
		required_capabilities: Any | None = None,
	) -> None:
		self.settings = get_shop_settings()
		self.start_dt = getdate(start_date)
		self.end_dt = getdate(end_date)
		self.op_start: timedelta = self.settings["operating_hours_start"]
		self.op_end: timedelta = self.settings["operating_hours_end"]
		self.bs_td: timedelta | None = self.settings["break_start"]
		self.be_td: timedelta | None = self.settings["break_end"]
		self.interval: int = int(self.settings["default_slot_interval"] or 30)
		self.enable_tech: int = cint(self.settings.get("enable_technician_capacity"))
		self.skip_holidays: bool = bool(skip_holidays)
		self.exclude_entry: str | None = exclude_entry
		self.vehicle_identity: Any | None = vehicle_identity

		bay_from_caps, tech_from_caps = split_capabilities_by_target(required_capabilities)
		explicit_bay = parse_capabilities(required_tags)
		explicit_tech = parse_capabilities(required_skills)
		self.required_bay_capabilities: list[str] = sorted(set(bay_from_caps) | set(explicit_bay))
		self.required_capabilities: list[str] = sorted(set(tech_from_caps) | set(explicit_tech))
		self.required_skills: list[str] = list(self.required_capabilities)

		self.candidate_bays: list[str] = []
		self.bay_tags: dict[str, list[str]] = {}
		self.active_techs: list[dict[str, Any]] = []
		self.tech_names: dict[str, str] = {}
		self._profiles: dict[str, dict[str, Any]] = {}
		self._eligible_tech_ids: list[str] = []
		self.holidays: dict[str, str] = {}
		self._leaves_by_emp: dict[str, list[dict[str, Any]]] = {}
		self._entries_by_date: dict[str, list[tuple[timedelta, timedelta, str | None, str | None]]] = {}
		self._vehicle_busy_by_date: dict[str, list[tuple[timedelta, timedelta]]] = {}
		self._phone_busy_by_date: dict[str, list[tuple[timedelta, timedelta]]] = {}
		self._max_phone_concurrent: int = max(
			1, cint(self.settings.get("max_concurrent_bookings_per_phone") or 2)
		)

		if self.op_start >= self.op_end or self.interval <= 0 or self.end_dt < self.start_dt:
			return

		self.candidate_bays, self.bay_tags = resolve_candidate_bays(
			service_bay,
			set(self.required_bay_capabilities),
		)
		if not self.candidate_bays:
			return

		start_str = str(self.start_dt)
		end_str = str(self.end_dt)

		if self.skip_holidays:
			self.holidays = self._load_holidays(start_str, end_str)

		if self.enable_tech:
			self._profiles = load_active_technician_profiles()
			if not self._profiles:
				return
			self.active_techs = [
				{"name": emp_id, "employee_name": prof["employee_name"]}
				for emp_id, prof in self._profiles.items()
			]
			self.tech_names = {emp_id: prof["employee_name"] for emp_id, prof in self._profiles.items()}
			emp_ids = list(self._profiles.keys())
			self._eligible_tech_ids = self._filter_eligible_tech_ids(emp_ids)
			if not self._eligible_tech_ids:
				return
			self._leaves_by_emp = self._load_leaves(start_str, end_str)

		self._entries_by_date = self._load_blocking_entries(start_str, end_str)

	def _load_holidays(self, start_str: str, end_str: str) -> dict[str, str]:
		holiday_list = self.settings.get("holiday_list")
		if not holiday_list or not frappe.db.exists("DocType", "Holiday"):
			return {}
		rows = frappe.get_all(
			"Holiday",
			filters=[
				["parent", "=", holiday_list],
				["holiday_date", ">=", start_str],
				["holiday_date", "<=", end_str],
			],
			fields=["holiday_date", "description"],
		)
		return {str(r["holiday_date"]): (r.get("description") or "Holiday") for r in rows if r.get("holiday_date")}

	def _filter_eligible_tech_ids(self, emp_ids: list[str]) -> list[str]:
		eligible: list[str] = []
		for emp_id in emp_ids:
			if self.required_capabilities:
				profile = self._profiles.get(emp_id)
				if not profile or not is_technician_qualified(profile, self.required_capabilities):
					continue
			eligible.append(emp_id)
		return eligible

	def _load_leaves(self, start_str: str, end_str: str) -> dict[str, list[dict[str, Any]]]:
		if not self._eligible_tech_ids:
			return {}
		from ism.scheduling.entry_queries import fetch_leaves_by_employee

		return fetch_leaves_by_employee(self._eligible_tech_ids, start_str, end_str)

	def _load_blocking_entries(
		self,
		start_str: str,
		end_str: str,
	) -> dict[str, list[tuple[timedelta, timedelta, str | None, str | None]]]:
		se = frappe.qb.DocType("Schedule Entry")
		select_cols = [
			se.scheduled_date,
			se.scheduled_time,
			se.completion_date,
			se.completion_time,
			se.estimated_duration,
			se.service_bay,
			se.assigned_technician,
		]
		track_vehicle = False
		target_preview = None
		if self.vehicle_identity is not None:
			from ism.scheduling.entry_queries import (
				extract_vehicle_identity,
				match_booking_conflict,
				resolve_conflict_identities_batch,
			)

			target_preview = extract_vehicle_identity(self.vehicle_identity)
			if target_preview.get("has_conflict_identity"):
				track_vehicle = True
				select_cols.extend([
					se.name,
					se.repair_order,
					se.customer,
					se.repair_vehicle,
					se.provisional_customer_name,
					se.provisional_phone,
					se.provisional_email,
					se.provisional_vehicle_info,
					se.provisional_vehicle_model,
					se.provisional_vehicle_year,
					se.provisional_vehicle_color,
					se.provisional_license_plate,
					se.provisional_vin_or_plate,
				])

		query = (
			frappe.qb.from_(se)
			.select(*select_cols)
			.where(se.scheduled_date <= end_str)
			.where(Coalesce(se.completion_date, se.scheduled_date) >= start_str)
			.where(se.status.notin(list(NON_BLOCKING_ENTRY_STATUSES)))
		)
		if self.exclude_entry:
			query = query.where(se.name != self.exclude_entry)
		entries = query.run(as_dict=True)

		match_kinds: list[str | None] = [None] * len(entries)
		if track_vehicle and entries:
			target_id, cand_ids = resolve_conflict_identities_batch(target_preview, entries)
			match_kinds = [match_booking_conflict(target_id, cid) for cid in cand_ids]

		by_date: dict[str, list[tuple[timedelta, timedelta, str | None, str | None]]] = {}
		vehicle_busy: dict[str, list[tuple[timedelta, timedelta]]] = {}
		phone_busy: dict[str, list[tuple[timedelta, timedelta]]] = {}
		for idx, entry in enumerate(entries):
			if not entry.get("scheduled_date"):
				continue
			s_dt = getdate(entry["scheduled_date"])
			ex_start = to_timedelta(entry.get("scheduled_time"))
			ex_duration = entry.get("estimated_duration") or 0
			comp_date_raw = entry.get("completion_date")
			comp_time_raw = entry.get("completion_time")

			if comp_date_raw and comp_time_raw is not None and str(comp_time_raw).strip() != "":
				c_dt = getdate(comp_date_raw)
				c_td = to_timedelta(comp_time_raw)
				if c_dt == s_dt and c_td <= ex_start:
					c_td = effective_end_time(ex_start, ex_duration, self.bs_td, self.be_td)
			else:
				eff_end = effective_end_time(ex_start, ex_duration, self.bs_td, self.be_td)
				if self.op_start >= self.op_end or eff_end <= self.op_end:
					c_dt = s_dt
					c_td = eff_end
				else:
					span = calculate_working_span(
						s_dt,
						ex_start,
						ex_duration,
						is_holiday_fn=self.is_holiday if self.skip_holidays else None,
					)
					c_dt = getdate(span["completion_date"])
					c_td = to_timedelta(span["completion_time"])

			bay = entry.get("service_bay")
			tech = entry.get("assigned_technician")
			conflict_kind = match_kinds[idx]
			curr_dt = max(s_dt, self.start_dt)
			last_dt = min(c_dt, self.end_dt)
			while curr_dt <= last_dt:
				dt_key = str(curr_dt)
				if not (self.skip_holidays and dt_key in self.holidays):
					day_start = ex_start if curr_dt == s_dt else self.op_start
					day_end = c_td if curr_dt == c_dt else self.op_end
					if day_end > day_start:
						by_date.setdefault(dt_key, []).append((day_start, day_end, bay, tech))
						if conflict_kind == "vehicle":
							vehicle_busy.setdefault(dt_key, []).append((day_start, day_end))
						elif conflict_kind == "phone":
							phone_busy.setdefault(dt_key, []).append((day_start, day_end))
				curr_dt = add_days(curr_dt, 1)
		self._vehicle_busy_by_date = vehicle_busy
		self._phone_busy_by_date = phone_busy
		return by_date

	def is_holiday(self, target_date: str | date | datetime) -> bool:
		return str(getdate(target_date)) in self.holidays

	def _effective_shifts_for_date(self, target_str: str) -> dict[str, dict[str, Any]] | None:
		"""Return {emp_id: effective_shift_window} for active, capability-qualified techs working on target_str."""
		if not self.enable_tech:
			return None
		shifts_by_tech: dict[str, dict[str, Any]] = {}
		for emp_id in self._eligible_tech_ids:
			profile = self._profiles.get(emp_id)
			base_shift = get_technician_shift_window(profile, target_str, settings=self.settings)
			if not base_shift:
				continue
			eff_shift = apply_leave_to_shift_window(
				base_shift,
				self._leaves_by_emp.get(emp_id, ()),
				target_str,
			)
			if eff_shift:
				shifts_by_tech[emp_id] = eff_shift
		return shifts_by_tech

	def _on_duty_tech_ids(self, target_str: str) -> list[str] | None:
		eff_shifts = self._effective_shifts_for_date(target_str)
		if eff_shifts is None:
			return None
		return list(eff_shifts.keys())

	def slots_for_date(
		self,
		target_date: str | date | datetime,
		duration_minutes: int | float,
		max_slots: int | None = None,
		min_start_time: str | timedelta | None = None,
	) -> list[dict[str, Any]]:
		"""Compute available slots for a single date from preloaded capacity data."""
		if self.op_start >= self.op_end or self.interval <= 0 or not self.candidate_bays:
			return []

		target_str = str(getdate(target_date))
		if self.skip_holidays and target_str in self.holidays:
			return []

		eff_shifts = self._effective_shifts_for_date(target_str)
		if eff_shifts is not None and not eff_shifts:
			return []

		duration_val = float(duration_minutes or 0)
		if duration_val <= 0:
			duration_val = float(self.settings.get("default_diagnostic_duration") or 60)

		min_td = to_timedelta(min_start_time) if min_start_time is not None else None
		day_intervals = self._entries_by_date.get(target_str, ())
		vehicle_busy = self._vehicle_busy_by_date.get(target_str, ())
		phone_busy = self._phone_busy_by_date.get(target_str, ())
		peak_fn = None
		if phone_busy:
			from ism.scheduling.entry_queries import peak_concurrent_overlaps as peak_fn
		slot_limit = cint(max_slots) if max_slots else 0
		step = timedelta(minutes=self.interval)
		curr_time = self.op_start
		slots: list[dict[str, Any]] = []

		while curr_time < self.op_end:
			if min_td is not None and curr_time < min_td:
				curr_time += step
				continue
			if self.bs_td and self.be_td and self.bs_td <= curr_time < self.be_td:
				curr_time += step
				continue

			eff_end = effective_end_time(curr_time, duration_val, self.bs_td, self.be_td)
			if eff_end > self.op_end:
				curr_time += step
				continue

			if vehicle_busy and any(
				max(curr_time, v_start) < min(eff_end, v_end) for v_start, v_end in vehicle_busy
			):
				curr_time += step
				continue

			if phone_busy and peak_fn is not None and peak_fn(curr_time, eff_end, phone_busy) > self._max_phone_concurrent:
				curr_time += step
				continue

			occupied_bays: set[str] = set()
			occupied_techs: set[str] = set()
			unassigned_overlaps = 0
			for ex_start, ex_end, ex_bay, ex_tech in day_intervals:
				if max(curr_time, ex_start) < min(eff_end, ex_end):
					if ex_bay:
						occupied_bays.add(ex_bay)
					if ex_tech and str(ex_tech).strip():
						occupied_techs.add(ex_tech)
					else:
						unassigned_overlaps += 1

			avail_bay_ids = [b for b in self.candidate_bays if b not in occupied_bays]
			avail_bays_count = len(avail_bay_ids)

			avail_tech_ids: list[str] | None = None
			if eff_shifts is not None:
				qualified_free_techs = [
					emp_id
					for emp_id, shift in eff_shifts.items()
					if emp_id not in occupied_techs and is_interval_within_shift(curr_time, eff_end, shift)
				]
				avail_techs_count: int | None = max(0, len(qualified_free_techs) - unassigned_overlaps)
				avail_tech_ids = qualified_free_techs if avail_techs_count > 0 else []
				eff_cap = min(avail_bays_count, avail_techs_count)
				if avail_techs_count < avail_bays_count:
					bottleneck: str | None = "technician"
				elif avail_bays_count < avail_techs_count:
					bottleneck = "bay"
				else:
					bottleneck = "none"
			else:
				avail_techs_count = None
				eff_cap = avail_bays_count
				bottleneck = None

			if eff_cap > 0:
				slot_info: dict[str, Any] = {
					"start_time": format_timedelta(curr_time),
					"available_bays": avail_bays_count,
					"available_bay_ids": avail_bay_ids,
					"available_technicians": avail_techs_count,
					"effective_capacity": eff_cap,
					"bottleneck": bottleneck,
				}
				if avail_tech_ids is not None:
					slot_info["available_technician_ids"] = avail_tech_ids
				slots.append(slot_info)
				if slot_limit and len(slots) >= slot_limit:
					break

			curr_time += step

		return slots

	def iter_dates(self) -> Iterable[date]:
		curr = self.start_dt
		while curr <= self.end_dt:
			yield curr
			curr = add_days(curr, 1)
