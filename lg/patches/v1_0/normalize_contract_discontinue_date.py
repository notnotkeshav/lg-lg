# Copyright (c) 2026, extension and contributors
# For license information, please see license.txt
"""
CRM Contract.discontinue_date changes from Data to Date. Existing values were free text
in mixed formats (2026-12-15, 31-07-2026, 28-Feb-26, 29/05/2027, 20-8-27), which the
column type change can't convert. This runs pre_model_sync and rewrites them as ISO
dates first; a value that can't be parsed is cleared and logged.
"""

from datetime import datetime

import frappe

FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d-%m-%y", "%d/%m/%Y", "%d/%m/%y", "%d-%b-%y", "%d-%b-%Y")


def parse(value):
	value = value.strip()
	for fmt in FORMATS:
		try:
			return datetime.strptime(value, fmt).date()
		except ValueError:
			continue
	return None


def execute():
	if not frappe.db.has_column("CRM Contract", "discontinue_date"):
		return

	rows = frappe.db.sql(
		"SELECT name, discontinue_date FROM `tabCRM Contract` WHERE discontinue_date IS NOT NULL",
		as_dict=True,
	)
	unparsed = []
	for row in rows:
		raw = str(row.discontinue_date)
		parsed = parse(raw) if raw.strip() else None
		if not parsed:
			if raw.strip():
				unparsed.append(f"{row.name}: {raw!r}")
			new = None
		else:
			new = parsed.isoformat()
		if new != raw:
			frappe.db.sql(
				"UPDATE `tabCRM Contract` SET discontinue_date = %s WHERE name = %s", (new, row.name)
			)

	if unparsed:
		frappe.log_error(
			title="Contract discontinue_date not parseable - cleared",
			message="\n".join(unparsed),
		)
