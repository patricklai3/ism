# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime

from ism.board.contracts import (
	ACTOR_TYPES,
	IMMUTABLE_EVENT_FIELDS,
	PAYLOAD_TYPES,
)


class ShopBoardEvent(Document):
	def before_insert(self):
		if not self.event_timestamp:
			self.event_timestamp = now_datetime()

		if isinstance(self.idempotency_key, str):
			self.idempotency_key = self.idempotency_key.strip() or None

		if self.thread and not self.repair_order:
			ro_name = frappe.db.get_value("Shop Board Thread", self.thread, "repair_order")
			if ro_name:
				self.repair_order = ro_name

	def validate(self):
		if isinstance(self.idempotency_key, str):
			self.idempotency_key = self.idempotency_key.strip() or None

		if not self.event_timestamp:
			self.event_timestamp = now_datetime()

		if self.actor_type and self.actor_type not in ACTOR_TYPES:
			frappe.throw(
				_("Invalid actor_type: {0}").format(self.actor_type),
				frappe.ValidationError,
			)
		if self.payload_type not in PAYLOAD_TYPES:
			frappe.throw(
				_("Invalid payload_type: {0}").format(self.payload_type),
				frappe.ValidationError,
			)

		if not self.is_new():
			self._enforce_immutability()

	def _enforce_immutability(self):
		before = self.get_doc_before_save()
		if before is not None:
			before_vals = {field: before.get(field) for field in IMMUTABLE_EVENT_FIELDS}
		else:
			before_vals = (
				frappe.db.get_value(
					"Shop Board Event",
					self.name,
					list(IMMUTABLE_EVENT_FIELDS),
					as_dict=True,
				)
				or {}
			)

		for field in IMMUTABLE_EVENT_FIELDS:
			old_val = before_vals.get(field)
			new_val = self.get(field)
			old_norm = None if old_val in (None, "") else old_val
			new_norm = None if new_val in (None, "") else new_val
			if old_norm != new_norm:
				frappe.throw(
					_("Shop Board Event field '{0}' is immutable after creation.").format(field),
					frappe.ValidationError,
				)

	def on_trash(self):
		if not (frappe.flags.in_test and getattr(frappe.flags, "in_board_teardown", False)):
			frappe.throw(
				_("Shop Board Event records are append-only and cannot be deleted."),
				frappe.ValidationError,
			)
