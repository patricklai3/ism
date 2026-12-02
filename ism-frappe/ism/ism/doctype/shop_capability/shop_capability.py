# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document

VALID_APPLIES_TO: tuple[str, ...] = ("Both", "Bay", "Technician")


class ShopCapability(Document):
	def validate(self) -> None:
		if self.capability_name:
			self.capability_name = self.capability_name.strip()
		if not self.capability_name:
			frappe.throw(_("Capability Name cannot be empty."), title=_("Validation Error"))

		applies_to = (self.applies_to or "Both").strip()
		if applies_to not in VALID_APPLIES_TO:
			frappe.throw(
				_("Applies To must be one of: {0}.").format(", ".join(VALID_APPLIES_TO)),
				title=_("Validation Error"),
			)
		self.applies_to = applies_to
