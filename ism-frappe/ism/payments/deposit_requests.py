# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Manual deposit request lifecycle, Desk state projection, and payment ledger queries."""

from __future__ import annotations

import json
import uuid
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime

from ism.payments.contracts import (
	DEPOSIT_REQ_CANCELLED,
	DEPOSIT_REQ_NONE,
	DEPOSIT_REQ_PAID,
	DEPOSIT_REQ_REQUESTED,
	INTENT_INVOICE_BALANCE,
	INTENT_MANUAL_DEPOSIT,
	SQUARE_CURRENCY,
	SQUARE_DEFAULT_MOP,
	SQUARE_ENV_DISABLED,
	STAFF_PAYMENT_ROLES,
	TX_STATUS_PARTIALLY_REFUNDED,
	TX_STATUS_POSTED,
	TX_STATUS_REFUNDED,
	TX_STATUS_REQUESTED,
	TX_STATUS_VOIDED,
	PaymentStateSummary,
	assert_cad_currency,
	cad_to_cents,
	cents_to_cad,
)

_CLOSED_RO_STATUSES = frozenset({"Billed / Paid", "Closed / Released", "Cancelled"})
_PAID_DEPOSIT_TX_STATUSES = frozenset({
	TX_STATUS_POSTED,
	TX_STATUS_PARTIALLY_REFUNDED,
	TX_STATUS_REFUNDED,
})


def parse_gateway_metadata(raw: Any) -> dict[str, Any]:
	"""Parse ISM Payment Transaction.gateway_metadata JSON safely into a dict."""
	if isinstance(raw, dict):
		return dict(raw)
	if isinstance(raw, str) and raw.strip():
		try:
			parsed = json.loads(raw)
			if isinstance(parsed, dict):
				return parsed
		except (ValueError, TypeError):
			pass
	return {}


def is_deposit_request_placeholder(row: dict[str, Any]) -> bool:
	"""Return True if an ISM Payment Transaction row is a synthetic deposit-request placeholder."""
	if row.get("status") == TX_STATUS_REQUESTED:
		return True
	meta = parse_gateway_metadata(row.get("gateway_metadata"))
	return bool(meta.get("is_deposit_request_placeholder"))


def find_active_deposit_request_tx(
	ro_name: str,
	*,
	for_update: bool = False,
) -> dict[str, Any] | None:
	"""Return the active Requested manual-deposit placeholder transaction for a Repair Order, if any."""
	if not ro_name:
		return None
	if for_update:
		rows = frappe.db.sql(
			"""
			SELECT name, status, amount, amount_cents, gateway_metadata, creation
			FROM `tabISM Payment Transaction`
			WHERE repair_order = %s
				AND payment_intent = %s
				AND status = %s
			ORDER BY creation DESC
			LIMIT 1
			FOR UPDATE
			""",
			(ro_name, INTENT_MANUAL_DEPOSIT, TX_STATUS_REQUESTED),
			as_dict=True,
		)
	else:
		rows = frappe.get_all(
			"ISM Payment Transaction",
			filters={
				"repair_order": ro_name,
				"payment_intent": INTENT_MANUAL_DEPOSIT,
				"status": TX_STATUS_REQUESTED,
			},
			fields=["name", "status", "amount", "amount_cents", "gateway_metadata", "creation"],
			order_by="creation desc",
			limit=1,
			ignore_permissions=True,
		)
	return dict(rows[0]) if rows else None


def _derive_deposit_request_projection(tx_rows: list[dict[str, Any]]) -> dict[str, Any]:
	"""Derive canonical deposit_request summary dict from ISM Payment Transaction rows."""
	manual_rows = [row for row in tx_rows if row.get("payment_intent") == INTENT_MANUAL_DEPOSIT]

	# 1. Active pending deposit request takes highest priority
	for row in manual_rows:
		if row.get("status") == TX_STATUS_REQUESTED:
			meta = parse_gateway_metadata(row.get("gateway_metadata"))
			dep_meta = meta.get("deposit_request") if isinstance(meta.get("deposit_request"), dict) else {}
			dep_amount = flt(row.get("amount"), 2)
			dep_cents = cint(row.get("amount_cents")) or (cad_to_cents(dep_amount) if dep_amount > 0 else 0)
			requested_at = dep_meta.get("requested_at") or (str(row["creation"]) if row.get("creation") else None)
			return {
				"status": DEPOSIT_REQ_REQUESTED,
				"amount": dep_amount,
				"amount_cents": dep_cents,
				"note": dep_meta.get("note"),
				"requested_at": str(requested_at) if requested_at else None,
				"paid_at": None,
				"transaction": None,
			}

	# 2. Latest posted/refunded manual deposit charge
	for row in manual_rows:
		if row.get("status") in _PAID_DEPOSIT_TX_STATUSES and not is_deposit_request_placeholder(row):
			meta = parse_gateway_metadata(row.get("gateway_metadata"))
			dep_meta = meta.get("deposit_request") if isinstance(meta.get("deposit_request"), dict) else {}
			dep_amount = flt(row.get("amount"), 2)
			dep_cents = cint(row.get("amount_cents")) or (cad_to_cents(dep_amount) if dep_amount > 0 else 0)
			paid_at = dep_meta.get("paid_at") or (str(row["posted_at"]) if row.get("posted_at") else None)
			requested_at = dep_meta.get("requested_at")
			return {
				"status": DEPOSIT_REQ_PAID,
				"amount": dep_amount,
				"amount_cents": dep_cents,
				"note": dep_meta.get("note"),
				"requested_at": str(requested_at) if requested_at else None,
				"paid_at": str(paid_at) if paid_at else None,
				"transaction": row.get("name"),
			}

	# 3. Latest cancelled deposit request placeholder
	for row in manual_rows:
		meta = parse_gateway_metadata(row.get("gateway_metadata"))
		dep_meta = meta.get("deposit_request") if isinstance(meta.get("deposit_request"), dict) else {}
		if meta.get("is_deposit_request_placeholder") and dep_meta.get("status") == DEPOSIT_REQ_CANCELLED:
			requested_at = dep_meta.get("requested_at") or (str(row["creation"]) if row.get("creation") else None)
			return {
				"status": DEPOSIT_REQ_CANCELLED,
				"amount": 0.0,
				"amount_cents": 0,
				"note": dep_meta.get("note"),
				"requested_at": str(requested_at) if requested_at else None,
				"paid_at": None,
				"transaction": None,
			}

	return {
		"status": DEPOSIT_REQ_NONE,
		"amount": 0.0,
		"amount_cents": 0,
		"note": None,
		"requested_at": None,
		"paid_at": None,
		"transaction": None,
	}


def _require_staff_payment_role() -> str:
	user = frappe.session.user or "Guest"
	if user == "Guest":
		frappe.throw(
			_("You do not have permission to manage Repair Order deposit requests."),
			frappe.PermissionError,
		)
	user_roles = set(frappe.get_roles(user))
	if not STAFF_PAYMENT_ROLES.intersection(user_roles):
		frappe.throw(
			_("You do not have permission to manage Repair Order deposit requests."),
			frappe.PermissionError,
		)
	return user


def _lock_repair_order(ro_name: str) -> dict[str, Any]:
	if not ro_name or not isinstance(ro_name, str):
		frappe.throw(_("Repair Order is required."), frappe.ValidationError)

	rows = frappe.db.sql(
		"""
		SELECT
			name, status, customer, company, currency, sales_invoice,
			grand_total, deposit_amount, paid_amount, outstanding_amount,
			payment_status
		FROM `tabRepair Order`
		WHERE name = %s
		FOR UPDATE
		""",
		(ro_name,),
		as_dict=True,
	)
	if not rows:
		frappe.throw(_("Repair Order {0} does not exist.").format(ro_name), frappe.DoesNotExistError)
	return rows[0]


def _has_in_flight_tx(
	ro_name: str,
	payment_intent: str | None = None,
	*,
	for_update: bool = False,
) -> bool:
	from ism.payments.erpnext_bridge import _find_blocking_payment_tx

	return bool(_find_blocking_payment_tx(ro_name, payment_intent, for_update=for_update))


def _is_online_payments_enabled(company: str | None) -> bool:
	env = frappe.db.get_single_value("ISM Settings", "square_environment") or SQUARE_ENV_DISABLED
	if env == SQUARE_ENV_DISABLED or not company:
		return False

	try:
		from ism.payments.erpnext_bridge import resolve_square_accounting_config

		resolve_square_accounting_config(company)
		return True
	except ImportError:
		pass
	except Exception:
		return False

	mop = frappe.db.get_single_value("ISM Settings", "square_mode_of_payment") or SQUARE_DEFAULT_MOP
	configured_account = frappe.db.get_single_value("ISM Settings", "square_bank_account")

	candidate_account = None
	if configured_account:
		acc_company = frappe.db.get_value("Account", configured_account, "company")
		if acc_company == company:
			candidate_account = configured_account

	if not candidate_account:
		candidate_account = frappe.db.get_value(
			"Mode of Payment Account",
			{"parent": mop, "company": company},
			"default_account",
		)

	if not candidate_account:
		return False

	acc = frappe.db.get_value(
		"Account",
		candidate_account,
		["company", "account_type", "account_currency", "is_group", "disabled"],
		as_dict=True,
	)
	if not acc:
		return False

	return (
		acc.get("company") == company
		and acc.get("account_type") == "Bank"
		and str(acc.get("account_currency") or "").upper() == SQUARE_CURRENCY
		and cint(acc.get("is_group")) == 0
		and cint(acc.get("disabled")) == 0
	)


def create_deposit_request(
	ro_name: str,
	amount: float | int | str,
	note: str | None = None,
) -> dict[str, Any]:
	"""Staff-only manual deposit request initiation backed by an ISM Payment Transaction (Requested)."""
	user = _require_staff_payment_role()
	ro = _lock_repair_order(ro_name)

	if ro.get("sales_invoice"):
		frappe.throw(
			_("Cannot request a manual deposit after a Sales Invoice is linked to this Repair Order."),
			frappe.ValidationError,
		)

	if ro.get("status") in _CLOSED_RO_STATUSES:
		frappe.throw(
			_("Cannot request a deposit on a Repair Order with status {0}.").format(ro.get("status")),
			frappe.ValidationError,
		)

	assert_cad_currency(ro.get("currency") or SQUARE_CURRENCY, context="Repair Order")

	amount_cents = cad_to_cents(amount)
	clean_amount = cents_to_cad(amount_cents)

	grand_total = flt(ro.get("grand_total"), 2)
	if grand_total > 0:
		grand_total_cents = cad_to_cents(grand_total)
		paid_amount = flt(ro.get("paid_amount"), 2)
		paid_cents = cad_to_cents(paid_amount) if paid_amount > 0 else 0
		remaining_cents = max(0, grand_total_cents - paid_cents)
		if remaining_cents == 0 or amount_cents > remaining_cents:
			frappe.throw(
				_("Requested deposit ({0} CAD) exceeds remaining Repair Order balance ({1} CAD).").format(
					clean_amount, cents_to_cad(remaining_cents)
				),
				frappe.ValidationError,
			)

	if _has_in_flight_tx(ro_name, payment_intent=INTENT_MANUAL_DEPOSIT, for_update=True):
		frappe.throw(
			_("An online deposit payment is already in progress for this Repair Order."),
			frappe.ValidationError,
		)

	clean_note = (str(note).strip()[:500] if note is not None else "") or None
	requested_at = now_datetime()
	env = frappe.db.get_single_value("ISM Settings", "square_environment") or SQUARE_ENV_DISABLED

	dep_meta = {
		"status": DEPOSIT_REQ_REQUESTED,
		"note": clean_note,
		"requested_by": user,
		"requested_at": str(requested_at),
		"paid_at": None,
	}

	existing_req = find_active_deposit_request_tx(ro_name, for_update=True)
	if existing_req:
		tx_doc = frappe.get_doc("ISM Payment Transaction", existing_req["name"])
		tx_doc.amount = clean_amount
		tx_doc.amount_cents = amount_cents
		tx_doc.square_environment = env
		tx_doc.initiated_by = user
		tx_doc.update_gateway_metadata({
			"is_deposit_request_placeholder": True,
			"deposit_request": dep_meta,
		})
		tx_doc.save(ignore_permissions=True)
	else:
		tx_doc = frappe.get_doc({
			"doctype": "ISM Payment Transaction",
			"repair_order": ro_name,
			"customer": ro.get("customer"),
			"company": ro.get("company"),
			"payment_intent": INTENT_MANUAL_DEPOSIT,
			"status": TX_STATUS_REQUESTED,
			"currency": SQUARE_CURRENCY,
			"amount": clean_amount,
			"amount_cents": amount_cents,
			"square_environment": env,
			"idempotency_key": f"depreq-{uuid.uuid4().hex}",
			"initiated_by": user,
			"gateway_metadata": json.dumps({
				"is_deposit_request_placeholder": True,
				"deposit_request": dep_meta,
			}),
		})
		tx_doc.insert(ignore_permissions=True)

	frappe.publish_realtime(
		"ism_payment_event",
		{
			"event": "deposit_request_created",
			"repair_order": ro_name,
			"status": DEPOSIT_REQ_REQUESTED,
			"amount": clean_amount,
			"amount_cents": amount_cents,
			"requested_by": user,
		},
		after_commit=True,
	)

	return get_ro_payment_state(ro_name)


def cancel_deposit_request(
	ro_name: str,
	reason: str | None = None,
) -> dict[str, Any]:
	"""Staff-only cancellation of an active ('Requested') manual deposit request."""
	user = _require_staff_payment_role()
	_lock_repair_order(ro_name)

	existing_req = find_active_deposit_request_tx(ro_name, for_update=True)
	if not existing_req:
		frappe.throw(
			_("No active deposit request to cancel on Repair Order {0}.").format(ro_name),
			frappe.ValidationError,
		)

	if _has_in_flight_tx(ro_name, payment_intent=INTENT_MANUAL_DEPOSIT, for_update=True):
		frappe.throw(
			_("Cannot cancel deposit request while an online deposit payment is in progress."),
			frappe.ValidationError,
		)

	clean_reason = (str(reason).strip()[:500] if reason is not None else "") or ""

	tx_doc = frappe.get_doc("ISM Payment Transaction", existing_req["name"])
	meta = tx_doc.get_gateway_metadata()
	dep_meta = meta.get("deposit_request") if isinstance(meta.get("deposit_request"), dict) else {}
	dep_meta["status"] = DEPOSIT_REQ_CANCELLED
	dep_meta["cancelled_by"] = user
	dep_meta["cancelled_at"] = str(now_datetime())
	if clean_reason:
		dep_meta["cancel_reason"] = clean_reason
	meta["is_deposit_request_placeholder"] = True
	meta["deposit_request"] = dep_meta
	tx_doc.status = TX_STATUS_VOIDED
	tx_doc.set_gateway_metadata(meta)
	tx_doc.save(ignore_permissions=True)

	comment_text = _("Online deposit request cancelled by {0}.").format(user)
	if clean_reason:
		comment_text = f"{comment_text} Reason: {clean_reason}"

	frappe.get_doc({
		"doctype": "Comment",
		"comment_type": "Comment",
		"reference_doctype": "Repair Order",
		"reference_name": ro_name,
		"content": comment_text,
	}).insert(ignore_permissions=True)

	frappe.publish_realtime(
		"ism_payment_event",
		{
			"event": "deposit_request_cancelled",
			"repair_order": ro_name,
			"status": DEPOSIT_REQ_CANCELLED,
			"reason": clean_reason or None,
			"cancelled_by": user,
		},
		after_commit=True,
	)

	return get_ro_payment_state(ro_name)


def get_ro_payment_state(ro_name: str) -> PaymentStateSummary:
	"""Canonical PaymentStateSummary projection (safe for both staff and Guest portal callers)."""
	if not ro_name or not isinstance(ro_name, str):
		frappe.throw(_("Repair Order is required."), frappe.ValidationError)

	ro = frappe.db.get_value(
		"Repair Order",
		ro_name,
		[
			"name",
			"status",
			"company",
			"currency",
			"sales_invoice",
			"payment_status",
			"grand_total",
			"deposit_amount",
			"paid_amount",
			"outstanding_amount",
		],
		as_dict=True,
	)
	if not ro:
		frappe.throw(_("Repair Order {0} does not exist.").format(ro_name), frappe.DoesNotExistError)

	si_name = ro.get("sales_invoice")
	invoice_submitted = False
	invoice_grand_total = 0.0
	invoice_outstanding_amount = 0.0

	if si_name:
		si = frappe.db.get_value(
			"Sales Invoice",
			si_name,
			["docstatus", "grand_total", "outstanding_amount"],
			as_dict=True,
		)
		if si and cint(si.get("docstatus")) == 1:
			invoice_submitted = True
			invoice_grand_total = flt(si.get("grand_total"), 2)
			invoice_outstanding_amount = max(0.0, flt(si.get("outstanding_amount"), 2))

	all_tx_rows = frappe.get_all(
		"ISM Payment Transaction",
		filters={"repair_order": ro_name},
		fields=[
			"name",
			"payment_intent",
			"status",
			"amount",
			"amount_cents",
			"card_brand",
			"card_last4",
			"square_receipt_url",
			"posted_at",
			"gateway_metadata",
			"creation",
		],
		order_by="creation desc",
		limit=50,
		ignore_permissions=True,
	)

	deposit_request = _derive_deposit_request_projection(all_tx_rows)
	dep_status = deposit_request["status"]
	dep_amount = flt(deposit_request["amount"], 2)
	dep_amount_cents = cint(deposit_request["amount_cents"])

	ro_status = ro.get("status")
	payable_intent: str | None = None
	payable_amount = 0.0
	payable_amount_cents = 0

	if ro_status != "Cancelled":
		if invoice_submitted and invoice_outstanding_amount > 0:
			payable_intent = INTENT_INVOICE_BALANCE
			payable_amount = invoice_outstanding_amount
			payable_amount_cents = cad_to_cents(payable_amount)
		elif (
			not si_name
			and ro_status not in _CLOSED_RO_STATUSES
			and dep_status == DEPOSIT_REQ_REQUESTED
			and dep_amount > 0
		):
			payable_intent = INTENT_MANUAL_DEPOSIT
			payable_amount = dep_amount
			payable_amount_cents = dep_amount_cents

	if ro_status == "Cancelled":
		portal_payment_badge = "No Payment Due"
	elif invoice_submitted:
		portal_payment_badge = "Balance Due" if invoice_outstanding_amount > 0 else "Paid in Full"
	elif payable_intent == INTENT_MANUAL_DEPOSIT:
		portal_payment_badge = "Manual Deposit Requested"
	elif (
		dep_status == DEPOSIT_REQ_PAID
		or flt(ro.get("deposit_amount")) > 0
		or flt(ro.get("paid_amount")) > 0
	):
		portal_payment_badge = "Deposit Paid"
	else:
		portal_payment_badge = "No Payment Due"

	has_in_flight_payment = _has_in_flight_tx(ro_name)

	charge_rows = [tx for tx in all_tx_rows if not is_deposit_request_placeholder(tx)][:20]
	transactions = [
		{
			"name": tx.get("name"),
			"payment_intent": tx.get("payment_intent"),
			"status": tx.get("status"),
			"amount": flt(tx.get("amount"), 2),
			"card_brand": tx.get("card_brand"),
			"card_last4": tx.get("card_last4"),
			"receipt_url": tx.get("square_receipt_url"),
			"posted_at": str(tx.get("posted_at")) if tx.get("posted_at") else None,
		}
		for tx in charge_rows
	]

	return PaymentStateSummary(
		repair_order=ro_name,
		currency=SQUARE_CURRENCY,
		payment_status=ro.get("payment_status") or "Unpaid",
		grand_total=flt(ro.get("grand_total"), 2),
		deposit_amount=flt(ro.get("deposit_amount"), 2),
		paid_amount=flt(ro.get("paid_amount"), 2),
		outstanding_amount=flt(ro.get("outstanding_amount"), 2),
		sales_invoice=si_name,
		invoice_submitted=invoice_submitted,
		invoice_grand_total=invoice_grand_total,
		invoice_outstanding_amount=invoice_outstanding_amount,
		deposit_request=deposit_request,
		payable_intent=payable_intent,
		payable_amount=payable_amount,
		payable_amount_cents=payable_amount_cents,
		has_in_flight_payment=has_in_flight_payment,
		portal_payment_badge=portal_payment_badge,
		online_payments_enabled=_is_online_payments_enabled(ro.get("company")),
		transactions=transactions,
	)


def list_ro_payment_transactions(ro_name: str) -> list[dict[str, Any]]:
	"""Staff-only detailed ledger list for Repair Order Desk / advisor review (excluding secrets)."""
	_require_staff_payment_role()

	if not ro_name or not isinstance(ro_name, str):
		frappe.throw(_("Repair Order is required."), frappe.ValidationError)
	if not frappe.db.exists("Repair Order", ro_name):
		frappe.throw(_("Repair Order {0} does not exist.").format(ro_name), frappe.DoesNotExistError)

	rows = frappe.get_all(
		"ISM Payment Transaction",
		filters={"repair_order": ro_name},
		fields=[
			"name",
			"repair_order",
			"sales_invoice",
			"customer",
			"company",
			"payment_intent",
			"status",
			"currency",
			"amount",
			"amount_cents",
			"refunded_amount",
			"square_environment",
			"idempotency_key",
			"square_payment_id",
			"square_receipt_url",
			"card_brand",
			"card_last4",
			"payment_entry",
			"posted_at",
			"erpnext_sync_status",
			"initiated_by",
			"error_message",
			"gateway_metadata",
			"creation",
			"modified",
		],
		order_by="creation desc",
		ignore_permissions=True,
	)

	results: list[dict[str, Any]] = []
	for row in rows:
		if is_deposit_request_placeholder(row):
			continue
		item = dict(row)
		meta = parse_gateway_metadata(item.pop("gateway_metadata", None))
		item["square_order_id"] = meta.get("square_order_id")
		item["square_location_id"] = meta.get("square_location_id")
		item["square_status"] = meta.get("square_status")
		item["square_receipt_number"] = meta.get("square_receipt_number")
		item["paid_to_account"] = meta.get("paid_to_account")
		item["last_webhook_event_id"] = meta.get("last_webhook_event_id")
		item["last_webhook_event_type"] = meta.get("last_webhook_event_type")
		results.append(item)
	return results
