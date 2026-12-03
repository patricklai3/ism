# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from typing import Any

import frappe
from frappe.database.query import Engine
from frappe.utils import cint, flt

from ism.api._validation import escape_like
from ism.ism.doctype.repair_vehicle.vin_decoder import decode_tesla_vin, normalize_vin_string
from ism.scheduling.skills import parse_capabilities
from ism.utils.tesla_manual import get_tesla_manual_details_for_vehicle, get_tesla_manual_url_for_vehicle
from ism.utils.vehicle_display import build_vehicle_display_dict


def _ensure_optional_str(value: Any, label: str) -> str | None:
	"""Validate optional string parameter to reject non-scalar type confusion."""
	if value is None:
		return None
	if not isinstance(value, str):
		frappe.throw(frappe._("{0} must be a string.").format(label), frappe.ValidationError)
	return value.strip() or None


def _compute_vin_decoded_fields(vin: str | None, manufactured_month: str | None = None) -> dict[str, Any]:
	"""Compute deterministically VIN-decoded vehicle attributes on read."""
	clean_vin = (vin or "").strip()
	if len(clean_vin) != 17:
		return {
			"is_valid_vin": 0,
			"body_type": "",
			"trim": "",
			"drivetrain": "",
			"battery_type": "",
			"assembly_plant": "",
			"production_sequence": "",
			"autopilot_hardware": "",
			"recommended_manual_url": "",
		}
	decoded = decode_tesla_vin(clean_vin, manufactured_month=manufactured_month)
	return {
		"is_valid_vin": cint(decoded.get("is_valid_vin")),
		"body_type": decoded.get("body_type") or "",
		"trim": decoded.get("trim") or "",
		"drivetrain": decoded.get("drivetrain") or "",
		"battery_type": decoded.get("battery_type") or "",
		"assembly_plant": decoded.get("assembly_plant") or "",
		"production_sequence": decoded.get("production_sequence") or "",
		"autopilot_hardware": decoded.get("autopilot_hardware") or "",
		"recommended_manual_url": decoded.get("recommended_manual_url") or "",
	}


def resolve_vehicle_identifier(vehicle_identifier: str) -> str:
	"""Resolve a Repair Vehicle document name from exact name, normalized VIN, or license plate."""
	if not isinstance(vehicle_identifier, str):
		frappe.throw(
			frappe._("Vehicle identifier (name, VIN, or license plate) must be a string."),
			frappe.ValidationError,
		)
	frappe.has_permission("Repair Vehicle", "read", throw=True)
	ident = vehicle_identifier.strip()
	if not ident:
		frappe.throw(frappe._("Vehicle identifier (name, VIN, or license plate) is required."))

	matched_name = None
	if frappe.db.exists("Repair Vehicle", ident):
		matched_name = ident
	else:
		norm_vin = normalize_vin_string(ident)
		if norm_vin:
			matched_name = frappe.db.get_value("Repair Vehicle", {"vin": norm_vin}, "name")

	if not matched_name:
		by_plate = frappe.db.sql(
			"""
			SELECT name FROM `tabRepair Vehicle`
			WHERE LOWER(REPLACE(IFNULL(license_plate, ''), ' ', '')) = LOWER(REPLACE(%s, ' ', ''))
			LIMIT 1
			""",
			(ident,),
			as_dict=True,
		)
		if by_plate:
			matched_name = by_plate[0].name

	if matched_name:
		frappe.get_cached_doc("Repair Vehicle", matched_name).check_permission("read")
		return matched_name

	frappe.throw(
		frappe._("Repair Vehicle '{0}' not found by name, VIN, or license plate.").format(ident),
		frappe.DoesNotExistError,
	)


def build_vehicle_search_results(
	query: str | None = None,
	customer: str | None = None,
	model: str | None = None,
	generation: str | None = None,
	limit: int = 20,
) -> list[dict[str, Any]]:
	"""Search vehicles across VIN, license plate, model, generation, and primary customer."""
	frappe.has_permission("Repair Vehicle", "read", throw=True)
	query_str = _ensure_optional_str(query, "Search query")
	customer_str = _ensure_optional_str(customer, "Customer")
	model_str = _ensure_optional_str(model, "Model")
	generation_str = _ensure_optional_str(generation, "Generation")

	safe_limit = max(1, min(cint(limit) or 20, 100))
	v = frappe.qb.DocType("Repair Vehicle")
	c = frappe.qb.DocType("Customer")
	qb_query = (
		frappe.qb.from_(v)
		.left_join(c)
		.on(c.name == v.customer)
		.select(
			v.name,
			v.vin,
			v.license_plate,
			v.color,
			v.display_title,
			v.customer,
			c.customer_name,
			v.manufacturer,
			v.model,
			v.model_year,
			v.drive_unit,
			v.manufactured_month,
			v.vehicle_generation,
			v.last_odometer,
			v.last_service_date,
		)
	)

	engine = Engine()
	engine.get_query("Repair Vehicle", db_query_compat=True)
	perm_cond = engine.get_permission_conditions("Repair Vehicle", v)
	if perm_cond is not None:
		qb_query = qb_query.where(perm_cond)

	if customer_str:
		qb_query = qb_query.where(v.customer == customer_str)

	if model_str:
		qb_query = qb_query.where(v.model.like(f"%{escape_like(model_str)}%"))

	if generation_str:
		qb_query = qb_query.where(v.vehicle_generation.like(f"%{escape_like(generation_str)}%"))

	if query_str:
		like_q = f"%{escape_like(query_str)}%"
		norm_q = normalize_vin_string(query_str) or query_str
		like_norm = f"%{escape_like(norm_q)}%"
		qb_query = qb_query.where(
			(v.name.like(like_q))
			| (v.vin.like(like_q))
			| (v.vin.like(like_norm))
			| (v.license_plate.like(like_q))
			| (v.color.like(like_q))
			| (v.display_title.like(like_q))
			| (v.model.like(like_q))
			| (v.vehicle_generation.like(like_q))
			| (v.customer.like(like_q))
			| (c.customer_name.like(like_q))
		)

	rows = qb_query.orderby(v.modified, order=frappe.qb.desc).limit(safe_limit).run(as_dict=True)

	results = []
	for row in rows:
		item = dict(row)
		decoded_fields = _compute_vin_decoded_fields(item.get("vin"), item.get("manufactured_month"))
		item.update(decoded_fields)
		vinfo = build_vehicle_display_dict(item)
		item["display_title"] = item.get("display_title") or vinfo["display"]
		item["vehicle_display"] = vinfo["display"]
		item["compact_display"] = vinfo["compact_display"]
		details = get_tesla_manual_details_for_vehicle(item)
		item["vehicle_generation"] = item.get("vehicle_generation") or details.get("vehicle_generation") or ""
		item["recommended_manual_url"] = (
			item.get("recommended_manual_url")
			or details.get("recommended_manual_url")
			or get_tesla_manual_url_for_vehicle(item)
		)
		results.append(item)
	return results


def build_vehicle_intelligence(vehicle_identifier: str, history_limit: int = 20) -> dict[str, Any]:
	"""Return comprehensive vehicle profile, VIN decode, owner info, RO history, and deferred items."""
	vehicle_name = resolve_vehicle_identifier(vehicle_identifier)
	vdoc = frappe.get_doc("Repair Vehicle", vehicle_name)
	vdoc.check_permission("read")
	safe_limit = max(1, min(cint(history_limit) or 20, 100))

	owners = _collect_vehicle_owners(vdoc)
	service_history = _collect_vehicle_service_history(vdoc.name, safe_limit)
	deferred_summary = _summarize_deferred_services(vdoc)
	decoded = decode_tesla_vin(vdoc.vin, manufactured_month=vdoc.manufactured_month)
	computed_vin = _compute_vin_decoded_fields(vdoc.vin, vdoc.manufactured_month)
	generation_info = get_tesla_manual_details_for_vehicle(vdoc)
	manual_url = (
		computed_vin.get("recommended_manual_url")
		or generation_info.get("recommended_manual_url")
		or get_tesla_manual_url_for_vehicle(vdoc)
	)
	vehicle_gen = vdoc.vehicle_generation or generation_info.get("vehicle_generation") or ""
	vinfo = build_vehicle_display_dict(vdoc)

	return {
		"vehicle": {
			"name": vdoc.name,
			"vin": vdoc.vin,
			"is_valid_vin": computed_vin["is_valid_vin"],
			"license_plate": vdoc.license_plate or "",
			"color": vdoc.color or "",
			"display_title": vdoc.display_title or vinfo["display"],
			"vehicle_display": vinfo["display"],
			"compact_display": vinfo["compact_display"],
			"customer": vdoc.customer or "",
			"manufacturer": vdoc.manufacturer or "",
			"model": vdoc.model or "",
			"model_year": vdoc.model_year or "",
			"body_type": computed_vin["body_type"],
			"trim": computed_vin["trim"],
			"drivetrain": computed_vin["drivetrain"],
			"battery_type": computed_vin["battery_type"],
			"drive_unit": vdoc.drive_unit or "",
			"assembly_plant": computed_vin["assembly_plant"],
			"production_sequence": computed_vin["production_sequence"],
			"autopilot_hardware": computed_vin["autopilot_hardware"],
			"manufactured_month": vdoc.manufactured_month or "",
			"vehicle_generation": vehicle_gen,
			"recommended_manual_url": manual_url,
			"last_odometer": cint(vdoc.last_odometer),
			"last_service_date": str(vdoc.last_service_date) if vdoc.last_service_date else None,
		},
		"vehicle_display": vinfo["display"],
		"compact_display": vinfo["compact_display"],
		"vin_decode": decoded,
		"recommended_manual_url": manual_url,
		"generation_info": generation_info,
		"owners": owners,
		"service_history": service_history,
		"deferred_services": deferred_summary,
	}


def _collect_vehicle_owners(vdoc) -> list[dict[str, Any]]:
	"""Collect primary owner Customer record linked to a Repair Vehicle."""
	if not vdoc.customer:
		return []

	meta = (
		frappe.db.get_value(
			"Customer",
			vdoc.customer,
			["name", "customer_name", "mobile_no", "email_id"],
			as_dict=True,
		)
		or {}
	)
	return [
		{
			"customer": vdoc.customer,
			"customer_name": meta.get("customer_name") or vdoc.customer,
			"is_primary": 1,
			"relationship": "Primary Owner",
			"mobile_no": meta.get("mobile_no") or "",
			"email_id": meta.get("email_id") or "",
		}
	]


def _collect_vehicle_service_history(vehicle_name: str, limit: int) -> list[dict[str, Any]]:
	"""Fetch recent Repair Orders and summarized services for a vehicle without N+1 queries."""
	if not frappe.has_permission("Repair Order", "read"):
		return []

	orders = frappe.get_list(
		"Repair Order",
		filters={"vehicle": vehicle_name, "docstatus": ["<", 2]},
		fields=[
			"name", "customer", "status", "approval_status", "posting_date",
			"odometer_in", "odometer_out", "grand_total",
			"required_capabilities_json", "modified",
		],
		order_by="posting_date desc, modified desc",
		limit_page_length=limit,
	)
	if not orders:
		return []

	order_names = [o.name for o in orders]
	services_by_ro: dict[str, list[dict[str, Any]]] = {}
	labor_totals_by_ro: dict[str, float] = {}
	parts_totals_by_ro: dict[str, float] = {}
	for svc in frappe.get_all(
		"Repair Order Service",
		filters={"parent": ["in", order_names], "parenttype": "Repair Order"},
		fields=[
			"parent", "service_title", "correction_code", "service_position",
			"status", "labor_amount", "parts_total", "total_amount",
		],
		order_by="idx asc",
	):
		labor_amt = flt(svc.labor_amount, 2)
		parts_amt = flt(svc.parts_total, 2)
		labor_totals_by_ro[svc.parent] = flt(labor_totals_by_ro.get(svc.parent, 0.0) + labor_amt, 2)
		parts_totals_by_ro[svc.parent] = flt(parts_totals_by_ro.get(svc.parent, 0.0) + parts_amt, 2)
		services_by_ro.setdefault(svc.parent, []).append({
			"service_title": svc.service_title,
			"correction_code": svc.correction_code or "",
			"service_position": svc.service_position or "None",
			"status": svc.status,
			"labor_amount": labor_amt,
			"parts_total": parts_amt,
			"total_amount": flt(svc.total_amount, 2),
		})

	history = []
	for ro in orders:
		history.append({
			"name": ro.name,
			"customer": ro.customer,
			"status": ro.status,
			"approval_status": ro.approval_status or "",
			"posting_date": str(ro.posting_date) if ro.posting_date else None,
			"odometer_in": cint(ro.odometer_in),
			"odometer_out": cint(ro.odometer_out),
			"labor_total": flt(labor_totals_by_ro.get(ro.name, 0.0), 2),
			"parts_total": flt(parts_totals_by_ro.get(ro.name, 0.0), 2),
			"grand_total": flt(ro.grand_total, 2),
			"required_capabilities": parse_capabilities(getattr(ro, "required_capabilities_json", None)),
			"services": services_by_ro.get(ro.name, []),
		})
	return history


def _summarize_deferred_services(vdoc) -> dict[str, Any]:
	"""Aggregate declined Repair Order Service items across this vehicle's ROs."""
	all_items: list[dict[str, Any]] = []
	open_items: list[dict[str, Any]] = []
	safety_hazard_count = 0
	open_estimated_total = 0.0

	if not getattr(vdoc, "name", None):
		return {
			"open_count": 0,
			"total_count": 0,
			"safety_hazard_count": 0,
			"open_estimated_total": 0.0,
			"open": [],
			"all": [],
		}

	ros = frappe.qb.DocType("Repair Order Service")
	parent_ro = frappe.qb.DocType("Repair Order")
	rows = (
		frappe.qb.from_(ros)
		.inner_join(parent_ro)
		.on((parent_ro.name == ros.parent) & (ros.parenttype == "Repair Order"))
		.select(
			ros.name,
			ros.service_title,
			ros.total_amount,
			ros.deferred_status,
			ros.safety_hazard,
			ros.advisor_notes,
			ros.modified,
			parent_ro.name.as_("repair_order"),
			parent_ro.posting_date,
		)
		.where(parent_ro.vehicle == vdoc.name)
		.where(parent_ro.status != "Cancelled")
		.where(ros.status == "Declined")
		.orderby(parent_ro.posting_date, order=frappe.qb.desc)
		.orderby(ros.modified, order=frappe.qb.desc)
		.run(as_dict=True)
	)

	for row in rows:
		def_status = (row.get("deferred_status") or "").strip() or "Open"
		decline_dt = row.get("posting_date") or (str(row.get("modified"))[:10] if row.get("modified") else None)
		reason = (row.get("advisor_notes") or "").strip()
		if not reason or reason.startswith("Correction code") or "NOTE: Unless otherwise explicitly stated" in reason:
			reason = frappe._("Declined during customer authorization")
		entry = {
			"name": row.get("name"),
			"job_title": (row.get("service_title") or "").strip(),
			"decline_date": str(decline_dt) if decline_dt else None,
			"repair_order": row.get("repair_order") or "",
			"estimated_amount": flt(row.get("total_amount"), 2),
			"status": def_status,
			"deferred_status": def_status,
			"safety_hazard": cint(row.get("safety_hazard")),
			"decline_reason": reason,
		}
		all_items.append(entry)
		if def_status == "Open":
			open_items.append(entry)
			open_estimated_total += entry["estimated_amount"]
			if entry["safety_hazard"]:
				safety_hazard_count += 1

	return {
		"open_count": len(open_items),
		"total_count": len(all_items),
		"safety_hazard_count": safety_hazard_count,
		"open_estimated_total": flt(open_estimated_total, 2),
		"open": open_items,
		"all": all_items,
	}
