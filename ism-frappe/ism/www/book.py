# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Frappe web page controller for the hosted self-serve booking alias (/book)."""

from __future__ import annotations

from typing import Any

from frappe import _

from ism.portal.security import safe_json_for_script
from ism.utils.web_security import (
	DEFAULT_SECURITY_HEADERS,
	PORTAL_ASSET_PATHS,
	apply_page_security_headers,
	compute_asset_version,
)
from ism.www.portal import _fallback_disabled_boot_config, build_unified_portal_context

no_cache = 1

SECURITY_HEADERS: dict[str, str] = dict(DEFAULT_SECURITY_HEADERS)


def _compute_asset_version() -> str:
	"""Compute a short deterministic cache-busting token from unified portal assets."""
	return compute_asset_version(PORTAL_ASSET_PATHS)


def _apply_security_headers(context: Any) -> dict[str, str]:
	"""Enforce clickjacking, referrer, and no-store headers on Frappe response and page context."""
	return apply_page_security_headers(context)


def get_context(context):
	"""Populate unified portal context for /book with preserved booking boot attributes."""
	build_unified_portal_context(
		context,
		default_view="book",
		entry_route="book",
		require_portal_enabled=False,
	)
	context.no_cache = 1
	context.show_sidebar = False
	context.no_breadcrumbs = True
	context.full_width = True
	apply_page_security_headers(context)
	context.asset_version = compute_asset_version(PORTAL_ASSET_PATHS)

	booking_boot = context.portal_boot["booking"]
	context.boot_config = booking_boot
	context.boot_config_json = safe_json_for_script(booking_boot)
	context.title = booking_boot.get("title") or _("Book Your Service Appointment")
	return context


__all__ = [
	"SECURITY_HEADERS",
	"_apply_security_headers",
	"_compute_asset_version",
	"_fallback_disabled_boot_config",
	"get_context",
	"no_cache",
]
