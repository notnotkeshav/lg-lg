# Copyright (c) 2026, extension and contributors
# For license information, please see license.txt
"""Contracts entered more than once, so that revenue reports count each only once."""

from collections import defaultdict

import frappe


def get_duplicate_contracts():
	"""
	Names of the contracts to leave out: {duplicate: the contract counted instead}.

	Two contracts are the same when start date, expiry date and amount match and they also share an
	invoice number, a Bill To Code, or a customer and branch. The one made by the Excel billing import
	is counted (else the latest created). Two imported contracts are never treated as duplicates:
	the Excel billed them separately.
	"""
	contracts = frappe.db.sql(
		"""
		SELECT name, customer, branch, UPPER(TRIM(IFNULL(bill_ship_code, ''))) AS code,
			start_date, expiry_date, ROUND(amount) AS amount, creation
		FROM `tabCRM Contract`
		WHERE docstatus < 2 AND IFNULL(custom_contract_status, '') NOT IN ('Junked', 'Rejected')
			AND start_date IS NOT NULL AND expiry_date IS NOT NULL AND amount > 0
		""",
		as_dict=True,
	)
	imported = get_imported_contracts()
	invoices = defaultdict(set)
	for parent, invoice in frappe.db.sql(
		"""
		SELECT parent, UPPER(TRIM(invoice_id)) FROM `tabContract Billing Schedule`
		WHERE parenttype = 'CRM Contract' AND IFNULL(invoice_id, '') != ''
		"""
	):
		invoices[parent].add(invoice)

	groups = defaultdict(list)
	for contract in contracts:
		groups[(contract.start_date, contract.expiry_date, contract.amount)].append(contract)

	duplicates = {}
	for group in groups.values():
		# imported first, then latest created: each later contract is compared with those kept
		group.sort(key=lambda c: (c.name in imported, c.creation, c.name), reverse=True)
		kept = []
		for contract in group:
			original = None
			if contract.name not in imported:
				original = next((k for k in kept if is_same(contract, k, invoices)), None)
			if original:
				duplicates[contract.name] = original.name
			else:
				kept.append(contract)
	return duplicates


def get_imported_contracts():
	"""Contracts made by the Excel billing import."""
	return set(
		frappe.db.sql_list(
			"""
			SELECT reference_name FROM `tabComment`
			WHERE reference_doctype = 'CRM Contract' AND content LIKE 'Excel import: created from%%'
			""",
			values=(),
		)
	)


def is_same(a, b, invoices):
	if invoices.get(a.name, set()) & invoices.get(b.name, set()):
		return True
	if a.code and b.code:
		return a.code == b.code
	return bool(a.customer) and a.customer == b.customer and a.branch == b.branch
