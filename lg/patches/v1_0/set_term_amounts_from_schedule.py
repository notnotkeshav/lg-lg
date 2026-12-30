from lg.lg.contract_totals import update_all


def execute():
	"""Invoiced terms show the scheduled amount, and Partly Billed when invoiced for less."""
	update_all()
