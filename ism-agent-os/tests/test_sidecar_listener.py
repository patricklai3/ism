"""Unit tests for sidecar_state, ism-frappe-listener, CLI linking, and install_sidecar."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from tools import cli, cli_commands, sidecar_state

from scripts import install_sidecar

LISTENER_PATH = Path(__file__).resolve().parents[1] / "sidecars" / "ism-frappe-listener" / "listener.py"


def _load_listener_module():
	spec = importlib.util.spec_from_file_location("ism_frappe_listener", LISTENER_PATH)
	mod = importlib.util.module_from_spec(spec)
	assert spec and spec.loader
	sys.modules[spec.name] = mod
	spec.loader.exec_module(mod)
	return mod


listener_mod = _load_listener_module()


class _FakeDispatcher:
	def __init__(self, *, results: list[tuple[bool, str | None]] | None = None) -> None:
		self.calls: list[dict[str, object]] = []
		self._results = list(results or [])
		self._counter = 0

	def dispatch(
		self,
		prompt: str,
		*,
		conversation_id: str | None = None,
		alias_keys=(),
		dry_run: bool = False,
	) -> tuple[bool, str | None]:
		self.calls.append(
			{
				"prompt": prompt,
				"conversation_id": conversation_id,
				"alias_keys": list(alias_keys),
				"dry_run": dry_run,
			}
		)
		if self._results:
			ok, conv = self._results.pop(0)
		else:
			self._counter += 1
			ok = True
			conv = conversation_id or f"conv-auto-{self._counter}"
		if ok and conv and alias_keys:
			sidecar_state.bind_session(alias_keys, conv)
		return (ok, conv)


class _FakeClient:
	def __init__(
		self,
		*,
		items: list[dict[str, object]] | None = None,
		docs: dict[tuple[str, str], dict[str, object]] | None = None,
		rebalance_inputs: dict[str, dict[str, object]] | None = None,
	) -> None:
		self.items = list(items or [])
		self.docs = dict(docs or {})
		self.rebalance_inputs = dict(rebalance_inputs or {})

	def list_shop_action_items(self, **_kwargs):
		return {"success": True, "data": {"count": len(self.items), "items": list(self.items)}}

	def get_document(self, doctype: str, name: str):
		return {"data": dict(self.docs.get((doctype, name), {}))}

	def get_rebalance_inputs(self, target_date: str, **_kwargs):
		return dict(self.rebalance_inputs.get(target_date, {}))


def _make_clean_rebalance_dataset(iso_date: str) -> dict[str, object]:
	return {
		"date": iso_date,
		"shop_hours": {"start": "08:00:00", "end": "17:00:00"},
		"skills": [],
		"technicians": [
			{"employee": "EMP-1", "is_active": 1, "shift_start": "08:00:00", "shift_end": "17:00:00"},
			{"employee": "EMP-2", "is_active": 1, "shift_start": "08:00:00", "shift_end": "17:00:00"},
		],
		"leaves": [],
		"window_entries": [
			{
				"name": "SE-1",
				"scheduled_date": iso_date,
				"scheduled_time": "09:00:00",
				"estimated_duration": 60,
				"frt_hours": 1.0,
				"assigned_technician": "EMP-1",
				"status": "Scheduled",
				"assignment_locked": 0,
			},
			{
				"name": "SE-2",
				"scheduled_date": iso_date,
				"scheduled_time": "09:00:00",
				"estimated_duration": 60,
				"frt_hours": 1.0,
				"assigned_technician": "EMP-2",
				"status": "Scheduled",
				"assignment_locked": 0,
			},
		],
		"ro_context": {},
		"leave_conflicts": [],
	}


class TestSidecarState(unittest.TestCase):
	def test_session_binding_alias_merge_and_unbind(self) -> None:
		with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ISM_SIDECAR_DATA_DIR": tmp}):
				sidecar_state.bind_session(["SE:SE-001"], "conv-1")
				self.assertEqual(sidecar_state.resolve_session(["SE:SE-001"]), "conv-1")

				# Link SE-001 + RO-001 to conv-2; existing alias SE-001 unifies cleanly.
				sidecar_state.bind_session(["SE:SE-001", "RO:RO-001"], "conv-2")
				self.assertEqual(sidecar_state.resolve_session(["SE:SE-001"]), "conv-2")
				self.assertEqual(sidecar_state.resolve_session(["RO:RO-001"]), "conv-2")

				removed = sidecar_state.unbind_conversation("conv-2")
				self.assertEqual(removed, 2)
				self.assertIsNone(sidecar_state.resolve_session(["SE:SE-001", "RO:RO-001"]))

	def test_agent_created_action_ttl_and_cap(self) -> None:
		with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ISM_SIDECAR_DATA_DIR": tmp}):
				t0 = 1_700_000_000.0
				sidecar_state.record_agent_action("ACT-OLD", now=t0)
				self.assertTrue(sidecar_state.is_agent_created_action("ACT-OLD", now=t0 + 60))
				self.assertFalse(
					sidecar_state.is_agent_created_action(
						"ACT-OLD",
						now=t0 + sidecar_state.AGENT_ACTION_TTL_SECONDS + 5,
					)
				)

	def test_nonce_issue_verify_and_expiry(self) -> None:
		with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ISM_SIDECAR_DATA_DIR": tmp}):
				t0 = 1_700_000_000.0
				nonce = sidecar_state.issue_event_nonce("action_items", "RO:RO-1", ttl_seconds=30, now=t0)
				self.assertTrue(sidecar_state.verify_event_nonce(nonce, now=t0 + 10))
				self.assertFalse(sidecar_state.verify_event_nonce(nonce, now=t0 + 31))
				self.assertFalse(sidecar_state.verify_event_nonce("00000000-0000-4000-8000-000000000000", now=t0))


class TestListenerActionItems(unittest.TestCase):
	def _cfg(self, tmp: str) -> object:
		return listener_mod.ListenerConfig(
			env_file=None,
			poll_interval_sec=5.0,
			rebalance_poll_interval_sec=60.0,
			rebalance_lookahead_days=2,
			morning_rebalance_hour=7,
			dry_run=False,
			data_dir=Path(tmp),
		)

	def test_first_run_seeds_and_subsequent_poll_catches_new_and_merged_items(self) -> None:
		with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ISM_SIDECAR_DATA_DIR": tmp}):
				existing = {
					"name": "ACT-001",
					"title": "Existing Card",
					"priority": "Medium",
					"category": "General",
					"source": "Manual",
					"details": "Initial details",
				}
				client = _FakeClient(items=[existing])
				disp = _FakeDispatcher()
				listener = listener_mod.IsmFrappeListener(self._cfg(tmp), client, disp)

				# 1. First poll seeds only (0 wakes).
				r1 = listener.poll_action_items(now=datetime(2026, 11, 27, 9, 0, 0))
				self.assertEqual(r1, {"seeded": 1, "dispatched": 0})
				self.assertEqual(len(disp.calls), 0)

				# 2. Repeat unchanged -> still 0 wakes.
				r2 = listener.poll_action_items(now=datetime(2026, 11, 27, 9, 0, 10))
				self.assertEqual(r2["dispatched"], 0)

				# 3. In-place dedup_key merge updates details -> re-notifies.
				existing_updated = dict(existing, details="Updated technician discrepancy")
				new_self_serve = {
					"name": "ACT-002",
					"title": "Self-serve booking created",
					"priority": "Medium",
					"category": "General",
					"source": "Agent",
					"reference_doctype": "Schedule Entry",
					"reference_name": "SE-2026-00010",
					"details": "Customer booked via portal",
				}
				client.items = [existing_updated, new_self_serve]
				r3 = listener.poll_action_items(now=datetime(2026, 11, 27, 9, 0, 20))
				self.assertEqual(r3["dispatched"], 2)
				self.assertEqual(len(disp.calls), 2)
				self.assertIn("[ISM-SIDECAR-EVENT id=", str(disp.calls[1]["prompt"]))
				self.assertEqual(disp.calls[1]["alias_keys"], ["SE:SE-2026-00010"])

	def test_filters_snoozed_rule_snooze_and_agent_created_actions(self) -> None:
		with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ISM_SIDECAR_DATA_DIR": tmp}):
				sidecar_state.save_listener_state({"initialized": True, "action_fingerprints": {}})
				sidecar_state.record_agent_action("ACT-SELF")
				client = _FakeClient(
					items=[
						{
							"name": "ACT-RULE",
							"title": "Snooze",
							"source": "Rule Snooze",
							"priority": "Low",
							"category": "General",
						},
						{
							"name": "ACT-SNOOZED",
							"title": "Snoozed until later",
							"source": "Manual",
							"snoozed_until": "2026-11-27 12:00:00",
							"priority": "Low",
							"category": "General",
						},
						{
							"name": "ACT-SELF",
							"title": "Created by Agent CLI",
							"source": "Agent",
							"priority": "High",
							"category": "Shop Floor Discrepancy",
						},
						{
							"name": "ACT-PORTAL",
							"title": "Portal quote approved",
							"source": "Agent",
							"priority": "High",
							"category": "Quote / Supplement",
							"reference_doctype": "Repair Order",
							"reference_name": "RO-2026-00050",
						},
					]
				)
				disp = _FakeDispatcher()
				listener = listener_mod.IsmFrappeListener(self._cfg(tmp), client, disp)
				res = listener.poll_action_items(now=datetime(2026, 11, 27, 10, 0, 0))
				self.assertEqual(res["dispatched"], 1)
				self.assertEqual(len(disp.calls), 1)
				self.assertIn("ACT-PORTAL", str(disp.calls[0]["prompt"]))

	def test_se_to_ro_continuity_and_burst_batching(self) -> None:
		with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ISM_SIDECAR_DATA_DIR": tmp}):
				sidecar_state.save_listener_state({"initialized": True, "action_fingerprints": {}})
				sidecar_state.bind_session(["SE:SE-100"], "conv-diag-100")

				client = _FakeClient(
					items=[
						{
							"name": "ACT-10",
							"title": "Customer approved supplement #1",
							"source": "Agent",
							"priority": "High",
							"category": "Quote / Supplement",
							"reference_doctype": "Repair Order",
							"reference_name": "RO-100",
						},
						{
							"name": "ACT-11",
							"title": "Parts arrived for RO-100",
							"source": "Agent",
							"priority": "Medium",
							"category": "Inventory / Parts",
							"reference_doctype": "Repair Order",
							"reference_name": "RO-100",
						},
					],
					docs={
						("Repair Order", "RO-100"): {
							"name": "RO-100",
							"origin_schedule_entry": "SE-100",
							"schedule_entries": [{"schedule_entry": "SE-101"}],
						}
					},
				)
				disp = _FakeDispatcher()
				listener = listener_mod.IsmFrappeListener(self._cfg(tmp), client, disp)
				res = listener.poll_action_items(now=datetime(2026, 11, 27, 10, 0, 0))

				# Both cards bundled into ONE send-message to conv-diag-100!
				self.assertEqual(res["dispatched"], 1)
				self.assertEqual(len(disp.calls), 1)
				self.assertEqual(disp.calls[0]["conversation_id"], "conv-diag-100")
				prompt = str(disp.calls[0]["prompt"])
				self.assertIn("ACT-10", prompt)
				self.assertIn("ACT-11", prompt)
				self.assertEqual(sidecar_state.resolve_session(["RO:RO-100"]), "conv-diag-100")
				self.assertEqual(sidecar_state.resolve_session(["SE:SE-101"]), "conv-diag-100")

	def test_crash_safety_and_send_message_fallback_unbinds_stale_session(self) -> None:
		with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ISM_SIDECAR_DATA_DIR": tmp}):
				sidecar_state.save_listener_state({"initialized": True, "action_fingerprints": {}})
				sidecar_state.bind_session(["RO:RO-999"], "conv-deleted")

				client = _FakeClient(
					items=[
						{
							"name": "ACT-999",
							"title": "Needs attention",
							"source": "Manual",
							"priority": "High",
							"category": "General",
							"reference_doctype": "Repair Order",
							"reference_name": "RO-999",
						}
					]
				)
				# First test crash safety: failing dispatcher must NOT record fingerprint
				fail_disp = _FakeDispatcher(results=[(False, None)])
				listener = listener_mod.IsmFrappeListener(self._cfg(tmp), client, fail_disp)
				r_fail = listener.poll_action_items(now=datetime(2026, 11, 27, 10, 0, 0))
				self.assertEqual(r_fail["dispatched"], 0)
				self.assertNotIn("ACT-999", sidecar_state.load_listener_state()["action_fingerprints"])

				# Now test real AgentApiDispatcher send-message failure -> unbind + new-conversation
				real_disp = listener_mod.AgentApiDispatcher(data_dir=Path(tmp))
				with patch.object(
					listener_mod.subprocess,
					"run",
					side_effect=[
						argparse.Namespace(returncode=1, stdout="", stderr="not found"),
						argparse.Namespace(
							returncode=0,
							stdout='{"conversationId": "11111111-2222-4333-8444-555555555555"}',
							stderr="",
						),
					],
				):
					ok, new_conv = real_disp.dispatch(
						"[ISM-SIDECAR-EVENT id=11111111-2222-4333-8444-555555555555] test",
						conversation_id="conv-deleted",
						alias_keys=["RO:RO-999"],
					)
				self.assertTrue(ok)
				self.assertEqual(new_conv, "11111111-2222-4333-8444-555555555555")
				self.assertEqual(
					sidecar_state.resolve_session(["RO:RO-999"]),
					"11111111-2222-4333-8444-555555555555",
				)


class TestListenerRebalanceLoop(unittest.TestCase):
	def _cfg(self, tmp: str) -> object:
		return listener_mod.ListenerConfig(
			env_file=None,
			poll_interval_sec=5.0,
			rebalance_poll_interval_sec=60.0,
			rebalance_lookahead_days=1,
			morning_rebalance_hour=7,
			dry_run=False,
			data_dir=Path(tmp),
		)

	def test_zero_wakes_when_clean_and_wakes_on_leave_conflict_and_skew(self) -> None:
		with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ISM_SIDECAR_DATA_DIR": tmp}):
			d0 = "2026-11-27"
			d1 = "2026-11-28"
			# Pre-existing leave conflict on d1 must seed with 0 wakes on first run
			d1_initial_conflict = _make_clean_rebalance_dataset(d1)
			d1_initial_conflict["leaves"] = [
				{"employee": "EMP-1", "from_date": d1, "to_date": d1, "status": "Approved"}
			]
			client = _FakeClient(
				rebalance_inputs={
					d0: _make_clean_rebalance_dataset(d0),
					d1: d1_initial_conflict,
				}
			)
			disp = _FakeDispatcher()
			listener = listener_mod.IsmFrappeListener(self._cfg(tmp), client, disp)

			# First run seeds pre-existing rebalance conflict -> 0 wakes!
			r_seed = listener.poll_rebalance_signals(now=datetime(2026, 11, 27, 8, 0, 0))
			self.assertEqual(r_seed["dispatched"], 0)
			self.assertGreaterEqual(r_seed["seeded"], 1)
			self.assertTrue(sidecar_state.load_listener_state()["rebalance_initialized"])
			self.assertEqual(len(disp.calls), 0)

			# Subsequent poll with identical state -> still 0 wakes
			r_same = listener.poll_rebalance_signals(now=datetime(2026, 11, 27, 8, 2, 0))
			self.assertEqual(r_same["dispatched"], 0)

			# Conflict clears -> 0 wakes and fingerprint cleared
			client.rebalance_inputs[d1] = _make_clean_rebalance_dataset(d1)
			r_clean = listener.poll_rebalance_signals(now=datetime(2026, 11, 27, 8, 3, 0))
			self.assertEqual(r_clean["dispatched"], 0)

			# New leave conflict on d1 -> wakes once and routes to REBALANCE:2026-11-28
			client.rebalance_inputs[d1] = d1_initial_conflict
			r_leave = listener.poll_rebalance_signals(now=datetime(2026, 11, 27, 8, 5, 0))
			self.assertEqual(r_leave["dispatched"], 1)
			self.assertEqual(disp.calls[0]["alias_keys"], [f"REBALANCE:{d1}"])
			self.assertIn("kind=rebalance date=2026-11-28", str(disp.calls[0]["prompt"]))

			# Repeat poll with identical state -> deduplicated (0 wakes)
			r_dup = listener.poll_rebalance_signals(now=datetime(2026, 11, 27, 8, 6, 0))
			self.assertEqual(r_dup["dispatched"], 0)

			# Heavy skew >= 25% on d0 -> wakes and routes to REBALANCE:2026-11-27
			d0_skew = _make_clean_rebalance_dataset(d0)
			d0_skew["window_entries"] = [
				{
					"name": "SE-A",
					"scheduled_date": d0,
					"scheduled_time": "08:00:00",
					"estimated_duration": 180,
					"frt_hours": 3.0,
					"assigned_technician": "EMP-1",
					"status": "Scheduled",
					"assignment_locked": 0,
				},
				{
					"name": "SE-B",
					"scheduled_date": d0,
					"scheduled_time": "11:00:00",
					"estimated_duration": 180,
					"frt_hours": 3.0,
					"assigned_technician": "EMP-1",
					"status": "Scheduled",
					"assignment_locked": 0,
				},
			]
			client.rebalance_inputs[d0] = d0_skew
			r_skew = listener.poll_rebalance_signals(now=datetime(2026, 11, 27, 8, 7, 0))
			self.assertEqual(r_skew["dispatched"], 1)
			self.assertEqual(disp.calls[-1]["alias_keys"], [f"REBALANCE:{d0}"])

	def test_seed_only_suppresses_dispatch_even_when_already_initialized(self) -> None:
		with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ISM_SIDECAR_DATA_DIR": tmp}):
			sidecar_state.save_listener_state({"initialized": True, "rebalance_initialized": True})
			d0 = "2026-11-27"
			d1 = "2026-11-28"
			d1_conflict = _make_clean_rebalance_dataset(d1)
			d1_conflict["leaves"] = [{"employee": "EMP-1", "from_date": d1, "to_date": d1, "status": "Approved"}]
			client = _FakeClient(
				items=[
					{
						"name": "ACT-NEW",
						"title": "Pre-existing open item",
						"priority": "High",
						"category": "General",
						"source": "Manual",
					}
				],
				rebalance_inputs={
					d0: _make_clean_rebalance_dataset(d0),
					d1: d1_conflict,
				},
			)
			disp = _FakeDispatcher()
			listener = listener_mod.IsmFrappeListener(self._cfg(tmp), client, disp)

			r_a = listener.poll_action_items(now=datetime(2026, 11, 27, 9, 0, 0), seed_only=True)
			r_r = listener.poll_rebalance_signals(now=datetime(2026, 11, 27, 9, 0, 0), seed_only=True)
			self.assertEqual(r_a, {"seeded": 1, "dispatched": 0})
			self.assertEqual(r_r["dispatched"], 0)
			self.assertEqual(len(disp.calls), 0)
			# Next normal poll sees ACT-NEW already seeded -> 0 wakes
			r_a2 = listener.poll_action_items(now=datetime(2026, 11, 27, 9, 1, 0))
			self.assertEqual(r_a2["dispatched"], 0)


class TestCliHooksAndInstaller(unittest.TestCase):
	def test_cli_sidecar_side_effects_and_batch(self) -> None:
		with (
			tempfile.TemporaryDirectory() as tmp,
			patch.dict(
				os.environ,
				{
					"ISM_SIDECAR_DATA_DIR": tmp,
					"ANTIGRAVITY_CONVERSATION_ID": "conv-user-42",
				},
			),
		):
				cli_commands._record_sidecar_side_effects(
					"create-action",
					argparse.Namespace(command="create-action"),
					{"success": True, "data": {"name": "ACT-2026-00999"}},
				)
				self.assertTrue(sidecar_state.is_agent_created_action("ACT-2026-00999"))

				cli_commands._record_sidecar_side_effects(
					"book",
					argparse.Namespace(command="book", repair_order="RO-2026-00042"),
					{"success": True, "data": {"name": "SE-2026-00042"}},
				)
				self.assertEqual(sidecar_state.resolve_session(["SE:SE-2026-00042"]), "conv-user-42")
				self.assertEqual(sidecar_state.resolve_session(["RO:RO-2026-00042"]), "conv-user-42")

				# Batch execution invokes sidecar side effects per succeeded step
				parser = cli._build_parser()
				fake_client = unittest.mock.MagicMock()
				fake_client.get_action_cards_context.return_value = {
					"success": True,
					"data": {
						"items": [{"name": "ACT-1", "reference_doctype": "Repair Order", "reference_name": "RO-777"}],
						"repair_orders": {"RO-777": {"name": "RO-777", "origin_schedule_entry": "SE-777"}},
					},
				}
				fake_client.create_shop_action_item.return_value = {
					"success": True,
					"data": {"name": "ACT-2026-01000"},
				}
				batch_args = argparse.Namespace(
					cmds=[
						"action-cards --action-item ACT-1",
						'create-action --title "Locked alert" --source Agent',
					],
					file=None,
					input=None,
					stop_on_error=True,
				)
				batch_res = cli_commands._cmd_batch(batch_args, fake_client, False, parser)
				self.assertTrue(batch_res["success"])
				self.assertEqual(sidecar_state.resolve_session(["RO:RO-777", "SE:SE-777"]), "conv-user-42")
				self.assertTrue(sidecar_state.is_agent_created_action("ACT-2026-01000"))

	def test_install_sidecar_preserves_existing_config_and_supports_disable(self) -> None:
		with tempfile.TemporaryDirectory() as tmp:
			cfg_dir = Path(tmp)
			existing_cfg = {
				"plugins": {"agy-fast": {"enabled": True}},
				"sidecars": {"other/sidecar": {"enabled": True, "projectId": "keep-me"}},
				"userSettings": {"themeMode": "THEME_MODE_DARK"},
			}
			(cfg_dir / "config.json").write_text(json.dumps(existing_cfg), encoding="utf-8")

			manifest_path, config_path = install_sidecar.install_sidecar(
				config_dir=cfg_dir,
				project_id="proj-uuid-123",
				enable=True,
			)
			self.assertTrue(manifest_path.is_file())
			manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
			self.assertEqual(manifest["command"], "python")
			self.assertTrue(manifest["args"][0].endswith("listener.py"))
			self.assertIn("ISM_AGENT_OS_ROOT", manifest["env"])

			updated = json.loads(config_path.read_text(encoding="utf-8"))
			self.assertEqual(updated["plugins"], existing_cfg["plugins"])
			self.assertEqual(updated["userSettings"], existing_cfg["userSettings"])
			self.assertEqual(updated["sidecars"]["other/sidecar"], existing_cfg["sidecars"]["other/sidecar"])
			self.assertEqual(
				updated["sidecars"]["ism-frappe-listener"],
				{"projectId": "proj-uuid-123", "enabled": True, "schemaVersion": 1},
			)

			install_sidecar.disable_sidecar(config_dir=cfg_dir)
			disabled = json.loads(config_path.read_text(encoding="utf-8"))
			self.assertFalse(disabled["sidecars"]["ism-frappe-listener"]["enabled"])
			status = install_sidecar.get_sidecar_status(config_dir=cfg_dir)
			self.assertTrue(status["manifest_exists"])
			self.assertFalse(status["config_entry"]["enabled"])

	def test_get_only_agent_endpoints_use_http_get_with_query_params(self) -> None:
		from tools.client import IsmAgentClient
		from tools.config import IsmConfig

		cfg = IsmConfig(url="http://localhost:8000", api_key="k", api_secret="s")
		with IsmAgentClient(cfg) as client, patch.object(
			client._tx, "request_json", return_value={"message": {"success": True}}
		) as req_mock:
			client.get_rebalance_inputs(target_date="2026-11-27", fairness_window_days=7)
			client.get_time_calibration_inputs(lookback_days=90, include_summary=True)

		self.assertEqual(req_mock.call_count, 2)
		url1, verb1 = req_mock.call_args_list[0].args[:2]
		self.assertEqual(verb1, "GET")
		self.assertIn("/api/method/ism.api.agent.get_rebalance_inputs?", url1)
		self.assertIn("target_date=2026-11-27", url1)
		self.assertIn("fairness_window_days=7", url1)

		url2, verb2 = req_mock.call_args_list[1].args[:2]
		self.assertEqual(verb2, "GET")
		self.assertIn("/api/method/ism.api.agent.get_time_calibration_inputs?", url2)
		self.assertIn("lookback_days=90", url2)
		self.assertIn("include_summary=1", url2)


if __name__ == "__main__":
	unittest.main()
