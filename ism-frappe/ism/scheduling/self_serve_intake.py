# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from __future__ import annotations

import re
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint

from ism.scheduling.bookable_catalog import normalize_vehicle_model
from ism.scheduling.time_utils import get_shop_settings
from ism.utils.vehicle_display import (
	build_vehicle_display_dict,
	format_vehicle_display,
	normalize_license_plate,
	normalize_vehicle_color,
)

VALID_WAITER_PREFERENCES: tuple[str, ...] = ("Drop-Off", "Waiter", "Not Specified")

_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_NON_DIGIT_PATTERN = re.compile(r"\D+")


def _normalize_phone_fallback(phone: str) -> str:
	if not isinstance(phone, str) or not phone.strip():
		frappe.throw(_("A valid phone number is required."), frappe.ValidationError)

	raw = phone.strip()
	if re.search(r"[A-Za-z]", raw):
		frappe.throw(_("Please provide a valid phone number."), frappe.ValidationError)

	has_plus = raw.startswith("+")
	digits = _NON_DIGIT_PATTERN.sub("", raw)
	if has_plus:
		if not (8 <= len(digits) <= 15) or digits.startswith("0"):
			frappe.throw(_("Please provide a valid E.164 phone number."), frappe.ValidationError)
		return f"+{digits}"

	if len(digits) == 10:
		return f"+1{digits}"
	if len(digits) == 11 and digits.startswith("1"):
		return f"+{digits}"

	frappe.throw(_("Please provide a valid 10-digit or E.164 phone number."), frappe.ValidationError)


def _normalize_phone(phone: str) -> str:
	if not isinstance(phone, str) or not phone.strip():
		frappe.throw(_("A valid phone number is required."), frappe.ValidationError)
	try:
		from ism.comms.contracts import normalize_phone_e164
	except ImportError:
		return _normalize_phone_fallback(phone)

	try:
		normalized = normalize_phone_e164(phone)
	except ValueError as exc:
		frappe.throw(_("Please provide a valid phone number: {0}").format(str(exc)), frappe.ValidationError)
	if not normalized:
		frappe.throw(_("Please provide a valid phone number."), frappe.ValidationError)
	return normalized


def _compose_provisional_vehicle_info(
	vehicle_year: int | None,
	vehicle_model: str | None,
	vin_or_plate: str | None = None,
	*,
	vehicle_color: str | None = None,
	license_plate: str | None = None,
	vin: str | None = None,
) -> str | None:
	resolved_plate = license_plate
	resolved_vin = vin
	if not resolved_plate and vin_or_plate and len(vin_or_plate.strip()) != 17:
		resolved_plate = vin_or_plate
	if not resolved_vin and vin_or_plate and len(vin_or_plate.strip()) == 17:
		resolved_vin = vin_or_plate
	formatted = format_vehicle_display(
		{
			"model_year": vehicle_year,
			"model": vehicle_model,
			"color": vehicle_color,
			"license_plate": resolved_plate,
			"vin": resolved_vin,
		},
		fallback="",
	)
	return formatted or None


def normalize_provisional_intake(
	*,
	customer_name: str,
	phone: str,
	email: str | None = None,
	vehicle_model: str | None = None,
	vehicle_year: int | None = None,
	vehicle_color: str | None = None,
	license_plate: str | None = None,
	vin: str | None = None,
	vehicle_generation: str | None = None,
	vin_or_plate: str | None = None,
	notes: str | None = None,
	waiter_preference: str | None = None,
) -> dict[str, Any]:
	"""Normalize and validate provisional customer & vehicle intake payloads."""
	if not isinstance(customer_name, str) or not customer_name.strip():
		frappe.throw(_("Customer name is required."), frappe.ValidationError)
	clean_name = re.sub(r"\s+", " ", customer_name.strip())
	if len(clean_name) < 2 or len(clean_name) > 140:
		frappe.throw(_("Customer name must be between 2 and 140 characters."), frappe.ValidationError)

	clean_phone = _normalize_phone(phone)

	clean_email: str | None = None
	if email is not None and str(email).strip() != "":
		if not isinstance(email, str):
			frappe.throw(_("Please provide a valid email address."), frappe.ValidationError)
		candidate_email = email.strip().lower()
		if len(candidate_email) > 254 or not _EMAIL_PATTERN.match(candidate_email):
			frappe.throw(_("Please provide a valid email address."), frappe.ValidationError)
		clean_email = candidate_email

	clean_model: str | None = None
	if vehicle_model is not None and str(vehicle_model).strip() != "":
		if not isinstance(vehicle_model, str):
			frappe.throw(_("Invalid vehicle model."), frappe.ValidationError)
		clean_model = normalize_vehicle_model(vehicle_model)

	clean_year: int | None = None
	if vehicle_year is not None and str(vehicle_year).strip() != "":
		if isinstance(vehicle_year, bool):
			frappe.throw(_("Vehicle year must be a valid integer between 2008 and 2100."), frappe.ValidationError)
		try:
			parsed_year = int(vehicle_year)
		except (TypeError, ValueError):
			frappe.throw(_("Vehicle year must be a valid integer between 2008 and 2100."), frappe.ValidationError)
		if parsed_year < 2008 or parsed_year > 2100:
			frappe.throw(_("Vehicle year must be between 2008 and 2100."), frappe.ValidationError)
		clean_year = parsed_year

	if vehicle_color is not None and not isinstance(vehicle_color, str):
		frappe.throw(_("Invalid vehicle color."), frappe.ValidationError)
	clean_color = normalize_vehicle_color(vehicle_color)
	if not clean_color:
		frappe.throw(_("Vehicle color is required."), frappe.ValidationError)
	if len(clean_color) > 60:
		frappe.throw(_("Vehicle color cannot exceed 60 characters."), frappe.ValidationError)

	clean_generation: str | None = None
	if vehicle_generation is not None and str(vehicle_generation).strip() != "":
		if not isinstance(vehicle_generation, str):
			frappe.throw(_("Invalid vehicle generation."), frappe.ValidationError)
		clean_generation = re.sub(r"\s+", " ", vehicle_generation.strip())[:140]

	clean_raw_vin_or_plate: str | None = None
	if vin_or_plate is not None and str(vin_or_plate).strip() != "":
		if not isinstance(vin_or_plate, str):
			frappe.throw(_("Invalid VIN or license plate."), frappe.ValidationError)
		candidate_vp = re.sub(r"\s+", " ", vin_or_plate.strip()).upper()
		if len(candidate_vp) > 32:
			frappe.throw(_("VIN or license plate cannot exceed 32 characters."), frappe.ValidationError)
		clean_raw_vin_or_plate = candidate_vp

	if vin is not None and not isinstance(vin, str):
		frappe.throw(_("Invalid VIN."), frappe.ValidationError)
	clean_vin: str | None = None
	if vin is not None and vin.strip():
		candidate_vin = re.sub(r"\s+", "", vin.strip()).upper()
		if len(candidate_vin) > 32:
			frappe.throw(_("VIN cannot exceed 32 characters."), frappe.ValidationError)
		clean_vin = candidate_vin
	elif clean_raw_vin_or_plate and len(clean_raw_vin_or_plate.replace(" ", "")) == 17:
		clean_vin = clean_raw_vin_or_plate.replace(" ", "")

	if license_plate is not None and not isinstance(license_plate, str):
		frappe.throw(_("Invalid license plate."), frappe.ValidationError)
	plate_source = license_plate
	if (not plate_source or not plate_source.strip()) and clean_raw_vin_or_plate:
		if len(clean_raw_vin_or_plate.replace(" ", "")) != 17:
			plate_source = clean_raw_vin_or_plate
	clean_plate = normalize_license_plate(plate_source)
	if clean_plate and (len(clean_plate) < 2 or len(clean_plate) > 20):
		frappe.throw(_("License plate must be between 2 and 20 characters."), frappe.ValidationError)

	clean_vin_or_plate: str | None = clean_vin or clean_plate

	clean_notes: str | None = None
	if notes is not None and str(notes).strip() != "":
		if not isinstance(notes, str):
			frappe.throw(_("Notes must be text."), frappe.ValidationError)
		clean_notes = notes.strip()[:2000]

	settings = get_shop_settings()
	enable_waiter = cint(settings.get("enable_waiter_preference", 1))
	if waiter_preference is None or str(waiter_preference).strip() == "":
		clean_waiter = "Drop-Off"
	else:
		if not isinstance(waiter_preference, str):
			frappe.throw(_("Invalid appointment preference."), frappe.ValidationError)
		clean_waiter = waiter_preference.strip()
		if clean_waiter not in VALID_WAITER_PREFERENCES:
			frappe.throw(
				_("Invalid appointment preference '{0}'.").format(clean_waiter),
				frappe.ValidationError,
			)
		if not enable_waiter and clean_waiter == "Waiter":
			frappe.throw(
				_("Waiting appointments are not currently available; please choose Drop-Off."),
				frappe.ValidationError,
			)

	provisional_vehicle_info = _compose_provisional_vehicle_info(
		clean_year,
		clean_model,
		clean_vin_or_plate,
		vehicle_color=clean_color,
		license_plate=clean_plate,
		vin=clean_vin,
	)
	vehicle_info = build_vehicle_display_dict(
		{
			"model_year": clean_year,
			"model": clean_model,
			"color": clean_color,
			"license_plate": clean_plate,
			"vin": clean_vin,
		},
		fallback=provisional_vehicle_info or "",
	)

	return {
		"customer_name": clean_name,
		"phone": clean_phone,
		"email": clean_email,
		"vehicle_model": clean_model,
		"vehicle_year": clean_year,
		"vehicle_color": clean_color,
		"license_plate": clean_plate,
		"vin": clean_vin,
		"vehicle_generation": clean_generation,
		"vin_or_plate": clean_vin_or_plate,
		"provisional_vehicle_info": provisional_vehicle_info,
		"vehicle_info": vehicle_info,
		"notes": clean_notes,
		"waiter_preference": clean_waiter,
	}
