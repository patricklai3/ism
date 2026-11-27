"""Unit and CLI tests for the ISM Agent OS off-server time calibration engine."""

from __future__ import annotations

import importlib.util
import io
import json
import math
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from tools import cli
from tools.cli_validation import READ_ONLY_COMMANDS, WRITE_COMMAND_META
from tools.time_calibration import (
	ALPHA_CLAMP_MAX,
	ALPHA_CLAMP_MIN,
	SIGMA_CLAMP_MAX,
	SIGMA_CLAMP_MIN,
	TimeCalibrationConfig,
	allocate_ro_pools,
	compute_bayesian_package_posterior,
	compute_overlap_group_posterior,
	load_time_calibration_config,
	run_time_calibration_analysis,
	solve_alternating_ridge_deconvolution,
)

HOOK_PATH = Path(__file__).resolve().parents[2] / ".agents" / "scripts" / "enforce_ism_write_gate.py"


def _load_hook_module():
	spec = importlib.util.spec_from_file_location("enforce_ism_write_gate_cal", HOOK_PATH)
	mod = importlib.util.module_from_spec(spec)
	assert spec and spec.loader
	spec.loader.exec_module(mod)
	return mod


class TestTimeCalibrationMath(unittest.TestCase):
	"""Verify pure-Python Bayesian shrinkage, overlap learning, and alternating ridge deconvolution."""

	def test_default_config_loads_and_validates(self) -> None:
		cfg = load_time_calibration_config()
		self.assertEqual(cfg.half_life_days, 180)
		self.assertAlmostEqual(cfg.prior_strength, 5.0)
		self.assertAlmostEqual(cfg.drift_alert_pct, 25.0)

	def test_bayesian_shrinkage_convergence_from_w0_to_w50(self) -> None:
		frt_min = 60.0
		obs_min = 90.0  # 1.5x FRT

		res_0 = compute_bayesian_package_posterior(
			frt_minutes=frt_min,
			observations=[],
			prior_sigma=0.30,
			prior_strength=5.0,
		)
		self.assertEqual(res_0["effective_sample_count"], 0.0)
		self.assertEqual(res_0["calibrated_median_minutes"], 0.0)
		self.assertEqual(res_0["drift_alert"], 0)

		obs_5 = [{"allocated_minutes": obs_min, "confidence_score": 1.0, "age_days": 0.0} for _ in range(5)]
		res_5 = compute_bayesian_package_posterior(
			frt_minutes=frt_min,
			observations=obs_5,
			prior_sigma=0.30,
			prior_strength=5.0,
		)
		expected_5 = math.sqrt(frt_min * obs_min)
		self.assertAlmostEqual(res_5["calibrated_median_minutes"], expected_5, delta=0.2)
		self.assertEqual(res_5["effective_sample_count"], 5.0)
		self.assertGreater(res_5["frt_realization_ratio"], 1.15)
		self.assertLess(res_5["frt_realization_ratio"], 1.30)

		obs_50 = [{"allocated_minutes": obs_min, "confidence_score": 1.0, "age_days": 0.0} for _ in range(50)]
		res_50 = compute_bayesian_package_posterior(
			frt_minutes=frt_min,
			observations=obs_50,
			prior_sigma=0.30,
			prior_strength=5.0,
		)
		self.assertAlmostEqual(res_50["effective_sample_count"], 50.0, places=2)
		self.assertGreater(res_50["calibrated_median_minutes"], 85.0)
		self.assertLessEqual(res_50["calibrated_median_minutes"], 90.0)
		self.assertEqual(res_50["drift_alert"], 1)

	def test_bayesian_recency_half_life_weighting(self) -> None:
		observations = [
			{"allocated_minutes": 60.0, "confidence_score": 1.0, "age_days": 360.0} for _ in range(4)
		] + [
			{"allocated_minutes": 120.0, "confidence_score": 1.0, "age_days": 0.0} for _ in range(4)
		]
		res = compute_bayesian_package_posterior(
			frt_minutes=60.0,
			observations=observations,
			prior_sigma=0.30,
			prior_strength=1.0,
			half_life_days=180,
		)
		self.assertAlmostEqual(res["effective_sample_count"], 5.0, places=2)
		expected_min = 60.0 * (2.0 ** (4.0 / 6.0))
		self.assertAlmostEqual(res["calibrated_median_minutes"], expected_min, delta=0.2)

	def test_bayesian_sigma_clamping_bounds(self) -> None:
		identical = [{"allocated_minutes": 60.0, "confidence_score": 1.0, "age_days": 0.0} for _ in range(200)]
		res_low = compute_bayesian_package_posterior(
			frt_minutes=60.0,
			observations=identical,
			prior_sigma=0.10,
			prior_strength=1.0,
		)
		self.assertEqual(res_low["calibrated_sigma"], SIGMA_CLAMP_MIN)

		wild = [
			{"allocated_minutes": 15.0 if i % 2 == 0 else 240.0, "confidence_score": 1.0, "age_days": 0.0}
			for i in range(60)
		]
		res_high = compute_bayesian_package_posterior(
			frt_minutes=60.0,
			observations=wild,
			prior_sigma=0.50,
			prior_strength=1.0,
		)
		self.assertEqual(res_high["calibrated_sigma"], SIGMA_CLAMP_MAX)

	def test_bayesian_drift_alert_requires_min_effective_samples(self) -> None:
		two_obs = [{"allocated_minutes": 150.0, "confidence_score": 1.0, "age_days": 0.0} for _ in range(2)]
		res_small = compute_bayesian_package_posterior(
			frt_minutes=60.0,
			observations=two_obs,
			prior_strength=1.0,
			drift_alert_pct=25.0,
		)
		self.assertEqual(res_small["drift_alert"], 0)

		four_obs = [{"allocated_minutes": 150.0, "confidence_score": 1.0, "age_days": 0.0} for _ in range(4)]
		res_enough = compute_bayesian_package_posterior(
			frt_minutes=60.0,
			observations=four_obs,
			prior_strength=1.0,
			drift_alert_pct=25.0,
		)
		self.assertEqual(res_enough["drift_alert"], 1)

	def test_bayesian_solo_protection_excludes_same_group_bundles(self) -> None:
		observations = [
			{"allocated_minutes": 60.0, "confidence_score": 1.0, "age_days": 0.0, "same_group_job_count": 1},
			{"allocated_minutes": 60.0, "confidence_score": 1.0, "age_days": 0.0, "same_group_job_count": 1},
			{"allocated_minutes": 30.0, "confidence_score": 0.5, "age_days": 0.0, "same_group_job_count": 2},
			{"allocated_minutes": 30.0, "confidence_score": 0.5, "age_days": 0.0, "same_group_job_count": 3},
		]
		res = compute_bayesian_package_posterior(frt_minutes=60.0, observations=observations, prior_strength=5.0)
		self.assertEqual(res["effective_sample_count"], 2.0)
		self.assertAlmostEqual(res["calibrated_median_minutes"], 60.0, places=1)

	def test_overlap_group_alpha_learning_and_clamping(self) -> None:
		empty = compute_overlap_group_posterior(buckets=[], overlap_prior_strength=5.0)
		self.assertEqual(empty["calibrated_overlap_factor"], ALPHA_CLAMP_MAX)
		self.assertEqual(empty["bundle_sample_count"], 0)

		buckets_5 = [
			{
				"observed_bucket_hours": 1.6,
				"primary_baseline_hours": 1.0,
				"secondary_baseline_hours": 1.0,
				"age_days": 0.0,
			}
			for _ in range(5)
		]
		res_5 = compute_overlap_group_posterior(buckets=buckets_5, overlap_prior_strength=5.0)
		self.assertAlmostEqual(res_5["calibrated_overlap_factor"], 0.80, places=3)

		buckets_extreme = [
			{
				"observed_bucket_hours": 1.0,
				"primary_baseline_hours": 1.0,
				"secondary_baseline_hours": 1.0,
				"age_days": 0.0,
			}
			for _ in range(100)
		]
		res_low = compute_overlap_group_posterior(buckets=buckets_extreme, overlap_prior_strength=1.0)
		self.assertGreaterEqual(res_low["calibrated_overlap_factor"], ALPHA_CLAMP_MIN)
		self.assertLess(res_low["calibrated_overlap_factor"], 0.37)

	def test_alternating_ridge_deconvolution_recovers_bundle_only_packages(self) -> None:
		true_times = {"PKG-A": 1.80, "PKG-B": 0.60, "PKG-C": 1.20}
		package_frts = {"PKG-A": 1.0, "PKG-B": 1.0, "PKG-C": 1.0}
		bundles = [
			("PKG-A", "PKG-B"),
			("PKG-A", "PKG-C"),
			("PKG-B", "PKG-C"),
			("PKG-A", "PKG-A"),
			("PKG-B", "PKG-B"),
		]
		pools = []
		for _rep in range(12):
			for p1, p2 in bundles:
				pools.append(
					{
						"total_hours": true_times[p1] + true_times[p2],
						"age_days": 0.0,
						"items": [
							{"package": p1, "frt_hours": 1.0, "overlap_group": None, "bucket_key": None},
							{"package": p2, "frt_hours": 1.0, "overlap_group": None, "bucket_key": None},
						],
					}
				)
		result = solve_alternating_ridge_deconvolution(
			pools=pools,
			package_frts=package_frts,
			prior_strength=2.0,
			outer_iterations=3,
		)
		pkgs = result["packages"]
		self.assertAlmostEqual(pkgs["PKG-A"]["calibrated_hours"], 1.80, delta=0.10)
		self.assertAlmostEqual(pkgs["PKG-B"]["calibrated_hours"], 0.60, delta=0.10)
		self.assertAlmostEqual(pkgs["PKG-C"]["calibrated_hours"], 1.20, delta=0.10)

	def test_alternating_ridge_deconvolution_learns_alpha_and_respects_manual_override(self) -> None:
		package_frts = {"UCA": 1.5, "KNUCKLE": 1.0}
		pools = []
		for _ in range(15):
			pools.append(
				{
					"total_hours": 1.5,
					"age_days": 0.0,
					"items": [
						{
							"package": "UCA",
							"frt_hours": 1.5,
							"overlap_group": "3101",
							"bucket_key": "3101:LH",
							"is_overlap_primary": 1,
						}
					],
				}
			)
			pools.append(
				{
					"total_hours": 1.0,
					"age_days": 0.0,
					"items": [
						{
							"package": "KNUCKLE",
							"frt_hours": 1.0,
							"overlap_group": "3101",
							"bucket_key": "3101:LH",
							"is_overlap_primary": 1,
						}
					],
				}
			)
			pools.append(
				{
					"total_hours": 2.1,
					"age_days": 0.0,
					"items": [
						{
							"package": "UCA",
							"frt_hours": 1.5,
							"overlap_group": "3101",
							"bucket_key": "3101:LH",
							"is_overlap_primary": 1,
						},
						{
							"package": "KNUCKLE",
							"frt_hours": 1.0,
							"overlap_group": "3101",
							"bucket_key": "3101:LH",
							"is_overlap_primary": 0,
						},
					],
				}
			)
		res = solve_alternating_ridge_deconvolution(
			pools=pools,
			package_frts=package_frts,
			prior_strength=3.0,
			overlap_prior_strength=3.0,
		)
		alpha_3101 = res["overlap_groups"]["3101"]["calibrated_overlap_factor"]
		self.assertLess(alpha_3101, 0.75)
		self.assertGreater(alpha_3101, 0.55)

		res_manual = solve_alternating_ridge_deconvolution(
			pools=pools,
			package_frts=package_frts,
			manual_alphas={"3101": 0.50},
			prior_strength=3.0,
			overlap_prior_strength=3.0,
		)
		self.assertEqual(res_manual["overlap_groups"]["3101"]["effective_overlap_factor"], 0.50)

	def test_alternating_ridge_deconvolution_enforces_ratio_bounds(self) -> None:
		pools = [
			{"total_hours": 20.0, "age_days": 0.0, "items": [{"package": "SLOW-PKG", "frt_hours": 1.0}]}
			for _ in range(30)
		] + [
			{"total_hours": 0.05, "age_days": 0.0, "items": [{"package": "FAST-PKG", "frt_hours": 1.0}]}
			for _ in range(30)
		]
		res = solve_alternating_ridge_deconvolution(
			pools=pools,
			package_frts={"SLOW-PKG": 1.0, "FAST-PKG": 1.0},
			prior_strength=1.0,
			min_ratio=0.20,
			max_ratio=4.00,
		)
		self.assertAlmostEqual(res["packages"]["SLOW-PKG"]["calibrated_hours"], 4.00, places=3)
		self.assertAlmostEqual(res["packages"]["FAST-PKG"]["calibrated_hours"], 0.20, places=3)


class TestTimeCalibrationPipelineAndCli(unittest.TestCase):
	"""End-to-end allocator + analysis + CLI + write-gate hook tests."""

	def _sample_dataset(self) -> dict:
		ros = []
		# 8 clean solo ROs for PKG-UCA taking 1.8h (vs 1.0h FRT -> triggers drift alert)
		for i in range(8):
			ros.append(
				{
					"name": f"RO-SOLO-{i}",
					"status": "Closed / Released",
					"modified": "2026-11-24 12:00:00",
					"services": [
						{
							"name": f"ROS-SOLO-{i}",
							"service_package": "PKG-UCA",
							"service_title": "Front Upper Control Arm - LH",
							"correction_code": "31011002",
							"service_position": "LH",
							"labor_hours": 1.0,
							"status": "Approved",
							"is_completed": 1,
							"is_supplement": 0,
							"derived_overlap_group": "3101",
							"derived_overlap_label": "Front Suspension",
						}
					],
					"time_logs": [
						{
							"name": f"TL-SOLO-{i}",
							"technician": "EMP-01",
							"session_status": "Closed",
							"from_time": "2026-11-24 09:00:00",
							"to_time": "2026-11-24 10:48:00",
							"time_in_hours": 1.8,
							"needs_review": 0,
							"exclude_from_calibration": 0,
						}
					],
				}
			)

		# 6 clean same-corner bundles (UCA + KNUCKLE on LH) taking 2.3h (1.8 + 0.5*1.0)
		for i in range(6):
			ros.append(
				{
					"name": f"RO-BUNDLE-{i}",
					"status": "Work Completed",
					"modified": "2026-11-24 15:00:00",
					"services": [
						{
							"name": f"ROS-B1-{i}",
							"service_package": "PKG-UCA",
							"service_title": "Front Upper Control Arm - LH",
							"correction_code": "31011002",
							"service_position": "LH",
							"labor_hours": 1.0,
							"status": "Approved",
							"is_completed": 1,
							"is_supplement": 0,
							"derived_overlap_group": "3101",
							"derived_overlap_label": "Front Suspension",
						},
						{
							"name": f"ROS-B2-{i}",
							"service_package": "PKG-KNUCKLE",
							"service_title": "Front Knuckle - LH",
							"correction_code": "31012002",
							"service_position": "LH",
							"labor_hours": 1.0,
							"status": "Approved",
							"is_completed": 1,
							"is_supplement": 0,
							"derived_overlap_group": "3101",
							"derived_overlap_label": "Front Suspension",
						},
					],
					"time_logs": [
						{
							"name": f"TL-B-{i}",
							"technician": "EMP-01",
							"session_status": "Closed",
							"from_time": "2026-11-24 13:00:00",
							"to_time": "2026-11-24 15:18:00",
							"time_in_hours": 2.3,
							"needs_review": 0,
							"exclude_from_calibration": 0,
						}
					],
				}
			)

		# 1 RO with an explicitly excluded anomalous time log (must be skipped + surfaced in flagged_time_logs)
		ros.append(
			{
				"name": "RO-EXCLUDED-1",
				"status": "Closed / Released",
				"modified": "2026-11-24 16:00:00",
				"services": [
					{
						"name": "ROS-EXCL-1",
						"service_package": "PKG-UCA",
						"service_title": "Front Upper Control Arm - LH",
						"correction_code": "31011002",
						"service_position": "LH",
						"labor_hours": 1.0,
						"status": "Approved",
						"is_completed": 1,
						"is_supplement": 0,
						"derived_overlap_group": "3101",
						"derived_overlap_label": "Front Suspension",
					}
				],
				"time_logs": [
					{
						"name": "TL-EXCL-1",
						"technician": "EMP-01",
						"session_status": "Closed",
						"from_time": "2026-11-24 08:00:00",
						"to_time": "2026-11-24 16:00:00",
						"time_in_hours": 7.5,
						"needs_review": 0,
						"exclude_from_calibration": 1,
						"flag_reason": "Seized control arm bolt",
					}
				],
			}
		)

		# 1 RO with needs_review=1 overnight session (must be skipped + surfaced)
		ros.append(
			{
				"name": "RO-REVIEW-1",
				"status": "Closed / Released",
				"modified": "2026-11-24 16:30:00",
				"services": [
					{
						"name": "ROS-REV-1",
						"service_package": "PKG-UCA",
						"service_title": "Front Upper Control Arm - LH",
						"correction_code": "31011002",
						"service_position": "LH",
						"labor_hours": 1.0,
						"status": "Approved",
						"is_completed": 1,
						"is_supplement": 0,
						"derived_overlap_group": "3101",
						"derived_overlap_label": "Front Suspension",
					}
				],
				"time_logs": [
					{
						"name": "TL-REV-1",
						"technician": "EMP-01",
						"session_status": "Closed",
						"from_time": "2026-11-23 16:00:00",
						"to_time": "2026-11-24 09:00:00",
						"time_in_hours": 2.0,
						"spans_overnight": 1,
						"needs_review": 1,
						"exclude_from_calibration": 0,
						"flag_reason": "Overnight / Multi-Day Session",
					}
				],
			}
		)

		return {
			"success": True,
			"data": {
				"as_of": "2026-11-25 12:00:00",
				"default_sigma": 0.30,
				"default_labor_rate": 140.0,
				"shop_hours": {
					"operating_hours_start": "08:00:00",
					"operating_hours_end": "17:00:00",
					"break_start": "12:00:00",
					"break_end": "12:30:00",
					"holiday_dates": [],
				},
				"service_packages": [
					{
						"name": "PKG-UCA",
						"package_name": "Front Upper Control Arm",
						"correction_code": "31011002",
						"standard_labor_hours": 1.0,
						"overlap_group": None,
						"derived_overlap_group": "3101",
						"derived_overlap_label": "Front Suspension",
						"exclude_from_time_calibration": 0,
						"calibrated_median_minutes": 0.0,
						"calibrated_sigma": 0.0,
						"prior_sigma": 0.35,
					},
					{
						"name": "PKG-KNUCKLE",
						"package_name": "Front Knuckle",
						"correction_code": "31012002",
						"standard_labor_hours": 1.0,
						"overlap_group": None,
						"derived_overlap_group": "3101",
						"derived_overlap_label": "Front Suspension",
						"exclude_from_time_calibration": 0,
						"calibrated_median_minutes": 0.0,
						"calibrated_sigma": 0.0,
						"prior_sigma": 0.35,
					},
				],
				"overlap_groups": [],
				"repair_orders": ros,
			},
		}

	def test_end_to_end_analysis_produces_updates_drift_alerts_and_flagged_logs(self) -> None:
		dataset = self._sample_dataset()
		cfg = TimeCalibrationConfig(prior_strength=2.0, overlap_prior_strength=2.0)
		report = run_time_calibration_analysis(dataset, config=cfg)

		self.assertTrue(report["success"])
		self.assertEqual(report["summary"]["clean_pools_processed"], 14)
		self.assertEqual(report["summary"]["flagged_time_logs_count"], 2)

		flagged_ros = {item["repair_order"] for item in report["flagged_time_logs"]}
		self.assertEqual(flagged_ros, {"RO-EXCLUDED-1", "RO-REVIEW-1"})

		pkg_map = {p["name"]: p for p in report["package_results"]}
		self.assertIn("PKG-UCA", pkg_map)
		self.assertGreater(pkg_map["PKG-UCA"]["proposed_calibrated_median_minutes"], 85.0)
		self.assertTrue(pkg_map["PKG-UCA"]["drift_alert"])

		# Drift alert exposes cockpit dedup key
		self.assertTrue(any(d["suggested_dedup_key"] == "frt_drift:PKG-UCA" for d in report["drift_alerts"]))

		# Overlap group 3101 learned < 1.0
		grp_map = {g["group_code"]: g for g in report["overlap_group_results"]}
		self.assertIn("3101", grp_map)
		self.assertLess(grp_map["3101"]["proposed_calibrated_overlap_factor"], 0.90)

		# Apply payload contains only minimal server write-back fields
		self.assertEqual(len(report["apply_payload"]["packages"]), 2)
		self.assertEqual(len(report["apply_payload"]["overlap_groups"]), 1)
		self.assertEqual(
			set(report["apply_payload"]["packages"][0].keys()),
			{"name", "calibrated_median_minutes", "calibrated_sigma"},
		)

	def test_cli_calibrate_times_and_apply_calibration_write_gate(self) -> None:
		self.assertIn("calibrate-times", READ_ONLY_COMMANDS)
		self.assertIn("apply-calibration", WRITE_COMMAND_META)

		hook_mod = _load_hook_module()
		# calibrate-times is read-only -> allowed directly
		d_read, r_read = hook_mod.evaluate_hook_payload(
			{"toolCall": {"name": "run_command", "args": {"CommandLine": "python -m tools.cli --json calibrate-times"}}}
		)
		self.assertEqual(d_read, "allow", f"Expected read-only allow: {r_read}")

		# apply-calibration --dry-run is allowed; live apply-calibration without summary is denied
		inline_pkg = '\'[{"name":"PKG-UCA","calibrated_median_minutes":90.0,"calibrated_sigma":0.25}]\''
		d_dry, r_dry = hook_mod.evaluate_hook_payload(
			{
				"toolCall": {
					"name": "run_command",
					"args": {"CommandLine": f"python -m tools.cli --dry-run apply-calibration --packages-json {inline_pkg}"},
				}
			}
		)
		self.assertEqual(d_dry, "allow", f"Expected dry-run allow: {r_dry}")

		d_live, _r_live = hook_mod.evaluate_hook_payload(
			{
				"toolCall": {
					"name": "run_command",
					"args": {"CommandLine": f"python -m tools.cli --json apply-calibration --packages-json {inline_pkg}"},
				}
			}
		)
		self.assertEqual(d_live, "deny")

		# CLI end-to-end execution with mocked client
		dataset = self._sample_dataset()
		fake_client = MagicMock()
		fake_client.__enter__.return_value = fake_client
		fake_client.get_time_calibration_inputs.return_value = dataset
		fake_client.apply_time_calibration.return_value = {
			"success": True,
			"data": {"updated_packages_count": 2, "updated_overlap_groups_count": 1},
		}

		with tempfile.TemporaryDirectory() as tmp:
			out_file = Path(tmp) / "cal_payload.json"
			buf = io.StringIO()
			with patch("tools.cli.IsmAgentClient", return_value=fake_client), redirect_stdout(buf):
				rc = cli.main(["--json", "calibrate-times", "--output", str(out_file)])
			self.assertEqual(rc, 0)
			self.assertTrue(out_file.is_file())
			cal_out = json.loads(buf.getvalue())
			self.assertEqual(cal_out["summary"]["clean_pools_processed"], 14)

			# Dry-run apply-calibration does not call Frappe
			buf_dry = io.StringIO()
			with patch("tools.cli.IsmAgentClient", return_value=fake_client), redirect_stdout(buf_dry):
				rc_dry = cli.main(["--dry-run", "apply-calibration", "--payload-json", f"@{out_file}"])
			self.assertEqual(rc_dry, 0)
			fake_client.apply_time_calibration.assert_not_called()
			self.assertIn("ISM Pre-Dispatch Summary", buf_dry.getvalue())

			# Live apply-calibration forwards parsed packages + overlap_groups
			buf_live = io.StringIO()
			with patch("tools.cli.IsmAgentClient", return_value=fake_client), redirect_stdout(buf_live):
				rc_live = cli.main(["--json", "apply-calibration", "--payload-json", f"@{out_file}"])
			self.assertEqual(rc_live, 0)
			fake_client.apply_time_calibration.assert_called_once()
			call_kwargs = fake_client.apply_time_calibration.call_args.kwargs
			self.assertEqual(len(call_kwargs["packages"]), 2)
			self.assertEqual(len(call_kwargs["overlap_groups"]), 1)

	def test_manual_time_only_log_with_supplement_does_not_crash(self) -> None:
		from datetime import datetime

		ro = {
			"name": "RO-MANUAL-SUP",
			"status": "Work Completed",
			"total_bay_hours": 2.0,
			"approval_logs": [{"approval_datetime": "2026-11-24 10:00:00"}],
			"services": [
				{
					"name": "ROS-1",
					"service_package": "PKG-UCA",
					"service_title": "Front Upper Control Arm - LH",
					"correction_code": "31011002",
					"service_position": "LH",
					"labor_hours": 1.0,
					"status": "Approved",
					"is_completed": 1,
					"is_supplement": 0,
				},
				{
					"name": "ROS-2",
					"service_package": "PKG-KNUCKLE",
					"service_title": "Front Knuckle - LH",
					"correction_code": "31012002",
					"service_position": "LH",
					"labor_hours": 1.0,
					"status": "Approved",
					"is_completed": 1,
					"is_supplement": 1,
					"authorized_at": "2026-11-24 10:00:00",
				},
			],
			"time_logs": [
				{
					"name": "TL-1",
					"session_status": "Closed",
					"from_time": None,
					"to_time": None,
					"time_in_hours": 2.0,
				}
			],
		}
		res = allocate_ro_pools(
			ro,
			pkg_map={},
			overlap_factors={},
			default_labor_rate=185.0,
			shop_hours=None,
			config=load_time_calibration_config(),
			ref_now=datetime(2026, 11, 25, 12, 0, 0),
		)
		self.assertEqual(len(res["clean_pools"]), 1)
		self.assertEqual(res["flagged_items"], [])


if __name__ == "__main__":
	unittest.main()
