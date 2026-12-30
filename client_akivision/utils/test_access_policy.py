"""Real database regression, run only on the disposable aki-access-qa site.

Run via bench execute client_akivision.utils.test_access_policy.run.
The installer/schema changes happen before this suite; fixtures roll back.
"""

import json
import unittest
from collections import defaultdict
from unittest.mock import patch

import frappe
from werkzeug.wrappers import Request, Response

from client_akivision.utils import access_policy as policy
from client_akivision.utils import access_policy_output as output

PREFIX = "AKI-ACCESS-QA-"


def record(dt, name, **values):
	doc = frappe.get_doc({"doctype": dt, "name": name, "creation": frappe.utils.now(), **values})
	doc.db_insert()
	return doc


class TestAccessPolicy(unittest.TestCase):
	def test_policy_schema_probes_are_reused_but_settings_are_refreshed(self):
		with (
			patch.object(frappe.local, "request_cache", defaultdict(dict)),
			patch.object(frappe.db, "exists", return_value=policy.SETTINGS) as exists,
			patch.object(frappe.db, "table_exists", return_value=True) as has_table,
			patch.object(frappe, "get_cached_doc", side_effect=[
				frappe._dict(enabled=1), frappe._dict(enabled=0),
			]) as read_settings,
		):
			self.assertTrue(policy.enabled())
			self.assertFalse(policy.enabled())
		exists.assert_called_once_with("DocType", policy.SETTINGS)
		has_table.assert_called_once_with("AKI Finished Item Group")
		self.assertEqual(read_settings.call_count, 2)

	@classmethod
	def setUpClass(cls):
		if frappe.local.site != "aki-access-qa.localhost":
			raise RuntimeError("This suite requires the disposable aki-access-qa.localhost site")
		frappe.set_user("Administrator")
		cls.users = {key: f"aki-access-qa-{key}@example.invalid" for key in
			("sales", "other", "lead", "buyer", "newbuyer", "warehouse", "master", "cost", "manager")}
		for key, user in cls.users.items():
			profile = {"buyer": "AKI Purchasing", "newbuyer": "AKI Purchasing", "lead": "AKI Sales Lead",
				"sales": "AKI Sales", "other": "AKI Sales", "warehouse": "AKI Warehouse",
				"master": "AKI Master Data", "cost": "AKI Finance"}.get(key)
			doc = frappe.get_doc({"doctype": "User", "email": user, "first_name": key, "enabled": 1,
				"send_welcome_email": 0, "user_type": "System User", "role_profiles": [{"role_profile": profile}] if profile else []})
			doc.insert(ignore_permissions=True)
			if key == "manager":
				doc.add_roles("Sales Manager", "Purchase Manager", "System Manager")
		for n, user in enumerate((cls.users["sales"], cls.users["other"], cls.users["lead"]), 1):
			emp = record("Employee", PREFIX+f"EMP{n}", user_id=user, status="Active", first_name=f"QA{n}")
			record("Sales Person", PREFIX+f"SP{n}", employee=emp.name, enabled=1, is_group=0)
			record("Customer", PREFIX+f"CUSTOMER{n}", customer_name=f"QA Customer {n}",
				custom_responsible_sales_person=PREFIX+f"SP{n}", owner=cls.users["master"])
			record("Sales Order", PREFIX+f"SO{n}", customer=PREFIX+f"CUSTOMER{n}",
				owner=cls.users["master"], grand_total=111*n, custom_sales_person=PREFIX+f"SP{n}")
		for n, user in enumerate((cls.users["buyer"], cls.users["newbuyer"]), 1):
			record("Supplier", PREFIX+f"SUPPLIER{n}", supplier_name=f"QA Supplier {n}",
				owner=cls.users["master"], custom_responsible_buyer=user)
			record("Purchase Order", PREFIX+f"PO{n}", supplier=PREFIX+f"SUPPLIER{n}", owner=user, grand_total=222*n)
			record("Item Supplier Pricing Rule", PREFIX+f"PRICE{n}", supplier=PREFIX+f"SUPPLIER{n}",
				owner=user, item_code=PREFIX+"ITEM", rule_type="Fixed Rate", rule_parameters='{"rate":12}')
		record("Project", PREFIX+"PROJECT", project_name="QA project", custom_project_leader=cls.users["sales"], owner=cls.users["master"])
		record("Project", PREFIX+"OTHERPROJECT", project_name="Other project", custom_project_leader=cls.users["other"], owner=cls.users["master"])
		record("Company", PREFIX+"COMPANY", company_name="QA Company", abbr="AQ",
			default_currency="CNY", reporting_currency="CNY", enable_perpetual_inventory=0)
		record("Stock Entry Type", PREFIX+"RECEIPT", purpose="Material Receipt")
		record("Fiscal Year", PREFIX+"YEAR", year_start_date="2026-01-01", year_end_date="2026-12-31")
		for suffix, root in (("ASSET", "Asset"), ("OFFSET", "Liability")):
			record("Account", PREFIX+suffix, account_name=suffix, company=PREFIX+"COMPANY",
				account_currency="CNY", root_type=root, report_type="Balance Sheet", is_group=0)
		record("Warehouse", PREFIX+"W1", warehouse_name="QA W1", company=PREFIX+"COMPANY", lft=10, rgt=11, is_group=0)
		record("Warehouse", PREFIX+"W2", warehouse_name="QA W2", company=PREFIX+"COMPANY", lft=12, rgt=13, is_group=0)
		record("User Permission", PREFIX+"UP", user=cls.users["warehouse"], allow="Warehouse", for_value=PREFIX+"W1", apply_to_all_doctypes=1)
		record("Item", PREFIX+"ITEM", item_code=PREFIX+"ITEM", item_name="QA Item", item_group="Products", is_stock_item=1, stock_uom="Nos", valuation_rate=97)
		if not frappe.db.exists("UOM", "Nos"):
			record("UOM", "Nos", uom_name="Nos", enabled=1)
		record("UOM Conversion Detail", PREFIX+"ITEM-UOM", parent=PREFIX+"ITEM", parenttype="Item",
			parentfield="uoms", uom="Nos", conversion_factor=1)
		record("Item Supplier", PREFIX+"ITEMSUPPLIER", parent=PREFIX+"ITEM", parenttype="Item", parentfield="supplier_items", supplier=PREFIX+"SUPPLIER1")
		record("Bin", PREFIX+"BIN1", item_code=PREFIX+"ITEM", warehouse=PREFIX+"W1", actual_qty=19, stock_value=1843, valuation_rate=97)
		record("Bin", PREFIX+"BIN2", item_code=PREFIX+"ITEM", warehouse=PREFIX+"W2", actual_qty=12, stock_value=1164, valuation_rate=97)
		for n, qty in ((1, 19), (2, 12)):
			record("Stock Ledger Entry", PREFIX+f"SLE{n}", item_code=PREFIX+"ITEM", warehouse=PREFIX+f"W{n}",
				company=PREFIX+"COMPANY", posting_date="2026-12-01", actual_qty=qty, is_cancelled=0)
		frappe.clear_cache()


	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.clear_cache()


	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.savepoint("aki_access_test")
		# ERPNext also keeps this setting in a separate per-request cache.
		frappe.local.enable_perpetual_inventory = {}
		frappe.db.set_single_value(policy.SETTINGS, "procurement_scope", "Creator")
		frappe.db.set_single_value(policy.SETTINGS, "centralized_master_data", 0)
		frappe.clear_document_cache(policy.SETTINGS, policy.SETTINGS)


	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="aki_access_test")
		frappe.clear_cache()


	def rpc(self, cmd, **args):
		"""Exercise method routing, authenticated guard and both response hooks."""
		from frappe.handler import execute_cmd

		request = Request.from_values(path="/api/method/"+cmd, method="POST")
		with patch.object(frappe.local, "request", request, create=True), \
			patch.object(frappe.local, "form_dict", frappe._dict(cmd=cmd, **args)), \
			patch.object(frappe.local, "response", frappe._dict(docs=[])):
			policy.auth_guard()
			value = execute_cmd(cmd)
			if frappe.response.get("type") == "csv":
				response = Response(frappe.response.result, mimetype="text/csv")
			else:
				response = Response(frappe.as_json({"message": value}), mimetype="application/json")
			for hook in frappe.get_hooks("after_request"):
				frappe.call(hook, response=response, request=request)
			return response


	def stock_receipt(self, rate=None, manual=0):
		row = {"item_code": PREFIX+"ITEM", "t_warehouse": PREFIX+"W1", "qty": 1,
			"uom": "Nos", "stock_uom": "Nos", "conversion_factor": 1,
			"set_basic_rate_manually": manual}
		if rate is not None:
			row["basic_rate"] = rate
		return frappe.get_doc({"doctype": "Stock Entry", "company": PREFIX+"COMPANY",
			"stock_entry_type": PREFIX+"RECEIPT", "purpose": "Material Receipt",
			"posting_date": "2026-12-02", "posting_time": "10:00:00", "items": [row]})


	def visible(self, dt, user, fields=None):
		frappe.set_user(self.users[user])
		return frappe.get_list(dt, filters={"name": ["like", PREFIX+"%"]},
			fields=fields or ["name"], limit_page_length=0)


	def test_sample_picker_report_and_return_respect_all_row_parties(self):
		from client_akivision.client_akivision.report.sample_loan_out_list.sample_loan_out_list import execute
		from client_akivision.utils.sample_loan_ui import loan_rows, row_details

		company, item = PREFIX + "COMPANY", PREFIX + "ITEM"
		frappe.db.set_value("Employee", PREFIX+"EMP1", "company", company)
		frappe.flags.get("aki_job_companies", {}).pop(self.users["sales"], None)
		self.addCleanup(lambda: frappe.flags.get("aki_job_companies", {}).pop(self.users["sales"], None))
		own, mixed = PREFIX + "SAMPLE-OWN", PREFIX + "SAMPLE-MIXED"
		for name, customers in ((own, [1]), (mixed, [1, 2])):
			record("Sample Loan Out", name, company=company, loaned_by=self.users["sales"], docstatus=1, status="Loaned")
			for idx, customer in enumerate(customers, 1):
				record("Sample Loan Out Item", f"{name}-{idx}", parent=name, parenttype="Sample Loan Out",
					parentfield="items", docstatus=1, idx=idx, customer=PREFIX+f"CUSTOMER{customer}",
					qty=1, item_code=item, returned=0)
		frappe.set_user(self.users["sales"])
		rows = loan_rows("Sample Loan Out Item", "", "name", 0, 20, {"company":company, "item_code":item})
		self.assertEqual([r[1] for r in rows], [own])
		report = execute({"company": company, "item_code": item})[1]
		self.assertEqual([r["name"] for r in report if not r["indent"]], [own])
		with self.assertRaises(frappe.PermissionError):
			row_details("Sample Loan Out Item", mixed+"-1", company, mixed)

	def test_sample_storage_picker_returns_only_operable_warehouses(self):
		from client_akivision.utils import sample_loan_settings as config, sample_loan_ui as ui

		company, first, second = (PREFIX + s for s in ("COMPANY", "W1", "W2"))
		for warehouse in (first, second):
			frappe.db.set_value("Warehouse", warehouse, config.MARK, 1)
		frappe.set_user(self.users["warehouse"])
		result = config.get_sample_warehouses(company, include_away=0)
		self.assertEqual(result, {"storage": first, "storages": [first], "away": None})
		self.assertEqual(ui.context(company, first), first)
		self.assertIsNone(ui.context(company, second))
		self.assertEqual(ui.available_items("Item", "", "name", 0, 10, {"company": company, "warehouse": second}), [])
		self.assertEqual(ui.sample_numbers(company, PREFIX+"ITEM", second, outward=1), [])
		self.assertEqual(ui.loan_rows("Sample Loan In Item", "", "name", 0, 10,
			{"company": company, "warehouse": second, "onward": 1}), [])

	def test_customer_and_sales_order_share_responsibility_scope(self):
		self.assertEqual([r.name for r in self.visible("Customer", "sales")], [PREFIX+"CUSTOMER1"])
		self.assertEqual([r.name for r in self.visible("Sales Order", "sales")], [PREFIX+"SO1"])
		self.assertFalse(frappe.has_permission("Sales Order", "read", doc=PREFIX+"SO2"))

	def test_delivery_format_distinguishes_an_unreadable_customer_from_no_preference(self):
		from client_akivision.utils import customer_documents as printing

		customer = PREFIX + "CUSTOMER1"
		note = record("Delivery Note", PREFIX + "PRINT", customer=customer, company=PREFIX + "COMPANY")
		record("Delivery Note Item", PREFIX + "PRINT-LINE", parent=note.name, parenttype=note.doctype,
			parentfield="items", warehouse=PREFIX + "W1", item_code=PREFIX + "ITEM", qty=1)
		frappe.db.set_value("Customer", customer, printing.DELIVERY_FIELD, "AKI Customer Delivery Note")
		frappe.set_user(self.users["warehouse"])
		note = frappe.get_doc("Delivery Note", note.name)
		self.assertTrue(note.has_permission("print"))
		self.assertFalse(frappe.has_permission("Customer", "read", doc=customer))
		printing.onload(note)
		self.assertFalse(note.get_onload().get("aki_print_customer"))
		self.assertFalse(note.get_onload().get("aki_delivery_print_format"))

		frappe.set_user("Administrator")
		frappe.db.set_value("Customer", customer, printing.DELIVERY_FIELD, "")
		note = frappe.get_doc("Delivery Note", note.name)
		printing.onload(note)
		self.assertEqual(note.get_onload().aki_print_customer, customer)
		self.assertFalse(note.get_onload().get("aki_delivery_print_format"))

	def test_product_lookup_does_not_expose_other_sales_orders_or_warehouses(self):
		from client_akivision.client_akivision.api.unified_sales_orders import product_progress

		# Both locations qualify for sales. The warehouse permission must still exclude W2.
		frappe.db.set_value("Company", PREFIX+"COMPANY", "default_fg_warehouse", PREFIX+"W1")
		frappe.db.set_value("Warehouse", PREFIX+"W2", "custom_aki_is_sample_warehouse", 1)
		record("AKI Finished Item Group", PREFIX+"PRODUCT-GROUP", parent=policy.SETTINGS,
			parenttype=policy.SETTINGS, parentfield="finished_item_groups", item_group="成品")
		frappe.clear_document_cache(policy.SETTINGS, policy.SETTINGS)
		frappe.db.set_value("Item", PREFIX+"ITEM", {
			"item_group": "成品", "is_sales_item": 1, "disabled": 0, "custom_internal_model": PREFIX+"MODEL",
		})
		for index in (1, 2):
			number = PREFIX+f"SO{index}"
			frappe.db.set_value("Sales Order", number, {
				"company": PREFIX+"COMPANY", "docstatus": 1, "status": "To Deliver and Bill",
				"delivery_date": "2026-12-31", "po_no": f"PO-{index}",
			})
			record("Sales Order Item", PREFIX+f"LINE{index}", parent=number, parenttype="Sales Order",
				parentfield="items", item_code=PREFIX+"ITEM", docstatus=1)
		record("User Permission", PREFIX+"UP-SALES", user=self.users["sales"], allow="Warehouse",
			for_value=PREFIX+"W1", apply_to_all_doctypes=1)
		frappe.clear_cache(user=self.users["sales"])
		frappe.set_user(self.users["sales"])
		result = product_progress(PREFIX+"MODEL")
		self.assertEqual([order.po_no for order in result["orders"]], ["PO-1"])
		(product,) = result["products"]
		self.assertEqual([row["warehouse"] for row in product["warehouses"]], [PREFIX+"W1"])
		self.assertNotIn("valuation_rate", product["warehouses"][0])
		frappe.set_user(self.users["other"])
		self.assertEqual([order.po_no for order in product_progress(PREFIX+"MODEL")["orders"]], ["PO-2"])


	def test_sales_dashboard_and_drilldown_respect_sales_scope_and_company_target(self):
		from client_akivision.client_akivision.page.sales_order_dashboard import sales_order_dashboard

		company, fiscal_year = PREFIX + "COMPANY", PREFIX + "YEAR"
		filters = {"company": company, "fiscal_year": fiscal_year, "month": "2026-02"}
		for index in (1, 2, 3):
			frappe.db.set_value("Sales Order", PREFIX + f"SO{index}", {
				"company": company, "docstatus": 1, "status": "To Deliver and Bill",
				"transaction_date": "2026-02-10", "delivery_status": "Not Delivered",
				"base_grand_total": 111 * index, "currency": "CNY",
			})
		frappe.get_doc({
			"doctype": "KPI Target", "company": company, "kpi_code": "total_sales_amount",
			"period_type": "Yearly", "period_value": "2026", "target_value": 1000,
			"evaluation_direction": "Higher Is Better",
		}).insert()
		company_view = sales_order_dashboard.get_data(filters)
		self.assertEqual(company_view["summary"]["actual"], {"count": 3, "amount": 666, "amount_pending": False})
		self.assertEqual(company_view["target"]["remaining"], 334)

		frappe.db.set_value("Sales Order", PREFIX + "SO2", "transaction_date", "2011-09-01")
		self.assertIn("2011", sales_order_dashboard.get_data(filters)["years"])
		frappe.set_user(self.users["sales"])
		personal_view = sales_order_dashboard.get_data(filters)
		self.assertEqual(personal_view["summary"]["actual"], {"count": 1, "amount": 111, "amount_pending": False})
		self.assertNotIn("2011", personal_view["years"])
		self.assertIsNone(personal_view["target"])
		self.assertEqual(personal_view["deliveries"], {"not_delivered": 1})
		details = sales_order_dashboard.get_details(personal_view["filters"], delivery="not_delivered")
		self.assertEqual([item.name for item in details["rows"]], [PREFIX + "SO1"])


	def test_global_sales_read_does_not_grant_write_or_other_customer_project(self):
		self.assertEqual(len(self.visible("Sales Order", "lead")), 3)
		self.assertTrue(frappe.has_permission("Sales Order", "read", doc=PREFIX+"SO1"))
		self.assertFalse(frappe.has_permission("Sales Order", "write", doc=PREFIX+"SO1"))
		self.assertTrue(frappe.has_permission("Sales Order", "write", doc=PREFIX+"SO3"))
		self.assertFalse(frappe.has_permission("Customer", "read", doc=PREFIX+"CUSTOMER1"))
		self.assertFalse(frappe.has_permission("Project", "read", doc=PREFIX+"PROJECT"))


	def test_native_manager_roles_do_not_bypass_scope_or_costs(self):
		self.assertEqual(self.visible("Sales Order", "manager"), [])
		self.assertFalse(policy.can_view_costs())
		self.assertFalse(frappe.has_permission("Sales Order", "read", doc=PREFIX+"SO1"))


	def test_creator_purchase_scope_is_independent_of_legacy_employee(self):
		self.assertEqual([r.name for r in self.visible("Purchase Order", "buyer")], [PREFIX+"PO1"])
		self.assertEqual([r.name for r in self.visible("Item Supplier Pricing Rule", "buyer")], [PREFIX+"PRICE1"])
		self.assertFalse(frappe.has_permission("Purchase Order", "read", doc=PREFIX+"PO2"))


	def test_supplier_transfer_revokes_historical_orders_and_prices(self):
		frappe.db.set_single_value(policy.SETTINGS, "procurement_scope", "Supplier")
		frappe.db.set_value("Supplier", PREFIX+"SUPPLIER1", "custom_responsible_buyer", self.users["newbuyer"])
		frappe.clear_document_cache(policy.SETTINGS, policy.SETTINGS)
		try:
			self.assertEqual(self.visible("Purchase Order", "buyer"), [])
			self.assertEqual(self.visible("Item Supplier Pricing Rule", "buyer"), [])
			self.assertFalse(frappe.has_permission("Purchase Order", "read", doc=PREFIX+"PO1"))
			self.assertEqual(len(self.visible("Purchase Order", "newbuyer")), 2)
			self.assertTrue(frappe.has_permission("Purchase Order", "write", doc=PREFIX+"PO1"))
		finally:
			frappe.db.set_value("Supplier", PREFIX+"SUPPLIER1", "custom_responsible_buyer", self.users["buyer"])


	def test_global_reader_cannot_change_customer_to_escape_scope(self):
		frappe.set_user(self.users["lead"])
		doc = frappe.get_doc("Sales Order", PREFIX+"SO3")
		doc.customer = PREFIX+"CUSTOMER1"
		with self.assertRaises(frappe.PermissionError):
			policy.validate(doc)


	def test_master_creation_switch_preserves_business_document_creation(self):
		frappe.db.set_single_value(policy.SETTINGS, "centralized_master_data", 1)
		frappe.clear_document_cache(policy.SETTINGS, policy.SETTINGS)
		frappe.set_user(self.users["sales"])
		with self.assertRaises(frappe.PermissionError):
			policy.validate(frappe.get_doc({"doctype": "Item", "item_code": "blocked", "__islocal": 1}))
		policy.validate(frappe.get_doc({"doctype": "Sales Order", "customer": PREFIX+"CUSTOMER1", "__islocal": 1}))
		frappe.set_user(self.users["master"])
		policy.validate(frappe.get_doc({"doctype": "Item", "item_code": "allowed", "__islocal": 1}))
		self.assertFalse(policy.can_view_costs())


	def test_warehouse_scope_has_no_default_allow_when_unassigned(self):
		self.assertEqual([r.name for r in self.visible("Bin", "warehouse")], [PREFIX+"BIN1"])
		frappe.db.delete("User Permission", {"name": PREFIX+"UP"})
		try:
			self.assertEqual(self.visible("Bin", "warehouse"), [])
		finally:
			record("User Permission", PREFIX+"UP", user=self.users["warehouse"], allow="Warehouse", for_value=PREFIX+"W1", apply_to_all_doctypes=1)


	def test_field_permissions_hide_costs_but_keep_transaction_prices(self):
		frappe.set_user(self.users["buyer"])
		item = frappe.get_doc("Item", PREFIX+"ITEM")
		self.assertFalse(item.has_permlevel_access_to("valuation_rate"))
		order = frappe.get_doc("Purchase Order", PREFIX+"PO1")
		self.assertTrue(order.has_permlevel_access_to("grand_total"))
		self.assertFalse(policy.can_view_costs())
		frappe.set_user(self.users["cost"])
		self.assertTrue(policy.can_view_costs())
		self.assertTrue(item.has_permlevel_access_to("valuation_rate"))


	def test_export_filters_child_costs_without_removing_order_prices(self):
		fields = output.export_fields({"Sales Order": ["name", "grand_total", "custom_production_cost"],
			"Sales Order Item": ["item_code", "rate", "valuation_rate", "gross_profit"]}, "Sales Order")
		self.assertEqual(fields["Sales Order"], ["name", "grand_total"])
		self.assertEqual(fields["Sales Order Item"], ["item_code", "rate"])


	def test_receipt_workbook_respects_field_permissions_and_desk_filters(self):
		from io import BytesIO
		from openpyxl import load_workbook
		from client_akivision.utils import document_export as export

		def workbook(**kwargs):
			with patch.object(export, "provide_binary_file") as send:
				export.download_document_export("Purchase Receipt", **kwargs)
				book = load_workbook(BytesIO(send.call_args.args[2]), read_only=True)
				try:
					return list(book.worksheets[0].values)
				finally:
					book.close()

		user = frappe.get_doc(doctype="User", email="aki-export-qa@example.invalid", first_name="Export",
			enabled=1, send_welcome_email=0, user_type="System User").insert()
		user.add_roles("Stock User", "System Manager", policy.ADMIN)
		names = [PREFIX + "RECEIPT-A", PREFIX + "RECEIPT-B"]
		for n, name in enumerate(names):
			record("Purchase Receipt", name, company=PREFIX+"COMPANY", supplier=PREFIX+"SUPPLIER1",
				posting_date=f"2026-12-0{n+1}", owner=user.name)
			for idx in (1, 2):
				record("Purchase Receipt Item", name + str(idx), parent=name,
					parenttype="Purchase Receipt", parentfield="items", idx=idx, qty=2,
					item_code=PREFIX+"ITEM", warehouse=PREFIX+"W1", rate=123, amount=246)
		filters = [["Purchase Receipt", "posting_date", "between", ["2026-12-01", "2026-12-01"], False],
			["Purchase Receipt Item", "item_code", "=", PREFIX+"ITEM"]]
		frappe.set_user(user.name)
		self.assertFalse(policy.can_view_costs())
		self.assertTrue(frappe.permissions.can_export("Purchase Receipt"))
		self.assertNotIn(7, frappe.get_meta("Purchase Receipt Item").get_permlevel_access(
			"read", parenttype="Purchase Receipt"))
		for request in ({"document_names": [names[0]]}, {"filters": json.dumps(filters)},
				{"filters": {"name": names[0]}}, {"filters": {"item_code": PREFIX+"ITEM", "to_date": "2026-12-01"}}):
			with self.subTest(request=request):
				rows = workbook(**request)
				self.assertEqual([r[0] for r in rows[1:]], [names[0], names[0]])
				self.assertIn(2, rows[1])
				self.assertNotIn(123, rows[1])
				self.assertNotIn(246, rows[1])
		with self.assertRaises(frappe.PermissionError):
			workbook(filters=[["Purchase Receipt Item", "rate", ">", 0]])
		frappe.set_user("Administrator")
		authorized = workbook(filters=filters)
		self.assertEqual(len(authorized[0]), len(rows[0]) + 2)
		self.assertIn(123, authorized[1])
		self.assertIn(246, authorized[1])


	def test_document_export_validates_filters_and_applies_owner_before_limit(self):
		from client_akivision.utils import document_export as export

		for invalid in ("invalid", [["Customer", "name", "=", PREFIX+"CUSTOMER1"]],
				[["Work Order", "name"]], {"not_a_field": "x"}, {"name": []}):
			with self.subTest(filters=invalid), self.assertRaises(frappe.ValidationError):
				export.download_document_export("Work Order", filters=invalid)
		for invalid in ([], "[]", "invalid", {"name": "unknown"}):
			with self.subTest(document_names=invalid), self.assertRaises(frappe.ValidationError):
				export.download_document_export("Work Order", document_names=invalid)
		for n, owner in enumerate(("Administrator", self.users["buyer"])):
			name = PREFIX + f"EXPORT-WO{n}"
			record("Work Order", name, owner=owner, company=PREFIX+"COMPANY",
				planned_start_date=f"2026-12-0{n+1} 23:59:59")
			record("Work Order Item", name+"-ITEM", parent=name, parenttype="Work Order",
				parentfield="required_items", item_code=PREFIX+"ITEM", required_qty=1)
		filters = [["Work Order", "name", "like", PREFIX+"EXPORT-WO%"]]
		with patch.object(export, "MAX_DOCUMENTS", 1), patch.object(export, "_response") as response:
			with self.assertRaises(frappe.ValidationError):
				export.download_document_export("Work Order", filters=filters)
			with self.assertRaises(frappe.ValidationError):
				export.download_document_export("Work Order", document_names=[PREFIX+"EXPORT-WO0", PREFIX+"EXPORT-WO1"])
			response.assert_not_called()
			export.download_document_export("Work Order", filters={
				"name": ["like", PREFIX+"EXPORT-WO%"], "from_date": "2026-12-01", "to_date": "2026-12-01",
			})
			self.assertEqual([row[0] for row in response.call_args.args[0][1:]], [PREFIX+"EXPORT-WO0"])
			with patch("frappe.permissions.can_export", side_effect=lambda dt, is_owner=False, **kw: is_owner):
				export.download_document_export("Work Order", filters=filters)
				self.assertEqual([row[0] for row in response.call_args.args[0][1:]], [PREFIX+"EXPORT-WO0"])
				with self.assertRaises(frappe.ValidationError):
					export.download_document_export("Work Order", filters={"owner": self.users["buyer"]})


	def test_response_cost_redaction_does_not_mutate_database(self):
		frappe.set_user(self.users["buyer"])
		payload = {"docs": [{"doctype": "Item", "name": PREFIX+"ITEM", "valuation_rate": 97},
			{"doctype": "Purchase Order", "grand_total": 222, "items": [{"doctype": "Purchase Order Item", "rate": 12, "valuation_rate": 97}]}]}
		response = Response(json.dumps(payload), mimetype="application/json")
		with patch.object(frappe.local, "form_dict", frappe._dict()):
			output.after_request(response)
		data = response.get_json()
		self.assertNotIn("valuation_rate", data["docs"][0])
		self.assertEqual(data["docs"][1]["items"][0]["rate"], 12)
		self.assertEqual(frappe.db.get_value("Item", PREFIX+"ITEM", "valuation_rate"), 97)

	def test_amount_field_classification_batches_schema_for_custom_child_tables(self):
		from client_akivision.utils import access_policy_setup as setup

		price_children = {field.options for parent in setup.TRANSACTION_PRICES if frappe.db.exists("DocType", parent)
			for field in frappe.get_meta(parent).get_table_fields()}
		operation_parents = {dt for dt in setup.OPERATIONS if frappe.db.exists("DocType", dt)}
		expected = operation_parents | {field.options for parent in operation_parents
			for field in frappe.get_meta(parent).get_table_fields()}

		with (
			patch.object(frappe.local, "request_cache", defaultdict(dict)),
			patch.object(frappe.db, "get_values", wraps=frappe.db.get_values) as reads,
		):
			self.assertEqual(setup.operation_doctypes(), expected)
			self.assertEqual(setup._transaction_child_doctypes(), price_children)
			output.common_cost_fields(expected)
			self.assertNotIn("tax_amount", setup.protected_fields("Sales Taxes and Charges"))
			self.assertIn("planned_operating_cost", setup.protected_fields("Work Order Operation"))

		lookups = [call for call in reads.call_args_list if len(call.args) > 1 and call.args[0] == "DocType"
			and isinstance(call.args[1], dict) and "name" in call.args[1]]
		self.assertEqual(len(lookups), 1)
		self.assertEqual(set(lookups[0].args[1]["name"][1]), setup.OPERATIONS | setup.TRANSACTION_PRICES)

	def test_one_response_keeps_warehouse_and_selling_field_access_separate(self):
		frappe.set_user(self.users["sales"])
		source = {"doctype": "Delivery Note", "grand_total": 36, "items": [
			{"doctype": "Delivery Note Item", "rate": 12, "valuation_rate": 7, "qty": 1}
			for _ in range(3)
		]}
		payload = {"docs": [dict(source, name="own"), dict(source, name="warehouse")]}
		response = Response(json.dumps(payload), mimetype="application/json")
		with (
			patch.object(frappe.local, "form_dict", frappe._dict()),
			patch.object(output.job_scope, "warehouse_only_sale", side_effect=lambda _dt, name: name == "warehouse"),
		):
			output.after_request(response)

		own, warehouse = response.get_json()["docs"]
		self.assertEqual([row["rate"] for row in own["items"]], [12, 12, 12])
		self.assertNotIn("grand_total", warehouse)
		for row in own["items"] + warehouse["items"]:
			self.assertNotIn("valuation_rate", row)
		self.assertTrue(all("rate" not in row and row["qty"] == 1 for row in warehouse["items"]))


	def test_purchase_price_entry_survives_central_master_creation_switch(self):
		from client_akivision.utils.access_policy_pricing import save_price
		frappe.db.set_single_value(policy.SETTINGS, "centralized_master_data", 1)
		frappe.clear_document_cache(policy.SETTINGS, policy.SETTINGS)
		frappe.set_user(self.users["buyer"])
		result = save_price(PREFIX+"ITEM", PREFIX+"ITEMSUPPLIER", PREFIX+"SUPPLIER1", {
			"rule_type": "Fixed Rate", "currency": "CNY", "uom": "Nos", "parameters": {"rate": 12}})
		self.assertTrue(result["name"])
		self.assertFalse(policy.can_view_costs())
		with self.assertRaises(frappe.PermissionError):
			save_price(PREFIX+"ITEM", PREFIX+"ITEMSUPPLIER", PREFIX+"SUPPLIER2", {})


	def test_native_insert_blocks_master_creation_before_persisting(self):
		frappe.db.set_single_value(policy.SETTINGS, "centralized_master_data", 1)
		frappe.clear_document_cache(policy.SETTINGS, policy.SETTINGS)
		frappe.set_user(self.users["buyer"])
		name = PREFIX+"SHOULD-NOT-EXIST"
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc({"doctype": "Item", "item_code": name, "item_name": "Blocked",
				"item_group": "Products", "stock_uom": "Nos"}).insert()
		self.assertFalse(frappe.db.exists("Item", name))


	def test_document_sharing_cannot_reopen_revoked_scope(self):
		frappe.set_user(self.users["lead"])
		with self.assertRaises(frappe.PermissionError):
			policy.validate(frappe.get_doc({"doctype": "DocShare", "share_doctype": "Sales Order",
				"share_name": PREFIX+"SO1", "user": self.users["sales"], "read": 1}))


	def test_finished_stock_uses_configured_group_not_generic_sales_flag(self):
		record("Item", PREFIX+"RAW", item_code=PREFIX+"RAW", item_name="Raw", item_group="电子", is_stock_item=1, is_sales_item=1)
		self.assertEqual([r.name for r in self.visible("Item", "sales")], [PREFIX+"ITEM"])


	def test_cost_report_and_aggregate_endpoints_are_denied(self):
		frappe.set_user(self.users["buyer"])
		with patch.object(frappe.local, "form_dict", frappe._dict(cmd="frappe.desk.query_report.run", report_name="Stock Balance")):
			with self.assertRaises(frappe.PermissionError):
				policy.auth_guard()

		with patch.object(frappe.local, "form_dict", frappe._dict(cmd="client_akivision.client_akivision.api.operations_kpi.get_dashboard_data")):
			with self.assertRaises(frappe.PermissionError):
				policy.auth_guard()


	def test_inventory_report_filters_before_aggregation_and_has_no_money_columns(self):
		from client_akivision.utils.access_policy_inventory import execute

		record("User Permission", PREFIX+"INV-CO", user=self.users["warehouse"], allow="Company",
			for_value=PREFIX+"COMPANY", apply_to_all_doctypes=1)
		frappe.set_user(self.users["warehouse"])
		columns, rows = execute(frappe._dict(company=PREFIX+"COMPANY", to_date="2026-12-01"))
		self.assertFalse(any(c["fieldtype"] == "Currency" for c in columns))
		self.assertEqual([(r["warehouse"], r["actual_qty"]) for r in rows], [(PREFIX+"W1", 19), (PREFIX+"W2", 12)])
		self.assertEqual(execute(frappe._dict(company=PREFIX+"COMPANY", to_date="2026-11-30"))[1], [])


	def test_boot_hides_master_new_actions_without_hiding_business_new_actions(self):
		frappe.db.set_single_value(policy.SETTINGS, "centralized_master_data", 1)
		frappe.clear_document_cache(policy.SETTINGS, policy.SETTINGS)
		frappe.set_user(self.users["sales"])
		boot = frappe._dict(user=frappe._dict(can_create=["Item", "Customer", "Sales Order", "Purchase Order"]))
		policy.boot_session(boot)
		self.assertEqual(boot.user.can_create, ["Sales Order", "Purchase Order"])


	def test_native_inventory_entry_points_follow_same_scope(self):
		from client_akivision.utils.access_policy_inventory import latest_stock_qty, stock_dashboard
		frappe.set_user(self.users["warehouse"])
		self.assertEqual(latest_stock_qty(PREFIX+"ITEM"), 19)
		self.assertEqual([r.warehouse for r in stock_dashboard(item_code=PREFIX+"ITEM")], [PREFIX+"W1"])
		self.assertTrue(all("valuation_rate" not in r for r in stock_dashboard(item_code=PREFIX+"ITEM")))
		frappe.set_user(self.users["cost"])
		self.assertEqual([r.valuation_rate for r in stock_dashboard(item_code=PREFIX+"ITEM")], [97, 97])


	def test_native_valuation_scalar_is_withheld_without_changing_stored_cost(self):
		frappe.set_user(self.users["buyer"])
		response = Response('{"message":97}', mimetype="application/json")
		with patch.object(frappe.local, "form_dict", frappe._dict(cmd="erpnext.stock.utils.get_incoming_rate")):
			output.after_request(response)
		self.assertIsNone(response.get_json()["message"])
		self.assertEqual(frappe.db.get_value("Item", PREFIX+"ITEM", "valuation_rate"), 97)


	def test_native_internal_gl_posting_keeps_cost_documents_private(self):
		from erpnext.accounts.general_ledger import make_entry

		record("Stock Entry", PREFIX+"LEDGER-SOURCE", company=PREFIX+"COMPANY", docstatus=1)
		frappe.set_user(self.users["warehouse"])
		for account, debit, credit in (("ASSET", 100, 0), ("OFFSET", 0, 100)):
			make_entry({"company": PREFIX+"COMPANY", "posting_date": "2026-12-02",
				"fiscal_year": PREFIX+"YEAR", "account": PREFIX+account, "account_currency": "CNY",
				"voucher_type": "Stock Entry", "voucher_no": PREFIX+"LEDGER-SOURCE",
				"debit": debit, "credit": credit, "debit_in_account_currency": debit,
				"credit_in_account_currency": credit}, False, "No")
		entries = frappe.get_all("GL Entry", filters={"voucher_no": PREFIX+"LEDGER-SOURCE"}, pluck="name")
		self.assertEqual(len(entries), 2)
		self.assertFalse(policy.can_view_costs())
		self.assertFalse(frappe.has_permission("GL Entry", "read", doc=entries[0]))


	def test_native_internal_payment_ledger_posting_keeps_entries_private(self):
		from erpnext.accounts.utils import create_payment_ledger_entry

		record("Account", PREFIX+"RECEIVABLE", account_name="QA Receivable", company=PREFIX+"COMPANY",
			account_type="Receivable", account_currency="CNY", root_type="Asset", report_type="Balance Sheet", is_group=0)
		record("Sales Invoice", PREFIX+"LEDGER-INVOICE", company=PREFIX+"COMPANY", customer=PREFIX+"CUSTOMER1", docstatus=1)
		frappe.set_user(self.users["warehouse"])
		create_payment_ledger_entry([frappe._dict(company=PREFIX+"COMPANY", posting_date="2026-12-02",
			account=PREFIX+"RECEIVABLE", account_currency="CNY", party_type="Customer", party=PREFIX+"CUSTOMER1",
			voucher_type="Sales Invoice", voucher_no=PREFIX+"LEDGER-INVOICE", debit=100, credit=0,
			debit_in_account_currency=100, credit_in_account_currency=0)], update_outstanding="No")
		entries = frappe.get_all("Payment Ledger Entry", filters={"voucher_no": PREFIX+"LEDGER-INVOICE"},
			fields=["name", "amount", "docstatus"])
		self.assertEqual(len(entries), 1)
		self.assertEqual(entries[0].amount, 100)
		self.assertEqual(entries[0].docstatus, 1)
		self.assertFalse(frappe.has_permission("Payment Ledger Entry", "read", doc=entries[0].name))


	def test_user_json_cannot_claim_internal_ledger_permission(self):
		frappe.set_user(self.users["warehouse"])
		for dt in ("GL Entry", "Payment Ledger Entry", "Journal Entry"):
			with self.subTest(doctype=dt):
				doc = frappe.get_doc({"doctype": dt, "flags": {"ignore_permissions": True}})
				self.assertFalse(doc.flags.ignore_permissions)
				with self.assertRaises(frappe.PermissionError):
					policy.validate(doc)
		journal = frappe.get_doc({"doctype": "Journal Entry"})
		journal.flags.ignore_permissions = True
		with self.assertRaises(frappe.PermissionError):
			policy.validate(journal)


	def test_cost_input_guard_skips_children_when_no_protection_applies(self):
		for doctype, user in (
			("Stock Entry", self.users["cost"]),
			("Workflow", self.users["warehouse"]),
			("Gender", self.users["warehouse"]),
		):
			with self.subTest(doctype=doctype):
				frappe.set_user(user)
				doc = frappe.new_doc(doctype)
				with patch.object(doc, "get_all_children", wraps=doc.get_all_children) as children:
					policy.protect_cost_inputs(doc)
				children.assert_not_called()


	def test_new_stock_receipt_cannot_supply_hidden_costs(self):
		frappe.set_user(self.users["warehouse"])
		doc = self.stock_receipt(97531.25, manual=1)
		doc.items[0].allow_zero_valuation_rate = 1
		self.assertFalse(doc.items[0].has_permlevel_access_to("basic_rate", permission_type="write"))
		doc.insert()
		row = frappe.db.get_value("Stock Entry Detail", doc.items[0].name,
			["basic_rate", "valuation_rate", "set_basic_rate_manually", "allow_zero_valuation_rate"], as_dict=True)
		self.assertEqual(row.basic_rate, 97)
		self.assertEqual(row.valuation_rate, 97)
		self.assertFalse(row.set_basic_rate_manually)
		self.assertFalse(row.allow_zero_valuation_rate)


	def test_warehouse_stock_submission_keeps_native_stock_and_gl_posting(self):
		frappe.db.set_value("Company", PREFIX+"COMPANY", {"enable_perpetual_inventory": 1,
			"default_inventory_account": PREFIX+"ASSET", "stock_adjustment_account": PREFIX+"OFFSET"})
		frappe.db.set_value("Account", PREFIX+"ASSET", "account_type", "Stock")
		frappe.db.set_value("Item", PREFIX+"ITEM", "valuation_method", "Moving Average")
		frappe.db.set_value("Stock Ledger Entry", PREFIX+"SLE1", {
			"posting_datetime": "2026-12-01 00:00:00", "posting_time": "00:00:00",
			"qty_after_transaction": 19, "valuation_rate": 97, "stock_value": 1843})
		frappe.set_user(self.users["warehouse"])
		doc = self.stock_receipt().insert().submit()
		self.assertEqual(doc.docstatus, 1)
		self.assertEqual(doc.items[0].valuation_rate, 97)
		self.assertEqual(frappe.db.get_value("Bin", {"item_code": PREFIX+"ITEM", "warehouse": PREFIX+"W1"}, "actual_qty"), 20)
		entries = frappe.get_all("GL Entry", filters={"voucher_no": doc.name}, fields=["name", "debit", "credit"])
		self.assertEqual(len(entries), 2)
		self.assertEqual(sum(row.debit for row in entries), 97)
		self.assertEqual(sum(row.credit for row in entries), 97)
		self.assertFalse(frappe.has_permission("GL Entry", "read", doc=entries[0].name))


	def test_native_purchase_order_preserves_allowed_prices_and_totals(self):
		record("Account", PREFIX+"PAYABLE", account_name="QA Payable", company=PREFIX+"COMPANY",
			account_type="Payable", account_currency="CNY", root_type="Liability", report_type="Balance Sheet", is_group=0)
		frappe.db.set_value("Company", PREFIX+"COMPANY", "default_payable_account", PREFIX+"PAYABLE")
		frappe.db.set_value("Item", PREFIX+"ITEM", "is_purchase_item", 1)
		frappe.set_user(self.users["buyer"])
		doc = frappe.get_doc({"doctype": "Purchase Order", "company": PREFIX+"COMPANY",
			"supplier": PREFIX+"SUPPLIER1", "transaction_date": "2026-12-02", "schedule_date": "2026-12-03",
			"currency": "CNY", "conversion_rate": 1, "items": [{"item_code": PREFIX+"ITEM", "qty": 2,
				"warehouse": PREFIX+"W1", "uom": "Nos", "stock_uom": "Nos", "conversion_factor": 1,
				"rate": 120, "schedule_date": "2026-12-03"}]}).insert()
		self.assertEqual(doc.items[0].rate, 120)
		self.assertEqual(doc.items[0].amount, 240)
		self.assertEqual(doc.grand_total, 240)


	def test_new_child_on_existing_stock_receipt_cannot_supply_hidden_costs(self):
		frappe.set_user(self.users["warehouse"])
		doc = self.stock_receipt().insert()
		doc.append("items", {**doc.items[0].as_dict(), "name": None, "basic_rate": 97531.25,
			"set_basic_rate_manually": 1})
		doc.save()
		self.assertEqual([row.basic_rate for row in doc.items], [97, 97])
		self.assertFalse(doc.items[1].set_basic_rate_manually)


	def test_cost_writer_and_disabled_policy_keep_native_manual_pricing(self):
		frappe.set_user(self.users["cost"])
		doc = self.stock_receipt(97531.25, manual=1).insert()
		self.assertEqual(doc.items[0].basic_rate, 97531.25)
		frappe.set_user("Administrator")
		frappe.db.set_single_value(policy.SETTINGS, "enabled", 0)
		frappe.clear_document_cache(policy.SETTINGS, policy.SETTINGS)
		# The native-only account keeps manual rates. The AKI warehouse profile has its
		# own protection even when the legacy responsibility switch is off.
		from client_akivision.utils.test_job_access import TestJobAccess
		native = TestJobAccess.user(roles=("Stock User",))
		frappe.set_user(native)
		doc = self.stock_receipt(4321, manual=1).insert()
		self.assertEqual(doc.items[0].basic_rate, 4321)


	def test_transferred_supplier_context_has_no_historical_price(self):
		frappe.db.set_value("Item Supplier", PREFIX+"ITEMSUPPLIER", {
			"custom_active_pricing_rule": PREFIX+"PRICE1", "custom_pricing_rule_summary": "QA historical price 128.50 CNY"})
		frappe.db.set_single_value(policy.SETTINGS, "procurement_scope", "Supplier")
		frappe.db.set_value("Supplier", PREFIX+"SUPPLIER1", "custom_responsible_buyer", self.users["newbuyer"])
		frappe.clear_document_cache(policy.SETTINGS, policy.SETTINGS)
		frappe.set_user(self.users["buyer"])
		response = self.rpc("client_akivision.api.purchase_items.get_purchase_item_context", item_code=PREFIX+"ITEM")
		self.assertEqual(response.get_json()["message"]["suppliers"], [])
		frappe.set_user(self.users["newbuyer"])
		rows = self.rpc("client_akivision.api.purchase_items.get_purchase_item_context",
			item_code=PREFIX+"ITEM").get_json()["message"]["suppliers"]
		self.assertEqual(rows[0]["pricing_rule"], PREFIX+"PRICE1")
		self.assertEqual(rows[0]["summary"], "QA historical price 128.50 CNY")


	def test_creator_scope_does_not_disclose_another_buyers_active_price(self):
		frappe.db.set_value("Item Supplier", PREFIX+"ITEMSUPPLIER", {
			"custom_active_pricing_rule": PREFIX+"PRICE1", "custom_pricing_rule_summary": "Other buyer's price"})
		frappe.db.set_value("Item Supplier Pricing Rule", PREFIX+"PRICE1", "owner", self.users["newbuyer"])
		frappe.set_user(self.users["buyer"])
		rows = self.rpc("client_akivision.api.purchase_items.get_purchase_item_context",
			item_code=PREFIX+"ITEM").get_json()["message"]["suppliers"]
		self.assertEqual(len(rows), 1)
		self.assertIsNone(rows[0]["pricing_rule"])
		self.assertIsNone(rows[0]["summary"])


	def test_stock_balance_aliases_hide_valuation_but_keep_authorized_costs(self):
		frappe.db.set_value("Stock Ledger Entry", PREFIX+"SLE1", {
			"posting_datetime": "2026-12-01 00:00:00", "qty_after_transaction": 19, "valuation_rate": 2468.75})
		for user, expected in (("buyer", 19), ("cost", [19, 2468.75])):
			frappe.set_user(self.users[user])
			for cmd in ("erpnext.stock.utils.get_stock_balance",
				"client_akivision.api.sales_product_item_details.get_stock_balance"):
				with self.subTest(user=user, cmd=cmd):
					response = self.rpc(cmd, item_code=PREFIX+"ITEM", warehouse=PREFIX+"W1",
						posting_date="2026-12-02", with_valuation_rate=True)
					self.assertEqual(response.get_json()["message"], expected)
		frappe.set_user(self.users["warehouse"])
		with self.assertRaises(frappe.PermissionError):
			self.rpc("client_akivision.api.sales_product_item_details.get_stock_balance",
				item_code=PREFIX+"ITEM", warehouse=PREFIX+"W2")


	def test_all_export_aliases_filter_child_costs_and_preserve_sales_prices(self):
		# Cost access does not itself grant the native export capability.
		user = frappe.get_doc("User", self.users["cost"])
		user.append("role_profiles", {"role_profile": "AKI Sales Lead"})
		user.save(ignore_permissions=True)
		record("Sales Order Item", PREFIX+"SOITEM", parent=PREFIX+"SO1", parenttype="Sales Order",
			parentfield="items", item_code=PREFIX+"ITEM", qty=1, rate=120,
			gross_profit=97531.25, valuation_rate=12345)
		for user, may_read_cost in (("lead", False), ("cost", True)):
			frappe.set_user(self.users[user])
			for cmd in ("frappe.core.doctype.data_export.exporter.export_data",
				"client_akivision.utils.access_policy_output.export_data",
				"client_akivision.utils.bom_cost_permissions.export_data"):
				with self.subTest(user=user, cmd=cmd):
					response = self.rpc(cmd, doctype="Sales Order", with_data=True,
						select_columns={"Sales Order": ["name", "grand_total"],
							"Sales Order Item": ["item_code", "rate", "gross_profit", "valuation_rate"]},
						filters={"name": PREFIX+"SO1"})
					csv = response.get_data(as_text=True)
					self.assertIn(PREFIX+"ITEM", csv)
					self.assertIn("120", csv)
					self.assertEqual("97531.25" in csv, may_read_cost)
					self.assertEqual("12345" in csv, may_read_cost)


	def test_desk_retry_reuses_only_the_upload_task(self):
		from uuid import uuid4
		from client_akivision.client_akivision.api.data_import import create_inline_import, discard_inline_import

		token = uuid4().hex
		first = create_inline_import("Sales Order", request_key=token)
		self.assertEqual(create_inline_import("Sales Order", request_key=token), first)
		self.assertNotEqual(create_inline_import("Sales Order", request_key=uuid4().hex)["name"], first["name"])
		with self.assertRaises(frappe.ValidationError):
			create_inline_import("Sales Order", request_key="invalid")
		with self.assertRaises(frappe.ValidationError):
			discard_inline_import(doctype="Sales Order")
		for key in (token, uuid4().hex):
			self.assertTrue(discard_inline_import(doctype="Sales Order", request_key=key)["discarded"])
			with self.assertRaises(frappe.ValidationError):
				create_inline_import("Sales Order", request_key=key)
		self.assertFalse(frappe.db.exists("Data Import", first["name"]))

	def test_desk_credit_limit_visibility_in_fields_and_filters(self):
		from client_akivision.utils import desk_data_export as export

		parent = PREFIX + "CUSTOMER1"
		record("Customer Credit Limit", PREFIX + "LIMIT", parent=parent, parenttype="Customer",
			parentfield="credit_limits", company=PREFIX + "COMPANY", credit_limit=997)
		columns = {"Customer": ["name"], "credit_limits": ["credit_limit"]}
		filters = [["Customer Credit Limit", "credit_limit", "=", 997]]
		for user, allowed in (("Administrator", True), (self.users["lead"], False)):
			frappe.set_user(user)
			with patch.object(frappe.permissions, "can_export", return_value=True):
				fields = {g["key"]: {f["fieldname"] for f in g["fields"]} for g in export.get_export_options("Customer")["groups"]}
				self.assertEqual("credit_limit" in fields.get("credit_limits", set()), allowed)
				if allowed:
					export.download_desk_export("Customer", columns, scope="filtered", filters=filters, file_type="CSV")
					self.assertIn("997", frappe.response.result)
				else:
					with self.assertRaises(frappe.PermissionError):
						export.download_desk_export("Customer", columns)
					with self.assertRaises(frappe.PermissionError):
						export.download_desk_export("Customer", {"Customer": ["name"]}, scope="filtered", filters=filters)


	def test_desk_export_applies_field_and_row_permissions(self):
		from client_akivision.utils import desk_data_export as export

		frappe.set_user(self.users["lead"])
		options = export.get_export_options("Sales Order")
		fields = {g["key"]: {f["fieldname"] for f in g["fields"]} for g in options["groups"]}
		self.assertIn("rate", fields["items"])
		self.assertNotIn("gross_profit", fields["items"])
		self.assertFalse(options["can_update"])
		export.download_desk_export("Sales Order", {"Sales Order": ["name", "grand_total"]},
			scope="selected", names=[PREFIX + "SO1"], file_type="CSV")
		self.assertIn(PREFIX + "SO1", frappe.response.result)
		for columns, mode in (({"Sales Order": ["name"], "items": ["gross_profit"]}, "view"),
			({"Sales Order": ["name"]}, "update")):
			with self.assertRaises(frappe.PermissionError):
				export.download_desk_export("Sales Order", columns, mode)
		frappe.set_user(self.users["sales"])
		visible = frappe.get_list("Sales Order", filters={"name": ["like", PREFIX + "%"]}, pluck="name")
		self.assertEqual(visible, [PREFIX + "SO1"])
		# Grant the test user the export right only, keeping their normal responsibility scope.
		with patch.object(frappe.permissions, "can_export", return_value=True):
			export.download_desk_export("Sales Order", {"Sales Order": ["name"]}, scope="selected",
				names=[PREFIX + "SO1", PREFIX + "SO2"], file_type="CSV")
		self.assertIn(PREFIX + "SO1", frappe.response.result)
		self.assertNotIn(PREFIX + "SO2", frappe.response.result)


	def test_desk_update_workbook_preserves_parent_and_child_ids(self):
		from contextlib import closing
		from io import BytesIO
		from tempfile import NamedTemporaryFile
		from openpyxl import load_workbook
		from frappe.core.doctype.data_import.importer import ImportFile
		from client_akivision.utils import desk_data_export as export

		order = PREFIX + "SO1"
		for idx in (1, 2):
			record("Sales Order Item", PREFIX + f"LINE{idx}", idx=idx, parent=order, parenttype="Sales Order",
				parentfield="items", item_code=PREFIX + "ITEM", qty=idx)
		fields = {"Sales Order": ["name"], "items": ["qty"]}
		export.download_desk_export("Sales Order", fields, purpose="update", scope="selected", names=[order])
		with closing(load_workbook(BytesIO(frappe.response.filecontent), read_only=True)) as workbook:
			rows = list(workbook.active.values)
		self.assertEqual(rows[1], (order, PREFIX + "LINE1", 1))
		self.assertEqual(rows[2], (None, PREFIX + "LINE2", 2))
		with NamedTemporaryFile(suffix=".xlsx") as tmp:
			tmp.write(frappe.response.filecontent)
			tmp.flush()
			importer = ImportFile("Sales Order", tmp.name, import_type="Update Existing Records", console=True)
		self.assertEqual([c.df.fieldname for c in importer.header.columns], ["name", "name", "qty"])
		payload = importer.get_payloads_for_import()[0].doc
		self.assertEqual(payload.name, order)
		self.assertEqual([(row.name, row.qty) for row in payload["items"]],
			[(PREFIX + "LINE1", 1), (PREFIX + "LINE2", 2)])

	def test_populated_update_round_trips_literal_order_number_and_terms(self):
		from tempfile import NamedTemporaryFile
		from frappe.core.doctype.data_import.importer import ImportFile
		from client_akivision.utils import desk_data_export as export

		order = PREFIX + "SO1"
		values = {"po_no": "AKI<REV>001", "terms": "<p><strong>30 days</strong></p>"}
		frappe.db.set_value("Sales Order", order, values.copy())
		for fmt, suffix in (("Excel", ".xlsx"), ("CSV", ".csv")):
			with self.subTest(fmt=fmt), NamedTemporaryFile(suffix=suffix) as tmp:
				export.download_desk_export("Sales Order", {"Sales Order": list(values)}, purpose="update",
					scope="selected", names=[order], file_type=fmt)
				data = frappe.response.filecontent if fmt == "Excel" else frappe.response.result.encode()
				tmp.write(data)
				tmp.flush()
				source = ImportFile("Sales Order", tmp.name, import_type="Update Existing Records", console=True)
				doc = source.get_payloads_for_import()[0].doc
				self.assertEqual({field: doc.get(field) for field in values}, values)


	def test_desk_product_scopes_and_empty_selection(self):
		from client_akivision.utils import desk_data_export as export
		from client_akivision.utils.item_categories import FINISHED_GOODS_ITEM_GROUP

		item = PREFIX + "PRODUCT"
		record("Item", item, item_code=item, item_group=FINISHED_GOODS_ITEM_GROUP, is_sales_item=1, disabled=0)
		purchase_item = PREFIX + "PURCHASE_FINISHED"
		record("Item", purchase_item, item_code=purchase_item, item_group=FINISHED_GOODS_ITEM_GROUP,
			is_sales_item=0, disabled=0)
		for scope, kwargs in (("selected", {"names": [item, PREFIX + "ITEM"]}),
			("filtered", {"filters": [["Item", "name", "like", PREFIX + "%"]]}), ("all", {})):
			export.download_desk_export("Item", {"Item": ["name"]}, scope=scope,
				file_type="CSV", product_table=1, **kwargs)
			self.assertIn(item, frappe.response.result)
			self.assertNotIn(PREFIX + "ITEM", frappe.response.result)
			self.assertNotIn(purchase_item, frappe.response.result)
		export.download_desk_export("Item", {"Item": ["name"]}, scope="selected", file_type="CSV",
			product_table=1, product_scope="all", names=[item, purchase_item, PREFIX + "ITEM"])
		self.assertIn(item, frappe.response.result)
		self.assertIn(purchase_item, frappe.response.result)
		self.assertNotIn(PREFIX + "ITEM", frappe.response.result)
		for scope in ("selected", "filtered"):
			with self.assertRaises(frappe.ValidationError):
				export.download_desk_export("Item", {"Item": ["name"]}, scope=scope)


	def test_product_export_requires_export_grant_for_both_ranges(self):
		from client_akivision.utils.document_export import download_document_export
		from client_akivision.utils.item_categories import FINISHED_GOODS_ITEM_GROUP

		# Sales leads now have the same finished-goods restriction as sales staff.
		settings = frappe.get_doc(policy.SETTINGS)
		settings.append("finished_item_groups", {"item_group": FINISHED_GOODS_ITEM_GROUP})
		self.enterContext(patch.object(policy, "settings", return_value=settings))
		item = PREFIX + "PRODUCT-NO-EXPORT"
		record("Item", item, item_code=item, item_group=FINISHED_GOODS_ITEM_GROUP, is_sales_item=1, disabled=0)
		frappe.set_user(self.users["lead"])
		self.assertIn(item, frappe.get_list("Item", filters={"name": item}, pluck="name"))
		read_only = frappe._dict(read=1, export=0, if_owner={})
		with patch("frappe.permissions.get_role_permissions", return_value=read_only):
			for args in ({"document_names": [item]}, {"filters": [["Item", "name", "=", item]]}):
				with self.subTest(args=args), self.assertRaises(frappe.PermissionError):
					download_document_export("Item", product_table=1, product_scope="all", **args)

	def test_item_export_owner_scope_intersects_requested_owner(self):
		from client_akivision.utils.document_export import download_document_export
		from client_akivision.utils.item_categories import FINISHED_GOODS_ITEM_GROUP

		own, other = (PREFIX + code for code in ("PRODUCT-OWN", "PRODUCT-OTHER"))
		for item, owner in ((own, frappe.session.user), (other, self.users["buyer"])):
			record("Item", item, item_code=item, item_group=FINISHED_GOODS_ITEM_GROUP, disabled=0, owner=owner)
		with patch("frappe.permissions.can_export", side_effect=lambda doctype, is_owner=False, **kwargs: is_owner):
			with patch("client_akivision.utils.document_export._response") as workbook:
				download_document_export("Item", document_names=[other, own], product_table=1, product_scope="all")
				self.assertEqual([row[0] for row in workbook.call_args.args[0][1:]], [own])
			with self.assertRaises(frappe.ValidationError):
				download_document_export("Item", filters={"owner": self.users["buyer"], "name": other})


	def test_legacy_import_template_cannot_export_populated_costs(self):
		frappe.set_user(self.users["lead"])
		for cmd in ("frappe.core.doctype.data_import.data_import.download_template",
			"client_akivision.utils.access_policy_output.download_template",
			"client_akivision.utils.bom_cost_permissions.download_template"):
			with self.subTest(cmd=cmd), self.assertRaises(frappe.PermissionError):
				self.rpc(cmd, doctype="Sales Order", export_records="all")


	def test_project_purchase_summary_requires_cost_and_hides_incomplete_total(self):
		from client_akivision.utils.project_purchasing import get_overview
		user = frappe.get_doc("User", self.users["buyer"])
		user.add_roles("Projects User")
		project = PREFIX + "PROJECT"
		frappe.db.set_value("Project", project, {"company": PREFIX + "COMPANY", "custom_project_leader": user.name})
		for number in (1, 2):
			po = PREFIX + f"PO{number}"
			frappe.db.set_value("Purchase Order", po, {"company": PREFIX + "COMPANY", "docstatus": 1, "project": project, "currency": "CNY"})
			record("Purchase Order Item", PREFIX + f"PI{number}", parent=po, parenttype="Purchase Order", parentfield="items", item_code=PREFIX + "ITEM", qty=1, net_amount=number * 100, base_net_amount=number * 100)
		frappe.set_user(user.name)
		with self.assertRaises(frappe.PermissionError):
			get_overview(project)
		frappe.set_user("Administrator")
		# This rollback-only profile has no existing users to update asynchronously.
		with patch("frappe.core.doctype.role_profile.role_profile.RoleProfile.queue_action"):
			profile = frappe.get_doc({"doctype": "Role Profile", "role_profile": PREFIX + "COST-ONLY", "roles": [{"role": policy.COST}]}).insert()
		user.append("role_profiles", {"role_profile": profile.name})
		user.save(ignore_permissions=True)
		frappe.set_user(user.name)
		result = get_overview(project)
		self.assertTrue(result["restricted"])
		self.assertIsNone(result["total"])
		self.assertEqual(result["visible_subtotal"], 100)
		self.assertEqual([row.purchase_order for row in result["rows"]], [PREFIX + "PO1"])

	def test_manufacturing_report_charts_match_responsible_users_list(self):
		from frappe.utils import get_first_day, get_last_day, today

		user = frappe.get_doc({
			"doctype": "User", "email": "aki-access-qa-manufacturing@example.invalid",
			"first_name": "Manufacturing QA", "send_welcome_email": 0, "user_type": "System User",
			"roles": [{"role": role} for role in ("Manufacturing User", policy.COST)],
		}).insert().name
		date = get_first_day(today())
		filters = dict(company=PREFIX + "COMPANY", from_date=str(date), to_date=str(get_last_day(date)),
			based_on="Planned Date", charts_based_on="Status")
		for doctype, report, fields in (
			("Work Order", "Work Order Summary", {"planned_start_date": date, "planned_end_date": date}),
			("Job Card", "Job Card Summary", {"posting_date": date}),
		):
			with self.subTest(doctype=doctype):
				frappe.set_user("Administrator")
				expected = set()
				for idx in range(23):
					name = PREFIX + doctype + str(idx)
					record(doctype, name, company=filters["company"], status="Completed", docstatus=1,
						owner=user if idx < 21 else self.users["other"], **fields)
					if idx < 22:
						expected.add(name)
					if idx == 21:
						record("ToDo", PREFIX + doctype + "-ASSIGN", reference_type=doctype,
							reference_name=name, allocated_to=user, status="Open")
				frappe.set_user(user)
				self.assertFalse(policy.is_admin())
				self.assertTrue(policy.can_view_costs())
				visible = frappe.get_list(doctype, filters={"company": filters["company"]}, pluck="name", limit=0)
				self.assertEqual(set(visible), expected)
				response = self.rpc("frappe.desk.query_report.run", report_name=report, filters=filters.copy(),
					ignore_prepared_report=True).get_json()["message"]
				details = response["result"][:-1] if response["add_total_row"] else response["result"]
				self.assertEqual({row["name"] for row in details}, expected)
				self.assertEqual(sum(sum(s["values"]) for s in response["chart"]["data"]["datasets"]), len(expected))

	def test_warehouse_confirmation_checks_entire_delivery_scope(self):
		from client_akivision.utils.automatic_delivery import confirm_dispatch
		for number in (1, 2):
			dn = record("Delivery Note", PREFIX + f"DN{number}", company=PREFIX + "COMPANY", customer=PREFIX + "CUSTOMER1", docstatus=1, custom_auto_fulfilment=1, custom_aki_dispatch_status="Awaiting Dispatch")
			record("Delivery Note Item", PREFIX + f"DNI{number}", parent=dn.name, parenttype=dn.doctype, parentfield="items", item_code=PREFIX + "ITEM", warehouse=PREFIX + f"W{number}", qty=1)
		frappe.set_user(self.users["warehouse"])
		confirm_dispatch(PREFIX + "DN1")
		confirm_dispatch(PREFIX + "DN1")
		self.assertEqual(frappe.db.get_value("Delivery Note", PREFIX + "DN1", "custom_aki_dispatched_by"), self.users["warehouse"])
		with self.assertRaises(frappe.PermissionError): confirm_dispatch(PREFIX + "DN2")
		self.assertEqual(frappe.db.get_value("Bin", PREFIX + "BIN1", "actual_qty"), 19)

	def test_legacy_pending_warehouse_submit_requires_operating_scope(self):
		from client_akivision.utils import sales_warehouse

		company, customer, user = PREFIX + "COMPANY", PREFIX + "CUSTOMER1", self.users["warehouse"]
		item = PREFIX + "ITEM"
		frappe.db.set_single_value(policy.SETTINGS, "enabled", 1)
		frappe.clear_document_cache(policy.SETTINGS, policy.SETTINGS)
		record("User Permission", PREFIX + "PENDING-COMPANY", user=user, allow="Company",
			for_value=company, apply_to_all_doctypes=1)
		frappe.clear_cache(user=user)
		order = record("Sales Order", PREFIX + "PENDING-SO", company=company, customer=customer,
			docstatus=1, status="To Deliver and Bill", **{sales_warehouse.PENDING: 1})
		drafts = []
		for number in (1, 2):
			warehouse = PREFIX + f"W{number}"
			source = record("Sales Order Item", PREFIX + f"PENDING-SOURCE{number}", parent=order.name,
				parenttype=order.doctype, parentfield="items", item_code=item, warehouse=warehouse)
			draft = record("Delivery Note", PREFIX + f"PENDING-DN{number}", company=company, customer=customer,
				custom_auto_fulfilment=1, **{sales_warehouse.STATUS: sales_warehouse.AWAITING,
					sales_warehouse.SOURCE: order.name})
			record("Delivery Note Item", PREFIX + f"PENDING-LINE{number}", parent=draft.name,
				parenttype=draft.doctype, parentfield="items", warehouse=warehouse, item_code=item,
				against_sales_order=order.name, so_detail=source.name)
			drafts.append(draft)

		frappe.set_user(user)
		self.assertFalse(frappe.has_permission("Customer", "read", doc=customer))
		self.assertTrue(drafts[0].has_permission("write"))
		self.assertTrue(drafts[0].has_permission("submit"))
		self.assertFalse(drafts[1].has_permission("submit"))
		frappe.set_user("Administrator")
		frappe.db.set_value("Sales Order", order.name, sales_warehouse.PENDING, 0)
		self.assertFalse(drafts[0].has_permission("submit", user=user))
		frappe.db.set_value("Sales Order", order.name, sales_warehouse.CONFIRMED_ON, frappe.utils.now_datetime())
		frappe.db.set_value("Delivery Note", drafts[1].name, sales_warehouse.STATUS, "")
		self.assertFalse(drafts[0].has_permission("submit", user=user))
		self.assertFalse(drafts[1].has_permission("submit", user=user))

		frappe.db.set_value("Delivery Note", drafts[0].name, sales_warehouse.STATUS, "")
		self.assertTrue(drafts[0].has_permission("write", user=user))
		self.assertTrue(drafts[0].has_permission("submit", user=user))
		frappe.db.set_value("Sales Order Item", PREFIX + "PENDING-SOURCE1", "warehouse", PREFIX + "W2")
		self.assertFalse(drafts[0].has_permission("submit", user=user))


	def test_inventory_reader_boot_and_report_are_scoped_with_or_without_responsibility_policy(self):
		from frappe.boot import get_bootinfo
		from client_akivision.utils import inventory_navigation, job_home

		reader = frappe.get_doc(dict(doctype="User", email="aki-access-qa-only-stock@example.invalid",
			first_name="Stock", send_welcome_email=0, user_type="System User",
			roles=[{"role": policy.STOCK_READER}])).insert(ignore_permissions=True)
		frappe.set_user(reader.name)
		boot = get_bootinfo()
		inventory_navigation.configure(boot)
		job_home.extend_bootinfo(boot)
		self.assertEqual(set(boot.workspace_sidebar_item), {"stock"})
		self.assertEqual([item["link_to"] for item in boot.workspace_sidebar_item["stock"]["items"]], ["Realtime Inventory"])
		self.assertEqual([icon["label"] for icon in boot.desktop_icons], ["Stock"])
		self.assertNotIn("Bin", boot.user.can_search)
		self.assertNotIn("Item Price", boot.user.can_search)
		self.assertEqual(boot.aki_job_home["target"]["entity"], "Realtime Inventory")
		self.assertEqual(boot.aki_job_home["target"]["kind"], "Report")
		for enabled in (True, False):
			with patch.object(policy, "enabled", return_value=enabled):
				data = self.rpc("frappe.desk.query_report.run", report_name="Realtime Inventory",
					filters=dict(company=PREFIX+"COMPANY", item_code=[PREFIX+"ITEM"], to_date="2026-12-01"),
					user="Administrator", custom_columns=[{"fieldname": "valuation_rate"}]).get_json()["message"]
				self.assertFalse(any(c["fieldname"] in ("valuation_rate", "stock_value") for c in data["columns"]))
				self.assertEqual({r["warehouse"] for r in data["result"] if isinstance(r, dict) and r.get("warehouse")},
					{PREFIX+"W1", PREFIX+"W2"})
				for row in data["result"]:
					self.assertNotIn("valuation_rate", row)
					self.assertNotIn("stock_value", row)

	def test_stock_value_requires_both_roles_in_report_list_and_print(self):
		from client_akivision.client_akivision.report.realtime_inventory import realtime_inventory as report
		from frappe.model import get_permitted_fields

		cost_only = frappe.get_doc(dict(doctype="User", email="aki-access-qa-cost-only@example.invalid",
			first_name="Cost", send_welcome_email=0, user_type="System User",
			roles=[{"role": r} for r in ("Stock User", policy.COST, policy.INVENTORY_VALUE)])).insert(ignore_permissions=True)
		for user, allowed in [(self.users["cost"], True), (self.users["warehouse"], False),
				(self.users["manager"], False), (cost_only.name, False), ("Administrator", True)]:
			frappe.set_user(user)
			self.assertEqual(policy.can_view_inventory_value(), allowed)
			permitted = get_permitted_fields("Bin")
			for name in ("stock_value", "valuation_rate"):
				self.assertEqual(name in permitted, allowed, user)
			doc = frappe.get_doc("Bin", PREFIX+"BIN1")
			with patch.object(policy, "enabled", return_value=False):
				output.before_print(doc)
				self.assertEqual(doc.stock_value, 1843 if allowed else None)
				self.assertEqual(doc.valuation_rate, 97 if allowed else None)
			if (all(frappe.has_permission(dt, "read") for dt in ("Bin", "Item", "Warehouse"))
				and frappe.has_permission("Company", "select")):
				columns, rows = report.execute(frappe._dict(company=PREFIX+"COMPANY", to_date="2026-12-01"))
				self.assertEqual("stock_value" in {col["fieldname"] for col in columns}, allowed)
				self.assertTrue(all(("valuation_rate" in row) == allowed for row in rows))
		self.assertEqual(frappe.db.get_value("Bin", PREFIX+"BIN1", "stock_value"), 1843)

	def test_inventory_csv_and_excel_follow_the_same_amount_permissions_as_desk(self):
		import csv
		from io import BytesIO, StringIO

		from frappe.desk.query_report import _export_query
		from openpyxl import load_workbook
		from client_akivision.utils.access_policy_inventory import export_query

		record("User Permission", PREFIX+"INV-CO", user=self.users["warehouse"], allow="Company",
			for_value=PREFIX+"COMPANY", apply_to_all_doctypes=1)
		for n, qty, rate in ((1, 19, 10), (2, 12, 20)):
			frappe.db.set_value("Stock Ledger Entry", PREFIX+f"SLE{n}", {
				"stock_value_difference": qty * rate, "stock_value": qty * rate, "valuation_rate": rate,
			})
		for role, expected in (("warehouse", False), ("cost", True)):
			frappe.set_user(self.users[role])
			for kind in ("CSV", "Excel"):
				params = frappe._dict(cmd="frappe.desk.query_report.export_query", report_name="Realtime Inventory",
					filters=dict(company=PREFIX+"COMPANY", item_code=[PREFIX+"ITEM"], to_date="2026-12-01"),
					file_format_type=kind, include_hidden_columns=1)
				if not expected:
					params.custom_columns = [{"fieldname": "valuation_rate"}]
				selected = role == "warehouse" and kind == "Excel"
				if selected:
					params.filters["warehouse"] = PREFIX+"W2"
				with patch.object(frappe.local, "form_dict", params):
					policy.auth_guard()
					with patch("frappe.desk.query_report.export_query", side_effect=lambda: _export_query(
						frappe.form_dict, {}, populate_response=False,
					)):
						_, _, content = export_query()
				if kind == "CSV":
					rows = list(csv.reader(StringIO(content.decode("utf-8-sig"))))
				else:
					book = load_workbook(BytesIO(content), read_only=True)
					rows = list(book.active.values)
					book.close()
				columns, *details, total = rows
				self.assertEqual(details[0][columns.index(frappe._("Item Code"))], PREFIX+"ITEM")
				self.assertEqual(float(total[columns.index(frappe._("Closing Stock Qty"))]), 12 if selected else 31)
				for label in ("Unit Cost", "Stock Value"):
					self.assertEqual(frappe._(label) in columns, expected, (kind, role, label))
				if expected:
					rate_column = columns.index(frappe._("Unit Cost"))
					self.assertEqual(sorted(float(row[rate_column]) for row in details), [10, 20])
					self.assertIn(total[rate_column], ("", None))
					self.assertEqual(float(total[columns.index(frappe._("Stock Value"))]), 430)

	def test_valuation_endpoint_checks_combined_permission_even_without_scope(self):
		cmd = "erpnext.stock.get_item_details.get_valuation_rate"
		args = {"item_code": PREFIX+"ITEM", "company": PREFIX+"COMPANY", "warehouse": PREFIX+"W1"}
		for enabled in (False, True):
			with patch.object(policy, "enabled", return_value=enabled):
				for role in ("warehouse", "buyer", "manager", "sales"):
					frappe.set_user(self.users[role])
					with self.assertRaises(frappe.PermissionError):
						self.rpc(cmd, **args)
				frappe.set_user(self.users["cost"])
				self.assertEqual(self.rpc(cmd, **args).get_json()["message"]["valuation_rate"], 97)
		frappe.set_user(self.users["warehouse"])
		with patch.object(policy, "enabled", return_value=False):
			item = self.rpc("erpnext.stock.doctype.item.item.get_item_details", item_code=PREFIX+"ITEM")
			self.assertNotIn("valuation_rate", item.get_json()["message"])

	def test_valuation_checks_an_implicit_warehouse_like_an_explicit_one(self):
		cmd = "erpnext.stock.get_item_details.get_valuation_rate"
		args = {"item_code": PREFIX+"ITEM", "company": PREFIX+"COMPANY"}
		user = self.users["cost"]
		record("User Permission", PREFIX+"COST-UP", user=user, allow="Warehouse",
			for_value=PREFIX+"W1", apply_to_all_doctypes=1)
		# A group default is resolved after Item permission checks, unlike a warehouse on the Item itself.
		record("Item Group", PREFIX+"GROUP", item_group_name=PREFIX+"GROUP", is_group=0)
		record("Item Default", PREFIX+"ITEM-DEFAULT", parent=PREFIX+"GROUP", parenttype="Item Group",
			parentfield="item_group_defaults", company=PREFIX+"COMPANY", default_warehouse=PREFIX+"W2")
		frappe.db.set_value("Item", PREFIX+"ITEM", "item_group", PREFIX+"GROUP")
		frappe.clear_document_cache("Item", PREFIX+"ITEM")
		frappe.clear_cache(user=user)
		frappe.set_user(user)
		self.assertEqual(self.rpc(cmd, warehouse=PREFIX+"W1", **args).get_json()["message"]["valuation_rate"], 97)
		for kwargs in ({}, {"warehouse": PREFIX+"W2"}):
			with self.assertRaises(frappe.PermissionError):
				self.rpc(cmd, **args, **kwargs)

	def test_item_details_omit_valuation_and_derived_profit_without_changing_native_values(self):
		from client_akivision.api.sales_product_item_details import get_item_details

		native = frappe._dict(rate=100, actual_qty=2, valuation_rate=40, stock_value=80, gross_profit=120)
		with patch("erpnext.stock.get_item_details.get_item_details", return_value=native):
			ctx = {"doctype": "Purchase Order", "item_code": PREFIX+"ITEM"}
			frappe.set_user(self.users["buyer"])
			self.assertEqual(get_item_details(ctx), {"rate": 100, "actual_qty": 2})
			frappe.set_user(self.users["cost"])
			self.assertEqual(get_item_details(ctx)["valuation_rate"], 40)
			self.assertEqual(get_item_details(ctx)["gross_profit"], 120)

	def test_disabling_a_source_role_revokes_derived_grant_without_resaving_users(self):
		from frappe.model import get_permitted_fields

		user = self.users["cost"]
		self.assertIn("stock_value", get_permitted_fields("Bin", user=user))
		role = frappe.get_doc("Role", policy.COST)
		role.disabled = 1
		role.save()
		frappe.set_user(user)
		self.assertNotIn(policy.INVENTORY_VALUE, policy.roles())
		self.assertFalse(policy.can_view_inventory_value())
		self.assertNotIn("stock_value", get_permitted_fields("Bin"))
		self.assertIn("actual_qty", get_permitted_fields("Bin"))

	def test_stale_inventory_grant_cannot_read_bin_data(self):
		user = self.users["cost"]
		frappe.db.delete("Has Role", {"parent": user, "parenttype": "User", "role": policy.COST})
		frappe.clear_cache(user=user)
		frappe.set_user(user)
		self.assertIn(policy.INVENTORY_VALUE, policy.roles())
		self.assertFalse(policy.can_view_inventory_value())
		for enabled in (False, True):
			with patch.object(policy, "enabled", return_value=enabled):
				self.assertFalse(frappe.get_list("Bin", filters={"name": PREFIX+"BIN1"}, fields=["stock_value"]))
				self.assertFalse(frappe.has_permission("Bin", "read", doc=PREFIX+"BIN1"))

	def test_reconciling_inventory_preserves_existing_grants_and_is_idempotent(self):
		from frappe.model import get_permitted_fields
		from client_akivision.utils.access_policy_setup import ensure_inventory_access

		previous = frappe.get_meta("Bin").get_field("valuation_rate").permlevel
		for owner in (0, 1):
			record("Custom DocPerm", PREFIX+f"GRANT-{owner}", parent="Bin", parenttype="DocType",
				parentfield="permissions", permlevel=previous, role="Stock User", read=1, if_owner=owner)
		frappe.clear_cache(doctype="Bin")
		ensure_inventory_access()
		selected = frappe.get_meta("Bin").get_field("valuation_rate").permlevel
		self.assertGreater(selected, 0)
		self.assertNotEqual(selected, previous)
		ensure_inventory_access()
		self.assertEqual(frappe.get_meta("Bin").get_field("stock_value").permlevel, selected)
		self.assertEqual(frappe.db.count("Custom DocPerm", {"parent": "Bin", "role": policy.INVENTORY_VALUE}), 1)
		for owner in (0, 1):
			self.assertTrue(frappe.db.exists("Custom DocPerm", PREFIX+f"GRANT-{owner}"))
		self.assertNotIn("stock_value", get_permitted_fields("Bin", user=self.users["warehouse"]))
		self.assertIn("stock_value", get_permitted_fields("Bin", user=self.users["cost"]))

	def test_inventory_value_role_removed_after_job_change(self):
		user = frappe.get_doc("User", self.users["cost"])
		self.assertIn(policy.INVENTORY_VALUE, {r.role for r in user.roles})
		user.set("role_profiles", [{"role_profile": "AKI Warehouse"}])
		user.save(ignore_permissions=True)
		frappe.set_user(user.name)
		self.assertFalse(policy.can_view_inventory_value())
		self.assertNotIn(policy.INVENTORY_VALUE, policy.roles())

	def test_selling_workspace_omits_item_price_but_buying_keeps_its_authorized_links(self):
		from frappe.desk.desktop import get_desktop_page

		def links(data):
			return {link["link_to"] for card in data["cards"]["items"] for link in card["links"]}

		for workspace in ("Selling", "Buying"):
			page = frappe.as_json({"name": workspace, "public": 1})
			before = links(get_desktop_page(page))
			result = self.rpc("frappe.desk.desktop.get_desktop_page", page=page).get_json()["message"]
			self.assertEqual(links(result), before - {"Item Price"} if workspace == "Selling" else before)

	def test_read_only_orders_hide_new_and_unrelated_menus(self):
		from frappe.boot import get_bootinfo
		from client_akivision.utils.inventory_navigation import configure

		reader = frappe.get_doc(dict(doctype="User", email="aki-access-qa-read-orders@example.invalid",
			first_name="Orders", send_welcome_email=0, user_type="System User",
			roles=[{"role": policy.SALES_READER}])).insert(ignore_permissions=True)
		frappe.set_user(reader.name)
		boot = get_bootinfo()
		configure(boot)
		self.assertEqual(set(boot.workspace_sidebar_item), {"selling"})
		self.assertNotIn("sales-order-entry", boot.page_info)
		self.assertNotIn("Sales Order", boot.user.can_create)
		self.assertEqual([row["link_to"] for row in boot.workspace_sidebar_item["selling"]["items"]], ["Sales Order"])


def run():
	suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestAccessPolicy)
	result = unittest.TextTestRunner(verbosity=2).run(suite)
	if not result.wasSuccessful():
		raise RuntimeError("AKI access policy regression failed")
	return {"passed": result.testsRun, "site": frappe.local.site}
