# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Phase 2 E2E tests for booking auto-assignment, learn_capabilities, multi-service split, self-serve zero-leak, and RO locks."""

from __future__ import annotations

import json
from datetime import datetime, time, timedelta
from typing import Any

import frappe
from frappe.utils import add_days, cint, getdate, today

from ism.api.agent_assignment import apply_rebalance_assignments, get_rebalance_inputs
from ism.api.scheduling import (
	allocate_schedule_entry,
	find_next_available_slot,
	get_available_slots,
)
from ism.permissions import get_eligible_ro_names_for_employee, is_ro_visible_to_user
from ism.scheduling.entry_queries import build_holiday_checker
from ism.scheduling.self_serve import (
	create_provisional_booking,
	find_self_serve_slots,
	reschedule_self_serve_appointment,
)
from ism.scheduling.skills import format_capabilities_json, parse_capabilities
from ism.scheduling.time_utils import get_shop_settings, invalidate_shop_settings_cache
from ism.setup_tasks import setup_leave_custom_fields
from ism.tests.base import ISMTestCase, TEST_PREFIX

_FORBIDDEN_GUEST_KEYS = {
	"assigned_technician",
	"assignment_mode",
	"assignment_locked",
	"assignment_reason",
	"required_capabilities",
	"required_capabilities_json",
	"available_technicians",
	"available_technician_ids",
	"service_bay",
	"available_bays",
	"available_bay_ids",
}


def _collect_keys_and_values(obj: Any, keys_out: set[str], values_out: list[str]) -> None:
	if isinstance(obj, dict):
		for k, v in obj.items():
			keys_out.add(str(k))
			_collect_keys_and_values(v, keys_out, values_out)
	elif isinstance(obj, (list, tuple, set)):
		for item in obj:
			_collect_keys_and_values(item, keys_out, values_out)
	elif isinstance(obj, str):
		values_out.append(obj)


class TestAssignmentBookingE2E(ISMTestCase):
	"""End-to-end integration tests for Phase 2 booking wiring, capability learning, sync, locks, and hooks."""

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
		self.bay_tire = self.manifest.resolve("bays.tire_quick")
		self.customer = self.manifest.resolve("customers.retail_1")
		self.vehicle = self.manifest.resolve("vehicles.veh_model3_liam")
		self._saved_settings: dict[str, Any] = {}
		self._set_ism_settings(
			operating_hours_start="08:00:00",
			operating_hours_end="17:00:00",
			break_start="12:00:00",
			break_end="12:30:00",
			default_slot_interval=30,
			default_diagnostic_duration=60,
			enable_technician_capacity=1,
			technician_designation="Technician",
			holiday_list=None,
			customer_arrival_offset_minutes=15,
			reschedule_cutoff_hours=24,
			max_self_reschedules=2,
			max_concurrent_bookings_per_phone=2,
			self_serve_default_entry_type="Diagnostic",
			self_serve_min_lead_time_minutes=120,
			self_serve_horizon_days=30,
			enable_waiter_preference=1,
			buffer_padding_minutes=0,
		)
		self.now_anchor = datetime.combine(getdate(today()), time(9, 0, 0))

	def tearDown(self):
		frappe.set_user("Administrator")
		if self._saved_settings:
			settings_doc = frappe.get_single("ISM Settings")
			for key, val in self._saved_settings.items():
				setattr(settings_doc, key, val)
			settings_doc.save(ignore_permissions=True)
			self._saved_settings.clear()
			invalidate_shop_settings_cache()
		super().tearDown()

	def _set_ism_settings(self, **kwargs: Any) -> None:
		settings_doc = frappe.get_single("ISM Settings")
		for key, val in kwargs.items():
			if key not in self._saved_settings:
				self._saved_settings[key] = getattr(settings_doc, key, None)
			setattr(settings_doc, key, val)
		settings_doc.save(ignore_permissions=True)
		invalidate_shop_settings_cache()

	def _next_workdays(self, count: int = 3, start_offset: int = 8) -> list[str]:
		shop = get_shop_settings()
		is_holiday = build_holiday_checker(shop.get("holiday_list"), min_date=today())
		cursor = add_days(getdate(today()), start_offset)
		while True:
			days = [add_days(cursor, i) for i in range(count)]
			if all(d.weekday() < 5 and not is_holiday(d) for d in days):
				return [str(d) for d in days]
			cursor = add_days(cursor, 1)

	def _make_custom_capability(self, suffix: str, applies_to: str = "Technician") -> str:
		doc = frappe.get_doc({
			"doctype": "Shop Capability",
			"capability_name": f"{TEST_PREFIX}W3Cap_{suffix}_{frappe.generate_hash(length=5)}",
			"applies_to": applies_to,
			"is_active": 1,
		}).insert(ignore_permissions=True)
		self.track(doc)
		return doc.name

	def _make_custom_tech(self, suffix: str, *, capabilities: list[str] | None = None) -> str:
		emp = frappe.get_doc({
			"doctype": "Employee",
			"first_name": f"{TEST_PREFIX}W3Tech",
			"last_name": suffix,
			"employee_name": f"{TEST_PREFIX}W3Tech {suffix}",
			"status": "Active",
			"gender": "Male",
			"date_of_birth": "1990-01-01",
			"date_of_joining": "2023-01-01",
			"company": self.manifest.company,
			"designation": "Technician",
			"holiday_list": self.manifest.holiday_list,
			"is_shop_technician": 1,
			"capabilities_json": format_capabilities_json(capabilities or []),
		}).insert(ignore_permissions=True)
		self.track(emp)
		return emp.name

	def _make_repair_order(
		self,
		*,
		vehicle: str | None = None,
		status: str = "Draft Estimate",
		approval_status: str = "Estimating",
		services: list[dict[str, Any]] | None = None,
	):
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"company": self.manifest.company,
			"customer": self.customer,
			"vehicle": vehicle or self.vehicle,
			"odometer_in": 31000,
			"status": status,
			"approval_status": approval_status,
			"services": services or [],
		}).insert(ignore_permissions=True)
		return self.track(ro)

	def _make_service_package(
		self,
		suffix: str,
		*,
		allow_self_serve: int = 0,
		duration_minutes: int = 60,
		required_capabilities: list[str] | None = None,
	):
		name = f"{TEST_PREFIX}W3Pkg_{suffix}_{frappe.generate_hash(length=5)}"
		doc = frappe.get_doc({
			"doctype": "Service Package",
			"package_name": name,
			"applicable_model": "Model 3",
			"standard_labor_hours": max(0.5, duration_minutes / 60.0),
			"is_flat_rate": 0,
			"allow_self_serve_booking": allow_self_serve,
			"self_serve_duration_minutes": duration_minutes if allow_self_serve else 0,
			"customer_title": f"Customer {suffix}",
			"customer_summary": f"Summary for {suffix}",
			"customer_price_display_mode": "Exact Price",
			"customer_estimate_min": 149.0,
			"required_capabilities_json": format_capabilities_json(required_capabilities or []),
		}).insert(ignore_permissions=True)
		return self.track(doc)

	def _assert_zero_guest_leak(self, payload: Any) -> None:
		keys: set[str] = set()
		values: list[str] = []
		_collect_keys_and_values(payload, keys, values)
		leaked_keys = keys & _FORBIDDEN_GUEST_KEYS
		self.assertFalse(leaked_keys, f"Guest payload leaked internal keys: {sorted(leaked_keys)}")
		for emp_id in self.canonical_techs:
			for val in values:
				self.assertNotIn(emp_id, val, f"Guest payload leaked technician ID {emp_id} in '{val}'")

	def test_allocate_schedule_entry_auto_assign_manual_override_learn_and_ros_sync(self):
		"""allocate_schedule_entry auto-assigns, syncs RO Service, handles manual override + learn_capabilities."""
		target_date = self._next_workdays(count=1, start_offset=10)[0]

		ro = self._make_repair_order(
			services=[{
				"service_title": "HV Battery Pack Inspection",
				"status": "Approved",
				"labor_hours": 1.0,
				"required_capabilities_json": json.dumps(["High Voltage & Battery"]),
			}],
			approval_status="Estimating",
		)
		svc_name = ro.services[0].name

		# Slot search auto-derives required_capabilities from repair_order (Elena & Noah qualify for HV)
		slots = get_available_slots(
			date=target_date,
			duration_minutes=60,
			repair_order=ro.name,
		)
		self.assertTrue(slots)
		self.assertEqual(slots[0]["available_technicians"], 2)

		next_slot = find_next_available_slot(
			from_date=str(add_days(getdate(target_date), -1)),
			duration_minutes=60,
			repair_order=ro.name,
		)
		self.assertIsNotNone(next_slot)
		self.assertEqual(next_slot["first_slot"]["available_technicians"], 2)

		res = allocate_schedule_entry(
			repair_order=ro.name,
			entry_type="Repair",
			scheduled_date=target_date,
			scheduled_time="09:00:00",
			estimated_duration=60,
			service_bay=self.bay_hv,
			selected_services=[svc_name],
		)
		self.assertIn(res["assigned_technician"], {self.elena, self.noah})
		self.assertEqual(res["assignment_mode"], "Auto")
		self.assertEqual(res["assignment_locked"], 0)
		self.assertTrue(res["assignment_reason"])

		se = frappe.get_doc("Schedule Entry", res["name"])
		self.track(se)
		self.assertEqual(parse_capabilities(se.required_capabilities_json), ["High Voltage & Battery"])

		ros_row = frappe.db.get_value(
			"Repair Order Service",
			svc_name,
			["schedule_entry", "assigned_technician"],
			as_dict=True,
		)
		self.assertEqual(ros_row.schedule_entry, se.name)
		self.assertEqual(ros_row.assigned_technician, se.assigned_technician)

		# Manual override onto Marcus (who does NOT have HV) emits soft warning
		upd = allocate_schedule_entry(
			repair_order=ro.name,
			entry_type="Repair",
			scheduled_date=target_date,
			scheduled_time="09:00:00",
			estimated_duration=60,
			service_bay=self.bay_hv,
			assigned_technician=self.marcus,
			selected_services=[svc_name],
			schedule_entry_name=se.name,
		)
		self.assertEqual(upd["assigned_technician"], self.marcus)
		self.assertEqual(upd["assignment_mode"], "Manual Override")
		self.assertEqual(upd["assignment_locked"], 1)
		self.assertTrue(upd.get("warnings"))

		# learn_capabilities=1 appends required capability onto a custom tech & bay
		learn_tech = self._make_custom_tech("Learner", capabilities=[])
		learn_cap = self._make_custom_capability("LearnedCap", applies_to="Both")
		learn_bay = self.track(
			frappe.get_doc({
				"doctype": "Service Bay",
				"bay_name": f"{TEST_PREFIX}LearnBay_{frappe.generate_hash(length=5)}",
				"is_active": 1,
				"capabilities_json": "[]",
			}).insert(ignore_permissions=True)
		)
		ro_learn = self._make_repair_order(
			vehicle=self.create_test_vehicle(customer=self.customer).name,
			services=[{
				"service_title": "Learned Calibration",
				"status": "Approved",
				"labor_hours": 1.0,
				"required_capabilities_json": json.dumps([learn_cap]),
			}],
		)
		learn_res = allocate_schedule_entry(
			repair_order=ro_learn.name,
			entry_type="Repair",
			scheduled_date=target_date,
			scheduled_time="11:00:00",
			estimated_duration=60,
			service_bay=learn_bay.name,
			assigned_technician=learn_tech,
			selected_services=[ro_learn.services[0].name],
			learn_capabilities=1,
		)
		self.track("Schedule Entry", learn_res["name"])
		self.assertIn(learn_cap, parse_capabilities(frappe.db.get_value("Employee", learn_tech, "capabilities_json")))
		self.assertIn(learn_cap, parse_capabilities(frappe.db.get_value("Service Bay", learn_bay.name, "capabilities_json")))

		# Direct Schedule Entry save syncs technician change & auto-locks on In Progress
		se.reload()
		se.assignment_locked = 0
		se.assigned_technician = self.noah
		se.status = "In Progress"
		se.save(ignore_permissions=True)
		se.reload()
		self.assertEqual(cint(se.assignment_locked), 1)
		self.assertEqual(
			frappe.db.get_value("Repair Order Service", svc_name, "assigned_technician"),
			self.noah,
		)

	def test_allocate_schedule_entry_multi_service_auto_split(self):
		"""allocate_schedule_entry splits incompatible multi-service RO into sequential lunch-aware blocks."""
		target_date = self._next_workdays(count=1, start_offset=14)[0]
		cap_a = self._make_custom_capability("Alpha")
		cap_b = self._make_custom_capability("Beta")
		tech_a = self._make_custom_tech("SpecA", capabilities=[cap_a])
		tech_b = self._make_custom_tech("SpecB", capabilities=[cap_b])

		ro = self._make_repair_order(
			services=[
				{
					"service_title": "Alpha Calibration",
					"status": "Approved",
					"labor_hours": 1.0,
					"required_capabilities_json": json.dumps([cap_a]),
				},
				{
					"service_title": "Beta Calibration",
					"status": "Approved",
					"labor_hours": 1.5,
					"required_capabilities_json": json.dumps([cap_b]),
				},
			]
		)
		svc_a, svc_b = ro.services[0].name, ro.services[1].name

		res = allocate_schedule_entry(
			repair_order=ro.name,
			entry_type="Repair",
			scheduled_date=target_date,
			scheduled_time="11:00:00",
			estimated_duration=150,
			service_bay=self.bay_main,
			selected_services=[svc_a, svc_b],
			auto_split_services=1,
		)
		self.assertIn("split_entries", res)
		split_entries = res["split_entries"]
		self.assertEqual(len(split_entries), 2)

		se1 = frappe.get_doc("Schedule Entry", split_entries[0]["name"])
		se2 = frappe.get_doc("Schedule Entry", split_entries[1]["name"])
		self.track(se1)
		self.track(se2)

		self.assertEqual(res["name"], se1.name)
		self.assertEqual(se1.assigned_technician, tech_a)
		self.assertEqual(se2.assigned_technician, tech_b)
		self.assertEqual(se1.scheduled_time, timedelta(hours=11))
		self.assertEqual(se2.scheduled_time, timedelta(hours=12, minutes=30))

		row_a = frappe.db.get_value("Repair Order Service", svc_a, ["schedule_entry", "assigned_technician"], as_dict=True)
		row_b = frappe.db.get_value("Repair Order Service", svc_b, ["schedule_entry", "assigned_technician"], as_dict=True)
		self.assertEqual(row_a.schedule_entry, se1.name)
		self.assertEqual(row_a.assigned_technician, tech_a)
		self.assertEqual(row_b.schedule_entry, se2.name)
		self.assertEqual(row_b.assigned_technician, tech_b)

	def test_self_serve_booking_and_reschedule_soft_assign_and_zero_leak(self):
		"""Self-serve discovery, booking, and rescheduling soft-assign qualified techs with zero guest leaks."""
		days = self._next_workdays(count=2, start_offset=6)
		day1, day2 = days[0], days[1]

		hv_pkg = self._make_service_package(
			"HVCheck",
			allow_self_serve=1,
			duration_minutes=60,
			required_capabilities=["High Voltage & Battery"],
		)

		slots_res = find_self_serve_slots(
			package_ids=[hv_pkg.name],
			start_date=day1,
			days_ahead=1,
			vehicle_model="Model 3",
			now_dt=self.now_anchor,
		)
		self._assert_zero_guest_leak(slots_res)
		self.assertGreater(slots_res["total_slots"], 0)

		booking = create_provisional_booking(
			package_ids=[hv_pkg.name],
			target_date=day1,
			customer_arrival_time="08:45",
			customer_name="Taylor Guest",
			phone="4165550191",
			vehicle_model="Model 3",
			vehicle_year=2023,
			vehicle_color="Pearl White",
			license_plate="HVTEST1",
			now_dt=self.now_anchor,
			emit_notification=False,
		)
		self._assert_zero_guest_leak(booking)

		se = frappe.get_doc("Schedule Entry", booking["booking_reference"])
		self.track(se)
		self.assertIn(se.assigned_technician, {self.elena, self.noah})
		self.assertEqual(se.assignment_mode, "Auto")
		self.assertEqual(cint(se.assignment_locked), 0)
		self.assertEqual(parse_capabilities(se.required_capabilities_json), ["High Voltage & Battery"])

		tire_pkg = self._make_service_package(
			"TireRotate",
			allow_self_serve=1,
			duration_minutes=60,
			required_capabilities=["Tires & Maintenance"],
		)
		b2 = create_provisional_booking(
			package_ids=[tire_pkg.name],
			target_date=day1,
			customer_arrival_time="09:45",
			customer_name="Jordan Driver",
			phone="4165550192",
			vehicle_model="Model 3",
			vehicle_year=2022,
			vehicle_color="Blue",
			license_plate="TIREROT2",
			now_dt=self.now_anchor,
			emit_notification=False,
		)
		self._assert_zero_guest_leak(b2)
		se2 = frappe.get_doc("Schedule Entry", b2["booking_reference"])
		self.track(se2)
		orig_tech = se2.assigned_technician
		self.assertTrue(orig_tech)

		blocker = frappe.get_doc({
			"doctype": "Schedule Entry",
			"entry_type": "Diagnostic",
			"status": "Scheduled",
			"scheduled_date": day1,
			"scheduled_time": "13:00:00",
			"estimated_duration": 60,
			"service_bay": self.bay_tire,
			"assigned_technician": orig_tech,
			"provisional_customer_name": "Blocker Customer",
			"provisional_phone": "+14165550199",
		}).insert(ignore_permissions=True)
		self.track(blocker)

		resched = reschedule_self_serve_appointment(
			se2.name,
			day1,
			"12:45",
			now_dt=self.now_anchor,
			emit_notification=False,
		)
		self._assert_zero_guest_leak(resched)
		se2.reload()
		self.assertIsNotNone(se2.assigned_technician)
		self.assertNotEqual(se2.assigned_technician, orig_tech)
		self.assertEqual(cint(se2.assignment_locked), 0)

		se2.assigned_technician = self.marcus
		se2.assignment_locked = 1
		se2.assignment_mode = "Manual Override"
		se2.save(ignore_permissions=True)

		resched_locked = reschedule_self_serve_appointment(
			se2.name,
			day2,
			"09:45",
			now_dt=self.now_anchor,
			emit_notification=False,
		)
		self._assert_zero_guest_leak(resched_locked)
		se2.reload()
		self.assertEqual(se2.assigned_technician, self.marcus)
		self.assertEqual(cint(se2.assignment_locked), 1)

	def test_ro_package_capability_auto_populate_authorization_lock_and_tech_visibility(self):
		"""add_service_package populates required_capabilities_json; RO authorize/pickup locks SE; /tech isolation passes."""
		target_date = self._next_workdays(count=1, start_offset=18)[0]

		pkg = self._make_service_package(
			"MultiCapBrake",
			allow_self_serve=0,
			duration_minutes=90,
			required_capabilities=["Lift", "Brakes & Suspension"],
		)

		ro = self._make_repair_order(status="Draft Estimate", approval_status="Estimating")
		ro.add_service_package(service_package=pkg.name)
		ro.reload()
		self.assertEqual(len(ro.services), 1)
		self.assertEqual(
			parse_capabilities(ro.services[0].required_capabilities_json),
			["Brakes & Suspension", "Lift"],
		)
		self.assertEqual(
			parse_capabilities(ro.required_capabilities_json),
			["Brakes & Suspension", "Lift"],
		)

		alloc = allocate_schedule_entry(
			repair_order=ro.name,
			entry_type="Repair",
			scheduled_date=target_date,
			scheduled_time="08:30:00",
			estimated_duration=90,
			service_bay=self.bay_main,
			selected_services=[ro.services[0].name],
		)
		se = frappe.get_doc("Schedule Entry", alloc["name"])
		self.track(se)
		assigned_emp = se.assigned_technician
		self.assertIn(assigned_emp, set(self.canonical_techs))
		self.assertEqual(cint(se.assignment_locked), 0)

		ro.reload()
		ro.authorize_jobs(
			approvals={ro.services[0].name: "Approved"},
			channel="In-Person Signature",
			signer_name="Test Owner",
		)
		se.reload()
		self.assertEqual(cint(se.assignment_locked), 1)

		assigned_user = frappe.db.get_value("Employee", assigned_emp, "user_id")
		other_emp = next(e for e in (self.marcus, self.elena, self.devon) if e != assigned_emp)
		other_user = frappe.db.get_value("Employee", other_emp, "user_id")
		if assigned_user:
			self.assertTrue(is_ro_visible_to_user(ro.name, assigned_user))
			self.assertIn(ro.name, get_eligible_ro_names_for_employee(assigned_emp))
		if other_user:
			self.assertFalse(is_ro_visible_to_user(ro.name, other_user))
			self.assertNotIn(ro.name, get_eligible_ro_names_for_employee(other_emp))

		se_extra = frappe.get_doc({
			"doctype": "Schedule Entry",
			"repair_order": ro.name,
			"entry_type": "Repair",
			"status": "Scheduled",
			"scheduled_date": target_date,
			"scheduled_time": "14:00:00",
			"estimated_duration": 60,
			"service_bay": self.bay_main,
			"assigned_technician": assigned_emp,
			"assignment_locked": 0,
		}).insert(ignore_permissions=True)
		self.track(se_extra)

		ro.reload()
		ro.pick_up_vehicle()
		se_extra.reload()
		self.assertEqual(cint(se_extra.assignment_locked), 1)

	def test_leave_application_surfaces_conflicts_in_rebalance_inputs(self):
		"""Submitting approved Leave Application does not mutate SEs synchronously; get_rebalance_inputs flags conflicts."""
		target_date = self._next_workdays(count=1, start_offset=22)[0]
		veh2 = self.create_test_vehicle(customer=self.customer)

		ro_unlocked = self._make_repair_order(
			services=[{
				"service_title": "Brake Pad Swap",
				"status": "Estimating",
				"labor_hours": 1.0,
				"required_capabilities_json": json.dumps(["Brakes & Suspension"]),
			}],
		)
		se_unlocked = frappe.get_doc({
			"doctype": "Schedule Entry",
			"repair_order": ro_unlocked.name,
			"entry_type": "Repair",
			"status": "Scheduled",
			"scheduled_date": target_date,
			"scheduled_time": "09:00:00",
			"estimated_duration": 60,
			"service_bay": self.bay_main,
			"assigned_technician": self.marcus,
			"assignment_mode": "Auto",
			"assignment_locked": 0,
			"required_capabilities_json": json.dumps(["Brakes & Suspension"]),
		}).insert(ignore_permissions=True)
		self.track(se_unlocked)

		ro_locked = self._make_repair_order(
			vehicle=veh2.name,
			services=[{
				"service_title": "Suspension Inspection",
				"status": "Estimating",
				"labor_hours": 1.0,
				"required_capabilities_json": json.dumps(["Brakes & Suspension"]),
			}],
		)
		se_locked = frappe.get_doc({
			"doctype": "Schedule Entry",
			"repair_order": ro_locked.name,
			"entry_type": "Repair",
			"status": "Scheduled",
			"scheduled_date": target_date,
			"scheduled_time": "11:00:00",
			"estimated_duration": 60,
			"service_bay": self.bay_main,
			"assigned_technician": self.marcus,
			"assignment_mode": "Manual Override",
			"assignment_locked": 1,
			"required_capabilities_json": json.dumps(["Brakes & Suspension"]),
		}).insert(ignore_permissions=True)
		self.track(se_locked)

		leave_type = frappe.db.get_value("Leave Type", {"allow_negative": 1}, "name") or "Casual Leave"
		leave = frappe.get_doc({
			"doctype": "Leave Application",
			"employee": self.marcus,
			"company": self.manifest.company,
			"leave_type": leave_type,
			"from_date": target_date,
			"to_date": target_date,
			"total_leave_days": 1,
			"status": "Approved",
			"description": f"{TEST_PREFIX}W3HookLeave",
		})
		leave.flags.ignore_validate = True
		leave.flags.ignore_mandatory = True
		leave.insert(ignore_permissions=True)
		self.track(leave)
		leave.flags.ignore_validate = True
		leave.submit()

		se_unlocked.reload()
		se_locked.reload()
		self.assertEqual(se_unlocked.assigned_technician, self.marcus)
		self.assertEqual(se_locked.assigned_technician, self.marcus)

		inputs = get_rebalance_inputs(target_date=target_date)
		self.assertTrue(inputs["success"])
		conflicts_by_se = {c["schedule_entry"]: c for c in inputs["data"]["leave_conflicts"]}
		self.assertIn(se_unlocked.name, conflicts_by_se)
		self.assertEqual(conflicts_by_se[se_unlocked.name]["assignment_locked"], 0)
		self.assertIn(se_locked.name, conflicts_by_se)
		self.assertEqual(conflicts_by_se[se_locked.name]["assignment_locked"], 1)

	def test_zero_capability_generalist_fallback_and_non_shop_tech_exclusion(self):
		"""When zero active shop technicians have capabilities_json, generalist fallback activates; is_shop_technician=0 is excluded."""
		target_date = self._next_workdays(count=1, start_offset=25)[0]

		saved_emp_state: dict[str, dict[str, Any]] = {}
		for row in frappe.get_all(
			"Employee",
			filters={"status": "Active"},
			fields=["name", "is_shop_technician", "capabilities_json"],
			ignore_permissions=True,
		):
			saved_emp_state[row.name] = {
				"is_shop_technician": cint(row.is_shop_technician),
				"capabilities_json": row.capabilities_json,
			}

		try:
			# Clear capabilities_json on all active shop technicians -> generalist fallback mode
			for emp_id in self.canonical_techs:
				frappe.db.set_value("Employee", emp_id, "capabilities_json", "[]", update_modified=False)

			ro_unlocked = self._make_repair_order(
				services=[{
					"service_title": "Brake Pad Swap",
					"status": "Estimating",
					"labor_hours": 1.0,
					"required_capabilities_json": json.dumps(["Brakes & Suspension"]),
				}],
			)
			se_unlocked = frappe.get_doc({
				"doctype": "Schedule Entry",
				"repair_order": ro_unlocked.name,
				"entry_type": "Repair",
				"status": "Scheduled",
				"scheduled_date": target_date,
				"scheduled_time": "09:00:00",
				"estimated_duration": 60,
				"service_bay": self.bay_main,
				"assigned_technician": self.marcus,
				"assignment_mode": "Auto",
				"assignment_locked": 0,
				"required_capabilities_json": json.dumps(["Brakes & Suspension"]),
			}).insert(ignore_permissions=True)
			self.track(se_unlocked)

			inputs = get_rebalance_inputs(target_date=target_date)
			self.assertTrue(inputs["success"])
			entries_by_name = {e["name"]: e for e in inputs["data"]["window_entries"]}
			self.assertEqual(entries_by_name[se_unlocked.name]["required_capabilities"], [])

			res_apply = apply_rebalance_assignments(
				target_date=target_date,
				assignments=[
					{"schedule_entry": se_unlocked.name, "to_tech": self.elena, "reason": "Generalist fallback"},
				],
			)
			self.assertEqual(res_apply["data"]["applied_count"], 1)

			# Setting is_shop_technician=0 on Noah excludes him
			frappe.db.set_value("Employee", self.noah, "is_shop_technician", 0, update_modified=False)
			inputs_excl = get_rebalance_inputs(target_date=target_date)
			tech_ids = {t["employee"] for t in inputs_excl["data"]["technicians"]}
			self.assertNotIn(self.noah, tech_ids)

			# Strict mode resumes once >=1 active shop technician has a capability configured
			frappe.db.set_value(
				"Employee",
				self.marcus,
				"capabilities_json",
				json.dumps(["Tires & Maintenance"]),
				update_modified=False,
			)
			res_strict = apply_rebalance_assignments(
				target_date=target_date,
				assignments=[
					{"schedule_entry": se_unlocked.name, "to_tech": self.devon, "reason": "Unskilled in strict mode"},
				],
			)
			self.assertEqual(res_strict["data"]["applied_count"], 0)
			self.assertEqual(res_strict["data"]["skipped"][0]["skip_reason"], "unqualified")
		finally:
			for emp_id, state in saved_emp_state.items():
				if frappe.db.exists("Employee", emp_id):
					frappe.db.set_value("Employee", emp_id, state, update_modified=False)
