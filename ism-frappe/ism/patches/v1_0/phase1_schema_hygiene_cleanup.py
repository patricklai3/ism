# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Idempotent Phase 1 schema hygiene migration.

1. Deletes the 29 legacy ERPNext Custom Fields and 5 newly pruned active Custom Fields,
   and drops their underlying MariaDB columns if present.
2. Drops orphan Service Package columns and obsolete ISM Settings rows in tabSingles / __Auth.
3. Deletes the obsolete Repair Order Schedule Entry DocType and drops its table.
4. Drops removed Phase 1 dead columns from modified ISM DocTypes safely.
"""

from __future__ import annotations

import re

import frappe

from ism.setup_tasks.fields import LEGACY_FIELDS_TO_REMOVE, cleanup_legacy_custom_fields

_DROPPED_ACTIVE_CUSTOM_FIELDS: dict[str, tuple[str, ...]] = {
	"Item": ("is_vehicle_part", "revision", "custom_frt"),
	"Request for Quotation": ("repair_order",),
	"Sales Invoice": ("repair_order",),
}

_DROPPED_DOCTYPE_COLUMNS: dict[str, tuple[str, ...]] = {
	"Service Package": ("is_mobile_capable", "self_serve_required_tags"),
	"Shop Board Event": (
		"resolved_by",
		"resolved_at",
		"card_schema",
		"resolution_payload",
		"resolution_state",
		"action_item",
		"ai_status",
		"ai_error",
		"confidence_score",
		"parent_event",
		"target_role",
		"thread_type",
		"transcript",
	),
	"Shop Board Thread": ("thread_type", "open_action_card_ids"),
	"Shop Action Item": ("clearing_condition_type", "clearing_condition_json", "auto_cleared"),
	"Repair Order": (
		"price_list",
		"has_shop_floor_override",
		"override_notes",
		"total_billed_hours",
		"origin_schedule_entry",
		"service_advisor",
	),
	"Repair Order Service": ("actual_duration_hours",),
	"Repair Order Time Log": ("job_id",),
	"Repair Vehicle": ("next_service_odometer", "next_service_date"),
	"Service Package Item": ("is_labor", "warranty_period"),
	"Inspection Template Item": ("photo_required",),
	"Schedule Entry": ("last_rescheduled_at",),
	"Shop Health Snapshot": ("evaluated_by",),
	"SMS Audit Log": ("webhook_payload_sanitized",),
	"SMS Opt Out": ("last_event_id", "customer", "notes"),
}

_DROPPED_ISM_SETTINGS_SINGLES: tuple[str, ...] = (
	"board_ai_orchestrator_model",
	"board_ai_provider",
	"board_ai_api_key",
	"board_ai_endpoint",
	"board_ai_model",
	"board_ai_auto_process",
	"sms_gateway_endpoint",
	"sms_gateway_api_key",
	"sms_webhook_hmac_secret",
	"square_currency",
)

_DROPPED_ISM_SETTINGS_AUTH_FIELDS: tuple[str, ...] = (
	"board_ai_api_key",
	"sms_gateway_api_key",
	"sms_webhook_hmac_secret",
)

_SAFE_COL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _drop_columns_if_present(doctype: str, columns: tuple[str, ...] | list[str]) -> None:
	if not frappe.db.table_exists(doctype):
		return
	for col in columns:
		if not _SAFE_COL_RE.fullmatch(col):
			continue
		if frappe.db.has_column(doctype, col):
			frappe.db.sql_ddl(f"ALTER TABLE `tab{doctype}` DROP COLUMN `{col}`")


def _cleanup_custom_fields() -> None:
	cleanup_legacy_custom_fields()
	for dt, fieldnames in LEGACY_FIELDS_TO_REMOVE.items():
		_drop_columns_if_present(dt, fieldnames)

	for dt, fieldnames in _DROPPED_ACTIVE_CUSTOM_FIELDS.items():
		existing = frappe.get_all(
			"Custom Field",
			filters={"dt": dt, "fieldname": ["in", list(fieldnames)]},
			pluck="name",
		)
		for cf_name in existing:
			frappe.delete_doc("Custom Field", cf_name, force=True, ignore_permissions=True)
		_drop_columns_if_present(dt, fieldnames)


def _cleanup_ism_settings_singles() -> None:
	frappe.db.sql(
		"""
		DELETE FROM `tabSingles`
		WHERE `doctype` = 'ISM Settings' AND `field` IN %s
		""",
		(_DROPPED_ISM_SETTINGS_SINGLES,),
	)
	frappe.db.sql(
		"""
		DELETE FROM `__Auth`
		WHERE `doctype` = 'ISM Settings' AND `fieldname` IN %s
		""",
		(_DROPPED_ISM_SETTINGS_AUTH_FIELDS,),
	)
	frappe.db.sql(
		"""
		UPDATE `tabSingles`
		SET `value` = 'Disabled'
		WHERE `doctype` = 'ISM Settings'
		  AND `field` = 'sms_gateway_provider'
		  AND `value` = 'Custom HTTP Webhook'
		"""
	)


def _normalize_obsolete_select_values() -> None:
	if frappe.db.table_exists("Shop Board Event") and frappe.db.has_column("Shop Board Event", "payload_type"):
		frappe.db.sql(
			"""
			UPDATE `tabShop Board Event`
			SET `payload_type` = 'STATE_MUTATION'
			WHERE `payload_type` = 'ACTION_CARD'
			"""
		)
	if frappe.db.table_exists("SMS Audit Log") and frappe.db.has_column("SMS Audit Log", "provider"):
		frappe.db.sql(
			"""
			UPDATE `tabSMS Audit Log`
			SET `provider` = 'Disabled'
			WHERE `provider` = 'Custom HTTP Webhook'
			"""
		)


def _drop_repair_order_schedule_entry() -> None:
	frappe.delete_doc_if_exists("DocType", "Repair Order Schedule Entry", force=1)
	frappe.db.sql_ddl("DROP TABLE IF EXISTS `tabRepair Order Schedule Entry`")


def execute() -> None:
	_cleanup_custom_fields()
	_cleanup_ism_settings_singles()
	_normalize_obsolete_select_values()
	_drop_repair_order_schedule_entry()
	for doctype, columns in _DROPPED_DOCTYPE_COLUMNS.items():
		_drop_columns_if_present(doctype, columns)
	frappe.clear_cache()
