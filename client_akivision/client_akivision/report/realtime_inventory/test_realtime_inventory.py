from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, nowdate

from client_akivision.client_akivision.report.realtime_inventory import realtime_inventory as report
from client_akivision.utils import access_policy_inventory


class TestRealtimeInventory(IntegrationTestCase):
	def test_zero_finished_goods_adds_planned_qty_without_changing_ledger_balance(self):
		today = nowdate()
		filters = frappe._dict(company="one", item_group="成品", to_date=today, show_zero_finished_goods=1)
		stock = frappe._dict(
			item_code="stocked", warehouse="fg", item_group="成品", item_name="Stocked",
			opening_qty=4, bal_qty=4, bal_val=80,
		)
		bins = [
			frappe._dict(item_code="stocked", warehouse="fg", actual_qty=4, planned_qty=2),
			frappe._dict(item_code="pending", warehouse="fg", actual_qty=0, planned_qty=10),
			frappe._dict(item_code="late-receipt", warehouse="fg", actual_qty=5, planned_qty=3),
		]
		with (
			patch.object(access_policy_inventory.policy, "enabled", return_value=False),
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(report, "visible_warehouse_names", return_value={"fg"}),
			patch.object(report, "visible_item_groups", return_value=["成品"]),
			patch.object(report, "execute_stock_balance", return_value=([], [stock])) as balance,
			patch.object(report, "get_purchase_in_transit", return_value={}),
			patch.object(report, "unassigned_purchase", return_value=({}, {})),
			patch.object(report, "get_historical_locations", return_value={}),
			patch.object(report, "get_finished_goods_bins", return_value=bins) as finished_bins,
			patch.object(frappe, "get_list", return_value=[
				frappe._dict(name=row.item_code, item_group="成品", item_name=row.item_code) for row in bins
			]),
		):
			columns, rows = report.execute(filters)
			self.assertIn("planned_qty", {column["fieldname"] for column in columns})
			self.assertEqual(
				[(row.item_code, row.actual_qty, row.planned_qty) for row in rows],
				[("late-receipt", 0, 3), ("pending", 0, 10), ("stocked", 4, 2)],
			)
			self.assertEqual(balance.call_args.args[0].include_zero_stock_items, 1)

			filters.to_date = add_days(today, -1)
			columns, rows = report.execute(filters)
			self.assertNotIn("planned_qty", {column["fieldname"] for column in columns})
			self.assertEqual([(row.item_code, row.actual_qty) for row in rows], [("stocked", 4)])
			self.assertEqual(balance.call_args.args[0].include_zero_stock_items, 0)
			finished_bins.assert_called_once_with({"fg"}, ["成品"])

	def test_scoped_zero_finished_goods_keeps_readable_item_and_warehouse_scope(self):
		items = [frappe._dict(name="pending", item_name="Pending", stock_uom="Nos")]
		bins = [
			frappe._dict(item_code="pending", warehouse="visible", actual_qty=5, planned_qty=10),
			frappe._dict(item_code="hidden", warehouse="visible", actual_qty=0, planned_qty=20),
		]
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(access_policy_inventory, "visible_warehouse_names", return_value={"visible"}),
			patch.object(access_policy_inventory, "get_finished_goods_bins", return_value=bins) as finished_bins,
			patch.object(frappe, "get_list", return_value=items),
			patch.object(frappe.db, "sql", return_value=[]),
			patch.object(report, "unassigned_purchase", return_value=({"hidden": 3}, {"hidden": 8})),
		):
			columns, rows = access_policy_inventory.execute(frappe._dict(
				company="one", to_date=nowdate(), show_zero_finished_goods=1,
			))
		self.assertEqual([(row["item_code"], row["actual_qty"], row["planned_qty"]) for row in rows],
			[("pending", 0, 10)])
		self.assertNotIn("stock_value", {column["fieldname"] for column in columns})
		finished_bins.assert_called_once_with({"visible"}, None)

	def test_historical_locations_and_purchase_units_use_the_report_scope(self):
		key = uuid4().hex[:12]
		item = f"item-{key}"
		group = f"group-{key}"
		frappe.get_doc({"doctype": "Item", "name": item, "item_code": item, "item_name": item,
			"item_group": group, "stock_uom": "Nos"}).db_insert()
		for i, (company, warehouse, posting_date) in enumerate([
			("one", "inside", "2020-01-01"), ("two", "inside", "2020-01-01"),
			("two", "foreign", "2020-01-01"), ("one", "outside", "2020-01-01"),
			("one", "recent", "2020-02-10"),
		]):
			frappe.get_doc({"doctype": "Stock Ledger Entry", "name": f"{key}-s{i}", "company": company,
				"warehouse": warehouse, "item_code": item, "posting_date": posting_date, "actual_qty": 4,
				"is_cancelled": 0}).db_insert()
			po = frappe.get_doc({"doctype": "Purchase Order", "name": f"{key}-p{i}", "company": company,
				"status": "To Receive", "transaction_date": posting_date, "docstatus": 1})
			po.db_insert()
			line = frappe.get_doc({"doctype": "Purchase Order Item", "parent": po.name, "parenttype": "Purchase Order",
				"parentfield": "items", "item_code": item, "warehouse": warehouse,
				"qty": 2, "received_qty": 2, "stock_qty": 24, "conversion_factor": 12})
			line.db_insert()
			if i == 0:
				order_line = line.name

		for number, (doctype, date, qty, factor) in enumerate([
			("Purchase Receipt", "2020-02-03", 1, 12),
			("Purchase Invoice", "2020-02-10", 6, 1),
			("Purchase Receipt", "2020-02-15", -3, 1),
		]):
			doc = frappe.get_doc({"doctype": doctype, "name": f"{key}-receipt-{number}", "posting_date": date,
				"company": "one", "docstatus": 1, "is_return": int(qty < 0)})
			if doctype == "Purchase Invoice":
				doc.update_stock = 1
			doc.db_insert()
			link = "purchase_order_item" if doctype == "Purchase Receipt" else "po_detail"
			frappe.get_doc({"doctype": doctype + " Item", "parent": doc.name, "parenttype": doctype,
				"parentfield": "items", "item_code": item, "received_qty": qty, "conversion_factor": factor,
				link: order_line}).db_insert()

		warehouses = {"inside", "foreign", "recent"}
		self.assertEqual(report.get_historical_locations("one", "2020-02-01", warehouses, {item}), {item: "inside"})
		self.assertEqual(report.get_purchase_in_transit("one", "2020-02-01", warehouses, [group]), {item: 24})
		self.assertEqual(report.get_purchase_in_transit("one", "2020-02-03", warehouses, [group]), {item: 12})
		self.assertEqual(report.get_purchase_in_transit("one", "2020-02-10", {"inside"}, [group]), {item: 6})
		self.assertEqual(report.get_purchase_in_transit("one", "2020-02-15", {"inside"}, [group]), {item: 9})
		self.assertEqual(report.get_purchase_in_transit("one", "2020-02-01", warehouses, ["other"]), {})
		rows = report.summarize_by_item([], "2020-01-01", "2020-02-01", {item: 12})
		self.assertEqual([(r.item_name, r.item_group, r.in_transit_qty) for r in rows], [(item, group, 12)])
		with patch.object(frappe, "get_list", return_value=[]):
			self.assertEqual(report.summarize_by_item([], None, None, {item: 12}), [])
		warehouse_rows = [frappe._dict(name="parent", lft=2, rgt=9, is_group=1),
			frappe._dict(name="inside", lft=3, rgt=4, is_group=0)]
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(frappe, "get_list", side_effect=[warehouse_rows,
				[frappe._dict(name=item, item_name=item, stock_uom="Nos")]]),
		):
			_, restricted = access_policy_inventory.execute(
				frappe._dict(company="one", warehouse="parent", to_date="2020-02-01"))
		self.assertEqual([(row["warehouse"], row["actual_qty"]) for row in restricted], [("inside", 4)])

	def test_group_warehouse_only_returns_visible_leaves(self):
		rows = [frappe._dict(name=name, lft=lft, rgt=rgt, is_group=group)
			for name, lft, rgt, group in [("parent", 2, 9, 1), ("child", 3, 4, 0), ("outside", 10, 11, 0)]]
		with patch.object(frappe, "get_list", return_value=rows):
			self.assertEqual(report.visible_warehouse_names("one", "parent"), {"child"})
			with self.assertRaises(frappe.PermissionError):
				report.visible_warehouse_names("one", "hidden")
