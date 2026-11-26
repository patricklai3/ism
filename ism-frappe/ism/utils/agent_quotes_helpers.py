# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, flt

from ism.api._validation import (
	coerce_bool,
	escape_like,
	optional_flt,
	optional_str,
	parse_json_arg,
)
from ism.ism.doctype.repair_order.repair_order import build_service_package_row_fields

_SERVICE_TITLE_ALIASES: tuple[str, ...] = (
	"service_title",
	"title",
	"name",
	"service_name",
	"service",
	"operation",
)
_SERVICE_HOURS_ALIASES: tuple[str, ...] = (
	"labor_hours",
	"custom_frt",
	"hours",
	"frt",
)


def _resolve_and_validate_parts(raw_parts: Any) -> list[dict[str, Any]]:
	"""Validate part item_codes against Item master (resolving part_number aliases when unambiguous)."""
	frappe.has_permission("Item", "read", throw=True)
	parsed = parse_json_arg(raw_parts, [], label="parts") if isinstance(raw_parts, str) else raw_parts
	if not parsed:
		return []
	if isinstance(parsed, dict):
		parsed = [parsed]
	if not isinstance(parsed, list):
		frappe.throw(_("Service parts must be a list of part dicts."), frappe.ValidationError)

	resolved: list[dict[str, Any]] = []
	for entry in parsed:
		if not isinstance(entry, dict):
			frappe.throw(_("Each service part entry must be a dict."), frappe.ValidationError)
		part = dict(entry)
		code = str(part.get("item_code") or "").strip()
		if not code:
			frappe.throw(_("Each part entry must include 'item_code'."), frappe.ValidationError)
		if not frappe.db.exists("Item", code):
			matched = frappe.get_list("Item", filters={"oem_part_number": code}, pluck="name", limit=2)
			if not matched:
				escaped_code = escape_like(code.upper())
				matched = frappe.get_list(
					"Item",
					filters={"name": ["like", f"%-{escaped_code}-%"]},
					pluck="name",
					limit=2,
				)
			if len(matched) == 1:
				part["item_code"] = matched[0]
			elif len(matched) > 1:
				frappe.throw(
					_("Multiple Items match part number '{0}': {1}. Specify exact item_code.").format(
						code, ", ".join(matched)
					),
					frappe.ValidationError,
				)
			else:
				frappe.throw(
					_("Item '{0}' does not exist in catalog. Ingest or create it first.").format(code),
					frappe.ValidationError,
				)
		item_doc = frappe.get_cached_doc("Item", part["item_code"])
		item_doc.check_permission("read")

		qty = optional_flt(part.get("qty"), "Part Qty", positive=True, default=1.0)
		raw_rate = optional_flt(part.get("rate"), "Part Rate", non_negative=True, default=None)
		if "amount" in part:
			optional_flt(part.get("amount"), "Part Amount", non_negative=True, default=None)

		if not str(part.get("item_name") or "").strip():
			part["item_name"] = getattr(item_doc, "item_name", None) or part["item_code"]

		raw_source = optional_str(part.get("part_source"), "Part Source")
		if not raw_source:
			raw_source = str(getattr(item_doc, "part_source", None) or "").strip() or "OEM"
		part["part_source"] = raw_source

		if raw_source == "Customer Supplied":
			rate = 0.0
			amount = 0.0
		else:
			rate = flt(raw_rate, 2) if raw_rate is not None else flt(getattr(item_doc, "standard_rate", 0.0) or 0.0, 2)
			amount = flt(qty * rate, 2)

		part["qty"] = qty
		part["rate"] = rate
		part["amount"] = amount
		resolved.append(part)
	return resolved


def _resolve_service_package_name(
	raw_name: str | None,
	vehicle_doc: Any = None,
) -> str | None:
	if not raw_name or not isinstance(raw_name, str):
		return None
	cleaned = raw_name.strip()
	if not cleaned:
		return None
	exact_name = frappe.db.get_value("Service Package", {"name": cleaned}, "name")
	candidates = frappe.db.get_all(
		"Service Package",
		filters={"package_name": cleaned},
		fields=[
			"name",
			"applicable_model",
			"applicable_generation",
			"applicable_year_from",
			"applicable_year_to",
		],
	)
	if exact_name and (not vehicle_doc or len(candidates) <= 1):
		return exact_name
	if not candidates:
		return exact_name
	if len(candidates) == 1:
		return candidates[0]["name"]

	if vehicle_doc is not None:
		from ism.scheduling.bookable_catalog import is_package_eligible_for_vehicle

		v_model = getattr(vehicle_doc, "model", None) or (vehicle_doc.get("model") if isinstance(vehicle_doc, dict) else None)
		v_year = getattr(vehicle_doc, "model_year", None) or (vehicle_doc.get("model_year") if isinstance(vehicle_doc, dict) else None)
		v_gen = getattr(vehicle_doc, "vehicle_generation", None) or (vehicle_doc.get("vehicle_generation") if isinstance(vehicle_doc, dict) else None)
		v_month = getattr(vehicle_doc, "manufactured_month", None) or (vehicle_doc.get("manufactured_month") if isinstance(vehicle_doc, dict) else None)

		pkg_names = [c["name"] for c in candidates]
		compat_by_parent: dict[str, list[dict[str, Any]]] = {}
		for crow in frappe.get_all(
			"Service Package Generation",
			filters={"parenttype": "Service Package", "parent": ["in", pkg_names]},
			fields=["parent", "applicable_model", "generation_name", "year_from", "month_from", "year_to", "month_to"],
		):
			compat_by_parent.setdefault(crow["parent"], []).append(crow)

		best_score = -1
		best_name = None
		for cand in candidates:
			cand_with_compat = dict(cand, generation_compatibility=compat_by_parent.get(cand["name"], []))
			if not is_package_eligible_for_vehicle(
				cand_with_compat,
				vehicle_model=v_model,
				vehicle_year=cint(v_year) or None,
				vehicle_generation=v_gen,
				manufactured_month=v_month,
			):
				continue
			c_model = (cand.get("applicable_model") or "").strip()
			c_gen = (cand.get("applicable_generation") or "").strip()
			score = 1
			if c_model and v_model and c_model == v_model:
				score += 2
			if c_gen:
				score += 4
			if v_gen and c_gen == v_gen:
				score += 8
			if score > best_score:
				best_score = score
				best_name = cand["name"]
		if best_name:
			return best_name

	return exact_name or candidates[0]["name"]


def _first_present(mapping: dict[str, Any], keys: tuple[str, ...], *, strip_str: bool = False) -> Any:
	for key in keys:
		val = mapping.get(key)
		if isinstance(val, str):
			if strip_str:
				val = val.strip()
			if not val.strip():
				continue
		if val is not None:
			return val
	return None


def _coerce_service_list(raw_services: Any, label: str = "services") -> list[Any]:
	"""Parse services/add_services into a list, handling single dicts cleanly and throwing on invalid JSON."""
	if raw_services is None:
		return []
	if isinstance(raw_services, list):
		return raw_services
	if isinstance(raw_services, dict):
		return [raw_services]
	if isinstance(raw_services, str):
		stripped = raw_services.strip()
		if not stripped:
			return []
		parsed = parse_json_arg(stripped, [], label=label)
		if isinstance(parsed, list):
			return parsed
		if isinstance(parsed, dict):
			return [parsed]
		if isinstance(parsed, str):
			return [{"service_title": parsed}]
		frappe.throw(_("{0} must be a list of service specifications.").format(label), frappe.ValidationError)
	frappe.throw(_("{0} must be a list of service specifications.").format(label), frappe.ValidationError)


def _build_service_row(
	service_input: Any,
	default_labor_rate: float,
	company: str | None = None,
	vehicle_doc: Any = None,
) -> dict[str, Any] | None:
	"""Normalize a single service specification into a Repair Order Service row dict."""
	if isinstance(service_input, str):
		cleaned_input = service_input.strip()
		if not cleaned_input:
			return None
		pkg_name = _resolve_service_package_name(cleaned_input, vehicle_doc=vehicle_doc)
		if pkg_name:
			frappe.has_permission("Service Package", "read", doc=pkg_name, throw=True)
			pkg = frappe.get_doc("Service Package", pkg_name)
			return build_service_package_row_fields(
				pkg=pkg,
				company=company,
				default_labor_rate=default_labor_rate,
			)
		return {
			"service_title": cleaned_input,
			"labor_hours": 1.0,
			"labor_rate": default_labor_rate,
		}

	if not isinstance(service_input, dict):
		frappe.throw(_("Each service item must be a service name or dictionary."), frappe.ValidationError)

	explicit_title = _first_present(service_input, _SERVICE_TITLE_ALIASES, strip_str=True)
	explicit_hours = _first_present(service_input, _SERVICE_HOURS_ALIASES, strip_str=True)
	pkg_lookup = optional_str(service_input.get("service_package"), "Service Package") or explicit_title
	pkg_name = _resolve_service_package_name(pkg_lookup, vehicle_doc=vehicle_doc)

	if pkg_name:
		frappe.has_permission("Service Package", "read", doc=pkg_name, throw=True)
		pkg = frappe.get_doc("Service Package", pkg_name)
		s_data = build_service_package_row_fields(
			pkg=pkg,
			company=company,
			default_labor_rate=default_labor_rate,
		)
		if explicit_title:
			s_data["service_title"] = explicit_title
		if service_input.get("service_position") is not None:
			s_data["service_position"] = optional_str(service_input["service_position"], "Service Position") or "None"
		if service_input.get("correction_code") is not None:
			s_data["correction_code"] = optional_str(service_input["correction_code"], "Correction Code") or ""

		has_explicit_flat = "is_flat_rate" in service_input and service_input.get("is_flat_rate") is not None
		if has_explicit_flat:
			s_data["is_flat_rate"] = 1 if coerce_bool(service_input["is_flat_rate"]) else 0

		has_explicit_hours = explicit_hours is not None
		if has_explicit_hours:
			s_data["labor_hours"] = optional_flt(explicit_hours, "Labor Hours", non_negative=True, default=0.0)

		has_explicit_rate = service_input.get("labor_rate") is not None
		if has_explicit_rate:
			s_data["labor_rate"] = optional_flt(
				service_input["labor_rate"], "Labor Rate", non_negative=True, default=0.0
			)

		if has_explicit_hours or has_explicit_rate or (has_explicit_flat and not s_data.get("is_flat_rate")):
			if not cint(s_data.get("is_flat_rate")):
				s_data["labor_amount"] = flt(flt(s_data["labor_hours"]) * flt(s_data["labor_rate"]), 2)

		if service_input.get("parts"):
			validated_parts = _resolve_and_validate_parts(service_input["parts"])
			s_data["parts"] = json.dumps(validated_parts)
			s_data["parts_total"] = sum(
				flt(p.get("amount") if p.get("amount") is not None else flt(p.get("qty", 1)) * flt(p.get("rate", 0)), 2)
				for p in validated_parts
			)
		s_data["total_amount"] = flt(flt(s_data.get("labor_amount", 0)) + flt(s_data.get("parts_total", 0)), 2)
		return s_data

	hours_val = (
		optional_flt(explicit_hours, "Labor Hours", non_negative=True, default=1.0)
		if explicit_hours is not None
		else 1.0
	)
	explicit_rate = optional_flt(service_input.get("labor_rate"), "Labor Rate", non_negative=True, default=None)
	s_data: dict[str, Any] = {
		"service_title": str(explicit_title).strip() if explicit_title else "Service Operation",
		"service_package": None,
		"labor_hours": hours_val,
		"labor_rate": explicit_rate if explicit_rate is not None else default_labor_rate,
		"is_flat_rate": 1 if coerce_bool(service_input.get("is_flat_rate", 0)) else 0,
		"service_position": optional_str(service_input.get("service_position"), "Service Position") or "None",
	}
	if service_input.get("parts"):
		validated_parts = _resolve_and_validate_parts(service_input["parts"])
		s_data["parts"] = json.dumps(validated_parts)
	return s_data


def _parse_checkout_payments(payments: Any) -> list[dict[str, Any]] | None:
	"""Validate and normalize split-tender payments list for checkout_repair_order."""
	if payments is None or (isinstance(payments, str) and not payments.strip()):
		return None
	parsed = parse_json_arg(payments, None, label="payments") if isinstance(payments, str) else payments
	if not isinstance(parsed, list) or not parsed:
		frappe.throw(_("payments must be a non-empty list of payment tender objects."), frappe.ValidationError)
	normalized: list[dict[str, Any]] = []
	for idx, entry in enumerate(parsed, start=1):
		if not isinstance(entry, dict):
			frappe.throw(_("Each payments entry (#{0}) must be a dictionary.").format(idx), frappe.ValidationError)
		pm = optional_str(entry.get("payment_method"), f"payments[{idx}].payment_method")
		if not pm:
			frappe.throw(_("payments[{0}].payment_method is required.").format(idx), frappe.MandatoryError)
		amt = optional_flt(entry.get("amount"), f"payments[{idx}].amount", positive=True, default=None)
		if amt is None:
			frappe.throw(_("payments[{0}].amount must be a positive number.").format(idx), frappe.ValidationError)
		item: dict[str, Any] = {"payment_method": pm, "amount": flt(amt, 2)}
		ref = optional_str(entry.get("reference_no"), f"payments[{idx}].reference_no")
		if ref is not None:
			item["reference_no"] = ref
		normalized.append(item)
	return normalized


def _normalize_service_row_targets(
	service_row_id: str | list[str] | None,
	service_row_ids: str | list[str] | None,
) -> list[str]:
	raw = service_row_ids if service_row_ids is not None else service_row_id
	if raw is None:
		return []
	if isinstance(raw, list):
		return [str(r).strip() for r in raw if not isinstance(r, (dict, list, tuple, set, bool)) and str(r).strip()]
	if isinstance(raw, str):
		stripped = raw.strip()
		if not stripped:
			return []
		if stripped.startswith(("[", "{")):
			parsed = parse_json_arg(stripped, [], label="service_row_ids")
			if not isinstance(parsed, list):
				frappe.throw(_("service_row_ids JSON must be a list."), frappe.ValidationError)
			return [
				str(r).strip()
				for r in parsed
				if not isinstance(r, (dict, list, tuple, set, bool)) and str(r).strip()
			]
		return [part.strip() for part in stripped.split(",") if part.strip()]
	frappe.throw(_("service_row_ids must be a list or string."), frappe.ValidationError)
