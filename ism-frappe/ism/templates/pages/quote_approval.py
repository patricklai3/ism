# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from __future__ import annotations

import frappe
from frappe import _

from ism.api.approval import get_public_quote_approval
from ism.portal.auth import (
	assert_portal_enabled,
	exchange_ro_approval_token,
	generate_portal_csrf_token,
	get_public_portal_branding,
)
from ism.portal.security import safe_json_for_script
from ism.utils.web_security import (
	PORTAL_ASSET_PATHS,
	apply_page_security_headers,
	compute_asset_version,
)

no_cache = 1


def get_context(context):
	assert_portal_enabled()
	context.no_cache = 1
	context.show_sidebar = False
	context.full_width = True
	apply_page_security_headers(context)
	context.asset_version = compute_asset_version(PORTAL_ASSET_PATHS)
	raw_token = frappe.form_dict.get("token")
	token = raw_token.strip() if isinstance(raw_token, str) else ""

	branding = get_public_portal_branding()

	authenticated = False
	active_session = None
	active_ro: str | None = None
	token_error: str | None = None

	if token:
		try:
			exchange = exchange_ro_approval_token(token, set_response_cookie=True)
			if exchange.get("valid"):
				authenticated = True
				active_session = exchange.get("session")
				active_ro = exchange.get("repair_order") or None
				if not getattr(frappe.flags, "in_test", False):
					frappe.db.commit()
			else:
				token_error = exchange.get("error") or _("This estimate link is invalid or has expired.")
		except (frappe.ValidationError, frappe.TooManyRequestsError) as exc:
			token_error = str(exc) or _("This estimate link is invalid or has expired.")
		except Exception:
			frappe.log_error(
				title="Quote Approval Session Exchange Error",
				message=frappe.get_traceback(),
			)
			token_error = _("Unable to start your portal session right now.")
	else:
		token_error = _("Invalid or missing approval token.")

	if authenticated:
		try:
			res = get_public_quote_approval(token)
			if res.get("valid"):
				ro_info = res.get("repair_order") or {}
				active_ro = active_ro or ro_info.get("name") or None
			else:
				token_error = res.get("error") or _("This estimate link is invalid or has expired.")
		except (frappe.ValidationError, frappe.TooManyRequestsError) as exc:
			token_error = str(exc) or _("Invalid or missing approval token.")
			res = {"valid": False, "error": token_error}
		except Exception:
			frappe.log_error(
				title="Quote Approval Portal Load Error",
				message=frappe.get_traceback(),
			)
			token_error = _("Unable to load repair estimate authorization at this time.")
			res = {"valid": False, "error": token_error}
	else:
		res = {"valid": False, "error": token_error}

	csrf_token = (
		generate_portal_csrf_token(active_session)
		if frappe.session.user == "Guest"
		else frappe.sessions.get_csrf_token()
	)

	context.token = token
	context.approval_data = res
	context.csrf_token = csrf_token
	context.branding = branding
	context.portal_boot = {
		"authenticated": authenticated,
		"shop": branding,
		"token_error": token_error,
		"should_strip_query_token": bool(token),
		"initial_section": "quote",
		"active_ro": active_ro if authenticated else None,
		"active_schedule_entry": None,
		"csrf_token": csrf_token,
		"entry_route": "quote_approval",
	}
	context.portal_boot_json = safe_json_for_script(context.portal_boot)
	context.title = _("Repair Estimate Authorization")
