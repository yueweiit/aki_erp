from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.desk import reportview
from frappe.desk.search import search_link

from custom_filters.custom_filters import warehouse

WAREHOUSE_SEARCH = "custom_filters.custom_filters.warehouse.search_inventory_warehouses"


class TestInventoryDetailWarehouse(TestCase):
	def setUp(self):
		self.addCleanup(frappe.set_user, frappe.session.user)
		frappe.set_user("Administrator")
		self.tag = frappe.generate_hash(length=8)
		save_point = f"inventory_detail_{self.tag}"
		frappe.db.savepoint(save_point)
		self.addCleanup(frappe.db.rollback, save_point=save_point)
		self.company = f"Inventory detail {self.tag}"
		frappe.get_doc(
			doctype="Company", name=self.company, company_name=self.company, abbr=self.tag[:5]
		).db_insert()

	def make_warehouse(self, label, parent=None, *, group=False):
		return (
			frappe.get_doc(
				doctype="Warehouse",
				warehouse_name=label,
				company=self.company,
				parent_warehouse=parent,
				is_group=int(group),
			)
			.insert()
			.name
		)

	def make_bin(self, label, stock_warehouse, qty=1):
		name = f"{self.tag}-{label}"
		frappe.get_doc(
			doctype="Bin",
			name=name,
			item_code=f"ITEM-{self.tag}",
			company=self.company,
			warehouse=stock_warehouse,
			actual_qty=qty,
		).db_insert()
		return name

	def make_stock_user(self):
		user = frappe.get_doc(
			doctype="User",
			email=f"inventory-{self.tag}@example.invalid",
			first_name="Inventory check",
			user_type="System User",
			send_welcome_email=0,
			roles=[{"role": "Stock User"}],
		).insert()
		self.addCleanup(frappe.clear_cache, user=user.name)
		return user.name

	def list_rows(
		self,
		*,
		method=warehouse.get_inventory_detail_rows,
		sort_by="name",
		order="asc",
		start=0,
		length=20,
		group_by=None,
	):
		params = frappe._dict(
			doctype="Bin",
			fields=["name", "warehouse", "actual_qty"],
			filters=[["Bin", "company", "=", self.company]],
			order_by=f"`tabBin`.`{sort_by}` {order}, `tabBin`.`name` {order}",
			with_comment_count=1,
			group_by=group_by,
			start=start,
			page_length=length,
		)
		with patch.object(frappe.local, "form_dict", params, create=True):
			result = method()
		if not result:
			return []
		return [frappe._dict(zip(result["keys"], values, strict=True)) for values in result["values"]]

	def test_warehouse_and_location_for_nested_independent_and_direct_stock(self):
		root = self.make_warehouse(frappe._("All Warehouses", lang="zh"), group=True)
		finished = self.make_warehouse("Finished Goods", root, group=True)
		section = self.make_warehouse("Zone A", finished, group=True)
		location = self.make_warehouse("A01", section)
		standalone = self.make_warehouse("Assembly", group=True)
		standalone_location = self.make_warehouse("B01", standalone)
		direct = self.make_warehouse("Returns", root)
		self.make_bin("A", location, 11)
		self.make_bin("B", standalone_location, 8)
		self.make_bin("C", direct, 15)

		rows = self.list_rows()
		self.assertEqual(
			[(r.inventory_warehouse_group, r.inventory_stock_location, r.inventory_warehouse_label) for r in rows],
			[(finished, "A01", "Finished Goods"), (standalone, "B01", "Assembly"), (None, None, "Returns")],
		)
		native = self.list_rows(method=reportview.get)
		self.assertEqual([{key: row[key] for key in native[0]} for row in rows], native)

	def test_stock_location_requires_warehouse_read_permission(self):
		root = self.make_warehouse("Finished Goods", group=True)
		self.make_bin("A", self.make_warehouse("A01", root))
		native = self.list_rows(method=reportview.get, sort_by="warehouse")
		has_permission = frappe.has_permission

		def restrict_warehouse(doctype, *args, **kwargs):
			return doctype != "Warehouse" and has_permission(doctype, *args, **kwargs)

		with patch.object(frappe, "has_permission", side_effect=restrict_warehouse):
			self.assertEqual(self.list_rows(sort_by="warehouse"), native)

	def test_restricted_stock_location_stays_visible_in_both_orders(self):
		root = self.make_warehouse("All Warehouses", group=True)
		group = self.make_warehouse("Finished Goods", root, group=True)
		section = self.make_warehouse("Zone A", group, group=True)
		allowed_location = self.make_warehouse("A01", section)
		other_location = self.make_warehouse("A02", section)
		allowed_bin = self.make_bin("A", allowed_location, 11)
		self.make_bin("B", other_location)
		user = self.make_stock_user()
		frappe.get_doc(
			doctype="User Permission",
			user=user,
			allow="Warehouse",
			for_value=allowed_location,
			apply_to_all_doctypes=1,
		).insert()
		frappe.set_user(user)
		self.assertEqual(
			frappe.get_list(
				"Warehouse", filters={"name": ["in", [group, section, allowed_location]]}, pluck="name"
			),
			[allowed_location],
		)
		for sort_by in ("name", "warehouse"):
			with self.subTest(sort_by=sort_by):
				rows = self.list_rows(sort_by=sort_by)
				self.assertEqual([row.name for row in rows], [allowed_bin])
				self.assertEqual(rows[0].actual_qty, 11)
				self.assertEqual(rows[0].inventory_stock_location, "A01")
				self.assertIsNone(rows[0].inventory_warehouse_group)
				self.assertIsNone(rows[0].inventory_warehouse_label)
		self.assertFalse(
			warehouse.search_inventory_warehouses(
				"Warehouse", "Finished Goods", "name", 0, 10, {"company": self.company}
			)
		)

	def test_warehouse_sort_uses_displayed_name_before_paging(self):
		first = self.make_warehouse("Y group", group=True)
		second = self.make_warehouse("X group", group=True)
		root = self.make_warehouse("All Warehouses", group=True)
		direct = self.make_warehouse("A direct", root)
		first_bin = self.make_bin("A", self.make_warehouse("Y01", first))
		second_bin = self.make_bin("B", self.make_warehouse("Z01", first))
		third_bin = self.make_bin("C", self.make_warehouse("A01", second))
		direct_bin = self.make_bin("D", direct)
		for name, label in ((first, "A Warehouse"), (second, "B Warehouse"), (direct, "C Warehouse")):
			doc = frappe.get_doc("Warehouse", name)
			doc.warehouse_name = label
			doc.save()

		for order, expected in (
			("asc", [first_bin, second_bin, third_bin, direct_bin]),
			("desc", [direct_bin, third_bin, second_bin, first_bin]),
		):
			with self.subTest(order=order):
				rows = [
					self.list_rows(sort_by="warehouse", order=order, start=start, length=1)[0]
					for start in range(4)
				]
				self.assertEqual([row.name for row in rows], expected)
				self.assertEqual([row._comment_count for row in rows], [0, 0, 0, 0])
				self.assertEqual(self.list_rows(sort_by="warehouse", order=order, start=4, length=1), [])

		grouped = self.list_rows(sort_by="warehouse", group_by="`tabBin`.`name`")
		self.assertEqual([row.name for row in grouped], [first_bin, second_bin, third_bin, direct_bin])

		for text in ("C Warehouse", "A direct"):
			with self.subTest(lookup=text):
				matches = warehouse.search_inventory_warehouses(
					"Warehouse", text, "name", 0, 10, {"company": self.company}
				)
				self.assertEqual([list(row) for row in matches], [[direct, "C Warehouse"]])

		same_label = frappe.get_doc("Warehouse", second)
		same_label.warehouse_name = "A Warehouse"
		same_label.save()
		self.assertEqual(self.list_rows(sort_by="warehouse", length=1)[0].name, third_bin)

	def test_warehouse_search_applies_both_bin_and_warehouse_user_permissions(self):
		allowed = self.make_warehouse("Allowed in inventory")
		bin_only = self.make_warehouse("Allowed only by Bin")
		warehouse_only = self.make_warehouse("Allowed only by Warehouse")
		user = self.make_stock_user()
		for applicable_for, permitted in (("Bin", (allowed, bin_only)), ("Warehouse", (allowed, warehouse_only))):
			for warehouse_id in permitted:
				frappe.get_doc(
					doctype="User Permission",
					user=user,
					allow="Warehouse",
					for_value=warehouse_id,
					apply_to_all_doctypes=0,
					applicable_for=applicable_for,
				).insert()

		frappe.set_user(user)
		matches = search_link(
			"Warehouse", "", query=WAREHOUSE_SEARCH, filters={"company": self.company}, reference_doctype="Bin"
		)
		self.assertEqual([match["value"] for match in matches], [allowed])

	def test_warehouse_search_ranks_exact_code_and_name_before_paging(self):
		self.make_warehouse("A Main Warehouse")
		self.make_warehouse("A Renamed Warehouse")
		target = self.make_warehouse("Main Warehouse")
		doc = frappe.get_doc("Warehouse", target)
		doc.warehouse_name = "Renamed Warehouse"
		doc.save()

		for term in (target, doc.warehouse_name):
			with self.subTest(term=term):
				matches = search_link(
					"Warehouse", term, query=WAREHOUSE_SEARCH, filters={"company": self.company}, page_length=1
				)
				self.assertEqual([match["value"] for match in matches], [target])

	def test_inventory_labels_do_not_expose_an_unreadable_warehouse_name(self):
		root = self.make_warehouse("All Warehouses", group=True)
		group = self.make_warehouse("Finished Goods", root, group=True)
		location = self.make_warehouse("A01", group)
		direct = self.make_warehouse("Returns", root)
		self.make_bin("A", location)
		self.make_bin("B", direct)
		can_display = warehouse._can_display_field

		def restrict_title(doctype, fieldname):
			return (doctype, fieldname) != ("Warehouse", "warehouse_name") and can_display(doctype, fieldname)

		with patch.object(warehouse, "_can_display_field", side_effect=restrict_title):
			rows = self.list_rows()
		self.assertEqual(
			[(r.inventory_warehouse_label, r.inventory_stock_location) for r in rows],
			[(group, location), (direct, None)],
		)
