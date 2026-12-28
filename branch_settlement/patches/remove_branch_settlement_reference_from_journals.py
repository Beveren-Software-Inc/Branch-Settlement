import frappe
from erpnext.accounts.utils import update_accounting_ledgers_after_reference_removal

from branch_settlement.setup import create_journal_entry_fields


def execute():
	"""
	Journals made by Branch Settlement used to book the head branch's debit against a
	"Branch Settlement" reference, which Payment Entry and Payment Reconciliation cannot
	allocate to. Remove that reference so the debit stays open against the journal itself
	(as new settlements book it), and link every journal to its settlement instead.
	"""
	create_journal_entry_fields()

	settlements = frappe.get_all(
		"Branch Settlement",
		filters={"journal_entry": ("is", "set")},
		fields=["name", "journal_entry"],
	)
	skipped = []

	for settlement in settlements:
		journal = settlement.journal_entry
		docstatus = frappe.db.get_value("Journal Entry", journal, "docstatus")
		if docstatus is None:
			continue

		frappe.db.set_value(
			"Journal Entry", journal, "custom_branch_settlement", settlement.name, update_modified=False
		)

		if docstatus != 1:
			continue

		# Other submitted journals against this settlement (e.g. a manual adjustment entry that
		# already moved the amount to a matchable journal): changing the settlement's journal
		# as well would leave the amount open twice, so leave these to be reviewed by hand.
		others = frappe.get_all(
			"Journal Entry Account",
			filters={
				"reference_type": "Branch Settlement",
				"reference_name": settlement.name,
				"docstatus": 1,
				"parent": ("!=", journal),
			},
			pluck="parent",
			distinct=True,
		)
		if others:
			skipped.append(f"{settlement.name} ({journal}): also referenced by {', '.join(others)}")
			continue

		jea = frappe.qb.DocType("Journal Entry Account")
		(
			frappe.qb.update(jea)
			.set(jea.reference_type, None)
			.set(jea.reference_name, None)
			.where(
				(jea.parent == journal)
				& (jea.reference_type == "Branch Settlement")
				& (jea.reference_name == settlement.name)
			)
			.run()
		)
		# GL Entry: no against voucher; Payment Ledger Entry: open against the journal itself
		update_accounting_ledgers_after_reference_removal("Branch Settlement", settlement.name, journal)

	if skipped:
		print("Branch Settlement: references kept on these journals, review them by hand:")
		for line in skipped:
			print("  " + line)
