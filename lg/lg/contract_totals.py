"""Billing and payment totals of a CRM Contract, stored on the contract itself."""

import frappe
from frappe.utils import add_days, flt, getdate

FIELDS = ("contract_value", "total_billed", "total_billing_pending", "total_paid", "total_payment_pending")
# `billed_in_term` of a row whose "Already Billed" box was ticked by hand
MARKED_BY_HAND = "Marked by hand"


def has_own_invoice(row):
	"""False for an unbilled row and for one billed only through another term (billed_in_term)."""
	return row.status not in (None, "", "Not Billed") and not row.billed_in_term


def billed_amount(row):
	"""What a billed term was invoiced for; `amount` is only its share when one invoice spans several terms."""
	return flt(row.get("amount_billed")) or flt(row.get("amount"))


def get_covering_terms(rows):
	"""
	{row name: the row of the term that billed it} for the unbilled rows of one contract whose whole period lies
	inside the period another term was billed for (one invoice spanning several terms).
	"""
	billed = [
		r for r in rows
		if has_own_invoice(r) and r.excel_start_date and r.excel_end_date
	]
	covered = {}
	for row in rows:
		if has_own_invoice(row) or row.invoice_id or row.billed_date:
			continue
		if not (row.std_start_date and row.std_end_date):
			continue
		start, end = getdate(row.std_start_date), getdate(row.std_end_date)
		for term in billed:
			# a few days' difference at either end is the same period
			if getdate(term.excel_start_date) <= add_days(start, 4) and getdate(term.excel_end_date) >= add_days(end, -4):
				covered[row.name] = term
				break
	return covered


def get_short_terms(rows, covered):
	"""
	Names of the covered rows their invoice falls short of: its amount is used up term by term, in schedule
	order, and a term it does not fully reach is only partly billed.
	"""
	short = set()
	for term in {t.name: t for t in covered.values()}.values():
		left = billed_amount(term)
		for row in rows:
			if row.name != term.name and covered.get(row.name) is not term:
				continue
			share = flt(row.original_to_pay)
			# differences under a rupee are rounding
			if row.name != term.name and share - left >= 1:
				short.add(row.name)
			left = max(left - share, 0)
	return short


def get_invoiced_terms(rows):
	"""
	{row name: values} for the terms with their own invoice. `amount` is what was scheduled (original_to_pay)
	and `amount_billed` what was invoiced; a period invoiced for less than scheduled is Partly Billed.
	Several invoices in one period share its amount: each takes what it billed, the last one the rest.
	"""
	periods = {}
	for row in rows:
		if has_own_invoice(row) and flt(row.original_to_pay) and billed_amount(row):
			key = (str(row.std_start_date), str(row.std_end_date)) if row.std_start_date else row.name
			periods.setdefault(key, []).append(row)

	out = {}
	for members in periods.values():
		share = flt(members[0].original_to_pay)
		billed = [billed_amount(row) for row in members]
		total = sum(billed)
		# differences under a rupee are rounding
		short = share - total >= 1
		amounts = [flt(share * b / total, 2) if total > share else b for b in billed[:-1]]
		amounts.append(flt(share - sum(amounts), 2))
		for row, invoiced, amount in zip(members, billed, amounts):
			values = {"amount": amount, "amount_billed": invoiced, "billing_difference": flt(invoiced - amount, 2)}
			# payment statuses are left as they are
			if row.status in ("Billed", "Partly Billed"):
				values["status"] = "Partly Billed" if short else "Billed"
			out[row.name] = values
	return out


def mark_billed_terms(rows):
	"""
	Set amount and status of one contract's terms from what has been invoiced, and mark the terms that another
	term's invoice covers, or no longer covers.
	"""
	covered = get_covering_terms(rows)
	short = get_short_terms(rows, covered)
	invoiced = get_invoiced_terms(rows)
	for row in rows:
		share = flt(row.original_to_pay)
		if has_own_invoice(row):
			values = {"billed_in_term": None, "already_billed": 0, **invoiced.get(row.name, {})}
		elif row.name in covered:
			term = covered[row.name]
			label = "{0} ({1})".format(term.billing_term, term.invoice_id) if term.invoice_id else term.billing_term
			status = "Partly Billed" if row.name in short else "Billed"
			values = {"status": status, "billed_in_term": label, "already_billed": 1}
			if share:
				values["amount"] = share
		elif row.already_billed and row.billed_in_term in (None, "", MARKED_BY_HAND):
			values = {"status": "Billed", "billed_in_term": MARKED_BY_HAND}
		else:
			values = {"status": "Not Billed", "billed_in_term": None, "already_billed": 0}
			# back to the term's own share once no invoice covers it
			if row.billed_in_term and share:
				values["amount"] = share
		changed = {k: v for k, v in values.items() if (row.get(k) or None) != (v or None)}
		if changed:
			frappe.db.set_value("Contract Billing Schedule", row.name, changed, update_modified=False)
			row.update(changed)


def get_billing_status(totals):
	if not totals["total_billed"]:
		return "Not Billed"
	if totals["total_billing_pending"]:
		return "Partly Billed"
	if not totals["total_payment_pending"]:
		return "Paid"
	return "Partly Paid" if totals["total_paid"] else "Billed"


def get_totals(names):
	"""{contract name: {field: value}} from the billing schedule, invoices and receipts."""
	from lg.lg.report.net_revenue.net_revenue import get_invoices, set_invoice_details

	if not names:
		return {}
	contracts = frappe.get_all(
		"CRM Contract", filters={"name": ["in", names]}, fields=["name", "amount"]
	)
	rows = frappe.db.sql(
		"""
		SELECT parent, billing_date, billed_date, amount, status, invoice_id, invoice_link,
			received_amount, payment_date, std_start_date, billed_in_term, amount_billed
		FROM `tabContract Billing Schedule`
		WHERE parenttype = 'CRM Contract' AND parent IN %(names)s
		""",
		{"names": names},
		as_dict=True,
	)
	invoices = get_invoices(rows)
	terms = {}
	for row in rows:
		terms.setdefault(row.parent, []).append(row)

	totals = {}
	for contract in contracts:
		billed = paid = 0.0
		for term in terms.get(contract.name, []):
			set_invoice_details(term, invoices)
			if term.billed_on:
				billed += term.invoice_amount
				paid += sum(amount for _paid_on, amount in term.payments)
		# `amount` is the total for the whole contract period
		value = flt(contract.amount)
		totals[contract.name] = {
			"contract_value": value,
			"total_billed": flt(billed, 2),
			# differences under a rupee are rounding, not money still to bill or collect
			"total_billing_pending": flt(value - billed, 2) if value - billed >= 1 else 0,
			"total_paid": flt(paid, 2),
			"total_payment_pending": flt(billed - paid, 2) if billed - paid >= 1 else 0,
		}
		totals[contract.name]["billing_status"] = get_billing_status(totals[contract.name])
	return totals


def update_contract(doc, method=None):
	mark_billed_terms(doc.get("billing_schedule") or [])
	totals = get_totals([doc.name]).get(doc.name)
	if totals:
		doc.db_set(totals, update_modified=False)


def update_from_invoice(doc, method=None):
	"""Receipts are recorded on the Invoice: refresh the contract it belongs to."""
	name = doc.amc_contract_id
	if name and frappe.db.exists("CRM Contract", name):
		frappe.db.set_value("CRM Contract", name, get_totals([name])[name], update_modified=False)


def mark_all_billed_terms(names):
	contracts = {}
	for row in frappe.db.sql(
		"""
		SELECT name, parent, billing_term, status, invoice_id, billed_date, billed_in_term, already_billed,
			std_start_date, std_end_date, excel_start_date, excel_end_date, amount, original_to_pay, amount_billed, billing_difference
		FROM `tabContract Billing Schedule`
		WHERE parenttype = 'CRM Contract' AND parent IN %(names)s
		ORDER BY parent, idx
		""",
		{"names": names},
		as_dict=True,
	):
		contracts.setdefault(row.parent, []).append(row)
	for rows in contracts.values():
		mark_billed_terms(rows)


def update_all():
	names = frappe.get_all("CRM Contract", pluck="name")
	for start in range(0, len(names), 500):
		mark_all_billed_terms(names[start : start + 500])
		for name, totals in get_totals(names[start : start + 500]).items():
			frappe.db.set_value("CRM Contract", name, totals, update_modified=False)
