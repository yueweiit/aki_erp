"""Transaction tests for customer numbering through native Customer creation."""

import unittest
from io import BytesIO
from tempfile import NamedTemporaryFile
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.client import insert
from frappe.core.doctype.file.file import File
from frappe.model.rename_doc import rename_doc
from openpyxl import Workbook

from client_akivision.client_akivision.api import data_import
from client_akivision.utils import customer_numbering as numbering
from client_akivision.utils import customer_excel_import, party_numbering, supplier_numbering, temporary_customer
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

	def customer_import_task(self, mode="Insert New Records"):
		task = data_import.create_inline_import("Customer", import_type=mode)["name"]
		# Data Import Log uses MyISAM on existing sites and survives a savepoint rollback.
		self.addCleanup(frappe.db.delete, "Data Import Log", {"data_import": task})
		return task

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
			# The two-column customer workbook selects the fixed template. Keep this
			# case on the generic importer while omitting both group and territory.
			(self.label + " UPDATED", ["Customer Type"], ["Company"]),
		)
		for name, extra_headers, extra_values in cases:
			url, content = self.workbook(
				["客户编号", "客户名称", *extra_headers],
				[[code, name, *extra_values]],
			)
			with patch.object(File, "get_content", return_value=content), patch.object(frappe.db, "commit"):
				task = self.customer_import_task()
				data_import.preview_inline_import(task, url)
				result = data_import.run_inline_import(task)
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
		from client_akivision.utils import sample_loan_settings as sample
		company = frappe.defaults.get_user_default("Company") or frappe.db.get_value("Company", {}, "name")
		warehouses = frappe.get_all("Warehouse", filters={"company": company, "is_group": 0, "disabled": 0,
			"custom_aki_stock_state": "Available"}, pluck="name", limit=2)
		if len(warehouses) < 2:
			warehouses = [frappe.get_doc(dict(doctype="Warehouse", warehouse_name=self.label + suffix,
				company=company, custom_aki_stock_state="Available")).insert().name for suffix in ("-S", "-L")]
		frappe.db.set_value("Company", company, {sample.SAMPLE: warehouses[0], sample.AWAY: warehouses[1]})
		frappe.clear_document_cache("Company", company)
		with patch.object(File, "get_content", return_value=content):
			result = data_import.import_sample_loan_excel(url, company=company)
			repeated = data_import.import_sample_loan_excel(url, company=company)
		self.assertEqual(result["names"], repeated["names"])

		self.assertEqual(result["count"], 4)
		created = frappe.db.get_all("Customer", filters={"customer_name": new_label}, pluck="name")
		self.assertEqual(len(created), 1)
		self.assertEqual(frappe.db.count("Customer", {"customer_name": self.label}), 1)
		expected_customers = [existing.name, existing.name, created[0], created[0]]
		for loan, customer in zip(result["names"], expected_customers, strict=True):
			doc = frappe.get_doc("Sample Loan Out", loan)
			self.assertEqual(doc.docstatus, 0)
			self.assertFalse(doc.stock_entry_reference)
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

	def test_temporary_customers_use_a_separate_series_and_promotion_preserves_links(self):
		from frappe.desk.search import search_link

		self.set_numbering(True, "AC000")
		start = party_numbering.lock_sequence(numbering.SERIES)
		expected = max(start, numbering.historical_maximum() or 0) + 1
		unused = temporary_customer.create(self.label + " other")
		old = temporary_customer.create(self.label)
		self.assertRegex(old, r"^TMP-[0-9]{5,}$")
		self.assertEqual(party_numbering.lock_sequence(numbering.SERIES), start)
		frappe.get_doc({"doctype": "Sales Order", "name": self.label, "customer": old,
			"customer_name": self.label, "custom_excel_customer_code": old, "grand_total": 123}).db_insert()
		full_name = self.label + " Ltd"
		new = temporary_customer.promote(old, full_name)["name"]
		self.assertEqual(new, f"AC{expected:03}")
		self.assertEqual(temporary_customer.promote(old, full_name), {"name": new})
		self.assertEqual(party_numbering.lock_sequence(numbering.SERIES), expected)
		self.assertEqual(frappe.db.get_value("Customer", unused, temporary_customer.TEMP), 1)
		self.assertEqual(frappe.db.get_value("Sales Order", self.label,
			["customer", "customer_name", "custom_excel_customer_code", "grand_total"]), (new, self.label, old, 123))
		self.assertEqual(temporary_customer.original_number_match(old), new)
		for term in (old, self.label):
			self.assertIn(new, [r["value"] for r in search_link("Customer", term)])
		self.assertTrue(frappe.db.exists("Comment", {"reference_doctype": "Customer", "reference_name": new,
			"comment_type": "Edit", "content": ["like", f"%{old}%"]}))

	def test_temporary_registration_integrity_and_duplicate_promotion(self):
		self.set_numbering(True, "AC000")
		formal = self.new_customer()
		old = temporary_customer.create(self.label + " short")
		start = party_numbering.lock_sequence(numbering.SERIES)
		for field, value in ((numbering.CODE_FIELD, "OTHER"), (temporary_customer.TEMP, 0),
			(temporary_customer.SHORT_NAME, "unexpected")):
			doc = frappe.get_doc("Customer", old)
			doc.set(field, value)
			with self.assertRaises(frappe.ValidationError):
				doc.save()
		with self.assertRaises(frappe.ValidationError):
			rename_doc("Customer", old, "AC123456789", rebuild_search=False)
		result = temporary_customer.promote(old, formal.customer_name)
		self.assertTrue(result["review_required"])
		self.assertEqual(party_numbering.lock_sequence(numbering.SERIES), start)
		new = temporary_customer.promote(old, formal.customer_name, confirm_distinct=True)["name"]
		self.assertNotEqual(new, formal.name)
		self.set_numbering(False)
		with self.assertRaises(frappe.ValidationError):
			temporary_customer.create(self.label + " disabled")
		self.assertTrue(temporary_customer.is_managed_number(old))
		self.assertFalse(temporary_customer.is_managed_number("TMP-987654321"))
		with self.assertRaises(frappe.ValidationError):
			rename_doc("Customer", new, formal.name, merge=True, rebuild_search=False)

	def test_merge_into_a_temporary_customer_leaves_the_formal_customer_and_order_intact(self):
		self.set_numbering(True, "AC000")
		formal = self.new_customer()
		target = temporary_customer.create(self.label + " short")
		frappe.get_doc({"doctype": "Sales Order", "name": self.label, "customer": formal.name,
			"company": frappe.db.get_value("Company", {}, "name")}).db_insert()
		for enabled in (True, False):
			self.set_numbering(enabled, "AC000")
			with self.assertRaisesRegex(frappe.ValidationError, frappe._("A temporary customer cannot be the target of a customer merge.")):
				rename_doc("Customer", formal.name, target, merge=True, rebuild_search=False)
			self.assertTrue(frappe.db.exists("Customer", formal.name))
			self.assertEqual(frappe.db.get_value("Sales Order", self.label, "customer"), formal.name)
			self.assertEqual(frappe.db.get_value("Customer", target, temporary_customer.TEMP), 1)

	def test_reenabled_temporary_series_respects_legacy_ids_and_business_numbers(self):
		self.set_numbering(False)
		start = max(party_numbering.lock_sequence(temporary_customer.SERIES),
			party_numbering.historical_maximum("Customer", numbering.CODE_FIELD, "TMP-") or 0)
		save_row({"客户编号": f"TMP-{start + 1:05}", "客户名称": self.label}, "Insert New Records")
		# Older installations can have a business number different from the document ID.
		frappe.get_doc({
			"doctype": "Customer", "name": self.label + " legacy", "customer_name": self.label + " legacy",
			"customer_type": "Company", numbering.CODE_FIELD: f"TMP-{start + 4:05}",
		}).db_insert()
		settings = frappe.get_single(numbering.SETTINGS)
		settings.set(numbering.ENABLED_FIELD, 1)
		settings.set(numbering.BASELINE_FIELD, "AC000")
		settings.save()
		ac_before = party_numbering.lock_sequence(numbering.SERIES)
		self.assertEqual(temporary_customer.create(self.label + " next"), f"TMP-{start + 5:05}")
		self.assertEqual(party_numbering.lock_sequence(numbering.SERIES), ac_before)

	def native_workbook(self, doctype, mode, headers, rows):
		url, content = self.workbook(headers, rows)
		task = frappe.get_doc({"doctype": "Data Import", "reference_doctype": doctype, "import_type": mode, "import_file": url})
		with patch.object(File, "get_content", return_value=content):
			return task.get_importer()

	def test_native_customer_updates_preserve_historical_titles_and_allow_other_edits(self):
		self.set_numbering(True, "AC000")
		old = temporary_customer.create(self.label)
		title = self.label + " Ltd"
		new = temporary_customer.promote(old, title)["name"]
		for identifier, code, name, contact, expected in (
			(old.lower(), old, " " + self.label + " ", None, title), (new, old, self.label, "Sales", title),
			(old, new, title + " II", "Accounts", title + " II"), (new, new, self.label, "Office", self.label),
		):
			with self.subTest(name=name, contact=contact):
				row = [identifier, code, name, contact]
				importer = self.native_workbook("Customer", "Update Existing Records",
					["ID", numbering.CODE_FIELD, "customer_name", "custom_excel_contact_name"], [row])
				payload = importer.import_file.get_payloads_for_import()[0].doc
				self.assertFalse([w for w in importer.import_file.get_warnings() if w.get("type") != "info"])
				self.assertEqual(importer.import_file.raw_data[1][:3], row[:3])
				self.assertEqual(importer.process_doc(payload).name, new)
				self.assertEqual(frappe.db.get_value("Customer", new, "customer_name"), expected)
				if contact:
					self.assertEqual(frappe.db.get_value("Customer", new, "custom_excel_contact_name"), contact)
		# A second row for the same customer without a historical title keeps native no-change handling.
		importer = self.native_workbook("Customer", "Update Existing Records", ["ID", "customer_name"],
			[[old, self.label], [new, None]])
		protected, ordinary = importer.import_file.get_payloads_for_import()
		self.assertEqual(importer.process_doc(protected.doc).name, new)
		with self.assertRaisesRegex(frappe.ValidationError, frappe._("No changes to update")):
			importer.process_doc(ordinary.doc)

	def test_console_replay_of_old_customer_title_is_permission_checked(self):
		self.set_numbering(True, "AC000")
		old = temporary_customer.create(self.label)
		new = temporary_customer.promote(old, self.label + " Ltd")["name"]
		with NamedTemporaryFile(suffix=".csv", mode="w", encoding="utf-8") as source:
			source.write(f"ID,customer_name\n{old},{self.label}\n")
			source.flush()
			task = frappe.new_doc("Data Import")
			task.update({"reference_doctype": "Customer", "import_type": "Update Existing Records", "import_file": source.name})
			importer = data_import._frappe_importer.Importer("Customer", file_path=source.name, data_import=task, console=True)
			task.set_payload_count(importer)
			values = importer.import_file.get_payloads_for_import()[0].doc
			self.assertEqual(importer.process_doc(values).name, new)
			frappe.set_user("Guest")
			try:
				with self.assertRaises(frappe.PermissionError):
					importer.process_doc(values)
			finally:
				frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Customer", new, "customer_name"), self.label + " Ltd")

	def test_customer_template_rejects_unissued_temp_before_writing_other_rows(self):
		self.set_numbering(True, "AC000")
		old = temporary_customer.create(self.label)
		with patch.object(data_import, "_raw_excel_matrix", return_value=[["客户编号", "客户名称"], [old.lower(), self.label]]):
			self.assertFalse(customer_excel_import.preview("test.xlsx", "Update Existing Records")["warnings"])
		title = self.label + " Ltd"
		new = temporary_customer.promote(old, title)["name"]
		unissued = f"TMP-{int(old[4:]) + 100000}"
		matrix = [["客户编号", "客户名称"], [self.label, self.label], [unissued, self.label + " extra"]]
		with patch.object(data_import, "_raw_excel_matrix", return_value=matrix):
			for mode in ("Insert New Records", "Insert or Update Records"):
				preview = customer_excel_import.preview("test.xlsx", mode)
				self.assertEqual(len(preview["warnings"]), 1)
				self.assertIn("3", preview["warnings"][0]["message"])
			task = frappe.get_doc("Data Import", self.customer_import_task())
			task.import_file = "test.xlsx"
			result = customer_excel_import.run(task)
			self.assertEqual(result["status"], "Error")
			self.assertFalse(frappe.db.exists("Customer", self.label))
		with patch.object(data_import, "_raw_excel_matrix", return_value=[matrix[0], [old, self.label]]):
			self.assertFalse(customer_excel_import.preview("test.xlsx", "Insert or Update Records")["warnings"])
			self.assertEqual(save_row({"客户编号": old, "客户名称": self.label}, "Insert or Update Records"), new)
		self.assertEqual(frappe.db.get_value("Customer", new, "customer_name"), title)

	def test_historical_customer_workbook_id_does_not_replace_the_formal_name(self):
		self.set_numbering(True, "AC000")
		old = temporary_customer.create(self.label)
		title = self.label + " Ltd"
		new = temporary_customer.promote(old, title)["name"]
		self.assertEqual(save_row({"客户编号": old, "客户名称": self.label}, "Update Existing Records"), new)
		self.assertEqual(data_import._ensure_excel_customer(old), new)
		url, content = self.workbook(["ID", "Customer Name", "Customer Type"], [[old, self.label, "Company"]])
		mode = "Update Existing Records"
		with patch.object(File, "get_content", return_value=content), patch.object(frappe.db, "commit"):
			task = self.customer_import_task(mode)
			preview = data_import.preview_inline_import(task, url, import_type=mode)
			self.assertFalse([w for w in preview["warnings"] if w.get("type") != "info"])
			result = data_import.run_inline_import(task)
		self.assertEqual(result["status"], "Success")
		self.assertEqual(frappe.db.get_value("Customer", new, "customer_name"), title)

	def test_import_resolves_customer_links_but_preserves_source_and_other_party_types(self):
		self.set_numbering(True, "AC000")
		old = temporary_customer.create(self.label)
		new = temporary_customer.promote(old, self.label + " Ltd")["name"]
		for doctype, headers, rows, index, expected in (
			("Sales Order", ["customer"], [[old]], 0, [new]),
			("Delivery Note", ["customer"], [[old]], 0, [new]),
			("Payment Entry", ["party_type", "party"], [["Customer", old], ["Supplier", old]], 1, [new, old]),
			("Quotation", ["quotation_to", "party_name"], [["Customer", old], ["Lead", old]], 1, [new, old]),
			("Quotation", ["party_name"], [[old]], 0, [new]),
			("Journal Entry", ["voucher_type", "accounts.party_type", "accounts.party"],
				[["Journal Entry", "Customer", old], [None, "Supplier", old]], 2, [new, old]),
		):
			with self.subTest(doctype=doctype):
				url, content = self.workbook(headers, rows)
				task = frappe.get_doc({"doctype": "Data Import", "reference_doctype": doctype,
					"import_type": "Insert New Records", "import_file": url})
				with patch.object(File, "get_content", return_value=content):
					source = task.get_importer().import_file
				self.assertEqual([row.get(index) for row in source.data], expected)
				self.assertEqual([row[index] for row in source.raw_data[1:]], [old] * len(rows))
		self.assertEqual(data_import.sales_batch._customer_match("custom_excel_customer_code", old), new)
		self.assertEqual(data_import._ensure_excel_customer(self.label), new)
		self.new_customer(customer_name=self.label)
		self.assertIsNone(data_import.sales_batch._customer_match("custom_excel_customer_name", self.label, lock=True))
		with self.assertRaises(frappe.ValidationError):
			data_import._ensure_excel_customer(self.label)

	def test_dynamic_customer_update_uses_the_saved_discriminator_when_omitted(self):
		self.set_numbering(True, "AC000")
		old = temporary_customer.create(self.label)
		new = temporary_customer.promote(old, self.label + " Ltd")["name"]
		journal = frappe.get_doc({"doctype": "Journal Entry", "name": self.label})
		journal.db_insert()
		ids = []
		for i, party_type in enumerate(("Customer", "Supplier")):
			row = journal.append("accounts", {"name": self.label + str(i), "party_type": party_type})
			row.db_insert()
			ids.append(row.name)
		source = self.native_workbook("Journal Entry", "Update Existing Records", ["ID", "accounts.name", "accounts.party"],
			[[journal.name, ids[0], old], [None, ids[1], old]]).import_file
		self.assertEqual([row.get(2) for row in source.data], [new, old])

	def test_promotion_indexes_one_customer_and_prunes_only_retired_search_keys(self):
		from frappe.utils import global_search

		self.set_numbering(True, "AC000")
		old = temporary_customer.create(self.label)
		active = temporary_customer.create(self.label + " active")
		global_search.sync_value(dict(doctype="Customer", name=old, title=old, content=old, route="", published=0))
		with patch("frappe.model.document.update_global_search") as index, patch.object(frappe, "enqueue") as enqueue:
			new = temporary_customer.promote(old, self.label + " Ltd")["name"]
		self.assertFalse(frappe.db.exists("__global_search", {"doctype": "Customer", "name": old}))
		self.assertEqual([call.args[0].name for call in index.call_args_list if call.args[0].doctype == "Customer"], [new])
		self.assertFalse(any(call.args[:1] == ("frappe.utils.global_search.rebuild_for_doctype",) for call in enqueue.call_args_list))
		for name in (old, new, active):
			global_search.sync_value(dict(doctype="Customer", name=name, title=name, content=name, route="", published=0))
		temporary_customer.clear_retired_search_entries()
		indexed = frappe.qb.Table("__global_search")
		names = frappe.qb.from_(indexed).select(indexed.name).where(
			(indexed.doctype == "Customer") & indexed.name.isin([old, new, active])
		).run(pluck=True)
		self.assertCountEqual(names, [new, active])

	def test_temporary_customer_respects_sales_responsibility_and_create_permission(self):
		self.set_numbering(True, "AC000")
		for suffix in ("owner", "other"):
			user = f"{self.label.lower()}-{suffix}@example.invalid"
			frappe.get_doc({"doctype": "User", "email": user, "first_name": suffix, "enabled": 1,
				"send_welcome_email": 0, "role_profiles": [{"role_profile": "AKI Sales"}]}).insert()
			employee = self.label + "-emp-" + suffix
			frappe.get_doc({"doctype": "Employee", "name": employee, "first_name": suffix,
				"user_id": user, "status": "Active"}).db_insert()
			frappe.get_doc({"doctype": "Sales Person", "name": self.label + "-" + suffix, "employee": employee,
				"sales_person_name": suffix, "enabled": 1, "is_group": 0}).db_insert()
		owner = f"{self.label.lower()}-owner@example.invalid"
		try:
			frappe.set_user(owner)
			old = temporary_customer.create(self.label)
			self.assertEqual(frappe.db.get_value("Customer", old, "custom_responsible_sales_person"), self.label + "-owner")
			frappe.set_user(f"{self.label.lower()}-other@example.invalid")
			with self.assertRaises(frappe.PermissionError):
				temporary_customer.promote(old, self.label)
			frappe.set_user("Guest")
			boot = frappe._dict()
			numbering.boot_session(boot)
			self.assertFalse(boot.aki_temporary_customers)
			with self.assertRaises(frappe.PermissionError):
				temporary_customer.create(self.label)
			frappe.set_user(owner)
			numbering.boot_session(boot)
			self.assertTrue(boot.aki_temporary_customers)
			self.assertTrue(temporary_customer.promote(old, self.label + " Ltd")["name"].startswith("AC"))
		finally:
			frappe.set_user("Administrator")
