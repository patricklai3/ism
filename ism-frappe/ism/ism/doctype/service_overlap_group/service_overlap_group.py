# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt

from ism.scheduling.calibration_runtime import (
	ALPHA_CLAMP_MAX,
	MANUAL_ALPHA_CLAMP_MAX,
	MANUAL_ALPHA_CLAMP_MIN,
)


def compute_effective_overlap_factor(calibrated: float | None, manual: float | None) -> float:
	"""Return manual override if > 0, otherwise calibrated overlap factor (default 1.0)."""
	m = flt(manual)
	if m > 0:
		return flt(m, 3)
	c = flt(calibrated)
	return flt(c if c > 0 else ALPHA_CLAMP_MAX, 3)


class ServiceOverlapGroup(Document):
	@property
	def effective_overlap_factor(self) -> float:
		return compute_effective_overlap_factor(
			getattr(self, "calibrated_overlap_factor", None),
			getattr(self, "manual_overlap_factor", None),
		)

	def before_naming(self) -> None:
		self._normalize_fields()

	def validate(self) -> None:
		self._normalize_fields()
		self._validate_overlap_factors()

	def _normalize_fields(self) -> None:
		if self.group_code:
			self.group_code = str(self.group_code).strip().upper()
		if self.group_label:
			self.group_label = str(self.group_label).strip()
		elif self.group_code:
			self.group_label = self.group_code

	def _validate_overlap_factors(self) -> None:
		calibrated = flt(self.calibrated_overlap_factor)
		if calibrated <= 0:
			self.calibrated_overlap_factor = ALPHA_CLAMP_MAX

		manual = flt(self.manual_overlap_factor)
		if self.manual_overlap_factor is not None and manual != 0:
			if manual < MANUAL_ALPHA_CLAMP_MIN or manual > MANUAL_ALPHA_CLAMP_MAX:
				frappe.throw(
					_(
						"Manual Overlap Factor must be between {0:.2f} and {1:.2f} (or 0 to use calibrated factor)."
					).format(MANUAL_ALPHA_CLAMP_MIN, MANUAL_ALPHA_CLAMP_MAX),
					frappe.ValidationError,
				)
