"""Unit tests for Paperclip provisioning, deterministic routing, alias merging, and localhost HTTP ingress."""

from __future__ import annotations

import hashlib
import hmac
import json
import tempfile
import unittest
import urllib.request
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from paperclip.bridge.frappe_to_paperclip import (
	BridgeConfig,
	FrappePaperclipBridge,
	classify_action_role,
	start_ingress_http_server,
)
from paperclip.bridge.paperclip_client import PaperclipConfig
from paperclip.scripts.provision_paperclip import provision_paperclip
from tools.event_poller import (
	bind_ticket,
	record_agent_action,
	resolve_ticket,
	save_poller_state,
)


class FakeFrappeClient:
	def __init__(self) -> None:
		self.action_items: list[dict[str, Any]] = []
		self.docs: dict[tuple[str, str], dict[str, Any]] = {}
		self.rebalance_by_date: dict[str, dict[str, Any]] = {}

	def list_shop_action_items(self, status: str = "Open", limit: int = 100) -> dict[str, Any]:
		return {"data": list(self.action_items)}

	def get_document(self, doctype: str, name: str) -> dict[str, Any]:
		return {"data": self.docs.get((doctype, name), {})}

	def get_rebalance_inputs(self, target_date: str, fairness_window_days: int = 14) -> dict[str, Any]:
		return self.rebalance_by_date.get(
			target_date,
			{
				"date": target_date,
				"entries": [],
				"technicians": [],
				"history": [],
			},
		)


class FakePaperclipClient:
	def __init__(self) -> None:
		self.config = PaperclipConfig(url="http://localhost:3100")
		self.companies: list[dict[str, Any]] = []
		self.agents: list[dict[str, Any]] = []
		self.issues: list[dict[str, Any]] = []
		self.comments: list[dict[str, Any]] = []
		self.wakeups: list[dict[str, Any]] = []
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

	def create_issue(self, company_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		obj = {"id": self._next_id("iss"), "company_id": company_id, **dict(payload)}
		self.issues.append(obj)
		return obj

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


class TestPaperclipBridgeAndProvisioner(unittest.TestCase):
	def test_provision_paperclip_dry_run_and_idempotent_apply(self) -> None:
		dry = provision_paperclip(apply=False)
		self.assertEqual(dry["mode"], "dry_run")
		# 1 intake-router + 1 high-concurrency car-worker + 4 singletons = 6 agents
		self.assertEqual(dry["agent_count"], 6)
		slugs = {a["slug"] for a in dry["agents"]}
		self.assertTrue({"intake-router", "car-worker", "capacity-actor", "parts-actor", "billing-actor", "comms-actor"}.issubset(slugs))

		fake_pc = FakePaperclipClient()
		with tempfile.TemporaryDirectory() as tmp:
			res1 = provision_paperclip(apply=True, client=fake_pc, runtime_dir=Path(tmp))
			self.assertEqual(res1["mode"], "applied")
			self.assertEqual(len(fake_pc.agents), 6)
			self.assertTrue(all(a["action"] == "created" for a in res1["agents"]))
			self.assertTrue(all(a["reportsTo"] is None for a in fake_pc.agents))
			routing_path = Path(tmp) / "routing_map.json"
			self.assertTrue(routing_path.is_file())
			routing_data = json.loads(routing_path.read_text(encoding="utf-8"))
			self.assertIn("default_responsible_user_id", routing_data)

			# Re-running updates existing agents idempotently without duplicating
			res2 = provision_paperclip(apply=True, client=fake_pc, runtime_dir=Path(tmp))
			self.assertEqual(len(fake_pc.agents), 6)
			self.assertTrue(all(a["action"] == "updated" for a in res2["agents"]))

	def test_deterministic_role_classification(self) -> None:
		self.assertEqual(classify_action_role({"reference_doctype": "Repair Order", "reference_name": "RO-1"}), "car-worker")
		self.assertEqual(classify_action_role({"reference_doctype": "Schedule Entry", "reference_name": "SE-1"}), "car-worker")
		self.assertEqual(classify_action_role({"thread_key": "SHOP:AP_RECEIVING", "title": "Vendor bill"}), "billing-actor")
		self.assertEqual(classify_action_role({"category": "Parts Shortage", "title": "Low stock"}), "parts-actor")
		self.assertEqual(classify_action_role({"thread_key": "SHOP:DISPATCH", "title": "Tech leave"}), "capacity-actor")
		self.assertEqual(classify_action_role({"thread_key": "SHOP:INTAKE", "title": "Walk-in"}), "intake-router")

	def test_action_polling_alias_merge_and_loop_suppression(self) -> None:
		fake_frappe = FakeFrappeClient()
		fake_pc = FakePaperclipClient()
		routing_map = {
			"company_id": "co-1",
			"roles": {
				"car-worker": ["ag-car-1", "ag-car-2"],
				"billing-actor": ["ag-bill"],
				"capacity-actor": ["ag-cap"],
				"intake-router": ["ag-intake"],
			},
		}
		with tempfile.TemporaryDirectory() as tmp:
			data_dir = Path(tmp)
			save_poller_state({"initialized": True, "action_fingerprints": {}}, data_dir=data_dir)
			bind_ticket(["SE:SE-100"], "iss-existing-100", assignee_agent_id="ag-car-2", data_dir=data_dir)
			record_agent_action("ACT-SELF", data_dir=data_dir)

			fake_frappe.docs[("Repair Order", "RO-100")] = {
				"name": "RO-100",
				"origin_schedule_entry": "SE-100",
			}
			fake_frappe.action_items = [
				{
					"name": "ACT-SELF",
					"title": "Self created",
					"reference_doctype": "Repair Order",
					"reference_name": "RO-999",
				},
				{
					"name": "ACT-100",
					"title": "Portal approval received",
					"priority": "High",
					"reference_doctype": "Repair Order",
					"reference_name": "RO-100",
				},
				{
					"name": "ACT-AP-1",
					"title": "Vendor invoice uploaded",
					"priority": "Medium",
					"thread_key": "SHOP:AP_RECEIVING",
				},
			]

			cfg = BridgeConfig(
				env_file=None,
				frappe_url="http://localhost:8000",
				paperclip_url="http://localhost:3100",
				paperclip_company_id="co-1",
				paperclip_api_token="",
				bridge_host="127.0.0.1",
				bridge_port=0,
				webhook_secret="",
				poll_interval_sec=5.0,
				rebalance_poll_interval_sec=60.0,
				rebalance_lookahead_days=0,
				morning_rebalance_hour=7,
				dry_run=False,
				data_dir=data_dir,
			)
			bridge = FrappePaperclipBridge(cfg, fake_frappe, fake_pc, routing_map=routing_map)
			res = bridge.poll_action_items(now=datetime(2026, 12, 1, 9, 0, 0))
			self.assertEqual(res["dispatched"], 2)

			# RO-100 merged into existing SE-100 Paperclip issue via comment (zero duplicate car ticket!)
			self.assertEqual(len(fake_pc.comments), 1)
			self.assertEqual(fake_pc.comments[0]["issue_id"], "iss-existing-100")
			resolved_id, resolved_assignee = resolve_ticket(["RO:RO-100"], data_dir=data_dir)
			self.assertEqual(resolved_id, "iss-existing-100")
			self.assertEqual(resolved_assignee, "ag-car-2")

			# AP item created a new issue assigned directly to billing-actor
			self.assertEqual(len(fake_pc.issues), 1)
			self.assertEqual(fake_pc.issues[0]["assigneeAgentId"], "ag-bill")

			# Second poll with unchanged fingerprints dispatches zero duplicates
			res2 = bridge.poll_action_items(now=datetime(2026, 12, 1, 9, 1, 0))
			self.assertEqual(res2["dispatched"], 0)

	def test_http_ingress_health_intake_and_hmac_verification(self) -> None:
		fake_frappe = FakeFrappeClient()
		fake_pc = FakePaperclipClient()
		routing_map = {"company_id": "co-1", "roles": {"intake-router": ["ag-intake"]}}
		secret = "test-bridge-secret"

		with tempfile.TemporaryDirectory() as tmp:
			cfg = BridgeConfig(
				env_file=None,
				frappe_url="http://localhost:8000",
				paperclip_url="http://localhost:3100",
				paperclip_company_id="co-1",
				paperclip_api_token="",
				bridge_host="127.0.0.1",
				bridge_port=0,
				webhook_secret=secret,
				poll_interval_sec=5.0,
				rebalance_poll_interval_sec=60.0,
				rebalance_lookahead_days=0,
				morning_rebalance_hour=7,
				dry_run=False,
				data_dir=Path(tmp),
			)
			bridge = FrappePaperclipBridge(cfg, fake_frappe, fake_pc, routing_map=routing_map)
			server = start_ingress_http_server(bridge)
			port = server.server_address[1]
			try:
				with urllib.request.urlopen(f"http://127.0.0.1:{port}/health") as resp:
					health = json.loads(resp.read().decode("utf-8"))
				self.assertTrue(health["ok"])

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
				self.assertEqual(len(fake_pc.issues), 1)
				self.assertEqual(fake_pc.issues[0]["assigneeAgentId"], "ag-intake")
				self.assertEqual(fake_pc.wakeups[0]["agent_id"], "ag-intake")
			finally:
				server.shutdown()
				server.server_close()


if __name__ == "__main__":
	unittest.main()
