# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Phase 2 unit tests for Shop Capability schema, Employee tech fold, entry_types, skills, and shifts."""

from __future__ import annotations

import json
from datetime import timedelta

import frappe

from ism.ism.doctype.service_overlap_group.service_overlap_group import compute_effective_overlap_factor
from ism.scheduling.entry_types import (
	STANDARD_SCHEDULE_ENTRY_TYPES,
	entry_type_requires_repair_order,
	get_entry_type_config,
	get_entry_type_default_capabilities,
)
from ism.scheduling.shifts import (
	apply_leave_to_shift_window,
	get_technician_shift_window,
	is_interval_within_shift,
)
from ism.scheduling.skills import (
	format_capabilities_json,
	get_required_capabilities_for_packages,
	get_required_capabilities_for_repair_order,
	get_required_capabilities_for_schedule_entry,
	is_technician_qualified,
	learn_capabilities_for_assignment,
	load_active_technician_profiles,
	load_package_capabilities_map,
	parse_capabilities,
	record_capability,
	split_capabilities_by_target,
)
from ism.scheduling.time_utils import DEFAULT_SHOP_SETTINGS
from ism.setup_tasks import (
	DEFAULT_SHOP_CAPABILITIES,
	seed_shop_capabilities,
	setup_default_ism_settings,
	setup_employee_technician_custom_fields,
	setup_leave_custom_fields,
)
from ism.tests.base import ISMTestCase, TEST_PREFIX

RETIRED_PHASE2_DOCTYPES = (
	"Equipment Tag",
	"Technician Skill",
	"Service Bay Equipment",
	"Service Package Equipment",
	"Technician Skill Competency",
	"Service Package Skill",
	"Technician Profile",
	"Technician Shift Day",
	"Service Package Generation",
	"Schedule Entry Type",
)


class TestTechnicianMatrixSchema(ISMTestCase):
	"""Verify Phase 2 DocTypes, Employee Custom Fields, entry_types, binary skills.py, and shifts.py."""

	def tearDown(self):
		frappe.set_user("Administrator")
		super().tearDown()

	def _create_capability(self, suffix: str, applies_to: str = "Both"):
		cap_name = f"{TEST_PREFIX}Cap_{suffix}_{frappe.generate_hash(length=6)}"
		doc = frappe.get_doc({
			"doctype": "Shop Capability",
			"capability_name": cap_name,
			"applies_to": applies_to,
			"is_active": 1,
		}).insert(ignore_permissions=True)
		return self.track(doc)

	def _create_temp_employee(self, suffix: str, *, is_shop_technician: int = 1, capabilities=None):
		manifest = self.get_manifest()
		emp = frappe.get_doc({
			"doctype": "Employee",
			"first_name": f"{TEST_PREFIX}Tech",
			"last_name": suffix,
			"employee_name": f"{TEST_PREFIX}Tech {suffix}",
			"status": "Active",
			"gender": "Male",
			"date_of_birth": "1990-01-01",
			"date_of_joining": "2023-01-01",
			"company": manifest.company,
			"designation": "Technician",
			"holiday_list": manifest.holiday_list,
			"is_shop_technician": is_shop_technician,
			"capabilities_json": format_capabilities_json(capabilities or []),
		}).insert(ignore_permissions=True)
		return self.track(emp)

	def test_phase2_schema_fields_retired_doctypes_and_custom_fields(self):
		"""Shop Capability + Employee CFs exist; all 10 retired DocTypes and dropped fields are absent."""
		self.assertTrue(frappe.db.exists("DocType", "Shop Capability"))
		for dt in RETIRED_PHASE2_DOCTYPES:
			self.assertFalse(frappe.db.exists("DocType", dt), f"Retired DocType {dt} must be removed")

		setup_employee_technician_custom_fields()
		for cf in ("is_shop_technician", "capabilities_json", "weekly_schedule_json"):
			self.assertTrue(frappe.db.has_column("Employee", cf), f"Missing Employee.{cf}")

		self.assertTrue(frappe.get_meta("Service Bay").has_field("capabilities_json"))
		self.assertTrue(frappe.get_meta("Service Package").has_field("required_capabilities_json"))
		self.assertTrue(frappe.get_meta("Repair Order").has_field("required_capabilities_json"))

		ros_meta = frappe.get_meta("Repair Order Service")
		self.assertTrue(ros_meta.has_field("required_capabilities_json"))
		self.assertTrue(ros_meta.has_field("is_comeback"))
		self.assertTrue(ros_meta.has_field("original_technician"))

		se_meta = frappe.get_meta("Schedule Entry")
		for fname in (
			"assignment_mode",
			"assignment_locked",
			"assignment_reason",
			"is_comeback",
			"required_capabilities_json",
		):
			self.assertTrue(se_meta.has_field(fname), f"Missing Schedule Entry.{fname}")
		entry_type_field = se_meta.get_field("entry_type")
		self.assertEqual(entry_type_field.fieldtype, "Select")
		self.assertEqual(
			set((entry_type_field.options or "").splitlines()),
			set(STANDARD_SCHEDULE_ENTRY_TYPES),
		)

		# Service Package Item dropped denormalized copies
		spi_meta = frappe.get_meta("Service Package Item")
		for dropped in ("item_name", "part_source", "part_condition", "oem_part_number"):
			self.assertFalse(spi_meta.has_field(dropped), f"Service Package Item.{dropped} should be dropped")

		# Service Overlap Group computes effective factor in-memory (manual > 0 overrides calibrated)
		self.assertAlmostEqual(compute_effective_overlap_factor(0.85, 0.90), 0.90)
		self.assertAlmostEqual(compute_effective_overlap_factor(0.85, 0.0), 0.85)
		self.assertAlmostEqual(compute_effective_overlap_factor(None, 0.90), 0.90)
		self.assertAlmostEqual(compute_effective_overlap_factor(None, None), 1.0)

		setup_leave_custom_fields()
		self.assertTrue(frappe.db.has_column("Leave Application", "ism_half_day_period"))

	def test_canonical_seeds_entry_types_and_layer1_employee_capabilities(self):
		"""Canonical Shop Capabilities, entry_types config, and Layer 1 Employee capabilities seed cleanly."""
		seed_shop_capabilities()
		setup_default_ism_settings()

		for spec in DEFAULT_SHOP_CAPABILITIES:
			self.assertTrue(
				frappe.db.exists("Shop Capability", spec["capability_name"]),
				f"Missing canonical Shop Capability {spec['capability_name']}",
			)

		self.assertEqual(get_entry_type_default_capabilities("Diagnostic"), ["General Diagnostics"])
		self.assertEqual(get_entry_type_default_capabilities("Repair"), ["Brakes & Suspension"])
		self.assertEqual(get_entry_type_default_capabilities("Tire / Quick Service"), ["Tires & Maintenance"])
		self.assertEqual(get_entry_type_default_capabilities("Internal Hold"), [])
		self.assertTrue(entry_type_requires_repair_order("Repair"))
		self.assertFalse(entry_type_requires_repair_order("Internal Hold"))
		self.assertEqual(get_entry_type_config("Diagnostic")["default_duration_minutes"], 60)

		manifest = self.get_manifest()
		profiles = load_active_technician_profiles([
			manifest.resolve("techs.marcus"),
			manifest.resolve("techs.elena"),
			manifest.resolve("techs.devon"),
			manifest.resolve("techs.noah"),
		])
		self.assertEqual(len(profiles), 4)
		self.assertNotIn("High Voltage & Battery", profiles[manifest.resolve("techs.marcus")]["capabilities"])
		self.assertIn("High Voltage & Battery", profiles[manifest.resolve("techs.noah")]["capabilities"])
		self.assertIn("High Voltage & Battery", profiles[manifest.resolve("techs.elena")]["capabilities"])

		hv_pkg = manifest.resolve("packages.hv_pyro_fuse_replace")
		self.assertIn("High Voltage & Battery", get_required_capabilities_for_packages([hv_pkg]))

	def test_record_capability_and_learn_capabilities_idempotency(self):
		"""record_capability auto-creates Shop Capability, widens applies_to, and appends idempotently."""
		emp = self._create_temp_employee("LearnTech", capabilities=["Tires & Maintenance"])
		bay = self.track(
			frappe.get_doc({
				"doctype": "Service Bay",
				"bay_name": f"{TEST_PREFIX}LearnBay_{frappe.generate_hash(length=5)}",
				"is_active": 1,
				"capabilities_json": format_capabilities_json(["Lift"]),
			}).insert(ignore_permissions=True)
		)
		new_cap = f"{TEST_PREFIX}LaserAlign_{frappe.generate_hash(length=5)}"
		self.track("Shop Capability", new_cap)

		res1 = record_capability("bay", bay.name, new_cap)
		self.assertTrue(res1["success"])
		self.assertEqual(res1["resource_type"], "bay")
		self.assertEqual(res1["resource_name"], bay.name)
		self.assertEqual(res1["capability"], new_cap)
		self.assertIn(new_cap, res1["capabilities"])
		self.assertEqual(frappe.db.get_value("Shop Capability", new_cap, "applies_to"), "Bay")

		# Idempotent second call on same bay
		res2 = record_capability("bay", bay.name, new_cap)
		self.assertEqual(res2["capabilities"].count(new_cap), 1)

		# Recording the same capability on a technician widens applies_to to Both
		res3 = record_capability("technician", emp.name, new_cap)
		self.assertTrue(res3["success"])
		self.assertIn(new_cap, res3["capabilities"])
		self.assertEqual(frappe.db.get_value("Shop Capability", new_cap, "applies_to"), "Both")

		# learn_capabilities_for_assignment routes bay-only vs tech-only cleanly
		bay_cap = self._create_capability("BayOnly", applies_to="Bay")
		tech_cap = self._create_capability("TechOnly", applies_to="Technician")
		learned = learn_capabilities_for_assignment(
			required_capabilities=[bay_cap.name, tech_cap.name],
			service_bay=bay.name,
			technician=emp.name,
		)
		self.assertIn(bay_cap.name, learned["bay"])
		self.assertNotIn(tech_cap.name, learned["bay"])
		self.assertIn(tech_cap.name, learned["technician"])
		self.assertNotIn(bay_cap.name, learned["technician"])

	def test_binary_capabilities_contract_helpers(self):
		"""skills.py normalizes unions, splits by target, resolves RO/SE/package caps, and checks binary match."""
		self.assertEqual(
			parse_capabilities(["Alignment", "Brakes & Suspension", "Alignment"]),
			["Alignment", "Brakes & Suspension"],
		)
		self.assertEqual(
			parse_capabilities(json.dumps(["Lift", "Alignment"])),
			["Alignment", "Lift"],
		)

		bay_caps, tech_caps = split_capabilities_by_target(["Lift", "Alignment Rack", "Brakes & Suspension"])
		self.assertEqual(bay_caps, ["Alignment Rack", "Lift"])
		self.assertEqual(tech_caps, ["Brakes & Suspension"])

		manifest = self.get_manifest()
		pkg_brake = manifest.resolve("packages.front_brake_overhaul")
		pkg_hv_diag = manifest.resolve("packages.hv_isolation_diagnostic")
		pkg_hv_pyro = manifest.resolve("packages.hv_pyro_fuse_replace")

		pkg_map = load_package_capabilities_map([pkg_brake, pkg_hv_diag])
		self.assertIn("Brakes & Suspension", pkg_map[pkg_brake])
		self.assertIn("Lift", pkg_map[pkg_brake])
		self.assertIn("High Voltage & Battery", pkg_map[pkg_hv_diag])
		self.assertIn("General Diagnostics", pkg_map[pkg_hv_diag])

		union = get_required_capabilities_for_packages([pkg_hv_diag, pkg_hv_pyro])
		self.assertIn("General Diagnostics", union)
		self.assertIn("High Voltage & Battery", union)
		self.assertIn("HV Battery Station", union)

		# RO resolution respects explicit service capabilities and skips Declined rows
		ro_dict = {
			"services": [
				{
					"name": "s1",
					"status": "Approved",
					"required_capabilities_json": json.dumps(["Alignment"]),
				},
				{
					"name": "s2",
					"status": "Declined",
					"required_capabilities_json": json.dumps(["High Voltage & Battery"]),
				},
				{"name": "s3", "status": "Estimating", "service_package": pkg_brake},
			]
		}
		ro_caps = get_required_capabilities_for_repair_order(ro_dict)
		self.assertIn("Alignment", ro_caps)
		self.assertIn("Brakes & Suspension", ro_caps)
		self.assertNotIn("High Voltage & Battery", ro_caps)
		self.assertEqual(
			get_required_capabilities_for_repair_order(ro_dict, selected_service_names=["s1"]),
			["Alignment"],
		)

		# Schedule Entry resolution priority: required_capabilities_json > booked_packages_json > entry_type
		self.assertEqual(
			get_required_capabilities_for_schedule_entry({
				"required_capabilities_json": json.dumps(["Drive Unit & Thermal"]),
				"entry_type": "Diagnostic",
			}),
			["Drive Unit & Thermal"],
		)
		self.assertIn(
			"High Voltage & Battery",
			get_required_capabilities_for_schedule_entry({
				"booked_packages_json": json.dumps([pkg_hv_pyro]),
				"entry_type": "Diagnostic",
			}),
		)
		self.assertEqual(
			get_required_capabilities_for_schedule_entry({"entry_type": "Diagnostic"}),
			["General Diagnostics"],
		)
		self.assertEqual(get_required_capabilities_for_schedule_entry({"entry_type": "Internal Hold"}), [])

		# Binary qualification check
		profiles = load_active_technician_profiles([
			manifest.resolve("techs.marcus"),
			manifest.resolve("techs.noah"),
		])
		marcus = profiles[manifest.resolve("techs.marcus")]
		noah = profiles[manifest.resolve("techs.noah")]

		self.assertFalse(is_technician_qualified(marcus, ["High Voltage & Battery"]))
		self.assertTrue(is_technician_qualified(marcus, ["Tires & Maintenance", "Brakes & Suspension"]))
		self.assertTrue(is_technician_qualified(noah, ["High Voltage & Battery"]))
		self.assertTrue(is_technician_qualified(marcus, []))

	def test_shifts_and_half_day_leave_helpers(self):
		"""shifts.py handles default hours, custom shifts, off-days, full-day & AM/PM half-day leave."""
		shop = dict(DEFAULT_SHOP_SETTINGS)
		profile = {
			"weekly_schedule": {
				"Monday": {
					"is_working": True,
					"start_time": "09:00:00",
					"end_time": "18:00:00",
					"break_start": "13:00:00",
					"break_end": "13:30:00",
				},
				"Wednesday": {
					"is_working": False,
				},
			}
		}

		mon = get_technician_shift_window(profile, "2026-11-23", settings=shop)
		self.assertIsNotNone(mon)
		self.assertEqual(mon["start"], timedelta(hours=9))
		self.assertEqual(mon["end"], timedelta(hours=18))
		self.assertEqual(mon["net_minutes"], 510)

		tue = get_technician_shift_window(profile, "2026-11-24", settings=shop)
		self.assertIsNotNone(tue)
		self.assertEqual(tue["start"], timedelta(hours=8))
		self.assertEqual(tue["end"], timedelta(hours=17))
		self.assertEqual(tue["net_minutes"], 510)

		wed = get_technician_shift_window(profile, "2026-11-25", settings=shop)
		self.assertIsNone(wed)

		self.assertTrue(is_interval_within_shift(timedelta(hours=9), timedelta(hours=10), mon))
		self.assertFalse(is_interval_within_shift(timedelta(hours=8), timedelta(hours=9), mon))
		self.assertFalse(is_interval_within_shift(timedelta(hours=9), timedelta(hours=10), wed))

		full_leave = [{"from_date": "2026-11-24", "to_date": "2026-11-24", "half_day": 0}]
		self.assertIsNone(apply_leave_to_shift_window(tue, full_leave, "2026-11-24"))

		am_leave = [{
			"from_date": "2026-11-24",
			"to_date": "2026-11-24",
			"half_day": 1,
			"half_day_date": "2026-11-24",
			"ism_half_day_period": "AM",
		}]
		after_am = apply_leave_to_shift_window(tue, am_leave, "2026-11-24")
		self.assertIsNotNone(after_am)
		self.assertEqual(after_am["start"], timedelta(hours=12, minutes=30))
		self.assertEqual(after_am["end"], timedelta(hours=17))
		self.assertEqual(after_am["net_minutes"], 270)

		pm_leave = [{
			"from_date": "2026-11-24",
			"to_date": "2026-11-24",
			"half_day": 1,
			"half_day_date": "2026-11-24",
			"ism_half_day_period": "PM",
		}]
		after_pm = apply_leave_to_shift_window(tue, pm_leave, "2026-11-24")
		self.assertIsNotNone(after_pm)
		self.assertEqual(after_pm["start"], timedelta(hours=8))
		self.assertEqual(after_pm["end"], timedelta(hours=12))
		self.assertEqual(after_pm["net_minutes"], 240)
