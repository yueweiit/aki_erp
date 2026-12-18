"""Regression for operational handoffs under the enabled responsibility policy."""
import unittest
from unittest.mock import Mock, patch

import frappe

from client_akivision.utils import access_policy as policy
from client_akivision.utils import access_policy_output as output
from client_akivision.utils.project_permissions import validate_project_finance_access, native_stock_project_costs
from client_akivision.utils import test_access_policy as fixtures

PREFIX = fixtures.PREFIX
record = fixtures.record


class TestFlowHandoffs(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		fixtures.TestAccessPolicy.setUpClass.__func__(cls)
		record("Has Role", PREFIX+"WAREHOUSE-ROLE", parent=cls.users["warehouse"], parenttype="User", parentfield="roles", role="AKI Warehouse Operator")
		frappe.clear_cache(user=cls.users["warehouse"])
		for key, profile in (("production", "AKI Production"), ("quality", "AKI Quality"), ("engineer", "AKI Engineering")):
			user = frappe.get_doc({"doctype": "User", "email": f"flow-fix-{key}@example.invalid", "first_name": key,
				"enabled": 1, "send_welcome_email": 0, "user_type": "System User", "role_profiles": [{"role_profile": profile}]}).insert()
			cls.users[key] = user.name
		record("User Permission", PREFIX+"PRODUCTION-UP", user=cls.users["production"], allow="Warehouse", for_value=PREFIX+"W1", apply_to_all_doctypes=1)

	tearDownClass = classmethod(fixtures.TestAccessPolicy.tearDownClass.__func__)
	setUp = fixtures.TestAccessPolicy.setUp
	tearDown = fixtures.TestAccessPolicy.tearDown

	def purchase(self, number=1):
		name = PREFIX+f"PO{number}"
		frappe.db.set_value("Purchase Order", name, {"company": PREFIX+"COMPANY", "docstatus": 1, "currency": "CNY", "conversion_rate": 1, "additional_discount_percentage": 5})
		record("Purchase Order Item", PREFIX+f"POI{number}", parent=name, parenttype="Purchase Order", parentfield="items",
			item_code=PREFIX+"ITEM", warehouse=PREFIX+f"W{number}", qty=2, rate=23, amount=46)
		return name

	def receipt(self, number=1):
		name = PREFIX+f"PR{number}"
		record("Purchase Receipt", name, company=PREFIX+"COMPANY", docstatus=1, supplier=PREFIX+f"SUPPLIER{number}",
			owner=self.users["buyer"], custom_aki_quarantine_receipt=1)
		record("Purchase Receipt Item", PREFIX+f"PRI{number}", parent=name, parenttype="Purchase Receipt", parentfield="items",
			item_code=PREFIX+"ITEM", warehouse=PREFIX+f"W{number}", qty=2, stock_qty=2)
		return name

	def test_production_can_request_material_without_purchase_order_authority(self):
		frappe.set_user(self.users["production"])
		for right in ("read", "create", "submit"):
			self.assertTrue(frappe.has_permission("Material Request", right))
		self.assertTrue(frappe.has_permission("Company", "select", doc=PREFIX+"COMPANY"))
		self.assertFalse(frappe.has_permission("Company", "write", doc=PREFIX+"COMPANY"))
		self.assertFalse(frappe.has_permission("Purchase Order", "create"))
		self.assertFalse(policy.can_view_costs())

	def test_warehouse_can_read_own_warehouse_purchase_but_not_cross_warehouse_or_edit(self):
		one, two = self.purchase(1), self.purchase(2)
		frappe.set_user(self.users["warehouse"])
		self.assertTrue(frappe.has_permission("Purchase Order", "read", doc=one))
		self.assertFalse(frappe.has_permission("Purchase Order", "read", doc=two))
		self.assertFalse(frappe.has_permission("Purchase Order", "write", doc=one))
		self.assertTrue(frappe.has_permission("Supplier", "read", doc=PREFIX+"SUPPLIER1"))
		self.assertFalse(frappe.has_permission("Supplier", "read", doc=PREFIX+"SUPPLIER2"))
		self.assertEqual([r.name for r in frappe.get_list("Purchase Order")], [one])
		from frappe.model import get_permitted_fields
		self.assertNotIn("grand_total", get_permitted_fields("Purchase Order"))
		self.assertNotIn("rate", get_permitted_fields("Purchase Order Item", parenttype="Purchase Order"))
		fields = output.export_fields({"Purchase Order": ["name", "grand_total"], "Purchase Order Item": ["rate", "qty"]}, "Purchase Order")
		self.assertEqual(fields["Purchase Order"], ["name"])
		self.assertEqual(fields["Purchase Order Item"], ["qty"])
		self.assertNotIn("tax_amount", get_permitted_fields("Purchase Taxes and Charges", parenttype="Purchase Order"))
		self.assertNotIn("payment_amount", get_permitted_fields("Payment Schedule", parenttype="Purchase Order"))
		self.assertNotIn("tax_amount", fields.get("Purchase Taxes and Charges", []))

	def test_quality_reads_quarantine_sources_without_write_or_costs(self):
		name = self.receipt()
		frappe.set_user(self.users["quality"])
		self.assertTrue(frappe.has_permission("Purchase Receipt", "read", doc=name))
		self.assertFalse(frappe.has_permission("Purchase Receipt", "write", doc=name))
		self.assertTrue(frappe.has_permission("Warehouse", "read", doc=PREFIX+"W1"))
		self.assertTrue(frappe.has_permission("BOM", "read"))
		self.assertTrue(frappe.has_permission("Stock Settings", "read"))
		self.assertFalse(frappe.has_permission("Stock Settings", "write"))
		self.assertIn("grand_total", output.protected_fields("Purchase Receipt"))
		frappe.db.set_value("Purchase Receipt", name, "custom_aki_quarantine_receipt", 0)
		self.assertFalse(frappe.has_permission("Purchase Receipt", "read", doc=name))

	def test_warehouse_inspection_access_tracks_exact_source_warehouse(self):
		for number in (1, 2):
			name = self.receipt(number)
			record("Quality Inspection", PREFIX+f"QI{number}", company=PREFIX+"COMPANY", docstatus=1,
				reference_type="Purchase Receipt", reference_name=name, custom_aki_source_row=PREFIX+f"PRI{number}",
				item_code=PREFIX+"ITEM", owner=self.users["quality"])
		frappe.set_user(self.users["warehouse"])
		self.assertTrue(frappe.has_permission("Quality Inspection", "read", doc=PREFIX+"QI1"))
		self.assertFalse(frappe.has_permission("Quality Inspection", "read", doc=PREFIX+"QI2"))
		self.assertFalse(frappe.has_permission("Quality Inspection", "write", doc=PREFIX+"QI1"))
		frappe.db.set_value("Quality Inspection", PREFIX+"QI1", "item_code", PREFIX+"OTHER")
		self.assertFalse(frappe.has_permission("Quality Inspection", "read", doc=PREFIX+"QI1"))

	def test_unlinked_work_order_gets_scoped_production_assignment_once(self):
		from client_akivision.utils.automatic_delivery import assign_production
		work = record("Work Order", PREFIX+"WO", company=PREFIX+"COMPANY", fg_warehouse=PREFIX+"W1", owner="Administrator", custom_auto_fulfilment=1)
		result = {"issues": []}
		assign_production(work, result); assign_production(work, result)
		self.assertEqual(result["issues"], [])
		self.assertEqual(frappe.db.count("ToDo", {"reference_type": "Work Order", "reference_name": work.name}), 1)
		self.assertEqual(frappe.db.get_value("ToDo", {"reference_type": "Work Order", "reference_name": work.name}, "allocated_to"), self.users["production"])
		self.assertTrue(frappe.has_permission("Work Order", "read", doc=work, user=self.users["production"]))
		from client_akivision.utils.automatic_delivery import sync_production_task
		frappe.db.set_value("Work Order", work.name, "status", "Completed")
		sync_production_task(work)
		self.assertEqual(frappe.db.get_value("ToDo", {"reference_type": "Work Order", "reference_name": work.name}, "status"), "Closed")

	def test_project_invitation_without_outgoing_email_remains_pending(self):
		from client_akivision.overrides.project import ProjectInvitationMixin
		class Base:
			def send_welcome_email(self):
				raise AssertionError("No email should be attempted without an outgoing account")
		class Project(ProjectInvitationMixin, Base):
			users = [frappe._dict(welcome_email_sent=0)]
		with patch("client_akivision.overrides.project.EmailAccount.find_outgoing", return_value=None), patch("frappe.msgprint") as message:
			Project().send_welcome_email()
			message.assert_called_once()
			self.assertEqual(Project.users[0].welcome_email_sent, 0)

	@patch("frappe.sendmail")
	def test_timesheet_updates_project_without_sending_invitations(self, sendmail):
		company = PREFIX + "COMPANY"
		project = frappe.get_doc({
			"doctype": "Project",
			"project_name": PREFIX + "TIMESHEET-PROJECT",
			"custom_project_code": PREFIX + "TIMESHEET-PROJECT",
			"company": company,
		}).insert()
		member = record(
			"Project User", PREFIX + "TIMESHEET-PROJECT-MEMBER",
			parent=project.name, parenttype="Project", parentfield="users", idx=1,
			user=self.users["engineer"], welcome_email_sent=0,
		)
		timesheet = frappe.get_doc({
			"doctype": "Timesheet",
			"company": company,
			"parent_project": project.name,
			"time_logs": [{
				"project": project.name,
				"from_time": "2026-12-01 09:00:00",
				"to_time": "2026-12-01 11:00:00",
				"hours": 2,
			}],
		}).insert()

		with patch("client_akivision.overrides.project.EmailAccount.find_outgoing", return_value=object()) as account:
			timesheet = frappe.get_doc("Timesheet", timesheet.name)
			timesheet.submit()
			sendmail.assert_not_called()
			self.assertEqual(frappe.db.get_value("Timesheet", timesheet.name, "docstatus"), 1)
			self.assertEqual(frappe.db.get_value("Project", project.name, "actual_time"), 2)

			timesheet.reload().save()
			self.assertEqual(frappe.db.get_value("Project", project.name, "actual_time"), 2)

			timesheet.reload().cancel()
			self.assertEqual(frappe.db.get_value("Timesheet", timesheet.name, "docstatus"), 2)
			self.assertEqual(frappe.utils.flt(frappe.db.get_value("Project", project.name, "actual_time")), 0)
			self.assertEqual(frappe.db.get_value("Project User", member.name, "welcome_email_sent"), 0)
			account.assert_not_called()
			sendmail.assert_not_called()

	def test_timesheet_project_update_restores_invitation_context_on_error(self):
		from client_akivision.overrides.project import ProjectInvitationMixin, TimesheetProjectUpdateMixin

		class NativeProject:
			send_welcome_email = Mock()

		class Project(ProjectInvitationMixin, NativeProject):
			users = [frappe._dict(welcome_email_sent=0)]

		project = Project()

		class NativeTimesheet:
			def update_task_and_project(self):
				project.send_welcome_email()
				raise frappe.ValidationError

		class Timesheet(TimesheetProjectUpdateMixin, NativeTimesheet):
			pass

		with patch("client_akivision.overrides.project.EmailAccount.find_outgoing", return_value=object()) as account:
			with self.assertRaises(frappe.ValidationError):
				Timesheet().update_task_and_project()
			account.assert_not_called()
			NativeProject.send_welcome_email.assert_not_called()
			self.assertEqual(project.users[0].welcome_email_sent, 0)

			project.send_welcome_email()
			NativeProject.send_welcome_email.assert_called_once()

	def test_project_guard_normalizes_zero_but_rejects_direct_cost_and_budget_edits(self):
		old = frappe._dict(total_costing_amount=0, total_consumed_material_cost=0, estimated_costing=100)
		doc = frappe.get_doc({"doctype": "Project", "name": PREFIX+"PROJECT", **old})
		doc.total_costing_amount = None
		with patch.object(doc, "get_doc_before_save", return_value=old), patch("client_akivision.utils.project_permissions.is_project_finance_user", return_value=False):
			validate_project_finance_access(doc)
			doc.total_consumed_material_cost = 40
			with self.assertRaises(frappe.PermissionError): validate_project_finance_access(doc)
			entry = frappe.get_doc({"doctype": "Stock Entry", "items": [{"project": doc.name}]})
			with native_stock_project_costs(entry):
				validate_project_finance_access(doc)
				doc.estimated_costing = 200
				with self.assertRaises(frappe.PermissionError): validate_project_finance_access(doc)
			doc.estimated_costing = 100
			with self.assertRaises(frappe.PermissionError): validate_project_finance_access(doc)

	def test_receipt_cannot_change_prices_or_use_unrelated_supplier(self):
		po = self.purchase()
		frappe.set_user(self.users["warehouse"])
		doc = frappe.get_doc({"doctype": "Purchase Receipt", "company": PREFIX+"COMPANY", "supplier": PREFIX+"SUPPLIER1",
			"items": [{"item_code": PREFIX+"ITEM", "qty": 2, "rate": 9999, "warehouse": PREFIX+"W1",
				"purchase_order": po, "purchase_order_item": PREFIX+"POI1"}]})
		doc.conversion_rate = 999
		doc.additional_discount_percentage = 90
		doc.append("taxes", {"charge_type": "Actual", "tax_amount": 9999})
		policy.preserve_receipt_prices(doc)
		self.assertEqual(doc.items[0].rate, 23)
		self.assertEqual(doc.conversion_rate, 1)
		self.assertEqual(doc.additional_discount_percentage, 5)
		self.assertEqual(doc.taxes, [])
		doc.supplier = PREFIX+"SUPPLIER2"
		with self.assertRaises(frappe.PermissionError): policy.preserve_receipt_prices(doc)

	def test_generic_price_autowrite_does_not_block_order_rates_or_change_shared_prices(self):
		from erpnext.stock.get_item_details import insert_item_price
		from erpnext.stock.get_item_details import ItemDetailsCtx
		self.assertFalse(frappe.db.get_single_value("Stock Settings", "auto_insert_price_list_rate_if_missing"))
		frappe.set_user(self.users["buyer"])
		before = frappe.db.count("Item Price")
		ctx = ItemDetailsCtx(doctype="Purchase Order", item_code=PREFIX+"ITEM", supplier=PREFIX+"SUPPLIER1",
			price_list="Standard Buying", rate=123, currency="CNY", stock_uom="Nos")
		insert_item_price(ctx)
		self.assertEqual(frappe.db.count("Item Price"), before)

	def test_purchase_return_uses_original_receipt_price_and_native_reversed_taxes(self):
		po = self.purchase(); receipt = self.receipt()
		frappe.db.set_value("Purchase Receipt Item", PREFIX+"PRI1", "rate", 17)
		frappe.set_user(self.users["warehouse"])
		doc = frappe.get_doc({"doctype": "Purchase Receipt", "company": PREFIX+"COMPANY", "supplier": PREFIX+"SUPPLIER1",
			"is_return": 1, "return_against": receipt, "items": [{"item_code": PREFIX+"ITEM", "qty": -1, "rate": 999,
				"warehouse": PREFIX+"W1", "purchase_order": po, "purchase_order_item": PREFIX+"POI1", "purchase_receipt_item": PREFIX+"PRI1"}]})
		reversed_doc = frappe.get_doc({"doctype": "Purchase Receipt", "currency": "CNY", "conversion_rate": 1,
			"taxes": [{"charge_type": "Actual", "tax_amount": -5}]})
		with patch("erpnext.controllers.sales_and_purchase_return.make_return_doc", return_value=reversed_doc) as native_return:
			policy.preserve_receipt_prices(doc)
			native_return.assert_called_once_with("Purchase Receipt", receipt)
		self.assertEqual(doc.items[0].rate, 17)
		self.assertEqual(doc.taxes[0].tax_amount, -5)


	def test_combined_purchasing_warehouse_roles_keep_creator_scope(self):
		user = self.users["warehouse"]
		record("Has Role", PREFIX+"COMBINED-BUYER", parent=user, parenttype="User", parentfield="roles", role="Purchase User")
		frappe.clear_cache(user=user)
		frappe.db.set_value("Supplier", PREFIX+"SUPPLIER1", "custom_responsible_buyer", user)
		frappe.db.set_value("Purchase Order", PREFIX+"PO1", "owner", user)
		frappe.set_user(user)
		self.assertTrue(policy.matches("Supplier", PREFIX+"SUPPLIER1"))
		self.assertTrue(policy.matches("Purchase Order", PREFIX+"PO1"))
		self.assertFalse(policy.matches("Purchase Order", PREFIX+"PO2"))
