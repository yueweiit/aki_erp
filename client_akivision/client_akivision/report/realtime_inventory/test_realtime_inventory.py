from contextlib import contextmanager
from unittest.mock import Mock, patch
from uuid import uuid4

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, nowdate

from client_akivision.client_akivision.report.realtime_inventory import realtime_inventory as report
from client_akivision.utils import access_policy_inventory


@contextmanager
def inventory_lists(**options):
	# Frappe also loads permissions via get_all -> get_list on a cold metadata cache.
	original = frappe.get_list
	visible = Mock(**options)

	def get_list(doctype, *args, **kwargs):
		fetch = visible if doctype in {"Item", "Warehouse"} else original
		return fetch(doctype, *args, **kwargs)

	with patch.object(frappe, "get_list", get_list):
		yield visible


class TestRealtimeInventory(IntegrationTestCase):
	def test_total_is_additive_only_and_amount_guard_keeps_column_alignment(self):
		from frappe.desk.query_report import add_total_row
		from werkzeug.wrappers import Response
		from client_akivision.utils import amount_guard

		for include_values in (True, False):
			columns = report.get_columns(include_values=include_values)
			columns.extend(report.purchase_columns(nowdate(), include_transit=False))
			keys = [c["fieldname"] for c in columns]
			rows = [
				frappe._dict(item_code="A", actual_qty=2, pending_purchase_qty=3),
				frappe._dict(item_code="A", actual_qty=8, pending_purchase_qty=4),
			]
			if include_values:
				rows[0].update(valuation_rate=10, stock_value=20)
				rows[1].update(valuation_rate=20, stock_value=160)
			result = add_total_row(rows, columns)
			if include_values:
				self.assertEqual(result[-1][keys.index("valuation_rate")], "")
				self.assertEqual(result[-1][keys.index("stock_value")], 180)
				self.assertTrue(columns[keys.index("valuation_rate")]["disable_total"])
			payload = {"message": {"result": result, "columns": columns, "add_total_row": 1}}
			response = Response(frappe.as_json(payload), mimetype="application/json")
			with patch.dict(frappe.flags, {"aki_amount_route": amount_guard.STOCK_REPORT}):
				amount_guard.after_request(response)
			self.assertEqual(response.status_code, 200)
			data = response.get_json()["message"]
			visible = [col["fieldname"] for col in data["columns"]]
			self.assertFalse(set(visible) & {"valuation_rate", "stock_value"})
			self.assertFalse(set(data["result"][0]) & {"valuation_rate", "stock_value"})
			self.assertEqual(len(visible), len(data["result"][-1]))
			self.assertEqual(data["result"][-1][visible.index("actual_qty")], 10)
			self.assertEqual(data["result"][-1][visible.index("pending_purchase_qty")], 7)
			self.assertEqual(data["add_total_row"], 1)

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
			patch.object(report, "inventory_locations", return_value={}),
			patch.object(report, "visible_item_groups", return_value=["成品"]),
			patch.object(report, "execute_stock_balance", return_value=([], [stock])) as balance,
			patch.object(report, "get_purchase_in_transit", return_value={}),
			patch.object(report, "unassigned_purchase", return_value=({}, {})),
			patch.object(report, "get_historical_locations", return_value={}),
			patch.object(report, "get_finished_goods_bins", return_value=bins) as finished_bins,
			inventory_lists(return_value=[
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
			# Retain movement rows whose closing quantity reached zero, even on historical dates.
			self.assertEqual(balance.call_args.args[0].include_zero_stock_items, 1)
			finished_bins.assert_called_once_with({"fg"}, ["成品"])

	def test_scoped_zero_finished_goods_keeps_readable_item_and_warehouse_scope(self):
		items = [frappe._dict(name="pending", item_name="Pending", stock_uom="Nos")]
		bins = [
			frappe._dict(item_code="pending", warehouse="visible", actual_qty=5, planned_qty=10),
			frappe._dict(item_code="hidden", warehouse="visible", actual_qty=0, planned_qty=20),
		]
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(report, "visible_warehouse_names", return_value={"visible"}),
			patch.object(report, "get_finished_goods_bins", return_value=bins) as finished_bins,
			inventory_lists(return_value=items),
			patch.object(report, "execute_stock_balance", return_value=([], [])),
			patch.object(report, "get_purchase_in_transit", return_value={}),
			patch.object(report, "get_historical_locations", return_value={}),
			patch.object(report, "inventory_locations", return_value={}),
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
		self.assertEqual(report.get_purchase_in_transit("one", "2020-02-03", warehouses, [group],
			by_position=True, item_codes=(item,)), {(item, "inside"): 12})
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(report, "visible_warehouse_names", return_value={"inside"}),
			patch.object(report, "inventory_locations", return_value={}),
			patch.object(report, "execute_stock_balance", return_value=([], [])),
			inventory_lists(return_value=[
				frappe._dict(name=item, item_name=item, item_group=group, stock_uom="Nos")
			]) as visible,
		):
			filters = frappe._dict(company="one", warehouse="inside", to_date="2020-02-03")
			_, rows = report.execute(filters)
			self.assertEqual([(r.item_name, r.item_group, r.in_transit_qty) for r in rows], [(item, group, 12)])
			visible.return_value = []
			self.assertEqual(report.execute(filters)[1], [])
		warehouse_rows = [frappe._dict(name="parent", lft=2, rgt=9, is_group=1),
			frappe._dict(name="inside", lft=3, rgt=4, is_group=0)]
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(report, "inventory_locations", return_value={}),
			patch.object(report, "execute_stock_balance", return_value=([], [
				frappe._dict(warehouse=wh, item_code=item, bal_qty=4) for wh in ("inside", "outside")
			])) as balance,
			inventory_lists(side_effect=[warehouse_rows,
				[frappe._dict(name=item, item_name=item, stock_uom="Nos")]]),
		):
			_, restricted = access_policy_inventory.execute(
				frappe._dict(company="one", warehouse="parent", to_date="2020-02-01"))
		self.assertEqual(balance.call_args.args[0].warehouse, ["inside"])
		self.assertEqual([(row["warehouse"], row["actual_qty"]) for row in restricted], [("inside", 4)])

	def test_group_warehouse_only_returns_visible_leaves(self):
		rows = [frappe._dict(name=name, lft=lft, rgt=rgt, is_group=group)
			for name, lft, rgt, group in [("parent", 2, 9, 1), ("child", 3, 4, 0), ("outside", 10, 11, 0)]]
		with inventory_lists(return_value=rows):
			self.assertEqual(report.visible_warehouse_names("one", "parent"), {"child"})
			with self.assertRaises(frappe.PermissionError):
				report.visible_warehouse_names("one", "hidden")

	def test_locations_do_not_duplicate_unassigned_quantities_or_disclose_values(self):
		items = {"A": frappe._dict(item_name="Lens", stock_uom="Nos", custom_version="V1", custom_applicable_model="M")}
		filters = frappe._dict(company="one", item_code=["A"], to_date=nowdate())
		ledger = [frappe._dict(item_code="A", warehouse=wh, bal_qty=qty, bal_val=qty * 15,
			opening_qty=5, in_qty=3, out_qty=8 - qty) for wh, qty in (("L1", 2), ("L2", 7), ("hidden", 3))]
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(report, "visible_warehouse_names", return_value={"L1", "L2"}),
			patch.object(report, "_item_scope", return_value=items),
			patch.object(report, "inventory_locations", return_value={"L1": ("FG", "Slot A", "Finished")}),
			patch.object(report, "execute_stock_balance", return_value=([], ledger)) as balance,
			patch.object(report, "get_purchase_in_transit", side_effect=lambda *a, **kw: {("A", "L2"): 3}),
			patch.object(report, "unassigned_purchase", return_value=({"A": 8}, {"A": 4})),
			patch.object(report, "get_historical_locations", return_value={}),
		):
			for granted in (False, True):
				with patch.object(report.policy, "can_view_inventory_value", return_value=granted):
					columns, rows = report.execute(filters)
				self.assertEqual(balance.call_args.args[0].warehouse, ["L1", "L2"])
				self.assertEqual(balance.call_args.args[0].item_code, ["A"])
				self.assertTrue(balance.call_args.args[0].warehouse_leaves_only)
				self.assertEqual(sum(row.actual_qty for row in rows), 9)
				self.assertEqual(sum(row.in_transit_qty for row in rows), 7)
				self.assertEqual(sum(row.pending_purchase_qty for row in rows), 8)
				self.assertEqual([(row.warehouse, row.in_transit_qty) for row in rows], [(None, 4), ("L1", 0), ("L2", 3)])
				self.assertEqual((rows[1].warehouses, rows[1].new_location), ("Finished", "Slot A"))
				self.assertEqual(rows[1].theoretical_qty, 2)
				self.assertEqual(rows[1].difference_qty, 0)
				for key in ("valuation_rate", "stock_value"):
					self.assertEqual(granted, key in {c["fieldname"] for c in columns})
					self.assertTrue(all((key in r) == granted for r in rows))
				if granted:
					self.assertEqual((rows[1].valuation_rate, rows[1].stock_value), (15, 30))
			filters.warehouse = "FG"
			columns, rows = report.execute(filters)
			self.assertEqual([row.warehouse for row in rows], ["L1", "L2"])
			self.assertNotIn("pending_purchase_qty", {c["fieldname"] for c in columns})
