# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from __future__ import annotations

import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import add_days, add_to_date, now_datetime, today

from ism.api.agent import (
	create_shop_action_item,
	dismiss_shop_action_item,
	get_open_signals,
	resolve_shop_action_item,
)
from ism.comms.telnyx import process_telnyx_webhook_event
from ism.payments.erpnext_bridge import _emit_payment_alert
from ism.portal.events import (
	emit_portal_phone_key_submitted_event,
	emit_portal_pin_submitted_event,
	emit_portal_quote_approved_event,
)
from ism.scheduling.self_serve import emit_scheduling_domain_event
from ism.signals import (
	SIGNAL_REGISTRY,
	emit_tech_capture_signal,
	nudge_paperclip_bridge,
	upsert_system_action_item,
)
from ism.tests.base import TEST_PREFIX, ISMTestCase

_REQUIRED_SIGNAL_KEYS = frozenset(
	{
		"signal_key",
		"signal_kind",
		"origin",
		"delivery_mode",
		"owner_role",
		"parent_key",
		"alias_keys",
		"title",
		"details",
		"priority",
		"category",
		"reference_doctype",
		"reference_name",
		"action_item",
		"board_event",
		"media_refs",
		"fingerprint",
		"metadata",
	}
)


class TestUnifiedSignals(ISMTestCase):
	"""End-to-end backend tests for ism.signals, get_open_signals, emitters, and clearing retirement."""

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.set_user("Administrator")
		super().tearDown()

	def _create_ro(self, **kwargs):
		cust = self.create_test_customer(mobile_no="+14165550188", email_id="signals@example.test")
		veh = self.create_test_vehicle(customer=cust.name, model="Model 3", model_year=2023)
		ro = self.create_test_repair_order(
			customer=cust.name,
			vehicle=veh.name,
			odometer_in=35000,
			**kwargs,
		)
		return cust, veh, ro

	def test_registry_specs_and_hooks_clearing_retired(self):
		"""Verify SIGNAL_REGISTRY contract and zero clearing.* hooks remaining in hooks.py."""
		from ism import hooks as ism_hooks

		expected_derived = {
			"quote_needed": "car-worker",
			"quote_cold": "comms-actor",
			"parts_deficit": "parts-actor",
			"parts_ready": "car-worker",
			"dead_lift": "capacity-actor",
			"unscheduled_ro": "capacity-actor",
			"checkout_ready": "billing-actor",
			"overdue_po": "parts-actor",
			"low_stock_reorder": "parts-actor",
			"stranded_draft_ledger": "billing-actor",
			"stale_pending_payment": "billing-actor",
		}
		for kind, role in expected_derived.items():
			self.assertIn(kind, SIGNAL_REGISTRY)
			spec = SIGNAL_REGISTRY[kind]
			self.assertEqual(spec.origin, "derived")
			self.assertEqual(spec.delivery_mode, "task")
			self.assertEqual(spec.owner_role, role)

		for quiet_kind in ("portal_pin_or_phone_key", "square_payment_received"):
			spec = SIGNAL_REGISTRY[quiet_kind]
			self.assertEqual(spec.origin, "outbox")
			self.assertEqual(spec.delivery_mode, "parent_comment")
			self.assertEqual(spec.owner_role, "")

		# Confirm zero clearing.py hooks remain in doc_events
		hooks_dump = json.dumps(ism_hooks.doc_events)
		self.assertNotIn("shop_action_item.clearing", hooks_dump)
		self.assertIn("ism.signals.on_repair_order_inspection_findings", hooks_dump)

		# Confirm Rule Snooze source is rejected
		with self.assertRaises(frappe.ValidationError):
			create_shop_action_item(title=f"{TEST_PREFIX}Invalid Snooze", source="Rule Snooze")

	def test_get_open_signals_rbac_schema_and_fingerprint_stability(self):
		"""Verify get_open_signals enforces Manager/Advisor RBAC, exact schema, and stable SHA-256 fingerprints."""
		prev = frappe.session.user
		try:
			frappe.set_user("Guest")
			with self.assertRaises(frappe.PermissionError):
				get_open_signals()
		finally:
			frappe.set_user(prev)

		_cust, _veh, ro = self._create_ro(status="Draft Estimate")
		se = self.create_test_schedule_entry(repair_order=ro.name, scheduled_date=today())

		res1 = get_open_signals()
		self.assertTrue(res1["success"])
		data1 = res1["data"]
		self.assertIn("date", data1)
		self.assertIn("generated_at", data1)
		self.assertIn("signals", data1)
		self.assertIn("closed_parent_keys", data1)

		sig_map1 = {s["signal_key"]: s for s in data1["signals"]}
		q_key = f"quote_needed:{ro.name}"
		self.assertIn(q_key, sig_map1)
		sig1 = sig_map1[q_key]
		self.assertEqual(set(sig1.keys()), _REQUIRED_SIGNAL_KEYS)
		self.assertEqual(sig1["signal_kind"], "quote_needed")
		self.assertEqual(sig1["origin"], "derived")
		self.assertEqual(sig1["delivery_mode"], "task")
		self.assertEqual(sig1["owner_role"], "car-worker")
		self.assertEqual(sig1["parent_key"], f"RO:{ro.name}")
		self.assertIn(f"RO:{ro.name}", sig1["alias_keys"])
		self.assertIn(f"SE:{se.name}", sig1["alias_keys"])
		self.assertEqual(len(sig1["fingerprint"]), 64)

		# Repeat call with unchanged ERP state produces identical fingerprint
		res2 = get_open_signals()
		sig2 = {s["signal_key"]: s for s in res2["data"]["signals"]}[q_key]
		self.assertEqual(sig1["fingerprint"], sig2["fingerprint"])

		# Mutating RO status changes fingerprint / clears quote_needed
		frappe.db.set_value("Repair Order", ro.name, "status", "Closed / Released")
		res3 = get_open_signals()
		self.assertNotIn(q_key, {s["signal_key"] for s in res3["data"]["signals"]})
		self.assertIn(f"RO:{ro.name}", res3["data"]["closed_parent_keys"])

	def test_derived_ro_and_operational_sweeps(self):
		"""Verify quote_cold, dead_lift, checkout_ready, overdue_po, low_stock_reorder, stranded_draft_ledger, stale_pending_payment."""
		old_dt = add_to_date(now_datetime(), hours=-3)
		yesterday = add_days(today(), -2)

		# 1. quote_cold + dead_lift
		_c1, _v1, ro_cold = self._create_ro(status="Draft Estimate")
		frappe.db.set_value(
			"Repair Order",
			ro_cold.name,
			{"status": "Pending Authorization", "vehicle_location": "In Bay / Being Serviced", "picked_up_at": old_dt, "modified": old_dt},
			update_modified=False,
		)

		# 2. checkout_ready
		_c2, _v2, ro_done = self._create_ro(status="Draft Estimate")
		frappe.db.set_value(
			"Repair Order",
			ro_done.name,
			{"status": "Work Completed", "grand_total": 250.0, "outstanding_amount": 250.0, "vehicle_released": 0},
			update_modified=False,
		)

		# 3. stale_pending_payment (> 60m old Pending ISM Payment Transaction)
		tx = frappe.get_doc(
			{
				"doctype": "ISM Payment Transaction",
				"repair_order": ro_done.name,
				"customer": _c2.name,
				"company": ro_done.company,
				"payment_intent": "Manual Deposit",
				"status": "Pending",
				"currency": "CAD",
				"amount": 100.0,
				"amount_cents": 10000,
				"square_environment": "Mock (Deterministic Test)",
				"idempotency_key": f"sig-stale-{frappe.generate_hash(length=8)}",
			}
		).insert(ignore_permissions=True)
		self.track(tx)
		frappe.db.set_value("ISM Payment Transaction", tx.name, "creation", old_dt, update_modified=False)

		# 4. overdue_po (submitted PO past schedule_date & per_received < 100)
		supplier_group = (
			frappe.db.get_value("Supplier Group", {"is_group": 0}, "name")
			or frappe.db.get_value("Supplier Group", {}, "name")
			or "All Supplier Groups"
		)
		supplier = frappe.get_doc(
			{
				"doctype": "Supplier",
				"supplier_name": f"{TEST_PREFIX}Sig Supplier {frappe.generate_hash(length=6)}",
				"supplier_group": supplier_group,
			}
		).insert(ignore_permissions=True)
		self.track(supplier)
		item_po = self.create_test_item(item_code=f"{TEST_PREFIX}OVD_PO_ITEM", is_stock_item=1)
		default_wh = frappe.db.get_value("Warehouse", {"company": ro_done.company, "is_group": 0, "disabled": 0}, "name")
		po = frappe.get_doc(
			{
				"doctype": "Purchase Order",
				"supplier": supplier.name,
				"company": ro_done.company,
				"transaction_date": yesterday,
				"schedule_date": yesterday,
				"items": [
					{
						"item_code": item_po.name,
						"qty": 2,
						"rate": 50.0,
						"schedule_date": yesterday,
						"warehouse": default_wh,
					}
				],
			}
		).insert(ignore_permissions=True)
		po.submit()
		self.track(po)

		# 5. low_stock_reorder (stock item below reorder level with NO open PO)
		item_low = self.create_test_item(item_code=f"{TEST_PREFIX}LOW_STK_ITEM", is_stock_item=1)
		item_low.append(
			"reorder_levels",
			{
				"warehouse": default_wh,
				"warehouse_reorder_level": 5,
				"warehouse_reorder_qty": 10,
				"material_request_type": "Purchase",
			},
		)
		item_low.save(ignore_permissions=True)

		# 6. stranded_draft_ledger (Draft Sales Invoice older than 60m)
		si = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"customer": _c2.name,
				"company": ro_done.company,
				"posting_date": today(),
				"due_date": today(),
				"items": [{"item_code": item_po.name, "qty": 1, "rate": 100.0}],
			}
		).insert(ignore_permissions=True)
		self.track(si)
		frappe.db.set_value("Sales Invoice", si.name, "creation", old_dt, update_modified=False)
		frappe.db.set_value("Repair Order", ro_done.name, "sales_invoice", si.name, update_modified=False)

		# 7. Closed standalone SE -> closed_parent_keys
		se_cancelled = self.create_test_schedule_entry(status="Cancelled", scheduled_date=today())

		res = get_open_signals(limit=500)
		by_key = {s["signal_key"]: s for s in res["data"]["signals"]}

		self.assertIn(f"quote_cold:{ro_cold.name}", by_key)
		self.assertEqual(by_key[f"quote_cold:{ro_cold.name}"]["owner_role"], "comms-actor")

		self.assertIn(f"dead_lift:{ro_cold.name}", by_key)
		self.assertEqual(by_key[f"dead_lift:{ro_cold.name}"]["owner_role"], "capacity-actor")
		self.assertEqual(by_key[f"dead_lift:{ro_cold.name}"]["priority"], "Critical")

		self.assertIn(f"checkout_ready:{ro_done.name}", by_key)
		self.assertEqual(by_key[f"checkout_ready:{ro_done.name}"]["owner_role"], "billing-actor")

		self.assertIn(f"stale_pending_payment:{tx.name}", by_key)
		self.assertEqual(by_key[f"stale_pending_payment:{tx.name}"]["owner_role"], "billing-actor")
		self.assertEqual(by_key[f"stale_pending_payment:{tx.name}"]["parent_key"], f"RO:{ro_done.name}")

		self.assertIn(f"overdue_po:{po.name}", by_key)
		self.assertEqual(by_key[f"overdue_po:{po.name}"]["owner_role"], "parts-actor")
		self.assertEqual(by_key[f"overdue_po:{po.name}"]["parent_key"], "")

		self.assertIn(f"low_stock_reorder:{item_low.name}", by_key)
		self.assertEqual(by_key[f"low_stock_reorder:{item_low.name}"]["owner_role"], "parts-actor")
		self.assertEqual(by_key[f"low_stock_reorder:{item_low.name}"]["parent_key"], "")

		draft_key = f"stranded_draft_ledger:Sales Invoice:{si.name}"
		self.assertIn(draft_key, by_key)
		self.assertEqual(by_key[draft_key]["owner_role"], "billing-actor")
		self.assertEqual(by_key[draft_key]["parent_key"], f"RO:{ro_done.name}")

		self.assertIn(f"SE:{se_cancelled.name}", res["data"]["closed_parent_keys"])

	def test_outbox_emitters_quiet_vs_actionable_and_dismiss(self):
		"""Verify tech_capture, portal, Square, self-serve, Telnyx, inspection emitters and dismiss_shop_action_item."""
		_cust, _veh, ro = self._create_ro(
			status="Draft Estimate",
			services=[
				{
					"service_title": "Brake Pad Inspection",
					"status": "Approved",
					"labor_hours": 1.0,
					"labor_rate": 150.0,
					"labor_amount": 150.0,
					"total_amount": 150.0,
				}
			],
		)

		# 1. tech_capture via emit_tech_capture_signal
		from ism.board.projections import ensure_thread_for_ro

		tkey = ensure_thread_for_ro(ro.name)
		self.track("Shop Board Thread", tkey)
		board_ev = frappe.get_doc(
			{
				"doctype": "Shop Board Event",
				"thread": tkey,
				"thread_type": "REPAIR_ORDER",
				"repair_order": ro.name,
				"actor_type": "TECH",
				"actor_user": "Administrator",
				"payload_type": "TEXT",
				"body_text": "Front pads at 2mm",
				"event_timestamp": now_datetime(),
				"ai_status": "NONE",
				"resolution_state": "NONE",
			}
		).insert(ignore_permissions=True)
		self.track(board_ev)
		media = [{"file_ref": "file_abc", "filename": "pad.jpg", "content_type": "image/jpeg", "media_type": "image"}]
		tc_sai = emit_tech_capture_signal(board_ev, ro_name=ro.name, text="Front pads at 2mm", media_refs=media)
		self.assertTrue(tc_sai)
		self.track("Shop Action Item", tc_sai)

		# 2. Quiet square_payment_received vs actionable square_payment_exception
		sq_ok = _emit_payment_alert(
			ro_name=ro.name,
			tx_name="PAYTX-OK-1",
			square_payment_id="sq_ok_1",
			kind="payment_received",
			title=f"Square Deposit Received for {ro.name}",
			priority="Medium",
			details="Received $200.00 CAD",
			publish_realtime=False,
		)
		self.track("Shop Action Item", sq_ok)
		sq_err = _emit_payment_alert(
			ro_name=ro.name,
			tx_name="PAYTX-ERR-1",
			square_payment_id="sq_err_1",
			kind="amount_mismatch",
			title=f"Square Mismatch on {ro.name}",
			priority="Critical",
			details="Amount mismatch",
			publish_realtime=False,
		)
		self.track("Shop Action Item", sq_err)

		# 3. Portal quote decision (task) & PIN/Phone Key (quiet parent_comment)
		ro.approval_status = "Approved"
		ro.authorized_by = "Portal Signer"
		with patch("frappe.publish_realtime"):
			emit_portal_quote_approved_event(ro, {"row1": "Approved"}, "Portal Signer")
			emit_portal_pin_submitted_event(ro.name, "Provided")
			emit_portal_phone_key_submitted_event(ro.name, "Provided")

		# 4. Self-serve booking (intake-router) & reschedule (capacity-actor)
		se_book = self.create_test_schedule_entry(scheduled_date=today())
		with patch("frappe.publish_realtime"):
			book_sai = emit_scheduling_domain_event(
				"self_serve_booking_created",
				{"schedule_entry": se_book.name, "customer_display": "Jane Doe", "scheduled_date": today()},
			)
			resched_sai = emit_scheduling_domain_event(
				"self_serve_appointment_rescheduled",
				{"schedule_entry": se_book.name, "customer_display": "Jane Doe", "scheduled_date": today(), "reschedule_count": 1},
			)
		self.track("Shop Action Item", book_sai)
		self.track("Shop Action Item", resched_sai)

		# 5. Desk inspection Red/Yellow findings hook
		ro.append("inspection_items", {"inspection_description": "Front Brake Pads", "status": "Fail", "notes": "2mm left"})
		ro.save(ignore_permissions=True)

		# 6. Telnyx inbound SMS + STOP opt-out + delivery failure
		inbound_ev_id = f"ev_in_{frappe.generate_hash(length=6)}"
		process_telnyx_webhook_event(
			{
				"data": {
					"id": inbound_ev_id,
					"event_type": "message.received",
					"payload": {
						"id": f"msg_in_{frappe.generate_hash(length=6)}",
						"from": {"phone_number": "+14165550188"},
						"to": [{"phone_number": "+14165550100"}],
						"text": "Is my Model 3 ready today?",
					},
				}
			}
		)
		stop_ev_id = f"ev_stop_{frappe.generate_hash(length=6)}"
		process_telnyx_webhook_event(
			{
				"data": {
					"id": stop_ev_id,
					"event_type": "message.received",
					"payload": {
						"id": f"msg_stop_{frappe.generate_hash(length=6)}",
						"from": {"phone_number": "+14165550188"},
						"to": [{"phone_number": "+14165550100"}],
						"text": "STOP",
					},
				}
			}
		)
		out_audit = frappe.get_doc(
			{
				"doctype": "SMS Audit Log",
				"direction": "Outbound",
				"provider": "Telnyx",
				"message_type": "Notification",
				"phone_e164": "+14165550188",
				"provider_message_id": f"msg_fail_{frappe.generate_hash(length=6)}",
				"status": "Queued",
				"reference_doctype": "Repair Order",
				"reference_name": ro.name,
			}
		).insert(ignore_permissions=True)
		self.track(out_audit)
		process_telnyx_webhook_event(
			{
				"data": {
					"id": f"ev_fail_{frappe.generate_hash(length=6)}",
					"event_type": "message.finalized",
					"payload": {
						"id": out_audit.provider_message_id,
						"to": [{"phone_number": "+14165550188", "status": "delivery_failed"}],
						"errors": [{"code": "40002", "detail": "Carrier rejected message"}],
					},
				}
			}
		)

		res = get_open_signals(limit=500)
		by_key = {s["signal_key"]: s for s in res["data"]["signals"]}

		# Track all outbox Shop Action Items, SMS Audit Logs, and SMS Opt Outs created in this test
		for sai_name in frappe.get_all(
			"Shop Action Item",
			filters={"reference_doctype": "Repair Order", "reference_name": ro.name},
			pluck="name",
		):
			self.track("Shop Action Item", sai_name)
		for audit_name in frappe.get_all("SMS Audit Log", filters={"phone_e164": "+14165550188"}, pluck="name"):
			self.track("SMS Audit Log", audit_name)
		if frappe.db.exists("SMS Opt Out", "+14165550188"):
			self.track("SMS Opt Out", "+14165550188")

		# Check tech_capture
		tc_sig = by_key[f"tech_capture:{board_ev.name}"]
		self.assertEqual(tc_sig["owner_role"], "car-worker")
		self.assertEqual(tc_sig["delivery_mode"], "task")
		self.assertEqual(tc_sig["board_event"], board_ev.name)
		self.assertEqual(len(tc_sig["media_refs"]), 1)
		self.assertEqual(tc_sig["media_refs"][0]["file_ref"], "file_abc")

		# Check quiet vs actionable Square
		self.assertEqual(by_key["square:payment_received:sq_ok_1"]["delivery_mode"], "parent_comment")
		self.assertEqual(by_key["square:payment_received:sq_ok_1"]["owner_role"], "")
		self.assertEqual(by_key["square:amount_mismatch:sq_err_1"]["delivery_mode"], "task")
		self.assertEqual(by_key["square:amount_mismatch:sq_err_1"]["owner_role"], "billing-actor")

		# Check portal quote vs PIN/Phone Key
		self.assertEqual(by_key[f"portal:approval:{ro.name}"]["owner_role"], "car-worker")
		self.assertEqual(by_key[f"portal:approval:{ro.name}"]["delivery_mode"], "task")
		self.assertEqual(by_key[f"portal:pin:{ro.name}"]["delivery_mode"], "parent_comment")
		self.assertEqual(by_key[f"portal:pin:{ro.name}"]["owner_role"], "")
		self.assertEqual(by_key[f"portal:phone_key:{ro.name}"]["delivery_mode"], "parent_comment")

		# Check self-serve booking & reschedule
		self.assertEqual(by_key[f"self_serve_booking:{se_book.name}"]["owner_role"], "intake-router")
		self.assertEqual(by_key[f"self_serve_booking:{se_book.name}"]["parent_key"], f"SE:{se_book.name}")
		self.assertEqual(by_key[f"self_serve_reschedule:{se_book.name}:1"]["owner_role"], "capacity-actor")

		# Check Desk inspection findings
		insp_sig = by_key[f"desk_inspection:{ro.name}"]
		self.assertEqual(insp_sig["signal_kind"], "desk_inspection_findings")
		self.assertEqual(insp_sig["owner_role"], "car-worker")

		# Check Telnyx signals
		self.assertEqual(by_key[f"sms:inbound:{inbound_ev_id}"]["owner_role"], "comms-actor")
		self.assertEqual(by_key[f"sms:inbound:{inbound_ev_id}"]["parent_key"], f"RO:{ro.name}")
		self.assertEqual(by_key[f"sms:opt_out:+14165550188:{stop_ev_id}"]["owner_role"], "comms-actor")
		self.assertEqual(by_key[f"sms:delivery_failed:{out_audit.name}"]["owner_role"], "comms-actor")

		# Check dismiss_shop_action_item & resolve_shop_action_item(status="Dismissed")
		dismiss_res = dismiss_shop_action_item(action_item=tc_sai, reason="Cancelled in Paperclip")
		self.assertTrue(dismiss_res["success"])
		self.assertEqual(dismiss_res["data"]["status"], "Dismissed")
		self.assertEqual(frappe.db.get_value("Shop Action Item", tc_sai, "status"), "Dismissed")

		resolve_dismiss = resolve_shop_action_item(
			action_item=sq_err,
			resolution_notes="Dismissed via resolve API",
			status="Dismissed",
		)
		self.assertTrue(resolve_dismiss["success"])
		self.assertEqual(resolve_dismiss["data"]["status"], "Dismissed")

		# Dismissed items no longer appear in get_open_signals
		after_keys = {s["signal_key"] for s in get_open_signals(limit=500)["data"]["signals"]}
		self.assertNotIn(f"tech_capture:{board_ev.name}", after_keys)
		self.assertNotIn("square:amount_mismatch:sq_err_1", after_keys)

	def test_nudge_paperclip_bridge_signing_and_fail_open(self):
		"""Verify nudge_paperclip_bridge signs HMAC header via after_commit and never raises when unreachable."""
		callbacks: list = []
		fake_after_commit = SimpleNamespace(add=lambda fn: callbacks.append(fn))

		# Unconfigured URL -> no-op
		with (
			patch.object(frappe, "conf", frappe._dict({})),
			patch.object(frappe.db, "after_commit", fake_after_commit),
		):
			nudge_paperclip_bridge(reason="test_noop")
		self.assertEqual(callbacks, [])

		# Configured URL + secret -> signs X-ISM-Signature and calls requests.post(timeout=1.0)
		with (
			patch.object(
				frappe,
				"conf",
				frappe._dict(
					{
						"ism_paperclip_bridge_url": "http://127.0.0.1:3190",
						"ism_paperclip_webhook_secret": "test-hmac-secret",
					}
				),
			),
			patch.object(frappe.db, "after_commit", fake_after_commit),
		):
			nudge_paperclip_bridge(reason="tech_capture")

		self.assertEqual(len(callbacks), 1)
		with patch("ism.signals.requests.post", return_value=MagicMock(status_code=200)) as mock_post:
			callbacks[0]()
		mock_post.assert_called_once()
		url_arg = mock_post.call_args.args[0]
		self.assertEqual(url_arg, "http://127.0.0.1:3190/hooks/frappe")
		self.assertEqual(mock_post.call_args.kwargs["timeout"], 1.0)
		self.assertFalse(mock_post.call_args.kwargs["allow_redirects"])
		raw_body = mock_post.call_args.kwargs["data"]
		expected_sig = "sha256=" + hmac.new(b"test-hmac-secret", raw_body, hashlib.sha256).hexdigest()
		self.assertEqual(mock_post.call_args.kwargs["headers"]["X-ISM-Signature"], expected_sig)

		# Network error is logged cleanly without raising
		mock_logger = MagicMock()
		with (
			patch("ism.signals.requests.post", side_effect=OSError("connection refused")),
			patch("ism.signals.frappe.logger", return_value=mock_logger) as mock_get_logger,
		):
			callbacks[0]()
		mock_get_logger.assert_called_once_with("ism.signals")
		mock_logger.warning.assert_called_once()
		self.assertIn("connection refused", str(mock_logger.warning.call_args))

		# Unknown signal_kind rejected
		with self.assertRaises(ValueError):
			upsert_system_action_item("nonexistent_kind", title="Bad")

	def test_stranded_draft_ledger_skips_ro_and_per_queries_when_no_drafts(self):
		"""CH-1135: Zero RO/PER queries when no stranded drafts exist; scoped attribution when present."""
		from ism.signals import _evaluate_stranded_draft_ledger_signals

		ref_now = now_datetime()
		old_ts = add_to_date(ref_now, minutes=-120)

		# Case 1: Zero stranded drafts -> must NOT query Repair Order or Payment Entry Reference
		queried_doctypes: list[str] = []

		def _empty_get_all(doctype, *args, **kwargs):
			queried_doctypes.append(doctype)
			return []

		with patch.object(frappe, "get_all", side_effect=_empty_get_all):
			empty_results = _evaluate_stranded_draft_ledger_signals(ref_now)

		self.assertEqual(empty_results, [])
		self.assertNotIn("Repair Order", queried_doctypes)
		self.assertNotIn("Payment Entry Reference", queried_doctypes)

		# Case 2: Stranded draft SI & PE -> scoped PER/RO queries and accurate RO attribution
		captured_filters: dict[str, dict] = {}

		def _populated_get_all(doctype, *args, **kwargs):
			filters = kwargs.get("filters") or {}
			captured_filters[doctype] = filters
			if doctype == "Sales Invoice":
				return [
					{
						"name": "SINV-DRAFT-1",
						"creation": old_ts,
						"modified": old_ts,
						"customer": "Cust A",
						"grand_total": 250.0,
					}
				]
			if doctype == "Purchase Invoice":
				return []
			if doctype == "Payment Entry":
				return [
					{
						"name": "PE-DRAFT-1",
						"creation": old_ts,
						"modified": old_ts,
						"party": "Cust B",
						"paid_amount": 120.0,
					}
				]
			if doctype == "Payment Entry Reference":
				return [{"parent": "PE-DRAFT-1", "reference_name": "SINV-PAID-2"}]
			if doctype == "Repair Order":
				return [
					{"name": "RO-1", "sales_invoice": "SINV-DRAFT-1"},
					{"name": "RO-2", "sales_invoice": "SINV-PAID-2"},
				]
			return []

		with patch.object(frappe, "get_all", side_effect=_populated_get_all):
			results = _evaluate_stranded_draft_ledger_signals(ref_now)

		self.assertEqual(
			captured_filters["Payment Entry Reference"]["parent"],
			["in", ["PE-DRAFT-1"]],
		)
		self.assertEqual(
			captured_filters["Repair Order"]["sales_invoice"],
			["in", ["SINV-DRAFT-1", "SINV-PAID-2"]],
		)
		by_key = {sig["signal_key"]: sig for sig in results}
		self.assertEqual(by_key["stranded_draft_ledger:Sales Invoice:SINV-DRAFT-1"]["ro_name"], "RO-1")
		self.assertEqual(by_key["stranded_draft_ledger:Payment Entry:PE-DRAFT-1"]["ro_name"], "RO-2")

	def test_checkout_ready_emits_for_uninvoiced_work_completed_ro_when_released(self):
		"""CH-1137: Uninvoiced Work Completed RO (outstanding_amount=None, grand_total>0) emits checkout_ready."""
		from ism.signals import _evaluate_ro_derived_signals

		ref_now = now_datetime()
		base_ro = {
			"status": "Work Completed",
			"approval_status": "Approved",
			"customer_name": "Test Customer",
			"vehicle_display": "2023 Tesla Model 3",
			"grand_total": 450.0,
			"modified": ref_now,
		}
		active_ros = [
			{**base_ro, "name": "RO-UNINVOICED-REL", "outstanding_amount": None, "vehicle_released": 1},
			{**base_ro, "name": "RO-PAID-REL", "outstanding_amount": 0.0, "vehicle_released": 1},
			{**base_ro, "name": "RO-PAID-UNREL", "outstanding_amount": 0.0, "vehicle_released": 0},
		]

		signals = _evaluate_ro_derived_signals(active_ros, [], today(), ref_now)
		checkout_by_ro = {
			sig["ro_name"]: sig for sig in signals if sig["signal_kind"] == "checkout_ready"
		}

		self.assertIn("RO-UNINVOICED-REL", checkout_by_ro)
		self.assertEqual(checkout_by_ro["RO-UNINVOICED-REL"]["fingerprint_basis"]["outstanding_amount"], 450.0)
		self.assertNotIn("RO-PAID-REL", checkout_by_ro)
		self.assertIn("RO-PAID-UNREL", checkout_by_ro)
