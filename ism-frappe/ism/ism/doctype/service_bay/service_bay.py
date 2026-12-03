# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from __future__ import annotations

import json

import frappe
from frappe import _
from frappe.model.document import Document


def _normalize_capabilities_json_field(raw_value: object, label: str = "Capabilities (JSON)") -> str:
	"""Validate and normalize a capabilities_json field into a sorted deduplicated JSON list string."""
	if raw_value is None or raw_value == "":
		return "[]"
	parsed = raw_value
	if isinstance(raw_value, str):
		text = raw_value.strip()
		if not text:
			return "[]"
		if text[0] in ("[", "{"):
			try:
				parsed = json.loads(text)
			except (TypeError, ValueError):
				frappe.throw(_("{0} must be valid JSON.").format(label), frappe.ValidationError)
		else:
			parsed = [part.strip() for part in text.split(",") if part.strip()]
	if not isinstance(parsed, (list, tuple, set)):
		frappe.throw(_("{0} must be a JSON list of capability names.").format(label), frappe.ValidationError)
	cleaned: list[str] = []
	seen: set[str] = set()
	for item in parsed:
		cap = str(item or "").strip()
		if cap and cap not in seen:
			seen.add(cap)
			cleaned.append(cap)
	return json.dumps(sorted(cleaned))


class ServiceBay(Document):
	def validate(self) -> None:
		if self.bay_name:
			self.bay_name = self.bay_name.strip()
		if not self.bay_name:
			frappe.throw(_("Bay Name cannot be empty."), title=_("Validation Error"))
		self.capabilities_json = _normalize_capabilities_json_field(
			getattr(self, "capabilities_json", None),
			label=_("Capabilities (JSON)"),
		)

	def get_capabilities(self) -> list[str]:
		"""Return sorted deduplicated capability names supported by this Service Bay."""
		raw = getattr(self, "capabilities_json", None)
		if not raw:
			return []
		try:
			parsed = json.loads(raw) if isinstance(raw, str) else raw
		except (TypeError, ValueError):
			return []
		if not isinstance(parsed, list):
			return []
		return sorted({str(c).strip() for c in parsed if str(c or "").strip()})

	def on_trash(self) -> None:
		if frappe.db.exists("DocType", "Schedule Entry"):
			active_entries = frappe.get_all(
				"Schedule Entry",
				filters={
					"service_bay": self.name,
					"status": ["in", ["Draft", "Confirmed", "Scheduled", "In Progress"]],
				},
				pluck="name",
				limit=5,
			)
			if active_entries:
				frappe.throw(
					_(
						"Cannot delete Service Bay '{0}' because it has active schedule entries ({1}). "
						"Reassign or cancel these entries before deleting."
					).format(self.name, ", ".join(active_entries)),
					title=_("Bay in Use"),
				)
