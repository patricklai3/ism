# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

import json
from unittest.mock import patch

import frappe
from frappe.utils import flt
from ism.tests.base import ISMTestCase, TEST_PREFIX
from ism.api.agent_procurement import _attach_package_parts
from ism.api.parts_catalog import _upsert_part_row_on_package_doc
from ism.api.parts import (
	_get_items_stock_qty_map,
	format_item_code,
	quick_create_part,
	bulk_import_parts,
	get_component_alternates,
	get_default_warehouse,
	link_part_to_service_packages,
	search_service_packages,
	quick_create_service_package,
	parse_slot_number,
	format_slot_label,
	has_lhrh_designation,
	resolve_part_side,
	ensure_supplier_and_link_to_item,
	get_repair_order_procurement_data,
	submit_procurement_orders,
	create_purchase_payment,
	create_purchase_invoice,
	get_item_procurement_info,
	get_repair_order_committed_qty,
	get_repair_order_committed_qty_batch,
	get_item_available_stock,
	get_items_available_stock_batch,
	get_repair_order_parts_stock,
)
from ism.ism.doctype.repair_order.repair_order import (
	get_service_package_details,
	on_stock_update_event,
)


class TestPartsManagement(ISMTestCase):
	"""Test suite for Parts Management, compliance fields, quick creation, and Service Package compatibility."""

	def test_format_item_code(self):
		"""Verify standard [Source]-[PartNumber]-[Condition] formatting."""
		self.assertEqual(format_item_code("OEM", "1044321-00-J", "New"), "OEM-1044321-00-J-NEW")
		self.assertEqual(format_item_code("OEM", "1044321-00-J", "Used"), "OEM-1044321-00-J-USED")
		self.assertEqual(format_item_code("OEM", "1044321-00-J", "Reconditioned"), "OEM-1044321-00-J-RCN")
		self.assertEqual(format_item_code("Aftermarket", "RK623000", "New"), "AFT-RK623000-NEW")
		self.assertEqual(format_item_code("AFT", "RK623000", "Used"), "AFT-RK623000-USED")

	def test_quick_create_part(self):
		"""Verify quick_create_part creates Item with stock defaults and compliance fields."""
		part_num = f"{TEST_PREFIX}P101"
		res = quick_create_part(
			part_number=part_num,
			part_name="Test Upper Control Arm",
			part_source="OEM",
			part_condition="New",
			unit_rate=195.0,
			valuation_rate=120.0,
			warranty_period="12 Months / 20,000 km",
		)

		expected_code = f"OEM-{part_num}-NEW"
		self.assertEqual(res["item_code"], expected_code)
		self.track(frappe.get_doc("Item", expected_code))

		item = frappe.get_doc("Item", expected_code)
		self.assertEqual(item.is_stock_item, 1)
		self.assertEqual(item.part_source, "OEM")
		self.assertEqual(item.part_condition, "New")
		self.assertEqual(item.oem_part_number, part_num)
		self.assertEqual(flt(item.standard_rate), 195.0)
		self.assertEqual(flt(item.valuation_rate), 120.0)
		self.assertEqual(item.warranty_period, "12 Months / 20,000 km")

	def test_bulk_import_parts(self):
		"""Verify bulk TSV import parses 8-column delimited lines including OEM part number."""
		p1 = f"{TEST_PREFIX}BLK1"
		p2 = f"{TEST_PREFIX}BLK2"
		oem1 = "1044341-00-D"
		oem2 = "1044342-00-C"
		raw_tsv = (
			f"{p1}\tBulk Part 1\tOEM\tNew\t150.0\t90.0\t1\t{oem1}\n"
			f"{p2}\tBulk Part 2\tAFT\tUsed\t75.0\t40.0\t2\t{oem2}"
		)

		res = bulk_import_parts(raw_tsv)
		self.assertEqual(res["total_created"], 2)

		code1 = f"OEM-{p1}-NEW"
		code2 = f"AFT-{p2}-USED"
		self.track(frappe.get_doc("Item", code1))
		self.track(frappe.get_doc("Item", code2))

		it1 = frappe.get_doc("Item", code1)
		self.assertEqual(it1.part_source, "OEM")
		self.assertEqual(it1.part_condition, "New")
		self.assertEqual(it1.oem_part_number, oem1)
		self.assertEqual(flt(it1.standard_rate), 150.0)

		it2 = frappe.get_doc("Item", code2)
		self.assertEqual(it2.part_source, "Aftermarket")
		self.assertEqual(it2.part_condition, "Used")
		self.assertEqual(it2.oem_part_number, oem2)
		self.assertEqual(flt(it2.standard_rate), 75.0)

	def test_get_component_alternates(self):
		"""Verify retrieving compatible variants (New vs Used vs Aftermarket) sharing OEM part number."""
		canonical_oem = f"{TEST_PREFIX}CANONICAL"
		p_new = quick_create_part(
			part_number=canonical_oem,
			part_name="Canonical Control Arm (New)",
			part_source="OEM",
			part_condition="New",
			unit_rate=200.0,
		)
		p_used = quick_create_part(
			part_number=canonical_oem,
			part_name="Canonical Control Arm (Used)",
			part_source="OEM",
			part_condition="Used",
			unit_rate=95.0,
		)
		self.track(frappe.get_doc("Item", p_new["item_code"]))
		self.track(frappe.get_doc("Item", p_used["item_code"]))

		alternates = get_component_alternates(oem_part_number=canonical_oem)
		item_codes = [a["item_code"] for a in alternates]
		self.assertIn(p_new["item_code"], item_codes)
		self.assertIn(p_used["item_code"], item_codes)

	def test_service_package_component_slot_and_alternates(self):
		"""Verify Service Package uses component slots, populates default item into RO, and supports alternates."""
		base_num = f"{TEST_PREFIX}PKG_PART"
		item_def = quick_create_part(
			part_number=base_num,
			part_name="Control Arm LH (OEM New)",
			part_source="OEM",
			part_condition="New",
			unit_rate=210.0,
		)
		item_alt = quick_create_part(
			part_number=base_num,
			part_name="Control Arm LH (OEM Used)",
			part_source="OEM",
			part_condition="Used",
			unit_rate=105.0,
		)
		self.track(frappe.get_doc("Item", item_def["item_code"]))
		self.track(frappe.get_doc("Item", item_alt["item_code"]))

		# Create Service Package with component slot
		pkg_name = f"{TEST_PREFIX}Suspension Service"
		if frappe.db.exists("Service Package", pkg_name):
			frappe.delete_doc("Service Package", pkg_name, force=True, ignore_permissions=True)

		pkg = frappe.get_doc({
			"doctype": "Service Package",
			"package_name": pkg_name,
			"standard_labor_hours": 1.5,
			"hourly_rate": 120.0,
			"items": [
				{
					"component_slot": "Front Upper Control Arm LH",
					"item_code": item_def["item_code"],
					"item_name": item_def["item_name"],
					"is_default": 1,
					"qty": 1.0,
					"rate": 210.0,
				},
				{
					"component_slot": "Front Upper Control Arm LH",
					"item_code": item_alt["item_code"],
					"item_name": item_alt["item_name"],
					"is_default": 0,
					"qty": 1.0,
					"rate": 105.0,
				},
			],
		}).insert(ignore_permissions=True)
		self.track(pkg)

		# Fetch package details as loaded into a Repair Order
		details = get_service_package_details(pkg_name)
		self.assertEqual(len(details["parts"]), 1, "Only the default variant should be loaded initially")
		self.assertEqual(details["parts"][0]["item_code"], item_def["item_code"])
		self.assertEqual(details["parts"][0]["part_source"], "OEM")
		self.assertEqual(details["parts"][0]["part_condition"], "New")

	def test_sales_invoice_compliance_description(self):
		"""Verify Sales Invoice generated from Repair Order includes legal compliance tag in description."""
		manifest = self.get_manifest()
		customer = manifest.resolve("customers.retail_1")
		vehicle = manifest.resolve("vehicles.veh_model3_liam")
		p_code = manifest.resolve("items.ptc_cabin_heater_recon")
		item_doc = frappe.get_doc("Item", p_code)
		company = manifest.company

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": customer,
			"vehicle": vehicle,
			"company": company,
			"odometer_in": 50000,
			"status": "Authorized - In Progress",
			"services": [
				{
					"service_title": "HV Cabin Coolant Heater Replacement",
					"labor_hours": 2.0,
					"labor_rate": 140.0,
					"labor_amount": 280.0,
					"status": "Approved",
					"parts": json.dumps([
						{
							"component_slot": "Cabin Heater",
							"item_code": p_code,
							"item_name": item_doc.item_name,
							"part_source": item_doc.part_source,
							"part_condition": item_doc.part_condition,
							"warranty_period": item_doc.warranty_period,
							"qty": 1.0,
							"rate": 760.0,
							"amount": 760.0,
							"warehouse": manifest.resolve("warehouses.main_stores"),
						}
					]),
					"parts_total": 760.0,
					"total_amount": 1040.0,
				}
			],
		}).insert(ignore_permissions=True)
		self.track(ro)

		res = ro.process_payment_and_release(
			payment_method="Debit / Interac",
			paid_amount=1040.0 * 1.13,
			odometer_out=50005,
		)

		si_name = res.get("sales_invoice")
		self.assertTrue(si_name)
		self.track(frappe.get_doc("Sales Invoice", si_name))

		si = frappe.get_doc("Sales Invoice", si_name)
		part_row = next((it for it in si.items if it.item_code == p_code), None)
		self.assertIsNotNone(part_row)
		self.assertIn("[OEM - Reconditioned", part_row.description)
		self.assertIn(item_doc.warranty_period, part_row.description)

	def test_get_default_warehouse_company_filtering(self):
		"""Verify get_default_warehouse respects the specified company."""
		company = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company") or "Lightspeed EV"
		wh = get_default_warehouse(company)
		self.assertTrue(wh)
		wh_doc = frappe.get_doc("Warehouse", wh)
		self.assertEqual(wh_doc.company, company)
		self.assertEqual(wh_doc.is_group, 0)

	def test_procurement_warehouse_resilience(self):
		"""Verify submit_procurement_orders handles stale / invalid warehouses on RO parts smoothly."""
		company = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company") or "Lightspeed EV"
		customer = self.create_test_customer(company=company)
		vehicle = self.create_test_vehicle(customer=customer.name)

		p_code = quick_create_part(
			part_number=f"{TEST_PREFIX}MR01",
			part_name="Test Resilient Arm",
			unit_rate=150.0,
		)["item_code"]
		self.track(frappe.get_doc("Item", p_code))

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": customer.name,
			"vehicle": vehicle.name,
			"company": company,
			"odometer_in": 30000,
			"status": "Authorized - In Progress",
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Suspension Service",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"labor_amount": 100.0,
					"status": "Approved",
					"parts": json.dumps([
						{
							"item_code": p_code,
							"item_name": "Test Resilient Arm",
							"qty": 2.0,
							"uom": "Nos",
							"rate": 150.0,
							"amount": 300.0,
							"warehouse": "Stores - NONEXISTENT_INVALID",
						}
					]),
					"parts_total": 300.0,
					"total_amount": 400.0,
				}
			],
		}).insert(ignore_permissions=True)
		self.track(ro)

		proc_data = get_repair_order_procurement_data(ro.name)
		self.assertEqual(len(proc_data["parts"]), 1)
		res = submit_procurement_orders(
			repair_order=ro.name,
			parts_data=[{"item_code": p_code, "qty": 2.0, "supplier": f"{TEST_PREFIX}Resilient Sup", "order_mode": "Purchase Order"}],
			submit=False,
		)
		self.track("Supplier", f"{TEST_PREFIX}Resilient Sup")
		self.assertEqual(len(res["purchase_orders"]), 1)
		po = frappe.get_doc("Purchase Order", res["purchase_orders"][0])
		self.track(po)
		self.assertEqual(len(po.items), 1)
		self.assertEqual(po.items[0].item_code, p_code)
		self.assertEqual(flt(po.items[0].qty), 2.0)
		self.assertNotEqual(po.items[0].warehouse, "Stores - NONEXISTENT_INVALID")
		self.assertTrue(frappe.db.exists("Warehouse", {"name": po.items[0].warehouse, "company": company, "is_group": 0}))

	def test_link_part_to_multiple_service_packages(self):
		"""Verify linking a single part to multiple Service Packages (e.g. Model 3 LH and Model Y LH)."""
		pkg1 = quick_create_service_package(package_name=f"{TEST_PREFIX}Pkg_M3_LH")
		pkg2 = quick_create_service_package(package_name=f"{TEST_PREFIX}Pkg_MY_LH")
		self.track(frappe.get_doc("Service Package", pkg1["name"]))
		self.track(frappe.get_doc("Service Package", pkg2["name"]))

		part = quick_create_part(
			part_number=f"{TEST_PREFIX}UCA_MULTI",
			part_name="Multi Upper Control Arm",
			unit_rate=185.0,
		)
		self.track(frappe.get_doc("Item", part["item_code"]))

		res = link_part_to_service_packages(
			item_code=part["item_code"],
			service_packages=[pkg1["name"], pkg2["name"]],
			component_slot="Front Upper Control Arm",
			qty=1.0,
			rate=185.0,
		)
		self.assertEqual(res["status"], "success")
		self.assertEqual(res["linked_count"], 2)

		pkg1_doc = frappe.get_doc("Service Package", pkg1["name"])
		pkg2_doc = frappe.get_doc("Service Package", pkg2["name"])

		self.assertIn(part["item_code"], [it.item_code for it in pkg1_doc.items])
		self.assertIn(part["item_code"], [it.item_code for it in pkg2_doc.items])

	def test_auto_sync_repair_order_parts_to_service_package(self):
		"""Verify RO save does not mutate catalog Service Packages, while save_service_as_package explicitly persists parts."""
		pkg = quick_create_service_package(package_name=f"{TEST_PREFIX}Pkg_AutoSync")
		self.track(frappe.get_doc("Service Package", pkg["name"]))

		part = quick_create_part(
			part_number=f"{TEST_PREFIX}SYNC_PART",
			part_name="Sync Test Part",
			unit_rate=220.0,
			part_source="OEM",
			part_condition="New",
		)
		self.track(frappe.get_doc("Item", part["item_code"]))

		# Verify initially not in package
		pkg_doc = frappe.get_doc("Service Package", pkg["name"])
		self.assertNotIn(part["item_code"], [it.item_code for it in pkg_doc.items])

		customer = self.create_test_customer()
		vehicle = self.create_test_vehicle(customer=customer.name)
		company = frappe.defaults.get_user_default("Company") or "Lightspeed EV"

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": customer.name,
			"vehicle": vehicle.name,
			"company": company,
			"odometer_in": 25000,
			"status": "Draft Estimate",
			"services": [
				{
					"service_package": pkg["name"],
					"service_title": pkg["package_name"],
					"labor_hours": 1.0,
					"labor_rate": 120.0,
					"labor_amount": 120.0,
					"parts": json.dumps([
						{
							"component_slot": "Control Arm Assembly",
							"item_code": part["item_code"],
							"item_name": "Sync Test Part",
							"qty": 1.0,
							"rate": 220.0,
							"amount": 220.0,
						}
					]),
					"parts_total": 220.0,
					"total_amount": 340.0,
				}
			],
		}).insert(ignore_permissions=True)
		self.track(ro)

		# Saving RO must NOT mutate the source catalog Service Package
		pkg_doc.reload()
		self.assertNotIn(part["item_code"], [it.item_code for it in pkg_doc.items])

		# Explicit save_service_as_package intentionally creates a new catalog package with the parts
		saved_pkg_res = ro.save_service_as_package(
			service_row_id=ro.services[0].name,
			package_name=f"{TEST_PREFIX}Pkg_Saved_{frappe.generate_hash(length=4)}",
		)
		saved_pkg = frappe.get_doc("Service Package", saved_pkg_res["package_name"])
		self.track(saved_pkg)
		synced_item = next((it for it in saved_pkg.items if it.item_code == part["item_code"]), None)
		self.assertIsNotNone(synced_item, "Part must be persisted when explicitly saving Service Package")
		self.assertEqual(flt(synced_item.qty), 1.0)
		self.assertEqual(flt(synced_item.rate), 220.0)
		self.assertEqual(synced_item.part_source, "OEM")
		self.assertEqual(synced_item.part_condition, "New")

	def test_search_and_quick_create_service_package(self):
		"""Verify searching and quick creating Service Packages with vehicle model support."""
		unique_code = f"CORR-{frappe.generate_hash(length=6).upper()}"
		pkg = quick_create_service_package(
			package_name=f"{TEST_PREFIX}SearchPkg_{unique_code}",
			correction_code=unique_code,
			applicable_model="Model 3",
			applicable_generation="Model 3 Jun 2017 - Dec 2023",
			standard_labor_hours=1.8,
			hourly_rate=135.0,
		)
		self.track(frappe.get_doc("Service Package", pkg["name"]))

		# Verify applicable_model saved on doc
		pkg_doc = frappe.get_doc("Service Package", pkg["name"])
		self.assertEqual(pkg_doc.applicable_model, "Model 3")
		self.assertEqual(pkg_doc.applicable_generation, "Model 3 Jun 2017 - Dec 2023")

		# Search by correction code
		res1 = search_service_packages(query=unique_code)
		matched1 = next((p for p in res1 if p["name"] == pkg["name"]), None)
		self.assertIsNotNone(matched1)
		self.assertEqual(matched1["applicable_model"], "Model 3")

		# Search by name fragment
		res2 = search_service_packages(query=f"SearchPkg_{unique_code}")
		matched2 = next((p for p in res2 if p["name"] == pkg["name"]), None)
		self.assertIsNotNone(matched2)
		self.assertEqual(matched2["applicable_model"], "Model 3")

		# Search by Model name
		res3 = search_service_packages(query="Model 3")
		self.assertTrue(any(p["name"] == pkg["name"] for p in res3))

		# Test get_service_package_details returns applicable_model
		details = get_service_package_details(service_package=pkg["name"])
		self.assertEqual(details["applicable_model"], "Model 3")

	def test_upsert_service_package_persists_model(self):
		"""Verify _upsert_service_package extracts and stores applicable_model from Tesla manual URL."""
		from ism.api.tesla import _upsert_service_package

		manual_url = "https://service.tesla.com/docs/ModelY/ServiceManual/en-us/GUID-ABCD-1234.html"
		proc_data = {
			"procedure_name": f"{TEST_PREFIX}Model Y Front Bumper Cover",
			"correction_code": f"CORR-{frappe.generate_hash(length=5).upper()}",
			"frt": 1.5,
			"parts": [],
		}

		pkg = _upsert_service_package(proc_data, manual_url)
		self.track(pkg)
		self.assertEqual(pkg.applicable_model, "Model Y")
		self.assertEqual(pkg.applicable_generation, "Model Y Jan 2020 - Jan 2025")

	def test_backfill_service_package_models(self):
		"""Verify backfill script automatically populates applicable_model from existing tesla_manual_url."""
		from ism.setup import backfill_service_package_models

		test_url = "https://service.tesla.com/docs/ModelS/ServiceManual/en-us/GUID-MS-0001.html"
		pkg = frappe.get_doc({
			"doctype": "Service Package",
			"package_name": f"{TEST_PREFIX}Model S Drive Unit",
			"correction_code": f"CORR-{frappe.generate_hash(length=5).upper()}",
			"tesla_manual_url": test_url,
		}).insert(ignore_permissions=True)
		self.track(pkg)

		# Clear model fields to simulate pre-migration state
		frappe.db.set_value("Service Package", pkg.name, {
			"applicable_model": None,
			"applicable_generation": None,
		}, update_modified=False)

		# Run backfill
		backfilled = backfill_service_package_models()
		self.assertGreaterEqual(backfilled, 1)

		pkg.reload()
		self.assertEqual(pkg.applicable_model, "Model S")

	def test_parse_and_format_slot_number(self):
		"""Verify parsing integers and slot labels, formatting standard labels."""
		self.assertEqual(parse_slot_number(1), 1)
		self.assertEqual(parse_slot_number("1"), 1)
		self.assertEqual(parse_slot_number("Slot 2"), 2)
		self.assertEqual(parse_slot_number("slot 3"), 3)
		self.assertEqual(parse_slot_number("Unassigned"), 0)
		self.assertEqual(parse_slot_number("0"), 0)
		self.assertEqual(parse_slot_number(""), 0)
		self.assertEqual(parse_slot_number(None), 0)

		self.assertEqual(format_slot_label(1), "Slot 1")
		self.assertEqual(format_slot_label(2), "Slot 2")
		self.assertEqual(format_slot_label(0), "Unassigned")
		self.assertEqual(format_slot_label(-1), "Unassigned")

	def test_link_part_to_service_packages_multi_service_slots(self):
		"""Verify multi-service link: primary gets chosen slot, secondary gets unassigned."""
		pkg1 = quick_create_service_package(
			package_name=f"{TEST_PREFIX}Model3_Pair_{frappe.generate_hash(length=4)}",
		)
		pkg2 = quick_create_service_package(
			package_name=f"{TEST_PREFIX}ModelY_Pair_{frappe.generate_hash(length=4)}",
		)
		self.track(frappe.get_doc("Service Package", pkg1["name"]))
		self.track(frappe.get_doc("Service Package", pkg2["name"]))

		part = quick_create_part(
			part_number=f"{TEST_PREFIX}MULTI_SLOT_P1",
			part_name="Universal Control Arm",
			slot_number=2,
			service_packages=[pkg1["name"], pkg2["name"]],
		)
		self.track(frappe.get_doc("Item", part["item_code"]))

		# Primary package pkg1 must have slot_number = 2
		doc1 = frappe.get_doc("Service Package", pkg1["name"])
		row1 = next((r for r in doc1.items if r.item_code == part["item_code"]), None)
		self.assertIsNotNone(row1)
		self.assertEqual(row1.slot_number, 2)
		self.assertEqual(row1.component_slot, "Slot 2")

		# Secondary package pkg2 must have slot_number = 0 (Unassigned)
		doc2 = frappe.get_doc("Service Package", pkg2["name"])
		row2 = next((r for r in doc2.items if r.item_code == part["item_code"]), None)
		self.assertIsNotNone(row2)
		self.assertEqual(row2.slot_number, 0)
		self.assertEqual(row2.component_slot, "Unassigned")

	def test_repair_order_sync_permanently_assigns_unassigned_part(self):
		"""Verify that using an unassigned part in a Repair Order permanently assigns it in the Service Package."""
		pkg = quick_create_service_package(
			package_name=f"{TEST_PREFIX}RO_SyncPkg_{frappe.generate_hash(length=4)}",
		)
		pkg_name = pkg["name"]
		self.track(frappe.get_doc("Service Package", pkg_name))

		part = quick_create_part(
			part_number=f"{TEST_PREFIX}RO_SYNC_P1",
			part_name="Bushing to Assign via RO",
			slot_number=0,
			service_package=pkg_name,
		)
		self.track(frappe.get_doc("Item", part["item_code"]))

		# Verify initially unassigned
		pkg_doc = frappe.get_doc("Service Package", pkg_name)
		self.assertEqual(pkg_doc.items[0].slot_number, 0)
		self.assertEqual(pkg_doc.items[0].component_slot, "Unassigned")

		# Create Repair Order using this service and assign part to Slot 2
		customer = self.create_test_customer()
		vehicle = self.create_test_vehicle(customer=customer.name)
		company = frappe.defaults.get_user_default("Company") or "Lightspeed EV"

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"customer": customer.name,
			"vehicle": vehicle.name,
			"company": company,
			"odometer_in": 15000,
			"status": "Draft Estimate",
			"services": [
				{
					"service_package": pkg_name,
					"service_title": pkg_doc.package_name,
					"labor_hours": 1.0,
					"labor_rate": 120.0,
					"labor_amount": 120.0,
					"parts": json.dumps([{
						"slot_number": 2,
						"component_slot": "Slot 2",
						"item_code": part["item_code"],
						"item_name": part["item_name"],
						"qty": 1.0,
						"rate": 150.0,
						"amount": 150.0,
					}]),
				}
			],
		}).insert(ignore_permissions=True)
		self.track(ro)

		# Verify RO-level slot assignment does not mutate the underlying Service Package catalog template
		pkg_doc.reload()
		self.assertEqual(pkg_doc.items[0].slot_number, 0)
		self.assertEqual(pkg_doc.items[0].component_slot, "Unassigned")
		ro_parts = json.loads(ro.services[0].parts)
		self.assertEqual(ro_parts[0]["component_slot"], "Slot 2")

	def test_get_service_package_details_excludes_unassigned_from_default_parts(self):
		"""Verify get_service_package_details excludes unassigned parts from active parts list."""
		pkg = quick_create_service_package(
			package_name=f"{TEST_PREFIX}DetailsPkg_{frappe.generate_hash(length=4)}",
		)
		pkg_name = pkg["name"]
		self.track(frappe.get_doc("Service Package", pkg_name))

		# Slot 1 part
		p_assigned = quick_create_part(
			part_number=f"{TEST_PREFIX}ASSIGNED_P1",
			part_name="Assigned Slot 1 Part",
			slot_number=1,
			service_package=pkg_name,
		)
		self.track(frappe.get_doc("Item", p_assigned["item_code"]))

		# Unassigned part
		p_unassigned = quick_create_part(
			part_number=f"{TEST_PREFIX}UNASSIGNED_P2",
			part_name="Unassigned Compatible Part",
			slot_number=0,
			service_package=pkg_name,
		)
		self.track(frappe.get_doc("Item", p_unassigned["item_code"]))

		details = get_service_package_details(service_package=pkg_name)
		active_parts = details["parts"]
		unassigned_parts = details.get("unassigned_parts", [])

		self.assertEqual(len(active_parts), 1)
		self.assertEqual(active_parts[0]["item_code"], p_assigned["item_code"])
		self.assertEqual(active_parts[0]["slot_number"], 1)

		self.assertEqual(len(unassigned_parts), 1)
		self.assertEqual(unassigned_parts[0]["item_code"], p_unassigned["item_code"])
		self.assertEqual(unassigned_parts[0]["slot_number"], 0)

	def test_has_lhrh_designation(self):
		"""Verify LH/RH detection correctly identifies Left Hand/Right Hand but ignores driver/passenger side."""
		self.assertTrue(has_lhrh_designation("Hub - Front - LH (Dual Motor) (Remove and Replace)"))
		self.assertTrue(has_lhrh_designation("Door - Front - LH (Remove and Replace)"))
		self.assertTrue(has_lhrh_designation("Mirror - Side - RH"))
		self.assertTrue(has_lhrh_designation("Front Door - Left Hand"))
		self.assertTrue(has_lhrh_designation("Front Door - Right Hand"))

		# Driver side / passenger side must NOT be treated as LH/RH designation
		self.assertFalse(has_lhrh_designation("Cabin Air Filter (Replace)"))
		self.assertFalse(has_lhrh_designation("Driver's Seat Motor (Remove and Replace)"))
		self.assertFalse(has_lhrh_designation("Wiper Blade - Driver Side"))
		self.assertFalse(has_lhrh_designation("Passenger's Side Mirror Glass"))
		self.assertFalse(has_lhrh_designation("Left and Right Wheel Bearing and Hub Assembly Set 2 Piece"))
		self.assertFalse(has_lhrh_designation("Steering Rack (Left Hand Drive)"))

	def test_resolve_part_side(self):
		"""Verify resolve_part_side normalizes side and never returns 'None'."""
		# Never return "None"
		self.assertEqual(resolve_part_side(side="None"), "Both")
		self.assertEqual(resolve_part_side(side=None), "Both")
		self.assertEqual(resolve_part_side(side=""), "Both")

		# Non-LHRH services always resolve to "Both"
		self.assertEqual(resolve_part_side(side="None", service_package="Cabin Air Filter (Replace)"), "Both")
		self.assertEqual(resolve_part_side(side="LH", service_package="Cabin Air Filter (Replace)"), "Both")
		self.assertEqual(resolve_part_side(side="None", service_package="Driver's Seat Track (Replace)"), "Both")

		# LHRH service
		lh_pkg = "Hub - Front - LH (Dual Motor) (Remove and Replace)"
		self.assertEqual(resolve_part_side(side="LH", service_package=lh_pkg), "LH")
		self.assertEqual(resolve_part_side(side="None", service_package=lh_pkg), "Both")
		self.assertEqual(resolve_part_side(side="Both", service_package=lh_pkg), "Both")

		# Part explicit side takes precedence on LHRH service
		self.assertEqual(resolve_part_side(side="Both", service_package=lh_pkg, part_name="Wheel Bearing LH"), "LH")
		self.assertEqual(resolve_part_side(side="Both", service_package=lh_pkg, part_name="Wheel Bearing RH"), "RH")
		self.assertEqual(resolve_part_side(side="None", service_package=lh_pkg, part_name="Left and Right Wheel Bearing Set"), "Both")

	def test_quick_create_part_with_none_side_on_non_lhrh_service(self):
		"""Verify importing a part with side='None' on a non-LHRH service does not crash and defaults to 'Both'."""
		pkg = quick_create_service_package(
			package_name=f"{TEST_PREFIX}Cabin_Filter_{frappe.generate_hash(length=4)}",
		)
		pkg_name = pkg["name"]
		self.track(frappe.get_doc("Service Package", pkg_name))

		# Import part with side="None"
		res = quick_create_part(
			part_number=f"{TEST_PREFIX}CABIN_FILT_01",
			part_name="High Efficiency Cabin Filter Element",
			service_package=pkg_name,
			side="None",
		)
		self.track(frappe.get_doc("Item", res["item_code"]))
		self.assertEqual(res["side"], "Both")

		pkg_doc = frappe.get_doc("Service Package", pkg_name)
		self.assertEqual(len(pkg_doc.items), 1)
		self.assertEqual(pkg_doc.items[0].side, "Both")

	def _get_company(self):
		return frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company") or "Lightspeed EV"

	def test_ensure_supplier_and_link_to_item(self):
		"""Verify ensure_supplier_and_link_to_item creates supplier and populates Item.supplier_items child table."""
		sup_name = f"{TEST_PREFIX}Supplier_{frappe.generate_hash(length=6)}"
		part = quick_create_part(
			part_number=f"{TEST_PREFIX}SP_TEST_01",
			part_name="Supplier Link Test Part",
			unit_rate=125.0,
		)
		p_code = part["item_code"]
		self.track(frappe.get_doc("Item", p_code))

		# Link new supplier
		res_sup = ensure_supplier_and_link_to_item(sup_name, p_code, supplier_part_no="VEND-XYZ-01")
		self.assertEqual(res_sup, sup_name)
		self.assertTrue(frappe.db.exists("Supplier", sup_name))
		self.track(frappe.get_doc("Supplier", sup_name))

		item_doc = frappe.get_doc("Item", p_code)
		self.assertTrue(any(row.supplier == sup_name and row.supplier_part_no == "VEND-XYZ-01" for row in item_doc.supplier_items))

		# Calling again should not duplicate child table row
		ensure_supplier_and_link_to_item(sup_name, p_code)
		item_doc.reload()
		supplier_rows = [r for r in item_doc.supplier_items if r.supplier == sup_name]
		self.assertEqual(len(supplier_rows), 1)

	def test_submit_procurement_orders_po_and_rfq(self):
		"""Verify direct creation and submission of Purchase Orders (grouped by supplier) and RFQs."""
		company = self._get_company()
		customer = self.create_test_customer()
		vehicle = self.create_test_vehicle(customer=customer.name)

		p1 = quick_create_part(part_number=f"{TEST_PREFIX}PO_P1", part_name="PO Part 1", unit_rate=80.0)
		p2 = quick_create_part(part_number=f"{TEST_PREFIX}PO_P2", part_name="PO Part 2", unit_rate=120.0)
		p3 = quick_create_part(part_number=f"{TEST_PREFIX}RFQ_P3", part_name="RFQ High Value Part", unit_rate=1500.0)
		self.track(frappe.get_doc("Item", p1["item_code"]))
		self.track(frappe.get_doc("Item", p2["item_code"]))
		self.track(frappe.get_doc("Item", p3["item_code"]))

		sup_a = f"{TEST_PREFIX}Sup_A_{frappe.generate_hash(length=4)}"
		sup_b = f"{TEST_PREFIX}Sup_B_{frappe.generate_hash(length=4)}"

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"company": company,
			"customer": customer.name,
			"vehicle": vehicle.name,
			"odometer_in": 12000,
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Suspension & Sensor Service",
					"status": "Approved",
					"labor_hours": 2.0,
					"labor_rate": 120.0,
					"labor_amount": 240.0,
					"parts": json.dumps([
						{"item_code": p1["item_code"], "item_name": "PO Part 1", "qty": 1.0, "rate": 80.0},
						{"item_code": p2["item_code"], "item_name": "PO Part 2", "qty": 2.0, "rate": 120.0},
						{"item_code": p3["item_code"], "item_name": "RFQ Part 3", "qty": 1.0, "rate": 1500.0},
					]),
					"parts_total": 1820.0,
					"total_amount": 2060.0,
				}
			],
		}).insert(ignore_permissions=True)
		self.track(ro)

		# Check procurement data extraction
		proc_data = get_repair_order_procurement_data(ro.name)
		self.assertEqual(len(proc_data["parts"]), 3)

		parts_payload = [
			{"item_code": p1["item_code"], "qty": 1.0, "rate": 80.0, "supplier": sup_a, "order_mode": "Purchase Order"},
			{"item_code": p2["item_code"], "qty": 2.0, "rate": 120.0, "supplier": sup_a, "order_mode": "Purchase Order"},
			{"item_code": p3["item_code"], "qty": 1.0, "rate": 1500.0, "supplier": sup_b, "order_mode": "Request for Quotation"},
		]

		res = submit_procurement_orders(ro.name, parts_payload)
		self.track("Supplier", sup_a)
		self.track("Supplier", sup_b)
		self.assertEqual(res["status"], "success")
		self.assertEqual(len(res["purchase_orders"]), 1)
		self.assertEqual(len(res["rfqs"]), 1)

		po_name = res["purchase_orders"][0]
		po = frappe.get_doc("Purchase Order", po_name)
		self.track(po)
		self.assertEqual(po.docstatus, 1)  # Immediately submitted
		self.assertEqual(po.supplier, sup_a)
		self.assertEqual(len(po.items), 2)
		self.assertEqual(getattr(po, "repair_order", None), ro.name)
		self.assertTrue(po.taxes_and_charges and ("13" in po.taxes_and_charges or "HST" in po.taxes_and_charges))
		self.assertAlmostEqual(flt(po.net_total), 320.0, places=2)
		self.assertAlmostEqual(flt(po.total_taxes_and_charges), 41.60, places=2)
		self.assertAlmostEqual(flt(po.grand_total), 361.60, places=2)

		rfq_name = res["rfqs"][0]
		rfq = frappe.get_doc("Request for Quotation", rfq_name)
		self.track(rfq)
		self.assertEqual(rfq.docstatus, 1)  # Immediately submitted
		self.assertEqual(len(rfq.suppliers), 1)
		self.assertEqual(rfq.suppliers[0].supplier, sup_b)
		self.assertEqual(len(rfq.items), 1)
		self.assertFalse(frappe.get_meta("Request for Quotation").has_field("repair_order"))

		# Verify suppliers were linked into Item's supplier_items child table
		p1_doc = frappe.get_doc("Item", p1["item_code"])
		p3_doc = frappe.get_doc("Item", p3["item_code"])
		self.assertTrue(any(row.supplier == sup_a for row in p1_doc.supplier_items))
		self.assertTrue(any(row.supplier == sup_b for row in p3_doc.supplier_items))

	def test_waiting_on_parts_status_assignment_and_override(self):
		"""Verify zero-stock parts automatically set 'Waiting on Parts', block pickup, reject override, and unblock on stock receipt."""
		company = self._get_company()
		customer = self.create_test_customer()
		vehicle = self.create_test_vehicle(customer=customer.name)

		p = quick_create_part(part_number=f"{TEST_PREFIX}ZERO_STOCK_P", part_name="Zero Stock Part", unit_rate=200.0)
		p_code = p["item_code"]
		self.track(frappe.get_doc("Item", p_code))

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"company": company,
			"customer": customer.name,
			"vehicle": vehicle.name,
			"odometer_in": 15000,
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Heavy Mechanical Service",
					"status": "Approved",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"labor_amount": 100.0,
					"parts": json.dumps([
						{"item_code": p_code, "item_name": "Zero Stock Part", "qty": 1.0, "rate": 200.0}
					]),
					"parts_total": 200.0,
					"total_amount": 300.0,
				}
			],
		}).insert(ignore_permissions=True)
		self.track(ro)

		# Since p_code has zero stock, status must automatically be "Waiting on Parts"
		self.assertEqual(ro.status, "Waiting on Parts")

		# Direct pick_up_vehicle must be strictly blocked when stock is missing
		with self.assertRaises(frappe.ValidationError):
			ro.pick_up_vehicle()

		# Still in Waiting on Parts and Not in bay
		ro.reload()
		self.assertEqual(ro.status, "Waiting on Parts")
		self.assertNotEqual(ro.vehicle_location, "In Bay / Being Serviced")

		# Once parts are received into inventory, status transitions and pick-up succeeds
		wh = get_default_warehouse(company)
		se = frappe.get_doc({
			"doctype": "Stock Entry",
			"stock_entry_type": "Material Receipt",
			"company": company,
			"items": [
				{
					"item_code": p_code,
					"qty": 2.0,
					"t_warehouse": wh,
					"basic_rate": 200.0,
				}
			],
		}).insert(ignore_permissions=True)
		se.submit()
		self.track(se)

		on_stock_update_event(se)
		ro.reload()
		self.assertEqual(ro.status, "Authorized - In Progress")

		# Now vehicle pick-up into bay succeeds
		pickup_res = ro.pick_up_vehicle()
		self.assertEqual(pickup_res["status"], "success")
		self.assertEqual(ro.vehicle_location, "In Bay / Being Serviced")

	def test_on_stock_update_event_clears_waiting_on_parts(self):
		"""Verify on_stock_update_event clears 'Waiting on Parts' when parts become available."""
		company = self._get_company()
		customer = self.create_test_customer()
		vehicle = self.create_test_vehicle(customer=customer.name)

		# Create an RO with zero-stock part
		p = quick_create_part(part_number=f"{TEST_PREFIX}STOCK_ARRIVE_P", part_name="Arriving Part", unit_rate=95.0)
		p_code = p["item_code"]
		self.track(frappe.get_doc("Item", p_code))

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"company": company,
			"customer": customer.name,
			"vehicle": vehicle.name,
			"odometer_in": 18000,
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Brake Replacement",
					"status": "Approved",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"labor_amount": 100.0,
					"parts": json.dumps([
						{"item_code": p_code, "item_name": "Arriving Part", "qty": 2.0, "rate": 95.0}
					]),
					"parts_total": 190.0,
					"total_amount": 290.0,
				}
			],
		}).insert(ignore_permissions=True)
		self.track(ro)
		self.assertEqual(ro.status, "Waiting on Parts")

		# Create a Stock Entry to add stock
		wh = get_default_warehouse(company)
		se = frappe.get_doc({
			"doctype": "Stock Entry",
			"stock_entry_type": "Material Receipt",
			"company": company,
			"items": [
				{
					"item_code": p_code,
					"qty": 5.0,
					"t_warehouse": wh,
					"basic_rate": 95.0,
				}
			],
		}).insert(ignore_permissions=True)
		se.submit()
		self.track(se)

		# Trigger stock update event
		on_stock_update_event(se)

		ro.reload()
		self.assertEqual(ro.status, "Authorized - In Progress")

	def test_purchase_invoice_with_update_stock_clears_waiting_on_parts(self):
		"""Verify submitting a Purchase Invoice with update_stock=1 triggers hook and clears 'Waiting on Parts'."""
		company = self._get_company()
		customer = self.create_test_customer()
		vehicle = self.create_test_vehicle(customer=customer.name)

		p = quick_create_part(part_number=f"{TEST_PREFIX}PINV_P", part_name="PINV Arriving Part", unit_rate=60.0)
		p_code = p["item_code"]
		self.track(frappe.get_doc("Item", p_code))

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"company": company,
			"customer": customer.name,
			"vehicle": vehicle.name,
			"odometer_in": 19000,
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Cooling Valve Service",
					"status": "Approved",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"labor_amount": 100.0,
					"parts": json.dumps([
						{"item_code": p_code, "item_name": "PINV Arriving Part", "qty": 1.0, "rate": 60.0}
					]),
					"parts_total": 60.0,
					"total_amount": 160.0,
				}
			],
		}).insert(ignore_permissions=True)
		self.track(ro)
		self.assertEqual(ro.status, "Waiting on Parts")

		# Create supplier & Purchase Invoice with update_stock=1
		sup_name = f"{TEST_PREFIX}PINV_Sup_{frappe.generate_hash(length=4)}"
		ensure_supplier_and_link_to_item(sup_name, p_code)
		self.track(frappe.get_doc("Supplier", sup_name))

		self.assertTrue(get_default_warehouse(company))
		pinv = frappe.get_doc({
			"doctype": "Purchase Invoice",
			"company": company,
			"supplier": sup_name,
			"update_stock": 1,
			"items": [
				{
					"item_code": p_code,
					"qty": 2.0,
					"rate": 60.0,
					"expense_account": frappe.db.get_value("Company", company, "default_expense_account") or "Cost of Goods Sold - LEV",
					"cost_center": frappe.db.get_value("Company", company, "cost_center") or "Main - LEV",
				}
			],
		}).insert(ignore_permissions=True)
		pinv.submit()
		self.track(pinv)

		ro.reload()
		self.assertEqual(ro.status, "Authorized - In Progress")

	def test_stock_allocation_across_repair_orders(self):
		"""Verify that stock committed to an earlier active approved RO is deducted from available stock for later ROs."""
		company = self._get_company()
		customer = self.create_test_customer()
		vehicle1 = self.create_test_vehicle(customer=customer.name)
		vehicle2 = self.create_test_vehicle(customer=customer.name)

		p = quick_create_part(part_number=f"{TEST_PREFIX}ALLOC_P", part_name="Allocated Widget", unit_rate=80.0)
		p_code = p["item_code"]
		self.track(frappe.get_doc("Item", p_code))
		wh = get_default_warehouse(company)

		# 1. Receive exactly 1 unit into warehouse
		se1 = frappe.get_doc({
			"doctype": "Stock Entry",
			"stock_entry_type": "Material Receipt",
			"company": company,
			"items": [
				{
					"item_code": p_code,
					"qty": 1.0,
					"t_warehouse": wh,
					"basic_rate": 80.0,
				}
			],
		}).insert(ignore_permissions=True)
		se1.submit()
		self.track(se1)

		# 2. Create first Repair Order RO1 and approve it
		ro1 = frappe.get_doc({
			"doctype": "Repair Order",
			"company": company,
			"customer": customer.name,
			"vehicle": vehicle1.name,
			"odometer_in": 10000,
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Primary Service",
					"status": "Approved",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"labor_amount": 100.0,
					"parts": json.dumps([
						{"item_code": p_code, "item_name": "Allocated Widget", "qty": 1.0, "rate": 80.0, "warehouse": wh}
					]),
					"parts_total": 80.0,
					"total_amount": 180.0,
				}
			],
		}).insert(ignore_permissions=True)
		self.track(ro1)

		# RO1 should be in progress because 1 unit is available and allocated to it
		self.assertEqual(ro1.status, "Authorized - In Progress")
		stock_ro1 = get_item_available_stock(p_code, wh, ro1.name)
		self.assertEqual(stock_ro1["available_qty"], 1.0)
		self.assertEqual(stock_ro1["committed_qty"], 0.0)

		# 3. Create second Repair Order RO2 (initially in Estimating)
		ro2 = frappe.get_doc({
			"doctype": "Repair Order",
			"company": company,
			"customer": customer.name,
			"vehicle": vehicle2.name,
			"odometer_in": 12000,
			"approval_status": "Estimating",
			"services": [
				{
					"service_title": "Secondary Service",
					"status": "Estimating",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"labor_amount": 100.0,
					"parts": json.dumps([
						{"item_code": p_code, "item_name": "Allocated Widget", "qty": 1.0, "rate": 80.0, "warehouse": wh}
					]),
					"parts_total": 80.0,
					"total_amount": 180.0,
				}
			],
		}).insert(ignore_permissions=True)
		self.track(ro2)

		# For RO2, the single unit is already committed to RO1, so available is 0!
		stock_ro2 = get_item_available_stock(p_code, wh, ro2.name)
		self.assertEqual(stock_ro2["available_qty"], 0.0)
		self.assertEqual(stock_ro2["committed_qty"], 1.0)
		self.assertEqual(len(stock_ro2["committed_orders"]), 1)
		self.assertEqual(stock_ro2["committed_orders"][0]["repair_order"], ro1.name)

		# 4. When customer approves RO2, it must transition to 'Waiting on Parts'!
		ro2.approval_status = "Approved"
		ro2.save(ignore_permissions=True)
		self.assertEqual(ro2.status, "Waiting on Parts")

		# Check procurement data for RO2
		proc_data = get_repair_order_procurement_data(ro2.name)
		self.assertEqual(len(proc_data["parts"]), 1)
		self.assertEqual(proc_data["parts"][0]["is_deficit"], 1)
		self.assertEqual(proc_data["parts"][0]["stock_qty"], 0.0)
		self.assertEqual(proc_data["parts"][0]["committed_qty"], 1.0)

		# 5. Receive 1 more unit into stock (total actual = 2.0)
		se2 = frappe.get_doc({
			"doctype": "Stock Entry",
			"stock_entry_type": "Material Receipt",
			"company": company,
			"items": [
				{
					"item_code": p_code,
					"qty": 1.0,
					"t_warehouse": wh,
					"basic_rate": 80.0,
				}
			],
		}).insert(ignore_permissions=True)
		se2.submit()
		self.track(se2)

		# Trigger stock arrival hook
		on_stock_update_event(se2)

		# RO2 should now automatically advance to 'Authorized - In Progress'!
		ro2.reload()
		self.assertEqual(ro2.status, "Authorized - In Progress")

		# And stock check for RO2 now reports 1 available
		stock_ro2_after = get_item_available_stock(p_code, wh, ro2.name)
		self.assertEqual(stock_ro2_after["available_qty"], 1.0)

	def test_get_repair_order_parts_stock_endpoint(self):
		"""Verify get_repair_order_parts_stock endpoint returns live stock mapping for parts in an RO."""
		company = self._get_company()
		customer = self.create_test_customer()
		vehicle = self.create_test_vehicle(customer=customer.name)

		p1 = quick_create_part(part_number=f"{TEST_PREFIX}EP1", part_name="Endpoint Part 1", unit_rate=25.0)
		p2 = quick_create_part(part_number=f"{TEST_PREFIX}EP2", part_name="Endpoint Part 2", unit_rate=35.0)
		self.track(frappe.get_doc("Item", p1["item_code"]))
		self.track(frappe.get_doc("Item", p2["item_code"]))

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"company": company,
			"customer": customer.name,
			"vehicle": vehicle.name,
			"odometer_in": 15000,
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Dual Part Service",
					"status": "Approved",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"labor_amount": 100.0,
					"parts": json.dumps([
						{"item_code": p1["item_code"], "qty": 1.0, "rate": 25.0},
						{"item_code": p2["item_code"], "qty": 2.0, "rate": 35.0},
					]),
					"parts_total": 95.0,
					"total_amount": 195.0,
				}
			],
		}).insert(ignore_permissions=True)
		self.track(ro)

		res = get_repair_order_parts_stock(ro_name=ro.name)
		self.assertIn(p1["item_code"], res)
		self.assertIn(p2["item_code"], res)
		self.assertIn("available_qty", res[p1["item_code"]])
		self.assertIn("committed_qty", res[p1["item_code"]])

	def test_setup_does_not_seed_or_modify_erpnext_taxes(self):
		"""Verify setup_default_modes_of_payment seeds Debit / Interac without creating or altering any ERPNext tax records."""
		from ism.setup import setup_default_modes_of_payment

		company = self._get_company()

		savepoint = "test_setup_never_touches_taxes"
		frappe.db.savepoint(savepoint)
		try:
			for dt_name in ("Sales Taxes and Charges Template", "Purchase Taxes and Charges Template"):
				tbl = frappe.qb.DocType(dt_name)
				frappe.qb.update(tbl).set(tbl.disabled, 1).set(tbl.is_default, 0).where(
					tbl.company == company
				).run()

			frappe.db.delete("Tax Rule", {"company": company})
			frappe.db.set_single_value("Accounts Settings", "add_taxes_from_taxes_and_charges_template", 0)

			sales_before = frappe.db.count("Sales Taxes and Charges Template", {"company": company})
			purchase_before = frappe.db.count("Purchase Taxes and Charges Template", {"company": company})
			rules_before = frappe.db.count("Tax Rule", {"company": company})

			setup_default_modes_of_payment(only_if_missing=False)

			self.assertTrue(frappe.db.exists("Mode of Payment", "Debit / Interac"))
			self.assertEqual(
				frappe.db.count("Sales Taxes and Charges Template", {"company": company}),
				sales_before,
			)
			self.assertEqual(
				frappe.db.count("Purchase Taxes and Charges Template", {"company": company}),
				purchase_before,
			)
			self.assertEqual(
				frappe.db.count("Tax Rule", {"company": company}),
				rules_before,
			)
			self.assertEqual(
				frappe.db.get_single_value("Accounts Settings", "add_taxes_from_taxes_and_charges_template"),
				0,
			)

			# Also verify PO and standalone PI apply $0 tax when ERPNext has no Purchase Tax configured
			part_code = f"{TEST_PREFIX}NOTAX_PO_{frappe.generate_hash(length=5)}"
			self.create_test_item(part_code, is_stock_item=1, standard_rate=50.0)
			sup_name = f"{TEST_PREFIX}NoTaxSup_{frappe.generate_hash(length=4)}"

			po_res = submit_procurement_orders(
				parts_data=[{"item_code": part_code, "qty": 2, "supplier": sup_name, "rate": 40.0}],
				submit=True,
				company=company,
			)
			po = frappe.get_doc("Purchase Order", po_res["purchase_orders"][0])
			self.assertEqual(len(po.taxes), 0)
			self.assertEqual(flt(po.total_taxes_and_charges), 0.0)
			self.assertEqual(flt(po.grand_total), 80.0)

			pi_res = create_purchase_invoice(
				supplier=sup_name,
				parts_data=[{"item_code": part_code, "qty": 1, "rate": 40.0}],
				update_stock=False,
				company=company,
			)
			pi = frappe.get_doc("Purchase Invoice", pi_res["purchase_invoice"])
			self.assertEqual(len(pi.taxes), 0)
			self.assertEqual(flt(pi.total_taxes_and_charges), 0.0)
			self.assertEqual(flt(pi.grand_total), 40.0)
		finally:
			frappe.db.rollback(save_point=savepoint)
			frappe.clear_cache(doctype="Accounts Settings")

	def test_bulk_import_parts_structured_json(self):
		"""Verify bulk_import_parts accepts structured list[dict] and JSON string payloads with aliases, supplier linking, and error reporting."""
		pkg = quick_create_service_package(
			package_name=f"{TEST_PREFIX}StructImpPkg_{frappe.generate_hash(length=4)}",
		)
		pkg_name = pkg["name"]
		self.track(frappe.get_doc("Service Package", pkg_name))

		sup_name = f"{TEST_PREFIX}CatalogSup_{frappe.generate_hash(length=4)}"
		p1 = f"{TEST_PREFIX}STR1"
		p2 = f"{TEST_PREFIX}STR2"
		p3 = f"{TEST_PREFIX}STR3"

		payload = [
			{
				"part_number": p1,
				"part_name": "Front Brake Caliper Reman",
				"part_source": "OEM",
				"part_condition": "Reman",
				"unit_rate": 180.0,
				"valuation_rate": 110.0,
				"qty": 3,
				"oem_part_number": "1044621-00-B",
			},
			{
				"sku": p2,
				"description": "Aftermarket Rotor Kit",
				"source": "AFT",
				"condition": "New",
				"rate": 95.5,
				"cost": 55.0,
				"quantity": 2,
				"supplier_part_no": "SUP-ROT-02",
			},
			{
				"part_name": "Missing Part Number Row",
			},
		]

		res = bulk_import_parts(
			items=payload,
			service_package=pkg_name,
			supplier=sup_name,
		)
		self.track(frappe.get_doc("Supplier", sup_name))
		self.assertEqual(res["total_created"], 2)
		self.assertEqual(len(res["errors"]), 1)
		self.assertEqual(res["errors"][0]["index"], 3)

		code1 = f"OEM-{p1}-RCN"
		code2 = f"AFT-{p2}-NEW"
		it1 = frappe.get_doc("Item", code1)
		it2 = frappe.get_doc("Item", code2)
		self.track(it1)
		self.track(it2)

		self.assertEqual(it1.part_source, "OEM")
		self.assertEqual(it1.part_condition, "Reconditioned")
		self.assertEqual(flt(it1.standard_rate), 180.0)
		self.assertEqual(it2.part_source, "Aftermarket")
		self.assertEqual(flt(it2.valuation_rate), 55.0)
		self.assertIn(sup_name, [r.supplier for r in it2.supplier_items])
		sup_row = next(r for r in it2.supplier_items if r.supplier == sup_name)
		self.assertEqual(sup_row.supplier_part_no, "SUP-ROT-02")

		pkg_doc = frappe.get_doc("Service Package", pkg_name)
		pkg_row1 = next(r for r in pkg_doc.items if r.item_code == code1)
		pkg_row2 = next(r for r in pkg_doc.items if r.item_code == code2)
		self.assertEqual(flt(pkg_row1.qty), 3.0)
		self.assertEqual(pkg_row1.is_default, 1)
		self.assertEqual(flt(pkg_row2.qty), 2.0)

		# Also verify raw JSON string input works identically
		json_res = bulk_import_parts(
			items=json.dumps([
				{
					"part_number": p3,
					"part_name": "JSON String Part",
					"part_source": "OEM",
					"part_condition": "Used",
					"unit_rate": 60.0,
				}
			])
		)
		self.assertEqual(json_res["total_created"], 1)
		code3 = f"OEM-{p3}-USED"
		self.track(frappe.get_doc("Item", code3))
		self.assertEqual(json_res["created"][0]["item_code"], code3)
		self.assertEqual(json_res["created"][0]["part_condition"], "Used")

	def test_fifo_batch_allocation_parity_and_warehouse_isolation(self):
		"""Verify batched FIFO stock calculations match single-item functions, preserve FIFO ordering, and isolate warehouses."""
		company = self._get_company()
		customer = self.create_test_customer()
		v1 = self.create_test_vehicle(customer=customer.name)
		v2 = self.create_test_vehicle(customer=customer.name)
		v3 = self.create_test_vehicle(customer=customer.name)

		p1 = quick_create_part(part_number=f"{TEST_PREFIX}BATCH_P1", part_name="Batch Part 1", unit_rate=50.0)
		p2 = quick_create_part(part_number=f"{TEST_PREFIX}BATCH_P2", part_name="Batch Part 2", unit_rate=70.0)
		c1, c2 = p1["item_code"], p2["item_code"]
		self.track(frappe.get_doc("Item", c1))
		self.track(frappe.get_doc("Item", c2))

		wh1 = get_default_warehouse(company)
		parent_wh = frappe.db.get_value("Warehouse", {"company": company, "is_group": 1}, "name")
		wh2_doc = frappe.get_doc({
			"doctype": "Warehouse",
			"warehouse_name": f"{TEST_PREFIX}AltWH_{frappe.generate_hash(length=4)}",
			"company": company,
			"is_group": 0,
			**({"parent_warehouse": parent_wh} if parent_wh else {}),
		}).insert(ignore_permissions=True)
		self.track(wh2_doc)
		wh2 = wh2_doc.name

		for item_code, qty, target_wh in ((c1, 5.0, wh1), (c1, 10.0, wh2), (c2, 4.0, wh1)):
			se = frappe.get_doc({
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Receipt",
				"company": company,
				"items": [{"item_code": item_code, "qty": qty, "t_warehouse": target_wh, "basic_rate": 50.0}],
			}).insert(ignore_permissions=True)
			se.submit()
			self.track(se)

		ro1 = frappe.get_doc({
			"doctype": "Repair Order",
			"company": company,
			"customer": customer.name,
			"vehicle": v1.name,
			"odometer_in": 10000,
			"approval_status": "Partially Approved",
			"services": [
				{
					"service_title": "RO1 Approved Service",
					"status": "Approved",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"labor_amount": 100.0,
					"parts": json.dumps([
						{"item_code": c1, "qty": 2.0, "rate": 50.0, "warehouse": wh1},
						{"item_code": c2, "qty": 1.0, "rate": 70.0, "warehouse": wh1},
					]),
					"parts_total": 170.0,
					"total_amount": 270.0,
				},
				{
					"service_title": "RO1 Unapproved Estimating Service",
					"status": "Estimating",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"labor_amount": 100.0,
					"parts": json.dumps([
						{"item_code": c1, "qty": 99.0, "rate": 50.0, "warehouse": wh1},
					]),
					"parts_total": 4950.0,
					"total_amount": 5050.0,
				},
			],
		}).insert(ignore_permissions=True)
		self.track(ro1)

		ro2 = frappe.get_doc({
			"doctype": "Repair Order",
			"company": company,
			"customer": customer.name,
			"vehicle": v2.name,
			"odometer_in": 12000,
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "RO2 Approved Dual WH Service",
					"status": "Approved",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"labor_amount": 100.0,
					"parts": json.dumps([
						{"item_code": c1, "qty": 1.0, "rate": 50.0, "warehouse": wh1},
						{"item_code": c1, "qty": 2.0, "rate": 50.0, "warehouse": wh2},
					]),
					"parts_total": 150.0,
					"total_amount": 250.0,
				},
			],
		}).insert(ignore_permissions=True)
		self.track(ro2)

		ro_est = frappe.get_doc({
			"doctype": "Repair Order",
			"company": company,
			"customer": customer.name,
			"vehicle": v3.name,
			"odometer_in": 14000,
			"approval_status": "Estimating",
			"services": [
				{
					"service_title": "RO3 Estimating Service",
					"status": "Estimating",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"labor_amount": 100.0,
					"parts": json.dumps([
						{"item_code": c1, "qty": 1.0, "rate": 50.0},
						{"item_code": c2, "qty": 1.0, "rate": 70.0},
					]),
					"parts_total": 120.0,
					"total_amount": 220.0,
				},
			],
		}).insert(ignore_permissions=True)
		self.track(ro_est)

		# Ensure unapproved Estimating RO commits nothing to prior RO2, and RO2 only sees RO1
		ro2_batch = get_items_available_stock_batch([c1, c2], wh1, ro2.name)
		self.assertEqual(ro2_batch[c1]["committed_qty"], 2.0)
		self.assertEqual(ro2_batch[c1]["available_qty"], 3.0)
		self.assertEqual([o["repair_order"] for o in ro2_batch[c1]["committed_orders"]], [ro1.name])

		# Estimating RO sees RO1 + RO2 strictly ordered FIFO for wh1
		est_batch = get_items_available_stock_batch([c1, c2], wh1, ro_est.name)
		self.assertEqual(est_batch[c1]["actual_qty"], 5.0)
		self.assertEqual(est_batch[c1]["committed_qty"], 3.0)
		self.assertEqual(est_batch[c1]["available_qty"], 2.0)
		self.assertEqual([o["repair_order"] for o in est_batch[c1]["committed_orders"]], [ro1.name, ro2.name])
		self.assertEqual(est_batch[c2]["actual_qty"], 4.0)
		self.assertEqual(est_batch[c2]["committed_qty"], 1.0)
		self.assertEqual(est_batch[c2]["available_qty"], 3.0)

		# Parity check against single-item helpers and whitelisted endpoint
		ro_parts_stock = get_repair_order_parts_stock(ro_name=ro_est.name, items=[c1, c2], company=company)
		committed_batch = get_repair_order_committed_qty_batch([c1, c2], wh1, ro_est.name)
		for code in (c1, c2):
			single = get_item_available_stock(code, wh1, ro_est.name)
			single_committed = get_repair_order_committed_qty(code, wh1, ro_est.name)
			self.assertEqual(est_batch[code], single)
			self.assertEqual(ro_parts_stock[code], single)
			self.assertEqual(committed_batch[code], single_committed)

		# Warehouse 2 isolation check
		wh2_batch = get_items_available_stock_batch([c1], wh2, ro_est.name)
		self.assertEqual(wh2_batch[c1]["actual_qty"], 10.0)
		self.assertEqual(wh2_batch[c1]["committed_qty"], 2.0)
		self.assertEqual(wh2_batch[c1]["available_qty"], 8.0)

	def test_service_package_does_not_create_or_delete_items(self):
		"""Verify ServicePackage create, update, and delete never create, overwrite, or delete Item records."""
		pkg_name = f"{TEST_PREFIX}NoItemSvc_{frappe.generate_hash(length=4)}"
		quick_create_service_package(package_name=pkg_name)
		pkg = frappe.get_doc("Service Package", pkg_name)
		self.track(pkg)
		self.assertFalse(frappe.db.exists("Item", pkg_name))

		pkg.service_rate = 250.0
		pkg.save(ignore_permissions=True)
		self.assertFalse(frappe.db.exists("Item", pkg_name))

		# A pre-existing Item sharing the same name must neither be overwritten nor deleted on trash.
		existing_item_name = f"{TEST_PREFIX}KeepItem_{frappe.generate_hash(length=4)}"
		item_group = "Services" if frappe.db.exists("Item Group", "Services") else (
			frappe.db.get_value("Item Group", {"is_group": 0}, "name") or "All Item Groups"
		)
		stock_uom = frappe.db.get_value("UOM", {"name": ["in", ["Nos", "Unit", "Hour"]]}, "name") or "Nos"
		existing_item = frappe.get_doc({
			"doctype": "Item",
			"item_code": existing_item_name,
			"item_name": "Original Preexisting Item",
			"item_group": item_group,
			"is_stock_item": 0,
			"stock_uom": stock_uom,
			"standard_rate": 77.0,
			"description": "Original description",
		}).insert(ignore_permissions=True)
		self.track(existing_item)

		quick_create_service_package(package_name=existing_item_name)
		self.assertTrue(frappe.db.exists("Service Package", existing_item_name))

		existing_item.reload()
		self.assertEqual(existing_item.item_name, "Original Preexisting Item")
		self.assertEqual(float(existing_item.standard_rate), 77.0)

		frappe.delete_doc("Service Package", existing_item_name, ignore_permissions=True)
		self.assertFalse(frappe.db.exists("Service Package", existing_item_name))
		self.assertTrue(frappe.db.exists("Item", existing_item_name))

	def test_parts_endpoints_enforce_permissions_and_input_types(self):
		"""Verify whitelisted parts APIs reject unprivileged users and malformed filter dicts."""
		with self.assertRaises(frappe.ValidationError):
			get_component_alternates(item_code={"!=": ""})
		with self.assertRaises(frappe.ValidationError):
			search_service_packages(query={"!=": ""})
		with self.assertRaises(frappe.ValidationError):
			get_repair_order_procurement_data(docname={"!=": ""})

		orig_user = frappe.session.user
		try:
			frappe.set_user("Guest")
			calls = (
				lambda: quick_create_part(part_number="GUEST-PART"),
				lambda: bulk_import_parts(items=[{"part_number": "GUEST-BLK"}]),
				lambda: get_component_alternates(oem_part_number="1044321-00-J"),
				lambda: link_part_to_service_packages("GUEST-ITEM", ["GUEST-PKG"]),
				lambda: search_service_packages(query=""),
				lambda: quick_create_service_package(package_name="GUEST-PKG"),
				lambda: ensure_supplier_and_link_to_item("GUEST-SUP"),
				lambda: get_repair_order_parts_stock(items=["GUEST-ITEM"]),
				lambda: get_item_procurement_info("GUEST-ITEM"),
				lambda: get_repair_order_procurement_data("GUEST-RO"),
				lambda: submit_procurement_orders("GUEST-RO", [{"item_code": "GUEST-ITEM", "supplier": "S"}]),
				lambda: create_purchase_payment(purchase_order="GUEST-PO", payment_method="Cash"),
				lambda: create_purchase_invoice(supplier="GUEST-SUP", parts_data=[{"item_code": "GUEST-ITEM", "qty": 1}]),
				lambda: get_default_warehouse(),
			)
			for call in calls:
				with self.assertRaises(frappe.PermissionError):
					call()
		finally:
			frappe.set_user(orig_user)

	def test_get_items_stock_qty_map_logs_and_reraises_on_db_error(self):
		"""Verify _get_items_stock_qty_map logs and re-raises DB query errors instead of returning empty dict."""
		with (
			patch("ism.api.parts_stock.frappe.get_all", side_effect=RuntimeError("Simulated Bin query failure")),
			patch("frappe.log_error") as mock_log,
		):
			with self.assertRaises(RuntimeError):
				_get_items_stock_qty_map(["ERR-ITEM-001"])
			mock_log.assert_called_once()

	def test_zero_dollar_package_part_rate_preserved(self):
		"""Verify explicit $0.00 part rates are not clobbered by Item.standard_rate across package helpers and alternates."""
		item = self.create_test_item(
			item_code=f"{TEST_PREFIX}ZERO_RATE_ITEM",
			is_stock_item=0,
			standard_rate=95.0,
		)
		pkg_name = f"{TEST_PREFIX}Zero Rate Pkg"
		quick_create_service_package(package_name=pkg_name)
		self.track("Service Package", pkg_name)

		pkg = frappe.get_doc("Service Package", pkg_name)
		_attach_package_parts(pkg, [{"item_code": item.name, "qty": 1, "rate": 0.0, "slot_number": 1}])
		pkg.save(ignore_permissions=True)
		pkg.reload()
		self.assertEqual(len(pkg.items), 1)
		self.assertEqual(flt(pkg.items[0].rate), 0.0)

		pkg.items[0].rate = 45.0
		_upsert_part_row_on_package_doc(pkg, item, slot_number=1, qty=2, rate=0.0)
		pkg.save(ignore_permissions=True)
		pkg.reload()
		self.assertEqual(flt(pkg.items[0].rate), 0.0)

		pkg.items[0].rate = 45.0
		pkg.save(ignore_permissions=True)
		link_part_to_service_packages(item.name, [pkg.name], slot_number=1, qty=1, rate=0.0)
		pkg.reload()
		self.assertEqual(flt(pkg.items[0].rate), 0.0)

		alts = get_component_alternates(service_package=pkg.name, component_slot="Slot 1")
		match = next(a for a in alts if a["item_code"] == item.name)
		self.assertEqual(flt(match["rate"]), 0.0)

	def test_search_and_quick_create_service_packages_by_generation(self):
		"""Verify search_service_packages filters by generation and quick_create scopes across generations."""
		from ism.api.parts_catalog import search_service_packages
		from ism.setup import backfill_repair_vehicle_generations, backfill_service_package_models

		p_old = quick_create_service_package(
			package_name=f"{TEST_PREFIX}Scoped Wiper Service",
			correction_code="17100100",
			applicable_model="Model 3",
			applicable_generation="Model 3 Jun 2017 - Dec 2023",
			standard_labor_hours=0.3,
		)
		p_new = quick_create_service_package(
			package_name=f"{TEST_PREFIX}Scoped Wiper Service",
			correction_code="17100100",
			applicable_model="Model 3",
			applicable_generation="Model 3 Jan 2024",
			standard_labor_hours=0.5,
		)
		self.track("Service Package", p_old["name"])
		self.track("Service Package", p_new["name"])
		self.assertNotEqual(p_old["name"], p_new["name"])

		hits_old = search_service_packages(
			query="Scoped Wiper Service",
			applicable_model="Model 3",
			applicable_generation="Model 3 Jun 2017 - Dec 2023",
		)
		self.assertEqual([h["name"] for h in hits_old], [p_old["name"]])

		hits_highland = search_service_packages(query="Model 3 Jan 2024")
		self.assertIn(p_new["name"], [h["name"] for h in hits_highland])

		# Backfill populates multi-gen compatibility rows & Repair Vehicle generations
		cust = self.create_test_customer()
		veh = self.create_test_vehicle(
			vin="7SAXC1E60PF000777",
			customer=cust.name,
			model="Model X",
			model_year="2023",
			manufactured_month="06/23",
		)
		frappe.db.set_value(
			"Repair Vehicle",
			veh.name,
			{
				"vehicle_generation": None,
				"recommended_manual_url": "https://service.tesla.com/docs/ModelX/Palladium/ServiceManual/en-us/",
			},
			update_modified=False,
		)
		backfill_service_package_models()
		v_updated = backfill_repair_vehicle_generations()
		self.assertGreaterEqual(v_updated, 1)
		veh.reload()
		self.assertEqual(veh.vehicle_generation, "Model X Mar 2021 - May 2025")
		self.assertEqual(
			veh.recommended_manual_url,
			"https://service.tesla.com/docs/ModelX/ServiceManual/Palladium/en-us/",
		)

	def test_inventory_dimension_setup_and_storage_bin_crud(self):
		"""Verify setup_inventory_dimensions idempotency, validate_negative_stock=1, SLE index, and Storage Bin CRUD."""
		from ism.api.parts_stock import (
			create_bin_location,
			get_bin_dimension_meta,
			list_bin_locations,
			set_item_default_bin,
		)
		from ism.setup import SLE_BIN_INDEX_NAME, setup_inventory_dimensions

		dim_name_1 = setup_inventory_dimensions()
		dim_name_2 = setup_inventory_dimensions()
		self.assertEqual(dim_name_1, "Bin Location")
		self.assertEqual(dim_name_2, "Bin Location")

		dim_doc = frappe.get_doc("Inventory Dimension", "Bin Location")
		self.assertEqual(dim_doc.reference_document, "Storage Bin")
		self.assertEqual(int(dim_doc.validate_negative_stock), 1)
		if hasattr(dim_doc, "disabled"):
			self.assertEqual(int(dim_doc.disabled), 0)

		meta = get_bin_dimension_meta(use_cache=False)
		self.assertTrue(meta["enabled"])
		self.assertTrue(meta["validate_negative_stock"])
		self.assertTrue(frappe.db.has_column("Stock Ledger Entry", meta["sle_fieldname"]))

		idx_rows = frappe.db.sql(
			"SHOW INDEX FROM `tabStock Ledger Entry` WHERE Key_name = %s",
			(SLE_BIN_INDEX_NAME,),
		)
		self.assertTrue(idx_rows, f"Expected composite index {SLE_BIN_INDEX_NAME} on Stock Ledger Entry")

		wh = get_default_warehouse(self._get_company())
		suffix = frappe.generate_hash(length=5).upper()
		raw_code = f"  a2-{suffix.lower()}  "
		expected_code = f"A2-{suffix}"
		created_bin = create_bin_location(
			bin_code=raw_code,
			warehouse=wh,
			zone="Zone-A",
			aisle="A2",
			rack="R1",
			shelf="S3",
			bin_type="Standard",
			description="Suspension parts bin",
		)
		self.track("Storage Bin", created_bin["name"])
		self.assertEqual(created_bin["name"], expected_code)
		self.assertEqual(created_bin["bin_code"], expected_code)
		self.assertEqual(created_bin["warehouse"], wh)

		listed = list_bin_locations(warehouse=wh, zone="Zone-A", query=expected_code, include_stock=True)
		self.assertEqual(listed["count"], 1)
		self.assertEqual(listed["bins"][0]["bin_code"], expected_code)
		self.assertEqual(listed["bins"][0]["sku_count"], 0)
		self.assertEqual(flt(listed["bins"][0]["total_qty"]), 0.0)

		part_res = quick_create_part(
			part_number=f"BIN-QC-{suffix}",
			part_name="Binned Control Arm",
			default_bin_location=expected_code.lower(),
		)
		self.track("Item", part_res["item_code"])
		self.assertEqual(part_res["default_bin_location"], expected_code)
		self.assertEqual(
			frappe.db.get_value("Item", part_res["item_code"], "default_bin_location"),
			expected_code,
		)

		bulk_res = bulk_import_parts(
			items=[
				{
					"part_number": f"BIN-BLK-{suffix}",
					"part_name": "Bulk Binned Nut",
					"default_bin_location": expected_code,
				}
			]
		)
		self.assertEqual(bulk_res["total_created"], 1)
		bulk_code = bulk_res["created"][0]["item_code"]
		self.track("Item", bulk_code)
		self.assertEqual(
			frappe.db.get_value("Item", bulk_code, "default_bin_location"),
			expected_code,
		)

		cleared = set_item_default_bin(part_res["item_code"], bin_location=None)
		self.assertIsNone(cleared["default_bin_location"])
		self.assertFalse(frappe.db.get_value("Item", part_res["item_code"], "default_bin_location"))

	def test_bin_procurement_receiving_and_require_bin_guard(self):
		"""Verify PO receive (uniform, per-item, home fallback), require_bin_on_receive guard, and PI update_stock bin."""
		from ism.api.agent import receive_purchase_order
		from ism.api.parts_stock import create_bin_location, get_items_bin_stock_batch
		from ism.setup import setup_inventory_dimensions

		setup_inventory_dimensions()
		company = self._get_company()
		wh = get_default_warehouse(company)
		suffix = frappe.generate_hash(length=5).upper()

		bin_home = create_bin_location(bin_code=f"HM-{suffix}", warehouse=wh, zone="Z1")["bin_code"]
		bin_recv = create_bin_location(bin_code=f"RC-{suffix}", warehouse=wh, zone="Z1", bin_type="Receiving")["bin_code"]
		bin_over = create_bin_location(bin_code=f"OF-{suffix}", warehouse=wh, zone="Z2", bin_type="Overflow")["bin_code"]
		self.track("Storage Bin", bin_home)
		self.track("Storage Bin", bin_recv)
		self.track("Storage Bin", bin_over)

		p_home = quick_create_part(
			part_number=f"PRH-{suffix}",
			part_name="Home Bin Part",
			unit_rate=50.0,
			valuation_rate=30.0,
			default_bin_location=bin_home,
		)
		p_nobin = quick_create_part(
			part_number=f"PRN-{suffix}",
			part_name="No Default Bin Part",
			unit_rate=40.0,
			valuation_rate=20.0,
		)
		self.track("Item", p_home["item_code"])
		self.track("Item", p_nobin["item_code"])

		supplier = f"{TEST_PREFIX}BinSupplier_{suffix}"
		ensure_supplier_and_link_to_item(supplier, p_home["item_code"])
		ensure_supplier_and_link_to_item(supplier, p_nobin["item_code"])
		self.track("Supplier", supplier)

		# 1. PO receive with per-item bin_allocations + uniform fallback
		po1 = submit_procurement_orders(
			parts_data=[
				{"item_code": p_home["item_code"], "qty": 2, "rate": 30.0, "supplier": supplier},
				{"item_code": p_nobin["item_code"], "qty": 3, "rate": 20.0, "supplier": supplier},
			],
			submit=True,
			company=company,
		)
		po1_name = po1["purchase_orders"][0]
		self.track("Purchase Order", po1_name)

		rec1 = receive_purchase_order(
			purchase_order=po1_name,
			bin_location=bin_recv,
			bin_allocations={p_nobin["item_code"]: bin_over},
		)
		self.track("Purchase Receipt", rec1["data"]["purchase_receipt"])
		items_by_code = {row["item_code"]: row for row in rec1["data"]["items"]}
		self.assertEqual(items_by_code[p_home["item_code"]]["bin_location"], bin_recv)
		self.assertEqual(items_by_code[p_nobin["item_code"]]["bin_location"], bin_over)

		# 2. PO receive with no explicit bin -> Item.default_bin_location fallback + require_bin_on_receive guard
		po2 = submit_procurement_orders(
			parts_data=[{"item_code": p_nobin["item_code"], "qty": 1, "rate": 20.0, "supplier": supplier}],
			submit=True,
			company=company,
		)
		po2_name = po2["purchase_orders"][0]
		self.track("Purchase Order", po2_name)

		po3 = submit_procurement_orders(
			parts_data=[{"item_code": p_home["item_code"], "qty": 2, "rate": 30.0, "supplier": supplier}],
			submit=True,
			company=company,
		)
		po3_name = po3["purchase_orders"][0]
		self.track("Purchase Order", po3_name)

		orig_req_bin = frappe.db.get_single_value("ISM Settings", "require_bin_on_receive")
		try:
			frappe.db.set_single_value("ISM Settings", "require_bin_on_receive", 1)
			with self.assertRaises(frappe.MandatoryError):
				receive_purchase_order(purchase_order=po2_name)

			# Home bin fallback satisfies require_bin_on_receive=1 automatically
			rec3 = receive_purchase_order(purchase_order=po3_name)
			self.track("Purchase Receipt", rec3["data"]["purchase_receipt"])
			self.assertEqual(rec3["data"]["items"][0]["bin_location"], bin_home)
		finally:
			frappe.db.set_single_value("ISM Settings", "require_bin_on_receive", orig_req_bin or 0)

		# 3. Purchase Invoice with update_stock=True stamps SLE bin_location
		pi_res = create_purchase_invoice(
			supplier=supplier,
			parts_data=[{"item_code": p_home["item_code"], "qty": 1, "rate": 30.0}],
			update_stock=True,
			company=company,
			bin_location=bin_over,
		)
		self.track("Purchase Invoice", pi_res["purchase_invoice"])
		self.assertEqual(pi_res["items"][0]["bin_location"], bin_over)

		bin_stock = get_items_bin_stock_batch([p_home["item_code"], p_nobin["item_code"]], warehouse=wh)
		home_bins = {b["bin_location"]: b["qty"] for b in bin_stock[p_home["item_code"]]["bins"]}
		self.assertEqual(home_bins[bin_home], 2.0)
		self.assertEqual(home_bins[bin_recv], 2.0)
		self.assertEqual(home_bins[bin_over], 1.0)
		# Home bin is sorted first as primary_bin
		self.assertEqual(bin_stock[p_home["item_code"]]["primary_bin"], bin_home)
		self.assertTrue(bin_stock[p_home["item_code"]]["bins"][0]["is_default"])

	def test_bin_transfer_adjust_and_alternates_enrichment(self):
		"""Verify adjust_bin_stock, transfer_bin_stock, negative-bin guard, and bin enrichment on stock/alternates."""
		from ism.api.parts_stock import (
			adjust_bin_stock,
			create_bin_location,
			get_items_bin_stock_batch,
			list_bin_locations,
			transfer_bin_stock,
		)
		from ism.setup import setup_inventory_dimensions

		setup_inventory_dimensions()
		company = self._get_company()
		wh = get_default_warehouse(company)
		suffix = frappe.generate_hash(length=5).upper()

		bin_a = create_bin_location(bin_code=f"TA-{suffix}", warehouse=wh, zone="T-ZONE")["bin_code"]
		bin_b = create_bin_location(bin_code=f"TB-{suffix}", warehouse=wh, zone="T-ZONE", bin_type="Overflow")["bin_code"]
		self.track("Storage Bin", bin_a)
		self.track("Storage Bin", bin_b)

		oem_no = f"1044-BIN-{suffix}"
		part = quick_create_part(
			part_number=oem_no,
			part_name="Binned Link",
			oem_part_number=oem_no,
			unit_rate=90.0,
			valuation_rate=45.0,
			default_bin_location=bin_a,
		)
		code = part["item_code"]
		self.track("Item", code)

		# Receipt into bin_a using 'receipt' alias
		se_rec = adjust_bin_stock(
			purpose="receipt",
			items=[{"item_code": code, "qty": 4, "rate": 45.0}],
			bin_location=bin_a,
			warehouse=wh,
			reason="Initial bin putaway",
		)
		self.track("Stock Entry", se_rec["stock_entry"])
		self.assertEqual(se_rec["purpose"], "Material Receipt")

		# Transfer 1 from bin_a to bin_b (same warehouse)
		se_trf = transfer_bin_stock(
			from_bin=bin_a,
			to_bin=bin_b,
			item_code=code,
			qty=1,
			warehouse=wh,
			notes="Move overflow",
		)
		self.track("Stock Entry", se_trf["stock_entry"])
		self.assertEqual(se_trf["from_bin"], bin_a)
		self.assertEqual(se_trf["to_bin"], bin_b)

		# Over-transfer from bin_b (only 1 available) must fail
		with self.assertRaises(frappe.ValidationError):
			transfer_bin_stock(from_bin=bin_b, to_bin=bin_a, item_code=code, qty=2, warehouse=wh)

		# Same-bin transfer must fail
		with self.assertRaises(frappe.ValidationError):
			transfer_bin_stock(from_bin=bin_a, to_bin=bin_a, item_code=code, qty=1, warehouse=wh)

		# Issue 1 from bin_a using 'issue' alias
		se_iss = adjust_bin_stock(
			purpose="issue",
			items=[{"item_code": code, "qty": 1}],
			bin_location=bin_a,
			warehouse=wh,
			reason="Cycle count shrinkage",
		)
		self.track("Stock Entry", se_iss["stock_entry"])
		self.assertEqual(se_iss["purpose"], "Material Issue")

		# Verify balances: bin_a = 4 - 1 - 1 = 2, bin_b = 1
		snap = get_items_bin_stock_batch([code], warehouse=wh)[code]
		self.assertEqual(snap["primary_bin"], bin_a)
		self.assertEqual(snap["total_binned_qty"], 3.0)
		self.assertEqual({b["bin_location"]: b["qty"] for b in snap["bins"]}, {bin_a: 2.0, bin_b: 1.0})

		# Verify list_bin_locations(include_stock=True)
		listed = list_bin_locations(warehouse=wh, zone="T-ZONE", include_stock=True)
		by_bin = {b["bin_code"]: b for b in listed["bins"]}
		self.assertEqual(by_bin[bin_a]["total_qty"], 2.0)
		self.assertEqual(by_bin[bin_b]["total_qty"], 1.0)

		# Verify get_items_available_stock_batch & get_component_alternates bin enrichment
		avail = get_items_available_stock_batch([code], warehouse=wh)[code]
		self.assertEqual(avail["primary_bin"], bin_a)
		self.assertEqual(avail["default_bin_location"], bin_a)
		self.assertEqual(len(avail["bin_locations"]), 2)

		alts = get_component_alternates(oem_part_number=oem_no)
		match = next(a for a in alts if a["item_code"] == code)
		self.assertEqual(match["primary_bin"], bin_a)
		self.assertEqual(match["default_bin_location"], bin_a)
		self.assertEqual(len(match["bin_locations"]), 2)

	def test_get_repair_order_procurement_data_no_20_row_truncation(self):
		"""CH-612: Verify get_repair_order_procurement_data returns >20 stock parts without 20-row truncation."""
		company = self._get_company()
		customer = self.create_test_customer()
		vehicle = self.create_test_vehicle(customer=customer.name)
		tag = frappe.generate_hash(length=5)

		item_codes = []
		parts_json_rows = []
		for idx in range(25):
			code = f"{TEST_PREFIX}PROC25-{tag}-{idx:02d}"
			item = frappe.get_doc({
				"doctype": "Item",
				"item_code": code,
				"item_name": f"Bulk Proc Part {idx:02d}",
				"item_group": "All Item Groups",
				"stock_uom": "Nos",
				"is_stock_item": 1,
				"standard_rate": 10.0 + idx,
			}).insert(ignore_permissions=True)
			self.track(item)
			item_codes.append(code)
			parts_json_rows.append({"item_code": code, "item_name": item.item_name, "qty": 1.0, "rate": 10.0 + idx})

		ro = frappe.get_doc({
			"doctype": "Repair Order",
			"company": company,
			"customer": customer.name,
			"vehicle": vehicle.name,
			"odometer_in": 15000,
			"approval_status": "Approved",
			"services": [
				{
					"service_title": "Large Parts List Service",
					"status": "Approved",
					"labor_hours": 1.0,
					"labor_rate": 100.0,
					"labor_amount": 100.0,
					"parts": json.dumps(parts_json_rows),
					"parts_total": sum(r["rate"] for r in parts_json_rows),
					"total_amount": 100.0 + sum(r["rate"] for r in parts_json_rows),
				}
			],
		}).insert(ignore_permissions=True)
		self.track(ro)

		res = get_repair_order_procurement_data(ro.name)
		returned_codes = {p["item_code"] for p in res["parts"]}
		self.assertEqual(len(res["parts"]), 25)
		self.assertEqual(returned_codes, set(item_codes))

	def test_get_component_alternates_no_20_row_truncation(self):
		"""CH-612: Verify get_component_alternates returns and enriches >20 alternates without truncation."""
		tag = frappe.generate_hash(length=5)
		shared_oem = f"{TEST_PREFIX}OEM25-{tag}"
		item_codes = []
		for idx in range(25):
			code = f"{TEST_PREFIX}ALT25-{tag}-{idx:02d}"
			item = frappe.get_doc({
				"doctype": "Item",
				"item_code": code,
				"item_name": f"Alternate Part {idx:02d}",
				"item_group": "All Item Groups",
				"stock_uom": "Nos",
				"is_stock_item": 1,
				"oem_part_number": shared_oem,
				"part_source": "OEM" if idx % 2 == 0 else "Aftermarket",
				"part_condition": "New",
				"standard_rate": 25.0 + idx,
			}).insert(ignore_permissions=True)
			self.track(item)
			item_codes.append(code)

		alts = get_component_alternates(oem_part_number=shared_oem)
		self.assertEqual(len(alts), 25)
		self.assertEqual({a["item_code"] for a in alts}, set(item_codes))
		for alt in alts:
			self.assertIn(alt.get("part_source"), ("OEM", "Aftermarket"))
			self.assertEqual(alt.get("stock_uom"), "Nos")

	def test_purchase_uom_conversion_factor_resolution(self):
		"""CH-615: Verify PO and RFQ resolve non-stock UOM conversion_factor from Item.uoms and reject unconfigured UOMs."""
		company = self._get_company()
		tag = frappe.generate_hash(length=5)
		for uom_name in ("Box", "Pair"):
			if not frappe.db.exists("UOM", uom_name):
				uom_doc = frappe.get_doc({"doctype": "UOM", "uom_name": uom_name}).insert(ignore_permissions=True)
				self.track(uom_doc)

		item_code = f"{TEST_PREFIX}UOM-{tag}"
		item = frappe.get_doc({
			"doctype": "Item",
			"item_code": item_code,
			"item_name": "Boxed Fastener Kit",
			"item_group": "All Item Groups",
			"stock_uom": "Nos",
			"is_stock_item": 1,
			"standard_rate": 10.0,
			"uoms": [
				{"uom": "Nos", "conversion_factor": 1.0},
				{"uom": "Box", "conversion_factor": 12.0},
			],
		}).insert(ignore_permissions=True)
		self.track(item)

		sup = f"{TEST_PREFIX}UOM_Sup_{tag}"
		res = submit_procurement_orders(
			repair_order=None,
			parts_data=[
				{
					"item_code": item_code,
					"qty": 2,
					"rate": 100.0,
					"uom": "Box",
					"supplier": sup,
					"order_mode": "Purchase Order",
				},
				{
					"item_code": item_code,
					"qty": 3,
					"uom": "Box",
					"supplier": sup,
					"order_mode": "Request for Quotation",
				},
			],
			submit=False,
			company=company,
		)
		self.track("Supplier", sup)
		po = frappe.get_doc("Purchase Order", res["purchase_orders"][0])
		self.track(po)
		rfq = frappe.get_doc("Request for Quotation", res["rfqs"][0])
		self.track(rfq)

		self.assertEqual(po.items[0].uom, "Box")
		self.assertEqual(po.items[0].stock_uom, "Nos")
		self.assertAlmostEqual(flt(po.items[0].conversion_factor), 12.0, places=4)
		self.assertAlmostEqual(flt(po.items[0].stock_qty), 24.0, places=4)

		self.assertEqual(rfq.items[0].uom, "Box")
		self.assertEqual(rfq.items[0].stock_uom, "Nos")
		self.assertAlmostEqual(flt(rfq.items[0].conversion_factor), 12.0, places=4)
		self.assertAlmostEqual(flt(rfq.items[0].stock_qty), 36.0, places=4)

		# Unconfigured non-stock UOM must raise ValidationError for PO and RFQ
		with self.assertRaises(frappe.ValidationError):
			submit_procurement_orders(
				repair_order=None,
				parts_data=[
					{
						"item_code": item_code,
						"qty": 1,
						"rate": 20.0,
						"uom": "Pair",
						"supplier": sup,
						"order_mode": "Purchase Order",
					}
				],
				submit=False,
				company=company,
			)

		with self.assertRaises(frappe.ValidationError):
			submit_procurement_orders(
				repair_order=None,
				parts_data=[
					{
						"item_code": item_code,
						"qty": 1,
						"uom": "Pair",
						"supplier": sup,
						"order_mode": "Request for Quotation",
					}
				],
				submit=False,
				company=company,
			)

	def test_purchase_payment_and_invoice_acquire_row_locks(self):
		"""CH-613: Verify FOR UPDATE row locks are acquired before loading target docs in purchase payment and PO-backed invoice."""
		company = self._get_company()
		tag = frappe.generate_hash(length=5)
		part = quick_create_part(part_number=f"{TEST_PREFIX}LCK-{tag}", part_name="Lock Test Part", unit_rate=100.0)
		self.track(frappe.get_doc("Item", part["item_code"]))

		sup = f"{TEST_PREFIX}Lock_Sup_{tag}"
		po_res = submit_procurement_orders(
			repair_order=None,
			parts_data=[
				{
					"item_code": part["item_code"],
					"qty": 2,
					"rate": 100.0,
					"supplier": sup,
					"order_mode": "Purchase Order",
				}
			],
			submit=True,
			company=company,
		)
		self.track("Supplier", sup)
		po_name = po_res["purchase_orders"][0]
		self.track("Purchase Order", po_name)

		real_sql = frappe.db.sql
		real_get_doc = frappe.get_doc
		events = []

		def spy_sql(*args, **kwargs):
			query = args[0] if args else kwargs.get("query")
			values = args[1] if len(args) > 1 else kwargs.get("values")
			if isinstance(query, str) and "FOR UPDATE" in query:
				events.append(("lock", query, values))
			return real_sql(*args, **kwargs)

		def spy_get_doc(*args, **kwargs):
			if len(args) >= 2 and args[0] in ("Purchase Order", "Purchase Invoice"):
				events.append(("get_doc", args[0], args[1]))
			return real_get_doc(*args, **kwargs)

		# 1. PO-backed advance payment must lock Purchase Order before loading it
		events.clear()
		with patch.object(frappe.db, "sql", side_effect=spy_sql), patch.object(frappe, "get_doc", side_effect=spy_get_doc):
			pe_po = create_purchase_payment(purchase_order=po_name, payment_method="Cash", paid_amount=50.0)
		self.track("Payment Entry", pe_po["payment_entry"])
		lock_idx = next(
			(i for i, e in enumerate(events) if e[0] == "lock" and "`tabPurchase Order`" in e[1] and e[2] == (po_name,)),
			None,
		)
		get_idx = next(
			(i for i, e in enumerate(events) if e[0] == "get_doc" and e[1] == "Purchase Order" and e[2] == po_name),
			None,
		)
		self.assertIsNotNone(lock_idx, "Expected FOR UPDATE lock on Purchase Order in create_purchase_payment")
		self.assertIsNotNone(get_idx)
		self.assertLess(lock_idx, get_idx)

		# 2. PO-backed Purchase Invoice must lock Purchase Order before loading it
		events.clear()
		with patch.object(frappe.db, "sql", side_effect=spy_sql), patch.object(frappe, "get_doc", side_effect=spy_get_doc):
			pi_res = create_purchase_invoice(
				purchase_order=po_name,
				update_stock=False,
				attach_advances=True,
				bill_no=f"BILL-{tag}",
			)
		pi_name = pi_res["purchase_invoice"]
		self.track("Purchase Invoice", pi_name)
		lock_idx = next(
			(i for i, e in enumerate(events) if e[0] == "lock" and "`tabPurchase Order`" in e[1] and e[2] == (po_name,)),
			None,
		)
		get_idx = next(
			(i for i, e in enumerate(events) if e[0] == "get_doc" and e[1] == "Purchase Order" and e[2] == po_name),
			None,
		)
		self.assertIsNotNone(lock_idx, "Expected FOR UPDATE lock on Purchase Order in create_purchase_invoice")
		self.assertIsNotNone(get_idx)
		self.assertLess(lock_idx, get_idx)

		# 3. Purchase Invoice payment must lock Purchase Invoice before loading it
		events.clear()
		with patch.object(frappe.db, "sql", side_effect=spy_sql), patch.object(frappe, "get_doc", side_effect=spy_get_doc):
			pe_pi = create_purchase_payment(purchase_invoice=pi_name, payment_method="Cash")
		self.track("Payment Entry", pe_pi["payment_entry"])
		lock_idx = next(
			(i for i, e in enumerate(events) if e[0] == "lock" and "`tabPurchase Invoice`" in e[1] and e[2] == (pi_name,)),
			None,
		)
		get_idx = next(
			(i for i, e in enumerate(events) if e[0] == "get_doc" and e[1] == "Purchase Invoice" and e[2] == pi_name),
			None,
		)
		self.assertIsNotNone(lock_idx, "Expected FOR UPDATE lock on Purchase Invoice in create_purchase_payment")
		self.assertIsNotNone(get_idx)
		self.assertLess(lock_idx, get_idx)

		# 4. Simulated stale REPEATABLE READ get_doc snapshot must be overridden by FOR UPDATE current read
		def stale_get_doc(*args, **kwargs):
			doc = real_get_doc(*args, **kwargs)
			if len(args) >= 2 and args[0] == "Purchase Order" and args[1] == po_name:
				doc.advance_paid = 0.0
				doc.per_billed = 0.0
			elif len(args) >= 2 and args[0] == "Purchase Invoice" and args[1] == pi_name:
				doc.outstanding_amount = 100.0
			return doc

		# PO is already 100% billed in DB; even if get_doc returns stale per_billed=0, FOR UPDATE rejects it
		with patch.object(frappe, "get_doc", side_effect=stale_get_doc):
			with self.assertRaises(frappe.ValidationError):
				create_purchase_invoice(purchase_order=po_name, update_stock=False)
			with self.assertRaises(frappe.ValidationError):
				create_purchase_payment(purchase_order=po_name, payment_method="Cash", paid_amount=10.0)
			# PI is already fully paid (outstanding_amount=0) in DB; stale get_doc must still be rejected
			with self.assertRaises(frappe.ValidationError):
				create_purchase_payment(purchase_invoice=pi_name, payment_method="Cash", paid_amount=10.0)

	def test_bin_transfer_and_issue_lock_stock_and_use_current_read(self):
		"""CH-614: Verify transfer_bin_stock and Material Issue lock Bin/Item deterministically and read SLE with LOCK IN SHARE MODE."""
		from ism.api.parts_stock import (
			adjust_bin_stock,
			create_bin_location,
			get_items_bin_stock_batch,
			transfer_bin_stock,
		)
		from ism.setup import setup_inventory_dimensions

		setup_inventory_dimensions()
		company = self._get_company()
		wh = get_default_warehouse(company)
		suffix = frappe.generate_hash(length=5).upper()

		bin_a = create_bin_location(bin_code=f"LKA-{suffix}", warehouse=wh, zone="LK-ZONE")["bin_code"]
		bin_b = create_bin_location(bin_code=f"LKB-{suffix}", warehouse=wh, zone="LK-ZONE")["bin_code"]
		self.track("Storage Bin", bin_a)
		self.track("Storage Bin", bin_b)

		part_a = quick_create_part(
			part_number=f"{TEST_PREFIX}LKA-{suffix}",
			part_name="Lock Stock A",
			unit_rate=50.0,
			valuation_rate=25.0,
			default_bin_location=bin_a,
		)
		part_b = quick_create_part(
			part_number=f"{TEST_PREFIX}LKB-{suffix}",
			part_name="Lock Stock B",
			unit_rate=60.0,
			valuation_rate=30.0,
			default_bin_location=bin_a,
		)
		part_nobin = quick_create_part(
			part_number=f"{TEST_PREFIX}LKNB-{suffix}",
			part_name="Lock Stock No Bin",
			unit_rate=40.0,
			valuation_rate=20.0,
		)
		code_a, code_b, code_nobin = part_a["item_code"], part_b["item_code"], part_nobin["item_code"]
		self.track("Item", code_a)
		self.track("Item", code_b)
		self.track("Item", code_nobin)

		se_rec = adjust_bin_stock(
			purpose="receipt",
			items=[
				{"item_code": code_a, "qty": 3, "rate": 25.0},
				{"item_code": code_b, "qty": 3, "rate": 30.0},
			],
			bin_location=bin_a,
			warehouse=wh,
		)
		self.track("Stock Entry", se_rec["stock_entry"])

		real_sql = frappe.db.sql
		sql_log: list[tuple[str, object]] = []

		def spy_sql(*args, **kwargs):
			query = args[0] if args else kwargs.get("query")
			values = args[1] if len(args) > 1 else kwargs.get("values")
			if isinstance(query, str):
				sql_log.append((query, values))
			return real_sql(*args, **kwargs)

		# 1. transfer_bin_stock: locks tabBin in deterministic item_code ASC order before SLE current read
		sql_log.clear()
		with patch.object(frappe.db, "sql", side_effect=spy_sql):
			se_trf = transfer_bin_stock(
				from_bin=bin_a,
				to_bin=bin_b,
				items=[{"item_code": code_b, "qty": 1}, {"item_code": code_a, "qty": 1}],
				warehouse=wh,
			)
		self.track("Stock Entry", se_trf["stock_entry"])
		bin_lock_idx = next(
			(
				i
				for i, (q, v) in enumerate(sql_log)
				if "`tabBin`" in q and "ORDER BY item_code ASC" in q and "FOR UPDATE" in q and v == (tuple(sorted([code_a, code_b])), wh)
			),
			None,
		)
		sle_share_idx = next(
			(i for i, (q, _v) in enumerate(sql_log) if "`tabStock Ledger Entry`" in q and "LOCK IN SHARE MODE" in q),
			None,
		)
		self.assertIsNotNone(bin_lock_idx, "Expected deterministic FOR UPDATE lock on tabBin during transfer_bin_stock")
		self.assertIsNotNone(sle_share_idx, "Expected LOCK IN SHARE MODE on tabStock Ledger Entry during transfer_bin_stock")
		self.assertLess(bin_lock_idx, sle_share_idx)

		# 2. adjust_bin_stock (Material Issue): locks tabBin before SLE current read
		sql_log.clear()
		with patch.object(frappe.db, "sql", side_effect=spy_sql):
			se_iss = adjust_bin_stock(
				purpose="issue",
				items=[{"item_code": code_b, "qty": 1}, {"item_code": code_a, "qty": 1}],
				bin_location=bin_a,
				warehouse=wh,
			)
		self.track("Stock Entry", se_iss["stock_entry"])
		bin_lock_idx = next(
			(
				i
				for i, (q, v) in enumerate(sql_log)
				if "`tabBin`" in q and "ORDER BY item_code ASC" in q and "FOR UPDATE" in q and v == (tuple(sorted([code_a, code_b])), wh)
			),
			None,
		)
		sle_share_idx = next(
			(i for i, (q, _v) in enumerate(sql_log) if "`tabStock Ledger Entry`" in q and "LOCK IN SHARE MODE" in q),
			None,
		)
		self.assertIsNotNone(bin_lock_idx, "Expected deterministic FOR UPDATE lock on tabBin during Material Issue")
		self.assertIsNotNone(sle_share_idx, "Expected LOCK IN SHARE MODE on tabStock Ledger Entry during Material Issue")
		self.assertLess(bin_lock_idx, sle_share_idx)

		# 3. Missing Bin row falls back to locking tabItem in deterministic ORDER BY item_code ASC FOR UPDATE
		sql_log.clear()
		with patch.object(frappe.db, "sql", side_effect=spy_sql):
			with self.assertRaises(frappe.ValidationError):
				adjust_bin_stock(
					purpose="issue",
					items=[{"item_code": code_nobin, "qty": 1}],
					bin_location=bin_a,
					warehouse=wh,
				)
		self.assertTrue(
			any("`tabItem`" in q and "ORDER BY item_code ASC" in q and "FOR UPDATE" in q for q, _v in sql_log),
			"Expected fallback FOR UPDATE lock on tabItem when no tabBin row exists yet",
		)

		# 4. Direct get_items_bin_stock_batch(use_current_read=True) uses LOCK IN SHARE MODE on Bin and SLE
		sql_log.clear()
		with patch.object(frappe.db, "sql", side_effect=spy_sql):
			snap = get_items_bin_stock_batch([code_a], warehouse=wh, use_current_read=True)
		self.assertAlmostEqual(snap[code_a]["total_binned_qty"], 2.0, places=4)
		self.assertTrue(any("`tabBin`" in q and "LOCK IN SHARE MODE" in q for q, _v in sql_log))
		self.assertTrue(any("`tabStock Ledger Entry`" in q and "LOCK IN SHARE MODE" in q for q, _v in sql_log))

	def test_standalone_purchase_invoice_allows_item_read_only_user(self):
		"""CH-616: Standalone create_purchase_invoice skips optional Item supplier back-fill when user lacks Item write permission."""
		from frappe.model.document import Document

		company = self._get_company()
		tag = frappe.generate_hash(length=5)
		part = quick_create_part(part_number=f"{TEST_PREFIX}RO-{tag}", part_name="Item Read-Only Part", unit_rate=80.0)
		code = part["item_code"]
		self.track("Item", code)

		sup = f"{TEST_PREFIX}RO_Sup_{tag}"
		orig_has_permission = Document.has_permission

		def item_read_only_has_permission(doc_self, permtype="read", *args, **kwargs):
			if doc_self.doctype == "Item" and permtype == "write":
				return False
			return orig_has_permission(doc_self, permtype, *args, **kwargs)

		with patch.object(Document, "has_permission", new=item_read_only_has_permission):
			pi_res = create_purchase_invoice(
				supplier=sup,
				parts_data=[{"item_code": code, "qty": 1, "rate": 65.0, "supplier_part_no": f"SP-{tag}"}],
				update_stock=False,
				company=company,
				bill_no=f"RO-BILL-{tag}",
			)

		self.track("Supplier", sup)
		self.track("Purchase Invoice", pi_res["purchase_invoice"])
		self.assertEqual(pi_res["docstatus"], 1)
		self.assertEqual(pi_res["supplier"], sup)

		item_doc = frappe.get_doc("Item", code)
		linked_suppliers = [r.supplier for r in (item_doc.get("supplier_items") or [])]
		self.assertNotIn(sup, linked_suppliers)

	def test_po_backed_purchase_invoice_override_allocates_across_duplicate_item_lines(self):
		"""CH-617: PO-backed parts_data override allocates qty sequentially across duplicate PO lines and drops excess rows."""
		company = self._get_company()
		wh = get_default_warehouse(company)
		tag = frappe.generate_hash(length=5)

		part_dup = quick_create_part(part_number=f"{TEST_PREFIX}DUP-{tag}", part_name="Dup PO Part", unit_rate=40.0)
		part_other = quick_create_part(part_number=f"{TEST_PREFIX}OTH-{tag}", part_name="Other PO Part", unit_rate=25.0)
		code_dup, code_other = part_dup["item_code"], part_other["item_code"]
		self.track("Item", code_dup)
		self.track("Item", code_other)

		sup = f"{TEST_PREFIX}Dup_Sup_{tag}"
		ensure_supplier_and_link_to_item(supplier_name=sup, item_code=code_dup)
		self.track("Supplier", sup)

		def _make_dup_po(qty1: float, qty2: float):
			po = frappe.new_doc("Purchase Order")
			po.company = company
			po.supplier = sup
			po.schedule_date = frappe.utils.today()
			po.append("items", {"item_code": code_dup, "qty": qty1, "rate": 40.0, "warehouse": wh, "schedule_date": frappe.utils.today()})
			po.append("items", {"item_code": code_dup, "qty": qty2, "rate": 40.0, "warehouse": wh, "schedule_date": frappe.utils.today()})
			po.append("items", {"item_code": code_other, "qty": 1, "rate": 25.0, "warehouse": wh, "schedule_date": frappe.utils.today()})
			po.insert()
			po.submit()
			self.track(po)
			return po

		# Case 1: Override qty=3 spans line 1 (cap 2) + line 2 (1 of 3); total billed qty must be 3 (not 6)
		po1 = _make_dup_po(2, 3)
		pi1_res = create_purchase_invoice(
			purchase_order=po1.name,
			parts_data=[{"item_code": code_dup, "qty": 3, "rate": 40.0}],
			update_stock=False,
			bill_no=f"DUP1-{tag}",
		)
		self.track("Purchase Invoice", pi1_res["purchase_invoice"])
		self.assertEqual(len(pi1_res["items"]), 2)
		self.assertEqual([r["qty"] for r in pi1_res["items"]], [2.0, 1.0])
		self.assertEqual([r["rate"] for r in pi1_res["items"]], [40.0, 40.0])
		self.assertTrue(all(r["item_code"] == code_dup for r in pi1_res["items"]))

		# Case 2: Override qty=2 fits entirely in line 1 (cap 3); excess second line must be dropped
		po2 = _make_dup_po(3, 4)
		pi2_res = create_purchase_invoice(
			purchase_order=po2.name,
			parts_data=[{"item_code": code_dup, "qty": 2}],
			update_stock=False,
			bill_no=f"DUP2-{tag}",
		)
		self.track("Purchase Invoice", pi2_res["purchase_invoice"])
		self.assertEqual(len(pi2_res["items"]), 1)
		self.assertEqual(pi2_res["items"][0]["qty"], 2.0)

		# Case 3: Override qty exceeding total remaining PO qty must raise ValidationError
		with self.assertRaises(frappe.ValidationError):
			create_purchase_invoice(
				purchase_order=po2.name,
				parts_data=[{"item_code": code_dup, "qty": 10}],
				update_stock=False,
				bill_no=f"DUP3-{tag}",
			)

	def _create_user_with_roles(
		self,
		prefix: str,
		roles: list[str],
		*,
		link_employee: bool = False,
	) -> tuple[str, str | None]:
		email = f"{TEST_PREFIX}{prefix}_{frappe.generate_hash(length=6)}@example.test".lower()
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": prefix,
				"enabled": 1,
				"user_type": "System User",
				"roles": [{"role": role} for role in roles],
			}
		).insert(ignore_permissions=True)
		self.track(user)

		emp_name: str | None = None
		if link_employee:
			emp = frappe.get_doc(
				{
					"doctype": "Employee",
					"first_name": f"Tech {prefix}",
					"employee_name": f"Tech {prefix}",
					"status": "Active",
					"designation": "Technician",
					"company": self._get_company(),
					"gender": "Male",
					"date_of_birth": "1990-01-01",
					"date_of_joining": "2020-01-01",
					"user_id": email,
				}
			).insert(ignore_permissions=True)
			self.track(emp)
			emp_name = emp.name
		return email, emp_name

	def _create_approved_ro_with_part(
		self,
		item_code: str,
		*,
		qty: float = 1.0,
		rate: float = 150.0,
		assigned_technician: str | None = None,
	):
		customer = self.create_test_customer()
		vehicle = self.create_test_vehicle(customer=customer.name, model="Model 3", model_year=2023)
		ro = frappe.get_doc(
			{
				"doctype": "Repair Order",
				"customer": customer.name,
				"vehicle": vehicle.name,
				"company": self._get_company(),
				"odometer_in": 25000,
				"status": "Authorized - In Progress",
				"approval_status": "Approved",
				"services": [
					{
						"service_name": "Control Arm Replacement",
						"status": "Approved",
						"assigned_technician": assigned_technician,
						"labor_hours": 1.0,
						"labor_rate": 150.0,
						"parts": json.dumps(
							[
								{
									"item_code": item_code,
									"item_name": item_code,
									"qty": qty,
									"rate": rate,
								}
							]
						),
					}
				],
			}
		).insert(ignore_permissions=True)
		self.track(ro)
		return ro

	def test_ch950_technician_blocked_from_procurement_info_and_quick_create(self):
		"""CH-950: Both pure ISM Technician and (ISM Technician, Maintenance User) are blocked from procurement and catalog writes."""
		from ism.api import parts_procurement

		tag = frappe.generate_hash(length=5)
		part_num = f"{TEST_PREFIX}CH950-{tag}"
		part = quick_create_part(
			part_number=part_num,
			part_name="CH950 Priced Part",
			part_source="OEM",
			part_condition="New",
			unit_rate=245.0,
			valuation_rate=135.0,
		)
		item_code = part["item_code"]
		self.track("Item", item_code)
		frappe.db.set_value("Item", item_code, "last_purchase_rate", 130.0)

		sup_name = f"{TEST_PREFIX}CH950_Sup_{tag}"
		ensure_supplier_and_link_to_item(supplier_name=sup_name, item_code=item_code)
		self.track("Supplier", sup_name)

		pkg_name = f"{TEST_PREFIX}CH950_Pkg_{tag}"
		quick_create_service_package(
			package_name=pkg_name,
			standard_labor_hours=1.5,
			hourly_rate=160.0,
		)
		self.track("Service Package", pkg_name)

		personas = [
			("tech_pure", ["ISM Technician"]),
			("tech_maint", ["ISM Technician", "Maintenance User"]),
		]
		orig_user = frappe.session.user
		try:
			for prefix, roles in personas:
				frappe.set_user("Administrator")
				email, emp_name = self._create_user_with_roles(prefix, roles, link_employee=True)
				ro = self._create_approved_ro_with_part(item_code, assigned_technician=emp_name)

				frappe.set_user(email)
				blocked_calls = (
					lambda: get_item_procurement_info(item_code),
					lambda: parts_procurement.get_item_procurement_info(item_code),
					lambda: get_repair_order_procurement_data(ro.name),
					lambda: parts_procurement.get_repair_order_procurement_data(ro.name),
					lambda: ensure_supplier_and_link_to_item(f"{TEST_PREFIX}NEW_SUP_{tag}", item_code=item_code),
					lambda: quick_create_part(part_number=part_num, unit_rate=0, valuation_rate=0),
					lambda: quick_create_part(part_number=f"{TEST_PREFIX}NEW_{prefix}_{tag}", unit_rate=0),
					lambda: quick_create_service_package(package_name=pkg_name),
					lambda: quick_create_service_package(package_name=f"{TEST_PREFIX}NEW_PKG_{prefix}_{tag}"),
					lambda: link_part_to_service_packages(item_code, [pkg_name]),
					lambda: bulk_import_parts(items=[{"part_number": f"{TEST_PREFIX}BLK_{prefix}_{tag}"}]),
				)
				for call in blocked_calls:
					with self.assertRaises(frappe.PermissionError):
						call()
		finally:
			frappe.set_user(orig_user)

	def test_ch950_technician_zero_pricing_in_catalog_search_and_alternates(self):
		"""CH-950: Isolated technicians receive technical catalog/alternate metadata with zero pricing keys."""
		forbidden_keys = frozenset(
			{
				"hourly_rate",
				"service_rate",
				"rate",
				"valuation_rate",
				"last_purchase_rate",
				"standard_rate",
			}
		)
		tag = frappe.generate_hash(length=5)
		oem_num = f"{TEST_PREFIX}OEM950-{tag}"
		part = quick_create_part(
			part_number=oem_num,
			part_name="CH950 Alternate Arm",
			part_source="OEM",
			part_condition="New",
			unit_rate=210.0,
			valuation_rate=115.0,
		)
		item_code = part["item_code"]
		self.track("Item", item_code)

		pkg_name = f"{TEST_PREFIX}CH950_SearchPkg_{tag}"
		quick_create_service_package(
			package_name=pkg_name,
			applicable_model="Model 3",
			standard_labor_hours=1.2,
			hourly_rate=175.0,
		)
		self.track("Service Package", pkg_name)
		link_part_to_service_packages(item_code, [pkg_name], slot_number=1, qty=1, rate=210.0)

		personas = [
			("tech_pure_cat", ["ISM Technician"]),
			("tech_maint_cat", ["ISM Technician", "Maintenance User"]),
		]
		orig_user = frappe.session.user
		try:
			for prefix, roles in personas:
				frappe.set_user("Administrator")
				email, _emp = self._create_user_with_roles(prefix, roles, link_employee=False)
				frappe.set_user(email)

				pkg_rows = search_service_packages(query=pkg_name)
				self.assertTrue(any(row["name"] == pkg_name for row in pkg_rows))
				for row in pkg_rows:
					self.assertEqual(forbidden_keys.intersection(row.keys()), set())

				if frappe.has_permission("Item", "read"):
					for alt_rows in (
						get_component_alternates(service_package=pkg_name, component_slot="Slot 1"),
						get_component_alternates(oem_part_number=oem_num),
						get_component_alternates(item_code=item_code),
					):
						self.assertTrue(any(row["item_code"] == item_code for row in alt_rows))
						for row in alt_rows:
							self.assertEqual(forbidden_keys.intersection(row.keys()), set())
				else:
					with self.assertRaises(frappe.PermissionError):
						get_component_alternates(item_code=item_code)
		finally:
			frappe.set_user(orig_user)

	def test_ch950_non_tech_read_only_user_cannot_probe_quick_create_or_procurement(self):
		"""CH-950: Non-tech read-only user cannot probe quick_create/procurement; authorized buyer retains full data."""
		tag = frappe.generate_hash(length=5)
		part_num = f"{TEST_PREFIX}RO950-{tag}"
		part = quick_create_part(
			part_number=part_num,
			part_name="CH950 Buyer Part",
			part_source="OEM",
			part_condition="New",
			unit_rate=185.0,
			valuation_rate=95.0,
		)
		item_code = part["item_code"]
		self.track("Item", item_code)
		frappe.db.set_value("Item", item_code, "last_purchase_rate", 92.0)

		sup_name = f"{TEST_PREFIX}Buyer_Sup_{tag}"
		ensure_supplier_and_link_to_item(supplier_name=sup_name, item_code=item_code)
		self.track("Supplier", sup_name)

		pkg_name = f"{TEST_PREFIX}Buyer_Pkg_{tag}"
		quick_create_service_package(package_name=pkg_name, standard_labor_hours=1.0, hourly_rate=155.0)
		self.track("Service Package", pkg_name)
		ro = self._create_approved_ro_with_part(item_code, rate=185.0)

		ro_user, _ = self._create_user_with_roles("readonly_item", ["Sales User"])
		buyer_user, _ = self._create_user_with_roles("buyer_ctrl", ["Purchase User", "Stock User", "ISM Manager"])

		orig_user = frappe.session.user
		try:
			frappe.set_user(ro_user)
			with self.assertRaises(frappe.PermissionError):
				get_item_procurement_info(item_code)
			with self.assertRaises(frappe.PermissionError):
				get_repair_order_procurement_data(ro.name)
			with self.assertRaises(frappe.PermissionError):
				quick_create_part(part_number=part_num, unit_rate=0, valuation_rate=0)

			frappe.set_user(buyer_user)
			proc_info = get_item_procurement_info(item_code)
			self.assertEqual(proc_info["default_supplier"], sup_name)
			self.assertIn(sup_name, proc_info["known_suppliers"])
			self.assertEqual(flt(proc_info["rate"]), 92.0)

			ro_proc = get_repair_order_procurement_data(ro.name)
			self.assertEqual(len(ro_proc["parts"]), 1)
			self.assertEqual(ro_proc["parts"][0]["default_supplier"], sup_name)
			self.assertEqual(flt(ro_proc["parts"][0]["rate"]), 185.0)

			pkg_rows = search_service_packages(query=pkg_name)
			matched_pkg = next(row for row in pkg_rows if row["name"] == pkg_name)
			self.assertEqual(flt(matched_pkg["hourly_rate"]), 155.0)
			self.assertEqual(flt(matched_pkg["service_rate"]), 155.0)
		finally:
			frappe.set_user(orig_user)

	def test_ch951_technician_committed_orders_redacted_while_preserving_fifo_math(self):
		"""CH-951: Isolated technicians get accurate FIFO committed_qty/available_qty without unassigned RO IDs."""
		tag = frappe.generate_hash(length=5)
		company = self._get_company()
		wh = get_default_warehouse(company)
		part = quick_create_part(
			part_number=f"{TEST_PREFIX}CH951-{tag}",
			part_name="CH951 FIFO Part",
			unit_rate=80.0,
		)
		item_code = part["item_code"]
		self.track("Item", item_code)

		# Stock 5 units into default warehouse
		se = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Receipt",
				"company": company,
				"to_warehouse": wh,
				"items": [
					{
						"item_code": item_code,
						"qty": 5,
						"t_warehouse": wh,
						"basic_rate": 50.0,
					}
				],
			}
		).insert(ignore_permissions=True)
		se.submit()
		self.track(se)

		tech_email, tech_emp = self._create_user_with_roles(
			"tech_fifo",
			["ISM Technician", "Maintenance User"],
			link_employee=True,
		)
		_other_email, other_emp = self._create_user_with_roles(
			"other_fifo",
			["ISM Technician"],
			link_employee=True,
		)

		ro_own_prior = self._create_approved_ro_with_part(item_code, qty=1.0, assigned_technician=tech_emp)
		ro_other_prior = self._create_approved_ro_with_part(item_code, qty=2.0, assigned_technician=other_emp)
		ro_target = self._create_approved_ro_with_part(item_code, qty=1.0, assigned_technician=tech_emp)

		# Admin sees both prior RO commitments
		admin_stock = get_repair_order_parts_stock(ro_name=ro_target.name)[item_code]
		self.assertEqual(flt(admin_stock["committed_qty"]), 3.0)
		self.assertEqual(flt(admin_stock["available_qty"]), 2.0)
		admin_ro_ids = {entry["repair_order"] for entry in admin_stock["committed_orders"]}
		self.assertIn(ro_own_prior.name, admin_ro_ids)
		self.assertIn(ro_other_prior.name, admin_ro_ids)

		# Isolated technician preserves aggregate FIFO math but never sees unassigned RO ID
		orig_user = frappe.session.user
		try:
			frappe.set_user(tech_email)
			tech_stock = get_repair_order_parts_stock(ro_name=ro_target.name)[item_code]
			self.assertEqual(flt(tech_stock["committed_qty"]), 3.0)
			self.assertEqual(flt(tech_stock["available_qty"]), 2.0)
			tech_ro_ids = {entry["repair_order"] for entry in tech_stock["committed_orders"]}
			self.assertIn(ro_own_prior.name, tech_ro_ids)
			self.assertNotIn(ro_other_prior.name, tech_ro_ids)
		finally:
			frappe.set_user(orig_user)











