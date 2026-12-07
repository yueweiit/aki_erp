import json
from datetime import date, time, timedelta
from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import frappe
from frappe.core.doctype.data_import import data_import as native_data_import
from frappe.core.doctype.data_import.exporter import Exporter
from frappe.core.doctype.data_import.importer import Column, Importer, column_fieldname, get_df_for_column_header
from frappe.tests import IntegrationTestCase
from frappe.utils import getdate
from openpyxl import Workbook, load_workbook
from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH, to_excel

from client_akivision.client_akivision.api import data_import
from client_akivision.utils import access_policy_output
from client_akivision.utils.data_import_template import AKIDataImportExporter, is_document_template


class TestTemplateFieldMapping(TestCase):
	def setUp(self):
		language = frappe.local.lang
		self.addCleanup(setattr, frappe.local, "lang", language)
		frappe.local.lang = "zh"

	def test_exported_labels_round_trip_through_both_import_paths(self):
		for doctype, fields, expected in (
			("Item", {"Item": ["item_code", "stock_uom"]}, ["item_code", "stock_uom"]),
			("Asset", {"Asset": ["item_code", "custom_asset_specification"]}, ["item_code", "custom_asset_specification"]),
			("Sales Order", {"Sales Order": ["delivery_date"], "items": ["delivery_date"]}, ["delivery_date", "items.delivery_date"]),
			("BOM", {"items": ["custom_excel_drawing_no", "custom_engineering_drawing_no"]},
			 ["items.custom_excel_drawing_no", "items.custom_engineering_drawing_no"]),
			("Payment Entry", {"Payment Entry": ["custom_excel_total_amount", "paid_amount"]}, ["custom_excel_total_amount", "paid_amount"]),
		):
			with self.subTest(doctype=doctype):
				headers = AKIDataImportExporter(doctype, export_fields=fields).get_csv_array()[0]
				self.assertEqual(len(headers), len(set(headers)))
				self.assertEqual([column_fieldname(get_df_for_column_header(doctype, label)) for label in headers], expected)
				self.assertEqual(list(data_import.map_import_headers(doctype, headers).values()), expected)
				if doctype == "Item":
					self.assertEqual(headers, ["物料编码", "单位"])

	def test_old_business_columns_remain_supported(self):
		self.assertEqual(data_import.map_import_headers("Sales Order", ["交货日期", "产品代码", "内部机种"]), {
			"0": "items.delivery_date", "1": "items.item_code", "2": "Don't Import",
		})
		self.assertEqual(data_import.map_import_headers("Asset", ["规格型号", "custom_asset_specification"]), {
			"0": "item_code", "1": "custom_asset_specification",
		})
		self.assertEqual(data_import.map_import_headers("Asset", ["规格型号"]), {"0": "custom_asset_specification"})
		self.assertEqual(data_import.map_import_headers("Timesheet", ["姓名", "部门"]), {"0": "employee", "1": "department"})
		self.assertEqual(data_import.map_import_headers("Payment Entry", ["总金额", "已收金额"]), {
			"0": "custom_excel_total_amount", "1": "received_amount",
		})

	def test_document_templates_use_native_fields_while_old_ledgers_keep_their_headers(self):
		for sheet_id, legacy_headers in (
			("purchase_order", ["单号", "供应商", "物料编码", "数量"]),
			("purchase_receipt", ["入库日期", "送货单号", "物料编码", "入库数量"]),
			("stock_entry", ["出库日期", "领料单号", "物料编码", "出库数量"]),
			("payment_received", ["订单号", "客户名称", "总金额", "已收金额"]),
			("payment_terms", ["收款方式", "账期天数"]),
			("sample_loan_out", ["客户", "借出日期", "型号", "借出数量"]),
		):
			with self.subTest(sheet_id=sheet_id):
				doctype = data_import._table_config()[sheet_id]["doctype"]
				fields = {
					group["key"]: [field["fieldname"] for field in group["fields"] if field["default_selected"]]
					for group in data_import.get_import_fields(sheet_id)
				}
				headers = AKIDataImportExporter(doctype, export_fields=fields).get_csv_array()[0]
				self.assertTrue(is_document_template(doctype, headers))
				self.assertFalse(is_document_template(doctype, legacy_headers))


class TestImportExecutionSafety(TestCase):
	def _importer(self, doctype, rows, *, workbook=None):
		task = frappe.get_doc({
			"doctype": "Data Import", "reference_doctype": doctype, "import_type": "Insert New Records",
			"import_file": "/tmp", "template_options": frappe.as_json({
				"column_to_field_map": data_import.map_import_headers(doctype, rows[0]),
			}),
		})
		task.name = "read-only-test-import"

		def read(source):
			return source.read_content(workbook, "xlsx") if workbook else rows

		with patch.object(data_import._SalesExcelImportFile, "get_data_from_template_file", read):
			return task, task.get_importer()

	def test_payment_workbook_carries_direction_even_when_renamed_and_column_is_blank(self):
		original_response = frappe.local.response
		self.addCleanup(setattr, frappe.local, "response", original_response)
		for sheet, payment_type, party_type in (
			("purchase_payment", "Pay", "Supplier"), ("payment_received", "Receive", "Customer"),
		):
			with self.subTest(sheet=sheet):
				frappe.local.response = frappe._dict()
				access_policy_output.download_template(
					"Payment Entry", {"Payment Entry": ["payment_type", "paid_amount"]},
					"blank_template", file_type="Excel", template_sheet=sheet,
				)
				workbook = load_workbook(BytesIO(frappe.response["filecontent"]))
				headers = next(workbook.active.values)
				workbook.active.append([None, 10])
				buffer = BytesIO()
				workbook.save(buffer)
				workbook.close()

				_, importer = self._importer("Payment Entry", [headers], workbook=buffer.getvalue())
				payload = importer.import_file.get_payloads_for_import()[0].doc
				self.assertEqual(importer.import_file.template_sheet, sheet)
				self.assertEqual((payload.payment_type, payload.party_type), (payment_type, party_type))
				self.assertFalse(data_import._document_import_warnings(importer))

	def test_unmarked_payment_requires_explicit_direction(self):
		for direction, expected_warning in ((None, True), ("Pay", False)):
			with self.subTest(direction=direction):
				_, importer = self._importer("Payment Entry", [["payment_type", "paid_amount"], [direction, 10]])
				warnings = importer.get_data_for_import_preview().warnings
				self.assertEqual(any(w.get("code") == data_import.PAYMENT_DIRECTION_WARNING for w in warnings), expected_warning)

	def test_payment_template_blocks_conflicting_direction(self):
		_, importer = self._importer("Payment Entry", [["payment_type", "paid_amount"], ["Receive", 10]])
		importer.import_file.template_sheet = "purchase_payment"
		self.assertTrue(any(w.get("code") == data_import.PAYMENT_DIRECTION_WARNING for w in data_import._document_import_warnings(importer)))

	def test_mixed_legacy_purchase_ledger_keeps_its_dispatch_path(self):
		rows = [
			["单号", "供应商", "订单日期", "物料编码", "数量", "含税价", "物料说明 [items.description]"],
			["QA-PO", None, None, None, 2, 10, "Part A"],
			["QA-PO", None, None, None, 3, 20, "Part B"],
		]
		task, importer = self._importer("Purchase Order", rows)
		task.status = "Pending"
		with (
			patch.object(data_import, "_get_inline_import_task", return_value=task),
			patch.object(task, "get_importer", return_value=importer),
			patch.object(data_import, "_run_purchase_order_import") as legacy,
			patch.object(importer, "import_data") as standard,
		):
			data_import.run_inline_import(task.name)
		legacy.assert_called_once_with(task)
		standard.assert_not_called()

	def test_document_preview_and_worker_both_block_invalid_warehouse(self):
		task, importer = self._importer("Purchase Order", [
			["transaction_date", "items.warehouse", "items.qty"],
			[date.today(), f"missing-warehouse-{uuid4().hex}", 1],
		])
		task.status = "Pending"
		with patch.object(task, "get_importer", return_value=importer):
			preview = data_import._get_inline_import_preview(task)
		self.assertTrue([warning for warning in preview.warnings if warning.get("type") != "info"])
		with (
			patch.object(importer, "before_import"),
			patch.object(task, "db_set") as write_state,
			patch.object(importer, "process_doc") as save,
		):
			importer.import_data()
		save.assert_not_called()
		result = write_state.call_args.args[0]
		self.assertEqual(result["status"], "Error")
		self.assertTrue(json.loads(result["template_warnings"]))

	def test_insert_mode_cannot_overwrite_item_and_update_uses_provided_fields_only(self):
		importer = Mock(import_type="Insert New Records")
		with patch.object(frappe.db, "exists", return_value="QA-ITEM"):
			with self.assertRaises(frappe.ValidationError):
				data_import._import_item_row(importer, frappe._dict(item_code="QA-ITEM"))
		frappe.clear_messages()
		importer.process_doc.assert_not_called()

		importer.import_type = "Update Existing Records"
		payload = frappe._dict(doc=frappe._dict(item_code="QA-ITEM", item_name="New name", description=None))
		data_import._normalize_import_payloads("Item", [payload], import_type=importer.import_type)
		with patch.object(frappe.db, "get_value", return_value="QA-ITEM"):
			data_import._import_item_row(importer, payload.doc)
		values = importer.process_doc.call_args.args[0]
		self.assertEqual(values.item_name, "New name")
		self.assertFalse(set(values).intersection({"description", "stock_uom", "item_group", "is_sales_item"}))

	def test_non_sales_import_start_has_one_deterministic_job(self):
		task = frappe._dict(name="QA-TASK", reference_doctype="Purchase Order", import_file="/tmp", status="Pending")
		with (
			patch.object(data_import, "_get_inline_import_task", return_value=task) as get_task,
			patch.object(data_import, "is_job_enqueued", side_effect=[False, True]),
			patch.object(data_import, "_document_importer", return_value=None),
			patch.object(data_import, "_inline_import_has_success", return_value=False),
			patch.object(frappe, "enqueue") as enqueue,
		):
			data_import.start_inline_import(task.name)
			data_import.start_inline_import(task.name)
		get_task.assert_called_with(task.name, for_update=True)
		enqueue.assert_called_once()
		self.assertEqual(enqueue.call_args.kwargs["job_id"], f"data_import||{task.name}")
		self.assertTrue(enqueue.call_args.kwargs["deduplicate"])

	def test_partial_status_while_worker_runs_is_not_terminal(self):
		task = frappe._dict(name="QA-TASK", reference_doctype="Purchase Order", status="Partial Success", payload_count=2)
		with (
			patch.object(data_import, "_get_inline_import_task", return_value=task),
			patch.object(data_import, "get_job_status", return_value="started"),
			patch.object(frappe.db, "get_values", return_value=[frappe._dict(success=1)]),
		):
			progress = data_import.get_inline_import_status(task.name)
		self.assertTrue(progress["running"])
		self.assertEqual((progress["success"], progress["total"]), (1, 2))

		task.status = "Pending"
		task.template_warnings = json.dumps([{"type": "warning", "message": "Invalid warehouse"}])
		with (
			patch.object(data_import, "_get_inline_import_task", return_value=task),
			patch.object(data_import, "get_job_status", return_value="finished"),
			patch.object(frappe.db, "get_values", return_value=[]),
		):
			progress = data_import.get_inline_import_status(task.name)
		self.assertFalse(progress["running"])
		self.assertEqual(progress["status"], "Error")
		self.assertEqual(progress["warnings"][0]["message"], "Invalid warehouse")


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
		self.assertTrue(product_fields["custom_product_category"]["default_selected"])
		self.assertFalse(safety_fields["custom_product_category"]["default_selected"])
		self.assertTrue(product_fields["item_code"]["default_selected"])
		self.assertTrue(safety_fields["item_code"]["default_selected"])

	def test_product_list_defaults_cover_core_fields(self):
		table = next(row for row in data_import.get_import_tables() if row["sheet_id"] == "product_list")
		self.assertEqual(table["doctype"], "Item")
		fields = {
			field["fieldname"]: field
			for group in data_import.get_import_fields("product_list")
			for field in group["fields"]
		}
		for fieldname in ("item_group", "item_code", "item_name", "custom_product_category"):
			self.assertTrue(fields[fieldname]["writable"])
			self.assertTrue(fields[fieldname]["default_selected"])
		for fieldname in ("custom_product_name", "custom_product_status", "description"):
			self.assertTrue(fields[fieldname]["writable"])
			self.assertFalse(fields[fieldname]["default_selected"])

	def test_delivery_note_defaults_keep_transaction_values(self):
		groups = {group["key"]: group for group in data_import.get_import_fields("delivery_note")}
		head_fields = {field["fieldname"]: field for field in groups["Delivery Note"]["fields"]}
		item_fields = {field["fieldname"]: field for field in groups["items"]["fields"]}
		for fieldname in ("company", "customer", "posting_date", "po_no", "custom_excel_delivery_no"):
			self.assertTrue(head_fields[fieldname]["writable"])
			self.assertTrue(head_fields[fieldname]["default_selected"])
		self.assertFalse(head_fields["custom_excel_delivery_no"]["locked"])
		for fieldname in ("item_code", "qty", "rate", "warehouse"):
			self.assertTrue(item_fields[fieldname]["writable"])
			self.assertTrue(item_fields[fieldname]["default_selected"])
		for fieldname in ("naming_series", "posting_time", "custom_excel_invoice_no"):
			self.assertFalse(head_fields[fieldname]["default_selected"])
		for fieldname in ("item_name", "custom_excel_model", "uom", "custom_excel_order_amount"):
			self.assertTrue(item_fields[fieldname]["writable"])
			self.assertFalse(item_fields[fieldname]["default_selected"])

	def test_delivery_note_presentation_keeps_source_fields(self):
		presentation = data_import.get_import_presentation("delivery_note")
		self.assertTrue({"custom_excel_delivery_no", "custom_excel_invoice_no", "custom_excel_order_status"}.issubset(presentation["list_fields"]))
		self.assertTrue({"custom_excel_model", "custom_excel_unit", "custom_excel_order_amount"}.issubset(presentation["child_tables"][0]["fields"]))

	def test_delivery_note_recheck_sees_transaction_committed_after_plan(self):
		model = "IMPORT-QA-" + uuid4().hex
		original, competing = f"FG-{model}", f"COMPETING-{model}"
		payload = frappe._dict(rows=[frappe._dict(row_number=2, delivery_note_model_match=(model, original))])

		def add_candidate(code):
			frappe.get_doc({
				"doctype": "Item", "name": code, "item_code": code, "item_name": code,
				"custom_internal_model": model, "item_group": data_import.FINISHED_GOODS_ITEM_GROUP, "disabled": 0,
			}).db_insert()

		with self.primary_connection(), self.secondary_connection():
			try:
				with self.primary_connection():
					add_candidate(original)
					self.assertEqual(data_import._resolve_finished_goods({model}, "custom_internal_model"), {model: original})
				add_candidate(competing)
				frappe.db.commit()
				with self.primary_connection(), patch.object(frappe.local, "lang", "en"):
					with self.assertRaisesRegex(frappe.ValidationError, "changed"):
						data_import._validate_delivery_note_models_before_save(payload)
			finally:
				# Release the locking read before removing the committed candidate.
				with self.primary_connection():
					frappe.db.rollback()
				frappe.db.delete("Item", {"name": competing})
				frappe.db.commit()

	def test_purchase_receipt_defaults_keep_stock_values(self):
		groups = {group["key"]: group for group in data_import.get_import_fields("purchase_receipt")}
		head_fields = {field["fieldname"]: field for field in groups["Purchase Receipt"]["fields"]}
		item_fields = {field["fieldname"]: field for field in groups["items"]["fields"]}
		for fieldname in ("company", "supplier", "posting_date", "supplier_delivery_note"):
			self.assertTrue(head_fields[fieldname]["writable"])
			self.assertTrue(head_fields[fieldname]["default_selected"])
		for fieldname in ("item_code", "qty", "warehouse", "rate"):
			self.assertTrue(item_fields[fieldname]["writable"])
			self.assertTrue(item_fields[fieldname]["default_selected"])
		self.assertFalse(head_fields["custom_excel_operator"]["default_selected"])
		self.assertTrue(item_fields["custom_excel_purchase_order"]["writable"])
		self.assertFalse(item_fields["custom_excel_purchase_order"]["default_selected"])

	def test_purchase_receipt_presentation_keeps_all_source_columns(self):
		presentation = data_import.get_import_presentation("purchase_receipt")
		self.assertTrue({"custom_excel_receipt_type", "custom_excel_delivery_note", "custom_lens_receipt_no", "custom_reconciliation_date"}.issubset(presentation["list_fields"]))
		self.assertTrue({"custom_excel_item_name", "custom_excel_version", "custom_excel_applicable_model", "custom_excel_item_group", "custom_excel_source_qty", "custom_excel_total_amount", "custom_excel_warehouse"}.issubset(presentation["child_tables"][0]["fields"]))

	def test_bom_template_defaults_cover_required_fields(self):
		groups = {group["key"]: group for group in data_import.get_import_fields("bom")}
		head_fields = {field["fieldname"]: field for field in groups["BOM"]["fields"]}
		item_fields = {field["fieldname"]: field for field in groups["items"]["fields"]}
		for fieldname in ("item", "company"):
			self.assertTrue(head_fields[fieldname]["writable"])
			self.assertTrue(head_fields[fieldname]["default_selected"])
		for fieldname in ("item_code", "qty", "bom_no"):
			self.assertTrue(item_fields[fieldname]["writable"])
			self.assertTrue(item_fields[fieldname]["default_selected"])
		self.assertFalse(head_fields["quantity"]["default_selected"])
		self.assertFalse(head_fields["quantity"]["locked"])
		for fieldname in ("uom", "rate", "item_name", "custom_import_level"):
			self.assertFalse(item_fields[fieldname]["default_selected"])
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
		self.assertFalse(fields["custom_responsible_business_name"]["default_selected"])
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
		self.assertFalse(fields["supplier_primary_contact"]["default_selected"])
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

	def test_sales_order_recommends_manual_inputs_and_keeps_update_columns(self):
		groups = {group["key"]: group["fields"] for group in data_import.get_import_fields("sales_order")}
		fields = {field["fieldname"]: field for field in groups["Sales Order"]}
		self.assertTrue(fields["customer"]["locked"])
		self.assertTrue(fields["naming_series"]["writable"])
		self.assertFalse(fields["naming_series"]["default_selected"])
		self.assertFalse(fields["naming_series"]["locked"])
		self.assertFalse(any(field["default_selected"] for field in groups["taxes"]))
		update = data_import.get_import_fields("sales_order", "Update Existing Records")[0]["fields"]
		self.assertTrue(next(field for field in update if field["fieldname"] == "name")["locked"])
		self.assertTrue(next(field for field in update if field["fieldname"] == "custom_remarks")["default_selected"])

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

	def workbook(self, rows, *, other_tab=False, epoch=WINDOWS_EPOCH, formats=None):
		book = Workbook()
		book.epoch = epoch
		sheet = book.create_sheet("Data") if other_tab else book.active
		for row in rows:
			sheet.append(row)
		for cell, format_string in (formats or {}).items():
			sheet[cell].number_format = format_string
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

	def add_customer(self, suffix=""):
		label = self.prefix + suffix
		customer = frappe.get_doc({
			"doctype": "Customer", "name": f"C-{label}", "customer_name": label,
			"custom_customer_code": f"EXCEL-{label}",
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

	def test_delivery_note_resolves_short_models_in_the_product_code_column(self):
		customer = self.add_customer()
		model = f"MODEL-{self.prefix}"
		finished = self.add_item(f"FG-{self.prefix}", "Finished product", internal_model=f"\u3000{model}\t")
		component = self.add_item(f"PART-{self.prefix}", "Component", internal_model=model, item_group="镜片")
		self.add_item(f"DISABLED-{self.prefix}", "Disabled product", internal_model=model, disabled=1)
		self.add_item(f"OTHER-{self.prefix}", "Other product", internal_model=component)
		file = self.attachment(self.workbook([
			["customer", "送货单号", "产品代码", "数量"],
			[customer.name, "DN-1", model, 2],
			[None, "DN-1", component, 3],
		]), "delivery-model")
		task = data_import.create_inline_import("Delivery Note")["name"]
		preview = data_import.preview_inline_import(task, file)
		self.assertEqual(preview.delivery_note_summary, {"document_count": 1, "item_count": 2})
		self.assertEqual([row[3] for row in preview.data], [finished, component])
		native_preview = native_data_import.get_preview_from_template(task, import_file=file)
		self.assertEqual(native_preview.preview_revision, preview.preview_revision)
		self.assertEqual([row[3] for row in native_preview.data], [finished, component])
		with patch.object(frappe, "enqueue") as enqueue:
			self.assertTrue(data_import.start_inline_import(task, preview.preview_revision)["queued"])
			enqueue.assert_called_once()
		result, notes = self.run_worker(task, preview.preview_revision, lambda note: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Success")
		self.assertEqual([(item.item_code, item.qty) for item in notes[0]["items"]], [(finished, 2), (component, 3)])

	def test_delivery_note_prefers_database_item_matches_to_internal_models(self):
		customer = self.add_customer()
		item_id = self.add_item(f"Réf-ID-{self.prefix}", "First component", item_group="镜片")
		item_code = self.add_item(f"CODE-{self.prefix}", "Second component", item_group="镜片")
		frappe.db.set_value("Item", item_code, "item_code", f"Réf-Code-{self.prefix}")
		item_label = self.add_item(f"LABEL-{self.prefix}", f"Réf-Name-{self.prefix}", item_group="镜片")
		inputs = [f"Ref-{field}-{self.prefix}" for field in ("ID", "Code", "Name")]
		items = [item_id, item_code, item_label]
		for index, (field, value, item) in enumerate(zip(("name", "item_code", "item_name"), inputs, items, strict=True)):
			if frappe.db.get_value("Item", {field: value}, "name") != item:
				self.skipTest("This lookup requires an accent-insensitive Item collation")
			self.add_item(f"FG-{index}-{self.prefix}", "Unrelated finished product", internal_model=value)
		rows = [[customer.name, "DN-1", value, 1] for value in inputs]
		url = self.attachment(self.workbook([
			["customer", "送货单号", "产品代码", "数量"], *rows,
		]), "delivery-accent-collision")
		task = data_import.create_inline_import("Delivery Note")["name"]
		preview = data_import.preview_inline_import(task, url)
		self.assertTrue(preview.preview_revision)
		self.assertEqual([row[3] for row in preview.data], items)
		result, notes = self.run_worker(task, preview.preview_revision, lambda note: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Success")
		self.assertEqual([row.item_code for row in notes[0]["items"]], items)

	def test_delivery_note_models_require_a_unique_readable_finished_item(self):
		customer = self.add_customer()
		duplicate = f"DUPLICATE-{self.prefix}"
		self.add_item(f"A-{self.prefix}", "First finished product", internal_model=duplicate)
		hidden_duplicate = self.add_item(f"B-{self.prefix}", "Second finished product", internal_model=f" {duplicate}")
		unreadable = f"UNREADABLE-{self.prefix}"
		hidden_item = self.add_item(f"HIDDEN-{self.prefix}", "Restricted product", internal_model=unreadable)
		no_enabled_finished = f"NO-ENABLED-{self.prefix}"
		self.add_item(f"DISABLED-{self.prefix}", "Disabled product", internal_model=no_enabled_finished, disabled=1)
		self.add_item(f"PART-{self.prefix}", "Component", internal_model=no_enabled_finished, item_group="镜片")
		disabled_label = f"RETIRED-LABEL-{self.prefix}"
		self.add_item(f"RETIRED-{self.prefix}", disabled_label, disabled=1)
		self.add_item(f"COLLISION-{self.prefix}", "Alternate product", internal_model=disabled_label)
		file = self.attachment(self.workbook([
			["customer", "送货单号", "产品代码", "数量"],
			[customer.name, "DN-1", duplicate, 1],
			[None, "DN-1", unreadable, 2],
			[None, "DN-1", no_enabled_finished, 3],
			[None, "DN-1", disabled_label, 4],
		]), "delivery-model-errors")
		task = data_import.create_inline_import("Delivery Note")["name"]
		get_list = frappe.get_list

		def restrict_item_access(doctype, *args, **kwargs):
			result = get_list(doctype, *args, **kwargs)
			if doctype == "Item" and kwargs.get("pluck") == "name":
				return [name for name in result if name not in {hidden_duplicate, hidden_item}]
			return result

		with patch.object(frappe, "get_list", side_effect=restrict_item_access):
			preview = data_import.preview_inline_import(task, file)
			self.assertIsNone(preview.preview_revision)
			warnings = [warning for warning in preview.warnings if warning.get("type") != "info"]
			self.assertEqual([(warning["row"], warning["col"]) for warning in warnings], [(2, 3), (3, 3), (4, 3), (5, 3)])
			for warning in warnings[:3]:
				self.assertIn("the internal model does not identify a unique enabled finished good", warning["message"])
			self.assertIn("No unique item you can access", warnings[-1]["message"])
			with patch.object(frappe, "enqueue") as enqueue:
				with self.assertRaises(frappe.ValidationError):
					data_import.start_inline_import(task)
				enqueue.assert_not_called()

	def test_delivery_note_rechecks_model_uniqueness_before_each_document_save(self):
		customer = self.add_customer()
		direct = self.add_item(f"DIRECT-{self.prefix}", "Direct product")
		model = f"MODEL-{self.prefix}"
		self.add_item(f"FG-{self.prefix}", "First finished product", internal_model=model)
		file = self.attachment(self.workbook([
			["customer", "送货单号", "产品代码", "数量"],
			[customer.name, "DN-1", direct, 1],
			[customer.name, "DN-2", model, 2],
		]), "delivery-model-changed")
		task = data_import.create_inline_import("Delivery Note")["name"]
		preview = data_import.preview_inline_import(task, file)
		self.assertTrue(preview.preview_revision)

		def save_first(_note):
			self.add_item(f"ALTERNATE-{self.prefix}", "New finished product", internal_model=model)
			return frappe._dict(name=self.prefix)

		result, notes = self.run_worker(task, preview.preview_revision, save_first)
		self.assertEqual(result["status"], "Partial Success")
		self.assertEqual([note.custom_excel_delivery_no for note in notes], ["DN-1"])
		status = data_import.get_inline_import_status(task)
		self.assertEqual(status["failures"][0]["rows"], [3])
		self.assertIn(f"internal model {model} in Excel row 3 has changed", status["failures"][0]["message"])

	def test_delivery_note_recommended_template_uses_the_preview_mapping_for_all_items(self):
		customer = self.add_customer()
		code = self.add_item(f"D-{self.prefix}", "Item")
		other_code = self.add_item(f"E-{self.prefix}", "Second item")
		fields = {"Delivery Note": ["customer", "posting_date"], "items": ["item_code", "qty"]}
		for language in ("en", "zh"):
			with self.subTest(language=language):
				frappe.local.lang = language
				config = data_import.validate_import_context("delivery_note", fields=fields)
				headers = Exporter(config["doctype"], export_fields=config["fields"], file_type="Excel").get_csv_array()[0]
				file = self.attachment(self.workbook([
					headers, [customer.name, date(2026, 12, 1), code, 1], [None, None, other_code, 2],
				]), language)
				task = data_import.create_inline_import("Delivery Note")["name"]
				preview = data_import.preview_inline_import(task, file)
				self.assertTrue(preview.preview_revision)
				self.assertEqual(preview.delivery_note_summary, {"document_count": 1, "item_count": 2})
				result, notes = self.run_worker(task, preview.preview_revision, lambda note: frappe._dict(name=self.prefix))
				self.assertEqual(result["status"], "Success")
				self.assertEqual(len(notes), 1)
				self.assertEqual(notes[0].customer, customer.name)
				self.assertEqual([(row.item_code, row.qty) for row in notes[0]["items"]], [(code, 1), (other_code, 2)])

	def test_delivery_note_groups_repeated_source_numbers_and_retries_by_document(self):
		customer = self.add_customer()
		items = [self.add_item(f"D{index}-{self.prefix}", f"Item {index}") for index in range(5)]
		posting_date = date(2026, 12, 1)
		file = self.attachment(self.workbook([
			["items.item_code", "items.qty", "customer", "posting_date", "客户订单号", "送货单号"],
			[items[0], 1, None, None, None, "0007"],
			[items[1], 2, None, None, None, None],
			[items[2], 3, customer.name, posting_date, "PO-8", "0008"],
			[],
			[items[3], 4, customer.custom_customer_code, posting_date, "PO-7", "0007"],
			[items[4], 5, customer.name, to_excel(posting_date), "PO-7", "0007"],
		]), "repeated-delivery-number")
		task = data_import.create_inline_import("Delivery Note")["name"]
		preview = data_import.preview_inline_import(task, file)
		revision = preview.preview_revision
		self.assertTrue(revision)
		self.assertEqual(preview.delivery_note_summary, {"document_count": 2, "item_count": 5})
		self.assertEqual([row[0] for row in preview.data], [2, 3, 4, 6, 7])
		self.assertEqual(frappe.db.get_value("Data Import", task, "payload_count"), 2)
		native_preview = native_data_import.get_preview_from_template(task, import_file=file)
		self.assertEqual(native_preview.delivery_note_summary, preview.delivery_note_summary)
		self.assertEqual(native_preview.preview_revision, revision)
		with patch.object(frappe, "enqueue") as enqueue:
			self.assertTrue(native_data_import.form_start_import(task))
			job_id = enqueue.call_args.kwargs["job_id"]
			self.assertEqual(job_id, f"data_import||{task}")
			with patch.object(data_import, "is_job_enqueued", side_effect=lambda job: job == job_id):
				self.assertTrue(data_import.start_inline_import(task, revision)["queued"])
			with patch.object(data_import, "is_job_enqueued", side_effect=lambda job: job == data_import._sales_import_job_id(task)):
				self.assertTrue(native_data_import.form_start_import(task))
			enqueue.assert_called_once()
		saved_task = frappe.get_doc("Data Import", task)
		saved_task.template_options = "{}"
		with self.assertRaisesRegex(frappe.ValidationError, "Use the Delivery Note list import dialog"):
			saved_task.save(ignore_permissions=True)

		def fail_second(note):
			if note.custom_excel_delivery_no == "0008":
				raise frappe.ValidationError("Synthetic failure")
			return frappe._dict(name=self.prefix)

		first, notes = self.run_worker(task, revision, fail_second)
		self.assertEqual(first["status"], "Partial Success")
		self.assertEqual([note.custom_excel_delivery_no for note in notes], ["0007", "0008"])
		self.assertEqual([item.qty for item in notes[0]["items"]], [1, 2, 4, 5])
		self.assertEqual((notes[0].customer, notes[0].po_no, getdate(notes[0].posting_date), notes[0].set_posting_time), (
			customer.name, "PO-7", posting_date, 1,
		))
		rows = frappe.get_all(
			"Data Import Log", filters={"data_import": task}, pluck="row_indexes", order_by="log_index",
		)
		self.assertEqual([json.loads(value) for value in rows], [[2, 3, 6, 7], [4]])

		second, notes = self.run_worker(task, revision, lambda note: frappe._dict(name=self.prefix))
		self.assertEqual(second["status"], "Success")
		self.assertEqual([note.custom_excel_delivery_no for note in notes], ["0008"])
		status = data_import.get_inline_import_status(task)
		self.assertEqual((status["total"], status["success"], status["failed"]), (2, 2, 0))

	def test_delivery_note_approval_number_does_not_group_documents(self):
		customer = self.add_customer()
		code = self.add_item(f"D-{self.prefix}", "Item")
		file = self.attachment(self.workbook([
			["customer", "items.item_code", "items.qty", "审批号"],
			[customer.name, code, 1, "APPROVAL-1"],
			[customer.name, code, 2, "APPROVAL-1"],
		]), "delivery-approval-number")
		task = data_import.create_inline_import("Delivery Note")["name"]
		preview = data_import.preview_inline_import(task, file)
		self.assertEqual(preview.delivery_note_summary, {"document_count": 2, "item_count": 2})

	def test_delivery_note_header_conflicts_block_preview_start_and_worker(self):
		customer = self.add_customer()
		other_customer = self.add_customer("-other")
		code = self.add_item(f"D-{self.prefix}", "Item")
		file = self.attachment(self.workbook([
			["customer", "客户代码", "posting_date", "客户订单号", "items.item_code", "items.qty", "送货单号"],
			[customer.name, None, date(2026, 12, 1), "PO-1", code, 1, "DN-1"],
			[],
			[None, other_customer.custom_customer_code, date(2026, 12, 2), "PO-2", code, 2, "DN-1"],
		]), "conflicting-delivery-headers")
		task = data_import.create_inline_import("Delivery Note")["name"]
		preview = data_import.preview_inline_import(task, file)
		self.assertIsNone(preview.preview_revision)
		self.assertIsNone(preview.delivery_note_summary)
		warnings = [warning for warning in preview.warnings if warning.get("type") != "info"]
		self.assertEqual({(warning["row"], warning["col"]) for warning in warnings}, {(4, 2), (4, 3), (4, 4)})
		for warning in warnings:
			self.assertIn("Excel rows 2 and 4", warning["message"])
		with patch.object(frappe, "enqueue") as enqueue:
			with self.assertRaisesRegex(frappe.ValidationError, "Excel rows 2 and 4"):
				data_import.start_inline_import(task)
			with self.assertRaisesRegex(frappe.ValidationError, "Excel rows 2 and 4"):
				native_data_import.form_start_import(task)
			enqueue.assert_not_called()
		result, notes = self.run_worker(task, None, lambda note: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Error")
		self.assertEqual(notes, [])

	def test_delivery_note_groups_by_company_and_flags_ambiguous_blank_company(self):
		customer = self.add_customer()
		code = self.add_item(f"D-{self.prefix}", "Item")
		other_code = self.add_item(f"E-{self.prefix}", "Second item")
		company_a, company_b = (f"{self.prefix}-{suffix}" for suffix in ("A", "B"))
		for company in (company_a, company_b):
			frappe.get_doc({
				"doctype": "Company", "name": company, "company_name": company, "cost_center": f"CC-{company}",
			}).db_insert()
		rows = [
			["company", "customer", "items.item_code", "items.qty", "送货单号"],
			[None, customer.name, code, 1, "SINGLE"],
			[company_a, customer.name, code, 2, "SHARED"],
			[company_b, customer.name, code, 3, "SHARED"],
			[company_a, None, other_code, 4, "SINGLE"],
		]
		task = data_import.create_inline_import("Delivery Note")["name"]
		ambiguous_file = self.attachment(self.workbook([*rows, [None, customer.name, code, 5, "SHARED"]]), "ambiguous-company")
		preview = data_import.preview_inline_import(task, ambiguous_file)
		self.assertIsNone(preview.preview_revision)
		self.assertTrue(any(w.get("row") == 6 and "multiple companies" in w["message"] for w in preview.warnings))

		file = self.attachment(self.workbook(rows), "distinct-companies")
		preview = data_import.preview_inline_import(task, file)
		self.assertEqual(preview.delivery_note_summary, {"document_count": 3, "item_count": 4})
		result, notes = self.run_worker(task, preview.preview_revision, lambda note: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Success")
		self.assertEqual([(note.company, note.custom_excel_delivery_no) for note in notes], [
			(company_a, "SINGLE"), (company_a, "SHARED"), (company_b, "SHARED"),
		])
		self.assertEqual([item.cost_center for item in notes[0]["items"]], [f"CC-{company_a}"] * 2)

	def test_delivery_note_rejects_conflicting_or_unknown_secondary_customer_codes(self):
		customer = self.add_customer()
		other_customer = self.add_customer("-other")
		code = self.add_item(f"D-{self.prefix}", "Item")
		other_code = self.add_item(f"E-{self.prefix}", "Second item")
		for customer_code, expected in (
			(other_customer.custom_customer_code, "conflicting values"),
			("NO-MATCH-" + self.prefix, "does not identify a unique customer"),
		):
			with self.subTest(customer_code=customer_code):
				file = self.attachment(self.workbook([
					["customer", "客户代码", "items.item_code", "items.qty", "送货单号"],
					[customer.name, None, code, 1, "DN-1"],
					[customer.name, customer_code, other_code, 2, "DN-1"],
				]), customer_code)
				task = data_import.create_inline_import("Delivery Note")["name"]
				preview = data_import.preview_inline_import(task, file)
				self.assertIsNone(preview.preview_revision)
				warnings = [warning for warning in preview.warnings if warning.get("type") != "info"]
				self.assertEqual([(warning["row"], warning["col"]) for warning in warnings], [(3, 2)])
				self.assertIn(expected, warnings[0]["message"])

		file = self.attachment(self.workbook([
			["customer", "客户代码", "items.item_code", "items.qty", "送货单号"],
			[customer.name, other_customer.custom_customer_code, code, 1, "DN-1"],
		]), "single-row-customer-conflict")
		task = data_import.create_inline_import("Delivery Note")["name"]
		preview = data_import.preview_inline_import(task, file)
		self.assertIsNone(preview.preview_revision)
		self.assertTrue(any("different customers in Excel row 2" in warning["message"] for warning in preview.warnings))

	def test_delivery_note_uses_displayed_source_number_and_compares_equivalent_headers(self):
		customer = self.add_customer()
		code = self.add_item(f"D-{self.prefix}", "Item")
		other_code = self.add_item(f"E-{self.prefix}", "Second item")
		alias = customer.name.lower()
		if not frappe.db.exists("Customer", alias):
			alias = customer.custom_customer_code
		rows = [
			["customer", "posting_time", "items.item_code", "items.qty", "送货单号"],
			[customer.name, "09:30", code, 1, "0007"],
			[alias, time(9, 30), other_code, 2, 7],
			[customer.name, time(9, 30), code, 3, 7],
		]
		file = self.attachment(self.workbook(rows, formats={"E3": "0000"}), "zero-padded-number")
		task = data_import.create_inline_import("Delivery Note")["name"]
		preview = data_import.preview_inline_import(task, file)
		self.assertEqual(preview.delivery_note_summary, {"document_count": 2, "item_count": 3})
		self.assertEqual([row[-1] for row in preview.data], ["0007", "0007", 7])
		guess_format = Column.guess_date_format_for_column

		def alternate_time_guess(column):
			return "%H:%M" if column.df.fieldtype == "Time" else guess_format(column)

		with patch.object(Column, "guess_date_format_for_column", alternate_time_guess):
			result, notes = self.run_worker(task, preview.preview_revision, lambda note: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Success")
		self.assertEqual([note.custom_excel_delivery_no for note in notes], ["0007", "7"])
		self.assertEqual([note.customer for note in notes], [customer.name] * 2)
		self.assertEqual([item.item_code for item in notes[0]["items"]], [code, other_code])
		self.assertEqual(notes[0].posting_time, "09:30:00")

	def test_delivery_note_rejects_numeric_identifier_formats_it_cannot_preserve(self):
		customer = self.add_customer()
		code = self.add_item(f"D-{self.prefix}", "Item")
		file = self.attachment(self.workbook([
			["customer", "items.item_code", "items.qty", "送货单号"],
			[customer.name, code, 1, 71342],
		], formats={"D2": "#,##0"}), "unsupported-number-format")
		task = data_import.create_inline_import("Delivery Note")["name"]
		preview = data_import.preview_inline_import(task, file)
		self.assertIsNone(preview.preview_revision)
		warnings = [warning for warning in preview.warnings if warning.get("type") != "info"]
		self.assertEqual([(warning["row"], warning["col"]) for warning in warnings], [(2, 4)])
		self.assertIn("Enter it as text", warnings[0]["message"])

	def test_delivery_note_duplicate_item_preview_respects_selling_settings(self):
		customer = self.add_customer()
		code = self.add_item(f"D-{self.prefix}", "Item")
		file = self.attachment(self.workbook([
			["customer", "items.item_code", "items.qty", "items.rate", "送货单号"],
			[customer.name, code, 1, 10, "DN-1"],
			[],
			[None, code, 2, 20, "DN-1"],
		]), "repeated-material")
		task = data_import.create_inline_import("Delivery Note")["name"]
		frappe.db.set_single_value("Selling Settings", "allow_multiple_items", 0)
		preview = data_import.preview_inline_import(task, file)
		self.assertIsNone(preview.preview_revision)
		warnings = [warning for warning in preview.warnings if warning.get("type") != "info"]
		self.assertEqual([(warning["row"], warning["col"]) for warning in warnings], [(4, 2)])
		self.assertIn("Excel rows 2 and 4", warnings[0]["message"])
		with self.assertRaisesRegex(frappe.ValidationError, "Excel rows 2 and 4"):
			data_import.start_inline_import(task)

		frappe.db.set_single_value("Selling Settings", "allow_multiple_items", 1)
		preview = data_import.preview_inline_import(task, file)
		self.assertEqual(preview.delivery_note_summary, {"document_count": 1, "item_count": 2})
		result, notes = self.run_worker(task, preview.preview_revision, lambda note: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Success")
		self.assertEqual([item.item_code for item in notes[0]["items"]], [code, code])

	def test_delivery_note_reports_save_validation_for_original_rows_until_successful_retry(self):
		customer = self.add_customer()
		code = self.add_item(f"D-{self.prefix}", "Item")
		other_code = self.add_item(f"E-{self.prefix}", "Second item")
		file = self.attachment(self.workbook([
			["customer", "items.item_code", "items.qty", "送货单号"],
			[customer.name, code, 1, "DN-1"],
			[],
			[None, other_code, 2, "DN-1"],
		]), "draft-validation-failure")
		task = data_import.create_inline_import("Delivery Note")["name"]
		preview = data_import.preview_inline_import(task, file)

		def fail(_note):
			frappe.throw("<strong>Warehouse</strong> validation failed.")

		result, _notes = self.run_worker(task, preview.preview_revision, fail)
		self.assertEqual(result["status"], "Error")
		status = data_import.get_inline_import_status(task)
		self.assertEqual(status["failures"], [{
			"rows": [2, 4], "message": "Warehouse validation failed.", "retryable": False,
		}])
		self.assertFalse(status["retryable"])
		self.run_worker(task, preview.preview_revision, lambda note: frappe._dict(name=self.prefix))
		self.assertEqual(data_import.get_inline_import_status(task)["failures"], [])

	def test_native_delivery_note_import_keeps_its_start_handler(self):
		task = frappe.get_doc({
			"doctype": "Data Import", "reference_doctype": "Delivery Note", "import_type": "Insert New Records",
		}).insert(ignore_permissions=True)
		with patch.object(native_data_import.DataImport, "start_import", return_value=True) as native_start:
			self.assertTrue(native_data_import.form_start_import(task.name))
			native_start.assert_called_once()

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
