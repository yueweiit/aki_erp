import json
from datetime import date, time, timedelta
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.core.doctype.data_import.exporter import Exporter
from frappe.core.doctype.data_import.importer import Importer
from frappe.tests import IntegrationTestCase
from frappe.utils import getdate
from openpyxl import Workbook
from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH, to_excel

from client_akivision.client_akivision.api import data_import


class TestDataImportWizard(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")

	def test_modules_have_stable_keys_and_labels(self):
		modules = data_import.get_import_modules()
		self.assertTrue(modules)
		self.assertTrue(all(row["module_key"] and row["module_label"] for row in modules))

	def test_same_doctype_tables_keep_distinct_sheet_ids(self):
		tables = data_import.get_import_tables()
		item_tables = {row["sheet_id"] for row in tables if row.get("doctype") == "Item"}
		self.assertTrue({"product_list", "safety_stock"}.issubset(item_tables))

	def test_business_table_defaults_are_isolated_by_sheet_id(self):
		product_fields = {
			field["fieldname"]: field
			for group in data_import.get_import_fields("product_list")
			for field in group["fields"]
		}
		safety_fields = {
			field["fieldname"]: field
			for group in data_import.get_import_fields("safety_stock")
			for field in group["fields"]
		}
		self.assertTrue(product_fields["description"]["default_selected"])
		self.assertFalse(safety_fields["description"]["default_selected"])
		self.assertTrue(product_fields["item_code"]["default_selected"])
		self.assertTrue(safety_fields["item_code"]["default_selected"])

	def test_product_list_defaults_cover_excel_headers(self):
		table = next(row for row in data_import.get_import_tables() if row["sheet_id"] == "product_list")
		self.assertEqual(table["doctype"], "Item")
		fields = {
			field["fieldname"]: field
			for group in data_import.get_import_fields("product_list")
			for field in group["fields"]
		}
		for fieldname in (
			"item_group", "item_code", "item_name", "custom_product_name",
			"custom_product_category", "custom_remarks",
			"custom_product_status", "description",
		):
			self.assertTrue(fields[fieldname]["writable"])
			self.assertTrue(fields[fieldname]["default_selected"])

	def test_delivery_note_defaults_cover_every_source_column(self):
		groups = {group["key"]: group for group in data_import.get_import_fields("delivery_note")}
		head_fields = {field["fieldname"]: field for field in groups["Delivery Note"]["fields"]}
		item_fields = {field["fieldname"]: field for field in groups["items"]["fields"]}
		for fieldname in (
			"customer", "custom_excel_year", "custom_excel_month", "custom_excel_customer_name",
			"posting_date", "custom_excel_sales_person", "po_no", "custom_excel_delivery_no",
			"custom_excel_invoice_no", "custom_excel_invoice_date", "custom_excel_order_status", "custom_remarks",
		):
			self.assertTrue(head_fields[fieldname]["writable"])
			self.assertTrue(head_fields[fieldname]["default_selected"])
		for fieldname in (
			"item_code", "custom_excel_model", "custom_excel_unit", "qty", "rate",
			"custom_excel_order_amount", "warehouse",
		):
			self.assertTrue(item_fields[fieldname]["writable"])
			self.assertTrue(item_fields[fieldname]["default_selected"])

	def test_delivery_note_presentation_keeps_source_fields(self):
		presentation = data_import.get_import_presentation("delivery_note")
		self.assertTrue({"custom_excel_delivery_no", "custom_excel_invoice_no", "custom_excel_order_status"}.issubset(presentation["list_fields"]))
		self.assertTrue({"custom_excel_model", "custom_excel_unit", "custom_excel_order_amount"}.issubset(presentation["child_tables"][0]["fields"]))

	def test_purchase_receipt_defaults_cover_receipt_ledger_columns(self):
		groups = {group["key"]: group for group in data_import.get_import_fields("purchase_receipt")}
		head_fields = {field["fieldname"]: field for field in groups["Purchase Receipt"]["fields"]}
		item_fields = {field["fieldname"]: field for field in groups["items"]["fields"]}
		for fieldname in (
			"supplier", "posting_date", "supplier_delivery_note", "custom_lens_receipt_no",
			"custom_reconciliation_date", "custom_excel_receipt_type", "custom_excel_delivery_note",
			"custom_excel_supplier_name", "custom_excel_operator",
		):
			self.assertTrue(head_fields[fieldname]["writable"])
			self.assertTrue(head_fields[fieldname]["default_selected"])
		for fieldname in (
			"item_code", "qty", "warehouse", "purchase_order", "custom_excel_purchase_order",
			"custom_excel_warehouse", "rate", "custom_excel_item_name", "custom_excel_version",
			"custom_excel_applicable_model", "custom_excel_item_group", "custom_excel_source_qty",
			"custom_excel_total_amount", "custom_excel_delivery_note",
		):
			self.assertTrue(item_fields[fieldname]["writable"])
			self.assertTrue(item_fields[fieldname]["default_selected"])

	def test_purchase_receipt_presentation_keeps_all_source_columns(self):
		presentation = data_import.get_import_presentation("purchase_receipt")
		self.assertTrue({"custom_excel_receipt_type", "custom_excel_delivery_note", "custom_lens_receipt_no", "custom_reconciliation_date"}.issubset(presentation["list_fields"]))
		self.assertTrue({"custom_excel_item_name", "custom_excel_version", "custom_excel_applicable_model", "custom_excel_item_group", "custom_excel_source_qty", "custom_excel_total_amount", "custom_excel_warehouse"}.issubset(presentation["child_tables"][0]["fields"]))

	def test_bom_template_defaults_cover_required_fields(self):
		groups = {group["key"]: group for group in data_import.get_import_fields("bom")}
		head_fields = {field["fieldname"]: field for field in groups["BOM"]["fields"]}
		item_fields = {field["fieldname"]: field for field in groups["items"]["fields"]}
		for fieldname in (
			"item", "company", "quantity", "custom_engineering_drawing", "is_active", "is_default",
		):
			self.assertTrue(head_fields[fieldname]["writable"])
			self.assertTrue(head_fields[fieldname]["default_selected"])
		for fieldname in ("item_code", "item_name", "custom_import_level", "qty", "uom", "bom_no"):
			self.assertTrue(item_fields[fieldname]["writable"])
			self.assertTrue(item_fields[fieldname]["default_selected"])
		self.assertIn("物料主数据", item_fields["item_name"]["import_hint"])
		self.assertIn("固定填写 1", item_fields["custom_import_level"]["import_hint"])

	def test_bom_presentation_covers_head_and_component_fields(self):
		presentation = data_import.get_import_presentation("bom")
		self.assertIn("custom_bom_code", presentation["list_fields"])
		self.assertIn("层级", presentation["computed_fields"])
		child_fields = presentation["child_tables"][0]["fields"]
		self.assertTrue({"item_code", "item_name", "qty", "uom", "bom_no"}.issubset(child_fields))

	def test_customer_list_uses_text_responsible_business_name(self):
		fields = {
			field["fieldname"]: field
			for group in data_import.get_import_fields("customer_list")
			for field in group["fields"]
		}
		self.assertTrue(fields["custom_responsible_business_name"]["writable"])
		self.assertTrue(fields["custom_responsible_business_name"]["default_selected"])
		self.assertEqual(fields["custom_responsible_business_name"]["import_hint"], "文本，可直接填写")
		self.assertFalse(fields["custom_responsible_sales_person"]["default_selected"])
		self.assertIn("Sales Person", fields["custom_responsible_sales_person"]["import_hint"])

	def test_supplier_list_includes_primary_contact(self):
		fields = {
			field["fieldname"]: field
			for group in data_import.get_import_fields("supplier_list")
			for field in group["fields"]
		}
		self.assertTrue(fields["supplier_primary_contact"]["writable"])
		self.assertTrue(fields["supplier_primary_contact"]["default_selected"])
		self.assertEqual(fields["supplier_primary_contact"]["label"], "联系人")

	def test_sample_loan_templates_include_company_and_required_rows(self):
		out_groups = {group["key"]: group for group in data_import.get_import_fields("sample_loan_out")}
		in_groups = {group["key"]: group for group in data_import.get_import_fields("sample_loan_in")}
		for groups, head, child in (
			(out_groups, "Sample Loan Out", {"customer", "serial_no", "loan_warehouse"}),
			(in_groups, "Sample Loan In", {"item_code", "qty", "loan_warehouse"}),
		):
			fields = {field["fieldname"]: field for field in groups[head]["fields"]}
			self.assertTrue(fields["company"]["default_selected"])
			self.assertTrue(fields["company"]["reqd"])
			child_fields = {field["fieldname"]: field for field in groups["items"]["fields"]}
			for fieldname in child:
				self.assertTrue(child_fields[fieldname]["reqd"] or child_fields[fieldname]["default_selected"])

	def test_contact_template_uses_contact_label(self):
		fields = {
			field["fieldname"]: field
			for group in data_import.get_import_fields("contact_list")
			for field in group["fields"]
		}
		self.assertTrue(fields["first_name"]["writable"])
		self.assertTrue(fields["first_name"]["default_selected"])
		self.assertEqual(fields["first_name"]["label"], "联系人")

	def test_contact_template_includes_phone_child_fields(self):
		groups = {group["key"]: group for group in data_import.get_import_fields("contact_list")}
		phone_fields = {field["fieldname"] for field in groups["phone_nos"]["fields"]}
		self.assertTrue({"phone", "is_primary_mobile_no"}.issubset(phone_fields))

	def test_all_default_field_configurations_are_importable(self):
		self.assertEqual(data_import.audit_import_field_config(), [])

	def test_presentation_registry_covers_every_excel_table(self):
		from client_akivision.utils import excel_record_presentation

		registry = excel_record_presentation.get_registry()["records"]
		self.assertEqual(set(registry), set(data_import._table_config()))
		self.assertEqual(excel_record_presentation.audit_presentation_config(), [])

	def test_presentation_keeps_computed_values_out_of_import_fields(self):
		presentation = data_import.get_import_presentation("sales_order")
		configured = {
			fieldname
			for group in data_import.get_import_fields("sales_order")
			for field in group["fields"]
			if field["writable"]
			for fieldname in [field["fieldname"]]
		}
		self.assertIn("订单金额", presentation["computed_fields"])
		self.assertNotIn("订单金额", configured)

	def test_context_rejects_unknown_fields(self):
		with self.assertRaises(frappe.ValidationError):
			data_import.validate_import_context(
				"supplier_list",
				fields=json.dumps({"Supplier": ["field_that_does_not_exist"]}),
			)

	def test_context_returns_server_resolved_doctype(self):
		groups = data_import.get_import_fields("supplier_list")
		field = next(
			field["fieldname"]
			for group in groups
			for field in group["fields"]
			if field["writable"]
		)
		result = data_import.validate_import_context(
			"supplier_list",
			fields=json.dumps({"Supplier": [field]}),
		)
		self.assertEqual(result["doctype"], "Supplier")


class TestSalesDocumentImport(TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		language = frappe.local.lang
		self.addCleanup(setattr, frappe.local, "lang", language)
		frappe.local.lang = "en"
		frappe.db.savepoint("sales_document_import_test")
		self.addCleanup(frappe.clear_messages)
		self.addCleanup(frappe.db.rollback, save_point="sales_document_import_test")
		self.prefix = "IMPORT-QA-" + uuid4().hex[:10]

	def workbook(self, rows, *, other_tab=False, epoch=WINDOWS_EPOCH):
		book = Workbook()
		book.epoch = epoch
		sheet = book.create_sheet("Data") if other_tab else book.active
		for row in rows:
			sheet.append(row)
		buffer = BytesIO()
		book.save(buffer)
		return buffer.getvalue()

	def attachment(self, content, suffix):
		from frappe.core.doctype.file.file import File

		filename = f"{self.prefix}-{suffix}.xlsx"
		file = frappe.get_doc({
			"doctype": "File", "name": f"{self.prefix}-{suffix}", "file_name": filename,
			"file_url": f"/files/{filename}",
		})
		file.db_insert()
		read = File.get_content

		def get_content(doc, *args, **kwargs):
			return content if doc.name == file.name else read(doc, *args, **kwargs)

		self.enterContext(patch.object(File, "get_content", get_content))
		return file.file_url

	def add_item(self, code, label, *, internal_model=None, item_group=data_import.FINISHED_GOODS_ITEM_GROUP, disabled=0):
		item = frappe.get_doc({
			"doctype": "Item", "name": code, "item_code": code, "item_name": label,
			"custom_internal_model": internal_model, "item_group": item_group, "disabled": disabled,
		})
		item.db_insert()
		return item.name

	def add_customer(self):
		code = f"C-{self.prefix}"
		customer = frappe.get_doc({
			"doctype": "Customer", "name": code, "customer_name": self.prefix,
			"custom_customer_code": f"EXCEL-{self.prefix}",
		})
		customer.db_insert()
		return customer

	def orders(self, rows, suffix):
		return self.attachment(self.workbook([["order_type", "po_no", "items.item_code", "items.qty"], *rows]), suffix)

	def run_worker(self, task, revision, process_doc):
		# The mock saves no document when it raises, so the outer savepoint can
		# retain the fixtures and both attempts' logs for the retry assertions.
		with (
			patch.object(Importer, "process_doc", side_effect=process_doc) as process,
			patch.object(frappe.db, "commit"),
			patch.object(frappe.db, "rollback"),
		):
			result = data_import.run_inline_import(task, sales_preview_revision=revision)
		return result, [call.args[0] for call in process.call_args_list]

	def test_order_preview_and_worker_use_the_same_canonical_values(self):
		model = f"MODEL-{self.prefix}"
		code = self.add_item(f"001-{self.prefix}", "Finished", internal_model=model)
		self.add_item(f"PART-{self.prefix}", "Component", internal_model=model, item_group="镜片")
		numeric_code = str(899_000_000_000 + int(self.prefix.rsplit("-", 1)[-1], 16))
		self.add_item(numeric_code, f"{self.prefix} numeric")
		rows = [
			["订单类型", "客户订单号", "产品代码", "内部机种", "型号", "items.qty"],
			[" SO ", "TEST-PO-1", numeric_code, model, "External model", 1],
			[None, None, None, model, None, 2],
			[None, None, int(numeric_code), "  ", "External model", 3],
			["Maintenance", "TEST-PO-2", code, None, None, 3],
		]
		url = self.attachment(self.workbook(rows), "orders")
		task = data_import.create_inline_import("Sales Order")
		preview = data_import.preview_inline_import(task["name"], url)
		self.assertEqual([r[1] for r in preview.data], ["Sales", None, None, "Maintenance"])
		self.assertEqual([r[3] for r in preview.data], [code, code, numeric_code, code])
		self.assertTrue(preview.columns[4].lookup_only)
		self.assertFalse([w for w in preview.warnings if w.get("type") != "info"])
		with patch.object(frappe, "enqueue") as enqueue:
			self.assertTrue(data_import.start_inline_import(task["name"])["queued"])
			enqueue.assert_called_once()
		with patch.object(Importer, "process_doc", return_value=frappe._dict(name=self.prefix)) as process, patch.object(frappe.db, "commit"):
			result = data_import.run_inline_import(task["name"])
		self.assertEqual(result["status"], "Success")
		orders = [call.args[0] for call in process.call_args_list]
		self.assertEqual([order.order_type for order in orders], ["Sales", "Maintenance"])
		self.assertEqual([row.item_code for row in orders[0]["items"]], [code, code, numeric_code])
		self.assertEqual(orders[0]["items"][0].custom_excel_model, "External model")

	def test_order_can_resolve_items_from_an_internal_model_column_without_item_codes(self):
		model = f"MODEL-{self.prefix}"
		code = self.add_item(f"A-{self.prefix}", "Finished", internal_model=model)
		url = self.attachment(self.workbook([
			["order_type", "po_no", "内部机种"],
			["SO", "MODEL-ONLY", model],
		]), "model-only")
		task = data_import.create_inline_import("Sales Order")["name"]
		preview = data_import.preview_inline_import(task, url)
		self.assertTrue(preview.preview_revision)
		self.assertTrue(preview.columns[-1].generated)
		self.assertEqual(preview.data[0][-1], code)
		result, orders = self.run_worker(task, preview.preview_revision, lambda _: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Success")
		self.assertEqual(orders[0]["items"][0].item_code, code)

	def test_legacy_model_is_preserved_and_cannot_replace_the_item_code(self):
		external_model = f"EXTERNAL-{self.prefix}"
		code = self.add_item(f"A-{self.prefix}", "Original", internal_model=f"ORIGINAL-{self.prefix}")
		self.add_item(f"B-{self.prefix}", "Cross match", internal_model=external_model)
		frappe.db.set_value("Item", code, "custom_external_model", external_model)
		task = data_import.create_inline_import("Sales Order")["name"]
		url = self.attachment(self.workbook([
			["order_type", "po_no", "产品代码", "型号", "items.qty"],
			["SO", "LEGACY", code, external_model, 1],
		]), "legacy-order-model")
		preview = data_import.preview_inline_import(task, url)
		self.assertTrue(preview.preview_revision)
		self.assertEqual(preview.data[0][3], code)
		result, orders = self.run_worker(task, preview.preview_revision, lambda _: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Success")
		self.assertEqual(orders[0]["items"][0].item_code, code)
		self.assertEqual(orders[0]["items"][0].custom_excel_model, external_model)

	def test_reload_preserves_the_exported_model_field_and_uses_the_internal_model_header(self):
		model = f"MODEL-{self.prefix}"
		code = self.add_item(f"A-{self.prefix}", "Finished", internal_model=model)
		url = self.attachment(self.workbook([
			["order_type", "po_no", "内部机种", "型号 (Items)", "items.qty"],
			["SO", "RELOAD", model, "External model", 1],
		]), "old-order-mapping")
		fresh = data_import.preview_inline_import(data_import.create_inline_import("Sales Order")["name"], url)
		self.assertTrue(fresh.preview_revision)
		self.assertEqual(fresh.data[0][-1], code)
		task = data_import.create_inline_import("Sales Order")["name"]
		frappe.db.set_value("Data Import", task, {
			"import_file": url,
			"template_options": json.dumps({"column_to_field_map": {
				"2": "items.custom_excel_model", "3": "items.custom_excel_model",
			}}),
		})
		preview = data_import.preview_inline_import(task, url)
		self.assertTrue(preview.preview_revision)
		self.assertTrue(preview.columns[3].lookup_only)
		self.assertFalse(preview.columns[4].get("lookup_only"))
		self.assertEqual(preview.data[0][-1], code)
		result, orders = self.run_worker(task, preview.preview_revision, lambda _: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Success")
		self.assertEqual(orders[0]["items"][0].custom_excel_model, "External model")

	def test_order_update_blocks_item_replacement_and_allows_updating_the_same_item(self):
		model = f"MODEL-{self.prefix}"
		code = self.add_item(f"A-{self.prefix}", "Existing", internal_model=model)
		other_model = f"OTHER-{self.prefix}"
		self.add_item(f"B-{self.prefix}", "Other", internal_model=other_model)
		warehouse = frappe.db.get_value("Warehouse", {"is_group": 0}, "name")
		order = frappe.get_doc({"doctype": "Sales Order", "name": f"SO-{self.prefix}"})
		order.db_insert()
		line = order.append("items", {
			"name": f"SOI-{self.prefix}", "item_code": code, "qty": 1,
			"delivery_date": date(2026, 12, 7), "warehouse": warehouse,
		})
		line.db_insert()
		task = data_import.create_inline_import("Sales Order", import_type="Update Existing Records")["name"]
		for suffix, source_model in (("replace", other_model), ("quantity", model)):
			url = self.attachment(self.workbook([
				["name", "items.name", "内部机种", "items.qty"],
				[order.name, line.name, source_model, 2],
			]), suffix)
			preview = data_import.preview_inline_import(task, url, import_type="Update Existing Records")
			if suffix == "replace":
				self.assertIsNone(preview.preview_revision)
				self.assertTrue(any("changes the item on an existing Sales Order line" in w["message"] for w in preview.warnings))
			else:
				self.assertTrue(preview.preview_revision)
				result, orders = self.run_worker(task, preview.preview_revision, lambda _: order)
				self.assertEqual(result["status"], "Success")
				self.assertEqual((orders[0]["items"][0].item_code, orders[0]["items"][0].qty), (code, 2))

	def test_order_checks_each_items_current_group_before_saving_the_order(self):
		first = self.add_item(f"A-{self.prefix}", "Finished A")
		second = self.add_item(f"B-{self.prefix}", "Finished B")
		task = data_import.create_inline_import("Sales Order")["name"]
		url = self.orders([["SO", "FIRST", first, 1], ["SO", "SECOND", second, 1]], "reclassified")
		preview = data_import.preview_inline_import(task, url)
		self.assertTrue(preview.preview_revision)

		def save_first(_):
			frappe.db.set_value("Item", second, "item_group", "镜片")
			return frappe._dict(name=self.prefix)

		result, orders = self.run_worker(task, preview.preview_revision, save_first)
		self.assertEqual(result["status"], "Partial Success")
		self.assertEqual([order.po_no for order in orders], ["FIRST"])
		messages = frappe.db.get_value("Data Import Log", {"data_import": task, "success": 0}, "messages")
		self.assertIn("no longer an enabled finished good", messages)

	def test_missing_or_duplicate_finished_models_block_even_with_a_valid_item_code(self):
		model = f"MODEL-{self.prefix}"
		code = self.add_item(f"A-{self.prefix}", "First", internal_model=model)
		self.add_item(f"B-{self.prefix}", "Second", internal_model=model)
		url = self.attachment(self.workbook([
			["order_type", "po_no", "items.item_code", "Internal Model"],
			["SO", "TEST-DUPLICATE", code, model],
			["Customer unknown type", "TEST-MISSING", code, f"Missing {self.prefix}"],
		]), "blocked")
		task = data_import.create_inline_import("Sales Order")
		preview = data_import.preview_inline_import(task["name"], url)
		warnings = [w for w in preview.warnings if w.get("type") != "info"]
		self.assertEqual({(w.get("row"), w.get("col")) for w in warnings if w.get("row")}, {(2, 4), (3, 4)})
		self.assertTrue(any("Customer unknown type" in w["message"] for w in warnings))
		with patch.object(frappe, "enqueue") as enqueue:
			with self.assertRaises(frappe.ValidationError):
				data_import.start_inline_import(task["name"])
			enqueue.assert_not_called()
		with patch.object(Importer, "process_doc") as process:
			result = data_import.run_inline_import(task["name"])
			self.assertEqual(result["status"], "Error")
			process.assert_not_called()

	def test_order_code_fallback_requires_enabled_readable_finished_items(self):
		component = self.add_item(f"PART-{self.prefix}", "Component", item_group="镜片")
		disabled = self.add_item(f"DISABLED-{self.prefix}", "Disabled", disabled=1)
		restricted = self.add_item(f"RESTRICTED-{self.prefix}", f"Name {self.prefix}")
		task = data_import.create_inline_import("Sales Order")["name"]
		url = self.orders([
			["SO", "PART", component, 1],
			["SO", "DISABLED", disabled, 1],
			["SO", "NAME", f"Name {self.prefix}", 1],
			["SO", "RESTRICTED", restricted, 1],
		], "finished-codes")
		preview = data_import.preview_inline_import(task, url)
		self.assertEqual({w["row"] for w in preview.warnings if w.get("row")}, {2, 3, 4})
		get_list = frappe.get_list

		def restrict_item_access(doctype, *args, **kwargs):
			if doctype == "Item" and not kwargs.get("ignore_permissions"):
				return []
			return get_list(doctype, *args, **kwargs)

		with patch.object(frappe, "get_list", side_effect=restrict_item_access):
			preview = data_import.preview_inline_import(task, url)
		self.assertIsNone(preview.preview_revision)
		self.assertEqual({(w["row"], w["col"]) for w in preview.warnings if w.get("row")}, {
			(2, 3), (3, 3), (4, 3), (5, 3),
		})

	def test_item_names_respect_item_read_scope(self):
		code = self.add_item(f"A-{self.prefix}", f"{self.prefix} label")
		self.add_item(f"B-{self.prefix}", code)
		get_list = frappe.get_list

		def restrict_item_access(doctype, *args, **kwargs):
			if doctype == "Item" and not kwargs.get("ignore_permissions"):
				return []
			return get_list(doctype, *args, **kwargs)

		with patch.object(frappe, "get_list", side_effect=restrict_item_access):
			result = data_import._resolve_sales_import_item_codes([code, f"{self.prefix} label"])
		self.assertEqual(result, {code: code})

	def test_remapping_survives_preview_reload_but_does_not_leak_to_a_new_file(self):
		code = self.add_item(f"A-{self.prefix}", f"{self.prefix} label")
		rows = [
			["订单类型", "客户订单号", "产品代码", "导入产品编码"],
			["SO", "TEST-REMAP", "旧编码", code],
		]
		first = self.attachment(self.workbook(rows), "remap")
		second = self.attachment(self.workbook(rows), "replacement")
		task = data_import.create_inline_import("Sales Order")
		self.assertTrue(data_import.preview_inline_import(task["name"], first).warnings)
		preview = data_import.update_inline_import_template_options(task["name"], {
			"column_to_field_map": {"2": "Don't Import", "3": "items.item_code"},
		})
		self.assertFalse([w for w in preview.warnings if w.get("type") != "info"])
		self.assertEqual(preview.data[0][1], "Sales")
		self.assertFalse([w for w in data_import.preview_inline_import(task["name"], first).warnings if w.get("type") != "info"])
		self.assertTrue([w for w in data_import.preview_inline_import(task["name"], second).warnings if w.get("type") != "info"])

	def test_delivery_preview_reports_empty_active_sheet_and_header_only_separately(self):
		task = data_import.create_inline_import("Delivery Note")
		blank = self.attachment(self.workbook([["posting_date"], ["2026-12-01"]], other_tab=True), "blank")
		empty = self.attachment(self.workbook([["posting_date"]]), "header-only")
		missing = f"/files/{self.prefix}-missing.xlsx"
		for url, message in (
			(blank, "sheet is empty"), (empty, "header but no data rows"), (missing, "attachment could not be found"),
		):
			with self.subTest(url=url), self.assertRaisesRegex(frappe.ValidationError, message):
				data_import.preview_inline_import(task["name"], url)
		self.assertFalse(frappe.db.get_value("Data Import", task["name"], "import_file"))
		good = self.attachment(self.workbook([["posting_date"], ["2026-12-01"]]), "delivery")
		preview = data_import.preview_inline_import(task["name"], good)
		self.assertEqual(len(preview.data), 1)

	def test_delivery_preview_reports_invalid_xlsx_content(self):
		task = data_import.create_inline_import("Delivery Note")
		url = self.attachment(b"not a workbook", "invalid")
		with self.assertRaisesRegex(frappe.ValidationError, "有效的 XLSX"):
			data_import.preview_inline_import(task["name"], url)

	def test_changed_item_resolution_blocks_the_confirmed_batch_and_returns_the_reason(self):
		model = f"MODEL-{self.prefix}"
		first = self.add_item(f"A-{self.prefix}", "Original", internal_model=model)
		second = self.add_item(f"B-{self.prefix}", "Replacement")
		task = data_import.create_inline_import("Sales Order")["name"]
		url = self.attachment(self.workbook([
			["order_type", "po_no", "items.item_code", "内部机种", "items.qty"],
			["SO", "APPROVED", None, model, 1],
		]), "drift")
		preview = data_import.preview_inline_import(task, url)
		self.assertEqual(preview.data[0][3], first)
		with patch.object(frappe, "enqueue") as enqueue:
			data_import.start_inline_import(task, preview.preview_revision)
			revision = enqueue.call_args.kwargs["sales_preview_revision"]
		frappe.db.set_value("Item", first, "custom_internal_model", None)
		frappe.db.set_value("Item", second, "custom_internal_model", model)
		with patch.object(frappe, "enqueue") as enqueue:
			with self.assertRaisesRegex(frappe.ValidationError, "changed since the preview"):
				data_import.start_inline_import(task, revision)
			enqueue.assert_not_called()
		result, orders = self.run_worker(task, revision, None)
		self.assertEqual(result["status"], "Error")
		self.assertEqual(orders, [])
		status = data_import.get_inline_import_status(task)
		self.assertIn("changed since the preview", status["warnings"][0]["message"])
		self.assertFalse(status["retryable"])

	def test_active_task_rejects_edits_and_a_second_start_keeps_the_same_job(self):
		code = self.add_item(f"A-{self.prefix}", "Item")
		file = self.orders([["SO", "APPROVED", code, 1]], "first")
		replacement = self.orders([["SO", "REPLACEMENT", code, 1]], "replacement")
		task = data_import.create_inline_import("Sales Order")["name"]
		preview = data_import.preview_inline_import(task, file)
		revision = preview.preview_revision
		with patch.object(frappe, "enqueue") as enqueue:
			data_import.start_inline_import(task, revision)
			self.assertEqual(enqueue.call_args.kwargs["job_id"], data_import._sales_import_job_id(task))
			self.assertTrue(enqueue.call_args.kwargs["deduplicate"])
			with patch.object(data_import, "is_job_enqueued", return_value=True):
				data_import.start_inline_import(task, revision)
				with self.assertRaisesRegex(frappe.ValidationError, "queued or running"):
					data_import.preview_inline_import(task, replacement)
				with self.assertRaisesRegex(frappe.ValidationError, "queued or running"):
					data_import.update_inline_import_template_options(task, {"column_to_field_map": {"1": "name"}})
				with self.assertRaisesRegex(frappe.ValidationError, "queued or running"):
					data_import.discard_inline_import(task)
			enqueue.assert_called_once()
		with patch.object(data_import, "get_job_status", return_value="queued"):
			self.assertTrue(data_import.get_inline_import_status(task)["running"])
		# A native or administrative edit outside the modal still cannot substitute
		# a different file in the already queued job.
		frappe.db.set_value("Data Import", task, "import_file", replacement)
		result, orders = self.run_worker(task, revision, None)
		self.assertEqual(result["status"], "Error")
		self.assertEqual(orders, [])

	def test_retry_skips_successful_rows_and_counts_each_document_once(self):
		code = self.add_item(f"A-{self.prefix}", "Item")
		file = self.orders([["SO", "SUCCEEDED", code, 1], ["SO", "RETRY", code, 2]], "retry")
		task = data_import.create_inline_import("Sales Order")["name"]
		revision = data_import.preview_inline_import(task, file).preview_revision
		created = frappe._dict(name=self.prefix)

		def fail_one(order):
			if order.po_no == "RETRY":
				raise frappe.ValidationError("Synthetic failure")
			return created

		first, _ = self.run_worker(task, revision, fail_one)
		self.assertEqual(first["status"], "Partial Success")
		replacement = self.orders([["SO", "REPLACED", code, 1]], "retry-replacement")
		with self.assertRaisesRegex(frappe.ValidationError, "successful rows"):
			data_import.preview_inline_import(task, replacement)
		with patch.object(frappe, "enqueue") as enqueue:
			data_import.start_inline_import(task, revision)
			enqueue.assert_called_once()
		second, orders = self.run_worker(task, revision, lambda order: created)
		self.assertEqual(second["status"], "Success")
		self.assertEqual([order.po_no for order in orders], ["RETRY"])
		status = data_import.get_inline_import_status(task)
		self.assertEqual((status["total"], status["success"], status["failed"]), (2, 2, 0))

	def test_empty_item_code_with_detail_values_blocks_padded_and_empty_cells(self):
		task = data_import.create_inline_import("Sales Order")["name"]
		file = self.orders([["SO", "MISSING", "  ", 1], [None, None, None, 2]], "blanks")
		preview = data_import.preview_inline_import(task, file)
		warnings = [warning for warning in preview.warnings if warning.get("type") != "info"]
		self.assertEqual({warning["row"] for warning in warnings}, {2, 3})
		with patch.object(frappe, "enqueue") as enqueue:
			with self.assertRaisesRegex(frappe.ValidationError, "Enter an internal model or a finished goods item code"):
				data_import.start_inline_import(task)
			enqueue.assert_not_called()

	def test_replacing_an_all_failed_file_starts_fresh_counts_and_retains_history(self):
		code = self.add_item(f"A-{self.prefix}", "Item")
		task = data_import.create_inline_import("Sales Order")["name"]
		failed = self.orders([["SO", "FAIL-1", code, 1], ["SO", "FAIL-2", code, 1]], "all-failed")
		preview = data_import.preview_inline_import(task, failed)
		result, _ = self.run_worker(task, preview.preview_revision, frappe.ValidationError("Synthetic failure"))
		self.assertEqual(result["status"], "Error")
		self.assertEqual(data_import.get_inline_import_status(task)["failed"], 2)
		replacement = self.orders([["SO", "REPLACEMENT", code, 1]], "new-batch")
		preview = data_import.preview_inline_import(task, replacement)
		result, _ = self.run_worker(task, preview.preview_revision, lambda row: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Success")
		status = data_import.get_inline_import_status(task)
		self.assertEqual((status["total"], status["success"], status["failed"]), (1, 1, 0))
		self.assertEqual(frappe.db.count("Data Import Log", {"data_import": task}), 3)

	def test_delivery_note_recommended_template_uses_the_preview_mapping_for_all_items(self):
		customer = self.add_customer()
		code = self.add_item(f"D-{self.prefix}", "Item")
		fields = {"Delivery Note": ["customer", "posting_date"], "items": ["item_code", "qty"]}
		for language in ("en", "zh"):
			with self.subTest(language=language):
				frappe.local.lang = language
				config = data_import.validate_import_context("delivery_note", fields=fields)
				headers = Exporter(config["doctype"], export_fields=config["fields"], file_type="Excel").get_csv_array()[0]
				file = self.attachment(self.workbook([
					headers, [customer.name, date(2026, 12, 1), code, 1], [None, None, code, 2],
				]), language)
				task = data_import.create_inline_import("Delivery Note")["name"]
				preview = data_import.preview_inline_import(task, file)
				self.assertTrue(preview.preview_revision)
				result, notes = self.run_worker(task, preview.preview_revision, lambda note: frappe._dict(name=self.prefix))
				self.assertEqual(result["status"], "Success")
				self.assertEqual(len(notes), 1)
				self.assertEqual(notes[0].customer, customer.name)
				self.assertEqual([(row.item_code, row.qty) for row in notes[0]["items"]], [(code, 1), (code, 2)])

	def test_first_delivery_upload_keeps_legacy_header_mapping_during_validation(self):
		customer = self.add_customer()
		code = self.add_item(f"D-{self.prefix}", "Item")
		file = self.attachment(self.workbook([
			["客户 代码", "日期 (yyyy-mm-dd)", "客户订单号", "items.item_code", "items.qty"],
			[customer.custom_customer_code, to_excel(date(2026, 12, 1)), "LEGACY-PO", code, 1],
		]), "legacy")
		task = data_import.create_inline_import("Delivery Note")["name"]
		preview = data_import.preview_inline_import(task, file)
		self.assertEqual(len(preview.data), 1)
		self.assertTrue(preview.preview_revision)
		result, notes = self.run_worker(task, preview.preview_revision, lambda note: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Success")
		self.assertEqual((notes[0].customer, notes[0].po_no, getdate(notes[0].posting_date)), (
			customer.name, "LEGACY-PO", date(2026, 12, 1),
		))
		self.assertEqual(notes[0].set_posting_time, 1)

	def test_delivery_note_time_only_date_reports_its_cell_and_blocks_import(self):
		customer = self.add_customer()
		code = self.add_item(f"D-{self.prefix}", "Item")
		file = self.attachment(self.workbook([
			["客户 代码", "日期 (yyyy-mm-dd)", "items.item_code", "items.qty"],
			[customer.custom_customer_code, date(2026, 12, 1), code, 1],
			[customer.custom_customer_code, time(0, 0), code, 2],
		]), "date-with-time-only-cell")
		task = data_import.create_inline_import("Delivery Note")["name"]
		preview = data_import.preview_inline_import(task, file)
		self.assertIsNone(preview.preview_revision)
		warnings = [warning for warning in preview.warnings if warning.get("type") != "info"]
		self.assertEqual(len(warnings), 1)
		self.assertEqual((warnings[0]["row"], warnings[0]["col"]), (3, 2))
		self.assertEqual(
			warnings[0]["message"],
			"Row 3, column 2 contains only a time (00:00:00). Enter a full date (yyyy-mm-dd).",
		)
		with patch.object(frappe, "enqueue") as enqueue:
			with self.assertRaisesRegex(frappe.ValidationError, "Row 3, column 2"):
				data_import.start_inline_import(task)
			enqueue.assert_not_called()

	def test_delivery_note_invalid_dates_block_the_batch_with_row_and_column(self):
		customer = self.add_customer()
		code = self.add_item(f"D-{self.prefix}", "Item")
		headers = ["customer", "posting_date", "items.item_code", "items.qty"]
		for label, values, warning_rows in (
			("time-text", ["00:00:00"], [2]),
			("all-zero", [0], [2]),
			("mixed", [date(2026, 12, 1), 0, 0.5, -1, timedelta(hours=25), True, False, 1e30], list(range(3, 10))),
		):
			with self.subTest(label=label):
				rows = [[customer.name, value, code, 1] for value in values]
				file = self.attachment(self.workbook([headers, *rows]), label)
				task = data_import.create_inline_import("Delivery Note")["name"]
				preview = data_import.preview_inline_import(task, file)
				self.assertIsNone(preview.preview_revision)
				self.assertNotIn("%H", preview.columns[2].get("date_format") or "")
				warnings = [warning for warning in preview.warnings if warning.get("type") != "info"]
				self.assertEqual([(warning["row"], warning["col"]) for warning in warnings], [
					(row_number, 2) for row_number in warning_rows
				])
				with patch.object(frappe, "enqueue") as enqueue:
					with self.assertRaisesRegex(frappe.ValidationError, "Enter a full date"):
						data_import.start_inline_import(task)
					enqueue.assert_not_called()
				result, notes = self.run_worker(task, preview.preview_revision, None)
				self.assertEqual(result["status"], "Error")
				self.assertEqual(notes, [])

	def test_delivery_note_uses_and_rechecks_the_workbook_date_system(self):
		from frappe.core.doctype.file.file import File

		customer = self.add_customer()
		code = self.add_item(f"D-{self.prefix}", "Item")
		posting_date = date(2026, 12, 1)
		rows = [
			["customer", "posting_date", "items.item_code", "items.qty"],
			[customer.name, to_excel(posting_date, epoch=MAC_EPOCH), code, 1],
		]
		file = self.attachment(self.workbook(rows, epoch=MAC_EPOCH), "mac-date")
		task = data_import.create_inline_import("Delivery Note")["name"]
		preview = data_import.preview_inline_import(task, file)
		self.assertTrue(preview.preview_revision)
		with patch.object(frappe, "enqueue") as enqueue:
			data_import.start_inline_import(task, preview.preview_revision)
			enqueue.assert_called_once()

		with patch.object(File, "get_content", return_value=self.workbook(rows, epoch=WINDOWS_EPOCH)):
			with patch.object(frappe, "enqueue") as enqueue:
				with self.assertRaisesRegex(frappe.ValidationError, "changed since the preview"):
					data_import.start_inline_import(task, preview.preview_revision)
				enqueue.assert_not_called()
			result, notes = self.run_worker(task, preview.preview_revision, None)
			self.assertEqual(result["status"], "Error")
			self.assertEqual(notes, [])
			self.assertIn("changed since the preview", data_import.get_inline_import_status(task)["warnings"][0]["message"])

		result, notes = self.run_worker(task, preview.preview_revision, lambda note: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Success")
		self.assertEqual([getdate(note.posting_date) for note in notes], [posting_date])
