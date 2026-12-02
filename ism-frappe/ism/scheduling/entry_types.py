# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Static configuration for Schedule Entry.entry_type Select options."""

from __future__ import annotations

from typing import Any

SCHEDULE_ENTRY_TYPES: dict[str, dict[str, Any]] = {
	"Repair": {
		"color": "#2e7d32",
		"requires_repair_order": True,
		"default_duration_minutes": 120,
		"allow_overlap": False,
		"default_capabilities": ("Brakes & Suspension",),
		"description": "Authorized vehicle repair service",
	},
	"Diagnostic": {
		"color": "#1f538d",
		"requires_repair_order": False,
		"default_duration_minutes": 60,
		"allow_overlap": False,
		"default_capabilities": ("General Diagnostics",),
		"description": "Initial vehicle inspection and diagnostic appointment",
	},
	"Inspection": {
		"color": "#0284c7",
		"requires_repair_order": False,
		"default_duration_minutes": 60,
		"allow_overlap": False,
		"default_capabilities": ("Tires & Maintenance",),
		"description": "Scheduled vehicle inspection and preventive checkup",
	},
	"Tire / Quick Service": {
		"color": "#0d9488",
		"requires_repair_order": False,
		"default_duration_minutes": 60,
		"allow_overlap": False,
		"default_capabilities": ("Tires & Maintenance",),
		"description": "Tire service, wheel balance, filters, wipers, and quick maintenance",
	},
	"Internal Hold": {
		"color": "#7b1fa2",
		"requires_repair_order": False,
		"default_duration_minutes": 60,
		"allow_overlap": False,
		"default_capabilities": (),
		"description": "Internal shop hold, staff meeting, or bay maintenance",
	},
}

STANDARD_SCHEDULE_ENTRY_TYPES: frozenset[str] = frozenset(SCHEDULE_ENTRY_TYPES.keys())
SCHEDULE_ENTRY_TYPE_OPTIONS: str = "\n".join(SCHEDULE_ENTRY_TYPES.keys())

LEGACY_ENTRY_TYPE_MAP: dict[str, str] = {
	"Maintenance": "Tire / Quick Service",
	"Meeting": "Internal Hold",
	"Internal Service": "Internal Hold",
}

_DEFAULT_ENTRY_TYPE_SPEC: dict[str, Any] = {
	"color": "#4b5563",
	"requires_repair_order": False,
	"default_duration_minutes": 60,
	"allow_overlap": False,
	"default_capabilities": (),
	"description": "",
}


def is_valid_entry_type(entry_type: str | None) -> bool:
	"""Return True iff entry_type is one of the canonical Schedule Entry Select values."""
	if not entry_type:
		return False
	return str(entry_type).strip() in SCHEDULE_ENTRY_TYPES


def get_entry_type_config(entry_type: str | None) -> dict[str, Any]:
	"""Return metadata dict for a Schedule Entry type, or safe defaults."""
	key = str(entry_type or "").strip()
	spec = SCHEDULE_ENTRY_TYPES.get(key)
	if spec is None and key in LEGACY_ENTRY_TYPE_MAP:
		spec = SCHEDULE_ENTRY_TYPES.get(LEGACY_ENTRY_TYPE_MAP[key])
	return dict(spec if spec is not None else _DEFAULT_ENTRY_TYPE_SPEC)


def entry_type_requires_repair_order(entry_type: str | None) -> bool:
	"""Return True iff the entry type requires a linked Repair Order."""
	return bool(get_entry_type_config(entry_type).get("requires_repair_order", False))


def get_entry_type_color(entry_type: str | None) -> str:
	"""Return calendar hex color for the entry type."""
	return str(get_entry_type_config(entry_type).get("color") or "#4b5563")


def get_entry_type_default_capabilities(entry_type: str | None) -> list[str]:
	"""Return default required capabilities list for an entry type."""
	caps = get_entry_type_config(entry_type).get("default_capabilities") or ()
	return [str(c).strip() for c in caps if str(c or "").strip()]
