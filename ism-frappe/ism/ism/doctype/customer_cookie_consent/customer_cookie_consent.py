# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class CustomerCookieConsent(Document):
	def validate(self):
		self.essential = 1

	def before_save(self):
		if not self.is_new() and not getattr(self.flags, "ignore_immutable", False):
			frappe.throw(
				_("Customer Cookie Consent records are append-only and cannot be modified."),
				frappe.ValidationError,
			)
