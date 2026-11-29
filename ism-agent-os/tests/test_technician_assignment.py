"""Unit and CLI tests for the ISM Agent OS off-server technician assignment optimizer."""

from __future__ import annotations

import importlib.util
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from tools import cli
from tools.cli_validation import READ_ONLY_COMMANDS, WRITE_COMMAND_META
from tools.technician_assignment import (
	TechnicianAssignmentConfig,
	_detect_leave_conflicts,
	compute_fairness_ledger,
	compute_skill_scarcity_weights,
	load_technician_assignment_config,
	run_rebalance_analysis,
	select_technician_for_slot,
)

HOOK_PATH = Path(__file__).resolve().parents[2] / ".agents" / "scripts" / "enforce_ism_write_gate.py"


def _load_hook_module():
	spec = importlib.util.spec_from_file_location("enforce_ism_write_gate_assign", HOOK_PATH)
	mod = importlib.util.module_from_spec(spec)
	assert spec and spec.loader
	spec.loader.exec_module(mod)
	return mod


def _default_shop_hours(holidays: list[str] | None = None) -> dict:
	return {
		"operating_hours_start": "08:00:00",
		"operating_hours_end": "17:00:00",
		"break_start": "12:00:00",
		"break_end": "12:30:00",
		"default_diagnostic_duration": 60,
		"holiday_dates": holidays or [],
	}


def _make_tech(
	emp: str,
	*,
	tier: int = 1,
	weight: float = 1.0,
	soft_cap: float | None = None,
	skills: dict[str, tuple[int, str]] | None = None,
	weekly_schedule: dict | None = None,
	is_active: int = 1,
) -> dict:
	skills_dict = {
		s: {"skill": s, "max_difficulty": d, "skill_role": r}
		for s, (d, r) in (skills or {}).items()
	}
	return {
		"employee": emp,
		"employee_name": emp,
		"is_active": is_active,
		"assignment_tier": tier,
		"target_load_weight": weight,
		"daily_soft_cap_pct": soft_cap,
		"skills": skills_dict,
		"weekly_schedule": weekly_schedule or {},
	}


class TestTechnicianAssignmentOptimizer(unittest.TestCase):
	"""Verify pure-Python fairness ledger, 4-stage multi-objective scorer, and day rebalancing."""

	def test_default_config_loads_and_validates(self) -> None:
		cfg = load_technician_assignment_config()
		self.assertEqual(cfg.assignment_policy_mode, "Tiered Waterfall")
		self.assertEqual(cfg.fairness_window_days, 7)
		self.assertAlmostEqual(cfg.tier_spillover_threshold_pct, 85.0)
		self.assertAlmostEqual(cfg.fairness_weight, 0.55)
		self.assertAlmostEqual(cfg.skill_conservation_weight, 0.25)
		self.assertAlmostEqual(cfg.skill_preference_weight, 0.12)
		self.assertAlmostEqual(cfg.schedule_packing_weight, 0.08)

		with self.assertRaises(ValueError):
			TechnicianAssignmentConfig(assignment_policy_mode="Invalid").validate()
		with self.assertRaises(ValueError):
			TechnicianAssignmentConfig(fairness_window_days=0).validate()
		with self.assertRaises(ValueError):
			TechnicianAssignmentConfig(fairness_weight=-0.1).validate()

	def test_fairness_ledger_comeback_leave_and_holiday_normalization(self) -> None:
		# 2026-12-07 (Mon) -> 2026-12-11 (Fri), 5-day window; 2026-12-09 is holiday -> 4 open days (34h)
		dataset = {
			"date": "2026-12-11",
			"shop_hours": _default_shop_hours(holidays=["2026-12-09"]),
			"technicians": [
				_make_tech("TECH-A", tier=1, weight=1.0),
				_make_tech("TECH-B", tier=1, weight=1.5),
			],
			"leaves": [
				# TECH-A takes 1 full day + 1 half-day (Morning = 4h off, Afternoon = 4.5h remaining)
				{
					"name": "LV-1",
					"employee": "TECH-A",
					"from_date": "2026-12-07",
					"to_date": "2026-12-07",
					"half_day": 0,
				},
				{
					"name": "LV-2",
					"employee": "TECH-A",
					"from_date": "2026-12-08",
					"to_date": "2026-12-08",
					"half_day": 1,
					"half_day_date": "2026-12-08",
					"ism_half_day_period": "Morning",
				},
			],
			"window_entries": [
				# Regular 4.0h FRT on TECH-A
				{
					"name": "SE-1",
					"assigned_technician": "TECH-A",
					"scheduled_date": "2026-12-10",
					"scheduled_time": "08:00:00",
					"estimated_duration": 240,
					"completion_date": "2026-12-10",
					"status": "Completed",
					"is_comeback": 0,
					"frt_hours": 4.0,
				},
				# Comeback on TECH-A -> excluded from FRT!
				{
					"name": "SE-CB",
					"assigned_technician": "TECH-A",
					"scheduled_date": "2026-12-11",
					"scheduled_time": "08:00:00",
					"estimated_duration": 120,
					"completion_date": "2026-12-11",
					"status": "Scheduled",
					"is_comeback": 1,
					"frt_hours": 2.0,
				},
				# Cancelled on TECH-B -> excluded
				{
					"name": "SE-CANC",
					"assigned_technician": "TECH-B",
					"scheduled_date": "2026-12-11",
					"scheduled_time": "08:00:00",
					"estimated_duration": 120,
					"completion_date": "2026-12-11",
					"status": "Cancelled",
					"is_comeback": 0,
					"frt_hours": 2.0,
				},
				# Regular 6.0h FRT on TECH-B
				{
					"name": "SE-2",
					"assigned_technician": "TECH-B",
					"scheduled_date": "2026-12-11",
					"scheduled_time": "09:00:00",
					"estimated_duration": 180,
					"completion_date": "2026-12-11",
					"status": "Scheduled",
					"is_comeback": 0,
					"frt_hours": 6.0,
				},
			],
		}
		cfg = TechnicianAssignmentConfig(fairness_window_days=5)
		ledger = compute_fairness_ledger(dataset, cfg)

		# TECH-A: 4 open days (34h) - 8.5h (Dec 7) - 4.0h (Dec 8 AM) = 21.5h available
		self.assertAlmostEqual(ledger["TECH-A"]["available_shift_hours"], 21.5, places=2)
		self.assertAlmostEqual(ledger["TECH-A"]["assigned_frt_hours"], 4.0, places=2)
		self.assertAlmostEqual(ledger["TECH-A"]["normalized_load"], 4.0 / 21.5, places=4)
		# Comeback still counts toward target-day utilization (120m / 510m)
		self.assertEqual(ledger["TECH-A"]["target_day_scheduled_minutes"], 120)

		# TECH-B: 4 open days = 34.0h available; weight=1.5 -> weighted_load = 6 / (34 * 1.5)
		self.assertAlmostEqual(ledger["TECH-B"]["available_shift_hours"], 34.0, places=2)
		self.assertAlmostEqual(ledger["TECH-B"]["assigned_frt_hours"], 6.0, places=2)
		self.assertAlmostEqual(ledger["TECH-B"]["weighted_load"], 6.0 / (34.0 * 1.5), places=4)

	def test_four_stage_scoring_policies_sticky_conservation_and_waiter_p80(self) -> None:
		shop_hours = _default_shop_hours()
		cfg = TechnicianAssignmentConfig()

		# 1. Sticky Continuity (Comeback, Parts Hold, Diagnostic->Repair) + Unqualified Bypass
		techs = [
			_make_tech("TECH-1", skills={"Brakes": (2, "Standard"), "HV": (3, "Preferred")}),
			_make_tech("TECH-2", skills={"Brakes": (2, "Standard")}),
		]
		ro_ctx = {
			"RO-DIAG": {
				"status": "Authorized - In Progress",
				"manual_parts_hold": 0,
				"services": [],
				"prior_entries": [
					{
						"name": "SE-DIAG",
						"entry_type": "Diagnostic",
						"status": "Completed",
						"assigned_technician": "TECH-2",
					}
				],
			}
		}
		ledger = {
			"TECH-1": {"normalized_load": 0.0, "weighted_load": 0.0, "target_day_util_pct": 0.0},
			"TECH-2": {"normalized_load": 0.8, "weighted_load": 0.8, "target_day_util_pct": 50.0},
		}
		# Qualified sticky tech TECH-2 wins despite higher load
		dec_sticky = select_technician_for_slot(
			{
				"name": "SE-REP",
				"repair_order": "RO-DIAG",
				"scheduled_date": "2026-12-10",
				"scheduled_time": "09:00:00",
				"estimated_duration": 60,
				"required_skills": [["Brakes", 2]],
			},
			technicians=techs,
			leaves_by_emp={},
			blocking_entries=[],
			ledger=ledger,
			skill_weights={"Brakes": 1.0, "HV": 2.0},
			ro_context=ro_ctx,
			shop_hours=shop_hours,
			config=cfg,
		)
		self.assertEqual(dec_sticky["assigned_technician"], "TECH-2")
		self.assertEqual(dec_sticky["assignment_mode"], "Sticky Continuity")

		# Unqualified sticky tech TECH-2 bypassed for HV L3
		dec_bypass = select_technician_for_slot(
			{
				"name": "SE-HV",
				"repair_order": "RO-DIAG",
				"scheduled_date": "2026-12-10",
				"scheduled_time": "09:00:00",
				"estimated_duration": 60,
				"required_skills": [["HV", 3]],
			},
			technicians=techs,
			leaves_by_emp={},
			blocking_entries=[],
			ledger=ledger,
			skill_weights={"Brakes": 1.0, "HV": 2.0},
			ro_context=ro_ctx,
			shop_hours=shop_hours,
			config=cfg,
		)
		self.assertEqual(dec_bypass["assigned_technician"], "TECH-1")

		# 2. Tiered Waterfall Spillover vs Equal Balance vs Weighted Share
		tier_techs = [
			_make_tech("T1-WORKHORSE", tier=1, weight=1.0, soft_cap=80.0, skills={"Brakes": (2, "Standard")}),
			_make_tech("T2-BUFFER", tier=2, weight=2.0, skills={"Brakes": (2, "Standard")}),
		]
		tier_ledger = {
			"T1-WORKHORSE": {"normalized_load": 0.5, "weighted_load": 0.5, "target_day_util_pct": 85.0},
			"T2-BUFFER": {"normalized_load": 0.6, "weighted_load": 0.3, "target_day_util_pct": 20.0},
		}
		base_entry = {
			"name": "SE-TIER",
			"scheduled_date": "2026-12-10",
			"scheduled_time": "13:00:00",
			"estimated_duration": 60,
			"required_skills": [["Brakes", 2]],
		}
		# Tiered Waterfall: T1 exceeds its 80% soft cap -> spills over to T2
		dec_wf = select_technician_for_slot(
			base_entry,
			technicians=tier_techs,
			leaves_by_emp={},
			blocking_entries=[],
			ledger=tier_ledger,
			skill_weights={"Brakes": 1.0},
			ro_context={},
			shop_hours=shop_hours,
			config=cfg,
			policy_mode="Tiered Waterfall",
		)
		self.assertEqual(dec_wf["assigned_technician"], "T2-BUFFER")
		self.assertTrue(dec_wf["reason_details"]["spillover_used"])

		# Equal Balance: ignores tiers, lowest normalized_load (T1 at 0.5 < T2 at 0.6) wins
		dec_eq = select_technician_for_slot(
			base_entry,
			technicians=tier_techs,
			leaves_by_emp={},
			blocking_entries=[],
			ledger=tier_ledger,
			skill_weights={"Brakes": 1.0},
			ro_context={},
			shop_hours=shop_hours,
			config=cfg,
			policy_mode="Equal Balance",
		)
		self.assertEqual(dec_eq["assigned_technician"], "T1-WORKHORSE")

		# Weighted Share: lowest weighted_load (T2 at 0.3 < T1 at 0.5) wins
		dec_ws = select_technician_for_slot(
			base_entry,
			technicians=tier_techs,
			leaves_by_emp={},
			blocking_entries=[],
			ledger=tier_ledger,
			skill_weights={"Brakes": 1.0},
			ro_context={},
			shop_hours=shop_hours,
			config=cfg,
			policy_mode="Weighted Share",
		)
		self.assertEqual(dec_ws["assigned_technician"], "T2-BUFFER")

		# 3. Skill Conservation: generalist chosen over scarce L3 HV specialist when load equal
		scarcity_techs = [
			_make_tech("SPEC", skills={"Tires": (2, "Standard"), "HV": (3, "Preferred")}),
			_make_tech("GEN", skills={"Tires": (2, "Standard")}),
		]
		scarcity_weights = compute_skill_scarcity_weights(
			[{"name": "Tires", "scarcity_weight": 1.0}, {"name": "HV", "scarcity_weight": 3.0}],
			scarcity_techs,
		)
		equal_ledger = {
			"SPEC": {"normalized_load": 0.2, "weighted_load": 0.2, "target_day_util_pct": 20.0},
			"GEN": {"normalized_load": 0.2, "weighted_load": 0.2, "target_day_util_pct": 20.0},
		}
		dec_cons = select_technician_for_slot(
			{
				"name": "SE-TIRE",
				"scheduled_date": "2026-12-10",
				"scheduled_time": "10:00:00",
				"estimated_duration": 60,
				"required_skills": [["Tires", 1]],
			},
			technicians=scarcity_techs,
			leaves_by_emp={},
			blocking_entries=[],
			ledger=equal_ledger,
			skill_weights=scarcity_weights,
			ro_context={},
			shop_hours=shop_hours,
			config=cfg,
		)
		self.assertEqual(dec_cons["assigned_technician"], "GEN")

		# 4. Waiter P80 Spillover Avoidance
		waiter_techs = [
			_make_tech("TECH-BUSY-PREV", skills={"Tires": (2, "Standard")}),
			_make_tech("TECH-CLEAN", skills={"Tires": (2, "Standard")}),
		]
		waiter_ledger = {
			"TECH-BUSY-PREV": {"normalized_load": 0.2, "weighted_load": 0.2, "target_day_util_pct": 20.0},
			"TECH-CLEAN": {"normalized_load": 0.2, "weighted_load": 0.2, "target_day_util_pct": 20.0},
		}
		# TECH-BUSY-PREV has a 120m job 08:00-10:00 whose P80 end (~10:28) spills over a 10:00 Waiter!
		dec_waiter = select_technician_for_slot(
			{
				"name": "SE-WAITER",
				"scheduled_date": "2026-12-10",
				"scheduled_time": "10:00:00",
				"estimated_duration": 60,
				"waiter_preference": "Waiter",
				"required_skills": [["Tires", 1]],
			},
			technicians=waiter_techs,
			leaves_by_emp={},
			blocking_entries=[
				{
					"name": "SE-PREV",
					"assigned_technician": "TECH-BUSY-PREV",
					"scheduled_date": "2026-12-10",
					"scheduled_time": "08:00:00",
					"estimated_duration": 120,
					"completion_date": "2026-12-10",
					"completion_time": "10:00:00",
					"status": "Scheduled",
				}
			],
			ledger=waiter_ledger,
			skill_weights={"Tires": 1.0},
			ro_context={},
			shop_hours=shop_hours,
			config=cfg,
		)
		self.assertEqual(dec_waiter["assigned_technician"], "TECH-CLEAN")

	def test_run_rebalance_analysis_respects_locks_resolves_leaves_and_alerts(self) -> None:
		dataset = {
			"date": "2026-12-10",
			"shop_hours": _default_shop_hours(),
			"skills": [
				{"name": "Brakes", "scarcity_weight": 1.0},
				{"name": "HV", "scarcity_weight": 3.0},
			],
			"technicians": [
				_make_tech("TECH-A", tier=1, skills={"Brakes": (2, "Standard"), "HV": (3, "Preferred")}),
				_make_tech("TECH-B", tier=1, skills={"Brakes": (2, "Standard")}),
			],
			"leaves": [
				{
					"name": "LV-A",
					"employee": "TECH-A",
					"from_date": "2026-12-10",
					"to_date": "2026-12-10",
					"half_day": 0,
				}
			],
			"window_entries": [
				# Unlocked Brakes entry on TECH-A (on leave) -> must move to TECH-B
				{
					"name": "SE-UNLOCKED-LEAVE",
					"repair_order": "RO-1",
					"scheduled_date": "2026-12-10",
					"scheduled_time": "08:00:00",
					"estimated_duration": 60,
					"completion_date": "2026-12-10",
					"status": "Scheduled",
					"assigned_technician": "TECH-A",
					"assignment_locked": 0,
					"required_skills": [["Brakes", 2]],
					"frt_hours": 1.0,
				},
				# Locked Brakes entry on TECH-A (on leave) -> must NOT move, emits locked_conflict alert
				{
					"name": "SE-LOCKED-LEAVE",
					"repair_order": "RO-2",
					"scheduled_date": "2026-12-10",
					"scheduled_time": "10:00:00",
					"estimated_duration": 60,
					"completion_date": "2026-12-10",
					"status": "Scheduled",
					"assigned_technician": "TECH-A",
					"assignment_locked": 1,
					"required_skills": [["Brakes", 2]],
					"frt_hours": 1.0,
				},
				# Unlocked HV L3 entry on TECH-A (on leave) -> TECH-B unqualified -> unresolvable alert
				{
					"name": "SE-UNRESOLVABLE",
					"repair_order": "RO-3",
					"scheduled_date": "2026-12-10",
					"scheduled_time": "13:00:00",
					"estimated_duration": 60,
					"completion_date": "2026-12-10",
					"status": "Scheduled",
					"assigned_technician": "TECH-A",
					"assignment_locked": 0,
					"required_skills": [["HV", 3]],
					"frt_hours": 1.0,
				},
			],
			"ro_context": {
				"RO-1": {"status": "Waiting on Parts", "manual_parts_hold": 1, "services": [], "prior_entries": []},
			},
		}

		report = run_rebalance_analysis(dataset, config=TechnicianAssignmentConfig())
		self.assertTrue(report["success"])
		self.assertEqual(report["locked_count"], 1)
		self.assertEqual(report["unlocked_count"], 2)

		# SE-UNLOCKED-LEAVE moved to TECH-B
		self.assertEqual(len(report["changes"]), 1)
		self.assertEqual(report["changes"][0]["schedule_entry"], "SE-UNLOCKED-LEAVE")
		self.assertEqual(report["changes"][0]["to_tech"], "TECH-B")
		self.assertTrue(report["changes"][0]["leave_conflict_resolved"])

		# apply_payload matches changes
		self.assertEqual(report["apply_payload"]["target_date"], "2026-12-10")
		self.assertEqual(len(report["apply_payload"]["assignments"]), 1)
		self.assertEqual(report["apply_payload"]["assignments"][0]["to_tech"], "TECH-B")

		# Alerts cover locked conflict + unresolvable conflict
		alert_keys = {a["dedup_key"] for a in report["leave_conflict_alerts"]}
		self.assertIn("leave_conflict:locked:SE-LOCKED-LEAVE", alert_keys)
		self.assertIn("leave_conflict:unresolvable:SE-UNRESOLVABLE", alert_keys)

		# Context notes flag Waiting on Parts RO
		self.assertEqual(len(report["context_notes"]), 1)
		self.assertEqual(report["context_notes"][0]["repair_order"], "RO-1")

	def test_cli_rebalance_day_and_apply_rebalance_write_gate(self) -> None:
		self.assertIn("rebalance-day", READ_ONLY_COMMANDS)
		self.assertIn("apply-rebalance", WRITE_COMMAND_META)

		hook_mod = _load_hook_module()
		d_read, r_read = hook_mod.evaluate_hook_payload(
			{"toolCall": {"name": "run_command", "args": {"CommandLine": "python -m tools.cli --json rebalance-day --date 2026-12-10"}}}
		)
		self.assertEqual(d_read, "allow", f"Expected read-only allow: {r_read}")

		inline_assign = '\'[{"schedule_entry":"SE-1","to_tech":"TECH-B"}]\''
		d_dry, r_dry = hook_mod.evaluate_hook_payload(
			{
				"toolCall": {
					"name": "run_command",
					"args": {
						"CommandLine": f"python -m tools.cli --dry-run apply-rebalance --date 2026-12-10 --assignments-json {inline_assign}"
					},
				}
			}
		)
		self.assertEqual(d_dry, "allow", f"Expected dry-run allow: {r_dry}")

		d_live, _r_live = hook_mod.evaluate_hook_payload(
			{
				"toolCall": {
					"name": "run_command",
					"args": {
						"CommandLine": f"python -m tools.cli --json apply-rebalance --date 2026-12-10 --assignments-json {inline_assign}"
					},
				}
			}
		)
		self.assertEqual(d_live, "deny")

		# End-to-end CLI roundtrip: rebalance-day --output -> --dry-run apply-rebalance -> live apply-rebalance
		sample_dataset = {
			"success": True,
			"data": {
				"date": "2026-12-10",
				"shop_hours": _default_shop_hours(),
				"skills": [{"name": "Brakes", "scarcity_weight": 1.0}],
				"technicians": [
					_make_tech("TECH-A", tier=1, skills={"Brakes": (2, "Standard")}),
					_make_tech("TECH-B", tier=1, skills={"Brakes": (2, "Standard")}),
				],
				"leaves": [],
				"window_entries": [
					{
						"name": "SE-1",
						"scheduled_date": "2026-12-10",
						"scheduled_time": "08:00:00",
						"estimated_duration": 120,
						"completion_date": "2026-12-10",
						"status": "Scheduled",
						"assigned_technician": "TECH-A",
						"assignment_locked": 1,
						"required_skills": [["Brakes", 2]],
						"frt_hours": 2.0,
					},
					{
						"name": "SE-2",
						"scheduled_date": "2026-12-10",
						"scheduled_time": "10:00:00",
						"estimated_duration": 120,
						"completion_date": "2026-12-10",
						"status": "Scheduled",
						"assigned_technician": "TECH-A",
						"assignment_locked": 0,
						"required_skills": [["Brakes", 2]],
						"frt_hours": 2.0,
					},
				],
				"ro_context": {},
			},
		}

		fake_client = MagicMock()
		fake_client.__enter__.return_value = fake_client
		fake_client.get_rebalance_inputs.return_value = sample_dataset
		fake_client.apply_rebalance_assignments.return_value = {
			"success": True,
			"data": {"applied_count": 1, "skipped_count": 0},
		}

		with tempfile.TemporaryDirectory() as tmp:
			out_file = Path(tmp) / "rebalance_payload.json"
			buf = io.StringIO()
			with patch("tools.cli.IsmAgentClient", return_value=fake_client), redirect_stdout(buf):
				rc = cli.main(["--json", "rebalance-day", "--date", "2026-12-10", "--output", str(out_file)])
			self.assertEqual(rc, 0)
			self.assertTrue(out_file.is_file())
			rep = json.loads(buf.getvalue())
			self.assertEqual(len(rep["changes"]), 1)
			self.assertEqual(rep["changes"][0]["to_tech"], "TECH-B")
			self.assertLess(rep["after_spread_pct"], rep["before_spread_pct"])

			# Dry-run does not call Frappe
			buf_dry = io.StringIO()
			with patch("tools.cli.IsmAgentClient", return_value=fake_client), redirect_stdout(buf_dry):
				rc_dry = cli.main(["--dry-run", "apply-rebalance", "--payload-json", f"@{out_file}"])
			self.assertEqual(rc_dry, 0)
			fake_client.apply_rebalance_assignments.assert_not_called()
			self.assertIn("ISM Pre-Dispatch Summary", buf_dry.getvalue())

			# Live apply forwards target_date and assignments
			buf_live = io.StringIO()
			with patch("tools.cli.IsmAgentClient", return_value=fake_client), redirect_stdout(buf_live):
				rc_live = cli.main(["--json", "apply-rebalance", "--payload-json", f"@{out_file}"])
			self.assertEqual(rc_live, 0)
			fake_client.apply_rebalance_assignments.assert_called_once()
			kwargs = fake_client.apply_rebalance_assignments.call_args.kwargs
			self.assertEqual(kwargs["target_date"], "2026-12-10")
			self.assertEqual(len(kwargs["assignments"]), 1)
			self.assertEqual(kwargs["assignments"][0]["schedule_entry"], "SE-2")
			self.assertEqual(kwargs["assignments"][0]["to_tech"], "TECH-B")

	def test_detect_leave_conflicts_ignores_unrelated_leave_shift_overruns(self) -> None:
		shop_hours = _default_shop_hours()
		# TECH-A works 08:00-16:00 on Tuesday (2026-12-08)
		tech_a = _make_tech(
			"TECH-A",
			weekly_schedule={
				"Tuesday": {
					"is_working_day": 1,
					"shift_start": "08:00:00",
					"shift_end": "16:00:00",
					"break_start": "12:00:00",
					"break_end": "12:30:00",
				}
			},
		)
		profiles = {"TECH-A": tech_a}

		# Case 1: TECH-A has an unrelated leave on Monday (2026-12-07) and a shift overrun on Tuesday (15:30-17:00)
		overrun_entry = {
			"name": "SE-OVERRUN",
			"assigned_technician": "TECH-A",
			"scheduled_date": "2026-12-08",
			"scheduled_time": "15:30:00",
			"estimated_duration": 90,
			"status": "Scheduled",
		}
		leaves_other_day = {
			"TECH-A": [
				{
					"name": "LV-MON",
					"employee": "TECH-A",
					"from_date": "2026-12-07",
					"to_date": "2026-12-07",
					"half_day": 0,
				}
			]
		}
		self.assertEqual(_detect_leave_conflicts([overrun_entry], profiles, leaves_other_day, shop_hours), {})

		# Case 2: TECH-A has a Morning half-day leave on Tuesday; afternoon overrun is still not a leave conflict,
		# while a morning entry (09:00-10:00) AND a full-day entry (09:00-16:30) that both overlaps the morning leave
		# and overruns raw shift end (16:00) ARE genuine leave conflicts.
		morning_entry = {
			"name": "SE-MORNING",
			"assigned_technician": "TECH-A",
			"scheduled_date": "2026-12-08",
			"scheduled_time": "09:00:00",
			"estimated_duration": 60,
			"status": "Scheduled",
		}
		both_entry = {
			"name": "SE-BOTH",
			"assigned_technician": "TECH-A",
			"scheduled_date": "2026-12-08",
			"scheduled_time": "09:00:00",
			"estimated_duration": 420,
			"status": "Scheduled",
		}
		leaves_same_day_am = {
			"TECH-A": [
				{
					"name": "LV-TUE-AM",
					"employee": "TECH-A",
					"from_date": "2026-12-08",
					"to_date": "2026-12-08",
					"half_day": 1,
					"half_day_date": "2026-12-08",
					"ism_half_day_period": "Morning",
				}
			]
		}
		conflicts = _detect_leave_conflicts([overrun_entry, morning_entry, both_entry], profiles, leaves_same_day_am, shop_hours)
		self.assertNotIn("SE-OVERRUN", conflicts)
		for name in ("SE-MORNING", "SE-BOTH"):
			self.assertIn(name, conflicts)
			self.assertEqual(conflicts[name]["leave_names"], ["LV-TUE-AM"])
			self.assertEqual(conflicts[name]["conflict_dates"], ["2026-12-08"])

	def test_rebalance_time_sorting_holiday_multiday_carryover_and_negative_frt(self) -> None:
		# 1. Holiday matching uses canonical ISO date even if dataset.date includes a timestamp
		holiday_dataset = {
			"date": "2026-12-10 00:00:00",
			"shop_hours": _default_shop_hours(holidays=["2026-12-10"]),
			"technicians": [_make_tech("TECH-A")],
			"leaves": [],
			"window_entries": [],
		}
		hol_ledger = compute_fairness_ledger(holiday_dataset, TechnicianAssignmentConfig(fairness_window_days=3))
		self.assertEqual(hol_ledger["TECH-A"]["target_day_shift_minutes"], 0)

		# 2. Multi-day carryover without completion_date (started Dec 9 for 600m = 510m Dec 9 + 90m Dec 10)
		carryover_dataset = {
			"date": "2026-12-10",
			"shop_hours": _default_shop_hours(),
			"technicians": [_make_tech("TECH-A")],
			"leaves": [],
			"window_entries": [
				{
					"name": "SE-MULTI",
					"assigned_technician": "TECH-A",
					"scheduled_date": "2026-12-09",
					"scheduled_time": "08:00:00",
					"estimated_duration": 600,
					"completion_date": None,
					"status": "In Progress",
					"is_comeback": 0,
					"frt_hours": 10.0,
				}
			],
		}
		carry_ledger = compute_fairness_ledger(carryover_dataset, TechnicianAssignmentConfig(fairness_window_days=3))
		self.assertEqual(carry_ledger["TECH-A"]["target_day_scheduled_minutes"], 90)

		# 3. Chronological time sorting ("9:00:00" before "10:00:00") + negative frt_hours fallback consistency
		rebal_dataset = {
			"date": "2026-12-10",
			"shop_hours": _default_shop_hours(),
			"skills": [{"name": "Brakes", "scarcity_weight": 1.0}],
			"technicians": [
				_make_tech("TECH-A", tier=1, skills={"Brakes": (2, "Standard")}),
				_make_tech("TECH-B", tier=1, skills={"Brakes": (2, "Standard")}),
			],
			"leaves": [],
			"window_entries": [
				{
					"name": "SE-10AM",
					"scheduled_date": "2026-12-10",
					"scheduled_time": "10:00:00",
					"estimated_duration": 120,
					"completion_date": "2026-12-10",
					"status": "Scheduled",
					"assigned_technician": "TECH-A",
					"assignment_locked": 0,
					"required_skills": [["Brakes", 2]],
					"frt_hours": -2.0,
				},
				{
					"name": "SE-9AM",
					"scheduled_date": "2026-12-10",
					"scheduled_time": "9:00:00",
					"estimated_duration": 120,
					"completion_date": "2026-12-10",
					"status": "Scheduled",
					"assigned_technician": "TECH-A",
					"assignment_locked": 0,
					"required_skills": [["Brakes", 2]],
					"frt_hours": 2.0,
				},
			],
			"ro_context": {},
		}
		report = run_rebalance_analysis(rebal_dataset, config=TechnicianAssignmentConfig())
		self.assertTrue(report["success"])
		# Both entries have 2.0h FRT (negative -2.0 falls back to 120m / 60 = 2.0h), split evenly across TECH-A and TECH-B.
		self.assertAlmostEqual(report["fairness_ledger_before"]["TECH-A"]["assigned_frt_hours"], 4.0, places=2)
		self.assertAlmostEqual(report["fairness_ledger_after"]["TECH-A"]["assigned_frt_hours"], 2.0, places=2)
		self.assertAlmostEqual(report["fairness_ledger_after"]["TECH-B"]["assigned_frt_hours"], 2.0, places=2)
		# SE-9AM is processed first (chronologically before 10:00:00) and stays on TECH-A; SE-10AM moves to TECH-B.
		self.assertEqual([c["schedule_entry"] for c in report["changes"]], ["SE-10AM"])
		self.assertEqual(report["changes"][0]["to_tech"], "TECH-B")


if __name__ == "__main__":
	unittest.main()
