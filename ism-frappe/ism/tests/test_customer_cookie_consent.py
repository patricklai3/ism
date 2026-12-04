# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Comprehensive tests for Customer Cookie Consent (settings, cookie parsing, audit log, security, SSR)."""

from __future__ import annotations

import json
import re
import time
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

import frappe
from frappe.auth import CookieManager
from frappe.utils import add_days, today
from frappe.website.serve import get_response
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request, Response

from ism.api.approval import get_or_create_approval_token
from ism.api.consent import get_cookie_consent, save_cookie_consent
from ism.comms.contracts import DEFAULT_PORTAL_COOKIE_NAME
from ism.comms.sessions import issue_portal_session
from ism.portal.auth import generate_portal_csrf_token
from ism.portal.consent import (
	clear_cookie_consent_rate_limits,
	get_cookie_consent_boot_config,
	get_cookie_consent_policy_version,
	get_cookie_consent_ttl_days,
	get_request_cookie_consent,
	is_cookie_consent_enabled,
	parse_consent_cookie,
	record_cookie_consent,
)
from ism.portal.contracts import find_forbidden_portal_keys
from ism.tests.base import TEST_PREFIX, ISMTestCase


def _extract_set_cookie_header(cm: CookieManager, cookie_name: str) -> str | None:
	resp = Response("ok")
	cm.flush_cookies(resp)
	prefix = f"{cookie_name}="
	for header in resp.headers.getlist("Set-Cookie"):
		if header.startswith(prefix):
			return header
	return None


class TestCustomerCookieConsent(ISMTestCase):
	"""End-to-end tests for Customer Cookie Consent (Plan 2 Component 5)."""

	_SETTINGS_FIELDS = (
		"enable_customer_portal",
		"enable_self_serve_booking",
		"cookie_consent_policy_version",
		"cookie_consent_privacy_policy_url",
	)

	def setUp(self) -> None:
		super().setUp()
		frappe.set_user("Administrator")
		self._saved_user = frappe.session.user
		self._had_request = hasattr(frappe.local, "request")
		self._saved_request = getattr(frappe.local, "request", None)
		self._had_request_ip = hasattr(frappe.local, "request_ip")
		self._saved_request_ip = getattr(frappe.local, "request_ip", None)
		self._had_cm = hasattr(frappe.local, "cookie_manager")
		self._saved_cm = getattr(frappe.local, "cookie_manager", None)
		self._had_response = hasattr(frappe.local, "response")
		self._saved_response = getattr(frappe.local, "response", None)
		self._had_response_headers = hasattr(frappe.local, "response_headers")
		self._saved_response_headers = getattr(frappe.local, "response_headers", None)
		self._had_form_dict = hasattr(frappe.local, "form_dict")
		self._saved_form_dict = getattr(frappe.local, "form_dict", None)

		settings = frappe.get_single("ISM Settings")
		self._saved_settings = {f: getattr(settings, f, None) for f in self._SETTINGS_FIELDS}
		self._save_settings(
			{
				"enable_customer_portal": 1,
				"enable_self_serve_booking": 1,
				"cookie_consent_policy_version": "1.0",
				"cookie_consent_privacy_policy_url": "/privacy",
			}
		)

		conf_patcher = patch.dict(
			frappe.conf,
			{
				"portal_session_signing_secret": "test-cookie-consent-signing-secret-1234567890",
				"cookie_consent_enabled": True,
				"cookie_consent_ttl_days": 180,
				"portal_session_cookie_samesite": "Lax",
				"portal_session_secure_cookie": 1,
			},
			clear=False,
		)
		conf_patcher.start()
		self.addCleanup(conf_patcher.stop)

		clear_cookie_consent_rate_limits()
		frappe.local.request_ip = "198.51.100.77"
		frappe.local.response_headers = {}

	def tearDown(self) -> None:
		try:
			clear_cookie_consent_rate_limits()
			self._save_settings(self._saved_settings)
			frappe.set_user(self._saved_user)
			if self._had_request:
				frappe.local.request = self._saved_request
			elif hasattr(frappe.local, "request"):
				delattr(frappe.local, "request")
			if self._had_request_ip:
				frappe.local.request_ip = self._saved_request_ip
			elif hasattr(frappe.local, "request_ip"):
				delattr(frappe.local, "request_ip")
			if self._had_cm:
				frappe.local.cookie_manager = self._saved_cm
			elif hasattr(frappe.local, "cookie_manager"):
				delattr(frappe.local, "cookie_manager")
			if self._had_response:
				frappe.local.response = self._saved_response
			elif hasattr(frappe.local, "response"):
				delattr(frappe.local, "response")
			if self._had_response_headers:
				frappe.local.response_headers = self._saved_response_headers
			elif hasattr(frappe.local, "response_headers"):
				delattr(frappe.local, "response_headers")
			if self._had_form_dict:
				frappe.local.form_dict = self._saved_form_dict
			elif hasattr(frappe.local, "form_dict"):
				delattr(frappe.local, "form_dict")
		finally:
			super().tearDown()

	def _save_settings(self, updates: dict[str, Any]) -> None:
		settings = frappe.get_single("ISM Settings")
		for k, v in updates.items():
			if hasattr(settings, k):
				setattr(settings, k, v)
		settings.flags.ignore_permissions = True
		settings.save()
		frappe.clear_cache(doctype="ISM Settings")

	def _attach_request(
		self,
		*,
		path: str = "/api/method/ism.api.consent.save_cookie_consent",
		method: str = "POST",
		cookies: dict[str, str] | None = None,
		csrf_token: str | None = None,
		origin: str | None = "https://portal.example.com",
		sec_fetch_site: str | None = None,
		sec_gpc: str | None = None,
		remote_addr: str = "198.51.100.77",
		user_agent: str = "ISM-CookieConsent-Test/1.0",
	) -> CookieManager:
		headers: dict[str, str] = {
			"Host": "portal.example.com",
			"User-Agent": user_agent,
		}
		if origin is not None:
			headers["Origin"] = origin
		if sec_fetch_site is not None:
			headers["Sec-Fetch-Site"] = sec_fetch_site
		if sec_gpc is not None:
			headers["Sec-GPC"] = sec_gpc
		if cookies:
			headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
		if csrf_token is not None:
			headers["X-Frappe-CSRF-Token"] = csrf_token

		builder = EnvironBuilder(
			path=path,
			method=method,
			base_url="https://portal.example.com",
			headers=headers,
			environ_base={"REMOTE_ADDR": remote_addr},
		)
		frappe.local.request = Request(builder.get_environ())
		frappe.local.request_ip = remote_addr
		cm = CookieManager()
		frappe.local.cookie_manager = cm
		frappe.local.response_headers = {}
		return cm

	# ------------------------------------------------------------------
	# 1. ISM Settings Validation & site_config.py Defaults
	# ------------------------------------------------------------------

	def test_ism_settings_validation_and_site_config_defaults(self) -> None:
		# Valid policy versions and URLs
		for valid_url in ("https://example.com/privacy", "http://example.com/cookies", "/privacy-policy", ""):
			self._save_settings(
				{
					"cookie_consent_policy_version": " 2.1-rev_A ",
					"cookie_consent_privacy_policy_url": valid_url,
				}
			)
			reloaded = frappe.get_single("ISM Settings")
			self.assertEqual(reloaded.cookie_consent_policy_version, "2.1-rev_A")

		# Blank policy version falls back to "1.0"
		self._save_settings({"cookie_consent_policy_version": "   "})
		self.assertEqual(get_cookie_consent_policy_version(frappe.get_single("ISM Settings")), "1.0")
		self.assertEqual(get_cookie_consent_policy_version(None), "1.0")

		# Invalid policy versions rejected
		for bad_ver in ("v1 0", "1.0<script>", "x" * 33):
			settings = frappe.get_single("ISM Settings")
			settings.cookie_consent_policy_version = bad_ver
			settings.flags.ignore_permissions = True
			with self.assertRaises(frappe.ValidationError):
				settings.save()

		# Invalid privacy policy URLs rejected
		for bad_url in (
			"javascript:alert(1)",
			"data:text/html,hi",
			"//evil.example.com/phish",
			"https://example.com/\nnewline",
			"https://example.com/" + ("a" * 500),
		):
			settings = frappe.get_single("ISM Settings")
			settings.cookie_consent_privacy_policy_url = bad_url
			settings.flags.ignore_permissions = True
			with self.assertRaises(frappe.ValidationError):
				settings.save()

		# site_config.py overrides and bounds
		self.assertTrue(is_cookie_consent_enabled())
		self.assertEqual(get_cookie_consent_ttl_days(), 180)
		with patch.dict(frappe.conf, {"cookie_consent_enabled": 0, "cookie_consent_ttl_days": 90}, clear=False):
			self.assertFalse(is_cookie_consent_enabled())
			self.assertEqual(get_cookie_consent_ttl_days(), 90)
		with patch.dict(frappe.conf, {"cookie_consent_ttl_days": 0}, clear=False):
			self.assertIn(get_cookie_consent_ttl_days(), (1, 180))
		with patch.dict(frappe.conf, {"cookie_consent_ttl_days": 999}, clear=False):
			self.assertIn(get_cookie_consent_ttl_days(), (365, 180))

	# ------------------------------------------------------------------
	# 2. Cookie Parsing & Fail-Closed Behavior
	# ------------------------------------------------------------------

	def test_cookie_parsing_and_fail_closed_invalidation(self) -> None:
		now_ts = int(time.time())
		valid_payload = {"v": "1.0", "cid": "cc_TestConsentId123456", "e": 1, "f": 1, "a": 0, "ts": now_ts}
		raw_valid = quote(json.dumps(valid_payload, separators=(",", ":")))

		parsed = parse_consent_cookie(raw_valid)
		self.assertIsNotNone(parsed)
		self.assertEqual(parsed["consent_id"], "cc_TestConsentId123456")
		self.assertTrue(parsed["essential"])
		self.assertTrue(parsed["functional"])
		self.assertFalse(parsed["analytics"])

		# Malformed / oversized / invalid shapes fail closed to None
		self.assertIsNone(parse_consent_cookie(None))
		self.assertIsNone(parse_consent_cookie(""))
		self.assertIsNone(parse_consent_cookie("{not-json"))
		self.assertIsNone(parse_consent_cookie(quote(json.dumps([1, 2, 3]))))
		self.assertIsNone(parse_consent_cookie("x" * 513))
		self.assertIsNone(parse_consent_cookie(quote(json.dumps({**valid_payload, "cid": "bad_id"}))))
		self.assertIsNone(parse_consent_cookie(quote(json.dumps({**valid_payload, "e": 0}))))
		self.assertIsNone(parse_consent_cookie(quote(json.dumps({**valid_payload, "ts": "not-an-int"}))))

		# Expired timestamp & policy version bump fail closed in get_request_cookie_consent
		self._attach_request(method="GET", cookies={"ism_cookie_consent": raw_valid})
		self.assertIsNotNone(get_request_cookie_consent(policy_version="1.0", ttl_days=180))
		self.assertIsNone(get_request_cookie_consent(policy_version="1.1", ttl_days=180))

		expired_raw = quote(json.dumps({**valid_payload, "ts": now_ts - (181 * 86400)}))
		self._attach_request(method="GET", cookies={"ism_cookie_consent": expired_raw})
		self.assertIsNone(get_request_cookie_consent(policy_version="1.0", ttl_days=180))

	# ------------------------------------------------------------------
	# 3. Anonymous Consent Recording, Set-Cookie Flags, GPC & Zero Forbidden Keys
	# ------------------------------------------------------------------

	def test_anonymous_recording_audit_log_cookie_flags_and_gpc(self) -> None:
		csrf = generate_portal_csrf_token()
		cm = self._attach_request(csrf_token=csrf, sec_gpc="1")
		frappe.set_user("Guest")

		res = save_cookie_consent(
			action="accept_all",
			functional=False,
			analytics=False,
			surface="book",
			gpc_signal=False,
		)
		self.assertTrue(res["success"])
		self.assertEqual(find_forbidden_portal_keys(res), [])
		self.assertNotIn("cookie_value", res)

		consent_id = res["consent"]["consent_id"]
		self.assertRegex(consent_id, r"^cc_[A-Za-z0-9_-]{16,48}$")
		self.assertTrue(res["consent"]["essential"])
		self.assertTrue(res["consent"]["functional"])
		self.assertTrue(res["consent"]["analytics"])

		set_cookie = _extract_set_cookie_header(cm, "ism_cookie_consent")
		self.assertIsNotNone(set_cookie)
		self.assertIn("Path=/", set_cookie)
		self.assertIn("SameSite=Lax", set_cookie)
		self.assertIn("Secure", set_cookie)
		self.assertNotIn("HttpOnly", set_cookie)
		self.assertIn(f"Max-Age={180 * 86400}", set_cookie)

		row_name = frappe.db.get_value("Customer Cookie Consent", {"consent_id": consent_id}, "name")
		self.assertIsNotNone(row_name)
		self.track("Customer Cookie Consent", row_name)
		doc = frappe.get_doc("Customer Cookie Consent", row_name)
		self.assertEqual(doc.action, "accept_all")
		self.assertEqual(doc.surface, "book")
		self.assertEqual(doc.essential, 1)
		self.assertEqual(doc.functional, 1)
		self.assertEqual(doc.analytics, 1)
		self.assertEqual(doc.gpc_signal, 1)
		self.assertEqual(len(doc.ip_hash or ""), 24)
		self.assertEqual(len(doc.user_agent_hash or ""), 24)
		self.assertNotIn("198.51.100.77", doc.ip_hash)
		self.assertFalse(doc.customer)
		self.assertFalse(doc.phone_e164)
		self.assertFalse(doc.portal_session_id)

		# Customize, reject_non_essential, withdraw canonicalize flags properly
		for action, fn_in, an_in, exp_f, exp_a in (
			("customize", True, False, 1, 0),
			("reject_non_essential", True, True, 0, 0),
			("withdraw", True, True, 0, 0),
		):
			self._attach_request(csrf_token=csrf)
			out = record_cookie_consent(
				action=action,
				functional=fn_in,
				analytics=an_in,
				surface="portal",
				gpc_signal=False,
			)
			latest = frappe.get_all(
				"Customer Cookie Consent",
				filters={"consent_id": out["consent"]["consent_id"]},
				fields=["name", "essential", "functional", "analytics", "action"],
				order_by="creation desc",
				limit=1,
			)[0]
			self.track("Customer Cookie Consent", latest.name)
			self.assertEqual(latest.essential, 1)
			self.assertEqual(latest.functional, exp_f)
			self.assertEqual(latest.analytics, exp_a)
			self.assertEqual(latest.action, action)

	# ------------------------------------------------------------------
	# 4. Authenticated Portal Linkage, Zero PII on GET, Customer Delete Safe
	# ------------------------------------------------------------------

	def test_authenticated_portal_linkage_zero_pii_get_and_customer_delete_safe(self) -> None:
		phone = "+14165550410"
		customer = self.create_test_customer(
			f"{TEST_PREFIX}ConsentCust410",
			mobile_no=phone,
			email_id="consent410@example.test",
		)
		session = issue_portal_session(
			auth_method="sms_otp",
			scope_type="customer",
			phone_e164=phone,
			customer=customer.name,
			set_response_cookie=False,
		)
		self.track("Customer Portal Session", session.session_id)

		csrf = generate_portal_csrf_token(session)
		self._attach_request(
			cookies={DEFAULT_PORTAL_COOKIE_NAME: session.cookie_value},
			csrf_token=csrf,
		)
		frappe.set_user("Guest")

		save_res = save_cookie_consent(
			action="customize",
			functional=True,
			analytics=False,
			surface="portal",
		)
		self.assertTrue(save_res["success"])
		cid = save_res["consent"]["consent_id"]
		row_name = frappe.db.get_value("Customer Cookie Consent", {"consent_id": cid}, "name")
		self.assertIsNotNone(row_name)
		self.track("Customer Cookie Consent", row_name)

		audit_doc = frappe.get_doc("Customer Cookie Consent", row_name)
		self.assertEqual(audit_doc.customer, customer.name)
		self.assertEqual(audit_doc.phone_e164, phone)
		self.assertEqual(audit_doc.portal_session_id, session.session_id)

		# GET endpoint leaks zero PII even when authenticated
		self._attach_request(
			path="/api/method/ism.api.consent.get_cookie_consent",
			method="GET",
			cookies={DEFAULT_PORTAL_COOKIE_NAME: session.cookie_value},
		)
		get_res = get_cookie_consent(surface="portal")
		self.assertEqual(find_forbidden_portal_keys(get_res), [])
		get_blob = json.dumps(get_res)
		for secret in (customer.name, customer.customer_name, phone, session.session_id):
			self.assertNotIn(secret, get_blob)

		# Customer deletion is NOT blocked by Customer Cookie Consent (ignore_links_on_delete)
		frappe.set_user("Administrator")
		frappe.delete_doc("Customer", customer.name, ignore_permissions=True)
		self.assertFalse(frappe.db.exists("Customer", customer.name))

	# ------------------------------------------------------------------
	# 5. Security Gates: CSRF, Origin/Sec-Fetch-Site, 60/hr Rate Limit, Immutability
	# ------------------------------------------------------------------

	def test_security_gates_csrf_origin_rate_limit_and_immutability(self) -> None:
		valid_csrf = generate_portal_csrf_token()

		# Missing CSRF / invalid CSRF / cross-origin Origin / cross-site Sec-Fetch-Site
		for kwargs in (
			{"csrf_token": None, "origin": "https://portal.example.com"},
			{"csrf_token": "wrong-token", "origin": "https://portal.example.com"},
			{"csrf_token": valid_csrf, "origin": "https://evil.example.com"},
			{"csrf_token": valid_csrf, "origin": None, "sec_fetch_site": "cross-site"},
		):
			self._attach_request(**kwargs)
			frappe.set_user("Guest")
			with self.assertRaises(frappe.CSRFTokenError):
				save_cookie_consent(action="accept_all", surface="portal")

		# Immutability: existing Customer Cookie Consent row cannot be mutated
		self._attach_request(csrf_token=valid_csrf)
		res = save_cookie_consent(action="reject_non_essential", surface="portal")
		row_name = frappe.db.get_value(
			"Customer Cookie Consent",
			{"consent_id": res["consent"]["consent_id"]},
			"name",
		)
		self.track("Customer Cookie Consent", row_name)

		frappe.set_user("Administrator")
		existing = frappe.get_doc("Customer Cookie Consent", row_name)
		existing.analytics = 1
		with self.assertRaises(frappe.ValidationError):
			existing.save(ignore_permissions=True)

		# 60/hr IP rate limit
		clear_cookie_consent_rate_limits()
		rl_ip = "198.51.100.88"
		for _i in range(60):
			self._attach_request(csrf_token=valid_csrf, remote_addr=rl_ip)
			rl_res = record_cookie_consent(action="reject_non_essential", surface="other")
			rl_row = frappe.db.get_value(
				"Customer Cookie Consent",
				{"consent_id": rl_res["consent"]["consent_id"]},
				"name",
			)
			self.track("Customer Cookie Consent", rl_row)

		self._attach_request(csrf_token=valid_csrf, remote_addr=rl_ip)
		with self.assertRaises(frappe.TooManyRequestsError):
			record_cookie_consent(action="reject_non_essential", surface="other")

	# ------------------------------------------------------------------
	# 6. SSR Integration Across /portal, /book, /quote-approval
	# ------------------------------------------------------------------

	def test_ssr_integration_across_customer_routes_xss_and_suppression(self) -> None:
		customer = self.create_test_customer(f"{TEST_PREFIX}ConsentSSR", mobile_no="+14165550411")
		vehicle = self.create_test_vehicle(
			customer=customer.name,
			model="Model 3",
			model_year=2023,
			license_plate="SSR411",
			vin="5YJ3E1EA1PF000411",
		)
		ro = self.create_test_repair_order(
			customer=customer.name,
			vehicle=vehicle.name,
			status="Pending Authorization",
			services=[
				{
					"service_title": "Brake Inspection",
					"status": "Pending Approval",
					"labor_hours": 1.0,
					"labor_rate": 150.0,
					"labor_amount": 150.0,
					"total_amount": 150.0,
				}
			],
		)
		self.create_test_schedule_entry(
			customer=customer.name,
			vehicle=vehicle.name,
			repair_order=ro.name,
			scheduled_date=add_days(today(), 3),
			scheduled_time="09:00:00",
			estimated_duration=60,
			status="Scheduled",
		)
		approval_token, _ = get_or_create_approval_token(ro.name)

		for path, route_name, query in (
			("/portal", "portal", None),
			("/book", "book", None),
			("/quote-approval", "quote_approval", f"token={approval_token}"),
		):
			with self.subTest(route=route_name):
				self._attach_request(
					path=f"{path}?{query}" if query else path,
					method="GET",
					origin=None,
				)
				if query:
					frappe.local.form_dict = frappe._dict({"token": approval_token})
				else:
					frappe.local.form_dict = frappe._dict()
				resp = get_response(route_name)
				self.assertEqual(resp.status_code, 200)
				html = resp.get_data(as_text=True)
				self.assertIn('id="ism-cookie-consent-boot"', html)
				self.assertIn("/assets/ism/shared/cookie_consent.css", html)
				self.assertIn("/assets/ism/shared/cookie_consent.js", html)
				self.assertIn("data-ism-cookie-settings", html)

				boot_match = re.search(
					r'<script[^>]*id="ism-cookie-consent-boot"[^>]*>(.*?)</script>',
					html,
					re.DOTALL,
				)
				self.assertIsNotNone(boot_match)
				boot_data = json.loads(boot_match.group(1))
				self.assertTrue(boot_data["enabled"])
				self.assertEqual(find_forbidden_portal_keys(boot_data), [])

		# XSS payload in policy version / URL is safely escaped in boot JSON
		xss = '</script><img src=x onerror="alert(1)">'
		with patch("ism.portal.consent.get_cookie_consent_policy_version", return_value="1.0"), patch(
			"ism.portal.consent.sanitize_privacy_policy_url",
			return_value=f"/privacy?q={xss}",
		):
			boot_cfg = get_cookie_consent_boot_config(surface="portal")
			self.assertIn(xss, boot_cfg["privacy_policy_url"])
			self._attach_request(path="/portal", method="GET", origin=None)
			frappe.local.form_dict = frappe._dict()
			resp_xss = get_response("portal")
			html_xss = resp_xss.get_data(as_text=True)
			self.assertNotIn("</script><img", html_xss)

		# Suppression when cookie_consent_enabled = False
		with patch.dict(frappe.conf, {"cookie_consent_enabled": False}, clear=False):
			self._attach_request(path="/portal", method="GET", origin=None)
			frappe.local.form_dict = frappe._dict()
			resp_off = get_response("portal")
			html_off = resp_off.get_data(as_text=True)
			self.assertNotIn('id="ism-cookie-consent-boot"', html_off)
			self.assertNotIn("/assets/ism/shared/cookie_consent.js", html_off)
			self.assertNotIn("data-ism-cookie-settings", html_off)
