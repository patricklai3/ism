# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Legacy post_model_sync migration (superseded by phase2_capabilities_and_scheduling_diet)."""

from __future__ import annotations

import frappe


def execute() -> None:
	"""No-op once Equipment Tag / Service Package Equipment have been retired by Phase 2."""
	if not (
		frappe.db.exists("DocType", "Service Package")
		and frappe.db.exists("DocType", "Service Package Equipment")
		and frappe.db.exists("DocType", "Equipment Tag")
		and frappe.db.table_exists("Service Package Equipment")
		and frappe.db.table_exists("Equipment Tag")
	):
		return
