import json
from unittest import TestCase
from uuid import uuid4

import frappe
from frappe.desk.doctype.number_card.number_card import get_result
from frappe.utils import add_months, get_first_day, today


class TestDashboardCardFilters(TestCase):
	def setUp(self):
		self.prefix = f"AKI-KPI-{uuid4().hex}-"
		self.company = self.prefix + "Company"
		self.month = get_first_day(today())
		self.last_month = add_months(self.month, -1)
		frappe.db.savepoint("aki_kpi_filters")
		self.addCleanup(frappe.db.rollback, save_point="aki_kpi_filters")
		frappe.get_doc({
			"doctype": "Company", "name": self.company, "company_name": self.company,
			"abbr": self.prefix[8:13], "default_currency": "CNY",
		}).db_insert()

	def record(self, dt, suffix, **values):
		name = self.prefix + suffix
		frappe.get_doc({"doctype": dt, "name": name, "company": self.company, **values}).db_insert()
		return name

	def assert_card(self, name, expected):
		card = frappe.get_doc("Number Card", name)
		dt = card.document_type
		filters = json.loads(card.filters_json)
		self.assertEqual([f[:3] for f in json.loads(card.dynamic_filters_json)], [[dt, "company", "="]])
		filters.append([dt, "company", "=", self.company])
		self.assertEqual(set(frappe.get_list(dt, filters=filters, pluck="name", limit=0)), expected)
		self.assertEqual(get_result(card.as_json(), json.dumps(filters)), len(expected))

	def test_manufacturing_actual_finish_and_running_job_cards(self):
		finished = self.record("Work Order", "finished", status="Completed", docstatus=1,
			creation=self.last_month, actual_end_date=self.month)
		self.record("Work Order", "earlier", status="Completed", docstatus=1,
			creation=self.last_month, actual_end_date=self.last_month)
		self.record("Work Order", "missing-date", status="Completed", docstatus=1, creation=self.month)
		self.assert_card("Monthly Completed Work Order", {finished})

		running = {self.record("Job Card", f"running-{ds}", status="Work In Progress", docstatus=ds)
			for ds in (0, 1)}
		for status, ds in (("Open", 0), ("On Hold", 0), ("Completed", 1), ("Cancelled", 2)):
			self.record("Job Card", status, status=status, docstatus=ds)
		self.assert_card("Ongoing Job Card", running)

	def test_opportunity_creation_month_and_open_statuses(self):
		converted = self.record("Opportunity", "converted", status="Converted", creation=self.last_month)
		self.record("Opportunity", "older", status="Converted", creation=add_months(self.month, -2))
		self.record("Opportunity", "this-month", status="Converted", creation=self.month)
		active = {self.record("Opportunity", status, status=status, creation=self.last_month)
			for status in ("Open", "Quotation", "Replied")}
		for status in ("Lost", "Closed"):
			self.record("Opportunity", status, status=status, creation=self.last_month)
		self.assert_card("Won Opportunity (Last 1 Month)", {converted})
		self.assert_card("Open Opportunity", active)
