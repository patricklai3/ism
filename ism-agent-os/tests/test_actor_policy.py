"""Unit tests for Paperclip actor allowlists, autonomy guardrails, Context Firewall, and per-actor config."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.actor_policy import (
	ActorBoundaryError,
	ContextFirewallError,
	enforce_actor_allowlist,
	evaluate_autonomy_gate,
	load_autonomy_policy,
	normalize_actor_role,
	validate_context_firewall_payload,
)
from tools.cli import _build_parser
from tools.config import IsmConfig


class TestActorPolicy(unittest.TestCase):
	def setUp(self) -> None:
		self.parser = _build_parser()
		self.policy = load_autonomy_policy()

	def test_normalize_pooled_worker_roles(self) -> None:
		self.assertEqual(normalize_actor_role("car-worker-1"), "car-worker")
		self.assertEqual(normalize_actor_role("CAR_WORKER_3"), "car-worker")
		self.assertEqual(normalize_actor_role("billing-actor"), "billing-actor")

	def test_intake_router_is_strictly_read_only(self) -> None:
		ok_ns = self.parser.parse_args(["search-vehicles", "--query", "EV-402"])
		enforce_actor_allowlist("intake-router", ok_ns, self.policy)

		bad_ns = self.parser.parse_args([
			"quote",
			"--customer",
			"Rob",
			"--vehicle",
			"VEH-1",
			"--odometer-in",
			"48000",
			"--notes",
			"Noise",
		])
		with self.assertRaises(ActorBoundaryError) as ctx:
			enforce_actor_allowlist("intake-router", bad_ns, self.policy)
		self.assertEqual(ctx.exception.delegate_to, "car-worker")

	def test_car_worker_boundaries_and_delegation_hints(self) -> None:
		# Allowed RO-scoped writes
		for argv in (
			["quote", "--customer", "Rob", "--vehicle", "V1", "--odometer-in", "100", "--notes", "Diag"],
			["job-status", "--repair-order", "RO-1", "--action", "start"],
			["job-status", "--repair-order", "RO-1", "--action", "complete", "--odometer-out", "105"],
		):
			ns = self.parser.parse_args(argv)
			allowed, reason = evaluate_autonomy_gate("car-worker-2", ns, policy=self.policy)
			self.assertTrue(allowed, f"Expected allow for {argv}: {reason}")

		# Disallowed cross-resource writes must delegate cleanly
		expected_delegations = [
			(["book", "--date", "2026-12-02", "--time", "09:00:00", "--repair-order", "RO-1"], "capacity-actor"),
			(["record-capability", "--resource-type", "technician", "--resource", "EMP-1", "--capability", "Alignment"], "capacity-actor"),
			(["job-status", "--repair-order", "RO-1", "--action", "hold"], "capacity-actor"),
			(["procure", "--parts-json", '[{"item_code":"P1","qty":1,"supplier":"OEM","unit_cost":80}]'], "parts-actor"),
			(["checkout", "--repair-order", "RO-1", "--payment-method", "Card", "--odometer-out", "105", "--confirm"], "billing-actor"),
			(["send-approval", "--repair-order", "RO-1", "--medium", "link"], "comms-actor"),
		]
		for argv, expected_target in expected_delegations:
			ns = self.parser.parse_args(argv)
			with self.assertRaises(ActorBoundaryError) as ctx:
				enforce_actor_allowlist("car-worker-1", ns, self.policy)
			self.assertEqual(ctx.exception.delegate_to, expected_target, f"Bad delegation for {argv}")

	def test_singleton_roles_and_dev_uncapped_autonomy(self) -> None:
		# Dev default has no monetary caps -> large PO and checkout auto-execute
		po_ns = self.parser.parse_args([
			"procure",
			"--parts-json",
			'[{"item_code":"BAT-1","qty":1,"supplier":"Tesla","unit_cost":4500}]',
		])
		allowed, reason = evaluate_autonomy_gate("parts-actor", po_ns, policy=self.policy)
		self.assertTrue(allowed, reason)

		# When a cap is configured (prod cutover), policy cleanly gates above-cap POs
		capped_policy = json.loads(json.dumps(self.policy))
		capped_policy["thresholds"]["max_auto_po_cad"] = 500.0
		allowed_capped, reason_capped = evaluate_autonomy_gate("parts-actor", po_ns, policy=capped_policy)
		self.assertFalse(allowed_capped)
		self.assertIn("max_auto_po_cad", reason_capped or "")

		# Shadow mode gates live writes
		allowed_shadow, reason_shadow = evaluate_autonomy_gate(
			"parts-actor",
			po_ns,
			policy=self.policy,
			mode_override="shadow",
		)
		self.assertFalse(allowed_shadow)
		self.assertIn("shadow", (reason_shadow or "").lower())

	def test_autonomy_gate_split_tender_procure_payment_and_fail_closed(self) -> None:
		capped = json.loads(json.dumps(self.policy))
		capped["thresholds"]["max_auto_po_cad"] = 500.0
		capped["thresholds"]["max_auto_payment_cad"] = 500.0

		# 1. checkout --payments sums split-tender amounts
		split_under = self.parser.parse_args([
			"checkout",
			"--repair-order",
			"RO-10",
			"--payments",
			json.dumps([{"payment_method": "Visa", "amount": 200}, {"payment_method": "Cash", "amount": 250}]),
			"--odometer-out",
			"50000",
			"--confirm",
		])
		self.assertEqual(evaluate_autonomy_gate("billing-actor", split_under, policy=capped), (True, None))

		split_over = self.parser.parse_args([
			"checkout",
			"--repair-order",
			"RO-10",
			"--payments",
			json.dumps([{"payment_method": "Visa", "amount": 300}, {"payment_method": "Cash", "amount": 250}]),
			"--odometer-out",
			"50000",
			"--confirm",
		])
		allowed, reason = evaluate_autonomy_gate("billing-actor", split_over, policy=capped)
		self.assertFalse(allowed)
		self.assertIn("max_auto_payment_cad", reason or "")

		# 2. checkout without explicit paid_amount/payments fails CLOSED when capped, allowed when uncapped
		chk_implicit = self.parser.parse_args([
			"checkout",
			"--repair-order",
			"RO-10",
			"--payment-method",
			"Card",
			"--odometer-out",
			"50000",
			"--confirm",
		])
		self.assertEqual(evaluate_autonomy_gate("billing-actor", chk_implicit, policy=self.policy), (True, None))
		allowed_imp, reason_imp = evaluate_autonomy_gate("billing-actor", chk_implicit, policy=capped)
		self.assertFalse(allowed_imp)
		self.assertIn("max_auto_payment_cad", reason_imp or "")

		# 3. procure --payment-method / --paid-amount checked against max_auto_payment_cad
		proc_pay_ok = self.parser.parse_args([
			"procure",
			"--parts-json",
			json.dumps([{"item_code": "P1", "qty": 1, "supplier": "S1", "unit_cost": 150}]),
			"--payment-method",
			"Credit Card",
			"--paid-amount",
			"169.5",
		])
		self.assertEqual(evaluate_autonomy_gate("parts-actor", proc_pay_ok, policy=capped), (True, None))

		proc_pay_over = self.parser.parse_args([
			"procure",
			"--parts-json",
			json.dumps([{"item_code": "P1", "qty": 1, "supplier": "S1", "unit_cost": 400}]),
			"--payment-method",
			"Credit Card",
			"--paid-amount",
			"550",
		])
		allowed_po_pay, reason_po_pay = evaluate_autonomy_gate("parts-actor", proc_pay_over, policy=capped)
		self.assertFalse(allowed_po_pay)
		self.assertIn("max_auto_payment_cad", reason_po_pay or "")

		proc_pay_implicit = self.parser.parse_args([
			"procure",
			"--parts-json",
			json.dumps([{"item_code": "P1", "qty": 1, "supplier": "S1", "unit_cost": 150}]),
			"--payment-method",
			"Credit Card",
		])
		allowed_po_imp, reason_po_imp = evaluate_autonomy_gate("parts-actor", proc_pay_implicit, policy=capped)
		self.assertFalse(allowed_po_imp)
		self.assertIn("max_auto_payment_cad", reason_po_imp or "")

		# 4. Malformed / bool / missing-cost / non-finite numeric fields never raise and fail CLOSED under caps
		bad_parts_payloads = [
			'[{"item_code":"P1","qty":"bad","unit_cost":50}]',
			'[{"item_code":"P1","qty":true,"unit_cost":50}]',
			'[{"item_code":"P1","qty":1,"unit_cost":50},{"item_code":"P2","qty":1}]',
			'[{"item_code":"P1","qty":1,"unit_cost":-10}]',
		]
		for raw_parts in bad_parts_payloads:
			bad_ns = self.parser.parse_args(["procure", "--parts-json", raw_parts])
			allowed_bad, reason_bad = evaluate_autonomy_gate("parts-actor", bad_ns, policy=capped)
			self.assertFalse(allowed_bad, f"Expected fail-closed for {raw_parts}")
			self.assertIn("max_auto_po_cad", reason_bad or "")

		# 5. NaN / Inf / bool amounts fail CLOSED under payment cap
		for bad_amt in (float("nan"), float("inf"), True, -5.0):
			ns_dep = argparse.Namespace(command="deposit", repair_order="RO-1", amount=bad_amt, payment_method="Cash")
			allowed_dep, reason_dep = evaluate_autonomy_gate("billing-actor", ns_dep, policy=capped)
			self.assertFalse(allowed_dep, f"Expected fail-closed for deposit amount={bad_amt!r}")
			self.assertIn("max_auto_payment_cad", reason_dep or "")

	def test_comms_context_firewall_blocks_internal_leakage(self) -> None:
		clean_payload = {
			"vehicle": "2022 Pearl White Model 3 (EV-402)",
			"services": ["Brake Fluid Flush"],
			"total_cad": 185.0,
			"portal_url": "https://shop.example/portal?token=abc",
		}
		self.assertEqual(validate_context_firewall_payload(clean_payload, self.policy), [])

		leaky_payload = {
			"vehicle": "2022 Pearl White Model 3 (EV-402)",
			"supplier_cost": 42.0,
			"message": "Your Tesla OEM part has a 15-minute leeway arrival buffer.",
		}
		violations = validate_context_firewall_payload(leaky_payload, self.policy)
		self.assertGreaterEqual(len(violations), 2)

		bad_call_ns = self.parser.parse_args([
			"call-method",
			"--method",
			"ism.api.sms.dispatch_sms",
			"--args-json",
			json.dumps(leaky_payload),
		])
		with self.assertRaises(ContextFirewallError):
			evaluate_autonomy_gate("comms-actor", bad_call_ns, policy=self.policy)

		# Non-allowlisted Frappe method is blocked for comms-actor
		disallowed_method_ns = self.parser.parse_args([
			"call-method",
			"--method",
			"ism.api.parts_procurement.create_po",
			"--args-json",
			"{}",
		])
		with self.assertRaises(ActorBoundaryError):
			enforce_actor_allowlist("comms-actor", disallowed_method_ns, self.policy)

	def test_per_actor_frappe_credentials_resolution(self) -> None:
		with tempfile.TemporaryDirectory() as tmp:
			env_file = Path(tmp) / ".env.paperclip"
			env_file.write_text(
				"FRAPPE_URL=http://localhost:8000\nFRAPPE_API_KEY=fallback_key\nFRAPPE_API_SECRET=fallback_sec\nFRAPPE_API_KEY_BILLING_ACTOR=billing_key\nFRAPPE_API_SECRET_BILLING_ACTOR=billing_sec\nFRAPPE_API_KEY_CAR_WORKER=car_key\nFRAPPE_API_SECRET_CAR_WORKER=car_sec"
				+ "\n",
				encoding="utf-8",
			)
			clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("FRAPPE_", "ISM_"))}
			with patch.dict(os.environ, clean_env, clear=True):
				cfg_billing = IsmConfig.from_env(env_path=env_file, actor_role="billing-actor")
				self.assertEqual(cfg_billing.api_key, "billing_key")
				self.assertEqual(cfg_billing.api_secret, "billing_sec")

				cfg_car = IsmConfig.from_env(env_path=env_file, actor_role="car-worker-3")
				self.assertEqual(cfg_car.api_key, "car_key")
				self.assertEqual(cfg_car.api_secret, "car_sec")

				cfg_fallback = IsmConfig.from_env(env_path=env_file, actor_role="comms-actor")
				self.assertEqual(cfg_fallback.api_key, "fallback_key")
				self.assertEqual(cfg_fallback.api_secret, "fallback_sec")


if __name__ == "__main__":
	unittest.main()
