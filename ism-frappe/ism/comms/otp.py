# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Ephemeral Redis SMS-only OTP challenge generation, atomic Lua verification, and lockout engine."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Any

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, now_datetime

from ism.comms.contracts import (
	OTP_PURPOSES,
	OTPChallengeResult,
	OTPVerifyResult,
	SMSDispatchRequest,
	get_client_ip,
	mask_phone_e164,
	normalize_phone_e164,
)
from ism.comms.providers import is_phone_opted_out, send_sms
from ism.comms.sessions import get_portal_session_signing_secret
from ism.utils.site_config import get_conf_int

__all__ = [
	"OTP_CONSUME_GRACE_SECONDS",
	"check_otp_lockout",
	"clear_comms_rate_limits",
	"consume_verified_otp_challenge",
	"get_last_mock_otp",
	"release_consumed_otp_challenge",
	"request_sms_otp",
	"verify_sms_otp",
]

OTP_CONSUME_GRACE_SECONDS = 900

_MOCK_PROVIDER_NAME = "Mock (Deterministic Test)"
_OTP_CHALLENGE_PREFIX = "ism:otp"
_OTP_ACTIVE_PREFIX = "ism:otp:active"
_OTP_LOCK_PREFIX = "ism:otp:lock"
_OTP_KEY_PREFIX = "ism:comms:otp"
_OTP_COOLDOWN_PREFIX = "ism:comms:otp:cooldown"
_OTP_PHONE_RL_PREFIX = "ism:comms:otp:rl:phone"
_OTP_IP_RL_PREFIX = "ism:comms:otp:rl:ip"
_MOCK_LAST_OTP_PREFIX = "ism:comms:mock_last_otp"
_EMAIL_RL_PREFIX = "ism:comms:email_rl"
_WEBHOOK_RL_PREFIX = "ism:comms:webhook_rl"

_OTP_HOURLY_WINDOW_SEC = 3600
_MOCK_LAST_OTP_TTL_SEC = 300

_DEFAULT_CODE_LENGTH = 6
_DEFAULT_TTL_SECONDS = 300
_DEFAULT_RESEND_COOLDOWN_SECONDS = 60
_DEFAULT_MAX_VERIFY_ATTEMPTS = 5
_DEFAULT_LOCKOUT_SECONDS = 900
_DEFAULT_PHONE_RATE_LIMIT_PER_HOUR = 5
_DEFAULT_IP_RATE_LIMIT_PER_HOUR = 20

_IN_PROCESS_MOCK_LAST_OTP: dict[str, tuple[str, float]] = {}

_LUA_CREATE_AND_SUPERSEDE = """
local prev_key = redis.call('GET', KEYS[2])
if prev_key and prev_key ~= KEYS[1] then
	if redis.call('HGET', prev_key, 'status') == 'Pending' then
		redis.call('HSET', prev_key, 'status', 'Superseded')
	end
end
local ttl = tonumber(ARGV[8]) or 1200
redis.call(
	'HSET',
	KEYS[1],
	'challenge_id', ARGV[1],
	'purpose', ARGV[2],
	'phone_e164', ARGV[3],
	'code_salt', ARGV[4],
	'code_hash', ARGV[5],
	'status', 'Pending',
	'attempts', '0',
	'max_attempts', ARGV[6],
	'expires_at_ts', ARGV[7],
	'verified_at_ts', '',
	'consumed_at_ts', '',
	'consume_token', '',
	'locked_until', '',
	'locked_until_ts', '',
	'sms_audit_log', ''
)
redis.call('EXPIRE', KEYS[1], ttl)
redis.call('SET', KEYS[2], KEYS[1], 'EX', ttl)
return 1
"""

_LUA_MARK_DELIVERY_FAILED = """
if redis.call('EXISTS', KEYS[1]) == 1 then
	redis.call('HSET', KEYS[1], 'status', 'Delivery Failed', 'sms_audit_log', ARGV[1])
end
if redis.call('GET', KEYS[2]) == KEYS[1] then
	redis.call('DEL', KEYS[2])
end
return 1
"""

_LUA_VERIFY_OTP = """
local function const_eq(a, b)
	if not a or not b or #a ~= #b or #a == 0 then
		return false
	end
	local diff = 0
	for i = 1, #a do
		if string.byte(a, i) ~= string.byte(b, i) then
			diff = diff + 1
		end
	end
	return diff == 0
end

if redis.call('EXISTS', KEYS[1]) == 0 then
	return {'NOT_FOUND', '', '0'}
end

local vals = redis.call(
	'HMGET',
	KEYS[1],
	'status',
	'purpose',
	'phone_e164',
	'code_hash',
	'attempts',
	'max_attempts',
	'expires_at_ts',
	'locked_until',
	'consumed_at_ts'
)
local status = vals[1] or ''
local chal_purpose = vals[2] or ''
local chal_phone = vals[3] or ''
local stored_hash = vals[4] or ''
local attempts = tonumber(vals[5]) or 0
local max_attempts = tonumber(vals[6]) or tonumber(ARGV[10]) or 5
local expires_at_ts = tonumber(vals[7]) or 0
local locked_until = vals[8] or ''
local consumed_at_ts = vals[9] or ''

if status ~= 'Pending' then
	if status == 'Consumed' or (status == 'Verified' and consumed_at_ts ~= '') then
		return {'ALREADY_USED', '', '0'}
	elseif status == 'Verified' then
		return {'ALREADY_VERIFIED', '', '0'}
	elseif status == 'Expired' then
		return {'EXPIRED', '', '0'}
	elseif status == 'Locked' then
		return {'LOCKED_OUT', locked_until, '0'}
	elseif status == 'Superseded' then
		return {'SUPERSEDED', '', '0'}
	elseif status == 'Delivery Failed' then
		return {'DELIVERY_FAILED', '', '0'}
	else
		return {'INVALID_STATUS', '', '0'}
	end
end

local expected_purpose = ARGV[2]
if expected_purpose ~= '' and chal_purpose ~= expected_purpose then
	return {'PURPOSE_MISMATCH', '', '0'}
end

local expected_phone = ARGV[3]
if expected_phone ~= '' and chal_phone ~= expected_phone then
	return {'PHONE_MISMATCH', '', '0'}
end

local now_ts = tonumber(ARGV[4]) or 0
if now_ts > expires_at_ts then
	redis.call('HSET', KEYS[1], 'status', 'Expired')
	return {'EXPIRED', '', '0'}
end

local lock_val = redis.call('GET', KEYS[2])
if lock_val then
	local sep = string.find(lock_val, '|', 1, true)
	local lock_ts = sep and tonumber(string.sub(lock_val, 1, sep - 1)) or 0
	local lock_str = sep and string.sub(lock_val, sep + 1) or lock_val
	if lock_ts > now_ts then
		return {'LOCKED_OUT', lock_str, '0'}
	else
		redis.call('DEL', KEYS[2])
	end
end

local expected_hash = ARGV[1]
if not const_eq(expected_hash, stored_hash) then
	local new_attempts = attempts + 1
	if new_attempts >= max_attempts then
		local lockout_sec = tonumber(ARGV[6]) or 900
		local locked_until_str = ARGV[7]
		local locked_until_ts = ARGV[8]
		redis.call(
			'HSET',
			KEYS[1],
			'attempts', tostring(new_attempts),
			'status', 'Locked',
			'locked_until', locked_until_str,
			'locked_until_ts', locked_until_ts
		)
		local cur_ttl = redis.call('TTL', KEYS[1])
		if cur_ttl < lockout_sec then
			redis.call('EXPIRE', KEYS[1], lockout_sec)
		end
		redis.call('SET', KEYS[2], locked_until_ts .. '|' .. locked_until_str, 'EX', lockout_sec)
		return {'LOCKED_OUT_NOW', locked_until_str, '0'}
	end

	redis.call('HSET', KEYS[1], 'attempts', tostring(new_attempts))
	return {'INVALID_CODE', '', tostring(max_attempts - new_attempts)}
end

local consume_flag = ARGV[5]
local grace_ttl = tonumber(ARGV[9]) or 960
if consume_flag == '1' then
	redis.call(
		'HSET',
		KEYS[1],
		'status', 'Consumed',
		'verified_at_ts', ARGV[4],
		'consumed_at_ts', ARGV[4]
	)
else
	redis.call(
		'HSET',
		KEYS[1],
		'status', 'Verified',
		'verified_at_ts', ARGV[4]
	)
	local cur_ttl = redis.call('TTL', KEYS[1])
	if cur_ttl < grace_ttl then
		redis.call('EXPIRE', KEYS[1], grace_ttl)
	end
end

return {'OK', chal_phone, chal_purpose, tostring(math.max(0, max_attempts - attempts))}
"""

_LUA_CONSUME_OTP = """
if redis.call('EXISTS', KEYS[1]) == 0 then
	return {'NOT_FOUND', '', ''}
end

local vals = redis.call(
	'HMGET',
	KEYS[1],
	'status',
	'purpose',
	'phone_e164',
	'verified_at_ts',
	'consumed_at_ts'
)
local status = vals[1] or ''
local chal_purpose = vals[2] or ''
local chal_phone = vals[3] or ''
local verified_at_ts = vals[4] or ''
local consumed_at_ts = vals[5] or ''

if status == 'Consumed' or (status == 'Verified' and consumed_at_ts ~= '') then
	return {'ALREADY_CONSUMED', '', ''}
end

if status ~= 'Verified' then
	return {'NOT_VERIFIED', '', ''}
end

local expected_purpose = ARGV[1]
if expected_purpose ~= '' and chal_purpose ~= expected_purpose then
	return {'PURPOSE_MISMATCH', '', ''}
end

local expected_phone = ARGV[2]
if expected_phone ~= '' and chal_phone ~= expected_phone then
	return {'PHONE_MISMATCH', '', ''}
end

local now_ts = tonumber(ARGV[3]) or 0
local grace_seconds = tonumber(ARGV[4]) or 900
local vts = tonumber(verified_at_ts)
if not vts or now_ts > (vts + grace_seconds) then
	return {'GRACE_EXPIRED', '', ''}
end

redis.call(
	'HSET',
	KEYS[1],
	'status', 'Consumed',
	'consumed_at_ts', ARGV[3],
	'consume_token', ARGV[5]
)
return {'OK', chal_phone, chal_purpose}
"""

_LUA_RELEASE_CONSUMED_OTP = """
if redis.call('EXISTS', KEYS[1]) == 0 then
	return 0
end
local status = redis.call('HGET', KEYS[1], 'status')
local token = redis.call('HGET', KEYS[1], 'consume_token')
if status == 'Consumed' and ARGV[1] ~= '' and token == ARGV[1] then
	redis.call('HSET', KEYS[1], 'status', 'Verified', 'consumed_at_ts', '', 'consume_token', '')
	return 1
end
return 0
"""


def _get_settings(settings: Any = None) -> Any:
	return settings if settings is not None else frappe.get_single("ISM Settings")


def _cache_or_none() -> Any:
	try:
		return frappe.cache()
	except Exception:
		return None


def _make_redis_key(cache: Any, key: str) -> Any:
	return cache.make_key(key) if hasattr(cache, "make_key") else key


def _decode_redis_str(val: Any) -> str:
	if val is None:
		return ""
	if isinstance(val, bytes):
		return val.decode("utf-8", errors="replace")
	return str(val)


def _hash_phone(phone_e164: str) -> str:
	return hashlib.sha256(phone_e164.encode("utf-8")).hexdigest()[:24]


def _challenge_cache_key(challenge_id: str) -> str:
	return f"{_OTP_CHALLENGE_PREFIX}:{challenge_id}"


def _active_challenge_cache_key(phone_hash: str, purpose: str) -> str:
	return f"{_OTP_ACTIVE_PREFIX}:{phone_hash}:{purpose}"


def _lockout_cache_key(phone_e164: str) -> str:
	return f"{_OTP_LOCK_PREFIX}:{_hash_phone(phone_e164)}"


def _redis_hgetall_raw(cache: Any, full_key: Any) -> dict[str, str]:
	"""Read all fields of a raw Redis hash without RedisWrapper pickling or double-prefixing."""
	if hasattr(cache, "execute_command"):
		raw = cache.execute_command("HGETALL", full_key)
	elif hasattr(cache, "eval"):
		raw = cache.eval("return redis.call('HGETALL', KEYS[1])", 1, full_key)
	else:
		return {}
	if not raw:
		return {}
	if isinstance(raw, dict):
		return {_decode_redis_str(k): _decode_redis_str(v) for k, v in raw.items()}
	if isinstance(raw, (list, tuple)):
		result: dict[str, str] = {}
		for idx in range(0, len(raw) - 1, 2):
			result[_decode_redis_str(raw[idx])] = _decode_redis_str(raw[idx + 1])
		return result
	return {}


def _redis_hset_raw(cache: Any, full_key: Any, field: str, value: str) -> None:
	"""Write a single raw string field to a Redis hash without RedisWrapper pickling or double-prefixing."""
	if hasattr(cache, "execute_command"):
		cache.execute_command("HSET", full_key, field, value)
	elif hasattr(cache, "eval"):
		cache.eval("return redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])", 1, full_key, field, value)


def _redis_hmget_raw(cache: Any, full_key: Any, *fields: str) -> list[Any]:
	"""Read raw string fields from a Redis hash without RedisWrapper pickling or double-prefixing."""
	if hasattr(cache, "execute_command"):
		raw = cache.execute_command("HMGET", full_key, *fields)
		return list(raw) if isinstance(raw, (list, tuple)) else []
	if hasattr(cache, "hmget"):
		raw = cache.hmget(full_key, *fields)
		return list(raw) if isinstance(raw, (list, tuple)) else []
	return []


def _get_otp_challenge_state(challenge_id: str) -> dict[str, str] | None:
	"""Read the current Redis hash state for an OTP challenge (primarily for verification/tests)."""
	cache = _cache_or_none()
	if cache is None:
		return None
	full_key = _make_redis_key(cache, _challenge_cache_key(challenge_id))
	state = _redis_hgetall_raw(cache, full_key)
	return state or None


def _get_default_country_code(settings: Any) -> str:
	return (getattr(settings, "sms_default_country_code", None) or "+1").strip() or "+1"


def _get_otp_config(settings: Any = None) -> dict[str, int]:
	"""Resolve internal OTP parameters from ``frappe.conf`` with safe defaults."""
	return {
		"code_length": get_conf_int(
			"otp_code_length",
			_DEFAULT_CODE_LENGTH,
			min_value=4,
			max_value=8,
			settings=settings,
		),
		"ttl_seconds": get_conf_int(
			"otp_ttl_seconds",
			_DEFAULT_TTL_SECONDS,
			min_value=1,
			settings=settings,
		),
		"cooldown_seconds": get_conf_int(
			"otp_resend_cooldown_seconds",
			_DEFAULT_RESEND_COOLDOWN_SECONDS,
			min_value=1,
			settings=settings,
		),
		"max_attempts": get_conf_int(
			"otp_max_verify_attempts",
			_DEFAULT_MAX_VERIFY_ATTEMPTS,
			min_value=1,
			settings=settings,
		),
		"lockout_seconds": get_conf_int(
			"otp_lockout_seconds",
			_DEFAULT_LOCKOUT_SECONDS,
			min_value=1,
			settings=settings,
		),
		"phone_limit": get_conf_int(
			"otp_phone_rate_limit_per_hour",
			_DEFAULT_PHONE_RATE_LIMIT_PER_HOUR,
			min_value=1,
			settings=settings,
		),
		"ip_limit": get_conf_int(
			"otp_ip_rate_limit_per_hour",
			_DEFAULT_IP_RATE_LIMIT_PER_HOUR,
			min_value=1,
			settings=settings,
		),
		"grace_seconds": get_conf_int(
			"otp_consume_grace_seconds",
			OTP_CONSUME_GRACE_SECONDS,
			min_value=1,
			settings=settings,
		),
	}


def _get_otp_pepper(settings: Any = None) -> bytes:
	secret = get_portal_session_signing_secret(settings=settings, create_if_missing=True)
	if not secret:
		raise ValueError("Unable to resolve signing secret for OTP hashing.")
	return secret + b":otp-v1"


def _compute_otp_hash(challenge_id: str, code_salt: str, code: str, pepper: bytes) -> str:
	payload = f"{challenge_id}:{code_salt}:{code}".encode()
	return hmac.new(pepper, payload, hashlib.sha256).hexdigest()


def _get_active_cooldown_ttl(phone_hash: str, default_cooldown_sec: int) -> int:
	"""Return remaining cooldown TTL (> 0) if the phone is currently in resend cooldown, else 0."""
	cache = _cache_or_none()
	if cache is None:
		return 0

	cache_key = f"{_OTP_COOLDOWN_PREFIX}:{phone_hash}"
	full_key = _make_redis_key(cache, cache_key)

	if hasattr(cache, "ttl") and hasattr(cache, "exists"):
		if not cache.exists(full_key):
			return 0
		ttl = cint(cache.ttl(full_key))
		if ttl <= 0:
			if ttl == -1 and hasattr(cache, "expire"):
				cache.expire(full_key, default_cooldown_sec)
			return max(1, default_cooldown_sec)
		return ttl

	return max(1, default_cooldown_sec) if cache.get_value(cache_key) else 0


def _acquire_resend_cooldown(phone_hash: str, cooldown_sec: int) -> tuple[bool, int]:
	"""Atomically acquire a per-phone resend cooldown key via Redis SET NX EX."""
	cache = _cache_or_none()
	if cache is None:
		return True, 0

	cache_key = f"{_OTP_COOLDOWN_PREFIX}:{phone_hash}"
	full_key = _make_redis_key(cache, cache_key)

	if hasattr(cache, "set"):
		acquired = bool(cache.set(full_key, "1", nx=True, ex=cooldown_sec))
		if acquired:
			return True, 0
		ttl = cint(cache.ttl(full_key)) if hasattr(cache, "ttl") else cooldown_sec
		if ttl <= 0:
			if ttl == -1 and hasattr(cache, "expire"):
				cache.expire(full_key, cooldown_sec)
			ttl = cooldown_sec
		return False, max(1, ttl)

	if cache.get_value(cache_key):
		return False, cooldown_sec
	cache.set_value(cache_key, "1", expires_in_sec=cooldown_sec)
	return True, 0


def _check_and_increment_hourly_counter(
	cache_key: str,
	limit: int,
	window_sec: int = _OTP_HOURLY_WINDOW_SEC,
) -> tuple[bool, int]:
	"""Atomically increment an hourly Redis counter; return (allowed, retry_after_seconds)."""
	cache = _cache_or_none()
	if cache is None:
		return True, 0

	full_key = _make_redis_key(cache, cache_key)
	if hasattr(cache, "incr"):
		current = cint(cache.incr(full_key))
		if current == 1 and hasattr(cache, "expire"):
			cache.expire(full_key, window_sec)
		ttl = cint(cache.ttl(full_key)) if hasattr(cache, "ttl") else window_sec
		if ttl <= 0:
			if ttl == -1 and hasattr(cache, "expire"):
				cache.expire(full_key, window_sec)
			ttl = window_sec
	else:
		current = cint(cache.get_value(cache_key) or 0) + 1
		cache.set_value(cache_key, current, expires_in_sec=window_sec)
		ttl = window_sec

	if current > limit:
		return False, max(1, ttl)
	return True, 0


def _decrement_counter_best_effort(cache_key: str) -> None:
	cache = _cache_or_none()
	if cache is None:
		return
	full_key = _make_redis_key(cache, cache_key)
	try:
		if hasattr(cache, "decr"):
			new_val = cint(cache.decr(full_key))
			if new_val <= 0 and hasattr(cache, "delete"):
				cache.delete(full_key)
		else:
			current = max(0, cint(cache.get_value(cache_key) or 0) - 1)
			if current <= 0:
				cache.delete_value(cache_key)
			else:
				cache.set_value(cache_key, current, expires_in_sec=_OTP_HOURLY_WINDOW_SEC)
	except Exception:
		pass


def _clear_lockout_cache(phone_e164: str) -> None:
	cache = _cache_or_none()
	if cache is None:
		return
	lock_key = _lockout_cache_key(phone_e164)
	try:
		if hasattr(cache, "delete"):
			cache.delete(_make_redis_key(cache, lock_key))
		else:
			cache.delete_value(lock_key)
	except Exception:
		pass


def _record_mock_last_otp(phone_e164: str, code: str, settings: Any) -> None:
	provider = (getattr(settings, "sms_gateway_provider", None) or "Disabled").strip()
	if provider != _MOCK_PROVIDER_NAME:
		return

	_IN_PROCESS_MOCK_LAST_OTP[phone_e164] = (code, time.monotonic() + _MOCK_LAST_OTP_TTL_SEC)
	cache = _cache_or_none()
	if cache is not None:
		try:
			cache.set_value(
				f"{_MOCK_LAST_OTP_PREFIX}:{phone_e164}",
				code,
				expires_in_sec=_MOCK_LAST_OTP_TTL_SEC,
			)
		except Exception:
			pass


def get_last_mock_otp(phone_e164: str) -> str | None:
	"""Return the last generated OTP code strictly when provider is 'Mock (Deterministic Test)'."""
	settings = _get_settings()
	provider = (getattr(settings, "sms_gateway_provider", None) or "Disabled").strip()
	if provider != _MOCK_PROVIDER_NAME:
		return None

	if not isinstance(phone_e164, str) or not phone_e164.strip() or "@" in phone_e164:
		return None

	default_cc = _get_default_country_code(settings)
	try:
		normalized = normalize_phone_e164(phone_e164, default_country_code=default_cc)
	except ValueError:
		return None

	cache = _cache_or_none()
	if cache is not None:
		try:
			cached = cache.get_value(f"{_MOCK_LAST_OTP_PREFIX}:{normalized}")
			if isinstance(cached, str) and cached.strip():
				return cached.strip()
			return None
		except Exception:
			pass

	entry = _IN_PROCESS_MOCK_LAST_OTP.get(normalized)
	if entry is None:
		return None
	code, expires_monotonic = entry
	if time.monotonic() > expires_monotonic:
		_IN_PROCESS_MOCK_LAST_OTP.pop(normalized, None)
		return None
	return code


def check_otp_lockout(phone_e164: str) -> dict[str, Any]:
	"""Check whether a phone number is currently locked out in Redis."""
	if not isinstance(phone_e164, str) or not phone_e164.strip() or "@" in phone_e164:
		raise ValueError("SMS OTP requires a valid phone number; email addresses are not supported.")

	settings = _get_settings()
	default_cc = _get_default_country_code(settings)
	normalized = normalize_phone_e164(phone_e164, default_country_code=default_cc)

	cache = _cache_or_none()
	if cache is not None:
		lock_cache_key = _lockout_cache_key(normalized)
		full_lock_key = _make_redis_key(cache, lock_cache_key)
		try:
			raw = (
				_decode_redis_str(cache.get(full_lock_key))
				if hasattr(cache, "get")
				else _decode_redis_str(cache.get_value(lock_cache_key))
			)
		except Exception:
			raw = ""

		if raw:
			now_ts = time.time()
			if "|" in raw:
				ts_part, locked_until_str = raw.split("|", 1)
				try:
					locked_until_ts = float(ts_part)
				except ValueError:
					locked_until_ts = 0.0
				if locked_until_ts > now_ts:
					remaining = max(1, int(locked_until_ts - now_ts))
					return {
						"locked": True,
						"phone_e164": normalized,
						"locked_until": locked_until_str,
						"retry_after_seconds": remaining,
					}
			_clear_lockout_cache(normalized)

	return {
		"locked": False,
		"phone_e164": normalized,
		"locked_until": None,
		"retry_after_seconds": 0,
	}


def request_sms_otp(
	phone: str,
	*,
	purpose: str = "portal_login",
	client_ip: str | None = None,
	user_agent: str | None = None,
	context_ref_doctype: str | None = None,
	context_ref_name: str | None = None,
) -> OTPChallengeResult:
	"""Create an ephemeral Redis OTP challenge and dispatch via SMS with strict throttling."""
	del user_agent  # Ephemeral Redis OTP challenges do not persist client User-Agent strings.
	if purpose not in OTP_PURPOSES:
		raise ValueError(f"Unsupported OTP purpose: {purpose!r}")

	if not isinstance(phone, str) or not phone.strip():
		raise ValueError("Phone number is required for SMS OTP.")
	if "@" in phone:
		raise ValueError("SMS OTP requires a phone number; email addresses are not supported.")

	settings = _get_settings()
	default_cc = _get_default_country_code(settings)
	phone_e164 = normalize_phone_e164(phone, default_country_code=default_cc)
	phone_masked = mask_phone_e164(phone_e164)
	phone_hash = _hash_phone(phone_e164)
	resolved_ip = get_client_ip(client_ip)[:140]
	cfg = _get_otp_config(settings)

	# 1. Authoritative Redis lockout check before burning any quota.
	lock_info = check_otp_lockout(phone_e164)
	if lock_info["locked"]:
		return OTPChallengeResult(
			success=False,
			phone_masked=phone_masked,
			resend_available_in_seconds=lock_info["retry_after_seconds"],
			locked_until=lock_info["locked_until"],
			error=_("Too many failed verification attempts. Please try again later."),
			error_code="LOCKED_OUT",
		)

	# 2. Opt-out check before burning quotas or creating an unsendable challenge.
	raw_enforce = getattr(settings, "sms_enforce_opt_out", 1)
	enforce_opt_out = raw_enforce is None or cint(raw_enforce) != 0
	if enforce_opt_out and is_phone_opted_out(phone_e164, default_country_code=default_cc):
		return OTPChallengeResult(
			success=False,
			phone_masked=phone_masked,
			error=_(
				"SMS delivery is opted out for this number. Text START to re-enable verification codes."
			),
			error_code="OPTED_OUT",
		)

	# 3. Atomic resend cooldown + per-IP (checked first to prevent cross-phone DoS) and per-phone hourly quotas.
	existing_cd_ttl = _get_active_cooldown_ttl(phone_hash, cfg["cooldown_seconds"])
	if existing_cd_ttl > 0:
		return OTPChallengeResult(
			success=False,
			phone_masked=phone_masked,
			resend_available_in_seconds=existing_cd_ttl,
			error=_("Please wait before requesting another verification code."),
			error_code="COOLDOWN_ACTIVE",
		)

	ip_rl_key = f"{_OTP_IP_RL_PREFIX}:{resolved_ip}"
	ip_ok, ip_ttl = _check_and_increment_hourly_counter(ip_rl_key, cfg["ip_limit"])
	if not ip_ok:
		return OTPChallengeResult(
			success=False,
			phone_masked=phone_masked,
			resend_available_in_seconds=ip_ttl,
			error=_("Too many verification code requests from this IP address. Please try again later."),
			error_code="RATE_LIMITED",
		)

	phone_rl_key = f"{_OTP_PHONE_RL_PREFIX}:{phone_hash}"
	phone_ok, phone_ttl = _check_and_increment_hourly_counter(phone_rl_key, cfg["phone_limit"])
	if not phone_ok:
		return OTPChallengeResult(
			success=False,
			phone_masked=phone_masked,
			resend_available_in_seconds=phone_ttl,
			error=_("Too many verification code requests for this phone number. Please try again later."),
			error_code="RATE_LIMITED",
		)

	cooldown_ok, cooldown_ttl = _acquire_resend_cooldown(phone_hash, cfg["cooldown_seconds"])
	if not cooldown_ok:
		_decrement_counter_best_effort(phone_rl_key)
		return OTPChallengeResult(
			success=False,
			phone_masked=phone_masked,
			resend_available_in_seconds=cooldown_ttl,
			error=_("Please wait before requesting another verification code."),
			error_code="COOLDOWN_ACTIVE",
		)

	cache = _cache_or_none()
	if cache is None or not hasattr(cache, "eval"):
		_decrement_counter_best_effort(phone_rl_key)
		_decrement_counter_best_effort(ip_rl_key)
		return OTPChallengeResult(
			success=False,
			phone_masked=phone_masked,
			error=_("Verification service is temporarily unavailable. Please try again."),
			error_code="CACHE_UNAVAILABLE",
		)

	# 4. Generate CSPRNG code, per-challenge salt, and salted HMAC-SHA256 hash.
	code_length = cfg["code_length"]
	code = str(secrets.randbelow(10**code_length)).zfill(code_length)
	challenge_id = secrets.token_urlsafe(24)
	code_salt = secrets.token_hex(16)
	pepper = _get_otp_pepper(settings=settings)
	code_hash = _compute_otp_hash(challenge_id, code_salt, code, pepper)

	now_ts = time.time()
	expires_at_ts = now_ts + cfg["ttl_seconds"]
	redis_ttl = max(60, cfg["ttl_seconds"] + cfg["grace_seconds"])

	challenge_key = _make_redis_key(cache, _challenge_cache_key(challenge_id))
	active_key = _make_redis_key(cache, _active_challenge_cache_key(phone_hash, purpose))

	# 5. Atomically supersede any prior Pending challenge for (phone_e164, purpose) and persist new challenge.
	cache.eval(
		_LUA_CREATE_AND_SUPERSEDE,
		2,
		challenge_key,
		active_key,
		challenge_id,
		purpose,
		phone_e164,
		code_salt,
		code_hash,
		str(cfg["max_attempts"]),
		f"{expires_at_ts:.6f}",
		str(redis_ttl),
	)

	ttl_min = max(1, (cfg["ttl_seconds"] + 59) // 60)
	ref_doctype = (
		context_ref_doctype.strip()
		if isinstance(context_ref_doctype, str) and context_ref_doctype.strip()
		else None
	)
	ref_name = (
		context_ref_name.strip()
		if ref_doctype and isinstance(context_ref_name, str) and context_ref_name.strip()
		else None
	)

	sms_res = send_sms(
		SMSDispatchRequest(
			to_phone=phone_e164,
			body=f"Your verification code is {code}. It expires in {ttl_min} minutes. Do not share this code.",
			message_type="OTP",
			reference_doctype=ref_doctype,
			reference_name=ref_name,
			redact_body=True,
			redacted_preview=f"Your verification code is [REDACTED]. It expires in {ttl_min} minutes.",
		),
		settings=settings,
	)

	if not sms_res.success:
		cache.eval(
			_LUA_MARK_DELIVERY_FAILED,
			2,
			challenge_key,
			active_key,
			sms_res.audit_log or "",
		)
		return OTPChallengeResult(
			success=False,
			phone_masked=phone_masked,
			error=sms_res.error or _("Failed to deliver verification code via SMS."),
			error_code=sms_res.error_code or "DELIVERY_FAILED",
		)

	if sms_res.audit_log:
		_redis_hset_raw(cache, challenge_key, "sms_audit_log", sms_res.audit_log)

	_record_mock_last_otp(phone_e164, code, settings)

	return OTPChallengeResult(
		success=True,
		challenge_id=challenge_id,
		phone_masked=phone_masked,
		expires_in_seconds=cfg["ttl_seconds"],
		resend_available_in_seconds=cfg["cooldown_seconds"],
	)


def verify_sms_otp(
	challenge_id: str,
	code: str,
	*,
	phone: str | None = None,
	purpose: str | None = None,
	client_ip: str | None = None,
	consume: bool = True,
) -> OTPVerifyResult:
	"""Verify an SMS OTP code atomically via Redis Lua with constant-time HMAC check and lockout."""
	del client_ip  # Reserved for future verification telemetry while preserving frozen signature.
	clean_challenge_id = challenge_id.strip() if isinstance(challenge_id, str) else ""
	clean_code = code.strip() if isinstance(code, str) else ""

	if not clean_challenge_id:
		return OTPVerifyResult(
			verified=False,
			error=_("Verification challenge is required."),
			error_code="NOT_FOUND",
		)
	if not clean_code:
		return OTPVerifyResult(
			verified=False,
			challenge_id=clean_challenge_id,
			error=_("Verification code is required."),
			error_code="INVALID_CODE",
		)

	settings = _get_settings()
	default_cc = _get_default_country_code(settings)

	normalized_phone: str | None = None
	if phone is not None:
		if not isinstance(phone, str) or not phone.strip() or "@" in phone:
			return OTPVerifyResult(
				verified=False,
				challenge_id=clean_challenge_id,
				error=_("Phone number does not match this verification challenge."),
				error_code="PHONE_MISMATCH",
			)
		try:
			normalized_phone = normalize_phone_e164(phone, default_country_code=default_cc)
		except ValueError:
			return OTPVerifyResult(
				verified=False,
				challenge_id=clean_challenge_id,
				error=_("Phone number does not match this verification challenge."),
				error_code="PHONE_MISMATCH",
			)

	cache = _cache_or_none()
	if cache is None or not hasattr(cache, "eval") or (
		not hasattr(cache, "execute_command") and not hasattr(cache, "hmget")
	):
		return OTPVerifyResult(
			verified=False,
			challenge_id=clean_challenge_id,
			error=_("Verification challenge not found."),
			error_code="NOT_FOUND",
		)

	challenge_key = _make_redis_key(cache, _challenge_cache_key(clean_challenge_id))
	immutable = _redis_hmget_raw(cache, challenge_key, "code_salt", "phone_e164")
	code_salt = _decode_redis_str(immutable[0] if immutable else None)
	chal_phone = _decode_redis_str(immutable[1] if immutable and len(immutable) > 1 else None)
	if not code_salt and not chal_phone:
		return OTPVerifyResult(
			verified=False,
			challenge_id=clean_challenge_id,
			error=_("Verification challenge not found."),
			error_code="NOT_FOUND",
		)

	pepper = _get_otp_pepper(settings=settings)
	expected_hash = _compute_otp_hash(clean_challenge_id, code_salt, clean_code, pepper) if code_salt else ""
	lock_key = _make_redis_key(
		cache,
		_lockout_cache_key(chal_phone) if chal_phone else f"{_OTP_LOCK_PREFIX}:none",
	)

	cfg = _get_otp_config(settings)
	now = now_datetime()
	now_ts = time.time()
	lockout_sec = cfg["lockout_seconds"]
	locked_until_str = str(add_to_date(now, seconds=lockout_sec))
	locked_until_ts = now_ts + lockout_sec
	grace_ttl = max(cfg["grace_seconds"] + 60, cfg["ttl_seconds"])

	raw_res = cache.eval(
		_LUA_VERIFY_OTP,
		2,
		challenge_key,
		lock_key,
		expected_hash,
		purpose or "",
		normalized_phone or "",
		f"{now_ts:.6f}",
		"1" if consume else "0",
		str(lockout_sec),
		locked_until_str,
		f"{locked_until_ts:.6f}",
		str(grace_ttl),
		str(cfg["max_attempts"]),
	)

	outcome = _decode_redis_str(raw_res[0] if raw_res else "NOT_FOUND")

	if outcome == "OK":
		verified_phone = _decode_redis_str(raw_res[1])
		verified_purpose = _decode_redis_str(raw_res[2])
		attempts_remaining = cint(_decode_redis_str(raw_res[3]))
		return OTPVerifyResult(
			verified=True,
			challenge_id=clean_challenge_id,
			phone_e164=verified_phone or None,
			purpose=verified_purpose or None,
			attempts_remaining=attempts_remaining,
		)

	if outcome == "INVALID_CODE":
		remaining = cint(_decode_redis_str(raw_res[2] if len(raw_res) > 2 else "0"))
		return OTPVerifyResult(
			verified=False,
			challenge_id=clean_challenge_id,
			attempts_remaining=remaining,
			error=_("Invalid verification code."),
			error_code="INVALID_CODE",
		)

	if outcome == "LOCKED_OUT_NOW":
		res_locked_until = _decode_redis_str(raw_res[1] if len(raw_res) > 1 else "") or None
		return OTPVerifyResult(
			verified=False,
			challenge_id=clean_challenge_id,
			attempts_remaining=0,
			locked_until=res_locked_until,
			error=_("Too many failed verification attempts. Please try again later."),
			error_code="LOCKED_OUT",
		)

	if outcome == "LOCKED_OUT":
		res_locked_until = _decode_redis_str(raw_res[1] if len(raw_res) > 1 else "") or None
		return OTPVerifyResult(
			verified=False,
			challenge_id=clean_challenge_id,
			locked_until=res_locked_until,
			error=_("Too many failed verification attempts. Please try again later."),
			error_code="LOCKED_OUT",
		)

	error_map = {
		"NOT_FOUND": _("Verification challenge not found."),
		"EXPIRED": _("Verification code has expired. Please request a new code."),
		"SUPERSEDED": _("This verification code was superseded by a newer request."),
		"DELIVERY_FAILED": _("This verification code could not be delivered."),
		"ALREADY_USED": _("This verification code has already been used."),
		"ALREADY_VERIFIED": _("This verification code has already been used."),
		"PURPOSE_MISMATCH": _("Verification purpose does not match."),
		"PHONE_MISMATCH": _("Phone number does not match this verification challenge."),
	}
	return OTPVerifyResult(
		verified=False,
		challenge_id=clean_challenge_id,
		error=error_map.get(outcome, _("Verification challenge is no longer valid.")),
		error_code=outcome or "INVALID_STATUS",
	)


def consume_verified_otp_challenge(
	challenge_id: str,
	*,
	expected_purpose: str | None = None,
	expected_phone: str | None = None,
	grace_seconds: int | None = None,
	consume_token: str | None = None,
) -> OTPVerifyResult:
	"""Atomically consume a previously verified (consume=False) Redis OTP challenge at most once."""
	clean_challenge_id = challenge_id.strip() if isinstance(challenge_id, str) else ""
	if not clean_challenge_id:
		return OTPVerifyResult(
			verified=False,
			error=_("Verification challenge is required."),
			error_code="NOT_FOUND",
		)

	settings = _get_settings()
	default_cc = _get_default_country_code(settings)

	normalized_phone: str | None = None
	if expected_phone is not None:
		if not isinstance(expected_phone, str) or not expected_phone.strip() or "@" in expected_phone:
			return OTPVerifyResult(
				verified=False,
				challenge_id=clean_challenge_id,
				error=_("Phone number does not match this verification challenge."),
				error_code="PHONE_MISMATCH",
			)
		try:
			normalized_phone = normalize_phone_e164(expected_phone, default_country_code=default_cc)
		except ValueError:
			return OTPVerifyResult(
				verified=False,
				challenge_id=clean_challenge_id,
				error=_("Phone number does not match this verification challenge."),
				error_code="PHONE_MISMATCH",
			)

	cache = _cache_or_none()
	if cache is None or not hasattr(cache, "eval"):
		return OTPVerifyResult(
			verified=False,
			challenge_id=clean_challenge_id,
			error=_("Verification challenge not found."),
			error_code="NOT_FOUND",
		)

	cfg = _get_otp_config(settings)
	effective_grace = max(
		1,
		cint(grace_seconds) if grace_seconds is not None else cfg["grace_seconds"],
	)
	token = (
		consume_token.strip()
		if isinstance(consume_token, str) and consume_token.strip()
		else secrets.token_hex(12)
	)
	challenge_key = _make_redis_key(cache, _challenge_cache_key(clean_challenge_id))
	now_ts = time.time()

	raw_res = cache.eval(
		_LUA_CONSUME_OTP,
		1,
		challenge_key,
		expected_purpose or "",
		normalized_phone or "",
		f"{now_ts:.6f}",
		str(effective_grace),
		token,
	)

	outcome = _decode_redis_str(raw_res[0] if raw_res else "NOT_FOUND")
	if outcome == "OK":
		return OTPVerifyResult(
			verified=True,
			challenge_id=clean_challenge_id,
			phone_e164=_decode_redis_str(raw_res[1]) or None,
			purpose=_decode_redis_str(raw_res[2]) or None,
		)

	error_map = {
		"NOT_FOUND": _("Verification challenge not found."),
		"NOT_VERIFIED": _("Verification challenge is not verified."),
		"ALREADY_CONSUMED": _("Verification challenge has already been consumed."),
		"PURPOSE_MISMATCH": _("Verification purpose does not match."),
		"PHONE_MISMATCH": _("Phone number does not match this verification challenge."),
		"GRACE_EXPIRED": _("Verification grace window has expired. Please request a new code."),
	}
	return OTPVerifyResult(
		verified=False,
		challenge_id=clean_challenge_id,
		error=error_map.get(outcome, _("Verification challenge is not verified.")),
		error_code=outcome or "NOT_VERIFIED",
	)


def release_consumed_otp_challenge(challenge_id: str, *, consume_token: str) -> bool:
	"""Atomically revert a Consumed OTP back to Verified when a DB booking savepoint rolls back."""
	clean_challenge_id = challenge_id.strip() if isinstance(challenge_id, str) else ""
	clean_token = consume_token.strip() if isinstance(consume_token, str) else ""
	if not clean_challenge_id or not clean_token:
		return False

	cache = _cache_or_none()
	if cache is None or not hasattr(cache, "eval"):
		return False

	challenge_key = _make_redis_key(cache, _challenge_cache_key(clean_challenge_id))
	try:
		return bool(cint(cache.eval(_LUA_RELEASE_CONSUMED_OTP, 1, challenge_key, clean_token)))
	except Exception:
		return False


def clear_comms_rate_limits() -> None:
	"""Clear ephemeral OTP challenges, lockouts, mock OTP, email, and webhook rate-limit keys from cache."""
	_IN_PROCESS_MOCK_LAST_OTP.clear()
	cache = _cache_or_none()
	if cache is None:
		return
	for prefix in (
		_OTP_CHALLENGE_PREFIX,
		_OTP_KEY_PREFIX,
		_MOCK_LAST_OTP_PREFIX,
		_EMAIL_RL_PREFIX,
		_WEBHOOK_RL_PREFIX,
	):
		try:
			if hasattr(cache, "delete_keys"):
				cache.delete_keys(f"{prefix}:*")
		except Exception:
			pass
