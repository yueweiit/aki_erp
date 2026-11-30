from unittest import TestCase
from unittest.mock import patch

import frappe

from client_akivision.utils.material_request_workflow import issue_warehouse_query


class TestIssueWarehouseQuery(TestCase):
	def test_company_permission_condition_executes_and_filters(self):
		warehouses = frappe.get_all(
			"Warehouse", filters={"is_group": 0, "disabled": 0}, fields=["name", "company"],
		)
		self.assertTrue(warehouses, "The QA site needs an enabled leaf warehouse")
		company = warehouses[0].company
		allowed = {row.name for row in warehouses if row.company == company or not row.company}
		with patch("frappe.permissions.get_user_permissions", return_value={
			"Company": [{"doc": company, "applicable_for": "Warehouse"}],
		}):
			rows = issue_warehouse_query("Warehouse", "", "name", 0, 100, {"item_code": "review-only"})
		self.assertTrue(rows)
		self.assertTrue({row[0] for row in rows}.issubset(allowed))

	def test_guest_still_cannot_search_warehouses(self):
		user = frappe.session.user
		try:
			frappe.set_user("Guest")
			with self.assertRaises(frappe.PermissionError):
				issue_warehouse_query("Warehouse", "", "name", 0, 10, {"item_code": "review-only"})
		finally:
			frappe.set_user(user)
