# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

import json

import frappe

from ism.tests.base import ISMTestCase


class TestServiceBay(ISMTestCase):
	def setUp(self):
		super().setUp()
		self.bay_alpha = "Sim Unit Bay Alpha"
		self.bay_beta = "Sim Unit Bay Beta"
		self.cleanup()

	def tearDown(self):
		self.cleanup()
		super().tearDown()

	def cleanup(self):
		for name in [self.bay_alpha, self.bay_beta]:
			if frappe.db.exists("Service Bay", name):
				frappe.delete_doc("Service Bay", name, force=True, ignore_permissions=True)

	def test_service_bay_creation_and_capabilities(self):
		bay = frappe.get_doc({
			"doctype": "Service Bay",
			"bay_name": self.bay_alpha,
			"is_active": 1,
			"description": "Primary EV and alignment bay",
			"capabilities_json": json.dumps(["Lift", "EV High Voltage", "Lift"]),
		})
		bay.insert(ignore_permissions=True)
		self.track(bay)

		self.assertTrue(frappe.db.exists("Service Bay", self.bay_alpha))
		loaded = frappe.get_doc("Service Bay", self.bay_alpha)
		caps = loaded.get_capabilities()
		self.assertEqual(caps, ["EV High Voltage", "Lift"])

	def test_service_bay_active_filtering(self):
		bay1 = frappe.get_doc({
			"doctype": "Service Bay",
			"bay_name": self.bay_alpha,
			"is_active": 1,
		}).insert(ignore_permissions=True)
		self.track(bay1)

		bay2 = frappe.get_doc({
			"doctype": "Service Bay",
			"bay_name": self.bay_beta,
			"is_active": 0,
		}).insert(ignore_permissions=True)
		self.track(bay2)

		active_bays = frappe.get_all("Service Bay", filters={"is_active": 1}, pluck="name")
		self.assertIn(self.bay_alpha, active_bays)
		self.assertNotIn(self.bay_beta, active_bays)

	def test_service_bay_deletion_blocked_with_active_schedule_entry(self):
		"""Verify Service Bay cannot be deleted when it has active schedule entries."""
		bay = frappe.get_doc({
			"doctype": "Service Bay",
			"bay_name": self.bay_alpha,
			"is_active": 1,
		}).insert(ignore_permissions=True)
		self.track(bay)

		se = frappe.get_doc({
			"doctype": "Schedule Entry",
			"entry_type": "Diagnostic",
			"service_bay": self.bay_alpha,
			"scheduled_date": frappe.utils.today(),
			"scheduled_time": "09:00:00",
			"estimated_duration": 60,
			"status": "Scheduled",
		}).insert(ignore_permissions=True)
		self.track(se)

		with self.assertRaises(frappe.ValidationError):
			frappe.delete_doc("Service Bay", self.bay_alpha, force=True, ignore_permissions=True)

		se.status = "Cancelled"
		se.save(ignore_permissions=True)

		frappe.delete_doc("Service Bay", self.bay_alpha, force=True, ignore_permissions=True)
		self.assertFalse(frappe.db.exists("Service Bay", self.bay_alpha))

	def test_service_bay_deletion_blocked_with_confirmed_schedule_entry(self):
		"""Verify Service Bay cannot be deleted when it has Confirmed schedule entries."""
		bay = frappe.get_doc({
			"doctype": "Service Bay",
			"bay_name": self.bay_beta,
			"is_active": 1,
		}).insert(ignore_permissions=True)
		self.track(bay)

		se = frappe.get_doc({
			"doctype": "Schedule Entry",
			"entry_type": "Diagnostic",
			"service_bay": self.bay_beta,
			"scheduled_date": frappe.utils.today(),
			"scheduled_time": "11:00:00",
			"estimated_duration": 60,
			"status": "Confirmed",
		}).insert(ignore_permissions=True)
		self.track(se)

		with self.assertRaises(frappe.ValidationError):
			frappe.delete_doc("Service Bay", self.bay_beta, force=True, ignore_permissions=True)

		se.status = "Cancelled"
		se.save(ignore_permissions=True)

		frappe.delete_doc("Service Bay", self.bay_beta, force=True, ignore_permissions=True)
		self.assertFalse(frappe.db.exists("Service Bay", self.bay_beta))

	def test_service_package_required_capabilities_and_patch_idempotent(self):
		"""Verify Service Package normalizes required_capabilities_json and migration patch is idempotent."""
		from ism.patches.v1_0.phase2_capabilities_and_scheduling_diet import execute as run_phase2_patch

		cap_name = "Sim Package Cap Protect"
		if not frappe.db.exists("Shop Capability", cap_name):
			cap_doc = frappe.get_doc({
				"doctype": "Shop Capability",
				"capability_name": cap_name,
				"applies_to": "Both",
				"is_active": 1,
			}).insert(ignore_permissions=True)
			self.track(cap_doc)

		pkg = frappe.get_doc({
			"doctype": "Service Package",
			"package_name": "Sim Capability Package Protection",
			"standard_labor_hours": 1.0,
			"required_capabilities_json": json.dumps([cap_name, cap_name]),
		}).insert(ignore_permissions=True)
		self.track(pkg)

		run_phase2_patch()
		run_phase2_patch()
		pkg.reload()
		self.assertEqual(pkg.get_required_capabilities(), [cap_name])
