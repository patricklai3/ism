# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

import re
from typing import Any

import frappe
from frappe import _

from ism.scheduling.allocation_helpers import _release_savepoint_safe, _rollback_savepoint_safe


def _resolve_provisional_customer_for_entry(provisional_name: str | None) -> str | None:
	"""Resolve provisional customer name against existing Customer records (exact or case-insensitive)."""
	cleaned = (provisional_name or "").strip()
	if not cleaned:
		return None
	frappe.has_permission("Customer", "read", throw=True)
	exact = (
		frappe.db.get_value("Customer", cleaned, "name")
		or frappe.db.get_value("Customer", {"customer_name": cleaned}, "name")
	)
	if exact:
		frappe.has_permission("Customer", "read", doc=exact, throw=True)
		return exact

	lowered = cleaned.lower()
	candidates = frappe.get_list("Customer", fields=["name", "customer_name"], limit=0)
	matches = [
		row["name"]
		for row in candidates
		if (row.get("name") or "").strip().lower() == lowered
		or (row.get("customer_name") or "").strip().lower() == lowered
	]
	if len(matches) == 1:
		frappe.has_permission("Customer", "read", doc=matches[0], throw=True)
		return matches[0]
	if len(matches) > 1:
		frappe.throw(
			_("Multiple Customers match '{0}': {1}.").format(cleaned, ", ".join(matches[:5])),
			frappe.ValidationError,
		)
	return None


def _resolve_provisional_vehicle_for_entry(
	customer: str,
	provisional_info: str | None,
	*,
	provisional_plate: str | None = None,
	provisional_color: str | None = None,
) -> str | None:
	"""Resolve provisional vehicle info against Repair Vehicles owned by or linked to customer."""
	from ism.ism.doctype.repair_vehicle.vehicle_queries import build_vehicle_search_results
	from ism.utils.vehicle_display import normalize_license_plate, normalize_vehicle_color

	vehicles = build_vehicle_search_results(customer=customer, limit=50)
	if not vehicles:
		return None

	norm_plate = normalize_license_plate(provisional_plate)
	norm_color = normalize_vehicle_color(provisional_color)
	if norm_plate:
		plate_matches = [
			v["name"]
			for v in vehicles
			if normalize_license_plate(v.get("license_plate")) == norm_plate
		]
		if len(plate_matches) == 1:
			frappe.has_permission("Repair Vehicle", "read", doc=plate_matches[0], throw=True)
			return plate_matches[0]

	cleaned = (provisional_info or "").strip()
	if not cleaned and not norm_color:
		return vehicles[0]["name"] if len(vehicles) == 1 else None

	lowered = cleaned.lower()
	for v in vehicles:
		for key in ("name", "vin", "license_plate"):
			val = str(v.get(key) or "").strip().lower()
			if val and val == lowered:
				frappe.has_permission("Repair Vehicle", "read", doc=v["name"], throw=True)
				return v["name"]

	search_blob = " ".join(part for part in (lowered, (norm_color or "").lower(), (norm_plate or "").lower()) if part)
	info_tokens = [tok for tok in re.split(r"[^a-z0-9]+", search_blob) if tok]
	scored: list[tuple[int, str]] = []
	for v in vehicles:
		haystack_parts = [
			str(v.get("model_year") or ""),
			str(v.get("manufacturer") or ""),
			str(v.get("model") or ""),
			str(v.get("trim") or ""),
			str(v.get("color") or ""),
			str(v.get("vin") or ""),
			str(v.get("license_plate") or ""),
			str(v.get("name") or ""),
		]
		haystack_tokens = set(re.split(r"[^a-z0-9]+", " ".join(haystack_parts).lower()))
		score = sum(1 for tok in info_tokens if tok in haystack_tokens)
		model_val = str(v.get("model") or "").strip().lower()
		if model_val and model_val in lowered:
			score += 2
		color_val = str(v.get("color") or "").strip().lower()
		if norm_color and color_val and color_val == norm_color.lower():
			score += 2
		if score > 0:
			scored.append((score, v["name"]))

	if scored:
		max_score = max(s for s, _ in scored)
		top_matches = [name for s, name in scored if s == max_score]
		if len(top_matches) == 1:
			frappe.has_permission("Repair Vehicle", "read", doc=top_matches[0], throw=True)
			return top_matches[0]
		frappe.throw(
			_("Ambiguous Repair Vehicle for Customer '{0}' matching '{1}': {2}.").format(
				customer, cleaned or norm_plate or norm_color, ", ".join(top_matches[:5])
			),
			frappe.ValidationError,
		)

	if len(vehicles) == 1:
		frappe.has_permission("Repair Vehicle", "read", doc=vehicles[0]["name"], throw=True)
		return vehicles[0]["name"]
	return None


def _create_repair_order_from_schedule_entry(
	schedule_entry: str,
	odometer_in: int | None = None,
	vehicle_color: str | None = None,
	license_plate: str | None = None,
) -> dict[str, Any]:
	"""Create a new Repair Order from a pre-intake Schedule Entry.

	Carries forward Schedule Entry notes into Repair Order customer_concern,
	enforces vehicle color and license plate on check-in, and links the records together.
	"""
	from ism.utils.vehicle_display import (
		normalize_license_plate,
		normalize_vehicle_color,
		validate_repair_vehicle_ready_for_check_in,
	)

	frappe.has_permission("Schedule Entry", "write", throw=True)
	frappe.has_permission("Repair Order", "create", throw=True)
	if vehicle_color is not None and not isinstance(vehicle_color, str):
		frappe.throw(_("Vehicle color must be a string."), frappe.ValidationError)
	if license_plate is not None and not isinstance(license_plate, str):
		frappe.throw(_("License plate must be a string."), frappe.ValidationError)
	if not schedule_entry or not isinstance(schedule_entry, str):
		frappe.throw(_("Schedule Entry {0} does not exist.").format(schedule_entry), frappe.DoesNotExistError)

	locked_rows = frappe.db.sql(
		"""
		SELECT `name`, `repair_order`
		FROM `tabSchedule Entry`
		WHERE `name` = %s
		FOR UPDATE
		""",
		(schedule_entry,),
		as_dict=True,
	)
	if not locked_rows:
		frappe.throw(_("Schedule Entry {0} does not exist.").format(schedule_entry), frappe.DoesNotExistError)

	se = frappe.get_doc("Schedule Entry", schedule_entry)
	se.check_permission("write")
	existing_ro = locked_rows[0].get("repair_order") or se.repair_order
	if existing_ro:
		frappe.throw(
			_("Schedule Entry {0} is already linked to Repair Order {1}.").format(
				schedule_entry, existing_ro
			)
		)

	if odometer_in is None or (isinstance(odometer_in, str) and not odometer_in.strip()):
		frappe.throw(_("Odometer In (odometer_in) is required to create a Repair Order."), frappe.MandatoryError)
	if isinstance(odometer_in, bool):
		frappe.throw(_("Odometer In must be a valid non-negative integer."), frappe.ValidationError)
	try:
		parsed_odo = int(odometer_in) if not isinstance(odometer_in, float) else (int(odometer_in) if odometer_in.is_integer() else (_ for _ in ()).throw(ValueError()))
	except (TypeError, ValueError):
		frappe.throw(_("Odometer In must be a valid non-negative integer."), frappe.ValidationError)
	if parsed_odo < 0:
		frappe.throw(_("Odometer In cannot be negative."), frappe.ValidationError)

	company = (
		frappe.defaults.get_user_default("Company")
		or frappe.db.get_single_value("Global Defaults", "default_company")
	)
	if not company:
		companies = frappe.get_list("Company", pluck="name", limit=1)
		company = companies[0] if companies else None

	ro_data = {
		"doctype": "Repair Order",
		"status": "Checked In",
		"posting_date": frappe.utils.today(),
		"customer_concern": se.notes or "",
		"company": company,
		"odometer_in": parsed_odo,
	}
	resolved_updates: dict[str, Any] = {}
	if not se.customer and getattr(se, "provisional_customer_name", None):
		resolved_customer = _resolve_provisional_customer_for_entry(se.provisional_customer_name)
		if resolved_customer:
			se.customer = resolved_customer
			resolved_updates["customer"] = resolved_customer
	if not se.customer:
		if getattr(se, "provisional_customer_name", None):
			frappe.throw(
				_(
					"Schedule Entry must have a Customer to create a Repair Order. "
					"No existing Customer matched provisional name '{0}'."
				).format(se.provisional_customer_name),
				frappe.ValidationError,
			)
		frappe.throw(_("Schedule Entry must have a Customer to create a Repair Order."), frappe.ValidationError)

	if not se.repair_vehicle:
		resolved_vehicle = _resolve_provisional_vehicle_for_entry(
			se.customer,
			getattr(se, "provisional_vehicle_info", None),
			provisional_plate=getattr(se, "provisional_license_plate", None),
			provisional_color=getattr(se, "provisional_vehicle_color", None),
		)
		if resolved_vehicle:
			se.repair_vehicle = resolved_vehicle
			resolved_updates["repair_vehicle"] = resolved_vehicle
	if not se.repair_vehicle:
		if getattr(se, "provisional_vehicle_info", None):
			frappe.throw(
				_(
					"Schedule Entry must have a Vehicle to create a Repair Order. "
					"No Repair Vehicle for Customer '{0}' matched '{1}'."
				).format(se.customer, se.provisional_vehicle_info),
				frappe.ValidationError,
			)
		frappe.throw(_("Schedule Entry must have a Vehicle to create a Repair Order."), frappe.ValidationError)

	sp = f"ism_create_ro_se_{frappe.generate_hash(length=8)}"
	frappe.db.savepoint(sp)
	try:
		if resolved_updates:
			se.db_set(resolved_updates)

		# Fill missing or updated vehicle color & license plate on Repair Vehicle before check-in validation
		clean_color = normalize_vehicle_color(vehicle_color)
		clean_plate = normalize_license_plate(license_plate)
		veh_row = frappe.db.get_value(
			"Repair Vehicle",
			se.repair_vehicle,
			["color", "license_plate"],
			as_dict=True,
		) or {}
		existing_color = normalize_vehicle_color(veh_row.get("color"))
		existing_plate = normalize_license_plate(veh_row.get("license_plate"))
		fallback_color = normalize_vehicle_color(getattr(se, "provisional_vehicle_color", None))
		fallback_plate = normalize_license_plate(getattr(se, "provisional_license_plate", None))

		target_color = clean_color or (fallback_color if not existing_color else None)
		target_plate = clean_plate or (fallback_plate if not existing_plate else None)
		needs_color_update = bool(target_color and target_color != existing_color)
		needs_plate_update = bool(target_plate and target_plate != existing_plate)
		if needs_color_update or needs_plate_update:
			veh_doc = frappe.get_doc("Repair Vehicle", se.repair_vehicle)
			veh_doc.check_permission("write")
			if needs_color_update:
				veh_doc.color = target_color
			if needs_plate_update:
				veh_doc.license_plate = target_plate
			veh_doc.save()

		vehicle_info = validate_repair_vehicle_ready_for_check_in(se.repair_vehicle)

		ro_data["customer"] = se.customer
		ro_data["vehicle"] = se.repair_vehicle

		if hasattr(frappe.get_meta("Repair Order"), "has_field") and frappe.get_meta("Repair Order").has_field("origin_schedule_entry"):
			ro_data["origin_schedule_entry"] = se.name

		ro = frappe.get_doc(ro_data)
		ro.insert()

		se.db_set("repair_order", ro.name)
		try:
			from ism.scheduling.assignment import on_repair_order_lock_assignments

			on_repair_order_lock_assignments(ro)
		except ImportError:
			pass
		try:
			from ism.portal.pin_vault import transfer_schedule_entry_pin_to_ro

			transfer_schedule_entry_pin_to_ro(se.name, ro.name)
		except ImportError:
			pass
		try:
			from ism.portal.phone_key_vault import transfer_schedule_entry_phone_key_to_ro

			transfer_schedule_entry_phone_key_to_ro(se.name, ro.name)
		except ImportError:
			pass
		if hasattr(ro, "sync_schedule_entries"):
			ro.sync_schedule_entries()
	except Exception:
		_rollback_savepoint_safe(sp)
		raise
	else:
		_release_savepoint_safe(sp)

	return {
		"repair_order": ro.name,
		"schedule_entry": se.name,
		"odometer_in": ro.odometer_in,
		"customer_concern": ro.customer_concern,
		"vehicle_display": vehicle_info.get("display") or "",
		"vehicle_info": vehicle_info,
	}
