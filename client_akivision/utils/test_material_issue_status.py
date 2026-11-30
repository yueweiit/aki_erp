from unittest import TestCase
from unittest.mock import patch

import frappe

from client_akivision.utils import material_issue_status as status


class TestMaterialIssueStatus(TestCase):
	def test_native_request_types_keep_their_status(self):
		for request_type in ("Material Transfer", "Purchase", "Manufacture", "Customer Provided"):
			with self.subTest(request_type=request_type):
				request = frappe._dict(material_request_type=request_type, docstatus=1, status="Transferred")
				with patch("frappe.get_doc", return_value=request), patch.object(frappe.db, "set_value") as write:
					self.assertIsNone(status.update_material_request_issue_status("native-request"))
					write.assert_not_called()

	def test_native_transfer_hook_does_not_touch_quantities(self):
		entry = frappe._dict(items=[frappe._dict(
			material_request="transfer", material_request_item="transfer-item", s_warehouse="source",
		)])
		with (
			patch("frappe.get_all", side_effect=[[frappe._dict(name="transfer-item", parent="transfer")], []]),
			patch.object(status, "get_submitted_transferred_qty_by_material_request_item") as quantities,
			patch.object(frappe.db, "set_value") as write,
		):
			status.update_material_request_transferred_qty(entry)
			quantities.assert_not_called()
			write.assert_not_called()

	def test_mixed_entry_updates_only_local_request(self):
		entry = frappe._dict(items=[frappe._dict(
			material_request=name, material_request_item=name + "-item", s_warehouse="source",
		) for name in ("local", "native")])
		with (
			patch("frappe.get_all", side_effect=[[
				frappe._dict(name="local-item", parent="local"),
				frappe._dict(name="native-item", parent="native"),
			], ["local"]]),
			patch.object(status, "get_submitted_transferred_qty_by_material_request_item", return_value={"local-item": 3}) as quantities,
			patch.object(status, "update_material_request_issue_status") as update_status,
			patch.object(frappe.db, "set_value") as write,
		):
			status.update_material_request_transferred_qty(entry)
			quantities.assert_called_once_with({"local-item"})
			write.assert_called_once_with("Material Request Item", "local-item", {
				"custom_transferred_qty": 3, "ordered_qty": 3,
			}, update_modified=False)
			update_status.assert_called_once_with("local")

	def test_local_issue_progress_and_cancellation(self):
		for request_type in status.CUSTOM_ISSUE_MATERIAL_REQUEST_TYPES:
			for issued, expected in ((0, "Pending"), (2, "Partially Ordered"), (5, "Issued")):
				with self.subTest(request_type=request_type, issued=issued):
					request = frappe._dict(
						material_request_type=request_type, docstatus=1, status="Pending",
						items=[frappe._dict(stock_qty=5, qty=5, custom_transferred_qty=issued)],
					)
					with patch("frappe.get_doc", return_value=request), patch.object(frappe.db, "set_value"):
						result = status.update_material_request_issue_status("local")
					self.assertEqual((result["status"], result["per_ordered"]), (expected, issued * 20))
