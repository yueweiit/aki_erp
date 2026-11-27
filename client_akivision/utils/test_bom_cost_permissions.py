"""Response regression tests: mask BOM costs without changing other documents."""

import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import frappe
from werkzeug.wrappers import Response

from client_akivision.utils.bom_cost_permissions import after_request, cost_fields, export_data, scope_operation_queries


class TestBOMCostResponse(TestCase):
	def setUp(self):
		frappe.init("")
		frappe.local.session = frappe._dict(user="test@example.test")
		frappe.local.form_dict = frappe._dict()
		for target, value in (
			("can_view_costs", False),
			("cost_fields", {"BOM": {"total_cost"}, "BOM Item": {"rate", "amount"},
				"BOM Operation": {"hour_rate", "operating_cost", "cost_per_unit", "base_cost_per_unit"}}),
		):
			mock = patch(f"client_akivision.utils.bom_cost_permissions.{target}", return_value=value)
			mock.start()
			self.addCleanup(mock.stop)

	def tearDown(self):
		frappe.destroy()

	def filtered(self, data, path="/api/method/test"):
		response = Response(json.dumps(data), content_type="application/json")
		after_request(response, SimpleNamespace(path=path))
		return response.get_json()

	def test_bom_and_children_are_filtered_without_touching_sales_documents(self):
		data = {"docs": [
			{"doctype": "BOM", "total_cost": 123, "items": [{"rate": 61.5, "qty": 2}]},
			{"doctype": "Sales Order", "items": [{"rate": 61.5, "qty": 2}]},
		]}
		result = self.filtered(data)
		self.assertNotIn("total_cost", result["docs"][0])
		self.assertEqual(result["docs"][0]["items"], [{"qty": 2}])
		self.assertEqual(result["docs"][1], data["docs"][1])
		self.assertEqual(data["docs"][0]["total_cost"], 123)

	def test_v2_in_memory_controller_result_is_filtered(self):
		frappe.local.form_dict.document = json.dumps({"doctype": "BOM"})
		result = self.filtered({"data": {"rate": 12, "qty": 3}})
		self.assertEqual(result, {"data": {"qty": 3}})

	def test_float_unit_costs_are_classified_as_sensitive(self):
		meta = SimpleNamespace(fields=[frappe._dict(fieldname="hour_rate", fieldtype="Currency"),
			frappe._dict(fieldname="cost_per_unit", fieldtype="Float"),
			frappe._dict(fieldname="base_cost_per_unit", fieldtype="Float"),
			frappe._dict(fieldname="time_in_mins", fieldtype="Float")],
			get_table_fields=lambda: [frappe._dict(options="BOM Operation")])
		with patch("frappe.get_meta", return_value=meta):
			self.assertEqual(cost_fields()["BOM Operation"],
				{"hour_rate", "cost_per_unit", "base_cost_per_unit"})

	def test_operation_costs_are_filtered_only_for_bom_parent(self):
		operation = {"doctype": "BOM Operation", "hour_rate": 120, "operating_cost": 240,
			"cost_per_unit": 60, "base_cost_per_unit": 60, "time_in_mins": 120}
		for parent in ("BOM", "Routing"):
			with self.subTest(parent=parent):
				row = {**operation, "parenttype": parent}
				result = self.filtered({"docs": [{"doctype": parent, "operations": [row]}]})
				actual = result["docs"][0]["operations"][0]
				self.assertEqual("cost_per_unit" in actual, parent == "Routing")
				self.assertEqual("base_cost_per_unit" in actual, parent == "Routing")
				self.assertEqual(actual["time_in_mins"], 120)
				if parent == "Routing":
					self.assertEqual(actual, row)

	def test_shared_child_query_keeps_parenttype_even_with_forged_filter(self):
		for filters in ({"parenttype": "BOM"}, [["parenttype", "=", "BOM"]], None):
			with self.subTest(filters=filters):
				frappe.local.form_dict = frappe._dict(doctype="BOM Operation", parent="Routing",
					filters=json.dumps(filters))
				scope_operation_queries()
				self.assertEqual(frappe.form_dict.filters[-1], ["BOM Operation", "parenttype", "=", "Routing"])

	def test_other_child_queries_keep_original_filters(self):
		frappe.local.form_dict = frappe._dict(doctype="BOM Item", parent="BOM", filters="{}")
		scope_operation_queries()
		self.assertEqual(frappe.form_dict.filters, "{}")

	def test_conflicting_parent_parameters_cannot_weaken_the_scope(self):
		frappe.local.form_dict = frappe._dict(doctype="BOM Operation", parent="BOM", parent_doctype="Routing")
		scope_operation_queries()
		self.assertEqual(frappe.form_dict.filters, [
			["BOM Operation", "parenttype", "=", "BOM"],
			["BOM Operation", "parenttype", "=", "Routing"],
		])

	def test_export_cannot_claim_routing_as_bom_parent(self):
		with self.assertRaises(frappe.PermissionError):
			export_data("BOM", parent_doctype="Routing")

	def test_timeline_keeps_quantity_changes_without_rate_changes(self):
		diff = {"changed": [["total_cost", 1, 2]],
			"row_changed": [["items", 0, "part", [["qty", 1, 2], ["rate", 1, 2]]]]}
		result = self.filtered({"docinfo": {"doctype": "BOM", "versions": [{"data": json.dumps(diff)}]}})
		clean = json.loads(result["docinfo"]["versions"][0]["data"])
		self.assertEqual(clean["changed"], [])
		self.assertEqual(clean["row_changed"][0][-1], [["qty", 1, 2]])

	def test_other_response_shapes_and_invalid_input_keep_original_errors(self):
		frappe.local.form_dict.doc = "{invalid"
		for data in ([], None, {"doctype": {"options": ["BOM"]}}, {"exception": "Invalid JSON"}):
			with self.subTest(data=data):
				self.assertEqual(self.filtered(data), data)

	def test_cost_viewer_response_is_unchanged(self):
		data = {"docs": [{"doctype": "BOM", "total_cost": 42}]}
		with patch("client_akivision.utils.bom_cost_permissions.can_view_costs", return_value=True):
			self.assertEqual(self.filtered(data), data)

	def test_unfiltered_controller_csv_is_denied(self):
		frappe.local.form_dict.update(dt="BOM", as_csv=1)
		response = Response("rate,amount\n10,20", content_type="text/csv")
		response.headers["Content-Disposition"] = "attachment; filename=bom.csv"
		after_request(response, SimpleNamespace(path="/api/method/run_doc_method"))
		self.assertEqual(response.status_code, 403)
		self.assertNotIn("Content-Disposition", response.headers)
		self.assertNotIn("10,20", response.get_data(as_text=True))
