# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Phase 2 tests for Binary Technician Capability Matrix REST API, record_capability, Cockpit View, and Agent APIs."""

from __future__ import annotations

import json

import frappe
from frappe.utils import add_days, getdate, today

from ism.api.agent_assignment import (
	apply_rebalance_assignments,
	get_rebalance_inputs,
	record_capability as agent_record_capability,
)
from ism.api.agent_monitoring import get_cockpit_snapshot
from ism.api.agent_scheduling import (
	_serialize_schedule_entry,
	get_tech_overview,
)
from ism.api.technician_matrix import (
	get_assignment_matrix,
	record_capability,
	save_matrix_cell,
	toggle_assignment_lock,
	update_technician_profile,
)
from ism.board.cockpit_view import build_cockpit_view
from ism.scheduling.entry_queries import build_holiday_checker
from ism.scheduling.time_utils import get_shop_settings
from ism.tests.base import ISMTestCase, TEST_PREFIX

_FORBIDDEN_HR_PII_KEYS = {
	"date_of_birth",
	"salary_currency",
	"ctc",
	"cell_number",
	"personal_email",
	"current_address",
	"permanent_address",
	"bank_ac_no",
	"passport_number",
}


class TestTechnicianMatrixAPI(ISMTestCase):
	"""Integration tests for binary capability matrix, record_capability, cockpit enrichment, and zero HR PII."""

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.manifest = self.get_manifest()
		self.marcus = self.manifest.resolve("techs.marcus")
		self.elena = self.manifest.resolve("techs.elena")
		self.devon = self.manifest.resolve("techs.devon")
		self.noah = self.manifest.resolve("techs.noah")
		self.bay_main = self.manifest.resolve("bays.main_lift")
		self.bay_align = self.manifest.resolve("bays.alignment")
		self._saved_employees: dict[str, dict[str, object]] = {}
		self._saved_bays: dict[str, str | None] = {}

	def tearDown(self):
		frappe.set_user("Administrator")
		for emp_id, snap in self._saved_employees.items():
			if frappe.db.exists("Employee", emp_id):
				frappe.db.set_value("Employee", emp_id, snap, update_modified=False)
		self._saved_employees.clear()
		for bay_name, orig_caps in self._saved_bays.items():
			if frappe.db.exists("Service Bay", bay_name):
				frappe.db.set_value("Service Bay", bay_name, "capabilities_json", orig_caps, update_modified=False)
		self._saved_bays.clear()
		super().tearDown()

	def _snapshot_employee(self, emp_id: str) -> None:
		if emp_id in self._saved_employees or not frappe.db.exists("Employee", emp_id):
			return
		row = frappe.db.get_value(
			"Employee",
			emp_id,
			["is_shop_technician", "capabilities_json", "weekly_schedule_json"],
			as_dict=True,
		) or {}
		self._saved_employees[emp_id] = dict(row)

	def _snapshot_bay(self, bay_name: str) -> None:
		if bay_name not in self._saved_bays and frappe.db.exists("Service Bay", bay_name):
			self._saved_bays[bay_name] = frappe.db.get_value("Service Bay", bay_name, "capabilities_json")

	def _create_user_with_role(self, prefix: str, role: str) -> str:
		email = f"{prefix}_{frappe.generate_hash(length=6)}@example.com"
		frappe.get_doc({
			"doctype": "User",
			"email": email,
			"first_name": prefix,
			"last_name": "Tester",
			"enabled": 1,
			"user_type": "System User",
			"send_welcome_email": 0,
			"roles": [{"role": role}],
		}).insert(ignore_permissions=True)
		self.track("User", email)
		return email

	def _next_workday(self, offset_days: int = 12) -> str:
		shop = get_shop_settings()
		is_holiday = build_holiday_checker(shop.get("holiday_list"), min_date=today())
		cursor = add_days(getdate(today()), offset_days)
		while cursor.weekday() >= 5 or is_holiday(cursor):
			cursor = add_days(cursor, 1)
		return str(cursor)

	def _make_schedule_entry(
		self,
		*,
		scheduled_date: str,
		scheduled_time: str = "08:00:00",
		estimated_duration: int = 60,
		assigned_technician: str | None = None,
		service_bay: str | None = None,
		entry_type: str = "Tire / Quick Service",
		status: str = "Scheduled",
		assignment_locked: int = 0,
		assignment_mode: str = "Auto",
		assignment_reason: str = "",
		is_comeback: int = 0,
	):
		doc = frappe.get_doc({
			"doctype": "Schedule Entry",
			"entry_type": entry_type,
			"scheduled_date": scheduled_date,
			"scheduled_time": scheduled_time,
			"estimated_duration": estimated_duration,
			"assigned_technician": assigned_technician,
			"service_bay": service_bay or self.bay_main,
			"status": status,
			"assignment_locked": assignment_locked,
			"assignment_mode": assignment_mode,
			"assignment_reason": assignment_reason,
			"is_comeback": is_comeback,
		})
		doc.flags.ignore_validate = True
		doc.insert(ignore_permissions=True)
		if not doc.completion_date:
			doc.update_working_span()
			frappe.db.set_value(
				"Schedule Entry",
				doc.name,
				{
					"completion_date": doc.completion_date,
					"completion_time": doc.completion_time,
				},
				update_modified=False,
			)
		self.track("Schedule Entry", doc.name)
		return doc

	def test_rbac_enforcement_across_roles(self):
		"""Verify Guest & Technician are denied, Advisor gets read/lock/rebalance/record_capability, Manager gets full matrix CRUD."""
		workday = self._next_workday(14)
		se = self._make_schedule_entry(
			scheduled_date=workday,
			scheduled_time="09:00:00",
			assigned_technician=self.marcus,
		)
		self._snapshot_employee(self.marcus)

		manager = self._create_user_with_role("test_mtx_mgr", "ISM Manager")
		advisor = self._create_user_with_role("test_mtx_adv", "ISM Service Advisor")
		tech = self._create_user_with_role("test_mtx_tech", "ISM Technician")

		# 1. Guest denied everywhere
		frappe.set_user("Guest")
		for fn in (
			lambda: get_assignment_matrix(workday),
			lambda: save_matrix_cell(self.marcus, "Tires & Maintenance", 1),
			lambda: update_technician_profile(self.marcus, capabilities=["Tires & Maintenance"]),
			lambda: record_capability("technician", self.marcus, "Tires & Maintenance"),
			lambda: toggle_assignment_lock(se.name, 1),
			lambda: get_rebalance_inputs(target_date=workday),
			lambda: apply_rebalance_assignments(
				target_date=workday,
				assignments=[{"schedule_entry": se.name, "to_tech": self.elena}],
			),
		):
			with self.assertRaises(frappe.PermissionError):
				fn()

		# 2. ISM Technician denied everywhere
		frappe.set_user(tech)
		for fn in (
			lambda: get_assignment_matrix(workday),
			lambda: save_matrix_cell(self.marcus, "Tires & Maintenance", 1),
			lambda: update_technician_profile(self.marcus, capabilities=["Tires & Maintenance"]),
			lambda: record_capability("technician", self.marcus, "Tires & Maintenance"),
			lambda: toggle_assignment_lock(se.name, 1),
			lambda: get_rebalance_inputs(target_date=workday),
			lambda: apply_rebalance_assignments(
				target_date=workday,
				assignments=[{"schedule_entry": se.name, "to_tech": self.elena}],
			),
		):
			with self.assertRaises(frappe.PermissionError):
				fn()

		# 3. ISM Service Advisor: allowed read/lock/rebalance/record_capability; denied matrix/profile writes
		frappe.set_user(advisor)
		mtx = get_assignment_matrix(workday)
		self.assertTrue(mtx["ok"])
		inputs = get_rebalance_inputs(target_date=workday)
		self.assertTrue(inputs["success"])
		lock_res = toggle_assignment_lock(se.name, 1)
		self.assertTrue(lock_res["ok"])
		self.assertEqual(lock_res["assignment_locked"], 1)
		rec_res = record_capability("technician", self.marcus, "Tires & Maintenance")
		self.assertTrue(rec_res["success"])

		for write_fn in (
			lambda: save_matrix_cell(self.marcus, "Tires & Maintenance", 1),
			lambda: update_technician_profile(self.marcus, capabilities=["Tires & Maintenance"]),
		):
			with self.assertRaises(frappe.PermissionError):
				write_fn()

		# 4. ISM Manager: full CRUD allowed
		frappe.set_user(manager)
		cell_res = save_matrix_cell(self.marcus, "Tires & Maintenance", 1)
		self.assertTrue(cell_res["ok"])
		prof_res = update_technician_profile(self.marcus, is_shop_technician=1)
		self.assertTrue(prof_res["ok"])

	def test_get_assignment_matrix_contract_and_zero_hr_pii(self):
		"""get_assignment_matrix returns binary capabilities & whitelisted non-PII Employee projections."""
		workday = self._next_workday(15)
		res = get_assignment_matrix(workday)

		self.assertTrue(res["ok"])
		self.assertEqual(res["date"], workday)
		self.assertGreaterEqual(len(res["capabilities"]), 6)
		for cap in res["capabilities"]:
			self.assertIn("name", cap)
			self.assertIn("applies_to", cap)

		tech_by_emp = {t["employee"]: t for t in res["technicians"]}
		self.assertIn(self.marcus, tech_by_emp)
		self.assertIn(self.noah, tech_by_emp)

		for tech in res["technicians"]:
			self.assertFalse(set(tech.keys()) & _FORBIDDEN_HR_PII_KEYS)

		marcus_row = tech_by_emp[self.marcus]
		self.assertIn("Tires & Maintenance", marcus_row["capabilities"])
		self.assertIs(marcus_row["cells"]["Tires & Maintenance"], True)
		self.assertNotIn("High Voltage & Battery", marcus_row["capabilities"])
		self.assertIsInstance(marcus_row["weekly_schedule"], list)

	def test_save_matrix_cell_profile_shifts_and_record_capability_persistence(self):
		"""Verify binary cell toggles, weekly shift updates, and record_capability endpoint."""
		self._snapshot_employee(self.marcus)
		self._snapshot_bay(self.bay_main)

		cell_on = save_matrix_cell(self.marcus, "High Voltage & Battery", 1)
		self.assertTrue(cell_on["ok"])
		self.assertEqual(cell_on["enabled"], 1)
		self.assertIn("High Voltage & Battery", cell_on["capabilities"])

		cell_off = save_matrix_cell(self.marcus, "High Voltage & Battery", 0)
		self.assertTrue(cell_off["ok"])
		self.assertEqual(cell_off["enabled"], 0)
		self.assertNotIn("High Voltage & Battery", cell_off["capabilities"])

		with self.assertRaises(frappe.ValidationError):
			save_matrix_cell(self.marcus, "High Voltage & Battery", 3)

		schedule_json = json.dumps({
			"Monday": {
				"is_working": True,
				"start_time": "08:30",
				"end_time": "17:00",
				"break_start": "12:00",
				"break_end": "12:30",
			},
			"Saturday": {
				"is_working": False,
			},
		})
		prof_res = update_technician_profile(
			self.marcus,
			weekly_schedule=schedule_json,
		)
		self.assertTrue(prof_res["ok"])
		self.assertEqual(len(prof_res["profile"]["weekly_schedule"]), 2)
		self.assertEqual(prof_res["profile"]["weekly_schedule"][0]["start_time"], "08:30:00")

		# record_capability via agent_assignment re-export works for bay & technician
		custom_cap = f"{TEST_PREFIX}CapAPI_{frappe.generate_hash(length=5)}"
		self.track("Shop Capability", custom_cap)
		rec_bay = agent_record_capability("bay", self.bay_main, custom_cap)
		self.assertTrue(rec_bay["success"])
		self.assertIn(custom_cap, rec_bay["capabilities"])

		with self.assertRaises(frappe.ValidationError):
			record_capability("vehicle", self.bay_main, custom_cap)

	def test_rebalance_inputs_apply_and_toggle_lock(self):
		"""Verify get_rebalance_inputs, apply_rebalance_assignments, and toggle_assignment_lock end-to-end."""
		workday = self._next_workday(18)

		se1 = self._make_schedule_entry(
			scheduled_date=workday,
			scheduled_time="08:00:00",
			estimated_duration=120,
			assigned_technician=self.marcus,
			service_bay=self.bay_main,
			assignment_locked=0,
		)
		se2 = self._make_schedule_entry(
			scheduled_date=workday,
			scheduled_time="10:00:00",
			estimated_duration=120,
			assigned_technician=self.marcus,
			service_bay=self.bay_align,
			assignment_locked=0,
		)

		inputs = get_rebalance_inputs(target_date=workday, include_summary=True)
		self.assertTrue(inputs["success"])
		self.assertEqual(inputs["data"]["date"], workday)
		self.assertIn("summary_card", inputs)
		for tech in inputs["data"]["technicians"]:
			self.assertFalse(set(tech.keys()) & _FORBIDDEN_HR_PII_KEYS)
		entry_ids = {e["name"] for e in inputs["data"]["window_entries"]}
		self.assertIn(se1.name, entry_ids)
		self.assertIn(se2.name, entry_ids)

		lock_res = toggle_assignment_lock(se1.name, 1)
		self.assertTrue(lock_res["ok"])
		self.assertEqual(lock_res["assignment_locked"], 1)

		apply_res = apply_rebalance_assignments(
			target_date=workday,
			assignments=json.dumps([
				{"schedule_entry": se1.name, "to_tech": self.elena, "reason": "Locked attempt"},
				{"schedule_entry": se2.name, "to_tech": self.elena, "reason": "Balanced by Agent OS"},
			]),
			include_summary=True,
		)
		self.assertTrue(apply_res["success"])
		self.assertEqual(apply_res["data"]["applied_count"], 1)
		self.assertEqual(apply_res["data"]["skipped_count"], 1)
		self.assertEqual(apply_res["data"]["skipped"][0]["skip_reason"], "locked")
		self.assertEqual(frappe.db.get_value("Schedule Entry", se1.name, "assigned_technician"), self.marcus)
		self.assertEqual(frappe.db.get_value("Schedule Entry", se2.name, "assigned_technician"), self.elena)
		self.assertEqual(frappe.db.get_value("Schedule Entry", se2.name, "assignment_mode"), "Rebalanced")

		unlock_res = toggle_assignment_lock(se1.name, 0)
		self.assertEqual(unlock_res["assignment_locked"], 0)

	def test_cockpit_snapshot_and_view_enrichment(self):
		"""Verify get_cockpit_snapshot and build_cockpit_view expose binary capabilities, leave_conflicts, and lock/reason."""
		workday = self._next_workday(20)
		se = self._make_schedule_entry(
			scheduled_date=workday,
			scheduled_time="09:00:00",
			estimated_duration=60,
			assigned_technician=self.marcus,
			service_bay=self.bay_main,
			assignment_locked=1,
			assignment_mode="Manual Override",
			assignment_reason="Pinned by advisor for customer request",
			is_comeback=1,
		)

		snap = get_cockpit_snapshot(date=workday)
		self.assertTrue(snap["success"])
		data = snap["data"]
		self.assertIn("technician_profiles", data)
		self.assertIn("leave_conflicts", data)

		se_rows = [r for r in data["schedule_entries"] if r["name"] == se.name]
		self.assertEqual(len(se_rows), 1)
		self.assertEqual(se_rows[0]["assignment_mode"], "Manual Override")
		self.assertEqual(se_rows[0]["assignment_locked"], 1)
		self.assertEqual(se_rows[0]["assignment_reason"], "Pinned by advisor for customer request")
		self.assertEqual(se_rows[0]["is_comeback"], 1)

		view = build_cockpit_view(snap)
		tech_lanes_by_id = {lane["id"]: lane for lane in view["swimlane"]["tech_lanes"]}
		self.assertIn(self.marcus, tech_lanes_by_id)
		self.assertIn(self.noah, tech_lanes_by_id)
		marcus_lane = tech_lanes_by_id[self.marcus]
		self.assertIn("Tires & Maintenance", marcus_lane["capabilities"])

		tech_blocks = [b for b in marcus_lane["blocks"] if b["name"] == se.name]
		self.assertEqual(len(tech_blocks), 1)
		blk = tech_blocks[0]
		self.assertEqual(blk["assignment_mode"], "Manual Override")
		self.assertIs(blk["assignment_locked"], True)
		self.assertEqual(blk["assignment_reason"], "Pinned by advisor for customer request")
		self.assertIs(blk["is_comeback"], True)

	def test_agent_scheduling_enrichment(self):
		"""Verify _serialize_schedule_entry and get_tech_overview expose binary capabilities cleanly."""
		workday = self._next_workday(22)
		se1 = self._make_schedule_entry(
			scheduled_date=workday,
			scheduled_time="08:00:00",
			estimated_duration=120,
			assigned_technician=self.marcus,
			service_bay=self.bay_main,
			assignment_locked=0,
			assignment_mode="Auto",
			assignment_reason="Least-loaded qualified",
		)

		serialized = _serialize_schedule_entry(frappe.get_doc("Schedule Entry", se1.name))
		self.assertEqual(serialized["assignment_mode"], "Auto")
		self.assertEqual(serialized["assignment_locked"], 0)
		self.assertEqual(serialized["assignment_reason"], "Least-loaded qualified")

		overview_res = get_tech_overview(date=workday, include_summary=True)
		self.assertTrue(overview_res["success"])
		tech_rows = {t["employee"]: t for t in overview_res["data"].get("technicians") or []}
		self.assertIn(self.marcus, tech_rows)
		self.assertIn("Tires & Maintenance", tech_rows[self.marcus]["capabilities"])
