# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

import frappe
from frappe.utils import today

from ism.api.agent import (
	book_appointment,
	checkout_repair_order,
	create_quote,
	create_shop_action_item,
	get_cockpit_snapshot,
	get_pnl_digest_inputs,
	import_supplier_catalog,
	list_shop_action_items,
	publish_health_snapshot,
	send_quote_for_approval,
	submit_procurement_orders,
	sync_action_item_state,
	update_job_status,
)
from ism.scheduling.time_utils import invalidate_shop_settings_cache
from ism.tests.base import ISMTestCase, TEST_PREFIX


class TestMonitoringCockpit(ISMTestCase):
	"""Integration tests for monitoring cockpit snapshots, P&L digest, synced action state, and health scores."""

	def setUp(self):
		super().setUp()
		self.manifest = self.get_manifest()
		self.customer = self.manifest.resolve("customers.retail_1")
		self.vehicle_vin = self.manifest.resolve("vehicles.veh_model3_liam")
		frappe.db.set_single_value("ISM Settings", "holiday_list", None)
		invalidate_shop_settings_cache()

	def tearDown(self):
		try:
			super().tearDown()
		finally:
			invalidate_shop_settings_cache()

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

	def test_health_snapshot_permissions_bounds_and_delta(self):
		"""Verify Shop Health Snapshot validation, score delta, role split, and Guest isolation."""
		first = publish_health_snapshot(
			metric_key=f"{TEST_PREFIX}pnl_health",
			score=72,
			verdict="Slightly soft ELR",
			period_date=today(),
			report_url="/app/query-report/Profit%20and%20Loss%20Statement",
			details={"elr": 132.0},
		)
		self.assertTrue(first["success"])
		self.track("Shop Health Snapshot", first["data"]["name"])
		self.assertEqual(first["data"]["grade"], "Watch")
		self.assertIsNone(first["data"]["delta"])

		second = publish_health_snapshot(
			metric_key=f"{TEST_PREFIX}pnl_health",
			score=84,
			verdict="Recovered margin and ELR",
			period_date=today(),
		)
		self.assertTrue(second["success"])
		self.track("Shop Health Snapshot", second["data"]["name"])
		self.assertEqual(second["data"]["grade"], "Healthy")
		self.assertEqual(second["data"]["previous_score"], 72)
		self.assertEqual(second["data"]["delta"], 12)

		for bad_score in (-1, 101, True, "abc"):
			with self.assertRaises(frappe.ValidationError):
				publish_health_snapshot(
					metric_key=f"{TEST_PREFIX}bad",
					score=bad_score,
					verdict="Invalid score",
				)

		advisor = self._create_user_with_role("test_mon_adv", "ISM Service Advisor")
		tech = self._create_user_with_role("test_mon_tech", "ISM Technician")
		prev_user = frappe.session.user
		try:
			frappe.set_user(advisor)
			adv_res = publish_health_snapshot(
				metric_key=f"{TEST_PREFIX}adv_metric",
				score=81,
				verdict="Advisor can publish snapshot",
			)
			self.assertTrue(adv_res["success"])
			self.track("Shop Health Snapshot", adv_res["data"]["name"])

			frappe.set_user(tech)
			self.assertTrue(frappe.has_permission("Shop Health Snapshot", "read"))
			with self.assertRaises(frappe.PermissionError):
				publish_health_snapshot(
					metric_key=f"{TEST_PREFIX}tech_metric",
					score=50,
					verdict="Tech cannot publish",
				)

			frappe.set_user("Guest")
			for fn in (
				lambda: get_cockpit_snapshot(),
				lambda: get_pnl_digest_inputs(),
				lambda: publish_health_snapshot(metric_key="k", score=50, verdict="v"),
				lambda: sync_action_item_state(dedup_key="k", action="snooze"),
			):
				with self.assertRaises(frappe.PermissionError):
					fn()
		finally:
			frappe.set_user(prev_user)

	def test_action_item_dedup_upsert_sync_and_type_guards(self):
		"""Verify idempotent dedup_key upsert, snooze/dismiss/reopen transitions, and ValidationError guards."""
		d_key = f"{TEST_PREFIX}pnl_anomaly:2026-11-17"
		r1 = create_shop_action_item(
			title=f"{TEST_PREFIX}Margin Drop Alert",
			category="Analytics Threshold",
			priority="Medium",
			dedup_key=d_key,
			source="Agent",
		)
		self.assertTrue(r1["success"])
		sai_name = r1["data"]["name"]
		self.track("Shop Action Item", sai_name)
		self.assertEqual(r1["data"]["dedup_key"], d_key)
		self.assertEqual(r1["data"]["source"], "Agent")

		# Second call with same dedup_key upserts existing Open item instead of creating a duplicate
		r2 = create_shop_action_item(
			title=f"{TEST_PREFIX}Margin Drop Escalated",
			category="Analytics Threshold",
			priority="Critical",
			dedup_key=d_key,
			source="Agent",
		)
		self.assertEqual(r2["data"]["name"], sai_name)
		self.assertEqual(r2["data"]["priority"], "Critical")

		snooze_res = sync_action_item_state(
			dedup_key=f"{TEST_PREFIX}quote_needed:RO-999",
			action="snooze",
			snooze_minutes=90,
			title=f"{TEST_PREFIX}Snoozed Quote",
		)
		self.assertTrue(snooze_res["success"])
		self.track("Shop Action Item", snooze_res["data"]["name"])
		self.assertEqual(snooze_res["data"]["source"], "Agent")
		self.assertTrue(bool(snooze_res["data"]["snoozed_until"]))

		dismiss_res = sync_action_item_state(
			dedup_key=d_key,
			action="dismiss",
			notes="Reviewed by manager",
		)
		self.assertEqual(dismiss_res["data"]["status"], "Dismissed")

		reopen_res = sync_action_item_state(dedup_key=d_key, action="reopen")
		self.assertEqual(reopen_res["data"]["status"], "Open")
		self.assertIsNone(reopen_res["data"]["snoozed_until"])

		listed = list_shop_action_items(status="Open", limit=50)
		matching = [it for it in listed["data"]["items"] if it["name"] == sai_name]
		self.assertEqual(len(matching), 1)
		self.assertEqual(matching[0]["dedup_key"], d_key)

		for fn in (
			lambda: get_cockpit_snapshot(date={"!=": ""}),
			lambda: get_pnl_digest_inputs(from_date={"!=": ""}),
			lambda: publish_health_snapshot(metric_key={"!=": ""}, score=50, verdict="v"),
			lambda: sync_action_item_state(dedup_key={"!=": ""}, action="snooze"),
			lambda: sync_action_item_state(dedup_key="x", action="invalid_action"),
		):
			with self.assertRaises(frappe.ValidationError):
				fn()

	def test_cockpit_snapshot_live_ro_and_po_deficit_clearing(self):
		"""Verify get_cockpit_snapshot batches RO states, FIFO deficits, and open PO coverage accurately."""
		sup_name = f"{TEST_PREFIX}Cockpit Parts Sup"
		cat = import_supplier_catalog(
			raw_text="CKP-PAD-01 | Cockpit Brake Pad Set | OEM | New | 180.00 | 95.00 | 0 | A | 1044621-00-A",
			supplier=sup_name,
			default_source="OEM",
			default_condition="New",
		)
		self.track("Supplier", sup_name)
		item_code = cat["data"]["created"][0]["item_code"]
		self.track("Item", item_code)

		q = create_quote(
			customer_name=self.customer,
			vehicle_identifier=self.vehicle_vin,
			odometer_in=43100,
			services=[{
				"service_title": "Cockpit Pad Replacement",
				"labor_hours": 1.0,
				"parts": [{"item_code": item_code, "qty": 1.0, "rate": 180.0}],
			}],
		)
		ro_name = q["data"]["name"]
		self.track("Repair Order", ro_name)

		snap_draft = get_cockpit_snapshot(date=today())
		self.assertTrue(snap_draft["success"])
		self.assertTrue(snap_draft["data"]["bays"])
		ro_entry_1 = next(r for r in snap_draft["data"]["active_repair_orders"] if r["name"] == ro_name)
		self.assertEqual(ro_entry_1["status"], "Draft Estimate")

		send_quote_for_approval(repair_order=ro_name, communication_medium="link")
		ro = frappe.get_doc("Repair Order", ro_name)
		ro.authorize_jobs(approvals={ro.services[0].name: "Approved"}, signer_name="Cockpit Tester")
		ro.reload()
		self.assertEqual(ro.status, "Waiting on Parts")

		book_res = book_appointment(
			repair_order=ro_name,
			scheduled_date=today(),
			start_time="10:00:00",
			service_bay=self.manifest.resolve("bays.main_lift"),
		)
		self.track("Schedule Entry", book_res["data"]["name"])

		snap_deficit = get_cockpit_snapshot(date=today())
		ro_entry_2 = next(r for r in snap_deficit["data"]["active_repair_orders"] if r["name"] == ro_name)
		self.assertTrue(ro_entry_2["parts_summary"]["has_stock_deficit"])
		self.assertTrue(ro_entry_2["parts_summary"]["has_uncovered_deficit"])
		self.assertGreater(ro_entry_2["p80_duration_minutes"], 0)
		self.assertTrue(any(se["name"] == book_res["data"]["name"] for se in snap_deficit["data"]["schedule_entries"]))

		# Submitting a covering Purchase Order eliminates the uncovered deficit
		po_res = submit_procurement_orders(
			repair_order=ro_name,
			parts_data=[{"item_code": item_code, "qty": 1.0, "supplier": sup_name}],
			submit=True,
		)
		for po_name in po_res["data"]["purchase_orders"]:
			self.track("Purchase Order", po_name)

		snap_covered = get_cockpit_snapshot(date=today())
		ro_entry_3 = next(r for r in snap_covered["data"]["active_repair_orders"] if r["name"] == ro_name)
		self.assertTrue(ro_entry_3["parts_summary"]["has_stock_deficit"])
		self.assertFalse(ro_entry_3["parts_summary"]["has_uncovered_deficit"])
		self.assertEqual(ro_entry_3["parts_summary"]["deficit_items"][0]["open_po_qty"], 1.0)

	def test_pnl_digest_inputs_computes_billed_elr_and_unbilled_wip(self):
		"""Verify get_pnl_digest_inputs summarizes submitted Sales Invoices and unbilled Work Completed ROs."""
		q1 = create_quote(
			customer_name=self.customer,
			vehicle_identifier=self.vehicle_vin,
			odometer_in=44000,
			services=[{"service_title": "Alignment Check", "labor_hours": 1.5, "labor_rate": 160.0}],
		)
		ro1_name = q1["data"]["name"]
		self.track("Repair Order", ro1_name)
		ro1 = frappe.get_doc("Repair Order", ro1_name)
		ro1.authorize_jobs(approvals={ro1.services[0].name: "Approved"}, signer_name="Billing Tester")
		update_job_status(repair_order=ro1_name, action="complete", odometer_out=44010)
		chk = checkout_repair_order(
			repair_order=ro1_name,
			payment_method="Cash",
			odometer_out=44010,
			confirm=True,
		)
		if chk["data"].get("sales_invoice"):
			self.track("Sales Invoice", chk["data"]["sales_invoice"])
		if chk["data"].get("payment_entry"):
			self.track("Payment Entry", chk["data"]["payment_entry"])

		q2 = create_quote(
			customer_name=self.customer,
			vehicle_identifier=self.vehicle_vin,
			odometer_in=44020,
			services=[{"service_title": "Brake Fluid Flush", "labor_hours": 1.0, "labor_rate": 150.0}],
		)
		ro2_name = q2["data"]["name"]
		self.track("Repair Order", ro2_name)
		ro2 = frappe.get_doc("Repair Order", ro2_name)
		ro2.authorize_jobs(approvals={ro2.services[0].name: "Approved"}, signer_name="WIP Tester")
		update_job_status(repair_order=ro2_name, action="complete", odometer_out=44025)

		digest = get_pnl_digest_inputs(from_date=today(), to_date=today())
		self.assertTrue(digest["success"])
		data = digest["data"]
		self.assertGreaterEqual(data["invoice_count"], 1)
		self.assertGreaterEqual(data["labor_revenue"], 240.0)
		self.assertGreaterEqual(data["billed_labor_hours"], 1.5)
		self.assertGreater(data["effective_labor_rate"], 0.0)
		self.assertGreaterEqual(data["unbilled_completed_count"], 1)
		self.assertGreater(data["unbilled_completed_total"], 0.0)

	def test_cockpit_snapshot_excludes_billed_ro_from_fifo_parts(self):
		"""Verify Billed / Paid and stock-invoiced ROs do not double-deduct FIFO stock for active ROs."""
		from ism.api.parts_stock import _resolve_default_warehouse

		sup_name = f"{TEST_PREFIX}FIFO Billed Sup"
		cat = import_supplier_catalog(
			raw_text="CKP-FIFO-01 | Cockpit FIFO Rotor | OEM | New | 220.00 | 110.00 | 0 | A | 1044622-00-A",
			supplier=sup_name,
			default_source="OEM",
			default_condition="New",
		)
		self.track("Supplier", sup_name)
		item_code = cat["data"]["created"][0]["item_code"]
		self.track("Item", item_code)

		q1 = create_quote(
			customer_name=self.customer,
			vehicle_identifier=self.vehicle_vin,
			odometer_in=45100,
			services=[{
				"service_title": "FIFO Rotor Install 1",
				"labor_hours": 1.0,
				"parts": [{"item_code": item_code, "qty": 1.0, "rate": 220.0}],
			}],
		)
		ro1_name = q1["data"]["name"]
		self.track("Repair Order", ro1_name)
		ro1 = frappe.get_doc("Repair Order", ro1_name)
		wh = _resolve_default_warehouse(ro1.company)

		se = frappe.get_doc({
			"doctype": "Stock Entry",
			"stock_entry_type": "Material Receipt",
			"company": ro1.company,
			"items": [{
				"item_code": item_code,
				"qty": 2.0,
				"t_warehouse": wh,
				"basic_rate": 110.0,
			}],
		}).insert(ignore_permissions=True)
		se.submit()
		self.track("Stock Entry", se.name)

		ro1.authorize_jobs(approvals={ro1.services[0].name: "Approved"}, signer_name="FIFO Tester 1")
		update_job_status(repair_order=ro1_name, action="complete", odometer_out=45105)
		chk = checkout_repair_order(
			repair_order=ro1_name,
			payment_method="Cash",
			odometer_out=45105,
			confirm=True,
		)
		si_name = chk["data"].get("sales_invoice")
		if si_name:
			self.track("Sales Invoice", si_name)
		if chk["data"].get("payment_entry"):
			self.track("Payment Entry", chk["data"]["payment_entry"])

		# Simulate RO1 sitting in Billed / Paid status after stock was already deducted by SI (1 unit left in Bin)
		frappe.db.set_value("Repair Order", ro1_name, "status", "Billed / Paid")

		q2 = create_quote(
			customer_name=self.customer,
			vehicle_identifier=self.vehicle_vin,
			odometer_in=45120,
			services=[{
				"service_title": "FIFO Rotor Install 2",
				"labor_hours": 1.0,
				"parts": [{"item_code": item_code, "qty": 1.0, "rate": 220.0}],
			}],
		)
		ro2_name = q2["data"]["name"]
		self.track("Repair Order", ro2_name)
		ro2 = frappe.get_doc("Repair Order", ro2_name)
		ro2.authorize_jobs(approvals={ro2.services[0].name: "Approved"}, signer_name="FIFO Tester 2")

		# Active RO2 needs 1 unit and Bin has 1 unit left; Billed / Paid RO1 must not consume it again
		snap = get_cockpit_snapshot(date=today())
		ro2_entry = next(r for r in snap["data"]["active_repair_orders"] if r["name"] == ro2_name)
		self.assertFalse(ro2_entry["parts_summary"]["has_stock_deficit"])
		self.assertFalse(ro2_entry["parts_summary"]["has_uncovered_deficit"])
		self.assertTrue(ro2_entry["parts_summary"]["all_parts_ready"])

		# Even without a linked sales_invoice field, Billed / Paid status alone must be excluded from FIFO
		frappe.db.set_value("Repair Order", ro1_name, "sales_invoice", None)
		snap_no_si = get_cockpit_snapshot(date=today())
		ro2_entry_2 = next(r for r in snap_no_si["data"]["active_repair_orders"] if r["name"] == ro2_name)
		self.assertFalse(ro2_entry_2["parts_summary"]["has_stock_deficit"])
		self.assertTrue(ro2_entry_2["parts_summary"]["all_parts_ready"])

		# And an active-status RO with a submitted update_stock=1 Sales Invoice must not double-deduct either
		frappe.db.set_value("Repair Order", ro1_name, {"status": "Work Completed", "sales_invoice": si_name})
		snap_invoiced_active = get_cockpit_snapshot(date=today())
		ro2_entry_3 = next(r for r in snap_invoiced_active["data"]["active_repair_orders"] if r["name"] == ro2_name)
		self.assertFalse(ro2_entry_3["parts_summary"]["has_stock_deficit"])
		self.assertTrue(ro2_entry_3["parts_summary"]["all_parts_ready"])

	def test_pnl_digest_excludes_period_closing_and_opening_gl_entries(self):
		"""Verify get_pnl_digest_inputs aggregates GL in SQL and excludes Period Closing Voucher and opening entries."""
		if not frappe.db.exists("DocType", "GL Entry"):
			self.skipTest("GL Entry DocType not installed")

		company = frappe.defaults.get_defaults().get("company") or frappe.db.get_value("Company", {}, "name")
		income_acc = frappe.db.get_value("Account", {"company": company, "root_type": "Income", "is_group": 0}, "name")
		expense_acc = frappe.db.get_value("Account", {"company": company, "root_type": "Expense", "is_group": 0}, "name")
		self.assertTrue(income_acc and expense_acc)

		target_day = today()
		before = get_pnl_digest_inputs(from_date=target_day, to_date=target_day, company=company)["data"]
		base_income, base_expense = before["gl_income"] or 0.0, before["gl_expense"] or 0.0
		inserted_names = []
		try:
			specs = [
				(income_acc, 500.0, 0.0, "Sales Invoice", "No"),
				(income_acc, 0.0, 500.0, "Period Closing Voucher", "No"),
				(expense_acc, 0.0, 200.0, "Journal Entry", "Yes"),
				(expense_acc, 0.0, 125.0, "Purchase Invoice", "No"),
			]
			for idx, (acc, cr, dr, vtype, is_open) in enumerate(specs):
				gle = frappe.get_doc({
					"doctype": "GL Entry", "company": company, "posting_date": target_day, "account": acc,
					"credit": cr, "debit": dr, "voucher_type": vtype, "voucher_no": f"TEST-PNL-GL-{idx}",
					"is_opening": is_open, "is_cancelled": 0,
				})
				gle.db_insert()
				inserted_names.append(gle.name)

			after = get_pnl_digest_inputs(from_date=target_day, to_date=target_day, company=company)["data"]
			self.assertTrue(after["gl_available"])
			self.assertAlmostEqual(after["gl_income"], round(base_income + 500.0, 2), places=2)
			self.assertAlmostEqual(after["gl_expense"], round(base_expense + 125.0, 2), places=2)
			self.assertAlmostEqual(after["gl_net_profit"], round(after["gl_income"] - after["gl_expense"], 2), places=2)
		finally:
			if inserted_names:
				frappe.db.delete("GL Entry", {"name": ["in", inserted_names]})

	def test_sync_action_item_state_locks_dedup_key_and_removes_dead_flag(self):
		"""CH-489: sync_action_item_state acquires Redis dedup lock + FOR UPDATE and omits dead skip_board_projection."""
		from unittest.mock import patch

		d_key = f"{TEST_PREFIX}lock_dedup:RO-489"
		real_cache = frappe.cache()
		lock_calls = []
		real_lock = real_cache.lock

		def _spy_lock(name, *args, **kwargs):
			lock_calls.append((name, kwargs.get("timeout")))
			return real_lock(name, *args, **kwargs)

		sql_queries = []
		real_sql = frappe.db.sql

		def _spy_sql(query, *args, **kwargs):
			if isinstance(query, str) and "tabShop Action Item" in query:
				sql_queries.append(query)
			return real_sql(query, *args, **kwargs)

		saved_flags = []
		from frappe.model.document import Document

		real_save = Document.save

		def _spy_save(doc_self, *args, **kwargs):
			if doc_self.doctype == "Shop Action Item":
				saved_flags.append(bool(getattr(doc_self.flags, "skip_board_projection", False)))
			return real_save(doc_self, *args, **kwargs)

		with (
			patch.object(real_cache, "lock", side_effect=_spy_lock),
			patch.object(frappe.db, "sql", side_effect=_spy_sql),
			patch.object(Document, "save", autospec=True, side_effect=_spy_save),
		):
			r1 = sync_action_item_state(dedup_key=d_key, action="snooze", snooze_minutes=30, title=f"{TEST_PREFIX}Lock Test")
			self.track("Shop Action Item", r1["data"]["name"])
			r2 = sync_action_item_state(dedup_key=d_key, action="dismiss", notes="Done")

		self.assertEqual(r1["data"]["name"], r2["data"]["name"])
		self.assertEqual(r2["data"]["status"], "Dismissed")
		self.assertEqual(lock_calls, [(f"ism:sai_dedup:{d_key}", 10), (f"ism:sai_dedup:{d_key}", 10)])
		self.assertTrue(any("FOR UPDATE" in q for q in sql_queries))
		self.assertEqual(saved_flags, [False])

	def test_compute_batch_parts_summaries_caches_none_company_warehouse(self):
		"""CH-490: _compute_batch_parts_summaries normalizes None/'' company cache key to avoid repeated DB lookups."""
		from unittest.mock import patch
		from ism.api.agent_monitoring import _compute_batch_parts_summaries

		active_ros = [
			{"name": "RO-CACHE-1", "company": None, "approval_status": "Approved"},
			{"name": "RO-CACHE-2", "company": None, "approval_status": "Approved"},
			{"name": "RO-CACHE-3", "company": "", "approval_status": "Approved"},
		]
		fifo_ros = [
			{"name": "RO-CACHE-1", "company": None, "creation": "2026-11-25 08:00:00", "sales_invoice": None},
			{"name": "RO-CACHE-2", "company": None, "creation": "2026-11-25 09:00:00", "sales_invoice": None},
			{"name": "RO-CACHE-3", "company": "", "creation": "2026-11-25 10:00:00", "sales_invoice": None},
		]
		ro_required_parts = {
			"RO-CACHE-1": {"CACHE-PART-1": 1.0},
			"RO-CACHE-2": {"CACHE-PART-1": 1.0},
			"RO-CACHE-3": {"CACHE-PART-1": 1.0},
		}

		def _fake_get_all(doctype, *args, **kwargs):
			if doctype == "Repair Order":
				return fifo_ros
			if doctype == "Item":
				return [{"name": "CACHE-PART-1", "item_name": "Cache Part"}]
			return []

		with (
			patch("ism.api.agent_monitoring.frappe.get_all", side_effect=_fake_get_all),
			patch("ism.api.agent_monitoring._resolve_default_warehouse", return_value="Stores - ISM") as mock_wh,
			patch("ism.api.agent_monitoring._get_items_stock_qty_map", return_value={"CACHE-PART-1": 2.0}),
		):
			summaries = _compute_batch_parts_summaries(active_ros, ro_required_parts)

		self.assertEqual(mock_wh.call_count, 1)
		self.assertFalse(summaries["RO-CACHE-1"]["has_stock_deficit"])
		self.assertFalse(summaries["RO-CACHE-2"]["has_stock_deficit"])
		self.assertTrue(summaries["RO-CACHE-3"]["has_stock_deficit"])

	def test_monitoring_scheduling_procurement_get_list_no_20_row_truncation(self):
		"""CH-624: P&L digest, cockpit snapshot, shop floor status, and bin stock checks pass limit_page_length=0."""
		from unittest.mock import patch

		from ism.api.agent import check_parts_stock, get_shop_floor_status

		def _check_limit(doctype, kwargs, *, allow_bounded_cap=False):
			limit = kwargs.get("limit_page_length")
			if allow_bounded_cap:
				self.assertTrue(
					limit == 0 or (isinstance(limit, int) and limit >= 500),
					f"frappe.get_list({doctype!r}) must pass limit_page_length=0 or >=500 (got {limit!r})",
				)
			else:
				self.assertEqual(
					limit,
					0,
					f"frappe.get_list({doctype!r}) must pass limit_page_length=0 to avoid 20-row truncation",
				)

		# 1. P&L digest (>20 Sales Invoices & >20 unbilled Repair Orders)
		def _fake_pnl_get_list(doctype, *args, **kwargs):
			_check_limit(doctype, kwargs)
			if doctype == "Sales Invoice":
				return [
					{"name": f"SINV-{i}", "posting_date": "2026-11-20", "net_total": 100.0, "grand_total": 113.0, "outstanding_amount": 0.0}
					for i in range(25)
				]
			if doctype == "Repair Order":
				return [
					{"name": f"RO-UB-{i}", "grand_total": 200.0, "outstanding_amount": 200.0}
					for i in range(25)
				]
			return []

		with (
			patch("ism.api.agent_monitoring.frappe.get_list", side_effect=_fake_pnl_get_list),
			patch("ism.api.agent_monitoring.frappe.get_all", return_value=[]),
		):
			pnl = get_pnl_digest_inputs(from_date="2026-11-01", to_date="2026-11-30")
		self.assertEqual(pnl["data"]["invoice_count"], 25)
		self.assertAlmostEqual(pnl["data"]["net_revenue"], 2500.0, places=2)
		self.assertEqual(pnl["data"]["unbilled_completed_count"], 25)
		self.assertAlmostEqual(pnl["data"]["unbilled_completed_total"], 5000.0, places=2)

		# 2. Cockpit snapshot (>20 Service Bays, Schedule Entries, and Active ROs)
		def _fake_cockpit_get_list(doctype, *args, **kwargs):
			if doctype in ("Service Bay", "Schedule Entry", "Repair Order"):
				_check_limit(doctype, kwargs, allow_bounded_cap=(doctype == "Schedule Entry"))
			if doctype == "Service Bay":
				return [{"name": f"BAY-{i}", "bay_name": f"Bay {i}", "description": ""} for i in range(25)]
			if doctype == "Schedule Entry":
				return [
					{"name": f"SE-{i}", "entry_type": "Repair", "status": "Confirmed", "scheduled_date": "2026-11-20", "scheduled_time": "09:00:00", "estimated_duration": 60}
					for i in range(25)
				]
			if doctype == "Repair Order":
				return [
					{"name": f"RO-ACT-{i}", "company": self.manifest.company, "status": "Authorized - In Progress", "approval_status": "Approved"}
					for i in range(25)
				]
			return []

		with (
			patch("ism.api.agent_monitoring.frappe.get_list", side_effect=_fake_cockpit_get_list),
			patch("ism.api.agent_monitoring.frappe.get_all", return_value=[]),
			patch("ism.api.agent_monitoring._compute_batch_parts_summaries", return_value={}),
		):
			snap = get_cockpit_snapshot(date="2026-11-20")
		self.assertEqual(len(snap["data"]["bays"]), 25)
		self.assertEqual(len(snap["data"]["schedule_entries"]), 25)
		self.assertEqual(len(snap["data"]["active_repair_orders"]), 25)

		# 3. Shop floor status (>20 Bays, Schedule Entries, Active ROs)
		def _fake_floor_get_list(doctype, *args, **kwargs):
			_check_limit(doctype, kwargs)
			if doctype == "Service Bay":
				return [{"name": f"BAY-{i}", "description": ""} for i in range(25)]
			if doctype == "Schedule Entry":
				return [
					{"name": f"SE-{i}", "repair_order": None, "service_bay": "BAY-0", "scheduled_time": "09:00:00", "completion_time": "10:00:00", "estimated_duration": 60, "assigned_technician": None, "status": "Confirmed"}
					for i in range(25)
				]
			if doctype == "Repair Order":
				return [{"name": f"RO-FLR-{i}", "status": "Authorized - In Progress"} for i in range(25)]
			return []

		with patch("ism.api.agent_scheduling.frappe.get_list", side_effect=_fake_floor_get_list):
			floor = get_shop_floor_status(date="2026-11-20")
		self.assertEqual(floor["data"]["summary"]["active_bays"], 25)
		self.assertEqual(floor["data"]["summary"]["scheduled_appointments"], 25)
		self.assertEqual(floor["data"]["summary"]["active_repair_orders"], 25)

		# 4. Bin stock check (>20 default_bin_location Items)
		def _fake_bin_get_list(doctype, *args, **kwargs):
			_check_limit(doctype, kwargs)
			return [f"ITEM-{i}" for i in range(25)]

		with (
			patch("ism.api.agent_procurement._validate_storage_bin_exists", return_value={"name": "BIN-A1", "warehouse": None}),
			patch("ism.api.agent_procurement.frappe.has_permission", return_value=True),
			patch("ism.api.agent_procurement.frappe.db.has_column", return_value=True),
			patch("ism.api.agent_procurement.frappe.db.sql", return_value=[]),
			patch("ism.api.agent_procurement.frappe.get_list", side_effect=_fake_bin_get_list),
			patch("ism.api.agent_procurement._get_ro_parts_stock_internal", return_value={}) as mock_stock,
		):
			check_parts_stock(bin_location="BIN-A1")
		self.assertEqual(len(mock_stock.call_args.kwargs["items"]), 25)

	def test_ch906_cockpit_snapshot_splits_active_and_dismissed_action_items(self):
		"""CH-906: get_cockpit_snapshot queries active and dismissed Shop Action Items separately so dismissed rows cannot starve active alerts."""
		from unittest.mock import patch

		seen_action_queries = []

		def _fake_get_list(doctype, *args, **kwargs):
			if doctype == "Shop Action Item":
				filters = kwargs.get("filters") or {}
				seen_action_queries.append((filters, kwargs.get("limit_page_length")))
				if filters.get("status") == ["in", ["Open", "In Progress"]]:
					return [
						{
							"name": "ACT-OPEN-1",
							"title": "Older Open Alert",
							"status": "Open",
							"dedup_key": None,
							"snoozed_until": None,
							"resolved_at": None,
							"creation": "2026-11-01 09:00:00",
							"modified": "2026-11-01 09:00:00",
						}
					]
				if filters.get("status") == "Dismissed":
					return [
						{
							"name": f"ACT-DISM-{i}",
							"title": f"Dismissed Alert {i}",
							"status": "Dismissed",
							"dedup_key": f"rule:{i}",
							"snoozed_until": None,
							"resolved_at": None,
							"creation": "2026-11-20 10:00:00",
							"modified": "2026-11-20 10:00:00",
						}
						for i in range(200)
					]
			return []

		with (
			patch("ism.api.agent_monitoring.frappe.get_list", side_effect=_fake_get_list),
			patch("ism.api.agent_monitoring.frappe.get_all", return_value=[]),
			patch("ism.api.agent_monitoring._compute_batch_parts_summaries", return_value={}),
		):
			snap = get_cockpit_snapshot(date="2026-11-20")

		self.assertEqual(len(seen_action_queries), 2)
		self.assertEqual(
			seen_action_queries[0],
			({"status": ["in", ["Open", "In Progress"]]}, 0),
		)
		self.assertEqual(
			seen_action_queries[1],
			({"status": "Dismissed", "dedup_key": ["is", "set"]}, 200),
		)
		action_names = [row["name"] for row in snap["data"]["action_items"]]
		self.assertIn("ACT-OPEN-1", action_names)
		self.assertEqual(len(action_names), 201)

	def test_ch491_fifo_excludes_non_fifo_statuses_and_respects_draft_or_non_stock_invoices(self):
		"""CH-491: Closed/Released & Cancelled ROs are excluded from FIFO, while Draft or update_stock=0 SIs still reserve FIFO stock."""
		from unittest.mock import patch

		from ism.api.agent_monitoring import _compute_batch_parts_summaries

		def _fake_get_all(doctype, *args, **kwargs):
			if doctype == "Repair Order":
				return [
					{"name": "RO-ACTIVE-DRAFT-SI", "company": self.manifest.company, "creation": "2026-11-20 09:00:00", "sales_invoice": "SINV-DRAFT"},
					{"name": "RO-ACTIVE-NOSTOCK-SI", "company": self.manifest.company, "creation": "2026-11-20 09:05:00", "sales_invoice": "SINV-NOSTOCK"},
					{"name": "RO-ACTIVE-LATE", "company": self.manifest.company, "creation": "2026-11-20 09:10:00", "sales_invoice": None},
				]
			if doctype == "Sales Invoice":
				# Only docstatus=1 AND update_stock=1 counts as stock-issued; neither SINV-DRAFT nor SINV-NOSTOCK qualifies
				return []
			if doctype == "Item":
				return [{"name": "PART-CH491", "item_name": "CH491 Part"}]
			return []

		active_ros = [
			{"name": "RO-ACTIVE-DRAFT-SI", "company": self.manifest.company, "approval_status": "Approved"},
			{"name": "RO-ACTIVE-NOSTOCK-SI", "company": self.manifest.company, "approval_status": "Approved"},
			{"name": "RO-ACTIVE-LATE", "company": self.manifest.company, "approval_status": "Approved"},
		]
		ro_required_parts = {
			"RO-ACTIVE-DRAFT-SI": {"PART-CH491": 1.0},
			"RO-ACTIVE-NOSTOCK-SI": {"PART-CH491": 1.0},
			"RO-ACTIVE-LATE": {"PART-CH491": 1.0},
		}

		with (
			patch("ism.api.agent_monitoring.frappe.get_all", side_effect=_fake_get_all) as mock_get_all,
			patch("ism.api.agent_monitoring._resolve_default_warehouse", return_value="WH-CH491"),
			patch("ism.api.agent_monitoring._get_items_stock_qty_map", return_value={"PART-CH491": 2.0}),
		):
			summaries = _compute_batch_parts_summaries(active_ros, ro_required_parts)

		ro_query_filters = mock_get_all.call_args_list[0].kwargs["filters"]
		self.assertEqual(
			set(ro_query_filters["status"][1]),
			{"Billed / Paid", "Closed / Released", "Cancelled"},
		)
		self.assertFalse(summaries["RO-ACTIVE-DRAFT-SI"]["has_stock_deficit"])
		self.assertFalse(summaries["RO-ACTIVE-NOSTOCK-SI"]["has_stock_deficit"])
		self.assertTrue(summaries["RO-ACTIVE-LATE"]["has_stock_deficit"])

	def test_ch491_pnl_digest_excludes_expense_period_closing_and_cancelled_gl_entries(self):
		"""CH-491: get_pnl_digest_inputs excludes Period Closing Voucher on Expense accounts and is_cancelled=1 GL entries."""
		if not frappe.db.exists("DocType", "GL Entry"):
			self.skipTest("GL Entry DocType not installed")

		company = frappe.defaults.get_defaults().get("company") or frappe.db.get_value("Company", {}, "name")
		income_acc = frappe.db.get_value("Account", {"company": company, "root_type": "Income", "is_group": 0}, "name")
		expense_acc = frappe.db.get_value("Account", {"company": company, "root_type": "Expense", "is_group": 0}, "name")
		self.assertTrue(income_acc and expense_acc)

		# Use a dedicated past date so only these test GL rows exist in the window
		isolated_day = "2020-01-15"
		inserted_names = []
		try:
			specs = [
				(income_acc, 500.0, 0.0, "Period Closing Voucher", "No", 0),
				(expense_acc, 300.0, 0.0, "Period Closing Voucher", "No", 0),
				(income_acc, 400.0, 0.0, "Sales Invoice", "No", 1),
				(expense_acc, 0.0, 250.0, "Purchase Invoice", "Yes", 0),
			]
			for idx, (acc, cr, dr, vtype, is_open, is_canc) in enumerate(specs):
				gle = frappe.get_doc({
					"doctype": "GL Entry",
					"company": company,
					"posting_date": isolated_day,
					"account": acc,
					"credit": cr,
					"debit": dr,
					"voucher_type": vtype,
					"voucher_no": f"TEST-CH491-GL-{idx}",
					"is_opening": is_open,
					"is_cancelled": is_canc,
				})
				gle.db_insert()
				inserted_names.append(gle.name)

			res = get_pnl_digest_inputs(from_date=isolated_day, to_date=isolated_day, company=company)["data"]
			self.assertFalse(res["gl_available"])
			self.assertIsNone(res["gl_income"])
			self.assertIsNone(res["gl_expense"])
			self.assertIsNone(res["gl_net_profit"])
		finally:
			if inserted_names:
				frappe.db.delete("GL Entry", {"name": ["in", inserted_names]})

	def test_ch1039_cockpit_snapshot_includes_multiday_carryover_booking(self):
		"""CH-1039: get_cockpit_snapshot marks ROs with active multi-day carry-over SE spanning target_date as booked."""
		from frappe.utils import add_days

		target_date = add_days(today(), 10)
		q_carry = create_quote(
			customer_name=self.customer,
			vehicle_identifier=self.vehicle_vin,
			odometer_in=44100,
			services=[{"service_title": "CH-1039 Carryover Battery", "labor_hours": 8.0, "labor_rate": 150.0}],
		)
		ro_carry = q_carry["data"]["name"]
		self.track("Repair Order", ro_carry)
		frappe.db.set_value(
			"Repair Order",
			ro_carry,
			{"status": "Authorized - In Progress", "approval_status": "Approved"},
			update_modified=False,
		)

		q_canc = create_quote(
			customer_name=self.customer,
			vehicle_identifier=self.vehicle_vin,
			odometer_in=44200,
			services=[{"service_title": "CH-1039 Cancelled Carryover", "labor_hours": 8.0, "labor_rate": 150.0}],
		)
		ro_canc = q_canc["data"]["name"]
		self.track("Repair Order", ro_canc)
		frappe.db.set_value(
			"Repair Order",
			ro_canc,
			{"status": "Authorized - In Progress", "approval_status": "Approved"},
			update_modified=False,
		)

		se_carry = self.create_test_schedule_entry(
			repair_order=ro_carry,
			scheduled_date=add_days(target_date, -1),
			scheduled_time="09:00:00",
			estimated_duration=60,
			status="In Progress",
			service_bay=None,
		)
		frappe.db.set_value(
			"Schedule Entry",
			se_carry.name,
			{"scheduled_date": add_days(target_date, -1), "completion_date": add_days(target_date, 1)},
			update_modified=False,
		)

		se_canc = self.create_test_schedule_entry(
			repair_order=ro_canc,
			scheduled_date=add_days(target_date, -1),
			scheduled_time="11:00:00",
			estimated_duration=60,
			status="Cancelled",
			service_bay=None,
		)
		frappe.db.set_value(
			"Schedule Entry",
			se_canc.name,
			{"scheduled_date": add_days(target_date, -1), "completion_date": add_days(target_date, 1)},
			update_modified=False,
		)

		snap = get_cockpit_snapshot(date=target_date)
		self.assertTrue(snap["success"])
		by_name = {r["name"]: r for r in snap["data"]["active_repair_orders"]}
		self.assertIn(ro_carry, by_name)
		self.assertIn(ro_canc, by_name)
		self.assertTrue(by_name[ro_carry]["has_active_or_future_booking"])
		self.assertFalse(by_name[ro_canc]["has_active_or_future_booking"])

	def test_ch996_cockpit_snapshot_leave_conflicts_carryover_next_open_and_error_logging(self):
		"""CH-996: get_cockpit_snapshot surfaces leave conflicts for carry-over and next_open_date entries and logs errors."""
		from unittest.mock import patch

		from frappe.utils import add_days, getdate

		from ism.scheduling.time_utils import get_shop_settings

		# Pick a Tuesday >= 14 days ahead so target_date-1 (Mon), target_date (Tue), and next_open_date (Wed) are weekdays.
		target_date = add_days(today(), 14)
		while getdate(target_date).weekday() != 1:
			target_date = add_days(target_date, 1)
		prev_day = add_days(target_date, -1)
		next_open_date = add_days(target_date, 1)

		suffix = frappe.generate_hash(length=6).upper()
		tech_designation = get_shop_settings().get("technician_designation") or "Technician"
		emp = frappe.get_doc({
			"doctype": "Employee",
			"first_name": f"CH996Tech{suffix}",
			"employee_name": f"CH996Tech{suffix}",
			"status": "Active",
			"designation": tech_designation,
			"company": self.manifest.company,
			"gender": "Male",
			"date_of_birth": "1990-01-01",
			"date_of_joining": "2020-01-01",
		}).insert(ignore_permissions=True)
		self.track(emp)
		prof = frappe.get_doc({
			"doctype": "Technician Profile",
			"employee": emp.name,
			"is_active": 1,
			"assignment_tier": 1,
		}).insert(ignore_permissions=True)
		self.track(prof)

		se_carry = self.create_test_schedule_entry(
			scheduled_date=prev_day,
			scheduled_time="15:00:00",
			estimated_duration=240,
			status="In Progress",
			assigned_technician=emp.name,
			service_bay=None,
		)
		frappe.db.set_value(
			"Schedule Entry",
			se_carry.name,
			{"scheduled_date": prev_day, "completion_date": target_date},
			update_modified=False,
		)

		se_next = self.create_test_schedule_entry(
			scheduled_date=next_open_date,
			scheduled_time="09:00:00",
			estimated_duration=60,
			status="Confirmed",
			assigned_technician=emp.name,
			service_bay=None,
		)

		leave = frappe.get_doc({
			"doctype": "Leave Application",
			"employee": emp.name,
			"leave_type": frappe.db.get_value("Leave Type", {}, "name") or "Casual Leave",
			"from_date": target_date,
			"to_date": next_open_date,
			"status": "Approved",
			"company": self.manifest.company,
		})
		leave.flags.ignore_validate = True
		leave.flags.ignore_mandatory = True
		leave.insert(ignore_permissions=True)
		self.track(leave)
		frappe.db.set_value("Leave Application", leave.name, "docstatus", 1)
		leave.docstatus = 1

		snap = get_cockpit_snapshot(date=target_date)
		self.assertTrue(snap["success"])
		conflict_ids = {c["schedule_entry"] for c in snap["data"]["leave_conflicts"]}
		self.assertIn(se_carry.name, conflict_ids)
		self.assertIn(se_next.name, conflict_ids)

		with (
			patch(
				"ism.api.agent_monitoring.detect_leave_conflicts_for_entries",
				side_effect=RuntimeError("boom"),
			),
			patch("ism.api.agent_monitoring.frappe.log_error") as mock_log_error,
		):
			snap_err = get_cockpit_snapshot(date=target_date)
			self.assertTrue(snap_err["success"])
			self.assertEqual(snap_err["data"]["leave_conflicts"], [])
			mock_log_error.assert_called_once()

	def test_ch1142_cockpit_snapshot_surfaces_leave_conflicts_in_generalist_fallback(self):
		"""CH-1142: get_cockpit_snapshot surfaces leave conflicts even when zero active Technician Profiles exist."""
		from unittest.mock import patch

		from frappe.utils import add_days, getdate

		from ism.scheduling.time_utils import get_shop_settings

		target_date = add_days(today(), 28)
		while getdate(target_date).weekday() != 2:
			target_date = add_days(target_date, 1)

		suffix = frappe.generate_hash(length=6).upper()
		tech_designation = get_shop_settings().get("technician_designation") or "Technician"
		emp = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": f"CH1142Gen{suffix}",
				"employee_name": f"CH1142Gen{suffix}",
				"status": "Active",
				"designation": tech_designation,
				"company": self.manifest.company,
				"gender": "Male",
				"date_of_birth": "1990-01-01",
				"date_of_joining": "2020-01-01",
			}
		).insert(ignore_permissions=True)
		self.track(emp)

		se = self.create_test_schedule_entry(
			scheduled_date=target_date,
			scheduled_time="09:00:00",
			estimated_duration=60,
			status="Confirmed",
			assigned_technician=emp.name,
			service_bay=None,
		)

		leave = frappe.get_doc(
			{
				"doctype": "Leave Application",
				"employee": emp.name,
				"leave_type": frappe.db.get_value("Leave Type", {}, "name") or "Casual Leave",
				"from_date": target_date,
				"to_date": target_date,
				"status": "Approved",
				"company": self.manifest.company,
			}
		)
		leave.flags.ignore_validate = True
		leave.flags.ignore_mandatory = True
		leave.insert(ignore_permissions=True)
		self.track(leave)
		frappe.db.set_value("Leave Application", leave.name, "docstatus", 1)
		leave.docstatus = 1

		real_exists = frappe.db.exists

		def _no_active_profiles_exists(dt, dn=None, *args, **kwargs):
			if dt == "Technician Profile" and dn == {"is_active": 1}:
				return None
			return real_exists(dt, dn, *args, **kwargs)

		with (
			patch("ism.api.agent_monitoring.load_active_technician_profiles", return_value={}),
			patch("ism.api.agent_assignment.load_active_technician_profiles", return_value={}),
			patch("ism.api.agent_assignment.frappe.db.exists", side_effect=_no_active_profiles_exists),
		):
			snap = get_cockpit_snapshot(date=target_date)

		self.assertTrue(snap["success"])
		conflicts = {c["schedule_entry"]: c for c in snap["data"]["leave_conflicts"]}
		self.assertIn(se.name, conflicts)
		self.assertIn(leave.name, conflicts[se.name]["leave_names"])

	def test_ch909_parts_summary_excludes_customer_supplied_master_and_respects_warehouse_override(self):
		"""CH-909: _compute_batch_parts_summaries excludes Customer Supplied master items and keys FIFO stock by per-part warehouse."""
		import json
		from unittest.mock import patch

		from ism.api.agent_monitoring import _compute_batch_parts_summaries

		active_ros = [
			{"name": "RO-CH909-1", "company": "Test Co", "approval_status": "Approved"},
			{"name": "RO-CH909-2", "company": "Test Co", "approval_status": "Approved"},
			{"name": "RO-CH909-3", "company": "Test Co", "approval_status": "Approved"},
		]
		fifo_ros = [
			{"name": "RO-CH909-1", "company": "Test Co", "creation": "2026-11-25 08:00:00", "sales_invoice": None},
			{"name": "RO-CH909-2", "company": "Test Co", "creation": "2026-11-25 09:00:00", "sales_invoice": None},
			{"name": "RO-CH909-3", "company": "Test Co", "creation": "2026-11-25 10:00:00", "sales_invoice": None},
		]
		# RO-1 & RO-2 pre-populated as get_cockpit_snapshot does; RO-3 loaded via extra_svcs fallback
		ro_required_parts = {
			"RO-CH909-1": {
				("Overflow - ISM", "PART-WH"): 1.0,
				(None, "PART-CS-MASTER"): 2.0,
			},
			"RO-CH909-2": {
				(None, "PART-WH"): 1.0,
			},
		}

		def _fake_get_all(doctype, *args, **kwargs):
			if doctype == "Repair Order":
				return fifo_ros
			if doctype == "Repair Order Service":
				return [
					{
						"parent": "RO-CH909-3",
						"parts": json.dumps(
							[
								{"item_code": "PART-WH", "qty": 1.0, "warehouse": "Overflow - ISM"},
								{"item_code": "PART-CS-MASTER", "qty": 1.0},
							]
						),
					}
				]
			if doctype == "Item":
				fields = kwargs.get("fields") or []
				self.assertIn("part_source", fields)
				return [
					{"name": "PART-WH", "item_name": "Warehouse Part", "part_source": "OEM"},
					{"name": "PART-CS-MASTER", "item_name": "Customer Part", "part_source": "Customer Supplied"},
				]
			return []

		stock_by_wh = {
			"Stores - ISM": {"PART-WH": 0.0},
			"Overflow - ISM": {"PART-WH": 1.0},
		}

		def _fake_stock_map(codes, warehouse=None):
			wh_map = stock_by_wh.get(warehouse, {})
			return {c: wh_map.get(c, 0.0) for c in codes}

		with (
			patch("ism.api.agent_monitoring.frappe.get_all", side_effect=_fake_get_all),
			patch("ism.api.agent_monitoring.frappe.db.has_column", return_value=True),
			patch("ism.api.agent_monitoring._resolve_default_warehouse", return_value="Stores - ISM"),
			patch("ism.api.agent_monitoring._get_items_stock_qty_map", side_effect=_fake_stock_map),
		):
			summaries = _compute_batch_parts_summaries(active_ros, ro_required_parts)

		# RO-1 uses Overflow - ISM (qty 1.0 available) and skips PART-CS-MASTER -> ready
		self.assertEqual(summaries["RO-CH909-1"]["required_count"], 1)
		self.assertFalse(summaries["RO-CH909-1"]["has_stock_deficit"])
		self.assertTrue(summaries["RO-CH909-1"]["all_parts_ready"])

		# RO-2 uses default Stores - ISM (qty 0.0 available) -> deficit
		self.assertEqual(summaries["RO-CH909-2"]["required_count"], 1)
		self.assertTrue(summaries["RO-CH909-2"]["has_stock_deficit"])
		self.assertEqual(summaries["RO-CH909-2"]["deficit_items"][0]["warehouse"], "Stores - ISM")

		# RO-3 uses Overflow - ISM after RO-1 consumed its 1.0 unit -> FIFO deficit in Overflow - ISM, CS master skipped
		self.assertEqual(summaries["RO-CH909-3"]["required_count"], 1)
		self.assertTrue(summaries["RO-CH909-3"]["has_stock_deficit"])
		self.assertEqual(summaries["RO-CH909-3"]["deficit_items"][0]["warehouse"], "Overflow - ISM")





