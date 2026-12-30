"""Fill the status and payment columns of the month-wise breakup and its JSON."""

from lg.lg.month_split import update_all


def execute():
	update_all()
