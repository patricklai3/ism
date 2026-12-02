"""Unit tests for Paperclip provisioning, unified signal bridge, media cache, serialization, and bidirectional sync."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
import unittest
import urllib.request
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from paperclip.bridge.frappe_to_paperclip import (
	BridgeConfig,
	FrappePaperclipBridge,
	start_ingress_http_server,
)
from paperclip.bridge.paperclip_client import PaperclipApiError, PaperclipConfig
from paperclip.scripts.provision_paperclip import (
	provision_paperclip,
	sync_actor_instruction_bundles,
)
from tools.client import IsmApiError
from tools.event_poller import (
	bind_ticket,
	load_poller_state,
	record_agent_action,
	resolve_ticket,
)


class FakeFrappeClient:
	def __init__(self) -> None:
		self.signals: list[dict[str, Any]] = []
		self.closed_parent_keys: list[str] = []
		self.docs: dict[tuple[str, str], dict[str, Any]] = {}
		self.rebalance_by_date: dict[str, dict[str, Any]] = {}
		self.resolved_actions: list[tuple[str, str | None]] = []
		self.dismissed_actions: list[tuple[str, str | None]] = []
		self.dismiss_404: bool = False
		self.media_blobs: dict[tuple[str, str], bytes] = {}
		self.downloaded_media: list[tuple[str, str, Path]] = []
		self.signal_poll_limits: list[int] = []
		self.signals_response_override: Any = None
		self.signals_truncated: bool = False

	def get_open_signals(self, date: str | None = None, limit: int = 200) -> dict[str, Any]:
		self.signal_poll_limits.append(limit)
		if self.signals_response_override is not None:
			return self.signals_response_override
		return {
			"success": True,
			"data": {
				"date": date or "2026-12-01",
				"generated_at": "2026-12-01T09:00:00Z",
				"signals": [dict(s) for s in self.signals],
				"closed_parent_keys": list(self.closed_parent_keys),
				"truncated": self.signals_truncated,
			},
		}

	def resolve_shop_action_item(self, action_item: str, resolution_notes: str | None = None) -> dict[str, Any]:
		self.resolved_actions.append((action_item, resolution_notes))
		return {"success": True, "data": {"name": action_item, "status": "Resolved"}}

	def dismiss_shop_action_item(self, action_item: str, reason: str | None = None) -> dict[str, Any]:
		if self.dismiss_404:
			raise IsmApiError("HTTP 404: Method not found", status_code=404)
		self.dismissed_actions.append((action_item, reason))
		return {"success": True, "data": {"name": action_item, "status": "Dismissed"}}

	def build_board_media_url(self, event_name: str, file_ref: str) -> str:
		return f"http://localhost:8000/api/method/ism.api.board.get_media?event_name={event_name}&file_ref={file_ref}"

	def download_board_media(
		self,
		event_name: str,
		file_ref: str,
		dest_dir: str | Path,
		*,
		filename: str | None = None,
		content_type: str | None = None,
	) -> Path:
		out_dir = Path(dest_dir)
		out_dir.mkdir(parents=True, exist_ok=True)
		name = filename or Path(file_ref).name or "media.bin"
		target = out_dir / name
		target.write_bytes(self.media_blobs.get((event_name, file_ref), b"FAKEBYTES"))
		self.downloaded_media.append((event_name, file_ref, target))
		return target

	def get_document(self, doctype: str, name: str) -> dict[str, Any]:
		return {"data": self.docs.get((doctype, name), {})}

	def get_rebalance_inputs(self, target_date: str, fairness_window_days: int = 14) -> dict[str, Any]:
		return self.rebalance_by_date.get(
			target_date,
			{"date": target_date, "entries": [], "technicians": [], "history": []},
		)


class FakePaperclipClient:
	def __init__(self) -> None:
		self.config = PaperclipConfig(url="http://localhost:3100")
		self.companies: list[dict[str, Any]] = []
		self.agents: list[dict[str, Any]] = []
		self.company_skills: list[dict[str, Any]] = []
		self.agent_skill_syncs: list[dict[str, Any]] = []
		self.issues: list[dict[str, Any]] = []
		self.issues_by_id: dict[str, dict[str, Any]] = {}
		self.comments: list[dict[str, Any]] = []
		self.wakeups: list[dict[str, Any]] = []
		self.get_issue_calls: list[str] = []
		self._seq = 0

	def _next_id(self, prefix: str) -> str:
		self._seq += 1
		return f"{prefix}-{self._seq}"

	def list_companies(self) -> list[dict[str, Any]]:
		return list(self.companies)

	def create_company(self, payload: Mapping[str, Any]) -> dict[str, Any]:
		obj = {"id": self._next_id("co"), **dict(payload)}
		self.companies.append(obj)
		return obj

	def list_agents(self, company_id: str) -> list[dict[str, Any]]:
		return [a for a in self.agents if a.get("company_id") == company_id]

	def create_agent(self, company_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		obj = {"id": self._next_id("ag"), "company_id": company_id, **dict(payload)}
		self.agents.append(obj)
		return obj

	def update_agent(self, agent_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		for idx, existing in enumerate(self.agents):
			if existing["id"] == agent_id:
				updated = {**existing, **dict(payload), "id": agent_id}
				self.agents[idx] = updated
				return updated
		return {"id": agent_id, **dict(payload)}

	def list_company_skills(self, company_id: str) -> list[dict[str, Any]]:
		return [dict(s) for s in self.company_skills if s.get("companyId") == company_id]

	def get_company_skill_file(self, company_id: str, skill_id: str, path: str = "SKILL.md") -> dict[str, Any]:
		for s in self.company_skills:
			if s.get("companyId") == company_id and s.get("id") == skill_id:
				return {"path": path, "content": s.get("markdown", "")}
		return {"path": path, "content": ""}

	def create_company_skill(self, company_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		slug = str(payload.get("slug") or payload.get("name") or "skill")
		obj = {
			"id": self._next_id("sk"),
			"companyId": company_id,
			"key": f"company/{company_id}/{slug}",
			"slug": slug,
			"editable": True,
			**dict(payload),
		}
		self.company_skills.append(obj)
		return dict(obj)

	def update_company_skill(self, company_id: str, skill_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		for idx, existing in enumerate(self.company_skills):
			if existing["companyId"] == company_id and existing["id"] == skill_id:
				updated = {**existing, **dict(payload)}
				self.company_skills[idx] = updated
				return dict(updated)
		return {"id": skill_id, **dict(payload)}

	def update_company_skill_file(self, company_id: str, skill_id: str, path: str, content: str) -> dict[str, Any]:
		for idx, existing in enumerate(self.company_skills):
			if existing["companyId"] == company_id and existing["id"] == skill_id:
				updated = {**existing, "markdown": content}
				self.company_skills[idx] = updated
				return {"path": path, "content": content}
		return {"path": path, "content": content}

	def sync_agent_skills(
		self,
		agent_id: str,
		desired_skills: list[str],
		*,
		mode: str = "replace",
	) -> dict[str, Any]:
		rec = {"agent_id": agent_id, "mode": mode, "desiredSkills": list(desired_skills)}
		self.agent_skill_syncs.append(rec)
		return rec

	def register_existing_issue(self, issue_id: str, **fields: Any) -> dict[str, Any]:
		obj = {"id": issue_id, "status": "in_progress", **fields}
		self.issues_by_id[issue_id] = obj
		return obj

	def get_issue(self, issue_id: str) -> dict[str, Any]:
		self.get_issue_calls.append(issue_id)
		if issue_id not in self.issues_by_id:
			raise PaperclipApiError(f"Issue {issue_id} not found", status_code=404)
		return dict(self.issues_by_id[issue_id])

	def create_issue(self, company_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		obj = {"id": self._next_id("iss"), "company_id": company_id, **dict(payload)}
		self.issues.append(obj)
		self.issues_by_id[obj["id"]] = obj
		return dict(obj)

	def update_issue(self, issue_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		existing = self.issues_by_id.get(issue_id)
		if existing is None:
			raise PaperclipApiError(f"Issue {issue_id} not found", status_code=404)
		existing.update(dict(payload))
		return dict(existing)

	def add_comment(self, issue_id: str, body: str, metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
		obj = {"id": self._next_id("cmt"), "issue_id": issue_id, "body": body, "metadata": dict(metadata or {})}
		self.comments.append(obj)
		return obj

	def wake_agent(
		self,
		agent_id: str,
		*,
		wake_reason: str,
		issue_id: str | None = None,
		context: Mapping[str, Any] | None = None,
	) -> dict[str, Any]:
		obj = {"agent_id": agent_id, "wake_reason": wake_reason, "issue_id": issue_id, "context": dict(context or {})}
		self.wakeups.append(obj)
		return obj


def _make_cfg(data_dir: Path, *, webhook_secret: str = "") -> BridgeConfig:
	return BridgeConfig(
		env_file=None,
		frappe_url="http://localhost:8000",
		paperclip_url="http://localhost:3100",
		paperclip_company_id="co-1",
		paperclip_api_token="",
		bridge_host="127.0.0.1",
		bridge_port=0,
		webhook_secret=webhook_secret,
		poll_interval_sec=5.0,
		rebalance_poll_interval_sec=60.0,
		rebalance_lookahead_days=0,
		morning_rebalance_hour=7,
		dry_run=False,
		data_dir=data_dir,
	)


_DEFAULT_ROUTING = {
	"company_id": "co-1",
	"roles": {
		"car-worker": ["ag-car-1", "ag-car-2"],
		"parts-actor": ["ag-parts"],
		"billing-actor": ["ag-bill"],
		"capacity-actor": ["ag-cap"],
		"comms-actor": ["ag-comms"],
		"intake-router": ["ag-intake"],
	},
}


class TestPaperclipBridgeAndProvisioner(unittest.TestCase):
	def test_default_poll_interval_is_five_seconds(self) -> None:
		with tempfile.TemporaryDirectory() as tmp:
			empty_env = Path(tmp) / ".env.empty"
			empty_env.write_text("", encoding="utf-8")
			with patch.dict(os.environ, {}, clear=True):
				cfg = BridgeConfig.from_env(env_file=empty_env, data_dir=Path(tmp))
			self.assertEqual(cfg.poll_interval_sec, 5.0)
			self.assertEqual(cfg.rebalance_poll_interval_sec, 60.0)

	def test_provision_paperclip_dry_run_and_idempotent_apply(self) -> None:
		dry = provision_paperclip(apply=False)
		self.assertEqual(dry["mode"], "dry_run")
		self.assertEqual(dry["agent_count"], 6)
		self.assertEqual(dry["skill_count"], 7)
		self.assertTrue(all(b["status"] == "unchanged" for b in dry["bundle_sync"]))
		slugs = {a["slug"] for a in dry["agents"]}
		self.assertTrue({"intake-router", "car-worker", "capacity-actor", "parts-actor", "billing-actor", "comms-actor"}.issubset(slugs))
		self.assertTrue(all(len(a["skill_slugs"]) == 1 for a in dry["agents"]))

		fake_pc = FakePaperclipClient()
		with tempfile.TemporaryDirectory() as tmp:
			res1 = provision_paperclip(apply=True, sync_bundles=False, client=fake_pc, runtime_dir=Path(tmp))
			self.assertEqual(res1["mode"], "applied")
			self.assertEqual(len(fake_pc.agents), 6)
			self.assertEqual(len(fake_pc.company_skills), 7)
			self.assertEqual(len(fake_pc.agent_skill_syncs), 6)
			self.assertTrue(all(s["action"] == "created" for s in res1["skills"]))
			self.assertTrue(all(a["action"] == "created" for a in res1["agents"]))
			self.assertTrue(all(sync["mode"] == "replace" and len(sync["desiredSkills"]) == 1 for sync in fake_pc.agent_skill_syncs))
			self.assertTrue(all(a["reportsTo"] is None for a in fake_pc.agents))
			routing_path = Path(tmp) / "routing_map.json"
			self.assertTrue(routing_path.is_file())
			routing_data = json.loads(routing_path.read_text(encoding="utf-8"))
			self.assertIn("default_responsible_user_id", routing_data)
			self.assertEqual(len(routing_data["skills"]), 7)

			res2 = provision_paperclip(apply=True, sync_bundles=False, client=fake_pc, runtime_dir=Path(tmp))
			self.assertEqual(len(fake_pc.agents), 6)
			self.assertEqual(len(fake_pc.company_skills), 7)
			self.assertTrue(all(s["action"] == "unchanged" for s in res2["skills"]))
			self.assertTrue(all(a["action"] == "updated" for a in res2["agents"]))

	def test_sync_actor_instruction_bundles_idempotent(self) -> None:
		with tempfile.TemporaryDirectory() as tmp:
			root = Path(tmp)
			pc_dir = root / "paperclip"
			skill_dir = root / "skills" / "demo-skill"
			agent_dir = pc_dir / "agents" / "demo-actor"
			skill_dir.mkdir(parents=True)
			agent_dir.mkdir(parents=True)

			(skill_dir / "SKILL.md").write_text(
				"---\nname: demo-skill\ndescription: >-\n  ONLY for demo-actor.\n---\n\n# Demo Skill\n\nBody text.\n",
				encoding="utf-8",
			)
			agents_md = agent_dir / "AGENTS.md"
			agents_md.write_text("# Demo Actor\n\nHand-written header.\n", encoding="utf-8")

			roster = {
				"actors": [
					{
						"id": "demo-actor",
						"role": "demo-actor",
						"instructions_path": "agents/demo-actor/AGENTS.md",
						"skills": ["../skills/demo-skill/SKILL.md"],
					}
				]
			}
			check_before = sync_actor_instruction_bundles(roster, paperclip_dir=pc_dir, check_only=True)
			self.assertEqual(check_before[0]["status"], "drifted")

			first = sync_actor_instruction_bundles(roster, paperclip_dir=pc_dir, check_only=False)
			self.assertEqual(first[0]["status"], "updated")
			rendered = agents_md.read_text(encoding="utf-8")
			self.assertIn("# Demo Actor", rendered)
			self.assertIn("# Demo Skill", rendered)
			self.assertNotIn("name: demo-skill", rendered)

			second = sync_actor_instruction_bundles(roster, paperclip_dir=pc_dir, check_only=False)
			self.assertEqual(second[0]["status"], "unchanged")
			self.assertEqual(agents_md.read_text(encoding="utf-8"), rendered)

	def test_hybrid_parent_child_se_to_ro_binding_and_explicit_owner_routing(self) -> None:
		fake_frappe = FakeFrappeClient()
		fake_pc = FakePaperclipClient()
		with tempfile.TemporaryDirectory() as tmp:
			data_dir = Path(tmp)
			# Pre-existing SE parent Car Case owned by ag-car-2
			fake_pc.register_existing_issue("iss-parent-100", status="in_progress", assigneeAgentId="ag-car-2")
			bind_ticket(["SE:SE-100"], "iss-parent-100", assignee_agent_id="ag-car-2", data_dir=data_dir)
			record_agent_action("ACT-SELF", data_dir=data_dir)

			fake_frappe.signals = [
				{
					"signal_key": "manual:ACT-SELF",
					"signal_kind": "manual_action",
					"origin": "outbox",
					"delivery_mode": "task",
					"owner_role": "car-worker",
					"parent_key": "RO:RO-999",
					"alias_keys": ["RO:RO-999"],
					"title": "Self-created loop test",
					"priority": "Low",
					"action_item": "ACT-SELF",
					"fingerprint": "fp-self",
				},
				{
					"signal_key": "parts_deficit:RO-100",
					"signal_kind": "parts_deficit",
					"origin": "derived",
					"delivery_mode": "task",
					"owner_role": "parts-actor",
					"parent_key": "RO:RO-100",
					"alias_keys": ["RO:RO-100", "SE:SE-100"],
					"title": "Order Missing Parts — RO-100",
					"details": "Missing 1x upper control arm.",
					"priority": "Critical",
					"category": "Inventory / Parts",
					"reference_doctype": "Repair Order",
					"reference_name": "RO-100",
					"action_item": None,
					"board_event": None,
					"media_refs": [],
					"fingerprint": "fp-parts-100",
					"metadata": {},
				},
				{
					"signal_key": "square_payment_exception:SQ-55",
					"signal_kind": "square_payment_exception",
					"origin": "outbox",
					"delivery_mode": "task",
					"owner_role": "billing-actor",
					"parent_key": "RO:RO-200",
					"alias_keys": ["RO:RO-200"],
					"title": "Square Payment Mismatch — RO-200",
					"details": "Payment amount differs from RO balance.",
					"priority": "High",
					"reference_doctype": "Repair Order",
					"reference_name": "RO-200",
					"action_item": "ACT-SQ-55",
					"fingerprint": "fp-sq-55",
				},
				{
					"signal_key": "overdue_po:PO-001",
					"signal_kind": "overdue_po",
					"origin": "derived",
					"delivery_mode": "task",
					"owner_role": "parts-actor",
					"parent_key": "",
					"alias_keys": [],
					"title": "Overdue Purchase Order — PO-001",
					"priority": "Medium",
					"reference_doctype": "Purchase Order",
					"reference_name": "PO-001",
					"fingerprint": "fp-po-1",
				},
			]

			bridge = FrappePaperclipBridge(_make_cfg(data_dir), fake_frappe, fake_pc, routing_map=_DEFAULT_ROUTING)
			res = bridge.poll_signals(now=datetime(2026, 12, 1, 9, 0, 0))
			self.assertEqual(res["dispatched"], 3)

			# RO-100 seamlessly bound to existing SE-100 parent issue (no duplicate parent created!)
			resolved_id, resolved_assignee = resolve_ticket(["RO:RO-100"], data_dir=data_dir)
			self.assertEqual(resolved_id, "iss-parent-100")
			self.assertEqual(resolved_assignee, "ag-car-2")

			# Issues created:
			# 1. child parts_deficit:RO-100 under iss-parent-100 (assigned to ag-parts)
			# 2. parent Car Case RO:RO-200 (assigned to car-worker, NOT woken!)
			# 3. child square_payment_exception:SQ-55 under RO:RO-200 parent (assigned to ag-bill)
			# 4. top-level overdue_po:PO-001 (no parentId, assigned to ag-parts)
			self.assertEqual(len(fake_pc.issues), 4)
			parts_child = fake_pc.issues[0]
			self.assertEqual(parts_child["parentId"], "iss-parent-100")
			self.assertEqual(parts_child["assigneeAgentId"], "ag-parts")
			self.assertEqual(parts_child["priority"], "urgent")

			ro200_parent = fake_pc.issues[1]
			self.assertNotIn("parentId", ro200_parent)
			self.assertEqual(ro200_parent["status"], "in_progress")
			self.assertEqual(ro200_parent["metadata"]["ism_issue_kind"], "car_case")

			sq_child = fake_pc.issues[2]
			self.assertEqual(sq_child["parentId"], ro200_parent["id"])
			self.assertEqual(sq_child["assigneeAgentId"], "ag-bill")

			po_top = fake_pc.issues[3]
			self.assertNotIn("parentId", po_top)
			self.assertEqual(po_top["assigneeAgentId"], "ag-parts")

			# car-worker was NEVER woken merely for creating parent shell RO:RO-200!
			woken_agents = [w["agent_id"] for w in fake_pc.wakeups]
			self.assertEqual(woken_agents, ["ag-parts", "ag-bill", "ag-parts"])

			# Re-polling unchanged signals dispatches zero duplicates
			res2 = bridge.poll_signals(now=datetime(2026, 12, 1, 9, 1, 0))
			self.assertEqual(res2["dispatched"], 0)
			self.assertEqual(len(fake_pc.issues), 4)

	def test_quiet_parent_comment_logs_without_child_or_wakeup_and_resolves_outbox(self) -> None:
		fake_frappe = FakeFrappeClient()
		fake_pc = FakePaperclipClient()
		with tempfile.TemporaryDirectory() as tmp:
			data_dir = Path(tmp)
			fake_frappe.signals = [
				{
					"signal_key": "square_payment_received:SQ-90",
					"signal_kind": "square_payment_received",
					"origin": "outbox",
					"delivery_mode": "parent_comment",
					"owner_role": "",
					"parent_key": "RO:RO-250",
					"alias_keys": ["RO:RO-250"],
					"title": "Square Payment Received ($420.00)",
					"details": "Deposit paid via Square.",
					"priority": "Low",
					"action_item": "ACT-SQ-90",
					"fingerprint": "fp-sq-90",
				},
				{
					"signal_key": "portal_pin_or_phone_key:RO-250",
					"signal_kind": "portal_pin_or_phone_key",
					"origin": "outbox",
					"delivery_mode": "parent_comment",
					"owner_role": "",
					"parent_key": "RO:RO-250",
					"alias_keys": ["RO:RO-250"],
					"title": "Customer Submitted PIN-to-Drive",
					"details": "PIN vault updated.",
					"priority": "Low",
					"action_item": "ACT-PIN-250",
					"fingerprint": "fp-pin-250",
				},
			]

			bridge = FrappePaperclipBridge(_make_cfg(data_dir), fake_frappe, fake_pc, routing_map=_DEFAULT_ROUTING)
			res = bridge.poll_signals(now=datetime(2026, 12, 1, 9, 0, 0))
			self.assertEqual(res["dispatched"], 0)
			self.assertEqual(res["quiet_comments"], 2)

			# Only ONE parent Car Case shell created, ZERO child sub-issues, ZERO agent wakeups
			self.assertEqual(len(fake_pc.issues), 1)
			parent_id = fake_pc.issues[0]["id"]
			self.assertEqual(fake_pc.issues[0]["metadata"]["ism_issue_kind"], "car_case")
			self.assertEqual(fake_pc.wakeups, [])
			self.assertEqual(len(fake_pc.comments), 2)
			self.assertTrue(all(c["issue_id"] == parent_id and c["metadata"].get("quiet") for c in fake_pc.comments))

			# Both outbox items consumed in Frappe
			self.assertEqual(
				fake_frappe.resolved_actions,
				[
					("ACT-SQ-90", "Logged quietly on Paperclip Car Case"),
					("ACT-PIN-250", "Logged quietly on Paperclip Car Case"),
				],
			)

			# Re-polling same fingerprint does not duplicate comments
			res2 = bridge.poll_signals(now=datetime(2026, 12, 1, 9, 1, 0))
			self.assertEqual(res2["quiet_comments"], 0)
			self.assertEqual(len(fake_pc.comments), 2)

	def test_per_ro_car_worker_serialization_and_parallel_specialists(self) -> None:
		fake_frappe = FakeFrappeClient()
		fake_pc = FakePaperclipClient()
		with tempfile.TemporaryDirectory() as tmp:
			data_dir = Path(tmp)
			fake_frappe.signals = [
				{
					"signal_key": "quote_needed:RO-300",
					"signal_kind": "quote_needed",
					"origin": "derived",
					"delivery_mode": "task",
					"owner_role": "car-worker",
					"parent_key": "RO:RO-300",
					"alias_keys": ["RO:RO-300"],
					"title": "Build Draft Estimate — RO-300",
					"priority": "Medium",
					"reference_doctype": "Repair Order",
					"reference_name": "RO-300",
					"fingerprint": "fp-qn-300",
				},
				{
					"signal_key": "tech_capture:BE-300",
					"signal_kind": "tech_capture",
					"origin": "outbox",
					"delivery_mode": "task",
					"owner_role": "car-worker",
					"parent_key": "RO:RO-300",
					"alias_keys": ["RO:RO-300"],
					"title": "Tech Found Cracked Control Arm — RO-300",
					"priority": "Critical",
					"reference_doctype": "Repair Order",
					"reference_name": "RO-300",
					"action_item": "ACT-TC-300",
					"board_event": "BE-300",
					"fingerprint": "fp-tc-300",
				},
				{
					"signal_key": "parts_deficit:RO-300",
					"signal_kind": "parts_deficit",
					"origin": "derived",
					"delivery_mode": "task",
					"owner_role": "parts-actor",
					"parent_key": "RO:RO-300",
					"alias_keys": ["RO:RO-300"],
					"title": "Order Missing Parts — RO-300",
					"priority": "High",
					"reference_doctype": "Repair Order",
					"reference_name": "RO-300",
					"fingerprint": "fp-pd-300",
				},
			]

			bridge = FrappePaperclipBridge(_make_cfg(data_dir), fake_frappe, fake_pc, routing_map=_DEFAULT_ROUTING)
			res = bridge.poll_signals(now=datetime(2026, 12, 1, 9, 0, 0))
			self.assertEqual(res["dispatched"], 3)

			# 1 parent Car Case + 3 child sub-issues
			self.assertEqual(len(fake_pc.issues), 4)
			parent = fake_pc.issues[0]
			qn_child = fake_pc.issues[1]
			tc_child = fake_pc.issues[2]
			pd_child = fake_pc.issues[3]
			self.assertTrue(all(ch["parentId"] == parent["id"] for ch in (qn_child, tc_child, pd_child)))

			# Specialist parts-actor woke immediately; car-worker woke ONCE on highest-priority tech_capture!
			self.assertEqual(len(fake_pc.wakeups), 2)
			self.assertEqual(fake_pc.wakeups[0]["agent_id"], "ag-parts")
			self.assertEqual(fake_pc.wakeups[0]["issue_id"], pd_child["id"])

			car_wake = fake_pc.wakeups[1]
			self.assertEqual(car_wake["agent_id"], parent["assigneeAgentId"])
			self.assertEqual(car_wake["issue_id"], tc_child["id"])
			self.assertEqual(car_wake["context"]["sibling_open_issue_ids"], [qn_child["id"]])

			# When higher-priority tech_capture is already done in Paperclip and a new lower-priority
			# car-worker child arrives for RO-300, car-worker must wake on an open child, NOT the done sibling.
			fake_pc.issues_by_id[tc_child["id"]]["status"] = "done"
			fake_pc.issues_by_id[qn_child["id"]]["status"] = "done"
			fake_frappe.signals.append(
				{
					"signal_key": "parts_ready:RO-300",
					"signal_kind": "parts_ready",
					"origin": "derived",
					"delivery_mode": "task",
					"owner_role": "car-worker",
					"parent_key": "RO:RO-300",
					"alias_keys": ["RO:RO-300"],
					"title": "Parts Arrived — RO-300",
					"priority": "Low",
					"reference_doctype": "Repair Order",
					"reference_name": "RO-300",
					"fingerprint": "fp-pr-300",
				}
			)
			res2 = bridge.poll_signals(now=datetime(2026, 12, 1, 9, 5, 0))
			self.assertEqual(res2["dispatched"], 1)
			pr_child = fake_pc.issues[-1]
			self.assertEqual(len(fake_pc.wakeups), 3)
			self.assertEqual(fake_pc.wakeups[2]["issue_id"], pr_child["id"])
			self.assertEqual(fake_pc.wakeups[2]["context"]["sibling_open_issue_ids"], [])

	def test_tech_capture_media_download_and_7day_ttl_pruning(self) -> None:
		fake_frappe = FakeFrappeClient()
		fake_pc = FakePaperclipClient()
		fake_frappe.media_blobs[("BE-77", "img_1.jpg")] = b"\xff\xd8\xffPHOTO"
		with tempfile.TemporaryDirectory() as tmp:
			data_dir = Path(tmp)
			now_dt = datetime(2026, 12, 10, 12, 0, 0)
			now_ts = now_dt.timestamp()

			# Seed an 8-day-old stale file and a 1-day-old fresh file
			stale_file = data_dir / "media" / "RO-OLD" / "BE-OLD" / "old.jpg"
			stale_file.parent.mkdir(parents=True, exist_ok=True)
			stale_file.write_bytes(b"old")
			os.utime(stale_file, (now_ts - 8 * 86400, now_ts - 8 * 86400))

			fresh_file = data_dir / "media" / "RO-FRESH" / "BE-FRESH" / "fresh.jpg"
			fresh_file.parent.mkdir(parents=True, exist_ok=True)
			fresh_file.write_bytes(b"fresh")
			os.utime(fresh_file, (now_ts - 1 * 86400, now_ts - 1 * 86400))

			fake_frappe.signals = [
				{
					"signal_key": "tech_capture:BE-77",
					"signal_kind": "tech_capture",
					"origin": "outbox",
					"delivery_mode": "task",
					"owner_role": "car-worker",
					"parent_key": "RO:RO-0142",
					"alias_keys": ["RO:RO-0142"],
					"title": "Tech photo + voice note on RO-0142",
					"details": "Crack found on rear subframe",
					"priority": "High",
					"reference_doctype": "Repair Order",
					"reference_name": "RO-0142",
					"action_item": "ACT-77",
					"board_event": "BE-77",
					"media_refs": [
						{"file_ref": "img_1.jpg", "filename": "subframe.jpg", "content_type": "image/jpeg"}
					],
					"fingerprint": "fp-77",
				}
			]

			bridge = FrappePaperclipBridge(_make_cfg(data_dir), fake_frappe, fake_pc, routing_map=_DEFAULT_ROUTING)
			res = bridge.poll_signals(now=now_dt)
			self.assertEqual(res["dispatched"], 1)

			# Stale media pruned, fresh media kept, new media downloaded
			self.assertFalse(stale_file.exists())
			self.assertFalse(stale_file.parent.exists())
			self.assertTrue(fresh_file.exists())

			expected_local = data_dir / "media" / "RO-0142" / "BE-77" / "subframe.jpg"
			self.assertTrue(expected_local.is_file())
			self.assertEqual(expected_local.read_bytes(), b"\xff\xd8\xffPHOTO")

			child = fake_pc.issues[1]
			desc = child["description"]
			self.assertIn(str(expected_local), desc)
			self.assertIn("ism.api.board.get_media?event_name=BE-77&file_ref=img_1.jpg", desc)
			self.assertIn("read_file", desc)
			self.assertIn("board-post --repair-order RO-0142", desc)
			self.assertIn("resolve-action --action-item ACT-77", desc)

	def test_bidirectional_auto_close_on_cleared_signal_and_closed_parent(self) -> None:
		fake_frappe = FakeFrappeClient()
		fake_pc = FakePaperclipClient()
		with tempfile.TemporaryDirectory() as tmp:
			data_dir = Path(tmp)
			fake_frappe.signals = [
				{
					"signal_key": "parts_deficit:RO-400",
					"signal_kind": "parts_deficit",
					"origin": "derived",
					"delivery_mode": "task",
					"owner_role": "parts-actor",
					"parent_key": "RO:RO-400",
					"alias_keys": ["RO:RO-400"],
					"title": "Missing Pads — RO-400",
					"priority": "High",
					"reference_doctype": "Repair Order",
					"reference_name": "RO-400",
					"fingerprint": "fp-p-400",
				},
				{
					"signal_key": "quote_needed:RO-400",
					"signal_kind": "quote_needed",
					"origin": "derived",
					"delivery_mode": "task",
					"owner_role": "car-worker",
					"parent_key": "RO:RO-400",
					"alias_keys": ["RO:RO-400"],
					"title": "Build Quote — RO-400",
					"priority": "Medium",
					"reference_doctype": "Repair Order",
					"reference_name": "RO-400",
					"fingerprint": "fp-q-400",
				},
			]

			bridge = FrappePaperclipBridge(_make_cfg(data_dir), fake_frappe, fake_pc, routing_map=_DEFAULT_ROUTING)
			bridge.poll_signals(now=datetime(2026, 12, 1, 9, 0, 0))
			parent_id = fake_pc.issues[0]["id"]
			parts_child_id = fake_pc.issues[1]["id"]
			quote_child_id = fake_pc.issues[2]["id"]

			# Poll 2: parts_deficit cleared in Frappe -> auto-closed to done!
			fake_frappe.signals = [fake_frappe.signals[1]]
			res2 = bridge.poll_signals(now=datetime(2026, 12, 1, 9, 5, 0))
			self.assertEqual(res2["auto_closed"], 1)
			self.assertEqual(fake_pc.issues_by_id[parts_child_id]["status"], "done")
			self.assertEqual(fake_pc.issues_by_id[parent_id]["status"], "in_progress")
			self.assertTrue(
				any(
					c["issue_id"] == parts_child_id and "Auto-closed: ERP condition cleared in Frappe." in c["body"]
					for c in fake_pc.comments
				)
			)

			# Poll 3: RO-400 appears in closed_parent_keys -> closes remaining child + parent Car Case!
			fake_frappe.signals = [fake_frappe.signals[0]]  # even if child lingered, closed parent closes it
			fake_frappe.closed_parent_keys = ["RO:RO-400"]
			res3 = bridge.poll_signals(now=datetime(2026, 12, 1, 10, 0, 0))
			self.assertEqual(res3["auto_closed"], 1)
			self.assertEqual(res3["auto_closed_parents"], 1)
			self.assertEqual(fake_pc.issues_by_id[quote_child_id]["status"], "done")
			self.assertEqual(fake_pc.issues_by_id[parent_id]["status"], "done")

	def test_cancelled_suppression_dismisses_frappe_and_retriggers_on_new_fingerprint(self) -> None:
		fake_frappe = FakeFrappeClient()
		fake_pc = FakePaperclipClient()
		with tempfile.TemporaryDirectory() as tmp:
			data_dir = Path(tmp)
			sig = {
				"signal_key": "tech_capture:BE-99",
				"signal_kind": "tech_capture",
				"origin": "outbox",
				"delivery_mode": "task",
				"owner_role": "car-worker",
				"parent_key": "RO:RO-500",
				"alias_keys": ["RO:RO-500"],
				"title": "Tech note on RO-500",
				"priority": "High",
				"reference_doctype": "Repair Order",
				"reference_name": "RO-500",
				"action_item": "ACT-99",
				"board_event": "BE-99",
				"fingerprint": "fp-v1",
			}
			fake_frappe.signals = [dict(sig)]

			bridge = FrappePaperclipBridge(_make_cfg(data_dir), fake_frappe, fake_pc, routing_map=_DEFAULT_ROUTING)
			bridge.poll_signals(now=datetime(2026, 12, 1, 9, 0, 0))
			child_v1_id = fake_pc.issues[1]["id"]
			self.assertEqual(len(fake_pc.wakeups), 1)

			# Human cancels child issue in Paperclip
			fake_pc.issues_by_id[child_v1_id]["status"] = "cancelled"

			# Poll 2 with SAME fingerprint -> suppresses + calls dismiss_shop_action_item, NO re-dispatch!
			res2 = bridge.poll_signals(now=datetime(2026, 12, 1, 9, 1, 0))
			self.assertEqual(res2["cancelled_suppressed"], 1)
			self.assertEqual(res2["dispatched"], 0)
			self.assertEqual(fake_frappe.dismissed_actions, [("ACT-99", "Cancelled in Paperclip")])
			state = load_poller_state(data_dir=data_dir)
			self.assertEqual(state["suppressed_signals"].get("tech_capture:BE-99"), "fp-v1")

			# Poll 3 with SAME fingerprint -> still suppressed with ZERO get_issue/create_issue calls!
			get_calls_before = len(fake_pc.get_issue_calls)
			res3 = bridge.poll_signals(now=datetime(2026, 12, 1, 9, 2, 0))
			self.assertEqual(res3["dispatched"], 0)
			self.assertEqual(len(fake_pc.get_issue_calls), get_calls_before)
			self.assertEqual(len(fake_pc.issues), 2)

			# Poll 4 with CHANGED fingerprint -> clears suppression and dispatches a FRESH child sub-issue!
			sig["fingerprint"] = "fp-v2"
			sig["details"] = "New tech update arrived"
			fake_frappe.signals = [dict(sig)]
			res4 = bridge.poll_signals(now=datetime(2026, 12, 1, 9, 3, 0))
			self.assertEqual(res4["dispatched"], 1)
			self.assertEqual(len(fake_pc.issues), 3)
			child_v2 = fake_pc.issues[2]
			self.assertNotEqual(child_v2["id"], child_v1_id)
			self.assertEqual(child_v2["parentId"], fake_pc.issues[0]["id"])
			self.assertEqual(len(fake_pc.wakeups), 2)

			# Verify graceful fallback when dismiss_shop_action_item returns 404
			fake_frappe.dismiss_404 = True
			fake_pc.issues_by_id[child_v2["id"]]["status"] = "cancelled"
			res5 = bridge.poll_signals(now=datetime(2026, 12, 1, 9, 4, 0))
			self.assertEqual(res5["cancelled_suppressed"], 1)
			self.assertEqual(fake_frappe.resolved_actions, [("ACT-99", "Cancelled in Paperclip")])

	def test_http_ingress_health_hooks_frappe_intake_and_hmac_verification(self) -> None:
		fake_frappe = FakeFrappeClient()
		fake_pc = FakePaperclipClient()
		secret = "test-bridge-secret"

		with tempfile.TemporaryDirectory() as tmp:
			bridge = FrappePaperclipBridge(
				_make_cfg(Path(tmp), webhook_secret=secret),
				fake_frappe,
				fake_pc,
				routing_map=_DEFAULT_ROUTING,
			)
			server = start_ingress_http_server(bridge)
			port = server.server_address[1]
			try:
				with urllib.request.urlopen(f"http://127.0.0.1:{port}/health") as resp:
					health = json.loads(resp.read().decode("utf-8"))
				self.assertTrue(health["ok"])

				# Trigger /hooks/frappe with valid HMAC
				fake_frappe.signals = [
					{
						"signal_key": "self_serve_booking:SE-77",
						"signal_kind": "self_serve_booking",
						"origin": "outbox",
						"delivery_mode": "task",
						"owner_role": "intake-router",
						"parent_key": "SE:SE-77",
						"alias_keys": ["SE:SE-77"],
						"title": "New Self-Serve Booking SE-77",
						"priority": "High",
						"fingerprint": "fp-se-77",
					}
				]
				hook_body = json.dumps({"reason": "signal_updated"}).encode("utf-8")
				hook_sig = hmac.new(secret.encode("utf-8"), hook_body, hashlib.sha256).hexdigest()
				hook_req = urllib.request.Request(
					f"http://127.0.0.1:{port}/hooks/frappe",
					data=hook_body,
					headers={"Content-Type": "application/json", "X-ISM-Signature": f"sha256={hook_sig}"},
					method="POST",
				)
				with urllib.request.urlopen(hook_req) as resp:
					hook_out = json.loads(resp.read().decode("utf-8"))
				self.assertTrue(hook_out["ok"])
				self.assertEqual(hook_out["poll_result"]["dispatched"], 1)

				# Trigger /intake with valid HMAC
				raw = json.dumps({
					"source": "front_desk",
					"text": "Walk-in 2023 White Model Y plate EV-991 clunking front left",
					"target_key": "INTAKE:EV-991",
				}).encode("utf-8")
				sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
				req = urllib.request.Request(
					f"http://127.0.0.1:{port}/intake",
					data=raw,
					headers={"Content-Type": "application/json", "X-ISM-Signature": f"sha256={sig}"},
					method="POST",
				)
				with urllib.request.urlopen(req) as resp:
					out = json.loads(resp.read().decode("utf-8"))
				self.assertTrue(out["success"])
				self.assertEqual(fake_pc.issues[-1]["assigneeAgentId"], "ag-intake")
				self.assertEqual(fake_pc.wakeups[-1]["agent_id"], "ag-intake")
			finally:
				server.shutdown()
				server.server_close()

	def test_poll_signals_raises_on_error_payload_and_preserves_open_issues(self) -> None:
		fake_frappe = FakeFrappeClient()
		fake_pc = FakePaperclipClient()
		with tempfile.TemporaryDirectory() as tmp:
			data_dir = Path(tmp)
			fake_frappe.signals = [
				{
					"signal_key": "parts_deficit:RO-600",
					"signal_kind": "parts_deficit",
					"origin": "derived",
					"delivery_mode": "task",
					"owner_role": "parts-actor",
					"parent_key": "RO:RO-600",
					"alias_keys": ["RO:RO-600"],
					"title": "Missing Rotor — RO-600",
					"priority": "High",
					"fingerprint": "fp-p-600",
				}
			]
			bridge = FrappePaperclipBridge(_make_cfg(data_dir), fake_frappe, fake_pc, routing_map=_DEFAULT_ROUTING)
			res1 = bridge.poll_signals(now=datetime(2026, 12, 1, 9, 0, 0))
			self.assertEqual(res1["dispatched"], 1)
			child_id = fake_pc.issues[1]["id"]
			self.assertEqual(fake_pc.issues_by_id[child_id]["status"], "todo")

			# Soft HTTP 200 error payloads and malformed 'signals' must raise IsmApiError without closing live issues
			for bad_resp in (
				{"success": False, "error": "Database temporarily unavailable"},
				{"message": {"success": False, "error": "PermissionError"}},
				{"success": True, "data": {"signals": None}},
				{"success": True, "data": {}},
			):
				fake_frappe.signals_response_override = bad_resp
				with self.assertRaises(IsmApiError):
					bridge.poll_signals(now=datetime(2026, 12, 1, 9, 1, 0))
				self.assertEqual(fake_pc.issues_by_id[child_id]["status"], "todo")
				state = load_poller_state(data_dir=data_dir)
				self.assertIn("parts_deficit:RO-600", state["active_signals"])

	def test_poll_signals_uses_limit_500_and_skips_auto_close_when_truncated(self) -> None:
		fake_frappe = FakeFrappeClient()
		fake_pc = FakePaperclipClient()
		with tempfile.TemporaryDirectory() as tmp:
			data_dir = Path(tmp)
			sig_a = {
				"signal_key": "parts_deficit:RO-701",
				"signal_kind": "parts_deficit",
				"origin": "derived",
				"delivery_mode": "task",
				"owner_role": "parts-actor",
				"parent_key": "RO:RO-701",
				"alias_keys": ["RO:RO-701"],
				"title": "Missing Pads — RO-701",
				"priority": "High",
				"fingerprint": "fp-701",
			}
			sig_b = {
				"signal_key": "quote_needed:RO-702",
				"signal_kind": "quote_needed",
				"origin": "derived",
				"delivery_mode": "task",
				"owner_role": "car-worker",
				"parent_key": "RO:RO-702",
				"alias_keys": ["RO:RO-702"],
				"title": "Build Quote — RO-702",
				"priority": "Medium",
				"fingerprint": "fp-702",
			}
			sig_sup = {
				"signal_key": "quote_needed:RO-703",
				"signal_kind": "quote_needed",
				"origin": "derived",
				"delivery_mode": "task",
				"owner_role": "car-worker",
				"parent_key": "RO:RO-703",
				"alias_keys": ["RO:RO-703"],
				"title": "Build Quote — RO-703",
				"priority": "Low",
				"fingerprint": "fp-703",
			}
			fake_frappe.signals = [dict(sig_a), dict(sig_b), dict(sig_sup)]
			bridge = FrappePaperclipBridge(_make_cfg(data_dir), fake_frappe, fake_pc, routing_map=_DEFAULT_ROUTING)
			bridge.poll_signals(now=datetime(2026, 12, 1, 9, 0, 0))
			self.assertEqual(fake_frappe.signal_poll_limits[-1], 500)

			state1 = load_poller_state(data_dir=data_dir)
			sig_b_issue_id = state1["active_signals"]["quote_needed:RO-702"]["issue_id"]
			sig_sup_issue_id = state1["active_signals"]["quote_needed:RO-703"]["issue_id"]

			# Cancel sig_sup so it enters suppressed_signals
			fake_pc.issues_by_id[sig_sup_issue_id]["status"] = "cancelled"
			bridge.poll_signals(now=datetime(2026, 12, 1, 9, 1, 0))

			# Truncated poll omits sig_b and sig_sup -> MUST NOT auto-close sig_b or prune sig_sup
			fake_frappe.signals = [dict(sig_a)]
			fake_frappe.signals_truncated = True
			res_trunc = bridge.poll_signals(now=datetime(2026, 12, 1, 9, 2, 0))
			self.assertEqual(res_trunc["auto_closed"], 0)
			self.assertEqual(fake_pc.issues_by_id[sig_b_issue_id]["status"], "todo")
			state2 = load_poller_state(data_dir=data_dir)
			self.assertIn("quote_needed:RO-702", state2["active_signals"])
			self.assertIn("quote_needed:RO-703", state2["suppressed_signals"])

			# Implicit truncation when len(signals) >= 500 also skips auto-close and pruning
			fake_frappe.signals_truncated = False
			fake_frappe.signals = [
				{
					"signal_key": f"bulk:RO-{i}",
					"signal_kind": "quote_needed",
					"origin": "derived",
					"delivery_mode": "parent_comment",
					"owner_role": "",
					"parent_key": "",
					"alias_keys": [],
					"title": f"Bulk {i}",
					"priority": "Low",
					"fingerprint": f"fp-bulk-{i}",
				}
				for i in range(500)
			]
			res_full = bridge.poll_signals(now=datetime(2026, 12, 1, 9, 3, 0))
			self.assertEqual(res_full["auto_closed"], 0)
			self.assertEqual(fake_pc.issues_by_id[sig_b_issue_id]["status"], "todo")
			state3 = load_poller_state(data_dir=data_dir)
			self.assertIn("quote_needed:RO-702", state3["active_signals"])
			self.assertIn("quote_needed:RO-703", state3["suppressed_signals"])

	def test_car_worker_inherits_parent_assignee_and_serializes_in_progress_and_wake_retries(self) -> None:
		fake_frappe = FakeFrappeClient()
		fake_pc = FakePaperclipClient()
		with tempfile.TemporaryDirectory() as tmp:
			data_dir = Path(tmp)
			sig_a = {
				"signal_key": "quote_needed:RO-801",
				"signal_kind": "quote_needed",
				"origin": "derived",
				"delivery_mode": "task",
				"owner_role": "car-worker",
				"parent_key": "RO:RO-801",
				"alias_keys": ["RO:RO-801"],
				"title": "Build Quote — RO-801",
				"priority": "Medium",
				"fingerprint": "fp-801-q",
			}
			sig_b = {
				"signal_key": "tech_capture:BE-801",
				"signal_kind": "tech_capture",
				"origin": "outbox",
				"delivery_mode": "task",
				"owner_role": "car-worker",
				"parent_key": "RO:RO-801",
				"alias_keys": ["RO:RO-801"],
				"title": "Tech Note — RO-801",
				"priority": "High",
				"fingerprint": "fp-801-t",
			}
			fake_frappe.signals = [dict(sig_a), dict(sig_b)]

			# Fail the first wake_agent call to verify wake_pending retries on the next poll
			real_wake = fake_pc.wake_agent
			wake_failures = [True]

			def flaky_wake(*args: Any, **kwargs: Any) -> dict[str, Any]:
				if wake_failures[0]:
					wake_failures[0] = False
					raise PaperclipApiError("Temporary 503", status_code=503)
				return real_wake(*args, **kwargs)

			fake_pc.wake_agent = flaky_wake  # type: ignore[method-assign]
			bridge = FrappePaperclipBridge(_make_cfg(data_dir), fake_frappe, fake_pc, routing_map=_DEFAULT_ROUTING)

			# Poll 1: parent + both children inherit the SAME parent_assignee; wake fails -> wake_pending persisted
			res1 = bridge.poll_signals(now=datetime(2026, 12, 1, 9, 0, 0))
			self.assertEqual(res1["dispatched"], 2)
			parent = fake_pc.issues[0]
			child_a = fake_pc.issues[1]
			child_b = fake_pc.issues[2]
			self.assertEqual(child_a["assigneeAgentId"], parent["assigneeAgentId"])
			self.assertEqual(child_b["assigneeAgentId"], parent["assigneeAgentId"])
			self.assertEqual(len(fake_pc.wakeups), 0)
			state1 = load_poller_state(data_dir=data_dir)
			self.assertTrue(state1.get("wake_pending", {}).get("RO:RO-801"))

			# Poll 2: wake_pending retries and succeeds on highest-priority child_b, then clears wake_pending
			bridge.poll_signals(now=datetime(2026, 12, 1, 9, 1, 0))
			self.assertEqual(len(fake_pc.wakeups), 1)
			self.assertEqual(fake_pc.wakeups[0]["issue_id"], child_b["id"])
			self.assertEqual(fake_pc.wakeups[0]["agent_id"], parent["assigneeAgentId"])
			state2 = load_poller_state(data_dir=data_dir)
			self.assertFalse(state2.get("wake_pending", {}).get("RO:RO-801"))

			# Mark child_b in_progress and add a 3rd sibling -> must NOT wake while child_b is in_progress
			fake_pc.issues_by_id[child_b["id"]]["status"] = "in_progress"
			sig_c = {
				"signal_key": "parts_ready:RO-801",
				"signal_kind": "parts_ready",
				"origin": "derived",
				"delivery_mode": "task",
				"owner_role": "car-worker",
				"parent_key": "RO:RO-801",
				"alias_keys": ["RO:RO-801"],
				"title": "Parts Ready — RO-801",
				"priority": "Low",
				"fingerprint": "fp-801-p",
			}
			fake_frappe.signals.append(dict(sig_c))
			bridge.poll_signals(now=datetime(2026, 12, 1, 9, 2, 0))
			self.assertEqual(len(fake_pc.wakeups), 1)
			child_c = fake_pc.issues[3]
			self.assertEqual(child_c["assigneeAgentId"], parent["assigneeAgentId"])

			# Finish child_b (status -> done) -> Phase 1 touches RO:RO-801 and Phase 3 wakes remaining child_a!
			fake_pc.issues_by_id[child_b["id"]]["status"] = "done"
			bridge.poll_signals(now=datetime(2026, 12, 1, 9, 3, 0))
			self.assertEqual(len(fake_pc.wakeups), 2)
			self.assertEqual(fake_pc.wakeups[1]["issue_id"], child_a["id"])
			self.assertEqual(fake_pc.wakeups[1]["context"]["sibling_open_issue_ids"], [child_c["id"]])

			# Clear child_a in Frappe -> Phase 1 auto-closes child_a and wakes remaining child_c!
			fake_frappe.signals = [dict(sig_b), dict(sig_c)]
			bridge.poll_signals(now=datetime(2026, 12, 1, 9, 4, 0))
			self.assertEqual(len(fake_pc.wakeups), 3)
			self.assertEqual(fake_pc.wakeups[2]["issue_id"], child_c["id"])

	def test_ensure_parent_car_case_clears_closed_parents_and_recreates_404_deleted_parent(self) -> None:
		fake_frappe = FakeFrappeClient()
		fake_pc = FakePaperclipClient()
		with tempfile.TemporaryDirectory() as tmp:
			data_dir = Path(tmp)
			sig = {
				"signal_key": "quote_needed:RO-901",
				"signal_kind": "quote_needed",
				"origin": "derived",
				"delivery_mode": "task",
				"owner_role": "car-worker",
				"parent_key": "RO:RO-901",
				"alias_keys": ["RO:RO-901"],
				"title": "Build Quote — RO-901",
				"priority": "Medium",
				"fingerprint": "fp-901-v1",
			}
			fake_frappe.signals = [dict(sig)]
			bridge = FrappePaperclipBridge(_make_cfg(data_dir), fake_frappe, fake_pc, routing_map=_DEFAULT_ROUTING)
			bridge.poll_signals(now=datetime(2026, 12, 1, 9, 0, 0))
			old_parent_id = fake_pc.issues[0]["id"]

			# Close parent in Phase 4 -> recorded in closed_parents
			fake_frappe.signals = []
			fake_frappe.closed_parent_keys = ["RO:RO-901"]
			bridge.poll_signals(now=datetime(2026, 12, 1, 9, 5, 0))
			state_closed = load_poller_state(data_dir=data_dir)
			self.assertEqual(state_closed["closed_parents"].get("RO:RO-901"), old_parent_id)

			# Delete the cached parent in Paperclip (simulating 404) and re-open a new signal for RO:RO-901
			fake_pc.issues_by_id.pop(old_parent_id, None)
			fake_frappe.closed_parent_keys = []
			sig["fingerprint"] = "fp-901-v2"
			fake_frappe.signals = [dict(sig)]
			res_reopen = bridge.poll_signals(now=datetime(2026, 12, 1, 9, 10, 0))
			self.assertEqual(res_reopen["dispatched"], 1)

			new_parent_id, _ = resolve_ticket(["RO:RO-901"], data_dir=data_dir)
			self.assertIsNotNone(new_parent_id)
			self.assertNotEqual(new_parent_id, old_parent_id)
			# closed_parents must have popped RO:RO-901 (not overwritten by stale copy)
			state_reopened = load_poller_state(data_dir=data_dir)
			self.assertNotIn("RO:RO-901", state_reopened["closed_parents"])


if __name__ == "__main__":
	unittest.main()
