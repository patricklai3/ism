# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""RBAC helpers and Shop Board event insertion/realtime publishing primitives."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

import frappe
from frappe import _

from ism.board.contracts import ro_thread_key

MANAGER_ROLES: frozenset[str] = frozenset({"System Manager", "ISM Manager", "ISM Service Advisor"})
ADMIN_MEDIA_ROLES: frozenset[str] = frozenset({"System Manager", "ISM Manager"})
TECH_ROLES: frozenset[str] = frozenset({"ISM Technician"})


# ---------------------------------------------------------------------------
# RBAC Helpers
# ---------------------------------------------------------------------------


def resolve_actor_role(user: str | None = None) -> str:
	"""Return 'MANAGER' for Manager/Advisor/System Manager, 'TECH' for Technician/RO reader, else throw."""
	target_user = (user or getattr(frappe.session, "user", None) or "").strip()
	if not target_user or target_user == "Guest":
		frappe.throw(
			_("Authentication is required to access the Shop Board."),
			frappe.PermissionError,
		)

	if target_user == "Administrator":
		return "MANAGER"

	roles = set(frappe.get_roles(target_user) or [])
	if roles & MANAGER_ROLES:
		return "MANAGER"

	if (roles & TECH_ROLES) or frappe.has_permission("Repair Order", "read", user=target_user):
		return "TECH"

	frappe.throw(
		_("You do not have permission to access the Shop Board."),
		frappe.PermissionError,
	)


def assert_can_manage_board_actions(user: str | None = None) -> str:
	"""Assert that user is a Manager/Advisor/System Manager; raise frappe.PermissionError otherwise."""
	role = resolve_actor_role(user)
	if role != "MANAGER":
		frappe.throw(
			_("Only ISM Manager, ISM Service Advisor, or System Manager can access manager board controls."),
			frappe.PermissionError,
		)
	return "MANAGER"


assert_can_commit_approval_gate = assert_can_manage_board_actions


def assert_can_manage_media_storage(user: str | None = None) -> str:
	"""Assert that user is an ISM Manager or System Manager for media storage diagnostics."""
	target_user = (user or getattr(frappe.session, "user", None) or "").strip()
	if not target_user or target_user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	if target_user == "Administrator":
		return "MANAGER"
	roles = set(frappe.get_roles(target_user) or [])
	if roles & ADMIN_MEDIA_ROLES:
		return "MANAGER"
	frappe.throw(
		_("Only ISM Manager or System Manager can test or manage media storage."),
		frappe.PermissionError,
	)


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------


@contextmanager
def _as_system_user():
	"""Temporarily elevate to Administrator for verified internal ERP calls; always restores prior user."""
	prev_user = getattr(frappe.session, "user", None) or "Administrator"
	if prev_user == "Administrator":
		yield prev_user
		return
	frappe.set_user("Administrator")  # nosemgrep: frappe-setuser
	try:
		yield prev_user
	finally:
		frappe.set_user(prev_user)  # nosemgrep: frappe-setuser


def _get_event_name_by_idempotency_key(
	idempotency_key: str, *, lock_in_share_mode: bool = False
) -> str | None:
	if lock_in_share_mode:
		rows = frappe.db.sql(
			"""
			SELECT `name`
			FROM `tabShop Board Event`
			WHERE `idempotency_key` = %s
			LIMIT 1
			LOCK IN SHARE MODE
			""",
			(idempotency_key,),
			as_dict=True,
		)
		return rows[0]["name"] if rows else None
	return frappe.db.get_value(
		"Shop Board Event",
		{"idempotency_key": idempotency_key},
		"name",
	)


def _publish_board_event(event_doc: Any) -> None:
	ro_name = getattr(event_doc, "repair_order", None)
	thread_key = ro_thread_key(str(ro_name)) if ro_name else None
	payload = {
		"name": event_doc.name,
		"thread": thread_key,
		"thread_id": thread_key,
		"thread_key": thread_key,
		"repair_order": ro_name,
		"event_timestamp": str(event_doc.event_timestamp) if event_doc.event_timestamp else None,
		"actor_type": event_doc.actor_type,
		"actor_user": event_doc.actor_user,
		"intent_tag": event_doc.intent_tag,
		"payload_type": event_doc.payload_type,
		"body_text": event_doc.body_text,
	}
	if ro_name:
		frappe.publish_realtime(
			"ism_board_event",
			payload,
			doctype="Repair Order",
			docname=ro_name,
			after_commit=True,
		)


__all__ = [
	"ADMIN_MEDIA_ROLES",
	"MANAGER_ROLES",
	"TECH_ROLES",
	"_as_system_user",
	"_get_event_name_by_idempotency_key",
	"_publish_board_event",
	"assert_can_commit_approval_gate",
	"assert_can_manage_board_actions",
	"assert_can_manage_media_storage",
	"resolve_actor_role",
]
