# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Typed ``frappe.conf`` (``site_config.json``) runtime config and cryptographic secret bootstrap.

Resolves CH-470 permanently by storing portal cryptographic keys
(``portal_session_signing_secret``, ``portal_pin_encryption_key``) in
``site_config.json`` instead of ``ISM Settings`` / ``tabSingles``, and provides
typed constant-with-``frappe.conf``-override accessors for internal OTP,
session, email, webhook, and anti-abuse thresholds.
"""

from __future__ import annotations

import re
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any

import frappe
from frappe.utils import cint, flt

__all__ = [
	"PORTAL_PIN_ENCRYPTION_KEY",
	"PORTAL_SESSION_SIGNING_SECRET_KEY",
	"ensure_portal_crypto_secrets",
	"get_conf_bool",
	"get_conf_float",
	"get_conf_int",
	"get_conf_str",
	"get_or_create_site_secret",
	"get_portal_pin_encryption_key",
]

PORTAL_SESSION_SIGNING_SECRET_KEY: str = "portal_session_signing_secret"
PORTAL_PIN_ENCRYPTION_KEY: str = "portal_pin_encryption_key"

_SECRET_LOCK_PREFIX: str = "ism:site_secret_lock"
_SECRET_LOCK_TTL_SECONDS: int = 10
_SECRET_LOCK_WAIT_SECONDS: float = 5.0
_LOCAL_SECRET_LOCK = threading.Lock()

_LUA_RELEASE_LOCK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
	return redis.call('DEL', KEYS[1])
end
return 0
"""


def _is_frappe_document(obj: Any) -> bool:
	"""Return True when obj is a Frappe Document (not a unit-test SimpleNamespace/dict stub)."""
	if obj is None:
		return False
	return hasattr(obj, "doctype") and hasattr(obj, "meta")


def _lookup_conf_raw(key: str, *, settings: Any = None) -> tuple[bool, Any]:
	"""Look up ``ism_<key>`` then ``<key>`` in ``frappe.conf``, with non-Document stub fallback."""
	conf = getattr(frappe, "conf", None)
	if conf is not None:
		for candidate in (f"ism_{key}", key):
			if candidate in conf and conf.get(candidate) is not None and conf.get(candidate) != "":
				return True, conf.get(candidate)

	if settings is not None and not _is_frappe_document(settings):
		if isinstance(settings, dict):
			val = settings.get(key)
		else:
			val = getattr(settings, key, None)
		if val is not None and val != "":
			return True, val

	return False, None


def get_conf_int(
	key: str,
	default: int,
	*,
	min_value: int | None = None,
	max_value: int | None = None,
	clamp: bool = False,
	settings: Any = None,
) -> int:
	"""Read an integer tuning knob from ``frappe.conf`` with bounds and safe default."""
	found, raw = _lookup_conf_raw(key, settings=settings)
	if not found:
		return default

	val = cint(raw)
	if min_value is not None and val < min_value:
		return min_value if clamp else default
	if max_value is not None and val > max_value:
		return max_value if clamp else default
	return val


def get_conf_float(
	key: str,
	default: float,
	*,
	min_value: float | None = None,
	max_value: float | None = None,
	clamp: bool = False,
	settings: Any = None,
) -> float:
	"""Read a float tuning knob from ``frappe.conf`` with bounds and safe default."""
	found, raw = _lookup_conf_raw(key, settings=settings)
	if not found:
		return default

	val = flt(raw)
	if min_value is not None and val < min_value:
		return min_value if clamp else default
	if max_value is not None and val > max_value:
		return max_value if clamp else default
	return val


def get_conf_bool(
	key: str,
	default: bool,
	*,
	settings: Any = None,
) -> bool:
	"""Read a boolean tuning knob from ``frappe.conf`` with safe default."""
	conf = getattr(frappe, "conf", None)
	if conf is not None:
		for candidate in (f"ism_{key}", key):
			if candidate in conf and conf.get(candidate) is not None and conf.get(candidate) != "":
				raw = conf.get(candidate)
				if isinstance(raw, bool):
					return raw
				if isinstance(raw, str):
					lowered = raw.strip().lower()
					if lowered in ("0", "false", "no", "off"):
						return False
					if lowered in ("1", "true", "yes", "on"):
						return True
				return bool(cint(raw))

	if settings is not None and not _is_frappe_document(settings):
		val = settings.get(key) if isinstance(settings, dict) else getattr(settings, key, None)
		if val is not None and val != "":
			if isinstance(val, bool):
				return val
			return bool(cint(val))

	return default


def get_conf_str(
	key: str,
	default: str,
	*,
	allowed: tuple[str, ...] | frozenset[str] | None = None,
	pattern: re.Pattern[str] | None = None,
	settings: Any = None,
) -> str:
	"""Read a string tuning knob from ``frappe.conf`` with optional allowlist/regex validation."""
	found, raw = _lookup_conf_raw(key, settings=settings)
	if not found or not isinstance(raw, str):
		return default

	cleaned = raw.strip()
	if not cleaned:
		return default
	if allowed is not None and cleaned not in allowed:
		return default
	if pattern is not None and not pattern.match(cleaned):
		return default
	return cleaned


def _read_site_config_key(key_name: str) -> str | None:
	"""Read a single string key freshly from the active site's ``site_config.json`` via Frappe."""
	try:
		data = frappe.get_site_config()
	except Exception:
		return None

	if not isinstance(data, dict):
		return None

	raw = data.get(key_name)
	if isinstance(raw, str) and raw.strip():
		return raw.strip()
	return None


def _set_in_memory_conf(key_name: str, value: str) -> None:
	conf = getattr(frappe, "conf", None)
	if conf is not None:
		conf[key_name] = value
	local_conf = getattr(getattr(frappe, "local", None), "conf", None)
	if local_conf is not None and local_conf is not conf:
		local_conf[key_name] = value


def _persist_site_config_key(key_name: str, value: str) -> bool:
	"""Persist ``key_name`` to ``site_config.json`` via ``frappe.installer.update_site_config``."""
	try:
		from frappe.installer import update_site_config

		update_site_config(key_name, value)
		return True
	except Exception as exc:
		try:
			frappe.logger("ism.site_config").warning(
				"Unable to persist %s to site_config.json; using in-memory frappe.conf fallback: %s",
				key_name,
				exc,
			)
		except Exception:
			pass
		return False


def _acquire_redis_secret_lock(key_name: str) -> tuple[Any, Any, str] | None:
	"""Acquire a short site-scoped Redis lock to serialize cold-start secret generation."""
	try:
		cache = frappe.cache()
	except Exception:
		return None

	if cache is None or not hasattr(cache, "set"):
		return None

	cache_key = f"{_SECRET_LOCK_PREFIX}:{key_name}"
	full_key = cache.make_key(cache_key) if hasattr(cache, "make_key") else cache_key
	owner_token = secrets.token_hex(16)
	deadline = time.monotonic() + _SECRET_LOCK_WAIT_SECONDS

	while time.monotonic() < deadline:
		try:
			if cache.set(full_key, owner_token, nx=True, ex=_SECRET_LOCK_TTL_SECONDS):
				return cache, full_key, owner_token
		except Exception:
			return None
		time.sleep(0.05)

	return None


def _release_redis_secret_lock(lock_handle: tuple[Any, Any, str] | None) -> None:
	if lock_handle is None:
		return
	cache, full_key, owner_token = lock_handle
	try:
		if hasattr(cache, "eval"):
			cache.eval(_LUA_RELEASE_LOCK, 1, full_key, owner_token)
		elif hasattr(cache, "delete"):
			cache.delete(full_key)
	except Exception:
		pass


def get_or_create_site_secret(
	key_name: str,
	generator: Callable[[], str],
	*,
	create_if_missing: bool = True,
) -> str | None:
	"""Resolve a site cryptographic secret from ``frappe.conf`` / ``site_config.json``.

	Fast-path reads directly from in-memory ``frappe.conf`` with zero DB or disk I/O.
	On cold start (when absent), serializes across workers via a Redis lock, re-reads
	``site_config.json`` from disk to avoid clobbering another worker's write, and
	persists the generated secret via ``frappe.installer.update_site_config`` without
	touching ``tabSingles`` or ``ISM Settings``.
	"""
	conf = getattr(frappe, "conf", None)
	in_conf = conf is not None and key_name in conf
	if in_conf:
		raw = conf.get(key_name)
		if isinstance(raw, str) and raw.strip():
			return raw.strip()
		if not create_if_missing:
			return None
	else:
		disk_val = _read_site_config_key(key_name)
		if disk_val:
			_set_in_memory_conf(key_name, disk_val)
			return disk_val
		if not create_if_missing:
			return None

	in_test = bool(getattr(getattr(frappe, "flags", None), "in_test", False))
	with _LOCAL_SECRET_LOCK:
		redis_lock = _acquire_redis_secret_lock(key_name)
		try:
			conf = getattr(frappe, "conf", None)
			if conf is not None:
				raw = conf.get(key_name)
				if isinstance(raw, str) and raw.strip():
					return raw.strip()

			disk_val = _read_site_config_key(key_name)
			if disk_val and (not in_test or conf is None or key_name not in conf):
				_set_in_memory_conf(key_name, disk_val)
				return disk_val

			generated = generator()
			if not in_test or not disk_val:
				_persist_site_config_key(key_name, generated)
			_set_in_memory_conf(key_name, generated)
			return generated
		finally:
			_release_redis_secret_lock(redis_lock)


def get_portal_pin_encryption_key(*, create_if_missing: bool = True) -> str | None:
	"""Resolve ``portal_pin_encryption_key`` (Fernet base64 key) from ``site_config.json`` / ``frappe.conf``."""
	from cryptography.fernet import Fernet

	return get_or_create_site_secret(
		PORTAL_PIN_ENCRYPTION_KEY,
		lambda: Fernet.generate_key().decode("ascii"),
		create_if_missing=create_if_missing,
	)


def ensure_portal_crypto_secrets() -> dict[str, str]:
	"""Idempotently ensure portal signing & PIN encryption keys exist in ``site_config.json``."""
	signing = get_or_create_site_secret(
		PORTAL_SESSION_SIGNING_SECRET_KEY,
		lambda: secrets.token_urlsafe(48),
		create_if_missing=True,
	)
	pin_key = get_portal_pin_encryption_key(create_if_missing=True)
	return {
		PORTAL_SESSION_SIGNING_SECRET_KEY: signing or "",
		PORTAL_PIN_ENCRYPTION_KEY: pin_key or "",
	}
