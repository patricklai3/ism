# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Customer cookie consent domain service, cookie codec, rate limiting, and audit persistence."""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import re
import secrets
import time
from typing import Any
from urllib.parse import quote, unquote

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, now_datetime

from ism.comms.contracts import get_client_ip
from ism.comms.otp import _cache_or_none, _check_and_increment_hourly_counter
from ism.comms.sessions import (
	get_portal_cookie_name,
	get_portal_cookie_samesite,
	get_portal_session_ttl_days,
	should_use_secure_cookie,
)
from ism.portal.auth import get_active_portal_session
from ism.utils.site_config import get_conf_bool, get_conf_int

__all__ = [
	"COOKIE_CONSENT_ALLOWED_ACTIONS",
	"COOKIE_CONSENT_ALLOWED_SURFACES",
	"COOKIE_CONSENT_COOKIE_NAME",
	"COOKIE_CONSENT_IP_RATE_LIMIT_PER_HOUR",
	"DEFAULT_BANNER_TEXT",
	"DEFAULT_COOKIE_CONSENT_POLICY_VERSION",
	"DEFAULT_COOKIE_CONSENT_TTL_DAYS",
	"DEFAULT_POLICY_SUMMARY",
	"build_cookie_inventory",
	"clear_cookie_consent_rate_limits",
	"get_cookie_consent_boot_config",
	"get_cookie_consent_policy_version",
	"get_cookie_consent_ttl_days",
	"get_request_cookie_consent",
	"is_cookie_consent_enabled",
	"is_gpc_signal_active",
	"parse_consent_cookie",
	"record_cookie_consent",
	"sanitize_privacy_policy_url",
	"serialize_consent_cookie",
]

COOKIE_CONSENT_COOKIE_NAME = "ism_cookie_consent"
DEFAULT_COOKIE_CONSENT_POLICY_VERSION = "1.0"
DEFAULT_COOKIE_CONSENT_TTL_DAYS = 180
COOKIE_CONSENT_IP_RATE_LIMIT_PER_HOUR = 60

COOKIE_CONSENT_ALLOWED_ACTIONS: tuple[str, ...] = (
	"accept_all",
	"reject_non_essential",
	"customize",
	"withdraw",
)
COOKIE_CONSENT_ALLOWED_SURFACES: tuple[str, ...] = (
	"book",
	"portal",
	"quote_approval",
	"other",
)

DEFAULT_BANNER_TEXT = (
	"We use essential cookies to keep your appointment booking and customer portal secure and working "
	"properly. Optional functional and analytics cookies remain off unless you choose to enable them."
)
DEFAULT_POLICY_SUMMARY = (
	"Essential cookies are required for security, session management, and online payment processing. "
	"Optional functional and analytics cookies are off by default and can be updated anytime in Cookie Settings."
)

_CONSENT_IP_RL_PREFIX = "ism:consent:rl:ip"
_MAX_COOKIE_BYTES = 512
_POLICY_VERSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_CONSENT_ID_RE = re.compile(r"^cc_[A-Za-z0-9_-]{16,48}$")


def _get_settings(settings: Any = None) -> Any:
	return settings if settings is not None else frappe.get_single("ISM Settings")


def _coerce_bool_flag(value: Any) -> bool:
	if isinstance(value, bool):
		return value
	if isinstance(value, int | float):
		return bool(value)
	if isinstance(value, str):
		return value.strip().lower() in ("1", "true", "yes", "on")
	return False


def _get_request_header(name: str) -> str:
	request = getattr(frappe.local, "request", None)
	if not request:
		return ""
	val: Any = None
	headers = getattr(request, "headers", None)
	if headers is not None:
		val = headers.get(name)
		if val is None and isinstance(headers, dict):
			val = next((v for k, v in headers.items() if str(k).lower() == name.lower()), None)
	if val is None:
		try:
			val = frappe.get_request_header(name)
		except Exception:
			val = None
	return val.strip() if isinstance(val, str) else ""


def _read_raw_consent_cookie() -> str | None:
	request = getattr(frappe.local, "request", None)
	if not request:
		return None
	cookies = getattr(request, "cookies", None)
	if not cookies:
		return None
	raw = cookies.get(COOKIE_CONSENT_COOKIE_NAME)
	return raw if isinstance(raw, str) and raw else None


def is_cookie_consent_enabled(settings: Any = None) -> bool:
	"""Return whether the customer cookie consent system is enabled via ``frappe.conf``."""
	return get_conf_bool("cookie_consent_enabled", True, settings=settings)


def get_cookie_consent_ttl_days(settings: Any = None) -> int:
	"""Return the consent cookie and audit expiry TTL in days (1..365, default 180)."""
	return get_conf_int(
		"cookie_consent_ttl_days",
		DEFAULT_COOKIE_CONSENT_TTL_DAYS,
		min_value=1,
		max_value=365,
		settings=settings,
	)


def get_cookie_consent_policy_version(settings: Any = None) -> str:
	"""Return the active cookie policy version from ISM Settings, falling back to ``1.0``."""
	resolved = _get_settings(settings)
	raw_version = getattr(resolved, "cookie_consent_policy_version", None)
	cleaned = str(raw_version).strip() if raw_version is not None else ""
	if cleaned and _POLICY_VERSION_RE.match(cleaned):
		return cleaned
	return DEFAULT_COOKIE_CONSENT_POLICY_VERSION


def sanitize_privacy_policy_url(raw_url: Any) -> str:
	"""Return a safe https://, http://, or single-leading-/ URL, or empty string if unsafe."""
	if not isinstance(raw_url, str):
		return ""
	cleaned = raw_url.strip()
	if not cleaned or len(cleaned) > 500:
		return ""
	if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
		return ""
	lowered = cleaned.lower()
	if lowered.startswith(("javascript:", "data:", "//")):
		return ""
	if lowered.startswith(("https://", "http://")):
		return cleaned
	if cleaned.startswith("/") and not cleaned.startswith("//"):
		return cleaned
	return ""


def is_gpc_signal_active(client_gpc: bool = False) -> bool:
	"""Return True when the browser sent ``Sec-GPC: 1`` or reported client-side GPC."""
	if _get_request_header("Sec-GPC") == "1":
		return True
	return bool(client_gpc)


def parse_consent_cookie(raw_value: str | None) -> dict[str, Any] | None:
	"""Parse and strictly validate the ``ism_cookie_consent`` cookie payload (fail-closed)."""
	if not isinstance(raw_value, str) or not raw_value:
		return None
	if len(raw_value.encode("utf-8")) > _MAX_COOKIE_BYTES:
		return None

	try:
		decoded = unquote(raw_value)
	except Exception:
		return None

	if not decoded or len(decoded.encode("utf-8")) > _MAX_COOKIE_BYTES:
		return None

	try:
		payload = json.loads(decoded)
	except (ValueError, TypeError):
		return None

	if not isinstance(payload, dict):
		return None

	version = payload.get("v")
	if not isinstance(version, str) or not _POLICY_VERSION_RE.match(version.strip()):
		return None
	version = version.strip()

	consent_id = payload.get("cid")
	if not isinstance(consent_id, str) or not _CONSENT_ID_RE.match(consent_id):
		return None

	essential = payload.get("e")
	if essential not in (1, True):
		return None

	functional = payload.get("f")
	if functional not in (0, 1, False, True):
		return None

	analytics = payload.get("a")
	if analytics not in (0, 1, False, True):
		return None

	raw_ts = payload.get("ts")
	if isinstance(raw_ts, bool) or not isinstance(raw_ts, int | float):
		return None
	if not math.isfinite(raw_ts) or raw_ts <= 0:
		return None

	return {
		"consent_id": consent_id,
		"policy_version": version,
		"essential": True,
		"functional": bool(functional),
		"analytics": bool(analytics),
		"timestamp": int(raw_ts),
	}


def serialize_consent_cookie(
	*,
	policy_version: str,
	consent_id: str,
	functional: bool,
	analytics: bool,
	timestamp: int,
) -> str:
	"""Encode a compact URL-encoded JSON cookie value with zero PII."""
	compact = json.dumps(
		{
			"v": policy_version,
			"cid": consent_id,
			"e": 1,
			"f": 1 if functional else 0,
			"a": 1 if analytics else 0,
			"ts": int(timestamp),
		},
		separators=(",", ":"),
	)
	return quote(compact, safe="")


def get_request_cookie_consent(
	policy_version: str | None = None,
	ttl_days: int | None = None,
	*,
	settings: Any = None,
) -> dict[str, Any] | None:
	"""Return the active request's validated consent state if version-matched and unexpired."""
	parsed = parse_consent_cookie(_read_raw_consent_cookie())
	if not parsed:
		return None

	resolved_version = policy_version or get_cookie_consent_policy_version(settings)
	if parsed["policy_version"] != resolved_version:
		return None

	resolved_ttl = ttl_days if ttl_days is not None else get_cookie_consent_ttl_days(settings)
	now_ts = int(time.time())
	if now_ts - parsed["timestamp"] > resolved_ttl * 86400:
		return None

	return parsed


def build_cookie_inventory(settings: Any = None) -> list[dict[str, str]]:
	"""Return the transparent customer-facing cookie inventory using live runtime config."""
	portal_cookie_name = get_portal_cookie_name(settings)
	portal_ttl_days = get_portal_session_ttl_days(settings)
	consent_ttl_days = get_cookie_consent_ttl_days(settings)

	return [
		{
			"name": COOKIE_CONSENT_COOKIE_NAME,
			"category": "essential",
			"purpose": "Stores your cookie consent choices for this site.",
			"duration": f"{consent_ttl_days} days",
		},
		{
			"name": portal_cookie_name,
			"category": "essential",
			"purpose": "Keeps your signed-in customer portal session active and secure.",
			"duration": f"{portal_ttl_days} days",
		},
		{
			"name": "sid / system_user",
			"category": "essential",
			"purpose": "Provides core web framework session and security verification.",
			"duration": "Session",
		},
		{
			"name": "Square Web Payments SDK",
			"category": "essential",
			"purpose": "Supports secure card payment processing and fraud prevention during online checkout.",
			"duration": "Session / payment provider managed",
		},
	]


def get_cookie_consent_boot_config(surface: str = "other", settings: Any = None) -> dict[str, Any]:
	"""Return a zero-PII boot configuration dict for SSR templates and guest GET requests."""
	resolved_settings = _get_settings(settings)
	normalized_surface = surface if surface in COOKIE_CONSENT_ALLOWED_SURFACES else "other"
	enabled = is_cookie_consent_enabled(resolved_settings)
	policy_version = get_cookie_consent_policy_version(resolved_settings)
	ttl_days = get_cookie_consent_ttl_days(resolved_settings)
	privacy_policy_url = sanitize_privacy_policy_url(
		getattr(resolved_settings, "cookie_consent_privacy_policy_url", "")
	)
	gpc_detected = is_gpc_signal_active()
	current_consent = (
		get_request_cookie_consent(policy_version, ttl_days, settings=resolved_settings) if enabled else None
	)

	return {
		"enabled": enabled,
		"cookie_name": COOKIE_CONSENT_COOKIE_NAME,
		"policy_version": policy_version,
		"ttl_days": ttl_days,
		"surface": normalized_surface,
		"banner_text": DEFAULT_BANNER_TEXT,
		"policy_summary": DEFAULT_POLICY_SUMMARY,
		"privacy_policy_url": privacy_policy_url,
		"gpc_detected": gpc_detected,
		"current_consent": current_consent,
		"cookie_inventory": build_cookie_inventory(resolved_settings),
	}


def _set_consent_cookie(
	serialized_payload: str,
	*,
	max_age_seconds: int,
	settings: Any = None,
) -> None:
	cookie_manager = getattr(frappe.local, "cookie_manager", None)
	if not cookie_manager:
		return

	cookie_kwargs: dict[str, Any] = {
		"max_age": max(cint(max_age_seconds), 0),
		"httponly": False,
		"secure": should_use_secure_cookie(settings),
		"samesite": get_portal_cookie_samesite(settings),
	}
	try:
		sig = inspect.signature(cookie_manager.set_cookie)
		if "path" in sig.parameters:
			cookie_kwargs["path"] = "/"
	except (TypeError, ValueError):
		pass

	cookie_manager.set_cookie(COOKIE_CONSENT_COOKIE_NAME, serialized_payload, **cookie_kwargs)


def clear_cookie_consent_rate_limits() -> None:
	"""Clear cookie consent IP rate-limit keys (for hermetic tests)."""
	cache = _cache_or_none()
	if cache is None:
		return
	try:
		if hasattr(cache, "delete_keys"):
			cache.delete_keys(f"{_CONSENT_IP_RL_PREFIX}:*")
	except Exception as exc:
		frappe.logger("ism.portal.consent").warning(
			"Failed to clear cookie consent rate-limit keys: %s",
			exc,
			exc_info=True,
		)


def record_cookie_consent(
	*,
	action: str,
	functional: bool | int | str = False,
	analytics: bool | int | str = False,
	surface: str = "other",
	gpc_signal: bool | int | str = False,
	settings: Any = None,
) -> dict[str, Any]:
	"""Validate, rate-limit, audit-log, and persist customer cookie consent preferences."""
	if not isinstance(action, str) or action not in COOKIE_CONSENT_ALLOWED_ACTIONS:
		frappe.throw(_("Invalid cookie consent action."), frappe.ValidationError)
	if not isinstance(surface, str) or surface not in COOKIE_CONSENT_ALLOWED_SURFACES:
		frappe.throw(_("Invalid cookie consent surface."), frappe.ValidationError)

	if action == "accept_all":
		functional_flag = True
		analytics_flag = True
	elif action in ("reject_non_essential", "withdraw"):
		functional_flag = False
		analytics_flag = False
	else:
		functional_flag = _coerce_bool_flag(functional)
		analytics_flag = _coerce_bool_flag(analytics)

	client_ip = get_client_ip()
	ip_hash = hashlib.sha256((client_ip or "unknown").encode("utf-8")).hexdigest()[:24]
	rl_key = f"{_CONSENT_IP_RL_PREFIX}:{ip_hash}"
	allowed, _retry_after = _check_and_increment_hourly_counter(
		rl_key,
		COOKIE_CONSENT_IP_RATE_LIMIT_PER_HOUR,
	)
	if not allowed:
		frappe.throw(
			_("Too many cookie preference updates. Please try again later."),
			frappe.TooManyRequestsError,
		)

	resolved_settings = _get_settings(settings)
	policy_version = get_cookie_consent_policy_version(resolved_settings)
	ttl_days = get_cookie_consent_ttl_days(resolved_settings)

	existing = parse_consent_cookie(_read_raw_consent_cookie())
	consent_id = existing["consent_id"] if existing else f"cc_{secrets.token_urlsafe(18)}"

	now_dt = now_datetime()
	expires_dt = add_to_date(now_dt, days=ttl_days)
	timestamp = int(time.time())

	session = get_active_portal_session(touch=False)
	customer = session.customer if session else None
	phone_e164 = session.phone_e164 if session else None
	portal_session_id = session.session_id if session else None

	user_agent = _get_request_header("User-Agent")
	user_agent_hash = hashlib.sha256(user_agent.encode("utf-8")).hexdigest()[:24] if user_agent else ""
	gpc_effective = is_gpc_signal_active(_coerce_bool_flag(gpc_signal))

	doc = frappe.get_doc({
		"doctype": "Customer Cookie Consent",
		"consent_id": consent_id,
		"policy_version": policy_version,
		"action": action,
		"essential": 1,
		"functional": 1 if functional_flag else 0,
		"analytics": 1 if analytics_flag else 0,
		"surface": surface,
		"consented_at": now_dt,
		"expires_at": expires_dt,
		"customer": customer,
		"phone_e164": phone_e164,
		"portal_session_id": portal_session_id,
		"ip_hash": ip_hash if client_ip else "",
		"user_agent_hash": user_agent_hash,
		"gpc_signal": 1 if gpc_effective else 0,
	})
	doc.insert(ignore_permissions=True)

	serialized = serialize_consent_cookie(
		policy_version=policy_version,
		consent_id=consent_id,
		functional=functional_flag,
		analytics=analytics_flag,
		timestamp=timestamp,
	)
	_set_consent_cookie(
		serialized,
		max_age_seconds=ttl_days * 86400,
		settings=resolved_settings,
	)

	return {
		"success": True,
		"ok": True,
		"consent_id": consent_id,
		"cookie_name": COOKIE_CONSENT_COOKIE_NAME,
		"policy_version": policy_version,
		"ttl_days": ttl_days,
		"surface": surface,
		"gpc_detected": gpc_effective,
		"consent": {
			"consent_id": consent_id,
			"policy_version": policy_version,
			"action": action,
			"essential": True,
			"functional": functional_flag,
			"analytics": analytics_flag,
			"timestamp": timestamp,
		},
	}
