# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Lightweight read-only runtime helpers for calibrated Service Package durations & overlap discounts.

Statistical calibration itself lives in `ism-agent-os`; Frappe only stores minimal inputs and the
three written-back runtime scheduling parameters (`calibrated_median_minutes`, `calibrated_sigma`,
`calibrated_overlap_factor`).
"""

from __future__ import annotations

from typing import Any, Sequence, TypedDict

import frappe
from frappe.utils import cint, flt

from ism.utils.tesla.catalog import _get_categories_dict, get_category_for_correction_code

SIGMA_CLAMP_MIN = 0.10
SIGMA_CLAMP_MAX = 0.80

ALPHA_CLAMP_MIN = 0.35
ALPHA_CLAMP_MAX = 1.00

MANUAL_ALPHA_CLAMP_MIN = 0.25
MANUAL_ALPHA_CLAMP_MAX = 1.00

DIAGNOSTIC_CORRECTION_PREFIX = "00"


class CalibratedPackageParams(TypedDict):
	median_minutes: float
	sigma: float
	is_calibrated: bool
	overlap_group: str | None


class OperationWithMeta(TypedDict, total=False):
	flat_rate_minutes: float
	sigma: float
	service_package: str | None
	correction_code: str | None
	overlap_group: str | None
	service_position: str | None
	applied_overlap_factor: float


def _get_attr(obj: Any, field: str, default: Any = None) -> Any:
	if obj is None:
		return default
	if isinstance(obj, dict):
		return obj.get(field, default)
	return getattr(obj, field, default)


def is_diagnostic_service(service_row: Any, package_doc: Any = None) -> bool:
	"""Return True if a service row / package should be treated as diagnostic or excluded.

	Checks:
	1. Explicit `exclude_from_time_calibration` flag on package_doc or service_row.
	2. Tesla `00xx` diagnostic/inspection correction code prefix.
	3. `"diagnostic"` substring in service_title or package_name (case-insensitive).
	"""
	if cint(_get_attr(package_doc, "exclude_from_time_calibration", 0)) == 1:
		return True
	if cint(_get_attr(service_row, "exclude_from_time_calibration", 0)) == 1:
		return True

	code = str(
		_get_attr(service_row, "correction_code", "")
		or _get_attr(package_doc, "correction_code", "")
		or ""
	).strip()
	if code.startswith(DIAGNOSTIC_CORRECTION_PREFIX):
		return True

	for candidate in (
		_get_attr(service_row, "service_title", ""),
		_get_attr(service_row, "package_name", ""),
		_get_attr(package_doc, "package_name", ""),
	):
		if candidate and "diagnostic" in str(candidate).lower():
			return True

	return False


def derive_overlap_group_info(
	correction_code: str | None,
	explicit_overlap_group: str | None = None,
) -> tuple[str | None, str | None, bool]:
	"""Derive `(group_code, group_label, is_auto_derived)` for a service/package.

	- Explicit `explicit_overlap_group` takes precedence (`is_auto_derived=False`).
	- Otherwise derives the 4-digit Tesla subcategory prefix from `correction_code`
	  using `tesla_service_categories.json` (`is_auto_derived=True`).
	- Returns `(None, None, True)` when neither an explicit group nor a valid 4-char code exists.
	"""
	explicit = str(explicit_overlap_group or "").strip().upper()
	if explicit:
		subcats = (_get_categories_dict() or {}).get("subcategories", {})
		label = subcats.get(explicit) or explicit
		return (explicit, label, False)

	code = str(correction_code or "").strip()
	if len(code) < 4:
		return (None, None, True)

	prefix4 = code[:4].upper()
	category, subcategory = get_category_for_correction_code(code)
	if subcategory:
		return (prefix4, subcategory, True)

	if prefix4.isdigit():
		label = f"{category} ({prefix4})" if category else prefix4
		return (prefix4, label, True)

	return (None, None, True)


def resolve_package_calibrated_params(
	package_doc: Any,
	*,
	default_sigma: float,
) -> CalibratedPackageParams:
	"""Resolve operational `(median_minutes, sigma, is_calibrated, overlap_group)` for a Service Package.

	Returns calibrated metrics whenever `calibrated_median_minutes > 0` and
	`not exclude_from_time_calibration`. Falls back to `standard_labor_hours` (FRT) otherwise.
	"""
	explicit_group = _get_attr(package_doc, "overlap_group")
	correction_code = _get_attr(package_doc, "correction_code")
	group_code, _, _ = derive_overlap_group_info(correction_code, explicit_group)

	frt_hours = flt(_get_attr(package_doc, "standard_labor_hours", 0))
	frt_minutes = frt_hours * 60.0 if frt_hours > 0 else 0.0

	if (
		cint(_get_attr(package_doc, "exclude_from_time_calibration", 0)) != 1
		and flt(_get_attr(package_doc, "calibrated_median_minutes", 0)) > 0
	):
		cal_median = flt(_get_attr(package_doc, "calibrated_median_minutes", 0))
		cal_sigma = flt(_get_attr(package_doc, "calibrated_sigma", 0))
		sigma = cal_sigma if SIGMA_CLAMP_MIN <= cal_sigma <= SIGMA_CLAMP_MAX else default_sigma
		return CalibratedPackageParams(
			median_minutes=cal_median,
			sigma=sigma,
			is_calibrated=True,
			overlap_group=group_code,
		)

	return CalibratedPackageParams(
		median_minutes=frt_minutes,
		sigma=default_sigma,
		is_calibrated=False,
		overlap_group=group_code,
	)


def get_effective_overlap_factors(group_codes: Sequence[str]) -> dict[str, float]:
	"""Return effective overlap factor (`manual_overlap_factor or calibrated_overlap_factor or 1.0`) per group."""
	cleaned = sorted({str(c or "").strip().upper() for c in (group_codes or ()) if str(c or "").strip()})
	if not cleaned:
		return {}

	factors: dict[str, float] = {code: ALPHA_CLAMP_MAX for code in cleaned}
	if not frappe.db.exists("DocType", "Service Overlap Group"):
		return factors

	rows = frappe.get_all(
		"Service Overlap Group",
		filters={"name": ["in", cleaned]},
		fields=[
			"name",
			"manual_overlap_factor",
			"calibrated_overlap_factor",
			"effective_overlap_factor",
		],
	)
	for row in rows:
		code = str(row.get("name") or "").strip().upper()
		if not code:
			continue
		manual = flt(row.get("manual_overlap_factor"))
		calibrated = flt(row.get("calibrated_overlap_factor"))
		effective = flt(row.get("effective_overlap_factor"))

		if MANUAL_ALPHA_CLAMP_MIN <= manual <= MANUAL_ALPHA_CLAMP_MAX:
			factors[code] = manual
		elif ALPHA_CLAMP_MIN <= effective <= ALPHA_CLAMP_MAX:
			factors[code] = effective
		elif ALPHA_CLAMP_MIN <= calibrated <= ALPHA_CLAMP_MAX:
			factors[code] = calibrated
		else:
			factors[code] = ALPHA_CLAMP_MAX

	return factors


def apply_overlap_discounts_to_operations(
	operations: Sequence[OperationWithMeta],
	*,
	overlap_factors: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
	"""Apply same-corner `(overlap_group, service_position)` overlap discounts to operations.

	Within each bucket of size >= 2 sharing the same `(overlap_group, service_position)`,
	the longest operation retains `1.0 * flat_rate_minutes` and every additional operation
	is multiplied by `effective_overlap_factor` (default `1.0`). Operations without an
	`overlap_group` are left untouched.
	"""
	if not operations:
		return []

	result = [dict(op) for op in operations]
	buckets: dict[tuple[str, str], list[int]] = {}
	group_codes: set[str] = set()

	for idx, op in enumerate(result):
		raw_group = op.get("overlap_group")
		if not raw_group and op.get("correction_code"):
			raw_group, _, _ = derive_overlap_group_info(op.get("correction_code"), None)
		group = str(raw_group or "").strip().upper()
		if not group:
			continue
		pos = str(op.get("service_position") or "None").strip() or "None"
		buckets.setdefault((group, pos), []).append(idx)
		group_codes.add(group)

	factors: dict[str, float] = {}
	if overlap_factors is not None:
		factors = {str(k).strip().upper(): flt(v) for k, v in overlap_factors.items()}
	elif group_codes:
		factors = get_effective_overlap_factors(sorted(group_codes))

	for (group, _pos), indices in buckets.items():
		if len(indices) < 2:
			result[indices[0]]["applied_overlap_factor"] = 1.0
			continue

		alpha = flt(factors.get(group, ALPHA_CLAMP_MAX))
		if alpha <= 0 or alpha > ALPHA_CLAMP_MAX:
			alpha = ALPHA_CLAMP_MAX

		# Longest job in bucket is primary (1.0x); tie-break by original order.
		primary_idx = max(indices, key=lambda i: (flt(result[i].get("flat_rate_minutes", 0)), -i))
		for i in indices:
			if i == primary_idx:
				result[i]["applied_overlap_factor"] = 1.0
			else:
				result[i]["applied_overlap_factor"] = alpha
				result[i]["flat_rate_minutes"] = flt(result[i].get("flat_rate_minutes", 0)) * alpha

	return result
