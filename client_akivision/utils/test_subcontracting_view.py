import csv
from io import StringIO
from unittest import TestCase

import frappe

from client_akivision.utils import auto_draft_read, desk_data_export, fulfilment_tasks, subcontracting_view
from client_akivision.utils.auto_draft_rules import DRAFT_REVISION


class TestSubcontractingNavigation(TestCase):
	def test_sidebar_and_home_keep_only_the_inward_order_in_its_group(self):
		def link(target, label=None, child=1):
			return dict(type="Link", link_type="DocType", link_to=target, label=label or target, child=child)

		inward = [
			link("Sales Order"), link("Stock Entry", "Subcontracting Delivery"),
			link("Subcontracting Inward Order"), link("Item"),
		]
		outward = [link("Purchase Order"), link("Subcontracting Order"), link("Subcontracting Receipt")]
		sidebar = {"items": [
			link("Stock Entry"),
			dict(type="Section Break", label="来料加工订单"),
			*inward,
			dict(type="Section Break", label="Outward Order"),
			*outward,
		]}
		subcontracting_view.configure_sidebar(sidebar)
		items = [row for row in sidebar["items"] if row["type"] == "Link"]
		self.assertEqual(
			[row.get("aki_subcontracting_route") or row["link_to"] for row in items],
			[
				"/desk/stock-entry/view/list/subcontracting", "Subcontracting Inward Order",
				"/desk/purchase-order/view/list/subcontracting", "Subcontracting Order", "Subcontracting Receipt",
			],
		)
		self.assertEqual(items[2]["link_type"], "DocType")
		workspace = {"cards": {"items": [
			{"label": "Subcontracting Inward Order", "links": inward},
			{"label": "Subcontracting Outward Order", "links": outward},
		]}}
		subcontracting_view.configure_workspace(workspace)
		first, second = workspace["cards"]["items"]
		self.assertEqual([row["link_to"] for row in first["links"]], ["Subcontracting Inward Order"])
		self.assertEqual(second["links"][0]["aki_subcontracting_route"], "/desk/purchase-order/view/list/subcontracting")


class TestSubcontractingQueries(TestCase):
	def setUp(self):
		self.savepoint = "aki_subcontracting_test"
		frappe.db.savepoint(self.savepoint)
		self.addCleanup(frappe.db.rollback, save_point=self.savepoint)
		self.addCleanup(frappe.set_user, frappe.session.user)
		self.addCleanup(setattr, frappe.local, "form_dict", frappe.local.form_dict)
		response = frappe.local.response.copy()
		self.addCleanup(setattr, frappe.local, "response", response)
		frappe.set_user("Administrator")
		self.company = frappe.db.get_value("Company", {}, "name")
		self.prefix = "AKI-SC-" + frappe.generate_hash(length=8)

	def draft(self, doctype, suffix, **values):
		doc = frappe.get_doc(
			{"doctype": doctype, "name": f"{self.prefix}-{suffix}", "company": self.company,
				"docstatus": 0, DRAFT_REVISION: self.prefix, **values}
		)
		doc.db_insert()
		return doc.name

	def assert_scope(self, doctype, scoped, ordinary):
		filters = [[doctype, "name", "like", self.prefix + "%"]]
		frappe.local.form_dict = frappe._dict(doctype=doctype, fields=["name"], filters=filters)
		self.assertEqual({row[0] for row in subcontracting_view.get_list()["values"]}, scoped | ordinary)
		frappe.local.form_dict.aki_subcontracting = 1
		self.assertEqual({row[0] for row in subcontracting_view.get_list()["values"]}, scoped)
		self.assertEqual(subcontracting_view.get_count(), len(scoped))
		self.assertEqual(
			set(auto_draft_read.get_unread_auto_draft_names(doctype, list(scoped | ordinary), aki_subcontracting=1)),
			scoped,
		)

	def test_purchase_list_count_task_and_export_use_the_same_scope(self):
		doctype = "Purchase Order"
		scoped = self.draft(doctype, "subcontract", is_subcontracted=1, status="Draft")
		normal = self.draft(doctype, "normal", is_subcontracted=0, status="Draft")
		self.assert_scope(doctype, {scoped}, {normal})
		tasks = fulfilment_tasks.get_list_steps(
			doctype, "actionable", company=self.company, query=self.prefix, aki_subcontracting=1
		)["tasks"]
		self.assertEqual([task["name"] for task in tasks], [scoped])
		desk_data_export.download_desk_export(
			doctype, {doctype: ["name"]}, scope="selected", names=[scoped, normal],
			file_type="CSV", aki_subcontracting=1,
		)
		content = frappe.response.result
		self.assertEqual([row[0] for row in list(csv.reader(StringIO(content)))[1:] if row], [scoped])

	def test_stock_movements_include_inward_production_and_supplier_returns(self):
		doctype = "Stock Entry"
		old_order = self.draft("Purchase Order", "old", is_subcontracted=1)
		direct_order = self.draft("Purchase Order", "direct", is_subcontracted=0)
		inward_work = self.draft("Work Order", "inward-work", subcontracting_inward_order="SC-IN")
		ordinary_work = self.draft("Work Order", "ordinary-work")
		other_company_work = self.draft(
			"Work Order", "other-company-work", company=self.prefix + "-other", subcontracting_inward_order="SC-IN"
		)
		scoped = {self.draft(doctype, f"purpose-{index}", purpose=purpose)
			for index, purpose in enumerate(subcontracting_view.STOCK_PURPOSES)}
		scoped.update({
			self.draft(doctype, "made", purpose="Manufacture", subcontracting_inward_order="SC-IN"),
			self.draft(doctype, "job-card-receipt", purpose="Manufacture", work_order=inward_work),
			self.draft(doctype, "inward-consumption", purpose="Material Consumption for Manufacture", work_order=inward_work),
			self.draft(doctype, "return-sco", purpose="Material Transfer", is_return=1, subcontracting_order="SCO"),
			self.draft(doctype, "return-po", purpose="Material Transfer", is_return=1, purchase_order=old_order),
		})
		ordinary = {
			self.draft(doctype, "transfer", purpose="Material Transfer", subcontracting_order="SCO"),
			self.draft(doctype, "return-direct", purpose="Material Transfer", is_return=1, purchase_order=direct_order),
			self.draft(doctype, "production", purpose="Manufacture"),
			self.draft(doctype, "ordinary-consumption", purpose="Material Consumption for Manufacture", work_order=ordinary_work),
			self.draft(
				doctype, "wrong-company-consumption",
				purpose="Material Consumption for Manufacture", work_order=other_company_work,
			),
		}
		self.assert_scope(doctype, scoped, ordinary)
		desk_data_export.download_desk_export(
			doctype, {doctype: ["name"]}, scope="filtered", filters=[[doctype, "name", "like", self.prefix + "%"]],
			file_type="CSV", aki_subcontracting=1,
		)
		rows = list(csv.reader(StringIO(frappe.response.result)))
		self.assertEqual({row[0] for row in rows[1:] if row}, scoped)
