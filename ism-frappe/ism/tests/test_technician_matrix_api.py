# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Wave 3B tests for Technician Assignment Matrix REST API, Cockpit View enrichment, and Agent Scheduling tools."""

from __future__ import annotations

import json

import frappe
from frappe.utils import add_days, cint, flt, getdate, today

from ism.api.agent_assignment import apply_rebalance_assignments, get_rebalance_inputs
from ism.api.agent_monitoring import get_cockpit_snapshot
from ism.api.agent_scheduling import (
	_serialize_schedule_entry,
	get_tech_overview,
)
from ism.api.technician_matrix import (
	get_assignment_matrix,
	save_matrix_cell,
	toggle_assignment_lock,
	update_technician_profile,
)
from ism.board.cockpit_view import build_cockpit_view
from ism.scheduling.entry_queries import build_holiday_checker
from ism.scheduling.time_utils import get_shop_settings
from ism.tests.base import ISMTestCase


class TestTechnicianMatrixAPI(ISMTestCase):
	"""Integration tests for technician_matrix.py, cockpit_view/agent_monitoring enrichment, and agent_scheduling."""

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
		self._saved_profiles: dict[str, dict[str, object]] = {}

	def tearDown(self):
		frappe.set_user("Administrator")
		# Restore any mutated Technician Profiles
		for emp_id, snap in self._saved_profiles.items():
			if frappe.db.exists("Technician Profile", emp_id):
				doc = frappe.get_doc("Technician Profile", emp_id)
				doc.assignment_tier = snap["assignment_tier"]
				doc.target_load_weight = snap["target_load_weight"]
				doc.daily_soft_cap_pct = snap["daily_soft_cap_pct"]
				doc.set("skills", snap["skills"])
				doc.set("weekly_schedule", snap["weekly_schedule"])
				doc.save(ignore_permissions=True)
		self._saved_profiles.clear()

		super().tearDown()

	def _snapshot_profile(self, emp_id: str) -> None:
		if emp_id in self._saved_profiles or not frappe.db.exists("Technician Profile", emp_id):
			return
		doc = frappe.get_doc("Technician Profile", emp_id)
		self._saved_profiles[emp_id] = {
			"assignment_tier": doc.assignment_tier,
			"target_load_weight": doc.target_load_weight,
			"daily_soft_cap_pct": doc.daily_soft_cap_pct,
			"skills": [
				{
					"skill": r.skill,
					"max_difficulty": r.max_difficulty,
					"skill_role": r.skill_role,
				}
				for r in (doc.skills or [])
			],
			"weekly_schedule": [
				{
					"day_of_week": r.day_of_week,
					"is_working_day": r.is_working_day,
					"shift_start": r.shift_start,
					"shift_end": r.shift_end,
					"break_start": r.break_start,
					"break_end": r.break_end,
				}
				for r in (doc.weekly_schedule or [])
			],
		}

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
		entry_type: str = "Maintenance",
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
		"""Verify Guest & Technician are denied, Advisor gets read/lock/agent-rebalance, Manager gets full matrix CRUD."""
		workday = self._next_workday(14)
		se = self._make_schedule_entry(
			scheduled_date=workday,
			scheduled_time="09:00:00",
			assigned_technician=self.marcus,
		)
		self._snapshot_profile(self.marcus)

		manager = self._create_user_with_role("test_mtx_mgr", "ISM Manager")
		advisor = self._create_user_with_role("test_mtx_adv", "ISM Service Advisor")
		tech = self._create_user_with_role("test_mtx_tech", "ISM Technician")

		# 1. Guest denied everywhere
		frappe.set_user("Guest")
		for fn in (
			lambda: get_assignment_matrix(workday),
			lambda: save_matrix_cell(self.marcus, "Tires & Maintenance", 2, "Standard"),
			lambda: update_technician_profile(self.marcus, assignment_tier=2),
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
			lambda: save_matrix_cell(self.marcus, "Tires & Maintenance", 2, "Standard"),
			lambda: update_technician_profile(self.marcus, assignment_tier=2),
			lambda: toggle_assignment_lock(se.name, 1),
			lambda: get_rebalance_inputs(target_date=workday),
			lambda: apply_rebalance_assignments(
				target_date=workday,
				assignments=[{"schedule_entry": se.name, "to_tech": self.elena}],
			),
		):
			with self.assertRaises(frappe.PermissionError):
				fn()

		# 3. ISM Service Advisor: allowed read/lock/agent-rebalance; denied matrix/profile writes
		frappe.set_user(advisor)
		mtx = get_assignment_matrix(workday)
		self.assertTrue(mtx["ok"])
		inputs = get_rebalance_inputs(target_date=workday)
		self.assertTrue(inputs["success"])
		lock_res = toggle_assignment_lock(se.name, 1)
		self.assertTrue(lock_res["ok"])
		self.assertEqual(lock_res["assignment_locked"], 1)

		for write_fn in (
			lambda: save_matrix_cell(self.marcus, "Tires & Maintenance", 2, "Standard"),
			lambda: update_technician_profile(self.marcus, assignment_tier=2),
		):
			with self.assertRaises(frappe.PermissionError):
				write_fn()

		# 4. ISM Manager: full CRUD allowed
		frappe.set_user(manager)
		cell_res = save_matrix_cell(self.marcus, "Tires & Maintenance", 3, "Preferred")
		self.assertTrue(cell_res["ok"])
		prof_res = update_technician_profile(self.marcus, assignment_tier=1, target_load_weight=1.0)
		self.assertTrue(prof_res["ok"])

	def test_get_assignment_matrix_contract(self):
		"""Verify get_assignment_matrix returns skills and technician profiles without legacy policy/fairness keys."""
		workday = self._next_workday(15)
		res = get_assignment_matrix(workday)

		self.assertTrue(res["ok"])
		self.assertEqual(res["date"], workday)
		self.assertNotIn("policy", res)

		self.assertGreaterEqual(len(res["skills"]), 6)
		for sk in res["skills"]:
			self.assertIn("name", sk)
			self.assertIn("scarcity_weight", sk)
			self.assertIn("description", sk)

		tech_by_emp = {t["employee"]: t for t in res["technicians"]}
		self.assertIn(self.marcus, tech_by_emp)
		self.assertIn(self.noah, tech_by_emp)

		marcus_row = tech_by_emp[self.marcus]
		self.assertEqual(marcus_row["assignment_tier"], 1)
		self.assertNotIn("fairness", marcus_row)
		self.assertIn("Tires & Maintenance", marcus_row["cells"])
		self.assertEqual(
			set(marcus_row["cells"]["Tires & Maintenance"].keys()),
			{"max_difficulty", "skill_role"},
		)
		self.assertIsInstance(marcus_row["weekly_schedule"], list)

	def test_save_matrix_cell_and_profile_persistence(self):
		"""Verify matrix cell writes, profile/shift updates, and validation errors."""
		self._snapshot_profile(self.marcus)

		cell_res = save_matrix_cell(self.marcus, "High Voltage & Battery", 2, "Backup")
		self.assertTrue(cell_res["ok"])
		self.assertEqual(cell_res["cell"], {"max_difficulty": 2, "skill_role": "Backup"})

		with self.assertRaises(frappe.ValidationError):
			save_matrix_cell(self.marcus, "High Voltage & Battery", 4, "Standard")
		with self.assertRaises(frappe.ValidationError):
			save_matrix_cell(self.marcus, "High Voltage & Battery", 2, "InvalidRole")

		schedule_json = json.dumps([
			{
				"day_of_week": "Monday",
				"is_working_day": 1,
				"shift_start": "08:30",
				"shift_end": "17:00",
				"break_start": "12:00",
				"break_end": "12:30",
			},
			{
				"day_of_week": "Saturday",
				"is_working_day": 0,
			},
		])
		prof_res = update_technician_profile(
			self.marcus,
			assignment_tier=2,
			target_load_weight=0.75,
			daily_soft_cap_pct=80.0,
			weekly_schedule=schedule_json,
		)
		self.assertTrue(prof_res["ok"])
		self.assertEqual(prof_res["profile"]["assignment_tier"], 2)
		self.assertAlmostEqual(flt(prof_res["profile"]["target_load_weight"]), 0.75, places=2)
		self.assertAlmostEqual(flt(prof_res["profile"]["daily_soft_cap_pct"]), 80.0, places=1)
		self.assertEqual(len(prof_res["profile"]["weekly_schedule"]), 2)
		self.assertEqual(prof_res["profile"]["weekly_schedule"][0]["shift_start"], "08:30:00")

		cleared_res = update_technician_profile(self.marcus, daily_soft_cap_pct="")
		self.assertIsNone(cleared_res["profile"]["daily_soft_cap_pct"])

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
		entry_ids = {e["name"] for e in inputs["data"]["window_entries"]}
		self.assertIn(se1.name, entry_ids)
		self.assertIn(se2.name, entry_ids)

		# Lock se1 via toggle_assignment_lock -> apply_rebalance_assignments must skip se1 and update se2
		lock_res = toggle_assignment_lock(se1.name, 1)
		self.assertTrue(lock_res["ok"])
		self.assertEqual(lock_res["assignment_locked"], 1)
		self.assertEqual(cint(frappe.db.get_value("Schedule Entry", se1.name, "assignment_locked")), 1)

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
		self.assertEqual(cint(frappe.db.get_value("Schedule Entry", se1.name, "assignment_locked")), 0)

	def test_cockpit_snapshot_and_view_enrichment(self):
		"""Verify get_cockpit_snapshot and build_cockpit_view expose tiers, leave_conflicts, and block lock/reason."""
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
		self.assertNotIn("assignment_policy_mode", data)
		self.assertNotIn("fairness_ledger", data)
		self.assertIn("technician_profiles", data)
		self.assertIn("leave_conflicts", data)

		se_rows = [r for r in data["schedule_entries"] if r["name"] == se.name]
		self.assertEqual(len(se_rows), 1)
		self.assertEqual(se_rows[0]["assignment_mode"], "Manual Override")
		self.assertEqual(se_rows[0]["assignment_locked"], 1)
		self.assertEqual(se_rows[0]["assignment_reason"], "Pinned by advisor for customer request")
		self.assertEqual(se_rows[0]["is_comeback"], 1)

		view = build_cockpit_view(snap)
		self.assertNotIn("assignment_policy_mode", view)
		self.assertNotIn("assignment_policy_mode", view["swimlane"])

		tech_lanes_by_id = {lane["id"]: lane for lane in view["swimlane"]["tech_lanes"]}
		self.assertIn(self.marcus, tech_lanes_by_id)
		self.assertIn(self.noah, tech_lanes_by_id)
		marcus_lane = tech_lanes_by_id[self.marcus]
		self.assertEqual(marcus_lane["assignment_tier"], 1)
		self.assertEqual(marcus_lane["tier_label"], "Workhorse")
		self.assertNotIn("fairness_load_pct", marcus_lane)

		noah_lane = tech_lanes_by_id[self.noah]
		self.assertEqual(noah_lane["assignment_tier"], 2)
		self.assertEqual(noah_lane["tier_label"], "Buffer")

		tech_blocks = [b for b in marcus_lane["blocks"] if b["name"] == se.name]
		self.assertEqual(len(tech_blocks), 1)
		blk = tech_blocks[0]
		self.assertEqual(blk["assignment_mode"], "Manual Override")
		self.assertIs(blk["assignment_locked"], True)
		self.assertEqual(blk["assignment_reason"], "Pinned by advisor for customer request")
		self.assertIs(blk["is_comeback"], True)

		bay_blocks = [
			b
			for lane in view["swimlane"]["bay_lanes"]
			for b in lane["blocks"]
			if b["name"] == se.name
		]
		self.assertEqual(len(bay_blocks), 1)
		self.assertIs(bay_blocks[0]["assignment_locked"], True)
		self.assertEqual(bay_blocks[0]["assignment_mode"], "Manual Override")

	def test_agent_scheduling_enrichment(self):
		"""Verify _serialize_schedule_entry and get_tech_overview expose tier metadata without legacy fairness ledger."""
		workday = self._next_workday(22)
		se1 = self._make_schedule_entry(
			scheduled_date=workday,
			scheduled_time="08:00:00",
			estimated_duration=120,
			assigned_technician=self.marcus,
			service_bay=self.bay_main,
			assignment_locked=0,
			assignment_mode="Auto",
			assignment_reason="Least-loaded Primary qualified",
		)

		serialized = _serialize_schedule_entry(frappe.get_doc("Schedule Entry", se1.name))
		self.assertEqual(serialized["assignment_mode"], "Auto")
		self.assertEqual(serialized["assignment_locked"], 0)
		self.assertEqual(serialized["assignment_reason"], "Least-loaded Primary qualified")

		overview_res = get_tech_overview(date=workday, include_summary=True)
		self.assertTrue(overview_res["success"])
		self.assertNotIn("fairness_ledger", overview_res["data"])
		self.assertNotIn("assignment_policy_mode", overview_res["data"])
		tech_rows = {t["employee"]: t for t in overview_res["data"].get("technicians") or []}
		self.assertIn(self.marcus, tech_rows)
		self.assertEqual(tech_rows[self.marcus]["tier_label"], "Workhorse")
		self.assertNotIn("fairness_load_pct", tech_rows[self.marcus])
