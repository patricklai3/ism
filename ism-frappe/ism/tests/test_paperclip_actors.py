# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from __future__ import annotations

import frappe
from frappe.tests import IntegrationTestCase

from ism.setup_tasks.paperclip_actors import (
	PAPERCLIP_ACTOR_SPECS,
	provision_paperclip_actor_users,
)


class TestPaperclipActors(IntegrationTestCase):
	def test_provision_paperclip_actor_users_is_idempotent_and_preserves_or_rotates_keys(self) -> None:
		first = provision_paperclip_actor_users(rotate_keys=False)
		actors = first["actors"]
		self.assertEqual(len(actors), len(PAPERCLIP_ACTOR_SPECS))

		by_role = {row["role_id"]: row for row in actors}
		for spec in PAPERCLIP_ACTOR_SPECS:
			role_id = spec["role_id"]
			email = spec["email"]
			self.assertTrue(frappe.db.exists("User", email))
			self.assertTrue(by_role[role_id]["api_key"])
			self.assertTrue(by_role[role_id]["api_secret"])
			self.assertIn(f"FRAPPE_API_KEY_{spec['env_suffix']}=", first["env_block"])
			self.assertIn(f"FRAPPE_API_SECRET_{spec['env_suffix']}=", first["env_block"])
			assigned = set(frappe.get_roles(email))
			self.assertIn("ISM Service Advisor", assigned)

		self.assertIn("ISM Manager", set(frappe.get_roles("agent-billing@ism.local")))

		# Re-running without rotate_keys preserves existing API keys & secrets
		second = provision_paperclip_actor_users(rotate_keys=False)
		by_role_second = {row["role_id"]: row for row in second["actors"]}
		for spec in PAPERCLIP_ACTOR_SPECS:
			role_id = spec["role_id"]
			self.assertEqual(by_role_second[role_id]["key_status"], "preserved")
			self.assertEqual(by_role_second[role_id]["api_key"], by_role[role_id]["api_key"])
			self.assertEqual(by_role_second[role_id]["api_secret"], by_role[role_id]["api_secret"])

		# Explicit rotate_keys generates fresh secrets
		rotated = provision_paperclip_actor_users(rotate_keys=True)
		by_role_rot = {row["role_id"]: row for row in rotated["actors"]}
		self.assertEqual(by_role_rot["billing-actor"]["key_status"], "rotated")
		self.assertNotEqual(by_role_rot["billing-actor"]["api_secret"], by_role["billing-actor"]["api_secret"])
