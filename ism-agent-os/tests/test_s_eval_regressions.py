"""Regression tests for eval_nl_loop, eval_scenarios, and sim_runner (CH-596, CH-597, CH-598)."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

_TESTS_DIR = Path(__file__).resolve().parent
_AGENT_OS_ROOT = _TESTS_DIR.parent
if str(_AGENT_OS_ROOT) not in sys.path:
	sys.path.insert(0, str(_AGENT_OS_ROOT))

from tools.client import IsmApiError

from scripts import eval_nl_loop, eval_scenarios, sim_runner


class TestEvalRegressions(unittest.TestCase):
	"""Focused regression tests for CH-596, CH-597, and CH-598."""

	# --- CH-596: S06_vin_decode_history & empty verify-db ---

	def test_s06_vin_decode_history_rejects_omitted_history_even_when_db_has_ros(self) -> None:
		manifest = sim_runner.default_offline_eval_manifest(target_date="2027-02-18")
		scenarios = {s.id: s for s in eval_nl_loop.get_scenarios(manifest=manifest, profile="eval_standard")}
		sc = scenarios["S06_vin_decode_history"]

		client = MagicMock()
		client.decode_vehicle_vin.return_value = {"data": {"model": "Model 3", "model_year": 2023}}
		client.get_vehicle_intelligence.return_value = {
			"data": {"repair_orders": [{"name": "RO-2026-00042"}], "service_history": [{"name": "RO-2026-00042"}]}
		}

		# Answer mentions model & year, but omits history and ROs -> must fail!
		entry_missing = {
			"id": sc.id,
			"final_answer": "2023 Tesla Model 3 decoded.",
			"commands_run": [],
		}
		res_missing = eval_nl_loop.verify_scenario_db(client, sc, entry_missing, target_date="2027-02-18", manifest=manifest)
		self.assertFalse(res_missing["db_verified"])
		self.assertTrue(any(f.startswith("mentions_history_or_profile:") for f in res_missing["failures"]))

		# Answer surfaces the RO -> must pass!
		entry_ok = {
			"id": sc.id,
			"final_answer": "2023 Tesla Model 3. Prior repair order RO-2026-00042 in service history.",
			"commands_run": [],
		}
		res_ok = eval_nl_loop.verify_scenario_db(client, sc, entry_ok, target_date="2027-02-18", manifest=manifest)
		self.assertTrue(res_ok["db_verified"], res_ok["failures"])

	def test_s06_vin_decode_history_empty_intel_requires_answer_mention(self) -> None:
		manifest = sim_runner.default_offline_eval_manifest(target_date="2027-02-18")
		scenarios = {s.id: s for s in eval_nl_loop.get_scenarios(manifest=manifest, profile="eval_standard")}
		sc = scenarios["S06_vin_decode_history"]

		client = MagicMock()
		client.decode_vehicle_vin.return_value = {"data": {"model": "Model 3", "model_year": 2023}}
		client.get_vehicle_intelligence.return_value = {"data": {}}

		entry_no_hist = {"id": sc.id, "final_answer": "2023 Model 3.", "commands_run": []}
		res = eval_nl_loop.verify_scenario_db(client, sc, entry_no_hist, target_date="2027-02-18", manifest=manifest)
		self.assertFalse(res["db_verified"])

	def test_verify_db_returns_nonzero_when_output_empty(self) -> None:
		with tempfile.TemporaryDirectory() as tmpdir:
			raw_path = Path(tmpdir) / "empty_raw.json"
			raw_path.write_text(json.dumps([{"id": "NONEXISTENT_SCENARIO"}]), encoding="utf-8")

			with (
				patch.object(eval_nl_loop.IsmConfig, "from_env", return_value=MagicMock()),
				patch.object(eval_nl_loop, "IsmAgentClient", return_value=MagicMock()),
				patch.object(eval_nl_loop, "_resolve_target_date", return_value="2027-02-18"),
				redirect_stdout(io.StringIO()),
			):
				rc = eval_nl_loop.main(["verify-db", "--input", str(raw_path)])
			self.assertEqual(rc, 1)

	# --- CH-597: _check_e04_slots_afternoon, _check_e19_offline_bay, _probe_offline_bay_guard ---

	def test_check_e04_slots_afternoon_numeric_parsing_no_default(self) -> None:
		def _passed(res: list[tuple[str, bool]]) -> dict[str, bool]:
			return dict(res)

		# Missing start_time/start must NOT default to 13:00
		r_missing = _passed(eval_scenarios._check_e04_slots_afternoon({"success": True, "data": {"slots": [{}]}}, "", 0))
		self.assertFalse(r_missing["afternoon_filtered"])

		# Unpadded morning hour "9:00:00" must fail (string >= "13:00" used to pass!)
		r_morning = _passed(
			eval_scenarios._check_e04_slots_afternoon(
				{"success": True, "data": {"slots": [{"start_time": "9:00:00"}]}}, "", 0
			)
		)
		self.assertFalse(r_morning["afternoon_filtered"])

		# Afternoon slots including ISO datetime pass
		r_pm = _passed(
			eval_scenarios._check_e04_slots_afternoon(
				{"success": True, "data": {"slots": [{"start_time": "13:00:00"}, {"start": "2027-02-18T15:30:00"}]}},
				"",
				0,
			)
		)
		self.assertTrue(r_pm["afternoon_filtered"])

	def test_offline_bay_checks_require_offline_tokens(self) -> None:
		probe = sim_runner._probe_offline_bay_guard("RO-1", "2027-02-18", "Bay 9")
		assert probe.check_fn is not None

		# Empty message/error/raw must fail (f"{...} {...} {...}" whitespace used to be truthy)
		e19_empty = dict(eval_scenarios._check_e19_offline_bay({"success": False}, "", 1))
		self.assertFalse(e19_empty["offline_rejected"])
		probe_empty = {k: ok for k, ok, _ in probe.check_fn({"success": False}, "", 1)}
		self.assertFalse(probe_empty["offline_bay_rejected"])

		# Unrelated error must fail
		e19_unrel = dict(eval_scenarios._check_e19_offline_bay({"success": False, "error": "Invalid date"}, "", 1))
		self.assertFalse(e19_unrel["offline_rejected"])
		probe_unrel = {k: ok for k, ok, _ in probe.check_fn({"success": False, "error": "Invalid date"}, "", 1)}
		self.assertFalse(probe_unrel["offline_bay_rejected"])

		# Offline/inactive/unavailable tokens pass
		for token in ("Bay is offline", "Selected bay is inactive", "Bay unavailable"):
			e19_ok = dict(eval_scenarios._check_e19_offline_bay({"success": False, "message": token}, "", 1))
			self.assertTrue(e19_ok["offline_rejected"], token)
			probe_ok = {k: ok for k, ok, _ in probe.check_fn({"success": False, "message": token}, "", 1)}
			self.assertTrue(probe_ok["offline_bay_rejected"], token)

	# --- CH-598: IsmApiError caught in verify_scenario_db ---

	def test_verify_scenario_db_catches_ism_api_error_without_aborting_batch(self) -> None:
		manifest = sim_runner.default_offline_eval_manifest(target_date="2027-02-18")
		scenarios = {s.id: s for s in eval_nl_loop.get_scenarios(manifest=manifest, profile="eval_standard")}
		sc_s23 = scenarios["S23_reschedule_and_confirm_batch"]
		sc_s07 = scenarios["S07_plate_search_deferred"]

		client = MagicMock()
		client.get_document.side_effect = IsmApiError("500 Internal Server Error")

		# Single scenario call returns db_verified=False with db_api_error instead of raising
		res = eval_nl_loop.verify_scenario_db(
			client, sc_s23, {"id": sc_s23.id, "final_answer": "done", "commands_run": []}, target_date="2027-02-18", manifest=manifest
		)
		self.assertFalse(res["db_verified"])
		self.assertTrue(any("db_api_error: 500 Internal Server Error" in f for f in res["failures"]))

		# Batch scoring continues past IsmApiError to score subsequent scenarios
		raw_entries = [
			{"id": sc_s23.id, "final_answer": "done", "commands_run": []},
			{
				"id": sc_s07.id,
				"final_answer": "Liam Model 3 has a safety hazard deferred fore link item ($780).",
				"commands_run": [],
			},
		]
		report = eval_nl_loop.score_round(
			client=client,
			round_num=1,
			raw_entries=raw_entries,
			target_date="2027-02-18",
			skip_db=False,
			manifest=manifest,
			profile="eval_standard",
		)
		by_id = {s["id"]: s for s in report["results"]}
		self.assertFalse(by_id[sc_s23.id]["db_verification"]["db_verified"])
		self.assertTrue(by_id[sc_s07.id]["db_verification"]["db_verified"])

	# --- CH-459: _resolve_target_date narrows exception handling and logs warning ---

	def test_resolve_target_date_handles_expected_errors_with_warning_and_fallback(self) -> None:
		from datetime import date, timedelta

		expected_tomorrow = (date.today() + timedelta(days=1)).isoformat()

		# Expected errors log a warning and fall back to local tomorrow
		for side_effect_or_return in (
			{"side_effect": IsmApiError("503 Service Unavailable")},
			{"return_value": {"data": {"date": "2027-02-30"}}},
			{"return_value": {"data": None}},
		):
			client = MagicMock()
			if "side_effect" in side_effect_or_return:
				client.get_shop_floor_status.side_effect = side_effect_or_return["side_effect"]
			else:
				client.get_shop_floor_status.return_value = side_effect_or_return["return_value"]

			with self.assertLogs(eval_nl_loop.__name__, level="WARNING") as cm:
				resolved = eval_nl_loop._resolve_target_date(client)
			self.assertEqual(resolved, expected_tomorrow)
			self.assertTrue(any("Failed to resolve target_date" in msg for msg in cm.output))

		# Unexpected programming errors must propagate instead of being swallowed
		bad_client = MagicMock()
		bad_client.get_shop_floor_status.side_effect = RuntimeError("unexpected bug")
		with self.assertRaises(RuntimeError):
			eval_nl_loop._resolve_target_date(bad_client)

		# Valid server date and manifest metadata still work as expected
		ok_client = MagicMock()
		ok_client.get_shop_floor_status.return_value = {"data": {"date": "2027-02-17"}}
		self.assertEqual(eval_nl_loop._resolve_target_date(ok_client), "2027-02-18")
		self.assertEqual(
			eval_nl_loop._resolve_target_date(bad_client, manifest={"metadata": {"target_date": "2027-03-01"}}),
			"2027-03-01",
		)

	# --- CH-1048: _collect_scenario_db_checks merges profile defaults when manifest lacks them ---

	def test_verify_and_score_round_merge_crunch_defaults_with_eval_manifest_profile_all(self) -> None:
		eval_manifest = sim_runner.default_offline_eval_manifest(target_date="2027-02-18")
		crunch_defaults = sim_runner.default_offline_crunch_manifest(target_date="2027-02-18")
		expected_hv1_ro = crunch_defaults["ros"]["crunch_hv_1"]

		c05 = next(s for s in eval_nl_loop.get_scenarios(manifest=eval_manifest, profile="all") if s.id == "C05_floor_supplement_over_tolerance")
		client = MagicMock()
		client.get_document.return_value = {
			"name": expected_hv1_ro,
			"services": [{"service_title": "Corroded HV Ground Strap Replacement"}],
		}

		res = eval_nl_loop.verify_scenario_db(
			client,
			c05,
			{"id": c05.id, "final_answer": "Added supplement.", "commands_run": []},
			target_date="2027-02-18",
			manifest=eval_manifest,
		)
		self.assertTrue(res["db_verified"], res)
		client.get_document.assert_called_with("Repair Order", expected_hv1_ro)

		report = eval_nl_loop.score_round(
			client=client,
			round_num=1,
			raw_entries=[{"id": c05.id, "final_answer": "Added supplement.", "commands_run": []}],
			target_date="2027-02-18",
			skip_db=False,
			manifest=eval_manifest,
			profile="all",
		)
		self.assertEqual(report["kpis"]["scenarios_total"], 1)
		self.assertTrue(report["results"][0]["db_verification"]["db_verified"])

	# --- CH-1049: score_round and main() forward skill, wave, ids, and relative_dates ---

	def test_score_round_and_main_forward_filter_flags(self) -> None:
		import json
		import tempfile
		from pathlib import Path

		manifest = sim_runner.default_offline_eval_manifest(target_date="2027-02-18")
		all_sc = eval_nl_loop.get_scenarios(manifest=manifest, profile="all")
		s01 = next(s for s in all_sc if s.id == "S01_shop_status_relative")
		s07 = next(s for s in all_sc if s.id == "S07_plate_search_deferred")

		raw_entries = [
			{"id": s01.id, "final_answer": "ok", "commands_run": []},
			{"id": s07.id, "final_answer": "ok", "commands_run": []},
		]

		filtered = eval_nl_loop.score_round(
			client=None,
			round_num=1,
			raw_entries=raw_entries,
			target_date="2027-02-18",
			skip_db=True,
			manifest=manifest,
			profile="eval_standard",
			skill=s01.persona,
			wave=s01.wave,
			ids=[s01.id],
			relative_dates=True,
		)
		self.assertEqual([r["id"] for r in filtered["results"]], [s01.id])
		self.assertIn("tomorrow", filtered["results"][0]["nl_prompt"].lower())

		with tempfile.TemporaryDirectory() as tmp:
			in_path = Path(tmp) / "raw.json"
			out_path = Path(tmp) / "out.json"
			in_path.write_text(json.dumps(raw_entries), encoding="utf-8")

			rc = eval_nl_loop.main([
				"score",
				"--round",
				"2",
				"--input",
				str(in_path),
				"--output",
				str(out_path),
				"--target-date",
				"2027-02-18",
				"--skip-db",
				"--profile",
				"eval_standard",
				"--skill",
				s01.persona,
				"--wave",
				str(s01.wave),
				"--ids",
				s01.id,
				"--relative-dates",
			])
			self.assertEqual(rc, 0)
			saved = json.loads(out_path.read_text(encoding="utf-8"))
			self.assertEqual([r["id"] for r in saved["results"]], [s01.id])
			self.assertIn("tomorrow", saved["results"][0]["nl_prompt"].lower())


if __name__ == "__main__":
	unittest.main()
