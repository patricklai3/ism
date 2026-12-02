"""Focused unit tests for sim_runner and eval_scenarios resilience (CH-1051)."""

from __future__ import annotations

import subprocess
import unittest
from unittest.mock import patch

from scripts import eval_scenarios, sim_runner


class TestTimeoutAndNullDataGuards(unittest.TestCase):
	def test_eval_scenarios_run_cli_handles_timeout_expired(self) -> None:
		exc = subprocess.TimeoutExpired(
			cmd=["python", "-m", "tools.cli", "--json", "status"],
			timeout=60,
			output=b"partial stdout",
			stderr=b"partial stderr",
		)
		with patch("scripts.eval_scenarios.subprocess.run", side_effect=exc):
			rc, stdout, stderr, parsed, elapsed_ms = eval_scenarios._run_cli(["status"])

		self.assertEqual(rc, 124)
		self.assertEqual(stdout, "partial stdout")
		self.assertIn("partial stderr", stderr)
		self.assertIn("timed out after 60s", stderr)
		self.assertIsInstance(parsed, dict)
		assert parsed is not None
		self.assertFalse(parsed["success"])
		self.assertIn("timed out", parsed["error"])
		self.assertGreaterEqual(elapsed_ms, 0.0)

	def test_sim_runner_run_ism_cli_handles_timeout_expired(self) -> None:
		exc = subprocess.TimeoutExpired(
			cmd=["python", "-m", "tools.cli", "--json", "status"],
			timeout=60,
			output="partial out",
			stderr=None,
		)
		with patch("scripts.sim_runner.subprocess.run", side_effect=exc):
			rc, stdout, stderr, parsed, elapsed_ms = sim_runner._run_ism_cli(["status"])

		self.assertEqual(rc, 124)
		self.assertEqual(stdout, "partial out")
		self.assertIn("timed out after 60s", stderr)
		self.assertIsInstance(parsed, dict)
		assert parsed is not None
		self.assertFalse(parsed["success"])
		self.assertIn("timed out", parsed["error"])
		self.assertGreaterEqual(elapsed_ms, 0.0)

	def test_eval_scenarios_suite_survives_null_data_and_timeout_without_aborting(self) -> None:
		def fake_runner(args: list[str]) -> tuple[int, str, str, dict | None, float]:
			if args and args[0] == "status":
				return 124, "", "Command timed out after 60s", {"success": False, "error": "timeout"}, 12.0
			return 0, '{"success": true, "data": null}', "", {"success": True, "data": None}, 5.0

		report = eval_scenarios.run_suite(cli_runner=fake_runner)
		self.assertEqual(report["summary"]["scenarios_total"], 24)
		self.assertEqual(len(report["results"]), 24)

	def test_sim_runner_probes_survive_null_data_and_timeout(self) -> None:
		manifest = {
			"seed": 42,
			"metadata": {"target_date": "2027-02-18"},
			"anchor_date": "2027-02-18",
			"techs": [],
		}

		def fake_runner(args: list[str], _env: dict[str, str] | None) -> tuple[int, str, str, dict | None, float]:
			if args and args[0] == "batch":
				return 0, "", "", {
					"success": True,
					"results": [{"result": {"data": None}}, {"result": {"data": None}}],
				}, 4.0
			return 124, "", "Command timed out after 60s", {"success": False, "error": "timeout"}, 10.0

		report = sim_runner.run_seed_probes(manifest, cli_runner=fake_runner, discover_live=True)
		self.assertGreater(report["probes_total"], 0)
		self.assertEqual(len(report["probes"]), report["probes_total"])


if __name__ == "__main__":
	unittest.main()
