"""Cutoff balances and installment allocation for the AKI receivables views."""

from collections import defaultdict
from datetime import date

import frappe
from erpnext.accounts.utils import get_currency_precision
from frappe import _
from frappe.desk.reportview import get_match_cond
from frappe.utils import create_batch, flt, getdate

from client_akivision.utils.kpi_page_permissions import readable_rows

AGING_CATEGORY_LABELS = {
	"not_due": "Not Yet Due",
	"missing_due_date": "Missing Due Date",
	"credit": "Unallocated Credit",
	"unclassified": "Unclassified",
}


def reserved_aging_labels():
	return {
		str(label).strip().casefold()
		for message in AGING_CATEGORY_LABELS.values()
		for label in (message, _(message), _(message, lang="zh"))
	}


def get_receivable_invoice_balances(filters):
	"""Read active receivable postings for invoices visible to the current user."""
	if not frappe.has_permission("Sales Invoice", "read"):
		return []

	invoice_permissions = get_match_cond("Sales Invoice")
	balances = frappe.db.sql(
		f"""
		WITH visible_invoices AS (
			SELECT name AS sales_invoice, company, customer, customer_name, posting_date, due_date,
				base_grand_total AS grand_total, debit_to, is_return, currency AS invoice_currency,
				party_account_currency, conversion_rate
			FROM `tabSales Invoice`
			WHERE docstatus = 1 AND company = %(company)s AND posting_date <= %(to_date)s
				AND (%(customer)s IS NULL OR customer = %(customer)s)
				AND (%(sales_person)s IS NULL OR EXISTS (
					SELECT 1 FROM `tabSales Team` team
					WHERE team.parent = `tabSales Invoice`.name AND team.parenttype = 'Sales Invoice'
						AND team.parentfield = 'sales_team' AND team.sales_person = %(sales_person)s
				))
				{invoice_permissions}
		),
		ledger_balances AS (
			SELECT invoice.sales_invoice, SUM(ple.amount) AS base_balance,
				SUM(ple.amount_in_account_currency) AS account_balance,
				SUM(CASE WHEN ple.posting_date < %(from_date)s THEN ple.amount_in_account_currency ELSE 0 END)
					AS opening_account_balance
			FROM visible_invoices invoice
			INNER JOIN `tabPayment Ledger Entry` ple
				ON ple.against_voucher_type = 'Sales Invoice' AND ple.against_voucher_no = invoice.sales_invoice
				AND ple.company = invoice.company AND ple.account = invoice.debit_to AND ple.party = invoice.customer
			WHERE ple.delinked = 0 AND ple.account_type = 'Receivable' AND ple.party_type = 'Customer'
				AND ple.posting_date <= %(to_date)s
				{readable_rows("Payment Ledger Entry", "ple.name")}
			GROUP BY invoice.sales_invoice
		)
		SELECT invoice.*, balance.base_balance, balance.account_balance, balance.opening_account_balance,
			CASE WHEN invoice.is_return AND balance.account_balance IS NULL THEN EXISTS (
				SELECT 1 FROM `tabPayment Ledger Entry` credit
				WHERE credit.voucher_type = 'Sales Invoice' AND credit.voucher_no = invoice.sales_invoice
					AND credit.against_voucher_type = 'Sales Invoice'
					AND credit.against_voucher_no != invoice.sales_invoice
					AND credit.company = invoice.company AND credit.account = invoice.debit_to
					AND credit.party_type = 'Customer' AND credit.party = invoice.customer
					AND credit.account_type = 'Receivable' AND credit.delinked = 0
					AND credit.posting_date <= %(to_date)s
					{readable_rows("Payment Ledger Entry", "credit.name")}
			) ELSE 0 END AS applied_credit
		FROM visible_invoices invoice
		LEFT JOIN ledger_balances balance ON balance.sales_invoice = invoice.sales_invoice
		WHERE invoice.posting_date >= %(from_date)s OR balance.account_balance IS NULL
			OR balance.account_balance != 0 OR balance.opening_account_balance != 0
		ORDER BY invoice.posting_date, invoice.sales_invoice
		""",
		{**filters, "customer": filters.get("customer") or None, "sales_person": filters.get("sales_person") or None},
		as_dict=True,
	)
	precision = get_currency_precision()
	currency = frappe.get_cached_value("Company", filters.company, "default_currency")
	rows = []
	for invoice in balances:
		invoice.currency = currency
		if invoice.applied_credit:
			invoice.account_balance = 0
			invoice.base_balance = 0
		if invoice.account_balance is not None:
			invoice.account_balance = flt(invoice.account_balance, precision)
			invoice.outstanding_amount = flt(invoice.base_balance, precision) if invoice.account_balance else 0
		else:
			invoice.outstanding_amount = None
		if (
			invoice.outstanding_amount != 0
			or flt(invoice.opening_account_balance, precision)
			or getdate(invoice.posting_date) >= filters.from_date
		):
			rows.append(invoice)
	return rows


def split_receivable_installments(invoices, cutoff):
	"""Keep the dated ledger balance intact while allocating it to scheduled due dates."""
	open_invoices = [
		invoice.sales_invoice for invoice in invoices
		if flt(invoice.outstanding_amount) > 0 and flt(invoice.account_balance) > 0 and not invoice.is_return
	]
	schedules = defaultdict(list)
	for batch in create_batch(open_invoices, 500):
		for term in frappe.get_all(
			"Payment Schedule",
			filters={
				"parent": ["in", batch],
				"parenttype": "Sales Invoice",
				"parentfield": "payment_schedule",
			},
			fields=["parent", "idx", "due_date", "payment_term", "payment_amount", "base_payment_amount"],
		):
			schedules[term.parent].append(term)

	multiple_schedules = [invoice for invoice, schedule in schedules.items() if len(schedule) > 1]
	payments = get_installment_payments(multiple_schedules, cutoff)
	precision = get_currency_precision()
	rows = []
	for invoice in invoices:
		schedule = schedules[invoice.sales_invoice]
		if len(schedule) > 1:
			rows.extend(allocate_invoice_installments(invoice, schedule, payments[invoice.sales_invoice], precision))
		else:
			rows.append(invoice)
	return rows


def get_installment_payments(invoices, cutoff):
	"""Use named payment references only when their receivable posting is effective at the cutoff."""
	payments = defaultdict(list)
	for batch in create_batch(invoices, 500):
		references = frappe.db.sql(
			f"""
			SELECT ref.reference_name AS sales_invoice, ref.payment_term, ref.due_date, ref.allocated_amount
			FROM `tabPayment Entry Reference` ref
			INNER JOIN `tabPayment Entry` payment ON payment.name = ref.parent
			INNER JOIN `tabSales Invoice` invoice ON invoice.name = ref.reference_name
			WHERE ref.reference_doctype = 'Sales Invoice' AND ref.reference_name IN %(invoices)s
				AND ref.parenttype = 'Payment Entry' AND ref.parentfield = 'references'
				AND ref.payment_term != '' AND ref.allocated_amount > 0
				AND payment.docstatus = 1 AND payment.payment_type = 'Receive'
				{readable_rows("Payment Entry", "payment.name")}
				AND payment.company = invoice.company AND payment.party_type = 'Customer'
				AND payment.party = invoice.customer
				AND COALESCE(ref.reconcile_effect_on, payment.posting_date) <= %(cutoff)s
				AND EXISTS (
					SELECT 1 FROM `tabPayment Ledger Entry` ple
					WHERE ple.voucher_type = 'Payment Entry' AND ple.voucher_no = payment.name
						AND ple.against_voucher_type = 'Sales Invoice' AND ple.against_voucher_no = invoice.name
						AND ple.company = invoice.company AND ple.account = invoice.debit_to
						AND ple.party_type = 'Customer' AND ple.party = invoice.customer
						AND ple.account_type = 'Receivable' AND ple.delinked = 0
						{readable_rows("Payment Ledger Entry", "ple.name")}
						AND ple.amount_in_account_currency < 0 AND ple.posting_date <= %(cutoff)s
						AND (COALESCE(ple.voucher_detail_no, '') = '' OR ple.voucher_detail_no = ref.name)
				)
			ORDER BY payment.posting_date, payment.name, ref.idx
			""",
			{"invoices": tuple(batch), "cutoff": cutoff},
			as_dict=True,
		)
		for ref in references:
			payments[ref.sales_invoice].append(ref)
	return payments


def allocate_invoice_installments(invoice, schedule, payments, precision):
	terms = sorted(schedule, key=lambda term: (getdate(term.due_date) if term.due_date else date.max, term.idx))
	for term in terms:
		# Payment Entry Reference allocations are in the customer's receivable account currency.
		amount = term.payment_amount
		if invoice.party_account_currency != invoice.invoice_currency:
			amount = term.base_payment_amount or flt(term.payment_amount) * (invoice.conversion_rate or 1)
		term.balance = max(0, flt(amount, precision))

	account_balance = invoice.account_balance
	payments_to_allocate = max(0, flt(sum(term.balance for term in terms) - account_balance, precision))
	for payment in payments:
		matches = [term for term in terms if term.payment_term == payment.payment_term]
		if len(matches) > 1 and payment.due_date:
			matches = [term for term in matches if term.due_date == payment.due_date]
		if len(matches) == 1:
			term = matches[0]
			allocated = min(term.balance, flt(payment.allocated_amount, precision), payments_to_allocate)
			term.balance = flt(term.balance - allocated, precision)
			payments_to_allocate = flt(payments_to_allocate - allocated, precision)

	# Payments and credits without a specific term settle the oldest installments first.
	for term in terms:
		allocated = min(term.balance, payments_to_allocate)
		term.balance = flt(term.balance - allocated, precision)
		payments_to_allocate = flt(payments_to_allocate - allocated, precision)

	unscheduled = flt(account_balance - sum(term.balance for term in terms), precision)
	if unscheduled > 0:
		terms.append(frappe._dict(idx=None, due_date=invoice.due_date, balance=unscheduled))

	# Allocate company-currency book value cumulatively so all installment rows sum to the ledger.
	rows = []
	remaining_account = account_balance
	remaining_base = invoice.outstanding_amount
	for term in terms:
		if not term.balance:
			continue
		remaining_account = flt(remaining_account - term.balance, precision)
		base_after_term = flt(invoice.outstanding_amount * remaining_account / account_balance, precision)
		amount = flt(remaining_base - base_after_term, precision)
		remaining_base = base_after_term
		if amount:
			rows.append(frappe._dict(
				invoice,
				due_date=term.due_date,
				outstanding_amount=amount,
				installment_number=term.idx,
				grand_total=None if rows else invoice.grand_total,
			))
	return rows
