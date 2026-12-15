from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

import frappe
from openpyxl import Workbook

from client_akivision.client_akivision.api import unified_sales_orders as orders


def workbook_data(*, same_customer=False, rows=None):
	book = Workbook()
	sheet = book.active
	sheet.title = "Original orders"
	sheet.append(["公司", "客户名称", "客户代码", "客户订单号", "订单日期", "编号",
		"订单状态", "货币", "产品代码", "数量", "含税单价", "原表备注"])
	if rows is None:
		name, code = ("Buyer Alpha", "AC012") if same_customer else ("Buyer Beta", "AC023")
		rows = [
			["Test Company", "Buyer Alpha", "AC012", "PO-12", "2026-08-01", "OLD-001",
				"已关闭", "CNY", "Stock A", 2, 10],
			[None] * 7 + ["CNY", "Stock B", 1, 15, "Archive-only note"],
			["Test Company", name, code, "PO-12", None, "OLD-002", None, None, "Stock A", 1, 25],
		]
	for row in rows:
		sheet.append(row)
	with BytesIO() as file:
		book.save(file)
		return file.getvalue()


def archived_order(row, day, *, po="PO-12", company="Test Company", customer="AC012"):
	return orders.ArchivedOrder(
		summary={"source": "archive", "number": "", "po_no": po, "date": day, "company": company,
			"review": False, "history": [{"row": row, "source_hash": "saved"}]},
		origins=(row, row + 1), customer=customer, search_values=(po, customer),
	)


class TestUnifiedSalesOrders(TestCase):
	def read_test_archive(self, *, rows=None):
		book = orders.archive._read_rows(
			workbook_data(rows=rows), limit=None, include_numbers=True, archive_doctype=orders.DOCTYPE,
		)

		def records(doctype, **kwargs):
			if doctype == "Company":
				return [frappe._dict(name="Test Company", default_currency="CNY")]
			self.assertEqual(doctype, "Currency")
			return ["CNY"]

		with (
			patch.object(frappe, "get_all", side_effect=records),
			patch.object(orders.history, "_customers", return_value=defaultdict(set)),
			patch.object(orders, "_readable_customers", return_value={}),
		):
			return list(orders._archived_orders(book, {"source_hash": "saved"}, True))

	def test_archive_groups_lines_and_keeps_same_po_for_different_customers(self):
		alpha, beta = self.read_test_archive()
		self.assertEqual(alpha.origins, (2, 3))
		self.assertEqual(alpha.summary["number"], "OLD-001")
		self.assertEqual(alpha.summary["status"], "已关闭")
		self.assertEqual(alpha.summary["amount"], Decimal(35))
		self.assertEqual(beta.origins, (4,))
		self.assertTrue(beta.summary["review"])
		self.assertTrue(beta.summary["amount_review"])
		self.assertEqual(list(orders._select_archive([alpha, beta], "ac012", "", date(2026, 8, 1), None)), [alpha])
		self.assertEqual(list(orders._select_archive([alpha, beta], "po-12", "", None, None)), [alpha, beta])

	def test_archive_search_matches_original_items_and_other_columns_on_continuation_rows(self):
		active = self.read_test_archive()
		for term in ("stock b", "archive-only note"):
			with self.subTest(term=term):
				matched = list(orders._select_archive(active, term, "", None, None))
				self.assertEqual([order.origins for order in matched], [(2, 3)])

	def test_original_number_groups_repeated_headers_without_a_customer_po(self):
		alpha, = self.read_test_archive(rows=[
			["Test Company", "Buyer Alpha", "AC012", None, "2026-08-01", "OLD-A", None, "CNY", "Stock A", 1, 100],
			["Test Company", "Buyer Alpha", "AC012", None, "2026-08-01", "OLD-A", None, "CNY", "Stock B", 1, 200],
		])
		self.assertEqual(alpha.origins, (2, 3))
		self.assertFalse(alpha.summary["review"])
		self.assertEqual(alpha.summary["amount"], Decimal(300))

	def test_new_original_number_starts_an_order_when_its_other_headers_are_blank(self):
		alpha, beta = self.read_test_archive(rows=[
			["Test Company", "Buyer Alpha", "AC012", "PO-A", "2026-08-01", None, None, "CNY", "Stock A", 1, 100],
			[None, None, None, None, None, "OLD-B", None, "CNY", "Stock B", 1, 200],
		])
		self.assertEqual(alpha.origins, (2,))
		self.assertEqual(alpha.summary["number"], "")
		self.assertEqual(alpha.summary["amount"], Decimal(100))
		self.assertEqual(beta.origins, (3,))
		self.assertEqual(beta.summary["number"], "OLD-B")
		self.assertEqual(beta.summary["po_no"], "")
		self.assertEqual(beta.summary["customer_name"], "")
		self.assertTrue(beta.summary["review"])

	def test_po_only_rows_join_only_an_unambiguous_original_order(self):
		alpha, beta, ambiguous = self.read_test_archive(rows=[
			["Test Company", "Buyer Alpha", "AC012", "PO-A", "2026-08-01", "OLD-A", None, "CNY", "Stock A", 1, 10],
			["Test Company", "Buyer Alpha", "AC012", "PO-A", "2026-08-01", None, None, "CNY", "Stock B", 1, 20],
			["Test Company", "Buyer Alpha", "AC012", "PO-A", "2026-08-02", "OLD-B", None, "CNY", "Stock C", 1, 30],
			["Test Company", "Buyer Alpha", "AC012", "PO-A", None, None, None, "CNY", "Stock D", 1, 40],
		])
		self.assertEqual(alpha.origins, (2, 3))
		self.assertEqual(alpha.summary["amount"], Decimal(30))
		self.assertEqual(beta.origins, (4,))
		self.assertEqual(ambiguous.origins, (5,))
		self.assertTrue(ambiguous.summary["review"])
		self.assertIsNone(ambiguous.summary["amount"])

	def test_unresolved_order_dates_hide_the_summed_amount(self):
		record, = self.read_test_archive(rows=[
			["Test Company", "Buyer Alpha", "AC012", "EXCHANGE", "2026-08-01", None, None, "CNY", "Stock A", 1, 100],
			["Test Company", "Buyer Alpha", "AC012", "EXCHANGE", "2026-08-02", None, None, "CNY", "Stock B", 1, 200],
		])
		self.assertEqual(record.origins, (2, 3))
		self.assertTrue(record.summary["review"])
		self.assertTrue(record.summary["amount_review"])
		self.assertIsNone(record.summary["amount"])

	def test_orders_with_separate_original_numbers_can_share_a_customer_po(self):
		book = orders.archive._read_rows(workbook_data(same_customer=True), limit=None, include_numbers=True,
			archive_doctype=orders.DOCTYPE)
		with patch.object(orders.history, "_customers", return_value=defaultdict(set)):
			groups = list(orders._archive_groups(book, ["Test Company"]))
		self.assertEqual([tuple(index for member in group for index, _ in member.rows)
			for group in groups], [(2, 3), (4,)])

	def test_current_orders_match_the_readable_customer_code_without_an_order_snapshot(self):
		def get_list(doctype, **kwargs):
			if doctype == "Customer":
				if kwargs.get("pluck"):
					self.assertIn(["custom_customer_code", "like", "%ac012%"], kwargs["or_filters"])
					return ["Customer-012"]
				return [frappe._dict(name="Customer-012", custom_customer_code="AC012")]
			self.assertIn(["customer", "in", ["Customer-012"]], kwargs["or_filters"])
			if kwargs["fields"] == [{"COUNT": "name", "as": "total"}]:
				return [frappe._dict(total=1)]
			return [frappe._dict(name="SO-legacy", customer="Customer-012")]

		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "get_permitted_fields", return_value=["name", "customer", "custom_customer_code"]),
			patch.object(frappe, "get_list", side_effect=get_list),
		):
			page = orders.get_orders(keyword="AC012", source="formal")
		self.assertEqual(page["rows"][0]["number"], "SO-legacy")
		self.assertEqual(page["rows"][0]["customer_code"], "AC012")

	def test_only_a_complete_visible_import_link_collapses_an_archive(self):
		linked = archived_order(2, date(2026, 8, 1))
		partial = archived_order(4, date(2026, 8, 1))
		hidden = archived_order(6, date(2026, 8, 1), customer="AC023")
		same_number_elsewhere = archived_order(8, date(2026, 8, 1), company="Second Company")
		task = frappe._dict(name="Sales Order Archive")
		search = [["customer", "like", "%AC012%"]]
		with (
			patch.object(orders, "completed_documents", return_value={
				(2, 3): "SO-visible", (4,): "SO-visible", (6, 7): "SO-hidden",
			}),
			patch.object(frappe, "get_list", side_effect=[
				["SO-visible"], [frappe._dict(company="Test Company", customer="AC012", po_no="PO-12")], ["SO-visible"],
			]) as get_list,
		):
			remaining, confirmed = orders._link_archive_orders(
				[linked, partial, hidden, same_number_elsewhere], task,
				{"company", "customer", "po_no"}, [], search,
			)
		self.assertEqual(remaining, [partial, hidden, same_number_elsewhere])
		self.assertEqual(confirmed, {"SO-visible": [linked]})
		self.assertTrue(partial.summary["review"])
		self.assertFalse(hidden.summary["review"])
		self.assertFalse(same_number_elsewhere.summary["review"])
		self.assertIn(["docstatus", "in", [1, 2]], get_list.call_args_list[0].kwargs["filters"])
		self.assertEqual(get_list.call_args_list[2].kwargs["or_filters"], search)

	def test_duplicate_review_status_agrees_between_combined_and_archive_searches(self):
		def get_list(doctype, **kwargs):
			if kwargs.get("pluck") == "name":
				return ["SO-linked"]
			if kwargs["fields"] == ["company", "customer", "po_no"]:
				return [frappe._dict(company="Test Company", customer="AC012", po_no="PO-12")]
			if kwargs["fields"] == [{"COUNT": "name", "as": "total"}]:
				return [frappe._dict(total=1)]
			return [frappe._dict(name="SO-linked")]

		def archive_entries(*args):
			return [archived_order(2, date(2026, 8, 1)), archived_order(4, date(2026, 8, 2))]

		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "get_permitted_fields", return_value=["name", "company", "customer", "po_no"]),
			patch.object(orders, "_archive_task", return_value=(object(), {"source_hash": "saved"})),
			patch.object(orders.archive, "_workbook", return_value=("Fixture.xlsx", b"")),
			patch.object(orders.archive, "_read_rows"),
			patch.object(orders, "_archived_orders", side_effect=archive_entries),
			patch.object(orders, "completed_documents", return_value={(2, 3): "SO-linked"}),
			patch.object(frappe, "get_list", side_effect=get_list),
		):
			combined = orders.get_orders(source="all")["rows"]
			history_rows = orders.get_orders(source="archive")["rows"]
		self.assertEqual([row["source"] for row in combined], ["archive", "formal"])
		self.assertEqual(combined[1]["history"][0]["row"], 2)
		self.assertTrue(combined[0]["review"])
		self.assertEqual([(row["history"][0]["row"], row["review"]) for row in history_rows],
			[(4, True), (2, False)])

	def test_combined_pages_keep_native_order_and_include_each_source_once(self):
		formal = [
			frappe._dict(name=f"SO-{index}", transaction_date=date(2026, 10, 1) - timedelta(days=index // 2))
			for index in range(38)
		]
		historical = [archived_order(index * 2, date(2026, 10, 1) - timedelta(days=index))
			for index in range(1, 12)]
		expected = [("formal", row.name, row.transaction_date) for row in formal]
		expected.extend(("archive", entry.origins[0], entry.summary["date"]) for entry in historical)
		expected.sort(key=lambda entry: (entry[2], entry[0] == "formal"), reverse=True)

		def get_list(doctype, *, fields, **kwargs):
			self.assertEqual(doctype, "Sales Order")
			if fields == [{"COUNT": "name", "as": "total"}]:
				return [frappe._dict(total=len(formal))]
			self.assertNotIn("grand_total", fields)
			self.assertNotIn("currency", fields)
			self.assertEqual(kwargs["order_by"], "transaction_date desc, name desc")
			return formal[kwargs["start"] : kwargs["start"] + kwargs["page_length"]]

		actual = []
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "get_permitted_fields", return_value=["name", "transaction_date"]),
			patch.object(orders, "_archive_task", return_value=(object(), {"source_hash": "saved"})),
			patch.object(orders.archive, "_workbook", return_value=("Fixture.xlsx", b"")),
			patch.object(orders.archive, "_read_rows"),
			patch.object(orders, "_archived_orders", side_effect=lambda *args: iter(historical)),
			patch.object(orders, "_link_archive_orders", side_effect=lambda rows, *args, **kwargs: (rows, {})),
			patch.object(frappe, "get_list", side_effect=get_list),
		):
			for start in (0, 20, 40, 60):
				page = orders.get_orders(start=start)
				self.assertEqual(page["total"], 49)
				self.assertFalse(page["read_amounts"])
				actual.extend((row["source"], row["number"] or row["history"][0]["row"], row["date"])
					for row in page["rows"])
		self.assertEqual(actual, expected)

	def test_unavailable_workbook_preserves_formal_results(self):
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "get_permitted_fields", return_value=["name"]),
			patch.object(orders, "_archive_task", return_value=(object(), {"source_hash": "saved"})),
			patch.object(orders.archive, "_workbook", side_effect=OSError),
			patch.object(frappe, "get_list", side_effect=[[frappe._dict(total=1)], [frappe._dict(name="SO-1")]]),
		):
			page = orders.get_orders()
		self.assertTrue(page["history_unavailable"])
		self.assertEqual(page["total"], 1)
		self.assertEqual(page["rows"][0]["number"], "SO-1")

	def test_detail_checks_permission_and_archive_hash_before_loading_rows(self):
		with (
			patch.object(frappe, "has_permission", return_value=False),
			patch.object(orders, "_archive_task") as task,
		):
			with self.assertRaises(frappe.PermissionError):
				orders.get_archived_order(2, "saved")
			task.assert_not_called()
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "_archive_task", return_value=(frappe._dict(name="Archive"), {"source_hash": "saved"})),
			patch.object(orders.archive, "_workbook") as read_book,
		):
			with self.assertRaises(frappe.ValidationError):
				orders.get_archived_order(2, "stale")
			read_book.assert_not_called()

	def test_detail_returns_only_the_selected_original_rows(self):
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "_archive_task", return_value=(frappe._dict(name="Archive"), {"source_hash": "saved"})),
			patch.object(orders.archive, "_workbook", return_value=("Fixture.xlsx", workbook_data())),
			patch.object(orders.history, "_customers", return_value=defaultdict(set)),
			patch.object(frappe, "get_all", return_value=["Test Company"]),
		):
			detail = orders.get_archived_order(2, "saved")
		self.assertEqual(detail["data_import"], "Archive")
		self.assertEqual(detail["sheet"], "Original orders")
		self.assertEqual([row["row"] for row in detail["rows"]], [2, 3])
		self.assertEqual(detail["rows"][1]["values"][8], "Stock B")
