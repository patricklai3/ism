# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Integration tests for simplified technician assignment invariants and Agent OS rebalance APIs."""

from __future__ import annotations

import json

import frappe
from frappe.utils import add_days, cint, flt, getdate, today

from ism.api.agent_assignment import apply_rebalance_assignments, get_rebalance_inputs
from ism.scheduling.assignment import (
	on_repair_order_lock_assignments,
	plan_multi_service_split,
	select_technician_for_slot,
)
from ism.scheduling.entry_queries import build_holiday_checker
from ism.scheduling.time_utils import get_shop_settings
from ism.setup_tasks import setup_leave_custom_fields
from ism.tests.base import ISMTestCase, TEST_PREFIX


class TestTechnicianAssignment(ISMTestCase):
	"""End-to-end DB tests for lean live picker, RO lock invariant, auto-split, and Agent OS rebalance APIs."""

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		setup_leave_custom_fields()
		self.manifest = self.get_manifest()
		self.marcus = self.manifest.resolve("techs.marcus")
		self.elena = self.manifest.resolve("techs.elena")
		self.devon = self.manifest.resolve("techs.devon")
		self.noah = self.manifest.resolve("techs.noah")
		self.canonical_techs = [self.marcus, self.elena, self.devon, self.noah]
		self.bay_main = self.manifest.resolve("bays.main_lift")
		self.bay_align = self.manifest.resolve("bays.alignment")
		self.bay_hv = self.manifest.resolve("bays.hv_diagnostics")
		self._saved_settings: dict[str, object] = {}

	def tearDown(self):
		if self._saved_settings:
			settings_doc = frappe.get_single("ISM Settings")
			for key, val in self._saved_settings.items():
				setattr(settings_doc, key, val)
			settings_doc.save(ignore_permissions=True)
			self._saved_settings.clear()
		frappe.set_user("Administrator")
		super().tearDown()

	def _set_ism_settings(self, **kwargs) -> None:
		settings_doc = frappe.get_single("ISM Settings")
		for key, val in kwargs.items():
			if key not in self._saved_settings:
				self._saved_settings[key] = getattr(settings_doc, key, None)
			setattr(settings_doc, key, val)
		settings_doc.save(ignore_permissions=True)

	def _next_workdays(self, count: int = 5, start_offset: int = 10) -> list[str]:
		"""Return `count` consecutive future non-holiday weekdays (Mon-Fri)."""
		shop = get_shop_settings()
		is_holiday = build_holiday_checker(shop.get("holiday_list"), min_date=today())
		cursor = add_days(getdate(today()), start_offset)
		while True:
			days = [add_days(cursor, i) for i in range(count)]
			if all(d.weekday() < 5 and not is_holiday(d) for d in days):
				return [str(d) for d in days]
			cursor = add_days(cursor, 1)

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
		repair_order: str | None = None,
		assignment_locked: int = 0,
		is_comeback: int = 0,
		waiter_preference: str = "Drop-Off",
		required_skills: list[tuple[str, int]] | None = None,
	):
		payload = {
			"doctype": "Schedule Entry",
			"entry_type": entry_type,
			"scheduled_date": scheduled_date,
			"scheduled_time": scheduled_time,
			"estimated_duration": estimated_duration,
			"assigned_technician": assigned_technician,
			"service_bay": service_bay,
			"status": status,
			"repair_order": repair_order,
			"assignment_locked": assignment_locked,
			"is_comeback": is_comeback,
			"waiter_preference": waiter_preference,
		}
		if required_skills is not None:
			payload["required_skills_json"] = json.dumps(required_skills)
		doc = frappe.get_doc(payload)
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
			doc.reload()
		return self.track(doc)

	def _make_repair_order(
		self,
		*,
		status: str = "Draft Estimate",
		approval_status: str = "Estimating",
		manual_parts_hold: int = 0,
		services: list[dict] | None = None,
	):
		customer = self.manifest.resolve("customers.retail_1")
		vehicle = self.manifest.resolve("vehicles.veh_model3_liam")
		ro_payload = {
			"doctype": "Repair Order",
			"company": self.manifest.company,
			"customer": customer,
			"vehicle": vehicle,
			"odometer_in": 25000,
			"status": status,
			"approval_status": approval_status,
			"manual_parts_hold": manual_parts_hold,
			"services": services or [],
		}
		ro = frappe.get_doc(ro_payload)
		ro.insert(ignore_permissions=True)
		return self.track(ro)

	def _make_approved_leave(
		self,
		employee: str,
		from_date: str,
		to_date: str,
		*,
		half_day: int = 0,
		half_day_date: str | None = None,
		ism_half_day_period: str = "",
	):
		leave_type = frappe.db.get_value("Leave Type", {}, "name")
		if not leave_type:
			lt = frappe.get_doc({
				"doctype": "Leave Type",
				"leave_type_name": f"{TEST_PREFIX}Annual_{frappe.generate_hash(length=4)}",
				"allow_negative": 1,
			}).insert(ignore_permissions=True)
			self.track(lt)
			leave_type = lt.name

		doc = frappe.get_doc({
			"doctype": "Leave Application",
			"employee": employee,
			"company": self.manifest.company,
			"leave_type": leave_type,
			"from_date": from_date,
			"to_date": to_date,
			"half_day": half_day,
			"half_day_date": half_day_date or (from_date if half_day else None),
			"ism_half_day_period": ism_half_day_period,
			"status": "Approved",
			"description": f"{TEST_PREFIX}TestLeave",
		})
		doc.flags.ignore_validate = True
		doc.insert(ignore_permissions=True)
		frappe.db.set_value(
			"Leave Application",
			doc.name,
			{
				"docstatus": 1,
				"status": "Approved",
				"ism_half_day_period": ism_half_day_period,
			},
			update_modified=False,
		)
		doc.reload()
		return self.track(doc)

	def _make_custom_tech(
		self,
		suffix: str,
		*,
		assignment_tier: int = 1,
		target_load_weight: float = 1.0,
		daily_soft_cap_pct: float | None = None,
		skills: list[dict] | None = None,
		weekly_schedule: list[dict] | None = None,
	) -> tuple[str, str]:
		emp = frappe.get_doc({
			"doctype": "Employee",
			"first_name": f"{TEST_PREFIX}Tech",
			"last_name": suffix,
			"employee_name": f"{TEST_PREFIX}Tech {suffix}",
			"status": "Active",
			"gender": "Male",
			"date_of_birth": "1990-01-01",
			"date_of_joining": "2023-01-01",
			"company": self.manifest.company,
			"designation": "Technician",
			"holiday_list": self.manifest.holiday_list,
		}).insert(ignore_permissions=True)
		self.track(emp)

		prof_payload = {
			"doctype": "Technician Profile",
			"employee": emp.name,
			"is_active": 1,
			"assignment_tier": assignment_tier,
			"target_load_weight": target_load_weight,
			"skills": skills or [],
			"weekly_schedule": weekly_schedule or [],
		}
		if daily_soft_cap_pct is not None:
			prof_payload["daily_soft_cap_pct"] = daily_soft_cap_pct
		prof = frappe.get_doc(prof_payload).insert(ignore_permissions=True)
		self.track(prof)
		return emp.name, prof.name

	def _make_custom_skill(self, suffix: str, scarcity_weight: float = 1.0) -> str:
		doc = frappe.get_doc({
			"doctype": "Technician Skill",
			"skill_name": f"{TEST_PREFIX}Skill_{suffix}_{frappe.generate_hash(length=5)}",
			"is_active": 1,
			"scarcity_weight": scarcity_weight,
		}).insert(ignore_permissions=True)
		self.track(doc)
		return doc.name

	# ------------------------------------------------------------------
	# 1. Hard Feasibility Gate (skills, shifts, leaves, overlaps)
	# ------------------------------------------------------------------

	def test_hard_gate_skills_shifts_leaves_and_overlaps(self):
		"""Stage 1 enforces skill difficulty, custom weekly shifts, AM/PM half-day leave, and zero overlap."""
		target_day = self._next_workdays(count=1, start_offset=28)[0]
		day_name = [
			"Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"
		][getdate(target_day).weekday()]

		hv_res = select_technician_for_slot(
			scheduled_date=target_day,
			scheduled_time="09:00:00",
			duration_minutes=60,
			required_skills=[("High Voltage & Battery", 3)],
			candidate_employee_ids=self.canonical_techs,
		)
		self.assertEqual(hv_res["assigned_technician"], self.noah)
		self.assertEqual(hv_res["assignment_mode"], "Auto")

		skill_custom = self._make_custom_skill("ShiftGate")
		tech_late, _ = self._make_custom_tech(
			"LateStart",
			skills=[{"skill": skill_custom, "max_difficulty": 2, "skill_role": "Preferred"}],
			weekly_schedule=[{
				"day_of_week": day_name,
				"is_working_day": 1,
				"shift_start": "10:00:00",
				"shift_end": "17:00:00",
				"break_start": "12:00:00",
				"break_end": "12:30:00",
			}],
		)
		tech_off, _ = self._make_custom_tech(
			"OffDay",
			skills=[{"skill": skill_custom, "max_difficulty": 2, "skill_role": "Preferred"}],
			weekly_schedule=[{"day_of_week": day_name, "is_working_day": 0}],
		)

		early_res = select_technician_for_slot(
			scheduled_date=target_day,
			scheduled_time="08:30:00",
			duration_minutes=60,
			required_skills=[(skill_custom, 2)],
			candidate_employee_ids=[tech_late, tech_off],
		)
		self.assertIsNone(early_res["assigned_technician"])
		self.assertEqual(early_res["assignment_mode"], "Unassigned")

		ok_res = select_technician_for_slot(
			scheduled_date=target_day,
			scheduled_time="10:00:00",
			duration_minutes=60,
			required_skills=[(skill_custom, 2)],
			candidate_employee_ids=[tech_late, tech_off],
		)
		self.assertEqual(ok_res["assigned_technician"], tech_late)

		self._make_approved_leave(
			tech_late,
			target_day,
			target_day,
			half_day=1,
			half_day_date=target_day,
			ism_half_day_period="AM",
		)
		am_blocked = select_technician_for_slot(
			scheduled_date=target_day,
			scheduled_time="10:00:00",
			duration_minutes=60,
			required_skills=[(skill_custom, 2)],
			candidate_employee_ids=[tech_late],
		)
		self.assertIsNone(am_blocked["assigned_technician"])

		pm_allowed = select_technician_for_slot(
			scheduled_date=target_day,
			scheduled_time="13:00:00",
			duration_minutes=60,
			required_skills=[(skill_custom, 2)],
			candidate_employee_ids=[tech_late],
		)
		self.assertEqual(pm_allowed["assigned_technician"], tech_late)

		existing = self._make_schedule_entry(
			scheduled_date=target_day,
			scheduled_time="13:00:00",
			estimated_duration=60,
			assigned_technician=tech_late,
		)
		overlap_res = select_technician_for_slot(
			scheduled_date=target_day,
			scheduled_time="13:30:00",
			duration_minutes=60,
			required_skills=[(skill_custom, 2)],
			candidate_employee_ids=[tech_late],
		)
		self.assertIsNone(overlap_res["assigned_technician"])

		reschedule_self = select_technician_for_slot(
			scheduled_date=target_day,
			scheduled_time="13:30:00",
			duration_minutes=60,
			required_skills=[(skill_custom, 2)],
			candidate_employee_ids=[tech_late],
			exclude_entry=existing.name,
		)
		self.assertEqual(reschedule_self["assigned_technician"], tech_late)

	# ------------------------------------------------------------------
	# 2. Deterministic Least-Loaded Picker (Primary before Backup)
	# ------------------------------------------------------------------

	def test_deterministic_least_loaded_picker_and_primary_vs_backup(self):
		"""Live picker prefers Primary over Backup, ranks by same-day booked minutes, then employee ID."""
		target_day = self._next_workdays(count=1, start_offset=35)[0]
		skill = self._make_custom_skill("LeastLoaded")

		tech_a, _ = self._make_custom_tech(
			"LL_A",
			skills=[{"skill": skill, "max_difficulty": 2, "skill_role": "Standard"}],
		)
		tech_b, _ = self._make_custom_tech(
			"LL_B",
			skills=[{"skill": skill, "max_difficulty": 2, "skill_role": "Preferred"}],
		)
		tech_bkp, _ = self._make_custom_tech(
			"LL_Backup",
			skills=[{"skill": skill, "max_difficulty": 2, "skill_role": "Backup"}],
		)

		# Give tech_a 120m booked on target_day -> tech_b (0m) wins over tech_a (120m) and tech_bkp (Backup)
		self._make_schedule_entry(
			scheduled_date=target_day,
			scheduled_time="08:00:00",
			estimated_duration=120,
			assigned_technician=tech_a,
			service_bay=self.bay_main,
		)
		pick1 = select_technician_for_slot(
			scheduled_date=target_day,
			scheduled_time="10:30:00",
			duration_minutes=60,
			required_skills=[(skill, 2)],
			candidate_employee_ids=[tech_a, tech_b, tech_bkp],
		)
		self.assertEqual(pick1["assigned_technician"], tech_b)
		self.assertEqual(pick1["reason_details"]["role_group"], "Primary")
		self.assertEqual(pick1["reason_details"]["day_minutes"], 0)

		# Book tech_b for 120m at 10:30 too -> both primary busy at 10:30, Backup wins
		self._make_schedule_entry(
			scheduled_date=target_day,
			scheduled_time="10:30:00",
			estimated_duration=60,
			assigned_technician=tech_b,
			service_bay=self.bay_align,
		)
		self._make_schedule_entry(
			scheduled_date=target_day,
			scheduled_time="10:30:00",
			estimated_duration=60,
			assigned_technician=tech_a,
			service_bay=self.bay_hv,
		)
		pick_backup = select_technician_for_slot(
			scheduled_date=target_day,
			scheduled_time="10:30:00",
			duration_minutes=60,
			required_skills=[(skill, 2)],
			candidate_employee_ids=[tech_a, tech_b, tech_bkp],
		)
		self.assertEqual(pick_backup["assigned_technician"], tech_bkp)
		self.assertEqual(pick_backup["reason_details"]["role_group"], "Backup")

	# ------------------------------------------------------------------
	# 3. Sticky Continuity & Bypass
	# ------------------------------------------------------------------

	def test_sticky_continuity_all_three_rules_and_bypass_when_unqualified(self):
		"""Sticky Continuity prioritizes Comeback > Parts-Hold > Diagnostic->Repair, bypassing if unqualified."""
		days = self._next_workdays(count=2, start_offset=49)
		day0, day1 = days[0], days[1]

		self._make_schedule_entry(
			scheduled_date=day1,
			scheduled_time="14:00:00",
			estimated_duration=180,
			assigned_technician=self.marcus,
			status="Scheduled",
		)

		cb_res = select_technician_for_slot(
			scheduled_date=day1,
			scheduled_time="09:00:00",
			duration_minutes=60,
			required_skills=[("Tires & Maintenance", 1)],
			is_comeback=True,
			original_technician=self.marcus,
			candidate_employee_ids=[self.marcus, self.devon],
		)
		self.assertEqual(cb_res["assigned_technician"], self.marcus)
		self.assertEqual(cb_res["assignment_mode"], "Sticky Continuity")
		self.assertEqual(cb_res["reason_details"]["sticky_type"], "comeback")

		ro_parts = self._make_repair_order(
			status="Waiting on Parts",
			manual_parts_hold=1,
			services=[{
				"service_title": "Brake Overhaul",
				"status": "Approved",
				"labor_hours": 2.0,
				"required_skill": "Brakes & Suspension",
				"difficulty_level": 2,
				"assigned_technician": self.marcus,
			}],
		)
		self._make_schedule_entry(
			scheduled_date=day0,
			scheduled_time="15:00:00",
			estimated_duration=60,
			assigned_technician=self.marcus,
			repair_order=ro_parts.name,
			entry_type="Repair",
			status="Completed",
		)
		ph_res = select_technician_for_slot(
			scheduled_date=day1,
			scheduled_time="10:00:00",
			duration_minutes=60,
			required_skills=[("Brakes & Suspension", 2)],
			repair_order=ro_parts.name,
			candidate_employee_ids=[self.marcus, self.devon],
		)
		self.assertEqual(ph_res["assigned_technician"], self.marcus)
		self.assertEqual(ph_res["assignment_mode"], "Sticky Continuity")
		self.assertEqual(ph_res["reason_details"]["sticky_type"], "parts_hold_resume")

		ro_diag = self._make_repair_order(
			status="Authorized - In Progress",
			services=[{
				"service_title": "Brake Repair",
				"status": "Approved",
				"labor_hours": 1.5,
				"required_skill": "Brakes & Suspension",
				"difficulty_level": 2,
			}],
		)
		self._make_schedule_entry(
			scheduled_date=day0,
			scheduled_time="16:00:00",
			estimated_duration=60,
			assigned_technician=self.marcus,
			repair_order=ro_diag.name,
			entry_type="Diagnostic",
			status="Completed",
		)
		diag_res = select_technician_for_slot(
			scheduled_date=day1,
			scheduled_time="11:00:00",
			duration_minutes=60,
			required_skills=[("Brakes & Suspension", 2)],
			repair_order=ro_diag.name,
			candidate_employee_ids=[self.marcus, self.devon],
		)
		self.assertEqual(diag_res["assigned_technician"], self.marcus)
		self.assertEqual(diag_res["assignment_mode"], "Sticky Continuity")
		self.assertEqual(diag_res["reason_details"]["sticky_type"], "diagnostic_followup")

		bypass_res = select_technician_for_slot(
			scheduled_date=day1,
			scheduled_time="13:00:00",
			duration_minutes=60,
			required_skills=[("High Voltage & Battery", 3)],
			repair_order=ro_diag.name,
			candidate_employee_ids=[self.marcus, self.noah],
		)
		self.assertEqual(bypass_res["assigned_technician"], self.noah)
		self.assertEqual(bypass_res["assignment_mode"], "Auto")
		self.assertTrue(bypass_res["reason_details"]["sticky_bypassed"])

	# ------------------------------------------------------------------
	# 4. Multi-Service RO Auto-Split
	# ------------------------------------------------------------------

	def test_multi_service_ro_auto_split(self):
		"""Detects needs_split=True when no single active tech holds union of skills, and partitions minimally."""
		target_day = self._next_workdays(count=1, start_offset=56)[0]
		skill_a = self._make_custom_skill("SplitAlpha")
		skill_b = self._make_custom_skill("SplitBeta")

		tech_a, _ = self._make_custom_tech(
			"SpecA",
			skills=[{"skill": skill_a, "max_difficulty": 3, "skill_role": "Preferred"}],
		)
		tech_b, _ = self._make_custom_tech(
			"SpecB",
			skills=[{"skill": skill_b, "max_difficulty": 3, "skill_role": "Preferred"}],
		)

		ro = self._make_repair_order(
			services=[
				{
					"service_title": "Alpha Calibration",
					"status": "Approved",
					"labor_hours": 1.0,
					"required_skill": skill_a,
					"difficulty_level": 2,
				},
				{
					"service_title": "Beta Calibration",
					"status": "Approved",
					"labor_hours": 1.5,
					"required_skill": skill_b,
					"difficulty_level": 2,
				},
			]
		)

		sel = select_technician_for_slot(
			scheduled_date=target_day,
			scheduled_time="09:00:00",
			duration_minutes=150,
			repair_order=ro.name,
		)
		self.assertIsNone(sel["assigned_technician"])
		self.assertEqual(sel["assignment_mode"], "Unassigned")
		self.assertTrue(sel["needs_split"])

		groups = plan_multi_service_split(ro.name)
		self.assertEqual(len(groups), 2)
		self.assertTrue(all(g["assignable"] for g in groups))
		self.assertEqual(set(groups[0]["qualified_technicians"] + groups[1]["qualified_technicians"]), {tech_a, tech_b})
		all_svc_names = {s.name for s in ro.services}
		grouped_svc_names = {n for g in groups for n in g["service_names"]}
		self.assertEqual(grouped_svc_names, all_svc_names)

	# ------------------------------------------------------------------
	# 5. RO Lock Invariant
	# ------------------------------------------------------------------

	def test_on_repair_order_lock_assignments(self):
		"""RO authorization / check-in locks linked unlocked Schedule Entries."""
		target_day = self._next_workdays(count=1, start_offset=60)[0]
		ro = self._make_repair_order(status="Draft Estimate", approval_status="Estimating")
		se = self._make_schedule_entry(
			scheduled_date=target_day,
			scheduled_time="09:00:00",
			estimated_duration=60,
			assigned_technician=self.marcus,
			service_bay=self.bay_main,
			repair_order=ro.name,
			assignment_locked=0,
		)
		on_repair_order_lock_assignments(ro)
		se.reload()
		self.assertEqual(cint(se.assignment_locked), 0)

		ro.status = "Checked In"
		on_repair_order_lock_assignments(ro)
		se.reload()
		self.assertEqual(cint(se.assignment_locked), 1)

	# ------------------------------------------------------------------
	# 6. Batched Agent OS Rebalance Inputs & Write-Back APIs
	# ------------------------------------------------------------------

	def test_get_rebalance_inputs_and_apply_rebalance_assignments_invariants(self):
		"""Verify get_rebalance_inputs payload and apply_rebalance_assignments lock/skill/leave/overlap invariants."""
		days = self._next_workdays(count=2, start_offset=65)
		target_day, other_day = days[0], days[1]
		past_day = str(add_days(getdate(today()), -2))

		ro = self._make_repair_order(
			status="Waiting on Parts",
			manual_parts_hold=1,
			services=[{
				"service_title": "Brake Pad Service",
				"status": "Approved",
				"labor_hours": 2.5,
				"required_skill": "Brakes & Suspension",
				"difficulty_level": 2,
				"assigned_technician": self.marcus,
			}],
		)
		svc_name = ro.services[0].name

		se_valid = self._make_schedule_entry(
			scheduled_date=target_day,
			scheduled_time="08:00:00",
			estimated_duration=120,
			assigned_technician=self.marcus,
			service_bay=self.bay_main,
			repair_order=ro.name,
			assignment_locked=0,
			required_skills=[("Brakes & Suspension", 2)],
		)
		frappe.db.set_value(
			"Repair Order Service",
			svc_name,
			{"schedule_entry": se_valid.name, "assigned_technician": self.marcus},
			update_modified=False,
		)

		se_locked = self._make_schedule_entry(
			scheduled_date=target_day,
			scheduled_time="10:30:00",
			estimated_duration=60,
			assigned_technician=self.marcus,
			service_bay=self.bay_align,
			assignment_locked=1,
			required_skills=[("Brakes & Suspension", 2)],
		)
		se_hv = self._make_schedule_entry(
			scheduled_date=target_day,
			scheduled_time="13:00:00",
			estimated_duration=60,
			assigned_technician=self.noah,
			service_bay=self.bay_hv,
			assignment_locked=0,
			required_skills=[("High Voltage & Battery", 3)],
		)
		se_comeback = self._make_schedule_entry(
			scheduled_date=target_day,
			scheduled_time="14:30:00",
			estimated_duration=60,
			assigned_technician=self.elena,
			service_bay=self.bay_main,
			assignment_locked=0,
			is_comeback=1,
		)
		se_other_day = self._make_schedule_entry(
			scheduled_date=other_day,
			scheduled_time="09:00:00",
			estimated_duration=60,
			assigned_technician=self.marcus,
			service_bay=self.bay_main,
			assignment_locked=0,
		)

		# Give devon full-day leave on target_day
		self._make_approved_leave(self.devon, target_day, target_day)

		# 1. get_rebalance_inputs returns complete batched payload
		res_in = get_rebalance_inputs(target_date=target_day, fairness_window_days=7)
		self.assertTrue(res_in["success"])
		data = res_in["data"]
		self.assertEqual(data["date"], target_day)
		self.assertGreaterEqual(len(data["skills"]), 6)
		self.assertGreaterEqual(len(data["technicians"]), 4)
		entries_by_name = {e["name"]: e for e in data["window_entries"]}
		self.assertIn(se_valid.name, entries_by_name)
		self.assertAlmostEqual(flt(entries_by_name[se_valid.name]["frt_hours"]), 2.5, places=2)
		self.assertAlmostEqual(flt(entries_by_name[se_comeback.name]["frt_hours"]), 0.0, places=2)
		self.assertIn(ro.name, data["ro_context"])
		self.assertEqual(data["ro_context"][ro.name]["manual_parts_hold"], 1)

		# 2. Past date rejected
		with self.assertRaises(frappe.ValidationError):
			apply_rebalance_assignments(
				target_date=past_day,
				assignments=[{"schedule_entry": se_valid.name, "to_tech": self.elena}],
			)

		# 3. apply_rebalance_assignments enforces all hard invariants and preserves bay/time
		res_apply = apply_rebalance_assignments(
			target_date=target_day,
			assignments=[
				{"schedule_entry": se_valid.name, "to_tech": self.elena, "reason": "Move valid entry"},
				{"schedule_entry": se_locked.name, "to_tech": self.elena, "reason": "Locked entry"},
				{"schedule_entry": se_hv.name, "to_tech": self.marcus, "reason": "Unqualified tech"},
				{"schedule_entry": se_comeback.name, "to_tech": self.devon, "reason": "Tech on leave"},
				{"schedule_entry": se_other_day.name, "to_tech": self.elena, "reason": "Wrong date"},
			],
		)
		self.assertTrue(res_apply["success"])
		self.assertEqual(res_apply["data"]["applied_count"], 1)
		self.assertEqual(res_apply["data"]["skipped_count"], 4)

		skip_reasons = {s["schedule_entry"]: s["skip_reason"] for s in res_apply["data"]["skipped"]}
		self.assertEqual(skip_reasons[se_locked.name], "locked")
		self.assertEqual(skip_reasons[se_hv.name], "unqualified")
		self.assertEqual(skip_reasons[se_comeback.name], "shift_or_leave_conflict")
		self.assertEqual(skip_reasons[se_other_day.name], "wrong_date")

		# Valid entry updated, bay & time untouched, RO Service synced
		se_valid.reload()
		self.assertEqual(se_valid.assigned_technician, self.elena)
		self.assertEqual(se_valid.assignment_mode, "Rebalanced")
		self.assertEqual(se_valid.service_bay, self.bay_main)
		self.assertEqual(str(se_valid.scheduled_time), "8:00:00" if str(se_valid.scheduled_time) == "8:00:00" else "08:00:00")
		self.assertEqual(
			frappe.db.get_value("Repair Order Service", svc_name, "assigned_technician"),
			self.elena,
		)
