# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from __future__ import annotations

import json
import re
from typing import Any

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

from ism.ism.doctype.service_bay.service_bay import _normalize_capabilities_json_field
from ism.ism.doctype.service_package_item.service_package_item import normalize_package_item_slot_and_side
from ism.utils.tesla_manual import (
	get_mobile_capability_from_manifest,
	parse_tesla_manual_url,
	resolve_generation_entries,
	strip_correction_code_prefix,
)


def _format_scoped_package_name(base: str, scope: str = "") -> str:
	"""Format a unique Service Package doc name up to Frappe's 140-char limit."""
	clean_base = (base or "").strip() or "Service Package"
	clean_scope = (scope or "").strip()
	if not clean_scope:
		return clean_base[:140]
	suffix = f" [{clean_scope}]"
	if len(suffix) >= 130:
		suffix = f" [{clean_scope[:60]}]"
	max_base = max(1, 140 - len(suffix))
	return f"{clean_base[:max_base].strip()}{suffix}"[:140]


class ServicePackage(Document):
	@property
	def frt(self) -> float:
		return flt(self.standard_labor_hours)

	@frt.setter
	def frt(self, val: Any) -> None:
		self.standard_labor_hours = flt(val)

	def autoname(self) -> None:
		self.format_package_name()
		self._infer_model_and_generation_from_manual()
		base = (self.package_name or "").strip() or (self.correction_code or "Service Package").strip()
		if not frappe.db.exists("Service Package", base[:140]):
			self.name = base[:140]
			return

		scope = (
			getattr(self, "applicable_generation", None)
			or getattr(self, "applicable_model", None)
			or ""
		).strip()
		candidate = _format_scoped_package_name(base, scope)
		if not frappe.db.exists("Service Package", candidate):
			self.name = candidate
			return

		idx = 2
		while True:
			numbered = _format_scoped_package_name(base, f"{scope} #{idx}" if scope else f"#{idx}")
			if not frappe.db.exists("Service Package", numbered):
				self.name = numbered
				return
			idx += 1

	def before_insert(self) -> None:
		self.format_package_name()
		self._infer_model_and_generation_from_manual()

	def validate(self) -> None:
		self.format_package_name()
		self._infer_model_and_generation_from_manual()
		self._validate_scoped_uniqueness()
		self._validate_pricing_and_items()
		self.required_capabilities_json = _normalize_capabilities_json_field(
			getattr(self, "required_capabilities_json", None),
			label=_("Required Capabilities (JSON)"),
		)

		if not self.is_flat_rate and flt(self.standard_labor_hours) and flt(self.hourly_rate):
			self.service_rate = flt(self.standard_labor_hours) * flt(self.hourly_rate)

		current_caps = self.get_required_capabilities()
		url_changed = hasattr(self, "has_value_changed") and self.has_value_changed("tesla_manual_url")
		needs_caps_from_manifest = (self.is_new() or url_changed) and not current_caps
		needs_symmetry_from_manifest = (
			not getattr(self, "rh_correction_code", None)
			or not getattr(self, "is_symmetrical", 0)
		)
		if getattr(self, "tesla_manual_url", None) and (needs_caps_from_manifest or needs_symmetry_from_manifest):
			try:
				dep_info = get_mobile_capability_from_manifest(
					self.tesla_manual_url,
					getattr(self, "doc_guid", None),
					getattr(self, "correction_code", None),
					allow_network=False,
				)
				if dep_info:
					if needs_caps_from_manifest:
						suggested = dep_info.get("suggested_equipment_tags") or []
						valid_caps = [
							tag
							for tag in suggested
							if tag and frappe.db.exists("Shop Capability", tag)
						]
						if valid_caps:
							self.required_capabilities_json = json.dumps(sorted(set(current_caps) | set(valid_caps)))
					if not getattr(self, "rh_correction_code", None) and dep_info.get("rh_correction_code"):
						self.rh_correction_code = dep_info["rh_correction_code"]
					if not getattr(self, "is_symmetrical", 0) and dep_info.get("is_symmetrical"):
						self.is_symmetrical = 1
			except Exception:
				frappe.log_error(
					message=frappe.get_traceback(),
					title="ServicePackage Manifest Lookup Error",
				)

		if not getattr(self, "is_symmetrical", 0) and self.package_name:
			if re.search(r"\bLH\b|\bRH\b|Left Hand|Right Hand", self.package_name, re.IGNORECASE):
				self.is_symmetrical = 1

		is_symm = getattr(self, "is_symmetrical", 0)
		for row in (self.items or []):
			normalize_package_item_slot_and_side(
				row,
				is_symmetrical=is_symm,
				enforce_package_symmetry=True,
			)

		self._validate_self_serve_catalog()
		self._validate_time_calibration_fields()

	def _validate_pricing_and_items(self) -> None:
		"""Reject negative labor/rate fields and non-positive child part quantities."""
		if flt(self.standard_labor_hours) < 0:
			frappe.throw(_("Standard Labor Hours cannot be negative."), frappe.ValidationError)
		if flt(self.hourly_rate) < 0:
			frappe.throw(_("Hourly Rate cannot be negative."), frappe.ValidationError)
		if flt(self.service_rate) < 0:
			frappe.throw(_("Service Rate cannot be negative."), frappe.ValidationError)

		for idx, row in enumerate(self.items or [], start=1):
			row_num = row.idx or idx
			if flt(getattr(row, "qty", 0)) <= 0:
				frappe.throw(
					_("Quantity must be greater than 0 at row #{0}.").format(row_num),
					frappe.ValidationError,
				)
			if flt(getattr(row, "rate", 0)) < 0:
				frappe.throw(
					_("Rate cannot be negative at row #{0}.").format(row_num),
					frappe.ValidationError,
				)

	def get_required_capabilities(self) -> list[str]:
		"""Return sorted deduplicated Shop Capability names required by this Service Package."""
		raw = getattr(self, "required_capabilities_json", None)
		if not raw:
			return []
		try:
			parsed = json.loads(raw) if isinstance(raw, str) else raw
		except (TypeError, ValueError):
			return []
		if not isinstance(parsed, list):
			return []
		return sorted({str(c).strip() for c in parsed if str(c or "").strip()})

	def get_generation_entries(self) -> list[dict[str, Any]]:
		"""Compute compatible Tesla generation entries in-memory from applicable_generation / model / URL."""
		return resolve_generation_entries(
			getattr(self, "applicable_generation", None) or "",
			model=getattr(self, "applicable_model", None) or "",
			manual_url=getattr(self, "tesla_manual_url", None) or "",
		)

	def _infer_model_and_generation_from_manual(self) -> None:
		"""Populate applicable_model and applicable_generation from tesla_manual_url when blank."""
		app_model = (getattr(self, "applicable_model", None) or "").strip()
		app_gen = (getattr(self, "applicable_generation", None) or "").strip()
		manual_url = (getattr(self, "tesla_manual_url", None) or "").strip()

		if not app_model and manual_url:
			url_meta = parse_tesla_manual_url(manual_url)
			if url_meta.get("applicable_model"):
				self.applicable_model = url_meta["applicable_model"]
				app_model = self.applicable_model

		if not app_gen and manual_url:
			entries = resolve_generation_entries("", model=app_model, manual_url=manual_url)
			if entries:
				self.applicable_generation = ", ".join(e["generation_name"] for e in entries)
				if not self.applicable_model:
					distinct_models = {e["applicable_model"] for e in entries if e.get("applicable_model")}
					if len(distinct_models) == 1:
						self.applicable_model = next(iter(distinct_models))
					elif len(distinct_models) > 1:
						self.applicable_model = "All Models"

	def _validate_self_serve_catalog(self) -> None:
		"""Normalize and validate self-serve booking catalog fields."""
		for fieldname in ("customer_title", "customer_summary"):
			val = getattr(self, fieldname, None)
			if isinstance(val, str):
				setattr(self, fieldname, val.strip())

		if flt(getattr(self, "customer_estimate_min", 0) or 0) < 0:
			frappe.throw(_("Customer Estimate Min cannot be negative."))
		if flt(getattr(self, "customer_estimate_max", 0) or 0) < 0:
			frappe.throw(_("Customer Estimate Max cannot be negative."))
		if cint(getattr(self, "self_serve_duration_minutes", 0) or 0) < 0:
			frappe.throw(_("Self-Serve Duration (Minutes) cannot be negative."))

		if cint(getattr(self, "allow_self_serve_booking", 0)) != 1:
			return

		mode = getattr(self, "customer_price_display_mode", None) or "Exact Price"
		est_min = flt(getattr(self, "customer_estimate_min", 0) or 0)
		est_max = flt(getattr(self, "customer_estimate_max", 0) or 0)
		if mode == "Estimate Range" and est_min > 0 and est_max > 0 and est_max < est_min:
			frappe.throw(_("Customer Estimate Max must be greater than or equal to Customer Estimate Min."))

		year_from = cint(getattr(self, "applicable_year_from", 0) or 0)
		year_to = cint(getattr(self, "applicable_year_to", 0) or 0)
		if year_from != 0 and not (2008 <= year_from <= 2100):
			frappe.throw(_("Applicable Year From must be between 2008 and 2100 (or 0 for no lower bound)."))
		if year_to != 0 and not (2008 <= year_to <= 2100):
			frappe.throw(_("Applicable Year To must be between 2008 and 2100 (or 0 for no upper bound)."))
		if year_from != 0 and year_to != 0 and year_from > year_to:
			frappe.throw(_("Applicable Year From cannot be greater than Applicable Year To."))

	def _validate_time_calibration_fields(self) -> None:
		"""Normalize and guard operational Time Calibration fields without affecting billing FRT."""
		if isinstance(getattr(self, "overlap_group", None), str):
			self.overlap_group = self.overlap_group.strip().upper() or None
		if flt(getattr(self, "calibrated_median_minutes", 0) or 0) < 0:
			frappe.throw(_("Calibrated Median (Minutes) cannot be negative."))
		if flt(getattr(self, "calibrated_sigma", 0) or 0) < 0:
			frappe.throw(_("Calibrated Sigma cannot be negative."))

	def _validate_scoped_uniqueness(self) -> None:
		"""Allow identical package titles across distinct vehicle models or generations, reject exact duplicates."""
		pkg_name = (self.package_name or "").strip()
		if not pkg_name:
			return

		app_model = (getattr(self, "applicable_model", None) or "").strip()
		app_gen = (getattr(self, "applicable_generation", None) or "").strip()

		duplicates = frappe.db.get_all(
			"Service Package",
			filters={
				"package_name": pkg_name,
				"name": ["!=", self.name or ""],
			},
			fields=["name", "applicable_model", "applicable_generation"],
		)
		for row in duplicates:
			other_model = (row.applicable_model or "").strip()
			other_gen = (row.applicable_generation or "").strip()
			if other_model == app_model and other_gen == app_gen:
				frappe.throw(
					_(
						"A Service Package named '{0}' already exists for model '{1}' and generation '{2}'."
					).format(pkg_name, app_model or "Any", app_gen or "Any"),
					frappe.DuplicateEntryError,
				)

	def format_package_name(self) -> None:
		"""Ensure correction code is not included in package_name / service title."""
		if self.package_name:
			self.package_name = strip_correction_code_prefix(self.package_name, self.correction_code)
