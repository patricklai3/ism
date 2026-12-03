# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Shared helpers for Schedule Entry ``provisional_vehicle_json`` consolidation."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from frappe.utils import cint

from ism.utils.vehicle_display import normalize_license_plate, normalize_vehicle_color

PROVISIONAL_VEHICLE_KEYS: tuple[str, ...] = (
	"model",
	"year",
	"color",
	"license_plate",
	"generation",
	"vin_or_plate",
	"info",
)

_LEGACY_ATTR_MAP: dict[str, str] = {
	"provisional_vehicle_model": "model",
	"provisional_vehicle_year": "year",
	"provisional_vehicle_color": "color",
	"provisional_license_plate": "license_plate",
	"provisional_vehicle_generation": "generation",
	"provisional_vin_or_plate": "vin_or_plate",
	"provisional_vehicle_info": "info",
}

LEGACY_PROVISIONAL_KEYS: dict[str, str] = _LEGACY_ATTR_MAP


def _clean_text(value: Any) -> str | None:
	if value is None:
		return None
	text = str(value).strip()
	return text or None


def normalize_provisional_vehicle_dict(raw: Mapping[str, Any] | None) -> dict[str, Any]:
	"""Return normalized provisional vehicle dict with canonical short keys."""
	if not isinstance(raw, Mapping):
		return {
			"model": None,
			"year": None,
			"color": None,
			"license_plate": None,
			"generation": None,
			"vin_or_plate": None,
			"info": None,
		}

	raw_year = raw.get("year")
	if raw_year is None:
		raw_year = raw.get("provisional_vehicle_year")
	year_val = cint(raw_year) if raw_year not in (None, "") else 0
	clean_year = year_val if year_val > 0 else None

	raw_model = raw.get("model") if raw.get("model") is not None else raw.get("provisional_vehicle_model")
	raw_color = raw.get("color") if raw.get("color") is not None else raw.get("provisional_vehicle_color")
	raw_plate = (
		raw.get("license_plate")
		if raw.get("license_plate") is not None
		else raw.get("provisional_license_plate")
	)
	raw_gen = (
		raw.get("generation")
		if raw.get("generation") is not None
		else raw.get("provisional_vehicle_generation")
	)
	raw_vp = (
		raw.get("vin_or_plate")
		if raw.get("vin_or_plate") is not None
		else raw.get("provisional_vin_or_plate")
	)
	raw_info = raw.get("info") if raw.get("info") is not None else raw.get("provisional_vehicle_info")

	return {
		"model": _clean_text(raw_model),
		"year": clean_year,
		"color": normalize_vehicle_color(raw_color),
		"license_plate": normalize_license_plate(raw_plate),
		"generation": _clean_text(raw_gen),
		"vin_or_plate": _clean_text(raw_vp),
		"info": _clean_text(raw_info),
	}


def parse_provisional_vehicle(source: Any) -> dict[str, Any]:
	"""Extract normalized provisional vehicle fields from a Schedule Entry doc, dict, or JSON string."""
	if source is None:
		return normalize_provisional_vehicle_dict(None)

	if isinstance(source, str):
		text = source.strip()
		if not text:
			return normalize_provisional_vehicle_dict(None)
		try:
			parsed = json.loads(text)
			if isinstance(parsed, Mapping):
				return normalize_provisional_vehicle_dict(parsed)
		except (TypeError, ValueError):
			return normalize_provisional_vehicle_dict({"info": text})
		return normalize_provisional_vehicle_dict(None)

	raw_json = (
		source.get("provisional_vehicle_json")
		if isinstance(source, Mapping)
		else getattr(source, "provisional_vehicle_json", None)
	)
	merged: dict[str, Any] = {}
	if isinstance(raw_json, str) and raw_json.strip():
		try:
			parsed = json.loads(raw_json)
			if isinstance(parsed, Mapping):
				merged.update(parsed)
		except (TypeError, ValueError):
			pass
	elif isinstance(raw_json, Mapping):
		merged.update(raw_json)

	# Support legacy/in-memory flat attributes or kwargs as fallbacks when JSON key is unset.
	for legacy_key, short_key in _LEGACY_ATTR_MAP.items():
		if merged.get(short_key) in (None, ""):
			val = source.get(legacy_key) if isinstance(source, Mapping) else getattr(source, legacy_key, None)
			if val not in (None, ""):
				merged[short_key] = val

	return normalize_provisional_vehicle_dict(merged)


def format_provisional_vehicle_json(data: Mapping[str, Any] | None) -> str | None:
	"""Serialize normalized provisional vehicle metadata to compact JSON, or None if all empty."""
	norm = normalize_provisional_vehicle_dict(data)
	compact = {k: v for k, v in norm.items() if v is not None}
	if not compact:
		return None
	return json.dumps(compact, separators=(",", ":"), sort_keys=True)


def build_provisional_vehicle_json(
	*,
	model: Any = None,
	year: Any = None,
	color: Any = None,
	license_plate: Any = None,
	generation: Any = None,
	vin_or_plate: Any = None,
	info: Any = None,
) -> str | None:
	"""Build compact normalized ``provisional_vehicle_json`` string from individual intake values."""
	return format_provisional_vehicle_json({
		"model": model,
		"year": year,
		"color": color,
		"license_plate": license_plate,
		"generation": generation,
		"vin_or_plate": vin_or_plate,
		"info": info,
	})


def merge_provisional_vehicle_json(existing: Any, updates: Mapping[str, Any]) -> str | None:
	"""Merge partial updates into existing ``provisional_vehicle_json`` and serialize."""
	current = parse_provisional_vehicle(existing)
	for key, value in updates.items():
		target_key = _LEGACY_ATTR_MAP.get(key, key)
		if target_key in PROVISIONAL_VEHICLE_KEYS:
			current[target_key] = value
	return format_provisional_vehicle_json(current)


def provisional_vehicle_to_legacy_dict(source: Any) -> dict[str, Any]:
	"""Expand ``provisional_vehicle_json`` into backward-compatible ``provisional_*`` API keys."""
	pv = parse_provisional_vehicle(source)
	return {
		"provisional_vehicle_model": pv["model"],
		"provisional_vehicle_year": pv["year"],
		"provisional_vehicle_color": pv["color"],
		"provisional_license_plate": pv["license_plate"],
		"provisional_vehicle_generation": pv["generation"],
		"provisional_vin_or_plate": pv["vin_or_plate"],
		"provisional_vehicle_info": pv["info"],
	}
