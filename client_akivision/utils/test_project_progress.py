import frappe
from frappe.model.mapper import map_fields
from frappe.tests import IntegrationTestCase
from unittest.mock import patch

from client_akivision.utils.project_progress import _can_select_progress_step, _ensure_milestone_codes, _get_reference_completion, calculate_project_progress


def make_project(rows):
	return frappe._dict(
		expected_start_date="2026-09-01",
		custom_project_progress_items=[frappe._dict(parent="TEST-PROJECT", **row) for row in rows],
	)


class TestProjectProgress(IntegrationTestCase):
	def test_company_permission_applies_to_the_destination_doctype(self):
		with (
			patch.object(frappe.db, "get_value", return_value="Company B"),
			patch("client_akivision.utils.project_progress.get_user_permissions",
				return_value={"Company": [{"doc": "Company A", "applicable_for": "Work Order"}]}),
			patch.object(frappe, "has_permission", return_value=True),
		):
			self.assertFalse(_can_select_progress_step("PROJECT-B", "Work Order"))
			self.assertFalse(_can_select_progress_step("PROJECT-B", "Purchase Receipt", "Company A"))
			self.assertTrue(_can_select_progress_step("PROJECT-B", "Purchase Receipt", "Company B"))

	def test_downstream_mapping_keeps_project_without_the_source_milestone(self):
		for source_doctype, target_doctype in (("Sales Order", "Delivery Note"), ("Purchase Order", "Purchase Receipt")):
			with self.subTest(source=source_doctype, target=target_doctype):
				source = frappe.get_doc({
					"doctype": source_doctype,
					"project": "TEST-PROJECT",
					"custom_progress_milestone_code": "SOURCE-STEP",
					"custom_progress_step_name": "Source milestone",
					"custom_progress_actual_completed_on": "2026-12-04 10:00:00",
				})
				target = frappe.new_doc(target_doctype)
				map_fields(source, target, {}, None)
				self.assertEqual(target.project, source.project)
				self.assertFalse(target.custom_progress_milestone_code)
				self.assertFalse(target.custom_progress_step_name)
				self.assertFalse(target.custom_progress_actual_completed_on)

	def test_generates_missing_milestone_codes(self):
		rows = [
			frappe._dict(milestone_code="STEP-001"),
			frappe._dict(milestone_code=None),
			frappe._dict(milestone_code=None),
		]
		_ensure_milestone_codes(rows)
		self.assertEqual([row.milestone_code for row in rows], ["STEP-001", "STEP-002", "STEP-003"])

	def test_multiple_references_complete_on_last_document(self):
		links = [
			frappe._dict(status="Completed", actual_completed_on="2026-09-12 10:00:00"),
			frappe._dict(status="Completed", actual_completed_on="2026-09-13 14:30:00"),
		]
		self.assertEqual(_get_reference_completion(links), (True, "2026-09-13 14:30:00"))

	def test_incomplete_reference_reopens_step(self):
		links = [
			frappe._dict(status="Completed", actual_completed_on="2026-09-12 10:00:00"),
			frappe._dict(status="Cancelled", actual_completed_on=None),
		]
		self.assertEqual(_get_reference_completion(links), (False, None))

	def test_calculates_weighted_expected_and_actual_progress(self):
		doc = make_project([
			{"milestone_code": "A", "subject": "立项", "weight": 40, "expected_start_date": "2026-09-01", "expected_end_date": "2026-09-05", "completion_rule": "Manual", "status": "已完成"},
			{"milestone_code": "B", "subject": "验收", "weight": 60, "expected_start_date": "2026-09-05", "expected_end_date": "2026-09-15", "completion_rule": "Manual", "status": "进行中"},
		])
		result = calculate_project_progress(doc, "2026-09-10")
		self.assertEqual(result["actual"], 40)
		self.assertEqual(result["expected"], 70)
		self.assertEqual(result["variance"], -30)
		self.assertEqual(result["health"], "关注")

	def test_marks_overdue_incomplete_node(self):
		doc = make_project([
			{"milestone_code": "A", "subject": "验收", "weight": 100, "expected_start_date": "2026-09-01", "expected_end_date": "2026-09-05", "completion_rule": "Manual", "status": "进行中"},
		])
		self.assertEqual(calculate_project_progress(doc, "2026-09-10")["health"], "延期")

	def test_requires_total_weight_of_one_hundred(self):
		doc = make_project([
			{"milestone_code": "A", "subject": "验收", "weight": 80, "expected_end_date": "2026-09-05", "completion_rule": "Manual", "status": "待开始"},
		])
		with self.assertRaises(frappe.ValidationError):
			calculate_project_progress(doc, "2026-09-01")

	def test_weight_tolerance_at_the_stored_precision(self):
		def project_with_weights(weights):
			return make_project([
				{"subject": f"Node {idx}", "weight": weight, "expected_end_date": "2026-09-05", "status": "待开始"}
				for idx, weight in enumerate(weights, 1)
			])

		for weights in ([21.38, 38.14, 32.17, 8.3], [99.99], [100.01]):
			with self.subTest(weights=weights):
				self.assertEqual(calculate_project_progress(project_with_weights(weights), "2026-09-01")["actual"], 0)
		for weight in (99.989999999, 100.010000001):
			with self.subTest(weight=weight), self.assertRaises(frappe.ValidationError):
				calculate_project_progress(project_with_weights([weight]), "2026-09-01")
