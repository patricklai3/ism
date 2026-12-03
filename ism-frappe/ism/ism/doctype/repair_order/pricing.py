# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

import json
from typing import Any, Dict, List, Optional

import frappe
from frappe import _
from frappe.utils import cint, flt

from ism.api.parts import _resolve_default_warehouse as get_default_warehouse
from ism.scheduling.skills import (
	format_capabilities_json,
	load_package_capabilities_map,
	parse_capabilities,
)


def _get_default_labor_rate() -> float:
	"""Return default shop labor rate from ISM Settings or 140.0 CAD fallback."""
	try:
		if frappe.get_meta("ISM Settings").has_field("default_labor_rate"):
			return flt(frappe.db.get_single_value("ISM Settings", "default_labor_rate")) or 140.0
	except Exception:
		pass
	return 140.0


def _extract_package_capabilities(pkg: Any) -> list[str]:
	"""Extract sorted deduplicated Shop Capability names from a Service Package document or dict."""
	raw_caps = getattr(pkg, "required_capabilities_json", None)
	if raw_caps is None and isinstance(pkg, dict):
		raw_caps = pkg.get("required_capabilities_json")
	if raw_caps is not None:
		return parse_capabilities(raw_caps)
	pkg_name = pkg.get("name") if isinstance(pkg, dict) else getattr(pkg, "name", None)
	if pkg_name:
		return load_package_capabilities_map([str(pkg_name)]).get(str(pkg_name), [])
	return []


def _is_unset_scalar(val: Any) -> bool:
	"""Return True when a field value is None or a blank string."""
	return val is None or (isinstance(val, str) and val.strip() == "")


def _is_customer_supplied_part(part_source: Any) -> bool:
	"""Return True when part_source indicates customer-supplied material."""
	return str(part_source or "").strip() == "Customer Supplied"


TERMINAL_RO_STATUSES = ("Cancelled", "Billed / Paid", "Closed / Released")


def assert_ro_not_terminal(ro, action_label: str | None = None) -> None:
	"""Reject mutations on Cancelled, Billed/Paid, Closed/Released, or actively invoiced ROs."""
	status = (getattr(ro, "status", None) or "").strip()
	si_name = getattr(ro, "sales_invoice", None)
	has_active_invoice = bool(
		si_name and cint(frappe.db.get_value("Sales Invoice", si_name, "docstatus")) == 1
	)
	if status in TERMINAL_RO_STATUSES or has_active_invoice:
		reason = status or _("Invoiced ({0})").format(si_name)
		if action_label:
			msg = _("Cannot {0} on Repair Order {1} in terminal state '{2}'.").format(
				action_label, ro.name or _("(new)"), reason
			)
		else:
			msg = _("Cannot modify Repair Order {0} in terminal state '{1}'.").format(
				ro.name or _("(new)"), reason
			)
		frappe.throw(msg, frappe.ValidationError)


def _get_shop_supplies_config() -> tuple[float, float]:
	"""Return (shop_supplies_percentage, shop_supplies_cap) from ISM Settings safely."""
	try:
		settings = frappe.get_single("ISM Settings")
	except Exception:
		return 0.0, 0.0
	pct = flt(getattr(settings, "shop_supplies_percentage", 0))
	cap = flt(getattr(settings, "shop_supplies_cap", 0))
	return max(0.0, pct), max(0.0, cap)


def _expand_package_parts(
	pkg: Any,
	target_side: str,
	warehouse: Optional[str],
	fallback_to_standard_rate: bool = True,
) -> tuple[List[Dict[str, Any]], float]:
	"""Expand Service Package items matching target_side into normalized RO part dicts."""
	parts_list: list[dict[str, Any]] = []
	parts_total = 0.0
	for row in getattr(pkg, "items", None) or []:
		row_side = getattr(row, "side", None) or "Both"
		if target_side not in ("Both", "None") and row_side not in ("Both", target_side):
			continue
		item_doc = frappe.get_cached_doc("Item", row.item_code)
		qty = flt(row.qty) or 1.0
		part_source = getattr(row, "part_source", None) or getattr(item_doc, "part_source", "") or ""
		if _is_customer_supplied_part(part_source):
			part_source = "Customer Supplied"
			rate = 0.0
			amt = 0.0
		else:
			row_rate = getattr(row, "rate", None)
			if row_rate is None and fallback_to_standard_rate:
				rate = flt(getattr(item_doc, "standard_rate", 0))
			else:
				rate = flt(row_rate)
			amt = flt(qty * rate, 2)
		parts_total += amt
		parts_list.append({
			"item_code": row.item_code,
			"item_name": getattr(row, "item_name", None) or item_doc.item_name,
			"part_source": part_source,
			"qty": qty,
			"uom": getattr(row, "uom", None) or item_doc.stock_uom or "Nos",
			"rate": rate,
			"amount": amt,
			"warehouse": getattr(row, "warehouse", None) or warehouse,
		})
	return parts_list, flt(parts_total, 2)


def build_service_package_row_fields(
	pkg: Any,
	company: Optional[str] = None,
	cur_side: Optional[str] = None,
	cur_title: Optional[str] = None,
	cur_code: Optional[str] = None,
	default_labor_rate: Optional[float] = None,
	advisor_notes: str = "",
	is_supplement: int = 0,
	warehouse: Optional[str] = None,
	fallback_to_standard_rate: bool = True,
) -> Dict[str, Any]:
	"""Expand a Service Package document into a canonical Repair Order Service row dict."""
	from ism.utils.tesla_manual import detect_service_side

	pkg_title = getattr(pkg, "package_name", None) or pkg.name
	pkg_code = getattr(pkg, "correction_code", None)
	rh_code = getattr(pkg, "rh_correction_code", None)
	is_symm = cint(getattr(pkg, "is_symmetrical", 0))

	if cur_side is None:
		base_side = detect_service_side(pkg_title, pkg_code, rh_code)
		cur_side = "LH" if is_symm and base_side != "RH" else ("RH" if is_symm and base_side == "RH" else "None")

	cur_title = cur_title or pkg_title
	cur_code = pkg_code if cur_code is None else cur_code

	labor_hours = flt(getattr(pkg, "standard_labor_hours", 0))
	is_flat = cint(getattr(pkg, "is_flat_rate", 0))
	if is_flat:
		labor_rate = flt(getattr(pkg, "hourly_rate", 0))
		labor_amount = flt(getattr(pkg, "service_rate", 0), 2)
	else:
		fallback_rate = flt(default_labor_rate) if default_labor_rate else _get_default_labor_rate()
		labor_rate = flt(getattr(pkg, "hourly_rate", 0)) or fallback_rate
		labor_amount = flt(labor_hours * labor_rate, 2)

	resolved_wh = warehouse if warehouse is not None else get_default_warehouse(company)
	parts_list, parts_total = _expand_package_parts(
		pkg,
		target_side=cur_side,
		warehouse=resolved_wh,
		fallback_to_standard_rate=fallback_to_standard_rate,
	)

	return {
		"service_package": pkg.name,
		"applicable_model": getattr(pkg, "applicable_model", None) or "",
		"applicable_generation": getattr(pkg, "applicable_generation", None) or "",
		"correction_code": cur_code,
		"service_title": cur_title,
		"service_position": cur_side,
		"status": "Estimating",
		"is_flat_rate": is_flat,
		"labor_hours": labor_hours,
		"labor_rate": labor_rate,
		"labor_amount": labor_amount,
		"parts": json.dumps(parts_list),
		"parts_total": parts_total,
		"total_amount": flt(labor_amount + parts_total, 2),
		"is_supplement": cint(is_supplement),
		"required_capabilities_json": format_capabilities_json(_extract_package_capabilities(pkg)),
		"tesla_manual_url": getattr(pkg, "tesla_manual_url", None),
		"advisor_notes": advisor_notes or "",
	}


def _parse_parts_list(raw_parts: Any) -> List[Dict[str, Any]]:
	"""Parse JSON-encoded or list-based service parts cleanly."""
	if isinstance(raw_parts, str):
		try:
			parsed = json.loads(raw_parts) if raw_parts else []
		except Exception:
			return []
	elif isinstance(raw_parts, list):
		parsed = raw_parts
	else:
		return []
	return [p for p in parsed if isinstance(p, dict)]


def _auto_expand_service_row(
	s: Any,
	company: Optional[str],
	default_wh: Optional[str],
	default_rate: float,
) -> List[Dict[str, Any]]:
	"""Auto-expand a newly added Service Package row without clobbering explicit overrides."""
	if not frappe.db.exists("Service Package", s.service_package):
		return _parse_parts_list(s.parts)

	pkg = frappe.get_cached_doc("Service Package", s.service_package)
	raw_pos = getattr(s, "service_position", None)
	cur_side = raw_pos if raw_pos in ("LH", "RH") else None
	raw_title = getattr(s, "service_title", None)
	cur_title = raw_title if not _is_unset_scalar(raw_title) else None
	raw_code = getattr(s, "correction_code", None)
	cur_code = raw_code if not _is_unset_scalar(raw_code) else None

	row_fields = build_service_package_row_fields(
		pkg=pkg,
		company=company,
		cur_side=cur_side,
		cur_title=cur_title,
		cur_code=cur_code,
		default_labor_rate=default_rate,
		warehouse=default_wh,
	)

	if _is_unset_scalar(raw_title):
		s.service_title = row_fields["service_title"]
	if _is_unset_scalar(raw_code):
		s.correction_code = row_fields["correction_code"]
	if _is_unset_scalar(getattr(s, "applicable_model", None)) and row_fields.get("applicable_model"):
		s.applicable_model = row_fields["applicable_model"]
	if _is_unset_scalar(getattr(s, "applicable_generation", None)) and row_fields.get("applicable_generation"):
		s.applicable_generation = row_fields["applicable_generation"]
	if raw_pos in (None, "", "None"):
		s.service_position = row_fields["service_position"]
	if not cint(getattr(s, "is_flat_rate", 0)) and cint(row_fields.get("is_flat_rate", 0)):
		s.is_flat_rate = 1
	if _is_unset_scalar(getattr(s, "labor_hours", None)) or flt(getattr(s, "labor_hours", None)) == 1.0:
		s.labor_hours = row_fields["labor_hours"]
	if _is_unset_scalar(getattr(s, "labor_rate", None)) or flt(getattr(s, "labor_rate", None)) == 0.0:
		s.labor_rate = row_fields["labor_rate"]
	if cint(getattr(s, "is_flat_rate", 0)) and _is_unset_scalar(getattr(s, "labor_amount", None)):
		s.labor_amount = row_fields["labor_amount"]
	if _is_unset_scalar(getattr(s, "required_capabilities_json", None)) and row_fields.get("required_capabilities_json"):
		s.required_capabilities_json = row_fields["required_capabilities_json"]
	if _is_unset_scalar(getattr(s, "tesla_manual_url", None)) and row_fields.get("tesla_manual_url"):
		s.tesla_manual_url = row_fields["tesla_manual_url"]

	return _parse_parts_list(row_fields.get("parts"))


def _normalize_service_parts(
	parts: List[Dict[str, Any]],
	valid_warehouses: set[str],
	default_wh: Optional[str],
) -> tuple[List[Dict[str, Any]], float]:
	"""Normalize service parts JSON dicts and enforce $0.00 pricing for Customer Supplied parts."""
	parts_total = 0.0
	cleaned_parts: List[Dict[str, Any]] = []
	for p in parts:
		qty = flt(p.get("qty", 1.0)) or 1.0
		raw_source = p.get("part_source", "")
		if _is_customer_supplied_part(raw_source):
			part_source = "Customer Supplied"
			rate = 0.0
			amt = 0.0
		else:
			part_source = raw_source or ""
			rate = flt(p.get("rate", 0.0))
			amt = flt(qty * rate, 2)
		parts_total += amt
		part_wh = p.get("warehouse")
		valid_wh = part_wh if (part_wh and part_wh in valid_warehouses) else default_wh
		code = p.get("item_code", "")
		cleaned_entry = {
			"item_code": code,
			"item_name": p.get("item_name", code),
			"component_slot": p.get("component_slot") or p.get("item_name", code),
			"part_source": part_source,
			"part_condition": p.get("part_condition", ""),
			"oem_part_number": p.get("oem_part_number", ""),
			"warranty_period": p.get("warranty_period", ""),
			"side": p.get("side", ""),
			"qty": qty,
			"uom": p.get("uom", "Nos"),
			"rate": rate,
			"amount": amt,
			"warehouse": valid_wh,
		}
		raw_bin = p.get("bin_location")
		if isinstance(raw_bin, str) and raw_bin.strip():
			cleaned_entry["bin_location"] = raw_bin.strip().upper()
		cleaned_parts.append(cleaned_entry)
	return cleaned_parts, flt(parts_total, 2)


def calculate_service_totals(ro) -> None:
	"""Calculate labor amounts, parts totals, and service totals with batched Warehouse validation."""
	default_wh = get_default_warehouse(ro.company)
	default_rate = None

	parsed_by_row: List[tuple[Any, List[Dict[str, Any]]]] = []
	candidate_warehouses: set[str] = set()
	for s in ro.services:
		if getattr(s, "service_package", None) and _is_unset_scalar(getattr(s, "parts", None)):
			if default_rate is None:
				default_rate = _get_default_labor_rate()
			parts = _auto_expand_service_row(s, ro.company, default_wh, default_rate)
		else:
			parts = _parse_parts_list(s.parts)
		parsed_by_row.append((s, parts))
		for p in parts:
			wh = p.get("warehouse")
			if wh and isinstance(wh, str):
				candidate_warehouses.add(wh)

	valid_warehouses: set[str] = set()
	if candidate_warehouses:
		wh_filters: Dict[str, Any] = {"is_group": 0, "name": ["in", list(candidate_warehouses)]}
		if ro.company:
			wh_filters["company"] = ro.company
		valid_warehouses = set(frappe.get_all("Warehouse", filters=wh_filters, pluck="name"))

	for s, parts in parsed_by_row:
		if not s.service_title:
			s.service_title = s.service_package or _("Custom Service")

		is_flat = cint(getattr(s, "is_flat_rate", 0))
		if not is_flat and s.service_package:
			pkg_flat = frappe.get_cached_value("Service Package", s.service_package, "is_flat_rate")
			if pkg_flat:
				is_flat = 1
				s.is_flat_rate = 1

		labor_hours = flt(s.labor_hours)
		if is_flat:
			if s.labor_amount is None or (flt(s.labor_amount) == 0 and s.service_package):
				pkg_service_rate = frappe.get_cached_value("Service Package", s.service_package, "service_rate")
				if pkg_service_rate is not None and pkg_service_rate != "":
					s.labor_amount = flt(pkg_service_rate, 2)
			s.labor_amount = flt(s.labor_amount, 2)
		else:
			if labor_hours and (s.labor_rate is None or s.labor_rate == ""):
				if default_rate is None:
					default_rate = _get_default_labor_rate()
				s.labor_rate = default_rate
			s.labor_amount = flt(labor_hours * flt(s.labor_rate), 2)

		cleaned_parts, parts_total = _normalize_service_parts(parts, valid_warehouses, default_wh)
		row_discount = flt(getattr(s, "discount_amount", 0))
		if row_discount < 0:
			frappe.throw(_("Service row discount amount cannot be negative."), frappe.ValidationError)

		s.parts = json.dumps(cleaned_parts)
		s.parts_total = parts_total
		s.total_amount = max(0.0, flt(s.labor_amount + s.parts_total - row_discount, 2))


def _compute_payment_status(
	paid_amount: float,
	target_total: float,
	has_invoice: bool = False,
) -> str:
	"""Derive consistent Repair Order payment_status from paid and target totals."""
	paid = flt(paid_amount, 2)
	total = flt(target_total, 2)
	if has_invoice:
		outstanding = max(0.0, flt(total - paid, 2))
		if outstanding <= 0:
			return "Paid"
		if paid > 0:
			return "Partially Paid"
		return "Unpaid"
	if paid <= 0:
		return "Unpaid"
	if total > 0 and paid >= total:
		return "Paid"
	return "Partially Paid"


def calculate_totals(ro) -> None:
	"""Calculate strictly pre-tax Repair Order totals, outstanding balance, and payment status."""
	has_approved = any(s.status == "Approved" for s in ro.services)
	if has_approved:
		services_subtotal = sum(flt(s.total_amount) for s in ro.services if s.status == "Approved")
	else:
		services_subtotal = sum(flt(s.total_amount) for s in ro.services if s.status != "Declined")

	shop_pct, shop_cap = _get_shop_supplies_config()
	if shop_pct > 0:
		shop_supplies = flt(services_subtotal * (shop_pct / 100.0), 2)
		if shop_cap > 0:
			shop_supplies = min(shop_supplies, flt(shop_cap, 2))
		ro.shop_supplies_amount = flt(shop_supplies, 2)
	else:
		shop_supplies = flt(getattr(ro, "shop_supplies_amount", 0), 2)
		if shop_supplies < 0:
			frappe.throw(_("Shop supplies amount cannot be negative."), frappe.ValidationError)
		if hasattr(ro, "shop_supplies_amount"):
			ro.shop_supplies_amount = shop_supplies

	env_fee = flt(getattr(ro, "environmental_fee_amount", 0), 2)
	if env_fee < 0:
		frappe.throw(_("Environmental fee amount cannot be negative."), frappe.ValidationError)

	order_discount = flt(getattr(ro, "discount_amount", 0), 2)
	if order_discount < 0:
		frappe.throw(_("Order discount amount cannot be negative."), frappe.ValidationError)

	net = max(0.0, flt(services_subtotal + shop_supplies + env_fee - order_discount, 2))
	ro.grand_total = net

	target_total = net
	has_submitted_si = False
	si_name = getattr(ro, "sales_invoice", None)
	if si_name:
		si_meta = frappe.db.get_value(
			"Sales Invoice",
			si_name,
			["docstatus", "grand_total"],
			as_dict=True,
		)
		if si_meta and cint(si_meta.get("docstatus")) == 1:
			target_total = flt(si_meta.get("grand_total"), 2)
			has_submitted_si = True

	paid_amount = flt(getattr(ro, "paid_amount", 0), 2)
	ro.outstanding_amount = max(0.0, flt(target_total - paid_amount, 2))
	if getattr(ro, "payment_status", None) != "Refunded":
		ro.payment_status = _compute_payment_status(
			paid_amount,
			target_total,
			has_invoice=has_submitted_si,
		)


def _has_prior_authorization(ro) -> bool:
	"""Return True if the Repair Order already has customer authorization in place."""
	return bool(
		getattr(ro, "approval_logs", None)
		or any(s.status == "Approved" for s in ro.services)
		or ro.approval_status in ["Approved", "Partially Approved"]
		or ro.status in ["Authorized - In Progress", "Waiting on Parts", "Work Completed", "Billed / Paid"]
	)


def _update_supplement_approval_status(ro) -> None:
	"""Set approval_status cleanly after adding a supplemental service."""
	if any(s.status == "Approved" for s in ro.services):
		ro.approval_status = "Partially Approved"
	else:
		ro.approval_status = "Pending Approval"


def add_service_package_to_ro(ro, service_package=None, **kwargs) -> Dict[str, Any]:
	"""Expand canned service package into new Service row(s) with nested Parts."""
	from ism.utils.tesla_manual import detect_service_side, swap_side_in_title

	ro.check_permission("write")
	assert_ro_not_terminal(ro, _("add service package"))
	if isinstance(service_package, dict):
		kwargs.update(service_package)
		service_package = service_package.get("service_package")
	service_package = service_package or kwargs.get("service_package")
	if not service_package or not isinstance(service_package, str):
		frappe.throw(_("Valid Service Package identifier is required."), frappe.ValidationError)

	frappe.has_permission("Service Package", "read", doc=service_package, throw=True)
	pkg = frappe.get_doc("Service Package", service_package)
	is_supp = 1 if (cint(kwargs.get("is_supplement", 0)) or _has_prior_authorization(ro)) else 0

	side_param = str(kwargs.get("side") or "").strip().lower()
	is_symm = cint(getattr(pkg, "is_symmetrical", 0))
	pkg_title = pkg.package_name
	pkg_code = getattr(pkg, "correction_code", None)
	raw_rh_code = getattr(pkg, "rh_correction_code", None)

	base_side = detect_service_side(pkg_title, pkg_code, raw_rh_code)
	if base_side == "RH":
		rh_title = pkg_title
		lh_title = swap_side_in_title(pkg_title, "LH")
		rh_code = pkg_code
		lh_code = getattr(pkg, "lh_correction_code", None) or pkg_code
	else:
		lh_title = pkg_title
		rh_title = swap_side_in_title(pkg_title, "RH")
		lh_code = pkg_code
		rh_code = raw_rh_code or pkg_code

	sides_to_add = []
	if side_param == "both" and is_symm:
		sides_to_add.append({"side": "LH", "title": lh_title, "code": lh_code})
		sides_to_add.append({"side": "RH", "title": rh_title, "code": rh_code})
	elif side_param == "rh" and is_symm:
		sides_to_add.append({"side": "RH", "title": rh_title, "code": rh_code})
	elif side_param == "lh" and is_symm:
		sides_to_add.append({"side": "LH", "title": lh_title, "code": lh_code})
	else:
		pos = "LH" if is_symm and base_side != "RH" else ("RH" if is_symm and base_side == "RH" else "None")
		sides_to_add.append({"side": pos, "title": pkg_title, "code": pkg_code})

	default_wh = get_default_warehouse(ro.company)
	default_rate = _get_default_labor_rate()
	added_titles = []
	for entry in sides_to_add:
		cur_side = entry["side"]
		cur_title = entry["title"]
		cur_code = entry["code"]
		if any(
			(s.service_title and s.service_title.strip().lower() == cur_title.strip().lower())
			or (
				pkg.name
				and s.service_package == pkg.name
				and getattr(s, "service_position", "") == cur_side
				and cur_side not in ("None", "Both", "")
			)
			for s in ro.services
		):
			continue

		row_fields = build_service_package_row_fields(
			pkg=pkg,
			company=ro.company,
			cur_side=cur_side,
			cur_title=cur_title,
			cur_code=cur_code,
			default_labor_rate=default_rate,
			advisor_notes=kwargs.get("advisor_notes", "") or "",
			is_supplement=is_supp,
			warehouse=default_wh,
		)
		ro.append("services", row_fields)
		added_titles.append(cur_title)

	if is_supp:
		_update_supplement_approval_status(ro)

	ro.save()
	return {"status": "success", "service": ", ".join(added_titles)}


def duplicate_service_row_opposite_side(ro, service_row_id=None, **kwargs) -> Dict[str, Any]:
	"""Duplicate a service row for the opposite side (e.g. LH -> RH or RH -> LH)."""
	from ism.utils.tesla_manual import detect_service_side, swap_side_in_title

	ro.check_permission("write")
	assert_ro_not_terminal(ro, _("duplicate service row"))
	if not service_row_id:
		frappe.throw(_("Service Row ID is required."))

	target = next(
		(s for s in ro.services if s.name == service_row_id or str(getattr(s, "idx", "")) == str(service_row_id)),
		None,
	)
	if not target:
		frappe.throw(_("Service row '{0}' not found on this Repair Order.").format(service_row_id))

	raw_pos = getattr(target, "service_position", None)
	curr_pos = raw_pos if raw_pos in ("LH", "RH") else detect_service_side(target.service_title)
	if curr_pos not in ("LH", "RH"):
		frappe.throw(_("Service '{0}' is not a symmetrical LH/RH operation.").format(target.service_title))

	opposite_pos = "RH" if curr_pos == "LH" else "LH"
	new_title = swap_side_in_title(target.service_title, opposite_pos)

	for s in ro.services:
		if (s.service_title and s.service_title.strip().lower() == new_title.strip().lower()) or (
			target.service_package
			and s.service_package == target.service_package
			and getattr(s, "service_position", "") == opposite_pos
		):
			frappe.throw(_("Opposite side service '{0}' is already present on this Repair Order.").format(new_title))

	pkg = None
	if target.service_package and frappe.db.exists("Service Package", target.service_package):
		pkg = frappe.get_doc("Service Package", target.service_package)

	new_code = target.correction_code
	if opposite_pos == "RH" and pkg and getattr(pkg, "rh_correction_code", None):
		new_code = pkg.rh_correction_code
	elif opposite_pos == "LH" and pkg and getattr(pkg, "correction_code", None):
		new_code = pkg.correction_code

	default_wh = get_default_warehouse(ro.company)
	if pkg and pkg.items:
		parts_list, parts_total = _expand_package_parts(
			pkg,
			target_side=opposite_pos,
			warehouse=default_wh,
			fallback_to_standard_rate=False,
		)
	else:
		parts_list = []
		parts_total = 0.0
		for p in _parse_parts_list(target.parts):
			p_copy = dict(p)
			p_copy["item_name"] = swap_side_in_title(p_copy.get("item_name", ""), opposite_pos)
			parts_list.append(p_copy)
			parts_total += flt(p_copy.get("amount", 0))
		parts_total = flt(parts_total, 2)

	is_supp = 1 if (_has_prior_authorization(ro) or getattr(target, "is_supplement", 0)) else 0
	new_service = ro.append("services", {
		"service_package": target.service_package,
		"applicable_model": getattr(target, "applicable_model", None),
		"applicable_generation": getattr(target, "applicable_generation", None),
		"correction_code": new_code,
		"service_title": new_title,
		"service_position": opposite_pos,
		"status": "Estimating",
		"is_flat_rate": target.is_flat_rate,
		"labor_hours": target.labor_hours,
		"labor_rate": target.labor_rate,
		"labor_amount": target.labor_amount,
		"parts": json.dumps(parts_list),
		"parts_total": parts_total,
		"total_amount": flt(flt(target.labor_amount) + parts_total, 2),
		"is_supplement": is_supp,
		"required_capabilities_json": getattr(target, "required_capabilities_json", None) or "[]",
		"tesla_manual_url": target.tesla_manual_url,
		"advisor_notes": "",
	})

	if is_supp:
		_update_supplement_approval_status(ro)

	ro.save()
	return {
		"status": "success",
		"service_row": new_service.as_dict() if hasattr(new_service, "as_dict") else None,
		"service_title": new_title,
		"service_position": opposite_pos,
	}


def add_supplement_to_ro(
	ro,
	service_title=None,
	category="Maintenance",
	labor_hours=1.0,
	labor_rate=None,
	parts=None,
	notes=None,
	job_title=None,
	**kwargs,
) -> Dict[str, Any]:
	"""Add a supplemental repair service to an existing Repair Order."""
	ro.check_permission("write")
	assert_ro_not_terminal(ro, _("add supplement"))
	if isinstance(service_title, dict):
		category = service_title.get("category", category)
		labor_hours = service_title.get("labor_hours", labor_hours)
		labor_rate = service_title.get("labor_rate", labor_rate)
		parts = service_title.get("parts", parts)
		notes = service_title.get("notes", notes)
		job_title = service_title.get("job_title", job_title)
		service_title = service_title.get("service_title")
	title = service_title or job_title or kwargs.get("service_title") or kwargs.get("job_title") or "Supplemental Service"
	hours = flt(labor_hours)
	rate = flt(labor_rate) if (labor_rate is not None and str(labor_rate).strip() != "") else _get_default_labor_rate()
	labor_amount = flt(hours * rate, 2)

	parts_list: list[dict[str, Any]] = []
	parts_total = 0.0
	if parts is not None and parts != "":
		if isinstance(parts, str):
			stripped_parts = parts.strip()
			if not stripped_parts:
				parts = []
			else:
				try:
					parts = json.loads(stripped_parts)
				except json.JSONDecodeError:
					frappe.throw(_("Invalid parts JSON payload."), frappe.ValidationError)
		if not isinstance(parts, list):
			frappe.throw(_("Parts payload must be a JSON list of part objects."), frappe.ValidationError)
		for p in parts:
			if not isinstance(p, dict):
				frappe.throw(_("Each part entry must be a JSON object."), frappe.ValidationError)

		default_wh = get_default_warehouse(ro.company)
		item_codes = list(
			dict.fromkeys(
				str(p.get("item_code") or "").strip()
				for p in parts
				if str(p.get("item_code") or "").strip()
			)
		)
		wh_names = list(
			dict.fromkeys(
				str(p.get("warehouse") or "").strip()
				for p in parts
				if str(p.get("warehouse") or "").strip()
			)
		)
		valid_items = (
			set(frappe.get_all("Item", filters={"name": ["in", item_codes]}, pluck="name"))
			if item_codes
			else set()
		)
		unknown_items = [code for code in item_codes if code not in valid_items]
		if unknown_items:
			frappe.throw(
				_("Unknown Item Code in supplement parts: {0}").format(", ".join(unknown_items)),
				frappe.ValidationError,
			)
		valid_whs = (
			set(frappe.get_all("Warehouse", filters={"name": ["in", wh_names]}, pluck="name"))
			if wh_names
			else set()
		)
		for p in parts:
			item_code = str(p.get("item_code") or "").strip()
			qty = flt(p.get("qty", 1.0)) or 1.0
			part_wh = str(p.get("warehouse") or "").strip()
			resolved_wh = part_wh if (part_wh and part_wh in valid_whs) else default_wh

			if item_code:
				item_doc = frappe.get_cached_doc("Item", item_code)
				raw_source = p.get("part_source") or getattr(item_doc, "part_source", "") or ""
				if _is_customer_supplied_part(raw_source):
					part_source = "Customer Supplied"
					part_rate = 0.0
					amt = 0.0
				else:
					part_source = raw_source
					raw_rate = p.get("rate")
					part_rate = (
						flt(raw_rate)
						if (raw_rate is not None and str(raw_rate).strip() != "")
						else flt(item_doc.standard_rate or 0.0)
					)
					amt = flt(qty * part_rate, 2)
				parts_total = flt(parts_total + amt, 2)
				parts_list.append({
					"item_code": item_code,
					"item_name": item_doc.item_name,
					"part_source": part_source,
					"qty": qty,
					"uom": str(p.get("uom") or "").strip() or getattr(item_doc, "stock_uom", "Nos") or "Nos",
					"rate": part_rate,
					"amount": amt,
					"warehouse": resolved_wh,
				})
			else:
				item_name = str(p.get("item_name") or p.get("description") or "").strip()
				if not item_name:
					frappe.throw(
						_("Supplement part without an Item Code must specify an item_name."),
						frappe.ValidationError,
					)
				raw_source = p.get("part_source") or ""
				if _is_customer_supplied_part(raw_source):
					part_source = "Customer Supplied"
					part_rate = 0.0
					amt = 0.0
				else:
					part_source = raw_source
					part_rate = flt(p.get("rate", 0.0))
					amt = flt(qty * part_rate, 2)
				parts_total = flt(parts_total + amt, 2)
				parts_list.append({
					"item_code": "",
					"item_name": item_name,
					"part_source": part_source,
					"qty": qty,
					"uom": str(p.get("uom") or "").strip() or "Nos",
					"rate": part_rate,
					"amount": amt,
					"warehouse": resolved_wh,
				})

	ro.append("services", {
		"service_title": title,
		"status": "Estimating",
		"labor_hours": hours,
		"labor_rate": rate,
		"labor_amount": labor_amount,
		"parts": json.dumps(parts_list),
		"parts_total": parts_total,
		"total_amount": flt(labor_amount + parts_total, 2),
		"is_supplement": 1,
		"advisor_notes": notes or "",
	})

	_update_supplement_approval_status(ro)
	ro.save()
	return {"status": "success", "service_title": title}


def _lookup_deferred_row_by_id(vehicle: str | None, row_id: str) -> tuple[str, float, str | None, str] | None:
	"""Resolve a Declined Repair Order Service row name for a vehicle."""
	if not vehicle or not row_id:
		return None

	ros = frappe.qb.DocType("Repair Order Service")
	parent_ro = frappe.qb.DocType("Repair Order")
	declined_rows = (
		frappe.qb.from_(ros)
		.inner_join(parent_ro)
		.on((parent_ro.name == ros.parent) & (ros.parenttype == "Repair Order"))
		.select(ros.name, ros.service_title, ros.total_amount, ros.service_package)
		.where(ros.name == row_id)
		.where(ros.status == "Declined")
		.where(parent_ro.vehicle == vehicle)
		.limit(1)
		.run(as_dict=True)
	)
	if declined_rows and (declined_rows[0].get("service_title") or "").strip():
		row = declined_rows[0]
		return (
			row["service_title"].strip(),
			flt(row.get("total_amount")),
			row.get("service_package") or None,
			row["name"],
		)
	return None


def add_deferred_services_to_ro(ro, deferred_items=None, **kwargs) -> dict[str, Any]:
	"""Add one or more previously deferred services to this Repair Order."""
	ro.check_permission("write")
	assert_ro_not_terminal(ro, _("add deferred services"))
	if isinstance(deferred_items, str):
		try:
			deferred_items = json.loads(deferred_items)
		except Exception:
			deferred_items = [deferred_items]
	elif not deferred_items and kwargs.get("services"):
		deferred_items = kwargs.get("services")
		if isinstance(deferred_items, str):
			try:
				deferred_items = json.loads(deferred_items)
			except Exception:
				deferred_items = [deferred_items]

	if not deferred_items:
		frappe.throw(_("No deferred services specified to add."))

	is_supp = 1 if _has_prior_authorization(ro) else 0
	default_wh = get_default_warehouse(ro.company)
	default_rate = _get_default_labor_rate()
	existing_titles = {s.service_title.strip().lower() for s in ro.services if s.service_title}

	parsed_requests: list[tuple[str, float, str | None]] = []
	candidate_titles: list[str] = []
	source_row_ids: set[str] = set()
	for item in deferred_items:
		pkg_override: str | None = None
		if isinstance(item, str):
			raw_str = item.strip()
			resolved = _lookup_deferred_row_by_id(ro.vehicle, raw_str) if raw_str else None
			if resolved:
				title, est_amount, pkg_override, source_id = resolved
				source_row_ids.add(source_id)
			else:
				title = raw_str
				est_amount = 0.0
		elif isinstance(item, dict):
			title = (item.get("job_title") or item.get("service_title") or "").strip()
			raw_est = item.get("estimated_amount")
			est_amount = flt(raw_est if raw_est is not None else item.get("estimated_cost", 0.0))
			pkg_override = item.get("service_package") or None
			if item.get("name"):
				resolved = _lookup_deferred_row_by_id(ro.vehicle, str(item["name"]).strip())
				if resolved:
					resolved_title, resolved_est, resolved_pkg, source_id = resolved
					source_row_ids.add(source_id)
					if not title:
						title = resolved_title
					if not est_amount:
						est_amount = resolved_est
					if not pkg_override:
						pkg_override = resolved_pkg
		else:
			continue
		if not title or title.lower() in existing_titles:
			continue
		existing_titles.add(title.lower())
		parsed_requests.append((title, est_amount, pkg_override))
		candidate_titles.append(title)

	pkg_by_title: dict[str, str] = {}
	if candidate_titles:
		for pkg_row in frappe.get_all(
			"Service Package",
			filters={"package_name": ["in", candidate_titles]},
			fields=["name", "package_name"],
		):
			pkg_by_title[pkg_row.package_name] = pkg_row.name
		missing_titles = [t for t in candidate_titles if t not in pkg_by_title]
		if missing_titles:
			for pkg_name in frappe.get_all(
				"Service Package",
				filters={"name": ["in", missing_titles]},
				pluck="name",
			):
				pkg_by_title[pkg_name] = pkg_name

	added_services: list[str] = []
	for title, est_amount, pkg_override in parsed_requests:
		pkg_name = pkg_override or pkg_by_title.get(title)
		if pkg_name:
			pkg = frappe.get_doc("Service Package", pkg_name)
			row_fields = build_service_package_row_fields(
				pkg=pkg,
				company=ro.company,
				cur_side="None",
				cur_title=pkg.package_name,
				cur_code=getattr(pkg, "correction_code", None),
				default_labor_rate=default_rate,
				is_supplement=is_supp,
				warehouse=default_wh,
				fallback_to_standard_rate=False,
			)
			ro.append("services", row_fields)
		else:
			ro.append("services", {
				"service_title": title,
				"status": "Estimating",
				"is_flat_rate": 1,
				"labor_hours": 0.0,
				"labor_rate": 0.0,
				"labor_amount": est_amount,
				"parts": json.dumps([]),
				"parts_total": 0.0,
				"total_amount": est_amount,
				"is_supplement": is_supp,
				"advisor_notes": "",
			})
		added_services.append(title)

	if not added_services:
		return {
			"status": "noop",
			"message": _("Selected services are already present on this Repair Order."),
			"added_count": 0,
		}

	if is_supp:
		_update_supplement_approval_status(ro)

	ro.save()

	# Mark source declined Repair Order Service rows as Scheduled so they leave the open deferred queue
	if ro.vehicle:
		ros = frappe.qb.DocType("Repair Order Service")
		if source_row_ids:
			(
				frappe.qb.update(ros)
				.set(ros.deferred_status, "Scheduled")
				.where(
					(ros.name.isin(sorted(source_row_ids)))
					& (ros.status == "Declined")
					& ((ros.deferred_status == "Open") | (ros.deferred_status == "") | (ros.deferred_status.isnull()))
				)
			).run()
		matching_ro_names = frappe.get_all(
			"Repair Order",
			filters={"vehicle": ro.vehicle, "status": ["!=", "Cancelled"]},
			pluck="name",
		)
		if matching_ro_names:
			(
				frappe.qb.update(ros)
				.set(ros.deferred_status, "Scheduled")
				.where(
					(ros.parenttype == "Repair Order")
					& (ros.parent.isin(matching_ro_names))
					& (ros.status == "Declined")
					& (ros.service_title.isin(added_services))
					& ((ros.deferred_status == "Open") | (ros.deferred_status == "") | (ros.deferred_status.isnull()))
				)
			).run()

	return {"status": "success", "added_count": len(added_services), "added_services": added_services}


def save_service_row_as_package(ro, service_row_id=None, package_name=None, **kwargs) -> Dict[str, Any]:
	"""Save a one-off repair service and its nested parts as a reusable Service Package."""
	ro.check_permission("write")
	frappe.has_permission("Service Package", "create", throw=True)
	if isinstance(service_row_id, dict):
		package_name = service_row_id.get("package_name", package_name)
		service_row_id = service_row_id.get("service_row_id")
	service_row_id = service_row_id or kwargs.get("service_row_id")
	package_name = package_name or kwargs.get("package_name")

	target = next(
		(
			s
			for s in ro.services
			if str(s.name) == str(service_row_id)
			or str(s.idx) == str(service_row_id)
			or str(s.service_title) == str(service_row_id)
		),
		None,
	)
	if not target:
		frappe.throw(_("Service row {0} not found.").format(service_row_id))

	from ism.utils.tesla_manual import parse_tesla_manual_url, resolve_vehicle_generation

	pkg_title = package_name or target.service_title
	parts = _parse_parts_list(target.parts)

	veh_doc = None
	if ro.vehicle and frappe.db.exists("Repair Vehicle", ro.vehicle):
		veh_doc = frappe.db.get_value(
			"Repair Vehicle",
			ro.vehicle,
			["model", "model_year", "manufactured_month", "drive_unit", "vehicle_generation"],
			as_dict=True,
		)

	url_meta = parse_tesla_manual_url(getattr(target, "tesla_manual_url", None)) if getattr(target, "tesla_manual_url", None) else {}
	app_model = (
		getattr(target, "applicable_model", None)
		or url_meta.get("applicable_model")
		or (veh_doc.get("model") if veh_doc else "")
		or ""
	).strip()
	app_gen = (
		getattr(target, "applicable_generation", None)
		or url_meta.get("applicable_generation")
		or url_meta.get("matched_generation")
		or ((veh_doc.get("vehicle_generation") or resolve_vehicle_generation(veh_doc).get("vehicle_generation")) if veh_doc else "")
		or ""
	).strip()

	existing_pkgs = frappe.db.get_all(
		"Service Package",
		filters={"package_name": pkg_title},
		fields=["name", "applicable_model", "applicable_generation"],
	)
	for existing_row in existing_pkgs:
		if (existing_row.applicable_model or "").strip() == app_model and (existing_row.applicable_generation or "").strip() == app_gen:
			frappe.throw(
				_("A Service Package named '{0}' already exists for model '{1}' and generation '{2}'.").format(
					pkg_title, app_model or "Any", app_gen or "Any"
				)
			)

	raw_caps = parse_capabilities(getattr(target, "required_capabilities_json", None))
	valid_caps = (
		sorted(frappe.get_all("Shop Capability", filters={"name": ["in", raw_caps]}, pluck="name"))
		if raw_caps and frappe.db.exists("DocType", "Shop Capability")
		else []
	)

	pkg = frappe.get_doc({
		"doctype": "Service Package",
		"package_name": pkg_title,
		"applicable_model": app_model,
		"applicable_generation": app_gen,
		"correction_code": getattr(target, "correction_code", None),
		"is_flat_rate": cint(getattr(target, "is_flat_rate", 0)),
		"required_capabilities_json": json.dumps(valid_caps),
		"standard_labor_hours": flt(target.labor_hours),
		"hourly_rate": flt(target.labor_rate),
		"service_rate": flt(target.labor_amount),
		"tesla_manual_url": getattr(target, "tesla_manual_url", None),
		"items": [
			{
				"item_code": p.get("item_code"),
				"qty": flt(p.get("qty", 1.0)),
				"rate": flt(p.get("rate", 0.0)),
			}
			for p in parts
			if p.get("item_code")
		],
	})
	pkg.insert()

	target.service_package = pkg.name
	if app_model and not getattr(target, "applicable_model", None):
		target.applicable_model = app_model
	if app_gen and not getattr(target, "applicable_generation", None):
		target.applicable_generation = app_gen
	if target.name and not str(target.name).startswith("new-"):
		updates = {"service_package": pkg.name}
		if app_model:
			updates["applicable_model"] = target.applicable_model
		if app_gen:
			updates["applicable_generation"] = target.applicable_generation
		frappe.db.set_value("Repair Order Service", target.name, updates, update_modified=False)

	return {
		"status": "success",
		"package_name": pkg.name,
		"message": _("Service Package '{0}' created successfully!").format(pkg.name),
	}


def fetch_service_package_details(service_package: str, side: Optional[str] = None) -> Dict[str, Any]:
	"""Return package info and its parts list with batched stock lookup."""
	from ism.api.parts import format_slot_label, get_items_available_stock_batch
	from ism.utils.tesla_manual import (
		detect_service_side,
		get_category_for_correction_code,
		parse_tesla_manual_url,
		swap_side_in_title,
	)

	frappe.has_permission("Service Package", "read", throw=True)
	if not service_package:
		return {}
	if not isinstance(service_package, str):
		frappe.throw(_("service_package must be a string."), frappe.ValidationError)
	if side is not None and not isinstance(side, str):
		frappe.throw(_("side must be a string."), frappe.ValidationError)

	pkg = frappe.get_doc("Service Package", service_package)
	pkg.check_permission("read")
	default_wh = get_default_warehouse()
	default_rate = _get_default_labor_rate()

	is_symm = cint(getattr(pkg, "is_symmetrical", 0))
	rh_code = getattr(pkg, "rh_correction_code", None)
	target_side = str(side or "").strip().upper()

	title = pkg.package_name
	code = getattr(pkg, "correction_code", None)
	pos = "None"
	if is_symm:
		pos = "RH" if target_side == "RH" else "LH"
		base_side = detect_service_side(pkg.package_name, code, rh_code)
		if pos == "RH":
			title = swap_side_in_title(pkg.package_name, "RH") if base_side == "LH" else pkg.package_name
			if rh_code:
				code = rh_code
		elif pos == "LH":
			title = swap_side_in_title(pkg.package_name, "LH") if base_side == "RH" else pkg.package_name
			if getattr(pkg, "correction_code", None):
				code = pkg.correction_code

	matching_rows = []
	item_codes = []
	for row in pkg.items:
		row_side = getattr(row, "side", None) or "Both"
		if not is_symm or target_side not in ("LH", "RH") or row_side in ("Both", target_side):
			matching_rows.append(row)
			if row.item_code:
				item_codes.append(row.item_code)

	stock_map = get_items_available_stock_batch(item_codes, default_wh) if item_codes else {}

	slots_seen: set[int] = set()
	parts = []
	unassigned_parts = []
	for row in matching_rows:
		row_side = getattr(row, "side", None) or "Both"
		s_num = cint(getattr(row, "slot_number", None))

		slot = format_slot_label(s_num)
		is_def = cint(getattr(row, "is_default", 1))
		item_doc = frappe.get_cached_doc("Item", row.item_code)
		qty = flt(row.qty) or 1.0
		part_source = getattr(item_doc, "part_source", "OEM") or "OEM"
		if _is_customer_supplied_part(part_source):
			part_source = "Customer Supplied"
			rate = 0.0
		else:
			rate = flt(row.rate) if row.rate is not None else flt(item_doc.standard_rate)
		stock_qty = flt(stock_map.get(row.item_code, {}).get("actual_qty", 0.0))

		part_info = {
			"slot_number": s_num,
			"slot_label": slot,
			"item_code": row.item_code,
			"item_name": item_doc.item_name,
			"part_source": part_source,
			"part_condition": getattr(item_doc, "part_condition", "New") or "New",
			"oem_part_number": getattr(item_doc, "oem_part_number", "") or "",
			"warranty_period": (
				getattr(item_doc, "warranty_period", "12 Months / 20,000 km") or "12 Months / 20,000 km"
			),
			"qty": qty,
			"uom": getattr(row, "uom", None) or item_doc.stock_uom or "Nos",
			"rate": rate,
			"amount": flt(qty * rate, 2),
			"warehouse": default_wh,
			"side": row_side,
			"stock_qty": stock_qty,
		}

		if s_num == 0:
			unassigned_parts.append(part_info)
			continue
		if s_num in slots_seen and not is_def:
			continue
		if s_num in slots_seen and is_def:
			parts = [p for p in parts if p.get("slot_number") != s_num]

		parts.append(part_info)
		slots_seen.add(s_num)

	labor_hours = flt(pkg.standard_labor_hours)
	is_flat = cint(pkg.is_flat_rate)
	if is_flat:
		hourly_rate = flt(pkg.hourly_rate)
		service_rate = flt(pkg.service_rate, 2)
	else:
		hourly_rate = flt(pkg.hourly_rate) or default_rate
		service_rate = flt(pkg.service_rate) if flt(pkg.service_rate) else flt(labor_hours * hourly_rate, 2)

	pkg_cat = getattr(pkg, "category", None)
	if not pkg_cat and getattr(pkg, "correction_code", None):
		try:
			cat, _subcat = get_category_for_correction_code(pkg.correction_code)
			if cat:
				pkg_cat = cat
		except Exception:
			pass

	app_model = getattr(pkg, "applicable_model", None)
	app_gen = getattr(pkg, "applicable_generation", None)
	if (not app_model or not app_gen) and getattr(pkg, "tesla_manual_url", None):
		try:
			u_meta = parse_tesla_manual_url(pkg.tesla_manual_url)
			if not app_model:
				app_model = u_meta.get("applicable_model") or ""
			if not app_gen:
				app_gen = u_meta.get("applicable_generation") or u_meta.get("matched_generation") or ""
		except Exception:
			pass

	from ism.utils.tesla_manual import resolve_generation_entries

	compat_rows = resolve_generation_entries(
		app_gen or "",
		model=app_model or "",
		manual_url=getattr(pkg, "tesla_manual_url", None) or "",
	)

	pkg_caps = _extract_package_capabilities(pkg)
	return {
		"package_name": title,
		"applicable_model": app_model or "",
		"applicable_generation": app_gen or "",
		"generation_entries": compat_rows,
		"correction_code": code,
		"service_position": pos,
		"is_symmetrical": is_symm,
		"rh_correction_code": rh_code,
		"frt": getattr(pkg, "frt", None) or labor_hours,
		"tesla_manual_url": getattr(pkg, "tesla_manual_url", None),
		"category": pkg_cat or "Maintenance",
		"description": "",
		"is_flat_rate": is_flat,
		"required_capabilities": pkg_caps,
		"required_capabilities_json": format_capabilities_json(pkg_caps),
		"standard_labor_hours": labor_hours,
		"labor_hours": labor_hours,
		"hourly_rate": hourly_rate,
		"service_rate": service_rate,
		"parts": parts,
		"unassigned_parts": unassigned_parts,
		"parts_total": sum(p["amount"] for p in parts),
	}
