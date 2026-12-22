from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.tests.utils import FrappeTestCase

from client_akivision.utils.access_policy_output import download_product_table_template
from client_akivision.utils.item_categories import FINISHED_GOODS_ITEM_GROUP, product_table_filters
from client_akivision.utils.item_product_identity import (
	create_sales_product,
	update_sales_product,
	get_sales_products,
	get_sales_product_detail,
	ensure_sales_product_permissions,
	sales_item_has_permission,
	sales_item_query_conditions,
)
from client_akivision.utils.sales_product_field_permissions import ensure_schema


class TestSalesProductNativeList(FrappeTestCase):
	@patch("client_akivision.utils.access_policy.enabled", new=lambda: False)
	def test_sales_and_master_data_user_can_create_and_update_item_price(self):
		ensure_sales_product_permissions()
		user = "product-price-" + uuid4().hex[:12] + "@example.test"
		frappe.get_doc({"doctype": "User", "email": user, "first_name": "Product price",
			"send_welcome_email": 0, "roles": [{"role": "Sales User"}, {"role": "AKI Master Data Maintainer"}]}).insert(ignore_permissions=True)
		group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		uom = frappe.db.get_value("UOM", {}, "name")
		price_list = frappe.db.get_value("Price List", {"enabled": 1, "selling": 1, "buying": 0}, "name")
		if not price_list or not group or not uom:
			self.skipTest("Sales price list, item group and UOM are required")
		code = "TEST-EDIT-PRICE-" + uuid4().hex[:12]
		original_user = frappe.session.user
		try:
			frappe.set_user(user)
			create_sales_product(code, "Priced product", group, uom,
				custom_internal_model=code + "-internal", custom_external_model=code + "-external")
			args = dict(item_code=code, item_name="Priced product", item_group=group, stock_uom=uom)
			update_sales_product(**args, price_list=price_list, price=125)
			prices = frappe.get_all("Item Price", filters={"item_code": code, "price_list": price_list},
				fields=["name", "price_list_rate"])
			self.assertEqual(len(prices), 1)
			self.assertEqual(prices[0].price_list_rate, 125)
			update_sales_product(**args, price_list=price_list, price=150, price_name=prices[0].name)
			self.assertEqual(frappe.db.get_value("Item Price", prices[0].name, "price_list_rate"), 150)
			with self.assertRaises(frappe.ValidationError):
				update_sales_product(**args, price_list="invalid-price-list", price=200)
			self.assertEqual(frappe.db.get_value("Item Price", prices[0].name, "price_list_rate"), 150)
		finally:
			frappe.set_user(original_user)

	@patch("erpnext.stock.get_item_details.get_item_details")
	@patch("client_akivision.api.sales_product_item_details._sales_only_user", return_value=True)
	@patch("frappe.has_permission", return_value=True)
	def test_sales_order_item_details_preserve_price_and_quantity_only(self, has_permission, sales_only, native):
		from client_akivision.api.sales_product_item_details import get_item_details
		native.return_value = frappe._dict(rate=123, actual_qty=5, valuation_rate=30, last_purchase_rate=20, gross_profit=93)
		result = get_item_details({"doctype": "Sales Order", "item_code": "PRODUCT"})
		self.assertEqual(result["rate"], 123)
		self.assertEqual(result["actual_qty"], 5)
		self.assertNotIn("valuation_rate", result)
		self.assertNotIn("last_purchase_rate", result)
		self.assertNotIn("gross_profit", result)

	@patch("client_akivision.utils.access_policy.enabled", new=lambda: False)
	@patch("erpnext.stock.utils.get_stock_balance")
	@patch("client_akivision.api.sales_product_item_details._sales_only_user", return_value=True)
	@patch("frappe.has_permission", return_value=True)
	def test_sales_stock_balance_refuses_valuation(self, has_permission, sales_only, native):
		from client_akivision.api.sales_product_item_details import get_stock_balance
		with self.assertRaises(frappe.PermissionError):
			get_stock_balance("PRODUCT", "WAREHOUSE", with_valuation_rate=True)
		native.assert_not_called()
		native.return_value = 5
		self.assertEqual(get_stock_balance("PRODUCT", "WAREHOUSE"), 5)

	@patch("erpnext.stock.get_item_details.get_item_details")
	@patch("client_akivision.api.sales_product_item_details._sales_only_user", return_value=False)
	def test_other_roles_keep_original_item_details(self, sales_only, native):
		from client_akivision.api.sales_product_item_details import get_item_details
		native.return_value = frappe._dict(rate=123, valuation_rate=30)
		self.assertEqual(get_item_details({"doctype": "Purchase Order", "item_code": "PRODUCT"}), native.return_value)

	@patch("client_akivision.utils.access_policy.enabled", new=lambda: False)
	def test_sales_and_master_data_user_can_create_but_cannot_read_cost_fields(self):
		from frappe.model import get_permitted_fields
		ensure_sales_product_permissions()
		ensure_schema()
		user = "product-test-" + uuid4().hex[:12] + "@example.test"
		frappe.get_doc({"doctype": "User", "email": user, "first_name": "Product test",
			"send_welcome_email": 0, "roles": [{"role": "Sales User"}, {"role": "AKI Master Data Maintainer"}]}).insert(ignore_permissions=True)
		original_user = frappe.session.user
		group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		uom = frappe.db.get_value("UOM", {}, "name")
		price_list = frappe.db.get_value("Price List", {"enabled": 1, "selling": 1, "buying": 0}, "name")
		code = "TEST-REAL-SALES-" + uuid4().hex[:12]
		try:
			frappe.set_user(user)
			self.assertTrue(frappe.has_permission("Item", "create"))
			for doctype, fields in (("Item", ["valuation_rate", "last_purchase_rate"]), ("Bin", ["valuation_rate", "stock_value"]), ("Sales Order", ["custom_production_cost", "custom_gross_profit"])):
				permitted = get_permitted_fields(doctype, user=user)
				for field in fields:
					self.assertNotIn(field, permitted)
			created = create_sales_product(code, "Real role product", group, uom,
				custom_internal_model=code + "-internal", custom_external_model=code + "-external",
				price_list=price_list, price=123 if price_list else None,
				description="Detailed specification", image="/files/product-test.png")
			self.assertEqual(created["item_code"], code)
			self.assertEqual(frappe.db.get_value("Item", code, "description"), "Detailed specification")
			self.assertEqual(frappe.db.get_value("Item", code, "image"), "/files/product-test.png")
			if price_list:
				prices = frappe.get_list("Item Price", filters={"item_code": code}, fields=["price_list_rate"])
				self.assertEqual(len(prices), 1)
				self.assertEqual(prices[0].price_list_rate, 123)
			from client_akivision.client_akivision.api.item_list import get_item_list_stock_context
			stock = get_item_list_stock_context([code], include_zero_qty=1, view="sales_product")
			self.assertEqual(stock["items"][code]["stock_uom"], uom)
			self.assertEqual(stock["items"][code]["warehouses"], [])
			from client_akivision.api.sales_product_item_details import get_item_master_details, get_valuation_rate
			self.assertNotIn("valuation_rate", get_item_master_details(code))
			with self.assertRaises(frappe.PermissionError):
				get_valuation_rate(code, "unused")
		finally:
			frappe.set_user(original_user)

	def test_invalid_sales_price_does_not_leave_an_item(self):
		group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		uom = frappe.db.get_value("UOM", {}, "name")
		code = "TEST-INVALID-PRICE-" + uuid4().hex[:12]
		with self.assertRaises(frappe.ValidationError):
			create_sales_product(code, "Invalid price product", group, uom,
				custom_internal_model=code + "-internal", custom_external_model=code + "-external",
				price_list="invalid-price-list", price=-1)
		self.assertFalse(frappe.db.exists("Item", code))

	def test_new_product_is_the_same_item_in_both_lists(self):
		group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		uom = frappe.db.get_value("UOM", {}, "name")
		if not group or not uom:
			self.skipTest("Item Group and UOM fixtures are required")
		code = "TEST-SALES-PRODUCT-" + uuid4().hex[:12]
		created = create_sales_product(
			code, "Sales product test", group, uom,
			custom_internal_model=code + "-internal",
			custom_external_model=code + "-external",
		)
		self.assertEqual(created["item_code"], code)
		self.assertEqual(frappe.db.get_value("Item", code, "is_sales_item"), 1)
		self.assertEqual(frappe.db.get_value("Item", code, "has_serial_no"), 0)
		self.assertEqual(frappe.get_list("Item", filters={"name": code}, pluck="name"), [code])
		self.assertIn(code, [row.item_code for row in get_sales_products(search=code)])

	def test_new_product_can_enable_serial_tracking_with_or_without_a_series(self):
		group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		uom = frappe.db.get_value("UOM", {}, "name")
		if not group or not uom:
			self.skipTest("Item Group and UOM fixtures are required")
		frappe.db.set_single_value("Stock Settings", "enable_serial_and_batch_no_for_item", 1)

		for has_serial_no, series, expected_series in (
			(1, None, None),
			(1, "SAMPLE-QA-.#####", "SAMPLE-QA-.#####"),
			(0, "SAMPLE-QA-.#####", None),
		):
			with self.subTest(has_serial_no=has_serial_no, series=series):
				code = "TEST-SERIAL-PRODUCT-" + uuid4().hex[:12]
				create_sales_product(
					code, code, group, uom,
					custom_internal_model=code + "-internal",
					custom_external_model=code + "-external",
					has_serial_no=has_serial_no, serial_no_series=series,
				)
				item = frappe.get_doc("Item", code)
				self.assertEqual(item.has_serial_no, has_serial_no)
				self.assertEqual(item.serial_no_series or None, expected_series)

	def test_invalid_serial_settings_do_not_leave_a_product(self):
		group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		uom = frappe.db.get_value("UOM", {}, "name")
		if not group or not uom:
			self.skipTest("Item Group and UOM fixtures are required")

		for enabled, stock_item, series in ((0, 1, None), (1, 0, None), (1, 1, "SAMPLE#####"), (1, 1, "SN001")):
			with self.subTest(enabled=enabled, stock_item=stock_item, series=series):
				frappe.db.set_single_value("Stock Settings", "enable_serial_and_batch_no_for_item", enabled)
				code = "TEST-BAD-SERIAL-PRODUCT-" + uuid4().hex[:12]
				with self.assertRaises(frappe.ValidationError):
					create_sales_product(
						code, code, group, uom,
						custom_internal_model=code + "-internal",
						custom_external_model=code + "-external",
						is_stock_item=stock_item, has_serial_no=1, serial_no_series=series,
					)
				self.assertFalse(frappe.db.exists("Item", code))

	def test_native_item_save_checks_current_stock_settings_and_series(self):
		from frappe.client import save

		group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		uom = frappe.db.get_value("UOM", {}, "name")
		if not group or not uom:
			self.skipTest("Item Group and UOM fixtures are required")
		code = "TEST-NATIVE-SERIAL-" + uuid4().hex[:12]
		values = {
			"doctype": "Item", "item_code": code, "item_name": code, "item_group": group,
			"stock_uom": uom, "is_stock_item": 1, "has_serial_no": 1,
		}
		setting = "enable_serial_and_batch_no_for_item"
		frappe.db.set_single_value("Stock Settings", setting, 0)
		with self.assertRaises(frappe.ValidationError):
			save(values)
		self.assertFalse(frappe.db.exists("Item", code))

		frappe.db.set_single_value("Stock Settings", setting, 1)
		with self.assertRaises(frappe.ValidationError):
			save({**values, "serial_no_series": "SN001"})
		self.assertFalse(frappe.db.exists("Item", code))

		item = frappe.get_doc("Item", save({**values, "serial_no_series": " SN-.##### "})["name"])
		self.assertEqual(item.serial_no_series, "SN-.#####")
		frappe.db.set_single_value("Stock Settings", setting, 0)
		item.item_name = "Renamed " + code
		item.save()
		self.assertEqual(item.has_serial_no, 1)
		self.assertEqual(item.serial_no_series, "SN-.#####")

	def test_product_table_creation_stays_in_list_scope(self):
		group = frappe.db.get_value("Item Group", FINISHED_GOODS_ITEM_GROUP, "is_group")
		other_group = frappe.db.get_value(
			"Item Group", {"is_group": 0, "name": ["!=", FINISHED_GOODS_ITEM_GROUP]}, "name"
		)
		uom = frappe.db.get_value("UOM", {}, "name")
		if group != 0 or not other_group or not uom:
			self.skipTest("Finished and non-finished leaf Item Groups and a UOM are required")
		code = "TEST-PRODUCT-TABLE-" + uuid4().hex[:12]
		args = {
			"item_code": code,
			"item_name": "Product Table test",
			"stock_uom": uom,
			"custom_internal_model": code + "-internal",
			"custom_external_model": code + "-external",
			"product_table": 1,
		}
		with self.assertRaises(frappe.ValidationError):
			create_sales_product(item_group=other_group, **args)
		self.assertFalse(frappe.db.exists("Item", code))

		create_sales_product(item_group=FINISHED_GOODS_ITEM_GROUP, **args)
		filters = [*product_table_filters(), ["Item", "name", "=", code]]
		self.assertEqual(frappe.get_list("Item", filters=filters, pluck="name"), [code])

	def test_all_enabled_products_include_read_only_purchase_items(self):
		from client_akivision.client_akivision.api.item_list import get_item_list_stock_context
		from client_akivision.utils.item_information_export import build_item_information_rows

		uom = frappe.db.get_value("UOM", {"enabled": 1}, "name")
		other_group = frappe.db.get_value("Item Group", {"is_group": 0,
			"name": ["!=", FINISHED_GOODS_ITEM_GROUP]}, "name")
		if not uom or not other_group or not frappe.db.exists("Item Group", FINISHED_GOODS_ITEM_GROUP):
			self.skipTest("Finished good, other group and UOM records are required")
		code = "TEST-PRODUCT-SCOPE-" + uuid4().hex[:12]
		items = {}
		for suffix, group, sales, disabled in (
			("sales", FINISHED_GOODS_ITEM_GROUP, 1, 0),
			("purchase", FINISHED_GOODS_ITEM_GROUP, 0, 0),
			("disabled", FINISHED_GOODS_ITEM_GROUP, 1, 1),
			("other", other_group, 1, 0),
		):
			name = f"{code}-{suffix}"
			items[suffix] = frappe.get_doc({
				"doctype": "Item", "item_code": name, "item_name": name, "item_group": group,
				"stock_uom": uom, "is_stock_item": 1, "is_sales_item": sales, "disabled": disabled,
			}).insert().name
		list_filter = ["Item", "name", "in", list(items.values())]
		self.assertEqual(set(frappe.get_list("Item", filters=[list_filter, *product_table_filters("all")],
			pluck="name")), {items["sales"], items["purchase"]})
		self.assertEqual(frappe.get_list("Item", filters=[list_filter, *product_table_filters("sellable")],
			pluck="name"), [items["sales"]])
		for field, value in (("item_group", other_group), ("disabled", 1), ("is_sales_item", 0)):
			with self.subTest(field=field):
				filters = [list_filter, ["Item", field, "=", value], *product_table_filters("sellable")]
				self.assertEqual(frappe.get_list("Item", filters=filters, pluck="name"), [])

		for unavailable in (items["disabled"], items["other"]):
			with self.assertRaises(frappe.PermissionError):
				get_sales_product_detail(unavailable, product_scope="all")
		with self.assertRaises(frappe.PermissionError):
			get_sales_product_detail(items["purchase"])
		detail = get_sales_product_detail(items["purchase"], product_scope="all")
		self.assertFalse(detail["product"]["is_sales_item"])
		self.assertEqual(detail["stock"]["stock_uom"], uom)
		self.assertEqual(detail["prices"], [])
		stock = get_item_list_stock_context(list(items.values()), view="sales_product", product_scope="all")
		self.assertEqual(set(stock["items"]), {items["sales"], items["purchase"]})
		summary, _ = build_item_information_rows([items["purchase"]], product_table=1, product_scope="all")
		self.assertEqual(summary[0][0], items["purchase"])
		with self.assertRaises(frappe.PermissionError):
			build_item_information_rows([items["purchase"]], product_table=1)

	@patch("client_akivision.utils.access_policy_output.download_template")
	def test_native_product_export_always_applies_scope(self, download):
		fields = {"Item": ["name", "item_group"]}
		selected = [["Item", "name", "in", ["TEST-PRODUCT"]]]
		for mode in ("all", "by_filter", "5_records", "blank_template"):
			with self.subTest(mode=mode):
				download_product_table_template(fields, mode, frappe.as_json(selected))
				filters = product_table_filters()
				if mode == "by_filter":
					filters.extend(selected)
				download.assert_called_once_with("Item", fields, mode, filters, "CSV")
				download.reset_mock()
		download_product_table_template(fields, "by_filter", frappe.as_json(selected), product_scope="all")
		download.assert_called_once_with("Item", fields, "by_filter", [
			["Item", "item_group", "in", [FINISHED_GOODS_ITEM_GROUP]], ["Item", "disabled", "in", [0]],
			*selected,
		], "CSV")

	@patch("client_akivision.utils.access_policy.enabled", new=lambda: False)
	@patch("frappe.get_roles", return_value=["Sales User"])
	def test_sales_only_user_cannot_remove_sales_filter(self, get_roles):
		self.assertIn("`tabItem`.`is_sales_item` = 1", sales_item_query_conditions("sales@example.test"))
		self.assertIn("`tabItem`.`disabled` = 0", sales_item_query_conditions("sales@example.test"))
		self.assertFalse(sales_item_has_permission(frappe._dict(is_sales_item=0, disabled=0), ptype="read", user="sales@example.test"))
		self.assertFalse(sales_item_has_permission(frappe._dict(is_sales_item=1, disabled=1), ptype="read", user="sales@example.test"))
		self.assertTrue(sales_item_has_permission(frappe._dict(is_sales_item=1, disabled=0), ptype="read", user="sales@example.test"))
		self.assertFalse(sales_item_has_permission(frappe._dict(is_sales_item=0, disabled=0), ptype="write", user="sales@example.test"))

	@patch("client_akivision.utils.access_policy.enabled", new=lambda: False)
	@patch("frappe.get_roles", return_value=["Sales User", "Stock User"])
	def test_stock_sales_user_keeps_existing_item_access(self, get_roles):
		self.assertEqual(sales_item_query_conditions("stock@example.test"), "")
		self.assertTrue(sales_item_has_permission(frappe._dict(is_sales_item=0, disabled=0), ptype="read", user="stock@example.test"))
