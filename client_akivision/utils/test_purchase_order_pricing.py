from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from client_akivision.utils.purchase_order_pricing import (
	_arrival_item_fields,
	_group_rows,
	_rate_from_rule,
	_summarize_arrivals,
	build_aggregate_pricing_result,
	get_actual_arrival_summary,
	validate_aggregate_item_pricing,
)


class TestPurchaseOrderPricing(TestCase):
	def test_same_item_different_warehouses_are_grouped(self):
		rows = [
			frappe._dict(item_code="SCREW", stock_uom="Nos", stock_qty=100, warehouse="A"),
			frappe._dict(item_code="SCREW", stock_uom="Nos", stock_qty=200, warehouse="B"),
		]
		groups = _group_rows(rows)
		self.assertEqual(len(groups), 1)
		self.assertEqual(sum(row.stock_qty for row in groups[("SCREW", "Nos")]), 300)

	def test_rule_rate_is_applied_to_each_row(self):
		row = frappe._dict(price_list_rate=0.1, rate=0.1, precision=lambda field: 6)
		self.assertEqual(_rate_from_rule(row, frappe._dict(price_list_rate=0.08)), (0.08, 0.0, 0.0, 0.08))

	def test_rule_rate_is_converted_back_to_purchase_uom(self):
		row = frappe._dict(price_list_rate=1, rate=1, conversion_factor=10, precision=lambda field: 6)
		self.assertEqual(_rate_from_rule(row, frappe._dict(price_list_rate=0.08)), (0.8, 0.0, 0.0, 0.8))

	def test_native_percentage_discount_is_applied_once(self):
		from erpnext.accounts.doctype.pricing_rule.pricing_rule import apply_price_discount_rule

		for percentage in (10, 100):
			with self.subTest(percentage=percentage):
				rule = frappe._dict(rate_or_discount="Discount Percentage", discount_percentage=percentage, currency="CNY")
				data = frappe._dict()
				apply_price_discount_rule(rule, data, frappe._dict(price_list_rate=100, currency="CNY"))
				row = frappe._dict(price_list_rate=100, rate=100, conversion_factor=1, precision=lambda field: 2)
				self.assertEqual(_rate_from_rule(row, data), (100, percentage, percentage, 100 - percentage))

	def test_native_amount_discount_is_converted_once(self):
		from erpnext.accounts.doctype.pricing_rule.pricing_rule import apply_price_discount_rule

		data = frappe._dict()
		rule = frappe._dict(rate_or_discount="Discount Amount", discount_amount=2, currency="CNY")
		apply_price_discount_rule(rule, data, frappe._dict(price_list_rate=10, currency="CNY"))
		row = frappe._dict(price_list_rate=100, rate=100, conversion_factor=10, precision=lambda field: 2)
		self.assertEqual(_rate_from_rule(row, data), (100, 0, 20, 80))

	def test_percentage_discount_uses_each_rows_purchase_uom(self):
		row = frappe._dict(price_list_rate=100, rate=100, conversion_factor=10, precision=lambda field: 2)
		self.assertEqual(_rate_from_rule(row, frappe._dict(discount_percentage=10, discount_amount=1)), (100, 10, 10, 90))

	@patch("erpnext.accounts.doctype.pricing_rule.pricing_rule.get_pricing_rule_for_item")
	def test_aggregate_pricing_uses_buying_transaction_type(self, get_pricing_rule):
		get_pricing_rule.return_value = frappe._dict()
		doc = frappe._dict(
			doctype="Purchase Order",
			name="new-purchase-order",
			supplier="Supplier",
			currency="CNY",
			buying_price_list="Standard Buying",
			items=[
				frappe._dict(
					name="POI-1", item_code="SCREW", stock_uom="Nos", stock_qty=100,
					price_list_rate=1, rate=1, conversion_factor=1,
				),
				frappe._dict(
					name="POI-2", item_code="SCREW", stock_uom="Nos", stock_qty=200,
					price_list_rate=1, rate=1, conversion_factor=1,
				),
			],
		)

		build_aggregate_pricing_result(doc)

		self.assertEqual(get_pricing_rule.call_args.args[0].transaction_type, "buying")

	@patch("erpnext.accounts.doctype.pricing_rule.pricing_rule.get_pricing_rule_for_item")
	def test_aggregate_lookup_uses_stock_unit_price(self, get_pricing_rule):
		get_pricing_rule.return_value = frappe._dict()
		doc = frappe.get_doc({
			"doctype": "Purchase Order",
			"items": [{"item_code": "SCREW", "stock_uom": "Nos", "stock_qty": 50,
				"price_list_rate": 100, "rate": 100, "conversion_factor": 10} for _ in range(2)],
		})
		build_aggregate_pricing_result(doc)
		args = get_pricing_rule.call_args.args[0]
		self.assertEqual((args.price_list_rate, args.qty, args.conversion_factor), (10, 100, 1))

	@patch("client_akivision.utils.purchase_order_pricing.build_aggregate_pricing_result")
	def test_no_rule_does_not_recalculate_existing_prices(self, build):
		build.return_value = {"row_updates": [], "warnings": []}
		doc = Mock(docstatus=0)
		doc.get.return_value = False
		validate_aggregate_item_pricing(doc)
		doc.calculate_taxes_and_totals.assert_not_called()
		doc.validate_non_invoice_documents_schedule.assert_not_called()

	def test_arrival_summary_uses_order_uom_and_readable_fields(self):
		order_items = [frappe._dict(
			name="POI-1", item_code="SCREW", item_name="Screw", qty=10, received_qty=6, uom="Box", rate=0.08,
		)]
		summary = _summarize_arrivals(order_items, {"item_code", "qty", "received_qty", "uom"})
		self.assertEqual(summary[0]["received_qty"], 6)
		self.assertEqual(summary[0]["remaining_qty"], 4)
		self.assertEqual(summary[0]["uom"], "Box")
		self.assertNotIn("rate", summary[0])
		self.assertNotIn("item_name", summary[0])
		self.assertEqual(_summarize_arrivals(order_items, {"qty"}), [
			{"purchase_order_item": "POI-1", "ordered_qty": 10},
		])

	def test_order_read_does_not_imply_receipt_read(self):
		order = Mock(
			doctype="Purchase Order", company="Test", items=[frappe._dict(name="POI-1", qty=10, received_qty=6)]
		)
		with (
			patch("frappe.get_doc", return_value=order),
			patch("frappe.has_permission", return_value=False) as permission,
			patch(
				"client_akivision.utils.purchase_order_pricing._arrival_item_fields",
				return_value={"qty", "received_qty"},
			),
			patch.object(frappe.qb, "get_query") as query,
		):
			summary = get_actual_arrival_summary("PO-1")
		order.check_permission.assert_called_once_with("read")
		permission.assert_called_once_with("Purchase Receipt", "read")
		query.assert_not_called()
		self.assertEqual(summary, {
			"arrivals": [],
			"summary": [{"purchase_order_item": "POI-1", "ordered_qty": 10, "received_qty": 6, "remaining_qty": 4}],
		})

	def test_partially_visible_receipts_do_not_change_order_progress(self):
		service = "client_akivision.utils.purchase_order_pricing"
		order = Mock(
			doctype="Purchase Order", company="Test", items=[frappe._dict(name="POI-1", qty=10, received_qty=6)]
		)
		arrivals = [frappe._dict(purchase_order_item="POI-1", qty=2, purchase_receipt="PR-1")]
		with (
			patch("frappe.get_doc", return_value=order),
			patch("frappe.has_permission", return_value=True),
			patch(service + "._arrival_item_fields", side_effect=[{"qty", "received_qty"}, {"qty"}]),
			patch(service + "._readable_receipt_arrivals", return_value=arrivals),
		):
			view = get_actual_arrival_summary("PO-1")
		self.assertEqual(view["arrivals"], arrivals)
		self.assertEqual(view["summary"][0]["received_qty"], 6)
		self.assertEqual(view["summary"][0]["remaining_qty"], 4)

	def test_arrival_fields_require_both_native_read_and_purchase_amount_access(self):
		service = "client_akivision.utils.purchase_order_pricing"
		with (
			patch(service + ".get_permitted_fields", return_value=["qty", "rate", "amount"]) as fields,
			patch(service + ".amount_protection.allowed", return_value=False) as allowed,
		):
			self.assertEqual(_arrival_item_fields("Purchase Receipt", "Test"), {"qty"})
			allowed.assert_called_once_with("Test", "purchase")
			allowed.return_value = True
			fields.return_value = ["qty", "rate"]
			self.assertEqual(_arrival_item_fields("Purchase Receipt", "Test"), {"qty", "rate"})
			fields.assert_called_with("Purchase Receipt Item", parenttype="Purchase Receipt", permission_type="read")
