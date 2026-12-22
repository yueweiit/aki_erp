"""Stage scheduling and unlocking rules, without business data writes."""
import unittest
from decimal import Decimal
from unittest.mock import Mock, patch

import frappe
from frappe.utils import getdate

from client_akivision.utils.project_lifecycle import (
	SEQUENTIAL, STAGE_PARALLEL, STAGES, checks_enabled, lifecycle_template_items,
	node_is_unlocked, template_dates, validate_sequence,
)


class TestProjectLifecycle(unittest.TestCase):
	def test_standard_template_has_38_stable_nodes_and_equal_stage_weights(self):
		items = lifecycle_template_items()
		self.assertEqual(len(items), 38)
		self.assertEqual(len({row["milestone_code"] for row in items}), 38)
		self.assertEqual(sum(Decimal(str(row["weight"])) for row in items), Decimal("100"))
		for stage, subjects in STAGES:
			rows = [row for row in items if row["progress_category"] == stage]
			self.assertEqual(tuple(row["subject"] for row in rows), subjects)
			self.assertEqual(sum(Decimal(str(row["weight"])) for row in rows), Decimal("12.5"))
			self.assertTrue(all(row["completion_rule"] == "Manual" for row in rows))

	def test_dates_cover_project_and_are_shared_within_each_stage(self):
		template = frappe._dict(schedule_from_project_dates=1, items=[frappe._dict(row) for row in lifecycle_template_items()])
		project = frappe._dict(expected_start_date="2026-12-02", expected_end_date="2027-01-02")
		dates = template_dates(template, project)
		self.assertEqual(getdate(dates["LIFE-01-01"][0]), getdate(project.expected_start_date))
		self.assertEqual(getdate(dates["LIFE-08-05"][1]), getdate(project.expected_end_date))
		for stage, _ in STAGES:
			self.assertEqual(len({dates[row.milestone_code] for row in template["items"] if row.progress_category == stage}), 1)
		project.expected_end_date = project.expected_start_date
		self.assertTrue(all(start == end for start, end in template_dates(template, project).values()))

	def test_missing_or_reversed_dates_fail_and_old_offsets_are_preserved(self):
		template = frappe._dict(schedule_from_project_dates=1, items=[frappe._dict(milestone_code="A", progress_category="A", start_day_offset=2, end_day_offset=5)])
		for start, end in ((None, None), ("2026-12-02", None), ("2026-12-02", "2026-12-01")):
			with self.assertRaises(frappe.ValidationError):
				template_dates(template, frappe._dict(expected_start_date=start, expected_end_date=end))
		template.schedule_from_project_dates = 0
		start, end = template_dates(template, frappe._dict(expected_start_date="2026-12-02"))["A"]
		self.assertEqual((getdate(start), getdate(end)), (getdate("2026-12-04"), getdate("2026-12-07")))

	def test_stage_parallel_waits_for_all_previous_stage_nodes(self):
		rows = [frappe._dict(idx=i + 1, subject=str(i), progress_category=stage, status="待开始", business_exception="")
			for i, stage in enumerate(("A", "A", "B", "B"))]
		project = frappe._dict(custom_project_progress_items=rows, custom_progress_sequence_mode=STAGE_PARALLEL)
		self.assertTrue(node_is_unlocked(project, rows[1]))
		self.assertFalse(node_is_unlocked(project, rows[2]))
		rows[0].status = "已完成"
		self.assertFalse(node_is_unlocked(project, rows[2]))
		rows[1].status = "已完成"
		self.assertTrue(node_is_unlocked(project, rows[3]))
		rows[0].business_exception = "changed evidence"
		self.assertFalse(node_is_unlocked(project, rows[3]))
		project.custom_check_progress_conditions = 0
		self.assertTrue(node_is_unlocked(project, rows[3]))
		project.custom_progress_sequence_mode = SEQUENTIAL
		self.assertFalse(node_is_unlocked(project, rows[3]))

	def test_legacy_defaults_keep_checks_and_sequential_order(self):
		self.assertTrue(checks_enabled(frappe._dict()))
		self.assertTrue(checks_enabled(frappe._dict(custom_check_progress_conditions=1)))
		self.assertFalse(checks_enabled(frappe._dict(custom_check_progress_conditions=0)))
		rows = [frappe._dict(idx=1, status="待开始"), frappe._dict(idx=2, status="待开始")]
		self.assertFalse(node_is_unlocked(frappe._dict(custom_project_progress_items=rows), rows[1]))

	def test_parallel_stage_groups_must_be_present_and_contiguous(self):
		for groups in (("A", "B", "A"), ("A", "")):
			rows = [frappe._dict(progress_category=group, subject=group) for group in groups]
			with self.assertRaises(frappe.ValidationError):
				validate_sequence(rows, STAGE_PARALLEL)
			validate_sequence(rows, SEQUENTIAL)
		with self.assertRaises(frappe.ValidationError):
			validate_sequence([], "unexpected-mode")

	def test_explicit_dependencies_block_same_stage_and_reject_cycles(self):
		from client_akivision.utils.project_lifecycle import validate_dependencies
		rows = [frappe._dict(idx=1, milestone_code="A", progress_category="R&D Design", status="待开始", predecessor_codes=""),
			frappe._dict(idx=2, milestone_code="B", progress_category="R&D Design", status="待开始", predecessor_codes="A")]
		project = frappe._dict(custom_project_progress_items=rows, custom_progress_sequence_mode=STAGE_PARALLEL, custom_check_progress_conditions=0)
		validate_dependencies(rows, STAGE_PARALLEL)
		self.assertFalse(node_is_unlocked(project, rows[1]))
		rows[0].status = "已完成"
		self.assertTrue(node_is_unlocked(project, rows[1]))
		rows[0].predecessor_codes = "B"
		with self.assertRaises(frappe.ValidationError): validate_dependencies(rows, STAGE_PARALLEL)
		rows[0].predecessor_codes = "missing"
		with self.assertRaises(frappe.ValidationError): validate_dependencies(rows, STAGE_PARALLEL)

	def test_selected_weights_and_started_graph_are_stable(self):
		from client_akivision.utils.project_lifecycle import normalize_selected_weights, validate_started_sequence
		rows = [frappe._dict(name="one", idx=1, milestone_code="A", progress_category="R&D Design", status="进行中", weight=3),
			frappe._dict(name="two", idx=2, milestone_code="B", progress_category="R&D Design", status="待开始", weight=7)]
		normalize_selected_weights(rows)
		self.assertEqual([r.weight for r in rows], [30, 70])
		old = frappe._dict(custom_project_progress_items=rows, custom_progress_sequence_mode=STAGE_PARALLEL)
		new = frappe._dict(custom_project_progress_items=[frappe._dict(r.copy()) for r in rows], custom_progress_sequence_mode=STAGE_PARALLEL)
		new.custom_project_progress_items[1].predecessor_codes = "A"
		with self.assertRaises(frappe.ValidationError): validate_started_sequence(new, old)
		old.custom_progress_sequence_mode = SEQUENTIAL
		new.custom_progress_sequence_mode = SEQUENTIAL
		new.custom_project_progress_items = list(reversed(rows))
		with self.assertRaises(frappe.ValidationError): validate_started_sequence(new, old)


class TestProgressTemplatePreview(unittest.TestCase):
	def make_template(self):
		return frappe.get_doc({
			"doctype": "Project Progress Template", "name": "Preview Full Flow", "enabled": 1,
			"sequence_mode": STAGE_PARALLEL, "check_completion_conditions": 0, "schedule_from_project_dates": 1,
			"items": [{**row, "name": f"source-{index}"} for index, row in enumerate(lifecycle_template_items())],
		})

	def test_preview_includes_all_nodes_before_project_dates_are_filled(self):
		from client_akivision.utils.project_progress import get_progress_template_preview
		template = self.make_template()
		with patch.object(frappe, "get_doc", return_value=template), patch.object(frappe, "has_permission", return_value=True) as permission, patch.object(template, "check_permission") as template_permission:
			preview = get_progress_template_preview(template.name)
		permission.assert_called_once_with("Project", "create", throw=True)
		template_permission.assert_called_once_with("read")
		self.assertEqual(len(preview["items"]), 38)
		self.assertEqual(len({row["progress_category"] for row in preview["items"]}), 8)
		self.assertTrue(all(row["subject"] and row["source_template_item"] and row["status"] == "待开始" for row in preview["items"]))
		self.assertTrue(all(row["expected_end_date"] is None for row in preview["items"]))
		self.assertEqual(len(template.items), 38)

	def test_preview_and_existing_apply_use_the_same_scheduled_rows(self):
		from client_akivision.utils.project_progress import _progress_template_rows, get_progress_template_preview
		template = self.make_template()
		plan = frappe._dict(expected_start_date="2027-01-01", expected_end_date="2027-01-31")
		with patch.object(frappe, "get_doc", return_value=template), patch.object(frappe, "has_permission", return_value=True), patch.object(template, "check_permission"):
			preview = get_progress_template_preview(template.name, **plan)
		self.assertEqual(preview["items"], _progress_template_rows(template, plan))
		self.assertEqual(getdate(preview["items"][0]["expected_start_date"]), getdate(plan.expected_start_date))
		self.assertEqual(getdate(preview["items"][-1]["expected_end_date"]), getdate(plan.expected_end_date))
		with self.assertRaises(frappe.ValidationError):
			_progress_template_rows(template, frappe._dict())
		with self.assertRaises(frappe.ValidationError):
			_progress_template_rows(template, frappe._dict(expected_start_date="2027-02-02", expected_end_date="2027-02-01"), allow_missing_dates=True)

	def test_preview_checks_project_write_and_template_read_permissions(self):
		from client_akivision.utils.project_progress import get_progress_template_preview
		project = Mock(custom_project_progress_items=[])
		project.check_permission.side_effect = frappe.PermissionError
		with patch.object(frappe, "get_doc", return_value=project):
			with self.assertRaises(frappe.PermissionError):
				get_progress_template_preview("Hidden", project="Private")
		project.check_permission.assert_called_once_with("write")
		template = self.make_template()
		with patch.object(frappe, "get_doc", return_value=template), patch.object(frappe, "has_permission", return_value=True), patch.object(template, "check_permission", side_effect=frappe.PermissionError):
			with self.assertRaises(frappe.PermissionError):
				get_progress_template_preview(template.name)

	def test_preview_validates_rows_against_the_existing_project_sequencing(self):
		from client_akivision.utils.project_progress import get_progress_template_preview

		template = frappe.get_doc({
			"doctype": "Project Progress Template", "name": "Sequential Preview", "enabled": 1,
			"sequence_mode": SEQUENTIAL, "items": [{
				"name": "source-one", "milestone_code": "A", "subject": "Unstaged node",
				"weight": 100, "start_day_offset": 0, "end_day_offset": 2, "completion_rule": "Manual",
			}],
		})
		# The undated preview reads System Settings for today's date, even on a cold cache.
		get_doc = frappe.get_doc

		def load_doc(doctype, *args, **kwargs):
			if doctype == "Project Progress Template":
				return template
			return get_doc(doctype, *args, **kwargs)

		with patch.object(frappe, "get_doc", side_effect=load_doc), patch.object(frappe, "has_permission", return_value=True), patch.object(template, "check_permission"):
			incompatible = get_progress_template_preview(template.name, project_sequence_mode=STAGE_PARALLEL)
			compatible = get_progress_template_preview(template.name, project_sequence_mode=SEQUENTIAL)
		self.assertEqual(incompatible["items"], [])
		self.assertIn("Unstaged node", incompatible["sequence_error"])
		self.assertEqual(len(compatible["items"]), 1)
		self.assertNotIn("sequence_error", compatible)

	def test_preview_reports_existing_completion_check_permissions_without_changing_policy(self):
		from client_akivision.utils.project_progress import get_progress_template_preview
		template = self.make_template()
		for has_nodes, admin, roles, expected in (
			(False, False, [], True),
			(True, False, [], False),
			(True, False, ["Projects Manager"], True),
			(True, True, [], True),
		):
			with self.subTest(has_nodes=has_nodes, admin=admin, roles=roles):
				project = Mock(custom_project_progress_items=[frappe._dict(status="待开始")] if has_nodes else [])
				with patch.object(frappe, "get_doc", side_effect=[project, template]), patch.object(frappe.db, "exists", return_value=False), patch.object(template, "check_permission"), patch("client_akivision.utils.project_workbench.is_admin", return_value=admin), patch.object(frappe, "get_roles", return_value=roles):
					preview = get_progress_template_preview(template.name, project="Existing")
				self.assertEqual(preview["can_change_completion_conditions"], expected)
				project.check_permission.assert_called_once_with("write")
				project.save.assert_not_called()

	def test_preview_rejects_disabled_templates_started_projects_and_linked_nodes(self):
		from client_akivision.utils.project_progress import get_progress_template_preview
		template = self.make_template()
		template.enabled = 0
		with patch.object(frappe, "get_doc", return_value=template), patch.object(frappe, "has_permission", return_value=True), patch.object(template, "check_permission"):
			with self.assertRaises(frappe.ValidationError): get_progress_template_preview(template.name)
		for row, linked in ((frappe._dict(status="进行中"), False), (frappe._dict(status="待开始", reference_name="PO-001"), False), (frappe._dict(status="待开始"), True)):
			project = Mock(custom_project_progress_items=[row])
			with patch.object(frappe, "get_doc", return_value=project), patch.object(frappe.db, "exists", return_value=linked):
				with self.assertRaises(frappe.ValidationError): get_progress_template_preview("Full Flow", project="Protected")
