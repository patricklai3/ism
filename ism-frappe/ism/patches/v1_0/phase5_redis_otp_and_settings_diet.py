# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Idempotent Phase 5 migration: Redis OTP, Customer Portal Session trim, and ISM Settings diet.

1. Copies ``portal_session_signing_secret`` and ``portal_pin_encryption_key`` from
   ``ISM Settings`` (``__Auth``) into ``site_config.json`` when absent from ``frappe.conf``,
   then ensures both secrets exist in ``site_config.json`` (CH-470).
2. Clears dangling ``SMS Audit Log`` dynamic links to ``Portal OTP Challenge``, deletes
   the ``Portal OTP Challenge`` DocType, and drops ``tabPortal OTP Challenge``.
3. Drops the 6 removed write-only audit columns from ``tabCustomer Portal Session``
   using static literal DDL.
4. Deletes obsolete ``tabSingles`` and ``__Auth`` rows for all dropped ``ISM Settings`` fields.
"""

from __future__ import annotations

import frappe
from frappe.utils.password import get_decrypted_password

from ism.utils.site_config import (
	PORTAL_PIN_ENCRYPTION_KEY,
	PORTAL_SESSION_SIGNING_SECRET_KEY,
	_persist_site_config_key,
	_read_site_config_key,
	_set_in_memory_conf,
	ensure_portal_crypto_secrets,
)

_MIGRATED_AUTH_SECRETS: tuple[str, ...] = (
	PORTAL_SESSION_SIGNING_SECRET_KEY,
	PORTAL_PIN_ENCRYPTION_KEY,
)

_DROPPED_ISM_SETTINGS_FIELDS: tuple[str, ...] = (
	"telnyx_webhook_tolerance_seconds",
	"otp_code_length",
	"otp_ttl_seconds",
	"otp_resend_cooldown_seconds",
	"otp_max_verify_attempts",
	"otp_lockout_seconds",
	"otp_phone_rate_limit_per_hour",
	"otp_ip_rate_limit_per_hour",
	"portal_session_cookie_name",
	"portal_session_ttl_days",
	"portal_session_signing_secret",
	"portal_session_cookie_samesite",
	"portal_session_secure_cookie",
	"transactional_email_rate_limit_per_hour",
	"transactional_email_ip_rate_limit_per_hour",
	"estimation_sigma",
	"self_serve_booking_ip_rate_limit_per_hour",
	"self_serve_booking_phone_rate_limit_per_day",
	"self_serve_honeypot_enabled",
	"portal_brand_name",
	"portal_support_phone",
	"portal_booking_token_ttl_days",
	"portal_pin_encryption_key",
)


def _migrate_crypto_secrets_to_site_config() -> None:
	conf = getattr(frappe, "conf", None)
	for key_name in _MIGRATED_AUTH_SECRETS:
		existing_conf = conf.get(key_name) if conf is not None else None
		if isinstance(existing_conf, str) and existing_conf.strip():
			continue
		existing_disk = _read_site_config_key(key_name)
		if existing_disk:
			_set_in_memory_conf(key_name, existing_disk)
			continue

		legacy_val = get_decrypted_password(
			"ISM Settings",
			"ISM Settings",
			fieldname=key_name,
			raise_exception=False,
		)
		if isinstance(legacy_val, bytes):
			legacy_val = legacy_val.decode("utf-8", errors="ignore")
		if isinstance(legacy_val, str) and legacy_val.strip():
			cleaned = legacy_val.strip()
			_persist_site_config_key(key_name, cleaned)
			_set_in_memory_conf(key_name, cleaned)

	ensure_portal_crypto_secrets()


def _drop_portal_otp_challenge() -> None:
	if (
		frappe.db.table_exists("SMS Audit Log")
		and frappe.db.has_column("SMS Audit Log", "reference_doctype")
		and frappe.db.has_column("SMS Audit Log", "reference_name")
	):
		frappe.db.sql(
			"""
			UPDATE `tabSMS Audit Log`
			SET `reference_doctype` = NULL, `reference_name` = NULL
			WHERE `reference_doctype` = 'Portal OTP Challenge'
			"""
		)

	frappe.delete_doc_if_exists("DocType", "Portal OTP Challenge", force=1)
	frappe.db.sql_ddl("DROP TABLE IF EXISTS `tabPortal OTP Challenge`")


def _drop_portal_session_audit_columns() -> None:
	if not frappe.db.table_exists("Customer Portal Session"):
		return
	if frappe.db.has_column("Customer Portal Session", "issued_ip"):
		frappe.db.sql_ddl("ALTER TABLE `tabCustomer Portal Session` DROP COLUMN `issued_ip`")
	if frappe.db.has_column("Customer Portal Session", "last_ip"):
		frappe.db.sql_ddl("ALTER TABLE `tabCustomer Portal Session` DROP COLUMN `last_ip`")
	if frappe.db.has_column("Customer Portal Session", "user_agent_hash"):
		frappe.db.sql_ddl("ALTER TABLE `tabCustomer Portal Session` DROP COLUMN `user_agent_hash`")
	if frappe.db.has_column("Customer Portal Session", "source_otp_challenge"):
		frappe.db.sql_ddl("ALTER TABLE `tabCustomer Portal Session` DROP COLUMN `source_otp_challenge`")
	if frappe.db.has_column("Customer Portal Session", "source_token_hash"):
		frappe.db.sql_ddl("ALTER TABLE `tabCustomer Portal Session` DROP COLUMN `source_token_hash`")
	if frappe.db.has_column("Customer Portal Session", "revoked_reason"):
		frappe.db.sql_ddl("ALTER TABLE `tabCustomer Portal Session` DROP COLUMN `revoked_reason`")


def _cleanup_dropped_ism_settings_rows() -> None:
	frappe.db.sql(
		"""
		DELETE FROM `tabSingles`
		WHERE `doctype` = 'ISM Settings' AND `field` IN %s
		""",
		(_DROPPED_ISM_SETTINGS_FIELDS,),
	)
	frappe.db.sql(
		"""
		DELETE FROM `__Auth`
		WHERE `doctype` = 'ISM Settings' AND `fieldname` IN %s
		""",
		(_MIGRATED_AUTH_SECRETS,),
	)


def execute() -> None:
	_migrate_crypto_secrets_to_site_config()
	_drop_portal_otp_challenge()
	_drop_portal_session_audit_columns()
	_cleanup_dropped_ism_settings_rows()
	frappe.clear_cache()
