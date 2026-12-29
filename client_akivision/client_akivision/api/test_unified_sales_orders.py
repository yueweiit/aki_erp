import json
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.query_builder.functions import Cast
from openpyxl import Workbook

from client_akivision.client_akivision.api import unified_sales_orders as orders
from client_akivision.utils import fulfilment_tasks

ARCHIVE_SOURCE = {"data_import": "Sales Order Archive", "archived": True, "can_archive": False}


class TestSalesRegisterScope(TestCase):
	def test_task_search_combines_parent_and_permitted_item_fields_as_alternatives(self):
		for doctype in ("Sales Order", "Delivery Note"):
			with (
				patch.object(frappe, "has_permission", return_value=True),
				patch.object(orders, "get_permitted_fields", return_value=["custom_internal_model"]),
			):
				filters = orders._keyword_matches(doctype, "LM-001", {"name"}, ("name",),
					{"item_code", "item_name"})
				self.assertEqual(len(filters), 1)
				sql = filters[0].get_sql()
				for key in (" OR ", "item_name", "item_code", "custom_internal_model", "parentfield", "parenttype"):
					self.assertIn(key, sql)
				for key in ("custom_external_model", "custom_excel_goods_name"):
					self.assertNotIn(key, sql)
				self.assertIsNone(orders._matching_item_parents(doctype, set(), "LM-001"))

	def test_submit_scope_distinguishes_link_restrictions_ownership_and_submit_shares(self):
		table = frappe.qb.DocType("Sales Order")
		with (
			patch("client_akivision.utils.job_shares.managed", return_value=False) as managed,
			patch.object(frappe.permissions, "get_role_permissions", return_value={"submit": 1}) as roles,
			patch.object(fulfilment_tasks, "document_link_conditions", return_value=[table.customer == "AC1"]) as links,
			patch.object(fulfilment_tasks, "permission_query_conditions", return_value="1=0") as scope,
		):
			sql = fulfilment_tasks._order_submit_condition(table, "user").get_sql()
			scope.assert_called_once_with(user="user", doctype="Sales Order", ptype="submit")
			links.assert_called_once_with("Sales Order", "user", include_parent=True)
			for key in ("customer", "1=0", " OR ", "submit", "share_name"):
				self.assertIn(key, sql)
			roles.return_value = {"if_owner": {"submit": 1}}
			self.assertIn("owner", fulfilment_tasks._order_submit_condition(table, "user").get_sql())
			roles.return_value = {"read": 1}
			only_share = fulfilment_tasks._order_submit_condition(table, "user").get_sql()
			self.assertIn("submit", only_share)
			self.assertNotIn("docstatus", only_share)
			managed.return_value = True
			self.assertNotIn("share_name", fulfilment_tasks._order_submit_condition(table, "user").get_sql())
			roles.return_value = {"submit": 1}
			managed_sql = fulfilment_tasks._order_submit_condition(table, "user").get_sql()
			self.assertIn("1=0", managed_sql)
			self.assertNotIn("share_name", managed_sql)

	def test_completed_orders_leave_the_sales_waiting_queue(self):
		(stage, doctype, filters), = fulfilment_tasks._sources("sales", "waiting")
		self.assertEqual((stage, doctype), ("sales_progress", "Sales Order"))
		self.assertEqual(filters["status"][0], "not in")
		self.assertIn("Completed", filters["status"][1])

	def test_calculated_status_respects_lifecycle_and_missing_fields(self):
		today = date(2026, 12, 1)
		state = dict(docstatus=1, per_delivered=10, per_billed=0, delivery_date="2026-11-30",
			advance_payment_status="", skip_delivery_note=0)
		row = dict(status="To Deliver and Bill", amount=100, indicator=state)
		self.assertEqual(orders._display_status(row, today), "Overdue")
		for terminal in ("Completed", "Closed", "On Hold", "Cancelled"):
			self.assertEqual(orders._display_status(dict(row, status=terminal), today), terminal)
		state["advance_payment_status"] = "Requested"
		self.assertEqual(orders._display_status(row, today), "To Pay")
		state.update(advance_payment_status="", per_delivered=100)
		self.assertEqual(orders._display_status(row, today), "To Bill")
		state.pop("per_billed")
		self.assertEqual(orders._display_status(row, today), row["status"])


def workbook_data(*, same_customer=False, rows=None, extra_headers=()):
	book = Workbook()
	sheet = book.active
	sheet.title = "Original orders"
	sheet.append(["公司", "客户名称", "客户代码", "客户订单号", "订单日期", "编号",
		"订单状态", "货币", "产品代码", "数量", "含税单价", "原表备注", *extra_headers])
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
	def setUp(self):
		# Load metadata before any test replaces list queries with fixture rows.
		frappe.get_meta(orders.DOCTYPE)

	def read_test_archive(self, *, rows=None, extra_headers=(), read_prices=True, confirmed_currency=""):
		book = orders.archive._read_rows(
			workbook_data(rows=rows, extra_headers=extra_headers), limit=None, include_numbers=True, archive_doctype=orders.DOCTYPE,
		)

		def records(doctype, **kwargs):
			if doctype == "Company":
				return [frappe._dict(name="Test Company", default_currency="CNY")]
			self.assertEqual(doctype, "Currency")
			return ["CNY", "USD"]

		with (
			patch.object(frappe, "get_all", side_effect=records),
			patch.object(orders.history, "_customers", return_value=defaultdict(set)),
			patch.object(orders, "_readable_customers", return_value={}),
		):
			state = {"source_hash": "saved", "currency_confirmations": [{"currency": confirmed_currency}]}
			return list(orders._archived_orders(book, state, True, read_prices=read_prices))

	def test_order_due_date_ignores_line_dates_and_sales_person_is_a_separate_filter(self):
		order = ["Test Company", "Buyer Alpha", "AC012", "PO-12", "2026-08-01", "OLD-001",
			None, "CNY", "Stock A", 1, 10, None, "Anna", "2026-10-10", "2026-08-15", "2026-09-02"]
		headers = ("业务员", "交货日期 (yyyy-mm-dd)", "交货日期\uff08明细\uff09", "交货日期 [items.delivery_date]")
		record, = self.read_test_archive(rows=[order], extra_headers=headers)
		self.assertEqual(record.summary["delivery_date"], date(2026, 10, 10))
		def by_person(name):
			return list(orders._select_archive([record], "alpha", "", None, None, po_no="12", sales_person=name))

		self.assertEqual(by_person("nNA"), [record])
		self.assertFalse(by_person("Alpha"))
		order[13] = None
		record, = self.read_test_archive(rows=[order], extra_headers=headers)
		self.assertIsNone(record.summary["delivery_date"])

	def test_task_scope_limits_order_count_and_uses_header_date(self):
		row = frappe._dict(name="SO-1", delivery_date=date(2026, 8, 2))
		condition = ["name", "=", "SO-1"]
		with (
			patch.object(orders, "_check_read"),
			patch.object(orders, "get_permitted_fields", return_value={"name", "delivery_date"}),
			patch.object(orders, "_readable_child_fields", return_value=set()),
			patch.object(orders.archive, "get_list_history_source") as archive,
			patch.object(orders.fulfilment_tasks, "sales_step_filter", return_value=("sales_exception", "Test", condition)),
			patch.object(frappe, "get_all", return_value=[frappe._dict(sales_order="SO-1", reason="Check supply")]),
			patch.object(frappe, "get_list", side_effect=[[frappe._dict(total=21)], [row]]) as query,
		):
			page = orders.get_orders(start=20, task_view="blocked")
		archive.assert_not_called()
		for call in query.call_args_list:
			self.assertIn(condition, call.kwargs["filters"])
		self.assertEqual(page["rows"][0]["task_issue"], "Check supply")
		self.assertEqual(page["rows"][0]["delivery_date"], row.delivery_date)

	def test_archive_items_follow_workbook_order_and_keep_distinct_models(self):
		rows = [
			["Test Company", "Buyer Alpha", "AC012", "PO-12", "2026-08-01", "OLD-001",
				"已关闭", "CNY", "Stock A", 2, 10, None, "01034", "EXT-1", "首件", "李明"],
			[None] * 8 + ["Stock B", 3, 5, None, "02002", "EXT-2", "次件"],
		]
		headers = ("内部型号", "型号", "货物名称", "业务员")
		order, = self.read_test_archive(rows=rows, extra_headers=headers)
		self.assertEqual(order.summary["po_no"], "PO-12")
		self.assertEqual(order.summary["number"], "OLD-001")
		self.assertEqual(order.summary["amount"], 35)
		self.assertEqual(order.summary["sales_person"], ["李明"])
		self.assertEqual(order.summary["items"], [
			{"internal_model": "01034", "external_model": "EXT-1", "goods_name": "首件", "qty": 2, "unit_price": 10},
			{"internal_model": "02002", "external_model": "EXT-2", "goods_name": "次件", "qty": 3, "unit_price": 5},
		])
		restricted, = self.read_test_archive(rows=rows, extra_headers=headers, read_prices=False)
		self.assertTrue(all("unit_price" not in item for item in restricted.summary["items"]))
		self.assertEqual(restricted.summary["unit_price_currency"], "")

	def test_archive_base_total_currency_does_not_label_unit_price(self):
		rows = [["Test Company", "Buyer Alpha", "AC012", "PO-12", "2026-08-01", "OLD-001",
			None, None, "Stock A", 1, 10, None, 72]]
		for confirmed_currency in ("USD", ""):
			with self.subTest(confirmed_currency=confirmed_currency):
				order, = self.read_test_archive(
					rows=rows, extra_headers=("本位币含税总计",), confirmed_currency=confirmed_currency,
				)
				self.assertEqual(order.summary["amount"], 72)
				self.assertEqual(order.summary["currency"], "CNY")
				self.assertEqual(order.summary["items"][0]["unit_price"], 10)
				self.assertEqual(order.summary["unit_price_currency"], confirmed_currency)

	def test_archive_unit_price_currency_respects_explicit_source_values(self):
		first = ["Test Company", "Buyer Alpha", "AC012", "PO-12", "2026-08-01", "OLD-001",
			None, "人民币", "Stock A", 1, 10]
		second = [None] * 7 + ["USD", "Stock B", 1, 5]
		order, = self.read_test_archive(rows=[first], confirmed_currency="USD")
		self.assertEqual(order.summary["unit_price_currency"], "CNY")
		conflict, = self.read_test_archive(rows=[first, second], confirmed_currency="USD")
		self.assertEqual(conflict.summary["unit_price_currency"], "")
		self.assertTrue(conflict.summary["amount_review"])

	def test_archive_untaxed_rate_does_not_display_as_tax_inclusive(self):
		order, = self.read_test_archive(
			rows=[["Test Company", "Buyer Alpha", "AC012", "PO-12", "2026-08-01", None,
				None, "CNY", "Stock A", 2, None, None, 25, 56.5]],
			extra_headers=("不含税单价", "订单含税金额"),
		)
		self.assertEqual(order.summary["amount"], Decimal("56.5"))
		self.assertIsNone(order.summary["items"][0]["unit_price"])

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

	def test_archive_continuation_cannot_inherit_a_company_from_an_ambiguous_order(self):
		def line(company):
			return [company, "Buyer Alpha", "AC012", "PO-12", "2026-08-01", "OLD-001",
				None, "CNY", "Stock A", 2, 10]

		for other in ("Other Company", "Unknown Company"):
			with self.subTest(other=other):
				book = orders.archive._read_rows(workbook_data(rows=[line("Test Company"), line(None), line(other)]),
					limit=None, include_numbers=True, archive_doctype=orders.DOCTYPE)
				with patch.object(orders.history, "_customers", return_value=defaultdict(set)):
					groups = orders._archive_groups(book, ["Test Company", "Other Company"])
				continuation_group = next(group for group in groups
					if any(index == 3 for member in group for index, _ in member.rows))
				self.assertFalse(orders._archive_group_visible(continuation_group, "Test Company",
					{"Test Company"}, scoped=True))

	def test_archive_search_matches_original_items_and_other_columns_on_continuation_rows(self):
		active = self.read_test_archive()
		for term in ("stock b", "archive-only note"):
			with self.subTest(term=term):
				matched = list(orders._select_archive(active, term, "", None, None))
				self.assertEqual([order.origins for order in matched], [(2, 3)])

	def test_customer_po_search_only_matches_displayed_numbers_in_all_orders(self):
		records = self.read_test_archive()
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "get_permitted_fields", return_value=["name", "po_no"]),
			patch.object(orders.archive, "get_list_history_source", return_value=ARCHIVE_SOURCE),
			patch.object(orders.history, "_archive_task", return_value=(object(), {"source_hash": "saved"})),
			patch.object(orders.archive, "_workbook", return_value=("Fixture.xlsx", b"")),
			patch.object(orders.archive, "_read_rows"),
			patch.object(orders, "_archived_orders", return_value=records),
			patch.object(orders, "completed_documents", return_value={}),
			patch("client_akivision.client_akivision.api.unified_delivery_notes.add_archive_progress"),
			patch.object(frappe, "get_list", return_value=[frappe._dict(total=0)]),
		):
			self.assertEqual(orders.get_orders(po_no=" O-1 ")["total"], 2)
			page = orders.get_orders(po_no="pO-12", keyword="AC012")
			self.assertEqual([row["number"] for row in page["rows"]], ["OLD-001"])
			for unrelated in ("OLD-001", "AC012", "Stock B", "%", "_"):
				with self.subTest(po_no=unrelated):
					self.assertEqual(orders.get_orders(po_no=unrelated)["total"], 0)

	def test_customer_number_symbols_are_literal_in_both_searches_and_archives(self):
		numbers = [
			"PO-Ⅱ-001", "PO-II-001", "PO№2026", "PONO2026", "PO-①", "PO-1",
			"PO-⑩", "PO-10", "PO_2%", "PO-2X", "PO\\23", "PO23",
		]
		records = self.read_test_archive(rows=[
			["Test Company", "Buyer Alpha", "AC012", number, "2026-08-01", None, None, "CNY", "A", 1, 10]
			for number in numbers
		])
		self.assertCountEqual([entry.summary["po_no"] for entry in records], numbers)

		# Run Frappe's actual LIKE predicates over synthetic rows without writing any documents.
		cast_type = "TEXT" if frappe.db.db_type == "postgres" else "CHAR"
		queries = [frappe.qb.select(Cast(number, cast_type).as_("po_no")) for number in numbers]
		table = queries[0]
		for branch in queries[1:]:
			table = table.union_all(branch)
		table = table.as_("test_orders")
		for needle, expected in [
			("po-Ⅱ-001", "PO-Ⅱ-001"), ("-ii-", "PO-II-001"), ("№20", "PO№2026"),
			("①", "PO-①"), ("⑩", "PO-⑩"), ("_2%", "PO_2%"), ("\\23", "PO\\23"),
		]:
			for term, po in [(needle, ""), ("", needle)]:
				with self.subTest(keyword=term, po_no=po):
					filters, search = orders._formal_filters({"po_no"}, term, "", None, None, po_no=po)
					query = frappe.get_list(orders.DOCTYPE, fields=["po_no"], order_by="",
						filters=filters, or_filters=search, run=False)
					matches = query.replace_table(frappe.qb.DocType(orders.DOCTYPE), table).run(pluck=True)
					self.assertEqual(matches, [expected])
					selected = orders._select_archive(records, term, "", None, None, po_no=po)
					self.assertEqual([record.summary["po_no"] for record in selected], [expected])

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
		customer_queries = []

		def get_list(doctype, **kwargs):
			if doctype == "Customer":
				if kwargs.get("pluck"):
					customer_queries.append(kwargs)
					return ["Customer-012"]
				return [frappe._dict(name="Customer-012", custom_customer_code="AC012")]
			self.assertIn("customer IN ('Customer-012')", kwargs["or_filters"][0].get_sql())
			if kwargs["fields"] == [{"COUNT": "name", "as": "total"}]:
				return [frappe._dict(total=1)]
			return [frappe._dict(name="SO-legacy", customer="Customer-012")]

		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "get_permitted_fields", return_value=["name", "customer", "custom_customer_code"]),
			patch.object(frappe, "get_list", side_effect=get_list),
		):
			page = orders.get_orders(keyword="AC012", source="formal")
		lookup, = customer_queries
		sql, params = frappe.get_list("Customer", run=False, **lookup).walk()
		self.assertIn("custom_customer_code", sql)
		self.assertIn("%AC012%", params.values())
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

		def archive_entries(*args, **kwargs):
			return [archived_order(2, date(2026, 8, 1)), archived_order(4, date(2026, 8, 2))]

		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "get_permitted_fields", return_value=["name", "company", "customer", "po_no"]),
			patch.object(orders.archive, "get_list_history_source", return_value=ARCHIVE_SOURCE),
			patch.object(orders.history, "_archive_task", return_value=(object(), {"source_hash": "saved"})),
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
			patch.object(orders.archive, "get_list_history_source", return_value=ARCHIVE_SOURCE),
			patch.object(orders.history, "_archive_task", return_value=(object(), {"source_hash": "saved"})),
			patch.object(orders.archive, "_workbook", return_value=("Fixture.xlsx", b"")),
			patch.object(orders.archive, "_read_rows"),
			patch.object(orders, "_archived_orders", side_effect=lambda *args, **kwargs: iter(historical)),
			patch.object(orders, "_link_archive_orders", side_effect=lambda rows, *args, **kwargs: (rows, {})),
			patch.object(frappe, "get_list", side_effect=get_list),
		):
			for start in (0, 20, 40, 60):
				page = orders.get_orders(start=start)
				self.assertEqual(page["total"], 49)
				self.assertEqual(page["history_source"], ARCHIVE_SOURCE)
				self.assertFalse(page["read_amounts"])
				actual.extend((row["source"], row["number"] or row["history"][0]["row"], row["date"])
					for row in page["rows"])
		self.assertEqual(actual, expected)

	def test_pending_orders_apply_status_filters_before_count_and_pagination(self):
		rows = [frappe._dict(name="SO-OPEN", status="To Deliver and Bill")]
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "get_permitted_fields", return_value=["name", "docstatus", "status"]),
			patch.object(orders.archive, "get_list_history_source") as archive_lookup,
			patch.object(frappe, "get_list", side_effect=[[frappe._dict(total=21)], rows]) as get_list,
		):
			page = orders.get_orders(source="all", pending_only=1, start=20)

		archive_lookup.assert_not_called()
		self.assertIsNone(page["history_source"])
		expected = [["docstatus", "in", [0, 1]], ["status", "not in", ("Completed", "Closed", "Cancelled")]]
		count_query, page_query = get_list.call_args_list
		self.assertEqual(count_query.kwargs["filters"], expected)
		self.assertEqual(page_query.kwargs["filters"], expected)
		self.assertEqual(page_query.kwargs["start"], 20)
		self.assertEqual(page["total"], 21)
		self.assertEqual([row["source"] for row in page["rows"]], ["formal"])

	def test_pending_order_count_respects_field_permissions(self):
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "get_permitted_fields", return_value=["name", "docstatus"]),
			patch.object(frappe, "get_list", return_value=[frappe._dict(total=0)]) as get_list,
		):
			page = orders.get_orders(pending_only=1)

		self.assertEqual(get_list.call_args.kwargs["filters"], [["name", "=", ""]])
		self.assertEqual(page["total"], 0)

	def test_customer_po_and_keyword_are_combined_before_count_and_pagination(self):
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "get_permitted_fields", return_value=[
				"name", "po_no", "transaction_date", "docstatus", "status",
			]),
			patch.object(frappe, "get_list", side_effect=[
				[frappe._dict(total=21)], [frappe._dict(name="SO-21", po_no="001_A%7")],
			]) as get_list,
		):
			page = orders.get_orders(po_no=" 001_A% ", keyword="SO-", pending_only=1, start=20, from_date="2026-12-01")
		self.assertEqual(page["rows"][0]["po_no"], "001_A%7")
		count_query, page_query = get_list.call_args_list
		for query in (count_query, page_query):
			sql, params = frappe.get_list(orders.DOCTYPE, run=False, **query.kwargs).walk()
			self.assertIn("po_no", sql)
			self.assertIn(r"%001\_A\%%", params.values())
			self.assertIn(["transaction_date", ">=", date(2026, 12, 1)], query.kwargs["filters"])
			self.assertIn(["docstatus", "in", [0, 1]], query.kwargs["filters"])
			self.assertIn("%SO-%", params.values())
			self.assertIn(" OR ", sql)
		self.assertEqual(page_query.kwargs["start"], 20)

	def test_customer_po_filter_cannot_reveal_restricted_order_numbers(self):
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "get_permitted_fields", return_value=["name"]),
			patch.object(orders.archive, "get_list_history_source") as archive_lookup,
			patch.object(frappe, "get_list", return_value=[frappe._dict(total=0)]) as get_list,
		):
			page = orders.get_orders(source="all", po_no="123")
			self.assertEqual(orders.get_orders(source="archive", po_no="123")["total"], 0)
		archive_lookup.assert_not_called()
		self.assertEqual(get_list.call_args.kwargs["filters"], [["name", "=", ""]])
		self.assertEqual(page["total"], 0)

	def test_restricted_po_is_absent_from_archive_search_summary_and_detail(self):
		content = workbook_data(extra_headers=("Customer PO No [po_no]",), rows=[
			["Test Company", "Buyer Alpha", "AC012", "PO-12", "2026-08-01", "OLD-001",
				None, "CNY", "Stock A", 2, 10, "Visible note", "PO-12"],
		])

		def companies(doctype, **kwargs):
			self.assertEqual(doctype, "Company")
			if kwargs.get("pluck"):
				return ["Test Company"]
			return [frappe._dict(name="Test Company", default_currency="CNY")]

		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "get_permitted_fields", return_value=["name"]),
			patch.object(orders.archive, "get_list_history_source", return_value=ARCHIVE_SOURCE),
			patch.object(orders.history, "_archive_task", return_value=(frappe._dict(name="Archive"), {"source_hash": "saved"})),
			patch.object(orders.archive, "_workbook", return_value=("Fixture.xlsx", content)),
			patch.object(orders.history, "_customers", return_value=defaultdict(set)),
			patch.object(orders, "completed_documents", return_value={}),
			patch("client_akivision.client_akivision.api.unified_delivery_notes.add_archive_progress"),
			patch.object(frappe, "get_all", side_effect=companies),
			patch.object(frappe, "get_list", return_value=[frappe._dict(total=0)]),
		):
			page = orders.get_orders()
			self.assertFalse(page["read_po_no"])
			self.assertEqual(page["rows"][0]["po_no"], "")
			self.assertEqual(orders.get_orders(keyword="PO-12")["total"], 0)
			self.assertEqual(orders.get_orders(source="archive", po_no="PO-12")["total"], 0)
			self.assertEqual(orders.get_orders(keyword="Stock A")["total"], 1)
			detail = orders.get_archived_order(2, "saved")
			values = detail["rows"][0]["values"]
			self.assertEqual((values[3], values[11], values[12]), ("", "Visible note", ""))

	def test_formal_status_inputs_respect_field_and_amount_permissions(self):
		record = frappe._dict(
			name="SO-OPEN", docstatus=1, status="To Deliver and Bill", grand_total=100, base_grand_total=100,
			currency="CNY", advance_payment_status="Requested", skip_delivery_note=0, per_delivered=0,
			per_billed=0, delivery_date=date(2026, 12, 31),
		)
		allowed_status_fields = {"docstatus", "advance_payment_status", "per_delivered"}

		def get_list(doctype, *, fields, **kwargs):
			self.assertEqual(doctype, "Sales Order")
			if fields == [{"COUNT": "name", "as": "total"}]:
				return [frappe._dict(total=1)]
			return [frappe._dict({field: record[field] for field in fields})]

		for permitted, status_fields, can_read_amount in (
			(set(record), set(orders.INDICATOR_FIELDS), True),
			({"name", "status", "grand_total", "currency", *allowed_status_fields}, allowed_status_fields, False),
		):
			with (
				self.subTest(can_read_amount=can_read_amount),
				patch.object(frappe, "has_permission", return_value=True),
				patch.object(orders, "get_permitted_fields", return_value=permitted),
				patch.object(frappe, "get_list", side_effect=get_list) as query,
			):
				page = orders.get_orders(pending_only=1)
				row, = page["rows"]
				queried = set(query.call_args.kwargs["fields"])
				self.assertEqual(queried.intersection(orders.INDICATOR_FIELDS), status_fields)
				self.assertEqual(row["indicator"], {field: record[field] for field in status_fields})
				self.assertEqual(row["status"], record.status)
				self.assertEqual(page["read_amounts"], can_read_amount)
				self.assertEqual(row["amount"], record.grand_total if can_read_amount else None)
				if not can_read_amount:
					self.assertFalse(queried & orders.AMOUNT_FIELDS)
					self.assertEqual(row["currency"], "")

	def test_formal_items_use_the_visible_order_and_readable_models(self):
		record = frappe._dict(name="SO-1", po_no="PO-A", currency="CNY", grand_total=25, base_grand_total=25)
		line = dict(parent=record.name, item_code="PROD", item_name="Item snapshot",
			custom_external_model="Customer model", custom_excel_model="Original model",
			custom_excel_goods_name="Original goods", qty=2, rate=12.5)
		other_line = dict(line, custom_external_model="", custom_excel_goods_name="", qty=1, rate=0)
		permitted = {
			"Sales Order": set(record),
			"Sales Order Item": set(line),
			"Item": {"custom_internal_model", "custom_external_model"},
			"Sales Team": {"sales_person"},
			"Sales Taxes and Charges": {"included_in_print_rate"},
		}

		def get_list(doctype, *, fields, **kwargs):
			if doctype == "Sales Order":
				return [frappe._dict(total=1)] if isinstance(fields[0], dict) else [record]
			if doctype == "Item":
				self.assertEqual(set(fields), {"name", *permitted["Item"]})
				item = dict(name="PROD", custom_internal_model="0012", custom_external_model="Catalog model")
				return [frappe._dict({field: item[field] for field in fields})]
			self.assertEqual(kwargs["filters"]["parent"], ["in", ["SO-1"]])
			self.assertEqual(kwargs["filters"]["parenttype"], "Sales Order")
			self.assertEqual(kwargs["parent_doctype"], "Sales Order")
			if doctype == "Sales Team":
				return [frappe._dict(parent="SO-1", sales_person="Sales A")]
			if doctype == "Sales Taxes and Charges":
				return [] if included else [frappe._dict(parent="SO-1", included_in_print_rate=0)]
			self.assertEqual(kwargs["filters"]["parentfield"], "items")
			self.assertEqual("rate" in fields, "rate" in permitted["Sales Order Item"])
			self.assertNotIn("custom_excel_model", fields)
			return [frappe._dict({field: entry[field] for field in fields}) for entry in (line, other_line)]

		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "get_permitted_fields", side_effect=lambda doctype, **_: permitted[doctype]),
			patch.object(frappe, "get_list", side_effect=get_list),
		):
			included = True
			result = orders.get_orders(source="formal")
			self.assertTrue(result["read_prices"])
			row, = result["rows"]
			self.assertEqual(row["sales_person"], ["Sales A"])
			self.assertEqual(row["amount"], 25)
			self.assertEqual(row["items"], [
				{"internal_model": "0012", "external_model": "Customer model",
					"goods_name": "Original goods", "qty": 2, "unit_price": 12.5},
				{"internal_model": "0012", "external_model": "Catalog model",
					"goods_name": "Item snapshot", "qty": 1, "unit_price": 0},
			])
			permitted["Item"].remove("custom_external_model")
			no_master_model, = orders.get_orders(source="formal")["rows"]
			self.assertEqual(no_master_model["items"][1]["external_model"], "")
			included = False
			self.assertNotIn("unit_price", orders.get_orders(source="formal")["rows"][0]["items"][0])
			permitted["Sales Order Item"].remove("rate")
			restricted = orders.get_orders(source="formal")
			self.assertFalse(restricted["read_prices"])
			self.assertNotIn("unit_price", restricted["rows"][0]["items"][0])
			self.assertEqual(restricted["rows"][0]["amount"], 25)

	def test_only_zero_fixed_charges_keep_an_already_inclusive_price(self):
		names = ["Free shipping", "Paid shipping", "Unknown charge", "Percentage tax", "No tax"]
		taxes = [
			frappe._dict(parent=names[0], included_in_print_rate=1, charge_type="On Net Total", tax_amount=13),
			frappe._dict(parent=names[0], included_in_print_rate=0, charge_type="Actual", tax_amount=0),
			frappe._dict(parent=names[1], included_in_print_rate=0, charge_type="Actual", tax_amount=10),
			frappe._dict(parent=names[2], included_in_print_rate=0, charge_type="Actual", tax_amount=None),
			frappe._dict(parent=names[3], included_in_print_rate=0, charge_type="On Net Total", tax_amount=0),
		]
		fields = {"included_in_print_rate", "charge_type", "tax_amount"}

		def children(doctype, parentfield, parents, selected_fields):
			self.assertEqual((doctype, parentfield, parents), ("Sales Taxes and Charges", "taxes", names))
			self.assertEqual(set(selected_fields), fields)
			return [frappe._dict({key: row[key] for key in ("parent", *selected_fields)}) for row in taxes]

		with (
			patch.object(orders, "_readable_child_fields", return_value=fields),
			patch.object(orders, "_order_children", side_effect=children),
		):
			self.assertEqual(orders._inclusive_price_orders(names), {"Free shipping", "No tax"})
			fields.remove("tax_amount")
			self.assertEqual(orders._inclusive_price_orders(names), {"No tax"})

	def test_restricted_table_cannot_be_read_through_its_child_fields(self):
		meta = frappe._dict(
			get_field=lambda _: frappe._dict(options=orders.ITEM_DOCTYPE, permlevel=1),
			get_permlevel_access=lambda _: [0],
		)
		with (
			patch.object(frappe, "get_meta", return_value=meta),
			patch.object(orders, "get_permitted_fields") as permitted_fields,
		):
			self.assertEqual(orders._readable_child_fields(orders.ITEM_DOCTYPE, "items"), set())
		permitted_fields.assert_not_called()

	def test_unarchived_workbook_keeps_formal_results_and_exposes_import_task(self):
		source = {"data_import": "Sales Order Archive", "archived": False, "can_archive": True}
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "get_permitted_fields", return_value=["name"]),
			patch.object(orders.archive, "get_list_history_source", return_value=source),
			patch.object(orders.archive, "_workbook") as read_book,
			patch.object(frappe, "get_list", side_effect=[[frappe._dict(total=1)], [frappe._dict(name="SO-1")]]),
		):
			page = orders.get_orders()
		read_book.assert_not_called()
		self.assertEqual(page["history_source"], source)
		self.assertFalse(page["history_unavailable"])
		self.assertEqual(page["rows"][0]["number"], "SO-1")

	def test_unavailable_workbook_preserves_formal_results(self):
		for lookup_error, workbook_error, expected_source, unavailable in (
			(OSError, None, None, True),
			(None, OSError, ARCHIVE_SOURCE, True),
			(None, frappe.PermissionError, None, False),
		):
			with (
				self.subTest(lookup_error=lookup_error, workbook_error=workbook_error),
				patch.object(frappe, "has_permission", return_value=True),
				patch.object(orders, "get_permitted_fields", return_value=["name"]),
				patch.object(orders.archive, "get_list_history_source", return_value=ARCHIVE_SOURCE, side_effect=lookup_error),
				patch.object(orders.history, "_archive_task", return_value=(object(), {"source_hash": "saved"})),
				patch.object(orders.archive, "_workbook", side_effect=workbook_error),
				patch.object(frappe, "get_list", side_effect=[[frappe._dict(total=1)], [frappe._dict(name="SO-1")]]),
			):
				page = orders.get_orders()
				self.assertEqual(page["history_unavailable"], unavailable)
				self.assertEqual(page["history_source"], expected_source)
				self.assertEqual(page["total"], 1)
				self.assertEqual(page["rows"][0]["number"], "SO-1")

	def test_invalid_archive_metadata_preserves_formal_results(self):
		task = frappe._dict(
			name=ARCHIVE_SOURCE["data_import"], reference_doctype=orders.DOCTYPE, import_type="Insert New Records",
			google_sheets_url=None, has_permission=lambda permission: permission == "read",
		)
		for template_options in (
			'{"broken":',
			"[]",
			json.dumps({orders.archive.KEY: "invalid"}),
			json.dumps({orders.archive.KEY: {"source_hash": "saved", "snapshot": "saved"}}),
			json.dumps({orders.archive.KEY: {"attachment": "Legacy File"}}),
		):
			task.template_options = template_options
			with (
				self.subTest(template_options=template_options),
				patch.dict(orders.archive.staging.TASKS, {(frappe.local.site, task.name): orders.DOCTYPE}, clear=True),
				patch.object(frappe, "has_permission", return_value=True),
				patch.object(orders, "get_permitted_fields", return_value=["name"]),
				patch.object(frappe, "get_doc", return_value=task),
				patch.object(orders.archive, "_workbook") as read_book,
				patch.object(frappe, "get_list", side_effect=[[frappe._dict(total=1)], [frappe._dict(name="SO-1")]]),
			):
				page = orders.get_orders()
				read_book.assert_not_called()
				self.assertTrue(page["history_unavailable"])
				self.assertIsNone(page["history_source"])
				self.assertEqual(page["total"], 1)
				self.assertEqual(page["rows"][0]["number"], "SO-1")

	def test_detail_checks_permission_and_archive_hash_before_loading_rows(self):
		with (
			patch.object(frappe, "has_permission", return_value=False),
			patch.object(orders.archive, "get_list_history_source") as archive_lookup,
		):
			with self.assertRaises(frappe.PermissionError):
				orders.get_archived_order(2, "saved")
		archive_lookup.assert_not_called()
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders.archive, "get_list_history_source", return_value=ARCHIVE_SOURCE),
			patch.object(orders.history, "_archive_task", return_value=(frappe._dict(name="Archive"), {"source_hash": "saved"})),
			patch.object(orders.archive, "_workbook") as read_book,
		):
			with self.assertRaises(frappe.ValidationError):
				orders.get_archived_order(2, "stale")
			read_book.assert_not_called()

	def test_detail_returns_only_the_selected_original_rows(self):
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(orders, "get_permitted_fields", return_value=["name", "po_no"]),
			patch.object(orders.archive, "get_list_history_source", return_value=ARCHIVE_SOURCE),
			patch.object(orders.history, "_archive_task", return_value=(frappe._dict(name="Archive"), {"source_hash": "saved"})),
			patch.object(orders.archive, "_workbook", return_value=("Fixture.xlsx", workbook_data())),
			patch.object(orders.history, "_customers", return_value=defaultdict(set)),
			patch.object(frappe, "get_all", return_value=["Test Company"]),
		):
			detail = orders.get_archived_order(2, "saved")
		self.assertEqual(detail["data_import"], "Archive")
		self.assertEqual(detail["sheet"], "Original orders")
		self.assertEqual([row["row"] for row in detail["rows"]], [2, 3])
		self.assertEqual(detail["rows"][0]["values"][3], "PO-12")
		self.assertEqual(detail["rows"][1]["values"][8], "Stock B")
