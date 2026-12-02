# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.utils import now_datetime

from ism.board.contracts import (
	BOARD_STATUSES,
	PAYLOAD_TYPES,
	RESOLUTION_STATES,
	THREAD_TYPES,
	BoardContractError,
	parse_ro_from_thread_key,
	ro_thread_key,
)
from ism.board.projections import (
	ensure_thread_for_ro,
	get_thread_projection,
	project_external_domain_event,
	recompute_thread_projection,
	resolve_thread_key,
)
from ism.ism.doctype.shop_action_item.shop_action_item import create_shop_action_item
from ism.tests.base import ISMTestCase


class TestBoardSchemaAndProjections(ISMTestCase):
	def _create_ro(self, **ro_kwargs):
		customer = self.create_test_customer()
		vehicle = self.create_test_vehicle(
			customer=customer.name,
			model_year=2023,
			model="Model Y",
			manufacturer="Tesla",
		)
		return self.create_test_repair_order(customer.name, vehicle.name, **ro_kwargs)

	def _insert_event(self, ro_or_thread_key: str, **kwargs):
		ro_name = parse_ro_from_thread_key(ro_or_thread_key) or ro_or_thread_key
		doc = frappe.get_doc(
			{
				"doctype": "Shop Board Event",
				"repair_order": ro_name,
				"event_timestamp": now_datetime(),
				"actor_type": kwargs.pop("actor_type", "TECH"),
				"payload_type": kwargs.pop("payload_type", "TEXT"),
				"body_text": kwargs.pop("body_text", "Test capture"),
				**kwargs,
			}
		).insert(ignore_permissions=True)
		return self.track(doc)

	def test_contracts_and_thread_keys(self):
		self.assertEqual(THREAD_TYPES, ("REPAIR_ORDER",))
		self.assertIn("NEEDS_ACTION", BOARD_STATUSES)
		self.assertNotIn("BLOCKED_DECISION", BOARD_STATUSES)
		self.assertNotIn("ACTION_CARD", PAYLOAD_TYPES)
		self.assertEqual(RESOLUTION_STATES, ("NONE", "PENDING", "RESOLVED", "REJECTED"))

		self.assertEqual(ro_thread_key("RO-2026-00001"), "RO:RO-2026-00001")
		self.assertEqual(ro_thread_key("RO:RO-2026-00001"), "RO:RO-2026-00001")
		self.assertEqual(parse_ro_from_thread_key("RO:RO-2026-00001"), "RO-2026-00001")
		self.assertIsNone(parse_ro_from_thread_key("SHOP:INTAKE"))

		with self.assertRaises(BoardContractError):
			ro_thread_key("   ")

	def test_reject_legacy_singletons_and_verify_shop_board_thread_absent(self):
		# Legacy singleton keys must be rejected by resolve_thread_key
		for legacy_key in ("SHOP:INTAKE", "SHOP:AP_RECEIVING", "SHOP:DISPATCH", "INTAKE"):
			with self.assertRaises(BoardContractError):
				resolve_thread_key(thread_key=legacy_key)

		# Phase 4: Shop Board Thread DocType & table are eliminated
		self.assertFalse(frappe.db.exists("DocType", "Shop Board Thread"))
		self.assertFalse(frappe.db.table_exists("Shop Board Thread"))
		self.assertFalse(frappe.db.has_column("Shop Board Event", "thread"))

		# Shop Board Event requires repair_order
		with self.assertRaises((frappe.MandatoryError, frappe.ValidationError)):
			frappe.get_doc(
				{
					"doctype": "Shop Board Event",
					"actor_type": "TECH",
					"payload_type": "TEXT",
					"body_text": "Missing RO link",
				}
			).insert(ignore_permissions=True)

	def test_derived_projection_on_ro_insert_and_resolve_thread_key(self):
		ro = self._create_ro()
		expected_key = ro_thread_key(ro.name)
		self.assertFalse(frappe.db.table_exists("Shop Board Thread"))

		proj = get_thread_projection(expected_key)
		self.assertEqual(proj["thread_key"], expected_key)
		self.assertEqual(proj["thread_id"], expected_key)
		self.assertEqual(proj["repair_order"], ro.name)
		self.assertEqual(proj["customer"], ro.customer)
		self.assertEqual(proj["vehicle"], ro.vehicle)
		self.assertEqual(proj["board_status"], "ACTIVE")
		self.assertIn(ro.name, proj["title"])

		# resolve_thread_key accepts canonical key, bare RO name, and repair_order kwarg
		self.assertEqual(resolve_thread_key(thread_key=expected_key), expected_key)
		self.assertEqual(resolve_thread_key(thread_key=ro.name), expected_key)
		self.assertEqual(resolve_thread_key(repair_order=ro.name), expected_key)
		self.assertEqual(ensure_thread_for_ro(ro.name), expected_key)

	def test_event_immutability_and_trash_guard(self):
		ro = self._create_ro()
		ev = self._insert_event(
			ro.name,
			body_text="Original capture text",
			idempotency_key=f"idem-{frappe.generate_hash(length=8)}",
			payload_type="TEXT",
		)

		# Deleting must fail even under in_test unless in_board_teardown is active
		with self.assertRaises(frappe.ValidationError):
			frappe.delete_doc("Shop Board Event", ev.name, ignore_permissions=True)

		# Editing immutable core field must fail
		ev.reload()
		ev.body_text = "Tampered text"
		with self.assertRaises(frappe.ValidationError):
			ev.save(ignore_permissions=True)

		# Updating non-immutable metadata tag must succeed while preserving body_text
		ev.reload()
		ev.intent_tag = "BLOCKER"
		ev.save(ignore_permissions=True)

		ev.reload()
		self.assertEqual(ev.intent_tag, "BLOCKER")
		self.assertEqual(ev.body_text, "Original capture text")

	def test_derived_projection_state_transitions_and_blocked_since(self):
		ro = self._create_ro()
		thread_key = ro_thread_key(ro.name)

		# 1. Start ACTIVE
		proj = recompute_thread_projection(thread_key, publish=False)
		self.assertEqual(proj["board_status"], "ACTIVE")
		self.assertIsNone(proj["blocked_since"])

		# 2. Transition to WAITING_CUSTOMER via Pending Approval
		ro.db_set("approval_status", "Pending Approval")
		proj_wait = recompute_thread_projection(thread_key, publish=False)
		self.assertEqual(proj_wait["board_status"], "WAITING_CUSTOMER")
		self.assertIsNotNone(proj_wait["blocked_since"])

		# 3. Transition to BLOCKED_PARTS via manual_parts_hold
		ro.db_set("manual_parts_hold", 1)
		proj_parts = recompute_thread_projection(thread_key, publish=False)
		self.assertEqual(proj_parts["board_status"], "BLOCKED_PARTS")
		self.assertIsNotNone(proj_parts["blocked_since"])

		# 4. Clear parts hold, add open Shop Action Item -> NEEDS_ACTION
		ro.db_set("manual_parts_hold", 0)
		sai_name = create_shop_action_item(
			title="Order Front Left Control Arm",
			category="Inventory / Parts",
			priority="High",
			reference_doctype="Repair Order",
			reference_name=ro.name,
			source="Agent",
		)
		self.track("Shop Action Item", sai_name)
		proj_action = recompute_thread_projection(thread_key, publish=False)
		self.assertEqual(proj_action["board_status"], "NEEDS_ACTION")
		self.assertEqual(proj_action["open_action_count"], 1)
		self.assertIsNotNone(proj_action["blocked_since"])

		# 5. Resolve Shop Action Item and clear approval -> ACTIVE & clears blocked_since
		sai_doc = frappe.get_doc("Shop Action Item", sai_name)
		sai_doc.status = "Resolved"
		sai_doc.save(ignore_permissions=True)
		ro.db_set({"manual_parts_hold": 0, "approval_status": "Not Sent"})

		proj_active = recompute_thread_projection(thread_key, publish=False)
		self.assertEqual(proj_active["board_status"], "ACTIVE")
		self.assertEqual(proj_active["open_action_count"], 0)
		self.assertIsNone(proj_active["blocked_since"])

		# 6. Closed RO -> CLOSED
		ro.db_set("status", "Closed / Released")
		proj_closed = recompute_thread_projection(thread_key, publish=False)
		self.assertEqual(proj_closed["board_status"], "CLOSED")
		self.assertIsNone(proj_closed["blocked_since"])

	def test_schedule_entry_sync_and_realtime_broadcast(self):
		manifest = self.get_manifest()
		ro = self._create_ro()
		thread_key = ro_thread_key(ro.name)
		bay = next(iter(manifest.bays.values()))
		tech = next(iter(manifest.techs.values()))

		se = self.create_test_schedule_entry(
			repair_order=ro.name,
			customer=ro.customer,
			repair_vehicle=ro.vehicle,
			entry_type="Repair",
			service_bay=bay,
			assigned_technician=tech,
		)
		with patch("frappe.publish_realtime") as mock_rt:
			se.notes = "Updated bay assignment"
			se.save(ignore_permissions=True)

			proj = get_thread_projection(thread_key)
			self.assertEqual(proj["bay"], bay)
			self.assertEqual(proj["assigned_technician"], tech)
			self.assertIn(bay, proj["title"])

			rt_events = [call.args[0] for call in mock_rt.call_args_list]
			self.assertIn("ism_board_projection", rt_events)
			self.assertIn("ism_board_thread_summary", rt_events)
			for call in mock_rt.call_args_list:
				if call.args[0] == "ism_board_projection":
					self.assertEqual(call.kwargs.get("doctype"), "Repair Order")
					self.assertEqual(call.kwargs.get("docname"), ro.name)
					self.assertTrue(call.kwargs.get("after_commit"))
				if call.args[0] == "ism_board_thread_summary":
					self.assertTrue(call.kwargs.get("after_commit"))

	def test_board_thread_list_detail_delta_and_event_vehicle_display(self):
		"""Derived board thread list, detail, delta, and event metadata include vehicle_info & thread_id."""
		import json

		from ism.api.board import get_board_thread, get_thread_delta, list_board_threads
		from ism.ism.doctype.repair_vehicle.vin_decoder import compute_vin_check_digit

		cust = self.create_test_customer()
		template = "7SAYGDEE0PF667788"  # 2023 Model Y
		vin = f"{template[:8]}{compute_vin_check_digit(template)}{template[9:]}"
		veh = self.create_test_vehicle(
			vin=vin,
			customer=cust.name,
			color="Pearl White",
			license_plate="brd 404",
		)
		ro = self.create_test_repair_order(customer=cust.name, vehicle=veh.name, odometer_in=19000)
		thread_key = ensure_thread_for_ro(ro.name)

		expected_display = "2023 Pearl White Model Y (BRD 404)"
		listed = list_board_threads(query=ro.name)
		threads = listed.get("threads") or []
		row = next((t for t in threads if t.get("thread_key") == thread_key), None)
		self.assertIsNotNone(row)
		self.assertEqual(row.get("thread_id"), thread_key)
		self.assertIn(expected_display, row.get("title", ""))
		self.assertEqual(row.get("vehicle_display"), expected_display)
		self.assertEqual(row["vehicle_info"]["color"], "Pearl White")
		self.assertEqual(row["vehicle_info"]["license_plate"], "BRD 404")

		detail = get_board_thread(thread_key=thread_key)
		thread_obj = detail["thread"]
		self.assertEqual(thread_obj.get("thread_id"), thread_key)
		self.assertIn(expected_display, thread_obj.get("title", ""))
		self.assertEqual(thread_obj.get("vehicle_display"), expected_display)
		self.assertEqual(thread_obj["vehicle_info"]["display"], expected_display)
		self.assertEqual(thread_obj["vehicle_info"]["compact_display"], "Pearl White Model Y")

		# Delta with matching projection_version reports changed=False; after RO change reports changed=True
		initial_ver = thread_obj["projection_version"]
		delta_same = get_thread_delta(thread_key=thread_key, known_projection_version=initial_ver)
		self.assertFalse(delta_same["changed"])
		self.assertEqual(delta_same["projection_version"], initial_ver)
		self.assertEqual(delta_same["thread_id"], thread_key)

		ro.db_set("manual_parts_hold", 1)
		delta_changed = get_thread_delta(thread_key=thread_key, known_projection_version=initial_ver)
		self.assertTrue(delta_changed["changed"])
		self.assertNotEqual(delta_changed["projection_version"], initial_ver)
		self.assertEqual(delta_changed["thread"]["board_status"], "BLOCKED_PARTS")

		ev_name = project_external_domain_event(
			"portal_pin_submitted",
			{"repair_order": ro.name, "summary": "PIN submitted"},
			idempotency_key=f"ext-veh:{frappe.generate_hash(length=8)}",
		)
		self.assertIsNotNone(ev_name)
		self.track("Shop Board Event", ev_name)
		raw_meta = frappe.db.get_value("Shop Board Event", ev_name, "metadata_json")
		meta = json.loads(raw_meta)
		self.assertEqual(meta.get("vehicle_display"), expected_display)
		self.assertEqual(meta.get("vehicle_color"), "Pearl White")
		self.assertEqual(meta.get("license_plate"), "BRD 404")
		self.assertEqual(meta["vehicle_info"]["display"], expected_display)

	def test_recompute_thread_projection_is_lock_free_and_zero_thread_table(self):
		"""Phase 4 (CH-1136): derived projection takes ZERO FOR UPDATE / LOCK IN SHARE MODE locks."""
		ro = self._create_ro(status="Authorized - In Progress", approval_status="Approved")
		thread_key = ensure_thread_for_ro(ro.name)

		ev = self._insert_event(
			ro.name,
			payload_type="TEXT",
			body_text="Verify brake line torque",
		)
		self.assertTrue(ev.name)
		sai_name = create_shop_action_item(
			title="Verify brake line torque",
			category="Shop Floor Discrepancy",
			priority="High",
			reference_doctype="Repair Order",
			reference_name=ro.name,
			source="Agent",
		)
		self.track("Shop Action Item", sai_name)

		real_sql = frappe.db.sql
		executed_queries: list[str] = []

		def _spy_sql(query, values=None, *args, **kwargs):
			if isinstance(query, str):
				executed_queries.append(query)
			return real_sql(query, values, *args, **kwargs)

		with patch.object(frappe.db, "sql", side_effect=_spy_sql):
			projection = recompute_thread_projection(thread_key, publish=False)

		self.assertEqual(projection["open_action_count"], 1)
		self.assertEqual(projection["exception_event_count"], 1)
		self.assertEqual(projection["board_status"], "NEEDS_ACTION")
		self.assertEqual(projection["last_event_preview"], "Verify brake line torque")
		self.assertEqual(projection["thread_id"], thread_key)

		lock_queries = [
			q
			for q in executed_queries
			if "FOR UPDATE" in q.upper() or "LOCK IN SHARE MODE" in q.upper()
		]
		self.assertEqual(lock_queries, [], f"Expected lock-free derived projection, got: {lock_queries}")
		thread_table_queries = [q for q in executed_queries if "tabShop Board Thread" in q]
		self.assertEqual(thread_table_queries, [])

	def test_phase4_drop_shop_board_thread_patch_is_idempotent(self):
		"""Phase 4 migration patch safely re-runs when Shop Board Thread is already eliminated."""
		from ism.patches.v1_0 import phase4_drop_shop_board_thread

		phase4_drop_shop_board_thread.execute()
		phase4_drop_shop_board_thread.execute()
		self.assertFalse(frappe.db.exists("DocType", "Shop Board Thread"))
		self.assertFalse(frappe.db.table_exists("Shop Board Thread"))
		self.assertFalse(frappe.db.has_column("Shop Board Event", "thread"))

	def test_project_external_domain_event_duplicate_entry_uses_locking_current_read(self):
		"""CH-1134: project_external_domain_event recovers event name via LOCK IN SHARE MODE."""
		ro = self._create_ro(status="Authorized - In Progress", approval_status="Approved")

		idem_key = f"ch1134-proj-{frappe.generate_hash(length=8)}"
		existing = self._insert_event(
			ro.name,
			actor_type="SYSTEM",
			payload_type="STATE_MUTATION",
			body_text="Concurrent domain event",
			idempotency_key=idem_key,
		)

		real_get_value = frappe.db.get_value
		real_get_doc = frappe.get_doc
		real_sql = frappe.db.sql
		lock_queries: list[str] = []

		def _stale_get_value(doctype, *args, **kwargs):
			if doctype == "Shop Board Event":
				return None
			return real_get_value(doctype, *args, **kwargs)

		def _dup_get_doc(*args, **kwargs):
			if args and isinstance(args[0], dict) and args[0].get("doctype") == "Shop Board Event":
				class _DupDoc:
					def insert(self, **_kw):
						raise frappe.DuplicateEntryError("Shop Board Event", idem_key)

				return _DupDoc()
			return real_get_doc(*args, **kwargs)

		def _spy_sql(query, values=None, *args, **kwargs):
			if isinstance(query, str) and "LOCK IN SHARE MODE" in query.upper():
				lock_queries.append(query)
			return real_sql(query, values, *args, **kwargs)

		with (
			patch.object(frappe.db, "get_value", side_effect=_stale_get_value),
			patch.object(frappe, "get_doc", side_effect=_dup_get_doc),
			patch.object(frappe.db, "sql", side_effect=_spy_sql),
		):
			resolved_name = project_external_domain_event(
				"PORTAL_QUOTE_APPROVED",
				{"repair_order": ro.name, "summary": "Concurrent domain event"},
				idempotency_key=idem_key,
			)

		self.assertEqual(resolved_name, existing.name)
		self.assertTrue(any("tabShop Board Event" in q for q in lock_queries))
