# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""RBAC helpers and Shop Board event insertion/realtime publishing primitives."""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any

import frappe
from frappe import _
from frappe.utils import now_datetime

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


def _parse_json(raw: Any, default: Any) -> Any:
	if raw is None or raw == "":
		return default
	if isinstance(raw, (dict, list)):
		return raw
	if isinstance(raw, str):
		try:
			return json.loads(raw)
		except Exception:
			return default
	return default


def _insert_board_event(
	*,
	thread_key: str,
	thread_type: str | None,
	repair_order: str | None,
	actor_type: str,
	payload_type: str,
	body_text: str,
	actor_user: str | None = None,
	intent_tag: str | None = None,
	target_role: str = "ALL",
	action_item: str | None = None,
	card_schema: dict[str, Any] | None = None,
	metadata: dict[str, Any] | None = None,
	resolution_state: str = "NONE",
	resolution_payload: dict[str, Any] | None = None,
	parent_event: str | None = None,
	idempotency_key: str | None = None,
	ai_status: str = "NONE",
) -> Any:
	clean_idem = (
		idempotency_key.strip() if isinstance(idempotency_key, str) and idempotency_key.strip() else None
	)
	payload: dict[str, Any] = {
		"doctype": "Shop Board Event",
		"thread": thread_key,
		"thread_type": thread_type or "REPAIR_ORDER",
		"repair_order": repair_order,
		"event_timestamp": now_datetime(),
		"actor_type": actor_type,
		"actor_user": actor_user,
		"intent_tag": intent_tag,
		"payload_type": payload_type,
		"target_role": target_role,
		"body_text": body_text,
		"card_schema": json.dumps(card_schema, default=str) if card_schema is not None else None,
		"metadata_json": json.dumps(metadata, default=str) if metadata is not None else None,
		"resolution_state": resolution_state,
		"resolution_payload": (
			json.dumps(resolution_payload, default=str) if resolution_payload is not None else None
		),
		"parent_event": parent_event,
		"idempotency_key": clean_idem,
		"ai_status": ai_status,
	}
	if action_item and frappe.db.has_column("Shop Board Event", "action_item"):
		payload["action_item"] = action_item

	doc = frappe.get_doc(payload)
	doc.insert(ignore_permissions=True)
	return doc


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
	payload = {
		"name": event_doc.name,
		"thread": event_doc.thread,
		"thread_type": event_doc.thread_type,
		"repair_order": event_doc.repair_order,
		"event_timestamp": str(event_doc.event_timestamp) if event_doc.event_timestamp else None,
		"actor_type": event_doc.actor_type,
		"actor_user": event_doc.actor_user,
		"intent_tag": event_doc.intent_tag,
		"payload_type": event_doc.payload_type,
		"target_role": event_doc.target_role,
		"body_text": event_doc.body_text,
		"action_item": getattr(event_doc, "action_item", None),
		"card_schema": _parse_json(getattr(event_doc, "card_schema", None), None),
		"resolution_state": event_doc.resolution_state,
		"resolution_payload": _parse_json(getattr(event_doc, "resolution_payload", None), None),
		"parent_event": event_doc.parent_event,
		"ai_status": event_doc.ai_status,
	}
	frappe.publish_realtime(
		"ism_board_event",
		payload,
		doctype="Shop Board Thread",
		docname=event_doc.thread,
		after_commit=True,
	)


__all__ = [
	"ADMIN_MEDIA_ROLES",
	"MANAGER_ROLES",
	"TECH_ROLES",
	"_as_system_user",
	"_get_event_name_by_idempotency_key",
	"_insert_board_event",
	"_publish_board_event",
	"assert_can_commit_approval_gate",
	"assert_can_manage_board_actions",
	"assert_can_manage_media_storage",
	"resolve_actor_role",
]
