import unittest
from unittest.mock import patch

import frappe

from china_finance.services.sales_settlement import (
	CONFIRM_EXTERNAL,
	CONFIRM_INTERNAL,
	MODE_DIRECT,
	MODE_SETTLEMENT,
	SOURCE_AUTOMATIC,
	SOURCE_MANUAL,
	apply_sales_order_settlement_mode,
)
from china_finance.services.delivery_settlement_amounts import delivery_settlement_amounts, prorated_amount


class TestSalesSettlement(unittest.TestCase):
	@patch("china_finance.services.sales_settlement.resolve_sales_settlement_mode")
	def test_blank_order_uses_customer_rule_and_explicit_mode_is_kept(self, resolve):
		resolve.return_value = {"mode": MODE_SETTLEMENT, "rule": "CUSTOMER-RULE", "confirmation_method": CONFIRM_INTERNAL}
		automatic_order = frappe.get_doc({"doctype": "Sales Order", "company": "A", "customer": "C", "transaction_date": "2026-12-04"})
		manual_order = frappe.get_doc({**automatic_order.as_dict(), "custom_china_settlement_mode": MODE_DIRECT})

		apply_sales_order_settlement_mode(automatic_order)
		apply_sales_order_settlement_mode(manual_order)

		resolve.assert_called_once_with("A", "C", "2026-12-04")
		self.assertEqual(automatic_order.custom_china_settlement_mode, MODE_SETTLEMENT)
		self.assertEqual(automatic_order.custom_china_settlement_rule, "CUSTOMER-RULE")
		self.assertEqual(automatic_order.custom_china_settlement_confirmation_method, CONFIRM_INTERNAL)
		self.assertEqual(manual_order.custom_china_settlement_mode, MODE_DIRECT)
		self.assertEqual(manual_order.custom_china_settlement_mode_source, SOURCE_MANUAL)

	@patch("china_finance.services.sales_settlement.resolve_sales_settlement_mode")
	def test_saved_automatic_mode_follows_changed_date(self, resolve):
		resolve.return_value = {"mode": MODE_DIRECT, "rule": None, "confirmation_method": CONFIRM_EXTERNAL}
		previous = frappe.get_doc({
			"doctype": "Sales Order", "company": "A", "customer": "C", "transaction_date": "2026-12-04",
			"custom_china_settlement_mode": MODE_SETTLEMENT, "custom_china_settlement_mode_source": SOURCE_AUTOMATIC,
			"custom_china_settlement_rule": "RULE",
		})
		order = frappe.get_doc({**previous.as_dict(), "transaction_date": "2026-12-03"})
		order._doc_before_save = previous
		apply_sales_order_settlement_mode(order)
		resolve.assert_called_once_with("A", "C", "2026-12-03")
		self.assertEqual(order.custom_china_settlement_mode, MODE_DIRECT)
		self.assertFalse(order.custom_china_settlement_rule)

	@patch("china_finance.services.sales_settlement.resolve_sales_settlement_mode")
	def test_clearing_finance_override_resumes_rule_selection(self, resolve):
		resolve.return_value = {"mode": MODE_SETTLEMENT, "rule": "RULE", "confirmation_method": CONFIRM_INTERNAL}
		previous = frappe.get_doc({
			"doctype": "Sales Order", "company": "A", "customer": "C", "transaction_date": "2026-12-04",
			"custom_china_settlement_mode": MODE_DIRECT, "custom_china_settlement_mode_source": SOURCE_MANUAL,
			"custom_china_settlement_override": 1, "custom_china_settlement_override_reason": "Finance review",
			"custom_china_settlement_override_by": "Administrator", "custom_china_settlement_override_on": "2026-12-04 12:00:00",
		})
		order = frappe.get_doc({**previous.as_dict(), "custom_china_settlement_mode": ""})
		order._doc_before_save = previous
		apply_sales_order_settlement_mode(order)
		self.assertEqual(order.custom_china_settlement_mode, MODE_SETTLEMENT)
		self.assertEqual(order.custom_china_settlement_rule, "RULE")
		self.assertEqual(order.custom_china_settlement_mode_source, SOURCE_AUTOMATIC)
		self.assertFalse(order.custom_china_settlement_override)
		self.assertFalse(order.custom_china_settlement_override_reason)
		self.assertFalse(order.custom_china_settlement_override_by)
		self.assertFalse(order.custom_china_settlement_override_on)

	def test_delivery_uses_post_discount_net_amount_and_native_item_tax(self):
		delivery = frappe.get_doc({
			"doctype": "Delivery Note", "currency": "CNY", "grand_total": 148,
			"items": [
				{"name": "ITEM-1", "qty": 1, "amount": 100, "net_amount": 90},
				{"name": "ITEM-2", "qty": 1, "amount": 60, "net_amount": 49},
			],
			"taxes": [{"name": "TAX-1", "charge_type": "On Net Total", "tax_amount_after_discount_amount": 9}],
			"item_wise_tax_details": [{"item_row": "ITEM-1", "tax_row": "TAX-1", "amount": 9}],
		})
		values = delivery_settlement_amounts(delivery)
		self.assertEqual([values[key].amount for key in ("ITEM-1", "ITEM-2")], [99, 49])
		self.assertEqual(sum(value.amount for value in values.values()), delivery.grand_total)

	def test_later_partial_settlement_receives_the_rounding_remainder(self):
		self.assertEqual(prorated_amount(100, 3, 0, 1, 2), 33.33)
		self.assertEqual(prorated_amount(100, 3, 1, 2, 2), 66.67)

	def test_settlement_duplicates_are_checked_by_delivery_line_only_during_approval(self):
		invoice = frappe.get_doc({
			"doctype": "Sales Invoice",
			"custom_china_sales_settlement": "SETTLEMENT",
			"items": [
				{"item_code": "TEST-ITEM", "sales_order": "SO", "delivery_note": "DN-1", "dn_detail": "LINE-1"},
				{"item_code": "TEST-ITEM", "sales_order": "SO", "delivery_note": "DN-2", "dn_detail": "LINE-2"},
			],
		})
		with patch.dict(frappe.flags, {"china_sales_settlement_approval": "SETTLEMENT"}):
			invoice.validate_for_duplicate_items()
			invoice.items[1].dn_detail = "LINE-1"
			with self.assertRaises(frappe.ValidationError):
				invoice.validate_for_duplicate_items()
			invoice.items[1].dn_detail = "LINE-2"

		with (
			patch.dict(frappe.flags, {"china_sales_settlement_approval": None}),
			patch("erpnext.controllers.selling_controller.frappe.get_single_value", return_value=0),
		):
			with self.assertRaises(frappe.ValidationError):
				invoice.validate_for_duplicate_items()
