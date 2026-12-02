# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Unified binary Shop Capability resolution, Employee technician loading, and capability learning."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint

from ism.scheduling.entry_types import get_entry_type_default_capabilities
from ism.scheduling.shifts import DAY_NAMES
from ism.scheduling.time_utils import normalize_time

_VALID_RESOURCE_TYPES: frozenset[str] = frozenset({"bay", "technician"})


def _extract_attr(obj: Any, fieldname: str) -> Any:
	if isinstance(obj, Mapping):
		return obj.get(fieldname)
	return getattr(obj, fieldname, None)


def parse_capabilities(raw: Any) -> list[str]:
	"""Normalize any capability input (JSON string, CSV string, list/set, or legacy pairs/dicts) into sorted unique names."""
	if raw is None or raw == "":
		return []

	if isinstance(raw, str):
		text = raw.strip()
		if not text:
			return []
		if text[0] in ("[", "{"):
			try:
				parsed = json.loads(text)
			except (TypeError, ValueError):
				return []
			return parse_capabilities(parsed)
		return sorted({part.strip() for part in text.split(",") if part.strip()})

	found: set[str] = set()

	def _add(val: Any) -> None:
		name = str(val or "").strip()
		if name:
			found.add(name)

	if isinstance(raw, Mapping):
		for key in ("capability", "capability_name", "skill", "required_skill", "skill_name", "equipment_tag", "name"):
			if raw.get(key):
				_add(raw.get(key))
				return sorted(found)
		for k, v in raw.items():
			if isinstance(v, bool):
				if v:
					_add(k)
			elif isinstance(v, (int, float)):
				if v > 0:
					_add(k)
			elif v:
				_add(k)
		return sorted(found)

	if isinstance(raw, (list, tuple, set)):
		for item in raw:
			if item is None:
				continue
			if isinstance(item, str):
				_add(item)
			elif isinstance(item, (list, tuple)):
				if item:
					_add(item[0])
			elif isinstance(item, Mapping):
				val = (
					item.get("capability")
					or item.get("capability_name")
					or item.get("skill")
					or item.get("required_skill")
					or item.get("skill_name")
					or item.get("equipment_tag")
					or item.get("name")
				)
				if val:
					_add(val)
			else:
				val = (
					getattr(item, "capability", None)
					or getattr(item, "capability_name", None)
					or getattr(item, "skill", None)
					or getattr(item, "equipment_tag", None)
				)
				if val:
					_add(val)
		return sorted(found)

	_add(raw)
	return sorted(found)


# Clean aliases for readability across scheduling/API callers.
normalize_capabilities = parse_capabilities
normalize_skill_requirements = parse_capabilities


def format_capabilities_json(capabilities: Any) -> str:
	"""Serialize capabilities into a canonical sorted deduplicated JSON list string."""
	return json.dumps(parse_capabilities(capabilities))


def _fmt_time_or_none(val: Any) -> str | None:
	if val is None or str(val).strip() == "":
		return None
	return normalize_time(val)


def parse_weekly_schedule(raw: Any) -> dict[str, dict[str, Any]]:
	"""Parse Employee.weekly_schedule_json into canonical {weekday: {is_working, start_time, end_time, break_start, break_end}}."""
	if not raw:
		return {}
	parsed = raw
	if isinstance(raw, str):
		text = raw.strip()
		if not text:
			return {}
		try:
			parsed = json.loads(text)
		except (TypeError, ValueError):
			return {}

	by_day: dict[str, Mapping[str, Any]] = {}
	if isinstance(parsed, Mapping):
		for day, row in parsed.items():
			if isinstance(row, Mapping):
				by_day[str(day).strip()] = row
	elif isinstance(parsed, (list, tuple)):
		for row in parsed:
			if isinstance(row, Mapping):
				day = str(row.get("day_of_week") or row.get("day") or "").strip()
				if day:
					by_day[day] = row

	out: dict[str, dict[str, Any]] = {}
	for day in DAY_NAMES:
		row = by_day.get(day)
		if not row:
			continue
		raw_working = row.get("is_working") if "is_working" in row else row.get("is_working_day", 1)
		is_working = bool(cint(raw_working))
		raw_start = row.get("start_time") if row.get("start_time") not in (None, "") else row.get("shift_start")
		raw_end = row.get("end_time") if row.get("end_time") not in (None, "") else row.get("shift_end")
		out[day] = {
			"is_working": is_working,
			"start_time": _fmt_time_or_none(raw_start) if is_working else None,
			"end_time": _fmt_time_or_none(raw_end) if is_working else None,
			"break_start": _fmt_time_or_none(row.get("break_start")) if is_working else None,
			"break_end": _fmt_time_or_none(row.get("break_end")) if is_working else None,
		}
	return out


def get_capability_applies_to_map(capabilities: Sequence[str] | None = None) -> dict[str, str]:
	"""Return {capability_name: applies_to} from Shop Capability ('Both', 'Bay', or 'Technician')."""
	if not frappe.db.exists("DocType", "Shop Capability"):
		return {}
	filters: dict[str, Any] = {}
	if capabilities is not None:
		clean = list(dict.fromkeys(str(c).strip() for c in capabilities if str(c or "").strip()))
		if not clean:
			return {}
		filters["name"] = ["in", clean]
	rows = frappe.get_all(
		"Shop Capability",
		filters=filters,
		fields=["name", "applies_to"],
		ignore_permissions=True,
		limit_page_length=0,
	)
	return {str(r["name"]): str(r.get("applies_to") or "Both").strip() or "Both" for r in rows if r.get("name")}


def split_capabilities_by_target(capabilities: Any) -> tuple[list[str], list[str]]:
	"""Split unified required capabilities into (bay_capabilities, technician_capabilities) using Shop Capability.applies_to."""
	caps = parse_capabilities(capabilities)
	if not caps:
		return ([], [])
	applies_map = get_capability_applies_to_map(caps)
	bay_caps: list[str] = []
	tech_caps: list[str] = []
	for cap in caps:
		target = applies_map.get(cap, "Both")
		if target in ("Bay", "Both"):
			bay_caps.append(cap)
		if target in ("Technician", "Both"):
			tech_caps.append(cap)
	return (bay_caps, tech_caps)


def load_bay_capabilities_map(bay_names: Sequence[str]) -> dict[str, list[str]]:
	"""Fetch Service Bay capabilities_json grouped by Service Bay in a single query."""
	clean_names = list(dict.fromkeys(str(b).strip() for b in (bay_names or ()) if str(b or "").strip()))
	if not clean_names or not frappe.db.exists("DocType", "Service Bay"):
		return {name: [] for name in clean_names}
	rows = frappe.get_all(
		"Service Bay",
		filters={"name": ["in", clean_names]},
		fields=["name", "capabilities_json"],
		ignore_permissions=True,
	)
	by_bay: dict[str, list[str]] = {name: [] for name in clean_names}
	for row in rows:
		name = str(row.get("name") or "")
		if name:
			by_bay[name] = parse_capabilities(row.get("capabilities_json"))
	return by_bay


def load_package_capabilities_map(package_names: Sequence[str]) -> dict[str, list[str]]:
	"""Batch-load required capabilities for the given Service Package names."""
	unique = list(dict.fromkeys(str(p).strip() for p in (package_names or ()) if str(p or "").strip()))
	result: dict[str, list[str]] = {pkg: [] for pkg in unique}
	if not unique or not frappe.db.exists("DocType", "Service Package"):
		return result
	if not frappe.db.has_column("Service Package", "required_capabilities_json"):
		return result

	rows = frappe.get_all(
		"Service Package",
		filters={"name": ["in", unique]},
		fields=["name", "required_capabilities_json"],
		ignore_permissions=True,
	)
	for row in rows:
		name = str(row.get("name") or "")
		if name:
			result[name] = parse_capabilities(row.get("required_capabilities_json"))
	return result


def load_package_skills_map(package_names: Sequence[str]) -> dict[str, list[str]]:
	"""Batch-load technician-applicable required capabilities for the given Service Package names."""
	pkg_caps = load_package_capabilities_map(package_names)
	all_caps = sorted({cap for caps in pkg_caps.values() for cap in caps})
	applies_map = get_capability_applies_to_map(all_caps) if all_caps else {}
	return {
		pkg: [c for c in caps if applies_map.get(c, "Both") in ("Technician", "Both")]
		for pkg, caps in pkg_caps.items()
	}


def get_required_capabilities_for_packages(package_names: Sequence[str]) -> list[str]:
	"""Return sorted deduplicated union of all required capabilities across Service Packages."""
	pkg_map = load_package_capabilities_map(package_names)
	union_caps: set[str] = set()
	for caps in pkg_map.values():
		union_caps.update(caps)
	return sorted(union_caps)


def get_required_skills_for_packages(package_names: Sequence[str]) -> list[str]:
	"""Return sorted deduplicated technician-applicable capabilities across Service Packages."""
	all_caps = get_required_capabilities_for_packages(package_names)
	_bay_caps, tech_caps = split_capabilities_by_target(all_caps)
	return tech_caps


def _extract_ro_service_rows(
	repair_order: Any,
	selected_service_names: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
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
		fields = ["name", "service_package", "status"]
		if frappe.db.has_column("Repair Order Service", "required_capabilities_json"):
			fields.append("required_capabilities_json")
		rows = frappe.get_all(
			"Repair Order Service",
			filters={"parent": ro_name, "parenttype": "Repair Order"},
			fields=fields,
			ignore_permissions=True,
		)
	else:
		raw_services = _extract_attr(repair_order, "services") or []
		rows = [
			{
				"name": _extract_attr(r, "name"),
				"service_package": _extract_attr(r, "service_package"),
				"status": _extract_attr(r, "status"),
				"required_capabilities_json": _extract_attr(r, "required_capabilities_json"),
			}
			for r in raw_services
		]

	filtered: list[dict[str, Any]] = []
	for row in rows:
		if (row.get("status") or "").strip() == "Declined":
			continue
		if selected_set is not None and row.get("name") not in selected_set:
			continue
		filtered.append(row)
	return filtered


def get_required_capabilities_for_repair_order(
	repair_order: Any,
	selected_service_names: Sequence[str] | None = None,
) -> list[str]:
	"""Resolve unified required capabilities union for a Repair Order (or selected service rows)."""
	if not repair_order:
		return []

	collected: set[str] = set()
	if selected_service_names is None:
		if isinstance(repair_order, str):
			if frappe.db.exists("Repair Order", repair_order) and frappe.db.has_column(
				"Repair Order", "required_capabilities_json"
			):
				raw_ro_caps = frappe.db.get_value("Repair Order", repair_order, "required_capabilities_json")
				collected.update(parse_capabilities(raw_ro_caps))
		else:
			collected.update(parse_capabilities(_extract_attr(repair_order, "required_capabilities_json")))

	rows = _extract_ro_service_rows(repair_order, selected_service_names=selected_service_names)
	fallback_packages: list[str] = []
	for row in rows:
		row_caps = parse_capabilities(row.get("required_capabilities_json"))
		if row_caps:
			collected.update(row_caps)
		elif row.get("service_package"):
			fallback_packages.append(str(row["service_package"]).strip())

	if fallback_packages:
		pkg_map = load_package_capabilities_map(fallback_packages)
		for pkg in fallback_packages:
			collected.update(pkg_map.get(pkg, ()))

	return sorted(collected)


def get_required_skills_for_repair_order(
	repair_order: Any,
	selected_service_names: Sequence[str] | None = None,
) -> list[str]:
	"""Resolve technician-applicable required capabilities for a Repair Order (or selected service rows)."""
	all_caps = get_required_capabilities_for_repair_order(
		repair_order,
		selected_service_names=selected_service_names,
	)
	_bay_caps, tech_caps = split_capabilities_by_target(all_caps)
	return tech_caps


def _extract_package_names_from_json(raw_json: Any) -> list[str]:
	if not raw_json:
		return []
	parsed = raw_json
	if isinstance(raw_json, str):
		text = raw_json.strip()
		if not text:
			return []
		try:
			parsed = json.loads(text)
		except (TypeError, ValueError):
			return []
	if not isinstance(parsed, list):
		return []
	names: list[str] = []
	for item in parsed:
		if isinstance(item, str) and item.strip():
			names.append(item.strip())
		elif isinstance(item, Mapping):
			pkg = (
				item.get("package_id")
				or item.get("name")
				or item.get("service_package")
				or item.get("package_name")
			)
			if pkg and str(pkg).strip():
				names.append(str(pkg).strip())
	return names


def get_required_capabilities_for_schedule_entry(entry: Any) -> list[str]:
	"""Resolve unified required capabilities for a Schedule Entry doc, dict, or name."""
	if not entry:
		return []

	if isinstance(entry, str):
		entry_name = entry.strip()
		if not entry_name or not frappe.db.exists("Schedule Entry", entry_name):
			return []
		fields = ["name", "entry_type", "repair_order", "booked_packages_json"]
		if frappe.db.has_column("Schedule Entry", "required_capabilities_json"):
			fields.append("required_capabilities_json")
		entry = frappe.db.get_value("Schedule Entry", entry_name, fields, as_dict=True) or {}

	raw_snapshot = _extract_attr(entry, "required_capabilities_json")
	if raw_snapshot:
		snapshot_caps = parse_capabilities(raw_snapshot)
		if snapshot_caps:
			return snapshot_caps

	ro_name = (_extract_attr(entry, "repair_order") or "").strip()
	se_name = (_extract_attr(entry, "name") or "").strip()
	if ro_name:
		linked_service_names: list[str] | None = None
		if (
			se_name
			and frappe.db.exists("DocType", "Repair Order Service")
			and frappe.db.has_column("Repair Order Service", "schedule_entry")
		):
			linked_rows = frappe.get_all(
				"Repair Order Service",
				filters={"parent": ro_name, "parenttype": "Repair Order", "schedule_entry": se_name},
				pluck="name",
				ignore_permissions=True,
			)
			if linked_rows:
				linked_service_names = linked_rows
		ro_caps = get_required_capabilities_for_repair_order(ro_name, selected_service_names=linked_service_names)
		if ro_caps:
			return ro_caps

	booked_packages = _extract_package_names_from_json(_extract_attr(entry, "booked_packages_json"))
	if booked_packages:
		pkg_caps = get_required_capabilities_for_packages(booked_packages)
		if pkg_caps:
			return pkg_caps

	entry_type = (_extract_attr(entry, "entry_type") or "").strip()
	if entry_type:
		return get_entry_type_default_capabilities(entry_type)

	return []


def get_required_skills_for_schedule_entry(entry: Any) -> list[str]:
	"""Resolve technician-applicable required capabilities for a Schedule Entry."""
	all_caps = get_required_capabilities_for_schedule_entry(entry)
	_bay_caps, tech_caps = split_capabilities_by_target(all_caps)
	return tech_caps


def load_active_technician_employee_ids(
	employee_ids: Sequence[str] | None = None,
	settings: dict[str, Any] | None = None,
) -> list[str]:
	"""Return active Employee IDs marked as shop technicians (`status='Active'`, `is_shop_technician=1`)."""
	del settings
	if not frappe.db.exists("DocType", "Employee"):
		return []
	if not frappe.db.has_column("Employee", "is_shop_technician"):
		return []

	filters: dict[str, Any] = {"status": "Active", "is_shop_technician": 1}
	if employee_ids is not None:
		clean_ids = list(dict.fromkeys(str(e).strip() for e in employee_ids if str(e or "").strip()))
		if not clean_ids:
			return []
		filters["name"] = ["in", clean_ids]

	rows = frappe.get_all(
		"Employee",
		filters=filters,
		pluck="name",
		order_by="employee_name asc, name asc",
		ignore_permissions=True,
	)
	return [str(name) for name in rows if name]


def load_active_technician_profiles(employee_ids: Sequence[str] | None = None) -> dict[str, dict[str, Any]]:
	"""Batch-load active shop technician Employees using strictly whitelisted non-PII fields.

	NEVER exposes HR PII (salary, address, phone, DOB, etc.).
	"""
	if not frappe.db.exists("DocType", "Employee"):
		return {}
	if not frappe.db.has_column("Employee", "is_shop_technician"):
		return {}

	filters: dict[str, Any] = {"status": "Active", "is_shop_technician": 1}
	if employee_ids is not None:
		emp_list = list(dict.fromkeys(str(e).strip() for e in employee_ids if str(e or "").strip()))
		if not emp_list:
			return {}
		filters["name"] = ["in", emp_list]

	fields = ["name", "employee_name", "is_shop_technician"]
	if frappe.db.has_column("Employee", "capabilities_json"):
		fields.append("capabilities_json")
	if frappe.db.has_column("Employee", "weekly_schedule_json"):
		fields.append("weekly_schedule_json")

	rows = frappe.get_all(
		"Employee",
		filters=filters,
		fields=fields,
		order_by="employee_name asc, name asc",
		ignore_permissions=True,
	)
	profiles: dict[str, dict[str, Any]] = {}
	for row in rows:
		emp_id = str(row["name"])
		profiles[emp_id] = {
			"employee": emp_id,
			"employee_name": str(row.get("employee_name") or emp_id),
			"is_active": 1,
			"capabilities": parse_capabilities(row.get("capabilities_json")),
			"weekly_schedule": parse_weekly_schedule(row.get("weekly_schedule_json")),
		}
	return profiles


def has_any_configured_technician_capabilities(
	profiles: Mapping[str, Mapping[str, Any]] | None = None,
) -> bool:
	"""Return True iff at least one active shop technician has >= 1 capability configured."""
	profs = profiles if profiles is not None else load_active_technician_profiles()
	return any(bool(p.get("capabilities")) for p in profs.values())


def is_technician_qualified(profile: Mapping[str, Any] | None, required_capabilities: Any) -> bool:
	"""Return True iff the technician is active and satisfies every required capability (binary subset check)."""
	if not profile or not cint(profile.get("is_active", 1)):
		return False

	reqs = parse_capabilities(required_capabilities)
	if not reqs:
		return True

	tech_caps = set(parse_capabilities(profile.get("capabilities")))
	return set(reqs).issubset(tech_caps)


def ensure_shop_capability(capability: str, resource_type: str | None = None) -> str:
	"""Ensure a Shop Capability master record exists, widening applies_to to 'Both' if shared across resource types."""
	cap_name = str(capability or "").strip()
	if not cap_name:
		frappe.throw(_("Capability name is required."), frappe.ValidationError)

	target_applies = (
		"Bay"
		if resource_type == "bay"
		else ("Technician" if resource_type == "technician" else "Both")
	)

	if frappe.db.exists("Shop Capability", cap_name):
		existing = frappe.db.get_value("Shop Capability", cap_name, ["applies_to", "is_active"], as_dict=True)
		if existing:
			updates: dict[str, Any] = {}
			if not cint(existing.get("is_active", 1)):
				updates["is_active"] = 1
			cur_applies = (existing.get("applies_to") or "Both").strip()
			if resource_type and cur_applies != "Both" and cur_applies != target_applies:
				updates["applies_to"] = "Both"
			if updates:
				frappe.db.set_value("Shop Capability", cap_name, updates, update_modified=False)
		return cap_name

	frappe.get_doc(
		{
			"doctype": "Shop Capability",
			"capability_name": cap_name,
			"applies_to": target_applies,
			"is_active": 1,
		}
	).insert(ignore_permissions=True)
	return cap_name


def record_capability(resource_type: str, resource_name: str, capability: str) -> dict[str, Any]:
	"""Idempotently record a binary Shop Capability on a Service Bay or shop technician Employee.

	Auto-creates the `Shop Capability` record if missing.
	"""
	res_type = str(resource_type or "").strip().lower()
	if res_type not in _VALID_RESOURCE_TYPES:
		frappe.throw(
			_("Invalid resource_type '{0}'. Expected 'bay' or 'technician'.").format(resource_type),
			frappe.ValidationError,
		)

	res_name = str(resource_name or "").strip()
	if not res_name:
		frappe.throw(_("resource_name is required."), frappe.ValidationError)

	cap_name = ensure_shop_capability(capability, resource_type=res_type)

	if res_type == "bay":
		if not frappe.db.exists("Service Bay", res_name):
			frappe.throw(_("Service Bay '{0}' does not exist.").format(res_name), frappe.DoesNotExistError)
		raw_caps = frappe.db.get_value("Service Bay", res_name, "capabilities_json")
		caps = sorted(set(parse_capabilities(raw_caps)) | {cap_name})
		frappe.db.set_value("Service Bay", res_name, "capabilities_json", json.dumps(caps))
	else:
		if not frappe.db.exists("Employee", res_name):
			frappe.throw(_("Employee '{0}' does not exist.").format(res_name), frappe.DoesNotExistError)
		raw_caps = frappe.db.get_value("Employee", res_name, "capabilities_json")
		caps = sorted(set(parse_capabilities(raw_caps)) | {cap_name})
		frappe.db.set_value("Employee", res_name, "capabilities_json", json.dumps(caps))

	return {
		"success": True,
		"resource_type": res_type,
		"resource_name": res_name,
		"capability": cap_name,
		"capabilities": caps,
	}


def learn_capabilities_for_assignment(
	*,
	service_bay: str | None = None,
	assigned_technician: str | None = None,
	technician: str | None = None,
	required_capabilities: Any = None,
) -> dict[str, list[str]]:
	"""Opt-in capability learning hook: append required capabilities to assigned bay and/or technician."""
	req_caps = parse_capabilities(required_capabilities)
	learned: dict[str, list[str]] = {"bay": [], "technician": []}
	if not req_caps:
		return learned

	bay_caps, tech_caps = split_capabilities_by_target(req_caps)

	clean_bay = str(service_bay or "").strip()
	if clean_bay and bay_caps and frappe.db.exists("Service Bay", clean_bay):
		for cap in bay_caps:
			record_capability("bay", clean_bay, cap)
			learned["bay"].append(cap)

	clean_tech = str(assigned_technician or technician or "").strip()
	if clean_tech and tech_caps and frappe.db.exists("Employee", clean_tech):
		for cap in tech_caps:
			record_capability("technician", clean_tech, cap)
			learned["technician"].append(cap)

	return learned
