"""Transaction tests for customer numbering through native Customer creation."""

import unittest
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.client import insert
from frappe.core.doctype.file.file import File
from frappe.model.rename_doc import rename_doc
from openpyxl import Workbook

from client_akivision.client_akivision.api import data_import
from client_akivision.utils import customer_numbering as numbering
from client_akivision.utils import party_numbering, supplier_numbering
from client_akivision.utils.customer_excel_import import save_row


class TestCustomerNumbering(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.savepoint("aki_customer_numbering_case")
		self.addCleanup(frappe.clear_messages)
		self.addCleanup(frappe.db.value_cache[numbering.SETTINGS].clear)
		self.addCleanup(frappe.db.rollback, save_point="aki_customer_numbering_case")
		self.label = f"AKI-CUSTOMER-QA-{uuid4().hex[:8]}"

	def set_numbering(self, enabled, baseline=""):
		frappe.db.set_single_value(numbering.SETTINGS, {
			numbering.ENABLED_FIELD: int(enabled),
			numbering.BASELINE_FIELD: baseline,
		})
		frappe.db.value_cache[numbering.SETTINGS].clear()

	def new_customer(self, **fields):
		return insert({
			"doctype": "Customer",
			"customer_name": self.label,
			"customer_type": "Company",
			"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
			"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name"),
			**fields,
		})

	def workbook(self, headers, rows):
		book = Workbook()
		book.active.append(headers)
		for row in rows:
			book.active.append(row)
		content = BytesIO()
		book.save(content)
		filename = f"{uuid4().hex}.xlsx"
		file = frappe.get_doc({
			"doctype": "File", "name": filename, "file_name": filename,
			"file_url": f"/private/files/{filename}", "is_private": 1,
		})
		file.db_insert()
		return file.file_url, content.getvalue()

	def test_requires_confirmed_baseline_and_uses_ac000(self):
		settings = frappe.get_single(numbering.SETTINGS)
		settings.set(numbering.ENABLED_FIELD, 1)
		settings.set(numbering.BASELINE_FIELD, "")
		with (
			patch.object(numbering, "SERIES", self.label),
			patch.object(numbering, "historical_maximum", return_value=None),
		):
			with self.assertRaises(frappe.ValidationError):
				numbering.validate_settings(settings)
			settings.set(numbering.BASELINE_FIELD, "AC000")
			numbering.validate_settings(settings)
			self.set_numbering(True, "AC000")
			self.assertEqual(numbering.allocate(), "AC001")
			self.assertEqual(numbering.allocate(), "AC002")

	def test_reads_history_from_ids_and_codes_and_preserves_existing_identity(self):
		self.set_numbering(True)
		start = max(numbering.historical_maximum() or 0, party_numbering.lock_sequence(numbering.SERIES))
		old_id = f"AC{start + 1}"
		old_code = f"AC{start + 2:03}"
		for name, code in ((old_id, None), (self.label, old_code)):
			frappe.get_doc({
				"doctype": "Customer", "name": name, "customer_name": name,
				"customer_type": "Company", "custom_customer_code": code,
			}).db_insert()
		self.assertEqual(numbering.historical_maximum(), start + 2)
		created = self.new_customer(custom_customer_code="IGNORED-DURING-AUTO-NUMBERING")
		self.assertEqual(created.name, f"AC{start + 3:03}")
		self.assertEqual(created.custom_customer_code, created.name)
		self.assertEqual(created.customer_name, self.label)
		self.assertTrue(frappe.db.exists("Customer", old_id))
		old_customer = frappe.get_doc("Customer", self.label)
		old_customer.customer_name = self.label + " UPDATED"
		old_customer.save()
		self.assertEqual(old_customer.name, self.label)
		self.assertEqual(old_customer.custom_customer_code, old_code)

	def test_workbook_import_keeps_explicit_codes_and_advances_only_customer_series(self):
		self.set_numbering(True, "AC000")
		supplier_counter = frappe.db.get_value("Series", supplier_numbering.SERIES, "current", order_by="name")
		start = party_numbering.lock_sequence(numbering.SERIES)
		imported_value = max(start, numbering.historical_maximum() or 0, 999) + 1
		code = f"AC{imported_value}"
		legacy_code = self.label + "-LEGACY"

		for explicit_code in (code, legacy_code):
			row = {"客户编号": explicit_code, "客户名称": self.label}
			self.assertEqual(save_row(row, "Insert New Records"), explicit_code)
			self.assertEqual(frappe.db.get_value("Customer", explicit_code, numbering.CODE_FIELD), explicit_code)
		self.assertEqual(self.new_customer().name, f"AC{imported_value + 1}")
		self.assertEqual(
			frappe.db.get_value("Series", supplier_numbering.SERIES, "current", order_by="name"), supplier_counter
		)

	def test_switch_off_preserves_native_customer_naming(self):
		self.set_numbering(False)
		self.assertEqual(frappe.defaults.get_global_default("cust_master_name"), "Customer Name")
		original = frappe.db.get_value("Series", numbering.SERIES, "current", order_by="name")
		created = self.new_customer()
		self.assertEqual(created.name, self.label)
		self.assertEqual(created.custom_customer_code, self.label)
		self.assertEqual(frappe.db.get_value("Series", numbering.SERIES, "current", order_by="name"), original)

	def test_generic_workbook_keeps_number_when_inserted_and_updated(self):
		self.set_numbering(True, "AC000")
		current = party_numbering.lock_sequence(numbering.SERIES)
		code = f"AC{max(current, numbering.historical_maximum() or 0) + 50:03}"
		group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name")
		territory = frappe.db.get_value("Territory", {"is_group": 0}, "name")
		cases = (
			(self.label, ["Customer Group", "Territory"], [group, territory]),
			(self.label + " UPDATED", [], []),
		)
		for name, extra_headers, extra_values in cases:
			url, content = self.workbook(
				["客户编号", "客户名称", *extra_headers],
				[[code, name, *extra_values]],
			)
			with patch.object(File, "get_content", return_value=content), patch.object(frappe.db, "commit"):
				task = data_import.create_inline_import("Customer")
				data_import.preview_inline_import(task["name"], url)
				result = data_import.run_inline_import(task["name"])
			self.assertEqual(result["status"], "Success")
			self.assertEqual(
				frappe.db.get_value("Customer", code, ["customer_name", numbering.CODE_FIELD, "customer_group", "territory"]),
				(name, code, group, territory),
			)
			self.assertEqual(party_numbering.lock_sequence(numbering.SERIES), int(code[2:]))

	def test_loan_import_links_existing_and_new_customers_by_saved_id(self):
		self.set_numbering(True, "AC000")
		existing = self.new_customer()
		new_label = self.label + " NEW"
		item = frappe.db.get_value("Item", {"is_stock_item": 1, "disabled": 0}, "name")
		rows = [[party, item, 1, f"{self.label}-{index}"] for index, party in enumerate((self.label, existing.name, new_label, new_label))]
		url, content = self.workbook(["客户", "型号", "数量", "合同号"], rows)
		with patch.object(data_import, "open", return_value=BytesIO(content), create=True), patch.object(frappe.db, "commit"):
			result = data_import.import_sample_loan_excel(url)

		self.assertEqual(result["count"], 4)
		created = frappe.db.get_all("Customer", filters={"customer_name": new_label}, pluck="name")
		self.assertEqual(len(created), 1)
		self.assertEqual(frappe.db.count("Customer", {"customer_name": self.label}), 1)
		expected_customers = [existing.name, existing.name, created[0], created[0]]
		for loan, customer in zip(result["names"], expected_customers, strict=True):
			doc = frappe.get_doc("Sample Loan Out", loan)
			self.assertEqual(doc.customer, customer)
			self.assertEqual(doc.items[0].customer, customer)

	def test_loan_import_demands_number_for_ambiguous_customer_name(self):
		self.set_numbering(True, "AC000")
		first = self.new_customer()
		self.new_customer()
		with self.assertRaises(frappe.ValidationError):
			data_import._ensure_excel_customer(self.label)
		self.assertEqual(data_import._ensure_excel_customer(first.name), first.name)

	def test_regular_edit_changes_name_but_rejects_managed_number_change(self):
		self.set_numbering(True, "AC000")
		customer = frappe.get_doc("Customer", self.new_customer().name)
		self.set_numbering(False)
		customer.customer_name = self.label + " UPDATED"
		customer.save()
		customer.custom_customer_code = self.label + "-CHANGED"
		with self.assertRaises(frappe.ValidationError):
			customer.save()
		self.assertEqual(
			frappe.db.get_value("Customer", customer.name, ["customer_name", numbering.CODE_FIELD]),
			(self.label + " UPDATED", customer.name),
		)

	def test_rename_keeps_display_name_and_updates_code_sequence_and_links(self):
		self.set_numbering(True, "AC000")
		customer = self.new_customer()
		new_number = f"AC{int(customer.name[2:]) + 50:03}"
		frappe.get_doc({
			"doctype": "Sales Order", "name": self.label, "customer": customer.name,
			"company": frappe.db.get_value("Company", {}, "name"),
		}).db_insert()
		with patch.object(frappe, "clear_cache"):
			with self.assertRaises(frappe.ValidationError):
				rename_doc("Customer", customer.name, self.label, show_alert=False, rebuild_search=False)
			renamed = rename_doc("Customer", customer.name, new_number, show_alert=False, rebuild_search=False)
		self.assertEqual(renamed, new_number)
		self.assertEqual(frappe.db.get_value("Customer", renamed, ["customer_name", numbering.CODE_FIELD]), (self.label, renamed))
		self.assertEqual(frappe.db.get_value("Sales Order", self.label, "customer"), renamed)
		self.assertEqual(party_numbering.lock_sequence(numbering.SERIES), int(new_number[2:]))

	def test_merge_preserves_surviving_customer_name_and_number(self):
		self.set_numbering(True, "AC000")
		source = self.new_customer()
		target = self.new_customer(customer_name=self.label + " TARGET")
		with patch.object(frappe, "clear_cache"):
			rename_doc("Customer", source.name, target.name, merge=True, show_alert=False, rebuild_search=False)
		self.assertFalse(frappe.db.exists("Customer", source.name))
		self.assertEqual(
			frappe.db.get_value("Customer", target.name, ["customer_name", numbering.CODE_FIELD]),
			(target.customer_name, target.name),
		)

	def test_settings_save_publishes_baseline_for_an_inflight_allocation(self):
		self.set_numbering(True, "AC000")
		current = party_numbering.lock_sequence(numbering.SERIES)
		baseline = max(current, numbering.historical_maximum() or 0) + 50
		settings = frappe.get_single(numbering.SETTINGS)
		settings.set(numbering.BASELINE_FIELD, f"AC{baseline:03}")
		settings.save()
		self.assertEqual(party_numbering.lock_sequence(numbering.SERIES), baseline)
		frappe.db.value_cache[numbering.SETTINGS][numbering.BASELINE_FIELD] = "AC000"
		self.assertEqual(numbering.allocate(), f"AC{baseline + 1:03}")
