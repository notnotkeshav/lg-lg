from lg.lg.contract_totals import update_all


def execute():
	"""Tick "Already Billed" on covered terms and mark the ones their invoice falls short of."""
	update_all()
