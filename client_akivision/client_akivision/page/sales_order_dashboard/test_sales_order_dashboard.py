from datetime import date
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

import frappe

from client_akivision.client_akivision.doctype.kpi_target import kpi_target
from client_akivision.client_akivision.page.sales_order_dashboard import sales_order_dashboard as dashboard
from client_akivision.utils import selling_dashboard_metrics


def make_scope(**overrides):
	start = date(2026, 1, 1)
	today = date(2026, 2, 15)
	scope = frappe._dict(
		company="Test Company", base_currency="CNY", currency="CNY", customer="",
		fiscal_year="2026", month="2026-02", mode="month", read_amounts=True, include_closed_orders=False,
		start=start, end=date(2026, 12, 31), today=today, months=dashboard._month_windows(start, today),
		fields={"customer", "customer_name", "delivery_status"},
	)
	scope.update(overrides)
	return scope


def order(day, amount, *, currency="CNY", archive=False, counted=True, issue=""):
	return frappe._dict(
		date=date.fromisoformat(day), amount=amount, currency=currency, count=1, customer_key="customer:A",
		customer="Customer A", source="archive" if archive else "formal", delivery="fully_delivered",
		counted=counted, issue=issue, row=3,
	)


class TestSalesOrderDashboard(TestCase):
	def test_month_window_clips_to_site_day_and_preserves_complete_leap_month(self):
		windows = dashboard._month_windows(date(2025, 1, 10), date(2025, 3, 12))
		self.assertEqual(windows["2025-01"].current[0], date(2025, 1, 10))
		self.assertEqual(windows["2025-02"].previous, (date(2024, 2, 1), date(2024, 2, 29)))
		self.assertEqual(windows["2025-03"].previous, (date(2024, 3, 1), date(2024, 3, 12)))
		leap = dashboard._month_windows(date(2024, 2, 1), date(2024, 2, 29))
		self.assertEqual(leap["2024-02"].previous[1], date(2023, 2, 28))

	def test_month_and_ytd_share_currency_and_confirmed_history_rules(self):
		current = [order("2026-01-08", 100), order("2026-02-09", 200), order("2026-02-10", 90, currency="USD")]
		previous = [order("2025-01-08", 50), order("2025-02-09", 100)]
		archived = [
			order("2026-02-11", 25, archive=True).update(delivery="partly_delivered"),
			order("2026-02-12", 900, archive=True, counted=False, issue="overlap"),
			order("2026-02-13", None, currency="", archive=True, issue="amount").update(delivery="history_review"),
			order("2026-02-20", 500, archive=True),
			order("2025-01-02", 0, archive=True),
		]
		with (
			patch.object(dashboard, "_scope", side_effect=[make_scope(), make_scope(mode="ytd")]),
			patch.object(dashboard, "_archive", return_value=(archived, False)),
			patch.object(dashboard, "_formal_summary", side_effect=[current, previous] * 2),
			patch.object(dashboard, "_annual_target", return_value=None),
			patch.object(dashboard, "_fiscal_year_options", return_value=["2026"]),
		):
			month = dashboard.get_data()
			ytd = dashboard.get_data()
		self.assertEqual(month["summary"]["actual"], {"count": 4, "amount": Decimal(225), "amount_pending": True})
		self.assertIsNone(month["summary"]["rate"])
		self.assertEqual(month["sources"], {"formal": 2, "archive": 2})
		self.assertEqual(month["deliveries"], {"fully_delivered": 2, "partly_delivered": 1, "history_review": 1})
		self.assertEqual(month["review_count"], 2)
		self.assertEqual(month["currencies"], ["CNY", "USD"])
		self.assertEqual(month["trend"][-1]["actual"], month["summary"]["actual"])
		self.assertEqual(month["customers"][0]["ytd"], ytd["summary"])
		self.assertEqual(ytd["summary"]["actual"], {"count": 5, "amount": Decimal(325), "amount_pending": True})
		self.assertEqual(ytd["summary"]["previous"]["amount"], Decimal(150))

	def test_zero_or_missing_prior_sale_has_no_rate(self):
		current = [order("2026-02-10", 200)]
		zero = dashboard._compare(current, [order("2025-02-10", 0)], "CNY")
		self.assertEqual(zero["delta"], Decimal(200))
		self.assertIsNone(zero["rate"])
		missing = dashboard._compare(current, [order("2025-02-10", 200, currency="USD")], "CNY")
		self.assertIsNone(missing["previous"]["amount"])
		self.assertIsNone(missing["delta"])

	def test_pending_amount_is_distinct_from_zero_or_no_orders(self):
		prior = [order("2025-02-10", 100)]
		pending = [order("2026-02-10", None, archive=True, issue="amount")]
		result = dashboard._compare(pending, prior, "CNY")
		self.assertEqual(result["actual"], {"count": 1, "amount": None, "amount_pending": True})
		self.assertIsNone(result["delta"])
		self.assertIsNone(result["rate"])
		for rows in ([], [order("2026-02-10", 0)], [order("2026-02-10", None, currency="USD", archive=True)]):
			with self.subTest(rows=rows):
				self.assertEqual(dashboard._compare(rows, prior, "CNY")["rate"], Decimal(-100))

		pending_prior = dashboard._compare([order("2026-02-10", 200)], [*prior, *pending], "CNY")
		self.assertEqual(pending_prior["previous"]["amount"], Decimal(100))
		self.assertTrue(pending_prior["previous"]["amount_pending"])
		self.assertIsNone(pending_prior["rate"])

	def test_formal_filters_use_submitted_orders_and_honor_closed_flag(self):
		dates = (date(2026, 2, 1), date(2026, 2, 15))
		default = dashboard._formal_filters(make_scope(), dates, "customer:A")
		include_closed = dashboard._formal_filters(make_scope(include_closed_orders=True), dates, "customer:A")
		self.assertIn(["Sales Order", "docstatus", "=", 1], default)
		self.assertIn(["Sales Order", "status", "!=", "Closed"], default)
		self.assertNotIn(["Sales Order", "status", "!=", "Closed"], include_closed)
		self.assertIn(["Sales Order", "customer", "=", "A"], include_closed)

	def test_details_keep_period_currency_and_offset_across_sources(self):
		eligible = order("2025-02-01", 50, archive=True)
		with (
			patch.object(dashboard, "_scope", return_value=make_scope()),
			patch.object(dashboard, "_detail_formal", return_value=([], 30)) as formal,
			patch.object(dashboard, "_archive", return_value=([
				eligible,
				order("2025-02-02", 75, currency="USD", archive=True),
				order("2025-02-03", 150, archive=True, counted=False, issue="overlap"),
			], False)),
		):
			result = dashboard.get_details(period="previous", customer_key="customer:A", measure="amount", start=30)
		self.assertEqual(formal.call_args.args[1:], ((date(2025, 2, 1), date(2025, 2, 15)), "customer:A", "", "CNY", 30))
		self.assertEqual(result["total"], 31)
		self.assertEqual(result["rows"], [eligible])

	def test_restricted_amounts_and_customer_scope_are_checked_before_details(self):
		with (
			patch.object(dashboard, "_scope", return_value=make_scope(read_amounts=False, customer="A")),
			patch.object(dashboard, "_detail_formal") as formal,
			patch.object(dashboard, "_archive") as archive,
		):
			with self.assertRaises(frappe.PermissionError):
				dashboard.get_details(measure="amount")
			with self.assertRaises(frappe.ValidationError):
				dashboard.get_details(customer_key="customer:B")
		formal.assert_not_called()
		archive.assert_not_called()

	def test_annual_target_uses_company_base_actual_and_requires_whole_company_access(self):
		scope = make_scope(currency="USD", customer="A")
		with (
			patch.object(dashboard.history, "_can_use_archive", return_value=False) as company_scope,
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(dashboard, "get_permitted_fields", return_value=["target_value"]),
			patch.object(frappe, "get_list") as get_list,
		):
			self.assertIsNone(dashboard._annual_target(scope, scope.today))
			get_list.assert_not_called()
			company_scope.return_value = True
			get_list.return_value = []
			self.assertEqual(dashboard._annual_target(scope, scope.today)["status"], "unconfigured")
			get_list.side_effect = [[frappe._dict(target_value=1000)], [frappe._dict(amount=400)]]
			configured = dashboard._annual_target(scope, scope.today)
		self.assertEqual(configured, {
			"status": "configured", "currency": "CNY", "target": Decimal(1000),
			"actual": Decimal(400), "rate": Decimal(40), "remaining": Decimal(600),
		})
		query = get_list.call_args.kwargs
		self.assertEqual(query["fields"], [{"SUM": "base_grand_total", "as": "amount"}])
		self.assertEqual(query["filters"], [
			["Sales Order", "docstatus", "=", 1], ["Sales Order", "company", "=", scope.company],
			["Sales Order", "transaction_date", "between", [scope.start, scope.today]],
		])

	def test_target_period_matches_calendar_and_non_calendar_fiscal_years(self):
		scope = make_scope(fiscal_year="FY 2026")
		with (
			patch.object(dashboard.history, "_can_use_archive", return_value=True),
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(dashboard, "get_permitted_fields", return_value=["target_value"]),
			patch.object(frappe, "get_list", return_value=[frappe._dict(target_value=1000)] * 2) as query,
		):
			self.assertEqual(dashboard._annual_target(scope, scope.today)["status"], "review")
			self.assertEqual(query.call_args.kwargs["filters"]["period_value"], ["in", ["2026", "FY 2026"]])
			query.return_value = []
			scope.update(fiscal_year="2026", start=date(2025, 7, 1), end=date(2026, 6, 30))
			self.assertEqual(dashboard._annual_target(scope, scope.today)["status"], "unconfigured")
			self.assertEqual(query.call_args.kwargs["filters"]["period_value"], ["in", ["FY:2026"]])
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(frappe.db, "exists", return_value=True),
			patch.object(kpi_target, "get_fiscal_year", return_value=(scope.fiscal_year, scope.start, scope.end)),
		):
			self.assertEqual(kpi_target.get_default_annual_sales_period(scope.company), "FY:2026")

	def test_sidebar_sync_retargets_the_plain_link_once(self):
		custom = frappe._dict(name="custom", type="Link", link_type="Dashboard", link_to="Selling",
			filters={"company": "Company A"})
		plain = frappe._dict(name="plain", type="Link", link_type="Dashboard", link_to="Selling")
		with (
			patch.object(frappe.db, "exists", return_value=True),
			patch.object(frappe, "get_all", return_value=[custom, plain]),
			patch.object(frappe.db, "set_value") as set_value,
			patch.object(frappe, "clear_document_cache"),
			patch.object(frappe.cache, "delete_key"),
		):
			selling_dashboard_metrics.sync_sales_order_dashboard_link()
			plain.update(link_type="Page", link_to="sales-order-dashboard")
			selling_dashboard_metrics.sync_sales_order_dashboard_link()
		set_value.assert_called_once_with(
			"Workspace Sidebar Item", "plain", {"link_type": "Page", "link_to": "sales-order-dashboard"},
			update_modified=False,
		)
