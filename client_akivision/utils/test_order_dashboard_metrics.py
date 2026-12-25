import json
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from unittest import TestCase
from unittest.mock import Mock, call, patch

import frappe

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
			with self.assertRaises(frappe.PermissionError):
				ranking.get_sales_product_ranking()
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
