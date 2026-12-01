# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Frozen contracts and enums for Active-RO Shop Board threads & events."""

from __future__ import annotations

import frappe

THREAD_TYPES: tuple[str, ...] = ("REPAIR_ORDER",)

BOARD_STATUSES: tuple[str, ...] = (
	"ACTIVE",
	"NEEDS_ACTION",
	"BLOCKED_PARTS",
	"WAITING_CUSTOMER",
	"CLOSED",
)

BLOCKED_BOARD_STATUSES: tuple[str, ...] = (
	"NEEDS_ACTION",
	"BLOCKED_PARTS",
	"WAITING_CUSTOMER",
)

CLOSED_RO_STATUSES: tuple[str, ...] = (
	"Closed / Released",
	"Cancelled",
	"Billed / Paid",
)

CAPTURE_LOCKED_RO_STATUSES: tuple[str, ...] = (
	"Closed / Released",
	"Cancelled",
)

ACTOR_TYPES: tuple[str, ...] = (
	"TECH",
	"MANAGER",
	"AI",
	"SYSTEM",
)

PAYLOAD_TYPES: tuple[str, ...] = (
	"MEDIA_CAPTURE",
	"TEXT",
	"STATE_MUTATION",
)

RESOLUTION_STATES: tuple[str, ...] = (
	"NONE",
	"PENDING",
	"RESOLVED",
	"REJECTED",
)

TARGET_ROLES: tuple[str, ...] = (
	"TECH",
	"MANAGER",
	"ALL",
)

AI_STATUSES: tuple[str, ...] = (
	"NONE",
	"QUEUED",
	"PROCESSING",
	"COMPLETED",
	"FAILED",
)

IMMUTABLE_EVENT_FIELDS: tuple[str, ...] = (
	"thread",
	"thread_type",
	"repair_order",
	"actor_type",
	"actor_user",
	"payload_type",
	"body_text",
	"metadata_json",
	"media_attachments",
	"idempotency_key",
)


class BoardContractError(frappe.ValidationError, ValueError):
	"""Raised when a board identifier or payload violates frozen contracts."""


def ro_thread_key(ro_name: str) -> str:
	"""Return canonical thread_key ``RO:<ro_name>``, normalizing already-prefixed values."""
	if not isinstance(ro_name, str) or not ro_name.strip():
		raise BoardContractError("ro_name must be a non-empty string.")
	cleaned = ro_name.strip()
	if cleaned.startswith("RO:"):
		inner = cleaned[3:].strip()
		if not inner:
			raise BoardContractError("ro_name cannot be empty after 'RO:' prefix.")
		return f"RO:{inner}"
	return f"RO:{cleaned}"


def parse_ro_from_thread_key(thread_key: str | None) -> str | None:
	"""Extract Repair Order name from a canonical ``RO:<ro_name>`` key, or None."""
	if not isinstance(thread_key, str):
		return None
	cleaned = thread_key.strip()
	if not cleaned.startswith("RO:"):
		return None
	inner = cleaned[3:].strip()
	return inner or None


__all__ = [
	"ACTOR_TYPES",
	"AI_STATUSES",
	"BLOCKED_BOARD_STATUSES",
	"BOARD_STATUSES",
	"CAPTURE_LOCKED_RO_STATUSES",
	"CLOSED_RO_STATUSES",
	"IMMUTABLE_EVENT_FIELDS",
	"PAYLOAD_TYPES",
	"RESOLUTION_STATES",
	"TARGET_ROLES",
	"THREAD_TYPES",
	"BoardContractError",
	"parse_ro_from_thread_key",
	"ro_thread_key",
]
