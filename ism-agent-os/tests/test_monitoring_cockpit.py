"""Unit tests for ISM monitoring cockpit CLI delegation, open-signals CLI, and health score validation."""

from __future__ import annotations

import io
import json
import unittest
from unittest.mock import patch

from tools import cli
from tools.cli_parsers import _build_parser
from tools.cli_validation import (
	READ_ONLY_COMMANDS,
	WRITE_COMMAND_META,
	build_pre_dispatch_summary,
	validate_write_command_args,
)


def _fake_dashboard_payload(date: str = "2026-11-17") -> dict:
	return {
		"ok": True,
		"date": date,
		"gauges": [
			{"key": "dead_lift", "value": "0 blocked", "grade": "Healthy"},
			{"key": "spillover_risk", "value": "0 at risk", "grade": "Healthy"},
			{"key": "pnl_health", "value": "86/100", "grade": "Healthy"},
		],
		"capacity": {"bottleneck": "Balanced", "free_bay_hours": 8.0},
		"swimlane": {"date": date, "bays": []},
	}


class TestCockpitAndSignalsCLI(unittest.TestCase):
	def test_duplicate_local_monitoring_module_removed(self) -> None:
		with self.assertRaises(ModuleNotFoundError):
			__import__("tools.monitoring")

	def test_cli_validation_for_monitoring_and_signal_commands(self) -> None:
		self.assertIn("cockpit", READ_ONLY_COMMANDS)
		self.assertIn("open-signals", READ_ONLY_COMMANDS)
		self.assertIn("pnl-digest", READ_ONLY_COMMANDS)
		self.assertIn("publish-score", WRITE_COMMAND_META)
		self.assertNotIn("sync-action", WRITE_COMMAND_META)
		self.assertNotIn("action-cards", READ_ONLY_COMMANDS)

		parser = _build_parser()
		ns_pub = parser.parse_args([
			"publish-score",
			"--metric",
			"pnl_health",
			"--score",
			"105",
			"--verdict",
			"Bad score",
		])
		errs = validate_write_command_args(ns_pub)
		self.assertTrue(any("--score" in e for e in errs))

		ns_ok = parser.parse_args([
			"publish-score",
			"--metric",
			"pnl_health",
			"--score",
			"88",
			"--verdict",
			"Healthy margin",
			"--period-date",
			"2026-11-17",
		])
		self.assertEqual(validate_write_command_args(ns_ok), [])

		summary = build_pre_dispatch_summary([ns_ok])
		self.assertTrue(summary["ready"])
		self.assertTrue(summary["has_writes"])

	def test_cockpit_and_open_signals_cli_delegate_directly_to_frappe(self) -> None:
		calls: list[tuple[str, dict]] = []

		class _FakeClient:
			def __init__(self, *_a, **_kw) -> None:
				pass

			def __enter__(self):
				return self

			def __exit__(self, *_a) -> None:
				pass

			def get_cockpit_dashboard(self, date=None):
				calls.append(("get_cockpit_dashboard", {"date": date}))
				return _fake_dashboard_payload(date or "2026-11-17")

			def get_open_signals(self, date=None, limit=200, include_summary=False):
				calls.append(("get_open_signals", {"date": date, "limit": limit, "include_summary": include_summary}))
				return {
					"success": True,
					"data": {
						"date": date or "2026-11-17",
						"generated_at": "2026-11-17T10:00:00Z",
						"signals": [{"signal_key": "parts_deficit:RO-1", "owner_role": "parts-actor"}],
						"closed_parent_keys": [],
					},
				}

		with patch("tools.cli.IsmAgentClient", _FakeClient):
			with patch("sys.stdout", new_callable=io.StringIO) as out:
				rc = cli.main(["--json", "cockpit", "--date", "2026-11-17"])
			self.assertEqual(rc, 0)
			payload = json.loads(out.getvalue())
			self.assertTrue(payload["success"])
			self.assertEqual(payload["date"], "2026-11-17")
			self.assertEqual(len(payload["gauges"]), 3)

			with patch("sys.stdout", new_callable=io.StringIO) as out2:
				rc2 = cli.main(["--json", "open-signals", "--date", "2026-11-17", "--limit", "50"])
			self.assertEqual(rc2, 0)
			sig_payload = json.loads(out2.getvalue())
			self.assertTrue(sig_payload["success"])
			self.assertEqual(len(sig_payload["data"]["signals"]), 1)

		self.assertEqual(
			calls,
			[
				("get_cockpit_dashboard", {"date": "2026-11-17"}),
				("get_open_signals", {"date": "2026-11-17", "limit": 50, "include_summary": False}),
			],
		)


if __name__ == "__main__":
	unittest.main()
