import json
from collections import defaultdict
from contextlib import ExitStack
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, call, patch

import frappe
from openpyxl import Workbook

from client_akivision.utils import order_dashboard_metrics as metrics
from client_akivision.utils import sales_dashboard_history, sales_product_ranking, selling_dashboard_metrics


class TestOrderDashboardMetrics(TestCase):
	def test_selling_workspace_replaces_average_card_once(self):
		chart = {"type": "chart", "data": {"chart_name": "Sales Order Trends", "col": 12}}
		summary = [{"type": "number_card", "data": {"number_card_name": name, "col": 4}}
			for name in ("Sales Orders", "Total Sales Amount")]
		average = {"type": "number_card", "data": {"number_card_name": "Average Order Value", "col": 4}}
		links = {"type": "card", "data": {"card_name": "Selling", "col": 4}}
		broken_card = {"type": "number_card", "data": "legacy value"}
		broken_reference = {"type": "number_card", "data": {"number_card_name": []}}
		content = selling_dashboard_metrics._selling_workspace_content(
			[None, chart, *summary, average, broken_card, broken_reference, {}, links]
		)
		self.assertEqual([block["type"] for block in content], ["chart", "number_card", "number_card", "custom_block", "card"])
		self.assertEqual([block["data"]["col"] for block in content], [12, 6, 6, 12, 4])
		self.assertEqual(content[3]["data"]["custom_block_name"], sales_product_ranking.RANKING_BLOCK)
		self.assertEqual(content[-1], links)
		self.assertEqual(selling_dashboard_metrics._selling_workspace_content(content), content)

	def test_product_ranking_limits_results_and_checks_order_access_before_querying(self):
		ranking = sales_product_ranking
		with (
			patch.object(ranking, "_can_read", return_value=False),
			patch.object(ranking, "_sales_scope") as scope_lookup,
		):
			for method in (ranking.get_sales_product_ranking, ranking.get_sales_product_ranking_reviews):
				with self.assertRaises(frappe.PermissionError):
					method()
			scope_lookup.assert_not_called()
			frappe.clear_messages()

		codes = [f"PRODUCT-{index:02}" for index in range(12)]
		scope = frappe._dict(company="QA Company", fiscal_year="2026")
		with (
			patch.object(ranking, "_can_read", return_value=True),
			patch.object(ranking, "_readable_child_fields", return_value=set(ranking.QUANTITY_FIELDS)),
			patch.object(ranking, "_sales_scope", return_value=scope),
			patch.object(ranking, "_formal_quantities", return_value=(
				{(code, "Nos"): Decimal(2) for code in reversed(codes)}, {}, {code: {"Nos"} for code in codes},
			)),
			patch.object(ranking, "_item_masters", return_value={}),
			patch.object(ranking, "get_archive_orders", return_value=([], False)),
		):
			result = ranking.get_sales_product_ranking()
		self.assertEqual([row["item_code"] for row in result["rows"]], codes[:10])

	def test_period_labels_follow_the_language_and_actual_fiscal_boundaries(self):
		start = date(2026, 4, 1)
		end = date(2027, 3, 31)
		for lang, month, quarter, half in (
			("zh", "4月", "4月–6月", "10月–3月"),
			("en", "Apr", "Apr–Jun", "Oct–Mar"),
		):
			with self.subTest(lang=lang), patch.object(frappe.local, "lang", lang):
				for period, idx, expected in (
					("Monthly", 0, month), ("Quarterly", 0, quarter), ("Half-Yearly", 1, half),
					("Yearly", 0, "FY 26/27"),
				):
					first, last = list(metrics.get_period_ranges(start, end, period))[idx]
					self.assertEqual(metrics._period_label(first, last, period, "FY 26/27"), expected)

	def test_month_end_fiscal_year_has_contiguous_periods_through_its_final_day(self):
		start_date = date(2028, 1, 31)
		end_date = date(2029, 1, 30)
		for period, expected_count in (("Monthly", 12), ("Quarterly", 4), ("Half-Yearly", 2), ("Yearly", 1)):
			with self.subTest(period=period):
				ranges = list(metrics.get_period_ranges(start_date, end_date, period))
				self.assertEqual(len(ranges), expected_count)
				self.assertEqual(ranges[0][0], start_date)
				self.assertEqual(ranges[-1][1], end_date)
				for previous, current in zip(ranges, ranges[1:]):
					self.assertEqual(current[0], previous[1] + timedelta(days=1))

	def test_purchase_trend_and_card_resolve_the_same_current_fiscal_year_on_the_server(self):
		start_date = date(2028, 1, 31)
		end_date = date(2029, 1, 30)
		values = metrics.get_order_card_values("Purchase Order", "Sum")
		card = Mock(doctype="Number Card", **values)
		card.as_dict.return_value = frappe._dict(values)
		chart = Mock(doctype="Dashboard Chart", source=metrics.CHART_SOURCE)
		chart.name = "Purchase Order Trends"
		rows = [
			frappe._dict(transaction_date=start_date, amount=25000.25),
			frappe._dict(transaction_date=end_date, amount=25000),
		]

		with (
			patch.object(metrics.frappe, "get_doc", side_effect=[card, chart]),
			patch.object(metrics, "today", return_value="2028-01-31"),
			patch.object(
				metrics, "get_fiscal_year", return_value=("28-29", start_date, end_date)
			) as get_fiscal_year,
			patch.object(metrics, "get_permitted_fields", return_value=[metrics.AMOUNT_FIELD]),
			patch.object(metrics, "get_result", return_value=50000.25) as get_result,
			patch.object(metrics.frappe, "get_list", return_value=rows) as get_list,
			patch.object(metrics.frappe, "get_cached_value", return_value="CNY"),
			patch.object(metrics, "_", side_effect=lambda label: label),
		):
			number = metrics.get_order_card("Annual Purchase", company="Test Company")
			trend = metrics.get_order_trend(
				"Purchase Order Trends",
				{"company": "Test Company", "period": "Monthly"},
			)

		self.assertEqual(
			get_fiscal_year.call_args_list,
			[call(date="2028-01-31", fiscal_year=None, company="Test Company", raise_on_missing=False)] * 2,
		)
		card.check_permission.assert_called_once_with("read")
		chart.check_permission.assert_called_once_with("read")
		self.assertEqual(get_list.call_args.args, ("Purchase Order",))
		expected_filters = [
			*json.loads(values["filters_json"]),
			["Purchase Order", "company", "=", "Test Company"],
			["Purchase Order", "transaction_date", "between", [start_date, end_date]],
		]
		self.assertEqual(get_list.call_args.kwargs["filters"], expected_filters)
		get_result.assert_called_once_with(card.as_dict.return_value, expected_filters)
		self.assertEqual(
			get_list.call_args.kwargs["fields"],
			["transaction_date", {"SUM": values["aggregate_function_based_on"], "as": "amount"}],
		)
		self.assertEqual(trend["datasets"][0]["values"], [25000.25, *([0] * 10), 25000])
		self.assertEqual(number, {"value": 50000.25, "filters": expected_filters})
		self.assertEqual(trend["currency"], "CNY")

	def test_amount_cards_and_charts_use_the_same_field_permission(self):
		chart = frappe._dict(doctype="Dashboard Chart", source=metrics.CHART_SOURCE, name="Purchase Order Trends")
		card = frappe._dict(doctype="Number Card", **metrics.get_order_card_values("Purchase Order", "Sum"))
		count = frappe._dict(doctype="Number Card", **metrics.get_order_card_values("Purchase Order", "Count"))
		with patch.object(metrics, "get_permitted_fields", return_value=["name"]) as permitted_fields:
			self.assertFalse(metrics.has_order_dashboard_permission(chart, "read", "warehouse@example.test"))
			self.assertFalse(metrics.has_order_dashboard_permission(card, "read", "warehouse@example.test"))
			self.assertTrue(metrics.has_order_dashboard_permission(count, "read", "warehouse@example.test"))
		self.assertEqual(
			permitted_fields.call_args_list, [call("Purchase Order", user="warehouse@example.test")] * 2
		)

	def test_saved_include_closed_option_preserves_submitted_order_filter(self):
		start_date = date(2026, 1, 1)
		end_date = date(2026, 12, 31)
		chart = Mock(doctype="Dashboard Chart", source=metrics.CHART_SOURCE)
		chart.name = "Sales Order Trends"
		with (
			patch.object(metrics.frappe, "get_doc", return_value=chart),
			patch.object(metrics.frappe, "has_permission", return_value=True),
			patch.object(metrics.frappe.db, "exists", return_value=True),
			patch.object(metrics, "get_permitted_fields", return_value=[metrics.AMOUNT_FIELD, metrics.SALES_AMOUNT_FIELD, "currency"]),
			patch.object(metrics, "get_fiscal_year", return_value=("2026", start_date, end_date)),
			patch.object(metrics.frappe, "get_list", return_value=[]) as get_list,
			patch.object(metrics.frappe, "get_cached_value", return_value="CNY"),
			patch.object(metrics, "get_archive_orders", return_value=([], False)),
		):
			trend = metrics.get_order_trend(
				"Sales Order Trends",
				{
					"company": "Test Company",
					"fiscal_year": "2026",
					"period": "Yearly",
					"include_closed_orders": "1",
				},
			)
		self.assertTrue(trend["include_closed_orders"])
		order_queries = [query for query in get_list.call_args_list if query.args == ("Sales Order",)]
		self.assertEqual(len(order_queries), 1)
		applied_filters = order_queries[0].kwargs["filters"]
		self.assertIn(["Sales Order", "docstatus", "=", 1], applied_filters)
		self.assertNotIn(["Sales Order", "status", "!=", "Closed"], applied_filters)

	def test_sales_trend_checks_chart_permission_before_looking_up_orders(self):
		with (
			patch.object(metrics.frappe, "get_doc") as get_doc,
			patch.object(metrics.frappe, "get_list") as get_list,
		):
			get_doc.return_value.check_permission.side_effect = frappe.PermissionError
			with self.assertRaises(frappe.PermissionError):
				metrics.get_order_trend("Sales Order Trends", {"company": "Other Company"})

		get_list.assert_not_called()

	def test_sales_archive_checks_document_and_company_scope_before_reading_workbook(self):
		company = "Company B"
		with (
			patch.object(frappe, "session", frappe._dict(user="scoped@example.test")),
			patch.object(sales_dashboard_history.access_policy, "condition", return_value=""),
			patch.object(sales_dashboard_history.order_record_permissions, "is_scoped_user", return_value=False),
			patch.object(sales_dashboard_history, "get_role_permissions", return_value={"read": 1}),
			patch.object(sales_dashboard_history, "get_user_permissions", return_value={
				"Company": [{"doc": "Company A", "applicable_for": "Sales Order"}],
			}),
			patch.object(sales_dashboard_history.archive, "get_list_history_source", return_value={
				"archived": True, "data_import": "Private workbook",
			}),
			patch.object(sales_dashboard_history.archive, "_task") as read_task,
		):
			self.assertEqual(sales_dashboard_history.get_archive_orders("Sales Order", company, "CNY"), ([], False))
			read_task.assert_not_called()

	def test_selling_metrics_include_the_sales_leads_company_archive(self):
		history = sales_dashboard_history
		archive = history.archive
		ranking = sales_product_ranking
		company = "Dashboard Company"
		other_company = "Other Company"
		item_code = "QA-PRODUCT"
		scope = frappe._dict(
			company=company, currency="CNY", fiscal_year="2026", include_closed_orders=False,
			start=date(2026, 1, 1), end=date(2026, 12, 31),
		)
		fields = {"name", "po_no", "customer", "customer_name", "transaction_date",
			metrics.AMOUNT_FIELD, metrics.SALES_AMOUNT_FIELD, "currency"}
		card = frappe._dict(
			name="Sales Orders Count", doctype="Number Card", **metrics.get_order_card_values("Sales Order", "Count")
		)
		task = frappe._dict(
			name="Historical Sales Orders", reference_doctype="Sales Order", import_type="Insert New Records",
			has_permission=lambda ptype: False,
			template_options=json.dumps({archive.KEY: {
				"snapshot": "qa-snapshot", "file_name": "History.xlsx", "source_hash": "qa-digest",
			}}),
		)
		book = Workbook()
		sheet = book.active
		sheet.append([
			"原订单编号", "公司", "公司 [company]", "客户名称", "客户订单号", "订单日期",
			"物料编码", "订单数量", "单位", "含税总计", "币种",
		])
		for number, archive_company, second_company, day, qty, unit, amount in (
			("H-1", company, None, "2026-05-05", 23, "Nos", 230),
			("SO-1", company, None, "2026-05-05", 500, "Nos", 5000),
			("H-OTHER", other_company, None, "2026-05-05", 600, "Nos", 6000),
			("H-CONFLICT", company, other_company, "2026-05-05", 700, "Nos", 7000),
			("H-OLD", company, None, "2025-05-05", 800, "Nos", 8000),
		):
			sheet.append([number, archive_company, second_company, "QA Buyer", f"PO-{number}",
				day, item_code, qty, unit, amount, "CNY"])
			if number == "H-1":
				sheet.append([None, None, None, None, None, None, item_code, 9, None])
		output = BytesIO()
		book.save(output)
		book.close()

		def list_orders(doctype, **kwargs):
			self.assertEqual(doctype, "Sales Order")
			if isinstance(kwargs["filters"], dict):
				return [frappe._dict(name="SO-1", po_no="PO-SO-1", customer="QA Buyer", docstatus=1)]
			return [frappe._dict(transaction_date=date(2026, 5, 5), count=7, amount_count=7,
				currency="CNY", amount=700)]

		read = Mock(return_value=("History.xlsx", output.getvalue()))
		direct_read = Mock()
		patches = (
			patch.object(frappe, "session", frappe._dict(user="sales-lead@example.test")),
			patch.dict(archive.staging.TASKS, {(frappe.local.site, task.name): "Sales Order"}, clear=True),
			patch.object(frappe, "get_doc", return_value=task),
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(history.access_policy, "condition", return_value="company scope"),
			patch.object(history.job_scope, "sales_lead_companies", return_value=frozenset({company})),
			patch.object(history, "get_role_permissions", return_value={"read": 1}),
			patch.object(history, "get_user_permissions", return_value={
				"Company": [{"doc": company, "applicable_for": "Sales Order"}],
			}),
			patch.object(history, "get_permitted_fields", return_value=fields),
			patch.object(metrics, "get_permitted_fields", return_value=fields),
			patch.object(history.amount_protection, "enabled", return_value=False),
			patch.object(archive, "_company_archive_workbook", read),
			patch.object(archive, "_workbook", direct_read),
			patch.object(history.staging, "completed_documents", return_value={}),
			patch.object(history, "_customers", return_value=defaultdict(set)),
			patch.object(frappe, "get_all", side_effect=lambda dt, **kwargs: [company, other_company] if dt == "Company" else ["CNY"]),
			patch.object(frappe, "get_list", side_effect=list_orders),
			patch.object(metrics, "_sales_scope", return_value=scope),
			patch.object(metrics, "_order_card", return_value=card),
			patch.object(ranking, "_sales_scope", return_value=scope),
			patch.object(ranking, "_readable_child_fields", return_value=set(ranking.QUANTITY_FIELDS)),
			patch.object(ranking, "_formal_quantities", return_value=(
				{(item_code, "Nos"): Decimal(3493)}, {}, {item_code: {"Nos"}},
			)),
			patch.object(ranking, "_item_masters", return_value={item_code: frappe._dict(stock_uom="Nos")}),
			patch.object(ranking, "_item_conversions", return_value={}),
			patch.object(ranking.sales_archive_items, "resolve_items", side_effect=lambda keys, *_: {
				key: (key.code, None) for key in keys
			}),
		)
		with ExitStack() as context:
			for fixture in patches:
				context.enter_context(fixture)
			self.assertIsNone(archive.get_list_history_source("Sales Order"))
			list_archive = history.resolve_order_archive("Sales Order", allow_sales_lead=True)
			self.assertEqual(list_archive.companies, {company})
			count = metrics.get_order_card(card.name)
			self.assertEqual(count["value"], 8)
			self.assertEqual(count["sales_summary"]["archive_count"], 1)
			result = ranking.get_sales_product_ranking()
			self.assertEqual(result["rows"][0]["quantity"], 3516)
			self.assertTrue(result["history_included"])
			self.assertTrue(result["history_incomplete"])
			self.assertEqual(result["history_included_count"], 1)
			reviews = ranking.get_sales_product_ranking_reviews()
			self.assertEqual(reviews["reasons"], {"missing_uom": 1, "overlap": 1})
			self.assertEqual([row["quantity"] for row in reviews["rows"]], ["9", "500"])

			details = metrics.get_sales_dashboard_details(card_name=card.name, source="archive")
			counted, = [row for row in details["rows"] if row.counted]
			self.assertEqual((counted.number, counted.customer), ("H-1", "QA Buyer"))
			self.assertEqual(counted.amount, 230)
			self.assertIsNone(counted.task)
			self.assertEqual({row.number for row in details["rows"]}, {"H-1", "SO-1"})

			with (
				patch.object(history, "get_permitted_fields", return_value=set()),
				patch.object(metrics, "get_permitted_fields", return_value=set()),
			):
				details = metrics.get_sales_dashboard_details(card_name=card.name, source="archive")
				counted, = [row for row in details["rows"] if row.counted]
				self.assertEqual((counted.number, counted.customer, counted.date, counted.amount), ("", "", None, None))

			reads = read.call_count
			self.assertEqual(history.get_archive_orders("Sales Order", other_company, "CNY", allow_sales_lead=True), ([], False))
			with patch.object(ranking, "_sales_scope", return_value=frappe._dict(scope, company=other_company)):
				self.assertEqual(ranking.get_sales_product_ranking_reviews()["total"], 0)
			with patch.object(history.job_scope, "sales_lead_companies", return_value=frozenset()):
				self.assertEqual(metrics.get_order_card(card.name)["value"], 7)
				self.assertEqual(ranking.get_sales_product_ranking()["rows"][0]["quantity"], 3493)
			self.assertEqual(read.call_count, reads)
			direct_read.assert_not_called()

			for error in (OSError, frappe.PermissionError):
				with self.subTest(error=error):
					read.side_effect = error
					count = metrics.get_order_card(card.name)
					self.assertEqual(count["value"], 7)
					self.assertTrue(count["sales_summary"]["history_unavailable"])
					result = ranking.get_sales_product_ranking()
					self.assertEqual(result["rows"][0]["quantity"], 3493)
					self.assertTrue(result["history_unavailable"])
					details = metrics.get_sales_dashboard_details(card_name=card.name, source="archive")
					self.assertEqual(details["rows"], [])
					self.assertTrue(details["history_unavailable"])

	def test_archive_companies_preserve_exact_names_and_require_unique_aliases(self):
		companies = ["East (Lab)", "East （Lab）", "West (Lab)"]
		for doctype, (_, number_field) in sales_dashboard_history.DOCUMENT_FIELDS.items():
			with self.subTest(doctype=doctype):
				def fields(companies=(), number=None):
					return defaultdict(list, company=list(companies), **{number_field: [number] if number else []})

				rows = [
					(2, fields([companies[0]], "A")),
					(3, fields()),
					(4, fields([companies[1]], "B")),
					(5, fields(["West （Lab）"], "C")),
					(6, fields(["East (LAB)"])),
					(7, fields([companies[0], companies[1]], "D")),
				]
				groups = sales_dashboard_history._group_rows(doctype, rows, companies, defaultdict(set))
				visible = {
					company: [index for group in groups
						if sales_dashboard_history.group_in_company_scope(group, company, {company})
						for member in group for index, _ in member.rows]
					for company in companies
				}
				self.assertEqual(visible, dict(zip(companies, ([2, 3], [4], [5]), strict=True)))
				blank, = sales_dashboard_history._group_rows(
					doctype, [(2, fields(number="A"))], [companies[0]], defaultdict(set),
				)
				self.assertTrue(sales_dashboard_history.group_in_company_scope(blank, companies[0], {companies[0]}))
