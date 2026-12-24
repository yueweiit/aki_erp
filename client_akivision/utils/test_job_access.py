"""Profile, Desk and write-permission regression on the disposable AKI site."""

from io import BytesIO
import unittest
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.boot import get_bootinfo
from frappe.handler import execute_cmd
from openpyxl import Workbook
from werkzeug.wrappers import Request

from client_akivision.client_akivision.api import data_import, operations_kpi, operations_kpi_export
from client_akivision.utils import access_policy as policy, access_policy_setup as setup
from client_akivision.utils import amount_protection, inventory_navigation, job_home, kpi_page_permissions
from client_akivision.utils import item_excel_import, item_product_identity as products
from client_akivision.utils.item_categories import FINISHED_GOODS_ITEM_GROUP
from client_akivision.utils.operations_kpi_cost_permissions import check_cost_dashboard_access
from client_akivision.utils.user_form import JOB_ROLE_FIELD


class TestJobAccess(unittest.TestCase):
	@staticmethod
	def user(*profiles, roles=()):
		doc = frappe.get_doc({
			"doctype": "User", "email": f"job-{uuid4().hex[:12]}@example.invalid",
			"first_name": "QA", "enabled": 1, "user_type": "System User", "send_welcome_email": 0,
			"role_profiles": [{"role_profile": name} for name in profiles],
		}).insert(ignore_permissions=True)
		if roles:
			doc.add_roles(*roles)
		return doc.name

	@staticmethod
	def cleanup_site():
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.clear_cache()

	@classmethod
	def setUpClass(cls):
		if frappe.local.site != "aki-access-qa.localhost":
			raise RuntimeError("This suite requires the disposable aki-access-qa.localhost site")
		cls.addClassCleanup(cls.cleanup_site)
		frappe.set_user("Administrator")
		# Exercise upgrades from the old profile without migrating the test site.
		if not frappe.db.exists("Role", setup.LEGACY_CREATOR):
			frappe.get_doc(doctype="Role", role_name=setup.LEGACY_CREATOR).insert()
		for parenttype, parent, role in (
			("Role Profile", "AKI Engineering", setup.LEGACY_CREATOR),
			("Page", "sales-products", policy.MAINTAINER),
			("Page", "operations-kpi-dashboard", policy.ADMIN),
		):
			link = dict(parenttype=parenttype, parent=parent, role=role, parentfield="roles")
			if not frappe.db.exists("Has Role", link):
				frappe.get_doc(doctype="Has Role", **link).db_insert()
				frappe.clear_document_cache(parenttype, parent)
		cls.engineer = cls.user("AKI Engineering")
		cls.manual = cls.user(roles=(setup.LEGACY_CREATOR, "Item Manager", "System Manager"))
		cls.inherited = frappe.db.exists("Has Role", {"parent": cls.engineer, "parenttype": "User",
			"role": setup.LEGACY_CREATOR, JOB_ROLE_FIELD: 1})
		setup.ensure_item_maintenance()
		setup.ensure_item_maintenance()
		cls.company = frappe.db.get_value("Company", {}, "name")
		cls.profiles = {name: cls.user(name) for name in setup.PROFILES if name != "AKI Engineering"}
		cls.profiles["AKI Engineering"] = cls.engineer
		cls.combined = cls.user("AKI Sales", "AKI Master Data")
		cls.business = cls.user(roles=(policy.ADMIN,))
		cls.cost = cls.user(roles=(policy.COST,))

	def tearDown(self):
		frappe.set_user("Administrator")

	def boot(self, user):
		frappe.set_user(user)
		boot = get_bootinfo()
		inventory_navigation.configure(boot)
		job_home.extend_bootinfo(boot)
		return boot

	def test_profile_migration_only_removes_inherited_roles(self):
		self.assertTrue(self.inherited)
		self.assertNotIn(setup.LEGACY_CREATOR, frappe.get_roles(self.engineer))
		self.assertIn("Projects User", frappe.get_roles(self.engineer))
		self.assertIn(setup.LEGACY_CREATOR, frappe.get_roles(self.manual))
		self.assertFalse(policy.can_maintain_items(self.manual))
		self.assertTrue(policy.can_maintain_items(self.combined))

	def test_profile_boot_and_home(self):
		for name, user in self.profiles.items():
			with self.subTest(profile=name):
				boot = self.boot(user)
				full = name in ("AKI Finance", "AKI General Management")
				master = name == "AKI Master Data"
				self.assertEqual(boot.aki_inventory["sales_summary"], name in ("AKI Sales", "AKI Sales Lead"))
				self.assertEqual(boot.aki_permission_policy["sales_samples"], name in ("AKI Sales", "AKI Sales Lead"))
				if name in ("AKI Sales", "AKI Sales Lead"):
					menu = {row.get("link_to") for row in boot.workspace_sidebar_item["selling"]["items"]}
					self.assertTrue({"Sample Loan Out", "Sample Loan In"}.issubset(menu))
					for dt in ("Sample Loan In", "Sample Loan In Return"):
						self.assertIn(dt, boot.user.can_read)
						for action in ("can_create", "can_write", "can_submit", "can_export"):
							self.assertNotIn(dt, boot.user[action])
					self.assertNotIn("Stock User", frappe.get_roles(user))
				self.assertEqual("operations-kpi-dashboard" in boot.page_info, full)
				self.assertEqual((boot.aki_job_home["target"] or {}).get("entity") == "operations-kpi-dashboard", full)
				if master:
					self.assertIn("sales-products", boot.page_info)
				if name == "AKI Engineering":
					self.assertEqual(boot.aki_job_home["target"]["entity"], "project-workbench")
				for action in ("can_create", "can_write", "can_import"):
					self.assertEqual("Item" in boot.user[action], master, action)

	def test_job_choices_use_current_permissions_and_only_remember_ordinary_jobs(self):
		manager = self.user("AKI Finance", "AKI Sales")
		for user, dashboard in ((self.combined, False), (manager, True)):
			with self.subTest(dashboard=dashboard), patch.object(frappe.local, "request", None, create=True):
				frappe.set_user(user)
				home = frappe.sessions.get()["aki_job_home"]
				if dashboard:
					self.assertEqual(home["target"]["entity"], "operations-kpi-dashboard")
					self.assertEqual([job["profile"] for job in home["jobs"]], ["AKI Sales"])
				else:
					self.assertIsNone(home["target"])
					self.assertEqual(
						{job["profile"] for job in home["jobs"]}, {"AKI Sales", "AKI Master Data"}
					)
				with self.assertRaises(frappe.PermissionError):
					job_home.choose_job("AKI Purchasing")
				selected = job_home.choose_job("AKI Sales")
				self.assertEqual(selected["entity"], "Sales Order")
				self.assertEqual(selected["view"], "pending")
				reloaded = frappe.sessions.get()["aki_job_home"]
				self.assertEqual(reloaded["target"], selected["home"]["target"])
				self.assertEqual(
					reloaded["target"]["entity"], "operations-kpi-dashboard" if dashboard else "Sales Order"
				)
				self.assertEqual(
					frappe.defaults.get_user_default(job_home.LAST_JOB_KEY),
					None if dashboard else "AKI Sales",
				)

	def test_kpi_page_cards_costs_and_company(self):
		page = frappe.get_doc("Page", "operations-kpi-dashboard")
		for user in (self.engineer, self.manual, self.business, self.cost, self.combined):
			frappe.set_user(user)
			self.assertFalse(page.is_permitted())
			for method in (operations_kpi.get_kpi_dashboard_data, operations_kpi.workspace_sales_amount,
					check_cost_dashboard_access, operations_kpi_export.export_kpi_dashboard):
				with self.assertRaises(frappe.PermissionError):
					method()
		frappe.set_user(self.profiles["AKI Finance"])
		self.assertTrue(page.is_permitted())
		self.assertIn("sales", operations_kpi.get_kpi_dashboard_data({"company": self.company}))
		with self.assertRaises(frappe.PermissionError):
			operations_kpi.get_kpi_dashboard_data({"company": "no-such-company"})
		with patch.object(amount_protection, "enabled", return_value=True):
			self.assertFalse(page.is_permitted())
			with self.assertRaises(frappe.PermissionError):
				operations_kpi.get_kpi_dashboard_data()

	def test_temporary_protection_also_filters_cached_boot(self):
		frappe.set_user(self.profiles["AKI Finance"])
		boot = get_bootinfo()
		with patch.object(amount_protection, "enabled", return_value=True):
			inventory_navigation.configure(boot)
			job_home.extend_bootinfo(boot)
			self.assertNotIn("operations-kpi-dashboard", boot.page_info)
			self.assertNotIn("sales-products", boot.page_info)
			self.assertNotIn("project-workbench", boot.page_info)
			self.assertFalse(boot.aki_permission_policy["cost_quotes"])
			self.assertNotIn("Product Cost Quotation", boot.user.can_search)
			self.assertFalse(set(boot.allowed_reports) - {"Realtime Inventory"})
			self.assertEqual((boot.aki_job_home["target"] or {}).get("entity"), "Project")
			with self.assertRaises(frappe.PermissionError):
				operations_kpi_export.export_kpi_dashboard()

	def test_warehouse_home_only_uses_permitted_stock_report_during_protection(self):
		frappe.set_user(self.profiles["AKI Warehouse"])
		boot = get_bootinfo()
		with patch.object(amount_protection, "enabled", return_value=True):
			inventory_navigation.configure(boot)
			job_home.extend_bootinfo(boot)
			self.assertFalse(boot.aki_inventory["details"])
			self.assertTrue(boot.aki_inventory["report"])
			meta = boot.aki_inventory["report_meta"]
			self.assertEqual(meta["name"], "Realtime Inventory")
			self.assertEqual(set(meta), {"name", "report_name", "report_type", "ref_doctype", "is_standard", "module"})
			self.assertNotIn("Bin", [r.get("link_to") for r in boot.workspace_sidebar_item["stock"]["items"]])
			self.assertEqual(boot.aki_job_home["target"]["entity"], "Realtime Inventory")
			boot.allowed_reports.pop("Realtime Inventory")
			job_home.extend_bootinfo(boot)
			self.assertIsNone(boot.aki_job_home["target"])

	def test_temporary_protection_removes_general_transfer_actions(self):
		for account in (self.profiles["AKI Master Data"], "Administrator"):
			frappe.set_user(account)
			boot = get_bootinfo()
			self.assertIn("Item", boot.user.can_import)
			with patch.object(amount_protection, "enabled", return_value=True):
				inventory_navigation.configure(boot)
			self.assertEqual(boot.user.can_import, [])
			self.assertEqual(boot.user.can_export, [])
			self.assertNotIn("Data Import", boot.user.can_read)
			self.assertNotIn("Data Export", boot.user.can_read)
			self.assertIn("Item", boot.user.can_read)

	def test_temporary_protection_rejects_general_transfer_requests(self):
		from client_akivision.utils import amount_guard

		frappe.set_user(self.profiles["AKI Master Data"])
		with patch.object(amount_protection, "enabled", return_value=True), patch.dict(frappe.flags), \
				patch.object(frappe.local, "form_dict", frappe._dict(doctype="Item")):
			for method in (
				"client_akivision.client_akivision.api.data_import.create_inline_import",
				"client_akivision.utils.desk_data_export.download_desk_export",
				"client_akivision.utils.document_export.download_document_export",
			):
				request = Request.from_values(path="/api/method/" + method, method="POST")
				with self.subTest(method=method), patch.object(frappe.local, "request", request, create=True):
					with self.assertRaises(frappe.PermissionError):
						amount_guard.authorize()
			# The controlled route still performs its own company and document checks.
			method = amount_guard.OUTPUT + "download"
			request = Request.from_values(path="/api/method/" + method, method="POST")
			with patch.object(frappe.local, "request", request, create=True):
				amount_guard.authorize()
				self.assertEqual(frappe.flags.aki_amount_route, method)

	def test_dedicated_timeout_viewer_loses_access_when_project_read_is_removed(self):
		viewer = kpi_page_permissions.PROJECT_TIMEOUT_VIEWER_ROLE
		account = self.user(roles=(viewer, "Projects User"))
		boot = self.boot(account)
		self.assertNotIn("operations-kpi-dashboard", boot.page_info)
		self.assertIn("project-progress-timeout", boot.page_info)
		self.assertIn("rows", operations_kpi.get_project_progress_timeout_data({"company": self.company}))
		frappe.set_user("Administrator")
		frappe.get_doc("User", account).remove_roles("Projects User")
		frappe.set_user(account)
		inventory_navigation.configure(boot)
		self.assertNotIn("project-progress-timeout", boot.page_info)
		with self.assertRaises(frappe.PermissionError):
			operations_kpi.get_project_progress_timeout_data({"company": self.company})

	def test_revoked_master_does_not_keep_write_or_import_actions(self):
		account = self.user("AKI Sales", "AKI Master Data")
		boot = self.boot(account)
		self.assertIn("Item", boot.user.can_create)
		frappe.set_user("Administrator")
		doc = frappe.get_doc("User", account)
		doc.set("role_profiles", [{"role_profile": "AKI Sales"}])
		doc.save()
		frappe.set_user(account)
		inventory_navigation.configure(boot)
		self.assertNotIn("Item", boot.user.can_create)
		self.assertNotIn("Item", boot.user.can_write)
		self.assertNotIn("Item", boot.user.can_import)
		with self.assertRaises(frappe.PermissionError):
			data_import.create_inline_import("Item")

	def test_legacy_and_management_roles_cannot_create_or_import_items(self):
		for user in (self.engineer, self.manual, self.profiles["AKI Finance"], self.profiles["AKI Sales"]):
			frappe.set_user(user)
			code = f"QA-NO-{uuid4().hex[:8]}"
			with self.assertRaises(frappe.PermissionError):
				products.create_sales_product(code, code, FINISHED_GOODS_ITEM_GROUP, item_excel_import.stock_uom())
			with self.assertRaises(frappe.PermissionError):
				data_import.create_inline_import("Item")
			with self.assertRaises(frappe.PermissionError):
				data_import._ensure_excel_item({"物料编码": code})
			with self.assertRaises(frappe.PermissionError):
				data_import._ensure_flat_bom_item({"drawing_no": code})
			with self.assertRaises(frappe.PermissionError):
				frappe.get_doc(doctype="Item", item_code=code, item_name=code,
					item_group=FINISHED_GOODS_ITEM_GROUP, stock_uom=item_excel_import.stock_uom()).insert(
						ignore_permissions=True)
			self.assertFalse(frappe.db.exists("Item", code))

	def test_item_maintenance_is_independent_of_responsibility_settings(self):
		for enabled in (False, True):
			with self.subTest(enabled=enabled), patch.object(policy, "enabled", return_value=enabled):
				frappe.set_user(self.profiles["AKI Sales"])
				self.assertFalse(policy.can_maintain_items())
				with self.assertRaises(frappe.PermissionError):
					policy.validate(frappe._dict(doctype="Data Import", reference_doctype="Item"))
				with self.assertRaises(frappe.PermissionError):
					policy.validate(frappe._dict(doctype="Product List"))
				self.assertTrue(policy.can_maintain_items("Administrator"))
				self.assertTrue(policy.can_maintain_items(self.combined))

	def test_master_and_combined_job_maintain_same_item(self):
		frappe.set_user(self.profiles["AKI Master Data"])
		code = f"QA-FG-{uuid4().hex[:8]}"
		uom = item_excel_import.stock_uom()
		args = frappe._dict(item_code=code, item_name=code, item_group=FINISHED_GOODS_ITEM_GROUP,
			stock_uom=uom, product_table=1, custom_internal_model=code, custom_external_model=code)
		request = Request.from_values(path="/api/method/" + policy.CREATE_PRODUCT, method="POST")
		with patch.object(frappe.local, "request", request, create=True), \
				patch.object(frappe.local, "form_dict", args):
			policy.before_request()
			policy.auth_guard()
			execute_cmd(policy.CREATE_PRODUCT)
		detail = products.get_sales_product_detail(code, "all")
		self.assertTrue(detail["can_edit"])
		self.assertFalse(detail["can_view_stock"])
		self.assertEqual(detail["stock"], {})
		with self.assertRaises(frappe.ValidationError):
			products.update_sales_product(code, "Changed", "Other", uom)
		self.assertEqual(products.get_sales_product_detail(code, "sellable")["product"].item_group,
			FINISHED_GOODS_ITEM_GROUP)
		frappe.set_user("Administrator")
		frappe.db.set_value("Item", code, "is_sales_item", 0)
		frappe.set_user(self.combined)
		products.update_sales_product(code, "Renamed", FINISHED_GOODS_ITEM_GROUP, uom)
		self.assertEqual(frappe.db.get_value("Item", code, ["item_name", "is_sales_item"]), ("Renamed", 0))
		frappe.set_user(self.profiles["AKI Sales"])
		with self.assertRaises(frappe.PermissionError):
			products.update_sales_product(code, "Denied", FINISHED_GOODS_ITEM_GROUP, uom)
		self.assertFalse(frappe.has_permission("Item", "write", doc=frappe.get_doc("Item", code)))

	def test_product_creation_exemption_does_not_cover_other_links(self):
		self.assertTrue(policy.enabled())
		missing = "QA-UNKNOWN-" + uuid4().hex
		method = "client_akivision.utils.item_product_identity.get_sales_product_detail"
		request = Request.from_values(path="/api/method/" + method, method="POST")
		frappe.set_user(self.profiles["AKI Master Data"])
		with patch.object(frappe.local, "request", request, create=True), \
				patch.object(frappe.local, "form_dict", frappe._dict(cmd=policy.CREATE_PRODUCT, item_code=missing)), \
				self.assertRaises(frappe.DoesNotExistError):
			policy.auth_guard()
		request = Request.from_values(path="/api/method/" + policy.CREATE_PRODUCT, method="POST")
		with patch.object(frappe.local, "request", request, create=True), \
				patch.object(frappe.local, "form_dict", frappe._dict(item_code=missing, args={"item_code": missing})), \
				self.assertRaises(frappe.DoesNotExistError):
			policy.auth_guard()
		frappe.set_user(self.engineer)
		with patch.object(frappe.local, "request", request, create=True), \
				patch.object(frappe.local, "form_dict", frappe._dict(item_code=missing)), \
				self.assertRaises(frappe.PermissionError):
			policy.auth_guard()

	def test_master_inline_import_without_sales_or_stock_role(self):
		frappe.set_user(self.profiles["AKI Master Data"])
		code = f"QA-IMP-{uuid4().hex[:8]}"
		book = Workbook()
		book.active.append(list(item_excel_import.HEADERS))
		book.active.append([FINISHED_GOODS_ITEM_GROUP, code, code])
		output = BytesIO()
		book.save(output)
		file = frappe.get_doc(doctype="File", file_name=code + ".xlsx", is_private=1,
			content=output.getvalue()).insert()
		task = data_import.create_inline_import("Item")
		preview = data_import.preview_inline_import(task["name"], file.file_url)
		self.assertEqual(preview["warnings"], [])
		with patch.object(frappe.db, "commit"):
			result = data_import.run_inline_import(task["name"])
		self.assertEqual(result["status"], "Success")
		self.assertTrue(frappe.db.exists("Item", code))
