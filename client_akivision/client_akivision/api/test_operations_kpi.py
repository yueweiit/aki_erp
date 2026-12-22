from contextlib import closing
from datetime import date, timedelta
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from frappe.utils import getdate
from openpyxl import load_workbook

from client_akivision.client_akivision.api import operations_kpi, operations_kpi_export
from client_akivision.client_akivision.report.receivable_aging_analysis import receivable_aging_analysis
from client_akivision.utils.receivable_aging import allocate_invoice_installments


class TestReceivableAging(TestCase):
	def setUp(self):
		self.filters = frappe._dict(company="Aging Test", from_date=date(2026, 1, 1), to_date=date(2026, 12, 7))
		with patch.object(frappe.db, "exists", return_value=False), patch.object(operations_kpi, "_", side_effect=str):
			self.rules = operations_kpi.get_aging_rules()

	def invoice(self, name, overdue_days, balance):
		due_date = self.filters.to_date - timedelta(days=overdue_days) if overdue_days is not None else None
		return frappe._dict(
			sales_invoice=name,
			customer=name,
			customer_name=name,
			due_date=due_date,
			currency="USD",
			grand_total=10000,
			outstanding_amount=balance,
		)

	def test_report_handles_settlement_missing_dates_and_aging_boundaries(self):
		cases = [
			("settled", 60, 0, "已结清", None, 0),
			("no_ledger", 60, None, "Missing Payment Ledger", None, 0),
			("credit", 10, -1000, "Unallocated Credit", "Unallocated Credit", 0),
			("missing", None, 1, "未结清", "Missing Due Date", 0),
			("future", -31, 1, "未结清", "Not Yet Due", 0),
			("due_today", 0, 1, "未结清", "Not Yet Due", 0),
			("first_day", 1, 1, "未结清", "1-30 Days Overdue", 1),
			("day_30", 30, 1, "未结清", "1-30 Days Overdue", 30),
			("day_31", 31, 1, "未结清", "31-60天逾期", 31),
			("day_60", 60, 1, "未结清", "31-60天逾期", 60),
			("day_61", 61, 1, "未结清", "61-90天逾期", 61),
			("day_90", 90, 1, "未结清", "61-90天逾期", 90),
			("day_91", 91, 1, "未结清", "91-180天逾期", 91),
			("day_180", 180, 1, "未结清", "91-180天逾期", 180),
			("day_181", 181, 1, "未结清", "180天以上逾期", 181),
		]
		invoices = [self.invoice(name, days, balance) for name, days, balance, *_ in cases]
		with (
			patch.object(receivable_aging_analysis, "normalise_filters", return_value=self.filters),
			patch.object(operations_kpi, "get_receivable_invoice_balances", return_value=invoices),
			patch.object(operations_kpi, "split_receivable_installments", return_value=invoices),
			patch.object(operations_kpi, "get_aging_rules", return_value=self.rules),
			patch.object(operations_kpi, "_", side_effect=str),
		):
			_, rows, _, _, summary = receivable_aging_analysis.execute()

		for row, (name, _, _, status, label, days) in zip(rows, cases, strict=True):
			with self.subTest(invoice=name):
				self.assertEqual((row.status, row.aging_label, row.receivable_days), (status, label, days))
				if not days:
					self.assertIsNone(row.risk_level)
		self.assertEqual(summary[0]["value"], -988)
		self.assertEqual(summary[0]["currency"], "USD")
		self.assertEqual(summary[1]["value"], 12)
		self.assertEqual(summary[2]["value"], 3)
		self.assertEqual(summary[3]["value"], -1000)

	def test_dashboard_and_export_use_remaining_balances_for_each_range(self):
		invoices = [
			self.invoice("settled", 80, 0),
			self.invoice("due_in_31", -31, 200),
			self.invoice("due_in_30", -30, 50),
			self.invoice("due_today", 0, 100),
			self.invoice("partial_payment", 1, 4000),
			self.invoice("partial_payment", 30, 2000),
			self.invoice("day_31", 31, 400),
			self.invoice("missing_due_date", None, 125),
			self.invoice("credit", 60, -1000),
		]
		with (
			patch.object(operations_kpi, "sales_person_exists_clause", return_value=""),
			patch.object(operations_kpi, "readable_rows", return_value=""),
			patch.object(frappe, "get_precision", return_value=2),
			patch.object(operations_kpi, "split_receivable_installments", return_value=invoices),
			patch.object(operations_kpi, "get_aging_rules", return_value=self.rules),
			patch.object(operations_kpi, "get_target", return_value=None),
			patch.object(frappe, "get_cached_value", return_value="USD"),
			patch.object(operations_kpi, "_", side_effect=str),
			patch.object(frappe.db, "sql", side_effect=[[frappe._dict(received_amount=0)], [(0,)]]),
		):
			rows = operations_kpi.get_receivable_aging_rows(self.filters, invoices)
			metrics = operations_kpi.get_receivable_kpis(self.filters, rows)
			distribution = operations_kpi.get_aging_distribution(rows)
			top_customers = operations_kpi.get_overdue_customers(rows)

		self.assertEqual(metrics["total_receivable_balance"]["value"], 5875)
		self.assertEqual(metrics["total_receivable_balance"]["currency"], "USD")
		self.assertEqual(metrics["gross_receivable_balance"]["value"], 6875)
		self.assertEqual(metrics["unallocated_credits"]["value"], -1000)
		self.assertEqual(metrics["unsettled_documents"]["value"], 6)
		self.assertEqual(metrics["aging_0_30"]["value"], 150)
		self.assertEqual(metrics["aging_overdue_1_30"]["value"], 6000)
		self.assertEqual(metrics["aging_31_90"]["value"], 400)
		self.assertEqual(sum(row["amount"] for row in distribution), 5875)
		self.assertEqual(distribution[0]["amount"], 350)
		self.assertEqual(distribution[0]["currency"], "USD")
		self.assertEqual([(row["customer"], row["overdue_amount"]) for row in top_customers], [("day_31", 400)])
		self.assertAlmostEqual(sum(row["ratio"] for row in distribution if row["ratio"] is not None), 1)

		data = {
			"filters": self.filters,
			"receivable": metrics,
			"aging": {"distribution": distribution, "top_customers": top_customers},
		}
		with patch.object(operations_kpi_export, "_", side_effect=str):
			content = operations_kpi_export.build_kpi_workbook(data)
		with closing(load_workbook(BytesIO(content), read_only=True)) as workbook:
			for worksheet in (workbook.worksheets[0], workbook["Receivable Aging"]):
				with self.subTest(sheet=worksheet.title):
					values = {(row[0], row[1]) for row in worksheet.values if len(row) >= 2}
					self.assertIn(("1-30 Days Overdue", 6000), values)
					self.assertIn(("Unallocated Credit", -1000), values)

	def test_legacy_default_range_keeps_its_risk_and_custom_ranges_keep_their_labels(self):
		saved_rules = [
			frappe._dict(name="30天内到期", label="30天内到期", from_days=0, to_days=30, risk_level="中风险"),
			frappe._dict(name="合同复核", label="合同复核", from_days=31, to_days=60, risk_level="高风险"),
		]
		with (
			patch.object(frappe.db, "exists", return_value=True),
			patch.object(frappe, "get_all", return_value=saved_rules),
			patch.object(operations_kpi, "_", side_effect=str),
		):
			rules = operations_kpi.get_aging_rules()

		self.assertEqual(rules[0].from_days, 1)
		self.assertEqual(operations_kpi.resolve_aging_rule(30, rules), ("rule:30天内到期", "1-30 Days Overdue", "中风险"))
		self.assertEqual(operations_kpi.resolve_aging_rule(31, rules), ("rule:合同复核", "合同复核", "高风险"))

	def test_reserved_label_in_old_rule_is_disambiguated_and_rejected_for_new_rules(self):
		stored = frappe._dict(name="Old Rule", label="Not Yet Due", from_days=1, to_days=30, risk_level="低风险")
		with (
			patch.object(frappe.db, "exists", return_value=True),
			patch.object(frappe, "get_all", return_value=[stored]),
			patch.object(operations_kpi, "_", side_effect=str),
		):
			rules = operations_kpi.get_aging_rules()
		self.assertEqual(rules[0].label, "Overdue 1-30 Days")
		self.assertEqual(rules[0].key, "rule:Old Rule")

		new_rule = frappe.get_doc(dict(
			doctype="Aging Period Rule", label=" not yet due ", from_days=1, to_days=30, risk_level="低风险"
		))
		with self.assertRaises(frappe.ValidationError):
			new_rule.validate()

		rows = [
			frappe._dict(aging_key="not_due", aging_label="Not Yet Due", outstanding_amount=1000),
			frappe._dict(aging_key="rule:Old Rule", aging_label="Not Yet Due", outstanding_amount=500),
		]
		with patch.object(operations_kpi, "get_aging_rules", return_value=rules), patch.object(operations_kpi, "_", side_effect=str):
			amounts = {bucket["key"]: bucket["amount"] for bucket in operations_kpi.get_aging_distribution(rows)}
		self.assertEqual(amounts, {"not_due": 1000, "rule:Old Rule": 500})

	def test_installment_allocation_preserves_book_balance_and_specific_payment_priority(self):
		invoice = frappe._dict(
			outstanding_amount=1000.01, account_balance=150, invoice_currency="USD",
			party_account_currency="USD", grand_total=2100, due_date=date(2026, 12, 17),
		)
		schedule = [
			frappe._dict(idx=1, payment_term="First", due_date=date(2026, 12, 1), payment_amount=100),
			frappe._dict(idx=2, payment_term="Second", due_date=date(2026, 12, 17), payment_amount=200),
		]
		named = [frappe._dict(payment_term="Second", due_date=date(2026, 12, 17), allocated_amount=100)]
		rows = allocate_invoice_installments(invoice, schedule, named, 2)
		self.assertEqual([row.installment_number for row in rows], [1, 2])
		self.assertEqual([row.outstanding_amount for row in rows], [333.34, 666.67])
		self.assertEqual([row.grand_total for row in rows], [2100, None])


class TestReceivableLedger(TestCase):
	def test_later_receipts_leave_historical_installments_and_opening_balances_intact(self):
		if not frappe.conf.allow_tests:
			self.skipTest("The receivable posting test requires a test site")

		company = frappe.db.get_value(
			"Company",
			{
				"default_receivable_account": ["is", "set"],
				"default_income_account": ["is", "set"],
				"default_cash_account": ["is", "set"],
			},
			["name", "default_currency", "default_receivable_account", "default_income_account",
				"default_cash_account", "cost_center"],
			as_dict=True,
		)
		if not company:
			self.skipTest("A test company with sales, receivable and cash accounts is required")

		savepoint = "aki_receivable_ledger_test"
		frappe.db.savepoint(savepoint)
		self.addCleanup(frappe.db.rollback, save_point=savepoint)
		tag = "_Test AKI AR " + frappe.generate_hash(length=8)
		today = getdate()
		issue_date = today - timedelta(days=20)

		with patch.object(frappe.db, "commit", side_effect=AssertionError("Keep receivables fixtures in the test transaction")):
			customer = frappe.get_doc(dict(
				doctype="Customer", customer_name=tag, customer_type="Company",
				customer_group=frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
				territory=frappe.db.get_value("Territory", {"is_group": 0}, "name"),
			)).insert()
			item = frappe.get_doc(dict(
				doctype="Item", item_code=tag, item_name=tag, is_stock_item=0, stock_uom="Nos",
				item_group=frappe.db.get_value("Item Group", {"is_group": 0}, "name"),
			)).insert()
			terms = [
				frappe.get_doc(dict(doctype="Payment Term", payment_term_name=tag + suffix)).insert().name
				for suffix in (" A", " B")
			]
			invoice_header = dict(
				doctype="Sales Invoice", company=company.name, customer=customer.name, posting_date=issue_date,
				set_posting_time=1, currency=company.default_currency, conversion_rate=1,
				debit_to=company.default_receivable_account, disable_rounded_total=1, ignore_pricing_rule=1,
			)
			item_fields = dict(item_code=item.name, income_account=company.default_income_account, cost_center=company.cost_center)
			invoice = frappe.get_doc(dict(
				invoice_header, items=[dict(item_fields, qty=1, rate=10000, price_list_rate=10000)],
				payment_schedule=[
					dict(payment_term=terms[0], due_date=today - timedelta(days=10), invoice_portion=40),
					dict(payment_term=terms[1], due_date=today + timedelta(days=10), invoice_portion=60),
				],
			)).insert().submit()
			credit = frappe.get_doc(dict(
				invoice_header, is_return=1, update_outstanding_for_self=1,
				items=[dict(item_fields, qty=-1, rate=1000, price_list_rate=1000)],
			)).insert().submit()

			for term, payment_date, allocate_by_term in (
				(invoice.payment_schedule[1], today - timedelta(days=2), True),
				(invoice.payment_schedule[0], today, False),
			):
				payment = get_payment_entry(
					"Sales Invoice", invoice.name, party_amount=term.payment_amount, bank_account=company.default_cash_account
				)
				payment.posting_date = payment_date
				payment.references[0].allocated_amount = term.payment_amount
				if allocate_by_term:
					payment.references[0].payment_term = term.payment_term
					payment.references[0].due_date = term.due_date
				payment.insert().submit()

			self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount"), 0)
			for days_ago, expected in ((5, [(1, 4000), (2, 6000)]), (1, [(1, 4000)]), (0, [(None, 0)])):
				as_of = today - timedelta(days=days_ago)
				filters = operations_kpi.normalise_filters(dict(
					company=company.name, customer=customer.name, from_date=as_of, to_date=as_of,
				))
				entries = operations_kpi.get_receivable_aging_rows(filters)
				with self.subTest(cutoff=as_of):
					self.assertEqual([(row.installment_number, row.outstanding_amount) for row in entries
						if row.sales_invoice == invoice.name], expected)
					credit_row = next(row for row in entries if row.sales_invoice == credit.name)
					self.assertEqual((credit_row.aging_key, credit_row.outstanding_amount), ("credit", -1000))
