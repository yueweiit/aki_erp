from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.utils import getdate

from erpnext.manufacturing.report.job_card_summary import job_card_summary
from erpnext.manufacturing.report.work_order_summary import work_order_summary
from erpnext.stock.report.stock_analytics.stock_analytics import get_period, get_period_columns


class TestManufacturingChartLabels(TestCase):
	def test_job_card_counts_include_month_boundaries_and_empty_months(self):
		filters = frappe._dict(from_date="2023-12-01", to_date="2024-02-29")
		rows = [
			frappe._dict(posting_date=d, status=s) for d, s in (
				("2023-12-01", "Open"), ("2023-12-31", "Completed"),
				("2024-02-01", "Work In Progress"), ("2024-02-29", "Completed"),
			)
		]
		for language in ("zh", "en"):
			with self.subTest(language=language), patch.object(frappe.local, "lang", language):
				series = job_card_summary.get_chart_data(rows, filters)["data"]["datasets"]
				self.assertEqual([s["values"] for s in series], [[1, 0, 1], [1, 0, 1]])

	def test_chart_and_table_share_the_readable_report_rows(self):
		filters = frappe._dict(from_date="2026-12-01", to_date="2026-12-31", charts_based_on="Status")
		rows = [frappe._dict(name=str(i), status="Completed", posting_date="2026-12-01") for i in range(26)]
		for report, dt in ((work_order_summary, "Work Order"), (job_card_summary, "Job Card")):
			with self.subTest(dt=dt):
				filters.age = 0
				with (
					patch.object(frappe, "get_list", return_value=rows) as parent_query,
					patch.object(frappe, "get_all", return_value=[]) as child_query,
				):
					fetched = report.get_data(filters)
				self.assertEqual(fetched, rows)
				self.assertEqual(parent_query.call_args.args, (dt,))
				self.assertEqual(parent_query.call_args.kwargs["limit"], 0)
				if dt == "Job Card":
					self.assertEqual(child_query.call_args.args, ("Job Card Time Log",))
					conditions = child_query.call_args.kwargs["filters"]
					self.assertEqual(conditions["parent"], ("in", [r.name for r in rows]))
					self.assertEqual((conditions["parenttype"], conditions["parentfield"]), ("Job Card", "time_logs"))
				else:
					child_query.assert_not_called()
				with (
					patch.object(report, "get_data", return_value=fetched),
					patch.object(report, "get_filtered_data", return_value=rows[:-1]) as report_filter,
				):
					columns, visible, _, chart = report.execute(filters)
				report_filter.assert_called_once_with(dt, columns, fetched, frappe.session.user)
				self.assertEqual(len(visible), 25)
				self.assertEqual(sum(sum(d["values"]) for d in chart["data"]["datasets"]), len(visible))

	def test_no_readable_job_cards_skips_time_logs(self):
		filters = frappe._dict(from_date="2026-12-01", to_date="2026-12-31")
		with patch.object(frappe, "get_list", return_value=[]), patch.object(frappe, "get_all") as child_query:
			rows = job_card_summary.get_data(filters)
			self.assertEqual(rows, [])
			child_query.assert_not_called()

	def test_translating_status_labels_preserves_the_work_order_counts(self):
		rows = [frappe._dict(status=s) for s in ("Completed", "Not Started", "Completed")]
		for language in ("zh", "en"):
			with self.subTest(language=language), patch.object(frappe.local, "lang", language):
				data = work_order_summary.get_chart_based_on_status(rows)["data"]
				counts = dict(zip(data["labels"], data["datasets"][0]["values"], strict=True))
				self.assertEqual(counts[frappe._("Completed")], 2)
				self.assertEqual(counts[frappe._("Not Started")], 1)
				self.assertEqual(sum(counts.values()), len(rows))

	def test_months_across_calendar_years_align_with_stock_column_keys(self):
		filters = frappe._dict(range="Monthly", from_date="2025-12-01", to_date="2026-01-31")
		for language, labels in (("zh", ["2025年12月", "2026年1月"]), ("en", ["Dec 2025", "Jan 2026"])):
			with self.subTest(language=language), patch.object(frappe.local, "lang", language):
				for report in (job_card_summary, work_order_summary):
					self.assertEqual(report.prepare_chart_data([], filters)[0], labels)
				columns = get_period_columns(filters)
				self.assertEqual([col["label"] for col in columns], labels)
				self.assertEqual(
					[col["fieldname"] for col in columns],
					[frappe.scrub(get_period(getdate(d), filters)) for d in ("2025-12-31", "2026-01-31")],
				)
