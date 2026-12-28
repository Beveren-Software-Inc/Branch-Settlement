# Copyright (c) 2026, Balachandar S and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils import cint, flt, getdate


class BranchSettlement(frappe.model.document.Document):

    def validate(self):
        self._remove_unallocated_rows()
        self._validate_allocated_amounts()
        self._set_received_amount()

    def before_cancel(self):
        self.ignore_linked_doctypes = ["Journal Entry", "GL Entry", "Payment Ledger Entry"]

    def _remove_unallocated_rows(self):
        """A partial Received Amount leaves the remaining rows at zero; they are not settled."""
        rows = [row for row in self.payment_references if flt(row.allocated_amount) != 0]
        if len(rows) != len(self.payment_references):
            self.set("payment_references", rows)
            for idx, row in enumerate(self.payment_references, start=1):
                row.idx = idx

    def _validate_allocated_amounts(self):
        for row in self.payment_references:
            if not row.sub_branch:
                frappe.throw(_("Row {0}: Sub Branch is missing.").format(row.idx))
            if flt(row.allocated_amount) <= 0:
                frappe.throw(
                    _("Row {0}: Allocated Amount must be greater than zero.").format(row.idx)
                )
            if flt(row.allocated_amount) > flt(row.outstanding_amount):
                frappe.throw(
                    _("Row {0}: Allocated Amount ({1}) cannot exceed Outstanding Amount ({2}).").format(
                        row.idx, row.allocated_amount, row.outstanding_amount
                    )
                )

    def _set_received_amount(self):
        self.received_amount = sum(flt(r.allocated_amount) for r in self.payment_references)

    def before_submit(self):
        self._validate_opening_outstanding()

    def _validate_opening_outstanding(self):
        """
        ERPNext does not stop a Journal Entry from being over-settled, so check the
        opening entries against their live outstanding, not the one fetched in the draft.
        """
        allocated = {}
        for row in self.payment_references:
            if row.reference_doctype == "Journal Entry":
                key = (row.reference_name, row.sub_branch, row.account)
                allocated[key] = allocated.get(key, 0) + flt(row.allocated_amount)

        if not allocated:
            return

        outstanding = {
            (d.name, d.customer, d.account): flt(d.outstanding_amount)
            for d in get_outstanding_opening_entries(
                list({customer for _name, customer, _account in allocated}),
                self.company,
                self.posting_date,
            )
        }
        precision = self.precision("received_amount")
        for key, amount in allocated.items():
            available = outstanding.get(key, 0)
            if flt(amount - available, precision) > 0:
                frappe.throw(
                    _(
                        "Opening entry {0} of {1}: Allocated Amount ({2}) exceeds the current Outstanding Amount ({3}). Please fetch the outstanding invoices again."
                    ).format(key[0], key[1], flt(amount, precision), flt(available, precision))
                )

    def on_submit(self):
        self._create_journal_entry()

    def on_cancel(self):
        self._cancel_journal_entry()

    def _create_journal_entry(self):
        if not self.payment_references:
            frappe.throw(_("No payment references found. Cannot create Journal Entry."))

        head_branch_account = self._get_receivable_account(self.head_branch)

        je = frappe.new_doc("Journal Entry")
        je.voucher_type = "Journal Entry"
        je.posting_date = self.posting_date
        je.company      = self.company
        je.user_remark  = _("Branch Settlement: {0}").format(self.name)
        je.custom_branch_settlement = self.name

        # Single Debit — Head Branch, total received amount.
        # No reference on purpose: the debit then stays open against this Journal Entry,
        # so Payment Entry and Payment Reconciliation can match the head branch's payment
        # to it. ERPNext cannot allocate payments to a "Branch Settlement" reference.
        je.append("accounts", {
            "account":                    head_branch_account,
            "party_type":                 "Customer",
            "party":                      self.head_branch,
            "debit_in_account_currency":  flt(self.received_amount),
            "credit_in_account_currency": 0,
            "user_remark":                _("Branch Settlement: {0}").format(self.name),
        })

        # One Credit per row — Sub Branch + Sales Invoice / opening Journal Entry reference
        for row in self.payment_references:
            is_opening_entry = row.reference_doctype == "Journal Entry"
            # An opening entry must be credited on the same account it was booked on
            sub_branch_account = (
                row.account if is_opening_entry else self._get_receivable_account(row.sub_branch)
            )
            je.append("accounts", {
                "account":                    sub_branch_account,
                "party_type":                 "Customer",
                "party":                      row.sub_branch,
                "debit_in_account_currency":  0,
                "credit_in_account_currency": flt(row.allocated_amount),
                "reference_type":             "Journal Entry" if is_opening_entry else "Sales Invoice",
                "reference_name":             row.reference_name,
                "user_remark":                (
                    _("Against Opening Entry: {0}") if is_opening_entry else _("Against Invoice: {0}")
                ).format(row.reference_name),
            })

        je.flags.ignore_permissions = True
        je.insert()
        je.submit()

        frappe.db.set_value("Branch Settlement", self.name, "journal_entry", je.name)
        frappe.msgprint(
            _("Journal Entry {0} created successfully.").format(frappe.utils.bold(je.name)),
            indicator="green",
            alert=True,
        )

    def _cancel_journal_entry(self):
        je_name = frappe.db.get_value("Branch Settlement", self.name, "journal_entry")
        if not je_name or not frappe.db.exists("Journal Entry", je_name):
            return
 
        je_doc = frappe.get_doc("Journal Entry", je_name)
        if je_doc.docstatus != 1:
            return
 
        # Cancelling the JE delinks its ledger entries and restores the outstanding amount
        # of every settled document. Ignore all doctypes that could block cancellation.
        # This mirrors the ignore list from journal_entry.js (ignore_doctypes_on_cancel_all)
        # and Payment Entry's on_cancel ignore list.
        je_doc.ignore_linked_doctypes = (
            "Branch Settlement",
            "Sales Invoice",
            "Purchase Invoice",
            "GL Entry",
            "Payment Ledger Entry",
            "Repost Payment Ledger",
            "Repost Payment Ledger Items",
            "Repost Accounting Ledger",
            "Repost Accounting Ledger Items",
            "Unreconcile Payment",
            "Unreconcile Payment Entries",
            "Bank Transaction",
        )
        je_doc.flags.ignore_permissions = True
        je_doc.cancel()
        frappe.msgprint(_("Journal Entry {0} cancelled.").format(je_name), alert=True)

    def _get_receivable_account(self, customer):
        account = frappe.db.get_value(
            "Party Account",
            {"parenttype": "Customer", "parent": customer, "company": self.company},
            "account",
        )
        if not account:
            account = frappe.db.get_value("Company", self.company, "default_receivable_account")
        if not account:
            frappe.throw(
                _("Receivable account not found for customer {0}.").format(customer)
            )
        return account


@frappe.whitelist()
def get_outstanding_invoices(
    head_branch,
    company,
    posting_date,
    from_posting_date=None,
    to_posting_date=None,
    outstanding_amt_greater_than=0,
    outstanding_amt_less_than=None,
    include_opening=0,
    from_due_date=None,
    to_due_date=None,
):
    """
    1. Find all sub-branch customers whose custom_head_branch = head_branch
    2. Fetch their outstanding Sales Invoices, applying the same filters
       used by Payment Entry's Get Outstanding Invoices dialog.
    3. If include_opening is set, also fetch the unpaid opening balances (opening
       Journal Entries and opening Sales Invoices). From Posting Date is not applied
       to these, because openings are dated before the period being settled.
    """

    frappe.has_permission("Branch Settlement", "read", throw=True)

    sub_branches = frappe.get_all(
        "Customer",
        filters={"custom_head_branch": head_branch, "disabled": 0},
        pluck="name",
    )

    if not sub_branches:
        return []

    # ── Build dynamic WHERE clauses for optional filters ─────────────────────
    conditions = """
        si.customer        IN %(sub_branches)s
        AND si.company     = %(company)s
        AND si.docstatus   = 1
        AND si.outstanding_amount > 0
        AND si.posting_date <= %(posting_date)s
    """

    args = {
        "sub_branches": sub_branches,
        "company":      company,
        "posting_date": posting_date,
    }

    if from_posting_date:
        if cint(include_opening):
            conditions += " AND (si.posting_date >= %(from_posting_date)s OR si.is_opening = 'Yes')"
        else:
            conditions += " AND si.posting_date >= %(from_posting_date)s"
        args["from_posting_date"] = from_posting_date

    if to_posting_date:
        conditions += " AND si.posting_date <= %(to_posting_date)s"
        args["to_posting_date"] = to_posting_date

    invoices = frappe.db.sql(
        f"""
        SELECT
            'Sales Invoice' AS reference_doctype,
            si.name,
            si.customer,
            si.customer_name,
            si.posting_date,
            si.due_date,
            # si.bill_no,
            si.grand_total,
            si.outstanding_amount,
            si.currency
        FROM
            `tabSales Invoice` si
        WHERE
            {conditions}
        ORDER BY
            si.customer ASC,
            si.due_date ASC,
            si.posting_date ASC
        """,
        args,
        as_dict=True,
    )

    if cint(include_opening):
        opening_upto = min(getdate(posting_date), getdate(to_posting_date or posting_date))
        # Openings first, so a partial Received Amount clears the oldest dues first
        invoices = get_outstanding_opening_entries(sub_branches, company, opening_upto) + invoices

    # ── Apply due date and outstanding amount range filters (mirrors Payment Entry logic) ──
    from_due_date = getdate(from_due_date) if from_due_date else None
    to_due_date   = getdate(to_due_date) if to_due_date else None
    outstanding_amt_greater_than = flt(outstanding_amt_greater_than)
    outstanding_amt_less_than    = flt(outstanding_amt_less_than) if outstanding_amt_less_than else None

    filtered = []
    for inv in invoices:
        outstanding = flt(inv.outstanding_amount)

        due_date = getdate(inv.due_date or inv.posting_date)
        if from_due_date and due_date < from_due_date:
            continue
        if to_due_date and due_date > to_due_date:
            continue
        if outstanding_amt_greater_than and outstanding <= outstanding_amt_greater_than:
            continue
        if outstanding_amt_less_than and outstanding >= outstanding_amt_less_than:
            continue

        filtered.append(inv)

    return filtered


def get_outstanding_opening_entries(customers, company, upto_date):
    """
    Opening Journal Entries on which the given customers still owe money, one row per
    entry, customer and account (a single opening entry usually covers many customers).
    """
    ple = frappe.qb.DocType("Payment Ledger Entry")
    je = frappe.qb.DocType("Journal Entry")
    customer = frappe.qb.DocType("Customer")

    # Own rows of the opening entry plus everything already settled against it
    entries = (
        frappe.qb.from_(ple)
        .inner_join(je)
        .on(je.name == ple.against_voucher_no)
        .inner_join(customer)
        .on(customer.name == ple.party)
        .select(
            je.name,
            # ID as saved on the Customer: imported entries may differ in letter case
            customer.name.as_("customer"),
            customer.customer_name,
            ple.account,
            ple.account_currency.as_("currency"),
            je.posting_date,
            Sum(ple.amount_in_account_currency).as_("outstanding_amount"),
        )
        .where(
            (ple.against_voucher_type == "Journal Entry")
            & (ple.account_type == "Receivable")
            & (ple.party_type == "Customer")
            & (ple.party.isin(customers))
            & (ple.company == company)
            & (ple.delinked == 0)
            & (je.docstatus == 1)
            & (je.is_opening == "Yes")
            & (je.posting_date <= upto_date)
        )
        .groupby(
            je.name,
            customer.name,
            customer.customer_name,
            ple.account,
            ple.account_currency,
            je.posting_date,
        )
        .orderby(customer.name)
        .orderby(je.posting_date)
        .orderby(je.name)
        .run(as_dict=True)
    )

    precision = frappe.get_precision("Sales Invoice", "outstanding_amount") or 2
    entries = [d for d in entries if flt(d.outstanding_amount, precision) > 0]
    if not entries:
        return []

    # Original opening amount, shown as Grand Total
    totals = {
        (d.voucher_no, d.party.casefold(), d.account): d.total
        for d in (
            frappe.qb.from_(ple)
            .select(
                ple.voucher_no,
                ple.party,
                ple.account,
                Sum(ple.amount_in_account_currency).as_("total"),
            )
            .where(
                (ple.voucher_type == "Journal Entry")
                & (ple.voucher_no.isin([d.name for d in entries]))
                & (ple.against_voucher_no == ple.voucher_no)
                & (ple.party_type == "Customer")
                & (ple.delinked == 0)
            )
            .groupby(ple.voucher_no, ple.party, ple.account)
            .run(as_dict=True)
        )
    }

    for d in entries:
        d.reference_doctype = "Journal Entry"
        d.due_date = d.posting_date
        d.grand_total = totals.get((d.name, d.customer.casefold(), d.account), d.outstanding_amount)

    return entries
