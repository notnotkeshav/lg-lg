# Copyright (c) 2026, extension and contributors
# For license information, please see license.txt

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import add_months, date_diff, flt, get_first_day, get_last_day, getdate, nowdate

from lg.lg.report.duplicate_contracts import get_duplicate_contracts, get_imported_contracts

DUE_THIS_MONTH = "Due This Month"
OVERDUE = "Overdue"
PARTIALLY_PAID = "Partly Paid"
CATEGORIES = (OVERDUE, PARTIALLY_PAID, DUE_THIS_MONTH)

PENDING_VIEW = "Pending Amount"
BILLED_COLUMNS = ("contract_id", "customer", "region", "branch", "asm_name", "billing_term", "invoice_no", "billed_date")

NOT_YET_DUE = "Not Yet Due"
AGEING_BUCKETS = ((30, "1-30 Days"), (60, "31-60 Days"), (90, "61-90 Days"), (None, "90+ Days"))


def execute(filters=None):
	filters = frappe._dict(filters or {})
	for key in ("category", "region", "branch"):
		filters[key] = as_list(filters.get(key))
	if filters.view != PENDING_VIEW:
		return get_billed_report(filters)

	data = get_data(filters)
	if not data:
		return get_columns(), []

	return get_columns(), data, get_message(), get_chart(data, filters.chart_by), get_report_summary(data)


def get_billed_report(filters):
	"""Gross revenue: the amount billed, before tax, between two dates."""
	data = get_billed_data(filters)
	columns = [c for c in get_columns() if c["fieldname"] in BILLED_COLUMNS]
	columns.append({"label": _("Billed Amount (Before Tax)"), "fieldname": "billed_amount", "fieldtype": "Currency", "width": 180})
	if not data:
		return columns, []

	totals = defaultdict(float)
	for row in data:
		totals[row.region or _("Not Set")] += row.billed_amount
	regions = sorted(totals, key=totals.get, reverse=True)
	chart = {
		"data": {"labels": regions, "datasets": [{"name": _("Billed Amount"), "values": [flt(totals[r], 2) for r in regions]}]},
		"type": "bar",
		"fieldtype": "Currency",
		"height": 280,
	}
	summary = [
		{"label": _("Gross Revenue (Before Tax)"), "value": sum(totals.values()), "datatype": "Currency", "indicator": "Green"},
		{"label": _("Invoices"), "value": len({r.invoice_no for r in data if r.invoice_no}), "datatype": "Int", "indicator": "Blue"},
		{"label": _("Contracts"), "value": len({r.contract_id for r in data}), "datatype": "Int", "indicator": "Grey"},
	]
	return columns, data, _("Amount billed between the selected dates, before tax, whether or not it has been paid."), chart, summary


def get_billed_data(filters):
	today = getdate(nowdate())
	filters.from_date = getdate(filters.from_date or get_first_day(today))
	filters.to_date = getdate(filters.to_date or get_last_day(today))

	conditions = [
		"b.billed_date BETWEEN %(from_date)s AND %(to_date)s",
		"c.docstatus < 2",
		"IFNULL(c.custom_contract_status, '') NOT IN ('Junked', 'Rejected')",
	]
	for key, column in (("contract", "c.name"), ("customer", "c.customer"), ("project", "c.project")):
		if filters.get(key):
			conditions.append(f"{column} = %({key})s")

	rows = frappe.db.sql(
		f"""
		SELECT c.name AS contract_id, c.customer, c.region, c.branch, c.asm_name,
			b.billing_term, b.billed_date, b.invoice_id AS invoice_no, COALESCE(NULLIF(b.amount_billed, 0), b.amount) AS billed_amount
		FROM `tabContract Billing Schedule` b
		JOIN `tabCRM Contract` c ON c.name = b.parent AND b.parenttype = 'CRM Contract'
		WHERE {" AND ".join(conditions)}
		ORDER BY b.billed_date, c.name
		""",
		filters,
		as_dict=True,
	)
	duplicates = get_duplicate_contracts()
	rows = [r for r in rows if r.contract_id not in duplicates]

	# An invoice the Excel import put on its own contract is not counted again on an older contract
	imported = get_imported_contracts()
	imported_invoices = {
		invoice.strip().upper()
		for contract, invoice in frappe.db.sql(
			"""SELECT parent, invoice_id FROM `tabContract Billing Schedule`
			WHERE parenttype = 'CRM Contract' AND IFNULL(invoice_id, '') != ''"""
		)
		if contract in imported
	}
	rows = [
		r for r in rows
		if r.contract_id in imported or (r.invoice_no or "").strip().upper() not in imported_invoices
	]
	# region / branch are applied last so that they never change which copy of an invoice counts
	for key in ("region", "branch"):
		if filters.get(key):
			rows = [r for r in rows if r[key] in filters[key]]
	return rows


def as_list(value):
	"""Filters may come as a single value, a list, or a JSON list (from the dashboard multi-selects)."""
	if not value:
		return []
	if isinstance(value, str):
		value = frappe.parse_json(value) if value.startswith("[") else [value]
	return [v for v in value if v]


def get_columns():
	return [
		{"label": _("Contract ID"), "fieldname": "contract_id", "fieldtype": "Link", "options": "CRM Contract", "width": 150},
		{"label": _("Customer"), "fieldname": "customer", "fieldtype": "Link", "options": "CRM Organization", "width": 180},
		{"label": _("Region"), "fieldname": "region", "fieldtype": "Link", "options": "Region Master", "width": 110},
		{"label": _("Branch"), "fieldname": "branch", "fieldtype": "Link", "options": "Region Branches", "width": 110},
		{"label": _("ASM Name"), "fieldname": "asm_name", "fieldtype": "Data", "width": 150},
		{"label": _("Billing Term"), "fieldname": "billing_term", "fieldtype": "Data", "width": 110},
		{"label": _("Billing Date"), "fieldname": "billing_date", "fieldtype": "Date", "width": 100},
		{"label": _("Billing Amount"), "fieldname": "billing_amount", "fieldtype": "Currency", "width": 120, "disable_total": 1},
		{"label": _("Billing Status"), "fieldname": "billing_status", "fieldtype": "Data", "width": 110},
		{"label": _("Invoice No"), "fieldname": "invoice_no", "fieldtype": "Data", "width": 120},
		{"label": _("Billed Date"), "fieldname": "billed_date", "fieldtype": "Date", "width": 100},
		{"label": _("Share %"), "fieldname": "portion", "fieldtype": "Percent", "width": 80, "disable_total": 1},
		{"label": _("Due Date"), "fieldname": "due_date", "fieldtype": "Date", "width": 100},
		{"label": _("Amount Due"), "fieldname": "portion_amount", "fieldtype": "Currency", "width": 120},
		{"label": _("Paid Amount"), "fieldname": "amount_received", "fieldtype": "Currency", "width": 120},
		{"label": _("Pending Amount"), "fieldname": "outstanding", "fieldtype": "Currency", "width": 120},
		{"label": _("Days Overdue"), "fieldname": "days_overdue", "fieldtype": "Int", "width": 90, "disable_total": 1},
		{"label": _("Overdue Period"), "fieldname": "ageing", "fieldtype": "Data", "width": 100},
		{"label": _("Category"), "fieldname": "category", "fieldtype": "Data", "width": 120},
	]


def get_data(filters):
	as_on = getdate(filters.as_on_date or nowdate())
	month_start = get_first_day(as_on)
	next_month_start = get_first_day(add_months(as_on, 1))

	conditions = [
		# A "Paid" row still has a balance when less than the billed amount was received
		# billed as part of another term: the money is on that term
		"IFNULL(b.billed_in_term, '') = ''",
		"""(b.status IN ('Billed', 'Partly Billed', 'Partly Paid')
			OR (b.status = 'Paid' AND IFNULL(b.received_amount, '') NOT IN ('', '0')))""",
		# Junked contracts are old copies replaced by the Excel billing import
		"IFNULL(c.custom_contract_status, '') != 'Junked'",
		# Free / discontinued terms are only dropped when there is no invoice to collect on
		"(i.name IS NOT NULL OR (IFNULL(b.is_free, 0) = 0 AND IFNULL(b.is_discountinue, 0) = 0))",
	]
	for key, column in (
		("contract", "c.name"),
		("customer", "c.customer"),
		("project", "c.project"),
	):
		if filters.get(key):
			conditions.append(f"{column} = %({key})s")
	for key, column in (("region", "c.region"), ("branch", "c.branch")):
		if filters.get(key):
			conditions.append(f"{column} IN %({key})s")

	# One row per invoice payment-term portion of an invoiced billing row. The billing row
	# points at its Invoice via invoice_link; older rows only carry the invoice number.
	# Rows billed through the Excel upload have no Invoice: they are one portion, due when billed.
	rows = frappe.db.sql(
		f"""
		SELECT
			c.name AS contract_id, c.customer, c.project, c.region, c.branch, c.asm_name,
			b.billing_term, b.billing_date, COALESCE(NULLIF(b.amount_billed, 0), b.amount) AS billing_amount,
			b.status AS billing_status, b.invoice_id AS invoice_no, b.billed_date,
			b.name AS billing_row, b.received_amount,
			i.amount_invoiced, t.name AS invoice_term,
			t.portion, t.due_date, t.portion_amount, t.amount_received
		FROM `tabContract Billing Schedule` b
		JOIN `tabCRM Contract` c
			ON c.name = b.parent AND b.parenttype = 'CRM Contract'
		LEFT JOIN `tabInvoice` i
			ON i.name = b.invoice_link
			OR (IFNULL(b.invoice_link, '') = '' AND i.invoice = b.invoice_id AND i.amc_contract_id = c.name)
		LEFT JOIN `tabInvoice Payment Term` t
			ON t.parent = i.name AND t.parenttype = 'Invoice'
		WHERE {" AND ".join(conditions)}
		ORDER BY COALESCE(t.due_date, b.billed_date, b.billing_date), c.name, b.billing_date, t.idx
		""",
		filters,
		as_dict=True,
	)

	set_uninvoiced_portions(rows)
	apply_schedule_receipts(rows)

	duplicates = get_duplicate_contracts()
	data = []
	for row in rows:
		if row.contract_id in duplicates:
			continue
		if row.billing_status == "Paid" and not flt(row.received_amount):
			continue
		row.portion_amount = flt(row.portion_amount)
		row.amount_received = flt(row.amount_received)
		row.outstanding = row.portion_amount - row.amount_received
		if row.outstanding <= 0:
			continue

		due_date = getdate(row.due_date) if row.due_date else None
		if row.amount_received > 0:
			# Some payment came in but part of this portion is still pending
			row.category = PARTIALLY_PAID
		elif due_date and due_date < as_on:
			row.category = OVERDUE
		elif due_date and month_start <= due_date < next_month_start:
			row.category = DUE_THIS_MONTH
		else:
			# Not yet due (future month) and nothing received
			continue

		row.days_overdue = max(date_diff(as_on, due_date), 0) if due_date else 0
		row.ageing = get_ageing_bucket(row.days_overdue)

		if filters.category and row.category not in filters.category:
			continue
		data.append(row)

	return data


def set_uninvoiced_portions(rows):
	"""Without invoice payment terms the whole amount is one portion, due on the billed date."""
	for row in rows:
		if row.invoice_term:
			continue
		row.portion = 100
		row.due_date = row.billed_date or row.billing_date
		row.portion_amount = flt(row.amount_invoiced) or flt(row.billing_amount)


def apply_schedule_receipts(rows):
	"""
	Upload Payment records receipts on the billing row (received_amount). When the invoice portions
	carry no receipt of their own, spread that amount over them, earliest due first.
	"""
	portions = {}
	for row in rows:
		portions.setdefault(row.billing_row, []).append(row)

	for group in portions.values():
		if any(flt(row.amount_received) for row in group):
			continue
		remaining = flt(group[0].received_amount)
		for row in group:
			row.amount_received = max(min(remaining, flt(row.portion_amount)), 0)
			remaining -= row.amount_received


def get_ageing_bucket(days_overdue):
	if not days_overdue:
		return NOT_YET_DUE
	for limit, label in AGEING_BUCKETS:
		if limit is None or days_overdue <= limit:
			return label


def get_message():
	return _(
		"Billed amounts not yet paid, as on the selected date. "
		"<b>Overdue</b>: due date has passed and nothing is paid &middot; "
		"<b>Partly Paid</b>: part is paid, the rest is pending &middot; "
		"<b>Due This Month</b>: due later this month."
	)


CATEGORY_COLORS = ["#ef4444", "#f59e0b", "#3b82f6"]
TOP_N = 10


def get_chart(data, chart_by=None):
	"""Outstanding amount by the chosen dimension, stacked by category (or a category donut)."""
	chart_by = chart_by or "Overdue Period"
	if chart_by == "Category":
		totals = dict.fromkeys(CATEGORIES, 0.0)
		for row in data:
			totals[row.category] += row.outstanding
		return {
			"data": {
				"labels": [_(category) for category in CATEGORIES],
				"datasets": [{"name": _("Pending Amount"), "values": [flt(totals[c], 2) for c in CATEGORIES]}],
			},
			"type": "donut",
			"fieldtype": "Currency",
			"colors": CATEGORY_COLORS,
			"height": 280,
		}

	get_key = {
		"Overdue Period": lambda row: row.ageing,
		"Customer": lambda row: row.customer,
		"Region": lambda row: row.region,
		"Branch": lambda row: row.branch,
		"Due Month": lambda row: get_first_day(row.due_date) if row.due_date else None,
	}.get(chart_by, lambda row: row.ageing)

	totals = {}
	for row in data:
		key = get_key(row) or _("Not Set")
		totals.setdefault(key, dict.fromkeys(CATEGORIES, 0.0))[row.category] += row.outstanding

	if chart_by == "Overdue Period":
		keys = [label for label in [NOT_YET_DUE] + [label for _limit, label in AGEING_BUCKETS] if label in totals]
		labels = [_(key) for key in keys]
	elif chart_by == "Due Month":
		keys = sorted(totals, key=lambda k: (isinstance(k, str), str(k)))
		labels = [k if isinstance(k, str) else k.strftime("%b-%Y") for k in keys]
	else:
		# Biggest outstanding first; everything past the top few is folded into "Others"
		keys = sorted(totals, key=lambda k: sum(totals[k].values()), reverse=True)
		if len(keys) > TOP_N:
			others = dict.fromkeys(CATEGORIES, 0.0)
			for key in keys[TOP_N - 1 :]:
				for category in CATEGORIES:
					others[category] += totals[key][category]
			keys = keys[: TOP_N - 1] + [_("Others")]
			totals[keys[-1]] = others
		labels = keys

	return {
		"data": {
			"labels": labels,
			"datasets": [
				{"name": _(category), "values": [flt(totals[key][category], 2) for key in keys]}
				for category in CATEGORIES
			],
		},
		"type": "bar",
		"fieldtype": "Currency",
		"colors": CATEGORY_COLORS,
		"barOptions": {"stacked": 1},
		"height": 280,
	}


def get_report_summary(data):
	outstanding = {category: 0.0 for category in CATEGORIES}
	for row in data:
		outstanding[row.category] += row.outstanding

	total_outstanding = sum(outstanding.values())
	due = sum(row.portion_amount for row in data)
	received = sum(row.amount_received for row in data)
	overdue_90 = sum(row.outstanding for row in data if row.days_overdue > 90)
	contracts = len({row.contract_id for row in data})

	return [
		{"label": _("Total Pending Amount"), "value": total_outstanding, "datatype": "Currency", "indicator": "Red" if total_outstanding else "Green"},
		{"label": _("Overdue"), "value": outstanding[OVERDUE], "datatype": "Currency", "indicator": "Red"},
		{"label": _("Part Paid, Still Pending"), "value": outstanding[PARTIALLY_PAID], "datatype": "Currency", "indicator": "Orange"},
		{"label": _("Due This Month"), "value": outstanding[DUE_THIS_MONTH], "datatype": "Currency", "indicator": "Blue"},
		{"label": _("Overdue Over 90 Days"), "value": overdue_90, "datatype": "Currency", "indicator": "Red" if overdue_90 else "Green"},
		{"label": _("Paid %"), "value": flt(received / due * 100, 2) if due else 0, "datatype": "Percent", "indicator": "Green"},
		{"label": _("Contracts"), "value": contracts, "datatype": "Int", "indicator": "Grey"},
	]
