import csv
import json
from datetime import date, timedelta
from io import BytesIO, StringIO
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.desk import reportview
from frappe.model.base_document import get_controller
from frappe.tests.utils import FrappeTestCase

from client_akivision.api.list_pagination import count_report_rows, export_selected_report_rows
from client_akivision.client_akivision.api import business_form_overview as overview
from client_akivision.overrides.virtual_pagination import rq_job


def _export(params, file_format="CSV", **options):
	# Use the same form serialization and binary response as the Desk download.
	args = frappe._dict(doctype="DocType", file_format_type=file_format)
	args.update(
		{
			key: value if isinstance(value, str) else json.dumps(value)
			for key, value in {**params, **options}.items()
		}
	)
	with (
		patch.object(frappe.local, "form_dict", args),
		patch.object(frappe.local, "response", frappe._dict()),
	):
		export_selected_report_rows()
		content = frappe.response.filecontent
	return list(csv.reader(StringIO(content.decode()))) if file_format == "CSV" else content


class TestDeskPagination(FrappeTestCase):
	def test_selected_child_rows_in_second_page_export_only_the_checked_tuples(self):
		# Two child tables produce a Cartesian product within one parent. Independent
		# IN filters would include the other two combinations.
		params = dict(
			doctype="DocType",
			fields=[
				"`tabDocType`.`name`",
				"`tabDocField`.`fieldname` as 'DocField:fieldname'",
				"`tabDocField`.`name` as 'DocField:name'",
				"`tabDocPerm`.`name` as 'DocPerm:name'",
			],
			filters=[["DocType", "name", "=", "Sales Order"]],
			order_by="`tabDocField`.`idx` asc, `tabDocPerm`.`idx` asc",
		)
		page = reportview.execute(**params, start=20, limit=20)
		first = page[0]
		second = next(
			row for row in page[1:] if all(row[k] != first[k] for k in ("DocField:name", "DocPerm:name"))
		)
		keys = ("name", "DocField:name", "DocPerm:name")
		selection = [{k: r[k] for k in keys} for r in [first, second]]
		content = _export(params, selected_rows=selection)
		self.assertEqual(
			[row[1:5] for row in content[1:]],
			[
				[r.name, r["DocField:fieldname"], r["DocField:name"], r["DocPerm:name"]]
				for r in (first, second)
			],
		)
		self.assertEqual(
			len(
				_export(
					{**params, "filters": [["DocType", "name", "=", "Purchase Order"]]},
					selected_rows=selection,
				)
			),
			1,
		)

	def test_full_500_row_child_selection(self):
		params = {
			"doctype": "DocType",
			"fields": ["`tabDocType`.`name`", "`tabDocField`.`name` as 'DocField:name'"],
			"order_by": "`tabDocType`.`name` asc, `tabDocField`.`name` asc",
		}
		rows = reportview.execute(**params, limit=500)
		self.assertEqual(len(rows), 500)
		export = _export(params, selected_rows=rows)
		self.assertEqual([r[1:3] for r in export[1:]], [[r.name, r["DocField:name"] or ""] for r in rows])

	def test_selected_group_keeps_aggregate_in_csv_and_excel(self):
		from openpyxl import load_workbook

		params = dict(
			fields=["`tabDocType`.`module`"],
			group_by="`tabDocType`.`module`",
			aggregate_on_doctype="DocType",
			aggregate_on_field="name",
			aggregate_function="count",
			order_by="_aggregate_column desc",
			filters=[["DocType", "istable", "=", 0]],
		)
		expected = frappe.db.count("DocType", {"module": "Core", "istable": 0})
		csv_rows = _export(params, selected_rows=[{"module": "Core"}])
		self.assertEqual([row[1:3] for row in csv_rows[1:]], [["Core", str(expected)]])
		content = _export(params, "Excel", selected_rows=[{"module": "Core"}])
		sheet = load_workbook(BytesIO(content), read_only=True).active
		self.assertEqual([row[1:3] for row in list(sheet.values)[1:]], [("Core", expected)])

	def test_selected_export_checks_export_permission_and_background_uses_same_filter(self):
		params = {
			"fields": ["name"],
			"filters": [["DocType", "istable", "=", 0]],
			"selected_rows": [{"name": "Item"}],
		}
		with (
			patch.object(frappe.permissions, "can_export", return_value=False),
			self.assertRaises(frappe.PermissionError),
		):
			_export(params)
		with (
			patch("frappe.desk.utils.send_report_email") as send,
			patch.object(
				frappe.local,
				"form_dict",
				frappe._dict(
					doctype="DocType",
					file_format_type="CSV",
					export_in_background=1,
					**{k: json.dumps(v) for k, v in params.items()},
				),
			),
		):
			export_selected_report_rows()
			rows = list(csv.reader(StringIO(send.call_args.args[3].decode())))
			self.assertEqual([row[1] for row in rows[1:]], ["Item"])

	def test_selected_groups_distinguish_empty_and_null_and_check_every_owner(self):
		# The same SQL group can contain documents with different owners.
		todo = frappe.qb.DocType("ToDo")
		names = [frappe.generate_hash(length=12) for _ in range(3)]
		frappe.qb.into(todo).columns(todo.name, todo.owner, todo.reference_name).insert(
			names[0], frappe.session.user, None
		).insert(names[1], frappe.session.user, "").insert(names[2], "Guest", "").run()
		params = dict(
			doctype="ToDo",
			fields=["`tabToDo`.`reference_name`"],
			group_by="`tabToDo`.`reference_name`",
			aggregate_on_doctype="ToDo",
			aggregate_on_field="name",
			aggregate_function="count",
			filters=[["ToDo", "name", "in", names]],
		)
		for value, count in [(None, 1), ("", 2)]:
			rows = _export(params, selected_rows=[{"reference_name": value}])
			self.assertEqual([r[1:3] for r in rows[1:]], [["", str(count)]])
		with patch.object(frappe.permissions, "can_export", side_effect=lambda dt, is_owner=False: is_owner):
			self.assertEqual(len(_export(params, selected_rows=[{"reference_name": None}])), 2)
			with self.assertRaises(frappe.PermissionError):
				_export(params, selected_rows=[{"reference_name": ""}])

	def test_virtual_lists_sort_before_slicing_and_keep_ties_stable(self):
		recorder = get_controller("Recorder")
		records = [frappe._dict(name=f"r{i:02d}", duration=i // 2) for i in range(41)]
		with patch(
			"frappe.core.doctype.recorder.recorder.Recorder.get_filtered_requests",
			side_effect=lambda _: records.copy(),
		):
			order = "`tabRecorder`.`duration` desc, `tabRecorder`.`name` desc"
			small = [
				r.name
				for start in (0, 20, 40)
				for r in recorder.get_list(start=start, page_length=20, order_by=order)
			]
			self.assertEqual(small, [r.name for r in reversed(records)])
			self.assertEqual(small, [r.name for r in recorder.get_list(page_length=100, order_by=order)])

		controller = get_controller("RQ Job")
		jobs = {
			r.name: SimpleNamespace(
				id=r.name,
				created_at=r.duration,
				kwargs={"site": frappe.local.site},
				origin=f"worker:{'short' if i % 2 else 'long'}",
			)
			for i, r in enumerate(records)
		}
		jobs["foreign"] = SimpleNamespace(id="foreign", kwargs={"site": frappe.local.site + "-other"})
		ids = [*jobs, "expired", records[0].name]

		def fetch(job_ids, connection):
			return [jobs.get(name) for name in job_ids]

		with (
			patch.object(rq_job.RQJob, "get_matching_job_ids", return_value=ids) as matching,
			patch.object(rq_job, "get_redis_conn"),
			patch.object(rq_job.Job, "fetch_many", side_effect=fetch),
			patch.object(rq_job, "serialize_job", side_effect=lambda job: frappe._dict(name=job.id)),
		):
			filters = [["RQ Job", "status", "=", "queued"]]

			def page(start, size, order):
				return [r.name for r in controller.get_list(filters, start, size, order)]

			self.assertEqual(
				page(0, 20, "creation desc") + page(20, 20, "creation desc") + page(40, 20, "creation desc"),
				small,
			)
			self.assertEqual(page(0, 100, "creation desc"), small)
			expected = sorted((j.origin, j.id) for j in jobs.values() if j.id != "foreign")
			self.assertEqual(page(0, 100, "`tabRQ Job`.`queue` asc"), [name for _, name in expected])
			self.assertEqual(controller.get_count(filters), len(records))
			self.assertEqual(controller.get_count(filters, limit=20), 20)
			matching.assert_called_with(filters)

	def test_report_counts_the_same_child_rows_and_groups_as_desk(self):
		for args in (
			{"fields": ["`tabDocType`.`name`", "`tabDocField`.`fieldname` as 'DocField:fieldname'"]},
			{
				"fields": ["`tabDocType`.`module`"],
				"group_by": "`tabDocType`.`module`",
				"aggregate_function": "count",
				"aggregate_on_doctype": "DocType",
				"aggregate_on_field": "name",
			},
		):
			with self.subTest(args=args):
				params = {"doctype": "DocType", "filters": [["DocType", "istable", "=", 0]], **args}
				with patch.object(frappe.local, "form_dict", frappe._dict(params, page_length=1001)):
					rows = reportview.get()["values"]
				with patch.object(frappe.local, "form_dict", frappe._dict(params, limit=1001)):
					self.assertEqual(count_report_rows(), len(rows))

	def test_bulk_log_pages_distinct_dates_and_applies_the_date_filter(self):
		# Virtual records use the date as the document name. Multiple details for
		# the same day must count once and never appear again on the next page.
		controller = get_controller("Bulk Transaction Log")
		days = [date(2099, 1, 1) + timedelta(days=i) for i in range(25)]
		detail = frappe.qb.DocType("Bulk Transaction Log Detail")
		query = frappe.qb.into(detail).columns(detail.name, detail.date)
		for day in [*days, days[-1]]:
			query = query.insert(frappe.generate_hash(length=12), day)
		query.run()
		args = {"filters": [], "page_length": 20, "start": 0}
		first = [row.name for row in controller.get_list(args)]
		second = [row.name for row in controller.get_list({**args, "start": 20})]
		self.assertEqual(first, days[::-1][:20])
		self.assertEqual(second[:5], days[::-1][20:])
		self.assertFalse(set(first).intersection(second))
		only = {"filters": [["Bulk Transaction Log", "date", "=", days[-1]]]}
		self.assertEqual(controller.get_count(only), 1)
		self.assertEqual(controller.get_list(only)[0].log_entries, 2)

	def test_overview_can_page_beyond_101_rows_from_one_source(self):
		config = {
			"doctype": "DocType",
			"category": "Test",
			"label": "DocType",
			"date": "creation",
			"status": "docstatus",
			"summary": "name",
		}
		with (
			patch.object(overview, "FORM_REGISTRY", [config]),
			patch.object(overview, "_business_duration", return_value={}),
		):
			expected = frappe.get_list("DocType", pluck="name", order_by="modified desc, name desc", limit=0)
			first = overview.get_business_form_overview(page_size=500)
			second = overview.get_business_form_overview(page=2, page_size=500)
			config["label"] = '单据,"表"\n明细'
			with patch.object(frappe.local, "response", frappe._dict()):
				download = overview.export_business_form_overview(filters={"category": "Test"})
				rows = list(csv.reader(StringIO(download.get_data().decode("utf-8-sig"))))
		self.assertGreater(len(expected), 500)
		self.assertEqual([row.name for row in first["rows"]], expected[:500])
		self.assertEqual(second["rows"][0].name, expected[500])
		self.assertEqual(first["total"], second["total"])
		self.assertEqual([r[5] for r in rows[1:]], expected)
		self.assertTrue(all(r[4] == config["label"] for r in rows[1:]))

	def test_overview_export_respects_role_source_and_text_filters(self):
		base = {"date": "creation", "status": "docstatus", "summary": "name"}
		registry = [
			{**base, "doctype": "DocType", "category": "Test", "label": "DocType"},
			{**base, "doctype": "Item", "category": "财务", "label": "Protected"},
		]
		with (
			patch.object(overview, "FORM_REGISTRY", registry),
			patch.object(overview, "_can_see_finance", return_value=False),
			patch.object(overview, "_business_duration", return_value={}),
			patch.object(frappe.local, "response", frappe._dict()),
		):
			filters = {"text": "Sales Order"}
			download = overview.export_business_form_overview(filters)
			rows = list(csv.reader(StringIO(download.get_data().decode("utf-8-sig"))))[1:]
			self.assertTrue(rows)
			self.assertTrue(all(row[3] == "Test" and "Sales Order" in row[5] for row in rows))
			self.assertEqual(
				[row[5] for row in rows],
				[row.name for row in overview.get_business_form_overview(filters, page_size=500)["rows"]],
			)
		user = frappe.session.user
		try:
			frappe.set_user("Guest")
			with self.assertRaises(frappe.PermissionError):
				overview.export_business_form_overview()
		finally:
			frappe.set_user(user)

	def test_report_count_observes_read_permission(self):
		user = frappe.session.user
		try:
			frappe.set_user("Guest")
			with patch.object(frappe.local, "form_dict", frappe._dict(doctype="User", fields=["name"])):
				with self.assertRaises(frappe.PermissionError):
					count_report_rows()
		finally:
			frappe.set_user(user)
