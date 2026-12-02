"""Role-scoped CLI allowlists, autonomy guardrails, and Context Firewall enforcement for Paperclip actors."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .cli_parsing import _parse_json_opt
from .cli_validation import READ_ONLY_COMMANDS

_DEFAULT_POLICY_PATH = Path(__file__).resolve().parent.parent / "rules" / "autonomy_policy.json"
_POOLED_SUFFIX_RE = re.compile(r"-\d+$")
_SHADOW_SAFE_COMMANDS = frozenset({"resolve-action", "create-action"})


class ActorBoundaryError(ValueError):
	"""Raised when a Paperclip actor attempts a CLI command outside its role boundary."""

	def __init__(
		self,
		actor_role: str,
		command: str,
		delegate_to: str | None = None,
		message: str | None = None,
	) -> None:
		self.actor_role = actor_role
		self.command = command
		self.delegate_to = delegate_to
		if message is None:
			if delegate_to:
				message = (
					f"Actor '{actor_role}' is not permitted to execute '{command}'. "
					f"Delegate via a Paperclip sub-issue to '{delegate_to}'."
				)
			else:
				message = f"Actor '{actor_role}' is not permitted to execute '{command}'."
		super().__init__(message)

	def to_payload(self) -> dict[str, Any]:
		payload: dict[str, Any] = {
			"success": False,
			"error": "actor_boundary_violation",
			"actor_role": self.actor_role,
			"command": self.command,
			"message": str(self),
		}
		if self.delegate_to:
			payload["delegate_to"] = self.delegate_to
		return payload


class ContextFirewallError(ValueError):
	"""Raised when customer-facing comms payloads leak forbidden internal metadata."""

	def __init__(self, violations: list[str]) -> None:
		self.violations = list(violations)
		super().__init__(
			"Context Firewall violation — customer-facing payload contains forbidden internal data: "
			+ "; ".join(self.violations)
		)

	def to_payload(self) -> dict[str, Any]:
		return {
			"success": False,
			"error": "context_firewall_violation",
			"violations": self.violations,
			"message": str(self),
		}


def normalize_actor_role(raw_role: str | None) -> str:
	"""Normalize a Paperclip actor role (e.g. 'car-worker-2' -> 'car-worker')."""
	cleaned = str(raw_role or "").strip().lower().replace("_", "-")
	if not cleaned:
		return ""
	return _POOLED_SUFFIX_RE.sub("", cleaned)


def get_active_actor_role(environ: Mapping[str, str] | None = None) -> str:
	"""Return the normalized ISM_ACTOR_ROLE from environment, or '' if interactive."""
	env = os.environ if environ is None else environ
	return normalize_actor_role(env.get("ISM_ACTOR_ROLE"))


def is_paperclip_actor_env(environ: Mapping[str, str] | None = None) -> bool:
	"""Return True iff the process environment represents a Paperclip actor run."""
	env = os.environ if environ is None else environ
	role = get_active_actor_role(env)
	if not role:
		return False
	return bool(
		str(env.get("PAPERCLIP_RUN_ID") or "").strip()
		or str(env.get("PAPERCLIP_AGENT_ID") or "").strip()
		or str(env.get("PAPERCLIP_COMPANY_ID") or "").strip()
	)


def load_autonomy_policy(policy_path: str | Path | None = None) -> dict[str, Any]:
	"""Load autonomy_policy.json from explicit path, ISM_AUTONOMY_POLICY_PATH, or default rules/."""
	raw_path = policy_path or os.environ.get("ISM_AUTONOMY_POLICY_PATH", "").strip()
	path = Path(raw_path).expanduser().resolve() if raw_path else _DEFAULT_POLICY_PATH
	data = json.loads(path.read_text(encoding="utf-8"))
	if not isinstance(data, dict):
		raise TypeError(f"Expected JSON object in autonomy policy: {path}")
	return data


def _resolve_delegation_target(cmd: str, ns: argparse.Namespace, policy: Mapping[str, Any]) -> str | None:
	delegation = policy.get("command_delegation") or {}
	if cmd == "job-status":
		action = str(getattr(ns, "action", "") or "").strip().lower()
		if action and f"job-status:{action}" in delegation:
			return str(delegation[f"job-status:{action}"])
	target = delegation.get(cmd)
	return str(target) if target else None


def enforce_actor_allowlist(
	actor_role: str,
	ns: argparse.Namespace,
	policy: Mapping[str, Any] | None = None,
) -> None:
	"""Verify that ``actor_role`` is permitted to run parsed CLI command ``ns``."""
	norm_role = normalize_actor_role(actor_role)
	if not norm_role:
		return
	cfg = policy if policy is not None else load_autonomy_policy()
	actors = cfg.get("actors") or {}
	actor_spec = actors.get(norm_role)
	if not isinstance(actor_spec, Mapping):
		raise ActorBoundaryError(
			norm_role,
			str(getattr(ns, "command", "") or ""),
			message=f"Unknown ISM_ACTOR_ROLE '{norm_role}'. Check rules/autonomy_policy.json.",
		)

	cmd = str(getattr(ns, "command", "") or "").strip()
	if not cmd:
		return

	allowed = set(actor_spec.get("allowed_commands") or [])
	if cmd not in allowed:
		raise ActorBoundaryError(
			norm_role,
			cmd,
			delegate_to=_resolve_delegation_target(cmd, ns, cfg),
		)

	constraints = (actor_spec.get("command_constraints") or {}).get(cmd) or {}
	if not isinstance(constraints, Mapping):
		return

	if "action" in constraints:
		allowed_actions = {str(a).strip().lower() for a in (constraints.get("action") or [])}
		actual_action = str(getattr(ns, "action", "") or "").strip().lower()
		if actual_action not in allowed_actions:
			raise ActorBoundaryError(
				norm_role,
				f"{cmd} --action {actual_action or '<missing>'}",
				delegate_to=_resolve_delegation_target(cmd, ns, cfg),
			)

	if "method_prefixes" in constraints:
		prefixes = tuple(str(p) for p in (constraints.get("method_prefixes") or []))
		method = str(getattr(ns, "method", "") or "").strip()
		if not method or not any(method.startswith(prefix) for prefix in prefixes):
			raise ActorBoundaryError(
				norm_role,
				f"{cmd} {method or '<missing>'}",
				message=(
					f"Actor '{norm_role}' may only invoke allowlisted methods "
					f"({', '.join(prefixes)}); got '{method}'."
				),
			)


def validate_context_firewall_payload(
	payload: Any,
	policy: Mapping[str, Any] | None = None,
) -> list[str]:
	"""Return a list of Context Firewall violations found in a customer-facing payload or string."""
	cfg = policy if policy is not None else load_autonomy_policy()
	fw = cfg.get("context_firewall") or {}
	forbidden_keys = {str(k).strip().lower() for k in (fw.get("forbidden_keys") or [])}
	forbidden_phrases = [str(p).strip().lower() for p in (fw.get("forbidden_phrases") or []) if str(p).strip()]
	violations: list[str] = []

	def _scan(node: Any, path: str = "$") -> None:
		if isinstance(node, Mapping):
			for k, v in node.items():
				k_str = str(k)
				if k_str.strip().lower() in forbidden_keys:
					violations.append(f"forbidden key '{path}.{k_str}'")
				_scan(v, f"{path}.{k_str}")
		elif isinstance(node, (list, tuple)):
			for idx, item in enumerate(node):
				_scan(item, f"{path}[{idx}]")
		elif isinstance(node, str):
			lowered = node.lower()
			for phrase in forbidden_phrases:
				if phrase in lowered:
					violations.append(f"forbidden phrase '{phrase}' in {path}")

	_scan(payload)
	return violations


def enforce_comms_context_firewall(
	actor_role: str,
	ns: argparse.Namespace,
	policy: Mapping[str, Any] | None = None,
) -> None:
	"""Validate customer-facing arguments for comms-actor against the Context Firewall."""
	if normalize_actor_role(actor_role) != "comms-actor":
		return
	cmd = str(getattr(ns, "command", "") or "").strip()
	if cmd not in ("send-approval", "call-method"):
		return
	raw_args_json = getattr(ns, "args_json", None)
	if raw_args_json:
		parsed = _parse_json_opt(raw_args_json)
		violations = validate_context_firewall_payload(parsed, policy=policy)
		if violations:
			raise ContextFirewallError(violations)


def _parse_finite_float(val: Any) -> float | None:
	"""Parse a non-boolean finite float, returning None on invalid or non-finite input."""
	if val is None or isinstance(val, bool):
		return None
	try:
		parsed = float(val)
	except (TypeError, ValueError):
		return None
	if not math.isfinite(parsed):
		return None
	return parsed


def _estimate_checkout_payments_cad(raw_payments: Any) -> float | None:
	"""Sum split-tender CAD amounts from ``checkout --payments`` JSON array."""
	if isinstance(raw_payments, list):
		payments: Any = raw_payments
	else:
		try:
			payments = _parse_json_opt(raw_payments, expected_type=list)
		except (OSError, ValueError, TypeError, json.JSONDecodeError):
			return None
	if not isinstance(payments, list) or not payments:
		return None
	total = 0.0
	for entry in payments:
		if not isinstance(entry, Mapping):
			return None
		amt = _parse_finite_float(entry.get("amount"))
		if amt is None or amt < 0:
			return None
		total += amt
		if not math.isfinite(total):
			return None
	return total


def _estimate_command_cad_amount(ns: argparse.Namespace) -> float | None:
	"""Extract an explicit CAD dollar total from procure / deposit / pay-purchase / checkout args."""
	cmd = str(getattr(ns, "command", "") or "").strip()
	if cmd == "deposit":
		amt = _parse_finite_float(getattr(ns, "amount", None))
		return amt if amt is not None and amt >= 0 else None
	if cmd == "pay-purchase":
		amt = _parse_finite_float(getattr(ns, "paid_amount", None))
		return amt if amt is not None and amt >= 0 else None
	if cmd == "checkout":
		raw_payments = getattr(ns, "payments", None)
		if raw_payments is not None and (isinstance(raw_payments, list) or str(raw_payments).strip()):
			return _estimate_checkout_payments_cad(raw_payments)
		amt = _parse_finite_float(getattr(ns, "paid_amount", None))
		return amt if amt is not None and amt >= 0 else None
	if cmd == "procure":
		raw_parts = getattr(ns, "parts_json", None)
		if not raw_parts:
			return None
		if isinstance(raw_parts, list):
			parts: Any = raw_parts
		else:
			try:
				parts = _parse_json_opt(raw_parts, expected_type=list)
			except (OSError, ValueError, TypeError, json.JSONDecodeError):
				return None
		if not isinstance(parts, list) or not parts:
			return None
		total = 0.0
		for row in parts:
			if not isinstance(row, Mapping):
				return None
			raw_qty = row.get("qty")
			qty = 1.0 if raw_qty is None else _parse_finite_float(raw_qty)
			if qty is None or qty < 0:
				return None
			raw_unit = row.get("unit_cost") if row.get("unit_cost") is not None else row.get("rate")
			unit = _parse_finite_float(raw_unit)
			if unit is None or unit < 0:
				return None
			total += qty * unit
			if not math.isfinite(total):
				return None
		return total
	return None


def evaluate_autonomy_gate(
	actor_role: str,
	ns: argparse.Namespace,
	*,
	policy: Mapping[str, Any] | None = None,
	mode_override: str | None = None,
) -> tuple[bool, str | None]:
	"""Return ``(allowed_to_auto_execute, escalation_reason)`` for a Paperclip actor write command."""
	norm_role = normalize_actor_role(actor_role)
	cmd = str(getattr(ns, "command", "") or "").strip()
	if not norm_role or not cmd or cmd in READ_ONLY_COMMANDS:
		return (True, None)

	cfg = policy if policy is not None else load_autonomy_policy()
	enforce_actor_allowlist(norm_role, ns, policy=cfg)
	enforce_comms_context_firewall(norm_role, ns, policy=cfg)

	mode = (
		str(mode_override or os.environ.get("ISM_AUTONOMY_MODE") or cfg.get("default_mode") or "autonomous")
		.strip()
		.lower()
	)
	if mode == "shadow" and cmd not in _SHADOW_SAFE_COMMANDS:
		return (
			False,
			f"ISM_AUTONOMY_MODE=shadow requires Paperclip Board approval before executing '{cmd}'.",
		)

	thresholds = cfg.get("thresholds") or {}

	if cmd == "adjust-stock" and bool(thresholds.get("gate_manual_stock_adjustments")):
		return (False, "Manual stock adjustment requires Paperclip Board approval by policy.")

	if cmd == "procure":
		max_po = thresholds.get("max_auto_po_cad")
		if max_po is not None:
			max_po_val = _parse_finite_float(max_po)
			amt = _estimate_command_cad_amount(ns)
			if max_po_val is None or amt is None:
				return (
					False,
					"Procurement total CAD could not be deterministically verified against max_auto_po_cad; requires Paperclip Board approval.",
				)
			if amt > max_po_val:
				return (
					False,
					f"Procurement total CAD ${amt:.2f} exceeds max_auto_po_cad (${max_po_val:.2f}).",
				)

		has_procure_payment = (
			bool(str(getattr(ns, "payment_method", "") or "").strip())
			or getattr(ns, "paid_amount", None) is not None
		)
		if has_procure_payment:
			max_pay = thresholds.get("max_auto_payment_cad")
			if max_pay is not None:
				max_pay_val = _parse_finite_float(max_pay)
				paid_amt = _parse_finite_float(getattr(ns, "paid_amount", None))
				if max_pay_val is None or paid_amt is None or paid_amt < 0:
					return (
						False,
						"Procurement payment total CAD could not be deterministically verified against max_auto_payment_cad; requires Paperclip Board approval.",
					)
				if paid_amt > max_pay_val:
					return (
						False,
						f"Payment total CAD ${paid_amt:.2f} exceeds max_auto_payment_cad (${max_pay_val:.2f}).",
					)

	if cmd in ("deposit", "pay-purchase", "checkout"):
		max_pay = thresholds.get("max_auto_payment_cad")
		if max_pay is not None:
			max_pay_val = _parse_finite_float(max_pay)
			amt = _estimate_command_cad_amount(ns)
			if max_pay_val is None or amt is None:
				return (
					False,
					f"Payment total CAD for '{cmd}' could not be deterministically verified against max_auto_payment_cad; requires Paperclip Board approval.",
				)
			if amt > max_pay_val:
				return (
					False,
					f"Payment total CAD ${amt:.2f} exceeds max_auto_payment_cad (${max_pay_val:.2f}).",
				)

	return (True, None)
