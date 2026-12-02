# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Active-RO Shop Board REST API, RBAC, Action Feed, Agent Context, Delta, Media & PIN tests."""

from __future__ import annotations

import importlib
import io
import sys
import types
from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import now_datetime
from werkzeug.datastructures import FileStorage, ImmutableMultiDict

from ism.api import board as board_api
from ism.api.agent_serializers import build_ro_urls
from ism.board.contracts import BoardContractError, ro_thread_key
from ism.board.projections import ensure_thread_for_ro, recompute_thread_projection
from ism.ism.doctype.shop_action_item.shop_action_item import create_shop_action_item
from ism.tests.base import ISMTestCase


def _make_png_bytes() -> bytes:
	return (
		b"\x89PNG\r\n\x1a\n"
		b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
		b"\x00\x00\x00\x0cIDATx\x9cc```\x00\x00\x00\x04\x00\x01\xf6\x178U"
		b"\x00\x00\x00\x00IEND\xaeB`\x82"
	)


class TestBoardGateways(ISMTestCase):
	"""Comprehensive tests for Active-RO Board gateways, REST APIs, RBAC, and Seams."""

	def tearDown(self):
		frappe.set_user("Administrator")
		super().tearDown()

	def _create_user_with_roles(self, email: str, roles: list[str]) -> str:
		if not frappe.db.exists("User", email):
			user = frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": email.split("@")[0],
					"enabled": 1,
					"user_type": "System User",
					"send_welcome_email": 0,
					"roles": [{"role": r} for r in roles],
				}
			).insert(ignore_permissions=True)
			self.track(user)
		return email

	def _create_ro(self, *, approved: bool = False, with_service: bool = True, **ro_kwargs):
		customer = self.create_test_customer()
		vehicle = self.create_test_vehicle(
			customer=customer.name,
			model_year=2023,
			model="Model 3",
			manufacturer="Tesla",
		)
		services = (
			[
				{
					"service_title": "Brake Inspection",
					"status": "Approved" if approved else "Pending Approval",
					"labor_hours": 1.0,
					"labor_rate": 150.0,
					"labor_amount": 150.0,
					"parts_total": 0.0,
					"total_amount": 150.0,
				}
			]
			if with_service
			else []
		)
		ro = self.create_test_repair_order(
			customer.name,
			vehicle.name,
			status=ro_kwargs.pop("status", "Authorized - In Progress" if approved else "Draft Estimate"),
			approval_status=ro_kwargs.pop("approval_status", "Approved" if approved else "Not Sent"),
			services=services,
			**ro_kwargs,
		)
		return ro, customer, vehicle

	def _insert_capture_event(self, thread_key: str, text: str = "Tech capture") -> object:
		ev = frappe.get_doc(
			{
				"doctype": "Shop Board Event",
				"thread": thread_key,
				"event_timestamp": now_datetime(),
				"actor_type": "TECH",
				"actor_user": frappe.session.user,
				"payload_type": "TEXT",
				"body_text": text,
				"resolution_state": "NONE",
			}
		).insert(ignore_permissions=True)
		return self.track(ev)

	def _track_ro_board_artifacts(self, ro_name: str) -> None:
		tkey = ro_thread_key(ro_name)
		for sai_name in frappe.get_all(
			"Shop Action Item",
			filters={"reference_doctype": "Repair Order", "reference_name": ro_name},
			pluck="name",
		):
			self.track("Shop Action Item", sai_name)
		for ev_name in frappe.get_all("Shop Board Event", filters={"thread": tkey}, pluck="name"):
			self.track("Shop Board Event", ev_name)

	def test_removed_endpoints_and_modules_absent(self):
		for removed_endpoint in (
			"resolve_board_card",
			"undo_board_receipt",
			"price_part",
			"list_board_action_feed",
			"update_board_action_card",
			"get_action_cards_context",
			"sync_cockpit_action",
		):
			self.assertFalse(
				hasattr(board_api, removed_endpoint),
				f"Removed endpoint {removed_endpoint} must not exist on ism.api.board",
			)
		for removed_mod in (
			"ism.board.comms_firewall",
			"ism.board.pricing",
			"ism.board.ai_providers",
			"ism.board.orchestrator",
		):
			with self.assertRaises(ModuleNotFoundError):
				importlib.import_module(removed_mod)

	def test_list_board_threads_active_ro_only_and_capture_guards(self):
		ro_open, _, _ = self._create_ro(approved=True, status="Authorized - In Progress")
		ro_closed, _, _ = self._create_ro(approved=True, status="Closed / Released")
		ro_cancelled, _, _ = self._create_ro(approved=True, status="Cancelled")
		ro_billed, _, _ = self._create_ro(approved=True, status="Billed / Paid")

		tkey_open = ensure_thread_for_ro(ro_open.name)
		tkey_closed = ensure_thread_for_ro(ro_closed.name)
		tkey_cancelled = ensure_thread_for_ro(ro_cancelled.name)
		tkey_billed = ensure_thread_for_ro(ro_billed.name)

		# Default status='OPEN' excludes CLOSED threads
		open_res = board_api.list_board_threads()
		self.assertTrue(open_res["ok"])
		open_keys = {t["thread_key"] for t in open_res["threads"]}
		self.assertIn(tkey_open, open_keys)
		self.assertNotIn(tkey_closed, open_keys)
		self.assertNotIn(tkey_cancelled, open_keys)
		for t in open_res["threads"]:
			self.assertEqual(t["thread_type"], "REPAIR_ORDER")

		# status='CLOSED' returns closed threads
		closed_res = board_api.list_board_threads(status="CLOSED")
		closed_keys = {t["thread_key"] for t in closed_res["threads"]}
		self.assertIn(tkey_closed, closed_keys)
		self.assertNotIn(tkey_open, closed_keys)

		# status='ALL' includes both
		all_res = board_api.list_board_threads(status="ALL")
		all_keys = {t["thread_key"] for t in all_res["threads"]}
		self.assertIn(tkey_open, all_keys)
		self.assertIn(tkey_closed, all_keys)

		# Create an open Shop Action Item on ro_open -> status='NEEDS_ACTION' returns it
		create_shop_action_item(
			title="Add front left bushing supplement",
			details="Cracked bushing on front left control arm.",
			category="Quote / Supplement",
			priority="High",
			reference_doctype="Repair Order",
			reference_name=ro_open.name,
			source="Agent",
		)
		recompute_thread_projection(tkey_open, publish=False)
		self._track_ro_board_artifacts(ro_open.name)
		needs_res = board_api.list_board_threads(status="NEEDS_ACTION")
		self.assertIn(tkey_open, {t["thread_key"] for t in needs_res["threads"]})

		# post_board_capture rejects legacy singleton keys
		with self.assertRaises((BoardContractError, frappe.ValidationError)):
			board_api.post_board_capture(thread_key="SHOP:INTAKE", text="Should fail", metadata={"skip_ai": True})

		# post_board_capture rejects Closed / Released & Cancelled ROs
		with self.assertRaises(frappe.ValidationError):
			board_api.post_board_capture(
				thread_key=tkey_closed,
				text="Cannot post on closed RO",
				metadata={"skip_ai": True},
			)
		with self.assertRaises(frappe.ValidationError):
			board_api.post_board_capture(
				thread_key=tkey_cancelled,
				text="Cannot post on cancelled RO",
				metadata={"skip_ai": True},
			)

		# Billed / Paid ROs still allow post_board_capture (vehicle not yet released)
		billed_cap = board_api.post_board_capture(
			thread_key=tkey_billed,
			text="Final wipe-down before customer pickup",
			metadata={"skip_ai": True},
		)
		self.assertTrue(billed_cap["ok"])
		self.track("Shop Board Event", billed_cap["event"]["name"])

		# get_board_thread exposes can_post=False on closed RO and can_post=True on open/billed RO
		closed_view = board_api.get_board_thread(thread_key=tkey_closed)
		self.assertFalse(closed_view["can_post"])
		self.assertTrue(bool(closed_view.get("read_only_reason")))
		open_view = board_api.get_board_thread(thread_key=tkey_open)
		self.assertTrue(open_view["can_post"])

	def test_rest_api_endpoints_media_proxy_urls_and_seam6_pin_vault(self):
		ro, _, _ = self._create_ro(approved=True)
		ensure_thread_for_ro(ro.name)

		# 1. build_ro_urls includes board_url and cockpit_url
		urls = build_ro_urls(ro.name)
		self.assertIn("board_url", urls)
		self.assertIn("cockpit_url", urls)
		self.assertTrue(urls["board_url"].endswith(f"/board?thread=RO%3A{ro.name}"))
		self.assertTrue(urls["cockpit_url"].endswith("/cockpit"))

		# 2. post_board_capture with multipart PNG + idempotency dedup
		png_bytes = _make_png_bytes()
		fake_file = FileStorage(
			stream=io.BytesIO(png_bytes),
			filename="bushing.png",
			content_type="image/png",
		)
		fake_req = types.SimpleNamespace(
			files=ImmutableMultiDict([("files", fake_file)]),
			headers={"Range": "bytes=0-15"},
		)
		with patch.object(frappe, "request", fake_req, create=True):
			cap1 = board_api.post_board_capture(
				repair_order=ro.name,
				text="Front bushing torn",
				intent_tag="Supplement",
				metadata={"skip_ai": True},
				idempotency_key="cap-idem-1",
			)
		self.assertTrue(cap1["ok"])
		self.assertFalse(cap1["duplicate"])
		ev_name = cap1["event"]["name"]
		self.track("Shop Board Event", ev_name)
		attachments = cap1["event"]["media_attachments"]
		self.assertEqual(len(attachments), 1)
		file_ref = attachments[0]["file_ref"]
		self.assertIn("ism.api.board.get_media", attachments[0]["url"])

		# Duplicate idempotency_key returns existing event without inserting another
		cap2 = board_api.post_board_capture(
			repair_order=ro.name,
			text="Front bushing torn",
			metadata={"skip_ai": True},
			idempotency_key="cap-idem-1",
		)
		self.assertTrue(cap2["duplicate"])
		self.assertEqual(cap2["event"]["name"], ev_name)

		# 3. get_media Range passthrough & IDOR rejection
		with patch.object(frappe, "request", fake_req, create=True):
			resp = board_api.get_media(ev_name, file_ref)
		self.assertEqual(resp.status_code, 206)
		self.assertEqual(len(resp.get_data()), 16)
		with self.assertRaises(frappe.PermissionError):
			board_api.get_media(ev_name, "m_invalid_idor_ref")

		# 4. Seam 6 PIN reveal on active RO (absent & present)
		with patch.dict(sys.modules, {"ism.portal.pin_vault": None}):
			absent_view = board_api.get_board_thread(repair_order=ro.name)
			self.assertEqual(
				absent_view["pin_state"],
				{
					"pin_feature_installed": False,
					"status": "Not Prompted",
					"has_pin": False,
					"can_reveal": False,
				},
			)
			absent_reveal = board_api.reveal_ro_pin(ro.name)
			self.assertFalse(absent_reveal["available"])
			self.assertFalse(absent_reveal["pin_feature_installed"])

		fake_portal = types.ModuleType("ism.portal")
		fake_vault = types.ModuleType("ism.portal.pin_vault")
		fake_vault.get_ro_pin_state = MagicMock(
			return_value={
				"repair_order": ro.name,
				"pin_feature_installed": True,
				"status": "Provided",
				"has_pin": True,
				"can_reveal": True,
				"pin": "9999",
			}
		)
		fake_vault.get_ro_pin_for_staff = MagicMock(
			return_value={
				"repair_order": ro.name,
				"status": "Provided",
				"pin": "4321",
				"auto_mask_seconds": 15,
			}
		)
		tech_email = self._create_user_with_roles("pin_tech_test@example.com", ["ISM Technician"])
		tech_emp = frappe.get_doc({
			"doctype": "Employee",
			"first_name": "Board GW Pin Tech",
			"employee_name": "Board GW Pin Tech",
			"status": "Active",
			"designation": "Technician",
			"company": self.get_manifest().company,
			"gender": "Male",
			"date_of_birth": "1990-01-01",
			"date_of_joining": "2020-01-01",
			"user_id": tech_email,
		}).insert(ignore_permissions=True)
		self.track(tech_emp)
		self.create_test_schedule_entry(
			repair_order=ro.name,
			assigned_technician=tech_emp.name,
			status="Confirmed",
		)
		with patch.dict(sys.modules, {"ism.portal": fake_portal, "ism.portal.pin_vault": fake_vault}):
			present_view = board_api.get_board_thread(repair_order=ro.name)
			self.assertTrue(present_view["pin_state"]["pin_feature_installed"])
			self.assertTrue(present_view["pin_state"]["can_reveal"])
			self.assertNotIn("pin", present_view["pin_state"])

			frappe.set_user(tech_email)
			revealed = board_api.reveal_ro_pin(ro.name)
			self.assertTrue(revealed["available"])
			self.assertEqual(revealed["pin"], "4321")
			self.assertEqual(revealed["auto_mask_seconds"], 15)
			fake_vault.get_ro_pin_for_staff.assert_called_once_with(ro.name, channel="Board")

			frappe.set_user("Guest")
			with self.assertRaises(frappe.PermissionError):
				board_api.reveal_ro_pin(ro.name)

	def test_get_board_thread_pricing_firewall_for_technician_vs_manager(self):
		"""CH-932: Technician get_board_thread omits all RO pricing keys while Manager receives them."""
		tech_email = self._create_user_with_roles("board_fw_tech@example.test", ["ISM Technician"])
		mgr_email = self._create_user_with_roles("board_fw_mgr@example.test", ["ISM Manager"])
		tech_emp = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": "Board FW Tech",
				"employee_name": "Board FW Tech",
				"status": "Active",
				"designation": "Technician",
				"company": self.get_manifest().company,
				"gender": "Male",
				"date_of_birth": "1990-01-01",
				"date_of_joining": "2020-01-01",
				"user_id": tech_email,
			}
		).insert(ignore_permissions=True)
		self.track(tech_emp)

		ro, _, _ = self._create_ro(approved=True, status="Authorized - In Progress")
		frappe.db.set_value(
			"Repair Order",
			ro.name,
			{
				"payment_status": "Partially Paid",
				"grand_total": 450.0,
				"deposit_amount": 100.0,
				"outstanding_amount": 350.0,
			},
			update_modified=False,
		)
		ensure_thread_for_ro(ro.name)
		self.create_test_schedule_entry(
			repair_order=ro.name,
			assigned_technician=tech_emp.name,
			status="Confirmed",
		)

		pricing_keys = ("payment_status", "grand_total", "deposit_amount", "outstanding_amount")

		frappe.set_user(tech_email)
		tech_view = board_api.get_board_thread(repair_order=ro.name)
		self.assertEqual(tech_view["actor_role"], "TECH")
		tech_summary = tech_view["repair_order_summary"]
		self.assertIsNotNone(tech_summary)
		self.assertEqual(tech_summary["name"], ro.name)
		for key in pricing_keys:
			self.assertNotIn(key, tech_summary, f"Pricing key {key} leaked to TECH in get_board_thread")

		frappe.set_user(mgr_email)
		mgr_view = board_api.get_board_thread(repair_order=ro.name)
		self.assertEqual(mgr_view["actor_role"], "MANAGER")
		mgr_summary = mgr_view["repair_order_summary"]
		self.assertIsNotNone(mgr_summary)
		for key in pricing_keys:
			self.assertIn(key, mgr_summary, f"Pricing key {key} missing for MANAGER in get_board_thread")
		self.assertEqual(mgr_summary["payment_status"], "Partially Paid")
		self.assertEqual(mgr_summary["grand_total"], 450.0)
		self.assertEqual(mgr_summary["deposit_amount"], 100.0)
		self.assertEqual(mgr_summary["outstanding_amount"], 350.0)

	def test_post_board_capture_duplicate_entry_fallback_enforces_ro_access(self):
		"""CH-506: DuplicateEntryError fallback in post_board_capture blocks cross-RO IDOR for technicians."""
		tech_email = self._create_user_with_roles("board_idor_tech@example.test", ["ISM Technician"])
		tech_emp = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": "Board IDOR Tech",
				"employee_name": "Board IDOR Tech",
				"status": "Active",
				"designation": "Technician",
				"company": self.get_manifest().company,
				"gender": "Male",
				"date_of_birth": "1990-01-01",
				"date_of_joining": "2020-01-01",
				"user_id": tech_email,
			}
		).insert(ignore_permissions=True)
		self.track(tech_emp)

		ro_allowed, _, _ = self._create_ro(approved=True, status="Authorized - In Progress")
		ro_forbidden, _, _ = self._create_ro(approved=True, status="Authorized - In Progress")
		tkey_allowed = ensure_thread_for_ro(ro_allowed.name)
		tkey_forbidden = ensure_thread_for_ro(ro_forbidden.name)
		self.create_test_schedule_entry(
			repair_order=ro_allowed.name,
			assigned_technician=tech_emp.name,
			status="Confirmed",
		)

		cross_idem = f"ch506-cross-{frappe.generate_hash(length=8)}"
		ev_forbidden = frappe.get_doc(
			{
				"doctype": "Shop Board Event",
				"thread": tkey_forbidden,
				"thread_type": "REPAIR_ORDER",
				"repair_order": ro_forbidden.name,
				"event_timestamp": now_datetime(),
				"actor_type": "MANAGER",
				"actor_user": "Administrator",
				"payload_type": "TEXT",
				"body_text": "Confidential manager note on unassigned RO",
				"resolution_state": "NONE",
				"idempotency_key": cross_idem,
			}
		).insert(ignore_permissions=True)
		self.track(ev_forbidden)

		same_idem = f"ch506-same-{frappe.generate_hash(length=8)}"
		ev_allowed = frappe.get_doc(
			{
				"doctype": "Shop Board Event",
				"thread": tkey_allowed,
				"thread_type": "REPAIR_ORDER",
				"repair_order": ro_allowed.name,
				"event_timestamp": now_datetime(),
				"actor_type": "TECH",
				"actor_user": tech_email,
				"payload_type": "TEXT",
				"body_text": "Tech note on assigned RO",
				"resolution_state": "NONE",
				"idempotency_key": same_idem,
			}
		).insert(ignore_permissions=True)
		self.track(ev_allowed)

		orig_get_value = frappe.db.get_value

		def _skip_first_idem_lookup(target_idem: str):
			skipped = {"done": False}

			def _wrapped(doctype, filters=None, fieldname="name", *args, **kwargs):
				if (
					doctype == "Shop Board Event"
					and isinstance(filters, dict)
					and filters.get("idempotency_key") == target_idem
					and not skipped["done"]
				):
					skipped["done"] = True
					return None
				return orig_get_value(doctype, filters, fieldname, *args, **kwargs)

			return _wrapped

		frappe.set_user(tech_email)

		# Cross-RO duplicate key race must fail with PermissionError instead of returning forbidden RO event
		with patch.object(frappe.db, "get_value", side_effect=_skip_first_idem_lookup(cross_idem)):
			with self.assertRaises(frappe.PermissionError):
				board_api.post_board_capture(
					repair_order=ro_allowed.name,
					text="Attempting cross-RO idempotency replay",
					metadata={"skip_ai": True},
					idempotency_key=cross_idem,
				)

		# Same-RO duplicate key race succeeds and returns the existing event and thread
		with patch.object(frappe.db, "get_value", side_effect=_skip_first_idem_lookup(same_idem)):
			dup_res = board_api.post_board_capture(
				repair_order=ro_allowed.name,
				text="Retrying same-RO capture",
				metadata={"skip_ai": True},
				idempotency_key=same_idem,
			)
		self.assertTrue(dup_res["ok"])
		self.assertTrue(dup_res["duplicate"])
		self.assertEqual(dup_res["event"]["name"], ev_allowed.name)
		self.assertEqual(dup_res["thread"]["thread_key"], tkey_allowed)

	def test_reveal_ro_phone_key_rejects_technician_and_allows_advisor(self):
		"""CH-937: reveal_ro_phone_key enforces Advisor/Manager-only role gate at API boundary."""
		tech_email = self._create_user_with_roles("board_pk_tech@example.test", ["ISM Technician"])
		advisor_email = self._create_user_with_roles("board_pk_advisor@example.test", ["ISM Service Advisor"])
		tech_emp = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": "Board PK Tech",
				"employee_name": "Board PK Tech",
				"status": "Active",
				"designation": "Technician",
				"company": self.get_manifest().company,
				"gender": "Male",
				"date_of_birth": "1990-01-01",
				"date_of_joining": "2020-01-01",
				"user_id": tech_email,
			}
		).insert(ignore_permissions=True)
		self.track(tech_emp)

		ro, _, _ = self._create_ro(approved=True, status="Authorized - In Progress")
		self.create_test_schedule_entry(
			repair_order=ro.name,
			assigned_technician=tech_emp.name,
			status="Confirmed",
		)

		frappe.set_user(tech_email)
		with self.assertRaises(frappe.PermissionError):
			board_api.reveal_ro_phone_key(ro.name)

		frappe.set_user(advisor_email)
		with patch(
			"ism.portal.phone_key_vault.get_ro_phone_key_for_staff",
			return_value={"available": False, "repair_order": ro.name},
		):
			res = board_api.reveal_ro_phone_key(ro.name)
		self.assertTrue(res["ok"])
		self.assertTrue(res["phone_key_feature_installed"])

	def test_post_board_capture_emits_tech_capture_signal_only_for_tech(self):
		"""post_board_capture sets ai_status='NONE' and emits tech capture signal for TECH captures only."""
		tech_email = self._create_user_with_roles("board_sig_tech@example.test", ["ISM Technician"])
		mgr_email = self._create_user_with_roles("board_sig_mgr@example.test", ["ISM Manager"])
		tech_emp = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": "Signal Tech",
				"employee_name": "Signal Tech",
				"status": "Active",
				"designation": "Technician",
				"company": self.get_manifest().company,
				"gender": "Male",
				"date_of_birth": "1990-01-01",
				"date_of_joining": "2020-01-01",
				"user_id": tech_email,
			}
		).insert(ignore_permissions=True)
		self.track(tech_emp)

		ro, _, _ = self._create_ro(approved=True, status="Authorized - In Progress")
		self.create_test_schedule_entry(
			repair_order=ro.name,
			assigned_technician=tech_emp.name,
			status="Confirmed",
		)
		tkey = ensure_thread_for_ro(ro.name)

		fake_signals = types.ModuleType("ism.signals")
		mock_emit = MagicMock(return_value="ACT-TEST-001")
		fake_signals.emit_tech_capture_signal = mock_emit

		with patch.dict(sys.modules, {"ism.signals": fake_signals}):
			frappe.set_user(tech_email)
			tech_res = board_api.post_board_capture(thread_key=tkey, text="Lower control arm bushing torn")
			self.assertTrue(tech_res["ok"])
			self.assertEqual(tech_res["event"]["ai_status"], "NONE")
			mock_emit.assert_called_once()
			_, kwargs = mock_emit.call_args
			self.assertEqual(kwargs["ro_name"], ro.name)
			self.assertEqual(kwargs["text"], "Lower control arm bushing torn")
			self.assertEqual(kwargs["media_refs"], [])

			mock_emit.reset_mock()
			frappe.set_user(mgr_email)
			mgr_res = board_api.post_board_capture(thread_key=tkey, text="Advisor reply to tech")
			self.assertTrue(mgr_res["ok"])
			self.assertEqual(mgr_res["event"]["ai_status"], "NONE")
			mock_emit.assert_not_called()

		frappe.set_user("Administrator")
		self._track_ro_board_artifacts(ro.name)

	def test_assigned_tech_cannot_resolve_dismiss_or_save_ro_or_board_action_item(self):
		"""CH-933: Assigned tech cannot resolve/dismiss/save RO-linked or ACTION_CARD-linked Shop Action Items."""
		from ism.ism.doctype.shop_action_item.shop_action_item import (
			dismiss_action_item,
			resolve_action_item,
		)

		tech_email = self._create_user_with_roles("sai_guard_tech@example.test", ["ISM Technician"])
		mgr_email = self._create_user_with_roles("sai_guard_mgr@example.test", ["ISM Manager"])
		tech_emp = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": "Guard Tech",
				"employee_name": "Guard Tech",
				"status": "Active",
				"designation": "Technician",
				"company": self.get_manifest().company,
				"gender": "Male",
				"date_of_birth": "1990-01-01",
				"date_of_joining": "2020-01-01",
				"user_id": tech_email,
			}
		).insert(ignore_permissions=True)
		self.track(tech_emp)

		ro, _, _ = self._create_ro(approved=True, status="Authorized - In Progress")
		self.create_test_schedule_entry(
			repair_order=ro.name,
			assigned_technician=tech_emp.name,
			status="Confirmed",
		)
		tkey = ensure_thread_for_ro(ro.name)

		sai = frappe.get_doc(
			{
				"doctype": "Shop Action Item",
				"title": "Board AI Manager Approval Required",
				"category": "Quote / Supplement",
				"priority": "High",
				"status": "Open",
				"source": "Board AI",
				"reference_doctype": "Repair Order",
				"reference_name": ro.name,
				"dedup_key": f"board_ai_guard:{ro.name}:1",
			}
		).insert(ignore_permissions=True)
		self.track(sai)

		action_card = frappe.get_doc(
			{
				"doctype": "Shop Board Event",
				"thread": tkey,
				"thread_type": "REPAIR_ORDER",
				"repair_order": ro.name,
				"actor_type": "SYSTEM",
				"actor_user": "Administrator",
				"payload_type": "TEXT",
				"body_text": "Approve supplement",
				"ai_status": "NONE",
				"resolution_state": "NONE",
			}
		).insert(ignore_permissions=True)
		self.track(action_card)
		frappe.db.set_value(
			"Shop Board Event",
			action_card.name,
			{
				"payload_type": "ACTION_CARD",
				"target_role": "MANAGER",
				"resolution_state": "PENDING",
				"action_item": sai.name,
			},
			update_modified=False,
		)

		frappe.set_user(tech_email)
		# Tech can still read the RO-linked action item
		self.assertTrue(frappe.has_permission("Shop Action Item", "read", doc=sai.name))
		self.assertFalse(frappe.has_permission("Shop Action Item", "write", doc=sai.name))

		# All mutation paths must raise PermissionError for the assigned tech
		with self.assertRaises(frappe.PermissionError):
			resolve_action_item(sai.name, resolution_notes="Tech bypass attempt")
		with self.assertRaises(frappe.PermissionError):
			dismiss_action_item(sai.name, reason="Tech dismiss bypass")
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc("Shop Action Item", sai.name).resolve(resolution_notes="Doc method bypass")
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc("Shop Action Item", sai.name).dismiss(reason="Doc dismiss bypass")

		tampered = frappe.get_doc("Shop Action Item", sai.name)
		tampered.status = "Resolved"
		with self.assertRaises(frappe.PermissionError):
			tampered.save()

		# Even attempting to clear reference/source in memory before save is blocked
		stripped = frappe.get_doc("Shop Action Item", sai.name)
		stripped.reference_doctype = None
		stripped.reference_name = None
		stripped.source = "Manual"
		stripped.status = "Resolved"
		with self.assertRaises(frappe.PermissionError):
			stripped.save()

		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Shop Action Item", sai.name, "status"), "Open")
		self.assertEqual(
			frappe.db.get_value("Shop Board Event", action_card.name, "resolution_state"),
			"PENDING",
		)

		# Manager can resolve cleanly
		frappe.set_user(mgr_email)
		res = resolve_action_item(sai.name, resolution_notes="Approved by manager")
		self.assertEqual(res["status"], "success")
		self.assertEqual(frappe.db.get_value("Shop Action Item", sai.name, "status"), "Resolved")

		frappe.set_user("Administrator")
		self._track_ro_board_artifacts(ro.name)

	def test_assigned_tech_cannot_overwrite_open_sai_via_dedup_key_or_create_on_terminal_ro(self):
		"""CH-933: Tech cannot hijack open SAIs via dedup_key, set manager fields, or create on terminal ROs."""
		from ism.ism.doctype.shop_action_item.shop_action_item import create_shop_action_item

		tech_email = self._create_user_with_roles("sai_dedup_tech@example.test", ["ISM Technician"])
		tech_emp = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": "Dedup Tech",
				"employee_name": "Dedup Tech",
				"status": "Active",
				"designation": "Technician",
				"company": self.get_manifest().company,
				"gender": "Male",
				"date_of_birth": "1990-01-01",
				"date_of_joining": "2020-01-01",
				"user_id": tech_email,
			}
		).insert(ignore_permissions=True)
		self.track(tech_emp)

		active_ro, _, _ = self._create_ro(approved=True, status="Authorized - In Progress")
		terminal_ro, _, _ = self._create_ro(approved=True, status="Closed / Released")
		for ro in (active_ro, terminal_ro):
			self.create_test_schedule_entry(
				repair_order=ro.name,
				assigned_technician=tech_emp.name,
				status="Confirmed",
			)

		active_key = f"board_ai_dedup:{active_ro.name}:0"
		terminal_key = f"board_ai_dedup:{terminal_ro.name}:0"
		active_sai = frappe.get_doc(
			{
				"doctype": "Shop Action Item",
				"title": "Original Active Board AI Item",
				"category": "Quote / Supplement",
				"priority": "High",
				"status": "Open",
				"source": "Board AI",
				"reference_doctype": "Repair Order",
				"reference_name": active_ro.name,
				"dedup_key": active_key,
				"details": "Keep intact",
			}
		).insert(ignore_permissions=True)
		self.track(active_sai)

		terminal_sai = frappe.get_doc(
			{
				"doctype": "Shop Action Item",
				"title": "Original Terminal Board AI Item",
				"category": "Quote / Supplement",
				"priority": "High",
				"status": "Open",
				"source": "Board AI",
				"reference_doctype": "Repair Order",
				"reference_name": terminal_ro.name,
				"dedup_key": terminal_key,
				"details": "Keep terminal intact",
			}
		).insert(ignore_permissions=True)
		self.track(terminal_sai)

		frappe.set_user(tech_email)
		# Overwrite attempts on active & terminal ROs (with and without detaching reference) must fail
		with self.assertRaises(frappe.PermissionError):
			create_shop_action_item(
				title="Hijacked Active",
				reference_doctype="Repair Order",
				reference_name=active_ro.name,
				dedup_key=active_key,
			)
		with self.assertRaises(frappe.PermissionError):
			create_shop_action_item(title="Detached Active", dedup_key=active_key)
		with self.assertRaises(frappe.PermissionError):
			create_shop_action_item(title="Detached Terminal", dedup_key=terminal_key)

		# Creating a new item on a terminal RO or with manager-only fields must fail
		with self.assertRaises(frappe.PermissionError):
			create_shop_action_item(
				title="Terminal RO Escalation",
				reference_doctype="Repair Order",
				reference_name=terminal_ro.name,
			)
		with self.assertRaises(frappe.PermissionError):
			create_shop_action_item(
				title="Spoofed Source",
				source="Board AI",
			)
		with self.assertRaises(frappe.PermissionError):
			create_shop_action_item(
				title="Spoofed Clearing",
				clearing_condition_type="ro_status",
			)

		frappe.set_user("Administrator")
		self.assertEqual(
			frappe.db.get_value("Shop Action Item", active_sai.name, "title"),
			"Original Active Board AI Item",
		)
		self.assertEqual(
			frappe.db.get_value("Shop Action Item", active_sai.name, "reference_name"),
			active_ro.name,
		)
		self.assertEqual(
			frappe.db.get_value("Shop Action Item", terminal_sai.name, "title"),
			"Original Terminal Board AI Item",
		)

	def test_dedup_key_update_validates_existing_reference_permission_for_user_perm_restricted_user(self):
		"""CH-933: Maintenance User restricted by User Permission cannot hijack another customer's RO SAI via dedup_key."""
		from ism.ism.doctype.shop_action_item.shop_action_item import create_shop_action_item

		maint_email = self._create_user_with_roles("sai_maint_scoped@example.test", ["Maintenance User"])
		ro_a, cust_a, _ = self._create_ro(approved=True, status="Authorized - In Progress")
		ro_b, _, _ = self._create_ro(approved=True, status="Authorized - In Progress")
		del ro_a

		up = frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": maint_email,
				"allow": "Customer",
				"for_value": cust_a.name,
			}
		).insert(ignore_permissions=True)
		self.track(up)

		cust_b_key = f"cust_b_ro_dedup:{ro_b.name}"
		ro_b_sai = frappe.get_doc(
			{
				"doctype": "Shop Action Item",
				"title": "Customer B Private RO Item",
				"category": "Customer Comms",
				"priority": "High",
				"status": "Open",
				"source": "Manual",
				"reference_doctype": "Repair Order",
				"reference_name": ro_b.name,
				"dedup_key": cust_b_key,
			}
		).insert(ignore_permissions=True)
		self.track(ro_b_sai)

		frappe.set_user(maint_email)
		with self.assertRaises(frappe.PermissionError):
			create_shop_action_item(title="Hijack Customer B", dedup_key=cust_b_key)

		frappe.set_user("Administrator")
		self.assertEqual(
			frappe.db.get_value("Shop Action Item", ro_b_sai.name, "title"),
			"Customer B Private RO Item",
		)
		self.assertEqual(
			frappe.db.get_value("Shop Action Item", ro_b_sai.name, "reference_name"),
			ro_b.name,
		)

	def test_gdrive_service_account_token_uri_allowlist(self):
		"""CH-1017: _exchange_service_account_token validates token_uri against strict HTTPS Google allowlist."""
		import json

		from ism.board import media_storage

		for valid_uri in (
			"https://oauth2.googleapis.com/token",
			"https://accounts.google.com/o/oauth2/token",
		):
			settings = frappe._dict(
				{
					"gdrive_auth_mode": media_storage.AUTH_MODE_SERVICE_ACCOUNT,
					"gdrive_service_account_json": json.dumps(
						{
							"client_email": "svc@example.iam.gserviceaccount.com",
							"private_key": "FAKE-KEY",
							"token_uri": valid_uri,
						}
					),
				}
			)
			backend = media_storage.GoogleDriveStorageBackend(settings)
			fake_resp = MagicMock(status_code=200)
			fake_resp.json.return_value = {"access_token": "tok_ok", "expires_in": 3600}
			with (
				patch.object(media_storage, "_sign_rs256_jwt", return_value="signed.jwt.val") as mock_sign,
				patch("ism.board.media_storage.requests.post", return_value=fake_resp) as mock_post,
			):
				token, ttl = backend._exchange_service_account_token()
			self.assertEqual(token, "tok_ok")
			self.assertEqual(ttl, 3300)
			self.assertEqual(mock_sign.call_args.args[1]["aud"], valid_uri)
			self.assertEqual(mock_post.call_args.args[0], valid_uri)

		invalid_uris = (
			"http://oauth2.googleapis.com/token",
			"https://evil.example.com/token",
			"https://oauth2.googleapis.com@evil.example.com/token",
			"https://oauth2.googleapis.com:8443/token",
			"https://oauth2.googleapis.com/token?next=https://evil.example.com",
			"https://oauth2.googleapis.com/token#frag",
			"https://oauth2.googleapis.com/v2/token",
			"https://accounts.google.com/token",
		)
		for bad_uri in invalid_uris:
			settings = frappe._dict(
				{
					"gdrive_auth_mode": media_storage.AUTH_MODE_SERVICE_ACCOUNT,
					"gdrive_service_account_json": json.dumps(
						{
							"client_email": "svc@example.iam.gserviceaccount.com",
							"private_key": "FAKE-KEY",
							"token_uri": bad_uri,
						}
					),
				}
			)
			backend = media_storage.GoogleDriveStorageBackend(settings)
			with (
				patch.object(media_storage, "_sign_rs256_jwt") as mock_sign,
				patch("ism.board.media_storage.requests.post") as mock_post,
				self.assertRaises(frappe.ValidationError, msg=f"Should reject token_uri: {bad_uri}"),
			):
				backend._exchange_service_account_token()
			mock_sign.assert_not_called()
			mock_post.assert_not_called()

	def test_post_board_capture_duplicate_entry_uses_locking_current_read(self):
		"""CH-1134: DuplicateEntryError under stale snapshot uses LOCK IN SHARE MODE without get_doc."""
		ro_a, _, _ = self._create_ro(approved=True)
		ro_b, _, _ = self._create_ro(approved=True)
		tkey_a = ensure_thread_for_ro(ro_a.name)
		tkey_b = ensure_thread_for_ro(ro_b.name)
		self.track("Shop Board Thread", tkey_a)
		self.track("Shop Board Thread", tkey_b)

		idem_key = f"ch1134-capture-{frappe.generate_hash(length=8)}"
		existing = frappe.get_doc(
			{
				"doctype": "Shop Board Event",
				"thread": tkey_a,
				"thread_type": "REPAIR_ORDER",
				"repair_order": ro_a.name,
				"event_timestamp": now_datetime(),
				"actor_type": "MANAGER",
				"actor_user": "Administrator",
				"payload_type": "TEXT",
				"body_text": "Original concurrent capture",
				"resolution_state": "NONE",
				"idempotency_key": idem_key,
				"ai_status": "NONE",
			}
		).insert(ignore_permissions=True)
		self.track(existing)

		real_get_value = frappe.db.get_value
		real_get_doc = frappe.get_doc
		real_sql = frappe.db.sql
		lock_queries: list[str] = []

		def _stale_get_value(doctype, *args, **kwargs):
			if doctype == "Shop Board Event":
				return None
			return real_get_value(doctype, *args, **kwargs)

		def _stale_get_doc(*args, **kwargs):
			if args and isinstance(args[0], dict) and args[0].get("doctype") == "Shop Board Event":
				doc = MagicMock()
				doc.insert.side_effect = frappe.DuplicateEntryError("Shop Board Event", idem_key)
				return doc
			if len(args) >= 2 and args[0] == "Shop Board Event":
				raise frappe.DoesNotExistError(f"Stale snapshot cannot see {args[1]}")
			return real_get_doc(*args, **kwargs)

		def _spy_sql(query, values=None, *args, **kwargs):
			if isinstance(query, str) and "LOCK IN SHARE MODE" in query.upper():
				lock_queries.append(query)
			return real_sql(query, values, *args, **kwargs)

		with (
			patch.object(frappe.db, "get_value", side_effect=_stale_get_value),
			patch.object(frappe, "get_doc", side_effect=_stale_get_doc),
			patch.object(frappe.db, "sql", side_effect=_spy_sql),
		):
			same_thread_res = board_api.post_board_capture(
				thread_key=tkey_a,
				text="Duplicate capture retry",
				idempotency_key=idem_key,
			)

		self.assertTrue(same_thread_res["ok"])
		self.assertTrue(same_thread_res["duplicate"])
		self.assertEqual(same_thread_res["event"]["name"], existing.name)
		self.assertEqual(same_thread_res["event"]["body_text"], "Original concurrent capture")
		self.assertEqual(same_thread_res["thread"]["thread_key"], tkey_a)
		self.assertTrue(any("tabShop Board Event" in q for q in lock_queries))

		# Cross-thread duplicate must also read the existing thread via LOCK IN SHARE MODE
		lock_queries.clear()

		def _stale_cross_thread_get_doc(*args, **kwargs):
			if len(args) >= 2 and args[0] == "Shop Board Thread" and args[1] == tkey_a:
				raise frappe.DoesNotExistError(f"Stale snapshot cannot see {args[1]}")
			return _stale_get_doc(*args, **kwargs)

		with (
			patch.object(frappe.db, "get_value", side_effect=_stale_get_value),
			patch.object(frappe, "get_doc", side_effect=_stale_cross_thread_get_doc),
			patch.object(frappe.db, "sql", side_effect=_spy_sql),
		):
			cross_thread_res = board_api.post_board_capture(
				thread_key=tkey_b,
				text="Cross-thread duplicate retry",
				idempotency_key=idem_key,
			)

		self.assertTrue(cross_thread_res["ok"])
		self.assertTrue(cross_thread_res["duplicate"])
		self.assertEqual(cross_thread_res["event"]["name"], existing.name)
		self.assertEqual(cross_thread_res["thread"]["thread_key"], tkey_a)
		self.assertTrue(any("tabShop Board Event" in q for q in lock_queries))
		self.assertTrue(any("tabShop Board Thread" in q for q in lock_queries))
