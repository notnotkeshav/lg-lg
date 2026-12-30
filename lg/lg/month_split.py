"""
Month-wise share of each billing term of a CRM Contract. Stored as JSON on the billing schedule row
(month_split_json, shown as a table inside the row) and as one row per term and month in the
contract's Month-wise Breakup table, for analysis.

Every day of a term's original period is worth original_to_pay / std_days, both ends counted:
30-10-25 to 29-01-26 is Oct 2, Nov 30, Dec 31, Jan 29 = 92 days.
"""

import datetime
import json

import frappe
from frappe.utils import add_days, flt, getdate, date_diff, get_last_day

from lg.lg.contract_totals import MARKED_BY_HAND, has_own_invoice
from lg.lg.report.net_revenue.net_revenue import get_invoices, set_billing_periods, set_invoice_details

BREAKUP = "CRM Contract Month Split"


def get_periods(contract, rows):
	"""
	{row name: (start, end, amount to pay)}. Rows from the Excel carry their original period and amount;
	for the others the period follows from the billing dates, and the amount is the term's amount.
	"""
	dated = sorted((r for r in rows if r.billing_date), key=lambda r: (getdate(r.billing_date), r.idx))
	terms = [frappe._dict(name=r.name, billing_date=r.billing_date) for r in dated]
	if terms:
		set_billing_periods(contract, terms)
	derived = {t.name: (t.period_from, t.period_to) for t in terms}

	periods = {}
	for row in rows:
		if row.std_start_date and row.std_end_date:
			start, end = getdate(row.std_start_date), getdate(row.std_end_date)
		elif row.name in derived:
			start, end = derived[row.name]
		else:
			continue
		periods[row.name] = (start, end, flt(row.original_to_pay) or flt(row.amount))
	return periods


def get_billed_ranges(rows, periods):
	"""Date ranges already invoiced: the Excel period of each invoice, else the term's own period."""
	ranges = []
	for row in rows:
		if row.billed_in_term and row.name in periods:
			ranges.append(periods[row.name][:2])
		elif has_own_invoice(row):
			if row.excel_start_date and row.excel_end_date:
				ranges.append((getdate(row.excel_start_date), getdate(row.excel_end_date)))
			elif row.name in periods:
				ranges.append(periods[row.name][:2])
	return ranges


def split_by_month(start, end, amount, billed_ranges):
	"""[{month, days, share, not_billed}] for one term."""
	total_days = (end - start).days + 1
	months = {}
	for offset in range(total_days):
		day = add_days(start, offset)
		counts = months.setdefault((day.year, day.month), [0, 0])
		counts[0] += 1
		if not any(first <= day <= last for first, last in billed_ranges):
			counts[1] += 1

	out, days_so_far, share_so_far = [], 0, 0.0
	for (year, month), (days, unbilled_days) in months.items():
		# rounded on the running total, so the months add up to the amount exactly
		days_so_far += days
		running = flt(amount * days_so_far / total_days, 2)
		share = flt(running - share_so_far, 2)
		share_so_far = running
		out.append({
			"month": getdate("{0}-{1:02d}-01".format(year, month)).strftime("%b %y"),
			"days": days,
			"share": share,
			"not_billed": flt(share * unbilled_days / days, 2),
		})
	return out


MONEY = ("share", "billing_share", "actual_share", "billed", "not_billed", "invoiced", "paid", "payment_pending")


def month_status(values):
	"""Not Billed, Partly Billed, Billed, Partly Paid or Paid: unbilled days come before payment, as on the contract."""
	if values["billed"] <= 0 and values["invoiced"] <= 0:
		return "Not Billed"
	if values["billed"] > 0 and values["not_billed"] > 0:
		return "Partly Billed"
	# differences under a rupee are rounding
	if values["invoiced"] > 0 and values["payment_pending"] < 1:
		return "Paid"
	return "Partly Paid" if values["paid"] > 0 else "Billed"


def get_split(contract, rows, breakup=None):
	"""
	{row name: [months]}. A term that invoiced later terms in advance lists their months too, so one bill
	for five years shows all sixty months. Rows sharing a period (monthly bills in a quarter) show it once.
	"""
	periods = get_periods(contract, rows)
	breakup = get_breakup(contract, rows) if breakup is None else breakup
	out = {}
	for row in rows:
		if row.name not in periods:
			continue
		own = {periods[row.name][:2]}
		if has_own_invoice(row):
			own.update(periods[r.name][:2] for r in covered_by(row, rows) if r.name in periods)
		months = {}
		for part in breakup:
			if (part["period_start"], part["period_end"]) not in own:
				continue
			# two terms can meet inside one month
			total = months.setdefault(part["month_label"], {"month": part["month_label"], "days": 0, **dict.fromkeys(MONEY, 0.0)})
			total["days"] += part["days"]
			for key in MONEY:
				total[key] = flt(total[key] + part[key], 2)
			total["status"] = month_status(total)
		out[row.name] = list(months.values())
	return out


def covered_by(row, rows):
	"""Later terms that this row's invoice billed in advance."""
	label = "{0} ({1})".format(row.billing_term, row.invoice_id) if row.invoice_id else row.billing_term
	return [r for r in rows if r.billed_in_term == label]


def get_breakup(contract, rows):
	"""Rows of the Month-wise Breakup table: every term period once, so the table can be summed."""
	periods = get_periods(contract, rows)
	billed_ranges = get_billed_ranges(rows, periods)
	terms = {}
	for row in rows:
		if row.name in periods:
			terms.setdefault(periods[row.name], []).append(row)

	out = []
	for (start, end, amount), members in sorted(terms.items()):
		invoices = dict.fromkeys(r.invoice_id or r.billed_in_term for r in members)
		for part in split_by_month(start, end, amount, billed_ranges):
			out.append({
				"billing_term": members[0].billing_term,
				"invoice_id": ", ".join(i for i in invoices if i) or None,
				"period_start": start,
				"period_end": end,
				"month": getdate(datetime.datetime.strptime(part["month"], "%b %y")),
				"month_label": part["month"],
				"days": part["days"],
				"share": part["share"],
				"billed": flt(part["share"] - part["not_billed"], 2),
				"not_billed": part["not_billed"],
				"invoiced": 0.0,
				"paid": 0.0,
				"payment_pending": 0.0,
			})
	invoices = add_payments(out, rows, periods)
	add_billing_share(out, invoices, "billing_share")
	add_billing_share(out, invoices, "actual_share", capped=True)
	set_billed_money(out, rows, periods)
	for part in out:
		part["status"] = month_status(part)
	return out


def set_billed_money(breakup, rows, periods):
	"""
	Billed is the money invoiced for the month, so a term invoiced for less than its amount is Partly Billed
	even when the invoice covers all its days. Terms ticked "Already Billed" by hand have no invoice to read
	and stay counted by days.
	"""
	by_hand = {periods[r.name][:2] for r in rows if r.billed_in_term == MARKED_BY_HAND and r.name in periods}
	terms = {}
	for part in breakup:
		terms.setdefault((part["period_start"], part["period_end"]), []).append(part)
	for key, parts in terms.items():
		if key in by_hand:
			continue
		short = flt(sum(p["share"] - p["invoiced"] for p in parts), 2)
		weights = [max(p["share"] - p["invoiced"], 0) for p in parts]
		# differences under a rupee are rounding
		not_billed = spread(short, weights) if short >= 1 else [0.0] * len(parts)
		for part, rest in zip(parts, not_billed):
			part["billed"], part["not_billed"] = part["invoiced"], rest


def add_payments(breakup, rows, periods):
	"""
	Spread what each invoice billed and received over the months it covers, in proportion to each
	month's share of the invoiced days. Taken from the same invoice data as the contract's totals.
	"""
	terms = [frappe._dict(r if isinstance(r, dict) else r.as_dict()) for r in rows]
	invoices = get_invoices(terms)
	billed = []
	for row, term in zip(rows, terms):
		set_invoice_details(term, invoices)
		if not term.billed_on or row.name not in periods:
			continue
		group = [row] + covered_by(row, rows)
		keys = {periods[r.name][:2] for r in group if r.name in periods}
		parts = [p for p in breakup if (p["period_start"], p["period_end"]) in keys]
		ranges = get_billed_ranges(group, periods)
		weights = [p["share"] * days_within(p, ranges) / p["days"] for p in parts]
		if not sum(weights):
			# the Excel period lies outside the term: spread over the whole term
			weights = [p["share"] or p["days"] for p in parts]

		invoiced = flt(term.invoice_amount, 2)
		billed.append((term.billed_on, invoiced))
		paid = flt(sum(amount for _paid_on, amount in term.payments), 2)
		# an invoice short of the terms it covers fills them in order, so the shortfall lands on the last
		short = sum(weights) - invoiced >= 1
		for key, total in (("invoiced", invoiced), ("paid", paid)):
			amounts = fill_in_order(total, parts, weights) if short else spread(total, weights)
			for part, amount in zip(parts, amounts):
				part[key] = flt(part[key] + amount, 2)
	for part in breakup:
		part["payment_pending"] = flt(part["invoiced"] - part["paid"], 2)
	return billed


def add_billing_share(breakup, invoices, key, capped=False):
	"""
	Share counted by billing: the month of a billed date takes the share earned up to that month's end (figures
	are read by month, not by day) and not yet counted. Money invoiced beyond that is an advance: it covers the following days in their own months.
	Uncapped this is the ideal figure, as if every invoice was for the right amount; `capped` never counts
	more than has been invoiced. `invoices` is [(billed date, amount)].
	"""
	spans = []
	for part in breakup:
		first = max(part["month"], part["period_start"])
		spans.append((first, add_days(first, part["days"] - 1)))

	def earned(upto):
		return sum(
			part["share"] * min(max(date_diff(upto, first) + 1, 0), part["days"]) / part["days"]
			for part, (first, _last) in zip(breakup, spans)
		)

	events = sorted(invoices)
	invoiced = counted = 0.0
	through = None  # end of the latest billed month
	for index, (part, (first, last)) in enumerate(zip(breakup, spans)):
		value = 0.0
		# a date after the contract's last day is counted in the last row
		while events and (events[0][0] <= last or index == len(breakup) - 1):
			date, amount = events.pop(0)
			invoiced += amount
			through = get_last_day(date)
			due = min(earned(through), invoiced) if capped else earned(through)
			catch_up = max(due - counted, 0)
			value += catch_up
			counted += catch_up
		# the days of this row not already counted with a billed month
		start = add_days(first, -1)
		own = max(earned(last) - earned(max(through, start) if through else start), 0)
		advance = max(min(own, invoiced - counted), 0)
		counted += advance
		part[key] = flt(value + advance, 2)



def days_within(part, ranges):
	"""Days of a breakup row's month and term that fall inside the date ranges."""
	first = max(part["month"], part["period_start"])
	return sum(
		1
		for offset in range(part["days"])
		if any(start <= add_days(first, offset) <= end for start, end in ranges)
	)


def fill_in_order(total, parts, weights):
	"""`total` given to each term period in turn, up to its weight, and divided by weight inside it."""
	out, start = [], 0
	while start < len(parts):
		end = start + 1
		while end < len(parts) and parts[end]["period_start"] == parts[start]["period_start"]:
			end += 1
		own = weights[start:end]
		given = flt(min(total, sum(own)), 2)
		out += spread(given, own) if sum(own) else [0.0] * len(own)
		total = flt(total - given, 2)
		start = end
	return out


def spread(total, weights):
	"""`total` divided by the weights, rounded on the running total so the parts add up exactly."""
	whole, running, given, out = sum(weights), 0.0, 0.0, []
	for weight in weights:
		running += weight
		upto = flt(total * running / whole, 2)
		out.append(flt(upto - given, 2))
		given = upto
	return out


def _comparable(row):
	return (
		row.get("billing_term"), row.get("invoice_id") or None, str(row.get("period_start")), str(row.get("period_end")),
		str(row.get("month")), row.get("days"), row.get("status"), *(flt(row.get(key), 2) for key in MONEY if key != "invoiced"),  # not a column, only worked with
	)


def store_breakup(doc, breakup):
	"""Replace the contract's Month-wise Breakup rows when they no longer match the billing schedule."""
	filters = {"parent": doc.name, "parenttype": "CRM Contract", "parentfield": "month_breakup"}
	stored = frappe.get_all(BREAKUP, filters=filters, fields=["*"], order_by="idx")
	if [_comparable(r) for r in stored] == [_comparable(r) for r in breakup]:
		return
	frappe.db.delete(BREAKUP, filters)
	# written directly, so a submitted contract is not re-validated; kept on doc for a later save
	doc.set("month_breakup", [])
	for values in breakup:
		row = doc.append("month_breakup", values)
		row.docstatus = doc.docstatus
		row.db_insert()


def store_split(doc):
	"""Keep month_split_json of the billing rows and the Month-wise Breakup of the contract current."""
	rows = doc.get("billing_schedule") or []
	breakup = get_breakup(doc, rows)
	split = get_split(doc, rows, breakup)
	for row in rows:
		value = json.dumps(split[row.name]) if row.name in split else None
		stored = row.get("month_split_json")
		if (json.loads(stored) if stored else None) != (json.loads(value) if value else None):
			frappe.db.set_value("Contract Billing Schedule", row.name, "month_split_json", value, update_modified=False)
			row.month_split_json = value
	store_breakup(doc, breakup)


def update_on_save(doc, method=None):
	store_split(doc)


def update_from_invoice(doc, method=None):
	"""Receipts are recorded on the Invoice: refresh the contract it belongs to."""
	if doc.amc_contract_id and frappe.db.exists("CRM Contract", doc.amc_contract_id):
		update_contract_split(doc.amc_contract_id)


def update_contract_split(name):
	store_split(frappe.get_doc("CRM Contract", name))


def update_all():
	for i, name in enumerate(frappe.get_all("CRM Contract", pluck="name"), start=1):
		update_contract_split(name)
		if i % 500 == 0:
			frappe.db.commit()


@frappe.whitelist()
def get_month_split(contract):
	doc = frappe.get_doc("CRM Contract", contract)
	doc.check_permission("read")
	return get_split(doc, doc.billing_schedule)
