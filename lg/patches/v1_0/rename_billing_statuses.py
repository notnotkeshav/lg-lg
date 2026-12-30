import frappe

RENAMED = {"Pending": "Not Billed", "Invoice Raised": "Billed", "Partially Paid": "Partly Paid"}


def execute():
	# the billing schedule table is shared by CRM Contract, CRM Quotation and AMC Term
	for doctype in ("Contract Billing Schedule", "Invoice"):
		for old, new in RENAMED.items():
			frappe.db.set_value(doctype, {"status": old}, "status", new, update_modified=False)
