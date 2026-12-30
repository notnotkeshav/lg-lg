"""Rebuild CRM Contracts and their billing terms from the customer's "AMC Raw data" Excel.

The Excel is the source of truth. Every billed row (invoice) becomes one billing term of a NEW
CRM Contract (draft); the contracts it replaces are marked "Junked" (take a backup first).

How rows become contracts (per Bill To Code + Branch, rows sorted by WTY Start Date):
- Annual amount of a row = Total / billing days * 365, billing days = WTY End - WTY Start + 1.
- A row joins an already planned contract of the same customer / branch when that contract's
  annual amount differs by at most AMOUNT_TOLERANCE, the row starts inside the contract year and
  its period does not overlap a term already in it. Otherwise it starts a new contract.
- Contract = tentative one year from the first row's WTY Start, Payment Frequency from WTY EXT
  Type (nearest standard period by days when unreadable), one term per standard period.
- Each term keeps the standard period (Original Start / End / Days To Bill) next to what Excel
  billed (Excel Start / End / Actual Days) so any difference is on record.
- A row that fits two or more contracts goes into the first; the others are named in a comment
  (activity log) of that contract.
- No customer -> CRM Organization is created, and the ASM + Khushi are mailed once per contract.
"""

import csv
import datetime
import difflib
import os
import re

import frappe
from frappe import _
from frappe.utils import add_days, add_months, date_diff, flt, getdate, now_datetime, today

from lg.lg.contract_totals import MARKED_BY_HAND
from lg.lg.doctype.crm_contract.crm_contract import (
	_amc_cell_date,
	_amc_frequency,
	_amc_name_key,
	_amc_read_rows,
	_billing_cell_text,
	_billing_header_key,
	_billing_ordinal,
)

AMOUNT_TOLERANCE = 100  # rupees
AMOUNT_BASIS = "total"  # what rows are compared on: "total" (Excel Total of the term) or "annual" (annualised)
MAX_OVERLAP_DAYS = 7  # two terms of one contract may touch / overlap by up to this many days
MONTHS = {"Monthly": 1, "Quarterly": 3, "Semi-Annually": 6, "Annually": 12}
STANDARD_DAYS = {"Monthly": 30, "Quarterly": 90, "Semi-Annually": 180, "Annually": 365}  # days to bill of one term
DAY_TOLERANCE = 4  # an Excel period within this many days of the standard one is treated as the standard period
MARKER = "Excel import:"  # first words of the activity-log comment of every contract made here
DEV_RECIPIENT = "payal@extensioncrm.com"  # dev server: every mail goes here
KHUSHI = "khushi.rai@lgepartner.com"
COLUMNS = {
	"zone": ["zone"],
	"branch": ["actual_branch", "branch"],
	"bill_to_code": ["customer_bill_to_code", "bill_to_code"],
	"nerp_code": ["nerp_bill_to_code"],
	"invoice_no": ["invoice_no", "invoice_number"],
	"customer_name": ["customer_name"],
	"wty_start": ["wty_start_date"],
	"wty_end": ["wty_end_date"],
	"total": ["total", "amount"],
	"ext_type": ["wty_ext_type"],
	"invoice_date": ["invoice_date"],
}


# ---- reading the sheet --------------------------------------------------------------------
def _read_sheet(file_url):
	path = frappe.get_doc("File", {"file_url": file_url}).get_full_path()
	rows = _amc_read_rows(path)
	headers = [_billing_header_key(h) for h in (rows[0] if rows else [])]
	index = {}
	for field, aliases in COLUMNS.items():
		pos = next((headers.index(a) for a in aliases if a in headers), None)
		if pos is not None:
			index[field] = pos
	index["category"] = next((i for i, h in enumerate(headers) if h.startswith("amc_category")), None)
	missing = [f for f in ("branch", "nerp_code", "invoice_no", "customer_name", "wty_start", "wty_end", "total") if f not in index]
	if missing:
		frappe.throw(_("Missing column(s) in Excel: {0}").format(", ".join(missing)))

	out, problems, unbilled = [], [], []
	last = {}
	last_invoice_date = None
	last_invoice_no = ""
	for line, row in enumerate(rows[1:], start=2):
		get = lambda f: row[index[f]] if index.get(f) is not None and index[f] < len(row) else None
		text = lambda f: _billing_cell_text(get(f))
		customer, invoice_no = text("customer_name"), text("invoice_no")
		if not (customer or invoice_no or (text("total") and text("wty_start"))):
			continue  # a really empty row
		same_customer = not customer or _amc_name_key(customer) == _amc_name_key(last.get("customer_name"))
		customer = customer or last.get("customer_name", "")
		vals = {}
		for f in ("bill_to_code", "nerp_code", "branch"):
			vals[f] = text(f)
			# blank NERP code always takes the row above; the others only for the same customer
			if not vals[f] and (same_customer or f == "nerp_code") and last.get(f):
				vals[f] = last[f]
		last = {"customer_name": customer, **vals}
		# a row without an Invoice No (customer name blank, or the same customer) belongs to the invoice of the row above
		carried_invoice = False
		if not invoice_no and same_customer and last_invoice_no and _safe_float(get("total")) > 0 and _safe_date(get("wty_start")):
			invoice_no, carried_invoice = last_invoice_no, True
		last_invoice_no = invoice_no
		# Aditya Birla / Reliance Retail rows are imported too: Excel is the source of truth
		start, end = _safe_date(get("wty_start")), _safe_date(get("wty_end"))
		inv_date = _safe_date(get("invoice_date"))
		if inv_date:
			last_invoice_date = inv_date
		elif invoice_no:
			inv_date = last_invoice_date
		total = _safe_float(get("total"))
		rec = {
			"line": line, "customer": customer, "branch": vals["branch"], "carried_invoice": carried_invoice,
			"code": vals["nerp_code"] or vals["bill_to_code"], "invoice_no": invoice_no,
			"invoice_date": inv_date, "start": start, "end": end, "total": total,
			"ext_type": text("ext_type"), "category": _billing_cell_text(row[index["category"]]) if index.get("category") is not None and index["category"] < len(row) else "",
		}
		if not (invoice_no and inv_date):
			unbilled.append(rec)
			continue
		why = None
		if not start:
			why = "WTY Start Date missing or not a date"
		elif not end:
			why = "WTY End Date missing or not a date"
		elif end < start:
			why = "WTY End Date is before WTY Start Date"
		elif not total or total <= 0:
			why = "Total missing or not positive"
		elif not rec["branch"]:
			why = "Branch missing"
		elif not (rec["code"] or customer):
			why = "no Bill To Code and no Customer Name"
		if why:
			rec["why"] = why
			problems.append(rec)
			continue
		rec["days"] = period_days(start, end)
		rec["frequency"] = _frequency(rec)
		_row_amounts(rec, rec["frequency"])
		out.append(rec)
	return out, problems, unbilled


def period_days(start, end):
	"""Days of a period, both ends counted: 30-10-25 to 29-01-26 = 92."""
	return date_diff(end, start) + 1


def _calendar_days(start, frequency):
	"""Days of the standard period that starts on `start`: Jan 1 quarterly = 90."""
	return period_days(start, add_days(add_months(start, MONTHS[frequency]), -1))


def _row_amounts(rec, frequency):
	"""std_days and annual amount of a row for a frequency."""
	rec["std_days"] = _calendar_days(rec["start"], frequency)
	if abs(rec["days"] - rec["std_days"]) <= DAY_TOLERANCE:
		# a regular term: annual = term amount x terms a year (146,250 x 4), no days / 365 maths
		rec["annual"] = flt(rec["total"] * 12 / MONTHS[frequency], 2)
	else:
		# an odd period: Total / billing days x days of that year (366 in a leap year)
		rec["annual"] = flt(rec["total"] / max(rec["days"], 1) * date_diff(add_months(rec["start"], 12), rec["start"]), 2)


def _safe_date(value):
	try:
		return _amc_cell_date(value)
	except Exception:
		return None


def _safe_float(value):
	try:
		return flt(value)
	except Exception:
		return 0


# ---- grouping rows into planned contracts -------------------------------------------------
def _frequency(rec):
	freq = _amc_frequency(rec["ext_type"])
	if freq:
		return freq
	return min(STANDARD_DAYS, key=lambda f: abs(STANDARD_DAYS[f] - rec["days"]))


def _overlap(a_start, a_end, b_start, b_end):
	return date_diff(min(a_end, b_end), max(a_start, b_start)) + 1


def _plan(rows):
	"""Planned contracts: [{key, start, expiry, frequency, annual, rows: [...], also: {row_line: [groups]}}]."""
	by_key = {}
	for r in rows:
		by_key.setdefault((r["code"] or _amc_name_key(r["customer"]), r["branch"]), []).append(r)
	groups = []
	for key, items in by_key.items():
		items.sort(key=lambda r: (r["start"], r["line"]))
		mine = []
		for r in items:
			fits = [
				g for g in mine
				if abs(g["compare"] - r[AMOUNT_BASIS]) <= AMOUNT_TOLERANCE
				and g["start"] <= r["start"] <= g["expiry"]
				and all(_overlap(r["start"], r["end"], t["start"], t["end"]) <= MAX_OVERLAP_DAYS for t in g["rows"])
			]
			if fits:
				fits[0]["rows"].append(r)
				if len(fits) > 1:
					fits[0]["also"].append((r, fits[1:]))
				continue
			freq = _frequency(r)
			mine.append({
				"key": key, "start": r["start"], "expiry": add_days(add_months(r["start"], 12), -1),
				"frequency": freq, "annual": r["annual"], "compare": r[AMOUNT_BASIS], "rows": [r], "also": [],
				"customer": r["customer"], "code": r["code"], "branch": r["branch"], "category": r["category"],
			})
		for g in mine:
			_decide_frequency(g)
		groups.extend(mine)
	return groups


def _decide_frequency(group):
	"""The WTY EXT Type label gives the frequency, unless at least two rows were really billed for another
	one (monthly invoices under a 'Quarterly' label): then the billed periods win."""
	label = group["rows"][0]["frequency"]
	fits = {f: sum(abs(r["days"] - _calendar_days(r["start"], f)) <= DAY_TOLERANCE for r in group["rows"]) for f in MONTHS}
	best = max(fits, key=lambda f: (fits[f], f == label))
	if best != label and fits[best] >= 2 and fits[best] > fits[label]:
		group["frequency"] = best
		group["frequency_changed_from"] = label
	for r in group["rows"]:
		_row_amounts(r, group["frequency"])
	group["annual"] = group["rows"][0]["annual"]


def _slots(group):
	"""Standard period of every slot of the contract year: [(start, end)]."""
	months = MONTHS[group["frequency"]]
	return [
		(add_months(group["start"], k * months), add_days(add_months(group["start"], (k + 1) * months), -1))
		for k in range(12 // months)
	]


def _slot_of(group, row, slots):
	return min(range(len(slots)), key=lambda k: abs(date_diff(row["start"], slots[k][0])))


# ---- matching customers / old contracts ---------------------------------------------------
def _lookups():
	# contracts made by this import are never "old": a rerun must not copy or Junk them
	made_here = set(frappe.db.sql_list("select distinct reference_name from `tabComment` where reference_doctype = 'CRM Contract' and content like %s", (MARKER + "%",)))
	old = frappe.get_all(
		"CRM Contract",
		filters={"docstatus": ["<", 2]},
		fields=["name", "customer", "customer_name", "bill_ship_code", "branch", "start_date", "expiry_date", "amount", "creation"],
	)
	by_code, by_name = {}, {}
	for c in old:
		if c.name in made_here:
			continue
		if not (c.start_date and c.expiry_date):
			continue
		if c.bill_ship_code:
			by_code.setdefault((c.bill_ship_code.strip().lower(), c.branch), []).append(c)
		by_name.setdefault((_amc_name_key(c.customer_name), c.branch), []).append(c)
	orgs = []
	for o in frappe.get_all("CRM Organization", fields=["name", "organization_name", "branch", "creation"], order_by="creation"):
		o["key"], o["raw"] = _org_key(o.organization_name), _raw_key(o.organization_name)
		orgs.append(o)
	# Bill To Code -> customer, from the contracts that existed before the import (any branch)
	code_customer = {}
	for c in old:
		if c.name not in made_here and c.bill_ship_code and c.customer:
			code_customer.setdefault(c.bill_ship_code.strip().lower(), c.customer)
	orgs_index = frappe._dict(orgs=orgs, code_customer=code_customer)
	return by_code, by_name, orgs_index


# ---- one customer, however the sheet spells (or cuts) its name ----------------------------
NAME_NOISE = {"and", "the", "private", "pvt", "limited", "ltd", "p", "co"}
SIMILARITY = 0.93  # SequenceMatcher ratio of two normalised names that counts as the same customer
PREFIX_MIN = 20  # the sheet cuts Customer Name at 40 characters: a cut name is the start of the full one


def _org_key(value):
	"""Name without case, punctuation, spacing, '&' / 'and', and company-form words (Pvt Ltd = Private Limited)."""
	text = re.sub(r"[^a-z0-9 ]+", " ", _billing_cell_text(value).lower().replace("&", " and "))
	return "".join(w for w in text.split() if w not in NAME_NOISE)


def _raw_key(value):
	"""Name without case, punctuation and spacing only (company-form words kept): for cut names."""
	return re.sub(r"[^a-z0-9]+", "", _billing_cell_text(value).lower().replace("&", "and"))


def _same_name(a, b, raw_a="", raw_b=""):
	"""a, b: normalised names (_org_key); raw_a, raw_b: _raw_key of the same names."""
	if not a or not b:
		return False
	if a == b:
		return True
	# the sheet cuts a long name (...PRIVATE LIMIT): the cut one is the start of the full one
	for x, y in ((a, b), (raw_a, raw_b)):
		short, long = sorted((x, y), key=len)
		if len(short) >= PREFIX_MIN and long.startswith(short):
			return True
	short = min(a, b, key=len)
	if len(short) < 8:
		return False
	m = difflib.SequenceMatcher(None, a, b)
	return m.real_quick_ratio() >= SIMILARITY and m.quick_ratio() >= SIMILARITY and m.ratio() >= SIMILARITY


def _find_customer(group, index):
	"""The CRM Organization of THIS branch for the group: same name, else a cut / similar name. Customers are
	per branch: a customer that exists only in another branch does not count (None, a new one is made for
	this branch). A Bill To Code is never used: one code covers unrelated names."""
	key, raw = _org_key(group["customer"]), _raw_key(group["customer"])
	pool = [o for o in index.orgs if o.branch == group["branch"]]
	for o in pool:
		if o.key == key:
			return o.name
	for o in pool:
		if _same_name(key, o.key, raw, o.raw):
			return o.name
	return None


def _industry_elsewhere(group, index):
	"""Industry of the same customer in another branch, when there is one."""
	key = _org_key(group["customer"])
	for o in index.orgs:
		if o.key == key and o.name:
			return frappe.db.get_value("CRM Organization", o.name, "industry")
	return None


def _old_matches(group, by_code, by_name):
	"""Old contracts of the same code (else name) + branch whose period overlaps the new one, best first."""
	cands = by_code.get(((group["code"] or "").lower(), group["branch"]), []) or by_name.get((_amc_name_key(group["customer"]), group["branch"]), [])
	scored = [(_overlap(group["start"], group["expiry"], getdate(c.start_date), getdate(c.expiry_date)), c) for c in cands]
	scored = [(o, c) for o, c in scored if o > 0]
	scored.sort(key=lambda x: (-x[0], abs(flt(x[1].amount) - flt(group["annual"])), x[1].creation))
	return [c for _o, c in scored], cands


def _assign_sources(groups, by_code, by_name):
	"""One old contract per new contract: pairs sorted by amount difference, each old contract used once."""
	pairs = []
	for gi, g in enumerate(groups):
		for c in _old_matches(g, by_code, by_name)[0]:
			pairs.append((abs(flt(c.amount) - flt(g["annual"])), gi, c))
	pairs.sort(key=lambda p: (p[0], p[1], p[2].creation))
	taken_groups, taken_old, out = set(), set(), {}
	for _diff, gi, c in pairs:
		if gi not in taken_groups and c.name not in taken_old:
			out[gi] = c
			taken_groups.add(gi)
			taken_old.add(c.name)
	return out


# ---- building the contract ----------------------------------------------------------------
def _advance_or_post(group):
	r = group["rows"][0]
	mid = add_days(r["start"], r["days"] // 2)
	return "Post" if r["invoice_date"] >= mid else "Advance"


def _old_payments(old_list):
	"""Payment data already recorded (Upload Payment) on the billing terms of the contracts being replaced,
	by invoice number: it belongs to the invoice, so it moves to the new term of the same invoice."""
	out = {}
	for o in old_list:
		for t in frappe.get_all("Contract Billing Schedule", filters={"parent": o.name, "parenttype": "CRM Contract"},
			fields=["invoice_id", "received_amount", "overdue_amount", "payment_date", "invoice_link", "status"]):
			paid = t.status in ("Paid", "Partly Paid")
			has_payment = paid or str(t.received_amount or "").strip() not in ("", "0", "0.0") or flt(t.overdue_amount) != 0
			if t.invoice_id and has_payment:
				out.setdefault(t.invoice_id.strip().lower(), t)
	return out


def _fill_schedule(doc, group, payments=None):
	slots = _slots(group)
	billing_terms = _advance_or_post(group)
	to_pay = flt(flt(doc.amount) / len(slots), 2)  # what one term should bill
	taken = {}
	for r in group["rows"]:
		taken.setdefault(_slot_of(group, r, slots), []).append(r)
	doc.set("billing_schedule", [])
	seq = 0
	for k, (s, e) in enumerate(slots):
		for r in taken.get(k) or [None]:
			seq += 1
			std = period_days(s, e)  # days to bill of this calendar period
			bill_date = s if billing_terms == "Advance" else e
			row = {
				"billing_term": _billing_ordinal(seq), "billing_date": bill_date, "payment_date": str(bill_date),
				"std_start_date": s, "std_end_date": e, "std_days": std, "original_to_pay": to_pay,
			}
			if r:
				row.update({
					"amount": r["total"], "status": "Billed", "invoice_id": r["invoice_no"],
					"billed_date": r["invoice_date"], "excel_start_date": r["start"], "excel_end_date": r["end"],
					"excel_days": r["days"], "annualised_amount": r["annual"],
					"days_variance": r["days"] - std if abs(r["days"] - std) > DAY_TOLERANCE else 0,
					"amount_billed": r["total"], "billing_difference": flt(r["total"] - to_pay, 2),
				})
			else:
				row.update({"amount": to_pay, "status": "Not Billed"})
			p = (payments or {}).get((r or {}).get("invoice_no", "").lower()) if r else None
			if p:
				row["received_amount"], row["overdue_amount"], row["invoice_link"] = p.received_amount, p.overdue_amount, p.invoice_link
				if p.status in ("Paid", "Partly Paid"):
					row["status"], row["payment_date"] = p.status, p.payment_date or row["payment_date"]
				group["payments_carried"] = group.get("payments_carried", 0) + 1
			doc.append("billing_schedule", row)
	doc.billing_terms = billing_terms
	return doc


def _branch_info(branch):
	return frappe.db.get_value("Region Branches", branch, ["region", "branch_head"], as_dict=True)


def _amc_type(category):
	text = (category or "").lower()
	for name in ("Comprehensive", "Economical", "Elite", "Labour", "Operation"):
		if name.lower() in text or (name == "Labour" and ("labor" in text)):
			return name
	return "Others"


def _create_organization(group, info, industry=None):
	org = frappe.get_doc({
		"doctype": "CRM Organization", "organization_name": group["customer"], "industry": industry or "Other",
		"region": info.region, "branch": group["branch"],
	})
	org.insert(ignore_permissions=True)
	org.add_comment("Comment", "{0} customer created from the AMC billing Excel".format(MARKER))  # how the report / merge find it
	return org.name


def _build_contract(group, old, customer, info, payments=None):
	if old:
		doc = frappe.copy_doc(frappe.get_doc("CRM Contract", old.name))
		doc.amended_from = None
		doc.discontinue_date = None
		doc.advance_amount = 0
		doc.advance_start_date = doc.advance_end_date = None
	else:
		org = frappe.db.get_value("CRM Organization", customer, ["organization_name", "industry"], as_dict=True)
		doc = frappe.new_doc("CRM Contract")
		doc.update({
			"customer": customer, "customer_name": org.organization_name, "region": info.region, "branch": group["branch"],
			"industry": org.industry or "Other", "deal_type": "AMC Renewal", "amc_type": _amc_type(group["category"]),
			"user": info.branch_head,
		})
	doc.update({
		"date": today(), "start_date": group["start"], "expiry_date": group["expiry"], "amount": flt(group["annual"], 2),
		"payment_frequency": group["frequency"], "bill_ship_code": group["code"] or None,
		"custom_contract_status": "Active", "docstatus": 0,
	})
	# old contracts can point to records that no longer exist (e.g. a Payment Term code): drop such links
	for df in doc.meta.get_link_fields():
		value = doc.get(df.fieldname)
		if value and df.options != "DocType" and not frappe.db.exists(df.options, value):
			doc.set(df.fieldname, None)
	# old contracts can lack mandatory fields: fill them from the customer / branch / sheet
	org = frappe.db.get_value("CRM Organization", doc.customer, ["organization_name", "industry"], as_dict=True) or {}
	defaults = {
		"user": info.branch_head, "region": info.region, "branch": group["branch"], "amc_type": _amc_type(group["category"]),
		"deal_type": "AMC Renewal", "industry": org.get("industry") or "Other", "customer_name": org.get("organization_name") or group["customer"],
	}
	for field, value in defaults.items():
		if not doc.get(field):
			doc.set(field, value)
	if info.branch_head:
		doc.user = info.branch_head  # the ASM is always the branch head of the branch master, never the old contract's user
	return _fill_schedule(doc, group, payments)


@frappe.whitelist()
def send_new_customer_report(contracts=None):
	"""ONE consolidated mail instead of a mail per contract: every contract made for a customer that was created
	by the import, grouped by ASM, as a table (and a CSV attachment). Production: one mail per ASM with only their
	contracts, Khushi Rai in cc. Dev server: a single mail with all ASM sections, to DEV_RECIPIENT only.
	contracts: names to report; default = all contracts of customers the import created."""
	if isinstance(contracts, str):
		contracts = frappe.parse_json(contracts)
	if not contracts:
		contracts = frappe.db.sql_list(
			"""select c.name from `tabCRM Contract` c join `tabCRM Organization` o on o.name = c.customer
			where o.name in (select distinct reference_name from `tabComment` where reference_doctype = 'CRM Organization' and left(content, 13) = 'Excel import:')
			and c.custom_contract_status != 'Junked' and c.name in
			(select distinct reference_name from `tabComment` where reference_doctype = 'CRM Contract' and left(content, 13) = 'Excel import:')""")
	if not contracts:
		return {"contracts": 0}
	rows = frappe.get_all("CRM Contract", filters={"name": ["in", contracts]}, order_by="user, customer_name",
		fields=["name", "customer", "customer_name", "bill_ship_code", "branch", "start_date", "expiry_date", "amount", "user", "asm_name"])
	billed = dict(frappe.db.sql("select parent, count(*) from `tabContract Billing Schedule` where ifnull(invoice_id, '') != '' group by parent"))
	# "New customer" = no organization of that name anywhere else; otherwise it only exists in another branch
	names = {}
	for o in frappe.get_all("CRM Organization", fields=["name", "organization_name", "branch"]):
		names.setdefault(_org_key(o.organization_name), []).append(o)
	status = {}
	for r in rows:
		elsewhere = sorted({o.branch for o in names.get(_org_key(r.customer_name), []) if o.name != r.customer})
		status[r.name] = "Also exists in {0}; created for this branch".format(", ".join(elsewhere)) if elsewhere else "New customer"
	rows.sort(key=lambda r: (r.user or "", status[r.name] != "New customer", r.customer_name or ""))
	heads = dict(frappe.db.sql("select name, branch_head from `tabRegion Branches`"))
	for r in rows:
		r.user = heads.get(r.branch) or r.user  # the ASM is whoever heads the branch now
	rows.sort(key=lambda r: (r.user or "", status[r.name] != "New customer", r.customer_name or ""))
	by_asm = {}
	for r in rows:
		by_asm.setdefault(r.user or "(no ASM)", []).append(r)
	dev = bool(frappe.conf.get("developer_mode"))

	def xlsx_bytes(items):
		"""The details: one sheet with filters (ASM, branch, customer status ...) and an empty column for the ASM's remark."""
		import io

		from openpyxl import Workbook
		from openpyxl.styles import Font, PatternFill
		from openpyxl.utils import get_column_letter

		wb = Workbook()
		ws = wb.active
		ws.title = "Contracts to check"
		head = ["ASM", "Contract", "Customer", "Customer status", "Bill To Code", "Branch", "Start", "Expiry", "Annual amount", "Billed terms", "Open contract", "ASM remark"]
		ws.append(head)
		for r in items:
			ws.append([r.user, r.name, r.customer_name, status[r.name], r.bill_ship_code, r.branch, r.start_date, r.expiry_date, flt(r.amount), billed.get(r.name, 0), None, None])
			cell = ws.cell(row=ws.max_row, column=11, value="Open")
			cell.hyperlink = frappe.utils.get_url_to_form("CRM Contract", r.name)
			cell.font = Font(color="0563C1", underline="single")
			ws.cell(row=ws.max_row, column=9).number_format = "#,##0.00"
		for c in ws[1]:
			c.font = Font(bold=True, color="FFFFFF")
			c.fill = PatternFill("solid", fgColor="305496")
		ws.freeze_panes = "C2"
		ws.auto_filter.ref = ws.dimensions
		for i, width in enumerate((30, 17, 48, 38, 15, 8, 12, 12, 16, 12, 10, 40), start=1):
			ws.column_dimensions[get_column_letter(i)].width = width
		summary = wb.create_sheet("Summary")
		summary.append(["ASM", "Contracts", "New customers", "Customer exists in another branch"])
		for asm, group in by_asm.items():
			new = sum(1 for r in group if status[r.name] == "New customer")
			summary.append([asm, len(group), new, len(group) - new])
		for c in summary[1]:
			c.font = Font(bold=True)
		for i, width in enumerate((34, 12, 16, 32), start=1):
			summary.column_dimensions[get_column_letter(i)].width = width
		buf = io.BytesIO()
		wb.save(buf)
		return buf.getvalue()

	def counts(items):
		new = sum(1 for r in items if status[r.name] == "New customer")
		return new, len(items) - new

	intro = ("<p>These contracts were created from the AMC billing Excel for customers that did not exist in their branch, so the customer "
		"was created too. The attached Excel lists them (filter by ASM, branch or customer status; the last column is for your remark). "
		"Please check each contract and save it, or raise a query to Khushi Rai.</p>")
	if dev:
		new, copies = counts(rows)
		lines = "".join("<li>{0}: {1}</li>".format(frappe.utils.escape_html(asm), len(group)) for asm, group in by_asm.items())
		frappe.sendmail(recipients=[DEV_RECIPIENT],
			subject="[DEV - production: one mail per ASM, cc {0}] {1} new-customer contracts from the Excel import to check".format(KHUSHI, len(rows)),
			message=intro + "<p><b>{0} contracts</b>: {1} for new customers, {2} for customers that exist in another branch.</p><p>Contracts per ASM:</p><ul>{3}</ul>".format(len(rows), new, copies, lines),
			attachments=[{"fname": "contracts_to_check.xlsx", "fcontent": xlsx_bytes(rows)}])
		return {"contracts": len(rows), "asms": len(by_asm), "mails": 1}
	for asm, items in by_asm.items():
		email = frappe.db.get_value("User", asm, "email") or asm
		new, copies = counts(items)
		frappe.sendmail(recipients=[email], cc=[KHUSHI], subject="{0} new-customer contract(s) from the Excel import to check".format(len(items)),
			message=intro + "<p><b>{0} contracts</b>: {1} for new customers, {2} for customers that exist in another branch.</p>".format(len(items), new, copies),
			attachments=[{"fname": "contracts_to_check.xlsx", "fcontent": xlsx_bytes(items)}])
	return {"contracts": len(rows), "asms": len(by_asm), "mails": len(by_asm)}


@frappe.whitelist()
def start_rebuild(file_url, dry_run=1):
	"""Called by the Upload AMC Billing button (Administrator only). A dry run is answered at once with a
	short report; the live run goes to the long queue (thousands of contracts) and is logged in the Error Log."""
	if frappe.session.user != "Administrator":
		frappe.throw(_("Only Administrator can rebuild contracts from the Excel"), frappe.PermissionError)
	if int(dry_run or 0):
		report = import_contracts_from_excel(file_url, dry_run=1)
		report["new_customer_list"] = report["new_customer_list"][:15]
		return report
	frappe.enqueue(
		"lg.lg.doctype.crm_contract.excel_contract_import.import_contracts_from_excel",
		queue="long", timeout=4 * 3600, file_url=file_url, dry_run=0,
	)
	return {"queued": 1}


LAYOUT_FIELDS = ("Section Break", "Column Break", "HTML", "Tab Break")
CHILD_KEEP_OUT = {"name", "idx", "parent", "parentfield", "parenttype", "creation", "modified", "modified_by", "owner", "docstatus", "doctype"}


def contract_months(start, expiry):
	"""Length of a contract in months (at least 1)."""
	return max(round((date_diff(getdate(expiry), getdate(start)) + 1) / 30.4375), 1)


def rearrange_billing_schedule(doc, unbilled_too=False):
	"""Lay the billing schedule out again on the contract's dates, amount and frequency. Billed terms keep
	their data and move to the standard period nearest their own; unbilled terms are laid out again around
	them. A schedule with nothing billed and not made by the Excel import is left to the form, which follows
	the Pay Term. Returns True when it rearranged."""
	rows = list(doc.get("billing_schedule") or [])
	months = MONTHS.get(doc.payment_frequency)
	if not (rows and months and doc.start_date and doc.expiry_date):
		return False
	is_billed = lambda r: bool(
		r.get("invoice_id") or r.get("excel_start_date")
		or (r.get("status") not in (None, "", "Not Billed") and not r.get("billed_in_term"))
	)
	if not (unbilled_too or any(r.get("std_start_date") or is_billed(r) for r in rows)):
		return False
	start, end = getdate(doc.start_date), getdate(doc.expiry_date)
	n = max(1, round(contract_months(start, end) / months))
	slots = [(add_months(start, k * months), add_days(add_months(start, (k + 1) * months), -1)) for k in range(n)]
	to_pay = flt(flt(doc.amount) / n, 2)
	fields = [df.fieldname for df in frappe.get_meta("Contract Billing Schedule").fields if df.fieldtype not in LAYOUT_FIELDS]
	snap = lambda r: {f: r.get(f) for f in fields}
	billed = [snap(r) for r in rows if is_billed(r)]
	pending = [snap(r) for r in rows if not is_billed(r)]
	placed = {}
	for b in billed:
		anchor = b.get("excel_start_date") or b.get("std_start_date")
		if not anchor and b.get("billing_date"):
			# post billing dates a term at the end of its period
			anchor = add_months(b["billing_date"], -months) if doc.billing_terms == "Post" else b["billing_date"]
		anchor = getdate(anchor or b.get("billed_date") or start)
		placed.setdefault(min(range(n), key=lambda k: abs(date_diff(anchor, slots[k][0]))), []).append(b)
	post = doc.billing_terms == "Post"
	out = []
	for k, (s, e) in enumerate(slots):
		std = period_days(s, e)
		for row in placed.get(k) or [pending.pop(0) if pending else {f: None for f in fields}]:
			# a tick made by hand stays; one set from another term's invoice is worked out again on save
			if row.get("billed_in_term") not in (None, "", MARKED_BY_HAND):
				row["already_billed"] = 0
			old_billing_date = row.get("billing_date")
			row.update({"std_start_date": s, "std_end_date": e, "std_days": std, "original_to_pay": to_pay, "billing_date": e if post else s})
			if is_billed(row):
				days = row.get("excel_days") or 0
				row["days_variance"] = days - std if days and abs(days - std) > DAY_TOLERANCE else 0
				if flt(row.get("amount_billed")):
					row["billing_difference"] = flt(flt(row["amount_billed"]) - to_pay, 2)
			else:
				# keep the days the Pay Term puts between billing and payment
				gap = 0
				if row.get("payment_date") and old_billing_date:
					gap = max(date_diff(row["payment_date"], old_billing_date), 0)
				row.update({"amount": to_pay, "status": "Not Billed", "billed_in_term": None,
					"payment_date": str(add_days(e if post else s, gap))})
			out.append(row)
	doc.set("billing_schedule", [])
	for i, row in enumerate(out, start=1):
		row["billing_term"] = _billing_ordinal(i)
		doc.append("billing_schedule", {k: v for k, v in row.items() if k not in CHILD_KEEP_OUT})
	return True


# ---- entry point --------------------------------------------------------------------------
@frappe.whitelist()
def import_contracts_from_excel(file_url, dry_run=1, limit=0, code=None):
	"""Dry run (default) only plans and reports. dry_run=0 creates contracts, Junks the replaced ones.

	limit: stop after that many planned contracts (testing). code: only this Bill To Code (testing).
	Take a backup first: bench --site lg.local backup.
	"""
	if frappe.session.user != "Administrator":
		frappe.throw(_("Only Administrator can rebuild contracts from the Excel"), frappe.PermissionError)
	dry_run, limit = int(dry_run or 0), int(limit or 0)
	rows, problems, unbilled = _read_sheet(file_url)
	if code:
		rows = [r for r in rows if r["code"] == code]
	groups = _plan(rows)
	groups.sort(key=lambda g: (g["key"], g["start"]))
	if limit:
		groups = groups[:limit]
	by_code, by_name, orgs = _lookups()
	imported = _already_imported_invoices()
	report = {"rows": len(rows), "problems": len(problems), "unbilled": len(unbilled), "contracts": 0, "created": [],
		"new_customers": 0, "with_old_copy": 0, "junked": 0, "multi_match_rows": 0, "variance_terms": 0,
		"skipped_already_imported": 0, "failed": [], "new_customer_list": []}
	lines = []  # csv: one line per excel row
	junked, replacements, new_customer_contracts = set(), {}, []
	for g in groups:
		g["all_rows"] = list(g["rows"])
		g["rows"] = [r for r in g["rows"] if _row_key(r) not in imported]
	report["skipped_already_imported"] = sum(1 for g in groups if not g["rows"])
	already = [r for g in groups for r in g["all_rows"] if _row_key(r) in imported]
	groups = [g for g in groups if g["rows"]]
	sources = _assign_sources(groups, by_code, by_name)
	for gi, g in enumerate(groups):
		report["contracts"] += 1
		report["multi_match_rows"] += len(g["also"])
		info = _branch_info(g["branch"])
		old_list, same_customer = _old_matches(g, by_code, by_name)
		# parallel contracts of one customer / branch copy different old contracts (nearest amount first)
		old = sources.get(gi) or (old_list[0] if old_list else None)
		customer = old.customer if old else (same_customer[0].customer if same_customer else None)
		if customer and frappe.db.get_value("CRM Organization", customer, "branch") != g["branch"]:
			customer = None  # customers are per branch: this one belongs to another branch
		new_customer = False
		if not customer:
			customer = _find_customer(g, orgs)
			new_customer = not customer
		report["new_customers"] += int(new_customer)
		if new_customer:
			report["new_customer_list"].append("{0} | {1} | {2}".format(g["customer"], g["code"], g["branch"]))
		report["with_old_copy"] += int(bool(old))
		for r in g["rows"]:
			report["variance_terms"] += int(abs(r["days"] - r["std_days"]) > DAY_TOLERANCE)
		if dry_run:
			continue
		if not info:
			g["status"], g["error"] = "Failed", "Branch {0} not found in Region Branches".format(g["branch"])
			report["failed"].append("{0}/{1}: {2}".format(g["customer"], g["branch"], g["error"]))
			continue
		frappe.db.savepoint("excel_contract")
		try:
			if new_customer:
				customer = _create_organization(g, info, _industry_elsewhere(g, orgs))
				orgs.orgs.append(frappe._dict(name=customer, branch=g["branch"], key=_org_key(g["customer"]), raw=_raw_key(g["customer"]), organization_name=g["customer"]))
			doc = _build_contract(g, old, customer, info, _old_payments(old_list))
			doc.insert(ignore_permissions=True)
			doc.add_comment("Comment", "{0} created from {1} row(s): {2}{3}".format(
				MARKER, len(g["rows"]), ", ".join(r["invoice_no"] for r in g["rows"]),
				"; copied from {0}".format(old.name) if old else "; no earlier contract" + (", customer created" if new_customer else "")))
			if g.get("payments_carried"):
				doc.add_comment("Comment", "Payment data of {0} term(s) carried over from the replaced contract(s), by invoice number".format(g["payments_carried"]))
			if g.get("frequency_changed_from"):
				doc.add_comment("Comment", "Payment Frequency is {0}: the Excel rows were billed for {0} periods although WTY EXT Type says {1}".format(
					g["frequency"], g["frequency_changed_from"]))
			for o in old_list:
				if o.name not in junked:
					frappe.db.set_value("CRM Contract", o.name, "custom_contract_status", "Junked")
					junked.add(o.name)
				replacements.setdefault(o.name, []).append((doc.name, bool(old and o.name == old.name)))
			g["name"] = doc.name
			g["status"] = "Created"
			for r in g["rows"]:
				lines.append([r["line"], r["invoice_no"], r["customer"], r["code"], r["branch"], r["start"], r["end"], r["days"], r["total"], r["annual"], doc.name])
			report["created"].append(doc.name)
			if len(report["created"]) % 100 == 0:
				frappe.db.commit()  # keep the transaction small; a failed contract still rolls back to its savepoint
			if new_customer:
				new_customer_contracts.append(doc.name)
		except Exception:
			frappe.db.rollback(save_point="excel_contract")
			g["status"], g["error"] = "Failed", frappe.get_traceback().strip().splitlines()[-1]
			report["failed"].append("{0}/{1}: {2}".format(g["customer"], g["branch"], g["error"]))
			frappe.log_error(frappe.get_traceback(), "Excel Contract Import - contract failed")
	report["junked"] = len(junked)
	if not dry_run:
		write_replacement_comments(replacements)
		if new_customer_contracts:
			frappe.db.commit()
			report["report_mail"] = send_new_customer_report(new_customer_contracts)
	if not dry_run:
		_fix_other_matches(groups)
		frappe.db.commit()
	entries = _entries(groups, already, problems, unbilled, dry_run)
	report["csv"] = _write_csv(entries, dry_run)
	_log(file_url, report, entries, dry_run)
	return report


def _fix_other_matches(groups):
	"""The 'also fits' comments named other groups by customer; replace by contract IDs where known."""
	for g in groups:
		for r, others in g.get("also", []):
			ids = [o.get("name") for o in others if o.get("name")]
			if g.get("name") and ids:
				frappe.get_doc("CRM Contract", g["name"]).add_comment(
					"Comment", "Billing term {0} also fits contract(s): {1}".format(r["invoice_no"], ", ".join(ids)))


def _row_key(r):
	"""One Excel row = invoice number + WTY start (one invoice can cover several rows)."""
	return (r["invoice_no"].lower(), str(r["start"]))


def _already_imported_invoices():
	rows = frappe.db.sql(
		"""select lower(trim(s.invoice_id)), s.excel_start_date from `tabContract Billing Schedule` s
		join `tabComment` cm on cm.reference_doctype = 'CRM Contract' and cm.reference_name = s.parent
			and cm.comment_type = 'Comment' and cm.content like %s
		join `tabCRM Contract` c on c.name = s.parent
		where ifnull(s.invoice_id, '') != '' and c.custom_contract_status != 'Junked' and c.docstatus < 2""",
		(MARKER + "%",),
	)
	return {(r[0], str(r[1])) for r in rows}


def _entries(groups, already, problems, unbilled, dry_run):
	"""One log entry per Excel row: what happened to it and why."""
	out = []
	for g in groups:
		status = g.get("status") or ("Planned" if dry_run else "Not processed")
		also = {r["line"]: ", ".join(o.get("name") or "{0} from {1}".format(g["key"][0], o["start"]) for o in others) for r, others in g["also"]}
		for r in g["rows"]:
			notes = []
			if abs(r["days"] - r["std_days"]) > DAY_TOLERANCE:
				notes.append("billed {0} days vs {1} standard (variance {2})".format(r["days"], r["std_days"], r["days"] - r["std_days"]))
			if r["line"] in also:
				notes.append("also fits {0}; kept in the first".format(also[r["line"]]))
			if g.get("frequency_changed_from"):
				notes.append("frequency {0} from billed periods, label said {1}".format(g["frequency"], g["frequency_changed_from"]))
			if r.get("carried_invoice"):
				notes.append("no Invoice No in the Excel: invoice number and date taken from the row above")
			if g.get("error"):
				notes.append(g["error"])
			out.append(_entry(r, r.get("status") or status, r.get("contract") or g.get("name", ""), "; ".join(notes + r.get("notes", []))))
	out += [_entry(r, "Skipped", "", "invoice already imported earlier") for r in already]
	out += [_entry(r, "Data problem", "", r["why"]) for r in problems]
	out += [_entry(r, "Skipped", "", "not billed yet: no Invoice No / Invoice Date") for r in unbilled]
	out.sort(key=lambda e: e["line"])
	return out


def _entry(r, status, contract, note):
	return {"line": r["line"], "invoice": r["invoice_no"], "customer": r["customer"], "code": r["code"], "branch": r["branch"],
		"start": r.get("start"), "end": r.get("end"), "days": r.get("days"), "std_days": r.get("std_days"), "total": r.get("total"),
		"annual": r.get("annual"), "status": status, "contract": contract, "note": note}


CSV_HEAD = ["line", "invoice", "customer", "code", "branch", "start", "end", "days", "std_days", "total", "annual", "status", "contract", "note"]


def _write_csv(entries, dry_run):
	"""Every Excel row with its outcome, kept in private files for later validation."""
	name = "excel_contract_import_{0}_{1}.csv".format("dryrun" if dry_run else "live", now_datetime().strftime("%Y%m%d_%H%M%S"))
	path = os.path.join(frappe.get_site_path("private", "files"), name)
	with open(path, "w", newline="") as fh:
		w = csv.writer(fh)
		w.writerow(["Excel row", "Invoice", "Customer", "Bill To Code", "Branch", "WTY Start", "WTY End", "Excel Days", "Standard Days", "Total", "Annualised", "Status", "Contract", "Note"])
		w.writerows([[e[k] for k in CSV_HEAD] for e in entries])
	return "/private/files/" + name


def _log(file_url, report, entries, dry_run):
	"""Error Log (search "Excel Contract Import"): a summary, then one entry per outcome, a line per Excel row."""
	run = "{0} by {1} - {2}".format(now_datetime(), frappe.session.user, "DRY RUN" if dry_run else "LIVE")
	head = "File: {0}\nRun: {1}\nCSV with every row: {2}\n".format(file_url, run, report.get("csv"))
	summary = ["{0}: {1}".format(k, v) for k, v in report.items() if k not in ("created", "failed", "new_customer_list", "csv")]
	frappe.log_error(message=head + "\n".join(summary), title="Excel Contract Import - Summary ({0})".format("dry run" if dry_run else "live"))
	line = lambda e: "Row {line}: {invoice} {customer} ({code}, {branch}) {contract} - {note}".format(**{k: ("" if v is None else v) for k, v in e.items()})
	groups = {
		"Failed": [e for e in entries if e["status"] == "Failed"],
		"Data Problems": [e for e in entries if e["status"] == "Data problem"],
		"Not Billed Yet": [e for e in entries if e["note"].startswith("not billed")],
		"Already Imported": [e for e in entries if e["note"].startswith("invoice already")],
		"Day Variance": [e for e in entries if "variance" in e["note"]],
		"Also Fits Another Contract": [e for e in entries if "also fits" in e["note"]],
		"Frequency From Billed Periods": [e for e in entries if "frequency" in e["note"]],
	}
	for title, items in groups.items():
		if items:
			frappe.log_error(message=head + "\n".join(line(e) for e in items), title="Excel Contract Import - {0} ({1})".format(title, len(items)))
	extra = []
	if report["new_customer_list"]:
		extra.append("Customers created (name | code | branch):\n" + "\n".join(report["new_customer_list"]))
	if report["failed"]:
		extra.append("Contracts that failed:\n" + "\n".join(report["failed"]))
	if extra:
		frappe.log_error(message=head + "\n\n".join(extra), title="Excel Contract Import - Customers And Failures")


@frappe.whitelist()
def audit_import(file_url):
	"""Check the sheet against the database after an import: every Excel row gets one log entry, Imported
	(with the contract that carries its invoice) or Missing (why). Writes the CSV and the Error Log entries."""
	if frappe.session.user != "Administrator":
		frappe.throw(_("Only Administrator can audit the Excel import"), frappe.PermissionError)
	rows, problems, unbilled = _read_sheet(file_url)
	holders = {}
	for invoice, start, parent in frappe.db.sql(
		"""select lower(trim(s.invoice_id)), s.excel_start_date, s.parent from `tabContract Billing Schedule` s
		join `tabCRM Contract` c on c.name = s.parent
		where ifnull(s.invoice_id, '') != '' and c.custom_contract_status != 'Junked' and c.docstatus < 2
		and exists (select 1 from `tabComment` cm where cm.reference_doctype = 'CRM Contract' and cm.reference_name = s.parent
			and cm.comment_type = 'Comment' and cm.content like %s)""",
		(MARKER + "%",),
	):
		holders.setdefault((invoice, str(start)), []).append(parent)
	groups = _plan(rows)
	imported = missing = 0
	for g in groups:
		for r in g["rows"]:
			found = holders.get(_row_key(r))
			if found:
				r["status"], r["contract"] = "Imported", ", ".join(sorted(set(found)))
				imported += 1
			else:
				r["status"], r["notes"] = "Missing", ["no imported contract carries this invoice (the contract failed, or the row was not imported)"]
				missing += 1
	entries = _entries(groups, [], problems, unbilled, False)
	report = {"rows": len(rows), "imported": imported, "missing": missing, "problems": len(problems), "unbilled": len(unbilled),
		"contracts": len({e["contract"] for e in entries if e["status"] == "Imported"}), "failed": [], "new_customer_list": []}
	report["csv"] = _write_csv(entries, False)
	_log(file_url, report, entries, False)
	frappe.log_error(
		message="File: {0}\nCSV: {1}\n".format(file_url, report["csv"]) + "\n".join(
			"Row {0}: {1} {2} ({3}, {4}) - {5}".format(e["line"], e["invoice"], e["customer"], e["code"], e["branch"], e["note"])
			for e in entries if e["status"] == "Missing"),
		title="Excel Contract Import - Audit Missing ({0})".format(missing))
	return report


@frappe.whitelist()
def merge_duplicate_customers(dry_run=1):
	"""Merge the CRM Organizations that the import created for a customer that already existed (or that it
	created twice because the sheet cut the name): same Bill To Code, or same / cut / similar name in the
	same branch. Only import-created organizations are merged away; the survivor is the pre-existing one,
	else the one with the longest name. Contracts, links and the contract's customer name follow."""
	if frappe.session.user != "Administrator":
		frappe.throw(_("Only Administrator can merge customers"), frappe.PermissionError)
	dry_run = int(dry_run or 0)
	marker_contracts = frappe.db.sql_list("select distinct reference_name from `tabComment` where reference_doctype = 'CRM Contract' and content like %s", (MARKER + "%",))
	# customers the import created (marked by a comment when it made them), never customers that existed before
	made = set(frappe.db.sql_list("select distinct reference_name from `tabComment` where reference_doctype = 'CRM Organization' and left(content, 13) = 'Excel import:'"))
	orgs = frappe.get_all("CRM Organization", fields=["name", "organization_name", "branch", "creation"], order_by="creation")
	for o in orgs:
		o["key"], o["raw"] = _org_key(o.organization_name), _raw_key(o.organization_name)
	by_name = {o.name: o for o in orgs}
	parent = {o.name: o.name for o in orgs}

	def find(x):
		while parent[x] != x:
			parent[x] = parent[parent[x]]
			x = parent[x]
		return x

	for m in made:
		o = by_name[m]
		# same / cut / similar name in the same branch (customers are per branch); a Bill To Code never decides
		mates = [x for x in orgs if x.name != m and (x.branch == o.branch and (x.key == o.key or _same_name(o.key, x.key, o.raw, x.raw)))]
		if mates:
			best = sorted(mates, key=lambda x: (x.name in made, -difflib.SequenceMatcher(None, o.key, x.key).ratio()))[0]
			parent[find(m)] = find(best.name)
	clusters = {}
	for o in orgs:
		clusters.setdefault(find(o.name), []).append(o)
	plan = []
	for members in clusters.values():
		made_members = [o for o in members if o.name in made]
		if len(members) < 2 or not made_members:
			continue
		old_ones = [o for o in members if o.name not in made]
		keep = old_ones[0] if old_ones else max(made_members, key=lambda o: (len(o.organization_name or ""), -o.creation.timestamp()))
		longest = max(members, key=lambda o: len(o.organization_name or "")).organization_name
		plan.append({"keep": keep.name, "keep_name": keep.organization_name, "merge": [o.name for o in made_members if o.name != keep.name],
			"names": [o.organization_name for o in made_members if o.name != keep.name], "set_name": longest if keep.name in made and longest != keep.organization_name else None})
	if not dry_run:
		for p in plan:
			for old in p["merge"]:
				contracts = frappe.get_all("CRM Contract", filters={"customer": old}, pluck="name")
				frappe.rename_doc("CRM Organization", old, p["keep"], merge=True, force=True)
				for c in contracts:
					frappe.db.set_value("CRM Contract", c, {"customer": p["keep"], "customer_name": p["set_name"] or p["keep_name"]}, update_modified=False)
					frappe.get_doc("CRM Contract", c).add_comment("Comment", "Customer {0} merged into {1}: same customer spelled differently in the Excel".format(old, p["keep"]))
			if p["set_name"]:
				frappe.db.set_value("CRM Organization", p["keep"], "organization_name", p["set_name"], update_modified=False)
		frappe.db.commit()
	frappe.log_error(message="\n".join("{0} <- {1}  ({2})".format(p["keep"], ", ".join(p["merge"]), " | ".join(p["names"])) for p in plan),
		title="Excel Contract Import - Customer Merge {0} ({1} groups)".format("preview" if dry_run else "done", len(plan)))
	return {"groups": len(plan), "orgs_merged": sum(len(p["merge"]) for p in plan), "sample": plan[:8]}


def write_replacement_comments(replacements):
	"""replacements: {old contract: [(new contract, details copied from it?), ...]}.
	One comment on each old contract naming the contracts that took its place, one on each new contract naming
	the old contracts it replaces, so the activity log reads the same from both sides."""
	by_new = {}
	for old, news in replacements.items():
		for new, copied in news:
			by_new.setdefault(new, []).append((old, copied))
	for old, news in replacements.items():
		frappe.get_doc("CRM Contract", old).add_comment("Comment", "Junked by the Excel billing import (the Excel is the source of truth). "
			"These new contracts cover the same customer, branch and period and took its place: {0}.".format(
				", ".join(n + (" (details copied from this contract)" if copied else "") for n, copied in sorted(news))))
	for new, olds in by_new.items():
		frappe.get_doc("CRM Contract", new).add_comment("Comment", "Replaces (now Junked): {0}.".format(
			", ".join(o + (" (details copied from it)" if copied else "") for o, copied in sorted(olds))))


@frappe.whitelist()
def rewrite_replacement_comments(dry_run=1):
	"""Repair: turn the one-comment-per-pair 'Junked: replaced by ...' comments into one comment per contract."""
	if frappe.session.user != "Administrator":
		frappe.throw(_("Only Administrator can rewrite these comments"), frappe.PermissionError)
	rows = frappe.db.sql("select name, reference_name, content from `tabComment` where reference_doctype = 'CRM Contract' and comment_type = 'Comment' and content like 'Junked: replaced by %'", as_dict=True)
	replacements = {}
	for r in rows:
		m = re.match(r"Junked: replaced by (CNT-\d{4}-\d+)( - details copied from this contract)?", r.content)
		if m:
			replacements.setdefault(r.reference_name, []).append((m.group(1), bool(m.group(2))))
	if not int(dry_run or 0):
		frappe.db.delete("Comment", {"name": ["in", [r.name for r in rows]]})
		write_replacement_comments(replacements)
		frappe.db.commit()
	return {"old_contracts": len(replacements), "old_comments_replaced": len(rows)}


@frappe.whitelist()
def correct_branches(file_url, dry_run=1):
	"""Repair: the Excel is the source of truth for the branch. Every imported contract whose branch (or whose
	customer's branch) differs from the branch of its Excel rows is moved to the customer of the Excel branch
	(found by name, else created for that branch) and gets that branch, its region, the branch head as user."""
	if frappe.session.user != "Administrator":
		frappe.throw(_("Only Administrator can correct branches"), frappe.PermissionError)
	dry_run = int(dry_run or 0)
	rows, _p, _u = _read_sheet(file_url)
	excel_branch = {r["invoice_no"].lower(): r["branch"] for r in rows}
	_bc, _bn, index = _lookups()
	org_branch = {o.name: o.branch for o in index.orgs}
	contracts = frappe.db.sql(
		"""select c.name, c.branch, c.region, c.customer, c.customer_name, c.user, c.bill_ship_code
		from `tabCRM Contract` c where c.custom_contract_status != 'Junked' and c.docstatus < 2 and c.name in
		(select distinct reference_name from `tabComment` where reference_doctype = 'CRM Contract' and left(content, 13) = 'Excel import:')""",
		as_dict=True)
	invoices = {}
	for parent, inv in frappe.db.sql("select parent, invoice_id from `tabContract Billing Schedule` where ifnull(invoice_id, '') != '' and parenttype = 'CRM Contract'"):
		invoices.setdefault(parent, []).append(inv.lower())
	report = {"checked": len(contracts), "moved": 0, "customers_created": 0, "already_right": 0, "no_excel_branch": 0, "failed": []}
	lines, planned_new = [], set()
	for c in contracts:
		xb = next((excel_branch[i] for i in invoices.get(c.name, []) if i in excel_branch), None)
		if not xb:
			report["no_excel_branch"] += 1
			continue
		if c.branch == xb and org_branch.get(c.customer) == xb:
			report["already_right"] += 1
			continue
		info = _branch_info(xb)
		if not info:
			report["failed"].append("{0}: branch {1} not found in Region Branches".format(c.name, xb))
			continue
		name = frappe.db.get_value("CRM Organization", c.customer, "organization_name") or c.customer_name
		group = {"customer": name, "branch": xb, "code": c.bill_ship_code}
		target = _find_customer(group, index)
		created = False
		if not target:
			created = True
			key = (_org_key(name), xb)
			if key not in planned_new or not dry_run:
				report["customers_created"] += 1
				planned_new.add(key)
			if not dry_run:
				try:
					target = _create_organization(group, info, frappe.db.get_value("CRM Organization", c.customer, "industry"))
					index.orgs.append(frappe._dict(name=target, branch=xb, key=_org_key(name), raw=_raw_key(name), organization_name=name))
					org_branch[target] = xb
				except Exception:
					report["failed"].append("{0}: {1}".format(c.name, frappe.get_traceback().strip().splitlines()[-1]))
					continue
		report["moved"] += 1
		lines.append("{0}: branch {1} -> {2}, customer {3} -> {4}{5}".format(c.name, c.branch, xb, c.customer, target or "(new for " + xb + ")", " (customer created)" if created else ""))
		if dry_run:
			continue
		full_name = frappe.db.get_value("CRM Organization", target, "organization_name")
		asm_name = frappe.db.get_value("User", info.branch_head, "full_name") if info.branch_head else None
		frappe.db.set_value("CRM Contract", c.name, {"customer": target, "customer_name": full_name, "branch": xb, "region": info.region,
			"user": info.branch_head or c.user, "asm_name": asm_name}, update_modified=False)
		frappe.get_doc("CRM Contract", c.name).add_comment("Comment", "Branch corrected as per the Excel: {0} -> {1}; customer {2} -> {3}; region {4}; ASM {5}.".format(
			c.branch, xb, c.customer, target, info.region, info.branch_head))
		if report["moved"] % 100 == 0:
			frappe.db.commit()
	if not dry_run:
		frappe.db.commit()
	frappe.log_error(message="\n".join(lines), title="Excel Contract Import - Branch Correction {0} ({1} contracts)".format("preview" if dry_run else "done", report["moved"]))
	report["sample"] = lines[:6]
	return report


@frappe.whitelist()
def junk_unreplaced(dry_run=1):
	"""After the branches were corrected: old (not import-made) contracts that are not Junked yet but have an
	imported contract with the same Bill To Code, the same branch and an overlapping period are replaced by it."""
	if frappe.session.user != "Administrator":
		frappe.throw(_("Only Administrator can Junk contracts"), frappe.PermissionError)
	frappe.db.sql("set sql_big_selects = 1")
	pairs = frappe.db.sql(
		"""select o.name old, n.name new from `tabCRM Contract` o
		join `tabCRM Contract` n on lower(trim(n.bill_ship_code)) = lower(trim(o.bill_ship_code)) and n.branch = o.branch
			and n.start_date <= o.expiry_date and n.expiry_date >= o.start_date
		where ifnull(o.bill_ship_code, '') != '' and o.custom_contract_status != 'Junked' and n.custom_contract_status != 'Junked'
			and o.docstatus < 2 and n.docstatus < 2
			and n.name in (select distinct reference_name from `tabComment` where reference_doctype = 'CRM Contract' and left(content, 13) = 'Excel import:')
			and o.name not in (select distinct reference_name from `tabComment` where reference_doctype = 'CRM Contract' and left(content, 13) = 'Excel import:')""",
		as_dict=True)
	replacements = {}
	for p in pairs:
		replacements.setdefault(p.old, []).append((p.new, False))
	if not int(dry_run or 0):
		for old in replacements:
			frappe.db.set_value("CRM Contract", old, "custom_contract_status", "Junked")
		write_replacement_comments(replacements)
		frappe.db.commit()
	return {"old_contracts_to_junk": len(replacements), "pairs": len(pairs)}


@frappe.whitelist()
def cancel_single_mails(dry_run=1):
	"""The per-contract review mails that were queued before the consolidated report existed: cancel the unsent ones."""
	if frappe.session.user != "Administrator":
		frappe.throw(_("Only Administrator can cancel mails"), frappe.PermissionError)
	names = frappe.db.sql_list(
		"""select q.name from `tabEmail Queue` q where q.status in ('Not Sent', 'Sending') and q.reference_doctype = 'CRM Contract'
		and q.message like %s""", ("%created from Excel for%please check and save%",))
	if not int(dry_run or 0) and names:
		frappe.db.sql("update `tabEmail Queue` set status = 'Cancelled' where name in %s", (tuple(names),))
		frappe.db.commit()
	return {"cancelled" if not int(dry_run or 0) else "would_cancel": len(names)}
