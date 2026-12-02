# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Shared helpers for consolidated Vehicle Access Credential metadata.

Stores strictly non-sensitive lifecycle metadata (timestamps, view counts, staff user IDs)
inside ``vehicle_access_json`` on both ``Repair Order`` and ``Schedule Entry``.

Security invariant:
- Raw or encrypted PINs and Tesla Phone Key invitation URLs MUST NEVER be stored in
  ``vehicle_access_json``. All encrypted secrets remain strictly in Frappe's ``__Auth`` table.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

from frappe.utils import cint

# Defined locally to avoid circular imports with ism.portal (portal/__init__.py -> vaults -> vehicle_access).
PIN_STATUS_NOT_PROMPTED = "Not Prompted"
PHONE_KEY_STATUS_NOT_PROVIDED = "Not Provided"

FORBIDDEN_ACCESS_META_KEYS: frozenset[str] = frozenset({
	"pin",
	"raw_pin",
	"pin_to_drive_encrypted",
	"pin_to_drive_plain",
	"tesla_phone_key_encrypted",
	"invite_url",
	"phone_key_invite_url",
	"tesla_phone_key_url",
	"tesla_phone_key_invite_url",
	"ciphertext",
	"password",
	"secret",
})

PIN_META_KEYS: tuple[str, ...] = (
	"submitted_at",
	"updated_at",
	"opted_out_at",
	"purged_at",
	"last_viewed_by",
	"last_viewed_at",
	"view_count",
)

PHONE_KEY_META_KEYS: tuple[str, ...] = (
	"submitted_at",
	"updated_at",
	"released_at",
	"released_by",
	"purged_at",
	"last_viewed_by",
	"last_viewed_at",
	"view_count",
)


def _json_scalar(value: Any) -> Any:
	if value is None:
		return None
	if isinstance(value, bool | int | float):
		return value
	if isinstance(value, date | datetime):
		return str(value)
	text = str(value).strip()
	return text or None


def _sanitize_section_dict(raw: Any, allowed_keys: tuple[str, ...]) -> dict[str, Any]:
	out: dict[str, Any] = {}
	if not isinstance(raw, Mapping):
		return out
	allowed = set(allowed_keys)
	for key, value in raw.items():
		key_str = str(key)
		if key_str.lower() in FORBIDDEN_ACCESS_META_KEYS:
			continue
		if key_str not in allowed:
			continue
		if key_str == "view_count":
			out[key_str] = max(0, cint(value or 0))
		else:
			clean_val = _json_scalar(value)
			if clean_val is not None:
				out[key_str] = clean_val
	return out


def parse_vehicle_access_json(raw: Any) -> dict[str, dict[str, Any]]:
	"""Parse ``vehicle_access_json`` into a sanitized ``{"pin": {...}, "phone_key": {...}}`` dict."""
	parsed: Any = raw
	if isinstance(raw, str):
		text = raw.strip()
		if not text:
			parsed = {}
		else:
			try:
				parsed = json.loads(text)
			except (TypeError, ValueError):
				parsed = {}
	if not isinstance(parsed, Mapping):
		parsed = {}

	return {
		"pin": _sanitize_section_dict(parsed.get("pin"), PIN_META_KEYS),
		"phone_key": _sanitize_section_dict(parsed.get("phone_key"), PHONE_KEY_META_KEYS),
	}


def _extract_raw_access_json(source: Any) -> Any:
	if source is None:
		return None
	if isinstance(source, Mapping):
		return source.get("vehicle_access_json")
	return getattr(source, "vehicle_access_json", None)


def get_pin_status(source: Any) -> str:
	"""Read canonical PIN-to-Drive status from a doc or dict."""
	if isinstance(source, Mapping):
		raw = source.get("pin_status")
	else:
		raw = getattr(source, "pin_status", None)
	return (str(raw).strip() if raw else "") or PIN_STATUS_NOT_PROMPTED


def get_phone_key_status(source: Any) -> str:
	"""Read canonical Tesla Phone Key status from a doc or dict."""
	if isinstance(source, Mapping):
		raw = source.get("phone_key_status")
	else:
		raw = getattr(source, "phone_key_status", None)
	return (str(raw).strip() if raw else "") or PHONE_KEY_STATUS_NOT_PROVIDED


def get_pin_meta(source: Any) -> dict[str, Any]:
	"""Return normalized PIN lifecycle metadata dict from ``vehicle_access_json``."""
	meta = parse_vehicle_access_json(_extract_raw_access_json(source))["pin"]
	return {
		"submitted_at": meta.get("submitted_at"),
		"updated_at": meta.get("updated_at"),
		"opted_out_at": meta.get("opted_out_at"),
		"purged_at": meta.get("purged_at"),
		"last_viewed_by": meta.get("last_viewed_by"),
		"last_viewed_at": meta.get("last_viewed_at"),
		"view_count": cint(meta.get("view_count") or 0),
	}


def get_phone_key_meta(source: Any) -> dict[str, Any]:
	"""Return normalized Tesla Phone Key lifecycle metadata dict from ``vehicle_access_json``."""
	meta = parse_vehicle_access_json(_extract_raw_access_json(source))["phone_key"]
	return {
		"submitted_at": meta.get("submitted_at"),
		"updated_at": meta.get("updated_at"),
		"released_at": meta.get("released_at"),
		"released_by": meta.get("released_by"),
		"purged_at": meta.get("purged_at"),
		"last_viewed_by": meta.get("last_viewed_by"),
		"last_viewed_at": meta.get("last_viewed_at"),
		"view_count": cint(meta.get("view_count") or 0),
	}


def update_vehicle_access_json(
	raw: Any,
	section: str,
	updates: Mapping[str, Any],
) -> str:
	"""Merge sanitized metadata updates into ``section`` ('pin' or 'phone_key') and serialize JSON."""
	if section not in ("pin", "phone_key"):
		raise ValueError(f"Unsupported vehicle access metadata section: {section!r}")

	allowed = PIN_META_KEYS if section == "pin" else PHONE_KEY_META_KEYS
	allowed_set = set(allowed)
	payload = parse_vehicle_access_json(raw)
	sec_dict = dict(payload[section])

	for key, value in updates.items():
		key_str = str(key)
		if key_str.lower() in FORBIDDEN_ACCESS_META_KEYS or key_str not in allowed_set:
			continue
		if key_str == "view_count":
			sec_dict[key_str] = max(0, cint(value or 0))
		else:
			clean_val = _json_scalar(value)
			if clean_val is None:
				sec_dict.pop(key_str, None)
			else:
				sec_dict[key_str] = clean_val

	payload[section] = sec_dict
	return json.dumps(payload, separators=(",", ":"), sort_keys=True)


parse_vehicle_access = parse_vehicle_access_json


def merge_vehicle_access(
	raw: Any,
	*,
	pin_updates: Mapping[str, Any] | None = None,
	phone_key_updates: Mapping[str, Any] | None = None,
) -> str:
	"""Merge sanitized PIN and/or Phone Key metadata updates into ``vehicle_access_json``."""
	current: Any = raw
	if pin_updates:
		current = update_vehicle_access_json(current, "pin", pin_updates)
	if phone_key_updates:
		current = update_vehicle_access_json(current, "phone_key", phone_key_updates)
	if not pin_updates and not phone_key_updates:
		return json.dumps(parse_vehicle_access_json(current), separators=(",", ":"), sort_keys=True)
	return str(current)
