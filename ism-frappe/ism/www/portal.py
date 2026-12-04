# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Frappe web page controller for the Unified Customer Portal (/portal)."""

from __future__ import annotations

from typing import Any

import frappe
from frappe import _
from frappe.utils import now_datetime

from ism.booking.contracts import (
	ALLOWED_VEHICLE_MODELS,
	DEFAULT_BOOKING_TITLE,
	DEFAULT_MAX_PACKAGES_PER_BOOKING,
	ERR_BOOKING_DISABLED,
	HONEYPOT_FIELD_NAME,
	PORTAL_ROUTE,
	VEHICLE_MIN_YEAR,
)
from ism.booking.service import get_booking_boot_config
from ism.comms.contracts import get_client_ip
from ism.portal.auth import (
	assert_portal_enabled,
	exchange_booking_token,
	exchange_ro_approval_token,
	generate_portal_csrf_token,
	get_active_portal_session,
	get_public_portal_branding,
)
from ism.portal.consent import get_cookie_consent_boot_config
from ism.portal.security import safe_json_for_script
from ism.utils.web_security import (
	PORTAL_ASSET_PATHS,
	apply_page_security_headers,
	compute_asset_version,
)

no_cache = 1

_INVALID_LINK_SIGNIN_MSG = _(
	"This link is invalid or has expired. Sign in below with your mobile phone number."
)
_VALID_VIEWS = ("visits", "book")


def _clean_query_str(key: str) -> str:
	raw_val = frappe.form_dict.get(key)
	return raw_val.strip() if isinstance(raw_val, str) else ""


def _fallback_disabled_boot_config() -> dict[str, Any]:
	"""Return a safe, zero-PII disabled booking boot payload when config loading fails."""
	return {
		"enabled": False,
		"demo_mode": False,
		"disabled_reason": ERR_BOOKING_DISABLED,
		"title": DEFAULT_BOOKING_TITLE,
		"intro": "",
		"shop": {"name": "Our Service Center", "phone": "", "email": ""},
		"policy": {
			"max_packages_per_booking": DEFAULT_MAX_PACKAGES_PER_BOOKING,
			"require_email": False,
			"enable_waiter_preference": True,
			"horizon_days": 30,
			"min_lead_time_minutes": 120,
			"currency": "CAD",
		},
		"vehicle_models": list(ALLOWED_VEHICLE_MODELS),
		"vehicle_year_min": VEHICLE_MIN_YEAR,
		"vehicle_year_max": now_datetime().year + 1,
		"honeypot_enabled": True,
		"honeypot_field": HONEYPOT_FIELD_NAME,
		"form_nonce": None,
		"portal_url": PORTAL_ROUTE,
	}


def build_unified_portal_context(
	context: Any,
	*,
	default_view: str = "visits",
	entry_route: str = "portal",
	require_portal_enabled: bool = True,
) -> Any:
	"""Populate shared SSR context for /portal and /book unified customer surfaces."""
	if require_portal_enabled:
		assert_portal_enabled()

	context.no_cache = 1
	context.show_sidebar = False
	context.no_breadcrumbs = True
	context.full_width = True
	apply_page_security_headers(context)
	context.asset_version = compute_asset_version(PORTAL_ASSET_PATHS)

	branding = get_public_portal_branding()
	portal_enabled = bool(branding.get("portal_enabled"))

	requested_view = _clean_query_str("view").lower()
	initial_view = requested_view if requested_view in _VALID_VIEWS else default_view
	if not portal_enabled and initial_view == "visits":
		initial_view = "book"

	try:
		booking_boot = get_booking_boot_config(client_ip=get_client_ip())
	except Exception:
		frappe.log_error(
			title="Self-Serve Booking Page Boot Error",
			message=frappe.get_traceback(),
		)
		booking_boot = _fallback_disabled_boot_config()

	token = _clean_query_str("token")
	booking_token = _clean_query_str("booking_token")
	requested_ro = _clean_query_str("ro") or None
	requested_se = _clean_query_str("schedule_entry") or None

	authenticated = False
	active_session = None
	token_error: str | None = None
	should_strip_query_token = False
	active_ro: str | None = None
	active_schedule_entry: str | None = None

	if portal_enabled:
		if token:
			should_strip_query_token = True
			try:
				exchange = exchange_ro_approval_token(token, set_response_cookie=True)
				if exchange.get("valid"):
					authenticated = True
					active_session = exchange.get("session")
					active_ro = exchange.get("repair_order")
					if not getattr(frappe.flags, "in_test", False):
						frappe.db.commit()
				else:
					token_error = _INVALID_LINK_SIGNIN_MSG
			except (frappe.ValidationError, frappe.TooManyRequestsError) as exc:
				token_error = str(exc) or _INVALID_LINK_SIGNIN_MSG
			except Exception:
				frappe.log_error(
					title="Customer Portal RO Token Exchange Error",
					message=frappe.get_traceback(),
				)
				token_error = _INVALID_LINK_SIGNIN_MSG
		elif booking_token:
			should_strip_query_token = True
			try:
				exchange = exchange_booking_token(booking_token, set_response_cookie=True)
				if exchange.get("valid"):
					authenticated = True
					active_session = exchange.get("session")
					active_schedule_entry = exchange.get("schedule_entry")
					active_ro = exchange.get("repair_order")
					if not getattr(frappe.flags, "in_test", False):
						frappe.db.commit()
				else:
					token_error = _INVALID_LINK_SIGNIN_MSG
			except (frappe.ValidationError, frappe.TooManyRequestsError) as exc:
				token_error = str(exc) or _INVALID_LINK_SIGNIN_MSG
			except Exception:
				frappe.log_error(
					title="Customer Portal Booking Token Exchange Error",
					message=frappe.get_traceback(),
				)
				token_error = _INVALID_LINK_SIGNIN_MSG
		else:
			session = get_active_portal_session(touch=True)
			if session:
				authenticated = True
				active_session = session
				active_ro = requested_ro or getattr(session, "repair_order", None)
				active_schedule_entry = requested_se or getattr(session, "schedule_entry", None)
	elif token or booking_token:
		should_strip_query_token = True

	try:
		csrf_token = (
			generate_portal_csrf_token(active_session)
			if frappe.session.user == "Guest"
			else (frappe.sessions.get_csrf_token() or "")
		)
	except Exception:
		csrf_token = ""

	try:
		cookie_consent = get_cookie_consent_boot_config(surface=entry_route)
	except Exception:
		frappe.log_error(
			title="Cookie Consent Boot Config Error",
			message=frappe.get_traceback(),
		)
		cookie_consent = {"enabled": False, "privacy_policy_url": ""}

	shop_boot = dict(branding)
	if entry_route == "book":
		shop_boot.pop("pickup_hours_text", None)

	portal_boot = {
		"authenticated": authenticated,
		"demo_mode": bool(branding.get("demo_mode")),
		"shop": shop_boot,
		"token_error": token_error,
		"should_strip_query_token": should_strip_query_token,
		"initial_view": initial_view,
		"initial_section": None,
		"active_ro": active_ro if authenticated else None,
		"active_schedule_entry": active_schedule_entry if authenticated else None,
		"csrf_token": csrf_token,
		"entry_route": entry_route,
		"booking": booking_boot,
		"cookie_consent": {
			"enabled": bool(cookie_consent.get("enabled")),
			"privacy_policy_url": cookie_consent.get("privacy_policy_url") or "",
		},
	}

	context.csrf_token = csrf_token
	context.branding = shop_boot
	context.portal_boot = portal_boot
	context.portal_boot_json = safe_json_for_script(portal_boot)
	context.cookie_consent = cookie_consent
	context.cookie_consent_json = safe_json_for_script(cookie_consent)
	context.title = (
		booking_boot.get("title") or _("Book Your Service Appointment")
		if entry_route == "book"
		else _("Customer Portal")
	)
	return context


def get_context(context):
	return build_unified_portal_context(
		context,
		default_view="visits",
		entry_route="portal",
		require_portal_enabled=True,
	)
