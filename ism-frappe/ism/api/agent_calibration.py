# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Thin batched Agent API endpoints for off-server operational time calibration (ism-agent-os)."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple, Union

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, flt, get_url, now_datetime

from ism.api._validation import optional_int, optional_str, parse_json_arg
from ism.api.agent_serializers import build_agent_envelope
from ism.scheduling.calibration_runtime import (
	ALPHA_CLAMP_MAX,
	ALPHA_CLAMP_MIN,
	SIGMA_CLAMP_MAX,
	SIGMA_CLAMP_MIN,
	derive_overlap_group_info,
)
from ism.scheduling.estimation_light import DEFAULT_SIGMA, get_sigma_for_item
from ism.scheduling.time_utils import get_shop_settings, normalize_date, normalize_time
from ism.utils.tesla.catalog import get_category_for_correction_code

_MANAGER_ONLY_ROLES: frozenset[str] = frozenset({"System Manager", "ISM Manager"})
_DEFAULT_MAX_REPAIR_ORDERS = 1000
_MAX_REPAIR_ORDERS = 2500
_CHILD_TABLE_CHUNK_SIZE = 500
_COMPLETED_RO_STATUSES: Tuple[str, ...] = (
	"Work Completed",
	"Billed / Paid",
	"Closed / Released",
)
_SIGMA_KEYWORDS: Tuple[str, ...] = (
	"tire",
	"brake",
	"suspension",
	"electrical",
	"diagnostic",
	"body",
	"hvac",
	"drivetrain",
)


def _require_manager_only() -> None:
	user = getattr(frappe.session, "user", None)
	if not user or user == "Guest":
		frappe.throw(
			_("Manager permission is required for time calibration operations."),
			frappe.PermissionError,
		)
	if user == "Administrator":
		return
	roles = set(frappe.get_roles(user) or [])
	if not (roles & _MANAGER_ONLY_ROLES):
		frappe.throw(
			_("Manager permission is required for time calibration operations."),
			frappe.PermissionError,
		)


def _fmt_dt(val: Any) -> Optional[str]:
	if val is None or val == "":
		return None
	text = str(val).strip()
	return text or None


def _resolve_package_prior_sigma(pkg: Dict[str, Any], default_sigma: float) -> float:
	code = str(pkg.get("correction_code") or "").strip()
	if code:
		category, subcategory = get_category_for_correction_code(code)
		for candidate in (category, subcategory):
			if not candidate:
				continue
			sig = get_sigma_for_item(candidate, default_sigma=default_sigma)
			if sig != default_sigma:
				return float(sig)
			low = candidate.lower()
			for kw in _SIGMA_KEYWORDS:
				if kw in low:
					return float(get_sigma_for_item(kw, default_sigma=default_sigma))

	pkg_name = str(pkg.get("package_name") or "").lower()
	for kw in _SIGMA_KEYWORDS:
		if kw in pkg_name:
			return float(get_sigma_for_item(kw, default_sigma=default_sigma))

	return float(default_sigma)


def _parse_finite_float(value: Any, *, label: str) -> float:
	if isinstance(value, bool):
		frappe.throw(_("{0} cannot be a boolean.").format(label), frappe.ValidationError)
	try:
		num = float(value)
	except (ValueError, TypeError):
		frappe.throw(_("Invalid numeric value for {0}: {1}").format(label, value), frappe.ValidationError)
	if not math.isfinite(num):
		frappe.throw(_("{0} must be a finite number.").format(label), frappe.ValidationError)
	return num


def _iter_chunks(items: list[str], chunk_size: int = _CHILD_TABLE_CHUNK_SIZE):
	for idx in range(0, len(items), chunk_size):
		yield items[idx : idx + chunk_size]


@frappe.whitelist(methods=["GET"])
def get_time_calibration_inputs(
	since_date: str | None = None,
	lookback_days: int = 365,
	include_summary: Any = False,
	max_repair_orders: int | None = None,
) -> dict[str, Any]:
	"""Return batched completed ROs, services, time logs, packages, and overlap groups for Agent OS calibration."""
	_require_manager_only()

	ro_limit = (
		optional_int(
			max_repair_orders,
			"max_repair_orders",
			min_val=1,
			max_val=_MAX_REPAIR_ORDERS,
			default=_DEFAULT_MAX_REPAIR_ORDERS,
		)
		or _DEFAULT_MAX_REPAIR_ORDERS
	)

	now = now_datetime()
	clean_since = optional_str(since_date, "since_date")
	if clean_since:
		cutoff_str = f"{normalize_date(clean_since)} 00:00:00"
		effective_lookback = None
	else:
		days = max(1, min(3650, cint(lookback_days) or 365))
		cutoff_str = str(add_to_date(now, days=-days))
		effective_lookback = days

	# Settings snapshot (read-only defaults for prior sigma, labor rate, and shop hours)
	shop = get_shop_settings()
	default_sigma = DEFAULT_SIGMA
	default_labor_rate = 140.0
	if frappe.db.exists("DocType", "ISM Settings"):
		try:
			settings_doc = frappe.get_single("ISM Settings")
			raw_sigma = flt(getattr(settings_doc, "estimation_sigma", 0))
			if 0.05 <= raw_sigma <= 1.0:
				default_sigma = raw_sigma
			raw_rate = flt(getattr(settings_doc, "default_labor_rate", 0))
			if raw_rate > 0:
				default_labor_rate = raw_rate
		except Exception:
			pass

	holiday_dates: List[str] = []
	holiday_list = shop.get("holiday_list")
	if holiday_list and frappe.db.exists("DocType", "Holiday"):
		h_rows = frappe.get_all(
			"Holiday",
			filters={"parent": holiday_list},
			fields=["holiday_date"],
		)
		holiday_dates = sorted({str(r["holiday_date"]) for r in h_rows if r.get("holiday_date")})

	shop_hours = {
		"operating_hours_start": normalize_time(shop.get("operating_hours_start")) or "08:00:00",
		"operating_hours_end": normalize_time(shop.get("operating_hours_end")) or "17:00:00",
		"break_start": normalize_time(shop.get("break_start")),
		"break_end": normalize_time(shop.get("break_end")),
		"holiday_dates": holiday_dates,
	}

	# 1. Service Packages
	raw_packages = frappe.get_all(
		"Service Package",
		fields=[
			"name",
			"package_name",
			"correction_code",
			"standard_labor_hours",
			"overlap_group",
			"exclude_from_time_calibration",
			"calibrated_median_minutes",
			"calibrated_sigma",
			"is_symmetrical",
		],
		order_by="name asc",
		limit_page_length=0,
	)
	packages_out: List[Dict[str, Any]] = []
	pkg_map: Dict[str, Dict[str, Any]] = {}
	for p in raw_packages:
		grp_code, grp_label, _is_auto = derive_overlap_group_info(
			p.get("correction_code"),
			p.get("overlap_group"),
		)
		entry = {
			"name": p["name"],
			"package_name": p.get("package_name") or "",
			"correction_code": p.get("correction_code") or "",
			"standard_labor_hours": flt(p.get("standard_labor_hours")),
			"overlap_group": p.get("overlap_group") or None,
			"derived_overlap_group": grp_code,
			"derived_overlap_label": grp_label,
			"exclude_from_time_calibration": cint(p.get("exclude_from_time_calibration")),
			"calibrated_median_minutes": flt(p.get("calibrated_median_minutes")),
			"calibrated_sigma": flt(p.get("calibrated_sigma")),
			"is_symmetrical": cint(p.get("is_symmetrical")),
			"prior_sigma": round(_resolve_package_prior_sigma(p, default_sigma), 3),
		}
		packages_out.append(entry)
		pkg_map[p["name"]] = entry

	# 2. Service Overlap Groups
	overlap_groups_out: List[Dict[str, Any]] = []
	if frappe.db.exists("DocType", "Service Overlap Group"):
		raw_groups = frappe.get_all(
			"Service Overlap Group",
			fields=[
				"name",
				"group_code",
				"group_label",
				"manual_overlap_factor",
				"calibrated_overlap_factor",
				"effective_overlap_factor",
			],
			order_by="group_code asc",
			limit_page_length=0,
		)
		for g in raw_groups:
			overlap_groups_out.append(
				{
					"name": g["name"],
					"group_code": g.get("group_code") or g["name"],
					"group_label": g.get("group_label") or g["name"],
					"manual_overlap_factor": flt(g.get("manual_overlap_factor")),
					"calibrated_overlap_factor": flt(g.get("calibrated_overlap_factor")) or ALPHA_CLAMP_MAX,
					"effective_overlap_factor": flt(g.get("effective_overlap_factor")) or ALPHA_CLAMP_MAX,
				}
			)

	# 3. Completed Repair Orders + batched child tables
	ro_rows = frappe.get_all(
		"Repair Order",
		filters={
			"status": ["in", list(_COMPLETED_RO_STATUSES)],
			"modified": [">=", cutoff_str],
		},
		fields=[
			"name",
			"status",
			"creation",
			"modified",
			"vehicle",
			"picked_up_at",
			"parked_at",
			"total_bay_hours",
			"manual_parts_hold",
		],
		order_by="modified desc",
		limit_page_length=ro_limit + 1,
	)
	truncated = len(ro_rows) > ro_limit
	if truncated:
		ro_rows = ro_rows[:ro_limit]
	ro_names = [r["name"] for r in ro_rows]

	vehicle_map: dict[str, dict[str, Any]] = {}
	vehicle_names = sorted({r["vehicle"] for r in ro_rows if r.get("vehicle")})
	if vehicle_names and frappe.db.exists("DocType", "Repair Vehicle"):
		for veh_chunk in _iter_chunks(vehicle_names):
			veh_rows = frappe.get_all(
				"Repair Vehicle",
				filters={"name": ["in", veh_chunk]},
				fields=["name", "model", "vehicle_generation"],
				limit_page_length=0,
			)
			for v in veh_rows:
				vehicle_map[v["name"]] = v

	services_by_ro: dict[str, list[dict[str, Any]]] = {}
	logs_by_ro: dict[str, list[dict[str, Any]]] = {}
	approvals_by_ro: dict[str, list[dict[str, Any]]] = {}

	if ro_names:
		for ro_chunk in _iter_chunks(ro_names):
			svc_rows = frappe.get_all(
				"Repair Order Service",
				filters={"parent": ["in", ro_chunk], "parenttype": "Repair Order"},
				fields=[
					"name",
					"parent",
					"idx",
					"service_package",
					"service_title",
					"correction_code",
					"service_position",
					"labor_hours",
					"labor_amount",
					"status",
					"is_completed",
					"completed_at",
					"assigned_technician",
					"is_supplement",
					"authorized_at",
					"creation",
				],
				order_by="parent asc, idx asc",
				limit_page_length=0,
			)
			for s in svc_rows:
				pkg_meta = pkg_map.get(s.get("service_package") or "")
				explicit_group = pkg_meta.get("overlap_group") if pkg_meta else None
				corr_code = s.get("correction_code") or (pkg_meta.get("correction_code") if pkg_meta else None)
				grp_code, grp_label, _is_auto_derived = derive_overlap_group_info(corr_code, explicit_group)
				services_by_ro.setdefault(s["parent"], []).append(
					{
						"name": s["name"],
						"idx": cint(s.get("idx")),
						"service_package": s.get("service_package") or None,
						"service_title": s.get("service_title") or "",
						"correction_code": s.get("correction_code") or "",
						"service_position": s.get("service_position") or "None",
						"labor_hours": flt(s.get("labor_hours")),
						"labor_amount": flt(s.get("labor_amount")),
						"status": s.get("status") or "",
						"is_completed": cint(s.get("is_completed")),
						"completed_at": _fmt_dt(s.get("completed_at")),
						"assigned_technician": s.get("assigned_technician") or None,
						"is_supplement": cint(s.get("is_supplement")),
						"authorized_at": _fmt_dt(s.get("authorized_at")),
						"creation": _fmt_dt(s.get("creation")),
						"derived_overlap_group": grp_code,
						"derived_overlap_label": grp_label,
					}
				)

		for ro_chunk in _iter_chunks(ro_names):
			tl_rows = frappe.get_all(
				"Repair Order Time Log",
				filters={"parent": ["in", ro_chunk], "parenttype": "Repair Order"},
				fields=[
					"name",
					"parent",
					"idx",
					"technician",
					"actor_user",
					"session_status",
					"from_time",
					"to_time",
					"time_in_hours",
					"raw_hours",
					"deducted_overlap_hours",
					"spans_overnight",
					"needs_review",
					"exclude_from_calibration",
					"flag_reason",
					"notes",
				],
				order_by="parent asc, from_time asc, idx asc",
				limit_page_length=0,
			)
			for tl in tl_rows:
				logs_by_ro.setdefault(tl["parent"], []).append(
					{
						"name": tl["name"],
						"idx": cint(tl.get("idx")),
						"technician": tl.get("technician") or None,
						"actor_user": tl.get("actor_user") or None,
						"session_status": tl.get("session_status") or "Closed",
						"from_time": _fmt_dt(tl.get("from_time")),
						"to_time": _fmt_dt(tl.get("to_time")),
						"time_in_hours": flt(tl.get("time_in_hours")),
						"raw_hours": flt(tl.get("raw_hours")),
						"deducted_overlap_hours": flt(tl.get("deducted_overlap_hours")),
						"spans_overnight": cint(tl.get("spans_overnight")),
						"needs_review": cint(tl.get("needs_review")),
						"exclude_from_calibration": cint(tl.get("exclude_from_calibration")),
						"flag_reason": tl.get("flag_reason") or "",
						"notes": tl.get("notes") or "",
					}
				)

		if frappe.db.exists("DocType", "Repair Order Approval Log"):
			for ro_chunk in _iter_chunks(ro_names):
				appr_rows = frappe.get_all(
					"Repair Order Approval Log",
					filters={"parent": ["in", ro_chunk], "parenttype": "Repair Order"},
					fields=["parent", "approval_datetime"],
					order_by="parent asc, approval_datetime asc",
					limit_page_length=0,
				)
				for ap in appr_rows:
					approvals_by_ro.setdefault(ap["parent"], []).append(
						{"approval_datetime": _fmt_dt(ap.get("approval_datetime"))}
					)

	repair_orders_out: List[Dict[str, Any]] = []
	for ro in ro_rows:
		veh = vehicle_map.get(ro.get("vehicle") or "", {})
		repair_orders_out.append(
			{
				"name": ro["name"],
				"status": ro.get("status") or "",
				"creation": _fmt_dt(ro.get("creation")),
				"modified": _fmt_dt(ro.get("modified")),
				"vehicle": ro.get("vehicle") or None,
				"vehicle_model": veh.get("model") or "",
				"vehicle_generation": veh.get("vehicle_generation") or "",
				"picked_up_at": _fmt_dt(ro.get("picked_up_at")),
				"parked_at": _fmt_dt(ro.get("parked_at")),
				"total_bay_hours": flt(ro.get("total_bay_hours")),
				"manual_parts_hold": cint(ro.get("manual_parts_hold")),
				"services": services_by_ro.get(ro["name"], []),
				"time_logs": logs_by_ro.get(ro["name"], []),
				"approval_logs": approvals_by_ro.get(ro["name"], []),
			}
		)

	data = {
		"as_of": str(now),
		"cutoff": cutoff_str,
		"lookback_days": effective_lookback,
		"max_repair_orders": ro_limit,
		"truncated": truncated,
		"default_sigma": round(default_sigma, 3),
		"default_labor_rate": round(default_labor_rate, 2),
		"shop_hours": shop_hours,
		"counts": {
			"repair_orders": len(repair_orders_out),
			"service_packages": len(packages_out),
			"overlap_groups": len(overlap_groups_out),
		},
		"repair_orders": repair_orders_out,
		"service_packages": packages_out,
		"overlap_groups": overlap_groups_out,
	}

	return build_agent_envelope(
		success=True,
		urls={"desk": f"{get_url()}/app/service-package"},
		data=data,
		message=_("Fetched {0} completed ROs, {1} service packages, and {2} overlap groups.").format(
			len(repair_orders_out),
			len(packages_out),
			len(overlap_groups_out),
		),
		include_summary=include_summary,
		summary_builder=lambda: (
			f"### Time Calibration Inputs (since `{cutoff_str}`)\n"
			f"- **Completed ROs**: `{len(repair_orders_out)}`\n"
			f"- **Service Packages**: `{len(packages_out)}` | **Overlap Groups**: `{len(overlap_groups_out)}`"
		),
	)


@frappe.whitelist(methods=["POST"])
def apply_time_calibration(
	packages: Optional[Union[List[Dict[str, Any]], str]] = None,
	overlap_groups: Optional[Union[List[Dict[str, Any]], str]] = None,
	include_summary: Any = False,
) -> Dict[str, Any]:
	"""Atomically write Agent OS calibrated scheduling parameters back to Service Packages and Overlap Groups.

	Strictly updates only `calibrated_median_minutes` and `calibrated_sigma` on Service Package
	(never billing `standard_labor_hours`), and `calibrated_overlap_factor` / `effective_overlap_factor`
	on Service Overlap Group (preserving any `manual_overlap_factor`).
	"""
	_require_manager_only()
	frappe.has_permission("Service Package", "write", throw=True)
	if frappe.db.exists("DocType", "Service Overlap Group"):
		frappe.has_permission("Service Overlap Group", "write", throw=True)

	pkg_entries: List[Dict[str, Any]] = []
	if packages is not None and not (isinstance(packages, str) and not packages.strip()):
		parsed_pkgs = parse_json_arg(packages, label="packages")
		if not isinstance(parsed_pkgs, list):
			frappe.throw(_("`packages` must be a JSON array of objects."), frappe.ValidationError)
		pkg_entries = parsed_pkgs

	grp_entries: List[Dict[str, Any]] = []
	if overlap_groups is not None and not (isinstance(overlap_groups, str) and not overlap_groups.strip()):
		parsed_grps = parse_json_arg(overlap_groups, label="overlap_groups")
		if not isinstance(parsed_grps, list):
			frappe.throw(_("`overlap_groups` must be a JSON array of objects."), frappe.ValidationError)
		grp_entries = parsed_grps

	if not pkg_entries and not grp_entries:
		frappe.throw(
			_("Provide at least one entry in `packages` or `overlap_groups`."),
			frappe.ValidationError,
		)

	# Validate all entries upfront before any DB write
	validated_pkgs: List[Tuple[str, float, float]] = []
	seen_pkgs: set[str] = set()
	for idx, entry in enumerate(pkg_entries):
		if not isinstance(entry, dict):
			frappe.throw(_("packages[{0}] must be an object.").format(idx), frappe.ValidationError)
		pkg_name = str(entry.get("name") or entry.get("service_package") or "").strip()
		if not pkg_name:
			frappe.throw(_("packages[{0}].name is required.").format(idx), frappe.ValidationError)
		if pkg_name in seen_pkgs:
			frappe.throw(_("Duplicate Service Package '{0}' in packages payload.").format(pkg_name), frappe.ValidationError)
		seen_pkgs.add(pkg_name)

		median_min = _parse_finite_float(
			entry.get("calibrated_median_minutes"),
			label=f"packages[{idx}].calibrated_median_minutes",
		)
		if median_min < 0.0:
			frappe.throw(
				_("packages[{0}].calibrated_median_minutes cannot be negative.").format(idx),
				frappe.ValidationError,
			)

		sigma = _parse_finite_float(
			entry.get("calibrated_sigma", 0.0),
			label=f"packages[{idx}].calibrated_sigma",
		)
		if sigma != 0.0 and not (SIGMA_CLAMP_MIN <= sigma <= SIGMA_CLAMP_MAX):
			frappe.throw(
				_("packages[{0}].calibrated_sigma must be 0 or between {1:.2f} and {2:.2f}.").format(
					idx, SIGMA_CLAMP_MIN, SIGMA_CLAMP_MAX
				),
				frappe.ValidationError,
			)

		validated_pkgs.append((pkg_name, round(median_min, 1), round(sigma, 3)))

	if validated_pkgs:
		existing_pkgs = set(
			frappe.get_all(
				"Service Package",
				filters={"name": ["in", [pkg_name for pkg_name, _m, _s in validated_pkgs]]},
				pluck="name",
				ignore_permissions=True,
				limit_page_length=0,
			)
		)
		for pkg_name, _median_min, _sigma in validated_pkgs:
			if pkg_name not in existing_pkgs:
				frappe.throw(
					_("Service Package '{0}' does not exist.").format(pkg_name),
					frappe.DoesNotExistError,
				)

	validated_grps: List[Tuple[str, str, float]] = []
	seen_grps: set[str] = set()
	for idx, entry in enumerate(grp_entries):
		if not isinstance(entry, dict):
			frappe.throw(_("overlap_groups[{0}] must be an object.").format(idx), frappe.ValidationError)
		code = str(entry.get("group_code") or entry.get("name") or "").strip().upper()
		if not code:
			frappe.throw(_("overlap_groups[{0}].group_code is required.").format(idx), frappe.ValidationError)
		if code in seen_grps:
			frappe.throw(_("Duplicate overlap group '{0}' in payload.").format(code), frappe.ValidationError)
		seen_grps.add(code)

		factor = _parse_finite_float(
			entry.get("calibrated_overlap_factor"),
			label=f"overlap_groups[{idx}].calibrated_overlap_factor",
		)
		if not (ALPHA_CLAMP_MIN <= factor <= ALPHA_CLAMP_MAX):
			frappe.throw(
				_("overlap_groups[{0}].calibrated_overlap_factor must be between {1:.2f} and {2:.2f}.").format(
					idx, ALPHA_CLAMP_MIN, ALPHA_CLAMP_MAX
				),
				frappe.ValidationError,
			)
		label = str(entry.get("group_label") or "").strip() or code
		validated_grps.append((code, label, round(factor, 3)))

	# Lock existing overlap group rows in deterministic order and verify create permission before writes
	locked_manual_by_code: dict[str, float] = {}
	if validated_grps:
		target_codes = sorted({code for code, _label, _factor in validated_grps})
		locked_rows = frappe.db.sql(
			"""
			SELECT name, manual_overlap_factor
			FROM `tabService Overlap Group`
			WHERE name IN %s
			ORDER BY name ASC
			FOR UPDATE
			""",
			(tuple(target_codes),),
			as_dict=True,
		)
		locked_manual_by_code = {
			str(r["name"]): flt(r.get("manual_overlap_factor")) for r in locked_rows
		}
		if any(code not in locked_manual_by_code for code, _label, _factor in validated_grps):
			frappe.has_permission("Service Overlap Group", "create", throw=True)

	# Apply validated writes
	updated_packages: list[dict[str, Any]] = []
	for pkg_name, median_min, sigma in validated_pkgs:
		frappe.db.set_value(
			"Service Package",
			pkg_name,
			{
				"calibrated_median_minutes": median_min,
				"calibrated_sigma": sigma,
			},
			update_modified=False,
		)
		updated_packages.append(
			{
				"name": pkg_name,
				"calibrated_median_minutes": median_min,
				"calibrated_sigma": sigma,
			}
		)

	updated_overlap_groups: list[dict[str, Any]] = []
	for code, label, factor in validated_grps:
		if code in locked_manual_by_code:
			manual = locked_manual_by_code[code]
			effective = flt(manual, 3) if manual > 0 else factor
			frappe.db.set_value(
				"Service Overlap Group",
				code,
				{
					"calibrated_overlap_factor": factor,
					"effective_overlap_factor": effective,
				},
				update_modified=False,
			)
		else:
			doc = frappe.get_doc(
				{
					"doctype": "Service Overlap Group",
					"group_code": code,
					"group_label": label,
					"calibrated_overlap_factor": factor,
					"effective_overlap_factor": factor,
				}
			)
			try:
				doc.insert()
			except frappe.DuplicateEntryError:
				relocked = frappe.db.sql(
					"""
					SELECT manual_overlap_factor
					FROM `tabService Overlap Group`
					WHERE name = %s
					FOR UPDATE
					""",
					(code,),
					as_dict=True,
				)
				manual = flt(relocked[0].get("manual_overlap_factor")) if relocked else 0.0
				effective = flt(manual, 3) if manual > 0 else factor
				frappe.db.set_value(
					"Service Overlap Group",
					code,
					{
						"calibrated_overlap_factor": factor,
						"effective_overlap_factor": effective,
					},
					update_modified=False,
				)
			else:
				effective = flt(doc.effective_overlap_factor, 3)
				manual = flt(doc.manual_overlap_factor)

		updated_overlap_groups.append(
			{
				"group_code": code,
				"calibrated_overlap_factor": factor,
				"manual_overlap_factor": manual,
				"effective_overlap_factor": effective,
			}
		)

	return build_agent_envelope(
		success=True,
		urls={"desk": f"{get_url()}/app/service-package"},
		data={
			"updated_packages_count": len(updated_packages),
			"updated_overlap_groups_count": len(updated_overlap_groups),
			"updated_packages": updated_packages,
			"updated_overlap_groups": updated_overlap_groups,
		},
		message=_("Applied calibration to {0} service packages and {1} overlap groups.").format(
			len(updated_packages),
			len(updated_overlap_groups),
		),
		include_summary=include_summary,
		summary_builder=lambda: (
			f"### Time Calibration Applied\n"
			f"- **Service Packages Updated**: `{len(updated_packages)}`\n"
			f"- **Overlap Groups Updated**: `{len(updated_overlap_groups)}`"
		),
	)
