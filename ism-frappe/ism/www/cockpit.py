# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Frappe web page controller for the ISM Shop OS Executive & Dispatch Cockpit (/cockpit)."""

from __future__ import annotations

import re
from typing import Any

import frappe
from frappe import _

from ism.portal.security import safe_json_for_script as _safe_json_for_script
from ism.utils.web_security import apply_page_security_headers, compute_asset_version

no_cache = 1

_COCKPIT_ASSET_PATHS: tuple[str, ...] = (
	"board/vendor/socket.io.min.js",
	"board/board.css",
	"cockpit/cockpit.css",
	"cockpit/cockpit.js",
)

ALLOWED_COCKPIT_ROLES: frozenset[str] = frozenset(
	{
		"ISM Manager",
		"ISM Service Advisor",
		"System Manager",
	}
)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _sanitize_date(raw: Any) -> str:
	val = str(raw or "").strip()
	return val if _DATE_RE.match(val) else ""


def get_context(context):
	context.no_cache = 1
	context.show_sidebar = False
	apply_page_security_headers(context)
	context.asset_version = compute_asset_version(_COCKPIT_ASSET_PATHS)

	user = frappe.session.user
	if not user or user == "Guest":
		frappe.local.flags.redirect_location = "/login?redirect-to=/cockpit"
		raise frappe.Redirect

	roles = sorted(set(frappe.get_roles(user)))
	if user != "Administrator" and not (set(roles) & ALLOWED_COCKPIT_ROLES):
		frappe.local.flags.redirect_location = "/tech"
		raise frappe.Redirect

	full_name = frappe.utils.get_fullname(user) or user
	initial_date = _sanitize_date(frappe.form_dict.get("date"))

	initial_snapshot = None
	try:
		from ism.board import cockpit_view

		initial_snapshot = cockpit_view.get_cockpit_view(date=initial_date or None)
	except Exception:
		frappe.log_error(
			title="ISM Cockpit Initial Snapshot Error",
			message=frappe.get_traceback(),
		)
		initial_snapshot = None

	socketio_port = frappe.conf.get("socketio_port")
	paperclip_url = str(frappe.conf.get("ism_paperclip_url") or "http://localhost:3100").strip()
	boot_payload = {
		"csrf_token": frappe.sessions.get_csrf_token(),
		"user": user,
		"full_name": full_name,
		"roles": roles,
		"initial_date": initial_date,
		"paperclip_url": paperclip_url,
		"site_name": getattr(frappe.local, "site", ""),
		"socketio_port": socketio_port,
		"realtime": {
			"socketio_port": socketio_port,
			"site_name": getattr(frappe.local, "site", ""),
			"events": [
				"ism_board_thread_summary",
				"ism_board_projection",
				"ism_board_event",
			],
		},
		"initial_snapshot": initial_snapshot,
	}

	context.title = _("ISM Shop OS — Cockpit")
	context.paperclip_url = paperclip_url
	context.user_full_name = full_name
	context.user_role_label = (
		"Manager"
		if ("ISM Manager" in roles or "System Manager" in roles or user == "Administrator")
		else "Service Advisor"
	)
	context.cockpit_boot_json = _safe_json_for_script(boot_payload)
	return context
