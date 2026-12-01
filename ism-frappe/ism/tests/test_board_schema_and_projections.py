# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from __future__ import annotations

import json
from datetime import timedelta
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

	def _insert_event(self, thread_key, **kwargs):
		doc = frappe.get_doc(
			{
				"doctype": "Shop Board Event",
				"thread": thread_key,
				"event_timestamp": now_datetime(),
				"actor_type": kwargs.pop("actor_type", "TECH"),
				"payload_type": kwargs.pop("payload_type", "TEXT"),
				"body_text": kwargs.pop("body_text", "Test capture"),
				"resolution_state": kwargs.pop("resolution_state", "NONE"),
				**kwargs,
			}
		).insert(ignore_permissions=True)
		return self.track(doc)

	def _create_supplier(self, suffix: str) -> str:
		sup_name = f"BoardClearingSup-{suffix}-{frappe.generate_hash(length=5)}"
		sup = frappe.get_doc(
			{
				"doctype": "Supplier",
				"supplier_name": sup_name,
				"supplier_group": frappe.db.get_value("Supplier Group", {}, "name") or "All Supplier Groups",
			}
		).insert(ignore_permissions=True)
		self.track(sup)
		return sup.name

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

	def test_reject_legacy_singletons_and_validate_active_ro_threads(self):
		# Legacy singleton keys must be rejected by resolve_thread_key
		for legacy_key in ("SHOP:INTAKE", "SHOP:AP_RECEIVING", "SHOP:DISPATCH", "INTAKE"):
			with self.assertRaises(BoardContractError):
				resolve_thread_key(thread_key=legacy_key)

		# ShopBoardThread.validate() must reject non-REPAIR_ORDER thread_type or empty repair_order
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Shop Board Thread",
					"thread_key": "SHOP:INTAKE",
					"thread_type": "INTAKE",
					"title": "Legacy Intake",
				}
			).insert(ignore_permissions=True)

		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Shop Board Thread",
					"thread_key": "RO:ORPHAN-NO-RO",
					"thread_type": "REPAIR_ORDER",
					"repair_order": None,
					"title": "Missing RO Link",
				}
			).insert(ignore_permissions=True)

	def test_auto_provision_on_ro_insert_and_resolve_thread_key(self):
		ro = self._create_ro()
		expected_key = ro_thread_key(ro.name)
		self.assertTrue(frappe.db.exists("Shop Board Thread", expected_key))

		thread = frappe.get_doc("Shop Board Thread", expected_key)
		self.assertEqual(thread.thread_type, "REPAIR_ORDER")
		self.assertEqual(thread.repair_order, ro.name)
		self.assertEqual(thread.customer, ro.customer)
		self.assertEqual(thread.vehicle, ro.vehicle)
		self.assertEqual(thread.board_status, "ACTIVE")
		self.assertIn(ro.name, thread.title)

		# resolve_thread_key accepts canonical key, bare RO name, and repair_order kwarg
		self.assertEqual(resolve_thread_key(thread_key=expected_key), expected_key)
		self.assertEqual(resolve_thread_key(thread_key=ro.name), expected_key)
		self.assertEqual(resolve_thread_key(repair_order=ro.name), expected_key)

		# Lazy ensure works if thread was missing
		frappe.delete_doc("Shop Board Thread", expected_key, force=True, ignore_permissions=True)
		self.assertFalse(frappe.db.exists("Shop Board Thread", expected_key))
		self.assertEqual(ensure_thread_for_ro(ro.name), expected_key)
		self.assertTrue(frappe.db.exists("Shop Board Thread", expected_key))

	def test_event_immutability_and_trash_guard(self):
		ro = self._create_ro()
		thread_key = ro_thread_key(ro.name)
		ev = self._insert_event(
			thread_key,
			body_text="Original capture text",
			idempotency_key=f"idem-{frappe.generate_hash(length=8)}",
			resolution_state="PENDING",
			payload_type="TEXT",
			target_role="MANAGER",
		)

		# Deleting must fail even under in_test unless in_board_teardown is active
		with self.assertRaises(frappe.ValidationError):
			frappe.delete_doc("Shop Board Event", ev.name, ignore_permissions=True)

		# Editing immutable core field must fail
		ev.reload()
		ev.body_text = "Tampered text"
		with self.assertRaises(frappe.ValidationError):
			ev.save(ignore_permissions=True)

		# Updating server-controlled resolution/AI fields must succeed
		ev.reload()
		ev.resolution_state = "RESOLVED"
		ev.resolved_by = "Administrator"
		ev.resolved_at = now_datetime()
		ev.resolution_payload = json.dumps({"status": "Resolved", "auto_cleared": 1})
		ev.ai_status = "COMPLETED"
		ev.transcript = "Transcribed audio"
		ev.confidence_score = 0.96
		ev.save(ignore_permissions=True)

		ev.reload()
		self.assertEqual(ev.resolution_state, "RESOLVED")
		self.assertEqual(ev.ai_status, "COMPLETED")
		self.assertEqual(ev.body_text, "Original capture text")

	def test_projection_state_transitions_and_blocked_since_preservation(self):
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

		# Backdate blocked_since to verify preservation across continuous blocked states
		anchor_blocked = now_datetime() - timedelta(hours=2)
		frappe.db.set_value("Shop Board Thread", thread_key, "blocked_since", anchor_blocked)

		# 3. Transition to BLOCKED_PARTS via manual_parts_hold -> preserves blocked_since
		ro.db_set("manual_parts_hold", 1)
		proj_parts = recompute_thread_projection(thread_key, publish=False)
		self.assertEqual(proj_parts["board_status"], "BLOCKED_PARTS")
		self.assertEqual(
			str(frappe.db.get_value("Shop Board Thread", thread_key, "blocked_since"))[:19],
			str(anchor_blocked)[:19],
		)

		# 4. Clear parts hold, add open Shop Action Item -> NEEDS_ACTION & preserves blocked_since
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
		self.assertEqual(proj_action["open_action_card_ids"], [sai_name])
		self.assertEqual(
			str(frappe.db.get_value("Shop Board Thread", thread_key, "blocked_since"))[:19],
			str(anchor_blocked)[:19],
		)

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

			thread = frappe.get_doc("Shop Board Thread", thread_key)
			self.assertEqual(thread.bay, bay)
			self.assertEqual(thread.assigned_technician, tech)
			self.assertIn(bay, thread.title)

			rt_events = [call.args[0] for call in mock_rt.call_args_list]
			self.assertIn("ism_board_projection", rt_events)
			self.assertIn("ism_board_thread_summary", rt_events)
			for call in mock_rt.call_args_list:
				if call.args[0] in ("ism_board_projection", "ism_board_thread_summary"):
					self.assertTrue(call.kwargs.get("after_commit"))

	def test_board_thread_list_detail_and_event_vehicle_display(self):
		"""Board thread title, list_threads, get_thread, and event metadata include year, color, model, plate & vehicle_info."""
		import json

		from ism.api.board import get_board_thread, list_board_threads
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
		self.track("Shop Board Thread", thread_key)

		expected_display = "2023 Pearl White Model Y (BRD 404)"
		listed = list_board_threads(query=ro.name)
		threads = listed.get("threads") or []
		row = next((t for t in threads if t.get("thread_key") == thread_key), None)
		self.assertIsNotNone(row)
		self.assertIn(expected_display, row.get("title", ""))
		self.assertEqual(row.get("vehicle_display"), expected_display)
		self.assertEqual(row["vehicle_info"]["color"], "Pearl White")
		self.assertEqual(row["vehicle_info"]["license_plate"], "BRD 404")

		detail = get_board_thread(thread_key=thread_key)
		thread_obj = detail["thread"]
		self.assertIn(expected_display, thread_obj.get("title", ""))
		self.assertEqual(thread_obj.get("vehicle_display"), expected_display)
		self.assertEqual(thread_obj["vehicle_info"]["display"], expected_display)
		self.assertEqual(thread_obj["vehicle_info"]["compact_display"], "Pearl White Model Y")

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

	def test_recompute_thread_projection_locks_thread_row_for_update(self):
		"""CH-507: recompute_thread_projection acquires FOR UPDATE row lock and increments from locked row."""
		ro = self._create_ro(approval_status="Approved")
		frappe.db.set_value("Repair Order", ro.name, "status", "Waiting on Parts", update_modified=False)
		thread_key = ensure_thread_for_ro(ro.name)
		self.track("Shop Board Thread", thread_key)

		earlier_blocked_since = now_datetime() - timedelta(hours=2)
		frappe.db.set_value(
			"Shop Board Thread",
			thread_key,
			{
				"projection_version": 7,
				"board_status": "BLOCKED_PARTS",
				"blocked_since": earlier_blocked_since,
			},
			update_modified=False,
		)

		real_sql = frappe.db.sql
		lock_calls: list[tuple[str, object]] = []

		def _spy_sql(query, values=None, *args, **kwargs):
			if (
				isinstance(query, str)
				and "FOR UPDATE" in query.upper()
				and "PROJECTION_VERSION" in query.upper()
				and "tabShop Board Thread" in query
			):
				lock_calls.append((query, values))
			return real_sql(query, values, *args, **kwargs)

		with patch.object(frappe.db, "sql", side_effect=_spy_sql):
			projection = recompute_thread_projection(thread_key, publish=False)

		self.assertEqual(len(lock_calls), 1, "Expected FOR UPDATE lock query on tabShop Board Thread")
		self.assertEqual(lock_calls[0][1], (thread_key,))
		self.assertEqual(projection["projection_version"], 8)
		self.assertEqual(projection["board_status"], "BLOCKED_PARTS")
		self.assertEqual(
			frappe.db.get_value("Shop Board Thread", thread_key, "projection_version"),
			8,
		)
		db_blocked_since = frappe.db.get_value("Shop Board Thread", thread_key, "blocked_since")
		self.assertEqual(str(db_blocked_since)[:19], str(earlier_blocked_since)[:19])

	def test_recompute_thread_projection_uses_locking_reads_after_for_update(self):
		"""CH-1016: After FOR UPDATE on thread, read events and Repair Order with LOCK IN SHARE MODE."""
		ro = self._create_ro(status="Authorized - In Progress", approval_status="Approved")
		thread_key = ensure_thread_for_ro(ro.name)
		self.track("Shop Board Thread", thread_key)

		ev = frappe.get_doc(
			{
				"doctype": "Shop Board Event",
				"thread": thread_key,
				"repair_order": ro.name,
				"payload_type": "TEXT",
				"resolution_state": "NONE",
				"body_text": "Verify brake line torque",
				"event_timestamp": now_datetime(),
			}
		)
		ev.insert(ignore_permissions=True)
		self.track("Shop Board Event", ev.name)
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
		ordered_queries: list[str] = []

		def _spy_sql(query, values=None, *args, **kwargs):
			if isinstance(query, str):
				q_upper = query.upper()
				if "FOR UPDATE" in q_upper or "LOCK IN SHARE MODE" in q_upper:
					ordered_queries.append(query)
			return real_sql(query, values, *args, **kwargs)

		with patch.object(frappe.db, "sql", side_effect=_spy_sql):
			projection = recompute_thread_projection(thread_key, publish=False)

		self.assertEqual(projection["open_action_count"], 1)
		self.assertEqual(projection["board_status"], "NEEDS_ACTION")
		self.assertEqual(projection["last_event_preview"], "Verify brake line torque")

		self.assertGreaterEqual(len(ordered_queries), 4)
		thread_lock_q = ordered_queries[0]
		self.assertIn("tabShop Board Thread", thread_lock_q)
		self.assertIn("FOR UPDATE", thread_lock_q.upper())
		self.assertIn("repair_order", thread_lock_q.lower())
		self.assertIn("title", thread_lock_q.lower())

		share_queries = ordered_queries[1:]
		event_share_queries = [
			q for q in share_queries if "tabShop Board Event" in q and "LOCK IN SHARE MODE" in q.upper()
		]
		ro_share_queries = [
			q for q in share_queries if "tabRepair Order" in q and "LOCK IN SHARE MODE" in q.upper()
		]
		self.assertGreaterEqual(len(event_share_queries), 1)
		self.assertGreaterEqual(len(ro_share_queries), 1)

	def test_project_external_domain_event_duplicate_entry_uses_locking_current_read(self):
		"""CH-1134: project_external_domain_event recovers event name via LOCK IN SHARE MODE."""
		ro = self._create_ro(status="Authorized - In Progress", approval_status="Approved")
		tkey = ensure_thread_for_ro(ro.name)
		self.track("Shop Board Thread", tkey)

		idem_key = f"ch1134-proj-{frappe.generate_hash(length=8)}"
		existing = self._insert_event(
			tkey,
			repair_order=ro.name,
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
