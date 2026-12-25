"""Rollback-only integration checks; no business fixtures are committed."""
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
import frappe
from frappe.utils import get_datetime, now_datetime
from client_akivision.utils.project_business_progress import refresh_project
from client_akivision.utils.project_progress_events import on_business_change
from client_akivision.utils.project_workbench import act_on_node, close_project, get_node_details, get_nodes, refresh_node
from client_akivision.utils.project_business_progress import evaluate, reached
from client_akivision.utils import project_progress_summary as summaries
from client_akivision.utils.project_lifecycle import DEFAULT_TEMPLATE, STAGE_PARALLEL, SEQUENTIAL, ensure_default_template
from client_akivision.utils.project_progress import _update_row_status, apply_progress_template, complete_project_from_last_step, get_project_progress_reference_summary, save_project_progress_as_template, start_project


class TestProjectWorkbench(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.savepoint("project_workbench_tests")
		self.project = frappe.get_doc({"doctype": "Project", "project_name": "工作台隔离测试-" + frappe.generate_hash(length=8), "company": frappe.db.get_value("Company", {}, "name"), "expected_start_date": "2026-10-20", "custom_progress_sequence_mode": SEQUENTIAL, "custom_project_progress_items": [
			{"subject": "采购", "weight": 50, "expected_end_date": "2026-12-01", "completion_rule": "Document Submitted", "responsible_user": "Administrator"},
			{"subject": "资料", "weight": 50, "expected_end_date": "2026-12-02", "completion_rule": "Manual", "responsible_user": "Administrator"}
		]}).insert(ignore_permissions=True)
		self.first, self.second = self.project.custom_project_progress_items
		frappe.db.set_value("Project", self.project.name, "custom_project_stage", "进行中")
		frappe.get_doc({"doctype": "Project Progress Reference", "name": frappe.generate_hash(length=10), "project": self.project.name, "progress_item": self.first.name, "milestone_code": self.first.milestone_code, "step_name": "采购", "reference_doctype": "Purchase Order", "reference_name": "TEST-SOURCE", "status": "Completed"}).db_insert()

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="project_workbench_tests")

	@patch.object(summaries, "_existing_names", new=lambda dt, names: names)
	def test_overview_limits_progress_to_readable_current_bindings_and_keeps_actual_time(self):
		actual = now_datetime().replace(microsecond=0)
		start = actual - timedelta(days=1, seconds=45)
		frappe.db.set_value("Project Progress Item", self.first.name, {
			"status": "已完成", "actual_started_on": start, "actual_completed_on": actual,
			"reference_doctype": "Work Order", "reference_name": "LEGACY",
			"business_summary": "TEST-SOURCE：80%；LEGACY：60%；REMOVED：25%",
			"business_details": frappe.as_json([
				{"doctype": "Work Order", "name": "LEGACY", "summary": "60%", "complete": True},
				{"doctype": "Purchase Order", "name": "TEST-SOURCE", "summary": "80%", "lines": ["private"], "complete": False},
				{"doctype": "Purchase Order", "name": "REMOVED", "summary": "25%"},
				{"doctype": "Work Order", "name": "TEST-SOURCE", "summary": "wrong type"},
			]),
		})
		aggregate = frappe._("Completed {0} of {1} linked documents", context="Project Progress Item").format(1, 2)
		for allowed, summary in [(set(), ""), ({"LEGACY"}, "60%"), ({"TEST-SOURCE", "LEGACY"}, aggregate)]:
			with self.subTest(allowed=allowed), patch.object(
				frappe, "has_permission", side_effect=lambda dt, permission, doc: dt == "Project" or doc in allowed
			):
				row = get_project_progress_reference_summary(self.project.name)[0]
				self.assertEqual(row.progress_summary, summary)
				self.assertEqual(row.actual_started_on, start)
				self.assertEqual(row.actual_completed_on, actual)
				self.assertEqual({link.reference_name for link in row.references}, allowed)
				self.assertEqual(row.reference_count, len(allowed))
				self.assertEqual({link.reference_name: link.progress_summary for link in row.references},
					{name: {"TEST-SOURCE": "80%", "LEGACY": "60%"}[name] for name in allowed})
				self.assertFalse({"reference_doctype", "reference_name", "business_details", "business_summary"} & row.keys())
				self.assertNotIn("private", str(row))
		with patch.object(frappe, "has_permission", return_value=False), self.assertRaises(frappe.PermissionError):
			get_project_progress_reference_summary(self.project.name)

	def test_overview_handles_invalid_snapshots_and_manual_nodes_without_exposing_raw_data(self):
		frappe.db.set_value("Project Progress Item", self.first.name, {
			"business_details": "{invalid", "business_summary": "sensitive",
		})
		frappe.db.set_value("Project Progress Item", self.second.name, {
			"business_details": "[]", "business_summary": "手工事项",
		})
		with patch.object(summaries, "_existing_names", side_effect=lambda dt, names: names), patch.object(frappe, "has_permission", return_value=True):
			first, second = get_project_progress_reference_summary(self.project.name)
		self.assertEqual(first.progress_summary, frappe._("Progress details unavailable", context="Project Progress Item"))
		self.assertNotIn("sensitive", str(first))
		self.assertEqual(second.progress_summary, frappe._("Manual task", context="Project Progress Item"))
		self.assertFalse(second.references)

	@patch.object(summaries, "_existing_names", new=lambda dt, names: names)
	def test_hidden_and_detached_sources_are_excluded_from_every_progress_response(self):
		frappe.db.set_value("Project", self.project.name, "custom_check_progress_conditions", 1)
		private = {"doctype": "Purchase Order", "name": "TEST-SOURCE", "summary": "secret", "complete": False}
		detached = {"doctype": "Work Order", "name": "REMOVED", "summary": "private"}
		frappe.db.set_value("Project Progress Item", self.first.name, {
			"reference_doctype": "Purchase Order", "reference_name": "TEST-SOURCE",
			"business_summary": "TEST-SOURCE：secret", "business_exception": "private",
			"business_details": frappe.as_json([private, detached]),
		})
		original = frappe.has_permission

		def can_read(doctype=None, *args, **kwargs):
			if doctype == "Purchase Order":
				return False
			return original(doctype, *args, **kwargs)

		with patch.object(frappe, "has_permission", side_effect=can_read):
			project = self.project.reload()
			project.apply_fieldlevel_read_permissions()
			first = project.custom_project_progress_items[0]
			self.assertFalse(first.reference_name or first.reference_doctype or first.business_details)
			self.assertTrue(first.business_exception)
			self.assertFalse(get_node_details(first.name)["details"])
			outputs = [first.as_dict(), get_project_progress_reference_summary(project.name),
				self._workbench_row("待处理"), get_node_details(first.name)]
			exists = frappe.db.exists
			with patch("client_akivision.utils.project_business_progress.evaluate", return_value=private), patch.object(
				frappe.db, "exists", side_effect=lambda dt, *args, **kwargs:
					True if dt == "Purchase Order" and args == ("TEST-SOURCE",) else exists(dt, *args, **kwargs)
			):
				outputs.append(refresh_node(first.name))
			for keyword in ("secret", "private", "TEST-SOURCE", "REMOVED"):
				self.assertNotIn(keyword, frappe.as_json(outputs))

	def test_missing_link_and_source_disappearing_during_permission_check(self):
		# The fixture deliberately points to a missing order. Administrator also needs an existence check.
		self.assertFalse(get_project_progress_reference_summary(self.project.name)[0].references)
		actual = now_datetime()
		frappe.db.set_value("Project Progress Item", self.first.name, {
			"actual_completed_on": actual, "status": "已完成", "reference_doctype": "Work Order",
			"reference_name": "ALLOWED", "business_details": frappe.as_json([
				{"doctype": "Work Order", "name": "ALLOWED", "summary": "30%"},
			]),
		})

		def can_read(dt, permission, doc):
			if dt == "Purchase Order":
				frappe.throw("TEST-SOURCE", frappe.DoesNotExistError)
			return True

		with patch.object(summaries, "_existing_names", side_effect=lambda dt, names: names), patch.object(
			frappe, "has_permission", side_effect=can_read
		):
			first, second = get_project_progress_reference_summary(self.project.name)
		self.assertEqual(first.actual_completed_on, actual)
		self.assertEqual(first.progress_summary, "30%")
		self.assertEqual(first.reference_count, 1)
		self.assertEqual(second.name, self.second.name)
		self.assertNotIn("TEST-SOURCE", frappe.as_json(frappe.get_message_log()))

	def test_refresh_records_a_deleted_source_without_blocking_other_rows_or_allowing_completion(self):
		frappe.db.set_value("Project", self.project.name, "custom_check_progress_conditions", 1)
		frappe.db.set_value("Project Progress Item", self.first.name, {
			"reference_doctype": "Purchase Order", "reference_name": "TEST-SOURCE",
		})
		node = refresh_node(self.first.name)["node"]
		self.assertFalse(node["business_summary"])
		self.assertIsNone(node["actual_completed_on"])
		self.assertTrue(self.first.reload().business_exception)
		self.assertTrue(self.second.reload().last_synced_on)
		from client_akivision.utils.project_progress import calculate_project_progress
		with self.assertRaises(frappe.ValidationError):
			calculate_project_progress(self.project.reload())

	@patch.object(summaries, "_existing_names", new=lambda dt, names: names)
	def test_invalid_snapshots_do_not_break_workbench_details(self):
		frappe.db.set_value("Project", self.project.name, "custom_check_progress_conditions", 1)
		unavailable = frappe._("Progress details unavailable", context="Project Progress Item")
		for snapshot in ("{broken", "{}", "[null, 9]", '[{"doctype": [], "name": "bad"}]'):
			with self.subTest(snapshot=snapshot):
				frappe.db.set_value("Project Progress Item", self.first.name, "business_details", snapshot)
				self.assertEqual(get_node_details(self.first.name)["details"][0].summary, unavailable)
				self.assertEqual(self._workbench_row("待处理").business_summary, unavailable)
		frappe.db.set_value("Project Progress Item", self.first.name, "business_details", frappe.as_json([
			None, {"doctype": "Purchase Order", "name": "TEST-SOURCE", "summary": "ok",
				"quality": [1, {"secret": "private"}], "lines": "private", "other": "private"},
		]))
		detail = get_node_details(self.first.name)["details"][0]
		self.assertEqual(detail.summary, "ok")
		self.assertNotIn("private", str(detail))

	@patch.object(summaries, "_existing_names", new=lambda dt, names: names)
	def test_legacy_progress_uses_viewer_language_and_individual_inspection_permissions(self):
		frappe.db.set_value("Project", self.project.name, "custom_check_progress_conditions", 1)
		raw = frappe.as_json([
			{"doctype": "Purchase Order", "name": "TEST-SOURCE", "summary": "合格入库完成 2/3 行；质检 2 单",
				"quality": ["VISIBLE：Rejected；检验 2；合格 1；不合格 1", "HIDDEN：Accepted；检验 1；合格 1；不合格 0"],
				"lines": ["行1 ITEM：合格净入库 2/3 PCS"]},
			{"doctype": "Work Order", "name": "WO", "summary": "In Process；生产 2.0/10.0；过程损耗 0.0；入库 2.0"},
		])
		frappe.db.set_value("Project Progress Item", self.first.name, {
			"business_details": raw, "reference_doctype": "Work Order", "reference_name": "WO",
		})
		lang = frappe.local.lang
		try:
			for language in ("zh", "en"):
				frappe.local.lang = language
				with patch.object(frappe, "has_permission", side_effect=lambda dt, ptype, doc: doc != "HIDDEN"):
					view = get_project_progress_reference_summary(self.project.name)[0]
					po, wo = get_node_details(self.first.name)["details"]
				self.assertEqual(view.references[1].progress_summary, wo.summary)
				self.assertNotIn("HIDDEN", str(po))
				self.assertEqual(len(po.quality), 1)
				self.assertIn("不合格" if language == "zh" else "Rejected", po.quality[0])
				self.assertIn("质检 1 单" if language == "zh" else "Inspections 1", po.summary)
				self.assertIn("合格净入库" if language == "zh" else "Net accepted", po.lines[0])
				self.assertIn("进行中" if language == "zh" else "In Process", wo.summary)
				self.assertIn("2.0/10.0", wo.summary)
				self.assertNotIn("\n", view.progress_summary)
				self.assertEqual(frappe.db.get_value("Project Progress Item", self.first.name, "business_details"), raw)
		finally:
			frappe.local.lang = lang

	def test_form_round_trip_preserves_execution_times_and_snapshot_and_rejects_time_edits(self):
		actual = now_datetime().replace(microsecond=123456)
		frappe.db.set_value("Project Progress Item", self.first.name, {
			"status": "已完成", "actual_started_on": actual, "actual_completed_on": actual,
			"business_summary": "private", "business_details": "{broken", "business_exception": "original",
		})
		doc = self.project.reload()
		doc.apply_fieldlevel_read_permissions()
		payload = frappe.parse_json(frappe.as_json(doc.as_dict()))
		self.assertNotIn("private", frappe.as_json(payload))
		form = frappe.get_doc(payload)
		form.custom_project_progress_items[0].remarks = "edited"
		form.save()
		saved = self.first.reload()
		self.assertEqual(saved.remarks, "edited")
		self.assertEqual(saved.actual_completed_on, actual)
		self.assertEqual(saved.business_details, "{broken")
		self.assertEqual(saved.business_summary, "private")
		self.assertEqual(saved.business_exception, "original")
		form.custom_project_progress_items[0].actual_completed_on = str(actual + timedelta(microseconds=1))
		with self.assertRaises(frappe.ValidationError):
			form.save()

	def test_hidden_binding_is_preserved_on_save_and_cannot_be_replaced_or_deleted(self):
		frappe.db.set_value("Project Progress Item", self.first.name, {
			"reference_doctype": "Purchase Order", "reference_name": "TEST-SOURCE", "business_summary": "secret",
		})
		old = self.project.reload()
		form = frappe.get_doc(old.as_dict())
		form.apply_fieldlevel_read_permissions()
		row = form.custom_project_progress_items[0]
		self.assertFalse(row.reference_name)
		with patch.object(form, "get_doc_before_save", return_value=old):
			summaries.restore_progress_fields(form)
			self.assertEqual(row.reference_name, "TEST-SOURCE")
			self.assertEqual(row.business_summary, "secret")
			row.reference_name = "REPLACEMENT"
			with self.assertRaises(frappe.PermissionError):
				summaries.restore_progress_fields(form)
			form.remove(row)
			with self.assertRaises(frappe.PermissionError):
				summaries.restore_progress_fields(form)

	def test_project_history_print_and_raw_write_responses_keep_planning_data_only(self):
		from werkzeug.wrappers import Response

		frappe.db.set_value("Project Progress Item", self.first.name, {
			"reference_doctype": "Purchase Order", "reference_name": "TEST-SOURCE",
			"business_summary": "secret", "business_details": "{secret",
		})
		doc = self.project.reload()
		row = doc.custom_project_progress_items[0]
		field = "custom_project_progress_items"
		changes = {
			"added": [[field, row.as_dict()]],
			"row_changed": [[field, 1, self.first.name, [
				["reference_name", "", "TEST-SOURCE"], ["remarks", "", "planning edit"],
			]]],
		}
		response = Response(frappe.as_json({
			"message": doc.as_dict(),
			"docinfo": {"doctype": "Project", "versions": [{"data": frappe.as_json(changes)}],
				"info_logs": [{"content": "节点 A 业务自动完成；来源：TEST-SOURCE"}]},
		}), content_type="application/json")
		summaries.after_request(response)
		body = response.get_data(as_text=True)
		self.assertNotIn("TEST-SOURCE", body)
		self.assertNotIn("secret", body)
		self.assertIn("planning edit", body)
		doc.run_method("before_print", frappe._dict())
		self.assertFalse(row.reference_name or row.business_details)
		self.assertEqual(self.first.reload().reference_name, "TEST-SOURCE")

	def test_only_projects_with_condition_checks_refresh_after_business_changes(self):
		purchase_order = frappe._dict(doctype="Purchase Order", name="TEST-SOURCE")
		with patch("client_akivision.utils.project_progress_events.fulfilment_queue.enqueue") as enqueue:
			frappe.db.set_value("Project", self.project.name, "custom_check_progress_conditions", 0)
			on_business_change(purchase_order)
			enqueue.assert_not_called()
			frappe.db.set_value("Project", self.project.name, "custom_check_progress_conditions", 1)
			on_business_change(purchase_order)
			enqueue.assert_called_once_with(
				"client_akivision.utils.project_business_progress.refresh_project",
				project=self.project.name,
				queue="default",
				coalesce_company=self.project.company,
			)

	def test_legacy_completion_persists_native_status_on_recalculation(self):
		project = frappe.get_doc({
			"doctype": "Project",
			"project_name": "Legacy close " + frappe.generate_hash(length=8),
			"company": self.project.company,
			"custom_progress_mode": "旧交接模式",
			"custom_project_progress_items": [{
				"subject": "Handoff", "weight": 100, "expected_end_date": "2026-12-31",
				"completion_rule": "Document Submitted",
			}],
		})
		project.flags.keep_legacy_progress = True
		project.insert()
		start_project(project.name)
		project.reload()
		_update_row_status(project.custom_project_progress_items[0], True)
		complete_project_from_last_step(project.name)
		project.reload()
		self.assertEqual((project.custom_project_stage, project.status, project.percent_complete), ("已完成", "Completed", 100))
		project.update_project()
		project.reload()
		self.assertEqual((project.status, project.percent_complete), ("Completed", 100))

	def test_full_sequence_and_cancellation_preserves_history(self):
		with patch("client_akivision.utils.project_business_progress.evaluate", return_value={"doctype": "Purchase Order", "name": "TEST-SOURCE", "complete": False, "summary": "入库80%", "exception": ""}):
			refresh_project(self.project.name)
			self.first.reload()
			self.assertNotEqual(self.first.status, "已完成")
			with self.assertRaises(frappe.ValidationError):
				act_on_node(self.second.name, "start")
		with patch("client_akivision.utils.project_business_progress.evaluate", return_value={"doctype": "Purchase Order", "name": "TEST-SOURCE", "complete": True, "summary": "入库100%", "exception": ""}):
			refresh_project(self.project.name)
			self.first.reload()
			completed_on = self.first.actual_completed_on
			self.assertEqual(self.first.status, "已完成")
			act_on_node(self.second.name, "complete", "资料已交付")
			self.assertEqual(frappe.db.get_value("Project", self.project.name, "custom_project_stage"), "进行中")
			self.assertEqual(frappe.db.get_value("Project", self.project.name, "status"), "Open")
			close_project(self.project.name)
			self.project.reload()
			self.project.update_project()
			self.project.reload()
			self.assertEqual((self.project.status, self.project.percent_complete), ("Completed", 100))
		with patch("client_akivision.utils.project_business_progress.evaluate", return_value={"doctype": "Purchase Order", "name": "TEST-SOURCE", "complete": False, "summary": "退货", "exception": ""}):
			refresh_project(self.project.name)
		self.first.reload()
		self.assertEqual(self.first.status, "已完成")
		self.assertEqual(self.first.actual_completed_on, completed_on)
		self.assertTrue(self.first.business_exception)
		self.assertEqual(frappe.db.get_value("Project", self.project.name, "custom_project_stage"), "已完成")

	def test_non_admin_cannot_read_or_mutate_unassigned_or_other_owners_nodes(self):
		with patch("client_akivision.utils.project_workbench.is_admin", return_value=False):
			for assignee in (None, "Guest"):
				with self.subTest(assignee=assignee):
					frappe.db.set_value("Project Progress Item", self.first.name, "responsible_user", assignee)
					for call in (
						lambda: get_node_details(self.first.name),
						lambda: refresh_node(self.first.name),
						lambda: act_on_node(self.first.name, "start"),
						lambda: act_on_node(
							self.first.name, "complete", "historical entry",
							actual_completed_on=(now_datetime() - timedelta(days=1)).isoformat(),
						),
					):
						with self.assertRaises(frappe.PermissionError):
							call()
					data = get_nodes(responsible_user=assignee, page_length=100)
					self.assertFalse(any(r.name == self.first.name for r in data["rows"]))

	def test_project_state_cannot_be_forged(self):
		self.project.reload()
		self.project.custom_project_progress_items[0].status = "已完成"
		with self.assertRaises(frappe.ValidationError):
			self.project.save()

	def test_sales_requires_both_percentages(self):
		doc = frappe._dict(docstatus=1, per_delivered=100, per_billed=60, skip_delivery_note=0, grand_total=100, status="To Bill")
		doc.precision = lambda field: 2
		with patch("frappe.db.exists", return_value=True), patch("frappe.get_doc", return_value=doc):
			self.assertFalse(evaluate("Sales Order", "TEST")["complete"])
			doc.per_billed = 100
			self.assertTrue(evaluate("Sales Order", "TEST")["complete"])
			doc.per_delivered = 70
			self.assertFalse(evaluate("Sales Order", "TEST")["complete"])
			doc.docstatus = 2
			self.assertFalse(evaluate("Sales Order", "TEST")["complete"])

	def test_purchase_quantities_and_rejected_return_warehouse(self):
		from client_akivision.utils.project_business_progress import evaluate_purchase
		item = frappe._dict(name="LINE", idx=1, item_code="ITEM", qty=100, conversion_factor=1, stock_uom="Nos")
		item.precision = lambda field: 2
		doc = SimpleNamespace(name="PO", items=[item], status="To Receive")
		queries = []
		def sql(query, *args, **kwargs):
			queries.append(query)
			return [("LINE", 80)] if "sum(i.qty" in query and "tabPurchase Receipt Item" in query else []
		with patch("frappe.get_all", side_effect=lambda dt, **kwargs: ["ITEM"] if dt == "Item" else []), patch(
			"frappe.db.sql", side_effect=sql,
		):
			self.assertFalse(evaluate_purchase(doc)["complete"])
			self.assertTrue(any("i.warehouse=original.rejected_warehouse" in query for query in queries))
		self.assertFalse(reached(99.98, 100, 2))
		self.assertTrue(reached(100, 100, 2))

	def configure_stages(self, checks=0):
		self.project.reload()
		self.project.custom_progress_sequence_mode = STAGE_PARALLEL
		self.project.custom_check_progress_conditions = checks
		for row in self.project.custom_project_progress_items:
			row.progress_category = "Project Initiation"
			row.weight = 30
		self.project.append("custom_project_progress_items", {
			"subject": "下一阶段", "progress_category": "R&D Design", "weight": 40,
			"expected_end_date": "2026-12-03", "completion_rule": "Manual", "responsible_user": "Administrator",
		})
		self.project.save()
		return self.project.custom_project_progress_items[2]

	def test_checks_off_requires_manual_completion_and_stage_barrier(self):
		third = self.configure_stages()
		with patch("client_akivision.utils.project_business_progress.evaluate") as evaluator:
			refresh_project(self.project.name)
			evaluator.assert_not_called()
		self.first.reload()
		self.assertEqual(self.first.status, "待开始")
		self.assertEqual(frappe.parse_json(self.first.business_details), [])
		with self.assertRaises(frappe.ValidationError):
			act_on_node(self.first.name, "complete", "")
		act_on_node(self.second.name, "complete", "same stage may finish first")
		with self.assertRaises(frappe.ValidationError):
			act_on_node(third.name, "start")
		with self.assertRaises(frappe.ValidationError):
			close_project(self.project.name)
		act_on_node(self.first.name, "complete", "no business condition needed")
		data = get_nodes(page_length=100)
		self.assertTrue(next(row for row in data["rows"] if row.name == third.name).unlocked)
		act_on_node(third.name, "complete", "next stage complete")
		close_project(self.project.name)
		self.assertEqual(frappe.db.get_value("Project", self.project.name, "custom_project_stage"), "已完成")

	def test_manual_completion_uses_confirmation_time_when_actual_time_is_omitted(self):
		frappe.db.set_value("Project", self.project.name, "custom_check_progress_conditions", 0)
		confirmed_on = now_datetime()
		with patch("client_akivision.utils.project_workbench.now_datetime", return_value=confirmed_on):
			act_on_node(self.first.name, "complete", "default completion")
		self.first.reload()
		self.assertEqual(self.first.status, "已完成")
		self.assertEqual(self.first.actual_completed_on, confirmed_on)
		self.assertEqual(self.first.actual_started_on, confirmed_on)

	def _workbench_row(self, status):
		start = 0
		while True:
			page = get_nodes(start=start, status=status, responsible_user="Administrator", page_length=100)
			for row in page["rows"]:
				if row.name == self.first.name:
					return row
			start += len(page["rows"])
			if not page["rows"] or start >= page["total"]:
				self.fail(f"{self.first.name} missing from {status}")

	@patch.object(summaries, "_existing_names", new=lambda dt, names: names)
	def test_sync_returns_current_node_even_when_it_leaves_the_active_list(self):
		frappe.db.set_value("Project", self.project.name, "custom_check_progress_conditions", 1)
		progress = {
			"doctype": "Purchase Order", "name": "TEST-SOURCE", "complete": False, "summary": "80%",
			"exception": "", "lines": ["source details"],
		}
		with patch("client_akivision.utils.project_business_progress.evaluate", return_value=progress):
			act_on_node(self.first.name, "start")
			active = refresh_node(self.first.name)
			self.assertTrue(active["ok"])
			self.assertEqual(active["node"]["bucket"], "进行中")
			self.assertIsNone(active["node"]["actual_completed_on"])
			self.assertIn("80%", active["node"]["business_summary"])
			self.assertNotIn("source details", str(active))
			progress.update(complete=True, summary="100%")
			completed = refresh_node(self.first.name)["node"]
		self.assertEqual(completed["bucket"], "已完成")
		self.assertTrue(completed["actual_completed_on"])
		self.assertIn("100%", completed["business_summary"])
		row = self._workbench_row("已完成")
		for key, value in completed.items():
			self.assertEqual(row[key], value, key)
		self.assertNotIn("business_details", row)

	def test_sync_preserves_manual_node_and_rechecks_assignment_after_lock(self):
		frappe.db.set_value("Project", self.project.name, "custom_check_progress_conditions", 0)
		act_on_node(self.first.name, "start")
		result = refresh_node(self.first.name)["node"]
		self.assertEqual(result["bucket"], "进行中")
		self.assertEqual(result["business_summary"], self._workbench_row("进行中").business_summary)
		stale_row = self.first.reload()
		frappe.db.set_value("Project Progress Item", self.first.name, "responsible_user", "Guest")
		get_doc = frappe.get_doc

		def read_doc(*args, **kwargs):
			if args[:2] == ("Project Progress Item", stale_row.name):
				return stale_row
			return get_doc(*args, **kwargs)

		with (
			patch("client_akivision.utils.project_workbench.is_admin", return_value=False),
			patch("frappe.get_doc", side_effect=read_doc),
			self.assertRaisesRegex(frappe.PermissionError, "节点负责人已变更"),
		):
			refresh_node(self.first.name)

	def test_workbench_shows_confirmation_second_and_preserves_start_and_plan(self):
		frappe.db.set_value("Project", self.project.name, "custom_check_progress_conditions", 0)
		confirmed_on = get_datetime("2026-12-04 13:10:11")
		started_on = confirmed_on - timedelta(days=1)
		with patch("client_akivision.utils.project_workbench.now_datetime", return_value=started_on):
			act_on_node(self.first.name, "start")
		with self.assertRaises(frappe.ValidationError):
			act_on_node(self.first.name, "complete", "  ")
		self.assertIsNone(self._workbench_row("进行中").actual_completed_on)

		with patch("client_akivision.utils.project_workbench.now_datetime", return_value=confirmed_on):
			act_on_node(self.first.name, "complete", "confirmed in the process dialog")
		refresh_project(self.project.name)
		row = self._workbench_row("已完成")
		self.assertEqual(row.actual_completed_on, confirmed_on)
		self.assertEqual(row.actual_started_on, started_on)
		self.assertEqual(str(row.expected_end_date), "2026-12-01")
		self.assertFalse(row.overdue)
		self.first.reload()
		self.assertEqual(self.first.remarks, "confirmed in the process dialog")
		self.assertEqual(self.first.completed_by, "Administrator")
		self.assertEqual(self.first.duration_days, 2)

	def test_historical_completion_records_actual_times_and_confirmation_separately(self):
		frappe.db.set_value("Project", self.project.name, "custom_check_progress_conditions", 0)
		act_on_node(self.first.name, "start")
		self.first.reload()
		recorded_start = self.first.actual_started_on
		confirmed_on = now_datetime()
		completed_on = (confirmed_on - timedelta(days=30)).replace(microsecond=0)
		started_on = completed_on - timedelta(days=2)
		with patch("client_akivision.utils.project_workbench.now_datetime", return_value=confirmed_on):
			act_on_node(
				self.first.name, "complete", "recorded from history",
				actual_completed_on=completed_on.isoformat(sep=" "),
				actual_started_on=started_on.isoformat(sep=" "),
			)
		self.first.reload()
		self.assertEqual(self.first.actual_started_on, started_on)
		self.assertEqual(self.first.actual_completed_on, completed_on)
		self.assertEqual(self.first.duration_days, 3)
		self.assertEqual(self._workbench_row("已完成").actual_completed_on, completed_on)
		comment = frappe.db.get_value(
			"Comment", {"reference_doctype": "Project", "reference_name": self.project.name, "comment_type": "Info"},
			"content", order_by="creation desc",
		)
		audit = frappe.parse_json(comment)
		self.assertEqual(get_datetime(audit["confirmed_on"]), confirmed_on)
		self.assertEqual(get_datetime(audit["actual_completed_on"]), completed_on)
		self.assertEqual(get_datetime(audit["previous_actual_started_on"]), recorded_start)

	def test_historical_completion_of_pending_node_keeps_unknown_start_after_sync(self):
		frappe.db.set_value("Project Progress Item", self.first.name, "completion_rule", "Manual")
		frappe.db.delete("Project Progress Reference", {"project": self.project.name, "progress_item": self.first.name})
		completed_on = (now_datetime() - timedelta(days=30)).replace(microsecond=0)

		act_on_node(self.first.name, "complete", "history has a completion time", actual_completed_on=completed_on.isoformat())
		refresh_project(self.project.name)

		self.first.reload()
		self.assertEqual(self.first.status, "已完成")
		self.assertEqual(self.first.actual_completed_on, completed_on)
		self.assertIsNone(self.first.actual_started_on)
		self.assertEqual((self.first.duration_days, self.first.duration_display), (0, "-"))
		act_on_node(self.second.name, "start")
		self.assertEqual(self.second.reload().status, "进行中")

	def test_historical_completion_can_clear_recorded_start(self):
		frappe.db.set_value("Project", self.project.name, "custom_check_progress_conditions", 0)
		act_on_node(self.first.name, "start")
		self.first.reload()
		recorded_start = self.first.actual_started_on
		completed_on = (recorded_start - timedelta(days=30)).replace(microsecond=0)

		act_on_node(
			self.first.name, "complete", "original start time is unknown",
			actual_completed_on=completed_on.isoformat(), actual_start_unknown="1",
		)
		self.first.reload()
		self.assertEqual(self.first.actual_completed_on, completed_on)
		self.assertIsNone(self.first.actual_started_on)
		self.assertEqual((self.first.duration_days, self.first.duration_display), (0, "-"))
		content = frappe.db.get_value(
			"Comment", {"reference_doctype": "Project", "reference_name": self.project.name, "comment_type": "Info"},
			"content", order_by="creation desc",
		)
		audit = frappe.parse_json(content)
		self.assertIsNone(audit["actual_started_on"])
		self.assertEqual(get_datetime(audit["previous_actual_started_on"]), recorded_start)

	def test_completion_uses_current_locked_state_after_preliminary_node_read(self):
		frappe.db.set_value("Project", self.project.name, "custom_check_progress_conditions", 0)
		stale_row = frappe.get_doc("Project Progress Item", self.first.name)
		completed_on = (now_datetime() - timedelta(days=30)).replace(microsecond=0)
		act_on_node(self.first.name, "complete", "first confirmation", actual_completed_on=completed_on)
		get_doc = frappe.get_doc

		def read_doc(*args, **kwargs):
			if args[:2] == ("Project Progress Item", stale_row.name):
				return stale_row
			return get_doc(*args, **kwargs)

		with (
			patch("frappe.get_doc", side_effect=read_doc),
			patch.object(stale_row, "reload", return_value=stale_row),
			self.assertRaisesRegex(frappe.ValidationError, "节点已经完成"),
		):
			act_on_node(self.first.name, "complete", "second confirmation", actual_completed_on=completed_on + timedelta(days=1))

		self.first.reload()
		self.assertEqual(self.first.actual_completed_on, completed_on)
		self.assertEqual(self.first.remarks, "first confirmation")

	def test_manual_completion_validates_the_actual_dates_before_saving(self):
		frappe.db.set_value("Project", self.project.name, "custom_check_progress_conditions", 0)
		act_on_node(self.first.name, "start")
		self.first.reload()
		started_on = self.first.actual_started_on
		for supplied in ("invalid", started_on - timedelta(days=1), now_datetime() + timedelta(days=1)):
			with self.subTest(actual_completed_on=supplied), self.assertRaises(frappe.ValidationError):
				act_on_node(self.first.name, "complete", "test validation", actual_completed_on=supplied)
		self.first.reload()
		self.assertEqual((self.first.status, self.first.actual_started_on), ("进行中", started_on))
		self.assertFalse(self.first.actual_completed_on)

	def test_enabled_checks_and_auto_completion_respect_parallel_stages(self):
		third = self.configure_stages(checks=1)
		frappe.db.set_value("Project Progress Item", self.second.name, "completion_rule", "Document Submitted")
		frappe.get_doc({"doctype": "Project Progress Reference", "name": frappe.generate_hash(length=10), "project": self.project.name,
			"progress_item": self.second.name, "reference_doctype": "Purchase Order", "reference_name": "TEST-SECOND"}).db_insert()
		with self.assertRaises(frappe.ValidationError):
			act_on_node(self.first.name, "complete", "cannot bypass evidence")
		def evidence(doctype, name):
			return {"doctype": doctype, "name": name, "complete": name == "TEST-SECOND", "summary": "evidence", "exception": ""}
		with patch("client_akivision.utils.project_business_progress.evaluate", side_effect=evidence):
			refresh_project(self.project.name)
		self.second.reload()
		self.assertEqual(self.second.status, "已完成")
		with self.assertRaises(frappe.ValidationError):
			act_on_node(third.name, "start")

	def test_template_settings_dates_and_idempotent_seed(self):
		project = frappe.get_doc({"doctype": "Project", "project_name": "全流程模板测试-" + frappe.generate_hash(length=8),
			"company": self.project.company, "expected_start_date": "2026-12-02", "expected_end_date": "2027-01-02"}).insert(ignore_permissions=True)
		apply_progress_template(project.name, DEFAULT_TEMPLATE)
		project.reload()
		self.assertEqual(len(project.custom_project_progress_items), 38)
		self.assertTrue(all(not row.responsible_user for row in project.custom_project_progress_items))
		self.assertEqual(project.custom_progress_sequence_mode, STAGE_PARALLEL)
		self.assertEqual(project.custom_check_progress_conditions, 0)
		self.assertEqual(str(project.custom_project_progress_items[-1].expected_end_date), "2027-01-02")
		apply_progress_template(project.name, DEFAULT_TEMPLATE, responsible_user="Administrator")
		self.assertEqual(len(frappe.get_doc("Project", project.name).custom_project_progress_items), 38)
		result = save_project_progress_as_template(project.name, "全流程另存测试-" + frappe.generate_hash(length=8))
		saved = frappe.get_doc("Project Progress Template", result["name"])
		self.assertEqual((saved.sequence_mode, saved.check_completion_conditions, saved.schedule_from_project_dates), (STAGE_PARALLEL, 0, 0))
		frappe.db.set_value("Project Progress Template", DEFAULT_TEMPLATE, "description", "preserve administrator edits")
		ensure_default_template()
		self.assertEqual(frappe.db.get_value("Project Progress Template", DEFAULT_TEMPLATE, "description"), "preserve administrator edits")
		start_project(project.name)
		stages = list(dict.fromkeys(row.progress_category for row in project.custom_project_progress_items))
		for index, stage in enumerate(stages):
			if index + 1 < len(stages):
				next_node = next(row for row in project.custom_project_progress_items if row.progress_category == stages[index + 1])
				with self.assertRaises(frappe.ValidationError):
					act_on_node(next_node.name, "start")
			for row in reversed([row for row in project.custom_project_progress_items if row.progress_category == stage]):
				act_on_node(row.name, "complete", "stage-parallel lifecycle regression")
		close_project(project.name)
		project.reload()
		self.assertEqual(project.custom_project_stage, "已完成")
		self.assertEqual(project.custom_actual_process_progress, 100)

	def test_template_preview_rows_save_and_reload_with_filled_details(self):
		from client_akivision.utils.project_progress import get_progress_template_preview
		preview = get_progress_template_preview(DEFAULT_TEMPLATE, expected_start_date="2027-01-01", expected_end_date="2027-01-31")
		project = frappe.get_doc({
			"doctype": "Project", "project_name": "模板预填保存测试-" + frappe.generate_hash(length=8),
			"company": self.project.company, "expected_start_date": "2027-01-01", "expected_end_date": "2027-01-31",
			"custom_progress_template": DEFAULT_TEMPLATE, "custom_progress_sequence_mode": preview["sequence_mode"],
			"custom_check_progress_conditions": preview["check_completion_conditions"],
			"custom_project_progress_items": preview["items"],
		}).insert()
		project.custom_project_progress_items[0].remarks = "填写后保存并重新打开"
		project.custom_project_progress_items[0].expected_end_date = "2027-01-04"
		project.custom_project_progress_items[0].responsible_user = "Administrator"
		project.save()
		project.reload()
		self.assertEqual(len(project.custom_project_progress_items), 38)
		self.assertEqual(len({row.progress_category for row in project.custom_project_progress_items}), 8)
		self.assertEqual(project.custom_project_progress_items[0].remarks, "填写后保存并重新打开")
		self.assertEqual(str(project.custom_project_progress_items[0].expected_end_date), "2027-01-04")
		self.assertEqual(project.custom_project_progress_items[0].responsible_user, "Administrator")
		self.assertTrue(all(not row.responsible_user for row in project.custom_project_progress_items[1:]))
		self.assertTrue(all(row.status == "待开始" for row in project.custom_project_progress_items))
		project.custom_project_progress_items[0].responsible_user = "Guest"
		with self.assertRaises(frappe.ValidationError):
			project.save()

	def test_started_sequence_and_execution_state_cannot_be_rewritten(self):
		act_on_node(self.first.name, "start")
		self.project.reload()
		self.project.custom_progress_sequence_mode = STAGE_PARALLEL
		for row in self.project.custom_project_progress_items:
			row.progress_category = "Project Initiation"
		with self.assertRaises(frappe.ValidationError):
			self.project.save()

	def test_existing_project_settings_preserved_and_switch_is_manager_only(self):
		# Reapplying a template to matching nodes must not silently change policy.
		frappe.db.set_value("Project Progress Item", self.first.name, "milestone_code", "LIFE-01-01")
		frappe.db.set_value("Project Progress Item", self.second.name, "milestone_code", "LIFE-01-02")
		with patch("client_akivision.utils.project_workbench.is_admin", return_value=False), patch("frappe.get_roles", return_value=[]):
			self.project.reload()
			self.project.custom_check_progress_conditions = 0
			with self.assertRaises(frappe.PermissionError):
				self.project.save()
		# Existing settings are also preserved when every template node already exists.
		template = frappe.get_doc({"doctype": "Project Progress Template", "template_name": "保留设置测试-" + frappe.generate_hash(length=8),
			"sequence_mode": STAGE_PARALLEL, "check_completion_conditions": 0, "items": [
				{"milestone_code": "LIFE-01-01", "subject": "A", "progress_category": "Project Initiation", "weight": 50, "completion_rule": "Manual", "end_day_offset": 0},
				{"milestone_code": "LIFE-01-02", "subject": "B", "progress_category": "Project Initiation", "weight": 50, "completion_rule": "Manual", "end_day_offset": 0},
			]}).insert(ignore_permissions=True)
		apply_progress_template(self.project.name, template.name)
		self.project.reload()
		self.assertEqual(self.project.custom_progress_sequence_mode, SEQUENTIAL)
		self.assertEqual(self.project.custom_check_progress_conditions, 1)

	def test_reenabled_checks_block_start_and_completion_before_background_refresh(self):
		third = self.configure_stages()
		act_on_node(self.first.name, "complete", "manual completion while checks disabled")
		act_on_node(self.second.name, "complete", "finish stage one")
		self.project.reload()
		self.project.custom_check_progress_conditions = 1
		self.project.save()
		incomplete = {"doctype": "Purchase Order", "name": "TEST-SOURCE", "complete": False, "summary": "入库80%", "exception": ""}
		with patch("client_akivision.utils.project_business_progress.evaluate", return_value=incomplete):
			for action in ("start", "complete"):
				frappe.db.savepoint("node_request")
				with self.assertRaises(frappe.ValidationError):
					act_on_node(third.name, action, "must not bypass incomplete previous stage")
				# Match a failed HTTP request rollback: the next attempt must also
				# be rejected even when the cached exception was rolled back.
				frappe.db.rollback(save_point="node_request")
		third.reload()
		self.assertEqual(third.status, "待开始")
		self.assertFalse(third.actual_started_on)
		self.assertFalse(third.actual_completed_on)

	def test_preflight_validation_does_not_auto_complete_requested_node(self):
		ready = {"doctype": "Purchase Order", "name": "TEST-SOURCE", "complete": True, "summary": "入库100%", "exception": ""}
		with patch("client_akivision.utils.project_business_progress.evaluate", return_value=ready):
			with self.assertRaises(frappe.ValidationError):
				act_on_node(self.first.name, "complete", "purchase fulfillment stays automatic")
			self.first.reload()
			self.assertEqual(self.first.status, "待开始")
			refresh_project(self.project.name)
		self.first.reload()
		self.assertEqual(self.first.status, "已完成")

	def test_running_stage_structure_is_frozen_but_planning_details_are_editable(self):
		self.configure_stages()
		act_on_node(self.first.name, "start")
		for change in ("category", "stage_order", "idx_only", "replace_pending_node"):
			project = frappe.get_doc("Project", self.project.name)
			rows = project.custom_project_progress_items
			if change == "category":
				rows[2].progress_category = "Project Initiation"
			elif change == "stage_order":
				project.set("custom_project_progress_items", [rows[2], rows[0], rows[1]])
				for idx, row in enumerate(project.custom_project_progress_items, 1):
					row.idx = idx
			elif change == "idx_only":
				rows[2].idx, rows[0].idx, rows[1].idx = 1, 2, 3
			else:
				values = rows[2].as_dict()
				project.remove(rows[2])
				for field in ("name", "idx", "parent", "parenttype", "parentfield"):
					values.pop(field, None)
				project.append("custom_project_progress_items", values)
			with self.assertRaises(frappe.ValidationError):
				project.save()
		project = frappe.get_doc("Project", self.project.name)
		first, second, third = project.custom_project_progress_items
		project.set("custom_project_progress_items", [second, first, third])
		for idx, row in enumerate(project.custom_project_progress_items, 1):
			row.idx = idx
		first.subject = "调整事项名称"
		first.expected_end_date = "2026-12-05"
		first.remarks = "计划调整不改变阶段依赖"
		project.save()
		project.reload()
		self.assertEqual(project.custom_project_progress_items[0].name, second.name)
		self.assertEqual(project.custom_project_progress_items[1].subject, "调整事项名称")

	def test_legacy_project_requires_explicit_mode_change_for_business_template(self):
		project = frappe.get_doc({"doctype": "Project", "project_name": "旧模式模板兼容测试-" + frappe.generate_hash(length=8),
			"company": self.project.company, "expected_start_date": "2026-12-02", "expected_end_date": "2027-01-02", "custom_progress_mode": "旧交接模式"})
		project.flags.keep_legacy_progress = True
		project.insert(ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError):
			apply_progress_template(project.name, DEFAULT_TEMPLATE, responsible_user="Administrator")
		project.reload()
		self.assertEqual(project.custom_progress_mode, "旧交接模式")
		self.assertFalse(project.custom_project_progress_items)
		template = frappe.get_doc({"doctype": "Project Progress Template", "template_name": "旧交接兼容模板-" + frappe.generate_hash(length=8),
			"sequence_mode": SEQUENTIAL, "check_completion_conditions": 1, "items": [
				{"subject": "旧交接事项", "weight": 100, "completion_rule": "Manual", "end_day_offset": 0},
			]}).insert(ignore_permissions=True)
		apply_progress_template(project.name, template.name, responsible_user="Administrator")
		project.reload()
		self.assertEqual(len(project.custom_project_progress_items), 1)
		self.assertEqual(project.custom_progress_mode, "旧交接模式")
		# The same guard also covers a sequential template with checks disabled.
		template.check_completion_conditions = 0
		template.save()
		with self.assertRaises(frappe.ValidationError):
			apply_progress_template(project.name, template.name, responsible_user="Administrator")

	def test_disabled_check_hint_is_not_cached_in_a_workers_language(self):
		self.configure_stages()
		previous_lang = frappe.local.lang
		try:
			for language in ("en", "zh"):
				frappe.local.lang = language
				refresh_project(self.project.name)
				self.first.reload()
				self.assertFalse(self.first.business_summary)
				self.assertEqual(get_node_details(self.first.name)["details"][0]["summary"],
					frappe._("Manual completion; business condition checks are disabled."))
		finally:
			frappe.local.lang = previous_lang

	def test_empty_legacy_project_can_explicitly_switch_before_applying_template(self):
		project = frappe.get_doc({"doctype": "Project", "project_name": "旧模式显式切换测试-" + frappe.generate_hash(length=8),
			"company": self.project.company, "expected_start_date": "2026-12-02", "expected_end_date": "2027-01-02", "custom_progress_mode": "旧交接模式"})
		project.flags.keep_legacy_progress = True
		project.insert(ignore_permissions=True)
		project.custom_progress_mode = "业务完成模式"
		project.save()
		apply_progress_template(project.name, DEFAULT_TEMPLATE, responsible_user="Administrator")
		start_project(project.name)
		project.reload()
		self.assertEqual(project.custom_progress_sequence_mode, STAGE_PARALLEL)
		self.assertEqual(project.custom_check_progress_conditions, 0)
		self.assertEqual(len(project.custom_project_progress_items), 38)
		self.assertTrue(any(row.parent == project.name for row in get_nodes(page_length=100)["rows"]))


def run_checks():
	suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestProjectWorkbench)
	with patch("frappe.enqueue"):
		result = unittest.TextTestRunner(verbosity=2).run(suite)
	if not result.wasSuccessful():
		raise AssertionError("项目工作台集成检查失败")
	return {"tests": result.testsRun, "success": True}
