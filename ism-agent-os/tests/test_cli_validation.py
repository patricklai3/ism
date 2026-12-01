"""Focused unit tests for numeric and finiteness validation in tools.cli_validation."""

from __future__ import annotations

import argparse
import unittest

from tools.cli_validation import validate_write_command_args


class TestCliNumericValidation(unittest.TestCase):
	"""Verify boolean and non-finite numeric inputs are rejected in CLI validators."""

	def test_deposit_rejects_booleans_and_non_finite_amounts(self) -> None:
		invalid_amounts = (
			True,
			False,
			0,
			-10,
			"0",
			"-5.5",
			float("nan"),
			float("inf"),
			float("-inf"),
			"NaN",
			"Infinity",
			"-Infinity",
		)
		for bad_amount in invalid_amounts:
			with self.subTest(amount=bad_amount):
				ns = argparse.Namespace(
					command="deposit",
					repair_order="RO-100",
					amount=bad_amount,
				)
				errs = validate_write_command_args(ns)
				self.assertTrue(
					any("--amount" in e for e in errs),
					f"Expected --amount error for {bad_amount!r}, got {errs}",
				)

	def test_deposit_accepts_positive_finite_amounts_and_step_refs(self) -> None:
		for good_amount in (1, 150.5, "25", "0.01"):
			with self.subTest(amount=good_amount):
				ns = argparse.Namespace(
					command="deposit",
					repair_order="RO-100",
					amount=good_amount,
				)
				self.assertEqual(validate_write_command_args(ns), [])

		ns_step = argparse.Namespace(
			command="deposit",
			repair_order="RO-100",
			amount="@step0.data.amount",
		)
		self.assertEqual(validate_write_command_args(ns_step, allow_step_refs=True), [])

	def test_move_stock_rejects_booleans_and_non_finite_qty(self) -> None:
		invalid_qtys = (
			True,
			False,
			0,
			-1,
			"0",
			"-2",
			float("nan"),
			float("inf"),
			float("-inf"),
			"NaN",
			"Infinity",
			"-Infinity",
		)
		for bad_qty in invalid_qtys:
			with self.subTest(qty=bad_qty):
				ns = argparse.Namespace(
					command="move-stock",
					from_bin="RCV-01",
					to_bin="A2-03",
					item_code="P1",
					qty=bad_qty,
					items_json=None,
				)
				errs = validate_write_command_args(ns)
				self.assertTrue(
					any("--qty" in e for e in errs),
					f"Expected --qty error for {bad_qty!r}, got {errs}",
				)

	def test_move_stock_accepts_positive_finite_qty_and_step_refs(self) -> None:
		for good_qty in (1, 2.5, "3", "0.5"):
			with self.subTest(qty=good_qty):
				ns = argparse.Namespace(
					command="move-stock",
					from_bin="RCV-01",
					to_bin="A2-03",
					item_code="P1",
					qty=good_qty,
					items_json=None,
				)
				self.assertEqual(validate_write_command_args(ns), [])

		ns_step = argparse.Namespace(
			command="move-stock",
			from_bin="RCV-01",
			to_bin="A2-03",
			item_code="P1",
			qty="@step0.data.qty",
			items_json=None,
		)
		self.assertEqual(validate_write_command_args(ns_step, allow_step_refs=True), [])

	def test_non_negative_int_and_score_reject_booleans_and_non_finite(self) -> None:
		for bad_val in (True, False, -1, float("nan"), float("inf"), "NaN", "Infinity"):
			with self.subTest(odometer_out=bad_val):
				ns_job = argparse.Namespace(
					command="job-status",
					repair_order="RO-100",
					action="complete",
					odometer_out=bad_val,
				)
				errs = validate_write_command_args(ns_job)
				self.assertTrue(
					any("--odometer-out" in e for e in errs),
					f"Expected --odometer-out error for {bad_val!r}, got {errs}",
				)

			with self.subTest(score=bad_val):
				ns_score = argparse.Namespace(
					command="publish-score",
					metric="quality",
					score=bad_val,
					verdict="PASS",
				)
				errs = validate_write_command_args(ns_score)
				if bad_val is False:
					self.assertIn("--score", errs)
				else:
					self.assertTrue(
						any("--score" in e for e in errs),
						f"Expected --score error for {bad_val!r}, got {errs}",
					)


if __name__ == "__main__":
	unittest.main()
