# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Idempotent Phase 2 unified Shop Capability, Employee tech fold, and scheduling diet migration.

1. Ensures Employee custom fields (`is_shop_technician`, `capabilities_json`, `weekly_schedule_json`).
2. Seeds default `Shop Capability` records and migrates existing `Equipment Tag` + `Technician Skill` rows.
3. Migrates existing bay/package/technician/RO/schedule-entry capability and shift data into JSON fields
   and normalizes legacy `Schedule Entry.entry_type` values before dropping old tables/columns.
4. Deletes the 10 retired DocTypes and drops their MariaDB tables idempotently.
5. Drops obsolete columns from modified DocTypes safely.
"""

from __future__ import annotations

import json
import re
from typing import Any

import frappe
from frappe.utils import cint

from ism.scheduling.entry_types import LEGACY_ENTRY_TYPE_MAP, is_valid_entry_type
from ism.scheduling.time_utils import normalize_time
from ism.setup_tasks.fields import setup_employee_technician_custom_fields
from ism.setup_tasks.seed import seed_shop_capabilities

_RETIRED_DOCTYPES: tuple[str, ...] = (
	"Service Bay Equipment",
	"Service Package Equipment",
	"Technician Skill Competency",
	"Service Package Skill",
	"Technician Shift Day",
	"Technician Profile",
	"Service Package Generation",
	"Equipment Tag",
	"Technician Skill",
	"Schedule Entry Type",
)

_DROPPED_DOCTYPE_COLUMNS: dict[str, tuple[str, ...]] = {
	"Service Package Item": (
		"component_slot",
		"item_name",
		"part_source",
		"part_condition",
		"oem_part_number",
	),
	"Service Overlap Group": ("effective_overlap_factor",),
	"Repair Order": ("required_equipment_tags",),
	"Repair Order Service": (
		"required_equipment_tags",
		"required_skill",
		"difficulty_level",
	),
	"Schedule Entry": ("required_skills_json",),
}

_SAFE_COL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _parse_json_list(raw: Any) -> list[str]:
	if not raw:
		return []
	parsed = raw
	if isinstance(raw, str):
		text = raw.strip()
		if not text:
			return []
		if text[0] in ("[", "{"):
			try:
				parsed = json.loads(text)
			except (TypeError, ValueError):
				return []
		else:
			parsed = [part.strip() for part in text.split(",") if part.strip()]
	if isinstance(parsed, list):
		out: list[str] = []
		for item in parsed:
			if isinstance(item, str) and item.strip():
				out.append(item.strip())
			elif isinstance(item, (list, tuple)) and item and str(item[0] or "").strip():
				out.append(str(item[0]).strip())
			elif isinstance(item, dict):
				val = item.get("capability") or item.get("skill") or item.get("name")
				if val and str(val).strip():
					out.append(str(val).strip())
		return sorted(set(out))
	return []


def _drop_columns_if_present(doctype: str, columns: tuple[str, ...] | list[str]) -> None:
	if not frappe.db.table_exists(doctype):
		return
	for col in columns:
		if not _SAFE_COL_RE.fullmatch(col):
			continue
		if frappe.db.has_column(doctype, col):
			frappe.db.sql_ddl(f"ALTER TABLE `tab{doctype}` DROP COLUMN `{col}`")


def _upsert_shop_capability(name: str, applies_to: str, is_active: int = 1) -> None:
	clean = (name or "").strip()
	if not clean or not frappe.db.exists("DocType", "Shop Capability"):
		return
	if frappe.db.exists("Shop Capability", clean):
		existing = frappe.db.get_value("Shop Capability", clean, ["applies_to", "is_active"], as_dict=True)
		if existing and existing.get("applies_to") != applies_to and existing.get("applies_to") != "Both":
			frappe.db.set_value("Shop Capability", clean, "applies_to", "Both", update_modified=False)
		return
	frappe.get_doc(
		{
			"doctype": "Shop Capability",
			"capability_name": clean,
			"applies_to": applies_to,
			"is_active": 1 if cint(is_active) else 0,
		}
	).insert(ignore_permissions=True)


def _migrate_master_capabilities() -> None:
	seed_shop_capabilities()
	if frappe.db.table_exists("Equipment Tag"):
		rows = frappe.db.sql("SELECT `name` FROM `tabEquipment Tag`", as_dict=True)
		for row in rows:
			_upsert_shop_capability(row.get("name") or "", "Bay", 1)

	if frappe.db.table_exists("Technician Skill"):
		has_active = frappe.db.has_column("Technician Skill", "is_active")
		sql = (
			"SELECT `name`, `is_active` FROM `tabTechnician Skill`"
			if has_active
			else "SELECT `name`, 1 AS `is_active` FROM `tabTechnician Skill`"
		)
		for row in frappe.db.sql(sql, as_dict=True):
			_upsert_shop_capability(row.get("name") or "", "Technician", cint(row.get("is_active", 1)))


def _migrate_service_bay_capabilities() -> None:
	if not (
		frappe.db.table_exists("Service Bay")
		and frappe.db.has_column("Service Bay", "capabilities_json")
		and frappe.db.table_exists("Service Bay Equipment")
	):
		return
	rows = frappe.db.sql(
		"""
		SELECT `parent`, `equipment_tag`
		FROM `tabService Bay Equipment`
		WHERE `parenttype` = 'Service Bay' AND IFNULL(`equipment_tag`, '') != ''
		""",
		as_dict=True,
	)
	by_bay: dict[str, set[str]] = {}
	for row in rows:
		parent = (row.get("parent") or "").strip()
		tag = (row.get("equipment_tag") or "").strip()
		if parent and tag:
			by_bay.setdefault(parent, set()).add(tag)

	for bay_name, tags in by_bay.items():
		if not frappe.db.exists("Service Bay", bay_name):
			continue
		existing = set(_parse_json_list(frappe.db.get_value("Service Bay", bay_name, "capabilities_json")))
		merged = sorted(existing | tags)
		frappe.db.set_value("Service Bay", bay_name, "capabilities_json", json.dumps(merged), update_modified=False)


def _migrate_service_package_capabilities() -> None:
	if not (
		frappe.db.table_exists("Service Package")
		and frappe.db.has_column("Service Package", "required_capabilities_json")
	):
		return

	by_pkg: dict[str, set[str]] = {}
	if frappe.db.table_exists("Service Package Equipment"):
		for row in frappe.db.sql(
			"""
			SELECT `parent`, `equipment_tag`
			FROM `tabService Package Equipment`
			WHERE `parenttype` = 'Service Package' AND IFNULL(`equipment_tag`, '') != ''
			""",
			as_dict=True,
		):
			parent = (row.get("parent") or "").strip()
			tag = (row.get("equipment_tag") or "").strip()
			if parent and tag:
				by_pkg.setdefault(parent, set()).add(tag)

	if frappe.db.table_exists("Service Package Skill"):
		for row in frappe.db.sql(
			"""
			SELECT `parent`, `skill`
			FROM `tabService Package Skill`
			WHERE `parenttype` = 'Service Package' AND IFNULL(`skill`, '') != ''
			""",
			as_dict=True,
		):
			parent = (row.get("parent") or "").strip()
			skill = (row.get("skill") or "").strip()
			if parent and skill:
				by_pkg.setdefault(parent, set()).add(skill)

	for pkg_name, caps in by_pkg.items():
		if not frappe.db.exists("Service Package", pkg_name):
			continue
		existing = set(
			_parse_json_list(frappe.db.get_value("Service Package", pkg_name, "required_capabilities_json"))
		)
		merged = sorted(existing | caps)
		frappe.db.set_value(
			"Service Package",
			pkg_name,
			"required_capabilities_json",
			json.dumps(merged),
			update_modified=False,
		)


def _fmt_shift_time(val: Any) -> str | None:
	if val is None or str(val).strip() == "":
		return None
	return normalize_time(val)


def _migrate_employees_from_technician_profiles() -> None:
	if not (
		frappe.db.table_exists("Employee")
		and frappe.db.has_column("Employee", "is_shop_technician")
		and frappe.db.has_column("Employee", "capabilities_json")
		and frappe.db.has_column("Employee", "weekly_schedule_json")
	):
		return

	profile_status_by_emp: dict[str, int] = {}
	caps_by_emp: dict[str, set[str]] = {}
	schedule_by_emp: dict[str, dict[str, dict[str, Any]]] = {}

	if frappe.db.table_exists("Technician Profile"):
		profiles = frappe.db.sql(
			"SELECT `name`, `employee`, `is_active` FROM `tabTechnician Profile`",
			as_dict=True,
		)
		profile_to_emp: dict[str, str] = {}
		for prof in profiles:
			emp_id = (prof.get("employee") or "").strip()
			if not emp_id:
				continue
			profile_to_emp[prof["name"]] = emp_id
			profile_status_by_emp[emp_id] = 1 if cint(prof.get("is_active", 1)) else 0

		if frappe.db.table_exists("Technician Skill Competency") and profile_to_emp:
			for row in frappe.db.sql(
				"""
				SELECT `parent`, `skill`, `max_difficulty`
				FROM `tabTechnician Skill Competency`
				WHERE `parenttype` = 'Technician Profile' AND IFNULL(`skill`, '') != ''
				""",
				as_dict=True,
			):
				emp_id = profile_to_emp.get(row.get("parent") or "")
				skill = (row.get("skill") or "").strip()
				if emp_id and skill and cint(row.get("max_difficulty") or 0) > 0:
					caps_by_emp.setdefault(emp_id, set()).add(skill)

		if frappe.db.table_exists("Technician Shift Day") and profile_to_emp:
			for row in frappe.db.sql(
				"""
				SELECT `parent`, `day_of_week`, `is_working_day`,
				       `shift_start`, `shift_end`, `break_start`, `break_end`
				FROM `tabTechnician Shift Day`
				WHERE `parenttype` = 'Technician Profile' AND IFNULL(`day_of_week`, '') != ''
				""",
				as_dict=True,
			):
				emp_id = profile_to_emp.get(row.get("parent") or "")
				day = (row.get("day_of_week") or "").strip()
				if not (emp_id and day):
					continue
				is_working = bool(cint(row.get("is_working_day", 1)))
				schedule_by_emp.setdefault(emp_id, {})[day] = {
					"is_working": is_working,
					"start_time": _fmt_shift_time(row.get("shift_start")) if is_working else None,
					"end_time": _fmt_shift_time(row.get("shift_end")) if is_working else None,
					"break_start": _fmt_shift_time(row.get("break_start")) if is_working else None,
					"break_end": _fmt_shift_time(row.get("break_end")) if is_working else None,
				}

	for emp_id, is_active in profile_status_by_emp.items():
		if not frappe.db.exists("Employee", emp_id):
			continue
		cur_caps = set(_parse_json_list(frappe.db.get_value("Employee", emp_id, "capabilities_json")))
		merged_caps = sorted(cur_caps | caps_by_emp.get(emp_id, set()))
		updates: dict[str, Any] = {
			"is_shop_technician": is_active,
			"capabilities_json": json.dumps(merged_caps),
		}
		if emp_id in schedule_by_emp:
			updates["weekly_schedule_json"] = json.dumps(schedule_by_emp[emp_id])
		frappe.db.set_value("Employee", emp_id, updates, update_modified=False)

	# Flag active Employees matching technician_designation who had no inactive profile row.
	tech_designation = "Technician"
	if frappe.db.table_exists("Singles"):
		val = frappe.db.get_single_value("ISM Settings", "technician_designation")
		if val:
			tech_designation = str(val).strip()
	active_techs = frappe.get_all(
		"Employee",
		filters={"status": "Active", "designation": tech_designation},
		pluck="name",
	)
	for emp_id in active_techs:
		if emp_id in profile_status_by_emp:
			continue
		frappe.db.set_value("Employee", emp_id, "is_shop_technician", 1, update_modified=False)


def _migrate_ro_and_schedule_entries() -> None:
	if frappe.db.table_exists("Repair Order Service") and frappe.db.has_column(
		"Repair Order Service", "required_capabilities_json"
	):
		has_tags = frappe.db.has_column("Repair Order Service", "required_equipment_tags")
		has_skill = frappe.db.has_column("Repair Order Service", "required_skill")
		if has_tags or has_skill:
			cols = ["`name`", "`required_capabilities_json`"]
			if has_tags:
				cols.append("`required_equipment_tags`")
			if has_skill:
				cols.append("`required_skill`")
			rows = frappe.db.sql(f"SELECT {', '.join(cols)} FROM `tabRepair Order Service`", as_dict=True)
			for row in rows:
				caps = set(_parse_json_list(row.get("required_capabilities_json")))
				if has_tags:
					caps.update(_parse_json_list(row.get("required_equipment_tags")))
				if has_skill and (row.get("required_skill") or "").strip():
					caps.add(str(row["required_skill"]).strip())
				if caps:
					frappe.db.set_value(
						"Repair Order Service",
						row["name"],
						"required_capabilities_json",
						json.dumps(sorted(caps)),
						update_modified=False,
					)

	if frappe.db.table_exists("Repair Order") and frappe.db.has_column(
		"Repair Order", "required_capabilities_json"
	) and frappe.db.has_column("Repair Order", "required_equipment_tags"):
		rows = frappe.db.sql(
			"""
			SELECT `name`, `required_equipment_tags`, `required_capabilities_json`
			FROM `tabRepair Order`
			WHERE IFNULL(`required_equipment_tags`, '') != ''
			""",
			as_dict=True,
		)
		for row in rows:
			caps = set(_parse_json_list(row.get("required_capabilities_json")))
			caps.update(_parse_json_list(row.get("required_equipment_tags")))
			if caps:
				frappe.db.set_value(
					"Repair Order",
					row["name"],
					"required_capabilities_json",
					json.dumps(sorted(caps)),
					update_modified=False,
				)

	if frappe.db.table_exists("Schedule Entry"):
		if frappe.db.has_column("Schedule Entry", "required_capabilities_json") and frappe.db.has_column(
			"Schedule Entry", "required_skills_json"
		):
			rows = frappe.db.sql(
				"""
				SELECT `name`, `required_skills_json`, `required_capabilities_json`
				FROM `tabSchedule Entry`
				WHERE IFNULL(`required_skills_json`, '') != ''
				""",
				as_dict=True,
			)
			for row in rows:
				caps = set(_parse_json_list(row.get("required_capabilities_json")))
				caps.update(_parse_json_list(row.get("required_skills_json")))
				if caps:
					frappe.db.set_value(
						"Schedule Entry",
						row["name"],
						"required_capabilities_json",
						json.dumps(sorted(caps)),
						update_modified=False,
					)

		if frappe.db.has_column("Schedule Entry", "entry_type"):
			for row in frappe.db.sql(
				"SELECT `name`, `entry_type`, `repair_order` FROM `tabSchedule Entry`",
				as_dict=True,
			):
				cur = (row.get("entry_type") or "").strip()
				if is_valid_entry_type(cur):
					continue
				mapped = LEGACY_ENTRY_TYPE_MAP.get(cur) or ("Repair" if row.get("repair_order") else "Diagnostic")
				frappe.db.set_value("Schedule Entry", row["name"], "entry_type", mapped, update_modified=False)

	if frappe.db.table_exists("Singles"):
		cur_default = frappe.db.get_single_value("ISM Settings", "self_serve_default_entry_type")
		if cur_default and not is_valid_entry_type(cur_default):
			mapped = LEGACY_ENTRY_TYPE_MAP.get(str(cur_default).strip(), "Diagnostic")
			frappe.db.sql(
				"""
				UPDATE `tabSingles`
				SET `value` = %s
				WHERE `doctype` = 'ISM Settings' AND `field` = 'self_serve_default_entry_type'
				""",
				(mapped,),
			)


def _drop_retired_doctypes() -> None:
	for dt in _RETIRED_DOCTYPES:
		frappe.delete_doc_if_exists("DocType", dt, force=1)
		frappe.db.sql_ddl(f"DROP TABLE IF EXISTS `tab{dt}`")


def execute() -> None:
	setup_employee_technician_custom_fields(force_update=True)
	_migrate_master_capabilities()
	_migrate_service_bay_capabilities()
	_migrate_service_package_capabilities()
	_migrate_employees_from_technician_profiles()
	_migrate_ro_and_schedule_entries()
	_drop_retired_doctypes()
	for doctype, columns in _DROPPED_DOCTYPE_COLUMNS.items():
		_drop_columns_if_present(doctype, columns)
	frappe.clear_cache()
