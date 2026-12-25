"""Run against a prepared QA site. Business documents roll back with the rollout fixture."""

import unittest
from unittest.mock import patch

import frappe

from client_akivision.client_akivision.api import data_import, unified_sales_orders
from client_akivision.utils import automatic_delivery, customer_documents, inspection_defects, quality_release
from client_akivision.utils import purchase_receiving_automation as receiving
from client_akivision.utils import test_rollout_workflow as rollout


class TestLaunchRequirements(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		rollout.TestNativeRollout.setUpClass()
		cls.fixture = rollout.TestNativeRollout()

	@classmethod
	def tearDownClass(cls):
		rollout.TestNativeRollout.tearDownClass()

	def setUp(self):
		self.fixture.setUp()

	def tearDown(self):
		self.fixture.tearDown()

	def test_product_model_search_and_order_scope(self):
		item = self.fixture.item
		frappe.db.set_value(
			"Item",
			item.name,
			{
				"item_group": "成品",
				"custom_internal_model": "QUERY-" + self.fixture.company.abbr,
			},
		)
		frappe.clear_document_cache("Item", item.name)
		order = self.fixture.order(4, po_no="PO-QUERY")
		lookup = unified_sales_orders.product_progress("QUERY-" + self.fixture.company.abbr)
		self.assertIn(item.name, {product["name"] for product in lookup["products"]})
		(row,) = [row for row in lookup["orders"] if row.name == order.name]
		self.assertEqual(row.product, item.name)
		self.assertEqual(row.po_no, "PO-QUERY")
		self.assertTrue(row.delivery_date)
		self.assertNotIn("grand_total", row)
		self.assertFalse(unified_sales_orders.product_progress("%_SIMULATED")["products"])
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			unified_sales_orders.product_progress(item.name)

	def test_customer_print_and_preserved_order_number(self):
		from frappe.www.printview import get_html_and_style

		customer = self.fixture.customer
		customer.set(customer_documents.DELIVERY_FIELD, customer_documents.CONTRACT)
		with self.assertRaises(frappe.ValidationError):
			customer_documents.validate_format(customer)
		frappe.clear_messages()
		customer.reload()
		format_name = "AKI Customer Delivery Note"
		customer.set(customer_documents.DELIVERY_FIELD, format_name)
		customer.save()
		order = self.fixture.order(3, po_no="QA-PO-PRINT")
		html = get_html_and_style("Sales Order", order.name, customer_documents.CONTRACT)["html"]
		self.assertIn("QA-PO-PRINT", html)
		self.assertIn(order.name, html)
		self.assertIn("300", html)
		self.assertNotIn("custom_gross_profit", html)
		receipt = self.fixture.receive(3, posting_time="00:00:01")
		qi = self.fixture.inspect(receipt, 3, 3)
		self.fixture.release(qi, 3, posting_time="00:00:02")
		note = frappe.get_doc("Delivery Note", automatic_delivery.process(order.name)["delivery_note"])
		customer_documents.onload(note)
		self.assertEqual(note.get_onload("aki_delivery_print_format"), format_name)
		self.assertEqual(note.get_onload("aki_customer_orders")[order.name], order.po_no)
		frappe.db.set_value("Delivery Note Item", note.items[0].name, "customer_item_code", "CUST-ITEM")
		html = get_html_and_style("Delivery Note", note.name, format_name)["html"]
		self.assertIn("QA-PO-PRINT", html)
		self.assertIn("CUST-ITEM", html)

	def test_customer_numbers_follow_each_visible_order_on_one_delivery(self):
		first = self.fixture.order(1, po_no="QA-PO-A")
		second = self.fixture.order(2, po_no="QA-PO-B")
		doc = frappe.new_doc("Delivery Note")
		doc.po_no = "DO-NOT-COPY"
		for order in (second, first):
			doc.append("items", {"against_sales_order": order.name})
		customer_documents.before_print(doc)
		self.assertEqual([r.aki_customer_po for r in doc.items], ["QA-PO-B", "QA-PO-A"])
		frappe.set_user("Guest")
		customer_documents.before_print(doc)
		self.assertEqual([r.aki_customer_po for r in doc.items], [None, None])

	def test_defect_evidence_must_belong_to_the_saved_inspection(self):
		receipt = self.fixture.receive(2)
		qi = frappe.get_doc(
			quality_release.make_inspection(receipt.doctype, receipt.name, receipt.items[0].name)
		)
		qi.update({"custom_inspection_qty": 2, "custom_accepted_qty": 1, "custom_rejected_qty": 1})
		row = qi.append(inspection_defects.TABLE, {"item_code": qi.item_code, "reason": "Scratch", "qty": 1})
		qi.insert()
		# Only create file metadata in this transaction. No real files leave the database fixture.
		url = "/private/files/" + frappe.generate_hash(length=12) + ".jpg"
		file = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "QA.jpg",
				"file_url": url,
				"is_private": 1,
				"attached_to_doctype": qi.doctype,
				"attached_to_name": qi.name,
			}
		)
		file.db_insert()
		row.attachment = url
		qi.save()
		frappe.db.set_value("File", file.name, "attached_to_name", "OTHER-INSPECTION")
		with self.assertRaises(frappe.ValidationError):
			qi.save()

	def test_inspection_breakdown_and_inspector(self):
		receipt = self.fixture.receive(100)
		qi = frappe.get_doc(
			quality_release.make_inspection(receipt.doctype, receipt.name, receipt.items[0].name)
		)
		qi.update(
			{
				"custom_inspection_qty": 100,
				"custom_accepted_qty": 90,
				"custom_rejected_qty": 10,
				"inspected_by": None,
			}
		)
		for reason, qty in (("Scratch", 4), ("Size", 3), ("Finish", 3)):
			qi.append(inspection_defects.TABLE, {"item_code": qi.item_code, "reason": reason, "qty": qty})
		qi.insert()
		self.assertEqual(qi.inspected_by, frappe.session.user)
		self.assertIn("Scratch", qi.custom_rejection_reason)
		qi.custom_aki_defects[0].qty = 5
		with self.assertRaises(frappe.ValidationError):
			qi.save()
		frappe.clear_messages()
		qi.reload()
		qi.custom_aki_defects[0].reason = "Lens scratch"
		qi.save()
		qi.submit()
		self.assertIn("Lens scratch", qi.custom_rejection_reason)
		self.assertEqual(qi.custom_rejected_qty, 10)

	def test_replayed_putaway_does_not_post_the_same_units_twice(self):
		from erpnext.stock.utils import get_stock_balance

		receipt = self.fixture.receive(5, posting_time="00:00:01")
		inspection = self.fixture.inspect(receipt, 5, 5)
		location = self.fixture.warehouses["Available"]
		doc = frappe.get_doc(quality_release.make_release(inspection.name, 5, accepted_warehouse=location))
		doc.update(dict(set_posting_time=1, posting_time="00:00:02"))
		doc.insert()
		second = frappe.get_doc("Stock Entry", doc.name)
		doc.submit()
		with self.assertRaises(frappe.TimestampMismatchError):
			second.submit()
		frappe.clear_messages()
		self.assertEqual(get_stock_balance(self.fixture.item.name, location), 5)
		self.assertEqual(
			frappe.db.count(
				"Stock Ledger Entry",
				{
					"voucher_no": doc.name,
					"warehouse": location,
					"is_cancelled": 0,
				},
			),
			1,
		)

	def test_automatic_inspection_release_joins_the_shared_short_queue(self):
		inspection = frappe._dict(
			doctype=receiving.INSPECTION,
			name="QA-QI",
			company=self.fixture.company.name,
			reference_type=receiving.RECEIPT,
			reference_name="QA-PR",
		)
		with patch.object(receiving, "_applies", return_value=True), patch("frappe.enqueue") as enqueue:
			receiving.enqueue_next(inspection)
			receiving._enqueue(receiving.INSPECTION, inspection.name)
		self.assertEqual(
			[call.kwargs["queue"] for call in enqueue.call_args_list], ["short", "default", "short"]
		)
		self.assertTrue(all(not call.kwargs.get("at_front", False) for call in enqueue.call_args_list))
		self.assertTrue(all(call.kwargs["enqueue_after_commit"] for call in enqueue.call_args_list))

	def test_multiple_items_must_balance_individually(self):
		doc = frappe.new_doc("Quality Inspection")
		doc.custom_purchase_order = "PO"
		for code, qty in (("A", 0.3), ("B", 3)):
			doc.append("custom_purchase_quality_items", {"item_code": code, "rejected_qty": qty})
		for code, qty in (("A", 0.1), ("A", 0.2), ("B", 3)):
			doc.append(inspection_defects.TABLE, {"item_code": code, "reason": "Size", "qty": qty})
		inspection_defects.prepare(doc)
		doc.custom_aki_defects[1].item_code = "B"
		with self.assertRaises(frappe.ValidationError):
			inspection_defects.prepare(doc)
		frappe.clear_messages()
		doc.custom_aki_defects[1].item_code = "A"
		doc.custom_aki_defects[1].attachment = "https://external.invalid/file"
		with self.assertRaises(frappe.ValidationError):
			inspection_defects.prepare(doc)

	def test_customer_order_headers_only_on_new_orders(self):
		headers = [
			"PO No.",
			"Buyer Name",
			"Internal\nModel",
			"订单数量",
			"Tax-Inclusive Unit Price",
			"Requested Delivery Date",
			"订单金额",
			"客户料号",
		]
		mapped = data_import.map_import_headers("Sales Order", headers, sales_insert=True)
		self.assertEqual(
			[mapped.get(str(i)) for i in range(7)],
			[
				"po_no",
				"customer",
				"Don't Import",
				"items.qty",
				"items.rate",
				"delivery_date",
				"items.custom_excel_order_amount",
			],
		)
		self.assertNotEqual(mapped.get("7"), "items.item_code")
		full_width = data_import.map_import_headers(
			"Sales Order",
			["ＰＯ Ｎｏ．", "含税单价（元）"],  # noqa: RUF001
			sales_insert=True,
		)
		self.assertEqual(full_width, {"0": "po_no", "1": "items.rate"})
		ambiguous = data_import.map_import_headers(
			"Sales Order",
			["PO No", "po_no", "PO Date", "下单日期", "Order Qty", "订货数量"],
			sales_insert=True,
		)
		self.assertEqual(
			[ambiguous[str(i)] for i in range(6)],
			["Don't Import", "po_no", "po_date", "transaction_date", "Don't Import", "Don't Import"],
		)
		old = data_import.map_import_headers("Sales Order", ["客户采购订单号", "订单数量"])
		self.assertNotEqual(old.get("0"), "po_no")
		self.assertTrue(data_import._is_model_header("内部机型（明细）", True))  # noqa: RUF001
