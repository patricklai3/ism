# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Idempotent seeder for dedicated Frappe service users per Paperclip actor role."""

from __future__ import annotations

from typing import Any

import frappe
from frappe.core.doctype.user.user import generate_keys

from ism.setup_tasks.seed import ensure_ism_roles

PAPERCLIP_ACTOR_SPECS: tuple[dict[str, Any], ...] = (
	{
		"role_id": "intake-router",
		"env_suffix": "INTAKE_ROUTER",
		"email": "agent-intake@ism.local",
		"first_name": "ISM Intake Router",
		"roles": ("ISM Service Advisor",),
	},
	{
		"role_id": "car-worker",
		"env_suffix": "CAR_WORKER",
		"email": "agent-car@ism.local",
		"first_name": "ISM Car Case Worker",
		"roles": ("ISM Service Advisor", "Sales User"),
	},
	{
		"role_id": "capacity-actor",
		"env_suffix": "CAPACITY_ACTOR",
		"email": "agent-capacity@ism.local",
		"first_name": "ISM Capacity Actor",
		"roles": ("ISM Service Advisor",),
	},
	{
		"role_id": "parts-actor",
		"env_suffix": "PARTS_ACTOR",
		"email": "agent-parts@ism.local",
		"first_name": "ISM Parts Actor",
		"roles": (
			"ISM Service Advisor",
			"Purchase User",
			"Purchase Manager",
			"Stock User",
			"Stock Manager",
			"Item Manager",
		),
	},
	{
		"role_id": "billing-actor",
		"env_suffix": "BILLING_ACTOR",
		"email": "agent-billing@ism.local",
		"first_name": "ISM Billing Actor",
		"roles": (
			"ISM Manager",
			"ISM Service Advisor",
			"Accounts User",
			"Accounts Manager",
			"Sales User",
			"Purchase User",
		),
	},
	{
		"role_id": "comms-actor",
		"env_suffix": "COMMS_ACTOR",
		"email": "agent-comms@ism.local",
		"first_name": "ISM Comms Actor",
		"roles": ("ISM Service Advisor",),
	},
)


def _available_roles(desired_roles: tuple[str, ...]) -> list[str]:
	"""Filter desired role names to those installed in the current Frappe/ERPNext site."""
	return [role for role in desired_roles if frappe.db.exists("Role", role)]


def provision_paperclip_actor_users(rotate_keys: bool = False) -> dict[str, Any]:
	"""Create or update all 6 Paperclip actor Frappe users and return their env credential block.

	Invoke via bench/slot execute:
		bench --site <site> execute ism.setup_tasks.paperclip_actors.provision_paperclip_actor_users
	"""
	ensure_ism_roles()
	results: list[dict[str, Any]] = []
	env_lines: list[str] = []

	for spec in PAPERCLIP_ACTOR_SPECS:
		email = str(spec["email"])
		first_name = str(spec["first_name"])
		env_suffix = str(spec["env_suffix"])
		target_roles = _available_roles(tuple(spec["roles"]))

		if frappe.db.exists("User", email):
			user_doc = frappe.get_doc("User", email)
			existing_roles = {row.role for row in (user_doc.roles or [])}
			dirty = False
			if not user_doc.enabled:
				user_doc.enabled = 1
				dirty = True
			if user_doc.first_name != first_name:
				user_doc.first_name = first_name
				dirty = True
			for role in target_roles:
				if role not in existing_roles:
					user_doc.append("roles", {"role": role})
					dirty = True
			if dirty:
				user_doc.save(ignore_permissions=True)
			status = "updated"
		else:
			user_doc = frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": first_name,
					"enabled": 1,
					"user_type": "System User",
					"send_welcome_email": 0,
					"roles": [{"role": role} for role in target_roles],
				}
			)
			user_doc.insert(ignore_permissions=True)
			status = "created"

		existing_api_key = str(user_doc.api_key or "").strip()
		if rotate_keys or not existing_api_key:
			key_result = generate_keys(email) or {}
			api_secret = str(key_result.get("api_secret") or "").strip()
			api_key = str(frappe.db.get_value("User", email, "api_key") or "").strip()
			key_status = "rotated" if existing_api_key else "generated"
		else:
			api_key = existing_api_key
			api_secret = str(user_doc.get_password("api_secret", raise_exception=False) or "").strip()
			if not api_secret:
				key_result = generate_keys(email) or {}
				api_secret = str(key_result.get("api_secret") or "").strip()
				api_key = str(frappe.db.get_value("User", email, "api_key") or "").strip()
				key_status = "generated"
			else:
				key_status = "preserved"

		results.append(
			{
				"role_id": spec["role_id"],
				"email": email,
				"status": status,
				"key_status": key_status,
				"roles": target_roles,
				"api_key": api_key,
				"api_secret": api_secret,
			}
		)
		env_lines.append(f"FRAPPE_API_KEY_{env_suffix}={api_key}")
		env_lines.append(f"FRAPPE_API_SECRET_{env_suffix}={api_secret}")

	return {
		"actors": results,
		"env_block": "\n".join(env_lines),
	}
