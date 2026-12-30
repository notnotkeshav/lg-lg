# Copyright (c) 2026, extension and contributors
# For license information, please see license.txt

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import add_days, add_months, cint, flt, get_first_day, get_last_day, getdate, nowdate

from lg.lg.contract_totals import billed_amount
from lg.lg.report.duplicate_contracts import get_duplicate_contracts

BILLED = "Billed"
NON_BILLED = "Not Billed"
CASES = (BILLED, NON_BILLED)


def execute(filters=None):
	filters = frappe._dict(filters or {})
	today = getdate(nowdate())
	filters.from_date = getdate(filters.from_date or get_first_day(today))
	filters.to_date = getdate(filters.to_date or get_last_day(today))
	if filters.from_date > filters.to_date:
		frappe.throw(_("From Date cannot be after To Date"))

	filters.case = as_list(filters.case)
	for key in ("region", "branch"):
		filters[key] = as_list(filters.get(key))

	data, months, end_position = get_data(filters)
	if not data:
		return get_columns(), []

	return get_columns(), data, get_message(), get_chart(months), get_report_summary(end_position)


def as_list(value):
	"""Filters may come as a single value, a list, or a JSON list (from the dashboard multi-selects)."""
	if not value:
		return []
	if isinstance(value, str):
		value = frappe.parse_json(value) if value.startswith("[") else [value]
	return [v for v in value if v]


def get_columns():
	return [
		{"label": _("Month / Type / Contract"), "fieldname": "label", "fieldtype": "Data", "width": 220},
		{"label": _("Contract ID"), "fieldname": "contract_id", "fieldtype": "Link", "options": "CRM Contract", "width": 140},
		{"label": _("Customer"), "fieldname": "customer", "fieldtype": "Link", "options": "CRM Organization", "width": 180},
		{"label": _("Region"), "fieldname": "region", "fieldtype": "Link", "options": "Region Master", "width": 100},
		{"label": _("Branch"), "fieldname": "branch", "fieldtype": "Link", "options": "Region Branches", "width": 100},
		{"label": _("Payment Frequency"), "fieldname": "payment_frequency", "fieldtype": "Data", "width": 110},
		{"label": _("Installments"), "fieldname": "billing_terms", "fieldtype": "Data", "width": 150},
		{"label": _("Billing Date"), "fieldname": "billing_date", "fieldtype": "Date", "width": 150},
		{"label": _("Days Pending"), "fieldname": "days_overdue", "fieldtype": "Int", "width": 90},
		{"label": _("Pending Bills"), "fieldname": "pending_terms", "fieldtype": "Int", "width": 100},
		{"label": _("Billed Amount"), "fieldname": "billed_value", "fieldtype": "Currency", "width": 120},
		{"label": _("Paid Amount"), "fieldname": "received", "fieldtype": "Currency", "width": 120},
		{"label": _("Paid %"), "fieldname": "collected_pct", "fieldtype": "Percent", "width": 100},
		{"label": _("Pending Amount"), "fieldname": "to_collect", "fieldtype": "Currency", "width": 150},
		{"label": _("Days Counted"), "fieldname": "active_days", "fieldtype": "Int", "width": 100},
		{"label": _("Revenue"), "fieldname": "revenue", "fieldtype": "Currency", "width": 150},
	]


def get_data(filters):
	"""
	Returns the tree rows (month -> case -> contract), the month rows shown (for the chart) and the
	totals of the selected range. A month holds only the terms billed (Billed) or due for billing
	(Non-Billed) in it, so nothing from before the range is carried forward.
	"""
	contracts = get_contracts(filters)
	if not contracts:
		return [], [], None

	terms_by_contract = get_billing_terms(contracts)
	today = getdate(nowdate())
	data, months = [], []
	totals = {key: new_totals() for key in (None, BILLED, NON_BILLED)}
	overdue_90 = 0.0
	as_on = min(filters.to_date, today)

	for window_start, window_end in get_month_windows(filters.from_date, filters.to_date):
		# case -> contract -> aggregated row
		case_rows = {case: {} for case in CASES}
		for contract in contracts:
			if contract.name not in terms_by_contract:
				# No billing schedule: revenue comes from the contract value spread over its dates
				if contract.value_term:
					add_revenue(case_rows, contract, contract.value_term, window_start, window_end)
				continue
			for term in terms_by_contract[contract.name]:
				add_term(case_rows, contract, term, window_start, window_end, filters.to_date)
				add_revenue(case_rows, contract, term, window_start, window_end)

		month_row = {"label": window_start.strftime("%b-%Y"), "indent": 0, **new_totals()}
		month_rows = []
		for case in CASES:
			if filters.case and case not in filters.case:
				continue
			rows = list(case_rows[case].values())
			for row in rows:
				revenue_date = row.pop("revenue_date")
				row["billing_date"] = row["billing_date"] or revenue_date
			# contracts with something pending first, then those that only earned revenue
			rows.sort(key=lambda r: (not r["pending_terms"], r["billing_date"], r["contract_id"]))
			case_row = {"label": case, "indent": 1, **new_totals()}
			for row in rows:
				row["billing_terms"] = ", ".join(row["billing_terms"])
				row["active_days"] = len(row.pop("active_dates"))
				row["days_overdue"] = max((as_on - row["billing_date"]).days, 0) if row["pending_terms"] else 0
				add_to_totals(case_row, row)
			add_to_totals(month_row, case_row)
			month_row[case] = case_row
			month_rows.append(case_row)
			month_rows.extend(rows)

		month_row["overdue_90"] = 0.0
		for row in month_rows:
			if row.get("case", row["label"]) == BILLED:
				row["collected_pct"] = collected_pct(row)
			if row["indent"] == 2 and row.get("days_overdue", 0) > 90:
				month_row["overdue_90"] += row["to_collect"]

		add_to_totals(totals[None], month_row)
		for case in (BILLED, NON_BILLED):
			if case in month_row:
				add_to_totals(totals[case], month_row[case])
		overdue_90 += month_row["overdue_90"]
		if not month_row["pending_terms"] and not month_row["revenue"]:
			# Nothing due, outstanding or earned in this month - skip it rather than showing an empty tree
			continue

		months.append(month_row)
		data.append({k: v for k, v in month_row.items() if k not in (*CASES, "overdue_90")})
		data.extend(month_rows)

	if len(months) > 1:
		data.append({
			"label": _("Total ({0} to {1})").format(
				frappe.format(filters.from_date, "Date"), frappe.format(filters.to_date, "Date")
			),
			"indent": 0,
			"is_total": 1,
			**totals[None],
		})
	return data, months, {**totals[None], BILLED: totals[BILLED], NON_BILLED: totals[NON_BILLED], "overdue_90": overdue_90}


def collected_pct(row):
	return flt(flt(row["received"]) / flt(row["billed_value"]) * 100, 2) if row["billed_value"] else 0


def get_row(case_rows, case, contract):
	"""The contract's row under Billed / Not Billed."""
	row = case_rows[case].get(contract.name)
	if not row:
		row = case_rows[case][contract.name] = {
			"label": contract.name,
			"indent": 2,
			"case": case,
			"contract_id": contract.name,
			"customer": contract.customer,
			"region": contract.region,
			"branch": contract.branch,
			"payment_frequency": contract.payment_frequency,
			"billing_terms": {},  # ordered, without repeats
			"billing_date": None,
			"revenue_date": None,
			"active_dates": set(),
			**new_totals(),
		}
	return row


def add_term(case_rows, contract, term, window_start, window_end, to_date):
	"""
	Place one billing term in the month window: under Billed in the month it was invoiced, else under
	Non-Billed in the month it was due for billing. Payments count up to the end of the selected range.
	"""
	billed_on = term.billed_on
	if billed_on and billed_on <= to_date:
		if not window_start <= billed_on <= window_end:
			return
		received = sum(amount for paid_on, amount in term.payments if paid_on <= to_date)
		to_collect = flt(term.invoice_amount) - received
		if to_collect <= 0.005:
			return
		case = BILLED
		billed_value = term.invoice_amount
	else:
		# a term invoiced after the range is counted in its invoice month, never as Non-Billed
		if billed_on or term.covered or not window_start <= term.billing_date <= window_end:
			return
		case = NON_BILLED
		received = 0
		billed_value = to_collect = flt(term.amount)

	row = get_row(case_rows, case, contract)
	row["billing_terms"][term.billing_term or term.billing_date.strftime("%d-%m-%Y")] = None
	row["billing_date"] = min(row["billing_date"] or term.billing_date, term.billing_date)
	row["pending_terms"] += 1
	row["billed_value"] += flt(billed_value)
	row["received"] += received
	row["to_collect"] += to_collect


def add_revenue(case_rows, contract, term, window_start, window_end):
	"""
	Pro-rata revenue of one billing term for the month window, whether or not it has been billed or
	paid: term amount / days in the term's period * days of that period active in this month.
	A contract starting on the 12th of a 31-day month earns 20 days; one expiring on the 15th earns 15.
	"""
	if term.covered:
		# Already billed, and earned, as part of another term's period
		return
	start, end = max(term.period_from, window_start), min(term.period_to, window_end)
	if contract.service_end and contract.service_end < end:
		end = contract.service_end
	if start > end:
		return

	# revenue sits with its term: under Billed once that term is invoiced, else under Not Billed
	row = get_row(case_rows, BILLED if term.get("billed_on") else NON_BILLED, contract)
	days = (end - start).days + 1
	row["billing_terms"][term.billing_term or term.billing_date.strftime("%d-%m-%Y")] = None
	row["revenue_date"] = min(row["revenue_date"] or term.billing_date, term.billing_date)
	row["active_dates"].update(add_days(start, i) for i in range(days))
	amount = billed_amount(term) if term.get("billed_on") else flt(term.amount)
	row["revenue"] += amount / term.period_days * days


def get_message():
	return _(
		"Only <b>Active</b> contracts are included. "
		"<b>Revenue</b>: the part of each contract's amount that belongs to the selected dates, counted day by day; "
		"it is shown under Billed or Not Billed by whether that term is invoiced. "
		"<b>Billed</b> / <b>Not Billed</b> pending amounts: only what was invoiced / was due for billing in the selected dates. "
		"<b>Pending Amount</b>: the part of those not paid by the end date."
	)


def get_chart(months):
	if not months:
		return None

	return {
		"data": {
			"labels": [m["label"] for m in months],
			"datasets": [
				{"name": _("Billed, Not Paid"), "chartType": "bar", "values": [case_value(m, BILLED) for m in months]},
				{"name": _("Not Yet Billed"), "chartType": "bar", "values": [case_value(m, NON_BILLED) for m in months]},
				{"name": _("Revenue"), "chartType": "line", "values": [flt(m["revenue"], 2) for m in months]},
			],
		},
		"type": "axis-mixed",
		"fieldtype": "Currency",
		"colors": ["#8b5cf6", "#14b8a6", "#10b981"],
		"barOptions": {"stacked": 1},
		"height": 280,
	}


def case_value(month_row, case):
	return flt(month_row[case]["to_collect"], 2) if case in month_row else 0


def get_report_summary(end):
	"""KPI cards for the selected range."""
	billed = end.get(BILLED) or new_totals()
	non_billed = end.get(NON_BILLED) or new_totals()
	to_collect = flt(end["to_collect"])

	revenue = flt(end["revenue"])
	return [
		{"label": _("Revenue"), "value": revenue, "datatype": "Currency", "indicator": "Green"},
		{"label": _("Pending Amount"), "value": to_collect, "datatype": "Currency", "indicator": "Red" if to_collect else "Green"},
		{"label": _("Billed, Not Paid"), "value": flt(billed["to_collect"]), "datatype": "Currency", "indicator": "Orange"},
		{"label": _("Not Yet Billed"), "value": flt(non_billed["to_collect"]), "datatype": "Currency", "indicator": "Blue"},
		{"label": _("Paid % of Billed"), "value": collected_pct(billed), "datatype": "Percent", "indicator": "Green"},
		{"label": _("Pending Over 90 Days"), "value": end["overdue_90"], "datatype": "Currency", "indicator": "Red" if end["overdue_90"] else "Green"},
	]


def get_contracts(filters):
	# Only Active contracts count: Expired, Discontinue, Junked etc. are left out
	conditions = ["c.docstatus < 2", "c.custom_contract_status = 'Active'"]
	for key, column in (("contract", "c.name"), ("customer", "c.customer")):
		if filters.get(key):
			conditions.append(f"{column} = %({key})s")
	for key, column in (("region", "c.region"), ("branch", "c.branch")):
		if filters.get(key):
			conditions.append(f"{column} IN %({key})s")

	# Contracts with a term already due for billing, or running during the range (they earn revenue
	# from their start date, even when post-billed or without any billing schedule)
	contracts = frappe.db.sql(
		f"""
		SELECT c.name, c.customer, c.region, c.branch, c.payment_frequency, c.billing_terms,
			c.start_date, c.expiry_date, c.amount
		FROM `tabCRM Contract` c
		WHERE {" AND ".join(conditions)}
			AND (
				EXISTS (
					SELECT 1 FROM `tabContract Billing Schedule` b
					WHERE b.parent = c.name AND b.parenttype = 'CRM Contract'
						AND (b.billing_date <= %(to_date)s OR b.billed_date <= %(to_date)s)
				)
				OR (c.start_date <= %(to_date)s AND IFNULL(c.expiry_date, c.start_date) >= %(from_date)s)
			)
		ORDER BY c.name
		""",
		filters,
		as_dict=True,
	)

	# A duplicate is left out only when the contract counted instead of it is Active too
	duplicates = get_duplicate_contracts()
	active = set(frappe.get_all("CRM Contract", filters={"custom_contract_status": "Active"}, pluck="name"))
	contracts = [c for c in contracts if duplicates.get(c.name) not in active]

	for contract in contracts:
		# Revenue stops at expiry
		contract.service_end = getdate(contract.expiry_date) if contract.expiry_date else None
		contract.value_term = get_contract_value_term(contract)
	return contracts


def get_contract_value_term(contract):
	"""The whole contract as one term (start to expiry), for contracts without a billing schedule."""
	if not (contract.start_date and contract.expiry_date and flt(contract.amount) > 0):
		return None
	start, expiry = getdate(contract.start_date), getdate(contract.expiry_date)
	if expiry < start:
		return None
	return frappe._dict(
		billing_term=_("Contract Value"),
		billing_date=start,
		period_from=start,
		period_to=expiry,
		period_days=(expiry - start).days + 1,
		amount=flt(contract.amount),
	)


def get_billing_terms(contracts):
	"""Billing schedule rows per contract, each with its billing period, invoice amount and payments."""
	contract_map = {c.name: c for c in contracts}
	rows = frappe.db.sql(
		"""
		SELECT b.parent, b.billing_term, b.billing_date, b.billed_date, b.amount, b.status,
			b.invoice_id, b.invoice_link, b.is_free, b.is_discountinue,
			b.received_amount, b.payment_date, b.excel_start_date, b.excel_end_date, b.excel_days,
			b.billed_in_term, b.amount_billed
		FROM `tabContract Billing Schedule` b
		WHERE b.parenttype = 'CRM Contract' AND b.parent IN %(contracts)s
			AND b.billing_date IS NOT NULL
		ORDER BY b.parent, b.billing_date, b.idx
		""",
		{"contracts": list(contract_map)},
		as_dict=True,
	)

	invoices = get_invoices(rows)
	terms_by_contract = defaultdict(list)
	for row in rows:
		terms_by_contract[row.parent].append(row)

	for name, terms in terms_by_contract.items():
		set_billing_periods(contract_map[name], terms)
		for term in terms:
			set_invoice_details(term, invoices)
		set_billed_periods(terms)
		# Free / discontinued terms only mattered for working out the billing periods
		terms_by_contract[name] = [t for t in terms if not t.is_free and not t.is_discountinue]

	return terms_by_contract


def set_billing_periods(contract, terms):
	"""
	Each billing row covers a period of the contract:
	- Advance billing: billing date is the start of the period (runs till the next billing date).
	- Post billing: billing date is the end of the period (runs from the previous billing date).
	"""
	start = getdate(contract.start_date) if contract.start_date else None
	expiry = getdate(contract.expiry_date) if contract.expiry_date else None
	dates = [getdate(t.billing_date) for t in terms]
	advance = contract.billing_terms == "Advance" or (start and dates[0] == start)

	for i, term in enumerate(terms):
		term.billing_date = dates[i]
		if len(terms) == 1:
			period_from, period_to = start or dates[0], expiry or dates[0]
		elif advance:
			period_from = dates[i]
			period_to = add_days(dates[i + 1], -1) if i + 1 < len(dates) else (expiry or add_days(add_months(dates[i], months_between(dates)), -1))
		else:
			period_from = dates[i - 1] if i else (start or add_months(dates[i], -months_between(dates)))
			period_to = dates[i] if i + 1 == len(dates) else add_days(dates[i], -1)

		term.period_from, term.period_to = getdate(period_from), getdate(period_to)
		if term.period_to < term.period_from:
			term.period_to = term.period_from
		term.period_days = (term.period_to - term.period_from).days + 1


def set_billed_periods(terms):
	"""
	A term whose invoice runs past the term (one invoice may cover several years) is earned over the
	period actually billed, counted in the Excel's days. An unbilled term inside such a period is covered.
	"""
	billed = []
	for term in terms:
		term.covered = bool(term.billed_in_term)
		if not (term.billed_on and term.excel_start_date and term.excel_end_date):
			continue
		start, end = getdate(term.excel_start_date), getdate(term.excel_end_date)
		billed.append((start, end))
		days = cint(term.excel_days)
		# the Excel counts end - start; ignore day counts that do not match the dates
		# only an invoice running past its own term moves the period: a shorter one keeps the term's
		# period, else the rest of the term would earn nothing
		if days > 0 and days - (end - start).days in (0, 1) and end > add_days(term.period_to, 4):
			term.period_from, term.period_days = start, days
			term.period_to = getdate(add_days(start, days - 1))

	for term in terms:
		if not term.billed_on:
			term.covered = term.covered or any(
				start <= add_days(term.period_from, 4) and end >= add_days(term.period_to, -4)
				for start, end in billed
			)


def months_between(dates):
	"""Billing frequency in months, taken from the gap between the first two billing dates."""
	if len(dates) < 2:
		return 12
	return max(round((dates[1] - dates[0]).days / 30.4), 1)


def get_invoices(rows):
	links = {r.invoice_link for r in rows if r.invoice_link}
	numbers = {r.invoice_id for r in rows if r.invoice_id and not r.invoice_link}
	if not links and not numbers:
		return {}

	conditions = []
	if links:
		conditions.append("i.name IN %(links)s")
	if numbers:
		conditions.append("i.invoice IN %(numbers)s")

	invoices = frappe.db.sql(
		f"""
		SELECT i.name, i.invoice, i.amc_contract_id, i.amount_invoiced, i.posting_date
		FROM `tabInvoice` i
		WHERE {" OR ".join(conditions)}
		""",
		{"links": list(links) or [""], "numbers": list(numbers) or [""]},
		as_dict=True,
	)
	if not invoices:
		return {}

	payments = defaultdict(list)
	for p in frappe.db.sql(
		"""
		SELECT parent, portion_amount, amount_received, amount_received_date
		FROM `tabInvoice Payment Term`
		WHERE parenttype = 'Invoice' AND parent IN %(invoices)s
		""",
		{"invoices": [i.name for i in invoices]},
		as_dict=True,
	):
		payments[p.parent].append(p)

	invoice_map = {}
	for invoice in invoices:
		invoice.terms = payments.get(invoice.name, [])
		invoice_map[invoice.name] = invoice
		invoice_map[(invoice.invoice, invoice.amc_contract_id)] = invoice
	return invoice_map


def set_invoice_details(term, invoices):
	"""Work out when the term was billed, its invoiced amount and the dated payments against it."""
	term.billed_on = None
	term.payments = []
	term.invoice_amount = flt(term.amount)
	# Rows with billed_in_term are billed through another term: their money is counted there
	if term.status == "Not Billed" or term.billed_in_term:
		return

	invoice = invoices.get(term.invoice_link) or invoices.get((term.invoice_id, term.parent))
	term.billed_on = getdate(term.billed_date or (invoice and invoice.posting_date) or term.billing_date)
	term.invoice_amount = billed_amount(term)

	if invoice and invoice.terms:
		term.invoice_amount = sum(flt(t.portion_amount) for t in invoice.terms) or flt(invoice.amount_invoiced) or term.invoice_amount
		# Undated receipts are treated as received on the billing day
		term.payments = [
			(getdate(t.amount_received_date) if t.amount_received_date else term.billed_on, flt(t.amount_received))
			for t in invoice.terms
			if flt(t.amount_received)
		]
	elif invoice:
		term.invoice_amount = flt(invoice.amount_invoiced) or term.invoice_amount
	elif term.status == "Paid" and not flt(term.received_amount):
		term.payments = [(term.billed_on, term.invoice_amount)]

	# received_amount / payment_date are what Upload Payment writes. payment_date is only a receipt date
	# once something is received; until then it holds the scheduled payment date
	if not term.payments and flt(term.received_amount):
		paid_on = getdate(term.payment_date) if term.payment_date else term.billed_on
		term.payments = [(paid_on, flt(term.received_amount))]


def get_month_windows(from_date, to_date):
	"""Monthly windows covering the date range, clipped to the range at both ends."""
	windows = []
	month_start = get_first_day(from_date)
	while month_start <= to_date:
		windows.append((max(month_start, from_date), min(getdate(get_last_day(month_start)), to_date)))
		month_start = getdate(add_months(month_start, 1))
	return windows


def overlap_days(period_from, period_to, window_start, window_end):
	start, end = max(period_from, window_start), min(period_to, window_end)
	return (end - start).days + 1 if start <= end else 0


def new_totals():
	return {"pending_terms": 0, "billed_value": 0.0, "received": 0.0, "to_collect": 0.0, "revenue": 0.0}


def add_to_totals(target, row):
	for key in new_totals():
		target[key] += row[key]
