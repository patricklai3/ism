# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

import json
from unittest.mock import patch

import frappe
from frappe.utils import cint, flt, today

from ism.ism.doctype.repair_order.repair_order import (
	get_deferred_services_for_vehicle,
	get_filtered_vehicles,
	get_service_package_details,
	get_vehicle_customers,
)
from ism.tests.base import ISMTestCase, TEST_PREFIX


class TestRepairOrder(ISMTestCase):
	def setUp(self):
		super().setUp()
		self.customer = self.create_test_customer(customer_name=f"{TEST_PREFIX}Repair_Cust")
		self.vehicle = self.create_test_vehicle(
			license_plate="REPAIR-01",
			customer=self.customer.name,
		)

	def test_repair_order_creation_and_naming(self):
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 54000,
			"customer_concern": "Brake squeak and routine oil service",
		})
		ro.insert()
		self.track(ro)

		self.assertTrue(ro.name.startswith("RO-"))
		self.assertEqual(ro.status, "Draft Estimate")
		self.assertEqual(ro.vehicle_location, "In Customer Lot")
		self.assertEqual(ro.odometer_in, 54000)

	def test_user_creation_permission_and_in_create_flag(self):
		for dt in ["Repair Order", "Repair Vehicle", "Service Package"]:
			meta = frappe.get_meta(dt)
			self.assertEqual(
				cint(getattr(meta, "in_create", 0)),
				0,
				f"DocType {dt} has in_create=1 ('User Cannot Create'), which hides the '+ Add' button on List Views.",
			)
			self.assertTrue(
				frappe.has_permission(dt, "create", user="Administrator"),
				f"Administrator should have create permission on {dt}",
			)

	def test_service_package_expansion_and_totals(self):
		# Create test part items
		part1 = self.create_test_item(item_code="PART-PADS-1", is_stock_item=0, standard_rate=80)
		part2 = self.create_test_item(item_code="PART-FLUID-1", is_stock_item=0, standard_rate=20)

		# Create service package with labor hours, rate, and nested parts
		pkg = frappe.get_doc({
			"doctype": "Service Package",
			"package_name": "Front Brake Renewal",
			"standard_labor_hours": 1.5,
			"hourly_rate": 120.0,
			"items": [
				{"item_code": part1.name, "qty": 1, "rate": 80},
				{"item_code": part2.name, "qty": 2, "rate": 20},
			],
		})
		pkg.insert()
		self.track(pkg)

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 54000,
		})
		ro.insert()
		self.track(ro)

		# Add service package to Repair Order
		ro.add_service_package(pkg.name)
		ro.reload()

		self.assertEqual(len(ro.services), 1)
		service = ro.services[0]
		self.assertEqual(service.service_title, "Front Brake Renewal")
		self.assertEqual(service.service_package, pkg.name)
		self.assertEqual(flt(service.labor_hours), 1.5)
		self.assertEqual(flt(service.labor_rate), 120.0)
		self.assertEqual(flt(service.labor_amount), 180.0)

		# Parts: 1 * 80 + 2 * 20 = 120.0
		self.assertEqual(flt(service.parts_total), 120.0)
		parts_data = json.loads(service.parts)
		self.assertEqual(len(parts_data), 2)
		self.assertEqual(parts_data[0]["item_code"], part1.name)
		self.assertEqual(flt(parts_data[0]["amount"]), 80.0)
		self.assertEqual(parts_data[1]["item_code"], part2.name)
		self.assertEqual(flt(parts_data[1]["amount"]), 40.0)

		# Service total: 180 (labor) + 120 (parts) = 300.0 (Repair Order is strictly pre-tax)
		self.assertEqual(flt(service.total_amount), 300.0)
		self.assertEqual(flt(ro.net_total), 300.0)
		self.assertEqual(flt(ro.grand_total), 300.0)
		ro_meta = frappe.get_meta("Repair Order")
		self.assertIsNone(ro_meta.get_field("tax_rate"))
		self.assertIsNone(ro_meta.get_field("taxes_and_charges"))
		self.assertIsNone(ro_meta.get_field("total_taxes_and_charges"))

	def test_get_service_package_details_rpc(self):
		part = self.create_test_item(item_code="PART-FILT-1", is_stock_item=0, standard_rate=35)
		pkg = frappe.get_doc({
			"doctype": "Service Package",
			"package_name": "Engine Oil & Filter Change",
			"category": "Maintenance",
			"standard_labor_hours": 0.5,
			"hourly_rate": 120.0,
			"items": [
				{"item_code": part.name, "qty": 1, "rate": 35},
			],
		})
		pkg.insert()
		self.track(pkg)

		details = get_service_package_details(pkg.name)
		self.assertEqual(details["package_name"], "Engine Oil & Filter Change")
		self.assertEqual(details["category"], "Maintenance")
		self.assertEqual(flt(details["standard_labor_hours"]), 0.5)
		self.assertEqual(flt(details["hourly_rate"]), 120.0)
		self.assertEqual(flt(details["service_rate"]), 60.0)
		self.assertEqual(len(details["parts"]), 1)
		self.assertEqual(flt(details["parts_total"]), 35.0)

	def test_save_service_as_package(self):
		"""Advisors can create a custom one-off service with nested parts and save it as a reusable Service Package."""
		part1 = self.create_test_item("TEST-PLUG-1", is_stock_item=0, standard_rate=25)
		part2 = self.create_test_item("TEST-COIL-1", is_stock_item=0, standard_rate=85)

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 75000,
			"services": [
				{
					"service_title": "Custom Ignition Tune-Up",
					"labor_hours": 2.0,
					"labor_rate": 120.0,
					"parts": json.dumps([
						{"item_code": part1.name, "item_name": "Spark Plug", "qty": 4, "rate": 25, "amount": 100},
						{"item_code": part2.name, "item_name": "Ignition Coil", "qty": 1, "rate": 85, "amount": 85},
					]),
					"advisor_notes": "Replaces plugs and cylinder 3 coil pack",
				}
			],
		})
		ro.insert()
		self.track(ro)

		service_row = ro.services[0]
		res = ro.save_service_as_package(
			service_row_id=service_row.name,
			package_name="Ignition Overhaul Package",
		)
		self.assertEqual(res.get("status"), "success")
		self.assertEqual(res.get("package_name"), "Ignition Overhaul Package")

		# Verify Service Package created in DB
		self.assertTrue(frappe.db.exists("Service Package", "Ignition Overhaul Package"))
		pkg_doc = frappe.get_doc("Service Package", "Ignition Overhaul Package")
		self.track(pkg_doc)
		self.assertEqual(flt(pkg_doc.standard_labor_hours), 2.0)
		self.assertEqual(flt(pkg_doc.hourly_rate), 120.0)
		self.assertEqual(len(pkg_doc.items), 2)
		self.assertEqual(pkg_doc.items[0].item_code, part1.name)
		self.assertEqual(flt(pkg_doc.items[0].qty), 4)
		self.assertEqual(flt(pkg_doc.items[1].rate), 85)

		# Verify service row updated with linked package
		ro.reload()
		self.assertEqual(ro.services[0].service_package, "Ignition Overhaul Package")

	def test_bay_pickup_parking_and_service_completion(self):
		part = self.create_test_item("TEST-PART-BRAKE", is_stock_item=0, standard_rate=200)

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 54000,
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Brake Service",
					"status": "Approved",
					"labor_hours": 1.0,
					"labor_rate": 120.0,
					"parts": json.dumps([
						{"item_code": part.name, "item_name": "Brake Rotor", "qty": 1, "rate": 200, "amount": 200}
					]),
				}
			],
		})
		ro.insert()
		self.track(ro)

		# 1. Pick Up Vehicle
		ro.pick_up_vehicle()
		ro.reload()
		self.assertEqual(ro.vehicle_location, "In Bay / Being Serviced")
		self.assertEqual(ro.status, "Authorized - In Progress")
		self.assertIsNotNone(ro.picked_up_at)
		self.assertEqual(ro.progress_percent, 0.0)

		# 2. Complete Service
		service_row = ro.services[0]
		ro.toggle_service_completion(service_row.name, 1)
		ro.reload()
		self.assertEqual(ro.services[0].is_completed, 1)
		self.assertIsNotNone(ro.services[0].completed_at)
		self.assertEqual(ro.progress_percent, 100.0)

		# 3. Park Vehicle back in Lot
		ro.park_vehicle()
		ro.reload()
		self.assertEqual(ro.vehicle_location, "Completed / Parked in Lot")
		self.assertEqual(ro.status, "Work Completed")
		self.assertIsNotNone(ro.parked_at)

	def test_customer_authorization_and_deferred_services(self):
		part1 = self.create_test_item("TEST-BRAKES-SVC", is_stock_item=0, standard_rate=300)
		part2 = self.create_test_item("TEST-TRANS-FLUID", is_stock_item=0, standard_rate=250)

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 54000,
			"services": [
				{
					"service_title": "Brake Replacement",
					"status": "Estimating",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"parts": json.dumps([{"item_code": part1.name, "item_name": "Brakes", "qty": 1, "rate": 300, "amount": 300}]),
				},
				{
					"service_title": "Transmission Flush",
					"status": "Estimating",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"parts": json.dumps([{"item_code": part2.name, "item_name": "Flush Fluid", "qty": 1, "rate": 250, "amount": 250}]),
				},
			],
		})
		ro.insert()
		self.track(ro)

		# Approve Service 1, Decline Service 2
		ro.authorize_jobs(
			approvals={"1": "Approved", "2": "Declined"},
			channel="Remote Web Link",
			signer_name="John Customer",
		)
		ro.reload()

		self.assertEqual(ro.approval_status, "Partially Approved")
		self.assertEqual(ro.services[0].status, "Approved")
		self.assertEqual(ro.services[1].status, "Declined")
		# Approved service total: 100 labor + 300 part = 400.0
		self.assertEqual(flt(ro.net_total), 400.0)
		self.assertIsNotNone(ro.audit_hash)

		# Verify declined service logged into Vehicle Deferred Service
		deferred = frappe.get_all(
			"Vehicle Deferred Service",
			filters={"parent": self.vehicle.name, "job_title": "Transmission Flush"},
		)
		self.assertEqual(len(deferred), 1)

		# Verify get_deferred_services_for_vehicle returns properly formatted entries
		deferred_api = get_deferred_services_for_vehicle(self.vehicle.name)
		self.assertEqual(len(deferred_api), 1)
		item = deferred_api[0]
		self.assertEqual(item.job_title, "Transmission Flush")
		self.assertEqual(item.service_title, "Transmission Flush")
		self.assertEqual(item.service_description, "Transmission Flush")
		self.assertEqual(item.estimated_amount, 350.0)
		self.assertEqual(item.estimated_cost, 350.0)
		self.assertEqual(item.repair_order, ro.name)
		self.assertEqual(item.decline_reason, "Declined during customer authorization")

		# Test adding deferred service into a new repair order
		ro2 = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 55000,
		})
		ro2.insert()
		self.track(ro2)

		res = ro2.add_deferred_services(deferred_items=deferred_api)
		self.assertEqual(res.get("status"), "success")
		self.assertEqual(res.get("added_count"), 1)
		ro2.reload()
		self.assertEqual(len(ro2.services), 1)
		self.assertEqual(ro2.services[0].service_title, "Transmission Flush")
		self.assertEqual(ro2.services[0].status, "Estimating")
		self.assertEqual(ro2.approval_status, "Estimating")
		self.assertEqual(flt(ro2.services[0].total_amount), 350.0)

		# Attempting to add duplicate is ignored safely
		res_dup = ro2.add_deferred_services(deferred_items=[{"job_title": "Transmission Flush"}])
		self.assertEqual(res_dup.get("added_count"), 0)

		# Authorize and complete the previously deferred service
		ro2.authorize_jobs(
			approvals={"1": "Approved"},
			channel="Remote Web Link",
			signer_name="John Customer",
		)
		ro2.reload()
		ro2.pick_up_vehicle()
		ro2.reload()
		ro2.toggle_service_completion(service_row_id=ro2.services[0].name, is_completed=1)

		# Verify deferred service is marked 'Completed Later'
		deferred_rec = frappe.db.get_value(
			"Vehicle Deferred Service",
			{"parent": self.vehicle.name, "job_title": "Transmission Flush"},
			"status"
		)
		self.assertEqual(deferred_rec, "Completed Later")

		# Verify it no longer appears in open recommendations
		open_deferred = get_deferred_services_for_vehicle(self.vehicle.name)
		self.assertEqual(len(open_deferred), 0)

	def test_process_payment_and_release(self):
		part = self.create_test_item("TEST-OIL-FILTER", is_stock_item=0, standard_rate=50)

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 54000,
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Oil Service",
					"status": "Approved",
					"labor_hours": 0.5,
					"labor_rate": 100.0,
					"parts": json.dumps([
						{"item_code": part.name, "item_name": "Oil Filter", "qty": 1, "rate": 50, "amount": 50}
					]),
				}
			],
		})
		ro.insert()
		self.track(ro)

		# Process payment and release
		res = ro.process_payment_and_release(
			payment_method="Cash",
			odometer_out=54020,
		)
		ro.reload()

		self.assertEqual(res.get("status"), "success")
		self.assertEqual(ro.docstatus, 0)
		self.assertEqual(ro.status, "Closed / Released")
		self.assertEqual(ro.payment_status, "Paid")
		self.assertEqual(ro.vehicle_released, 1)
		self.assertEqual(ro.vehicle_location, "Released to Customer")
		self.assertTrue(bool(ro.sales_invoice))

		# Verify background Sales Invoice exists and is submitted
		si = frappe.get_doc("Sales Invoice", ro.sales_invoice)
		self.assertEqual(si.docstatus, 1)
		self.assertEqual(flt(si.outstanding_amount), 0.0)
		self.assertEqual(si.update_stock, 1)

		# Verify ERPNext vanilla Sales Tax is applied on Sales Invoice while RO stays strictly pre-tax
		self.assertEqual(flt(si.net_total), flt(ro.net_total))
		self.assertEqual(flt(ro.grand_total), flt(ro.net_total))
		self.assertGreater(len(si.taxes), 0)
		self.assertEqual(flt(si.taxes[0].rate), 13.0)
		self.assertEqual(flt(si.total_taxes_and_charges), flt(ro.net_total * 0.13, 2))
		self.assertEqual(flt(si.grand_total), flt(ro.net_total + si.total_taxes_and_charges, 2))

		# Verify items on Sales Invoice contain both labor and nested parts
		item_codes = [item.item_code for item in si.items]
		self.assertIn(part.name, item_codes)

		# Verify vehicle specs updated
		veh = frappe.get_doc("Repair Vehicle", self.vehicle.name)
		self.assertEqual(veh.last_odometer, 54020)
		self.assertEqual(str(veh.last_service_date), today())

	def test_odometer_out_validation(self):
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 54000,
			"odometer_out": 53900,  # Lower than in
		})
		self.assertRaises(frappe.ValidationError, ro.insert)

	def test_get_vehicle_customers(self):
		"""Verify get_vehicle_customers returns primary and linked customers for a vehicle."""
		cust2 = self.create_test_customer(customer_name=f"{TEST_PREFIX}Secondary_Cust")
		veh = frappe.get_doc("Repair Vehicle", self.vehicle.name)
		veh.append("customers", {
			"customer": cust2.name,
			"relationship": "Authorized Driver",
			"is_primary": 0,
		})
		veh.save()

		customers = get_vehicle_customers(self.vehicle.name)
		self.assertTrue(len(customers) >= 2)
		cust_ids = [c["customer"] for c in customers]
		self.assertIn(self.customer.name, cust_ids)
		self.assertIn(cust2.name, cust_ids)

		primary_entry = next(c for c in customers if c["customer"] == self.customer.name)
		self.assertEqual(primary_entry["is_primary"], 1)

	def test_submitted_repair_order_dynamic_lifecycle_and_supplements(self):
		part1 = self.create_test_item("TEST-BRAKE-PAD-X", is_stock_item=0, standard_rate=150)
		part2 = self.create_test_item("TEST-ROTOR-X", is_stock_item=0, standard_rate=200)

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 60000,
			"customer_concern": "Brake grind and inspection",
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Brake Service",
					"status": "Approved",
					"labor_hours": 2.0,
					"labor_rate": 120.0,
					"parts": json.dumps([
						{"item_code": part1.name, "item_name": "Brake Pad", "qty": 1, "rate": 150, "amount": 150}
					]),
				}
			],
		})
		ro.insert()
		self.track(ro)

		# 1. Non-submittable Repair Order maintains docstatus 0
		self.assertEqual(ro.docstatus, 0)

		# 2. Bay execution on submitted document
		ro.pick_up_vehicle()
		ro.reload()
		self.assertEqual(ro.vehicle_location, "In Bay / Being Serviced")
		self.assertEqual(ro.status, "Authorized - In Progress")
		self.assertIsNotNone(ro.picked_up_at)

		# 3. Technician toggles completion on submitted document
		service_row = ro.services[0]
		ro.toggle_service_completion(service_row_id=service_row.name, is_completed=1)
		ro.reload()
		self.assertEqual(ro.services[0].is_completed, 1)
		self.assertIsNotNone(ro.services[0].completed_at)
		self.assertEqual(ro.progress_percent, 100.0)

		# 4. Discovered teardown issue -> Add supplement on submitted document
		supp_res = ro.add_supplement(
			service_title="Replace Warped Rotor",
			category="Mechanical",
			labor_hours=1.0,
			labor_rate=120.0,
			parts=[{"item_code": part2.name, "qty": 1, "rate": 200}],
			notes="Rotor thickness below discard spec",
		)
		self.assertEqual(supp_res.get("status"), "success")
		ro.reload()
		self.assertEqual(len(ro.services), 2)
		self.assertEqual(ro.services[1].is_supplement, 1)
		self.assertEqual(ro.services[1].status, "Estimating")
		# Only service 0 is approved so far, so 1 of 1 approved services is completed = 100%
		self.assertEqual(ro.progress_percent, 100.0)

		# 5. Authorize supplement
		ro.authorize_jobs(
			approvals={"1": "Approved", "2": "Approved"},
			channel="In-Person Signature",
			signer_name="Liam Chen",
		)
		ro.reload()
		self.assertEqual(ro.services[1].status, "Approved")
		# Now 1 of 2 approved services is completed = 50%
		self.assertEqual(ro.progress_percent, 50.0)

		# Complete supplement service
		ro.toggle_service_completion(service_row_id=ro.services[1].name, is_completed=1)
		ro.reload()
		self.assertEqual(ro.progress_percent, 100.0)

		# 6. Park vehicle back in lot
		ro.park_vehicle()
		ro.reload()
		self.assertEqual(ro.vehicle_location, "Completed / Parked in Lot")
		self.assertEqual(ro.status, "Work Completed")

		# 7. Finalize payment and vehicle release
		release_res = ro.process_payment_and_release(
			payment_method="Cash",
			odometer_out=60015,
		)
		ro.reload()
		self.assertEqual(release_res.get("status"), "success")
		self.assertEqual(ro.status, "Closed / Released")
		self.assertEqual(ro.vehicle_released, 1)
		self.assertEqual(ro.vehicle_location, "Released to Customer")
		self.assertIsNotNone(ro.sales_invoice)

	def test_delete_service_on_repair_order_recalculates_required_capabilities(self):
		"""Verify adding/deleting service rows on Repair Order recalculates required_capabilities_json."""
		from ism.scheduling.skills import parse_capabilities

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 15000,
			"status": "Draft Estimate",
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Mobile / Untagged Service",
					"status": "Approved",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"required_capabilities_json": "[]",
				},
				{
					"service_title": "Alignment Service",
					"status": "Approved",
					"labor_hours": 1.5,
					"labor_rate": 100.0,
					"required_capabilities_json": '["Lift", "Alignment Rack", "Lift"]',
				},
			],
		})
		ro.insert()
		self.track(ro)
		# Child row capabilities normalized & union rolled up to RO
		self.assertEqual(parse_capabilities(ro.services[1].required_capabilities_json), ["Alignment Rack", "Lift"])
		self.assertEqual(parse_capabilities(ro.required_capabilities_json), ["Alignment Rack", "Lift"])

		# Delete the tagged service -> RO required_capabilities_json becomes empty
		ro.services.pop(1)
		ro.save()
		ro.reload()
		self.assertEqual(len(ro.services), 1)
		self.assertEqual(parse_capabilities(ro.required_capabilities_json), [])

		# Add a service requiring Lift -> RO required_capabilities_json becomes ["Lift"]
		ro.append("services", {
			"service_title": "Brake Service",
			"status": "Approved",
			"labor_hours": 1.0,
			"labor_rate": 100.0,
			"required_capabilities_json": '["Lift"]',
		})
		ro.save()
		ro.reload()
		self.assertEqual(parse_capabilities(ro.required_capabilities_json), ["Lift"])

		# Clear services -> RO required_capabilities_json becomes empty
		ro.services = []
		ro.save()
		ro.reload()
		self.assertEqual(len(ro.services), 0)
		self.assertEqual(parse_capabilities(ro.required_capabilities_json), [])

	def test_unapproved_pickup_and_status_progression_blocked(self):
		"""Verify that starting work, pulling car into bay, or advancing status without authorization is strictly blocked."""
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 70000,
			"customer_concern": "Check engine light",
			"services": [
				{
					"service_title": "Diagnostic Scan",
					"status": "Pending Approval",
					"labor_hours": 1.0,
					"labor_rate": 150.0,
				}
			],
		})
		ro.insert()
		self.track(ro)

		# 1. Calling pick_up_vehicle without customer approval must throw ValidationError
		with self.assertRaises(frappe.ValidationError):
			ro.pick_up_vehicle()

		# 2. Directly setting vehicle_location to In Bay without customer approval must throw ValidationError
		ro.vehicle_location = "In Bay / Being Serviced"
		with self.assertRaises(frappe.ValidationError):
			ro.save()
		ro.reload()

		# 3. Directly advancing status to Authorized - In Progress without customer approval must throw ValidationError
		ro.status = "Authorized - In Progress"
		with self.assertRaises(frappe.ValidationError):
			ro.save()
		ro.reload()

	def test_unapproved_service_completion_blocked(self):
		"""Verify that services cannot be marked completed unless customer has approved them."""
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 72000,
			"customer_concern": "Suspension noise",
			"services": [
				{
					"service_title": "Strut Replacement",
					"status": "Pending Approval",
					"labor_hours": 2.0,
					"labor_rate": 120.0,
				}
			],
		})
		ro.insert()
		self.track(ro)

		# 1. toggle_service_completion must throw ValidationError on unapproved service
		service_row = ro.services[0]
		with self.assertRaises(frappe.ValidationError):
			ro.toggle_service_completion(service_row.name, 1)

		# 2. Saving doc with is_completed=1 on unapproved service must throw ValidationError
		ro.services[0].is_completed = 1
		with self.assertRaises(frappe.ValidationError):
			ro.save()

	def test_module_level_authorize_jobs_and_guards(self):
		"""Verify authorize_jobs instance method works, syncs services, and unblocks execution."""
		item = self.create_test_item("TEST-ALIGN-P", is_stock_item=0, standard_rate=120)
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 80000,
			"services": [
				{
					"service_title": "Wheel Alignment",
					"status": "Pending Approval",
					"labor_hours": 1.0,
					"labor_rate": 120.0,
					"parts": json.dumps([{"item_code": item.name, "item_name": "Alignment Shim", "qty": 1, "rate": 20}]),
				}
			],
		})
		ro.insert()
		self.track(ro)

		fake_signature = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
		res = ro.authorize_jobs(
			approvals={"1": "Approved"},
			channel="In-Person Signature",
			signer_name="Alice Smith",
			signature_image=fake_signature,
		)
		self.assertEqual(res.get("status"), "success")
		self.assertEqual(res.get("approval_status"), "Approved")

		ro.reload()
		self.assertEqual(ro.approval_status, "Approved")
		self.assertEqual(ro.services[0].status, "Approved")
		self.assertEqual(ro.status, "Authorized - In Progress")
		self.assertEqual(ro.authorized_by, "Alice Smith")
		self.assertIsNotNone(ro.audit_hash)
		self.assertTrue(ro.signature_image.startswith("/files/sig_") or ro.signature_image.startswith("/private/files/sig_"))

		# Bay pickup and service completion should now succeed
		pickup_res = ro.pick_up_vehicle()
		self.assertEqual(pickup_res.get("status"), "success")
		self.assertEqual(ro.vehicle_location, "In Bay / Being Serviced")

		comp_res = ro.toggle_service_completion(ro.services[0].name, 1)
		self.assertEqual(comp_res.get("status"), "success")
		self.assertEqual(ro.progress_percent, 100.0)

	def test_run_doc_method_authorize_jobs_with_extra_kwargs(self):
		"""Verify that run_method works with extra keyword arguments like docname and numeric string IDs."""
		item1 = self.create_test_item("TEST-P1-X", is_stock_item=0, standard_rate=50)
		item2 = self.create_test_item("TEST-P2-X", is_stock_item=0, standard_rate=75)

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 85000,
			"services": [
				{
					"service_title": "Brake Job",
					"status": "Pending Approval",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"parts": json.dumps([{"item_code": item1.name, "qty": 1, "rate": 50}]),
				},
				{
					"service_title": "Tire Rotation",
					"status": "Pending Approval",
					"labor_hours": 0.5,
					"labor_rate": 100.0,
					"parts": json.dumps([{"item_code": item2.name, "qty": 1, "rate": 75}]),
				},
			],
		})
		ro.insert()
		self.track(ro)

		fake_sig = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="

		# Call via ro.run_method with docname in kwargs (simulating Frappe's run_doc_method handler)
		res = ro.run_method(
			"authorize_jobs",
			docname=ro.name,
			approvals={"1": "Approved", "2": "Approved"},
			channel="In-Person Signature",
			signer_name="Liam Chen",
			signature_image=fake_sig,
		)
		self.assertEqual(res.get("status"), "success")
		self.assertEqual(res.get("approval_status"), "Approved")

		ro.reload()
		self.assertEqual(ro.approval_status, "Approved")
		self.assertEqual(ro.services[0].status, "Approved")
		self.assertEqual(ro.services[1].status, "Approved")
		self.assertEqual(ro.status, "Authorized - In Progress")
		self.assertEqual(ro.authorized_by, "Liam Chen")
		self.assertIsNotNone(ro.audit_hash)

	def test_manual_advisor_approval_and_cascade(self):
		"""Verify that advisor manually setting approval_status to 'Approved' on submitted doc cascades to services."""
		item = self.create_test_item("TEST-P5-X", is_stock_item=0, standard_rate=120)

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 30000,
			"status": "Pending Authorization",
			"approval_status": "Estimating",
			"services": [
				{
					"service_title": "Engine Diagnostics",
					"status": "Estimating",
					"labor_hours": 1.0,
					"labor_rate": 120.0,
					"parts": json.dumps([{"item_code": item.name, "qty": 1, "rate": 120}]),
				},
			],
		})
		ro.insert()
		self.track(ro)

		# Advisor manually updates header approval_status to Approved and status to Authorized - In Progress
		ro.approval_status = "Approved"
		ro.status = "Authorized - In Progress"
		ro.save(ignore_permissions=True)

		ro.reload()
		self.assertEqual(ro.status, "Authorized - In Progress")
		self.assertEqual(ro.approval_status, "Approved")
		self.assertEqual(ro.services[0].status, "Approved")

		# Technician can work and pick up vehicle
		ro.pick_up_vehicle()
		ro.reload()
		self.assertEqual(ro.vehicle_location, "In Bay / Being Serviced")

	def test_authorize_jobs_with_wrapped_dict_and_json_string(self):
		"""Verify authorize_jobs unwraps wrapped dict and parses json string approvals correctly."""
		item = self.create_test_item("TEST-P6-X", is_stock_item=0, standard_rate=150)

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 45000,
			"status": "Draft Estimate",
			"approval_status": "Pending Approval",
			"services": [
				{
					"service_title": "Transmission Fluid Exchange",
					"status": "Estimating",
					"labor_hours": 1.5,
					"labor_rate": 120.0,
					"parts": json.dumps([{"item_code": item.name, "qty": 4, "rate": 25}]),
				},
			],
		})
		ro.insert()
		self.track(ro)

		fake_sig = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="

		# Simulate handler passing the entire request payload as a wrapped dictionary in the first parameter
		wrapped_payload = {
			"docname": ro.name,
			"approvals": json.dumps({"1": "Approved", "JOB-1": "Approved"}),
			"channel": "In-Person Signature",
			"signer_name": "Liam Chen",
			"signature_image": fake_sig,
			"notes": "Customer signed on shop tablet",
		}
		res = ro.authorize_jobs(wrapped_payload)
		self.assertEqual(res.get("status"), "success")
		self.assertEqual(res.get("approval_status"), "Approved")

		ro.reload()
		self.assertEqual(ro.approval_status, "Approved")
		self.assertEqual(ro.status, "Authorized - In Progress")
		self.assertEqual(ro.authorized_by, "Liam Chen")
		self.assertEqual(ro.verbal_notes, "Customer signed on shop tablet")
		self.assertEqual(ro.services[0].status, "Approved")
		self.assertIsNotNone(ro.audit_hash)

	def test_method_signatures_do_not_contain_args_parameter(self):
		"""Verify that no whitelisted controller methods contain 'args' in their parameters,
		which would cause Frappe's run_doc_method to fail keyword unpacking."""
		import inspect
		from ism.ism.doctype.repair_order.repair_order import RepairOrder

		methods_to_check = [
			"authorize_jobs",
			"pick_up_vehicle",
			"park_vehicle",
			"toggle_service_completion",
			"generate_approval_token",
			"add_service_package",
			"add_supplement",
			"save_service_as_package",
			"process_payment_and_release",
		]

		for method_name in methods_to_check:
			fn = getattr(RepairOrder, method_name, None)
			self.assertIsNotNone(fn, f"Method {method_name} should exist on RepairOrder")
			params = list(inspect.signature(fn).parameters.keys())
			self.assertNotIn("args", params, f"Method {method_name} should not have 'args' parameter (e.g. *args)")

	def test_run_doc_method_pick_up_and_park_vehicle_handler(self):
		"""Verify that run_doc_method handler executes pick_up_vehicle and park_vehicle cleanly when called from desk."""
		from frappe.handler import run_doc_method
		from werkzeug.test import EnvironBuilder
		from werkzeug.wrappers import Request

		builder = EnvironBuilder(method="POST", data={})
		frappe.local.request = Request(builder.get_environ())

		item = self.create_test_item("TEST-P7-X", is_stock_item=0, standard_rate=100)
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 55000,
			"status": "Authorized - In Progress",
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Brake Flush",
					"status": "Approved",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"parts": json.dumps([{"item_code": item.name, "qty": 1, "rate": 20}]),
				},
			],
		})
		ro.insert()
		self.track(ro)

		# 1. Simulate client calling frm.call({ doc: frm.doc, method: "pick_up_vehicle" })
		frappe.response = frappe._dict()
		frappe.response.docs = []
		run_doc_method("pick_up_vehicle", docs=ro.as_json())
		self.assertEqual(frappe.response.message.get("status"), "success")
		self.assertEqual(frappe.response.message.get("vehicle_location"), "In Bay / Being Serviced")

		ro.reload()
		self.assertEqual(ro.vehicle_location, "In Bay / Being Serviced")

		# 2. Simulate client parking vehicle before work is completed (e.g. paused or staged)
		frappe.response = frappe._dict()
		frappe.response.docs = []
		run_doc_method("park_vehicle", docs=ro.as_json())
		self.assertEqual(frappe.response.message.get("status"), "success")
		self.assertEqual(frappe.response.message.get("vehicle_location"), "In Customer Lot")

		ro.reload()
		self.assertEqual(ro.vehicle_location, "In Customer Lot")
		self.assertEqual(ro.status, "Authorized - In Progress")

		# 3. Pull back into bay, complete the service check mark, and park when truly completed
		ro.pick_up_vehicle()
		ro.toggle_service_completion(ro.services[0].name, 1)
		ro.reload()

		frappe.response = frappe._dict()
		frappe.response.docs = []
		run_doc_method("park_vehicle", docs=ro.as_json())
		self.assertEqual(frappe.response.message.get("status"), "success")
		self.assertEqual(frappe.response.message.get("vehicle_location"), "Completed / Parked in Lot")

		ro.reload()
		self.assertEqual(ro.vehicle_location, "Completed / Parked in Lot")
		self.assertEqual(ro.status, "Work Completed")

	def test_public_quote_approval_security_and_type_confusion(self):
		"""Verify public quote approval endpoints reject type confusion and support portal workflow."""
		from ism.api.approval import (
			get_public_quote_approval,
			submit_customer_approval,
			submit_public_quote_approval,
		)

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 12000,
			"status": "Draft Estimate",
			"approval_status": "Pending Approval",
			"services": [
				{
					"service_title": "Tire Rotation",
					"status": "Pending Approval",
					"labor_hours": 0.5,
					"labor_rate": 100.0,
				}
			],
		})
		ro.insert()
		self.track(ro)

		ro.generate_approval_token()
		valid_token = ro.approval_token
		self.assertTrue(bool(valid_token))

		# 1. Type confusion attack test: pass dict instead of string token
		with self.assertRaises(Exception):
			get_public_quote_approval({"!=": ""})

		with self.assertRaises(Exception):
			submit_customer_approval({"!=": ""}, {}, "Hacker", "sig")

		# 2. Valid token fetch
		valid_res = get_public_quote_approval(valid_token)
		self.assertTrue(valid_res.get("valid"))
		self.assertEqual(valid_res.get("repair_order", {}).get("name"), ro.name)

		# 3. Test submit_public_quote_approval alias with list-of-objects payload from web portal
		# and verify 'cmd' kwarg passed by Frappe execute_cmd RPC handler is accepted cleanly
		fake_sig = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
		portal_approvals = [{"job_id": ro.services[0].name, "status": "Approved"}]

		res = submit_public_quote_approval(
			token=valid_token,
			approvals=portal_approvals,
			signer_name="Portal Tester",
			signature_data=fake_sig,
			cmd="ism.api.approval.submit_public_quote_approval",
		)
		self.assertTrue(res.get("success"))

		ro.reload()
		self.assertEqual(ro.approval_status, "Approved")
		self.assertEqual(ro.services[0].status, "Approved")
		self.assertTrue(bool(ro.signature_image))

		# 4. Replay prevention: submitting again on already approved quote must fail
		with self.assertRaises(frappe.ValidationError):
			submit_customer_approval(valid_token, portal_approvals, "Portal Tester", fake_sig)

	def test_no_parts_html_or_stock_bloat_on_save(self):
		"""Verify RepairOrder.validate does not generate parts_html or persist ephemeral stock_qty in s.parts."""
		part = self.create_test_item("TEST-LEAN-PART", is_stock_item=1, standard_rate=40)
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 20000,
			"services": [
				{
					"service_title": "Lean Service",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"parts": json.dumps([{"item_code": part.name, "item_name": "Lean Part", "qty": 2, "rate": 40}]),
				}
			],
		}).insert()
		self.track(ro)

		saved_parts = json.loads(ro.services[0].parts)
		self.assertEqual(len(saved_parts), 1)
		self.assertNotIn("stock_qty", saved_parts[0])
		self.assertNotIn("committed_qty", saved_parts[0])
		self.assertEqual(flt(ro.services[0].parts_total), 80.0)
		self.assertEqual(flt(ro.services[0].total_amount), 180.0)

	def test_on_cancel_persists_status_cancelled(self):
		"""Verify cancelling a submitted Repair Order sets status = 'Cancelled' in the database."""
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 15000,
			"status": "Authorized - In Progress",
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Diagnostic",
					"status": "Approved",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
				}
			],
		})
		ro.insert()
		self.track(ro)

		ro.cancel()
		db_status = frappe.db.get_value("Repair Order", ro.name, "status")
		self.assertEqual(db_status, "Cancelled")

	def test_only_admin_can_delete_repair_order(self):
		"""Verify that only System Manager / Administrator can delete a Repair Order, while non-admin gets PermissionError."""
		ro = self.create_test_repair_order(customer=self.customer.name, vehicle=self.vehicle.name)
		self.track(ro)

		# Create a non-admin test user with Sales User role
		test_user = "test_sales_user_del@example.com"
		if not frappe.db.exists("User", test_user):
			u = frappe.new_doc("User")
			u.email = test_user
			u.first_name = "Test"
			u.last_name = "Sales"
			u.append("roles", {"role": "Sales User"})
			u.flags.ignore_password_policy = True
			u.insert(ignore_permissions=True)
			self.track(u)

		# Switch to non-admin user
		orig_user = frappe.session.user
		try:
			frappe.set_user(test_user)
			with self.assertRaises(frappe.PermissionError):
				frappe.delete_doc("Repair Order", ro.name)
		finally:
			frappe.set_user(orig_user)

		# Administrator should be able to delete successfully (clean up auto-projected board thread first)
		frappe.set_user("Administrator")
		if frappe.db.table_exists("Shop Board Thread"):
			for tname in frappe.get_all("Shop Board Thread", filters={"repair_order": ro.name}, pluck="name"):
				frappe.delete_doc("Shop Board Thread", tname, force=True, ignore_permissions=True)
		frappe.delete_doc("Repair Order", ro.name)
		self.assertFalse(frappe.db.exists("Repair Order", ro.name))

	def test_zero_labor_rate_not_overwritten(self):
		"""Verify that zero labor rate (e.g. warranty / complimentary service) is preserved."""
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 16000,
			"status": "Draft Estimate",
			"services": [
				{
					"service_title": "Complimentary Courtesy Check",
					"status": "Estimating",
					"labor_hours": 0.5,
					"labor_rate": 0.0,
				}
			],
		})
		ro.insert()
		self.track(ro)

		self.assertEqual(ro.services[0].labor_rate, 0.0)
		self.assertEqual(ro.services[0].labor_amount, 0.0)

	def test_repair_order_super_doctype_tabs_and_status_visibility(self):
		"""Verify that Repair Order uses Tab Breaks with status-based visibility for clean stage progression."""
		meta = frappe.get_meta("Repair Order")
		tab_fields = [df for df in meta.fields if df.fieldtype == "Tab Break"]
		tab_names = [df.fieldname for df in tab_fields]

		expected_tabs = ["tab_intake", "tab_estimate", "tab_workshop", "tab_billing"]
		for tab_name in expected_tabs:
			self.assertIn(tab_name, tab_names, f"Expected Tab Break {tab_name} in Repair Order DocType")

		# 1. Verify Tab sequence matches workflow progression
		intake_idx = tab_names.index("tab_intake")
		estimate_idx = tab_names.index("tab_estimate")
		workshop_idx = tab_names.index("tab_workshop")
		billing_idx = tab_names.index("tab_billing")

		self.assertLess(intake_idx, estimate_idx, "Intake tab must precede Estimate tab.")
		self.assertLess(estimate_idx, workshop_idx, "Estimate tab must precede Workshop Execution tab.")
		self.assertLess(workshop_idx, billing_idx, "Workshop Execution tab must precede Billing tab.")

		# 2. Verify status-based progressive disclosure rules on Tab Breaks
		tab_workshop_df = meta.get_field("tab_workshop")
		self.assertTrue(
			tab_workshop_df.depends_on,
			"tab_workshop must have a depends_on expression to hide shop floor execution until approved or in-progress.",
		)
		self.assertIn("approval_status", tab_workshop_df.depends_on)

		tab_billing_df = meta.get_field("tab_billing")
		self.assertTrue(
			tab_billing_df.depends_on,
			"tab_billing must have a depends_on expression to reveal settlement only once work is completed or released.",
		)
		self.assertIn("Work Completed", tab_billing_df.depends_on)

		# 3. Verify section placement inside tabs
		field_names = [df.fieldname for df in meta.fields]
		auth_idx = field_names.index("sec_auth")
		workshop_tab_idx = field_names.index("tab_workshop")
		bay_sec_idx = field_names.index("sec_bay")
		billing_tab_idx = field_names.index("tab_billing")
		payment_sec_idx = field_names.index("sec_payment")

		# sec_auth must be in tab_estimate (before tab_workshop)
		self.assertLess(auth_idx, workshop_tab_idx, "Customer authorization must be inside tab_estimate before tab_workshop.")
		# sec_bay must be inside tab_workshop (before tab_billing)
		self.assertLess(bay_sec_idx, billing_tab_idx, "Workshop Bay execution must be inside tab_workshop before tab_billing.")
		# Legacy HTML-blob workshop task fields must stay removed from Repair Order schema
		self.assertNotIn("sec_workshop_tasks", field_names)
		self.assertNotIn("workshop_tasks_html", field_names)
		# sec_payment must be after tab_billing
		self.assertGreater(payment_sec_idx, billing_tab_idx, "Payment settlement must be inside tab_billing.")

	def test_vehicle_checking_incorporated_into_repair_order(self):
		"""Verify that vehicle checking, intake inspection, and customer linking work directly on Repair Order."""
		# 1. Create a new customer for vehicle linking test
		new_customer = self.create_test_customer(f"{TEST_PREFIX}Intake_Driver")

		# 2. Create an inspection template
		template = frappe.get_doc({
			"doctype": "Inspection Template",
			"template_name": f"{TEST_PREFIX}Intake Checklist",
			"items": [
				{"inspection_description": "Check windshield for chips or cracks"},
				{"inspection_description": "Inspect tire tread depth and pressure"},
			],
		})
		template.insert()
		self.track(template)

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": new_customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 35000,
			"customer_concern": "Vibration during high speed braking",
			"inspection_template": template.name,
			"inspection_items": [
				{"inspection_description": "Check windshield for chips or cracks"},
				{"inspection_description": "Inspect tire tread depth and pressure"},
			],
		})
		ro.insert()
		self.track(ro)

		# 1. Defaults and check-in date
		self.assertIsNotNone(ro.check_in_date)
		self.assertIsNone(ro.checkout_date)
		self.assertEqual(len(ro.inspection_items), 2)
		self.assertEqual(ro.inspection_template, template.name)

		# 2. Customer should be linked to Repair Vehicle via on_update link_vehicle_to_customer
		veh_doc = frappe.get_doc("Repair Vehicle", self.vehicle.name)
		all_customers = [veh_doc.customer] + [row.customer for row in (veh_doc.customers or [])]
		self.assertIn(new_customer.name, all_customers)

		# 3. Test checkout date set upon payment and release
		ro.append("services", {
			"service_title": "Brake Inspection",
			"status": "Approved",
			"labor_hours": 1.0,
			"labor_rate": 100.0,
		})
		ro.status = "Work Completed"
		ro.approval_status = "Approved"
		ro.save()

		rel_res = ro.process_payment_and_release(paid_amount=0, odometer_out=35020)
		self.assertEqual(rel_res.get("status"), "success")
		ro.reload()
		self.assertEqual(ro.status, "Closed / Released")
		self.assertEqual(ro.vehicle_location, "Released to Customer")
		self.assertEqual(ro.vehicle_released, 1)
		self.assertIsNotNone(ro.checkout_date)

	def test_get_filtered_vehicles(self):
		"""Verify get_filtered_vehicles query returns correct fields and filters by customer."""
		results = get_filtered_vehicles(
			doctype="Repair Vehicle",
			txt="",
			searchfield="name",
			start=0,
			page_len=10,
			filters={"customer": self.customer.name},
		)
		self.assertTrue(len(results) >= 1)
		veh_names = [r[0] for r in results]
		self.assertIn(self.vehicle.name, veh_names)

		# Verify search_link integration invoked from Desk form Link field
		link_results = frappe.desk.search.search_link(
			doctype="Repair Vehicle",
			txt="",
			reference_doctype="Repair Order",
			link_fieldname="vehicle",
			query="ism.ism.doctype.repair_order.repair_order.get_filtered_vehicles",
			filters={"customer": self.customer.name},
		)
		self.assertTrue(len(link_results) >= 1)
		link_values = [r["value"] for r in link_results]
		self.assertIn(self.vehicle.name, link_values)

	def test_default_tax_rate_and_hst_sales_invoice(self):
		"""Verify Repair Order stays strictly pre-tax while checkout preview and Sales Invoice auto-fetch ERPNext tax."""
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 60000,
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Transmission Flush",
					"status": "Approved",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
				}
			],
		})
		ro.insert()
		self.track(ro)

		self.assertEqual(flt(ro.net_total), 100.0)
		self.assertEqual(flt(ro.grand_total), 100.0)

		# Dry-run checkout preview computes ERPNext taxes in-memory without writing any Sales Invoice
		si_count_before = frappe.db.count("Sales Invoice")
		preview = ro.get_checkout_preview()
		self.assertEqual(frappe.db.count("Sales Invoice"), si_count_before)
		self.assertEqual(flt(preview["net_total"]), 100.0)
		self.assertEqual(flt(preview["total_taxes_and_charges"]), 13.0)
		self.assertEqual(flt(preview["grand_total"]), 113.0)
		self.assertEqual(flt(preview["remaining_balance"]), 113.0)
		self.assertEqual(len(preview["taxes"]), 1)
		self.assertEqual(flt(preview["taxes"][0]["rate"]), 13.0)

		res = ro.process_payment_and_release(payment_method="Cash", odometer_out=60010)
		self.assertEqual(res.get("status"), "success")
		self.assertEqual(flt(res.get("invoice_net_total")), 100.0)
		self.assertEqual(flt(res.get("invoice_total_taxes")), 13.0)
		self.assertEqual(flt(res.get("invoice_grand_total")), 113.0)

		ro.reload()
		self.assertEqual(flt(ro.net_total), 100.0)
		self.assertEqual(flt(ro.grand_total), 100.0)
		self.assertEqual(flt(ro.paid_amount), 113.0)
		self.assertEqual(flt(ro.outstanding_amount), 0.0)

		si = frappe.get_doc("Sales Invoice", ro.sales_invoice)
		self.assertEqual(flt(si.net_total), 100.0)
		self.assertEqual(flt(si.total_taxes_and_charges), 13.0)
		self.assertEqual(flt(si.grand_total), 113.0)
		self.assertEqual(flt(si.outstanding_amount), 0.0)
		self.assertEqual(len(si.taxes), 1)
		self.assertEqual(flt(si.taxes[0].rate), 13.0)

	def test_flat_rate_service_package_population_and_billing(self):
		"""Verify flat rate / fixed price service package populates correctly with fixed labor amount and bills accurately."""
		part = self.create_test_item(item_code="BATT-12V-AGM", is_stock_item=0, standard_rate=150.0)

		# 1. Create a flat rate service package (e.g. Battery Replacement)
		pkg = frappe.get_doc({
			"doctype": "Service Package",
			"package_name": "12V Battery Replacement Flat Rate",
			"category": "Electrical",
			"is_flat_rate": 1,
			"standard_labor_hours": 0.5,
			"hourly_rate": 0.0,
			"service_rate": 75.0,
			"items": [
				{"item_code": part.name, "qty": 1, "rate": 150.0}
			],
		})
		pkg.insert()
		self.track(pkg)

		# 2. Verify get_service_package_details returns flat rate flag and fixed service_rate
		details = get_service_package_details(pkg.name)
		self.assertEqual(details["is_flat_rate"], 1)
		self.assertEqual(flt(details["service_rate"]), 75.0)
		self.assertEqual(flt(details["standard_labor_hours"]), 0.5)
		self.assertEqual(flt(details["parts_total"]), 150.0)

		# 3. Add to Repair Order
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 54000,
		})
		ro.insert()
		self.track(ro)

		ro.add_service_package(pkg.name)
		ro.reload()

		self.assertEqual(len(ro.services), 1)
		srv = ro.services[0]
		self.assertEqual(srv.service_title, "12V Battery Replacement Flat Rate")
		self.assertEqual(srv.is_flat_rate, 1)
		self.assertEqual(flt(srv.labor_hours), 0.5)
		self.assertEqual(flt(srv.labor_amount), 75.0)
		self.assertEqual(flt(srv.parts_total), 150.0)
		self.assertEqual(flt(srv.total_amount), 225.0)
		self.assertEqual(flt(ro.net_total), 225.0)

		# 4. Save Repair Order again to verify validate() does not overwrite labor_amount
		ro.save()
		ro.reload()
		srv_after_save = ro.services[0]
		self.assertEqual(srv_after_save.is_flat_rate, 1)
		self.assertEqual(flt(srv_after_save.labor_amount), 75.0)
		self.assertEqual(flt(srv_after_save.total_amount), 225.0)

		# 5. Authorize, complete work, and process payment
		ro.approval_status = "Approved"
		ro.status = "Work Completed"
		ro.vehicle_location = "Completed / Parked in Lot"
		ro.save()

		res = ro.process_payment_and_release(payment_method="Cash", odometer_out=54010)
		self.assertEqual(res.get("status"), "success")

		si = frappe.get_doc("Sales Invoice", ro.sales_invoice)
		labor_lines = [it for it in si.items if "Labor:" in it.item_name]
		self.assertEqual(len(labor_lines), 1)
		self.assertEqual(flt(labor_lines[0].rate), 75.0)
		self.assertEqual(flt(labor_lines[0].amount), 75.0)
		self.assertEqual(flt(si.net_total), 225.0)

	def test_quick_create_vehicle_autofills_customer_link(self):
		"""Verify that Repair Vehicle DocType supports quick entry for customer,
		and saving a vehicle with customer populated automatically syncs to child table
		and associates cleanly with Repair Order."""
		veh_meta = frappe.get_meta("Repair Vehicle")
		self.assertEqual(veh_meta.quick_entry, 1)

		cust_df = veh_meta.get_field("customer")
		self.assertIsNotNone(cust_df)
		self.assertEqual(cust_df.allow_in_quick_entry, 1)

		vin_df = veh_meta.get_field("vin")
		self.assertIsNotNone(vin_df)
		self.assertEqual(vin_df.allow_in_quick_entry, 1)

		# Create new vehicle with customer populated (as submitted by quick creation modal)
		new_veh = frappe.get_doc({
			"doctype": "Repair Vehicle",
			"customer": self.customer.name,
			"vin": "5YJSA1E28CF000099",
			"color": "Deep Blue",
			"license_plate": "RO-QUICK-1",
		})
		new_veh.insert()
		self.track(new_veh)

		# Verify primary customer is set and synced to child table
		self.assertEqual(new_veh.customer, self.customer.name)
		self.assertGreaterEqual(len(new_veh.customers), 1)
		self.assertEqual(new_veh.customers[0].customer, self.customer.name)
		self.assertEqual(new_veh.customers[0].is_primary, 1)

		# Verify that new vehicle can be assigned to Repair Order
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": new_veh.name,
			"odometer_in": 15000,
		})
		ro.insert()
		self.track(ro)
		self.assertEqual(ro.customer, self.customer.name)
		self.assertEqual(ro.vehicle, new_veh.name)

	def test_approval_logging_and_locked_authorizations_with_estimating_guards(self):
		"""Verify approval history logging, locked prior authorizations, and estimating guards."""
		from ism.api.approval import get_public_quote_approval

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 30000,
			"services": [
				{
					"service_title": "Brake Service",
					"status": "Pending Approval",
					"labor_hours": 1.0,
					"labor_rate": 120.0,
					"labor_amount": 120.0,
					"total_amount": 120.0,
				},
				{
					"service_title": "Cabin Air Filter",
					"status": "Pending Approval",
					"labor_hours": 0.5,
					"labor_rate": 120.0,
					"labor_amount": 60.0,
					"total_amount": 60.0,
				},
			],
		})
		ro.insert()
		self.track(ro)

		# 1. Round 1: Customer approves Brake Service and declines Cabin Air Filter
		ro.authorize_jobs(
			approvals={"1": "Approved", "2": "Declined"},
			channel="Remote Web Link",
			signer_name="Jane Doe",
			signature_image="data:image/png;base64,fake_sig_1",
		)
		ro.reload()
		self.assertEqual(ro.services[0].status, "Approved")
		self.assertEqual(ro.services[1].status, "Declined")
		self.assertEqual(len(ro.approval_logs), 1)
		self.assertEqual(ro.approval_logs[0].signer_name, "Jane Doe")
		self.assertEqual(ro.approval_logs[0].authorized_amount, 120.0)
		self.assertIn("Brake Service", ro.approval_logs[0].approved_services)
		self.assertIn("Cabin Air Filter", ro.approval_logs[0].declined_services)

		# 2. Verify prior authorizations cannot be changed or declined
		ro.authorize_jobs(
			approvals={"1": "Declined", "2": "Approved"},
			channel="Remote Web Link",
			signer_name="Malicious Overwrite",
		)
		ro.reload()
		self.assertEqual(ro.services[0].status, "Approved", "Previously approved service must remain Approved")
		self.assertEqual(ro.services[1].status, "Declined", "Previously declined service must remain Declined")

		# 3. Add supplement: starts in Estimating
		ro.add_supplement(
			service_title="Wiper Blades Replacement",
			category="Maintenance",
			labor_hours=0.25,
			labor_rate=120.0,
		)
		ro.reload()
		self.assertEqual(len(ro.services), 3)
		self.assertEqual(ro.services[2].status, "Estimating")

		# 4. Verify Repair Order CANNOT be closed/released while a service is still in Estimating
		with self.assertRaises(frappe.ValidationError):
			ro.process_payment_and_release(paid_amount=120.0, odometer_out=30010)

		# 5. Round 2: Authorize supplement
		ro.authorize_jobs(
			approvals={"3": "Approved"},
			channel="Remote Web Link",
			signer_name="Jane Doe Round 2",
			signature_image="data:image/png;base64,fake_sig_2",
		)
		ro.reload()
		self.assertEqual(ro.services[2].status, "Approved")
		self.assertEqual(len(ro.approval_logs), 2)
		self.assertEqual(ro.approval_logs[1].signer_name, "Jane Doe Round 2")
		self.assertEqual(ro.approval_logs[1].authorized_amount, 30.0)
		self.assertIn("Wiper Blades", ro.approval_logs[1].approved_services)

		# 6. Verify get_public_quote_approval locks prior decisions and includes logs
		from ism.api.approval import get_or_create_approval_token
		token, _ = get_or_create_approval_token(ro.name)
		portal_data = get_public_quote_approval(token)
		self.assertTrue(portal_data["valid"])
		self.assertEqual(len(portal_data["approval_logs"]), 2)
		for job in portal_data["services"]:
			self.assertTrue(job["is_locked"], f"Job {job['job_title']} should be marked locked")

		# 7. Pick up into bay, complete approved services, park, and release
		ro.reload()
		ro.pick_up_vehicle()
		ro.reload()
		ro.services[0].is_completed = 1
		ro.services[2].is_completed = 1
		ro.save(ignore_permissions=True)
		ro.park_vehicle(odometer_out=30020)
		ro.reload()
		rel_res = ro.process_payment_and_release(odometer_out=30020)
		self.assertEqual(rel_res.get("status"), "success")
		self.assertEqual(ro.status, "Closed / Released")

	def test_location_dependent_completion_and_tab_targeting(self):
		"""Verify that checking all jobs complete keeps order in progress while vehicle is in bay,
		and only marks Work Completed after technician parks vehicle back in customer lot."""
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 45000,
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Tire Mount and Balance",
					"status": "Approved",
					"labor_hours": 1.5,
					"labor_rate": 120.0,
					"labor_amount": 180.0,
					"total_amount": 180.0,
				}
			],
		})
		ro.insert()
		self.track(ro)

		# 1. Pick up vehicle into bay
		ro.pick_up_vehicle()
		ro.reload()
		self.assertEqual(ro.vehicle_location, "In Bay / Being Serviced")
		self.assertEqual(ro.status, "Authorized - In Progress")

		# 2. Complete all services in bay
		ro.toggle_service_completion(ro.services[0].name, 1)
		ro.reload()
		self.assertEqual(ro.services[0].is_completed, 1)
		self.assertEqual(ro.progress_percent, 100.0)

		# Crucial check: Order MUST NOT be marked Work Completed while vehicle is still in bay!
		self.assertEqual(ro.vehicle_location, "In Bay / Being Serviced")
		self.assertEqual(ro.status, "Authorized - In Progress")

		# 3. Technician parks vehicle back in lot
		ro.park_vehicle()
		ro.reload()
		self.assertEqual(ro.vehicle_location, "Completed / Parked in Lot")
		self.assertEqual(ro.status, "Work Completed")
		self.assertIsNotNone(ro.parked_at)

	def test_repair_order_custom_listview_states_and_indicators(self):
		"""Verify DocType states and listview settings are configured to prevent vanilla Frappe Draft/Submitted fallback."""
		meta = frappe.get_meta("Repair Order")
		state_map = {s.title: s.color for s in meta.states}

		expected_states = {
			"Draft Estimate": "Orange",
			"Pending Authorization": "Yellow",
			"Authorized - In Progress": "Blue",
			"Waiting on Parts": "Orange",
			"Work Completed": "Purple",
			"Billed / Paid": "Green",
			"Closed / Released": "Gray",
			"Cancelled": "Red",
		}

		for title, color in expected_states.items():
			self.assertIn(title, state_map, f"State '{title}' should be configured in DocType metadata")
			self.assertEqual(state_map[title], color)

		# Verify repair_order_list.js exists and configures has_indicator_for_draft/cancelled
		import os
		list_js_path = os.path.join(
			frappe.get_app_path("ism"),
			"ism",
			"doctype",
			"repair_order",
			"repair_order_list.js",
		)
		self.assertTrue(os.path.exists(list_js_path), "repair_order_list.js must exist")
		with open(list_js_path, "r", encoding="utf-8") as f:
			content = f.read()
		self.assertIn("has_indicator_for_draft: true", content)
		self.assertIn("has_indicator_for_cancelled: true", content)
		self.assertIn("get_indicator", content)

	def test_symmetrical_package_and_opposite_side(self):
		part_both = self.create_test_item(item_code="BOLT-BOTH-1", is_stock_item=0, standard_rate=10)
		part_lh = self.create_test_item(item_code="DOOR-LH-1", is_stock_item=0, standard_rate=50)
		part_rh = self.create_test_item(item_code="DOOR-RH-1", is_stock_item=0, standard_rate=50)

		pkg_name = f"{TEST_PREFIX}Door - Front - LH (Remove and Replace)"
		if frappe.db.exists("Service Package", pkg_name):
			frappe.delete_doc("Service Package", pkg_name, force=True, ignore_permissions=True)

		pkg = frappe.get_doc({
			"doctype": "Service Package",
			"package_name": pkg_name,
			"correction_code": "10106002",
			"rh_correction_code": "10106102",
			"is_symmetrical": 1,
			"standard_labor_hours": 1.2,
			"hourly_rate": 100.0,
			"items": [
				{"item_code": part_both.name, "qty": 2, "rate": 10, "side": "Both", "slot_number": 1},
				{"item_code": part_lh.name, "qty": 1, "rate": 50, "side": "LH", "slot_number": 2},
				{"item_code": part_rh.name, "qty": 1, "rate": 50, "side": "RH", "slot_number": 2},
			],
		})
		pkg.insert()
		self.track(pkg)

		# 1. Test get_service_package_details filtering
		details_lh = get_service_package_details(pkg.name, side="LH")
		self.assertEqual(details_lh["service_position"], "LH")
		self.assertEqual(details_lh["correction_code"], "10106002")
		self.assertEqual(len(details_lh["parts"]), 2)
		self.assertEqual(details_lh["parts_total"], 70.0)

		details_rh = get_service_package_details(pkg.name, side="RH")
		self.assertEqual(details_rh["service_position"], "RH")
		self.assertEqual(details_rh["correction_code"], "10106102")
		self.assertIn("RH", details_rh["package_name"])
		self.assertEqual(len(details_rh["parts"]), 2)
		self.assertEqual(details_rh["parts_total"], 70.0)

		# 2. Add with side="both" to Repair Order
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 54000,
		})
		ro.insert()
		self.track(ro)

		ro.add_service_package(pkg.name, side="both")
		ro.reload()

		self.assertEqual(len(ro.services), 2)
		s_lh = ro.services[0]
		s_rh = ro.services[1]

		self.assertEqual(s_lh.service_position, "LH")
		self.assertEqual(s_lh.correction_code, "10106002")
		self.assertEqual(flt(s_lh.parts_total), 70.0)

		self.assertEqual(s_rh.service_position, "RH")
		self.assertEqual(s_rh.correction_code, "10106102")
		self.assertIn("RH", s_rh.service_title)
		self.assertEqual(flt(s_rh.parts_total), 70.0)

		# 3. Add single side and duplicate opposite side
		ro2 = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 54000,
		})
		ro2.insert()
		self.track(ro2)

		ro2.add_service_package(pkg.name, side="lh")
		ro2.reload()
		self.assertEqual(len(ro2.services), 1)

		ro2.duplicate_service_for_opposite_side(ro2.services[0].name)
		ro2.reload()
		self.assertEqual(len(ro2.services), 2)
		self.assertEqual(ro2.services[1].service_position, "RH")
		self.assertEqual(ro2.services[1].correction_code, "10106102")
		self.assertIn("RH", ro2.services[1].service_title)
		self.assertEqual(flt(ro2.services[1].parts_total), 70.0)

		# Duplicate attempt should raise error
		with self.assertRaises(frappe.ValidationError):
			ro2.duplicate_service_for_opposite_side(ro2.services[0].name)

	def test_validate_does_not_mutate_catalog_service_package(self):
		"""Saving a Repair Order with custom extra parts must not mutate the linked Service Package catalog."""
		base_part = self.create_test_item("CAT-BASE-1", is_stock_item=0, standard_rate=30)
		extra_part = self.create_test_item("RO-ONLY-1", is_stock_item=0, standard_rate=45)

		pkg = frappe.get_doc({
			"doctype": "Service Package",
			"package_name": f"{TEST_PREFIX}Catalog Immutable Pkg",
			"standard_labor_hours": 1.0,
			"hourly_rate": 100.0,
			"items": [{"item_code": base_part.name, "qty": 1, "rate": 30, "slot_number": 1}],
		}).insert()
		self.track(pkg)

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 41000,
			"services": [
				{
					"service_package": pkg.name,
					"service_title": pkg.package_name,
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"parts": json.dumps([
						{"item_code": base_part.name, "qty": 1, "rate": 30},
						{"item_code": extra_part.name, "qty": 1, "rate": 45},
					]),
				}
			],
		}).insert()
		self.track(ro)

		pkg.reload()
		self.assertEqual([it.item_code for it in pkg.items], [base_part.name])

	def test_add_supplement_uses_default_labor_rate_when_omitted(self):
		"""Verify add_supplement resolves server default labor rate instead of a hardcoded rate."""
		from ism.ism.doctype.repair_order.repair_order import _get_default_labor_rate

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 42000,
			"approval_status": "Approved",
			"services": [{"service_title": "Base Check", "status": "Approved", "labor_hours": 1.0, "labor_rate": 100.0}],
		}).insert()
		self.track(ro)

		ro.add_supplement(service_title="Extra Finding", labor_hours=1.5)
		ro.reload()
		self.assertEqual(flt(ro.services[1].labor_rate), flt(_get_default_labor_rate()))

	def test_print_formats_render_repair_vehicle_and_services_cleanly(self):
		"""Verify Automotive Repair Invoice and Technician Bay Job Card render services, parts JSON, and vehicle fields."""
		frappe.db.set_value("Repair Vehicle", self.vehicle.name, {
			"model_year": 2024,
			"manufacturer": "Tesla",
			"model": "Model Y",
		})
		part = self.create_test_item("PRT-FMT-1", is_stock_item=0, standard_rate=95)
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 51000,
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Control Arm Replacement",
					"status": "Approved",
					"labor_hours": 1.5,
					"labor_rate": 120.0,
					"parts": json.dumps([
						{
							"item_code": part.name,
							"item_name": "Upper Control Arm",
							"part_source": "OEM",
							"part_condition": "New",
							"qty": 1,
							"rate": 95.0,
						}
					]),
				}
			],
		}).insert()
		self.track(ro)

		invoice_html = frappe.get_print("Repair Order", ro.name, print_format="Automotive Repair Invoice")
		self.assertIn("2024", invoice_html)
		self.assertIn("Tesla", invoice_html)
		self.assertIn("Model Y", invoice_html)
		self.assertIn("Control Arm Replacement", invoice_html)
		self.assertIn("Upper Control Arm", invoice_html)

		job_card_html = frappe.get_print("Repair Order", ro.name, print_format="Technician Bay Job Card")
		self.assertIn("2024", job_card_html)
		self.assertIn("Control Arm Replacement", job_card_html)
		self.assertIn("Upper Control Arm", job_card_html)
		self.assertIn(part.name, job_card_html)

	def test_zero_dollar_package_part_rate_preserved(self):
		"""Verify explicit $0.00 part rates on Service Package Items are not overwritten by Item standard_rate."""
		free_part = self.create_test_item(item_code="ZERO-RATE-PRT-1", is_stock_item=0, standard_rate=45.0)
		pkg = frappe.get_doc({
			"doctype": "Service Package",
			"package_name": f"{TEST_PREFIX}Zero Rate Part Pkg",
			"category": "Maintenance",
			"standard_labor_hours": 1.0,
			"hourly_rate": 100.0,
			"items": [
				{"item_code": free_part.name, "qty": 2, "rate": 0.0, "slot_number": 1},
			],
		}).insert()
		self.track(pkg)

		details = get_service_package_details(pkg.name)
		self.assertEqual(len(details["parts"]), 1)
		self.assertEqual(flt(details["parts"][0]["rate"]), 0.0)
		self.assertEqual(flt(details["parts"][0]["amount"]), 0.0)
		self.assertEqual(flt(details["parts_total"]), 0.0)

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 48000,
		}).insert()
		self.track(ro)

		ro.add_service_package(pkg.name)
		ro.reload()
		self.assertEqual(len(ro.services), 1)
		saved_parts = json.loads(ro.services[0].parts)
		self.assertEqual(len(saved_parts), 1)
		self.assertEqual(flt(saved_parts[0]["rate"]), 0.0)
		self.assertEqual(flt(saved_parts[0]["amount"]), 0.0)
		self.assertEqual(flt(ro.services[0].parts_total), 0.0)
		self.assertEqual(flt(ro.services[0].total_amount), 100.0)

	def test_process_payment_and_release_guards_and_zero_tax(self):
		"""Verify payment/release validates odometer_out, paid_amount, duplicate release, and applies zero tax when ERPNext has no tax configured."""
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 55000,
			"approval_status": "Approved",
			"status": "Work Completed",
			"services": [
				{
					"service_title": "Tax Exempt Service",
					"status": "Approved",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
				}
			],
		}).insert()
		self.track(ro)

		self.assertEqual(flt(ro.net_total), 100.0)
		self.assertEqual(flt(ro.grand_total), 100.0)

		savepoint = "test_zero_erpnext_sales_tax"
		frappe.db.savepoint(savepoint)
		try:
			tbl = frappe.qb.DocType("Sales Taxes and Charges Template")
			frappe.qb.update(tbl).set(tbl.disabled, 1).set(tbl.is_default, 0).where(
				tbl.company == ro.company
			).run()
			frappe.db.delete("Tax Rule", {"company": ro.company, "tax_type": "Sales"})

			preview = ro.get_checkout_preview()
			self.assertEqual(flt(preview["net_total"]), 100.0)
			self.assertEqual(flt(preview["total_taxes_and_charges"]), 0.0)
			self.assertEqual(flt(preview["grand_total"]), 100.0)
			self.assertEqual(preview["taxes"], [])

			for bad_odo in ("not-a-number", True, -5):
				with self.assertRaises(frappe.ValidationError):
					ro.process_payment_and_release(payment_method="Cash", odometer_out=bad_odo)

			with self.assertRaises(frappe.ValidationError):
				ro.process_payment_and_release(payment_method="Cash", paid_amount=-10, odometer_out=55010)

			with self.assertRaises(frappe.ValidationError):
				ro.process_payment_and_release(payment_method="Cash", paid_amount=150, odometer_out=55010)

			res = ro.process_payment_and_release(payment_method="Cash", paid_amount=100.0, odometer_out=55010)
			self.assertEqual(res.get("status"), "success")

			ro.reload()
			si = frappe.get_doc("Sales Invoice", ro.sales_invoice)
			self.assertEqual(flt(si.net_total), 100.0)
			self.assertEqual(flt(si.total_taxes_and_charges), 0.0)
			self.assertEqual(flt(si.grand_total), 100.0)
			self.assertEqual(len(si.taxes), 0)

			with self.assertRaises(frappe.ValidationError):
				ro.process_payment_and_release(payment_method="Cash", paid_amount=100.0, odometer_out=55020)
		finally:
			frappe.db.rollback(save_point=savepoint)

	def test_filtered_vehicles_and_search_respect_user_permissions(self):
		"""Verify get_filtered_vehicles and build_vehicle_search_results enforce Customer User Permissions."""
		from ism.ism.doctype.repair_vehicle.repair_vehicle import build_vehicle_search_results

		allowed_cust = self.create_test_customer(customer_name=f"{TEST_PREFIX}100% EV Allowed")
		blocked_cust = self.create_test_customer(customer_name=f"{TEST_PREFIX}Blocked Fleet")
		allowed_veh = self.create_test_vehicle(license_plate="PERM-OK-1", customer=allowed_cust.name)
		blocked_veh = self.create_test_vehicle(license_plate="PERM-NO-1", customer=blocked_cust.name)

		test_user = "test_vehicle_perm_scope@example.com"
		if not frappe.db.exists("User", test_user):
			user_doc = frappe.new_doc("User")
			user_doc.email = test_user
			user_doc.first_name = "Restricted"
			user_doc.last_name = "Advisor"
			user_doc.append("roles", {"role": "Sales User"})
			user_doc.flags.ignore_password_policy = True
			user_doc.insert(ignore_permissions=True)
			self.track(user_doc)

		user_perm = frappe.get_doc({
			"doctype": "User Permission",
			"user": test_user,
			"allow": "Customer",
			"for_value": allowed_cust.name,
			"apply_to_all_doctypes": 1,
		}).insert(ignore_permissions=True)

		orig_user = frappe.session.user
		try:
			frappe.set_user(test_user)
			filtered = get_filtered_vehicles(
				doctype="Repair Vehicle",
				txt="",
				searchfield="name",
				start=0,
				page_len=50,
				filters=None,
			)
			filtered_names = [row[0] for row in filtered]
			self.assertIn(allowed_veh.name, filtered_names)
			self.assertNotIn(blocked_veh.name, filtered_names)

			searched = build_vehicle_search_results(query="", limit=50)
			searched_names = [row["name"] for row in searched]
			self.assertIn(allowed_veh.name, searched_names)
			self.assertNotIn(blocked_veh.name, searched_names)
		finally:
			frappe.set_user(orig_user)
			if frappe.db.exists("User Permission", user_perm.name):
				frappe.delete_doc("User Permission", user_perm.name, force=True, ignore_permissions=True)

	def test_ro_intake_and_checkin_reject_legacy_vehicle_missing_color_or_plate(self):
		"""New RO intake and Checked In status reject a legacy Repair Vehicle missing color or license_plate."""
		veh = self.create_test_vehicle(
			customer=self.customer.name,
			color="Pearl White",
			license_plate="LEG 101",
		)

		# Simulate legacy vehicle missing color
		frappe.db.set_value("Repair Vehicle", veh.name, "color", "", update_modified=False)
		with self.assertRaises(frappe.MandatoryError):
			frappe.get_doc({
				"doctype": "Repair Order",
				"customer": self.customer.name,
				"vehicle": veh.name,
				"odometer_in": 12000,
			}).insert(ignore_permissions=True)

		# Restore color, clear license_plate
		frappe.db.set_value(
			"Repair Vehicle",
			veh.name,
			{"color": "Pearl White", "license_plate": ""},
			update_modified=False,
		)
		with self.assertRaises(frappe.MandatoryError):
			frappe.get_doc({
				"doctype": "Repair Order",
				"customer": self.customer.name,
				"vehicle": veh.name,
				"odometer_in": 12000,
			}).insert(ignore_permissions=True)

		# Restore both -> RO creation succeeds
		frappe.db.set_value("Repair Vehicle", veh.name, "license_plate", "LEG 101", update_modified=False)
		ro = self.create_test_repair_order(customer=self.customer.name, vehicle=veh.name, odometer_in=12000)
		self.assertIn("Pearl White", ro.vehicle_display)
		self.assertIn("(LEG 101)", ro.vehicle_display)

		# Clear color on vehicle and try to save RO in Checked In status -> rejected
		frappe.db.set_value("Repair Vehicle", veh.name, "color", "", update_modified=False)
		ro.status = "Checked In"
		with self.assertRaises(frappe.MandatoryError):
			ro.save(ignore_permissions=True)

	def test_ro_vehicle_display_and_ready_for_pickup_sms(self):
		"""Verify RO vehicle_display and Ready For Pickup SMS use year, color, model, and plate."""
		from types import SimpleNamespace
		from unittest.mock import patch

		from ism.ism.doctype.repair_order.fulfillment import _maybe_send_ready_for_pickup_sms
		from ism.ism.doctype.repair_vehicle.vin_decoder import compute_vin_check_digit

		cust = self.create_test_customer(mobile_no="+14165550199")
		template = "7SAYGDEE0PF556677"  # 2023 Model Y
		vin = f"{template[:8]}{compute_vin_check_digit(template)}{template[9:]}"
		veh = self.create_test_vehicle(
			vin=vin,
			customer=cust.name,
			color="Midnight Silver",
			license_plate="pku 777",
		)
		ro = self.create_test_repair_order(customer=cust.name, vehicle=veh.name, odometer_in=25000)
		expected_display = "2023 Midnight Silver Model Y (PKU 777)"
		self.assertEqual(ro.vehicle_display, expected_display)

		orig_get_single = frappe.get_single

		def _fake_get_single(doctype):
			if doctype == "ISM Settings":
				return SimpleNamespace(enable_ready_for_pickup_sms=1)
			return orig_get_single(doctype)

		with (
			patch("ism.ism.doctype.repair_order.fulfillment.frappe.get_single", side_effect=_fake_get_single),
			patch("ism.ism.doctype.repair_order.fulfillment.dispatch_sms", return_value={"success": True}) as mock_sms,
		):
			_maybe_send_ready_for_pickup_sms(ro)
			mock_sms.assert_called_once()
			_phone_arg, sms_body = mock_sms.call_args.args
			self.assertIn("2023", sms_body)
			self.assertIn("Midnight Silver", sms_body)
			self.assertIn("Model Y", sms_body)
			self.assertIn("PKU 777", sms_body)

	def test_applicable_generation_propagates_across_repair_order_service_flows(self):
		"""Verify applicable_generation propagates on add/expand, opposite-side duplication, and scoped save-as-package."""
		pkg = frappe.get_doc({
			"doctype": "Service Package",
			"package_name": f"{TEST_PREFIX}Front Control Arm LH GenTest",
			"applicable_model": "Model 3",
			"applicable_generation": "Model 3 Jan 2024",
			"is_symmetrical": 1,
			"standard_labor_hours": 1.4,
			"hourly_rate": 150.0,
		}).insert(ignore_permissions=True)
		self.track(pkg)

		veh = self.create_test_vehicle(
			vin="5YJ3E1EA1RF777888",
			customer=self.customer.name,
			model="Model 3",
			model_year="2024",
			manufactured_month="02/24",
		)
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": veh.name,
			"odometer_in": 12000,
			"services": [{"service_package": pkg.name}],
		}).insert(ignore_permissions=True)
		self.track(ro)

		self.assertEqual(ro.services[0].applicable_model, "Model 3")
		self.assertEqual(ro.services[0].applicable_generation, "Model 3 Jan 2024")

		details = get_service_package_details(pkg.name)
		self.assertEqual(details["applicable_generation"], "Model 3 Jan 2024")

		opp = ro.duplicate_service_for_opposite_side(ro.services[0].name)
		self.assertEqual(opp["status"], "success")
		ro.reload()
		self.assertEqual(len(ro.services), 2)
		self.assertEqual(ro.services[1].applicable_generation, "Model 3 Jan 2024")

		# Save a one-off service with colliding title on a different vehicle generation -> distinct package created
		ro.append("services", {
			"service_title": pkg.package_name,
			"applicable_model": "Model Y",
			"applicable_generation": "Model Y Feb 2025",
			"labor_hours": 1.6,
			"labor_rate": 150.0,
		})
		ro.save(ignore_permissions=True)
		saved = ro.save_service_as_package(service_row_id=ro.services[2].name, package_name=pkg.package_name)
		self.track("Service Package", saved["package_name"])
		self.assertNotEqual(saved["package_name"], pkg.name)
		saved_pkg = frappe.get_doc("Service Package", saved["package_name"])
		self.assertEqual(saved_pkg.applicable_generation, "Model Y Feb 2025")

	def test_service_completion_bay_guard_on_direct_save(self):
		"""Direct ORM/Desk saves cannot mutate is_completed unless vehicle is in bay, while post-completion saves succeed."""
		# 1. Inserting a new RO already marked is_completed=1 while in customer lot must throw ValidationError
		ro_bad_insert = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 21000,
			"approval_status": "Approved",
			"status": "Authorized - In Progress",
			"services": [
				{
					"service_title": "Tire Rotation",
					"status": "Approved",
					"is_completed": 1,
					"labor_hours": 0.5,
					"labor_rate": 120.0,
				}
			],
		})
		with self.assertRaises(frappe.ValidationError):
			ro_bad_insert.insert(ignore_permissions=True)

		# 2. Normal RO in customer lot: direct ro.save() flipping 0 -> 1 must throw ValidationError
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 21000,
			"approval_status": "Approved",
			"status": "Authorized - In Progress",
			"services": [
				{
					"service_title": "Tire Rotation",
					"status": "Approved",
					"labor_hours": 0.5,
					"labor_rate": 120.0,
				}
			],
		}).insert(ignore_permissions=True)
		self.track(ro)

		ro.services[0].is_completed = 1
		with self.assertRaises(frappe.ValidationError):
			ro.save(ignore_permissions=True)
		ro.reload()
		self.assertEqual(int(ro.services[0].is_completed), 0)

		# 3. Pick up into bay, complete via direct save, park -> unrelated saves stay valid while 1 -> 0 is blocked
		ro.pick_up_vehicle()
		ro.reload()
		ro.services[0].is_completed = 1
		ro.save(ignore_permissions=True)

		ro.park_vehicle(odometer_out=21005)
		ro.reload()
		self.assertEqual(ro.vehicle_location, "Completed / Parked in Lot")

		# Unrelated save with already-completed row must still pass
		ro.verbal_notes = "Parked and ready for advisor checkout"
		ro.save(ignore_permissions=True)

		# Flipping 1 -> 0 while parked in lot must throw ValidationError
		ro.services[0].is_completed = 0
		with self.assertRaises(frappe.ValidationError):
			ro.save(ignore_permissions=True)

	def test_customer_tax_rule_applied_by_vanilla_erpnext_on_sales_invoice(self):
		"""Verify ERPNext customer-specific Tax Rules apply automatically on checkout preview and Sales Invoice."""
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 61000,
			"approval_status": "Approved",
			"status": "Work Completed",
			"services": [
				{
					"service_title": "Out-of-Province Brake Inspection",
					"status": "Approved",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
				}
			],
		}).insert()
		self.track(ro)

		self.assertEqual(flt(ro.net_total), 100.0)
		self.assertEqual(flt(ro.grand_total), 100.0)

		tax_account = (
			frappe.db.get_value("Account", {"company": ro.company, "account_type": "Tax", "is_group": 0}, "name")
			or frappe.db.get_value("Account", {"company": ro.company, "root_type": "Liability", "is_group": 0}, "name")
		)
		self.assertTrue(tax_account)

		savepoint = "test_customer_5pct_tax_rule"
		frappe.db.savepoint(savepoint)
		try:
			gst_tmpl = frappe.get_doc({
				"doctype": "Sales Taxes and Charges Template",
				"title": f"{TEST_PREFIX}5% GST",
				"company": ro.company,
				"is_default": 0,
				"disabled": 0,
				"taxes": [
					{
						"charge_type": "On Net Total",
						"account_head": tax_account,
						"rate": 5.0,
						"description": "GST @ 5%",
					}
				],
			}).insert(ignore_permissions=True)

			frappe.get_doc({
				"doctype": "Tax Rule",
				"tax_type": "Sales",
				"company": ro.company,
				"customer": self.customer.name,
				"sales_tax_template": gst_tmpl.name,
				"priority": 100,
				"from_date": "2020-01-01",
				"use_for_shopping_cart": 0,
			}).insert(ignore_permissions=True)

			preview = ro.get_checkout_preview()
			self.assertEqual(flt(preview["net_total"]), 100.0)
			self.assertEqual(flt(preview["total_taxes_and_charges"]), 5.0)
			self.assertEqual(flt(preview["grand_total"]), 105.0)
			self.assertEqual(len(preview["taxes"]), 1)
			self.assertEqual(flt(preview["taxes"][0]["rate"]), 5.0)

			res = ro.process_payment_and_release(payment_method="Cash", paid_amount=105.0, odometer_out=61010)
			self.assertEqual(res.get("status"), "success")

			ro.reload()
			self.assertEqual(flt(ro.grand_total), 100.0)
			self.assertEqual(flt(ro.paid_amount), 105.0)
			self.assertEqual(flt(ro.outstanding_amount), 0.0)

			si = frappe.get_doc("Sales Invoice", ro.sales_invoice)
			self.assertEqual(flt(si.net_total), 100.0)
			self.assertEqual(flt(si.total_taxes_and_charges), 5.0)
			self.assertEqual(flt(si.grand_total), 105.0)
			self.assertEqual(flt(si.outstanding_amount), 0.0)
			self.assertEqual(len(si.taxes), 1)
			self.assertEqual(flt(si.taxes[0].rate), 5.0)
		finally:
			frappe.db.rollback(save_point=savepoint)


	def test_repair_order_and_time_log_lookup_indexes(self):
		"""Verify CH-623 lookup indexes on Repair Order.sales_invoice and Repair Order Time Log."""
		from ism.ism.doctype.repair_order_time_log.repair_order_time_log import (
			TIME_LOG_TECH_WINDOW_INDEX_NAME,
			on_doctype_update as ensure_time_log_indexes,
		)

		ro_meta = frappe.get_meta("Repair Order")
		si_field = ro_meta.get_field("sales_invoice")
		self.assertIsNotNone(si_field)
		self.assertEqual(cint(si_field.search_index), 1)

		ro_idx_rows = frappe.db.sql(
			"SHOW INDEX FROM `tabRepair Order` WHERE Column_name = %s AND Seq_in_index = 1",
			("sales_invoice",),
		)
		self.assertTrue(ro_idx_rows, "Expected database index on `tabRepair Order`.`sales_invoice`")

		tl_idx_rows = frappe.db.sql(
			"SHOW INDEX FROM `tabRepair Order Time Log` WHERE Key_name = %s",
			(TIME_LOG_TECH_WINDOW_INDEX_NAME,),
			as_dict=True,
		)
		ordered_cols = [
			row["Column_name"]
			for row in sorted(tl_idx_rows, key=lambda r: cint(r.get("Seq_in_index")))
		]
		self.assertEqual(
			ordered_cols,
			["technician", "to_time", "from_time"],
			f"Expected composite index {TIME_LOG_TECH_WINDOW_INDEX_NAME} on (technician, to_time, from_time)",
		)

		# Calling on_doctype_update again must be an idempotent no-op.
		ensure_time_log_indexes()

	def test_check_parts_stock_skips_customer_supplied_and_uses_per_part_warehouse(self):
		"""CH-619: Customer Supplied parts are never stock deficits and stock is checked per part warehouse."""
		from ism.api.parts import _resolve_default_warehouse as get_default_warehouse

		company = frappe.defaults.get_defaults().get("company") or frappe.db.get_value("Company", {}, "name")
		default_wh = get_default_warehouse(company)
		parent_wh = frappe.db.get_value("Warehouse", {"company": company, "is_group": 1}, "name")
		self.assertTrue(parent_wh)

		sec_wh = frappe.get_doc({
			"doctype": "Warehouse",
			"warehouse_name": f"{TEST_PREFIX}SecWH",
			"company": company,
			"parent_warehouse": parent_wh,
			"is_group": 0,
		}).insert(ignore_permissions=True)
		self.track(sec_wh)
		self.assertNotEqual(sec_wh.name, default_wh)

		stock_item = self.create_test_item(item_code=f"{TEST_PREFIX}WH_PART_1", is_stock_item=1, standard_rate=55.0)
		cust_item = self.create_test_item(item_code=f"{TEST_PREFIX}CUST_SUPP_STOCK_1", is_stock_item=1, standard_rate=0.0)
		if frappe.get_meta("Item").has_field("part_source"):
			frappe.db.set_value("Item", cust_item.name, "part_source", "Customer Supplied")
			frappe.clear_document_cache("Item", cust_item.name)

		# Receive qty=2 ONLY into secondary warehouse (default warehouse has 0).
		se = frappe.get_doc({
			"doctype": "Stock Entry",
			"stock_entry_type": "Material Receipt",
			"company": company,
			"items": [{"item_code": stock_item.name, "qty": 2, "t_warehouse": sec_wh.name, "basic_rate": 30.0}],
		}).insert(ignore_permissions=True)
		se.submit()
		self.track(se)

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"company": company,
			"odometer_in": 55000,
			"approval_status": "Approved",
			"services": [{
				"service_title": "Secondary Warehouse Part Install",
				"status": "Approved",
				"labor_hours": 1.0,
				"labor_rate": 120.0,
				"parts": json.dumps([
					{"item_code": stock_item.name, "item_name": stock_item.item_name, "qty": 2, "rate": 55.0, "warehouse": sec_wh.name},
					{"item_code": cust_item.name, "item_name": cust_item.item_name, "part_source": "Customer Supplied", "qty": 3, "rate": 0.0, "warehouse": default_wh},
					{"item_code": cust_item.name, "item_name": cust_item.item_name, "qty": 1, "rate": 0.0, "warehouse": default_wh},
				]),
			}],
		}).insert()
		self.track(ro)

		all_avail, deficits = ro._check_parts_stock_availability()
		self.assertTrue(all_avail, f"Expected all stock available in secondary WH, got deficits: {deficits}")
		self.assertEqual(deficits, [])

		parts = json.loads(ro.services[0].parts)
		parts[0]["qty"] = 5
		ro.services[0].parts = json.dumps(parts)
		all_avail_over, deficits_over = ro._check_parts_stock_availability()
		self.assertFalse(all_avail_over)
		self.assertEqual(len(deficits_over), 1)
		self.assertEqual(deficits_over[0]["item_code"], stock_item.name)
		self.assertEqual(deficits_over[0]["warehouse"], sec_wh.name)
		self.assertEqual(flt(deficits_over[0]["deficit"]), 3.0)

	def test_checkout_ad_hoc_misc_part_reconciles_and_rejects_unknown_item_code(self):
		"""CH-620: Ad-hoc blank item_code parts bill via MISC-REPAIR-PART; unknown explicit item_code is rejected."""
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 56000,
			"approval_status": "Approved",
			"status": "Work Completed",
			"services": [{
				"service_title": "Custom Clip Replacement",
				"status": "Approved",
				"labor_hours": 1.0,
				"labor_rate": 100.0,
				"parts": json.dumps([
					{"item_code": "", "item_name": "Custom Brake Clip", "qty": 2, "rate": 25.0},
					{"item_code": "", "item_name": "Customer Supplied Shim", "part_source": "Customer Supplied", "qty": 1, "rate": 99.0},
				]),
			}],
		}).insert()
		self.track(ro)

		self.assertEqual(flt(ro.services[0].parts_total), 50.0)
		self.assertEqual(flt(ro.grand_total), 150.0)
		self.assertEqual(flt(ro.get_checkout_preview()["net_total"]), 150.0)

		res = ro.process_payment_and_release(payment_method="Cash", odometer_out=56015)
		self.assertEqual(res.get("status"), "success")

		ro.reload()
		si = frappe.get_doc("Sales Invoice", ro.sales_invoice)
		self.assertEqual(flt(si.net_total), 150.0)
		misc_rows = [row for row in si.items if row.item_code == "MISC-REPAIR-PART"]
		self.assertEqual(len(misc_rows), 1)
		self.assertEqual(misc_rows[0].item_name, "Custom Brake Clip")
		self.assertEqual(flt(misc_rows[0].qty), 2.0)
		self.assertEqual(flt(misc_rows[0].rate), 25.0)

		ro_bad = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 56020,
			"approval_status": "Approved",
			"status": "Work Completed",
			"services": [{
				"service_title": "Bad Item Code Job",
				"status": "Approved",
				"labor_hours": 1.0,
				"labor_rate": 100.0,
				"parts": json.dumps([{"item_code": "NON-EXISTENT-PART-CODE-999", "item_name": "Ghost Part", "qty": 1, "rate": 40.0}]),
			}],
		}).insert()
		self.track(ro_bad)

		with self.assertRaises(frappe.ValidationError):
			ro_bad.get_checkout_preview()
		with self.assertRaises(frappe.ValidationError):
			ro_bad.process_payment_and_release(payment_method="Cash", odometer_out=56030)

	def test_terminal_ro_blocks_fulfillment_and_service_mutations(self):
		"""CH-621: Terminal ROs block pickup, park, and all service-addition methods."""
		pkg = frappe.get_doc({
			"doctype": "Service Package",
			"package_name": f"{TEST_PREFIX}Front Control Arm (LH)",
			"standard_labor_hours": 1.0,
			"hourly_rate": 120.0,
			"is_symmetrical": 1,
		}).insert()
		self.track(pkg)

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 57000,
			"approval_status": "Approved",
			"status": "Work Completed",
			"services": [{
				"service_package": pkg.name,
				"service_title": pkg.package_name,
				"service_position": "LH",
				"status": "Approved",
				"labor_hours": 1.0,
				"labor_rate": 120.0,
			}],
		}).insert()
		self.track(ro)

		def assert_all_blocked(doc):
			row_id = doc.services[0].name
			for fn in (
				lambda: doc.pick_up_vehicle(),
				lambda: doc.park_vehicle(),
				lambda: doc.add_service_package(pkg.name),
				lambda: doc.duplicate_service_for_opposite_side(row_id),
				lambda: doc.add_supplement(service_title="Blocked Supplement", labor_hours=1.0),
				lambda: doc.add_deferred_services(deferred_items=[{"job_title": "Blocked Deferred Job"}]),
			):
				with self.assertRaises(frappe.ValidationError):
					fn()

		for terminal_status in ("Cancelled", "Billed / Paid", "Closed / Released"):
			ro.status, ro.vehicle_released, ro.sales_invoice = terminal_status, 0, None
			assert_all_blocked(ro)

		ro.status, ro.vehicle_released, ro.sales_invoice = "Work Completed", 1, None
		assert_all_blocked(ro)

		ro.status, ro.vehicle_released = "Work Completed", 0
		self.assertEqual(ro.process_payment_and_release(payment_method="Cash", odometer_out=57010).get("status"), "success")
		ro.reload()
		self.assertTrue(ro.sales_invoice)
		ro.status, ro.vehicle_released = "Work Completed", 0
		assert_all_blocked(ro)

	def test_terminal_ro_blocks_approval_and_service_completion(self):
		"""CH-917: Terminal ROs block approval token issuance, job authorization, and service completion."""
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 58000,
			"approval_status": "Approved",
			"status": "Work Completed",
			"vehicle_location": "In Bay / Being Serviced",
			"services": [{
				"service_title": "Brake Fluid Service",
				"status": "Approved",
				"labor_hours": 1.0,
				"labor_rate": 120.0,
			}],
		}).insert()
		self.track(ro)

		def assert_blocked(doc):
			row_id = doc.services[0].name
			for fn in (
				lambda: doc.generate_approval_token(),
				lambda: doc.authorize_jobs(approvals={row_id: "Approved"}, signer_name="Tester"),
				lambda: doc.toggle_service_completion(service_row_id=row_id, is_completed=1),
			):
				with self.assertRaises(frappe.ValidationError):
					fn()

		for terminal_status in ("Cancelled", "Billed / Paid", "Closed / Released"):
			ro.status, ro.vehicle_released, ro.sales_invoice = terminal_status, 0, None
			assert_blocked(ro)

		ro.status, ro.vehicle_released, ro.sales_invoice = "Work Completed", 1, None
		assert_blocked(ro)

		ro.status, ro.vehicle_released = "Work Completed", 0
		self.assertEqual(ro.process_payment_and_release(payment_method="Cash", odometer_out=58010).get("status"), "success")
		ro.reload()
		self.assertTrue(ro.sales_invoice)
		ro.status, ro.vehicle_released, ro.vehicle_location = "Work Completed", 0, "In Bay / Being Serviced"
		assert_blocked(ro)

	def test_checkout_completes_schedule_entries_after_save_with_ignore_permissions(self):
		"""CH-919: Checkout calls complete_linked_schedule_entries with ignore_permissions=True after ro.save()."""
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 59000,
			"approval_status": "Approved",
			"status": "Work Completed",
			"services": [{
				"service_title": "Cabin Filter Replacement",
				"status": "Approved",
				"labor_hours": 0.5,
				"labor_rate": 120.0,
			}],
		}).insert()
		self.track(ro)

		observed = []

		def _capture(ro_name, ignore_permissions=False):
			observed.append({
				"ro_name": ro_name,
				"ignore_permissions": ignore_permissions,
				"db_status": frappe.db.get_value("Repair Order", ro_name, "status"),
			})
			return []

		with patch(
			"ism.ism.doctype.repair_order.billing.complete_linked_schedule_entries",
			side_effect=_capture,
		):
			res = ro.process_payment_and_release(payment_method="Cash", odometer_out=59005)

		self.assertEqual(res.get("status"), "success")
		self.assertEqual(len(observed), 1)
		self.assertEqual(observed[0]["ro_name"], ro.name)
		self.assertTrue(observed[0]["ignore_permissions"])
		self.assertEqual(observed[0]["db_status"], "Closed / Released")

	def test_cancel_blocked_by_live_db_sales_invoice_when_ro_stale(self):
		"""CH-1009: Stale in-memory RO cannot cancel if live DB has an active Sales Invoice."""
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 60000,
			"approval_status": "Approved",
			"status": "Work Completed",
			"services": [{
				"service_title": "Alignment Check",
				"status": "Approved",
				"labor_hours": 1.0,
				"labor_rate": 100.0,
			}],
		}).insert()
		self.track(ro)

		# Capture stale in-memory reference before checkout sets sales_invoice in DB
		stale_ro = frappe.get_doc("Repair Order", ro.name)
		self.assertFalse(stale_ro.sales_invoice)

		res = ro.process_payment_and_release(payment_method="Cash", odometer_out=60005)
		self.assertEqual(res.get("status"), "success")
		si_name = frappe.db.get_value("Repair Order", ro.name, "sales_invoice")
		self.assertTrue(si_name)

		# Reset status in DB to non-terminal so sales_invoice guard is isolated
		frappe.db.set_value("Repair Order", ro.name, {"status": "Work Completed", "vehicle_released": 0})
		with self.assertRaises(frappe.ValidationError):
			stale_ro.cancel()
		self.assertEqual(frappe.db.get_value("Repair Order", ro.name, "status"), "Work Completed")

	def test_cancel_blocked_by_live_db_vehicle_released_and_terminal_statuses(self):
		"""CH-1009: Stale in-memory RO cannot cancel if DB has vehicle_released=1 or terminal status."""
		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": self.customer.name,
			"vehicle": self.vehicle.name,
			"odometer_in": 61000,
			"approval_status": "Approved",
			"status": "Authorized - In Progress",
			"services": [{
				"service_title": "Diagnostic",
				"status": "Approved",
				"labor_hours": 1.0,
				"labor_rate": 100.0,
			}],
		}).insert()
		self.track(ro)

		stale_ro = frappe.get_doc("Repair Order", ro.name)
		frappe.db.set_value("Repair Order", ro.name, "vehicle_released", 1)
		with self.assertRaises(frappe.ValidationError):
			stale_ro.cancel()
		self.assertEqual(frappe.db.get_value("Repair Order", ro.name, "status"), "Authorized - In Progress")

		frappe.db.set_value("Repair Order", ro.name, "vehicle_released", 0)
		for terminal_status in ("Billed / Paid", "Closed / Released"):
			frappe.db.set_value("Repair Order", ro.name, "status", terminal_status)
			with self.assertRaises(frappe.ValidationError):
				stale_ro.cancel()
			self.assertEqual(frappe.db.get_value("Repair Order", ro.name, "status"), terminal_status)

		# In-memory terminal guards also block even if DB is still open
		frappe.db.set_value("Repair Order", ro.name, {"status": "Authorized - In Progress", "vehicle_released": 0})
		for field, value in (("vehicle_released", 1), ("status", "Billed / Paid"), ("status", "Closed / Released")):
			mem_ro = frappe.get_doc("Repair Order", ro.name)
			setattr(mem_ro, field, value)
			with self.assertRaises(frappe.ValidationError):
				mem_ro.cancel()

	def test_complete_linked_schedule_entries_and_vehicle_customers_no_20_row_truncation(self):
		"""CH-633 & CH-634: get_list calls pass explicit limit_page_length=0 to avoid 20-row truncation."""
		from ism.ism.doctype.repair_order.fulfillment import (
			complete_linked_schedule_entries,
			query_vehicle_customers,
		)

		with patch("frappe.has_permission"), patch("frappe.get_list", return_value=[]) as mock_get_list:
			complete_linked_schedule_entries("RO-TEST-001", ignore_permissions=False)
			mock_get_list.assert_called_once()
			self.assertEqual(mock_get_list.call_args.kwargs.get("limit_page_length"), 0)

		with patch("frappe.get_list", wraps=frappe.get_list) as mock_get_list:
			customers = query_vehicle_customers(self.vehicle.name)
			self.assertTrue(any(c["customer"] == self.customer.name for c in customers))
			mock_get_list.assert_called_once()
			self.assertEqual(mock_get_list.call_args.kwargs.get("limit_page_length"), 0)






