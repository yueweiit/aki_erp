import frappe
from types import SimpleNamespace
from unittest.mock import patch
from frappe.tests.utils import FrappeTestCase

from client_akivision.client_akivision.api.item_list import get_item_list_stock_context


class TestItemListContext(FrappeTestCase):
	@patch("client_akivision.client_akivision.api.item_list.frappe")
	def test_stock_queries_are_restricted_to_authorized_warehouses(self, mock_frappe):
		mock_frappe.parse_json.return_value = ["PRODUCT-1"]
		mock_frappe.has_permission.return_value = True
		mock_frappe.get_meta.return_value.get_field.return_value.permlevel = 0
		mock_frappe.get_list.side_effect = [
			[SimpleNamespace(name="PRODUCT-1", stock_uom="Nos")],
			["Allowed - TC"], [], [],
		]
		get_item_list_stock_context(["PRODUCT-1"])
		mock_frappe.has_permission.assert_any_call("Item Reorder", "read", parent_doctype="Item")
		self.assertEqual(mock_frappe.get_list.call_args_list[2].kwargs["filters"]["warehouse"], ["in", ["Allowed - TC"]])
		reorder_query = mock_frappe.get_list.call_args_list[3].kwargs
		self.assertEqual(reorder_query["parent_doctype"], "Item")
		self.assertEqual(reorder_query["filters"], {
			"parent": ["in", ["PRODUCT-1"]],
			"parenttype": "Item",
			"parentfield": "reorder_levels",
			"warehouse": ["in", ["Allowed - TC"]],
		})

	@patch("client_akivision.client_akivision.api.item_list.frappe")
	def test_reorder_level_requires_read_access_to_the_item_table_field(self, mock_frappe):
		mock_frappe.parse_json.return_value = ["PRODUCT-1"]
		mock_frappe.has_permission.return_value = True
		mock_frappe.session.user = "stock-user@example.test"
		meta = mock_frappe.get_meta.return_value
		meta.get_field.return_value.permlevel = 1
		meta.get_permlevel_access.return_value = [0]
		mock_frappe.throw.side_effect = frappe.PermissionError
		with self.assertRaises(frappe.PermissionError):
			get_item_list_stock_context(["PRODUCT-1"])
		mock_frappe.get_list.assert_not_called()

	def test_context_returns_structured_stock_and_reorder_rows(self):
		item = frappe.db.get_value(
			"Item", {"item_name": "螺丝"}, ["name", "stock_uom"], as_dict=True
		)
		if not item:
			self.skipTest("Test site has no screw item")

		result = get_item_list_stock_context([item.name])
		row = result["items"][item.name]
		self.assertEqual(row["stock_uom"], item.stock_uom)
		self.assertIsInstance(row["warehouses"], list)
		self.assertIsInstance(row["reorder_levels"], list)

	def test_empty_request_is_safe(self):
		self.assertEqual(get_item_list_stock_context([]), {"items": {}})
