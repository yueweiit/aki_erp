"""Read-only dashboard regression tests on the AKI development bench."""

from datetime import date
from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe import permissions

from client_akivision.client_akivision.api import operations_kpi as kpi
from client_akivision.client_akivision.api import operations_kpi_protected as protected
from client_akivision.utils import access_policy, amount_guard, amount_protection


class TestDashboardScope(TestCase):
	def setUp(self):
		if frappe.local.site != "aki.localhost":
			self.skipTest("Requires the local AKI development fixtures")
		self.addCleanup(frappe.set_user, frappe.session.user)
		self.addCleanup(frappe.flags.pop, "aki_kpi_company", None)
		self.addCleanup(frappe.local.request_cache.clear)
		frappe.set_user("Administrator")
		frappe.local.request_cache.clear()
		self.company = frappe.db.get_value("Sales Order", {"docstatus": 1}, "company")
		self.params = dict(company=self.company, from_date="2000-01-01", to_date="2099-12-31")

	def read_as_manager(self, user_permissions, *rights, protection=True):
		# Model the two AKI roles and native User Permissions without altering a user.
		user = frappe.db.get_value(
			"User",
			{
				"name": ["not in", ["Administrator", "Guest"]],
				"user_type": "System User",
				"enabled": 1,
			},
		)
		self.assertTrue(user)
		frappe.set_user(user)
		frappe.local.request_cache.clear()
		roles = [
			"All",
			"Desk User",
			access_policy.ADMIN,
			access_policy.COST,
			"Sales Manager",
			"Stock User",
			"Stock Manager",
			"Purchase Manager",
			"Manufacturing Manager",
			"Accounts Manager",
		]
		with (
			patch.object(frappe, "get_roles", return_value=roles),
			patch.object(permissions, "get_user_permissions", return_value=user_permissions),
			patch.object(access_policy, "enabled", return_value=True),
			patch.object(amount_protection, "enabled", return_value=protection),
			patch.object(amount_protection, "grants", return_value={self.company: set(rights)}),
		):
			if not protection:
				return kpi.get_kpi_dashboard_data(self.params)
			response = protected.get_dashboard_data(self.params)
			return amount_guard.filter_payload({"message": response}, amount_guard.PROTECTED_KPI)["message"]

	def test_customer_and_document_restrictions_apply_before_order_aggregation(self):
		orders = frappe.get_list(
			"Sales Order",
			filters={"docstatus": 1, "company": self.company},
			fields=["name", "base_grand_total"],
			limit_page_length=2,
		)
		self.assertGreater(len(orders), 1)
		restrictions = {"Customer": [frappe._dict(doc="_Unavailable_", applicable_for="Sales Order")]}
		denied = self.read_as_manager(restrictions, "sales")
		self.assertEqual(
			denied["filters"]["currency"],
			frappe.get_cached_value("Company", self.company, "default_currency"),
		)
		self.assertEqual(denied["sales"]["total_orders"]["value"], 0)
		self.assertEqual(denied["sales"]["total_sales_amount"]["value"], 0)
		self.assertEqual(denied["sales"]["order_comparison"]["current_count"], 0)
		self.assertEqual(denied["delivery"]["delivered_orders"]["value"], 0)
		standard = self.read_as_manager(restrictions, protection=False)
		self.assertEqual(standard["sales"]["total_orders"]["value"], 0)
		self.assertEqual(standard["sales"]["total_sales_amount"]["value"], 0)
		one = self.read_as_manager({"Sales Order": [frappe._dict(doc=orders[0].name)]}, "sales")
		self.assertEqual(one["sales"]["total_orders"]["value"], 1)
		self.assertEqual(one["sales"]["total_sales_amount"]["value"], orders[0].base_grand_total)

	def test_warehouse_bin_work_order_and_po_restrictions(self):
		baseline = self.read_as_manager({}, "purchase", "cost")
		self.assertGreater(baseline["operations"]["realtime_inventory_amount"]["value"], 0)
		for dt in ("Warehouse", "Bin"):
			with self.subTest(doctype=dt):
				data = self.read_as_manager(
					{dt: [frappe._dict(doc="_Unavailable_", applicable_for=dt)]}, "cost"
				)
				self.assertEqual(data["operations"]["realtime_inventory_amount"]["value"], 0)
				self.assertNotIn("purchase_in_transit_amount", data["operations"])
		data = self.read_as_manager(
			{dt: [frappe._dict(doc="_Unavailable_")] for dt in ("Work Order", "Purchase Order")},
			"purchase",
		)
		self.assertEqual(data["operations"]["purchase_on_time_rate"]["value"], 0)
		self.assertEqual(data["operations"]["purchase_in_transit_amount"]["value"], 0)
		self.assertEqual(data["delayed_suppliers"], [])
		self.assertEqual(data["production_trend"], [])
		self.assertNotIn("realtime_inventory_amount", data["operations"])

	def test_full_dashboard_fetches_targets_once_and_reuses_source_totals(self):
		with (
			patch.object(amount_protection, "enabled", return_value=True),
			patch.object(
				amount_protection, "grants", return_value={self.company: set(amount_protection.CATEGORIES)}
			),
			patch.object(frappe, "get_list", wraps=frappe.get_list) as get_list,
			patch.object(kpi, "get_sales_kpis", wraps=kpi.get_sales_kpis) as sales,
			patch.object(kpi, "get_delivery_kpis", wraps=kpi.get_delivery_kpis) as delivery,
		):
			result = protected.get_dashboard_data(self.params)
		self.assertEqual(sum(c.args[0] == "KPI Target" for c in get_list.call_args_list if c.args), 1)
		self.assertEqual(sales.call_count, 1)
		self.assertEqual(delivery.call_count, 1)
		self.assertEqual(
			result["filters"]["currency"],
			frappe.get_cached_value("Company", self.company, "default_currency"),
		)

	def test_targets_prefer_month_then_quarter_then_year_and_isolate_companies(self):
		def lookup(doctype, *, filters, **kwargs):
			self.assertEqual(doctype, "KPI Target")
			if filters["company"] != "A":
				return []
			return [
				frappe._dict(kpi_code=code, period_type=period, period_value=value, target_value=amount)
				for code, period, value, amount in [
					("sales", "Yearly", "2026", 100),
					("sales", "Quarterly", "2026-Q4", 70),
					("sales", "Monthly", "2026-12", 0),
					("inventory", "Yearly", "2026", 100),
					("inventory", "Quarterly", "2026-Q4", 60),
					("ar", "Yearly", "2026", 80),
				]
			]

		filters = frappe._dict(company="A", to_date=date(2026, 12, 1))
		with patch.object(frappe, "get_list", side_effect=lookup) as query:
			self.assertEqual(kpi.get_target("sales", filters).target_value, 0)
			self.assertEqual(kpi.get_target("inventory", filters).target_value, 60)
			self.assertEqual(kpi.get_target("ar", filters).target_value, 80)
			self.assertIsNone(kpi.get_target("unknown", filters))
			self.assertEqual(query.call_count, 1)
			filters.company = "B"
			self.assertIsNone(kpi.get_target("sales", filters))
			self.assertEqual(query.call_count, 2)

	def test_base_currency_and_source_permissions_for_open_purchase_and_collections(self):
		# Shadow only the source tables in these SELECTs. Exercise the actual aggregation
		# and native user-permission SQL without creating accounting or stock records.
		self.params.update(from_date="2026-12-01", to_date="2026-12-31")
		purchase = """
			WITH `tabPurchase Order` AS (
				SELECT 'local' name, %(company)s company, 1 docstatus, '2026-12-01' transaction_date, 'Open' status
				UNION ALL SELECT 'foreign', %(company)s, 1, '2026-12-01', 'Open'
			), `tabPurchase Order Item` AS (
				SELECT 'local' parent, 1 qty, 0 received_qty, 1000 rate, 1000 base_rate
				UNION ALL SELECT 'foreign', 3, 2, 100, 700
			)
		"""
		collection = """
			WITH `tabPayment Entry` AS (
				SELECT 'pay' name, NULL amended_from, %(company)s company, 1 docstatus, 'Receive' payment_type,
					'2026-12-11' posting_date, 7 source_exchange_rate
			), `tabPayment Entry Reference` AS (
				SELECT 'pay' parent, 'Sales Invoice' reference_doctype, 'invoice' reference_name, 100 allocated_amount
			), `tabSales Invoice` AS (
				SELECT 'invoice' name, NULL return_against, %(company)s company, 1 docstatus
			)
		"""
		sql = frappe.db.sql

		def with_examples(query, *args, **kwargs):
			if isinstance(query, str):
				if "FROM `tabPurchase Order` po INNER JOIN `tabPurchase Order Item` poi" in query:
					query = purchase + query
				elif "FROM `tabPayment Entry` pe" in query and "JOIN `tabSales Invoice` si" in query:
					query = collection + query
			return sql(query, *args, **kwargs)

		with patch.object(frappe.db, "sql", side_effect=with_examples):
			data = self.read_as_manager({}, "finance", "purchase")
			self.assertEqual(data["operations"]["purchase_in_transit_amount"]["value"], 1700)
			self.assertEqual(data["receivable"]["received_amount"]["value"], 700)
			for dt in ("Payment Entry", "Sales Invoice"):
				with self.subTest(doctype=dt):
					limited = self.read_as_manager(
						{
							dt: [frappe._dict(doc="_Unavailable_", applicable_for=dt)],
							"Purchase Order": [frappe._dict(doc="local", applicable_for="Purchase Order")],
						},
						"finance",
						"purchase",
					)
					self.assertEqual(limited["operations"]["purchase_in_transit_amount"]["value"], 1000)
					self.assertEqual(limited["receivable"]["received_amount"]["value"], 0)
