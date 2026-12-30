# Copyright (c) 2026, extension and contributors
# For license information, please see license.txt

import datetime

import frappe
from frappe import _
from frappe.utils import cint, flt, get_last_day, getdate, nowdate

MONTHS = [
	"January", "February", "March", "April", "May", "June",
	"July", "August", "September", "October", "November", "December",
]


def execute(filters=None):
	filters = frappe._dict(filters or {})
	today = getdate(nowdate())
	month = MONTHS.index(filters.month) + 1 if filters.month in MONTHS else today.month
	year = cint(filters.year) or today.year
	filters.month_start = datetime.date(year, month, 1)
	filters.month_end = getdate(get_last_day(filters.month_start))
	return get_columns(), get_data(filters)


def get_columns():
	return [
		{"label": _("Contract"), "fieldname": "contract", "fieldtype": "Link", "options": "CRM Contract", "width": 160},
		{"label": _("Customer Name"), "fieldname": "customer_name", "fieldtype": "Data", "width": 220},
		{"label": _("Bill To Code"), "fieldname": "bill_to_code", "fieldtype": "Data", "width": 120},
		{"label": _("Region"), "fieldname": "region", "fieldtype": "Link", "options": "Region Master", "width": 110},
		{"label": _("Branch"), "fieldname": "branch", "fieldtype": "Link", "options": "Region Branches", "width": 110},
		{"label": _("Start Date"), "fieldname": "start_date", "fieldtype": "Date", "width": 110},
		{"label": _("Expiry Date"), "fieldname": "expiry_date", "fieldtype": "Date", "width": 110},
		{"label": _("Contract Days"), "fieldname": "contract_days", "fieldtype": "Int", "width": 110},
		{"label": _("Contract Amount"), "fieldname": "amount", "fieldtype": "Currency", "width": 140},
		{"label": _("Active Days"), "fieldname": "active_days", "fieldtype": "Int", "width": 100},
		{"label": _("Net Revenue"), "fieldname": "net_revenue", "fieldtype": "Currency", "width": 160},
	]


def get_data(filters):
	"""
	Contracts running at any point in the selected month. Net revenue is the per-day amount times
	the contract's active days in the month (all of the month's days when active throughout).
	"""
	conditions = [
		"c.docstatus < 2",
		"IFNULL(c.custom_contract_status, '') != 'Rejected'",
		"c.start_date <= %(month_end)s",
		"c.expiry_date >= %(month_start)s",
	]
	for key in ("customer", "region", "branch"):
		if filters.get(key):
			conditions.append(f"c.{key} = %({key})s")

	contracts = frappe.db.sql(
		f"""
		SELECT c.name AS contract, c.customer,
			IFNULL(NULLIF(o.organization_name, ''), c.customer_name) AS customer_name,
			c.bill_ship_code AS bill_to_code, c.region, c.branch,
			c.start_date, c.expiry_date,
			IFNULL(NULLIF(c.contract_value, 0), c.amount) AS amount
		FROM `tabCRM Contract` c
		LEFT JOIN `tabCRM Organization` o ON o.name = c.customer
		WHERE {" AND ".join(conditions)}
		ORDER BY c.creation DESC
		""",
		filters,
		as_dict=True,
	)

	# The same contract is often entered more than once: keep only the latest created of each
	seen = set()
	unique = []
	for row in contracts:
		key = (row.start_date, row.expiry_date, row.branch, row.region, flt(row.amount, 2))
		if key not in seen:
			seen.add(key)
			unique.append(row)
	contracts = sorted(unique, key=lambda r: (r.start_date, r.contract))

	for row in contracts:
		# Start and expiry dates are both inclusive
		start, expiry = getdate(row.start_date), getdate(row.expiry_date)
		row.contract_days = (expiry - start).days + 1
		row.active_days = (min(expiry, filters.month_end) - max(start, filters.month_start)).days + 1
		row.net_revenue = flt(row.amount) / row.contract_days * row.active_days
	return contracts
