# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document

TIME_LOG_TECH_WINDOW_INDEX_NAME = "idx_ism_ro_time_log_tech_window"


class RepairOrderTimeLog(Document):
	pass


def on_doctype_update():
	"""Ensure composite (technician, to_time, from_time) index exists for overlap lookups."""
	if not frappe.db.table_exists("Repair Order Time Log"):
		return
	frappe.db.add_index(
		"Repair Order Time Log",
		["technician", "to_time", "from_time"],
		index_name=TIME_LOG_TECH_WINDOW_INDEX_NAME,
	)
