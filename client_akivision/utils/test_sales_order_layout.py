import json
import unittest

import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

from client_akivision.utils.sales_order_fields import ensure_sales_order_layout


class TestSalesOrderLayout(unittest.TestCase):
	def setUp(self):
		self.user = frappe.session.user
		frappe.set_user("Administrator")
		frappe.db.savepoint("sales_order_layout")

	def tearDown(self):
		frappe.db.rollback(save_point="sales_order_layout")
		frappe.clear_cache(doctype="Sales Order")
		frappe.set_user(self.user)

	def test_legacy_customer_order_number_returns_to_header(self):
		meta = frappe.get_meta("Sales Order")
		legacy_order = [field.fieldname for field in meta.fields if field.fieldname != "po_no"]
		legacy_order.insert(legacy_order.index("more_info") + 1, "po_no")
		make_property_setter(
			"Sales Order", None, "field_order", json.dumps(legacy_order), "JSON", for_doctype=True
		)
		properties = ("label", "hidden", "read_only", "permlevel", "reqd", "depends_on")
		before = frappe.get_meta("Sales Order").get_field("po_no")
		before_properties = [before.get(key) for key in properties]
		before_values = frappe.get_all("Sales Order", fields=["name", "po_no"], order_by="name")

		ensure_sales_order_layout()

		meta = frappe.get_meta("Sales Order")
		order = [field.fieldname for field in meta.fields]
		header_end = next(
			index for index, field in enumerate(meta.fields)
			if index > order.index("customer") and field.fieldtype in ("Section Break", "Tab Break")
		)
		self.assertLess(order.index("po_no"), header_end)
		self.assertGreater(order.index("po_no"), order.index("customer"))
		self.assertCountEqual(order, legacy_order)
		self.assertEqual([meta.get_field("po_no").get(key) for key in properties], before_properties)
		self.assertEqual(
			frappe.get_all("Sales Order", fields=["name", "po_no"], order_by="name"), before_values
		)

	def test_repeated_layout_updates_do_not_rewrite_the_order(self):
		ensure_sales_order_layout()
		filters = {"doc_type": "Sales Order", "property": "field_order", "doctype_or_field": "DocType"}
		before = frappe.db.get_value("Property Setter", filters, ["value", "modified"], as_dict=True)
		ensure_sales_order_layout()
		self.assertEqual(
			frappe.db.get_value("Property Setter", filters, ["value", "modified"], as_dict=True), before
		)
		self.assertEqual(json.loads(before.value).count("po_no"), 1)
