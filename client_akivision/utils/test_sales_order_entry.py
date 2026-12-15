"""Run on an initialized QA site; all business writes are rolled back."""
import unittest
from unittest.mock import patch

import frappe
from frappe.desk.form.save import savedocs
from frappe.desk.search import search_widget

from client_akivision.client_akivision.page.sales_order_entry.sales_order_entry import get_context
from client_akivision.utils import item_excel_import
from client_akivision.utils.sales_order_entry import PAGE, configure_boot_entry


class TestSalesOrderEntry(unittest.TestCase):
	def setUp(self):
		self.user = frappe.session.user
		self.response = frappe.local.response
		frappe.set_user("Administrator")
		frappe.db.savepoint("sales_order_entry_test")

	def tearDown(self):
		frappe.db.rollback(save_point="sales_order_entry_test")
		frappe.local.response = self.response
		frappe.set_user(self.user)

	def test_entry_requires_native_create_permission(self):
		with patch("frappe.has_permission", return_value=False):
			with self.assertRaises(frappe.PermissionError):
				get_context()
		frappe.set_user("Guest")
		with patch("frappe.has_permission", return_value=True):
			with self.assertRaises(frappe.PermissionError):
				get_context()

	def test_context_exposes_no_write_or_permission_override(self):
		with patch("frappe.has_permission", return_value=True) as checker:
			self.assertEqual(get_context(), {"doctype": "Sales Order"})
			checker.assert_called_once_with("Sales Order", "create")

	def test_item_search_returns_the_internal_model_and_respects_selling_eligibility(self):
		suffix = frappe.generate_hash(length=10)
		code = f"SO-LOOKUP-QA-{suffix}"
		model = f"MODEL-QA-{suffix}"
		item_excel_import.save_row({"分类": "成品", "物料编码": code, "物料名称": code}, "Insert New Records")
		frappe.db.set_value("Item", code, "custom_internal_model", model)
		query = "client_akivision.utils.sales_order_entry.search_sales_order_items"
		for value in (model, code):
			rows = search_widget("Item", value, query=query)
			self.assertTrue(any(row[0] == code and model in row[1:] for row in rows))

		frappe.db.set_value("Item", code, "is_sales_item", 0)
		for value in (model, code):
			self.assertFalse(any(row[0] == code for row in search_widget("Item", value, query=query)))

	def test_page_and_context_check_the_current_permission(self):
		page = frappe.get_doc("Page", PAGE)
		with patch("frappe.has_permission", return_value=False):
			self.assertFalse(page.is_permitted())
			with self.assertRaises(frappe.PermissionError):
				get_context()
		with patch("frappe.has_permission", return_value=True):
			self.assertTrue(page.is_permitted())
			self.assertEqual(get_context()["doctype"], "Sales Order")

	def test_boot_entry_preserves_other_links_and_does_not_save_a_sidebar(self):
		customer = {"link_type": "DocType", "link_to": "Customer"}
		order = {"link_type": "DocType", "link_to": "Sales Order"}
		legacy = {"link_type": "Page", "link_to": PAGE, "child": 1}
		selling = {"items": [customer, legacy, order, legacy]}
		boot = {"page_info": {PAGE: {}}, "workspace_sidebar_item": {"selling": selling}}
		with patch("frappe.get_doc", side_effect=AssertionError("Sidebar generation must only use boot data")):
			with patch("frappe.has_permission", return_value=True):
				configure_boot_entry(boot)
				configure_boot_entry(boot)
			self.assertEqual(selling["items"][:2], [customer, order])
			self.assertEqual(len(selling["items"]), 3)
			self.assertEqual(selling["items"][2]["link_to"], PAGE)
			self.assertFalse(selling["items"][2]["child"])

			with patch("frappe.has_permission", return_value=False):
				configure_boot_entry(boot)
			self.assertNotIn(PAGE, boot["page_info"])
			self.assertEqual(selling["items"], [customer, order])

	def test_native_save_creates_distinct_drafts_without_fulfilment(self):
		# Reuse QA masters from an existing order instead of creating business
		# masters or bypassing any item, tax or pricing validation.
		source_name = frappe.db.get_value("Sales Order", {}, "name")
		self.assertTrue(source_name, "QA site must provide an existing Sales Order fixture")
		source = frappe.get_doc("Sales Order", source_name)
		before = {dt: frappe.db.count(dt) for dt in ("Sales Order", "Delivery Note", "Work Order", "GL Entry", "Stock Ledger Entry")}
		created = []
		with patch("frappe.enqueue"):
			for index in range(2):
				doc = frappe.copy_doc(source)
				doc.docstatus = 0
				doc.po_no = f"ENTRY-QA-{frappe.generate_hash(length=8)}-{index}"
				doc.name = "new-sales-order-" + frappe.generate_hash(length=10)
				frappe.local.response = frappe._dict(docs=[])
				savedocs(frappe.as_json(doc.as_dict()), "Save")
				result = frappe.local.response.docs[0]
				self.assertEqual(result.docstatus, 0)
				self.assertEqual(result.po_no, doc.po_no)
				created.append(result.name)
		self.assertEqual(len(set(created)), 2)
		self.assertEqual(frappe.db.count("Sales Order"), before["Sales Order"] + 2)
		for doctype in before.keys() - {"Sales Order"}:
			self.assertEqual(frappe.db.count(doctype), before[doctype])
