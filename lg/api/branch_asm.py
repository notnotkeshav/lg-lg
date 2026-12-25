"""The ASM of a CRM Contract is always the branch head of its branch (Region Branches master), which changes often."""

import frappe


def sync_contract_asm(doc, method=None):
	"""Region Branches on_update: when the branch head changed, move the branch's contracts to the new head."""
	if not doc.branch_head or (method and not doc.has_value_changed("branch_head")):
		return
	set_branch_asm(doc.name, doc.branch_head)


def set_branch_asm(branch, head):
	full_name = frappe.db.get_value("User", head, "full_name")
	frappe.db.sql(
		"""update `tabCRM Contract` set `user` = %s, asm_name = %s
		where branch = %s and custom_contract_status != 'Junked' and docstatus < 2
		and (ifnull(`user`, '') != %s or ifnull(asm_name, '') != ifnull(%s, ''))""",
		(head, full_name, branch, head, full_name),
	)
	return frappe.db.sql("select row_count()")[0][0]


@frappe.whitelist()
def sync_all_contract_asm():
	"""One-off / repair: every branch's contracts take that branch's current head. Administrator only."""
	if frappe.session.user != "Administrator":
		frappe.throw("Only Administrator can sync the ASM of all contracts", frappe.PermissionError)
	changed = 0
	for branch, head in frappe.get_all("Region Branches", fields=["name", "branch_head"], as_list=True):
		if head:
			changed += set_branch_asm(branch, head) or 0
	frappe.db.commit()
	return {"contracts_updated": changed}
