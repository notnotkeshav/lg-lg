"""Recount the billing schedule days with both ends included, then store the month-wise split."""

import frappe
from frappe.utils import add_months, date_diff, flt

from lg.lg.doctype.crm_contract.excel_contract_import import DAY_TOLERANCE, period_days
from lg.lg.month_split import update_all


def execute():
	recount_days()
	update_all()


def recount_days():
	rows = frappe.get_all(
		"Contract Billing Schedule",
		filters={"parenttype": "CRM Contract"},
		fields=["name", "std_start_date", "std_end_date", "std_days", "excel_start_date", "excel_end_date",
			"excel_days", "days_variance", "annualised_amount", "amount_billed"],
	)
	for row in rows:
		values = {}
		if row.std_start_date and row.std_end_date:
			values["std_days"] = period_days(row.std_start_date, row.std_end_date)
		if row.excel_start_date and row.excel_end_date:
			values["excel_days"] = period_days(row.excel_start_date, row.excel_end_date)
		if "std_days" in values and "excel_days" in values:
			variance = values["excel_days"] - values["std_days"]
			odd = abs(variance) > DAY_TOLERANCE
			values["days_variance"] = variance if odd else 0
			# only an odd period is annualised by its days
			if odd and flt(row.amount_billed):
				year = date_diff(add_months(row.excel_start_date, 12), row.excel_start_date)
				values["annualised_amount"] = flt(flt(row.amount_billed) / values["excel_days"] * year, 2)
		changed = {k: v for k, v in values.items() if flt(row.get(k)) != flt(v)}
		if changed:
			frappe.db.set_value("Contract Billing Schedule", row.name, changed, update_modified=False)
