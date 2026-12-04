# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Dual-path Customer Portal authentication, booking links, and anti-IDOR scope guards.

Implements Project 4 Wave 2A:
- Path 1: Direct tokenized RO approval & P5 booking link exchanges (zero OTP friction)
- Path 2: Public SMS-only OTP login (strictly zero email fallback, non-enumerating)
- Path 3: Returning-device persistent cookie restore and server-side sign-out revocation
- Scope & lifecycle guards enforcing strict ownership isolation with zero existence oracle
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from datetime import time as dt_time
from typing import Any
from urllib.parse import urlparse

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, get_datetime, get_time, get_url, now_datetime

from ism.comms.contracts import (
	OTPChallengeResult,
	PortalSessionInfo,
	get_client_ip,
	mask_phone_e164,
	normalize_phone_e164,
)
from ism.comms.otp import (
	_OTP_COOLDOWN_PREFIX,
	_OTP_IP_RL_PREFIX,
	_OTP_PHONE_RL_PREFIX,
	_acquire_resend_cooldown,
	_cache_or_none,
	_check_and_increment_hourly_counter,
	_decrement_counter_best_effort,
	_get_default_country_code,
	_get_otp_config,
	_hash_phone,
	clear_comms_rate_limits,
	request_sms_otp,
	verify_sms_otp,
)
from ism.comms.providers import is_phone_opted_out
from ism.comms.sessions import (
	get_portal_session_signing_secret,
	issue_portal_session,
	revoke_portal_session,
	rotate_portal_session,
	verify_portal_session,
)
from ism.portal.contracts import (
	PORTAL_BOOKING_TOKEN_DEFAULT_TTL_DAYS,
	PORTAL_BOOKING_TOKEN_TTL_MAX_DAYS,
	PORTAL_BOOKING_TOKEN_TTL_MIN_DAYS,
	RO_CLOSED_LOCKED_STATUSES,
	hash_portal_token,
)
from ism.utils.demo_mode import is_demo_mode
from ism.utils.provisional_vehicle import parse_provisional_vehicle
from ism.utils.site_config import get_conf_int
from ism.utils.vehicle_display import VEHICLE_DISPLAY_FIELDS, build_vehicle_display_dict

__all__ = [
	"assert_portal_enabled",
	"assert_ro_mutating_unlocked",
	"assert_session_owns_ro",
	"assert_session_owns_schedule_entry",
	"clear_portal_auth_rate_limits",
	"create_booking_portal_link",
	"enforce_portal_csrf_and_origin",
	"exchange_booking_token",
	"exchange_ro_approval_token",
	"generate_portal_csrf_token",
	"get_active_portal_session",
	"get_public_portal_branding",
	"is_phone_verified_session",
	"is_portal_enabled",
	"is_ro_mutating_locked",
	"list_accessible_visit_keys",
	"request_portal_login_otp",
	"require_portal_session",
	"resolve_customer_phone_e164",
	"resolve_session_booking_prefill",
	"resolve_session_owned_vehicle",
	"resolve_subjects_for_phone",
	"sign_out_portal_session",
	"verify_portal_csrf_token",
	"verify_portal_login_otp",
]

_PORTAL_AUTH_RL_PREFIX = "ism:portal_auth_rl"
_PORTAL_INVOICE_PDF_RL_PREFIX = "ism:portal_invoice_pdf_rl"
_PORTAL_NOOP_OTP_PREFIX = "ism:portal:noop_otp"
_PORTAL_DEMO_OTP_PREFIX = "ism:portal:demo_otp"
_DEMO_PORTAL_CHALLENGES: dict[str, str] = {}
_LINK_EXCHANGE_WINDOW_SEC = 60
_LINK_EXCHANGE_IP_LIMIT = 30
_LINK_EXCHANGE_TOKEN_LIMIT = 30

_INVALID_LINK_MSG = "This portal link is invalid or has expired."
_INVALID_OTP_MSG = "Invalid or expired verification code."
_PERMISSION_DENIED_MSG = "You do not have permission to access this visit."
_PORTAL_CSRF_VERSION = "v1"
_PORTAL_BOOT_CSRF_TTL_SECONDS = 86400
_PORTAL_CSRF_CLOCK_SKEW_SECONDS = 300


def _sign_csrf_payload(payload: str, secret_bytes: bytes) -> str:
	return base64.urlsafe_b64encode(hmac.new(secret_bytes, payload.encode("utf-8"), hashlib.sha256).digest()).rstrip(b"=").decode("ascii")


def _get_request_header(request: Any, name: str) -> str:
	headers = getattr(request, "headers", None)
	if not headers:
		return ""
	val = headers.get(name)
	if val is None and isinstance(headers, dict):
		val = next((v for k, v in headers.items() if str(k).lower() == name.lower()), None)
	return val.strip() if isinstance(val, str) else ""


def _normalize_origin(raw_host: str, scheme: str) -> tuple[str, str, int | None] | None:
	if not raw_host.strip() or scheme not in ("http", "https"):
		return None
	try:
		parsed = urlparse(f"{scheme}://{raw_host.strip()}")
		hostname, port = (parsed.hostname or "").strip().lower(), parsed.port
	except ValueError:
		return None
	return (scheme, hostname, None if (scheme, port) in (("http", 80), ("https", 443)) else port) if hostname else None


def _extract_expected_origin(request: Any) -> tuple[str, str, int | None] | None:
	fwd = _get_request_header(request, "X-Forwarded-Proto")
	req_scheme = (fwd.split(",")[0].strip().lower() if fwd else (getattr(request, "scheme", "") or "").strip().lower() or ("https" if getattr(request, "is_secure", False) else "http"))
	req_scheme = req_scheme if req_scheme in ("http", "https") else "https"
	raw_host = getattr(request, "host", None)
	raw_host = raw_host if isinstance(raw_host, str) and raw_host.strip() else _get_request_header(request, "Host")
	if raw_host:
		return _normalize_origin(raw_host, req_scheme)
	raw_url = getattr(request, "url", None)
	if isinstance(raw_url, str) and raw_url.strip():
		try:
			parsed = urlparse(raw_url.strip())
			return _normalize_origin(parsed.netloc, (parsed.scheme or req_scheme).lower())
		except ValueError:
			return None
	return None


def _validate_same_origin_request(request: Any) -> None:
	sec_fetch_site = _get_request_header(request, "Sec-Fetch-Site").lower()
	if sec_fetch_site and sec_fetch_site != "same-origin":
		frappe.throw(_("Cross-site requests are not allowed."), frappe.CSRFTokenError)
	expected = _extract_expected_origin(request)
	for hdr, err in (("Origin", "Invalid request Origin."), ("Referer", "Invalid request Referer.")):
		if val := _get_request_header(request, hdr):
			try:
				parsed = urlparse(val) if val.lower() != "null" else None
			except ValueError:
				parsed = None
			if expected is None or parsed is None or _normalize_origin(parsed.netloc, (parsed.scheme or "").lower()) != expected:
				frappe.throw(_(err), frappe.CSRFTokenError)
			return
	if sec_fetch_site != "same-origin":
		frappe.throw(_("Missing same-origin verification header."), frappe.CSRFTokenError)


def generate_portal_csrf_token(session: PortalSessionInfo | None = None) -> str:
	"""Generate an HMAC-signed CSRF token bound to `session.session_id` (or a time-limited SSR boot token)."""
	secret_bytes = get_portal_session_signing_secret(create_if_missing=True)
	if not secret_bytes:
		frappe.throw(_("Portal CSRF signing secret is unavailable."), frappe.CSRFTokenError)
	if session is not None and isinstance(sid := getattr(session, "session_id", None), str) and sid.strip():
		clean_sid = sid.strip()
		return f"{_PORTAL_CSRF_VERSION}.sess.{clean_sid}.{_sign_csrf_payload(f'portal_csrf:{_PORTAL_CSRF_VERSION}:sess:{clean_sid}', secret_bytes)}"
	nonce, exp_ts = secrets.token_urlsafe(16), int(time.time()) + _PORTAL_BOOT_CSRF_TTL_SECONDS
	return f"{_PORTAL_CSRF_VERSION}.boot.{nonce}.{exp_ts}.{_sign_csrf_payload(f'portal_csrf:{_PORTAL_CSRF_VERSION}:boot:{nonce}:{exp_ts}', secret_bytes)}"


def verify_portal_csrf_token(token: str | None, *, session: PortalSessionInfo | None = None) -> bool:
	"""Verify an HMAC-signed portal CSRF token in constant time."""
	secret_bytes = get_portal_session_signing_secret(create_if_missing=False) if isinstance(token, str) and token.strip() else None
	if not secret_bytes:
		return False
	parts = token.strip().split(".")
	if len(parts) == 4 and parts[0] == _PORTAL_CSRF_VERSION and parts[1] == "sess":
		token_sid, provided_sig = parts[2], parts[3]
		if not token_sid or not provided_sig or not hmac.compare_digest(provided_sig, _sign_csrf_payload(f"portal_csrf:{_PORTAL_CSRF_VERSION}:sess:{token_sid}", secret_bytes)):
			return False
		resolved = session if session is not None else get_active_portal_session(touch=False)
		if resolved is None or ((active_sid := (getattr(resolved, "session_id", None) or "").strip()) and hmac.compare_digest(token_sid, active_sid)):
			return True
		prev = frappe.db.get_value("Customer Portal Session", {"session_id": token_sid}, ["status", "customer", "phone_e164"], as_dict=True)
		return bool(prev and prev.get("status") in ("Rotated", "Revoked") and ((resolved.customer and prev.get("customer") == resolved.customer) or (resolved.phone_e164 and prev.get("phone_e164") == resolved.phone_e164)))
	if len(parts) == 5 and parts[0] == _PORTAL_CSRF_VERSION and parts[1] == "boot":
		nonce, raw_exp, provided_sig = parts[2], parts[3], parts[4]
		if not nonce or not raw_exp.isdigit() or not provided_sig:
			return False
		exp_ts, now_ts = int(raw_exp), int(time.time())
		return now_ts <= exp_ts <= now_ts + _PORTAL_BOOT_CSRF_TTL_SECONDS + _PORTAL_CSRF_CLOCK_SKEW_SECONDS and hmac.compare_digest(provided_sig, _sign_csrf_payload(f"portal_csrf:{_PORTAL_CSRF_VERSION}:boot:{nonce}:{exp_ts}", secret_bytes))
	return False


def enforce_portal_csrf_and_origin(session: PortalSessionInfo | None = None) -> None:
	"""Enforce same-origin (Origin/Referer/Sec-Fetch-Site) and HMAC CSRF token on HTTP POST requests."""
	if not (request := getattr(frappe.local, "request", None)):
		return
	_validate_same_origin_request(request)
	provided = _get_request_header(request, "X-Frappe-CSRF-Token") or _get_request_header(request, "X-ISM-CSRF-Token")
	if not provided:
		frappe.throw(_("Missing CSRF token."), frappe.CSRFTokenError)
	if verify_portal_csrf_token(provided, session=session):
		return
	if getattr(frappe.session, "user", "Guest") != "Guest" and isinstance(native := frappe.sessions.get_csrf_token(), str) and native and hmac.compare_digest(provided, native):
		return
	frappe.throw(_("Invalid CSRF token."), frappe.CSRFTokenError)


def _get_settings() -> Any:
	return frappe.get_cached_doc("ISM Settings")


def _try_normalize_phone(raw_phone: Any, default_country_code: str = "+1") -> str | None:
	if not isinstance(raw_phone, str):
		return None
	cleaned = raw_phone.strip()
	if not cleaned or "@" in cleaned:
		return None
	try:
		return normalize_phone_e164(cleaned, default_country_code=default_country_code)
	except ValueError:
		return None


def _phone_digit_suffix(phone_e164: str) -> tuple[int, str]:
	digits = "".join(ch for ch in phone_e164 if ch.isdigit())
	suffix = digits[-10:] if len(digits) >= 10 else digits
	return len(suffix), suffix


def _enforce_link_exchange_rate_limit(
	endpoint: str,
	raw_token: Any,
	*,
	client_ip: str | None = None,
) -> None:
	resolved_ip = get_client_ip(client_ip)[:140]
	ip_key = f"{_PORTAL_AUTH_RL_PREFIX}:{endpoint}:ip:{resolved_ip}"
	ip_ok, _ip_ttl = _check_and_increment_hourly_counter(
		ip_key,
		_LINK_EXCHANGE_IP_LIMIT,
		window_sec=_LINK_EXCHANGE_WINDOW_SEC,
	)
	if not ip_ok:
		frappe.throw(
			_("Too many requests. Please wait a moment and try again."),
			frappe.TooManyRequestsError,
		)

	if isinstance(raw_token, str) and raw_token.strip():
		tok_hash = hash_portal_token(raw_token)[:24]
		tok_key = f"{_PORTAL_AUTH_RL_PREFIX}:{endpoint}:tok:{tok_hash}"
		tok_ok, _tok_ttl = _check_and_increment_hourly_counter(
			tok_key,
			_LINK_EXCHANGE_TOKEN_LIMIT,
			window_sec=_LINK_EXCHANGE_WINDOW_SEC,
		)
		if not tok_ok:
			frappe.throw(
				_("Too many requests. Please wait a moment and try again."),
				frappe.TooManyRequestsError,
			)


def _format_time_12h(raw_value: Any) -> str:
	if raw_value is None or raw_value == "":
		return ""
	try:
		parsed: dt_time = get_time(raw_value)
	except Exception:
		return ""
	hour_12 = parsed.hour % 12 or 12
	meridiem = "AM" if parsed.hour < 12 else "PM"
	return f"{hour_12}:{parsed.minute:02d} {meridiem}"


def _format_operating_hours_fallback(settings: Any) -> str:
	start_str = _format_time_12h(getattr(settings, "operating_hours_start", None))
	end_str = _format_time_12h(getattr(settings, "operating_hours_end", None))
	if start_str and end_str:
		return f"{start_str} - {end_str}"
	return ""


def _get_contact_phones(contact_name: str) -> list[str]:
	candidates: list[str] = []
	row = frappe.db.get_value("Contact", contact_name, ["mobile_no", "phone"], as_dict=True)
	if row:
		if row.get("mobile_no"):
			candidates.append(row["mobile_no"])
		if row.get("phone"):
			candidates.append(row["phone"])

	child_rows = frappe.db.sql(
		"""
		SELECT phone
		FROM `tabContact Phone`
		WHERE parent = %s AND phone IS NOT NULL AND phone != ''
		ORDER BY IFNULL(is_primary_mobile_no, 0) DESC, IFNULL(is_primary_phone, 0) DESC, idx ASC
		""",
		(contact_name,),
		as_dict=True,
	)
	for child in child_rows:
		if child.get("phone"):
			candidates.append(child["phone"])

	return candidates


def _get_phone_cooldown_ttl(phone_hash: str, default_cooldown_sec: int) -> int:
	"""Return remaining resend-cooldown TTL (> 0) without triggering double-prefixing on cache.exists()."""
	cache = _cache_or_none()
	if cache is None:
		return 0

	cache_key = f"{_OTP_COOLDOWN_PREFIX}:{phone_hash}"
	full_key = cache.make_key(cache_key) if hasattr(cache, "make_key") else cache_key
	if hasattr(cache, "ttl"):
		ttl = cint(cache.ttl(full_key))
		if ttl > 0:
			return ttl
		if ttl == -1:
			if hasattr(cache, "expire"):
				cache.expire(full_key, default_cooldown_sec)
			return max(1, default_cooldown_sec)
		return 0

	return max(1, default_cooldown_sec) if cache.get_value(cache_key) else 0


def _generic_otp_verify_failure(challenge_id: str | None = None) -> dict[str, Any]:
	return {
		"verified": False,
		"challenge_id": challenge_id or None,
		"session": None,
		"error": _(_INVALID_OTP_MSG),
		"error_code": "INVALID_CODE",
	}


def _noop_lockout_cache_key(phone_hash: str) -> str:
	return f"{_PORTAL_NOOP_OTP_PREFIX}:lock:{phone_hash}"


def _get_noop_lockout(phone_hash: str) -> dict[str, Any]:
	cache = _cache_or_none()
	if cache is None or not phone_hash:
		return {"locked": False, "locked_until": None, "retry_after_seconds": 0}

	lock_key = _noop_lockout_cache_key(phone_hash)
	raw_locked_until = cache.get_value(lock_key)
	if not raw_locked_until:
		return {"locked": False, "locked_until": None, "retry_after_seconds": 0}

	try:
		locked_until_dt = get_datetime(raw_locked_until)
	except Exception:
		cache.delete_value(lock_key)
		return {"locked": False, "locked_until": None, "retry_after_seconds": 0}

	now = now_datetime()
	if locked_until_dt > now:
		remaining = max(1, int((locked_until_dt - now).total_seconds()))
		return {
			"locked": True,
			"locked_until": str(locked_until_dt),
			"retry_after_seconds": remaining,
		}

	cache.delete_value(lock_key)
	return {"locked": False, "locked_until": None, "retry_after_seconds": 0}


def _set_noop_lockout(phone_hash: str, locked_until: Any, lockout_seconds: int) -> None:
	cache = _cache_or_none()
	if cache is None or not phone_hash:
		return
	cache.set_value(
		_noop_lockout_cache_key(phone_hash),
		str(locked_until),
		expires_in_sec=max(1, cint(lockout_seconds)),
	)


def is_portal_enabled(settings: Any = None) -> bool:
	"""Return True iff ISM Settings.enable_customer_portal == 1 or Demo Mode is active (fails closed)."""
	resolved = settings if settings is not None else _get_settings()
	if is_demo_mode(resolved):
		return True
	return cint(getattr(resolved, "enable_customer_portal", 0)) == 1


def assert_portal_enabled(settings: Any = None) -> None:
	"""Raise frappe.PermissionError unless Customer Portal is enabled or Demo Mode is active."""
	if not is_portal_enabled(settings):
		frappe.throw(
			_("The Customer Portal is currently disabled."),
			frappe.PermissionError,
		)


def clear_portal_auth_rate_limits() -> None:
	"""Clear portal auth link-exchange, noop OTP, invoice PDF, and P1 comms rate-limit keys (for hermetic tests)."""
	clear_comms_rate_limits()
	cache = _cache_or_none()
	if cache is None:
		return
	for prefix in (_PORTAL_AUTH_RL_PREFIX, _PORTAL_NOOP_OTP_PREFIX, _PORTAL_INVOICE_PDF_RL_PREFIX):
		try:
			if hasattr(cache, "delete_keys"):
				cache.delete_keys(f"{prefix}:*")
		except Exception as exc:
			frappe.logger("ism.portal.auth").warning(
				"Failed to clear portal rate-limit keys for prefix %s: %s",
				prefix,
				exc,
				exc_info=True,
			)


def create_booking_portal_link(schedule_entry: str) -> str:
	"""FROZEN EXPORT FOR PROJECT 5 (plan_p5_website_self_serve_booking.md).

	Generates a 256-bit cryptographically random token for `schedule_entry`, persists ONLY
	SHA-256(token) + expiry (portal_booking_token_ttl_days) on `Schedule Entry` under FOR UPDATE lock,
	and returns `<site_url>/portal?booking_token=<raw_token>`.
	"""
	if not isinstance(schedule_entry, str) or not schedule_entry.strip():
		frappe.throw(_("Schedule Entry is required."), frappe.ValidationError)

	se_name = schedule_entry.strip()
	locked_rows = list(
		frappe.db.sql_list(
			"""
			SELECT name
			FROM `tabSchedule Entry`
			WHERE name = %s
			FOR UPDATE
			""",
			(se_name,),
		)
	)
	if not locked_rows:
		frappe.throw(_("Schedule Entry {0} not found.").format(se_name), frappe.DoesNotExistError)

	ttl_days = get_conf_int(
		"portal_booking_token_ttl_days",
		PORTAL_BOOKING_TOKEN_DEFAULT_TTL_DAYS,
		min_value=PORTAL_BOOKING_TOKEN_TTL_MIN_DAYS,
		max_value=PORTAL_BOOKING_TOKEN_TTL_MAX_DAYS,
	)

	raw_token = secrets.token_urlsafe(32)
	token_hash = hash_portal_token(raw_token)
	expires_at = add_to_date(now_datetime(), days=ttl_days)

	frappe.db.set_value(
		"Schedule Entry",
		se_name,
		{
			"portal_booking_token_hash": token_hash,
			"portal_booking_token_expires_at": expires_at,
		},
		update_modified=False,
	)

	base_url = get_url().rstrip("/")
	return f"{base_url}/portal?booking_token={raw_token}"


def get_public_portal_branding() -> dict[str, Any]:
	"""Return strictly non-sensitive public branding for Path 2 unauthenticated landing.

	Contains ZERO customer, vehicle, RO, or schedule PII.
	"""
	settings = _get_settings()
	portal_enabled = is_portal_enabled(settings)

	default_company = (
		frappe.defaults.get_global_default("company")
		or frappe.db.get_single_value("Global Defaults", "default_company")
		or frappe.db.get_value("Company", {}, "name")
	)
	company_row = (
		frappe.db.get_value("Company", default_company, ["company_name", "phone_no"], as_dict=True)
		if default_company
		else None
	)

	company_name = (
		((company_row.get("company_name") or "").strip() if company_row else "")
		or (default_company or "").strip()
		or "ISM Auto Service"
	)
	support_phone = (company_row.get("phone_no") or "").strip() if company_row else ""
	pickup_hours_text = (
		(getattr(settings, "portal_pickup_hours_text", None) or "").strip()
		or _format_operating_hours_fallback(settings)
	)
	otp_cfg = _get_otp_config(settings)

	return {
		"portal_enabled": portal_enabled,
		"demo_mode": is_demo_mode(settings),
		"company_name": company_name,
		"support_phone": support_phone,
		"pickup_hours_text": pickup_hours_text,
		"otp_code_length": otp_cfg["code_length"],
		"otp_resend_cooldown_seconds": otp_cfg["cooldown_seconds"],
	}


def resolve_customer_phone_e164(
	customer: str | None = None,
	*,
	contact_person: str | None = None,
	fallback_phone: str | None = None,
) -> str | None:
	"""Resolve and E.164-normalize a customer's mobile phone from Contact, Customer, or fallback_phone."""
	settings = _get_settings()
	default_cc = _get_default_country_code(settings)

	checked_contacts: set[str] = set()

	if isinstance(contact_person, str) and contact_person.strip():
		clean_contact = contact_person.strip()
		checked_contacts.add(clean_contact)
		for candidate in _get_contact_phones(clean_contact):
			normalized = _try_normalize_phone(candidate, default_cc)
			if normalized:
				return normalized

	if isinstance(customer, str) and customer.strip():
		clean_customer = customer.strip()
		cust_row = frappe.db.get_value(
			"Customer",
			clean_customer,
			["mobile_no", "customer_primary_contact"],
			as_dict=True,
		)
		if cust_row:
			normalized = _try_normalize_phone(cust_row.get("mobile_no"), default_cc)
			if normalized:
				return normalized

			primary_contact = (cust_row.get("customer_primary_contact") or "").strip()
			if primary_contact and primary_contact not in checked_contacts:
				checked_contacts.add(primary_contact)
				for candidate in _get_contact_phones(primary_contact):
					normalized = _try_normalize_phone(candidate, default_cc)
					if normalized:
						return normalized

		linked_contacts = frappe.db.sql(
			"""
			SELECT c.name
			FROM `tabContact` c
			INNER JOIN `tabDynamic Link` dl
				ON dl.parent = c.name
				AND dl.parenttype = 'Contact'
				AND dl.parentfield = 'links'
				AND dl.link_doctype = 'Customer'
				AND dl.link_name = %s
			ORDER BY IFNULL(c.is_primary_contact, 0) DESC, c.modified DESC
			""",
			(clean_customer,),
			as_dict=True,
		)
		for row in linked_contacts:
			cname = (row.get("name") or "").strip()
			if not cname or cname in checked_contacts:
				continue
			checked_contacts.add(cname)
			for candidate in _get_contact_phones(cname):
				normalized = _try_normalize_phone(candidate, default_cc)
				if normalized:
					return normalized

	return _try_normalize_phone(fallback_phone, default_cc)


def resolve_subjects_for_phone(phone_e164: str) -> dict[str, list[str]]:
	"""Find all Customer IDs and provisional Schedule Entry IDs matching `phone_e164`.

	Matches normalized E.164 across Customer.mobile_no, Dynamic-Link Contact (mobile_no, phone,
	Contact Phone), primary Customer Contacts, and Schedule Entry.provisional_phone by filtering
	last-10-digit SQL candidates and confirming exact normalize_phone_e164() equality in Python.
	"""
	settings = _get_settings()
	default_cc = _get_default_country_code(settings)
	target_e164 = _try_normalize_phone(phone_e164, default_cc)
	if not target_e164:
		return {"customers": [], "schedule_entries": []}

	suffix_len, suffix = _phone_digit_suffix(target_e164)
	if not suffix:
		return {"customers": [], "schedule_entries": []}

	matched_customers: set[str] = set()
	matched_schedule_entries: set[str] = set()

	# 1. Customer.mobile_no
	customer_rows = frappe.db.sql(
		"""
		SELECT name, mobile_no
		FROM `tabCustomer`
		WHERE mobile_no IS NOT NULL
			AND mobile_no != ''
			AND RIGHT(REGEXP_REPLACE(mobile_no, '[^0-9]', ''), %s) = %s
		""",
		(suffix_len, suffix),
		as_dict=True,
	)
	for row in customer_rows:
		if _try_normalize_phone(row.get("mobile_no"), default_cc) == target_e164:
			matched_customers.add(row["name"])

	# 2. Dynamic-Link Contact (mobile_no / phone)
	contact_rows = frappe.db.sql(
		"""
		SELECT dl.link_name AS customer, c.mobile_no, c.phone
		FROM `tabContact` c
		INNER JOIN `tabDynamic Link` dl
			ON dl.parent = c.name
			AND dl.parenttype = 'Contact'
			AND dl.parentfield = 'links'
			AND dl.link_doctype = 'Customer'
		INNER JOIN `tabCustomer` cust
			ON cust.name = dl.link_name
		WHERE (
			(c.mobile_no IS NOT NULL AND c.mobile_no != ''
				AND RIGHT(REGEXP_REPLACE(c.mobile_no, '[^0-9]', ''), %s) = %s)
			OR (c.phone IS NOT NULL AND c.phone != ''
				AND RIGHT(REGEXP_REPLACE(c.phone, '[^0-9]', ''), %s) = %s)
		)
		""",
		(suffix_len, suffix, suffix_len, suffix),
		as_dict=True,
	)
	for row in contact_rows:
		if (
			_try_normalize_phone(row.get("mobile_no"), default_cc) == target_e164
			or _try_normalize_phone(row.get("phone"), default_cc) == target_e164
		):
			matched_customers.add(row["customer"])

	# 3. Dynamic-Link Contact Phone child table
	contact_phone_rows = frappe.db.sql(
		"""
		SELECT dl.link_name AS customer, cp.phone
		FROM `tabContact Phone` cp
		INNER JOIN `tabDynamic Link` dl
			ON dl.parent = cp.parent
			AND dl.parenttype = 'Contact'
			AND dl.parentfield = 'links'
			AND dl.link_doctype = 'Customer'
		INNER JOIN `tabCustomer` cust
			ON cust.name = dl.link_name
		WHERE cp.phone IS NOT NULL
			AND cp.phone != ''
			AND RIGHT(REGEXP_REPLACE(cp.phone, '[^0-9]', ''), %s) = %s
		""",
		(suffix_len, suffix),
		as_dict=True,
	)
	for row in contact_phone_rows:
		if _try_normalize_phone(row.get("phone"), default_cc) == target_e164:
			matched_customers.add(row["customer"])

	# 4. Customer.customer_primary_contact (even when Dynamic Link is absent)
	primary_contact_rows = frappe.db.sql(
		"""
		SELECT cust.name AS customer, c.mobile_no, c.phone
		FROM `tabCustomer` cust
		INNER JOIN `tabContact` c
			ON c.name = cust.customer_primary_contact
		WHERE (
			(c.mobile_no IS NOT NULL AND c.mobile_no != ''
				AND RIGHT(REGEXP_REPLACE(c.mobile_no, '[^0-9]', ''), %s) = %s)
			OR (c.phone IS NOT NULL AND c.phone != ''
				AND RIGHT(REGEXP_REPLACE(c.phone, '[^0-9]', ''), %s) = %s)
		)
		""",
		(suffix_len, suffix, suffix_len, suffix),
		as_dict=True,
	)
	for row in primary_contact_rows:
		if (
			_try_normalize_phone(row.get("mobile_no"), default_cc) == target_e164
			or _try_normalize_phone(row.get("phone"), default_cc) == target_e164
		):
			matched_customers.add(row["customer"])

	primary_cp_rows = frappe.db.sql(
		"""
		SELECT cust.name AS customer, cp.phone
		FROM `tabCustomer` cust
		INNER JOIN `tabContact Phone` cp
			ON cp.parent = cust.customer_primary_contact
		WHERE cp.phone IS NOT NULL
			AND cp.phone != ''
			AND RIGHT(REGEXP_REPLACE(cp.phone, '[^0-9]', ''), %s) = %s
		""",
		(suffix_len, suffix),
		as_dict=True,
	)
	for row in primary_cp_rows:
		if _try_normalize_phone(row.get("phone"), default_cc) == target_e164:
			matched_customers.add(row["customer"])

	# 5. Schedule Entry.provisional_phone
	se_rows = frappe.db.sql(
		"""
		SELECT name, provisional_phone
		FROM `tabSchedule Entry`
		WHERE provisional_phone IS NOT NULL
			AND provisional_phone != ''
			AND RIGHT(REGEXP_REPLACE(provisional_phone, '[^0-9]', ''), %s) = %s
		""",
		(suffix_len, suffix),
		as_dict=True,
	)
	for row in se_rows:
		if _try_normalize_phone(row.get("provisional_phone"), default_cc) == target_e164:
			matched_schedule_entries.add(row["name"])

	return {
		"customers": sorted(matched_customers),
		"schedule_entries": sorted(matched_schedule_entries),
	}


def exchange_ro_approval_token(
	raw_token: str,
	*,
	client_ip: str | None = None,
	user_agent: str | None = None,
	set_response_cookie: bool = True,
) -> dict[str, Any]:
	"""Path 1 (Zero OTP Friction): Exchange Repair Order.approval_token into persistent session cookie."""
	assert_portal_enabled()
	_enforce_link_exchange_rate_limit("ro_token", raw_token, client_ip=client_ip)

	if not isinstance(raw_token, str) or not raw_token.strip():
		return {"valid": False, "error": _(_INVALID_LINK_MSG)}

	clean_token = raw_token.strip()
	row = frappe.db.get_value(
		"Repair Order",
		{"approval_token": clean_token},
		["name", "customer", "contact_person", "approval_token", "approval_token_expiry"],
		as_dict=True,
	)
	if not row or not hmac.compare_digest(clean_token, (row.get("approval_token") or "").strip()):
		return {"valid": False, "error": _(_INVALID_LINK_MSG)}

	if row.get("approval_token_expiry") and now_datetime() > get_datetime(row["approval_token_expiry"]):
		return {"valid": False, "error": _(_INVALID_LINK_MSG)}

	resolved_phone = resolve_customer_phone_e164(
		row.get("customer"),
		contact_person=row.get("contact_person"),
	)
	session_info = issue_portal_session(
		auth_method="magic_link",
		scope_type="repair_order",
		customer=row.get("customer"),
		phone_e164=resolved_phone,
		repair_order=row["name"],
		source_magic_token=clean_token,
		client_ip=client_ip,
		user_agent=user_agent,
		set_response_cookie=set_response_cookie,
	)
	return {
		"valid": True,
		"session": session_info,
		"repair_order": row["name"],
	}


def exchange_booking_token(
	raw_token: str,
	*,
	client_ip: str | None = None,
	user_agent: str | None = None,
	set_response_cookie: bool = True,
) -> dict[str, Any]:
	"""Path 1 (Zero OTP Friction for P5 booking links): Exchange hashed booking token into session cookie."""
	assert_portal_enabled()
	_enforce_link_exchange_rate_limit("booking_token", raw_token, client_ip=client_ip)

	if not isinstance(raw_token, str) or not raw_token.strip():
		return {"valid": False, "error": _(_INVALID_LINK_MSG)}

	clean_token = raw_token.strip()
	token_hash = hash_portal_token(clean_token)
	row = frappe.db.get_value(
		"Schedule Entry",
		{"portal_booking_token_hash": token_hash},
		[
			"name",
			"customer",
			"repair_order",
			"provisional_phone",
			"portal_booking_token_hash",
			"portal_booking_token_expires_at",
		],
		as_dict=True,
	)
	if not row or not hmac.compare_digest(token_hash, (row.get("portal_booking_token_hash") or "").strip()):
		return {"valid": False, "error": _(_INVALID_LINK_MSG)}

	expires_at = row.get("portal_booking_token_expires_at")
	if not expires_at or now_datetime() > get_datetime(expires_at):
		return {"valid": False, "error": _(_INVALID_LINK_MSG)}

	resolved_phone = resolve_customer_phone_e164(
		row.get("customer"),
		fallback_phone=row.get("provisional_phone"),
	)
	session_info = issue_portal_session(
		auth_method="magic_link",
		scope_type="booking",
		customer=row.get("customer"),
		phone_e164=resolved_phone,
		repair_order=row.get("repair_order") or None,
		schedule_entry=row["name"],
		source_magic_token=clean_token,
		client_ip=client_ip,
		user_agent=user_agent,
		set_response_cookie=set_response_cookie,
	)
	return {
		"valid": True,
		"session": session_info,
		"schedule_entry": row["name"],
		"repair_order": row.get("repair_order") or None,
	}


def request_portal_login_otp(
	raw_phone: str,
	*,
	client_ip: str | None = None,
	user_agent: str | None = None,
) -> dict[str, Any]:
	"""Path 2 (Public Entry / Cross-Device Re-Entry — SMS ONLY, ZERO Email Fallback).

	Rejects non-string/email inputs, enforces uniform per-IP/per-phone/cooldown buckets,
	delegates known phones to P1 request_sms_otp, and returns an indistinguishable synthetic
	challenge for unknown phones with zero SMS dispatched.
	"""
	assert_portal_enabled()

	if not isinstance(raw_phone, str) or not raw_phone.strip():
		frappe.throw(_("Please enter a valid mobile phone number."), frappe.ValidationError)

	if "@" in raw_phone:
		frappe.throw(
			_("Portal sign-in uses SMS verification only. Email addresses are not supported."),
			frappe.ValidationError,
		)

	settings = _get_settings()
	default_cc = _get_default_country_code(settings)
	try:
		phone_e164 = normalize_phone_e164(raw_phone, default_country_code=default_cc)
	except ValueError:
		frappe.throw(_("Please enter a valid mobile phone number."), frappe.ValidationError)

	if is_demo_mode(settings):
		challenge_id = f"demo-{secrets.token_urlsafe(12)}"
		_DEMO_PORTAL_CHALLENGES[challenge_id] = phone_e164
		cache = _cache_or_none()
		if cache is not None:
			cache.set_value(f"{_PORTAL_DEMO_OTP_PREFIX}:{challenge_id}", phone_e164, expires_in_sec=300)
		payload = OTPChallengeResult(
			success=True,
			challenge_id=challenge_id,
			phone_masked=mask_phone_e164(phone_e164),
			expires_in_seconds=300,
			resend_available_in_seconds=5,
		).to_dict()
		payload["demo_mode"] = True
		payload["demo_code"] = "000000"
		payload["message"] = _("Demo Mode: Enter 000000 to sign in (SMS bypassed).")
		return payload

	subjects = resolve_subjects_for_phone(phone_e164)
	if subjects["customers"] or subjects["schedule_entries"]:
		result = request_sms_otp(
			phone_e164,
			purpose="portal_login",
			client_ip=client_ip,
			user_agent=user_agent,
		)
		return result.to_dict()

	# Unknown phone number: enforce identical lockout, opt-out, rate-limit & cooldown buckets,
	# send ZERO SMS, and return the identical uniform opaque challenge payload (anti-enumeration).
	cfg = _get_otp_config(settings)
	phone_masked = mask_phone_e164(phone_e164)
	phone_hash = _hash_phone(phone_e164)
	resolved_ip = get_client_ip(client_ip)[:140]

	lock_info = _get_noop_lockout(phone_hash)
	if lock_info["locked"]:
		return OTPChallengeResult(
			success=False,
			phone_masked=phone_masked,
			resend_available_in_seconds=lock_info["retry_after_seconds"],
			locked_until=lock_info["locked_until"],
			error=_("Too many failed verification attempts. Please try again later."),
			error_code="LOCKED_OUT",
		).to_dict()

	raw_enforce = getattr(settings, "sms_enforce_opt_out", 1)
	enforce_opt_out = raw_enforce is None or cint(raw_enforce) != 0
	if enforce_opt_out and is_phone_opted_out(
		phone_e164, default_country_code=default_cc
	):
		return OTPChallengeResult(
			success=False,
			phone_masked=phone_masked,
			error=_(
				"SMS delivery is opted out for this number. Text START to re-enable verification codes."
			),
			error_code="OPTED_OUT",
		).to_dict()

	existing_cd_ttl = _get_phone_cooldown_ttl(phone_hash, cfg["cooldown_seconds"])
	if existing_cd_ttl > 0:
		return OTPChallengeResult(
			success=False,
			phone_masked=phone_masked,
			resend_available_in_seconds=existing_cd_ttl,
			error=_("Please wait before requesting another verification code."),
			error_code="COOLDOWN_ACTIVE",
		).to_dict()

	ip_rl_key = f"{_OTP_IP_RL_PREFIX}:{resolved_ip}"
	ip_ok, ip_ttl = _check_and_increment_hourly_counter(ip_rl_key, cfg["ip_limit"])
	if not ip_ok:
		return OTPChallengeResult(
			success=False,
			phone_masked=phone_masked,
			resend_available_in_seconds=ip_ttl,
			error=_("Too many verification code requests from this IP address. Please try again later."),
			error_code="RATE_LIMITED",
		).to_dict()

	phone_rl_key = f"{_OTP_PHONE_RL_PREFIX}:{phone_hash}"
	phone_ok, phone_ttl = _check_and_increment_hourly_counter(phone_rl_key, cfg["phone_limit"])
	if not phone_ok:
		return OTPChallengeResult(
			success=False,
			phone_masked=phone_masked,
			resend_available_in_seconds=phone_ttl,
			error=_("Too many verification code requests for this phone number. Please try again later."),
			error_code="RATE_LIMITED",
		).to_dict()

	cooldown_ok, cooldown_ttl = _acquire_resend_cooldown(phone_hash, cfg["cooldown_seconds"])
	if not cooldown_ok:
		_decrement_counter_best_effort(phone_rl_key)
		_decrement_counter_best_effort(ip_rl_key)
		return OTPChallengeResult(
			success=False,
			phone_masked=phone_masked,
			resend_available_in_seconds=cooldown_ttl,
			error=_("Please wait before requesting another verification code."),
			error_code="COOLDOWN_ACTIVE",
		).to_dict()

	challenge_id = secrets.token_urlsafe(24)
	cache = _cache_or_none()
	if cache is not None:
		expires_at = add_to_date(now_datetime(), seconds=cfg["ttl_seconds"])
		cache.set_value(
			f"{_PORTAL_NOOP_OTP_PREFIX}:{challenge_id}",
			{
				"phone_hash": phone_hash,
				"attempts": 0,
				"max_attempts": cfg["max_attempts"],
				"status": "Pending",
				"locked_until": None,
				"expires_at": str(expires_at),
			},
			expires_in_sec=cfg["ttl_seconds"],
		)

	return OTPChallengeResult(
		success=True,
		challenge_id=challenge_id,
		phone_masked=phone_masked,
		expires_in_seconds=cfg["ttl_seconds"],
		resend_available_in_seconds=cfg["cooldown_seconds"],
	).to_dict()


def verify_portal_login_otp(
	challenge_id: str,
	code: str,
	*,
	raw_phone: str | None = None,
	client_ip: str | None = None,
	user_agent: str | None = None,
	upgrade_existing_session: bool = False,
	set_response_cookie: bool = True,
) -> dict[str, Any]:
	"""Verify SMS OTP challenge and issue or rotate a customer-scoped persistent portal session."""
	assert_portal_enabled()
	clean_challenge_id = challenge_id.strip() if isinstance(challenge_id, str) else ""
	clean_code = code.strip() if isinstance(code, str) else ""
	if not clean_challenge_id or not clean_code:
		return _generic_otp_verify_failure(clean_challenge_id)

	settings = _get_settings()
	default_cc = _get_default_country_code(settings)

	normalized_phone: str | None = None
	if raw_phone is not None:
		normalized_phone = _try_normalize_phone(raw_phone, default_cc)
		if not normalized_phone:
			return _generic_otp_verify_failure(clean_challenge_id)

	# Handle synthetic non-enumerating noop challenges identically to invalid real codes
	# (including per-phone lockout parity after max_attempts).
	noop_key = f"{_PORTAL_NOOP_OTP_PREFIX}:{clean_challenge_id}"
	cache = _cache_or_none()
	noop_marker = cache.get_value(noop_key) if cache is not None else None
	if noop_marker is not None:
		if isinstance(noop_marker, dict):
			marker_phone_hash = str(noop_marker.get("phone_hash") or "")
			if noop_marker.get("status") == "Locked":
				return {
					"verified": False,
					"challenge_id": clean_challenge_id,
					"session": None,
					"locked_until": noop_marker.get("locked_until"),
					"error": _("Too many failed verification attempts. Please try again later."),
					"error_code": "LOCKED_OUT",
				}
			if normalized_phone and marker_phone_hash and _hash_phone(normalized_phone) != marker_phone_hash:
				return _generic_otp_verify_failure(clean_challenge_id)

			now = now_datetime()
			expires_at_raw = noop_marker.get("expires_at")
			expires_at_dt = get_datetime(expires_at_raw) if expires_at_raw else None
			if expires_at_dt is not None and now > expires_at_dt:
				cache.delete_value(noop_key)
				return _generic_otp_verify_failure(clean_challenge_id)

			lock_info = _get_noop_lockout(marker_phone_hash)
			if lock_info["locked"]:
				return {
					"verified": False,
					"challenge_id": clean_challenge_id,
					"session": None,
					"locked_until": lock_info["locked_until"],
					"error": _("Too many failed verification attempts. Please try again later."),
					"error_code": "LOCKED_OUT",
				}

			cfg = _get_otp_config(settings)
			attempts = cint(noop_marker.get("attempts") or 0) + 1
			max_attempts = cint(noop_marker.get("max_attempts") or cfg["max_attempts"])
			if attempts >= max_attempts:
				locked_until = add_to_date(now, seconds=cfg["lockout_seconds"])
				locked_until_str = str(locked_until)
				_set_noop_lockout(marker_phone_hash, locked_until, cfg["lockout_seconds"])
				noop_marker["attempts"] = attempts
				noop_marker["status"] = "Locked"
				noop_marker["locked_until"] = locked_until_str
				cache.set_value(
					noop_key,
					noop_marker,
					expires_in_sec=max(cfg["ttl_seconds"], cfg["lockout_seconds"]),
				)
				return {
					"verified": False,
					"challenge_id": clean_challenge_id,
					"session": None,
					"locked_until": locked_until_str,
					"error": _("Too many failed verification attempts. Please try again later."),
					"error_code": "LOCKED_OUT",
				}

			noop_marker["attempts"] = attempts
			remaining_ttl = (
				max(1, int((expires_at_dt - now).total_seconds()))
				if expires_at_dt is not None
				else cfg["ttl_seconds"]
			)
			cache.set_value(noop_key, noop_marker, expires_in_sec=remaining_ttl)
		return _generic_otp_verify_failure(clean_challenge_id)

	source_challenge_id: str | None = None
	if is_demo_mode(settings) and clean_challenge_id.startswith("demo-"):
		demo_key = f"{_PORTAL_DEMO_OTP_PREFIX}:{clean_challenge_id}"
		demo_phone = cache.get_value(demo_key) if cache is not None else None
		if not demo_phone:
			demo_phone = _DEMO_PORTAL_CHALLENGES.get(clean_challenge_id)
		if not demo_phone or not clean_code.isdigit() or not (4 <= len(clean_code) <= 8):
			return _generic_otp_verify_failure(clean_challenge_id)
		if normalized_phone and normalized_phone != demo_phone:
			return _generic_otp_verify_failure(clean_challenge_id)
		if cache is not None:
			cache.delete_value(demo_key)
		_DEMO_PORTAL_CHALLENGES.pop(clean_challenge_id, None)
		verified_phone = str(demo_phone)
	else:
		verify_result = verify_sms_otp(
			clean_challenge_id,
			clean_code,
			phone=normalized_phone,
			purpose="portal_login",
			client_ip=client_ip,
			consume=True,
		)
		if not verify_result.verified:
			if verify_result.error_code == "LOCKED_OUT":
				return {
					"verified": False,
					"challenge_id": verify_result.challenge_id or clean_challenge_id,
					"session": None,
					"locked_until": verify_result.locked_until,
					"error": verify_result.error,
					"error_code": "LOCKED_OUT",
				}
			return _generic_otp_verify_failure(verify_result.challenge_id or clean_challenge_id)

		verified_phone = verify_result.phone_e164
		source_challenge_id = verify_result.challenge_id

	subjects = resolve_subjects_for_phone(verified_phone or "")
	primary_customer = subjects["customers"][0] if subjects["customers"] else None
	primary_schedule_entry = (
		subjects["schedule_entries"][0]
		if (not primary_customer and subjects["schedule_entries"])
		else None
	)

	session_info: PortalSessionInfo
	if upgrade_existing_session:
		existing = verify_portal_session(touch=False)
		if existing is not None and existing.phone_e164 == verified_phone:
			session_info = rotate_portal_session(
				customer=primary_customer,
				scope_type="customer",
				set_response_cookie=set_response_cookie,
			)
		else:
			if existing is not None:
				revoke_portal_session(
					session_id=existing.session_id,
					reason="Upgraded via SMS OTP",
					clear_response_cookie=False,
				)
			session_info = issue_portal_session(
				auth_method="sms_otp",
				scope_type="customer",
				customer=primary_customer,
				phone_e164=verified_phone,
				schedule_entry=primary_schedule_entry,
				client_ip=client_ip,
				user_agent=user_agent,
				set_response_cookie=set_response_cookie,
			)
	else:
		session_info = issue_portal_session(
			auth_method="sms_otp",
			scope_type="customer",
			customer=primary_customer,
			phone_e164=verified_phone,
			schedule_entry=primary_schedule_entry,
			client_ip=client_ip,
			user_agent=user_agent,
			set_response_cookie=set_response_cookie,
		)

	return {
		"verified": True,
		"challenge_id": source_challenge_id or clean_challenge_id,
		"session": session_info,
		"customers": subjects["customers"],
		"schedule_entries": subjects["schedule_entries"],
	}


def get_active_portal_session(
	*,
	touch: bool = True,
	cookie_value: str | None = None,
) -> PortalSessionInfo | None:
	"""Path 3 (Returning Device Continuity): Resolve active portal session from cookie."""
	return verify_portal_session(cookie_value=cookie_value, touch=touch)


def require_portal_session(
	*,
	touch: bool = True,
	cookie_value: str | None = None,
) -> PortalSessionInfo:
	"""Resolve active portal session or raise frappe.AuthenticationError."""
	assert_portal_enabled()
	session = get_active_portal_session(touch=touch, cookie_value=cookie_value)
	if session is None:
		frappe.throw(
			_("Please sign in to access the Customer Portal."),
			frappe.AuthenticationError,
		)
	return session


def sign_out_portal_session(
	*,
	reason: str = "Customer signed out on device",
	cookie_value: str | None = None,
	session_id: str | None = None,
) -> dict[str, Any]:
	"""Revoke active portal session server-side and clear the response cookie."""
	revoked = revoke_portal_session(
		cookie_value=cookie_value,
		session_id=session_id,
		reason=reason,
		clear_response_cookie=True,
	)
	return {"signed_out": True, "revoked": bool(revoked)}


def list_accessible_visit_keys(session: PortalSessionInfo) -> dict[str, list[str]]:
	"""Compute authoritative {'repair_orders': [...], 'schedule_entries': [...]} for `session.scope_type`.

	- repair_order: ONLY [session.repair_order] + Schedule Entries where repair_order == session.repair_order.
	- booking: ONLY [session.schedule_entry] + converted [se.repair_order] if se.repair_order is set.
	- customer: All ROs for matched Customer IDs + all Schedule Entries linked to those Customers,
	  those ROs, or matching provisional_phone == session.phone_e164.
	"""
	if not isinstance(session, PortalSessionInfo) or session.status != "Active":
		return {"repair_orders": [], "schedule_entries": []}

	if session.scope_type == "repair_order":
		ro_name = (session.repair_order or "").strip()
		if not ro_name or not frappe.db.exists("Repair Order", ro_name):
			return {"repair_orders": [], "schedule_entries": []}
		se_names = frappe.get_all(
			"Schedule Entry",
			filters={"repair_order": ro_name},
			pluck="name",
			order_by="name asc",
		)
		return {
			"repair_orders": [ro_name],
			"schedule_entries": sorted(set(se_names)),
		}

	if session.scope_type == "booking":
		se_name = (session.schedule_entry or "").strip()
		if not se_name:
			return {"repair_orders": [], "schedule_entries": []}
		se_row = frappe.db.get_value(
			"Schedule Entry",
			se_name,
			["name", "repair_order"],
			as_dict=True,
		)
		if not se_row:
			return {"repair_orders": [], "schedule_entries": []}
		repair_orders: list[str] = []
		converted_ro = (se_row.get("repair_order") or "").strip()
		if converted_ro and frappe.db.exists("Repair Order", converted_ro):
			repair_orders.append(converted_ro)
		return {
			"repair_orders": repair_orders,
			"schedule_entries": [se_row["name"]],
		}

	if session.scope_type == "customer":
		matched_customers: set[str] = set()
		matched_se: set[str] = set()
		matched_ro: set[str] = set()

		session_customer = (session.customer or "").strip()
		if session_customer and frappe.db.exists("Customer", session_customer):
			matched_customers.add(session_customer)

		if session.phone_e164:
			subjects = resolve_subjects_for_phone(session.phone_e164)
			matched_customers.update(subjects["customers"])
			matched_se.update(subjects["schedule_entries"])

		if matched_customers:
			customer_ros = frappe.get_all(
				"Repair Order",
				filters={"customer": ["in", sorted(matched_customers)]},
				pluck="name",
			)
			matched_ro.update(customer_ros)

			customer_ses = frappe.get_all(
				"Schedule Entry",
				filters={"customer": ["in", sorted(matched_customers)]},
				pluck="name",
			)
			matched_se.update(customer_ses)

		# Follow any provisional Schedule Entry already converted to a Repair Order.
		if matched_se:
			converted_ros = frappe.get_all(
				"Schedule Entry",
				filters={
					"name": ["in", sorted(matched_se)],
					"repair_order": ["is", "set"],
				},
				pluck="repair_order",
			)
			for ro_name in converted_ros:
				if ro_name and frappe.db.exists("Repair Order", ro_name):
					matched_ro.add(ro_name)

		# Include Schedule Entries linked to any accessible Repair Order.
		if matched_ro:
			ro_ses = frappe.get_all(
				"Schedule Entry",
				filters={"repair_order": ["in", sorted(matched_ro)]},
				pluck="name",
			)
			matched_se.update(ro_ses)

		return {
			"repair_orders": sorted(matched_ro),
			"schedule_entries": sorted(matched_se),
		}

	return {"repair_orders": [], "schedule_entries": []}


def assert_session_owns_ro(session: PortalSessionInfo, repair_order: str) -> None:
	"""Enforce RO ownership for `session`; raise uniform frappe.PermissionError on mismatch."""
	if not isinstance(repair_order, str) or not repair_order.strip():
		frappe.throw(_(_PERMISSION_DENIED_MSG), frappe.PermissionError)

	clean_ro = repair_order.strip()
	accessible = list_accessible_visit_keys(session)
	if clean_ro not in accessible["repair_orders"]:
		frappe.throw(_(_PERMISSION_DENIED_MSG), frappe.PermissionError)


def assert_session_owns_schedule_entry(session: PortalSessionInfo, schedule_entry: str) -> None:
	"""Enforce Schedule Entry ownership for `session`; raise uniform frappe.PermissionError on mismatch."""
	if not isinstance(schedule_entry, str) or not schedule_entry.strip():
		frappe.throw(_(_PERMISSION_DENIED_MSG), frappe.PermissionError)

	clean_se = schedule_entry.strip()
	accessible = list_accessible_visit_keys(session)
	if clean_se not in accessible["schedule_entries"]:
		frappe.throw(_(_PERMISSION_DENIED_MSG), frappe.PermissionError)


def is_ro_mutating_locked(ro_status: str | None) -> bool:
	"""Return True when ro_status is in RO_CLOSED_LOCKED_STATUSES ('Closed / Released', 'Cancelled')."""
	return isinstance(ro_status, str) and ro_status.strip() in RO_CLOSED_LOCKED_STATUSES


def assert_ro_mutating_unlocked(ro_status: str | None) -> None:
	"""Raise frappe.ValidationError when the Repair Order is locked against portal mutations."""
	if is_ro_mutating_locked(ro_status):
		frappe.throw(
			_("This repair order is closed and can no longer be modified from the portal."),
			frappe.ValidationError,
		)


def is_phone_verified_session(session: PortalSessionInfo | None) -> bool:
	"""Return True iff `session` is an active phone-verified portal session (`sms_otp` or `booking_otp`)."""
	return bool(
		isinstance(session, PortalSessionInfo)
		and session.status == "Active"
		and session.auth_method in ("sms_otp", "booking_otp")
		and (session.phone_e164 or "").strip()
	)


def _get_contact_name_and_email(contact_name: str | None) -> tuple[str, str]:
	if not isinstance(contact_name, str) or not contact_name.strip():
		return "", ""
	clean_name = contact_name.strip()
	row = frappe.db.get_value(
		"Contact",
		clean_name,
		["full_name", "first_name", "last_name", "email_id"],
		as_dict=True,
	)
	if not row:
		return "", ""

	full_name = (row.get("full_name") or "").strip()
	if not full_name:
		full_name = " ".join(
			part
			for part in ((row.get("first_name") or "").strip(), (row.get("last_name") or "").strip())
			if part
		)
	email = (row.get("email_id") or "").strip()
	if not email:
		child_rows = frappe.db.sql(
			"""
			SELECT email_id
			FROM `tabContact Email`
			WHERE parent = %s AND email_id IS NOT NULL AND email_id != ''
			ORDER BY IFNULL(is_primary, 0) DESC, idx ASC
			LIMIT 1
			""",
			(clean_name,),
			as_dict=True,
		)
		if child_rows:
			email = (child_rows[0].get("email_id") or "").strip()

	return full_name, email


def _resolve_session_visit_rows(
	session: PortalSessionInfo,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
	accessible = list_accessible_visit_keys(session)
	ro_names = accessible["repair_orders"]
	se_names = accessible["schedule_entries"]

	ro_rows = (
		frappe.get_all(
			"Repair Order",
			filters={"name": ["in", ro_names]},
			fields=["name", "customer", "contact_person", "vehicle", "modified"],
			order_by="modified desc",
			ignore_permissions=True,
		)
		if ro_names
		else []
	)
	se_rows = (
		frappe.get_all(
			"Schedule Entry",
			filters={"name": ["in", se_names]},
			fields=[
				"name",
				"customer",
				"repair_vehicle",
				"provisional_customer_name",
				"provisional_email",
				"provisional_vehicle_json",
				"modified",
				"creation",
			],
			order_by="modified desc, creation desc",
			ignore_permissions=True,
		)
		if se_names
		else []
	)
	return ro_rows, se_rows


def _resolve_session_vehicle_scope(
	session: PortalSessionInfo,
	*,
	ro_rows: list[dict[str, Any]] | None = None,
	se_rows: list[dict[str, Any]] | None = None,
) -> tuple[set[str], set[str]]:
	"""Return (accessible_customers_for_vehicles, accessible_vehicle_ids) strictly scoped to `session`."""
	if ro_rows is None or se_rows is None:
		ro_rows, se_rows = _resolve_session_visit_rows(session)

	accessible_vehicle_ids: set[str] = set()
	for row in ro_rows:
		vid = (row.get("vehicle") or "").strip()
		if vid:
			accessible_vehicle_ids.add(vid)
	for row in se_rows:
		vid = (row.get("repair_vehicle") or "").strip()
		if vid:
			accessible_vehicle_ids.add(vid)

	vehicle_customers: set[str] = set()
	if session.scope_type == "customer":
		session_customer = (session.customer or "").strip()
		if session_customer and frappe.db.exists("Customer", session_customer):
			vehicle_customers.add(session_customer)
		if session.phone_e164:
			subjects = resolve_subjects_for_phone(session.phone_e164)
			vehicle_customers.update(subjects["customers"])
		for row in ro_rows:
			cust = (row.get("customer") or "").strip()
			if cust:
				vehicle_customers.add(cust)
		for row in se_rows:
			cust = (row.get("customer") or "").strip()
			if cust:
				vehicle_customers.add(cust)

	return vehicle_customers, accessible_vehicle_ids


def resolve_session_booking_prefill(session: PortalSessionInfo) -> dict[str, Any]:
	"""Resolve customer-safe contact defaults and saved/provisional vehicles for signed-in booking."""
	if not isinstance(session, PortalSessionInfo) or session.status != "Active":
		return {
			"customer_name": "",
			"phone": "",
			"phone_verified": False,
			"email": "",
			"vehicles": [],
		}

	ro_rows, se_rows = _resolve_session_visit_rows(session)
	vehicle_customers, accessible_vehicle_ids = _resolve_session_vehicle_scope(
		session,
		ro_rows=ro_rows,
		se_rows=se_rows,
	)

	# 1. Contact defaults strictly scoped to `session` (zero queries against dropped RO columns).
	candidate_customers: list[str] = []
	seen_customers: set[str] = set()
	for raw_cust in (
		session.customer,
		*(sorted(vehicle_customers) if session.scope_type == "customer" else ()),
		*(row.get("customer") for row in ro_rows),
		*(row.get("customer") for row in se_rows),
	):
		clean_cust = (raw_cust or "").strip() if isinstance(raw_cust, str) else ""
		if clean_cust and clean_cust not in seen_customers:
			seen_customers.add(clean_cust)
			candidate_customers.append(clean_cust)

	target_customer: str | None = None
	session_customer = (session.customer or "").strip()
	if session_customer and frappe.db.exists("Customer", session_customer):
		target_customer = session_customer
	elif len(candidate_customers) == 1 and frappe.db.exists("Customer", candidate_customers[0]):
		target_customer = candidate_customers[0]

	customer_name = ""
	email = ""
	checked_contacts: set[str] = set()

	if target_customer:
		cust_row = frappe.db.get_value(
			"Customer",
			target_customer,
			["customer_name", "email_id", "customer_primary_contact"],
			as_dict=True,
		)
		if cust_row:
			customer_name = (cust_row.get("customer_name") or "").strip()
			email = (cust_row.get("email_id") or "").strip()
			primary_contact = (cust_row.get("customer_primary_contact") or "").strip()
			if primary_contact and (not customer_name or not email):
				checked_contacts.add(primary_contact)
				c_name, c_email = _get_contact_name_and_email(primary_contact)
				if not customer_name and c_name:
					customer_name = c_name
				if not email and c_email:
					email = c_email

		if not customer_name or not email:
			linked_contacts = frappe.db.sql(
				"""
				SELECT c.name
				FROM `tabContact` c
				INNER JOIN `tabDynamic Link` dl
					ON dl.parent = c.name
					AND dl.parenttype = 'Contact'
					AND dl.parentfield = 'links'
					AND dl.link_doctype = 'Customer'
					AND dl.link_name = %s
				ORDER BY IFNULL(c.is_primary_contact, 0) DESC, c.modified DESC
				LIMIT 3
				""",
				(target_customer,),
				as_dict=True,
			)
			for row in linked_contacts:
				cname = (row.get("name") or "").strip()
				if not cname or cname in checked_contacts:
					continue
				checked_contacts.add(cname)
				c_name, c_email = _get_contact_name_and_email(cname)
				if not customer_name and c_name:
					customer_name = c_name
				if not email and c_email:
					email = c_email
				if customer_name and email:
					break

	if not customer_name or not email:
		for ro_row in ro_rows:
			contact_person = (ro_row.get("contact_person") or "").strip()
			if not contact_person or contact_person in checked_contacts:
				continue
			checked_contacts.add(contact_person)
			c_name, c_email = _get_contact_name_and_email(contact_person)
			if not customer_name and c_name:
				customer_name = c_name
			if not email and c_email:
				email = c_email
			if customer_name and email:
				break

	if not customer_name or not email:
		for se_row in se_rows:
			if not customer_name:
				prov_name = (se_row.get("provisional_customer_name") or "").strip()
				if prov_name:
					customer_name = prov_name
			if not email:
				prov_email = (se_row.get("provisional_email") or "").strip()
				if prov_email:
					email = prov_email
			if customer_name and email:
				break

	# 2. Saved Repair Vehicles (single-owner Phase 3 schema + accessible visit vehicles).
	rv_fields = [*VEHICLE_DISPLAY_FIELDS, "vehicle_generation", "customer"]
	rv_rows: list[dict[str, Any]] = []
	seen_rv_names: set[str] = set()

	if vehicle_customers:
		for row in frappe.get_all(
			"Repair Vehicle",
			filters={"customer": ["in", sorted(vehicle_customers)]},
			fields=rv_fields,
			order_by="modified desc",
			ignore_permissions=True,
		):
			if row.get("name") and row["name"] not in seen_rv_names:
				seen_rv_names.add(row["name"])
				rv_rows.append(row)

	if accessible_vehicle_ids:
		missing_ids = sorted(accessible_vehicle_ids - seen_rv_names)
		if missing_ids:
			for row in frappe.get_all(
				"Repair Vehicle",
				filters={"name": ["in", missing_ids]},
				fields=rv_fields,
				order_by="modified desc",
				ignore_permissions=True,
			):
				if row.get("name") and row["name"] not in seen_rv_names:
					seen_rv_names.add(row["name"])
					rv_rows.append(row)

	vehicles: list[dict[str, Any]] = []
	seen_vins: set[str] = set()
	seen_plates: set[str] = set()
	seen_fingerprints: set[tuple[str, int | None, str, str]] = set()

	for row in rv_rows:
		info = build_vehicle_display_dict(row, fallback=row.get("name"))
		model_year = cint(row.get("model_year")) or None
		vin_val = info.get("vin")
		plate_val = info.get("license_plate")
		model_val = info.get("model")
		color_val = info.get("color")

		if vin_val:
			seen_vins.add(vin_val)
		if plate_val:
			seen_plates.add(plate_val)
		seen_fingerprints.add(
			((model_val or "").lower(), model_year, (color_val or "").lower(), plate_val or "")
		)

		vehicles.append({
			"vehicle_id": row["name"],
			"model": model_val,
			"model_year": model_year,
			"vehicle_generation": (row.get("vehicle_generation") or "").strip() or None,
			"color": color_val,
			"license_plate": plate_val,
			"vin": vin_val,
			"manufacturer": info.get("manufacturer"),
			"display": info.get("display"),
			"compact_display": info.get("compact_display"),
		})

	# 3. Deduplicated provisional vehicles from accessible Schedule Entries.
	for se_row in se_rows:
		linked_rv = (se_row.get("repair_vehicle") or "").strip()
		if linked_rv and linked_rv in seen_rv_names:
			continue

		pv = parse_provisional_vehicle(se_row)
		if not any(
			(
				pv.get("model"),
				pv.get("year"),
				pv.get("color"),
				pv.get("license_plate"),
				pv.get("vin_or_plate"),
				pv.get("info"),
			)
		):
			continue

		info = build_vehicle_display_dict(se_row, fallback=pv.get("info") or "Vehicle")
		prov_year = cint(pv.get("year") or info.get("model_year")) or None
		prov_vin = info.get("vin")
		prov_plate = info.get("license_plate")
		prov_model = info.get("model") or pv.get("info")
		prov_color = info.get("color")
		fingerprint = ((prov_model or "").lower(), prov_year, (prov_color or "").lower(), prov_plate or "")

		if (
			(prov_vin and prov_vin in seen_vins)
			or (prov_plate and prov_plate in seen_plates)
			or fingerprint in seen_fingerprints
		):
			continue

		if prov_vin:
			seen_vins.add(prov_vin)
		if prov_plate:
			seen_plates.add(prov_plate)
		seen_fingerprints.add(fingerprint)

		vehicles.append({
			"vehicle_id": None,
			"model": prov_model,
			"model_year": prov_year,
			"vehicle_generation": pv.get("generation"),
			"color": prov_color,
			"license_plate": prov_plate,
			"vin": prov_vin,
			"manufacturer": info.get("manufacturer"),
			"display": info.get("display"),
			"compact_display": info.get("compact_display"),
		})

	return {
		"customer_name": customer_name,
		"phone": (session.phone_e164 or "").strip(),
		"phone_verified": is_phone_verified_session(session),
		"email": email,
		"vehicles": vehicles,
	}


def resolve_session_owned_vehicle(
	session: PortalSessionInfo | None,
	vehicle_id: str,
) -> dict[str, Any] | None:
	"""Validate `vehicle_id` belongs to `session`'s authorized Repair Vehicles; return dict or None."""
	if not isinstance(session, PortalSessionInfo) or session.status != "Active":
		return None
	if not isinstance(vehicle_id, str) or not vehicle_id.strip():
		return None

	clean_vid = vehicle_id.strip()
	rv_fields = [*VEHICLE_DISPLAY_FIELDS, "vehicle_generation", "customer"]
	row = frappe.db.get_value("Repair Vehicle", clean_vid, rv_fields, as_dict=True)
	if not row:
		return None

	vehicle_customers, accessible_vehicle_ids = _resolve_session_vehicle_scope(session)
	is_owned = row["name"] in accessible_vehicle_ids or bool(
		session.scope_type == "customer"
		and row.get("customer")
		and row["customer"] in vehicle_customers
	)
	if not is_owned:
		return None

	info = build_vehicle_display_dict(row, fallback=row.get("name"))
	return {
		"name": row["name"],
		"customer": (row.get("customer") or "").strip() or None,
		"vin": info.get("vin"),
		"model_year": cint(row.get("model_year")) or None,
		"manufacturer": info.get("manufacturer"),
		"model": info.get("model"),
		"vehicle_generation": (row.get("vehicle_generation") or "").strip() or None,
		"color": info.get("color"),
		"license_plate": info.get("license_plate"),
		"display_title": (row.get("display_title") or "").strip() or info.get("display"),
		"display": info.get("display"),
		"compact_display": info.get("compact_display"),
	}
