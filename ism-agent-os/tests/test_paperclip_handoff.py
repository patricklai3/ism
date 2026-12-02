"""Unit tests for the peer-to-peer Paperclip handoff CLI."""

from __future__ import annotations

import http.client
import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch

from paperclip.bridge.handoff import (
	clarify_in_inbox,
	delegate_handoff,
	escalate_in_inbox,
	reply_parent_handoff,
)
from paperclip.bridge.handoff import (
	main as handoff_main,
)
from paperclip.bridge.paperclip_client import (
	PaperclipApiError,
	PaperclipClient,
	PaperclipConfig,
	_CrossOriginAuthStripRedirectHandler,
)
from tools.actor_policy import ContextFirewallError
from tools.event_poller import bind_ticket, resolve_ticket


class FakeHandoffPaperclipClient:
	def __init__(self) -> None:
		self.config = PaperclipConfig(url="http://localhost:3100")
		self.issues: dict[str, dict[str, Any]] = {}
		self.comments: list[dict[str, Any]] = []
		self.interactions: list[dict[str, Any]] = []
		self.approvals: list[dict[str, Any]] = []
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

	def create_interaction(self, issue_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		iid = self._next_id("int")
		rec = {"id": iid, "issue_id": issue_id, "status": "pending", **dict(payload)}
		self.interactions.append(rec)
		return rec

	def create_approval(self, company_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		aid = self._next_id("apr")
		rec = {"id": aid, "company_id": company_id, "status": "pending", **dict(payload)}
		self.approvals.append(rec)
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
		"default_responsible_user_id": "local-board",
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

	def test_delegate_handoff_preserves_existing_parent_car_case_and_aliases(self) -> None:
		fake_pc = FakeHandoffPaperclipClient()
		with tempfile.TemporaryDirectory() as tmp:
			rt = Path(tmp)
			_write_routing_map(rt)
			bind_ticket(["RO:RO-888", "SE:SE-888"], "iss-parent-888", assignee_agent_id="ag-car-2", data_dir=rt)

			res = delegate_handoff(
				to="parts-actor",
				title="Order brake rotors for RO-888",
				target_key="RO:RO-888",
				parent_id="iss-parent-888",
				data_dir=rt,
				client=fake_pc,
			)
			self.assertTrue(res["success"])
			self.assertNotEqual(res["issue_id"], "iss-parent-888")

			# Parent Car Case mapping and its SE alias must NOT be clobbered by the handoff sub-issue
			self.assertEqual(resolve_ticket(["RO:RO-888"], data_dir=rt), ("iss-parent-888", "ag-car-2"))
			self.assertEqual(resolve_ticket(["SE:SE-888"], data_dir=rt), ("iss-parent-888", "ag-car-2"))

			# Unbound target_key still binds cleanly on first delegation
			res_new = delegate_handoff(
				to="car-worker",
				title="New case RO-999",
				target_key="RO:RO-999",
				data_dir=rt,
				client=fake_pc,
			)
			self.assertEqual(
				resolve_ticket(["RO:RO-999"], data_dir=rt),
				(res_new["issue_id"], res_new["assignee_agent_id"]),
			)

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

	def test_clarify_bundled_text_and_choice_interactions_and_in_review(self) -> None:
		fake_pc = FakeHandoffPaperclipClient()
		fake_pc.issues["iss-ro-10"] = {
			"id": "iss-ro-10",
			"title": "[RO:RO-0010] Walk-in intake",
			"status": "in_progress",
			"assigneeAgentId": "ag-car-1",
		}
		with tempfile.TemporaryDirectory() as tmp:
			rt = Path(tmp)
			_write_routing_map(rt)
			env = {"ISM_ACTOR_ROLE": "car-worker", "PAPERCLIP_TASK_ID": "iss-ro-10"}
			with patch.dict(os.environ, env, clear=False):
				res = clarify_in_inbox(
					title="Missing check-in fields for RO-0010",
					body="Need physical vehicle details before creating RO.",
					shorthand_questions=[
						"odometer::What is the current odometer reading (km)?",
						"plate::What is the vehicle color and license plate?",
					],
					data_dir=rt,
					client=fake_pc,
				)
			self.assertTrue(res["success"])
			self.assertEqual(res["action"], "clarification_posted")
			self.assertEqual(res["kind"], "ask_user_questions")
			self.assertEqual(res["addressee_user_id"], "local-board")
			self.assertEqual(res["issue_status"], "in_review")

			card = fake_pc.interactions[0]
			self.assertEqual(card["resolverPolicy"], "human_only")
			self.assertEqual(card["continuationPolicy"], "wake_assignee")
			self.assertEqual(card["addresseeUserId"], "local-board")
			qs = card["payload"]["questionSet"]["questions"]
			self.assertEqual(len(qs), 2)
			self.assertEqual(qs[0]["answerMode"], "text")
			self.assertNotIn("options", qs[0])
			self.assertEqual(fake_pc.issues["iss-ro-10"]["status"], "in_review")

			# Single-question choice disambiguation with customAnswer fallback
			res_choice = clarify_in_inbox(
				title="Clarify suspension side",
				shorthand_questions=["Which side needs the control arm?"],
				shorthand_options=["lh::Front Left (LH)", "rh::Front Right (RH)", "both::Both Sides"],
				issue_id="iss-ro-10",
				data_dir=rt,
				client=fake_pc,
			)
			self.assertTrue(res_choice["success"])
			q_choice = fake_pc.interactions[1]["payload"]["questionSet"]["questions"][0]
			self.assertEqual(q_choice["answerMode"], "single_select")
			self.assertEqual(len(q_choice["options"]), 3)
			self.assertEqual(q_choice["customAnswer"], {"enabled": True})

	def test_clarify_omits_addressee_on_agent_chat_and_supports_confirmation(self) -> None:
		fake_pc = FakeHandoffPaperclipClient()
		fake_pc.issues["iss-chat-1"] = {
			"id": "iss-chat-1",
			"title": "Chat with Intake",
			"status": "in_progress",
			"conversationAgentId": "ag-intake",
		}
		with tempfile.TemporaryDirectory() as tmp:
			rt = Path(tmp)
			_write_routing_map(rt)
			res = clarify_in_inbox(
				title="Confirm customer notice",
				confirm_prompt="Send pickup SMS for 2023 Pearl White Model 3 (EV-402)?",
				issue_id="iss-chat-1",
				data_dir=rt,
				client=fake_pc,
			)
			self.assertTrue(res["success"])
			self.assertEqual(res["kind"], "request_confirmation")
			self.assertIsNone(res["addressee_user_id"])
			self.assertNotIn("addresseeUserId", fake_pc.interactions[0])
			self.assertEqual(fake_pc.issues["iss-chat-1"]["reviewInteractionId"], res["interaction_id"])

	def test_escalate_creates_board_approval_and_parks_issue_in_review(self) -> None:
		fake_pc = FakeHandoffPaperclipClient()
		fake_pc.issues["iss-ap-9"] = {
			"id": "iss-ap-9",
			"title": "[AP:NAPA:INV-884] Vendor bill",
			"status": "in_progress",
			"assigneeAgentId": "ag-billing",
		}
		with tempfile.TemporaryDirectory() as tmp:
			rt = Path(tmp)
			_write_routing_map(rt)
			env = {
				"ISM_ACTOR_ROLE": "billing-actor",
				"PAPERCLIP_AGENT_ID": "ag-billing",
				"PAPERCLIP_TASK_ID": "iss-ap-9",
			}
			with patch.dict(os.environ, env, clear=False):
				res = escalate_in_inbox(
					title="Approve AP variance on INV-884",
					body="Vendor bill exceeds PO-0091 by CAD $145.00.",
					recommended_action="Approve variance or place AP bill on hold.",
					risks=["Unplanned margin reduction of $145."],
					payload={"po": "PO-0091", "delta_cad": 145.0},
					data_dir=rt,
					client=fake_pc,
				)
			self.assertTrue(res["success"])
			self.assertEqual(res["action"], "escalated")
			self.assertEqual(res["requested_by_agent_id"], "ag-billing")
			self.assertEqual(res["issue_status"], "in_review")

			apr = fake_pc.approvals[0]
			self.assertEqual(apr["type"], "request_board_approval")
			self.assertEqual(apr["requestedByAgentId"], "ag-billing")
			self.assertEqual(apr["issueIds"], ["iss-ap-9"])
			self.assertEqual(apr["payload"]["details"]["delta_cad"], 145.0)
			self.assertEqual(fake_pc.issues["iss-ap-9"]["status"], "in_review")

			# CLI dry-run smoke test for --clarify and --escalate
			rc_clar = handoff_main([
				"--clarify",
				"--title",
				"Check odometer",
				"--question",
				"Odometer reading?",
				"--issue-id",
				"iss-ap-9",
				"--data-dir",
				str(rt),
				"--dry-run",
			])
			rc_esc = handoff_main([
				"--escalate",
				"--title",
				"Approve PO",
				"--body",
				"Exceeds cap",
				"--issue-id",
				"iss-ap-9",
				"--data-dir",
				str(rt),
				"--dry-run",
			])
			self.assertEqual(rc_clar, 0)
			self.assertEqual(rc_esc, 0)

	def test_paperclip_client_includes_run_id_header(self) -> None:
		client = PaperclipClient(PaperclipConfig(url="http://localhost:3100", api_token="tok-1", run_id="run-99"))
		headers = client._headers()
		self.assertEqual(headers["Authorization"], "Bearer tok-1")
		self.assertEqual(headers["X-Paperclip-Run-Id"], "run-99")

	def test_paperclip_client_retry_semantics_exception_wrapping_and_redirect_auth_strip(self) -> None:
		class _FakeResp:
			def __init__(self, body: bytes, status: int = 200) -> None:
				self._body = body
				self.status = status

			def read(self) -> bytes:
				return self._body

			def __enter__(self):
				return self

			def __exit__(self, *_args: object) -> None:
				return None

		client = PaperclipClient(PaperclipConfig(url="http://localhost:3100", api_token="secret-tok", max_retries=2))

		# Non-idempotent POST (create_issue) must NOT retry on 503
		err_503 = urllib.error.HTTPError(
			"http://localhost:3100/api/companies/co-1/issues",
			503,
			"Service Unavailable",
			{},
			io.BytesIO(b'{"error":"busy"}'),
		)
		with (
			patch("urllib.request.urlopen", side_effect=err_503) as mock_open,
			patch("time.sleep"),
			self.assertRaises(PaperclipApiError) as ctx,
		):
			client.create_issue("co-1", {"title": "New task"})
		self.assertEqual(ctx.exception.status_code, 503)
		self.assertEqual(mock_open.call_count, 1)

		# Safe GET retries on transient HTTPException / TimeoutError and succeeds
		calls = [
			http.client.RemoteDisconnected("closed"),
			TimeoutError("timed out"),
			_FakeResp(b'{"ok":true}'),
		]
		with patch("urllib.request.urlopen", side_effect=calls) as mock_open, patch("time.sleep"):
			res = client.health()
		self.assertEqual(res, {"ok": True})
		self.assertEqual(mock_open.call_count, 3)

		# create_interaction retries ONLY when idempotencyKey is provided
		idem_calls = [
			http.client.HTTPException("reset"),
			_FakeResp(b'{"id":"int-1"}'),
		]
		with patch("urllib.request.urlopen", side_effect=idem_calls) as mock_open, patch("time.sleep"):
			res_idem = client.create_interaction("iss-1", {"idempotencyKey": "k-1", "kind": "ask_user_questions"})
		self.assertEqual(res_idem["id"], "int-1")
		self.assertEqual(mock_open.call_count, 2)

		with (
			patch("urllib.request.urlopen", side_effect=http.client.HTTPException("reset")) as mock_open,
			patch("time.sleep"),
			self.assertRaises(PaperclipApiError),
		):
			client.create_interaction("iss-1", {"kind": "ask_user_questions"})
		self.assertEqual(mock_open.call_count, 1)

		# Invalid JSON body is wrapped into PaperclipApiError (and not retried on POST)
		with (
			patch("urllib.request.urlopen", return_value=_FakeResp(b"<html>bad gateway</html>")) as mock_open,
			patch("time.sleep"),
			self.assertRaises(PaperclipApiError) as ctx_json,
		):
			client.add_comment("iss-1", "hello")
		self.assertIn("invalid JSON", str(ctx_json.exception))
		self.assertEqual(mock_open.call_count, 1)

		# Cross-origin redirect strips Authorization; same-origin preserves it
		handler = _CrossOriginAuthStripRedirectHandler()
		orig_req = urllib.request.Request(
			"http://localhost:3100/api/health",
			headers={"Authorization": "Bearer secret-tok", "Accept": "application/json"},
			method="GET",
		)
		cross_req = handler.redirect_request(orig_req, None, 302, "Found", {}, "https://evil.example/steal")
		self.assertIsNotNone(cross_req)
		assert cross_req is not None
		self.assertIsNone(cross_req.get_header("Authorization"))
		self.assertEqual(cross_req.get_header("Accept"), "application/json")

		same_req = handler.redirect_request(orig_req, None, 302, "Found", {}, "http://localhost:3100/api/v2/health")
		self.assertIsNotNone(same_req)
		assert same_req is not None
		self.assertEqual(same_req.get_header("Authorization"), "Bearer secret-tok")


if __name__ == "__main__":
	unittest.main()
