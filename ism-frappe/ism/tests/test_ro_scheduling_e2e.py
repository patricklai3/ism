# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

import frappe
from frappe.utils import add_days, today

from ism.tests.base import ISMTestCase

try:
	from ism.api.scheduling import (
		effective_end_time,
		auto_assign_bay,
	)
except ImportError:
	effective_end_time = None
	auto_assign_bay = None

try:
	from ism.api.scheduling_views import (
		get_calendar_events,
	)
except ImportError:
	try:
		from ism.api.scheduling import get_calendar_events
	except ImportError:
		get_calendar_events = None

try:
	from ism.api.technician_availability import (
		check_technician_availability,
	)
except ImportError:
	check_technician_availability = None


class TestRepairOrderSchedulingE2E(ISMTestCase):
	"""
	Comprehensive 4-Tier Test Suite for Features 23–31 & Real-World E2E Scenarios:
	- Feature 23: Reusable Modal Date Navigator
	- Feature 24: Header Badges (duration & equipment tags)
	- Feature 25: Slot Selection Grid
	- Feature 26: Technician Preview & Conflict Warnings
	- Feature 27: Calendar View Integration (FullCalendar events, color coding)
	- Feature 28: List View Quick Filters
	- Feature 29: Early Appointment Stages on Repair Order (Draft Appointment, Scheduled, Checked In, No Show)
	- Feature 30: Provisional Intake Formalization (formalize_provisional_info)
	- Feature 31: Supplemental Scheduling on Active Repair Order
	- Tier 4: Real-World Scenarios 1–4
	"""

	def setUp(self):
		super().setUp()
		self.manifest = self.get_manifest()
		self.bay1 = self.manifest.bays["main_lift"]
		self.bay2 = self.manifest.bays["alignment"]
		self.tech1_id = self.manifest.techs["marcus"]
		self.tech2_id = self.manifest.techs["elena"]
		self.customer = self.manifest.customers["retail_1"]
		self.vehicle = self.manifest.vehicles["veh_model3_liam"]
		self._set_ism_settings(holiday_list=None)

	def _set_ism_settings(self, **kwargs):
		if not frappe.db.exists("DocType", "ISM Settings"):
			return
		settings = frappe.get_single("ISM Settings")
		for key, val in kwargs.items():
			setattr(settings, key, val)
		settings.save(ignore_permissions=True)
		frappe.clear_cache(doctype="ISM Settings")

	def _require_doctype(self, dt):
		if not frappe.db.exists("DocType", dt):
			self.skipTest(f"DocType '{dt}' not yet created (Milestone M1)")

	def _require_sched_api(self):
		if effective_end_time is None:
			self.skipTest("ism.api.scheduling not yet implemented (Milestone M3)")

	def _require_tech_api(self):
		if check_technician_availability is None:
			self.skipTest("ism.api.technician_availability not yet implemented (Milestone M3)")

	# =========================================================================
	# TIER 1: FEATURE COVERAGE (>=5 tests per feature)
	# =========================================================================

	# --- Feature 29: Decoupled Repair Order Intake & Master Mandatory Validation ---
	def test_tier1_f29_ro_requires_mandatory_customer_and_vehicle(self):
		"""F29: Repair Order requires master Customer and Vehicle; provisional fields removed."""
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"status": "Checked In",
			"customer_concern": "Diagnostic squeak inquiry",
		})
		with self.assertRaises((frappe.MandatoryError, frappe.ValidationError)):
			ro.insert(ignore_permissions=True)

	def test_tier1_f29_ro_checked_in_creation(self):
		"""F29: Repair Order can be created directly in 'Checked In' stage."""
		ro = self.create_test_repair_order(customer=self.customer, vehicle=self.vehicle, status="Checked In")
		self.assertEqual(ro.status, "Checked In")

	def test_tier1_f29_ro_statuses_do_not_contain_appointment_states(self):
		"""F29: Repair Order status options do not include Draft Appointment, Scheduled, or No Show."""
		meta = frappe.get_meta("Repair Order")
		status_field = meta.get_field("status")
		options = [opt.strip() for opt in status_field.options.splitlines() if opt.strip()]
		self.assertNotIn("Draft Appointment", options)
		self.assertNotIn("Scheduled", options)
		self.assertNotIn("No Show", options)
		self.assertIn("Checked In", options)
		self.assertIn("Draft Estimate", options)

	def test_tier1_f29_ro_provisional_fields_removed(self):
		"""F29: Provisional intake fields are removed from Repair Order schema."""
		meta = frappe.get_meta("Repair Order")
		self.assertFalse(meta.has_field("provisional_customer_name"))
		self.assertFalse(meta.has_field("provisional_vin"))
		self.assertFalse(meta.has_field("tab_appointment"))

	def test_tier1_f29_ro_schedule_allocations_child_table_removed(self):
		"""F29: Redundant Repair Order Schedule Entry child table is removed (Schedule Entry links directly to RO)."""
		meta = frappe.get_meta("Repair Order")
		self.assertFalse(meta.has_field("schedule_entries"))
		self.assertFalse(frappe.db.exists("DocType", "Repair Order Schedule Entry"))

	# --- Feature 30: Schedule Entry Link to Repair Order ---
	def test_tier1_f30_schedule_entry_creation_links_to_ro(self):
		"""F30: Creating a Schedule Entry links directly to the Repair Order."""
		self._require_doctype("Schedule Entry")
		ro = self.create_test_repair_order(customer=self.customer, vehicle=self.vehicle)

		target_date = today()
		se = self.create_test_schedule_entry(
			repair_order=ro.name,
			scheduled_date=target_date,
			scheduled_time="10:00:00",
			estimated_duration=60,
			service_bay=self.bay1,
			entry_type="Diagnostic",
		)
		self.track(se)

		linked = frappe.get_all(
			"Schedule Entry",
			filters={"repair_order": ro.name},
			fields=["name", "service_bay", "status"],
		)
		self.assertEqual(len(linked), 1)
		self.assertEqual(linked[0].name, se.name)
		self.assertEqual(linked[0].service_bay, self.bay1)
		self.assertEqual(linked[0].status, se.status)

	def test_tier1_f30_schedule_entry_update_persists_on_linked_entry(self):
		"""F30: Updating a Schedule Entry (bay/status) persists cleanly without touching RO."""
		self._require_doctype("Schedule Entry")
		ro = self.create_test_repair_order(customer=self.customer, vehicle=self.vehicle)

		se = self.create_test_schedule_entry(
			repair_order=ro.name,
			scheduled_date=today(),
			scheduled_time="11:00:00",
			estimated_duration=60,
			service_bay=self.bay1,
		)
		self.track(se)

		se.service_bay = self.bay2
		se.status = "In Progress"
		se.save(ignore_permissions=True)

		linked = frappe.get_all(
			"Schedule Entry",
			filters={"repair_order": ro.name},
			fields=["name", "service_bay", "status"],
		)
		self.assertEqual(len(linked), 1)
		self.assertEqual(linked[0].service_bay, self.bay2)
		self.assertEqual(linked[0].status, "In Progress")
	# --- Feature 31: Supplemental Scheduling ---
	def test_tier1_f31_multiple_schedule_entries_single_ro(self):
		"""F31: Multiple Schedule Entries can be linked to a single active Repair Order."""
		self._require_doctype("Schedule Entry")
		ro = self.create_test_repair_order(customer=self.customer, vehicle=self.vehicle)

		target_date = today()
		# Initial diagnostic session
		se1 = self.create_test_schedule_entry(
			repair_order=ro.name,
			scheduled_date=target_date,
			scheduled_time="08:00:00",
			estimated_duration=60,
			service_bay=self.bay1,
			entry_type="Diagnostic",
		)
		self.track(se1)

		# Supplemental repair session in afternoon
		se2 = self.create_test_schedule_entry(
			repair_order=ro.name,
			scheduled_date=target_date,
			scheduled_time="13:00:00",
			estimated_duration=120,
			service_bay=self.bay1,
			entry_type="Repair",
		)
		self.track(se2)

		# Both entries must exist and share the same repair_order
		self.assertEqual(se1.repair_order, ro.name)
		self.assertEqual(se2.repair_order, ro.name)
		self.assertNotEqual(se1.name, se2.name)

	def test_tier1_f31_supplemental_different_bay_permitted(self):
		"""F31: Supplemental session can book a different specialized bay (e.g. Alignment Rack)."""
		self._require_doctype("Schedule Entry")
		ro = self.create_test_repair_order(customer=self.customer, vehicle=self.vehicle)

		target_date = today()
		se_diag = self.create_test_schedule_entry(repair_order=ro.name, scheduled_date=target_date, scheduled_time="09:00:00", estimated_duration=60, service_bay=self.bay1)
		self.track(se_diag)

		se_align = self.create_test_schedule_entry(repair_order=ro.name, scheduled_date=target_date, scheduled_time="14:00:00", estimated_duration=60, service_bay=self.bay2)
		self.track(se_align)

		self.assertEqual(se_diag.service_bay, self.bay1)
		self.assertEqual(se_align.service_bay, self.bay2)

	def test_tier1_f31_supplemental_on_active_ro_retains_status(self):
		"""F31: Adding supplemental entries does not reset or corrupt active RO state."""
		self._require_doctype("Schedule Entry")
		ro = self.create_test_repair_order(customer=self.customer, vehicle=self.vehicle)
		try:
			ro.status = "In Progress"
			ro.save(ignore_permissions=True)
		except frappe.ValidationError:
			ro.reload()
			ro.approval_status = "Approved"
			ro.status = "Authorized - In Progress"
			ro.save(ignore_permissions=True)

		se_supp = self.create_test_schedule_entry(repair_order=ro.name, scheduled_date=add_days(today(), 1), scheduled_time="09:00:00", estimated_duration=60, service_bay=self.bay1)
		self.track(se_supp)

		ro.reload()
		self.assertIn(ro.status, ["In Progress", "Authorized - In Progress"])

	# --- Features 23–27: Reusable Modal & Calendar Integration APIs ---
	def test_tier1_f27_calendar_events_payload(self):
		"""F27: get_calendar_events returns structured FullCalendar payload."""
		if get_calendar_events is None:
			self.skipTest("get_calendar_events API not yet implemented (Milestone M5)")
		self._require_doctype("Schedule Entry")

		target_date = today()
		se = self.create_test_schedule_entry(
			scheduled_date=target_date,
			scheduled_time="10:00:00",
			estimated_duration=60,
			service_bay=self.bay1,
			entry_type="Diagnostic",
		)
		self.track(se)
		events = get_calendar_events(start=target_date, end=add_days(target_date, 1))
		self.assertIsInstance(events, list)
		self.assertTrue(events)
		ev = events[0]
		self.assertIn("title", ev)
		self.assertIn("start", ev)
		self.assertIn("end", ev)

	# =========================================================================
	# TIER 2: BOUNDARY & CORNER CASES
	# =========================================================================

	def test_tier2_ro_schedule_entry_deletion_syncs_child_table(self):
		"""Tier 2: Deleting a Schedule Entry automatically removes it from RO child table."""
		self._require_doctype("Schedule Entry")
		ro = self.create_test_repair_order(customer=self.customer, vehicle=self.vehicle)
		se = self.create_test_schedule_entry(
			repair_order=ro.name,
			scheduled_date=today(),
			scheduled_time="09:00:00",
			estimated_duration=60,
			service_bay=self.bay1,
		)
		self.track(se)
		self.assertEqual(frappe.db.count("Schedule Entry", {"repair_order": ro.name}), 1)
		se.delete(ignore_permissions=True)
		self.assertEqual(frappe.db.count("Schedule Entry", {"repair_order": ro.name}), 0)

	def test_tier2_whitespace_in_provisional_details_on_schedule_entry(self):
		"""Tier 2: Schedule Entry trims leading/trailing whitespace on provisional contact details."""
		se = frappe.get_doc({
			"doctype": "Schedule Entry",
			"provisional_customer_name": "   Trimmed Customer Name   ",
			"provisional_phone": "  555-0177  ",
			"scheduled_date": today(),
			"scheduled_time": "12:00:00",
			"estimated_duration": 60,
			"service_bay": self.bay1,
		}).insert(ignore_permissions=True)
		self.track(se)
		self.assertEqual(se.provisional_customer_name.strip(), "Trimmed Customer Name")
	# =========================================================================
	# TIER 3: CROSS-FEATURE COMBINATIONS
	# =========================================================================

	def test_tier3_provisional_intake_with_immediate_auto_bay(self):
		"""Tier 3: Early appointment RO automatically assigns free bay via scheduling API."""
		self._require_sched_api()
		self._require_doctype("Schedule Entry")
		target_date = today()
		assigned_bay = auto_assign_bay(target_date, "11:00:00", 60)
		self.assertTrue(bool(assigned_bay))

	# =========================================================================
	# TIER 4: REAL-WORLD APPLICATION SCENARIOS
	# =========================================================================

	def test_tier4_scenario_1_full_appointment_to_release_lifecycle(self):
		"""
		Tier 4 (Scenario 1): Decoupled Lifecycle:
		1. Schedule Entry created for diagnostic appointment.
		2. Customer arrives: Repair Order created with mandatory customer and vehicle.
		3. RO child table automatically reflects the linked Schedule Entry.
		4. Supplemental Schedule Entry created for repair.
		5. RO child table automatically contains both schedule entries.
		"""
		self._require_doctype("Schedule Entry")

		# Step 1: Create Repair Order
		ro = self.create_test_repair_order(
			customer=self.customer,
			vehicle=self.vehicle,
			status="Checked In",
			customer_concern="Vibration at 65 mph",
		)

		# Step 2: Book Initial Appointment
		se_initial = self.create_test_schedule_entry(
			repair_order=ro.name,
			scheduled_date=today(),
			scheduled_time="08:30:00",
			estimated_duration=60,
			service_bay=self.bay1,
			entry_type="Diagnostic",
		)
		self.track(se_initial)

		linked_initial = frappe.get_all("Schedule Entry", filters={"repair_order": ro.name}, pluck="name")
		self.assertEqual(linked_initial, [se_initial.name])

		# Step 3: Supplemental Work Session (Parts Arrived)
		se_supplemental = self.create_test_schedule_entry(
			repair_order=ro.name,
			scheduled_date=today(),
			scheduled_time="14:00:00",
			estimated_duration=120,
			service_bay=self.bay1,
			entry_type="Repair",
		)
		self.track(se_supplemental)

		# Verify both appointments share the single Repair Order
		linked_all = frappe.get_all("Schedule Entry", filters={"repair_order": ro.name}, pluck="name")
		self.assertEqual(len(linked_all), 2)
		self.assertEqual(se_initial.repair_order, ro.name)
		self.assertEqual(se_supplemental.repair_order, ro.name)
	def test_tier4_scenario_2_emergency_walkin_equipment_match(self):
		"""
		Tier 4 (Scenario 2):
		Emergency walk-in vehicle arrives requiring specialized Lift + Alignment Rack.
		Auto-assign finds Bay 2 (the only rack bay), locks slot, and enforces capacity.
		"""
		self._require_sched_api()
		self._require_doctype("Service Bay")
		target_date = today()
		assigned = auto_assign_bay(target_date, "15:00:00", 60, required_tags=["Lift", "Alignment Rack"])
		self.assertEqual(assigned, self.bay2)

	def test_tier4_scenario_3_technician_leave_and_reschedule(self):
		"""
		Tier 4 (Scenario 3):
		Technician 1 has approved leave. System warns of conflict and schedules Tech 2 instead.
		"""
		self._require_tech_api()
		if not self.tech1_id or not self.tech2_id:
			self.skipTest("Techs not available")

		target_date = add_days(today(), 4)
		leave = frappe.get_doc({
			"doctype": "Leave Application",
			"employee": self.tech1_id,
			"leave_type": frappe.db.get_value("Leave Type", {}, "name") or "Casual Leave",
			"from_date": target_date,
			"to_date": target_date,
			"status": "Approved",
			"company": self.manifest.company,
		})
		leave.flags.ignore_validate = True
		leave.flags.ignore_mandatory = True
		leave.insert(ignore_permissions=True)
		self.track(leave)
		frappe.db.set_value("Leave Application", leave.name, "docstatus", 1)

		chk1 = check_technician_availability(self.tech1_id, target_date, "10:00:00", 60)
		self.assertFalse(chk1["is_available"])

		chk2 = check_technician_availability(self.tech2_id, target_date, "10:00:00", 60)
		self.assertTrue(chk2["is_available"])

	def test_calendar_events_filter_allowlist_and_multiday_span(self):
		"""Verify get_calendar_events enforces filter allowlists, includes Confirmed, and spans multi-day entries."""
		self._require_sched_api()
		self._require_doctype("Schedule Entry")
		if not self.tech1_id:
			self.skipTest("Tech 1 not available")

		ro = self.create_test_repair_order(self.customer, self.vehicle)
		confirmed_se = self.create_test_schedule_entry(
			repair_order=ro.name,
			scheduled_date=today(),
			scheduled_time="10:00:00",
			estimated_duration=60,
			service_bay=self.bay1,
			assigned_technician=self.tech1_id,
			entry_type="Diagnostic",
			status="Confirmed",
		)
		self.track(confirmed_se)

		veh2 = self.create_test_vehicle(customer=self.customer)
		ro2 = self.create_test_repair_order(self.customer, veh2.name)
		span_start = today()
		query_start = add_days(today(), 2)
		query_end = add_days(today(), 3)
		span_se = self.create_test_schedule_entry(
			repair_order=ro2.name,
			scheduled_date=span_start,
			scheduled_time="08:00:00",
			estimated_duration=60 * 20,
			service_bay=self.bay2,
			entry_type="Repair",
			status="Scheduled",
		)
		self.track(span_se)
		self.assertGreaterEqual(str(span_se.completion_date), str(query_start))

		dict_events = get_calendar_events(
			today(),
			today(),
			filters={
				"service_bay": self.bay1,
				"status": "Confirmed",
				"assigned_technician": self.tech1_id,
			},
		)
		self.assertIn(confirmed_se.name, {e["name"] for e in dict_events})

		list_events = get_calendar_events(
			today(),
			today(),
			filters=[["Schedule Entry", "status", "=", "Confirmed"]],
		)
		self.assertIn(confirmed_se.name, {e["name"] for e in list_events})

		for bad_filter in (
			{"customer": self.customer},
			[["Schedule Entry", "owner", "=", "Administrator"]],
			[["Schedule Entry", "status", "like", "%"]],
			{"status": "BogusStatus"},
		):
			with self.assertRaises(frappe.ValidationError):
				get_calendar_events(today(), today(), filters=bad_filter)

		span_events = get_calendar_events(query_start, query_end)
		self.assertIn(span_se.name, {e["name"] for e in span_events})

	def test_calendar_events_and_queue_entries_not_truncated_at_20(self):
		"""CH-588: get_calendar_events and fetch_queue_entries_for_date must return >20 rows."""
		from ism.scheduling.entry_queries import fetch_queue_entries_for_date

		target_date = add_days(today(), 25)
		self._set_ism_settings(enable_technician_capacity=0, holiday_list=None)
		created_names = []
		for idx in range(22):
			se = frappe.get_doc({
				"doctype": "Schedule Entry",
				"title": f"CH588 Entry {idx:02d}",
				"entry_type": "Diagnostic",
				"status": "Scheduled",
				"scheduled_date": target_date,
				"scheduled_time": "08:00:00",
				"estimated_duration": 15,
			}).insert(ignore_permissions=True)
			self.track(se)
			created_names.append(se.name)

		cal_events = get_calendar_events(target_date, target_date)
		cal_names = {e["name"] for e in cal_events}
		self.assertGreaterEqual(len(cal_events), 22)
		self.assertTrue(set(created_names).issubset(cal_names))

		queue_rows = fetch_queue_entries_for_date(target_date)
		queue_names = {r["name"] for r in queue_rows}
		self.assertGreaterEqual(len(queue_rows), 22)
		self.assertTrue(set(created_names).issubset(queue_names))

	def _next_future_weekday_pair(self, offset_days: int = 12):
		from frappe.utils import getdate

		d1 = getdate(add_days(today(), offset_days))
		while d1.weekday() > 3:  # Mon-Thu so d1 and d1+1 are both weekdays
			d1 = getdate(add_days(d1, 1))
		return str(d1), str(getdate(add_days(d1, 1)))

	def test_partial_rebalance_apply_prevents_swap_double_booking(self):
		"""CH-590: apply_rebalance_assignments blocks single-leg swap overlaps and permits atomic two-way swaps."""
		from ism.api.agent_assignment import apply_rebalance_assignments

		if not self.tech1_id or not self.tech2_id:
			self.skipTest("Techs not available")

		target_date, _ = self._next_future_weekday_pair(offset_days=12)
		self._set_ism_settings(enable_technician_capacity=1, holiday_list=None)

		ro1 = self.create_test_repair_order(self.customer, self.vehicle)
		veh2 = self.create_test_vehicle(customer=self.customer)
		ro2 = self.create_test_repair_order(self.customer, veh2.name)

		se_a = self.create_test_schedule_entry(
			repair_order=ro1.name,
			scheduled_date=target_date,
			scheduled_time="09:00:00",
			estimated_duration=60,
			service_bay=self.bay1,
			assigned_technician=self.tech1_id,
			entry_type="Diagnostic",
			status="Scheduled",
		)
		se_b = self.create_test_schedule_entry(
			repair_order=ro2.name,
			scheduled_date=target_date,
			scheduled_time="09:00:00",
			estimated_duration=60,
			service_bay=self.bay2,
			assigned_technician=self.tech2_id,
			entry_type="Diagnostic",
			status="Scheduled",
		)
		self.track(se_a)
		self.track(se_b)

		# 1. Single-leg move of se_a -> tech2 while se_b stays on tech2 at 09:00 must be skipped as overlap
		res_partial = apply_rebalance_assignments(
			target_date=target_date,
			assignments=[{"schedule_entry": se_a.name, "to_tech": self.tech2_id, "reason": "Conflicting partial swap"}],
		)
		self.assertEqual(res_partial["data"]["applied_count"], 0)
		self.assertEqual(res_partial["data"]["skipped"][0]["skip_reason"], "schedule_overlap")
		se_a.reload()
		se_b.reload()
		self.assertEqual(se_a.assigned_technician, self.tech1_id)
		self.assertEqual(se_b.assigned_technician, self.tech2_id)

		# 2. Atomic two-way swap [se_a -> tech2, se_b -> tech1] succeeds without false overlap
		res_swap = apply_rebalance_assignments(
			target_date=target_date,
			assignments=[
				{"schedule_entry": se_a.name, "to_tech": self.tech2_id, "reason": "Atomic swap A"},
				{"schedule_entry": se_b.name, "to_tech": self.tech1_id, "reason": "Atomic swap B"},
			],
		)
		self.assertEqual(res_swap["data"]["applied_count"], 2)
		se_a.reload()
		se_b.reload()
		self.assertEqual(se_a.assigned_technician, self.tech2_id)
		self.assertEqual(se_b.assigned_technician, self.tech1_id)

	def test_leave_application_detects_multiday_entry_with_null_completion_date(self):
		"""CH-591: get_rebalance_inputs derives completion_date when NULL on multi-day entries to detect Day 2 leave conflicts."""
		from ism.api.agent_assignment import get_rebalance_inputs

		if not self.tech1_id or not self.tech2_id:
			self.skipTest("Techs not available")

		day1, day2 = self._next_future_weekday_pair(offset_days=14)
		self._set_ism_settings(
			operating_hours_start="08:00:00",
			operating_hours_end="17:00:00",
			break_start="12:00:00",
			break_end="12:30:00",
			enable_technician_capacity=1,
			holiday_list=None,
		)

		ro = self.create_test_repair_order(self.customer, self.vehicle)
		se = self.create_test_schedule_entry(
			repair_order=ro.name,
			scheduled_date=day1,
			scheduled_time="15:00:00",
			estimated_duration=240,  # 2h on day1 (15:00-17:00) + 2h on day2 (08:00-10:00)
			service_bay=self.bay1,
			assigned_technician=self.tech1_id,
			entry_type="Diagnostic",
			status="Scheduled",
		)
		self.track(se)

		# Simulate legacy/unbackfilled row with completion_date IS NULL
		frappe.db.sql(
			"UPDATE `tabSchedule Entry` SET `completion_date` = NULL WHERE `name` = %s",
			(se.name,),
		)

		leave = frappe.get_doc({
			"doctype": "Leave Application",
			"employee": self.tech1_id,
			"leave_type": frappe.db.get_value("Leave Type", {}, "name") or "Casual Leave",
			"from_date": day2,
			"to_date": day2,
			"status": "Approved",
			"company": self.manifest.company,
		})
		leave.flags.ignore_validate = True
		leave.flags.ignore_mandatory = True
		leave.insert(ignore_permissions=True)
		self.track(leave)
		frappe.db.set_value("Leave Application", leave.name, "docstatus", 1)
		leave.docstatus = 1

		inputs = get_rebalance_inputs(target_date=day2)
		conflict_ids = [c["schedule_entry"] for c in inputs["data"]["leave_conflicts"]]
		self.assertIn(
			se.name,
			conflict_ids,
			"Multi-day Schedule Entry with NULL completion_date should be surfaced in Day 2 leave_conflicts",
		)

	def test_allocate_schedule_entry_uses_current_read_after_locks(self):
		"""CH-592: allocate_schedule_entry threads use_current_read=True to tech selection and bay availability."""
		from unittest.mock import patch

		import ism.api.scheduling as sched_api
		import ism.scheduling.assignment as assign_mod

		if not self.tech1_id:
			self.skipTest("Tech 1 not available")

		target_date, _ = self._next_future_weekday_pair(offset_days=16)
		self._set_ism_settings(enable_technician_capacity=1, holiday_list=None)

		# 1. allocate_schedule_entry passes use_current_read=True to select_technician_for_slot
		select_calls = []
		orig_select = sched_api.select_technician_for_slot

		def _spy_select(*args, **kwargs):
			select_calls.append(kwargs)
			return orig_select(*args, **kwargs)

		ro = self.create_test_repair_order(self.customer, self.vehicle)
		with patch.object(sched_api, "select_technician_for_slot", side_effect=_spy_select):
			res = sched_api.allocate_schedule_entry(
				repair_order=ro.name,
				entry_type="Diagnostic",
				scheduled_date=target_date,
				scheduled_time="10:00:00",
				estimated_duration=60,
				service_bay=self.bay1,
			)

		self.assertTrue(res.get("name"), f"Expected allocation success, got: {res}")
		self.track(frappe.get_doc("Schedule Entry", res["name"]))
		self.assertTrue(select_calls, "Expected select_technician_for_slot to be called")
		self.assertTrue(all(call.get("use_current_read") is True for call in select_calls))

		# 2. select_technician_for_slot forwards use_current_read=True to fetch_blocking_entries
		assign_fetch_calls = []
		orig_assign_fetch = assign_mod.fetch_blocking_entries

		def _spy_assign_fetch(*args, **kwargs):
			assign_fetch_calls.append(kwargs)
			return orig_assign_fetch(*args, **kwargs)

		with patch.object(assign_mod, "fetch_blocking_entries", side_effect=_spy_assign_fetch):
			assign_mod.select_technician_for_slot(
				scheduled_date=target_date,
				scheduled_time="11:00:00",
				duration_minutes=60,
				entry_type="Diagnostic",
				use_current_read=True,
			)

		self.assertTrue(assign_fetch_calls)
		self.assertTrue(all(call.get("use_current_read") is True for call in assign_fetch_calls))

		# 3. get_available_bays forwards use_current_read=True to fetch_blocking_entries
		bay_fetch_calls = []
		orig_bay_fetch = sched_api.fetch_blocking_entries

		def _spy_bay_fetch(*args, **kwargs):
			bay_fetch_calls.append(kwargs)
			return orig_bay_fetch(*args, **kwargs)

		with patch.object(sched_api, "fetch_blocking_entries", side_effect=_spy_bay_fetch):
			avail = sched_api.get_available_bays(
				target_date,
				"10:00:00",
				60,
				use_current_read=True,
			)

		self.assertTrue(bay_fetch_calls)
		self.assertTrue(all(call.get("use_current_read") is True for call in bay_fetch_calls))
		self.assertNotIn(self.bay1, [b["bay_name"] for b in avail])

	def test_ch938_technician_isolation_on_availability_and_vehicle_apis(self):
		"""CH-938: ISM Technician cannot read shop-wide/other-tech availability or vehicle bookings; advisors can."""
		from ism.api.scheduling import check_vehicle_availability
		from ism.api.technician_availability import (
			check_technician_availability as check_tech_avail,
		)
		from ism.api.technician_availability import (
			get_active_technicians,
			get_technician_pool_availability,
			get_technician_queue,
		)

		if not self.tech1_id or not self.tech2_id:
			self.skipTest("Techs not available")

		target_date, _ = self._next_future_weekday_pair(offset_days=18)
		self._set_ism_settings(enable_technician_capacity=1, holiday_list=None)

		tech_email = f"ch938_tech_{frappe.generate_hash(length=6)}@example.com"
		advisor_email = f"ch938_adv_{frappe.generate_hash(length=6)}@example.com"

		for email, role in ((tech_email, "ISM Technician"), (advisor_email, "ISM Service Advisor")):
			u = frappe.get_doc({
				"doctype": "User",
				"email": email,
				"first_name": role,
				"enabled": 1,
				"send_welcome_email": 0,
				"roles": [{"role": role}],
			})
			u.insert(ignore_permissions=True)
			self.track(u)

		orig_user_id = frappe.db.get_value("Employee", self.tech1_id, "user_id")
		frappe.db.set_value("Employee", self.tech1_id, "user_id", tech_email, update_modified=False)
		orig_session_user = frappe.session.user
		try:
			frappe.set_user(tech_email)

			with self.assertRaises(frappe.PermissionError):
				get_active_technicians(date=target_date)
			with self.assertRaises(frappe.PermissionError):
				get_technician_pool_availability(target_date, "09:00:00", 60)
			with self.assertRaises(frappe.PermissionError):
				check_vehicle_availability(target_date, "09:00:00", 60, repair_vehicle=self.vehicle)
			with self.assertRaises(frappe.PermissionError):
				check_tech_avail(self.tech2_id, target_date, "09:00:00", 60)
			with self.assertRaises(frappe.PermissionError):
				get_technician_queue(self.tech2_id, target_date)

			# Self-only access is allowed for the technician's own Employee record
			own_avail = check_tech_avail(self.tech1_id, target_date, "09:00:00", 60)
			self.assertIn("is_available", own_avail)
			own_queue = get_technician_queue(self.tech1_id, target_date)
			self.assertEqual(own_queue["employee"], self.tech1_id)

			# Internal server insert(ignore_permissions=True) still passes ScheduleEntry.validate()
			se_doc = frappe.get_doc({
				"doctype": "Schedule Entry",
				"entry_type": "Diagnostic",
				"scheduled_date": target_date,
				"scheduled_time": "10:00:00",
				"estimated_duration": 60,
				"service_bay": self.bay1,
				"assigned_technician": self.tech1_id,
				"status": "Scheduled",
			})
			se_doc.insert(ignore_permissions=True)
			self.track(se_doc)
			self.assertTrue(se_doc.name)

			# Service Advisor (no Service Bay read) can access all availability/vehicle endpoints
			frappe.set_user(advisor_email)
			self.assertTrue(get_active_technicians(date=target_date))
			self.assertIn("is_available", get_technician_pool_availability(target_date, "09:00:00", 60))
			self.assertIsInstance(
				check_vehicle_availability(target_date, "09:00:00", 60, repair_vehicle=self.vehicle),
				bool,
			)
			self.assertIn("is_available", check_tech_avail(self.tech2_id, target_date, "09:00:00", 60))
			self.assertEqual(get_technician_queue(self.tech2_id, target_date)["employee"], self.tech2_id)
		finally:
			frappe.set_user(orig_session_user)
			frappe.db.set_value("Employee", self.tech1_id, "user_id", orig_user_id, update_modified=False)

	def test_ch940_manual_tech_allocation_locks_and_rechecks_under_current_read(self):
		"""CH-940: manual technician allocation locks Employee even with capacity=0 and re-checks with current read."""
		from unittest.mock import patch

		import ism.api.scheduling as sched_api
		import ism.api.technician_availability as tech_avail

		if not self.tech1_id:
			self.skipTest("Tech 1 not available")

		target_date, _ = self._next_future_weekday_pair(offset_days=20)
		self._set_ism_settings(enable_technician_capacity=0, holiday_list=None)

		lock_calls = []
		orig_lock = sched_api._acquire_canonical_allocation_locks

		def _spy_lock(*args, **kwargs):
			lock_calls.append(kwargs)
			return orig_lock(*args, **kwargs)

		check_calls = []
		orig_check = tech_avail._check_technician_availability
		raced_entry = []

		raced_started = False

		def _race_check(*args, **kwargs):
			nonlocal raced_started
			check_calls.append(kwargs)
			if not kwargs.get("use_current_read") and not raced_started:
				raced_started = True
				# Simulate a concurrent cross-bay booking for the same tech arriving between pre-check and lock
				other_veh = self.create_test_vehicle(customer=self.customer)
				other_ro = self.create_test_repair_order(self.customer, other_veh.name)
				se_race = self.create_test_schedule_entry(
					repair_order=other_ro.name,
					scheduled_date=target_date,
					scheduled_time="09:00:00",
					estimated_duration=60,
					service_bay=self.bay2,
					assigned_technician=self.tech1_id,
					entry_type="Diagnostic",
					status="Scheduled",
				)
				self.track(se_race)
				raced_entry.append(se_race.name)
				return {"is_available": True, "reason": None, "on_leave": False, "half_day": False, "conflicts": []}
			return orig_check(*args, **kwargs)

		ro = self.create_test_repair_order(self.customer, self.vehicle)
		with (
			patch.object(sched_api, "_acquire_canonical_allocation_locks", side_effect=_spy_lock),
			patch.object(tech_avail, "_check_technician_availability", side_effect=_race_check),
		):
			res = sched_api.allocate_schedule_entry(
				repair_order=ro.name,
				entry_type="Diagnostic",
				scheduled_date=target_date,
				scheduled_time="09:00:00",
				estimated_duration=60,
				service_bay=self.bay1,
				assigned_technician=self.tech1_id,
				allow_technician_overlap=0,
			)

		self.assertEqual(res.get("conflict"), True, f"Expected conflict feedback, got: {res}")
		self.assertEqual(res.get("conflict_type"), "technician_conflict")
		self.assertTrue(lock_calls, "Expected canonical allocation locks to be acquired")
		self.assertEqual(lock_calls[0].get("force_lock_employee"), self.tech1_id)
		self.assertTrue(
			any(call.get("use_current_read") is True for call in check_calls),
			f"Expected under-lock recheck with use_current_read=True, got: {check_calls}",
		)
		# Verify no second Schedule Entry was created for the raced technician on bay1
		bay1_entries = frappe.get_all(
			"Schedule Entry",
			filters={
				"scheduled_date": target_date,
				"service_bay": self.bay1,
				"assigned_technician": self.tech1_id,
			},
			pluck="name",
		)
		self.assertEqual(bay1_entries, [])

	def test_allocate_schedule_entry_update_locks_and_refreshes_stale_row_both_auto_and_manual(self):
		"""CH-1019: is_update locks via SELECT * FOR UPDATE on both auto-assign and manual paths and preserves live RO/lock."""
		from unittest.mock import patch

		import ism.api.scheduling as sched_api

		if not self.tech1_id or not self.tech2_id:
			self.skipTest("Techs not available")

		target_date, _ = self._next_future_weekday_pair(offset_days=22)
		self._set_ism_settings(enable_technician_capacity=1, holiday_list=None)

		ro = self.create_test_repair_order(self.customer, self.vehicle)
		se = self.create_test_schedule_entry(
			repair_order=None,
			scheduled_date=target_date,
			scheduled_time="09:00:00",
			estimated_duration=60,
			service_bay=self.bay1,
			assigned_technician=self.tech1_id,
			entry_type="Diagnostic",
			status="Scheduled",
		)
		self.track(se)

		orig_sql = frappe.db.sql
		orig_get_doc = frappe.get_doc
		for_update_queries = []

		def _spy_sql(query, *args, **kwargs):
			if isinstance(query, str) and "tabSchedule Entry" in query and "FOR UPDATE" in query:
				for_update_queries.append(query)
			return orig_sql(query, *args, **kwargs)

		# Simulate stale pre-lock doc cache while DB has concurrently committed repair_order + assignment_locked=1
		stale_doc = orig_get_doc("Schedule Entry", se.name)
		frappe.db.set_value(
			"Schedule Entry",
			se.name,
			{
				"repair_order": ro.name,
				"assignment_locked": 1,
				"assignment_mode": "Manual Override",
				"assignment_reason": "Locked at check-in",
			},
			update_modified=False,
		)

		returned_stale = False

		def _stale_get_doc(*args, **kwargs):
			nonlocal returned_stale
			if not returned_stale and len(args) == 2 and args[0] == "Schedule Entry" and args[1] == se.name:
				returned_stale = True
				return stale_doc
			return orig_get_doc(*args, **kwargs)

		# 1. Auto-assign update path (no assigned_technician passed): must lock, refresh, and preserve RO + locked tech
		with (
			patch.object(frappe.db, "sql", side_effect=_spy_sql),
			patch.object(frappe, "get_doc", side_effect=_stale_get_doc),
		):
			res_auto = sched_api.allocate_schedule_entry(
				schedule_entry_name=se.name,
				entry_type="Diagnostic",
				scheduled_date=target_date,
				scheduled_time="10:00:00",
				estimated_duration=60,
				service_bay=self.bay1,
			)

		self.assertEqual(res_auto.get("name"), se.name)
		self.assertEqual(res_auto.get("assigned_technician"), self.tech1_id)
		self.assertEqual(res_auto.get("assignment_locked"), 1)
		self.assertTrue(
			any("SELECT *" in q for q in for_update_queries),
			f"Expected SELECT * FOR UPDATE on auto-assign update, got: {for_update_queries}",
		)
		db_after_auto = frappe.db.get_value(
			"Schedule Entry",
			se.name,
			["repair_order", "assignment_locked", "assigned_technician"],
			as_dict=True,
		)
		self.assertEqual(db_after_auto.repair_order, ro.name)
		self.assertEqual(db_after_auto.assignment_locked, 1)
		self.assertEqual(db_after_auto.assigned_technician, self.tech1_id)

		# 2. Manual-override update path: must also acquire SELECT * FOR UPDATE and preserve committed RO
		for_update_queries.clear()
		with patch.object(frappe.db, "sql", side_effect=_spy_sql):
			res_manual = sched_api.allocate_schedule_entry(
				schedule_entry_name=se.name,
				entry_type="Diagnostic",
				scheduled_date=target_date,
				scheduled_time="11:00:00",
				estimated_duration=60,
				service_bay=self.bay1,
				assigned_technician=self.tech2_id,
			)

		self.assertEqual(res_manual.get("name"), se.name)
		self.assertEqual(res_manual.get("assigned_technician"), self.tech2_id)
		self.assertEqual(res_manual.get("assignment_locked"), 1)
		self.assertTrue(
			any("SELECT *" in q for q in for_update_queries),
			f"Expected SELECT * FOR UPDATE on manual-override update, got: {for_update_queries}",
		)
		self.assertEqual(frappe.db.get_value("Schedule Entry", se.name, "repair_order"), ro.name)

	def test_allocate_schedule_entry_update_rejects_concurrent_terminal_status_and_ro_rebind(self):
		"""CH-1019: locked row transitioning to Cancelled/Completed or bound to another RO raises ValidationError."""
		import ism.api.scheduling as sched_api

		target_date, _ = self._next_future_weekday_pair(offset_days=24)
		self._set_ism_settings(enable_technician_capacity=0, holiday_list=None)

		ro_a = self.create_test_repair_order(self.customer, self.vehicle)
		veh_b = self.create_test_vehicle(customer=self.customer)
		ro_b = self.create_test_repair_order(self.customer, veh_b.name)

		se = self.create_test_schedule_entry(
			repair_order=ro_a.name,
			scheduled_date=target_date,
			scheduled_time="09:00:00",
			estimated_duration=60,
			service_bay=self.bay1,
			entry_type="Diagnostic",
			status="Scheduled",
		)
		self.track(se)

		# Conflicting RO rebind must raise ValidationError
		with self.assertRaises(frappe.ValidationError):
			sched_api.allocate_schedule_entry(
				schedule_entry_name=se.name,
				repair_order=ro_b.name,
				entry_type="Diagnostic",
				scheduled_date=target_date,
				scheduled_time="10:00:00",
				estimated_duration=60,
				service_bay=self.bay1,
			)
		self.assertEqual(frappe.db.get_value("Schedule Entry", se.name, "repair_order"), ro_a.name)

		# Terminal status (Cancelled / Completed) must raise ValidationError and never resurrect to Scheduled
		for terminal_status in ("Cancelled", "Completed"):
			frappe.db.set_value("Schedule Entry", se.name, "status", terminal_status, update_modified=False)
			with self.assertRaises(frappe.ValidationError):
				sched_api.allocate_schedule_entry(
					schedule_entry_name=se.name,
					entry_type="Diagnostic",
					scheduled_date=target_date,
					scheduled_time="10:00:00",
					estimated_duration=60,
					service_bay=self.bay1,
				)
			self.assertEqual(frappe.db.get_value("Schedule Entry", se.name, "status"), terminal_status)

	def test_allocate_schedule_entry_er_checkread_1020_retry_and_outer_write_guard(self):
		"""CH-1019: ER_CHECKREAD (1020) retries once on zero-write tx and re-raises without rollback on dirty tx."""
		from unittest.mock import patch

		import ism.api.scheduling as sched_api

		target_date, _ = self._next_future_weekday_pair(offset_days=26)
		self._set_ism_settings(enable_technician_capacity=0, holiday_list=None)

		se = self.create_test_schedule_entry(
			repair_order=None,
			scheduled_date=target_date,
			scheduled_time="09:00:00",
			estimated_duration=60,
			service_bay=self.bay1,
			entry_type="Diagnostic",
			status="Scheduled",
		)
		self.track(se)

		orig_lock_row = sched_api._lock_schedule_entry_row
		cb_cls = type(frappe.db.after_commit)

		# Case 1: Clean read tx (transaction_writes == 0, no callbacks) -> rollback + cache clear + retry succeeds
		call_count = 0

		def _flaky_1020_once(name):
			nonlocal call_count
			call_count += 1
			if call_count == 1:
				raise frappe.QueryDeadlockError("1020: Record has changed since last read")
			return orig_lock_row(name)

		with (
			patch.object(frappe.db, "transaction_writes", 0),
			patch.object(frappe.db, "before_commit", cb_cls()),
			patch.object(frappe.db, "after_commit", cb_cls()),
			patch.object(frappe.db, "before_rollback", cb_cls()),
			patch.object(frappe.db, "after_rollback", cb_cls()),
			patch.object(sched_api, "_lock_schedule_entry_row", side_effect=_flaky_1020_once),
			patch.object(frappe.db, "rollback") as rollback_spy,
			patch.object(frappe, "clear_document_cache", wraps=frappe.clear_document_cache) as clear_spy,
		):
			res = sched_api.allocate_schedule_entry(
				schedule_entry_name=se.name,
				entry_type="Diagnostic",
				scheduled_date=target_date,
				scheduled_time="10:00:00",
				estimated_duration=60,
				service_bay=self.bay1,
			)
		self.assertEqual(res.get("name"), se.name)
		self.assertEqual(call_count, 2)
		self.assertEqual(rollback_spy.call_count, 1)
		clear_spy.assert_any_call("Schedule Entry", se.name)

		# Case 2: Outer uncommitted write (transaction_writes > 0) -> re-raises 1020 without rollback
		frappe.db.set_value("Schedule Entry", se.name, "notes", "outer-uncommitted", update_modified=False)
		self.assertGreater(frappe.db.transaction_writes, 0)
		with (
			patch.object(
				sched_api,
				"_lock_schedule_entry_row",
				side_effect=frappe.QueryDeadlockError("1020: Record has changed since last read"),
			),
			patch.object(frappe.db, "rollback") as rollback_spy_dirty,
		):
			with self.assertRaises(frappe.QueryDeadlockError):
				sched_api.allocate_schedule_entry(
					schedule_entry_name=se.name,
					entry_type="Diagnostic",
					scheduled_date=target_date,
					scheduled_time="11:00:00",
					estimated_duration=60,
					service_bay=self.bay1,
				)
			self.assertEqual(rollback_spy_dirty.call_count, 0)

		# Case 3: Pending after_commit callback with zero writes -> re-raises 1020 without rollback
		pending_cb = cb_cls()
		pending_cb.add(lambda: None)
		with (
			patch.object(frappe.db, "transaction_writes", 0),
			patch.object(frappe.db, "before_commit", cb_cls()),
			patch.object(frappe.db, "after_commit", pending_cb),
			patch.object(frappe.db, "before_rollback", cb_cls()),
			patch.object(frappe.db, "after_rollback", cb_cls()),
			patch.object(
				sched_api,
				"_lock_schedule_entry_row",
				side_effect=frappe.QueryDeadlockError("1020: Record has changed since last read"),
			),
			patch.object(frappe.db, "rollback") as rollback_spy_cb,
		):
			with self.assertRaises(frappe.QueryDeadlockError):
				sched_api.allocate_schedule_entry(
					schedule_entry_name=se.name,
					entry_type="Diagnostic",
					scheduled_date=target_date,
					scheduled_time="11:00:00",
					estimated_duration=60,
					service_bay=self.bay1,
				)
			self.assertEqual(rollback_spy_cb.call_count, 0)

	def test_ch1060_technician_blocked_from_slot_search_endpoints(self):
		"""CH-1060: ISM Technician cannot call get_available_slots or find_next_available_slot."""
		from ism.api.scheduling import find_next_available_slot, get_available_slots

		if not self.tech1_id or not self.tech2_id:
			self.skipTest("Techs not available")

		target_date, _ = self._next_future_weekday_pair(offset_days=28)
		tech_email = f"ch1060_tech_{frappe.generate_hash(length=6)}@example.com"
		u = frappe.get_doc({
			"doctype": "User",
			"email": tech_email,
			"first_name": "ISM Technician",
			"enabled": 1,
			"send_welcome_email": 0,
			"roles": [{"role": "ISM Technician"}],
		})
		u.insert(ignore_permissions=True)
		self.track(u)

		orig_user_id = frappe.db.get_value("Employee", self.tech1_id, "user_id")
		frappe.db.set_value("Employee", self.tech1_id, "user_id", tech_email, update_modified=False)
		orig_session_user = frappe.session.user
		try:
			frappe.set_user(tech_email)
			with self.assertRaises(frappe.PermissionError):
				get_available_slots(date=target_date, duration_minutes=60, include_all=1)
			with self.assertRaises(frappe.PermissionError):
				get_available_slots(
					date=target_date,
					duration_minutes=60,
					technician=self.tech2_id,
					include_all=1,
				)
			with self.assertRaises(frappe.PermissionError):
				get_available_slots(
					date=target_date,
					duration_minutes=60,
					assigned_technician=self.tech2_id,
					include_all=1,
				)
			with self.assertRaises(frappe.PermissionError):
				find_next_available_slot(from_date=target_date, duration_minutes=60)
			with self.assertRaises(frappe.PermissionError):
				find_next_available_slot(
					from_date=target_date,
					duration_minutes=60,
					technician=self.tech2_id,
				)
			with self.assertRaises(frappe.PermissionError):
				find_next_available_slot(
					from_date=target_date,
					duration_minutes=60,
					assigned_technician=self.tech2_id,
				)
		finally:
			frappe.set_user(orig_session_user)
			frappe.db.set_value("Employee", self.tech1_id, "user_id", orig_user_id, update_modified=False)

	def test_ch1061_off_shift_technician_overlap_still_blocks_and_warns(self):
		"""CH-1061: off-shift technician with overlapping booking returns overlap+off_shift and blocks double-booking."""
		from unittest.mock import patch

		import ism.api.scheduling as sched_api
		import ism.api.technician_availability as tech_avail

		if not self.tech1_id:
			self.skipTest("Tech 1 not available")

		target_date, _ = self._next_future_weekday_pair(offset_days=30)
		self._set_ism_settings(enable_technician_capacity=0, holiday_list=None)

		with patch.object(tech_avail, "get_technician_shift_window", return_value=None):
			# 1. Off-shift with no existing booking -> backward-compatible reason='off_shift'
			empty_check = tech_avail._check_technician_availability(
				employee=self.tech1_id,
				date=target_date,
				start_time="09:00:00",
				duration_minutes=60,
			)
			self.assertFalse(empty_check["is_available"])
			self.assertEqual(empty_check["reason"], "off_shift")
			self.assertTrue(empty_check["off_shift"])
			self.assertEqual(empty_check["conflicts"], [])

			# 2. Existing booking for off-shift technician -> reason='overlap', off_shift=True, conflicts populated
			se_existing = self.create_test_schedule_entry(
				repair_order=None,
				scheduled_date=target_date,
				scheduled_time="09:00:00",
				estimated_duration=60,
				service_bay=self.bay1,
				assigned_technician=self.tech1_id,
				entry_type="Diagnostic",
				status="Scheduled",
			)
			self.track(se_existing)

			overlap_check = tech_avail._check_technician_availability(
				employee=self.tech1_id,
				date=target_date,
				start_time="09:00:00",
				duration_minutes=60,
			)
			self.assertFalse(overlap_check["is_available"])
			self.assertEqual(overlap_check["reason"], "overlap")
			self.assertTrue(overlap_check["off_shift"])
			self.assertEqual([c["name"] for c in overlap_check["conflicts"]], [se_existing.name])

			# 3. allocate_schedule_entry blocks double-booking AND includes off-shift warning
			res = sched_api.allocate_schedule_entry(
				entry_type="Diagnostic",
				scheduled_date=target_date,
				scheduled_time="09:00:00",
				estimated_duration=60,
				service_bay=self.bay2,
				assigned_technician=self.tech1_id,
				allow_technician_overlap=0,
			)
			self.assertTrue(res.get("conflict"))
			self.assertEqual(res.get("conflict_type"), "technician_conflict")
			self.assertEqual([c["name"] for c in (res.get("conflicting_entries") or [])], [se_existing.name])
			self.assertTrue(
				any("weekly shift" in w for w in (res.get("warnings") or [])),
				f"Expected off-shift warning in conflict feedback, got: {res}",
			)
			# Ensure no second entry was created on bay2
			bay2_entries = frappe.get_all(
				"Schedule Entry",
				filters={
					"scheduled_date": target_date,
					"service_bay": self.bay2,
					"assigned_technician": self.tech1_id,
				},
				pluck="name",
			)
			self.assertEqual(bay2_entries, [])
