import unittest
from unittest.mock import patch
import frappe
from client_akivision.utils.purchase_order_payment_flow import _recalculate, validate_invoice_reconciliation


class TestPurchaseOrderPaymentFlow(unittest.TestCase):
	def test_draft_does_not_advance_to_receiving(self):
		with patch("client_akivision.utils.purchase_order_payment_flow.frappe") as mock:
			mock.db.get_value.return_value = frappe._dict(docstatus=0)
			_recalculate("PO")
			mock.db.set_value.assert_not_called()

	def test_completion_requires_all_stages(self):
		cases = [
			(50, 0, [1], [], "待收货"),
			(100, 100, [1, 0], [0], "待对账"),
			(100, 50, [1], [0], "待开票"),
			(100, 100, [1], [10], "待付款"),
			(100, 100, [1], [0], "已完成"),
			(100, 100, [1], [10, -10], "待付款"),
			(100, 100, [], [0], "待对账"),
		]
		for received, billed, reconciled, balances, expected in cases:
			with self.subTest(expected=expected), patch("client_akivision.utils.purchase_order_payment_flow.frappe") as mock:
				mock.db.get_value.return_value = frappe._dict(docstatus=1, per_received=received, per_billed=billed)
				mock.db.sql.side_effect = [
					[frappe._dict(reconciled=r) for r in reconciled],
					[frappe._dict(grand_total=100, outstanding_amount=b) for b in balances]]
				_recalculate("PO")
				self.assertEqual(mock.db.set_value.call_args.args[2]["custom_procurement_flow_status"], expected)

	def test_same_payment_status_does_not_rewrite_the_purchase_order(self):
		module = "client_akivision.utils.purchase_order_payment_flow"
		with patch(module + ".frappe") as mock, patch(module + "._reconciliation_status", return_value="已对账"):
			mock.db.get_value.return_value = frappe._dict(
				docstatus=1, per_received=100, per_billed=100,
				custom_reconciliation_status="已对账", custom_invoice_status="已开票",
				custom_payment_status="已付款", custom_procurement_flow_status="已完成",
			)
			mock.db.sql.return_value = [frappe._dict(grand_total=100, outstanding_amount=0)]
			self.assertEqual(_recalculate("PO")["custom_procurement_flow_status"], "已完成")
			mock.db.set_value.assert_not_called()

	def test_without_finance_orders_remain_unreconciled_and_invoices_require_reconciliation(self):
		with patch("client_akivision.utils.purchase_order_payment_flow.frappe") as mock:
			mock.db.exists.return_value = None
			mock.get_installed_apps.return_value = ["erpnext", "client_akivision"]
			mock.db.get_value.return_value = frappe._dict(docstatus=1, per_received=100, per_billed=0)
			mock.db.sql.return_value = []
			_recalculate("PO")
			self.assertEqual(mock.db.set_value.call_args.args[2]["custom_procurement_flow_status"], "待对账")
			self.assertNotIn("Purchase Follow Up", mock.db.sql.call_args.args[0])
			mock.get_all.side_effect = [
				[frappe._dict(name="PR", docstatus=1, company="C", supplier="S", currency="CNY", is_return=0)],
				[frappe._dict(name="PRI", parent="PR", item_code="ITEM", purchase_order="PO", purchase_order_item="POI")]]
			mock.throw.side_effect = ValueError
			row = frappe._dict(idx=1, purchase_order="PO", po_detail="POI", purchase_receipt="PR",
				pr_detail="PRI", item_code="ITEM")
			with self.assertRaises(ValueError):
				validate_invoice_reconciliation(frappe._dict(items=[row], company="C", supplier="S", currency="CNY"))
			self.assertEqual(mock.db.sql.call_count, 1)

	def test_invoice_requires_confirmed_matching_receipt(self):
		row = frappe._dict(idx=1, purchase_order="PO", po_detail="POI", purchase_receipt="PR",
			pr_detail="PRI", item_code="ITEM")
		doc = frappe._dict(items=[row], company="C", supplier="S", currency="CNY")
		for confirmed in [[], [("PRI", "PR", "RECON")]]:
			with patch("client_akivision.utils.purchase_order_payment_flow.frappe") as mock:
				mock.throw.side_effect = ValueError
				mock.get_all.side_effect = [
					[frappe._dict(name="PR", docstatus=1, company="C", supplier="S", currency="CNY", is_return=0)],
					[frappe._dict(name="PRI", parent="PR", item_code="ITEM", purchase_order="PO", purchase_order_item="POI")]]
				mock.db.sql.return_value = confirmed
				if confirmed:
					validate_invoice_reconciliation(doc)
				else:
					with self.assertRaises(ValueError):
						validate_invoice_reconciliation(doc)

	def test_batch_requires_the_exact_receipt_detail_and_reconciliation_for_every_line(self):
		rows = [frappe._dict(idx=i, purchase_order="PO", po_detail=f"POI-{i}", purchase_receipt="PR",
			pr_detail=f"PRI-{i}", item_code="ITEM") for i in (1, 2)]
		doc = frappe._dict(items=rows, company="C", supplier="S", currency="CNY", custom_purchase_follow_up="REC")
		for second in [("PRI-2", "OTHER-PR", "REC"), ("PRI-2", "PR", "OTHER-REC"), ("PRI-2", "PR", "REC")]:
			with patch("client_akivision.utils.purchase_order_payment_flow.frappe") as mock:
				mock.throw.side_effect = ValueError
				mock.get_all.side_effect = [
					[frappe._dict(name="PR", docstatus=1, company="C", supplier="S", currency="CNY", is_return=0)],
					[frappe._dict(name=row.pr_detail, parent="PR", item_code="ITEM", purchase_order="PO",
						purchase_order_item=row.po_detail) for row in rows],
				]
				mock.db.sql.return_value = [("PRI-1", "PR", "REC"), second]
				if second == ("PRI-2", "PR", "REC"):
					validate_invoice_reconciliation(doc)
				else:
					with self.assertRaises(ValueError):
						validate_invoice_reconciliation(doc)
					self.assertIn("第 2 行", mock.throw.call_args.args[0])
				self.assertEqual(mock.db.sql.call_count, 1)

	def test_order_invoice_cannot_bypass_receipt(self):
		with patch("client_akivision.utils.purchase_order_payment_flow.frappe") as mock:
			mock.throw.side_effect = ValueError
			with self.assertRaises(ValueError):
				validate_invoice_reconciliation(frappe._dict(items=[frappe._dict(idx=1, purchase_order="PO")]))
