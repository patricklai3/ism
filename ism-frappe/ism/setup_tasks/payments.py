# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

import frappe


def setup_default_modes_of_payment(only_if_missing: bool = False) -> None:
	"""Ensure the Debit / Interac Mode of Payment exists and has company default accounts wired."""
	if only_if_missing and frappe.db.exists("Mode of Payment", "Debit / Interac"):
		return

	if not frappe.db.exists("Mode of Payment", "Debit / Interac"):
		mop = frappe.get_doc({
			"doctype": "Mode of Payment",
			"mode_of_payment": "Debit / Interac",
			"type": "Bank",
			"enabled": 1,
		})
		mop.insert(ignore_permissions=True)

	if not frappe.db.exists("Mode of Payment", "Debit / Interac"):
		return

	companies = frappe.get_all(
		"Company",
		fields=["name", "abbr", "default_bank_account", "default_cash_account"],
	)
	mop_doc = frappe.get_doc("Mode of Payment", "Debit / Interac")
	existing_companies = {r.company for r in (mop_doc.accounts or [])}
	candidate_accounts = {}
	for comp in companies:
		if comp.name in existing_companies:
			continue
		acc = (
			comp.get("default_bank_account")
			or comp.get("default_cash_account")
			or f"Cash - {comp.abbr or comp.name}"
		)
		candidate_accounts[comp.name] = acc

	if not candidate_accounts:
		return

	valid_accounts = set(
		frappe.get_all("Account", filters={"name": ["in", list(candidate_accounts.values())]}, pluck="name")
	)
	updated_mop = False
	for comp_name, acc_name in candidate_accounts.items():
		if acc_name in valid_accounts:
			mop_doc.append("accounts", {"company": comp_name, "default_account": acc_name})
			updated_mop = True
	if updated_mop:
		mop_doc.save(ignore_permissions=True)
