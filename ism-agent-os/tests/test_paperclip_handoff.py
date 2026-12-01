"""Unit tests for the peer-to-peer Paperclip handoff CLI."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch

from paperclip.bridge.handoff import (
	delegate_handoff,
	reply_parent_handoff,
)
from paperclip.bridge.handoff import (
	main as handoff_main,
)
from paperclip.bridge.paperclip_client import PaperclipApiError, PaperclipConfig
from tools.actor_policy import ContextFirewallError
from tools.event_poller import bind_ticket


class FakeHandoffPaperclipClient:
	def __init__(self) -> None:
		self.config = PaperclipConfig(url="http://localhost:3100")
		self.issues: dict[str, dict[str, Any]] = {}
		self.comments: list[dict[str, Any]] = []
		self.wakeups: list[dict[str, Any]] = []
		self.wake_status_override: int | None = None
		self._seq = 0

	def _next_id(self, prefix: str) -> str:
		self._seq += 1
		return f"{prefix}-{self._seq}"

	def create_issue(self, company_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		issue_id = self._next_id("iss")
		obj = {"id": issue_id, "companyId": company_id, **dict(payload)}
		self.issues[issue_id] = obj
		return obj

	def get_issue(self, issue_id: str) -> dict[str, Any]:
		if issue_id not in self.issues:
			raise PaperclipApiError("Not found", status_code=404)
		return dict(self.issues[issue_id])

	def update_issue(self, issue_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		self.issues[issue_id].update(dict(payload))
		return dict(self.issues[issue_id])

	def add_comment(self, issue_id: str, body: str, metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
		cid = self._next_id("cmt")
		rec = {"id": cid, "issue_id": issue_id, "body": body, "metadata": dict(metadata or {})}
		self.comments.append(rec)
		return rec

	def wake_agent(
		self,
		agent_id: str,
		*,
		wake_reason: str,
		issue_id: str | None = None,
		context: Mapping[str, Any] | None = None,
	) -> dict[str, Any]:
		if self.wake_status_override:
			raise PaperclipApiError("Conflict", status_code=self.wake_status_override)
		rec = {"agent_id": agent_id, "wake_reason": wake_reason, "issue_id": issue_id, "context": dict(context or {})}
		self.wakeups.append(rec)
		return rec


def _write_routing_map(runtime_dir: Path) -> None:
	rm = {
		"version": 1,
		"company_id": "co-lightspeed",
		"paperclip_url": "http://localhost:3100",
		"roles": {
			"intake-router": ["ag-intake"],
			"car-worker": ["ag-car-1", "ag-car-2", "ag-car-3"],
			"capacity-actor": ["ag-capacity"],
			"parts-actor": ["ag-parts"],
			"billing-actor": ["ag-billing"],
			"comms-actor": ["ag-comms"],
		},
		"agents": [
			{"slug": "intake-router", "role": "intake-router", "agent_id": "ag-intake"},
			{"slug": "car-worker-1", "role": "car-worker", "agent_id": "ag-car-1"},
			{"slug": "car-worker-2", "role": "car-worker", "agent_id": "ag-car-2"},
			{"slug": "car-worker-3", "role": "car-worker", "agent_id": "ag-car-3"},
			{"slug": "capacity-actor", "role": "capacity-actor", "agent_id": "ag-capacity"},
			{"slug": "parts-actor", "role": "parts-actor", "agent_id": "ag-parts"},
			{"slug": "billing-actor", "role": "billing-actor", "agent_id": "ag-billing"},
			{"slug": "comms-actor", "role": "comms-actor", "agent_id": "ag-comms"},
		],
	}
	(runtime_dir / "routing_map.json").write_text(json.dumps(rm, indent=2), encoding="utf-8")


class TestPaperclipHandoff(unittest.TestCase):
	def test_delegate_to_singleton_links_parent_and_wakes_target(self) -> None:
		fake_pc = FakeHandoffPaperclipClient()
		with tempfile.TemporaryDirectory() as tmp:
			rt = Path(tmp)
			_write_routing_map(rt)
			env = {"ISM_ACTOR_ROLE": "car-worker-1", "PAPERCLIP_TASK_ID": "iss-parent-42"}
			with patch.dict(os.environ, env, clear=False):
				res = delegate_handoff(
					to="billing-actor",
					title="Submit Sales Invoice for RO-0142",
					body="Work completed and odometer verified.",
					payload={"repair_order": "RO-0142", "odometer_out": 52110},
					priority="high",
					data_dir=rt,
					client=fake_pc,
				)
			self.assertTrue(res["success"])
			self.assertEqual(res["assignee_agent_id"], "ag-billing")
			self.assertEqual(res["parent_id"], "iss-parent-42")
			self.assertTrue(res["woke"])

			created = fake_pc.issues[res["issue_id"]]
			self.assertEqual(created["parentId"], "iss-parent-42")
			self.assertEqual(created["assigneeAgentId"], "ag-billing")
			self.assertIn("RO-0142", created["description"])
			self.assertEqual(fake_pc.wakeups[0]["agent_id"], "ag-billing")
			self.assertEqual(fake_pc.wakeups[0]["issue_id"], res["issue_id"])

			# Short display aliases (--to dispatcher, --to billing, --to parts, --to comms, --to intake)
			r_disp = delegate_handoff(to="dispatcher", title="Book bay", data_dir=rt, client=fake_pc)
			self.assertEqual(r_disp["assignee_agent_id"], "ag-capacity")
			r_bill = delegate_handoff(to="billing", title="Bill RO", data_dir=rt, client=fake_pc)
			self.assertEqual(r_bill["assignee_agent_id"], "ag-billing")

	def test_delegate_to_pooled_worker_uses_affinity_or_round_robin(self) -> None:
		fake_pc = FakeHandoffPaperclipClient()
		with tempfile.TemporaryDirectory() as tmp:
			rt = Path(tmp)
			_write_routing_map(rt)
			bind_ticket(["RO:RO-777"], "iss-existing-777", assignee_agent_id="ag-car-2", data_dir=rt)

			# Affinity hit for existing RO-777
			r_aff = delegate_handoff(
				to="car-worker",
				title="Customer reply on RO-777",
				target_key="RO:RO-777",
				data_dir=rt,
				client=fake_pc,
			)
			self.assertEqual(r_aff["assignee_agent_id"], "ag-car-2")

			# Round-robin for unmapped cars
			r1 = delegate_handoff(to="car-worker", title="New car A", data_dir=rt, client=fake_pc)
			r2 = delegate_handoff(to="car-worker", title="New car B", data_dir=rt, client=fake_pc)
			self.assertEqual(r1["assignee_agent_id"], "ag-car-1")
			self.assertEqual(r2["assignee_agent_id"], "ag-car-2")

			# Direct slug targeting
			r_slug = delegate_handoff(to="car-worker-3", title="Direct to 3", data_dir=rt, client=fake_pc)
			self.assertEqual(r_slug["assignee_agent_id"], "ag-car-3")

	def test_delegate_to_comms_enforces_context_firewall(self) -> None:
		fake_pc = FakeHandoffPaperclipClient()
		with tempfile.TemporaryDirectory() as tmp:
			rt = Path(tmp)
			_write_routing_map(rt)
			with self.assertRaises(ContextFirewallError):
				delegate_handoff(
					to="comms-actor",
					title="Send quote link",
					payload={"vehicle": "2023 White Model 3 (EV-100)", "supplier_cost": 85.0},
					data_dir=rt,
					client=fake_pc,
				)
			self.assertEqual(len(fake_pc.issues), 0)

			ok = delegate_handoff(
				to="comms-actor",
				title="Send quote link",
				payload={"vehicle": "2023 White Model 3 (EV-100)", "total_cad": 210.0},
				data_dir=rt,
				client=fake_pc,
			)
			self.assertTrue(ok["success"])
			self.assertEqual(ok["assignee_agent_id"], "ag-comms")

	def test_reply_parent_posts_comment_closes_child_and_wakes_parent_owner(self) -> None:
		fake_pc = FakeHandoffPaperclipClient()
		fake_pc.issues["iss-parent-1"] = {
			"id": "iss-parent-1",
			"title": "[RO:RO-100] Brake Service",
			"assigneeAgentId": "ag-car-2",
		}
		fake_pc.issues["iss-child-9"] = {
			"id": "iss-child-9",
			"title": "Book bay for RO-100",
			"parentId": "iss-parent-1",
			"assigneeAgentId": "ag-capacity",
			"status": "in_progress",
		}
		with tempfile.TemporaryDirectory() as tmp:
			rt = Path(tmp)
			_write_routing_map(rt)
			env = {"ISM_ACTOR_ROLE": "capacity-actor", "PAPERCLIP_TASK_ID": "iss-child-9"}
			with patch.dict(os.environ, env, clear=False):
				res = reply_parent_handoff(
					body="Booked Bay 2 (Lift) with Marcus at 13:30.",
					payload={"schedule_entry": "SE-2026-0044", "bay": "Bay 2"},
					data_dir=rt,
					client=fake_pc,
				)
			self.assertTrue(res["success"])
			self.assertEqual(res["parent_id"], "iss-parent-1")
			self.assertEqual(res["parent_assignee_agent_id"], "ag-car-2")
			self.assertTrue(res["closed_child"])
			self.assertTrue(res["woke"])

			self.assertEqual(fake_pc.issues["iss-child-9"]["status"], "done")
			self.assertEqual(len(fake_pc.comments), 1)
			self.assertEqual(fake_pc.comments[0]["issue_id"], "iss-parent-1")
			self.assertIn("SE-2026-0044", fake_pc.comments[0]["body"])
			self.assertEqual(fake_pc.wakeups[0]["agent_id"], "ag-car-2")
			self.assertEqual(fake_pc.wakeups[0]["issue_id"], "iss-parent-1")

	def test_cli_at_file_payload_dry_run_and_non_fatal_409_wake(self) -> None:
		fake_pc = FakeHandoffPaperclipClient()
		fake_pc.wake_status_override = 409
		with tempfile.TemporaryDirectory() as tmp:
			rt = Path(tmp)
			_write_routing_map(rt)
			payload_file = rt / "handoff.json"
			payload_file.write_text(json.dumps({"repair_order": "RO-505", "qty": 2}), encoding="utf-8")

			rc = handoff_main([
				"--to",
				"parts-actor",
				"--title",
				"Reserve pads for RO-505",
				"--payload-json",
				f"@{payload_file}",
				"--data-dir",
				str(rt),
				"--dry-run",
			])
			self.assertEqual(rc, 0)

			# 409 on wake_agent is treated as already_running (non-fatal)
			res = delegate_handoff(
				to="parts-actor",
				title="Reserve pads",
				data_dir=rt,
				client=fake_pc,
			)
			self.assertTrue(res["success"])
			self.assertFalse(res["woke"])
			self.assertEqual(res["wake_note"], "already_running")


if __name__ == "__main__":
	unittest.main()
