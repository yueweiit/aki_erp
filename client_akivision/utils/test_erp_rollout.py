"""Focused transaction tests; fixtures never survive a test case."""
import unittest
from uuid import uuid4
from unittest.mock import patch

import frappe
from frappe.client import save as save_document

from client_akivision.utils import project_purchasing as purchasing
from client_akivision.utils import supplier_numbering as numbering


class TestRollout(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.savepoint("erp_rollout_case")
		self.association_context = purchasing.association_change()
		self.association_context.__enter__()
		self.key = "AKI-QA-" + uuid4().hex[:8]

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="erp_rollout_case")
		self.association_context.__exit__(None, None, None)

	def supplier(self, code):
		doc = frappe.get_doc({"doctype": "Supplier", "name": code, "supplier_name": code,
			"custom_supplier_code": code})
		doc.db_insert()
		return doc

	def test_numbering_uses_historical_numeric_max_and_three_digits(self):
		with patch.object(numbering, "historical_maximum", return_value=57):
			frappe.db.sql("DELETE FROM `tabSeries` WHERE name=%s", numbering.SERIES)
			self.assertEqual(numbering.allocate(), "AKS058")
			self.assertEqual(numbering.allocate(), "AKS059")
			numbering.observe("AKS1000")
			self.assertEqual(numbering.allocate(), "AKS1001")

	def test_numbering_does_not_invent_missing_baseline(self):
		frappe.db.sql("DELETE FROM `tabSeries` WHERE name=%s", numbering.SERIES)
		with patch.object(numbering, "historical_maximum", return_value=None):
			with self.assertRaises(frappe.ValidationError):
				numbering.allocate()

	def test_verified_zero_baseline_is_distinct_from_missing_baseline(self):
		frappe.db.sql("DELETE FROM `tabSeries` WHERE name=%s", numbering.SERIES)
		with patch.object(numbering, "historical_maximum", return_value=0):
			self.assertEqual(numbering.allocate(), "AKS001")

	def test_history_reads_both_fields_without_renaming(self):
		self.supplier("AKS9")
		doc = self.supplier(self.key)
		maximum = numbering.historical_maximum() + 1
		frappe.db.set_value("Supplier", doc.name, "custom_supplier_code", f"AKS{maximum:03}")
		self.assertEqual(numbering.historical_maximum(), maximum)
		self.assertTrue(frappe.db.exists("Supplier", "AKS9"))

	def test_editing_legacy_supplier_preserves_its_identifier(self):
		for index, code in enumerate((None, self.key + "-OLD-CODE")):
			with self.subTest(code=code):
				name = f"{self.key}-LEGACY-{index}"
				frappe.get_doc({
					"doctype": "Supplier", "name": name, "supplier_name": "Previous name",
					"supplier_type": "Company", "custom_supplier_code": code,
				}).db_insert()
				supplier = frappe.get_doc("Supplier", name)
				supplier.supplier_name = "Updated name"
				supplier.custom_cooperation_status = "暂停合作"
				supplier.save()
				saved = frappe.get_doc("Supplier", name)
				self.assertEqual(saved.supplier_name, "Updated name")
				self.assertEqual(saved.custom_cooperation_status, "暂停合作")
				self.assertEqual(saved.custom_supplier_code, code)

	def test_editing_supplier_cannot_clear_an_existing_code(self):
		supplier = frappe.get_doc({
			"doctype": "Supplier", "supplier_name": "Supplier with code", "supplier_type": "Company",
			"custom_supplier_code": self.key,
		}).insert()
		supplier.custom_supplier_code = ""
		with self.assertRaises(frappe.ValidationError):
			supplier.save()
		self.assertEqual(frappe.db.get_value("Supplier", supplier.name, "custom_supplier_code"), self.key)

	def test_supplier_code_change_returns_renamed_document(self):
		payable = self.key + "-PAYABLE"
		company = frappe.get_doc({
			"doctype": "Company", "name": self.key, "company_name": self.key,
			"abbr": self.key[-5:], "default_currency": "CNY", "default_payable_account": payable,
		})
		company.db_insert()
		frappe.get_doc({
			"doctype": "Account", "name": payable, "account_name": payable, "company": company.name,
			"root_type": "Liability", "report_type": "Balance Sheet",
			"account_type": "Payable", "account_currency": "CNY", "is_group": 0,
		}).db_insert()
		supplier = frappe.get_doc({
			"doctype": "Supplier", "supplier_name": "Supplier with code", "supplier_type": "Company",
			"custom_supplier_code": self.key, "accounts": [{"company": company.name, "account": payable}],
		}).insert()
		old_name = supplier.name
		new_name = old_name + "-UPDATED"
		purchase = frappe.get_doc({
			"doctype": "Purchase Order", "name": self.key + "-PO", "company": company.name,
			"supplier": old_name, "currency": "CNY",
		})
		purchase.db_insert()

		supplier.custom_supplier_code = new_name
		with patch.object(frappe, "enqueue"):
			saved = save_document(supplier.as_json())

		self.assertEqual(saved.name, new_name)
		self.assertEqual(saved.custom_supplier_code, new_name)
		self.assertEqual(saved.accounts[0].parent, new_name)
		self.assertEqual(frappe.get_doc("Supplier", saved.name).supplier_name, supplier.supplier_name)
		self.assertEqual(frappe.db.get_value("Purchase Order", purchase.name, "supplier"), new_name)
		self.assertFalse(frappe.db.exists("Supplier", old_name))
		self.assertNotIn(("Supplier", old_name), frappe.flags.currently_saving)
		self.assertNotIn(("Supplier", new_name), frappe.flags.currently_saving)

	def fixtures(self):
		company = frappe.get_doc({"doctype": "Company", "name": self.key, "company_name": self.key,
			"abbr": self.key[-5:], "default_currency": "CNY"}); company.db_insert()
		project = frappe.get_doc({"doctype": "Project", "name": self.key, "project_name": self.key,
			"company": company.name}); project.db_insert()
		po = frappe.get_doc({"doctype": "Purchase Order", "name": self.key, "company": company.name,
			"docstatus": 1, "supplier": self.key, "currency": "USD", "conversion_rate": 7,
			"transaction_date": "2026-12-03", "status": "To Receive and Bill"}); po.db_insert()
		item = frappe.get_doc({"doctype": "Purchase Order Item", "name": self.key,
			"parent": po.name, "parenttype": po.doctype, "parentfield": "items", "idx": 1,
			"docstatus": 1, "item_code": self.key, "qty": 2, "net_amount": 20, "base_net_amount": 140}); item.db_insert()
		return project, po, item

	def test_project_amount_uses_net_amount_and_excludes_cancelled(self):
		project, po, item = self.fixtures()
		frappe.db.set_value("Purchase Order", po.name, "project", project.name)
		result = purchasing.get_overview(project.name)
		self.assertEqual(result["total"], 140)
		self.assertEqual(result["rows"][0]["net_amount"], 20)
		frappe.db.set_value("Purchase Order", po.name, "status", "Closed")
		self.assertEqual(purchasing.get_overview(project.name)["total"], 140)
		frappe.db.set_value("Purchase Order", po.name, "docstatus", 2)
		self.assertEqual(purchasing.get_overview(project.name)["total"], 0)

	def test_row_project_precedes_header_and_drafts_are_excluded(self):
		project, po, item = self.fixtures()
		other = frappe.get_doc({"doctype": "Project", "name": self.key + "-OTHER", "project_name": self.key + "-OTHER", "company": project.company})
		other.db_insert()
		frappe.db.set_value("Purchase Order", po.name, "project", project.name)
		frappe.db.set_value("Purchase Order Item", item.name, "project", other.name)
		self.assertEqual(purchasing.get_overview(project.name)["total"], 0)
		self.assertEqual(purchasing.get_overview(other.name)["total"], 140)
		frappe.db.set_value("Purchase Order", po.name, "docstatus", 0)
		self.assertEqual(purchasing.get_overview(other.name)["total"], 0)

	def test_historical_mapping_does_not_change_purchase_or_duplicate_native(self):
		project, po, item = self.fixtures()
		row = project.append("custom_purchase_links", {"purchase_order": po.name, "purchase_order_item": item.name})
		purchasing.validate_links(project)
		row.name = self.key; row.db_insert()
		self.assertEqual(purchasing.get_overview(project.name)["total"], 140)
		self.assertFalse(frappe.db.get_value("Purchase Order", po.name, "project"))
		frappe.db.set_value("Purchase Order Item", item.name, "project", project.name)
		self.assertEqual(purchasing.get_overview(project.name)["total"], 140)
		with self.assertRaises(frappe.ValidationError): purchasing.validate_links(project)

	def test_conflicting_company_and_duplicate_rows_rejected(self):
		project, po, item = self.fixtures()
		project.append("custom_purchase_links", {"purchase_order": po.name, "purchase_order_item": item.name})
		project.company = "OTHER"
		with self.assertRaises(frappe.ValidationError): purchasing.validate_links(project)
		project.company = po.company
		project.append("custom_purchase_links", {"purchase_order": po.name, "purchase_order_item": item.name})
		with self.assertRaises(frappe.ValidationError): purchasing.validate_links(project)

	def test_project_amount_denies_guest(self):
		project, _, _ = self.fixtures()
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError): purchasing.get_overview(project.name)

	def test_database_conflicts_request_whole_background_job_retry(self):
		from client_akivision.utils import automatic_delivery
		for exception in (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
			with patch.object(automatic_delivery, "_process", side_effect=exception), patch.object(frappe.db, "rollback") as rollback:
				with self.assertRaises(frappe.RetryBackgroundJobError): automatic_delivery.process("QA")
				rollback.assert_called_once_with()

	def test_direct_child_writes_cannot_bypass_association_audit(self):
		project, po, item = self.fixtures()
		row = project.append("custom_purchase_links", {"purchase_order": po.name, "purchase_order_item": item.name})
		previous = frappe.flags.aki_purchase_link_change
		try:
			frappe.flags.aki_purchase_link_change = False
			with self.assertRaisesRegex(frappe.ValidationError, "audited purchase association"):
				row.insert()
			row.name = self.key; row.db_insert()
			with self.assertRaisesRegex(frappe.ValidationError, "audited purchase association"):
				frappe.delete_doc("Project Purchase Link", row.name)
		finally:
			frappe.flags.aki_purchase_link_change = previous

	def test_unmigrated_sites_do_not_write_dispatch_columns(self):
		from client_akivision.utils import automatic_delivery
		with patch.object(frappe, "get_meta") as meta, patch.object(frappe.db, "set_value") as write:
			meta.return_value.has_field.return_value = False
			automatic_delivery.delivery_cancelled(frappe._dict(custom_auto_fulfilment=1))
			write.assert_not_called()
			with self.assertRaises(frappe.ValidationError): automatic_delivery.confirm_dispatch("QA")
