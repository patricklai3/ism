# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Idempotent Phase 3 Core Repair Order, Vehicle & Payment slimming migration.

1. Backfills `pin_status`, `phone_key_status`, and `vehicle_access_json` on
   `Repair Order` and `Schedule Entry` from legacy `pin_to_drive_*` and
   `tesla_phone_key_*` columns (strictly excluding encrypted secret columns,
   which remain in `__Auth`).
2. Backfills `Schedule Entry.provisional_vehicle_json` from legacy
   `provisional_vehicle_*` / `provisional_license_plate` / `provisional_vin_or_plate`
   columns.
3. Backfills `ISM Payment Transaction.gateway_metadata` from folded Square/webhook
   columns, and migrates active `Repair Order` `Requested` deposits into
   `ISM Payment Transaction(status="Requested")` rows.
4. Normalizes declined `Repair Order Service` rows so `deferred_status` defaults
   to `"Open"`, and copies `safety_hazard` from matching `tabVehicle Deferred Service`
   rows when present.
5. Deletes retired child DocTypes (`Repair Vehicle Customer`,
   `Vehicle Deferred Service`) and drops their tables idempotently.
6. Drops all 81 obsolete Phase 3 columns idempotently using static literal DDL.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import frappe
from frappe.utils import cint, flt

from ism.utils.provisional_vehicle import build_provisional_vehicle_json, parse_provisional_vehicle
from ism.utils.vehicle_access import merge_vehicle_access, parse_vehicle_access

_RETIRED_DOCTYPES: tuple[tuple[str, str], ...] = (
	("Repair Vehicle Customer", "DROP TABLE IF EXISTS `tabRepair Vehicle Customer`"),
	("Vehicle Deferred Service", "DROP TABLE IF EXISTS `tabVehicle Deferred Service`"),
)

_DROPPED_COLUMNS_DDL: tuple[tuple[str, str, str], ...] = (
	# Repair Order (34 columns)
	("Repair Order", "audit_hash", "ALTER TABLE `tabRepair Order` DROP COLUMN `audit_hash`"),
	("Repair Order", "authorized_at", "ALTER TABLE `tabRepair Order` DROP COLUMN `authorized_at`"),
	("Repair Order", "authorized_by", "ALTER TABLE `tabRepair Order` DROP COLUMN `authorized_by`"),
	("Repair Order", "check_in_date", "ALTER TABLE `tabRepair Order` DROP COLUMN `check_in_date`"),
	("Repair Order", "deposit_request_amount", "ALTER TABLE `tabRepair Order` DROP COLUMN `deposit_request_amount`"),
	("Repair Order", "deposit_request_note", "ALTER TABLE `tabRepair Order` DROP COLUMN `deposit_request_note`"),
	("Repair Order", "deposit_request_paid_at", "ALTER TABLE `tabRepair Order` DROP COLUMN `deposit_request_paid_at`"),
	(
		"Repair Order",
		"deposit_request_requested_at",
		"ALTER TABLE `tabRepair Order` DROP COLUMN `deposit_request_requested_at`",
	),
	(
		"Repair Order",
		"deposit_request_requested_by",
		"ALTER TABLE `tabRepair Order` DROP COLUMN `deposit_request_requested_by`",
	),
	("Repair Order", "deposit_request_status", "ALTER TABLE `tabRepair Order` DROP COLUMN `deposit_request_status`"),
	(
		"Repair Order",
		"deposit_request_transaction",
		"ALTER TABLE `tabRepair Order` DROP COLUMN `deposit_request_transaction`",
	),
	("Repair Order", "net_total", "ALTER TABLE `tabRepair Order` DROP COLUMN `net_total`"),
	("Repair Order", "pin_to_drive_encrypted", "ALTER TABLE `tabRepair Order` DROP COLUMN `pin_to_drive_encrypted`"),
	(
		"Repair Order",
		"pin_to_drive_last_viewed_at",
		"ALTER TABLE `tabRepair Order` DROP COLUMN `pin_to_drive_last_viewed_at`",
	),
	(
		"Repair Order",
		"pin_to_drive_last_viewed_by",
		"ALTER TABLE `tabRepair Order` DROP COLUMN `pin_to_drive_last_viewed_by`",
	),
	("Repair Order", "pin_to_drive_opted_out_at", "ALTER TABLE `tabRepair Order` DROP COLUMN `pin_to_drive_opted_out_at`"),
	("Repair Order", "pin_to_drive_purged_at", "ALTER TABLE `tabRepair Order` DROP COLUMN `pin_to_drive_purged_at`"),
	("Repair Order", "pin_to_drive_status", "ALTER TABLE `tabRepair Order` DROP COLUMN `pin_to_drive_status`"),
	("Repair Order", "pin_to_drive_submitted_at", "ALTER TABLE `tabRepair Order` DROP COLUMN `pin_to_drive_submitted_at`"),
	("Repair Order", "pin_to_drive_updated_at", "ALTER TABLE `tabRepair Order` DROP COLUMN `pin_to_drive_updated_at`"),
	("Repair Order", "pin_to_drive_view_count", "ALTER TABLE `tabRepair Order` DROP COLUMN `pin_to_drive_view_count`"),
	("Repair Order", "signature_image", "ALTER TABLE `tabRepair Order` DROP COLUMN `signature_image`"),
	(
		"Repair Order",
		"tesla_phone_key_encrypted",
		"ALTER TABLE `tabRepair Order` DROP COLUMN `tesla_phone_key_encrypted`",
	),
	(
		"Repair Order",
		"tesla_phone_key_last_viewed_at",
		"ALTER TABLE `tabRepair Order` DROP COLUMN `tesla_phone_key_last_viewed_at`",
	),
	(
		"Repair Order",
		"tesla_phone_key_last_viewed_by",
		"ALTER TABLE `tabRepair Order` DROP COLUMN `tesla_phone_key_last_viewed_by`",
	),
	(
		"Repair Order",
		"tesla_phone_key_purged_at",
		"ALTER TABLE `tabRepair Order` DROP COLUMN `tesla_phone_key_purged_at`",
	),
	(
		"Repair Order",
		"tesla_phone_key_released_at",
		"ALTER TABLE `tabRepair Order` DROP COLUMN `tesla_phone_key_released_at`",
	),
	(
		"Repair Order",
		"tesla_phone_key_released_by",
		"ALTER TABLE `tabRepair Order` DROP COLUMN `tesla_phone_key_released_by`",
	),
	("Repair Order", "tesla_phone_key_status", "ALTER TABLE `tabRepair Order` DROP COLUMN `tesla_phone_key_status`"),
	(
		"Repair Order",
		"tesla_phone_key_submitted_at",
		"ALTER TABLE `tabRepair Order` DROP COLUMN `tesla_phone_key_submitted_at`",
	),
	(
		"Repair Order",
		"tesla_phone_key_updated_at",
		"ALTER TABLE `tabRepair Order` DROP COLUMN `tesla_phone_key_updated_at`",
	),
	(
		"Repair Order",
		"tesla_phone_key_view_count",
		"ALTER TABLE `tabRepair Order` DROP COLUMN `tesla_phone_key_view_count`",
	),
	("Repair Order", "vehicle_released", "ALTER TABLE `tabRepair Order` DROP COLUMN `vehicle_released`"),
	("Repair Order", "verbal_notes", "ALTER TABLE `tabRepair Order` DROP COLUMN `verbal_notes`"),
	# Schedule Entry (26 columns)
	("Schedule Entry", "pin_to_drive_encrypted", "ALTER TABLE `tabSchedule Entry` DROP COLUMN `pin_to_drive_encrypted`"),
	(
		"Schedule Entry",
		"pin_to_drive_last_viewed_at",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `pin_to_drive_last_viewed_at`",
	),
	(
		"Schedule Entry",
		"pin_to_drive_last_viewed_by",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `pin_to_drive_last_viewed_by`",
	),
	(
		"Schedule Entry",
		"pin_to_drive_opted_out_at",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `pin_to_drive_opted_out_at`",
	),
	("Schedule Entry", "pin_to_drive_purged_at", "ALTER TABLE `tabSchedule Entry` DROP COLUMN `pin_to_drive_purged_at`"),
	("Schedule Entry", "pin_to_drive_status", "ALTER TABLE `tabSchedule Entry` DROP COLUMN `pin_to_drive_status`"),
	(
		"Schedule Entry",
		"pin_to_drive_submitted_at",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `pin_to_drive_submitted_at`",
	),
	("Schedule Entry", "pin_to_drive_updated_at", "ALTER TABLE `tabSchedule Entry` DROP COLUMN `pin_to_drive_updated_at`"),
	("Schedule Entry", "pin_to_drive_view_count", "ALTER TABLE `tabSchedule Entry` DROP COLUMN `pin_to_drive_view_count`"),
	(
		"Schedule Entry",
		"provisional_license_plate",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `provisional_license_plate`",
	),
	(
		"Schedule Entry",
		"provisional_vehicle_color",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `provisional_vehicle_color`",
	),
	(
		"Schedule Entry",
		"provisional_vehicle_generation",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `provisional_vehicle_generation`",
	),
	(
		"Schedule Entry",
		"provisional_vehicle_info",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `provisional_vehicle_info`",
	),
	(
		"Schedule Entry",
		"provisional_vehicle_model",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `provisional_vehicle_model`",
	),
	(
		"Schedule Entry",
		"provisional_vehicle_year",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `provisional_vehicle_year`",
	),
	(
		"Schedule Entry",
		"provisional_vin_or_plate",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `provisional_vin_or_plate`",
	),
	(
		"Schedule Entry",
		"tesla_phone_key_encrypted",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `tesla_phone_key_encrypted`",
	),
	(
		"Schedule Entry",
		"tesla_phone_key_last_viewed_at",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `tesla_phone_key_last_viewed_at`",
	),
	(
		"Schedule Entry",
		"tesla_phone_key_last_viewed_by",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `tesla_phone_key_last_viewed_by`",
	),
	(
		"Schedule Entry",
		"tesla_phone_key_purged_at",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `tesla_phone_key_purged_at`",
	),
	(
		"Schedule Entry",
		"tesla_phone_key_released_at",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `tesla_phone_key_released_at`",
	),
	(
		"Schedule Entry",
		"tesla_phone_key_released_by",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `tesla_phone_key_released_by`",
	),
	("Schedule Entry", "tesla_phone_key_status", "ALTER TABLE `tabSchedule Entry` DROP COLUMN `tesla_phone_key_status`"),
	(
		"Schedule Entry",
		"tesla_phone_key_submitted_at",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `tesla_phone_key_submitted_at`",
	),
	(
		"Schedule Entry",
		"tesla_phone_key_updated_at",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `tesla_phone_key_updated_at`",
	),
	(
		"Schedule Entry",
		"tesla_phone_key_view_count",
		"ALTER TABLE `tabSchedule Entry` DROP COLUMN `tesla_phone_key_view_count`",
	),
	# Repair Vehicle (9 columns)
	("Repair Vehicle", "assembly_plant", "ALTER TABLE `tabRepair Vehicle` DROP COLUMN `assembly_plant`"),
	("Repair Vehicle", "autopilot_hardware", "ALTER TABLE `tabRepair Vehicle` DROP COLUMN `autopilot_hardware`"),
	("Repair Vehicle", "battery_type", "ALTER TABLE `tabRepair Vehicle` DROP COLUMN `battery_type`"),
	("Repair Vehicle", "body_type", "ALTER TABLE `tabRepair Vehicle` DROP COLUMN `body_type`"),
	("Repair Vehicle", "drivetrain", "ALTER TABLE `tabRepair Vehicle` DROP COLUMN `drivetrain`"),
	("Repair Vehicle", "is_valid_vin", "ALTER TABLE `tabRepair Vehicle` DROP COLUMN `is_valid_vin`"),
	("Repair Vehicle", "production_sequence", "ALTER TABLE `tabRepair Vehicle` DROP COLUMN `production_sequence`"),
	("Repair Vehicle", "recommended_manual_url", "ALTER TABLE `tabRepair Vehicle` DROP COLUMN `recommended_manual_url`"),
	("Repair Vehicle", "trim", "ALTER TABLE `tabRepair Vehicle` DROP COLUMN `trim`"),
	# ISM Payment Transaction (10 columns)
	(
		"ISM Payment Transaction",
		"last_webhook_event_id",
		"ALTER TABLE `tabISM Payment Transaction` DROP COLUMN `last_webhook_event_id`",
	),
	(
		"ISM Payment Transaction",
		"last_webhook_event_type",
		"ALTER TABLE `tabISM Payment Transaction` DROP COLUMN `last_webhook_event_type`",
	),
	(
		"ISM Payment Transaction",
		"paid_to_account",
		"ALTER TABLE `tabISM Payment Transaction` DROP COLUMN `paid_to_account`",
	),
	(
		"ISM Payment Transaction",
		"processed_webhook_event_ids",
		"ALTER TABLE `tabISM Payment Transaction` DROP COLUMN `processed_webhook_event_ids`",
	),
	(
		"ISM Payment Transaction",
		"refund_ids_json",
		"ALTER TABLE `tabISM Payment Transaction` DROP COLUMN `refund_ids_json`",
	),
	(
		"ISM Payment Transaction",
		"square_location_id",
		"ALTER TABLE `tabISM Payment Transaction` DROP COLUMN `square_location_id`",
	),
	(
		"ISM Payment Transaction",
		"square_order_id",
		"ALTER TABLE `tabISM Payment Transaction` DROP COLUMN `square_order_id`",
	),
	(
		"ISM Payment Transaction",
		"square_receipt_number",
		"ALTER TABLE `tabISM Payment Transaction` DROP COLUMN `square_receipt_number`",
	),
	("ISM Payment Transaction", "square_status", "ALTER TABLE `tabISM Payment Transaction` DROP COLUMN `square_status`"),
	(
		"ISM Payment Transaction",
		"webhook_audit_trace",
		"ALTER TABLE `tabISM Payment Transaction` DROP COLUMN `webhook_audit_trace`",
	),
	# Vehicle Check-in Item (2 columns)
	("Vehicle Check-in Item", "condition", "ALTER TABLE `tabVehicle Check-in Item` DROP COLUMN `condition`"),
	("Vehicle Check-in Item", "image", "ALTER TABLE `tabVehicle Check-in Item` DROP COLUMN `image`"),
)


def _str_or_none(value: Any) -> str | None:
	if value is None:
		return None
	text = str(value).strip()
	return text or None


def _parse_json_value(raw: Any, default: Any) -> Any:
	if raw is None or raw == "":
		return default
	if isinstance(raw, (dict, list)):
		return raw
	if isinstance(raw, str):
		try:
			return json.loads(raw)
		except (TypeError, ValueError):
			return default
	return default


def _migrate_vehicle_access(doctype: str) -> None:
	if not frappe.db.table_exists(doctype):
		return
	if not (
		frappe.db.has_column(doctype, "pin_status")
		and frappe.db.has_column(doctype, "phone_key_status")
		and frappe.db.has_column(doctype, "vehicle_access_json")
	):
		return

	legacy_cols = [
		"pin_to_drive_status",
		"pin_to_drive_submitted_at",
		"pin_to_drive_updated_at",
		"pin_to_drive_opted_out_at",
		"pin_to_drive_purged_at",
		"pin_to_drive_last_viewed_by",
		"pin_to_drive_last_viewed_at",
		"pin_to_drive_view_count",
		"tesla_phone_key_status",
		"tesla_phone_key_submitted_at",
		"tesla_phone_key_updated_at",
		"tesla_phone_key_purged_at",
		"tesla_phone_key_released_at",
		"tesla_phone_key_released_by",
		"tesla_phone_key_last_viewed_by",
		"tesla_phone_key_last_viewed_at",
		"tesla_phone_key_view_count",
	]
	present_legacy = [c for c in legacy_cols if frappe.db.has_column(doctype, c)]
	if not present_legacy:
		return

	tbl = frappe.qb.DocType(doctype)
	select_cols = [tbl.name, tbl.pin_status, tbl.phone_key_status, tbl.vehicle_access_json] + [
		getattr(tbl, c) for c in present_legacy
	]
	rows = frappe.qb.from_(tbl).select(*select_cols).run(as_dict=True)
	for row in rows:
		updates: dict[str, Any] = {}
		legacy_pin_status = _str_or_none(row.get("pin_to_drive_status"))
		if legacy_pin_status and _str_or_none(row.get("pin_status")) in (None, "Not Prompted"):
			updates["pin_status"] = legacy_pin_status

		legacy_pk_status = _str_or_none(row.get("tesla_phone_key_status"))
		if legacy_pk_status and _str_or_none(row.get("phone_key_status")) in (None, "Not Provided"):
			updates["phone_key_status"] = legacy_pk_status

		pin_meta: dict[str, Any] = {}
		for src, dst in (
			("pin_to_drive_submitted_at", "submitted_at"),
			("pin_to_drive_updated_at", "updated_at"),
			("pin_to_drive_opted_out_at", "opted_out_at"),
			("pin_to_drive_purged_at", "purged_at"),
			("pin_to_drive_last_viewed_by", "last_viewed_by"),
			("pin_to_drive_last_viewed_at", "last_viewed_at"),
		):
			val = _str_or_none(row.get(src))
			if val:
				pin_meta[dst] = val
		if cint(row.get("pin_to_drive_view_count")):
			pin_meta["view_count"] = cint(row.get("pin_to_drive_view_count"))

		pk_meta: dict[str, Any] = {}
		for src, dst in (
			("tesla_phone_key_submitted_at", "submitted_at"),
			("tesla_phone_key_updated_at", "updated_at"),
			("tesla_phone_key_purged_at", "purged_at"),
			("tesla_phone_key_released_at", "released_at"),
			("tesla_phone_key_released_by", "released_by"),
			("tesla_phone_key_last_viewed_by", "last_viewed_by"),
			("tesla_phone_key_last_viewed_at", "last_viewed_at"),
		):
			val = _str_or_none(row.get(src))
			if val:
				pk_meta[dst] = val
		if cint(row.get("tesla_phone_key_view_count")):
			pk_meta["view_count"] = cint(row.get("tesla_phone_key_view_count"))

		if pin_meta or pk_meta:
			existing = parse_vehicle_access(row.get("vehicle_access_json"))
			merged_json = merge_vehicle_access(existing, pin_updates=pin_meta or None, phone_key_updates=pk_meta or None)
			if merged_json != (row.get("vehicle_access_json") or ""):
				updates["vehicle_access_json"] = merged_json

		if updates:
			frappe.db.set_value(doctype, row["name"], updates, update_modified=False)


def _migrate_schedule_entry_provisional_vehicle() -> None:
	doctype = "Schedule Entry"
	if not (frappe.db.table_exists(doctype) and frappe.db.has_column(doctype, "provisional_vehicle_json")):
		return

	legacy_cols = [
		"provisional_vehicle_info",
		"provisional_vehicle_model",
		"provisional_vehicle_year",
		"provisional_vehicle_color",
		"provisional_license_plate",
		"provisional_vehicle_generation",
		"provisional_vin_or_plate",
	]
	present_legacy = [c for c in legacy_cols if frappe.db.has_column(doctype, c)]
	if not present_legacy:
		return

	tbl = frappe.qb.DocType(doctype)
	select_cols = [tbl.name, tbl.provisional_vehicle_json] + [getattr(tbl, c) for c in present_legacy]
	rows = frappe.qb.from_(tbl).select(*select_cols).run(as_dict=True)
	for row in rows:
		existing = parse_provisional_vehicle(row.get("provisional_vehicle_json"))
		if any(existing.values()):
			continue
		payload = build_provisional_vehicle_json(
			info=row.get("provisional_vehicle_info") or "",
			model=row.get("provisional_vehicle_model") or "",
			year=cint(row.get("provisional_vehicle_year") or 0),
			color=row.get("provisional_vehicle_color") or "",
			license_plate=row.get("provisional_license_plate") or "",
			generation=row.get("provisional_vehicle_generation") or "",
			vin_or_plate=row.get("provisional_vin_or_plate") or "",
		)
		if payload:
			frappe.db.set_value(doctype, row["name"], "provisional_vehicle_json", payload, update_modified=False)


def _migrate_payment_transaction_metadata() -> None:
	doctype = "ISM Payment Transaction"
	if not (frappe.db.table_exists(doctype) and frappe.db.has_column(doctype, "gateway_metadata")):
		return

	legacy_cols = [
		"square_order_id",
		"square_location_id",
		"square_receipt_number",
		"square_status",
		"paid_to_account",
		"last_webhook_event_id",
		"last_webhook_event_type",
		"processed_webhook_event_ids",
		"refund_ids_json",
		"webhook_audit_trace",
	]
	present_legacy = [c for c in legacy_cols if frappe.db.has_column(doctype, c)]
	if not present_legacy:
		return

	tbl = frappe.qb.DocType(doctype)
	select_cols = [tbl.name, tbl.gateway_metadata] + [getattr(tbl, c) for c in present_legacy]
	rows = frappe.qb.from_(tbl).select(*select_cols).run(as_dict=True)
	for row in rows:
		meta = _parse_json_value(row.get("gateway_metadata"), {})
		if not isinstance(meta, dict):
			meta = {}
		changed = False

		for scalar_col in (
			"square_order_id",
			"square_location_id",
			"square_receipt_number",
			"square_status",
			"paid_to_account",
			"last_webhook_event_id",
			"last_webhook_event_type",
		):
			val = _str_or_none(row.get(scalar_col))
			if val and not meta.get(scalar_col):
				meta[scalar_col] = val
				changed = True

		for src_col, dst_key in (
			("processed_webhook_event_ids", "processed_webhook_event_ids"),
			("refund_ids_json", "refund_ids"),
			("webhook_audit_trace", "webhook_audit_trace"),
		):
			parsed_list = _parse_json_value(row.get(src_col), [])
			if isinstance(parsed_list, list) and parsed_list and not meta.get(dst_key):
				meta[dst_key] = parsed_list
				changed = True

		if changed:
			frappe.db.set_value(
				doctype,
				row["name"],
				"gateway_metadata",
				json.dumps(meta, default=str),
				update_modified=False,
			)


def _migrate_requested_deposits() -> None:
	if not (
		frappe.db.table_exists("Repair Order")
		and frappe.db.table_exists("ISM Payment Transaction")
		and frappe.db.has_column("Repair Order", "deposit_request_status")
	):
		return

	ro_tbl = frappe.qb.DocType("Repair Order")
	select_cols = [ro_tbl.name, ro_tbl.customer, ro_tbl.company, ro_tbl.deposit_request_status]
	for opt_col in (
		"deposit_request_amount",
		"deposit_request_note",
		"deposit_request_requested_by",
		"deposit_request_requested_at",
	):
		if frappe.db.has_column("Repair Order", opt_col):
			select_cols.append(getattr(ro_tbl, opt_col))

	rows = (
		frappe.qb.from_(ro_tbl)
		.select(*select_cols)
		.where(ro_tbl.deposit_request_status == "Requested")
		.run(as_dict=True)
	)
	for row in rows:
		amount = round(flt(row.get("deposit_request_amount")), 2)
		if amount <= 0:
			continue
		already = frappe.db.exists(
			"ISM Payment Transaction",
			{
				"repair_order": row["name"],
				"payment_intent": "Manual Deposit",
				"status": "Requested",
			},
		)
		if already:
			continue
		meta: dict[str, Any] = {
			"is_deposit_request_placeholder": True,
			"deposit_request": {
				"status": "Requested",
				"note": (row.get("deposit_request_note") or "").strip() or None,
				"requested_by": (row.get("deposit_request_requested_by") or "").strip() or None,
				"requested_at": str(row.get("deposit_request_requested_at") or "") or None,
			},
		}
		frappe.get_doc(
			{
				"doctype": "ISM Payment Transaction",
				"repair_order": row["name"],
				"customer": row.get("customer"),
				"company": row.get("company") or frappe.defaults.get_global_default("company"),
				"payment_intent": "Manual Deposit",
				"status": "Requested",
				"erpnext_sync_status": "Not Posted",
				"currency": "CAD",
				"amount": amount,
				"amount_cents": round(amount * 100),
				"idempotency_key": f"dep-req-mig-{row['name']}-{uuid.uuid4().hex[:8]}",
				"gateway_metadata": json.dumps(meta, default=str),
			}
		).insert(ignore_permissions=True)


def _migrate_deferred_services() -> None:
	if not frappe.db.table_exists("Repair Order Service"):
		return

	if frappe.db.has_column("Repair Order Service", "deferred_status"):
		ros = frappe.qb.DocType("Repair Order Service")
		(
			frappe.qb.update(ros)
			.set(ros.deferred_status, "Open")
			.where(ros.status == "Declined")
			.where((ros.deferred_status.isnull()) | (ros.deferred_status == ""))
			.run()
		)

	if not (
		frappe.db.table_exists("Vehicle Deferred Service")
		and frappe.db.has_column("Repair Order Service", "safety_hazard")
	):
		return

	vds_rows = frappe.db.sql(
		"""
		SELECT `repair_order`, `job_title`, `safety_hazard`, `status`
		FROM `tabVehicle Deferred Service`
		WHERE IFNULL(`repair_order`, '') != '' AND IFNULL(`job_title`, '') != ''
		""",
		as_dict=True,
	)
	status_map = {
		"Open Recommendation": "Open",
		"Scheduled": "Scheduled",
		"Completed": "Completed",
		"Dismissed": "Dismissed",
	}
	for vds in vds_rows:
		ros_name = frappe.db.get_value(
			"Repair Order Service",
			{
				"parent": vds["repair_order"],
				"parenttype": "Repair Order",
				"service_title": vds["job_title"],
				"status": "Declined",
			},
			"name",
		)
		if not ros_name:
			continue
		updates: dict[str, Any] = {}
		if cint(vds.get("safety_hazard")):
			updates["safety_hazard"] = 1
		mapped_status = status_map.get((vds.get("status") or "").strip())
		if mapped_status and frappe.db.has_column("Repair Order Service", "deferred_status"):
			updates["deferred_status"] = mapped_status
		if updates:
			frappe.db.set_value("Repair Order Service", ros_name, updates, update_modified=False)


def _drop_retired_doctypes_and_columns() -> None:
	for doctype, drop_ddl in _RETIRED_DOCTYPES:
		if frappe.db.exists("DocType", doctype):
			frappe.delete_doc_if_exists("DocType", doctype, force=1)
		if frappe.db.table_exists(doctype):
			frappe.db.sql_ddl(drop_ddl)

	for doctype, col, alter_ddl in _DROPPED_COLUMNS_DDL:
		if frappe.db.table_exists(doctype) and frappe.db.has_column(doctype, col):
			frappe.db.sql_ddl(alter_ddl)


def execute() -> None:
	"""Execute idempotent Phase 3 Repair Order, Vehicle & Payment slimming migration."""
	_migrate_vehicle_access("Repair Order")
	_migrate_vehicle_access("Schedule Entry")
	_migrate_schedule_entry_provisional_vehicle()
	_migrate_payment_transaction_metadata()
	_migrate_requested_deposits()
	_migrate_deferred_services()
	_drop_retired_doctypes_and_columns()
	frappe.clear_cache()
