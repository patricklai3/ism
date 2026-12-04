# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Whitelisted REST API endpoints for Customer Cookie Consent."""

from __future__ import annotations

from typing import Any

import frappe
from werkzeug.datastructures import Headers

from ism.portal.auth import enforce_portal_csrf_and_origin
from ism.portal.consent import get_cookie_consent_boot_config, record_cookie_consent


def _set_consent_no_store_headers() -> None:
	"""Attach private non-cacheable HTTP headers with ``Vary: Cookie``."""
	headers = getattr(frappe.local, "response_headers", None)
	if headers is None:
		headers = Headers()
		frappe.local.response_headers = headers

	headers["Cache-Control"] = "private, no-store, max-age=0"
	headers["Pragma"] = "no-cache"

	existing_vary_values: list[str] = []
	if isinstance(headers, Headers):
		existing_vary_values = headers.getlist("Vary")
	else:
		for key in list(headers.keys()):
			if str(key).lower() == "vary":
				val = headers.pop(key)
				if isinstance(val, str):
					existing_vary_values.append(val)

	vary_tokens: list[str] = []
	seen_lower: set[str] = set()
	for raw_val in existing_vary_values:
		for tok in raw_val.split(","):
			clean = tok.strip()
			if clean and clean.lower() not in seen_lower:
				vary_tokens.append(clean)
				seen_lower.add(clean.lower())
	if "cookie" not in seen_lower:
		vary_tokens.append("Cookie")

	headers["Vary"] = ", ".join(vary_tokens)


@frappe.whitelist(allow_guest=True, methods=["GET"])  # nosemgrep
def get_cookie_consent(surface: str = "other") -> dict[str, Any]:
	"""Return zero-PII cookie consent configuration and current browser consent state."""
	_set_consent_no_store_headers()
	return get_cookie_consent_boot_config(surface=surface)


@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep
def save_cookie_consent(
	action: str,
	functional: bool | int | str = False,
	analytics: bool | int | str = False,
	surface: str = "other",
	gpc_signal: bool | int | str = False,
) -> dict[str, Any]:
	"""Persist customer cookie consent preferences (cookie + append-only audit log)."""
	_set_consent_no_store_headers()
	enforce_portal_csrf_and_origin()
	return record_cookie_consent(
		action=action,
		functional=functional,
		analytics=analytics,
		surface=surface,
		gpc_signal=gpc_signal,
	)
