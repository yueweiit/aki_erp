import json
from contextlib import closing
from datetime import date, time, timedelta
from io import BytesIO
from tempfile import NamedTemporaryFile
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

	def test_order_source_columns_keep_their_original_meaning(self):
		headers = ["型号", "订单金额", "型号 (明细)", "订单金额 (明细)", "型号 (明细) [items.custom_external_model]",
			"订单金额 (明细) [items.custom_excel_order_amount]", "原表型号", "原表订单金额"]
		expected = ["custom_excel_model", "custom_excel_order_amount", "custom_excel_model", "amount",
			"custom_external_model", "custom_excel_order_amount", "custom_excel_model", "custom_excel_order_amount"]
		self.assertEqual(list(data_import.map_import_headers("Sales Order", headers, sales_insert=True).values()),
			[f"items.{name}" for name in expected])
		fields = {"items": ["custom_excel_model", "custom_excel_order_amount"]}
		headings = AKIDataImportExporter("Sales Order", export_fields=fields).get_csv_array()[0]
		self.assertEqual([column_fieldname(get_df_for_column_header("Sales Order", h)) for h in headings],
			["items.custom_excel_model", "items.custom_excel_order_amount"])
		for heading, field in zip(headings, fields["items"], strict=True):
			self.assertTrue(heading.endswith(f"[items.{field}]"))
		frappe.local.lang = "en"
		old_headings = ["原表型号 (明细)", "原表订单金额 (明细)"]
		expected = {"0": "items.custom_excel_model", "1": "items.custom_excel_order_amount"}
		for mode in (True, False):
			for labels in (headings, old_headings):
				self.assertEqual(data_import.map_import_headers("Sales Order", labels, sales_insert=mode), expected)
		meta = frappe.get_meta("Sales Order Item")
		self.assertEqual([meta.get_field(f).in_list_view for f in ("custom_external_model", "amount",
			"custom_excel_model", "custom_excel_order_amount")], [1, 1, 0, 0])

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

	def test_sales_import_presets_include_document_currency(self):
		for sheet_id in ("sales_order", "delivery_note"):
			for mode in ("Insert New Records", "Update Existing Records"):
				with self.subTest(sheet_id=sheet_id, mode=mode):
					parent = data_import.get_import_fields(sheet_id, import_type=mode)[0]
					currency = next(field for field in parent["fields"] if field["fieldname"] == "currency")
					self.assertTrue(currency["default_selected"])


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

	def test_standard_master_must_match_explicit_id_and_import_method(self):
		values = frappe._dict(name="SUP-1", custom_supplier_code="EXT-1")
		importer = frappe._dict(doctype="Supplier", import_type="Update Existing Records")
		with patch.object(frappe, "get_all", return_value=["SUP-1"]) as lookup:
			data_import._validate_master_identity(importer, frappe._dict(name="SUP-1", custom_supplier_code=" "))
			lookup.assert_not_called()
			data_import._validate_master_identity(importer, values)
			for matches, mode in ((["SUP-1"], "Insert New Records"), (["SUP-2"], "Update Existing Records"),
				(["SUP-1", "SUP-2"], "Update Existing Records")):
				lookup.return_value = matches
				importer.import_type = mode
				with self.subTest(matches=matches, mode=mode), self.assertRaises(frappe.ValidationError):
					data_import._validate_master_identity(importer, values)
			frappe.clear_messages()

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

	def test_sales_batch_lock_observes_a_model_added_by_another_transaction(self):
		model = "IMPORT-QA-" + uuid4().hex
		original, competing = "FG-" + model, "ALT-" + model
		key = data_import.sales_batch.ItemLookup(None, model)
		payload = frappe._dict(party_inputs=[], rows=[frappe._dict(row_number=2, sales_item_input=key, resolved_item_code=original)])
		with self.primary_connection(), self.secondary_connection():
			try:
				for name, connection in ((original, self.primary_connection), (competing, self.secondary_connection)):
					with connection():
						frappe.get_doc({"doctype": "Item", "name": name, "item_code": name, "item_name": name,
							"custom_internal_model": model, "item_group": data_import.FINISHED_GOODS_ITEM_GROUP, "disabled": 0}).db_insert()
						if name == original:
							self.assertEqual(data_import.sales_batch._item_matches({key}, "Sales Order")[key], (original, None))
						else:
							frappe.db.commit()
				with self.primary_connection():
					with self.assertRaises((frappe.ValidationError, frappe.QueryDeadlockError)) as caught:
						data_import.sales_batch._check_locked_matches("Sales Order", payload)
					if isinstance(caught.exception, frappe.QueryDeadlockError):
						self.assertEqual(caught.exception.__cause__.args[0], data_import.ER.CHECKREAD)
			finally:
				with self.primary_connection():
					frappe.db.rollback()
				frappe.db.delete("Item", {"name": competing})
				frappe.db.commit()

	def test_concurrent_number_checks_serialize_the_first_delivery_note(self):
		checks = data_import.sales_batch.checks
		number = "QA-DN-RACE-" + uuid4().hex
		company = frappe.db.get_value("Company", {}, "name")
		payload = frappe._dict(
			number=number, doc=frappe._dict(company=company), rows=[frappe._dict(row_number=2)]
		)
		with self.primary_connection(), self.secondary_connection():
			try:
				with self.primary_connection():
					checks.collisions("Delivery Note", [payload], lock=True)
					self.assertIsNone(payload.collision)
				with self.secondary_connection():
					checks.collisions("Delivery Note", [payload])
					self.assertIsNone(payload.collision)
					# The other worker already holds the identity scope even with no matching row.
					with self.assertRaises((frappe.QueryTimeoutError, frappe.QueryDeadlockError)):
						frappe.db.get_value("Company", company, "name", for_update=True, wait=False)
				with self.primary_connection():
					frappe.get_doc(
						{
							"doctype": "Delivery Note",
							"name": number,
							"company": company,
							"custom_excel_delivery_no": number,
						}
					).db_insert()
					frappe.db.commit()
				with self.secondary_connection():
					try:
						checks.collisions("Delivery Note", [payload], lock=True)
					except frappe.QueryDeadlockError as exc:
						# MariaDB can reject an obsolete snapshot before returning the new row.
						self.assertEqual(exc.__cause__.args[0], data_import.ER.CHECKREAD)
						frappe.db.rollback()
						checks.collisions("Delivery Note", [payload], lock=True)
					self.assertFalse(payload.collision.can_confirm)
					self.assertEqual(payload.collision.documents, [number])
			finally:
				with self.secondary_connection():
					frappe.db.rollback()
				with self.primary_connection():
					frappe.db.rollback()
					frappe.db.delete("Delivery Note", {"name": number})
					frappe.db.commit()

	def test_unassigned_purchase_template_and_receipt_do_not_guess_a_location(self):
		groups = {g["key"]: {f["fieldname"]: f for f in g["fields"]}
			for g in data_import.get_import_fields("purchase_order")}
		self.assertFalse(groups["Purchase Order"]["set_warehouse"]["default_selected"])
		self.assertFalse(groups["items"]["warehouse"]["default_selected"])
		self.assertTrue(groups["items"]["rate"]["default_selected"])
		with patch.object(data_import, "_default_warehouse", side_effect=AssertionError("unexpected fallback")):
			for dt in ("Purchase Order", "Purchase Receipt"):
				row = frappe._dict(qty=1)
				doc = frappe._dict(doctype=dt, items=[row])
				data_import._normalize_import_doc(dt, doc)
				self.assertFalse(row.warehouse)
				row.warehouse = "Explicit destination"
				data_import._normalize_import_doc(dt, doc)
				self.assertEqual(row.warehouse, "Explicit destination")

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
			(out_groups, "Sample Loan Out", {"customer", "item_code", "sample_number", "qty", "source_warehouse"}),
			(in_groups, "Sample Loan In", {"item_code", "sample_number", "qty", "loan_warehouse"}),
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

	def test_presentation_includes_recommended_fields_from_the_form(self):
		contact = data_import.get_import_presentation("contact_list")
		phones = next(table for table in contact["child_tables"] if table["table_field"] == "phone_nos")
		self.assertIn("phone", phones["fields"])
		self.assertEqual(contact["field_placements"]["phone_nos.phone"], "child")
		order = data_import.get_import_presentation("sales_order")
		self.assertIn("currency", [field for section in order["detail_sections"] for field in section["fields"]])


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
		self.addCleanup(self.clear_test_import_logs)
		# Supply a normal form default for the workbooks that deliberately omit company.
		self.company = frappe.db.get_value("Company", {}, "name", order_by="name")
		for doctype in ("Sales Order", "Delivery Note"):
			frappe.new_doc(doctype, as_dict=True)
			self.enterContext(patch.dict(frappe.local.new_doc_templates[doctype], company=self.company))

	def clear_test_import_logs(self):
		# Data Import Log can be MyISAM. Only remove logs of this fixture's own workbooks.
		tasks = frappe.get_all("Data Import", filters={"import_file": ["like", f"/files/{self.prefix}-%"]}, pluck="name")
		if tasks:
			frappe.db.delete("Data Import Log", {"data_import": ["in", tasks]})

	def workbook(self, rows, *, other_tab=False, epoch=WINDOWS_EPOCH, formats=None, merges=()):
		book = Workbook()
		book.epoch = epoch
		sheet = book.create_sheet("Data") if other_tab else book.active
		for row in rows:
			sheet.append(row)
		for cell, format_string in (formats or {}).items():
			sheet[cell].number_format = format_string
		for region in merges:
			sheet.merge_cells(region)
		buffer = BytesIO()
		book.save(buffer)
		return buffer.getvalue()

	def attachment(self, content, suffix, extension="xlsx"):
		from frappe.core.doctype.file.file import File

		filename = f"{self.prefix}-{suffix}.{extension}"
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

	def add_sales_warehouse(self, suffix, *, company=None, **fields):
		name = self.prefix + suffix
		frappe.get_doc(
			{
				"doctype": "Warehouse",
				"name": name,
				"warehouse_name": name,
				"company": company or self.company,
				"is_group": 0,
				**fields,
			}
		).db_insert()
		return name

	def draft_customer_and_item(self):
		customer = self.add_customer("-draft")
		frappe.db.set_value(
			"Customer",
			customer.name,
			{
				"customer_type": "Company",
				"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
				"territory": frappe.db.get_value("Territory", {"is_group": 0}),
			},
		)
		code = self.add_item(self.prefix, "Item")
		frappe.db.set_value("Item", code, {"stock_uom": "Nos", "is_stock_item": 1, "is_sales_item": 1})
		return customer, code

	def write_drafts(self, task, revision):
		# Exercise native saves and whole-document rollback while retaining this test's fixtures.
		savepoint = "sales_import_native_document"
		frappe.db.savepoint(savepoint)
		rollback = frappe.db.rollback
		with (
			patch.object(frappe.db, "commit", side_effect=lambda: frappe.db.savepoint(savepoint)),
			patch.object(frappe.db, "rollback", side_effect=lambda: rollback(save_point=savepoint)),
		):
			return data_import.run_inline_import(task, revision)

	def test_master_upsert_survives_preview_reopen_and_execution(self):
		group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		for dt, headers, name_field in (
			("Item", ["分类", "物料编码", "物料名称"], "item_name"),
			("Customer", ["客户编号", "客户名称"], "customer_name"),
			("Supplier", ["供应商编号", "供应商名称"], "supplier_name"),
		):
			with self.subTest(dt=dt):
				first, second = (f"{self.prefix}-{dt}-{n}" for n in (1, 2))
				def row(code, title):
					return [group, code, title] if dt == "Item" else [code, title]
				for attempt, rows in enumerate(([row(first, first)], [row(first, first + "-edited"), row(second, second)])):
					task = data_import.create_inline_import(dt, data_import.UPSERT)["name"]
					# A delimited file exercises identical decoding in preview and in the worker.
					content = "\n".join(";".join(r) for r in [headers, *rows]).encode()
					url = self.attachment(content, f"{dt}-{attempt}", "csv")
					preview = data_import.preview_inline_import(task, url, use_csv_sniffer=1, custom_delimiters=1, delimiter_options=";")
					self.assertFalse(preview["warnings"])
					saved = frappe.get_doc("Data Import", task)
					self.assertEqual(data_import._effective_import_type(saved), data_import.UPSERT)
					self.assertEqual(saved.get_preview_from_template()["data"], preview["data"])
					with patch.object(data_import, "_enqueue_inline_job", return_value={"queued": True}) as enqueue:
						self.assertTrue(saved.start_import())
						enqueue.assert_called_once()
					self.assertEqual(self.write_drafts(task, None)["status"], "Success")
				self.assertEqual(frappe.db.get_value(dt, first, name_field), first + "-edited")
				self.assertEqual(frappe.db.get_value(dt, second, name_field), second)

	def test_supplier_blank_code_and_project_sparse_update(self):
		from client_akivision.utils.desk_data_export import download_desk_export

		group = frappe.db.get_value("Supplier Group", {"is_group": 0}, "name")
		for index in range(2):
			name = f"{self.prefix}-{index}"
			frappe.get_doc({"doctype": "Supplier", "name": name, "supplier_name": name,
				"supplier_type": "Individual", "supplier_group": group}).db_insert()
		name = self.prefix + "-1"
		task = data_import.create_inline_import("Supplier", "Update Existing Records")["name"]
		url = self.attachment(self.workbook([["name", "supplier_name"], [name, name + "-edited"]]), "supplier")
		data_import.preview_inline_import(task, url)
		self.assertEqual(self.write_drafts(task, None)["status"], "Success")
		self.assertEqual(frappe.db.get_value("Supplier", name, ["supplier_name", "supplier_type"]), (name + "-edited", "Individual"))
		self.assertEqual(frappe.db.get_value("Supplier", self.prefix + "-0", "supplier_name"), self.prefix + "-0")

		project = frappe.get_doc({"doctype": "Project", "project_name": self.prefix, "company": self.company,
			"custom_project_leader": "Guest"}).insert()
		download_desk_export("Project", {"Project": ["project_name"]}, purpose="update", scope="selected", names=[project.name])
		with closing(load_workbook(BytesIO(frappe.response.filecontent))) as book:
			book.active["B2"] = self.prefix + "-edited"
			raw = BytesIO()
			book.save(raw)
		task = data_import.create_inline_import("Project", "Update Existing Records")["name"]
		data_import.preview_inline_import(task, self.attachment(raw.getvalue(), "project"))
		self.assertEqual(self.write_drafts(task, None)["status"], "Success")
		project.reload()
		self.assertEqual((project.project_name, project.custom_project_leader), (self.prefix + "-edited", "Guest"))

	def test_google_sheet_uses_native_preview_and_start(self):
		from frappe.core.doctype.data_import.data_import import DataImport
		from frappe.utils import csvutils

		url = "https://docs.google.com/spreadsheets/d/fixture/edit#gid=0"
		task = data_import.create_inline_import("Delivery Note", google_sheets_url=url)["name"]
		saved = frappe.get_doc("Data Import", task)
		self.assertFalse(data_import._is_inline_delivery_note(saved))
		with patch.object(csvutils.requests, "get", return_value=Mock(ok=True, text="name\nQA\n", content=b"name\nQA\n")) as fetch:
			self.assertEqual(saved.get_preview_from_template().data[0][-1], "QA")
			self.assertEqual(fetch.call_args.args[0], "https://docs.google.com/spreadsheets/d/fixture/export?format=csv&gid=0")
		with patch.object(DataImport, "start_import", return_value=True) as start:
			self.assertTrue(saved.start_import())
			start.assert_called_once()
		unit = self.prefix + "-unit"
		task = data_import.create_inline_import("UOM", google_sheets_url=url)["name"]
		self.addCleanup(frappe.db.delete, "Data Import Log", {"data_import": task})
		content = f"uom_name,enabled\n{unit},1\n"
		with patch.object(csvutils.requests, "get", return_value=Mock(ok=True, text=content, content=content.encode())), patch.object(frappe.db, "commit"):
			native_data_import.start_import(task)
		self.assertEqual(frappe.db.get_value("Data Import", task, "status"), "Success")
		self.assertTrue(frappe.db.exists("UOM", unit))
		with self.assertRaises(frappe.ValidationError):
			data_import.create_inline_import("Delivery Note", google_sheets_url="https://example.invalid/sheet")

	def make_staging_task(self, dt, content, suffix, mapping=None):
		from client_akivision.client_akivision.api import sales_import_staging as stage

		task = data_import.create_inline_import(dt)["name"]
		file = frappe.get_doc(
			{
				"doctype": "File",
				"is_private": 1,
				"attached_to_doctype": "Data Import",
				"attached_to_name": task,
				"file_name": self.prefix + suffix + ".xlsx",
				"content": content,
			}
		).insert()
		frappe.db.set_value(
			"Data Import",
			task,
			{
				"import_file": file.file_url,
				"template_options": json.dumps({"column_to_field_map": mapping or {}}),
			},
		)
		self.addCleanup(frappe.db.delete, "Data Import Log", {"data_import": task})
		self.enterContext(patch.dict(stage.TASKS, {(frappe.local.site, task): dt}))
		return task

	def test_history_archives_original_excel_rows_without_creating_business_documents(self):
		import xlsxwriter

		from client_akivision.client_akivision.api import sales_import_history as history
		from client_akivision.client_akivision.api import sales_import_staging as stage

		stream = BytesIO()
		headers = ["原单号", "客户", "产品", "数量", "日期", "金额", "未计算", "", "客户"]
		with xlsxwriter.Workbook(stream, {"in_memory": True}) as book:
			book.add_worksheet("说明").write("A1", "原件也保留此页")
			sheet = book.add_worksheet("历史原表")
			sheet.activate()
			sheet.write_row(0, 0, headers)
			sheet.write_number(1, 0, 7, book.add_format({"num_format": "0000;-0000;0000;@"}))
			sheet.write(1, 1, "原客户甲")
			sheet.write(1, 2, "OLD-CODE")
			sheet.write_datetime(1, 4, date(2024, 8, 7), book.add_format({"num_format": "yyyy-mm-dd"}))
			sheet.write_formula(1, 5, "=D2*5", None, 0)
			sheet.write_formula(1, 6, "=D2*10", None, "")
			sheet.write_string(1, 7, "=仅原文字")
			sheet.write_formula(1, 8, '="原公式值"', None, "原公式值")
			sheet.write_formula(2, 5, '=""', None, "")
			sheet.write_row(3, 0, ["0007", None, "旧机种", -25])
			for row in range(4, 53):
				sheet.write_string(row, 0, f"OLD-{row:04d}")
		content = stream.getvalue()
		doctypes = (
			"Sales Order",
			"Delivery Note",
			"Customer",
			"Item",
			"Warehouse",
			"Stock Ledger Entry",
			"GL Entry",
		)

		self.enterContext(patch.dict(stage.TASKS, {}, clear=True))
		self.assertIsNone(history.get_list_history_source("Item"))
		for doctype in ("Sales Order", "Delivery Note"):
			with self.subTest(doctype=doctype):
				task = self.make_staging_task(doctype, content, doctype + "-history")
				self.assertEqual(
					history.get_list_history_source(doctype),
					{"data_import": task, "archived": False, "can_archive": True},
				)
				with patch.dict(stage.TASKS, {(f"other.{frappe.local.site}", task): doctype}, clear=True):
					self.assertIsNone(history.get_list_history_source(doctype))
				before = {dt: frappe.db.count(dt) for dt in doctypes}
				sheet = stage.open_sheet(task)
				stage.save_cells(task, sheet["version"], [{"row": 2, "col": 2, "value": "暂存修正值"}])
				preview = history.get_history(task)
				self.assertEqual(preview["columns"], headers)
				self.assertEqual(preview["sheet"], "历史原表")
				self.assertEqual((preview["total"], preview["matched"], len(preview["rows"])), (51, 51, 50))
				self.assertTrue(preview["can_archive"])
				first, second = preview["rows"][:2]
				self.assertEqual((first["row"], second["row"]), (2, 4))
				self.assertEqual(first["values"][:4], ["0007", "原客户甲", "OLD-CODE", ""])
				self.assertEqual(first["values"][5:], ["0", "=D2*10", "=仅原文字", "原公式值"])
				self.assertEqual(second["values"][:4], ["0007", "", "旧机种", "-25"])
				self.assertEqual(history.get_history(task, start=50)["rows"][0]["row"], 53)
				for term in ("0007", "原客户", "old-code", "2024-08-07"):
					self.assertEqual(history.get_history(task, search=term)["rows"][0]["row"], 2)
				self.assertEqual(history.get_history(task, search="暂存修正值")["matched"], 0)

				file_filters = {"attached_to_doctype": "Data Import", "attached_to_name": task}
				file_count = frappe.db.count("File", file_filters)
				self.assertEqual(history.archive_source(task, preview["source_hash"]), 51)
				doc = frappe.get_doc("Data Import", task)
				state = history.state_of(doc)
				self.assertEqual(history.archive_source(task, preview["source_hash"]), 51)
				self.assertEqual(history.state_of(frappe.get_doc("Data Import", task)), state)
				self.assertEqual(frappe.db.count("File", file_filters), file_count)
				self.assertEqual(state["row_count"], 51)
				snapshot = history._snapshot_path(state["snapshot"])
				self.assertEqual(snapshot.read_bytes(), content)
				self.assertEqual(snapshot.stat().st_mode & 0o777, 0o600)
				self.assertEqual(history.action_for(doc), "archived")
				self.assertEqual(
					history.get_list_history_source(doctype),
					{"data_import": task, "archived": True, "can_archive": False},
				)
				self.assertEqual(doc.status, "Pending")
				self.assertEqual(frappe.db.count("Data Import Log", {"data_import": task}), 0)
				self.assertEqual({dt: frappe.db.count(dt) for dt in doctypes}, before)
				for act in (
					native_data_import.form_start_import,
					data_import.run_inline_import,
					stage.open_sheet,
				):
					with self.assertRaisesRegex(frappe.ValidationError, "archived"):
						act(task)
				with self.assertRaisesRegex(frappe.ValidationError, "archived"):
					doc.delete()
				# Standard cleanup of the uploaded test attachment leaves the snapshot intact.
				frappe.get_doc("File", {"file_url": doc.import_file, **file_filters}).delete()
				frappe.db.set_value("Data Import", task, "import_file", "")
				self.assertTrue(history.get_history(task)["archived"])
				with patch.object(frappe.local, "response", frappe._dict()):
					history.download_source(task)
					self.assertEqual(frappe.response.filecontent, content)
					self.assertEqual(frappe.response.type, "download")

	def test_history_keeps_unnamed_trailing_columns_across_pages_and_searches(self):
		from client_akivision.client_akivision.api import sales_import_history as history

		with closing(Workbook(write_only=True)) as book:
			sheet = book.create_sheet("History")
			sheet.append(["Order", "Customer"])
			for index in range(history.PAGE_SIZE):
				sheet.append([f"PO-{index}", "First page"])
			sheet.append(["PO-last", None, None, "Unnamed value"])
			buffer = BytesIO()
			book.save(buffer)

		task = self.make_staging_task("Sales Order", buffer.getvalue(), "-history-unnamed")
		columns = ["Order", "Customer", "", ""]
		preview = history.get_history(task)
		self.assertEqual(preview["columns"], columns)
		self.assertEqual(preview["rows"][0]["values"], ["PO-0", "First page"])
		self.assertEqual(history.get_history(task, search="First page")["columns"], columns)
		history.archive_source(task, preview["source_hash"])
		last_page = history.get_history(task, start=history.PAGE_SIZE)
		match = history.get_history(task, search="Unnamed value")
		self.assertEqual(last_page["columns"], columns)
		self.assertEqual(match["columns"], columns)
		self.assertEqual(match["rows"], last_page["rows"])
		self.assertEqual(match["rows"][0]["values"], ["PO-last", "", "", "Unnamed value"])

	def test_history_combines_dashboard_cards_and_trends_with_submitted_sales(self):
		from client_akivision.client_akivision.api import sales_import_history as history
		from client_akivision.client_akivision.page.sales_order_dashboard import sales_order_dashboard
		from client_akivision.utils import order_dashboard_metrics as metrics

		company = self.prefix + "-Dashboard"
		frappe.get_doc({"doctype": "Company", "name": company, "company_name": company,
			"abbr": self.prefix[-5:], "default_currency": "CNY"}).db_insert()

		def formal(doctype, number, day, amount, status=1, *, currency="CNY", base_amount=None, display="QA Customer"):
			date_field, number_field = metrics.DOCUMENT_FIELDS[doctype]
			doc = frappe.get_doc({
				"doctype": doctype, "name": f"{self.prefix}-{number}-{status}", "company": company,
				"customer": "QA-Party", "customer_name": display, date_field: day, number_field: number,
				"status": {0: "Draft", 1: "To Bill", 2: "Cancelled"}[status], "docstatus": status, "currency": currency,
				"grand_total": amount, "base_grand_total": amount if base_amount is None else base_amount,
			})
			doc.db_insert()
			return doc.name

		submitted = formal("Sales Order", "LINKED", "2026-01-12", 100)
		cancelled = formal("Sales Order", "CANCELLED-LINKED", "2026-01-13", 500, status=2)
		formal("Sales Order", "COLLISION", "2021-12-07", 30, display=None)
		formal("Sales Order", "HISTORY", "2021-12-07", 150, status=0)
		formal("Sales Order", "CURRENT-USD", "2026-01-14", 100, currency="USD", base_amount=700)
		formal("Delivery Note", "CURRENT-DN", "2026-01-12", 60)
		formal("Delivery Note", "CURRENT-DN-USD", "2026-01-12", 60, currency="USD", base_amount=420)
		order_task = self.make_staging_task("Sales Order", self.workbook([
			["公司", "客户名称", "客户订单号", "订单日期", "货币", "数量 (明细)", "含税单价 (明细)",
				"含税金额 (明细) [items.custom_excel_order_amount]", "订单完成状态", "单据状态代码"],
			[company, "QA Customer", "LINKED", "2021-12-07", "CNY", 1, 5, 5],
			[None, None, None, None, None, 1, 4, 4],
			[company, "QA Customer", "HISTORY", to_excel(date(2021, 12, 7), epoch=MAC_EPOCH), "CNY", 2, 20, 25],
			[None, None, None, None, None, 3, 5],
			[company, "QA Customer", "FOREIGN", "2021-12-07", "美元", 1, 10, 10],
			[company, "QA Customer", "NO-CURRENCY", "2021-12-07", "", 1, 5, 5],
			[company, "QA-Party", "COLLISION", "2021-12-07", "CNY", 1, 10, 10],
			[company, "QA Customer", "BAD-DATE", "bad date", "CNY", 1, 10, 10],
			[company, "QA Customer", "CANCELLED", "2021-12-07", "CNY", 1, 10, 10, "已作废"],
			[company, "QA Customer", "CANCELLED-LINKED", "2021-12-07", "CNY", 1, 13, 13],
			[company, "QA Customer", "DRAFT-LABEL", "2021-12-07", "CNY", 1, 50, 50, "草稿"],
			[company, "QA Customer", "DRAFT-CODE", "2021-12-07", "CNY", 1, 60, 60, None, 0],
		], epoch=MAC_EPOCH), "-sales-dashboard")
		for reference, rows in ((submitted, [2, 3]), (cancelled, [11])):
			frappe.get_doc({"doctype": "Data Import Log", "name": reference + "-dashboard-log",
				"data_import": order_task, "row_indexes": json.dumps(rows), "docname": reference, "success": 1,
			}).db_insert()
		delivery_task = self.make_staging_task("Delivery Note", self.workbook([
			["公司", "客户", "送货单号", "日期", "货币", "数量 (销售出库明细)", "含税单价 (销售出库明细)", "订单金额 (销售出库明细)"],
			[company, "QA Customer", "HISTORY-DN", "2021-12-08", "CNY", 5, 2, 999],
			[company, "QA Customer", "HISTORY-DN", "2021-12-08", "CNY", 1, 3, 999],
		]), "-delivery-dashboard")
		for task in (order_task, delivery_task):
			history.archive_source(task, history.get_history(task)["source_hash"])

		count_doc = frappe.get_doc({"doctype": "Number Card", "name": "Sales Orders Count",
			**metrics.get_order_card_values("Sales Order", "Count")})
		sum_doc = frappe.get_doc({"doctype": "Number Card", "name": "Annual Sales",
			**metrics.get_order_card_values("Sales Order", "Sum")})
		chart = "Sales Order Trends"
		all_years = {"company": company, "all_years": 1}
		with patch.object(metrics, "_order_card", side_effect=lambda name: {
			count_doc.name: count_doc, sum_doc.name: sum_doc,
		}[name]):
			count = metrics.get_order_card(count_doc.name, **all_years)
			amount = metrics.get_order_card(sum_doc.name, **all_years)
			details = metrics.get_sales_dashboard_details(all_years, card_name=count_doc.name)
			review = metrics.get_sales_dashboard_details(all_years, card_name=count_doc.name, source="review")
			archived_year = metrics.get_order_card(count_doc.name, company=company, fiscal_year="2021")
			with patch.object(metrics, "get_permitted_fields", return_value=["name"]):
				without_amounts_count = metrics.get_order_card(count_doc.name, **all_years)
				without_amounts = metrics.get_sales_dashboard_details(all_years, card_name=count_doc.name)
				self.assertFalse(without_amounts["read_amounts"])
				self.assertTrue(all(row.amount is None for row in without_amounts["rows"]))
				self.assertEqual(metrics.get_order_trend(chart, all_years), {})

		self.assertEqual(count["value"], 6)
		self.assertEqual(count["sales_summary"]["official_count"], 3)
		self.assertEqual(count["sales_summary"]["archive_count"], 3)
		self.assertEqual(count["sales_summary"]["review_count"], 3)
		self.assertEqual(count["sales_summary"]["review_counted"], 1)
		self.assertEqual(without_amounts_count["value"], 6)
		self.assertEqual(without_amounts_count["sales_summary"]["review_count"], 2)
		self.assertEqual(without_amounts_count["sales_summary"]["review_counted"], 0)
		self.assertEqual(review["total"], 3)
		self.assertEqual({row.number for row in review["rows"] if row.counted}, {"NO-CURRENCY"})
		self.assertEqual(archived_year["value"], 4)
		self.assertEqual(amount["sales_summary"]["amounts"], [
			{"currency": "CNY", "value": 170}, {"currency": "USD", "value": 110},
		])
		self.assertEqual({row.number for row in details["rows"] if row.issue}, {"NO-CURRENCY", "COLLISION", "BAD-DATE"})
		self.assertEqual([row.source for row in details["rows"] if row.number == "LINKED"], ["formal"])
		self.assertFalse(any(row.number.startswith("CANCELLED") for row in details["rows"]))
		self.assertFalse(any(row.number.startswith("DRAFT-") for row in details["rows"]))
		trend = metrics.get_order_trend(chart, all_years)
		self.assertEqual((trend["labels"][0], trend["labels"][-1]), ("2021", "2026"))
		self.assertEqual(trend["datasets"][0]["values"], [70, 0, 0, 0, 0, 100])
		usd = metrics.get_order_trend(chart, {**all_years, "currency": "USD"})
		self.assertEqual(usd["datasets"][0]["values"], [10, 0, 0, 0, 0, 100])
		usd_documents = metrics.get_sales_dashboard_details({**all_years, "currency": "USD"}, source="formal")
		self.assertEqual([(row.number, row.currency, row.amount) for row in usd_documents["rows"]],
			[("CURRENT-USD", "USD", 100)])
		delivery = metrics.get_order_trend(chart, {**all_years, "sales_document": "Delivery Note"})
		self.assertEqual(delivery["datasets"][0]["values"], [13, 0, 0, 0, 0, 60])
		delivery_usd = metrics.get_order_trend(chart, {**all_years, "sales_document": "Delivery Note", "currency": "USD"})
		self.assertEqual(delivery_usd["datasets"][0]["values"], [0, 0, 0, 0, 0, 60])

		filters = {"company": company, "fiscal_year": "2021", "month": "2021-12"}
		board = sales_order_dashboard.get_data(filters)
		self.assertEqual(board["summary"]["actual"], {"count": 4, "amount": 70, "amount_pending": True})
		self.assertEqual(board["sources"], {"formal": 1, "archive": 3})
		self.assertEqual(board["deliveries"]["history_review"], 3)
		drill = sales_order_dashboard.get_details(board["filters"], measure="amount")
		self.assertEqual(sum(row.amount for row in drill["rows"]), 70)
		self.assertEqual({row.number for row in drill["rows"]}, {"HISTORY", "COLLISION"})
		self.assertEqual(sales_order_dashboard.get_data({**filters, "currency": "USD"})["summary"]["actual"],
			{"count": 4, "amount": 10, "amount_pending": True})

	def test_selling_product_ranking_uses_order_quantity_and_verified_archive_lines(self):
		from client_akivision.client_akivision.api import sales_import_history as history
		from client_akivision.utils import sales_product_ranking as ranking

		company = self.prefix + "-Ranking"
		frappe.get_doc({"doctype": "Company", "name": company, "company_name": company,
			"abbr": self.prefix[-5:], "default_currency": "CNY"}).db_insert()
		fiscal_year = self.prefix + "-Fiscal"
		frappe.get_doc({"doctype": "Fiscal Year", "name": fiscal_year, "year": fiscal_year,
			"year_start_date": "2025-04-01", "year_end_date": "2026-03-31"}).db_insert()
		item_a, item_b = (f"{self.prefix}-{code}" for code in ("A", "B"))
		internal_model = f"{self.prefix}-MODEL"
		ambiguous_model = f"{self.prefix}-AMBIGUOUS"
		finished = data_import.FINISHED_GOODS_ITEM_GROUP
		for item_code, model, group in (
			(item_a, internal_model, finished),
			(item_b, None, finished),
			(f"{self.prefix}-RAW", internal_model, "Raw Material"),
			(f"{self.prefix}-MATCH-1", ambiguous_model, finished),
			(f"{self.prefix}-MATCH-2", ambiguous_model, finished),
		):
			frappe.get_doc({"doctype": "Item", "name": item_code, "item_code": item_code,
				"item_name": item_code, "stock_uom": "Nos", "item_group": group,
				"custom_internal_model": model}).db_insert()
		frappe.get_doc({"doctype": "UOM Conversion Detail", "parent": item_a, "parenttype": "Item",
			"parentfield": "uoms", "uom": "Box", "conversion_factor": 6}).db_insert()

		def order(number, code, day, qty, *, status="To Bill", docstatus=1, company=company):
			doc = frappe.get_doc({"doctype": "Sales Order", "name": self.prefix + number,
				"company": company, "customer": "Ranking Customer", "transaction_date": day, "po_no": number,
				"status": status, "docstatus": docstatus, "currency": "USD"})
			doc.db_insert()
			doc.append("items", {"item_code": code, "item_name": code, "qty": qty,
				"uom": "Nos", "stock_qty": qty, "stock_uom": "Nos"}).db_insert()
			return doc.name

		link = order("LINKED", item_a, "2026-03-31", 4)
		order("LAST-YEAR", item_b, "2025-02-03", 60)
		order("CLOSED", item_b, "2026-01-03", 20, status="Closed")
		order("DRAFT", item_b, "2026-03-03", 90, status="Draft", docstatus=0)
		order("CANCELLED", item_b, "2026-03-03", 90, status="Cancelled", docstatus=2)
		order("OTHER-CO", item_b, "2026-03-03", 90, company=self.company)
		task = self.make_staging_task("Sales Order", self.workbook([
			["公司", "客户", "客户订单号", "订单日期", "物料编码", "订单数量", "单位", "送货数量", "状态", "内部机种"],
			[company, "Ranking Customer", "LINKED", "2026-03-31", item_a, 40, "Nos"],
			[company, "Ranking Customer", "ARCHIVED", "2025-12-06", item_a, 2, "Box", 1],
			[None, None, None, None, item_b, 16, "Nos"],
			[None, None, None, None, item_a, 99, None],
			[None, None, None, None, item_b, None, "Nos", 100],
			[None, None, None, None, None, 11, "Nos", None, None, internal_model],
			[None, None, None, None, None, 50, "Nos", None, None, ambiguous_model],
			[company, "Ranking Customer", "ARCHIVE-DRAFT", "2026-03-06", item_b, 99, "Nos", None, "草稿"],
		]), "-selling-products")
		frappe.get_doc({"doctype": "Data Import Log", "data_import": task, "success": 1,
			"row_indexes": "[2]", "docname": link}).db_insert()
		history.archive_source(task, history.get_history(task)["source_hash"])

		filters = {"company": company, "fiscal_year": fiscal_year}
		result = ranking.get_sales_product_ranking(filters)
		self.assertEqual(result["fiscal_year"], fiscal_year)
		self.assertTrue(result["history_included"])
		self.assertTrue(result["history_incomplete"])
		self.assertEqual([(row["item_code"], row["quantity"], row["uom"]) for row in result["rows"]],
			[(item_a, 27, "Nos"), (item_b, 16, "Nos")])
		self.assertEqual([row["internal_model"] for row in result["rows"]], [internal_model, None])
		closed = ranking.get_sales_product_ranking({**filters, "include_closed_orders": 1})
		self.assertEqual((closed["rows"][0]["item_code"], closed["rows"][0]["quantity"]), (item_b, 36))
		all_years = ranking.get_sales_product_ranking({**filters, "all_years": 1})
		self.assertEqual((all_years["fiscal_year"], all_years["rows"][0]["quantity"]), (None, 76))
		self.assertEqual(ranking.get_sales_product_ranking({**filters, "fiscal_year": "2024"})["rows"], [])

		permitted = ranking.sales_archive_items.readable_master_fields()
		with patch.object(ranking.sales_archive_items, "readable_master_fields",
			return_value=permitted - {"custom_internal_model"}):
			masked = ranking.get_sales_product_ranking(filters)
		self.assertEqual(
			[(row["internal_model"], row["quantity"]) for row in masked["rows"]], [(None, 16), (None, 16)]
		)

	def test_selling_product_ranking_deduplicates_exported_ids_and_preserves_stock_quantities(self):
		from client_akivision.client_akivision.api import sales_import_history as history
		from client_akivision.utils import sales_product_ranking as ranking

		company = self.prefix + "-Ranking"
		frappe.get_doc({"doctype": "Company", "name": company, "company_name": company,
			"abbr": self.prefix[-5:], "default_currency": "CNY"}).db_insert()
		saved, factor, template, variant, variant_override, pack = (
			f"{self.prefix}-{suffix}" for suffix in ("Saved", "Factor", "Template", "Variant", "Variant Override", "Pack")
		)
		frappe.get_doc({"doctype": "UOM", "name": pack, "uom_name": pack}).db_insert()
		for code, base, has_variants, current_factor in (
			(saved, None, 0, 12), (factor, None, 0, 15), (template, None, 1, 10),
			(variant, template, 0, None), (variant_override, template, 0, 9),
		):
			item = frappe.get_doc({"doctype": "Item", "name": code, "item_code": code,
				"item_name": code, "stock_uom": "Nos", "variant_of": base, "has_variants": has_variants})
			item.db_insert()
			if current_factor:
				item.append("uoms", {"uom": pack, "conversion_factor": current_factor}).db_insert()

		task = self.make_staging_task("Sales Order", self.workbook([
			["ID", "公司", "客户", "客户订单号", "订单日期", "ID (Items)", "Item Code (Items)", "数量 (Items)",
				"UOM (Items)", "库存单位 (明细)", "数量(库存单位) (明细)", "单位换算系数 (明细)"],
			["ORDER-01", company, "QA Customer", "PO-01", "2026-03-05", "L-01", saved, 2, pack, "Nos", 12, 6],
			[None, None, None, None, None, "L-01", saved, 2, pack, "Nos", 12, 6],
			[None, None, None, None, None, "L-02", saved, 5, pack, "Nos", 30, 6],
			[None, None, None, None, None, "L-02", saved, 6, pack, "Nos", 36, 6],
			[None, None, None, None, None, None, saved, 1, "Nos"],
			[None, None, None, None, None, None, saved, 1, "Nos"],
			["ORDER-02", company, "QA Customer", "PO-02", "2026-03-05", "L-03", factor, 3, pack, "Nos", None, 7],
			[None, None, None, None, None, "L-04", variant, 3, pack],
			[None, None, None, None, None, "L-05", variant_override, 3, pack],
		]), "-selling-product-snapshots")
		history.archive_source(task, history.get_history(task)["source_hash"])

		filters = {"company": company, "fiscal_year": "2026"}
		result = ranking.get_sales_product_ranking(filters)
		self.assertEqual({row["item_code"]: row["quantity"] for row in result["rows"]}, {
			saved: 14, factor: 21, variant: 30, variant_override: 27,
		})
		self.assertTrue(result["history_incomplete"])

		readable_fields = ranking._readable_child_fields

		def without_order_factor(doctype, *args):
			fields = readable_fields(doctype, *args)
			return fields - {"conversion_factor"} if doctype == "Sales Order Item" else fields

		with patch.object(ranking, "_readable_child_fields", side_effect=without_order_factor):
			result = ranking.get_sales_product_ranking(filters)
		self.assertEqual({row["item_code"]: row["quantity"] for row in result["rows"]}, {
			saved: 14, variant: 30, variant_override: 27,
		})

	def test_legacy_product_code_resolves_consistently_in_ranking_delivery_and_order_export(self):
		from client_akivision.client_akivision.api import sales_import_history as archive
		from client_akivision.client_akivision.api import sales_register_export, unified_sales_orders
		from client_akivision.utils import sales_product_ranking as ranking

		company = self.prefix + "-Ranking"
		frappe.get_doc({"doctype": "Company", "name": company, "company_name": company,
			"abbr": self.prefix[-5:], "default_currency": "CNY"}).db_insert()
		customer = self.add_customer()
		model = self.prefix + "-1045"
		code = self.add_item(self.prefix + "-1045101100-v0", "AKW-35R4-1.1C", internal_model=model)
		self.add_item(model, "Other finished product")
		self.add_item(self.prefix + "-Raw", "Component", internal_model=model, item_group="Raw Material")
		ambiguous = self.prefix + "-COMMON"
		for label in ("A", "B"):
			self.add_item(self.prefix + label, label, internal_model=ambiguous)
		frappe.db.set_value("Item", code, {"stock_uom": "Pcs", "custom_external_model": "EXTERNAL-1045"})
		order = frappe.get_doc({"doctype": "Sales Order", "name": self.prefix + "-Formal",
			"company": company, "customer": customer.name, "transaction_date": "2026-12-03",
			"po_no": "CURRENT-ORDER", "docstatus": 1, "status": "To Deliver and Bill", "currency": "CNY"})
		order.db_insert()
		order.append("items", {"item_code": code, "qty": 8, "uom": "Pcs", "stock_qty": 8, "stock_uom": "Pcs"}).db_insert()

		headers = ["公司", "客户", "客户订单号", "订单日期", "产品代码", "内部机型", "货物名称", "数量", "单位",
			"含税单价", "币种", "外部型号"]
		content = self.workbook([
			headers,
			[company, customer.name, "LEGACY-1045", "2026-12-04", model, None, "镜头", 1, "Pcs", 1250, "CNY"],
			[company, customer.name, "EXACT-CODE", "2026-11-23", code, None, "镜头", 2, "Pcs", 1250, "CNY", "OLD-EXT"],
			[company, customer.name, "CONFLICT", "2026-11-23", model, model, "镜头", 5, "Pcs"],
			[company, customer.name, "AMBIGUOUS", "2026-11-23", ambiguous, None, "镜头", 20, "Pcs"],
			[company, customer.name, "MISSING-UNIT", "2026-11-23", code, None, "镜头", 50, None],
			[company, customer.name, "MISSING-CONVERSION", "2026-11-23", code, None, "镜头", 50, "Unknown pack"],
		])
		task = self.make_staging_task("Sales Order", content, "-selling-legacy-codes")
		source_hash = archive.get_history(task)["source_hash"]
		archive.archive_source(task, source_hash)
		delivery_task = self.make_staging_task("Delivery Note", self.workbook([
			["公司", "客户", "客户订单号", "原送货单号", "送货日期", "产品代码", "数量", "单位"],
			[company, customer.name, "LEGACY-1045", "SHIP-1045", "2026-12-06", code, 1, "Pcs"],
		]), "-legacy-matched-delivery")
		archive.archive_source(delivery_task, archive.get_history(delivery_task)["source_hash"])

		scope = {"company": company, "fiscal_year": "2026"}
		result = ranking.get_sales_product_ranking(scope)
		self.assertEqual([(row["item_code"], row["quantity"], row["uom"]) for row in result["rows"]],
			[(code, 11, "Pcs")])
		self.assertEqual((result["history_included_count"], result["history_review_count"]), (2, 4))
		reviews = ranking.get_sales_product_ranking_reviews(scope)
		self.assertEqual(reviews["reasons"], {
			"product_conflict": 1, "ambiguous_product": 1, "missing_uom": 1, "missing_conversion": 1,
		})
		self.assertEqual(reviews["rows"][0], {
			"row": 4, "product_code": model, "quantity": "5", "uom": "Pcs", "reason": "product_conflict",
		})
		self.assertEqual(ranking.get_sales_product_ranking_reviews({**scope, "fiscal_year": "2025"})["total"], 0)
		with patch.object(ranking.amount_protection, "enabled", return_value=True):
			with self.assertRaises(frappe.PermissionError):
				ranking.get_sales_product_ranking_reviews(scope)
		frappe.clear_messages()

		filters = {"company": company, "source": "archive", "po_no": "LEGACY-1045"}
		row, = unified_sales_orders.get_orders(**filters, keyword=code)["rows"]
		item, = row["items"]
		self.assertEqual((item["item_code"], item["internal_model"], item["external_model"], item["goods_name"]),
			(code, model, "EXTERNAL-1045", "镜头"))
		self.assertEqual(item["delivery_progress"]["matched_qty"], 1)
		self.assertFalse(item["delivery_progress"]["review"])
		self.assertEqual(row["amount"], 1250)
		self.assertEqual(unified_sales_orders.get_orders(**filters, keyword="EXTERNAL-1045")["total"], 1)
		page = sales_register_export._register("Sales Order", filters, None, "view")
		export, = sales_register_export._lines(page["rows"][0], False)
		self.assertEqual((export["internal_model"], export["external_model"], export["progress"]),
			(model, "EXTERNAL-1045", 100))
		exact, = unified_sales_orders.get_orders(company=company, source="archive", po_no="EXACT-CODE")["rows"]
		self.assertEqual(exact["items"][0]["external_model"], "OLD-EXT")
		raw, = unified_sales_orders.get_archived_order(2, source_hash)["rows"]
		self.assertEqual(raw["values"][4:9], [model, "", "镜头", "1", "Pcs"])

	def test_archive_progress_and_exports_use_order_quantities_and_unique_child_lines(self):
		from client_akivision.client_akivision.api import sales_import_history as archive
		from client_akivision.client_akivision.api import sales_register_export, unified_delivery_notes, unified_sales_orders
		from client_akivision.utils import sales_product_ranking as ranking

		company = self.prefix + "-Archive"
		frappe.get_doc({
			"doctype": "Company", "name": company, "company_name": company,
			"abbr": self.prefix[-5:], "default_currency": "CNY",
		}).db_insert()
		customer = self.add_customer().name

		def add_product(suffix, **kwargs):
			code = self.add_item(f"{self.prefix}-{suffix}", f"Lens {suffix}", **kwargs)
			frappe.db.set_value("Item", code, "stock_uom", "Pcs")
			return code

		product = add_product("ORDERED")
		duplicate = add_product("DUPLICATE")
		retired = add_product("RETIRED", disabled=1)
		inconsistent = add_product("CONFLICT")
		other_alias, wrong_model = (f"{self.prefix}-{suffix}" for suffix in ("SHORT-A", "SHORT-B"))
		add_product("SKU-A", internal_model=other_alias)
		add_product("SKU-B", internal_model=wrong_model)

		task = self.make_staging_task("Sales Order", self.workbook([
			["公司", "客户", "客户订单号", "订单日期", "产品代码", "数量", "订购数量", "送货数量 [items.qty]",
				"单位", "ID (Items)", "含税单价", "币种", "内部机种"],
			[company, customer, "BY-ORDERED-QTY", "2026-12-04", product, None, 10, 3, "Pcs", None, 100, "CNY"],
			[company, customer, "DUPLICATE-ID", "2026-12-04", duplicate, 5, None, None, "Pcs", "DUP-1", 100, "CNY"],
			[None, None, None, None, duplicate, 5, None, None, "Pcs", "DUP-1", 100],
			[company, customer, "RETIRED-SKU", "2026-12-04", retired, 2, None, None, "Pcs", None, 100, "CNY"],
			[company, customer, "DUPLICATE-CONFLICT", "2026-12-04", inconsistent, 4, None, None, "Pcs", "CON-1", 100, "CNY"],
			[None, None, None, None, inconsistent, 9, None, None, "Pcs", "CON-1", 100],
			[company, customer, "ALIAS-CONFLICT", "2026-12-04", other_alias, 37, None, None, "Pcs", None, 100, "CNY", wrong_model],
		]), "-order-progress-archive")
		source_hash = archive.get_history(task)["source_hash"]
		archive.archive_source(task, source_hash)
		delivery_task = self.make_staging_task("Delivery Note", self.workbook([
			["公司", "客户", "客户订单号", "原送货单号", "送货日期", "产品代码", "发货数量",
				"订购数量 [items.qty]", "单位", "销售订单明细行ID"],
			[company, customer, "BY-ORDERED-QTY", "SHIP-3", "2026-12-06", product, 3, 10, "Pcs"],
			[company, customer, "DUPLICATE-ID", "SHIP-DUP", "2026-12-06", duplicate, 3, 5, "Pcs", "DUP-1"],
			[company, customer, "RETIRED-SKU", "SHIP-RETIRED", "2026-12-06", retired, 2, 2, "Pcs"],
		]), "-delivery-progress-archive")
		archive.archive_source(delivery_task, archive.get_history(delivery_task)["source_hash"])

		scope = {"company": company, "fiscal_year": "2026"}
		result = ranking.get_sales_product_ranking(scope)
		self.assertEqual({row["item_code"]: row["quantity"] for row in result["rows"]},
			{product: 10, duplicate: 5, retired: 2})
		self.assertEqual((result["history_included_count"], result["history_review_count"]), (3, 2))
		reviews = ranking.get_sales_product_ranking_reviews(scope)
		self.assertEqual(reviews["reasons"], {"quantity_conflict": 1, "product_conflict": 1})
		self.assertEqual(reviews["rows"][0], {
			"row": 6, "source_rows": [6, 7], "product_code": inconsistent, "quantity": "4 / 9",
			"uom": "Pcs", "reason": "quantity_conflict",
		})
		self.assertEqual(reviews["rows"][1]["product_code"], other_alias)

		for po, ordered, shipped, percentage in (
			("BY-ORDERED-QTY", 10, 3, 30),
			("DUPLICATE-ID", 5, 3, 60),
			("RETIRED-SKU", 2, 2, 100),
		):
			with self.subTest(po=po):
				filters = {"company": company, "source": "archive", "po_no": po}
				row, = unified_sales_orders.get_orders(**filters)["rows"]
				item, = row["items"]
				self.assertEqual(item["qty"], ordered)
				self.assertEqual(row["amount"], ordered * 100)
				self.assertEqual(item["delivery_progress"]["matched_qty"], shipped)
				self.assertFalse(item["delivery_progress"]["review"])
				page = sales_register_export._register("Sales Order", filters, None, "view")
				exported, = sales_register_export._lines(page["rows"][0], False)
				self.assertEqual((exported["qty"], exported["progress"], exported["amount"]),
					(ordered, percentage, ordered * 100))
				origin = page["rows"][0]["history"][0]
				detail, = unified_delivery_notes.get_order_delivery_progress(**origin)["items"]
				self.assertEqual((detail["qty"], detail["matched_qty"], len(detail["deliveries"])), (ordered, shipped, 1))

		raw = unified_sales_orders.get_archived_order(3, source_hash)["rows"]
		self.assertEqual([entry["row"] for entry in raw], [3, 4])
		self.assertEqual(unified_sales_orders.get_orders(company=company, source="archive", po_no="ALIAS-CONFLICT")
			["rows"][0]["items"][0].get("item_code"), None)
		key = data_import.sales_batch.ItemLookup(None, retired)
		self.assertIsNone(data_import.sales_batch._item_matches({key}, "Delivery Note")[key][0])

	def test_history_calculates_amount_once_per_explicit_sales_order_line_id(self):
		from client_akivision.client_akivision.api import sales_import_history as history
		from client_akivision.utils.sales_dashboard_history import get_archive_orders

		def order(number, *detail, total=None):
			return [number, self.company, "QA Customer", "2026-03-05", "CNY", total, *detail]

		def continuation(*detail):
			return [None, None, None, None, None, None, *detail]

		task = self.make_staging_task("Sales Order", self.workbook([
			["原订单编号", "公司", "客户", "订单日期", "币种", "含税总计",
				"ID (Items)", "销售订单明细行ID", "数量", "含税单价", "单价"],
			order("REPEATED", "L-1", None, 4, 15),
			continuation(None, "L-1", 4, 15),
			continuation(None, None, 1, 10),
			continuation(None, None, 1, 10),
			order("CONFLICTING-PRICE", "L-1", None, 4, 15),
			continuation("L-1", None, 4, 16),
			order("HEADER-AMOUNT", "L-1", None, 4, 15, total=60),
			continuation("L-1", None, 4, 16),
			order("SPLIT-CELLS", "L-1", None, 2),
			continuation("L-1", None, None, 20),
			order("CONFLICTING-IDS", "L-1", "L-2", 4, 15),
			order("UNCLASSIFIED-RATE", "L-1", None, 2),
			continuation("L-1", None, 2, None, 50),
		]), "-history-line-amounts")
		history.archive_source(task, history.get_history(task)["source_hash"])

		rows, unavailable = get_archive_orders("Sales Order", self.company, "CNY")
		self.assertFalse(unavailable)
		self.assertTrue(all(row.counted for row in rows))
		self.assertEqual({row.number: row.amount for row in rows if not row.issue}, {
			"REPEATED": 80, "HEADER-AMOUNT": 60, "SPLIT-CELLS": 40,
		})
		self.assertEqual({row.number for row in rows if row.issue == "amount"}, {
			"CONFLICTING-PRICE", "CONFLICTING-IDS", "UNCLASSIFIED-RATE",
		})

	def test_sales_dashboard_counts_split_orders_and_drills_into_reconciled_deliveries(self):
		from client_akivision.client_akivision.api import sales_import_history
		from client_akivision.client_akivision.page.sales_order_dashboard import sales_order_dashboard

		company = self.prefix + "-Split"
		frappe.get_doc({"doctype": "Company", "name": company, "company_name": company,
			"abbr": self.prefix[-5:], "default_currency": "CNY"}).db_insert()
		customer = self.add_customer("-Split")
		item = self.add_item(self.prefix, "Split order item")
		orders = self.make_staging_task("Sales Order", self.workbook([
			["公司", "客户代码", "客户订单号", "原订单编号", "订单日期", "产品代码", "数量", "单位", "货币", "含税单价"],
			*[[
				company, customer.custom_customer_code, "SPLIT-PO", f"OLD-{index}",
				f"2021-12-0{index}", item, 10, "Nos", "CNY", index,
			] for index in range(1, 6)],
		]), "-split-orders")
		deliveries = self.make_staging_task("Delivery Note", self.workbook([
			["公司", "客户代码", "客户订单号", "原送货单号", "送货日期", "产品代码", "数量", "单位",
				"原销售订单号", "是否退货", "退回原送货单号"],
			[company, customer.custom_customer_code, "SPLIT-PO", "DN-FULL", "2021-12-06", item, 10, "Nos", "OLD-1"],
			[company, customer.custom_customer_code, "SPLIT-PO", "DN-PART", "2021-12-06", item, 5, "Nos", "OLD-2"],
			[company, customer.custom_customer_code, "SPLIT-PO", "DN-RETURNED", "2021-12-06", item, 5, "Nos", "OLD-3"],
			[company, customer.custom_customer_code, "SPLIT-PO", "DN-RETURN", "2021-12-07", item, -5, "Nos",
				"OLD-3", 1, "DN-RETURNED"],
		]), "-split-deliveries")
		posted = frappe.get_doc({
			"doctype": "Sales Order", "name": self.prefix + "-Posted", "company": company, "customer": customer.name,
			"customer_name": customer.customer_name, "po_no": "SPLIT-PO", "transaction_date": "2021-12-05",
			"status": "To Deliver and Bill", "delivery_status": "Not Delivered", "docstatus": 1, "currency": "CNY",
			"base_grand_total": 50, "grand_total": 50,
		})
		posted.db_insert()
		frappe.get_doc({"doctype": "Data Import Log", "name": posted.name + "-log",
			"data_import": orders, "row_indexes": "[6]", "docname": posted.name, "success": 1,
		}).db_insert()
		for task in (orders, deliveries):
			sales_import_history.archive_source(task, sales_import_history.get_history(task)["source_hash"])

		board = sales_order_dashboard.get_data({"company": company, "fiscal_year": "2021", "month": "2021-12"})
		self.assertEqual(board["sources"], {"formal": 1, "archive": 4})
		self.assertEqual(board["summary"]["actual"], {"count": 5, "amount": 150, "amount_pending": False})
		self.assertEqual(board["deliveries"], {"fully_delivered": 1, "partly_delivered": 1,
			"not_delivered": 2, "history_review": 1})
		for status, number in (
			("fully_delivered", "OLD-1"), ("partly_delivered", "OLD-2"),
			("not_delivered", "OLD-3"), ("history_review", "OLD-4"),
		):
			with self.subTest(delivery=status):
				drill = sales_order_dashboard.get_details(board["filters"], delivery=status, source="archive")
				self.assertEqual([(row.number, row.delivery) for row in drill["rows"]], [(number, status)])
				combined = sales_order_dashboard.get_details(board["filters"], delivery=status)
				self.assertEqual(combined["total"], board["deliveries"][status])

	def test_history_conflicting_customers_and_unknown_tax_amounts_are_reviewed_as_whole_orders(self):
		from client_akivision.client_akivision.api import sales_import_history as history
		from client_akivision.utils.sales_dashboard_history import get_archive_orders

		a, b, c = [self.add_customer(suffix) for suffix in ("-Archive-A", "-Archive-B", "-Archive-C")]
		day = date(2021, 12, 7)
		task = self.make_staging_task("Sales Order", self.workbook([
			["公司", "客户 [customer]", "客户代码", "客户名称 [custom_excel_customer_name]", "客户订单号", "订单日期",
				"货币", "数量", "不含税单价 (明细) [items.rate]", "明细金额", "税额"],
			[self.company, a.name, a.custom_customer_code, a.customer_name, "SHARED", day, "CNY", 1, 100, 100, 13],
			[self.company, b.name, b.custom_customer_code, b.customer_name, "SHARED", day, "CNY", 1, 110, 110, 14],
			[self.company, a.name, a.custom_customer_code, b.customer_name, "SHARED", day, "CNY", 1, 200, 200, 26],
			[self.company, c.name, c.custom_customer_code, c.customer_name, "SHARED", day, "CNY", 1, 300, 300, 39],
			[self.company, a.name, a.custom_customer_code, a.customer_name, "VERIFIED-TAX",
				to_excel(day, epoch=WINDOWS_EPOCH), "CNY", 1, 100, 100, 13],
			[self.company, a.name, a.custom_customer_code, a.customer_name, "UNKNOWN-TAX", day, "CNY", 1, 100, 100],
			[self.company, a.name, a.custom_customer_code, a.customer_name, "AMBIGUOUS-SUBTOTAL", day, "CNY", 1, 100, 90, 13],
		]), "-archive-tax-and-identity")
		history.archive_source(task, history.get_history(task)["source_hash"])
		rows, unavailable = get_archive_orders("Sales Order", self.company, "CNY")
		self.assertFalse(unavailable)
		self.assertEqual([(row.customer, row.counted, row.amount) for row in rows if row.issue == "customer"],
			[(a.customer_name, False, None), (b.customer_name, False, None)])
		self.assertEqual([(row.number, row.amount, row.date) for row in rows if row.counted and row.amount is not None],
			[("SHARED", 339, day), ("VERIFIED-TAX", 113, day)])
		self.assertEqual({row.number for row in rows if row.issue == "amount"}, {"UNKNOWN-TAX", "AMBIGUOUS-SUBTOTAL"})

	def test_history_defaults_blank_tax_inclusive_rates_to_zero_on_detail_rows(self):
		from client_akivision.client_akivision.api import sales_import_history as history
		from client_akivision.utils.sales_dashboard_history import get_archive_orders

		for doctype, number_column, rate_column, subtotal_column in (
			("Sales Order", "客户订单号", "含税单价 (明细) [items.rate]", "订单金额"),
			("Delivery Note", "送货单号", "Tax-Inclusive Unit Price (Delivery Note Item)", "送货金额"),
		):
			with self.subTest(doctype=doctype):
				def header(number, currency="CNY"):
					return [self.company, "QA Customer", number, "2021-12-07", currency]

				book = self.workbook([
					["公司", "客户名称", number_column, "日期", "币种", "货物名称 [items.item_name]", "数量", rate_column,
						"含税金额", "不含税单价", "明细税额", subtotal_column, "税额", "含税总计"],
					[*header("MIXED"), "商品甲", 1, 1200],
					[*([None] * 5), "商品乙", 1, 2350],
					[*([None] * 5), "商品丙", 1],
					[*([None] * 5), "商品丁", 1, '=""'],
					[*([None] * 5), "商品戊", 1, 4450],
					[*header("ALL-ZERO"), "商品", 2, " ", None, None, 0],
					[*header("EXPLICIT-ZERO"), "商品", 2, 0],
					[*header("GROSS"), "商品", 1, None, 80],
					[*header("NET-TAX"), "商品", 1, None, None, 100, 13],
					[*header("UNKNOWN-TAX"), "商品", 1, None, None, 100],
					[*header("SUBTOTAL"), "商品", 1, None, None, None, None, 25],
					[*header("INVALID-RATE"), "商品", 1, "待核对"],
					[*header("NO-QTY"), "商品"],
					[*header("NO-DETAIL")],
					[*header("NO-CURRENCY", None), "商品", 1],
					[*header("HEADER-TAX"), *([None] * 7), 13],
					[*([None] * 5), "单头税额的续行商品", 2],
					[*header("UNALLOCATED-TAX"), "已填价明细", 1, 100, None, None, None, None, 13],
					[*([None] * 5), "含税单价留空的续行", 1],
					[*header("LINE-TAX"), "已知明细税额", 1, 113, None, None, 13],
					[*([None] * 5), "可按零的续行", 1],
					[*header("HEADER-TOTAL"), *([None] * 8), 80],
					[*([None] * 5), "有总计的续行商品", 2],
					[*header("HEADER-LINE-AMOUNT"), None, None, None, 80],
					[*([None] * 5), "单头金额的续行商品", 2],
				])
				task = self.make_staging_task(doctype, book, "-zero-rate-" + doctype.replace(" ", "-"))
				preview = history.get_history(task)
				self.assertTrue(all("zero_rate_columns" not in row for row in preview["rows"]))
				history.archive_source(task, preview["source_hash"])
				rows = {row["row"]: row for row in history.get_history(task)["rows"]}
				self.assertEqual({line for line, row in rows.items() if row.get("zero_rate_columns") == [7]},
					{4, 5, 7, 22})
				self.assertEqual((rows[4]["values"][7], rows[5]["values"][7]), ("", ""))
				taxed_row, = history.get_history(task, search="单头税额的续行商品")["rows"]
				self.assertEqual(taxed_row["values"][7], "")
				self.assertNotIn("zero_rate_columns", taxed_row)
				self.assertEqual(history.get_history(task, start=16)["rows"][0], taxed_row)
				zero_row, = history.get_history(task, search="可按零的续行")["rows"]
				self.assertEqual(zero_row["zero_rate_columns"], [7])
				self.assertEqual(zero_row["values"][7], "")
				with patch.object(frappe.local, "response", frappe._dict()):
					history.download_source(task)
					self.assertEqual(frappe.response.filecontent, book)

				records, unavailable = get_archive_orders(doctype, self.company, "CNY")
				self.assertFalse(unavailable)
				self.assertEqual({row.number: row.amount for row in records if not row.issue}, {
					"MIXED": 8000, "ALL-ZERO": 0, "EXPLICIT-ZERO": 0, "GROSS": 80, "NET-TAX": 113,
					"LINE-TAX": 113, "HEADER-TOTAL": 80,
				})
				self.assertEqual({row.number for row in records if row.issue == "amount"}, {
					"UNKNOWN-TAX", "SUBTOTAL", "INVALID-RATE", "NO-QTY", "NO-DETAIL", "NO-CURRENCY",
					"HEADER-TAX", "UNALLOCATED-TAX", "HEADER-LINE-AMOUNT",
				})

	def test_history_preserves_review_for_other_unit_prices_and_merged_rates(self):
		from client_akivision.client_akivision.api import sales_import_history as history
		from client_akivision.utils.sales_dashboard_history import get_archive_orders

		for doctype, number_column, rate_column, other_rate in (
			("Sales Order", "客户订单号", "含税单价 (明细)", "单价 (明细) [items.rate]"),
			("Delivery Note", "原送货单号", "含税单价 (销售出库明细)", "Unit Price (Delivery Note Item)"),
		):
			with self.subTest(doctype=doctype):
				def header(number):
					return [self.company, "QA Customer", number, "2021-12-07", "CNY"]

				continuation = [None] * 5
				book = self.workbook([
					["公司", "客户", number_column, "日期", "币种", "货物名称", "数量",
						rate_column, other_rate, "含税金额", "备注", ""],
					[*header("OTHER-RATE"), "有单价", 2, None, 100],
					[*header("MERGED-RATE"), "合并单价首行", 2, 100],
					[*continuation, "合并单价续行", 3],
					[*header("CLEAR"), "空白单价", 1],
					[*header("KNOWN-TOTAL"), "有含税金额", 3, None, 100, 300],
					[*header("MERGED-OTHER"), "其他单价首行", 1, None, 50],
					[*continuation, "其他单价续行", 2],
					[*header("UNRELATED-MERGE"), "合并备注", 1, None, None, None, "备注内容"],
				], merges=("H3:H4", "I7:I8", "K9:L9"))
				task = self.make_staging_task(doctype, book, "-check-price-" + doctype.replace(" ", "-"))
				history.archive_source(task, history.get_history(task)["source_hash"])
				preview = history.get_history(task)
				self.assertEqual({row["row"] for row in preview["rows"] if row.get("zero_rate_columns") == [7]}, {5, 9})
				continuation_row, = history.get_history(task, search="合并单价续行")["rows"]
				self.assertEqual((continuation_row["row"], continuation_row["values"][7]), (4, ""))
				self.assertNotIn("zero_rate_columns", continuation_row)
				with patch.object(frappe.local, "response", frappe._dict()):
					history.download_source(task)
					self.assertEqual(frappe.response.filecontent, book)

				records, unavailable = get_archive_orders(doctype, self.company, "CNY")
				self.assertFalse(unavailable)
				self.assertEqual({row.number: row.amount for row in records if not row.issue}, {
					"CLEAR": 0, "KNOWN-TOTAL": 300, "UNRELATED-MERGE": 0,
				})
				self.assertEqual({row.number for row in records if row.counted and row.issue == "amount"}, {
					"OTHER-RATE", "MERGED-RATE", "MERGED-OTHER",
				})

	def test_history_currency_confirmation_is_audited_without_changing_archive_cells(self):
		from client_akivision.client_akivision.api import sales_import_history as history
		from client_akivision.client_akivision.api import sales_import_staging as staging
		from client_akivision.utils.sales_dashboard_history import get_archive_orders

		book = self.workbook([
			["公司", "客户名称", "客户订单号", "日期", "币种", "数量", "含税单价"],
			[self.company, "QA Customer", "BLANK", "2021-12-07", None, 3, 10],
			[self.company, "QA Customer", "EXPLICIT", "2021-12-07", "USD", 1, 20],
		])
		task = self.make_staging_task("Sales Order", book, "-archive-currency")
		source_hash = history.get_history(task)["source_hash"]
		history.archive_source(task, source_hash)

		def rows():
			records, unavailable = get_archive_orders("Sales Order", self.company, "CNY")
			self.assertFalse(unavailable)
			return {row.number: row for row in records}

		self.assertEqual(rows()["BLANK"].issue, "amount")
		self.assertTrue(history.get_history(task)["can_confirm_currency"])
		with patch.object(staging, "can_manage_task", return_value=False):
			self.assertFalse(history.get_history(task)["can_confirm_currency"])
			with self.assertRaises(frappe.PermissionError):
				history.confirm_archive_currency(task, source_hash, 0, "Check contract", "CNY")

		first = history.confirm_archive_currency(task, source_hash, 0, "Verified against contract", "CNY")
		self.assertEqual(first["revision"], 1)
		self.assertEqual(first["confirmed_by"], "Administrator")
		self.assertTrue(first["confirmed_at"])
		self.assertEqual(history.confirm_archive_currency(task, source_hash, 0, "Verified against contract", "CNY"), first)
		with self.assertRaises(frappe.ValidationError):
			history.confirm_archive_currency(task, source_hash, 0, "Conflicting edit", "USD")
		with self.assertRaises(frappe.ValidationError):
			history.confirm_archive_currency(task, source_hash, 1, "Unsupported currency", "NO-SUCH-CURRENCY")
		with self.assertRaises(frappe.ValidationError):
			history.confirm_archive_currency(task, source_hash, 1, " ", "USD")

		records = rows()
		self.assertEqual((records["BLANK"].currency, records["BLANK"].amount), ("CNY", 30))
		self.assertEqual((records["EXPLICIT"].currency, records["EXPLICIT"].amount), ("USD", 20))
		self.assertEqual(history.get_history(task)["rows"][0]["values"][4], "")
		with patch.object(frappe.local, "response", frappe._dict()):
			history.download_source(task)
			self.assertEqual(frappe.response.filecontent, book)

		history.confirm_archive_currency(task, source_hash, 1, "Withdraw unsupported basis")
		self.assertIsNone(rows()["BLANK"].amount)
		self.assertEqual(history.get_history(task)["currency_confirmation"]["revision"], 2)
		state = history.state_of(frappe.get_doc("Data Import", task))
		self.assertEqual([event["currency"] for event in state["currency_confirmations"]], ["CNY", ""])

	def test_history_archive_requires_current_readable_workbook_and_idle_task(self):
		import hashlib

		from client_akivision.client_akivision.api import sales_import_history as history

		task = self.make_staging_task("Sales Order", self.workbook([["原单号"], ["0007"]]), "-history-stale")
		original_url = frappe.db.get_value("Data Import", task, "import_file")
		preview = history.get_history(task)
		with patch.object(data_import, "is_job_enqueued", return_value=True):
			with self.assertRaisesRegex(frappe.ValidationError, "queued or running"):
				history.archive_source(task, preview["source_hash"])
		bad_content = b"This is an invalid XLSX"
		bad_task = self.make_staging_task("Sales Order", bad_content, "-history-invalid")
		bad_url = frappe.db.get_value("Data Import", bad_task, "import_file")
		frappe.get_doc("File", {"file_url": bad_url, "attached_to_name": bad_task}).create_attachment_copy(
			"Data Import", task
		)
		file_count = frappe.db.count("File", {"attached_to_doctype": "Data Import", "attached_to_name": task})
		frappe.db.set_value("Data Import", task, "import_file", bad_url)
		with self.assertRaisesRegex(frappe.ValidationError, "changed"):
			history.archive_source(task, preview["source_hash"])
		with self.assertRaises(frappe.ValidationError):
			history.get_history(task)
		with self.assertRaises(frappe.ValidationError):
			history.archive_source(task, hashlib.sha256(bad_content).hexdigest())
		self.assertIsNone(history.state_of(frappe.get_doc("Data Import", task)))
		self.assertEqual(
			frappe.db.count("File", {"attached_to_doctype": "Data Import", "attached_to_name": task}),
			file_count,
		)

		frappe.db.set_value("Data Import", task, "import_file", original_url)
		doc = frappe.get_doc("Data Import", task, for_update=True)
		frappe.db.savepoint("before_history_archive")
		snapshot_directory = history._snapshot_path("0" * 32).parent
		before_snapshots = set(snapshot_directory.glob("*.xlsx"))
		with (
			patch.object(type(doc), "db_set", side_effect=RuntimeError("archive state write interrupted")),
			self.assertRaisesRegex(RuntimeError, "archive state write interrupted"),
		):
			history.archive_source(task, preview["source_hash"])
		frappe.db.rollback(save_point="before_history_archive")
		self.assertEqual(set(snapshot_directory.glob("*.xlsx")), before_snapshots)
		self.assertEqual(
			frappe.db.count("File", {"attached_to_doctype": "Data Import", "attached_to_name": task}),
			file_count,
		)
		self.assertFalse(history.get_history(task)["archived"])

	def test_history_checks_task_scope_and_attachment_read_permission(self):
		from client_akivision.client_akivision.api import sales_import_history as history
		from client_akivision.client_akivision.api import sales_import_staging as stage

		content = self.workbook([["原单号"], [self.prefix]])
		tasks = [self.make_staging_task("Delivery Note", content, f"-history-reader-{i}") for i in (1, 2)]
		url = frappe.db.get_value("Data Import", tasks[0], "import_file")
		self.assertEqual(frappe.db.get_value("Data Import", tasks[1], "import_file"), url)
		first_file = frappe.get_doc("File", {"file_url": url})
		task = next(name for name in tasks if name != first_file.attached_to_name)
		stage.open_sheet(task)
		source = frappe.db.get_value(
			"File", {"attached_to_doctype": "Data Import", "attached_to_name": task}, "name"
		)
		other_task = data_import.create_inline_import("Delivery Note")["name"]
		with self.assertRaises(frappe.PermissionError):
			history.get_history(other_task)
		self.enterContext(patch.dict(stage.TASKS, {(frappe.local.site, task): "Delivery Note"}, clear=True))
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": f"{self.prefix.lower()}-reader@example.invalid",
				"first_name": "History QA",
				"user_type": "System User",
				"send_welcome_email": 0,
				"roles": [{"role": "Sales User"}],
			}
		).insert()
		self.addCleanup(frappe.clear_cache, user=user.name)
		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user(user.name)
		self.assertIsNone(history.get_list_history_source("Delivery Note"))
		with self.assertRaises(frappe.PermissionError):
			history.get_history(task)
		frappe.set_user("Administrator")
		frappe.share.add("Data Import", task, user=user.name, notify=0)
		# Reading the task alone does not authorize a File attached elsewhere.
		frappe.db.set_value("File", source, "attached_to_name", other_task)
		frappe.set_user(user.name)
		with self.assertRaises(frappe.PermissionError):
			history.get_history(task)
		frappe.set_user("Administrator")
		frappe.db.set_value("File", source, "attached_to_name", task)
		frappe.set_user(user.name)
		preview = history.get_history(task)
		self.assertFalse(preview["can_archive"])
		self.assertEqual(
			history.get_list_history_source("Delivery Note"),
			{"data_import": task, "archived": False, "can_archive": False},
		)
		with self.assertRaises(frappe.PermissionError):
			history.archive_source(task, preview["source_hash"])
		frappe.set_user("Administrator")
		history.archive_source(task, preview["source_hash"])
		frappe.set_user(user.name)
		self.assertTrue(history.get_history(task)["archived"])
		self.assertEqual(
			history.get_list_history_source("Delivery Note"),
			{"data_import": task, "archived": True, "can_archive": False},
		)
		with patch.object(frappe.local, "response", frappe._dict()):
			history.download_source(task)
			self.assertEqual(frappe.response.filecontent, content)

	def test_legacy_history_attachments_remain_readable_and_protected(self):
		import hashlib

		from client_akivision.client_akivision.api import sales_import_history as history

		content = self.workbook([["原单号"], [self.prefix]])
		task = self.make_staging_task("Sales Order", content, "-legacy-history")
		doc = frappe.get_doc("Data Import", task)
		source = frappe.get_doc("File", {"file_url": doc.import_file, "attached_to_name": task})
		archive = source.create_attachment_copy(doc.doctype, doc.name)
		options = frappe.parse_json(doc.template_options)
		options[history.KEY] = {
			"attachment": archive.name,
			"source_hash": hashlib.sha256(content).hexdigest(),
			"row_count": 1,
		}
		doc.db_set("template_options", json.dumps(options))
		self.assertTrue(history.get_history(task)["archived"])
		with self.assertRaisesRegex(frappe.ValidationError, "read-only"):
			archive.delete()
		with self.assertRaisesRegex(frappe.ValidationError, "visibility is protected"):
			source.is_private = 0
			source.save()
		self.assertTrue(frappe.db.get_value("File", source.name, "is_private"))
		with patch.object(frappe.local, "response", frappe._dict()):
			history.download_source(task)
			self.assertEqual(frappe.response.filecontent, content)

	def test_staging_commits_completion_with_draft_and_recovers_interrupted_worker(self):
		from frappe.core.doctype.data_import.importer import create_import_log
		from client_akivision.client_akivision.api import sales_import_staging as stage

		customer, code = self.draft_customer_and_item()
		wh = self.add_sales_warehouse("-atomic")
		for dt, number in (("Sales Order", "po_no"), ("Delivery Note", "custom_excel_delivery_no")):
			with self.subTest(dt=dt):
				task = self.make_staging_task(
					dt,
					self.workbook(
						[
							[
								"customer",
								number,
								"items.item_code",
								"items.qty",
								"items.warehouse",
								"items.rate",
							],
							[customer.name, self.prefix, code, 1, wh, 5],
						]
					),
					dt,
				)
				v = stage.open_sheet(task)["version"]
				p = stage.review(task, v)
				with patch.object(frappe, "enqueue"):
					stage.generate_drafts(task, v, p["revision"])
				frappe.db.savepoint("before_staging_commit")
				with (
					patch.object(frappe.db, "commit", side_effect=KeyboardInterrupt()),
					self.assertRaises(KeyboardInterrupt),
				):
					data_import.run_inline_import(task, p["revision"])
				frappe.db.rollback(save_point="before_staging_commit")
				self.assertEqual(frappe.db.count(dt, {"customer": customer.name}), 0)
				self.assertEqual(frappe.db.count("Data Import Log", {"data_import": task, "success": 1}), 0)
				# A pre-upgrade MyISAM success log may survive even when its document never committed.
				create_import_log(
					task, 0, {"success": True, "docname": "MISSING-" + self.prefix, "row_indexes": [2]}
				)
				with patch.object(data_import, "get_job_status", return_value="failed"):
					sheet = stage.open_sheet(task)
					self.assertFalse(sheet["rows"][0]["locked"])
					self.assertTrue(sheet["job_failed"])
					self.assertTrue(sheet["job_warnings"])
					self.assertEqual(data_import.get_import_status(task)["success"], 0)
				with self.assertRaises(frappe.ValidationError):
					stage.close_sheet(task, v)
				# Even a crash after the SQL commit but before publishing the native success log is retryable.
				with patch.object(
					data_import.sales_batch, "create_import_log", side_effect=RuntimeError("log offline")
				):
					with self.assertRaisesRegex(RuntimeError, "log offline"):
						self.write_drafts(task, p["revision"])
				self.assertEqual(frappe.db.count(dt, {"customer": customer.name}), 1)
				self.assertTrue(stage.open_sheet(task)["rows"][0]["locked"])
				self.assertEqual(self.write_drafts(task, p["revision"])["status"], "Success")
				self.assertEqual(frappe.db.count(dt, {"customer": customer.name}), 1)
				self.assertEqual(data_import.get_import_status(task)["success"], 1)
				draft = stage.open_sheet(task)["rows"][0]["document"]
				self.assertEqual(
					frappe.db.count("Data Import Log", {"data_import": task, "success": 1, "docname": draft}),
					1,
				)
				stage.close_sheet(task, v)

	def test_staging_recovers_incorrectly_closed_legacy_task(self):
		from frappe.core.doctype.data_import.importer import create_import_log
		from client_akivision.client_akivision.api import sales_import_staging as stage

		customer, code = self.draft_customer_and_item()
		wh = self.add_sales_warehouse("-legacy-stage")
		for dt, number in (("Sales Order", "po_no"), ("Delivery Note", "custom_excel_delivery_no")):
			with self.subTest(dt=dt):
				content = self.workbook(
					[
						["customer", number, "items.item_code", "items.qty", "items.warehouse", "items.rate"],
						[customer.name, "0001", code, 1, wh, 5],
						[customer.name, "0002", "MISSING-" + code, 1, wh, 5],
					]
				)
				task = self.make_staging_task(dt, content, dt)
				v = stage.open_sheet(task)["version"]
				p = stage.review(task, v)
				with patch.object(frappe, "enqueue"):
					stage.generate_drafts(task, v, p["revision"])
				self.assertEqual(self.write_drafts(task, p["revision"])["status"], "Partial Success")
				options = frappe.parse_json(frappe.db.get_value("Data Import", task, "template_options"))
				del options[stage.KEY]["documents"], options[stage.KEY]["formulas"]
				options[stage.KEY]["closed"] = True
				frappe.db.set_value(
					"Data Import", task, {"template_options": json.dumps(options), "status": "Success"}
				)
				create_import_log(
					task, 1, {"success": True, "docname": "MISSING-" + self.prefix, "row_indexes": [3]}
				)
				sheet = stage.open_sheet(task)
				self.assertFalse(sheet["closed"])
				self.assertEqual([row["locked"] for row in sheet["rows"]], [True, False])
				self.assertEqual(sheet["version"], v + 1)
				with self.assertRaises(frappe.ValidationError):
					stage.close_sheet(task, sheet["version"])
				v = stage.save_cells(task, sheet["version"], [{"row": 3, "col": 3, "value": code}])
				p = stage.review(task, v)
				with patch.object(frappe, "enqueue"):
					stage.generate_drafts(task, v, p["revision"])
				self.assertEqual(self.write_drafts(task, p["revision"])["status"], "Success")
				self.assertEqual(data_import.get_import_status(task)["success"], 2)
				self.assertEqual(frappe.db.count(dt, {"customer": customer.name}), 2)
				stage.close_sheet(task, v)

	def test_staging_requires_current_formula_results_and_keeps_other_groups_ready(self):
		import xlsxwriter
		from client_akivision.client_akivision.api import sales_import_staging as stage

		customer, code = self.draft_customer_and_item()
		wh = self.add_sales_warehouse("-formula")
		for dt, number in (("Sales Order", "po_no"), ("Delivery Note", "custom_excel_delivery_no")):
			with self.subTest(dt=dt):
				stream = BytesIO()
				formula = "=IF(VALUE(D2)>=3,8,10)"
				with xlsxwriter.Workbook(stream, {"in_memory": True}) as book:
					sheet = book.add_worksheet()
					sheet.write_row(
						0,
						0,
						["customer", number, "items.item_code", "items.qty", "items.warehouse", "items.rate"],
					)
					sheet.write_row(1, 0, [customer.name, "0001", code, 2, wh])
					sheet.write_formula(1, 5, formula, None, 10)
					sheet.write_row(2, 0, [customer.name, "0002", code, 1, wh, 5])
				task = self.make_staging_task(dt, stream.getvalue(), dt)
				v = stage.open_sheet(task)["version"]
				initial = stage.review(task, v)
				self.assertEqual(initial["summary"]["eligible"], 2)
				v = stage.save_cells(task, v, [{"row": 2, "col": 4, "value": "3"}])
				copy = stage.state_of(frappe.get_doc("Data Import", task))["revision_file"]
				with closing(load_workbook(BytesIO(frappe.get_doc("File", copy).get_content()))) as book:
					self.assertEqual(book.active["F2"].value, formula)
				p = stage.review(task, v)
				self.assertEqual((p["summary"]["eligible"], p["summary"]["blocked"]), (1, 1))
				self.assertTrue(
					any(w["row"] == 2 and w["col"] == 6 and "F2" in w["message"] for w in p["warnings"])
				)
				self.assertEqual(stage.open_sheet(task)["rows"][0]["values"][5], "10")
				with patch.object(frappe, "enqueue"):
					stage.generate_drafts(task, v, p["revision"])
				self.assertEqual(self.write_drafts(task, p["revision"])["status"], "Partial Success")
				self.assertFalse(stage.open_sheet(task)["rows"][0]["locked"])
				v = stage.save_cells(task, v, [{"row": 2, "col": 6, "value": "8", "confirm": True}])
				v = stage.save_cells(task, v, [{"row": 2, "col": 4, "value": "4"}])
				self.assertEqual(stage.review(task, v)["summary"]["eligible"], 0)
				# The checked price is still 8 at quantity 4. Confirming the unchanged cell must work.
				v = stage.save_cells(task, v, [{"row": 2, "col": 6, "value": "8", "confirm": True}])
				p = stage.review(task, v)
				with patch.object(frappe, "enqueue"):
					stage.generate_drafts(task, v, p["revision"])
				self.assertEqual(self.write_drafts(task, p["revision"])["status"], "Success")
				name = stage.open_sheet(task)["rows"][0]["document"]
				line = frappe.get_doc(dt, name).items[0]
				self.assertEqual((line.qty, line.rate), (4, 8))
				self.assertEqual(data_import.get_import_status(task)["success"], 2)
				self.assertEqual(data_import.get_inline_import_status(task)["failed"], 0)

	def test_staging_repairs_mapping_before_first_draft(self):
		from client_akivision.client_akivision.api import sales_import_staging as stage

		customer, code = self.draft_customer_and_item()
		wh = self.add_sales_warehouse("-map")
		for dt, number in (("Sales Order", "po_no"), ("Delivery Note", "custom_excel_delivery_no")):
			with self.subTest(dt=dt):
				task = self.make_staging_task(
					dt,
					self.workbook(
						[
							[
								"customer",
								number,
								"QA product reference",
								"items.qty",
								"items.warehouse",
								"items.rate",
								"内部机种",
							],
							[customer.name, self.prefix, code, 1, wh, 5],
						]
					),
					dt,
					{"2": "Don't Import"},
				)
				sheet = stage.open_sheet(task)
				v = sheet["version"]
				self.assertTrue(sheet["can_remap"])
				self.assertEqual(sheet["lookup_columns"], [6])
				self.assertEqual(stage.review(task, v)["summary"]["eligible"], 0)
				self.assertIn("items.item_code", stage.mapping_fields(task))
				for changes in ({"2": "docstatus"}, {"9": "items.item_code"}, {"6": "items.item_code"}):
					with self.assertRaises(frappe.ValidationError):
						stage.update_mapping(task, v, changes)
				new_v = stage.update_mapping(task, v, {"2": "items.item_code"})
				with self.assertRaises(frappe.ValidationError):
					stage.update_mapping(task, v, {"2": "Don't Import"})
				p = stage.review(task, new_v)
				self.assertEqual(p["summary"]["eligible"], 1)
				with patch.object(frappe, "enqueue"):
					stage.generate_drafts(task, new_v, p["revision"])
				self.assertEqual(self.write_drafts(task, p["revision"])["status"], "Success")
				self.assertFalse(stage.open_sheet(task)["can_remap"])
				with self.assertRaises(frappe.ValidationError):
					stage.update_mapping(task, new_v, {"2": "Don't Import"})

	def test_staging_generates_complete_drafts_in_two_passes(self):
		from client_akivision.client_akivision.api import sales_import_staging as stage

		customer, code = self.draft_customer_and_item()
		second = self.add_item(self.prefix + "-second", "Second staging item")
		frappe.db.set_value("Item", second, {"stock_uom": "Nos", "is_stock_item": 1, "is_sales_item": 1})
		warehouse = self.add_sales_warehouse("-staging")
		for dt, number in (("Sales Order", "po_no"), ("Delivery Note", "custom_excel_delivery_no")):
			with self.subTest(dt=dt):
				task = data_import.create_inline_import(dt, submit_after_import=1)["name"]
				content = self.workbook(
					[
						["customer", number, "items.item_code", "items.qty", "items.warehouse", "items.rate"],
						[customer.name, "0007", code, 1, warehouse, 5],
						[customer.name, "0008", code, 1, warehouse, 5],
						[None, None, "missing-" + self.prefix, 2, warehouse, 5],
					]
				)
				file = frappe.get_doc(
					{
						"doctype": "File",
						"is_private": 1,
						"attached_to_doctype": "Data Import",
						"attached_to_name": task,
						"file_name": self.prefix + dt + ".xlsx",
						"content": content,
					}
				).insert()
				frappe.db.set_value("Data Import", task, "import_file", file.file_url)
				# Data Import Log can use a non-transactional engine.
				self.addCleanup(frappe.db.delete, "Data Import Log", {"data_import": task})
				with self.assertRaises(frappe.PermissionError):
					stage.open_sheet(task)
				self.enterContext(patch.dict(stage.TASKS, {(frappe.local.site, task): dt}))
				sheet = stage.open_sheet(task)
				self.assertEqual([r["row"] for r in sheet["rows"]], [2, 3, 4])
				self.assertEqual(frappe.db.get_value("Data Import", task, "submit_after_import"), 0)
				self.assertEqual(frappe.db.count(dt, {"customer": customer.name}), 0)
				p = stage.review(task, sheet["version"])
				self.assertEqual((p["summary"]["total"], p["summary"]["eligible"]), (2, 1), p)
				with self.assertRaises(frappe.ValidationError):
					data_import.start_inline_import(task)
				with patch.object(frappe, "enqueue") as enqueue:
					stage.generate_drafts(task, sheet["version"], p["revision"])
					self.assertEqual(enqueue.call_args.kwargs["sales_preview_revision"], p["revision"])
				with patch.object(data_import, "is_job_enqueued", return_value=True):
					with self.assertRaises(frappe.ValidationError):
						stage.save_cells(task, sheet["version"], [])
					with self.assertRaises(frappe.ValidationError):
						stage.generate_drafts(task, sheet["version"], p["revision"])
				self.assertEqual(self.write_drafts(task, p["revision"])["status"], "Partial Success")
				sheet = stage.open_sheet(task)
				one, two, three = sheet["rows"]
				self.assertTrue(one["document"])
				self.assertFalse(two["locked"] or three["locked"])
				with self.assertRaises(frappe.ValidationError):
					stage.save_cells(task, sheet["version"], [{"row": 2, "col": 3, "value": code}])
				with self.assertRaises(frappe.ValidationError):
					stage.close_sheet(task, sheet["version"])
				# An edit to an unfinished row must never turn it into a continuation of a saved draft.
				version = stage.save_cells(
					task,
					sheet["version"],
					json.dumps([{"row": 3, "col": 1, "value": ""}, {"row": 3, "col": 2, "value": ""}]),
				)
				self.assertIn("regroup", stage.review(task, version)["problem"])
				with self.assertRaises(frappe.ValidationError):
					self.write_drafts(task, p["revision"])
				sheet["version"] = stage.save_cells(
					task,
					version,
					[{"row": 3, "col": 1, "value": customer.name}, {"row": 3, "col": 2, "value": "0008"}],
				)
				change = [{"row": 4, "col": 3, "value": second}]
				version = stage.save_cells(task, sheet["version"], change)
				with self.assertRaises(frappe.ValidationError):
					stage.save_cells(task, sheet["version"], change)
				with self.assertRaises(frappe.ValidationError):
					stage.generate_drafts(task, version, p["revision"])
				sheet = stage.open_sheet(task)
				self.assertEqual(sheet["rows"][-1]["original"][2], "missing-" + self.prefix)
				self.assertEqual(sheet["rows"][-1]["values"][2], second)
				self.assertEqual(file.get_content(), content)
				p = stage.review(task, version)
				self.assertEqual((p["summary"]["successful"], p["summary"]["eligible"]), (1, 1), p)
				with patch.object(frappe, "enqueue"):
					stage.generate_drafts(task, version, p["revision"])
				self.assertEqual(
					self.write_drafts(task, p["revision"])["status"],
					"Success",
					data_import.get_inline_import_status(task)["failures"],
				)
				self.assertEqual(self.write_drafts(task, p["revision"])["status"], "Success")
				names = frappe.get_all(dt, filters={"customer": customer.name}, pluck="name")
				self.assertEqual(len(names), 2)
				drafts = [frappe.get_doc(dt, n) for n in names]
				self.assertEqual(
					sorted((d.get(number), d.docstatus, len(d.items)) for d in drafts),
					[("0007", 0, 1), ("0008", 0, 2)],
				)
				self.assertFalse(frappe.db.count("Stock Ledger Entry", {"voucher_no": ["in", names]}))
				stage.close_sheet(task, version)
				final = stage.open_sheet(task)
				self.assertTrue(final["closed"])
				self.assertEqual({r["document"] for r in final["rows"]}, set(names))
				self.assertEqual([r["number"] for r in final["rows"]], ["0007", "0008", "0008"])
				with self.assertRaises(frappe.ValidationError):
					stage.save_cells(task, final["version"], change)

	def test_staging_bulk_edits_privacy_and_permissions(self):
		from client_akivision.client_akivision.api import sales_import_staging as stage

		task = data_import.create_inline_import("Sales Order")["name"]
		url = self.attachment(
			self.workbook(
				[["customer", "po_no"], ["Unmatched", 7], ["Unmatched", 8]],
				formats={"B2": "0000", "B3": "0000"},
			),
			"staging-access",
		)
		frappe.db.set_value("Data Import", task, "import_file", url)
		doc = frappe.get_doc("Data Import", task)
		self.enterContext(patch.dict(stage.TASKS, {(frappe.local.site, task): "Sales Order"}))
		with self.assertRaisesRegex(frappe.ValidationError, "private XLSX"):
			stage.open_sheet(task)
		content = frappe.get_doc("File", {"file_url": url}).get_content()
		file = frappe.get_doc(
			{
				"doctype": "File",
				"is_private": 1,
				"file_name": self.prefix + "-source.xlsx",
				"content": content,
				"attached_to_doctype": "Data Import",
				"attached_to_name": task,
			}
		).insert()
		doc.db_set("import_file", file.file_url)
		sheet = stage.open_sheet(task)
		self.assertEqual([r["values"][1] for r in sheet["rows"]], ["0007", "0008"])
		with (
			patch.object(frappe, "has_permission", return_value=False),
			self.assertRaises(frappe.PermissionError),
		):
			stage.open_sheet(task)
		frappe.db.set_value("Data Import", task, "owner", "qa-other@example.invalid")
		with patch.object(frappe, "get_roles", return_value=[]), self.assertRaises(frappe.PermissionError):
			stage.save_cells(task, sheet["version"], [])
		frappe.db.set_value("Data Import", task, "owner", "Administrator")
		# One invalid edit rolls back the whole request before a new File is created.
		with self.assertRaises(frappe.ValidationError):
			stage.save_cells(
				task, 1, [{"row": 2, "col": 1, "value": "other"}, {"row": 1, "col": 1, "value": "header"}]
			)
		self.assertEqual(stage.open_sheet(task)["version"], 1)
		version = stage.save_cells(
			task, 1, json.dumps([{"row": n, "col": 1, "value": "=1+2"} for n in (2, 3)])
		)
		sheet = stage.open_sheet(task)
		self.assertTrue(
			all(r["original"][0] == "Unmatched" and r["values"][0] == "=1+2" for r in sheet["rows"])
		)
		meta = stage.state_of(frappe.get_doc("Data Import", task))
		revision = frappe.get_doc("File", meta["revision_file"])
		self.assertEqual((revision.is_private, revision.attached_to_name, version), (1, task, 2))
		with closing(load_workbook(BytesIO(revision.get_content()))) as workbook:
			self.assertEqual(workbook.active["A2"].data_type, "s")

	def test_staging_confirms_only_the_current_workbook_revision(self):
		from client_akivision.client_akivision.api import sales_import_staging as stage

		customer, code = self.draft_customer_and_item()
		wh = self.add_sales_warehouse("-review")
		task = data_import.create_inline_import("Sales Order")["name"]
		content = self.workbook(
			[
				["customer", "po_no", "items.item_code", "items.qty", "items.warehouse"],
				[customer.name, self.prefix, code, 1, wh],
				[customer.name, None, code, 2, wh],
			]
		)
		file = frappe.get_doc(
			{
				"doctype": "File",
				"is_private": 1,
				"file_name": self.prefix + "-review.xlsx",
				"content": content,
				"attached_to_doctype": "Data Import",
				"attached_to_name": task,
			}
		).insert()
		frappe.db.set_value("Data Import", task, "import_file", file.file_url)
		self.enterContext(patch.dict(stage.TASKS, {(frappe.local.site, task): "Sales Order"}))
		v = stage.open_sheet(task)["version"]
		p = stage.review(task, v)
		(decision,) = p["reviews"]
		self.assertEqual((decision["kind"], decision["row"]), ("independent", 3))
		with self.assertRaises(frappe.ValidationError):
			stage.confirm_review(task, v, p["revision"], "wrong-review")
		v = stage.confirm_review(task, v, p["revision"], decision["id"])
		p = stage.review(task, v)
		self.assertEqual((p["reviews"], p["summary"]["eligible"]), ([], 2))
		v = stage.save_cells(task, v, [{"row": 3, "col": 4, "value": "3"}])
		self.assertEqual(len(stage.review(task, v)["reviews"]), 1)
		with self.assertRaises(frappe.ValidationError):
			stage.generate_drafts(task, v, p["revision"])
		# A replaced original URI cannot be approved using the saved revision.
		frappe.db.set_value("Data Import", task, "import_file", "/private/files/replaced.xlsx")
		with self.assertRaisesRegex(frappe.ValidationError, "original workbook"):
			stage.open_sheet(task)

	def order_workbook(self, rows):
		if not hasattr(self, "order_customer"):
			self.order_customer = self.add_customer("-orders")
		header, *details = rows
		return self.workbook([[*header, "customer"],
			*[[*row, self.order_customer.name if row[0] else None] for row in details]])

	def orders(self, rows, suffix):
		return self.attachment(self.order_workbook([["order_type", "po_no", "items.item_code", "items.qty"], *rows]), suffix)

	def run_worker(self, task, revision, process_doc=None):
		# The mock saves no document when it raises, so the outer savepoint can
		# retain the fixtures and both attempts' logs for the retry assertions.
		if process_doc is None:

			def process_doc(source):
				doc = frappe.new_doc(frappe.db.get_value("Data Import", task, "reference_doctype"))
				doc.update(source)
				doc.name = self.prefix
				return doc

		with (
			patch.object(Importer, "process_doc", side_effect=process_doc) as process,
			patch.object(frappe.db, "commit"),
			patch.object(frappe.db, "rollback"),
		):
			result = data_import.run_inline_import(task, sales_preview_revision=revision)
		return result, [call.args[0] for call in process.call_args_list]

	def standard_status(self, task):
		method = frappe.override_whitelisted_method("frappe.core.doctype.data_import.data_import.get_import_status")
		return frappe.get_attr(method)(data_import_name=task)

	def test_submitted_sales_import_without_warehouse_is_ready_for_warehouse_confirmation(self):
		customer, item = self.draft_customer_and_item()
		order_number = self.prefix + "-no-warehouse"
		rows = [
			["company", "customer", "po_no", "items.item_code", "items.qty", "items.rate"],
			[self.company, customer.name, order_number, item, 5, 100],
		]
		task = data_import.create_inline_import("Sales Order", submit_after_import=1)["name"]
		preview = data_import.preview_inline_import(
			task, self.attachment(self.workbook(rows), "warehouse-confirmation"), submit_after_import=1,
		)
		self.assertEqual(preview.sales_summary["eligible"], 1, preview.warnings)
		self.assertEqual(preview.sales_warehouses, [(2, None, "pending")])
		self.assertEqual(self.write_drafts(task, preview.preview_revision)["status"], "Success")
		name = frappe.db.get_value("Sales Order", {"company": self.company, "po_no": order_number}, "name")
		order = frappe.get_doc("Sales Order", name)
		self.assertEqual(order.docstatus, 1)
		self.assertEqual(order.custom_aki_awaiting_warehouse, 1)
		self.assertFalse(order.items[0].warehouse)

	def test_sales_order_preview_rejects_unsuitable_explicit_source_warehouses(self):
		customer, item = self.draft_customer_and_item()
		quarantine = self.add_sales_warehouse("-quarantine", custom_aki_stock_state="Quarantine")
		transit = self.add_sales_warehouse("-transit", warehouse_type="Transit")
		available = self.add_sales_warehouse("-source", custom_aki_stock_state="Available")
		rows = [
			["company", "customer", "po_no", "items.item_code", "items.qty", "items.rate", "items.warehouse"],
			[self.company, customer.name, self.prefix + "-quarantine", item, 1, 100, quarantine],
			[self.company, customer.name, self.prefix + "-transit", item, 1, 100, transit],
			[self.company, customer.name, self.prefix + "-available", item, 1, 100, available],
			[self.company, customer.name, self.prefix + "-pending", item, 1, 100, None],
		]
		task = data_import.create_inline_import("Sales Order", submit_after_import=1)["name"]
		preview = data_import.preview_inline_import(
			task, self.attachment(self.workbook(rows), "invalid-sales-sources"), submit_after_import=1,
		)
		self.assertEqual(preview.sales_summary["eligible"], 2, preview.warnings)
		self.assertEqual(preview.sales_warehouses, [(4, available, "line"), (5, None, "pending")])
		self.assertEqual(
			[(w["row"], w["col"]) for w in preview.warnings if "available source warehouse" in w["message"]],
			[(2, 7), (3, 7)],
		)

	def test_order_preview_and_worker_use_the_same_canonical_values(self):
		model = f"MODEL-{self.prefix}"
		code = self.add_item(f"001-{self.prefix}", "Finished", internal_model=model)
		self.add_item(f"PART-{self.prefix}", "Component", internal_model=model, item_group="镜片")
		numeric_code = str(899_000_000_000 + int(self.prefix.rsplit("-", 1)[-1], 16))
		self.add_item(numeric_code, f"{self.prefix} numeric")
		rows = [
			["订单类型", "客户订单号", "产品代码", "内部机种", "型号", "items.qty"],
			[" SO ", "TEST-PO-1", code, model, "External model", 1],
			[None, None, None, model, None, 2],
			[None, None, int(numeric_code), "  ", "External model", 3],
			["Maintenance", "TEST-PO-2", code, None, None, 3],
		]
		url = self.attachment(self.order_workbook(rows), "orders")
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

	def test_order_worker_preserves_zero_and_differing_source_amounts(self):
		code = self.add_item(self.prefix, "Finished item")
		rows = [
			["order_type", "po_no", "items.item_code", "items.qty", "items.rate", "订单金额", "型号"],
			["Sales", "SOURCE-A", code, 5, 100, 0, "Old A"],
			["Sales", "SOURCE-B", code, 5, 100, 425, "Old B"],
		]
		url = self.attachment(self.order_workbook(rows), "source-values")
		task = data_import.create_inline_import("Sales Order")
		preview = data_import.preview_inline_import(task["name"], url)
		self.assertFalse([w for w in preview.warnings if w.get("type") != "info"])
		result, orders = self.run_worker(task["name"], preview.preview_revision)
		self.assertEqual(result["status"], "Success")
		lines = [order["items"][0] for order in orders]
		self.assertEqual([(r.custom_excel_model, r.custom_excel_order_amount) for r in lines], [("Old A", 0), ("Old B", 425)])
		self.assertEqual([r.qty * r.rate for r in lines], [500, 500])
		self.assertEqual([r.custom_aki_source_amount_status for r in lines], ["Provided", "Provided"])

	def test_source_amount_survives_draft_save_update_and_export(self):
		from frappe.model.meta import get_field_currency

		customer, code = self.draft_customer_and_item()
		warehouse = self.add_sales_warehouse("-available")
		headers = ["customer", "po_no", "items.item_code", "items.qty", "items.rate", "原表订单金额 (明细)", "items.warehouse"]
		numbers = [self.prefix + suffix for suffix in ("-zero", "-empty", "-value")]
		rows = [headers, *[[customer.name, no, code, 5, 100, value, warehouse]
			for no, value in zip(numbers, [0, None, 425], strict=True)]]
		url = self.attachment(self.workbook(rows), "source-amounts")
		task = data_import.create_inline_import("Sales Order")["name"]
		preview = data_import.preview_inline_import(task, url)
		self.assertFalse([w for w in preview.warnings if w.get("type") != "info"])
		result = self.write_drafts(task, preview.preview_revision)
		self.assertEqual(result["status"], "Success", data_import.get_inline_import_status(task)["failures"])
		orders = [frappe.get_doc("Sales Order", {"customer": customer.name, "po_no": no}) for no in numbers]
		lines = [order.items[0] for order in orders]
		self.assertEqual([(r.amount, r.custom_excel_order_amount, r.custom_aki_source_amount_status) for r in lines],
			[(500, 0, "Provided"), (500, 0, "Not Provided"), (500, 425, "Provided")])

		def export_source():
			rows = AKIDataImportExporter("Sales Order", export_fields={"Sales Order": ["po_no"],
				"items": ["custom_excel_order_amount"]}, export_filters={"name": ["in", [o.name for o in orders]]},
				export_data=True).get_csv_array()
			return dict(rows[1:])

		self.assertEqual(export_source(), dict(zip(numbers, [0, None, 425], strict=True)))
		# An older zero can only be verified from the original sheet. A blank update keeps that uncertainty.
		frappe.db.set_value("Sales Order Item", lines[0].name, "custom_aki_source_amount_status", "Unverified")
		self.assertIsNone(export_source()[numbers[0]])
		frappe.db.set_value("Sales Order", orders[0].name, "currency", "USD")
		self.assertEqual(get_field_currency(lines[0].meta.get_field("custom_excel_order_amount"), lines[0]), "USD")
		frappe.db.set_value("Sales Order", orders[0].name, "currency", orders[0].currency)
		for value, expected in (("   ", "Unverified"), (0, "Provided")):
			url = self.attachment(self.workbook([["name", "items.name", "原表型号 (明细)", "原表订单金额 (明细)"],
				[orders[0].name, lines[0].name, "M", value]]), "update-" + expected)
			importer = Importer("Sales Order", file_path=url, import_type="Update Existing Records")
			payload = importer.import_file.get_payloads_for_import()[0].doc
			row = payload["items"][0]
			self.assertEqual((row.custom_excel_model, row.custom_excel_order_amount, row.custom_aki_source_amount_status),
				("M", 0, expected))
			importer.process_doc(payload)
			self.assertEqual(frappe.db.get_value("Sales Order Item", lines[0].name, "custom_aki_source_amount_status"), expected)

	def test_legacy_sync_marks_only_the_matching_order_item(self):
		customer, code = self.draft_customer_and_item()
		second = self.add_item(self.prefix + "-second", "Second")
		frappe.db.set_value("Item", second, {"stock_uom": "Nos", "is_stock_item": 1, "is_sales_item": 1})
		warehouse = self.add_sales_warehouse("-available")
		url = self.attachment(self.workbook([["customer", "po_no", "items.item_code", "items.qty", "items.rate", "items.warehouse"],
			[customer.name, self.prefix, code, 1, 100, warehouse], [None, None, second, 2, 100, warehouse]]), "two-lines")
		task = data_import.create_inline_import("Sales Order")["name"]
		preview = data_import.preview_inline_import(task, url)
		self.assertEqual(self.write_drafts(task, preview.preview_revision)["status"], "Success")
		url = self.attachment(self.workbook([["客户订单号", "产品代码", "订单金额"], [None, None, None],
			[self.prefix, second, 0]]), "old-sync")
		for _ in range(2):
			self.assertEqual(data_import.sync_sales_order_excel(url)["updated"], 1)
		lines = frappe.get_doc("Sales Order", {"po_no": self.prefix}).items
		self.assertEqual([(r.item_code, r.custom_aki_source_amount_status, r.amount) for r in lines],
			[(code, "Not Provided", 100), (second, "Provided", 200)])
		self.assertEqual(lines[1].custom_excel_source_row, 3)

	def test_absent_or_skipped_amount_column_and_legacy_row_selection(self):
		from client_akivision.utils.sales_order_fields import set_source_amount_status

		code = self.add_item(self.prefix, "Finished item")
		for suffix, headings, cells, mapping in (
			("absent", [], [], {}), ("skipped", ["原表订单金额 (明细)"], [0], {"4": "Don't Import"}),
			("status", ["items.custom_aki_source_amount_status"], ["Provided"], {}),
		):
			url = self.attachment(self.order_workbook([["order_type", "po_no", "items.item_code", "items.qty", *headings],
				["Sales", self.prefix, code, 1, *cells]]), suffix)
			source = data_import._SalesExcelImportFile("Sales Order", url,
				frappe._dict(column_to_field_map=mapping), import_type="Insert New Records")
			doc = frappe.get_doc({"doctype": "Sales Order", **source.get_payloads_for_import()[0].doc})
			set_source_amount_status(doc)
			self.assertEqual(doc.items[0].custom_aki_source_amount_status, "Not Provided")
		with self.assertRaises(frappe.ValidationError):
			data_import._source_amount_supplied("n/a", 2)
		another = doc.append("items", {"item_code": code, "custom_excel_source_row": 7})
		self.assertIs(data_import._sales_order_excel_item(doc, {"产品代码": code}, 7), another)
		with self.assertRaises(frappe.ValidationError):
			data_import._sales_order_excel_item(doc, {"产品代码": code}, 8)

	def test_order_can_resolve_items_from_an_internal_model_column_without_item_codes(self):
		model = f"MODEL-{self.prefix}"
		code = self.add_item(f"A-{self.prefix}", "Finished", internal_model=model)
		url = self.attachment(self.order_workbook([
			["order_type", "po_no", "内部机种", "items.qty"],
			["SO", "MODEL-ONLY", model, 1],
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
		url = self.attachment(self.order_workbook([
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
		url = self.attachment(self.order_workbook([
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
		self.assertIn("item match in Excel row 3 has changed", messages)

	def test_explicit_code_disambiguates_model_while_an_invalid_order_type_blocks_its_order(self):
		model = f"MODEL-{self.prefix}"
		code = self.add_item(f"A-{self.prefix}", "First", internal_model=model)
		self.add_item(f"B-{self.prefix}", "Second", internal_model=model)
		url = self.attachment(self.order_workbook([
			["order_type", "po_no", "items.item_code", "Internal Model", "items.qty"],
			["SO", "TEST-DUPLICATE", code, model, 1],
			["Customer unknown type", "TEST-MISSING", code, f"Missing {self.prefix}", 1],
		]), "blocked")
		task = data_import.create_inline_import("Sales Order")
		preview = data_import.preview_inline_import(task["name"], url)
		warnings = [w for w in preview.warnings if w.get("type") != "info"]
		self.assertEqual({(w.get("row"), w.get("col")) for w in warnings}, {(3, 1)})
		self.assertEqual((preview.sales_summary["eligible"], preview.sales_summary["blocked"]), (1, 1))
		result, orders = self.run_worker(task["name"], preview.preview_revision, lambda _: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Partial Success")
		self.assertEqual([order.po_no for order in orders], ["TEST-DUPLICATE"])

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
			["订单类型", "客户订单号", "产品代码", "导入产品编码", "items.qty"],
			["SO", "TEST-REMAP", "旧编码", code, 1],
		]
		first = self.attachment(self.order_workbook(rows), "remap")
		second = self.attachment(self.order_workbook(rows), "replacement")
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
		url = self.attachment(self.order_workbook([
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
		self.assertIn("changed since the preview", status["failures"][0]["message"])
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
			self.assertEqual(enqueue.call_args.kwargs["job_id"], f"data_import||{task}")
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
		self.assertEqual(self.standard_status(task), {"status": "Partial Success", "total_records": 2, "success": 1, "failed": 1})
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
		self.assertEqual(self.standard_status(task), {"status": "Success", "total_records": 2, "success": 2, "failed": 0})
		completed = native_data_import.get_preview_from_template(task, file)
		self.assertEqual([(log["success"], json.loads(log["row_indexes"])) for log in completed.import_log], [(1, [2]), (1, [3])])
		with self.assertRaisesRegex(frappe.ValidationError, "no failed documents"):
			native_data_import.download_errored_template(task)

	def test_empty_item_code_with_detail_values_blocks_padded_and_empty_cells(self):
		task = data_import.create_inline_import("Sales Order")["name"]
		file = self.orders([["SO", "MISSING", "  ", 1], [None, None, None, 2]], "blanks")
		preview = data_import.preview_inline_import(task, file)
		warnings = [warning for warning in preview.warnings if warning.get("type") != "info"]
		self.assertEqual({warning["row"] for warning in warnings}, {2, 3})
		with patch.object(frappe, "enqueue") as enqueue:
			with self.assertRaisesRegex(frappe.ValidationError, "Enter an internal model or a product code"):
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
		self.assertEqual(self.standard_status(task), {"status": "Success", "total_records": 1, "success": 1, "failed": 0})

	def test_delivery_note_resolves_short_models_in_the_product_code_column(self):
		customer = self.add_customer()
		model = f"MODEL-{self.prefix}"
		finished = self.add_item(f"FG-{self.prefix}", "Finished product", internal_model=f"\u3000{model}\t")
		component = self.add_item(f"PART-{self.prefix}", "Component", internal_model=model, item_group="镜片")
		self.add_item(f"DISABLED-{self.prefix}", "Disabled product", internal_model=model, disabled=1)
		preferred = self.add_item(f"OTHER-{self.prefix}", "Other product", internal_model=component)
		file = self.attachment(self.workbook([
			["customer", "送货单号", "产品代码", "数量"],
			[customer.name, "DN-1", model, 2],
			[None, "DN-1", component, 3],
		]), "delivery-model")
		task = data_import.create_inline_import("Delivery Note")["name"]
		preview = data_import.preview_inline_import(task, file)
		self.assertEqual(preview.delivery_note_summary, {"document_count": 1, "item_count": 2})
		self.assertEqual([row[3] for row in preview.data], [finished, preferred])
		native_preview = native_data_import.get_preview_from_template(task, import_file=file)
		self.assertEqual(native_preview.preview_revision, preview.preview_revision)
		self.assertEqual([row[3] for row in native_preview.data], [finished, preferred])
		with patch.object(frappe, "enqueue") as enqueue:
			self.assertTrue(data_import.start_inline_import(task, preview.preview_revision)["queued"])
			enqueue.assert_called_once()
		result, notes = self.run_worker(task, preview.preview_revision)
		self.assertEqual(result["status"], "Success")
		self.assertEqual([(item.item_code, item.qty) for item in notes[0]["items"]], [(finished, 2), (preferred, 3)])

	def test_delivery_note_prefers_finished_models_and_falls_back_using_database_collation(self):
		customer = self.add_customer()
		item_id = self.add_item(f"Réf-ID-{self.prefix}", "First component", item_group="镜片")
		item_code = self.add_item(f"CODE-{self.prefix}", "Second component", item_group="镜片")
		frappe.db.set_value("Item", item_code, "item_code", f"Réf-Code-{self.prefix}")
		item_label = self.add_item(f"LABEL-{self.prefix}", f"Réf-Name-{self.prefix}", item_group="镜片")
		inputs = [f"Ref-{field}-{self.prefix}" for field in ("ID", "Code", "Name")]
		items = [item_id, item_code, item_label]
		preferred = []
		for index, (field, value, item) in enumerate(zip(("name", "item_code", "item_name"), inputs, items, strict=True)):
			if frappe.db.get_value("Item", {field: value}, "name") != item:
				self.skipTest("This lookup requires an accent-insensitive Item collation")
			preferred.append(self.add_item(f"FG-{index}-{self.prefix}", "Finished product", internal_model=value))
		rows = [[customer.name, "DN-1", value, 1] for value in inputs]
		url = self.attachment(self.workbook([
			["customer", "送货单号", "产品代码", "数量"], *rows,
		]), "delivery-accent-collision")
		task = data_import.create_inline_import("Delivery Note")["name"]
		preview = data_import.preview_inline_import(task, url)
		self.assertTrue(preview.preview_revision)
		self.assertEqual([row[3] for row in preview.data], preferred)
		result, notes = self.run_worker(task, preview.preview_revision, lambda note: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Success")
		self.assertEqual([row.item_code for row in notes[0]["items"]], preferred)
		for code in preferred:
			frappe.db.set_value("Item", code, "disabled", 1)
		fallback = data_import.preview_inline_import(data_import.create_inline_import("Delivery Note")["name"], url)
		self.assertEqual([row[3] for row in fallback.data], items)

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
			self.assertEqual([(warning["row"], warning["col"]) for warning in warnings], [(2, 3), (3, 3), (4, 3)])
			self.assertIn("Several finished goods", warnings[0]["message"])
			self.assertTrue(all("No enabled item" in w["message"] for w in warnings[1:]))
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
		self.assertIn("item match in Excel row 3 has changed", status["failures"][0]["message"])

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
		saved_task.save(ignore_permissions=True)
		self.assertEqual(json.loads(saved_task.template_options)[data_import.SALES_PREVIEW_KEY], revision)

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
		self.assertEqual(preview.sales_summary["eligible"], 1)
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
		result, notes = self.run_worker(task, preview.preview_revision)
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
		native_data_import.download_errored_template(task)
		data, reasons = load_workbook(BytesIO(frappe.response.filecontent)).worksheets
		self.assertEqual([row[1] for row in list(data.values)[1:]], [code, other_code])
		self.assertEqual(reasons.cell(2, 5).value, "Warehouse validation failed.")
		self.run_worker(task, preview.preview_revision, lambda note: frappe._dict(name=self.prefix))
		self.assertEqual(data_import.get_inline_import_status(task)["failures"], [])
		with self.assertRaisesRegex(frappe.ValidationError, "no failed documents"):
			native_data_import.download_errored_template(task)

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
		self.assertEqual(preview.sales_summary["eligible"], 1)
		warnings = [warning for warning in preview.warnings if warning.get("type") != "info"]
		self.assertEqual(len(warnings), 1)
		self.assertEqual((warnings[0]["row"], warnings[0]["col"]), (3, 2))
		self.assertEqual(
			warnings[0]["message"],
			"Row 3, column 2 contains only a time (00:00:00). Enter a full date (yyyy-mm-dd).",
		)
		with patch.object(frappe, "enqueue") as enqueue:
			self.assertTrue(data_import.start_inline_import(task)["queued"])
			enqueue.assert_called_once()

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
				self.assertEqual(preview.sales_summary["eligible"], len(values) - len(warning_rows))
				self.assertNotIn("%H", preview.columns[2].get("date_format") or "")
				warnings = [warning for warning in preview.warnings if warning.get("type") != "info"]
				self.assertEqual([(warning["row"], warning["col"]) for warning in warnings], [
					(row_number, 2) for row_number in warning_rows
				])
				with patch.object(frappe, "enqueue") as enqueue:
					if label == "mixed":
						self.assertTrue(data_import.start_inline_import(task)["queued"])
						enqueue.assert_called_once()
					else:
						with self.assertRaisesRegex(frappe.ValidationError, "Enter a full date"):
							data_import.start_inline_import(task)
						enqueue.assert_not_called()
				result, notes = self.run_worker(task, preview.preview_revision, lambda _: frappe._dict(name=self.prefix))
				self.assertEqual(result["status"], "Partial Success" if label == "mixed" else "Error")
				self.assertEqual(len(notes), len(values) - len(warning_rows))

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

	def test_sales_files_import_whole_documents_and_round_trip_only_the_failed_document(self):
		from frappe.core.doctype.data_import.data_import import download_errored_template

		company, currency = frappe.db.get_value("Company", {}, ["name", "default_currency"])
		customer = self.add_customer("-real-orders")
		frappe.db.set_value("Customer", customer.name, {
			"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
			"territory": frappe.db.get_value("Territory", {"is_group": 0}), "customer_type": "Company",
		})
		codes = []
		for letter in "ABC":
			code = self.add_item(f"{self.prefix}-{letter}", f"Label {letter}", internal_model=f"M-{self.prefix}-{letter}")
			frappe.db.set_value("Item", code, {"stock_uom": "Nos", "is_stock_item": 0, "is_sales_item": 1})
			codes.append(code)
		for doctype, native in (("Sales Order", False), ("Sales Order", True), ("Delivery Note", False), ("Delivery Note", True)):
			with self.subTest(doctype=doctype, native=native):
				is_order = doctype == "Sales Order"
				number_field = "po_no" if is_order else "custom_excel_delivery_no"
				date_field = "transaction_date" if is_order else "posting_date"
				headers = ["company", "customer", date_field, "currency", "conversion_rate", "产品代码（明细）",
					"数量", "items.rate", "items.uom", number_field]
				rows = [headers]
				offset = 10 if native else 0  # Both entry points write real drafts.
				for number, model in [(7, codes[0]), (8, codes[0]), (7, "unknown-" + self.prefix), (9, codes[2]), (7, codes[2])]:
					rows.append([company, customer.name, date(2026, 11, 30), currency, 1, model, 1, 10, "Nos", number + offset])
				tag = doctype.replace(" ", "-") + str(native)
				url = self.attachment(self.workbook(rows, formats={f"J{r}": "0000" for r in range(2, 7)}), tag)

				def preview_file(file):
					if native:
						task = frappe.get_doc({"doctype": "Data Import", "reference_doctype": doctype,
							"import_type": "Insert New Records", "mute_emails": 1}).insert()
						task.import_file = file
						task.save()
						return task.name, native_data_import.get_preview_from_template(task.name, file)
					name = data_import.create_inline_import(doctype)["name"]
					return name, data_import.preview_inline_import(name, file)

				name, preview = preview_file(url)
				self.assertEqual(preview.sales_summary, {"total": 3, "eligible": 2, "blocked": 1, "successful": 0})
				with patch.object(frappe, "enqueue") as enqueue:
					if native:
						self.assertTrue(native_data_import.form_start_import(name))
					else:
						self.assertTrue(data_import.start_inline_import(name, preview.preview_revision)["queued"])
					self.assertEqual(enqueue.call_args.kwargs["sales_preview_revision"], preview.preview_revision)
				for after_save in (False, True):
					if after_save:
						with patch.object(frappe.db, "commit"):
							result = data_import.run_inline_import(name, preview.preview_revision)
						self.assertEqual(result["status"], "Partial Success", data_import.get_inline_import_status(name))
						logs = frappe.get_all("Data Import Log", {"data_import": name, "success": 1}, pluck="docname")
						self.assertEqual(sorted(frappe.db.get_value(doctype, key, number_field) for key in logs), [f"{n + offset:04}" for n in (8, 9)])
					download_errored_template(name)
					book = load_workbook(BytesIO(frappe.response["filecontent"]))
					self.assertEqual(len(book.worksheets), 2)
					sheet, reasons = book.worksheets
					self.assertEqual(list(sheet.values), [tuple(headers), *(tuple(rows[i][:2]) + (sheet.cell(2, 3).value,) + tuple(rows[i][3:]) for i in (1, 3, 5))])
					self.assertEqual([sheet.cell(r, 10).number_format for r in range(2, 5)], ["0000"] * 3)
					self.assertEqual(reasons.cell(2, 2).value, 4)
					self.assertEqual(reasons.cell(2, 3).value, headers[5])
					self.assertEqual(reasons.cell(2, 4).value, rows[3][5])
				sheet.cell(3, 6).value = f"M-{self.prefix}-B"
				book.active = 1  # Users can save the correction file while viewing its reasons.
				corrected = BytesIO()
				book.save(corrected)
				retry, valid = preview_file(self.attachment(corrected.getvalue(), tag + "-fixed"))
				self.assertEqual(valid.sales_summary, {"total": 1, "eligible": 1, "blocked": 0, "successful": 0})
				with patch.object(frappe.db, "commit"):
					final = data_import.run_inline_import(retry, valid.preview_revision)
				self.assertEqual(final["status"], "Success", data_import.get_inline_import_status(retry))
				saved = frappe.get_doc(doctype, frappe.db.get_value("Data Import Log", {"data_import": retry, "success": 1}, "docname"))
				self.assertEqual(saved.get(number_field), f"{7 + offset:04}")
				self.assertEqual([item.item_code for item in saved.get("items")], codes)
				self.assertEqual(saved.docstatus, 0)
				with self.assertRaisesRegex(frappe.ValidationError, "no failed documents"):
					download_errored_template(retry)

	def test_sales_item_name_breaks_only_model_ties_and_explicit_code_conflicts_are_blocked(self):
		customer = self.add_customer()
		model = self.prefix + "-shared"
		first = self.add_item(self.prefix + "-A", self.prefix + " A", internal_model=model)
		second = self.add_item(self.prefix + "-B", self.prefix + " B", internal_model=model)
		unique = self.add_item(self.prefix + "-C", self.prefix + " C", internal_model=self.prefix)
		for doctype, number_col in (("Sales Order", "po_no"), ("Delivery Note", "送货单号")):
			name = data_import.create_inline_import(doctype)["name"]
			rows = [["customer", number_col, "产品代码", "内部机种（明细）", "物料名称", "数量"],
				[customer.name, "A", model, None, self.prefix + " B", 1],
				[customer.name, "B", unique, model, None, 1],
				[customer.name, "C", self.prefix, None, "Customer abbreviation", 1],
				[customer.name, "D", first, model, "Customer abbreviation", 1],
				[customer.name, "E", model, None, "Unknown name", 1]]
			preview = data_import.preview_inline_import(name, self.attachment(self.workbook(rows), doctype + "-ties"))
			self.assertEqual(preview.sales_summary["eligible"], 3)
			self.assertEqual([row[3] for row in preview.data], [second, unique, unique, first, model])
			self.assertEqual([(w["row"], w["col"]) for w in preview.warnings], [(3, 4), (6, 3)])
			frappe.db.set_value("Item", second, "item_name", self.prefix + " A")
			changed = data_import.preview_inline_import(name, frappe.db.get_value("Data Import", name, "import_file"))
			self.assertEqual(changed.sales_summary["eligible"], 2)
			frappe.db.set_value("Item", second, "item_name", self.prefix + " B")

	def test_all_reasons_export_with_noncontiguous_rows_and_manual_mapping(self):
		customer = self.add_customer()
		code = self.add_item(self.prefix + "-A", self.prefix)
		name = data_import.create_inline_import("Sales Order")["name"]
		headers = ["customer", "po_no", "source sku", "items.qty"]
		rows = [[customer.name, "bad", f"=missing{i}", 1] for i in range(25)]
		rows.insert(3, [customer.name, "ok", code, 1])
		original = load_workbook(BytesIO(self.workbook([headers, *rows])))
		for cell in original.active["C"]:
			if cell.data_type == "f":
				cell.data_type = "s"
		content = BytesIO()
		original.save(content)
		url = self.attachment(content.getvalue(), "many-errors")
		data_import.preview_inline_import(name, url)
		preview = data_import.update_inline_import_template_options(name, {"column_to_field_map": {"2": "items.item_code"}})
		self.assertEqual(preview.sales_summary["eligible"], 1)
		native_data_import.download_errored_template(name)
		book = load_workbook(BytesIO(frappe.response["filecontent"]))
		sheet, reasons = book.worksheets
		self.assertEqual((sheet.max_row, reasons.max_row), (26, 26))
		self.assertEqual((sheet["C2"].data_type, reasons["D2"].data_type), ("s", "s"))
		self.assertEqual((sheet["C2"].value, reasons["D2"].value), ("=missing0", "=missing0"))
		self.assertEqual((len(preview.warnings), preview.sales_issue_count), (20, 25))
		self.assertEqual([reasons.cell(i, 2).value for i in range(2, 27)], [i for i in range(2, 28) if i != 5])
		for row in range(2, 27):
			sheet.cell(row, 3).value = code
		out = BytesIO()
		book.save(out)
		retry = data_import.create_inline_import("Sales Order")["name"]
		valid = data_import.preview_inline_import(retry, self.attachment(out.getvalue(), "remapped"))
		self.assertEqual(valid.sales_summary["eligible"], 1)

	def test_approved_groups_stay_frozen_when_items_change_before_the_worker(self):
		customer = self.add_customer()
		good = self.add_item(self.prefix + "-ok", "Ready")
		drift = self.add_item(self.prefix + "-drift", "Drift", internal_model=self.prefix + "-model")
		url = self.attachment(self.workbook([
			["customer", "po_no", "items.item_code", "items.qty"],
			[customer.name, "ok", good, 1], [customer.name, "changed", self.prefix + "-model", 1],
			[customer.name, "blocked", self.prefix + "-missing", 1],
		]), "changes")
		name = data_import.create_inline_import("Sales Order")["name"]
		preview = data_import.preview_inline_import(name, url)
		self.assertEqual(preview.sales_summary["eligible"], 2)
		frappe.db.set_value("Item", drift, "custom_internal_model", self.prefix + "-missing")
		self.add_item(self.prefix + "-new", "Other", internal_model=self.prefix + "-model")
		with patch.object(frappe, "enqueue") as enqueue:
			self.assertTrue(data_import.start_inline_import(name, preview.preview_revision)["queued"])
			enqueue.assert_called_once()
		result, docs = self.run_worker(name, preview.preview_revision, lambda _: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Partial Success")
		self.assertEqual([doc.po_no for doc in docs], ["ok"])
		native_data_import.download_errored_template(name)
		data, reasons = load_workbook(BytesIO(frappe.response.filecontent)).worksheets
		self.assertEqual([r[1] for r in list(data.values)[1:]], ["changed", "blocked"])
		self.assertEqual({r[0] for r in list(reasons.values)[1:]}, {"changed", "blocked"})
		# A task approved by the previous grouped importer keeps its original material choices on refresh.
		task = frappe.get_doc("Data Import", name)
		options = frappe.parse_json(task.template_options)
		options[data_import.sales_batch.BATCH].pop("checks_version")
		task.db_set("template_options", json.dumps(options))
		retry = data_import.preview_inline_import(name, url)
		self.assertEqual(retry.sales_summary, {"total": 3, "eligible": 0, "blocked": 2, "successful": 1})

	def test_sales_order_groups_use_customer_and_company_and_block_only_ambiguous_scopes(self):
		frappe.db.set_single_value("Selling Settings", "allow_against_multiple_purchase_orders", 0)
		first, second = self.add_customer("-1"), self.add_customer("-2")
		code = self.add_item(self.prefix + "-ok", "Ready")
		companies = []
		for suffix in "AB":
			value = self.prefix + suffix
			frappe.get_doc({"doctype": "Company", "name": value, "company_name": value}).db_insert()
			companies.append(value)
		a, b = companies
		rows = [["company", "customer", "po_no", "items.item_code", "items.qty"],
			[a, first.name, "shared", code, 1], [a, second.name, "shared", code, 1],
			[b, first.name, "shared", code, 1], [a, first.custom_customer_code, "shared", code, 2],
			[a, second.name, "other", code, 2]]
		name = data_import.create_inline_import("Sales Order")["name"]
		preview = data_import.preview_inline_import(name, self.attachment(self.workbook(rows), "scopes"))
		self.assertEqual(preview.sales_summary["eligible"], 2)
		self.assertEqual([w["row"] for w in preview.warnings if "disallow splitting" in w["message"]], [2, 4])
		preview = data_import.preview_inline_import(name, self.attachment(self.workbook([
			*rows, [a, None, "shared", code, 1],
		]), "ambiguous"))
		self.assertEqual(preview.sales_summary["eligible"], 1)
		result, docs = self.run_worker(name, preview.preview_revision, lambda _: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Partial Success")
		self.assertEqual([(doc.company, doc.customer, doc.po_no) for doc in docs], [(a, second.name, "other")])

	def test_item_name_conflicts_and_fallback_are_independent_of_column_order(self):
		customer = self.add_customer()
		model = self.prefix + "-model"
		first, second = [self.add_item(self.prefix + code, label, internal_model=model)
			for code, label in (("-1", "Name A"), ("-2", "Name B"))]
		for reverse in (False, True):
			def names(material, goods):
				return [goods, material] if reverse else [material, goods]

			rows = [
				["customer", "po_no", "产品代码", "数量", *names("物料名称", "货物名称")],
				[customer.name, "conflict", model, 1, *names("Name B", "Name A")],
				[customer.name, "canonical", model, 2, *names("Name B", "Customer description")],
				[customer.name, "legacy", model, 3, *names(None, "Name A")],
				[customer.name, "unknown", model, 4, *names("Unknown", "Name A")],
				[customer.name, "conflict", first, 5, *names(None, None)],
			]
			task = data_import.create_inline_import("Sales Order")["name"]
			preview = data_import.preview_inline_import(task, self.attachment(self.workbook(rows), f"names-{reverse}"))
			self.assertEqual((preview.sales_summary["eligible"], preview.sales_summary["blocked"]), (2, 2))
			self.assertTrue(any(w["row"] == 2 and "different finished goods" in w["message"] for w in preview.warnings))
			result, orders = self.run_worker(task, preview.preview_revision, lambda _: frappe._dict(name=self.prefix))
			self.assertEqual(result["status"], "Partial Success")
			self.assertEqual([(d.po_no, d["items"][0].item_code) for d in orders], [("canonical", second), ("legacy", first)])
			native_data_import.download_errored_template(task)
			sheet = load_workbook(BytesIO(frappe.response.filecontent)).worksheets[0]
			self.assertEqual(list(sheet.values)[1:], [tuple(rows[i]) for i in (1, 4, 5)])

	def test_conflicting_customer_fields_hold_each_possible_order_until_correction(self):
		frappe.db.set_single_value("Selling Settings", "allow_against_multiple_purchase_orders", 1)
		a, b, c = [self.add_customer(suffix) for suffix in ("-A", "-B", "-C")]
		other_company = self.prefix + "-company"
		frappe.get_doc({"doctype": "Company", "name": other_company, "company_name": other_company}).db_insert()
		code = self.add_item(self.prefix, "Item")
		rows = [
			["company", "customer", "客户代码", "po_no", "产品代码", "数量"],
			[self.company, a.name, None, "shared", code, 1],
			[self.company, b.name, None, "shared", code, 2],
			[self.company, c.name, None, "shared", code, 3],
			[other_company, b.name, None, "shared", code, 4],
			[self.company, b.name, None, "other", code, 5],
			[self.company, a.name, b.custom_customer_code, "shared", code, 6],
			[None, None, None, None, code, 7],
		]
		task = data_import.create_inline_import("Sales Order")["name"]
		preview = data_import.preview_inline_import(task, self.attachment(self.workbook(rows), "parties"))
		self.assertEqual((preview.sales_summary["eligible"], preview.sales_summary["blocked"]), (2, 3))
		split = next(review for review in preview.sales_reviews if review["row"] == 5)
		preview = data_import.confirm_sales_import_review(task, preview.review_revision, split["id"])
		self.assertEqual(preview.sales_summary, {"total": 5, "eligible": 3, "blocked": 2, "successful": 0})
		result, orders = self.run_worker(task, preview.preview_revision, lambda _: frappe._dict(name=self.prefix))
		self.assertEqual(result["status"], "Partial Success")
		self.assertEqual([(d.company, d.customer, d.po_no) for d in orders], [
			(self.company, c.name, "shared"), (other_company, b.name, "shared"), (self.company, b.name, "other"),
		])
		native_data_import.download_errored_template(task)
		book = load_workbook(BytesIO(frappe.response.filecontent))
		sheet, reasons = book.worksheets
		self.assertEqual(list(sheet.values), [tuple(rows[i]) for i in (0, 1, 2, 6, 7)])
		self.assertTrue(any(r[1:4] == (7, "客户代码", b.custom_customer_code) for r in list(reasons.values)[1:]))
		sheet.cell(4, 2, b.name)
		corrected = BytesIO()
		book.save(corrected)
		retry = data_import.create_inline_import("Sales Order")["name"]
		valid = data_import.preview_inline_import(retry, self.attachment(corrected.getvalue(), "fixed-parties"))
		self.assertEqual(valid.sales_summary["eligible"], 2)
		_, fixed = self.run_worker(retry, valid.preview_revision, lambda _: frappe._dict(name=self.prefix))
		self.assertEqual([(d.customer, [r.qty for r in d["items"]]) for d in fixed], [(a.name, [1]), (b.name, [2, 6, 7])])
		# Two different headings can also map to the same native customer field.
		rows[0][2] = "客户名称"
		rows[6][2] = b.name
		task = data_import.create_inline_import("Sales Order")["name"]
		preview = data_import.preview_inline_import(task, self.attachment(self.workbook(rows), "customer-alias"))
		self.assertEqual((preview.sales_summary["eligible"], preview.sales_summary["blocked"]), (2, 3))

	def test_company_must_be_unique_for_numbered_and_unnumbered_sales_documents(self):
		customer = self.add_customer()
		code = self.add_item(self.prefix, "Item")
		other = self.prefix + "-company"
		frappe.get_doc({"doctype": "Company", "name": other, "company_name": other}).db_insert()
		for doctype, number in (("Sales Order", "po_no"), ("Delivery Note", "送货单号")):
			rows = [["company", "customer", number, "产品代码", "数量"],
				[None, customer.name, "missing", code, 1], [other, customer.name, "given", code, 2],
				[None, customer.name, None, code, 3]]
			file = self.attachment(self.workbook(rows), "company-" + doctype)
			task = data_import.create_inline_import(doctype)["name"]
			with patch.dict(frappe.local.new_doc_templates[doctype], company=None):
				preview = data_import.preview_inline_import(task, file)
				preview = data_import.confirm_sales_import_review(task, preview.review_revision, preview.sales_reviews[0]["id"])
				self.assertEqual((preview.sales_summary["eligible"], preview.sales_summary["blocked"]), (1, 2))
				self.assertEqual([(w["row"], w["col"]) for w in preview.warnings], [(2, 1), (4, 1)])
				result, saved = self.run_worker(task, preview.preview_revision, lambda _: frappe._dict(name=self.prefix))
				self.assertEqual(result["status"], "Partial Success")
				self.assertEqual([d.company for d in saved], [other])
			task = data_import.create_inline_import(doctype)["name"]
			preview = data_import.preview_inline_import(task, file)
			preview = data_import.confirm_sales_import_review(task, preview.review_revision, preview.sales_reviews[0]["id"])
			self.assertEqual(preview.sales_summary["eligible"], 3)
			_, saved = self.run_worker(task, preview.preview_revision, lambda _: frappe._dict(name=self.prefix))
			self.assertEqual([d.company for d in saved], [self.company, other, self.company])

	def test_single_company_lookup_respects_permissions_and_rechecks_an_inferred_company(self):
		other = self.prefix + "-company"
		frappe.get_doc({"doctype": "Company", "name": other, "company_name": other}).db_insert()
		user = frappe.get_doc({
			"doctype": "User", "email": self.prefix.lower() + "@example.invalid", "first_name": "Sales import QA",
			"user_type": "System User", "send_welcome_email": 0, "roles": [{"role": "Sales User"}],
		}).insert()
		self.addCleanup(frappe.clear_cache, user=user.name)
		self.addCleanup(frappe.set_user, "Administrator")
		payload = frappe._dict(uses_only_company=True, doc=frappe._dict(company=self.company), party_inputs=[], rows=[])
		for company in (self.company, other):
			frappe.set_user("Administrator")
			frappe.get_doc({
				"doctype": "User Permission", "user": user.name, "allow": "Company", "for_value": company,
				"apply_to_all_doctypes": 1, "hide_descendants": 1,
			}).insert()
			frappe.set_user(user.name)
			if company == self.company:
				self.assertEqual(data_import.sales_batch._only_available_company(), company)
				data_import.sales_batch._check_locked_matches("Sales Order", payload)
			else:
				self.assertIsNone(data_import.sales_batch._only_available_company())
				with self.assertRaises(frappe.ValidationError):
					data_import.sales_batch._check_locked_matches("Sales Order", payload)

	def test_quantity_columns_are_compared_per_item_and_manual_exclusions_are_respected(self):
		customer = self.add_customer()
		code = self.add_item(self.prefix, "Item")
		other_code = self.add_item(self.prefix + "-line", "Another item")
		for doctype, number in (("Sales Order", "po_no"), ("Delivery Note", "送货单号")):
			for first in ("items.qty", "数量"):
				rows = [["customer", number, "产品代码", first, "数量"],
					[customer.name, "conflict", code, 2, 20], [customer.name, "blank", code, None, None],
					[customer.name, "equal", code, "2.00", 2], [customer.name, "right", code, None, 3],
					[customer.name, "left", code, 4, None], [customer.name, "conflict", other_code, 5, 5]]
				task = data_import.create_inline_import(doctype)["name"]
				preview = data_import.preview_inline_import(task, self.attachment(self.workbook(rows), doctype + first))
				self.assertEqual((preview.sales_summary["eligible"], preview.sales_summary["blocked"]), (3, 2))
				self.assertEqual([(w["row"], w["col"]) for w in preview.warnings], [(2, 5), (3, 4)], preview.warnings)
				native_data_import.download_errored_template(task)
				data, reasons = load_workbook(BytesIO(frappe.response.filecontent)).worksheets
				self.assertEqual(list(data.values), [tuple(rows[i]) for i in (0, 1, 2, 6)])
				self.assertEqual([r[1:4] for r in list(reasons.values)[1:]], [(2, "数量", 20), (3, first, None)])
				_, saved = self.run_worker(task, preview.preview_revision, lambda _: frappe._dict(name=self.prefix))
				self.assertEqual([d["items"][0].qty for d in saved], [2, 3, 4])
				fresh = data_import.create_inline_import(doctype)["name"]
				data_import.preview_inline_import(fresh, frappe.db.get_value("Data Import", task, "import_file"))
				mapped = data_import.update_inline_import_template_options(fresh, {"column_to_field_map": {"4": "Don't Import"}})
				self.assertEqual({w["row"] for w in mapped.warnings}, {3, 5})
			task = data_import.create_inline_import(doctype)["name"]
			url = self.attachment(self.workbook([["customer", number, "产品代码"], [customer.name, "no-qty", code]]), doctype + "-no-qty")
			preview = data_import.preview_inline_import(task, url)
			self.assertEqual(preview.sales_summary["eligible"], 0)
			self.assertTrue(any("quantity column" in w["message"] for w in preview.warnings))

	def test_console_sales_import_reuses_the_reader_for_the_local_file(self):
		customer = self.add_customer()
		code = self.add_item(self.prefix, "Item")
		rows = [["customer", "items.item_code", "items.qty"], [customer.name, code, 3]]
		files = {".xlsx": self.workbook(rows), ".csv": f"customer,items.item_code,items.qty\n{customer.name},{code},3\n".encode()}
		for doctype in ("Sales Order", "Delivery Note"):
			for suffix, content in files.items():
				with (
					NamedTemporaryFile(suffix=suffix) as file,
					patch.object(Importer, "process_doc", autospec=True, return_value=frappe._dict(name=self.prefix)) as save,
					patch.object(Importer, "print_import_log", autospec=True) as report,
					patch.object(data_import.sales_batch, "update_progress_bar"),
					patch.object(frappe.db, "commit"),
				):
					file.write(content)
					file.flush()
					native_data_import.import_file(doctype, file.name, "Insert", console=True)
					importer, doc = save.call_args.args
					self.assertTrue(importer.console)
					self.assertEqual(importer.data_import.payload_count, 1)
					self.assertEqual(doc["items"][0].qty, 3)
					self.assertEqual([(log.success, log.row_indexes) for log in report.call_args.args[1]], [(True, [2])])

	def test_console_failure_report_keeps_the_source_rows_and_allows_the_next_order(self):
		customer = self.add_customer()
		code = self.add_item(self.prefix, "Item")
		rows = [["customer", "po_no", "items.item_code", "items.qty"],
			[customer.name, "fail", code, 1], [None, None, code, 2], [customer.name, "pass", code, 3]]
		with (
			NamedTemporaryFile(suffix=".xlsx") as file,
			patch.object(Importer, "process_doc", side_effect=[frappe.ValidationError("Invalid item quantity"), frappe._dict(name=self.prefix)]),
			patch.object(Importer, "print_import_log", autospec=True) as report,
			patch.object(data_import.sales_batch, "update_progress_bar"),
			patch.object(frappe.db, "commit") as commit,
			patch.object(frappe.db, "rollback") as rollback,
		):
			file.write(self.workbook(rows))
			file.flush()
			native_data_import.import_file("Sales Order", file.name, "Insert", console=True)
			logs = report.call_args.args[1]
			self.assertEqual([(log.success, log.row_indexes) for log in logs], [(False, [2, 3]), (True, [4])])
			self.assertIn("Invalid item quantity", logs[0].exception)
			rollback.assert_called_once()
			commit.assert_called_once()

	def test_legacy_successful_order_keeps_its_original_row_groups(self):
		from frappe.core.doctype.data_import.importer import create_import_log

		item = self.add_item(self.prefix + "-legacy", "Legacy")
		customer = self.add_customer()
		wh = self.add_sales_warehouse("-old")
		url = self.attachment(
			self.workbook(
				[
					["company", "customer", "po_no", "items.item_code", "items.qty", "items.warehouse"],
					[self.company, customer.name, "same", item, 1, wh],
					[self.company, customer.name, "same", item, 2, wh],
				]
			),
			"old-partial",
		)
		frappe.db.set_single_value("Selling Settings", "allow_against_multiple_purchase_orders", 1)
		name = data_import.create_inline_import("Sales Order")["name"]
		task = frappe.get_doc("Data Import", name)
		task.import_file = url
		options = {"column_to_field_map": data_import._source_column_map("Sales Order", url)}
		task.template_options = json.dumps(options)
		legacy = data_import._prepare_sales_import(task)
		self.assertEqual(len(legacy.payloads), 2)
		options[data_import.SALES_PREVIEW_KEY] = legacy.revision
		task.db_set(
			{"template_options": json.dumps(options), "import_file": url, "status": "Partial Success"}
		)
		create_import_log(name, 0, {"success": True, "docname": self.prefix, "row_indexes": [2]})
		frappe.get_doc(
			{
				"doctype": "Sales Order",
				"name": self.prefix,
				"company": self.company,
				"customer": customer.name,
				"po_no": "same",
			}
		).db_insert()
		preview = data_import.preview_inline_import(name, url)
		(review,) = preview.sales_reviews
		self.assertEqual((review["kind"], review["row"]), ("split_order", 3))
		preview = data_import.confirm_sales_import_review(name, preview.review_revision, review["id"])
		self.assertEqual(preview.sales_summary, {"total": 2, "eligible": 1, "blocked": 0, "successful": 1})
		with patch.object(frappe, "enqueue"):
			self.assertTrue(data_import.start_inline_import(name, preview.preview_revision)["queued"])
		result, docs = self.run_worker(
			name, preview.preview_revision, lambda _: frappe._dict(name=self.prefix)
		)
		self.assertEqual(result["status"], "Success")
		self.assertEqual([[row.qty for row in doc.get("items")] for doc in docs], [[2]])

	def test_legacy_partial_import_keeps_approved_material_and_warehouse(self):
		from frappe.core.doctype.data_import.importer import create_import_log

		customer, exact = self.draft_customer_and_item()
		model_match = self.add_item(self.prefix + "-model", "Other finished good", internal_model=exact)
		unchanged = self.add_item(self.prefix + "-fixed", "Unambiguous")
		frappe.db.set_value("Item", unchanged, {"stock_uom": "Nos", "is_stock_item": 1, "is_sales_item": 1})
		frappe.db.set_value("Item", model_match, "stock_uom", "Nos")
		warehouses = [self.add_sales_warehouse("-" + suffix) for suffix in ("one", "two")]
		for dt, field in (("Sales Order", "po_no"), ("Delivery Note", "custom_excel_delivery_no")):
			rows = [
				["company", "customer", field, "items.item_code", "items.qty", "items.warehouse"],
				[self.company, customer.name, "done", unchanged, 1, warehouses[0]],
				[self.company, customer.name, "material", exact, 1, warehouses[0]],
				[self.company, customer.name, "warehouse", unchanged, 1],
				[self.company, customer.name, "ready", unchanged, 2, warehouses[0]],
			]
			url = self.attachment(self.workbook(rows), dt + "-legacy-choices")
			task = frappe.get_doc("Data Import", data_import.create_inline_import(dt)["name"])
			options = {"column_to_field_map": data_import._source_column_map(dt, url)}
			task.update({"import_file": url, "template_options": json.dumps(options)})
			old = data_import._prepare_sales_import(task)
			self.assertTrue(old.revision, old.warnings)
			self.assertEqual(old.payloads[1].doc.get("items")[0].item_code, exact)
			original = old.payloads[2].doc.get("items")[0].warehouse
			new = next(wh for wh in warehouses if wh != original)
			default = frappe.get_doc(
				{
					"doctype": "Item Default",
					"parent": unchanged,
					"parenttype": "Item",
					"parentfield": "item_defaults",
					"company": self.company,
					"default_warehouse": new,
				}
			)
			default.db_insert()
			options[data_import.SALES_PREVIEW_KEY] = old.revision
			task.db_set(
				{"template_options": json.dumps(options), "import_file": url, "status": "Partial Success"}
			)
			create_import_log(
				task.name, 0, {"success": True, "docname": self.prefix + "-done", "row_indexes": [2]}
			)
			for _attempt in range(2):
				p = data_import.preview_inline_import(task.name, url)
				self.assertEqual(
					p.sales_summary, {"total": 4, "eligible": 1, "blocked": 2, "successful": 1}, p.warnings
				)
				self.assertEqual(
					[w["row"] for w in p.warnings if "approved legacy import" in w["message"]], [3, 4]
				)
			self.assertEqual(self.write_drafts(task.name, p.preview_revision)["status"], "Partial Success")
			self.assertEqual(frappe.get_all(dt, filters={"customer": customer.name}, pluck=field), ["ready"])
			native_data_import.download_errored_template(task.name)
			sheet, reasons = load_workbook(BytesIO(frappe.response.filecontent)).worksheets
			self.assertEqual([r[2] for r in list(sheet.values)[1:]], ["material", "warehouse"])
			self.assertEqual([r[1] for r in list(reasons.values)[1:]], [3, 4])
			frappe.db.delete("Item Default", {"name": default.name})

	def test_in_file_order_split_approvals_survive_this_tasks_own_writes(self):
		frappe.db.set_single_value("Selling Settings", "allow_against_multiple_purchase_orders", 1)
		company = self.prefix + "-other"
		frappe.get_doc({"doctype": "Company", "name": company, "company_name": company}).db_insert()
		customer, other = self.add_customer(), self.add_customer("-other")
		code, number = self.add_item(self.prefix, "Item"), self.prefix + "-po"
		variant = number.upper() if frappe.db.db_type == "mariadb" else number
		rows = [
			["company", "customer", "po_no", "items.item_code", "items.qty"],
			[self.company, customer.name, number, code, 1],
			[company, customer.name, variant, code, 2],
			[self.company, other.name, number, code, 3],
		]
		url = self.attachment(self.workbook(rows), "split-in-file")
		task = data_import.create_inline_import("Sales Order")["name"]
		p = data_import.preview_inline_import(task, url)
		self.assertEqual(p.sales_summary["eligible"], 1)
		self.assertEqual([r["row"] for r in p.sales_reviews], [2, 3])
		self.assertTrue(all("2, 3" in r["message"] for r in p.sales_reviews))

		# Persist the native lookup fields so subsequent groups and retries see the earlier order in the database.
		def save(doc):
			created = frappe.get_doc(
				{
					"doctype": "Sales Order",
					"name": self.prefix + str(doc.get("items")[0].qty),
					"company": doc.company,
					"customer": doc.customer,
					"po_no": doc.po_no,
				}
			)
			created.db_insert()
			return created

		first, second = [r["id"] for r in p.sales_reviews]
		p = data_import.confirm_sales_import_review(task, p.review_revision, first)
		result, docs = self.run_worker(task, p.preview_revision, save)
		self.assertEqual(
			(result["status"], [d.customer for d in docs]), ("Partial Success", [customer.name, other.name])
		)
		p = data_import.preview_inline_import(task, url)
		self.assertEqual([r["id"] for r in p.sales_reviews], [second])
		p = data_import.confirm_sales_import_review(task, p.review_revision, second)
		self.assertEqual((p.sales_summary["eligible"], p.sales_has_failed_documents), (1, False))
		with self.assertRaisesRegex(frappe.ValidationError, "no failed documents"):
			native_data_import.download_errored_template(task)
		external = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"name": self.prefix + "-external",
				"company": company,
				"customer": customer.name,
				"po_no": number,
			}
		)
		external.db_insert()
		earlier = frappe.db.get_value(
			"Sales Order", {"customer": customer.name, "company": self.company, "po_no": number}
		)
		frappe.db.set_value("Sales Order", earlier, "title", "Changed after import")
		result, docs = self.run_worker(task, p.preview_revision, save)
		self.assertEqual((result["status"], docs), ("Partial Success", []))
		p = data_import.preview_inline_import(task, url)
		(review,) = p.sales_reviews
		self.assertNotEqual(review["id"], second)
		self.assertEqual(set(review["documents"]), {external.name, earlier})
		p = data_import.confirm_sales_import_review(task, p.review_revision, review["id"])
		result, docs = self.run_worker(task, p.preview_revision, save)
		self.assertEqual((result["status"], [d.company for d in docs]), ("Success", [company]))

	def test_missing_number_holds_possible_documents_until_individually_confirmed(self):
		customer, other = self.add_customer(), self.add_customer("-other")
		codes = [self.add_item(self.prefix + c, "Item " + c) for c in "ABC"]
		for dt, number in (("Sales Order", "po_no"), ("Delivery Note", "送货单号")):
			header = ["customer", number, "产品代码", "数量"]
			rows = [
				header,
				[customer.name, "SOURCE-A", codes[0], 1],
				[customer.name, None, codes[1], 1],
				[None, None, codes[2], 1],
				[other.name, "SOURCE-B", codes[0], 1],
			]
			url = self.attachment(self.workbook(rows), dt + "-mixed")
			task = data_import.create_inline_import(dt)["name"]
			p = data_import.preview_inline_import(task, url)
			self.assertEqual(p.sales_summary, {"total": 3, "eligible": 1, "blocked": 2, "successful": 0})
			self.assertEqual(p.sales_review_count, 2)
			(review,) = p.sales_reviews
			self.assertEqual((review["row"], review["numbers"]), (3, ["SOURCE-A"]))
			with self.assertRaises(frappe.ValidationError):
				data_import.confirm_sales_import_review(task, "stale", review["id"])
			native_data_import.download_errored_template(task)
			self.assertEqual(
				list(load_workbook(BytesIO(frappe.response.filecontent)).worksheets[0].values),
				[tuple(r) for r in rows[:4]],
			)
			result, saved = self.run_worker(
				task, p.preview_revision, lambda d: frappe._dict(name=self.prefix)
			)
			self.assertEqual(
				(result["status"], [d.customer for d in saved]), ("Partial Success", [other.name])
			)
			p = native_data_import.get_preview_from_template(task, url)
			self.assertEqual((p.sales_summary["eligible"], p.sales_review_count), (0, 2))
			p = data_import.confirm_sales_import_review(task, p.review_revision, p.sales_reviews[0]["id"])
			self.assertEqual(p.sales_summary, {"total": 3, "eligible": 2, "blocked": 0, "successful": 1})
			result, saved = self.run_worker(
				task, p.preview_revision, lambda d: frappe._dict(name=self.prefix)
			)
			self.assertEqual([len(d["items"]) for d in saved], [1, 2])
			self.assertEqual(result["status"], "Success")

	def test_correction_file_retains_the_missing_number_review_after_numbered_orders_succeed(self):
		first, second = self.add_customer(), self.add_customer("-other")
		code = self.add_item(self.prefix, "Item")
		rows = [
			["customer", "po_no", "items.item_code", "items.qty"],
			[first.name, self.prefix + "-ok", code, 1],
			[second.name, None, code, 1],
		]
		task = data_import.create_inline_import("Sales Order")["name"]
		preview = data_import.preview_inline_import(task, self.attachment(self.workbook(rows), "mixed"))
		result, _saved = self.run_worker(
			task, preview.preview_revision, lambda _: frappe._dict(name=self.prefix)
		)
		self.assertEqual(result["status"], "Partial Success")
		native_data_import.download_errored_template(task)
		content = frappe.response.filecontent
		book = load_workbook(BytesIO(content))
		self.assertEqual(list(book.worksheets[0].values), [tuple(rows[0]), tuple(rows[2])])
		retry = data_import.create_inline_import("Sales Order")["name"]
		preview = data_import.preview_inline_import(retry, self.attachment(content, "correction"))
		self.assertEqual((preview.sales_summary["eligible"], preview.sales_review_count), (0, 1))
		book.worksheets[0]["B2"] = self.prefix + "-fixed"
		output = BytesIO()
		book.save(output)
		preview = data_import.preview_inline_import(
			retry, self.attachment(output.getvalue(), "corrected-number")
		)
		self.assertEqual((preview.sales_summary["eligible"], preview.sales_reviews), (1, []))

	def test_sale_prices_checkbox_and_warehouses_on_saved_drafts(self):
		customer, code = self.draft_customer_and_item()
		wh = []
		for suffix in ("head", "line", "configured", "disabled"):
			name = self.prefix + suffix
			frappe.get_doc(
				{
					"doctype": "Warehouse",
					"name": name,
					"warehouse_name": name,
					"company": self.company,
					"disabled": int(suffix == "disabled"),
					"is_group": 0,
				}
			).db_insert()
			wh.append(name)
		frappe.get_doc(
			{
				"doctype": "Item Default",
				"parent": code,
				"parenttype": "Item",
				"parentfield": "item_defaults",
				"company": self.company,
				"default_warehouse": wh[2],
			}
		).db_insert()
		for dt, number in (("Sales Order", "po_no"), ("Delivery Note", "送货单号")):
			is_order = dt == "Sales Order"
			header = [
				"customer",
				number,
				"产品代码",
				"数量",
				"set_warehouse",
				"items.warehouse",
				"First price",
				"Other price",
			]
			if is_order:
				header.append("是否高新收入")
			rows = [header]
			examples = [
				("head", wh[0], None, 10, "10.00", "是"),
				("line", wh[0], wh[1], 0, None, "否"),
				("default", None, None, None, 12, "Yes"),
				("prices", None, None, 10, 99, "1"),
				("disabled", wh[3], wh[1], 3, 3, "0"),
			]
			if is_order:
				examples.append(("flag", wh[0], None, 1, 1, "填错"))
			for label, head, line, left, right, flag in examples:
				rows.append(
					[customer.name, self.prefix + label, code, 1, head, line, left, right]
					+ ([flag] if is_order else [])
				)
			task = data_import.create_inline_import(dt)["name"]
			url = self.attachment(self.workbook(rows), dt + "-values")
			data_import.preview_inline_import(task, url)
			p = data_import.update_inline_import_template_options(
				task, {"column_to_field_map": {"6": "items.rate", "7": "items.rate"}}
			)
			self.assertEqual(p.sales_summary["eligible"], 3, p.warnings)
			default_warehouse = None if is_order else wh[2]
			self.assertEqual(
				p.sales_warehouses[:3], [(2, wh[0], "header"), (3, wh[1], "line"),
					(4, default_warehouse, "pending" if is_order else "item")]
			)
			self.assertTrue(
				any(w["row"] == 5 and "10" in w["message"] and "99" in w["message"] for w in p.warnings)
			)
			native_data_import.download_errored_template(task)
			reasons = list(load_workbook(BytesIO(frappe.response.filecontent)).worksheets[1].values)
			self.assertIn((5, "Other price", 99), [r[1:4] for r in reasons])
			if is_order:
				self.assertIn((7, "是否高新收入", "填错"), [r[1:4] for r in reasons])
			with patch.object(frappe.db, "commit"):
				self.assertEqual(
					data_import.run_inline_import(task, p.preview_revision)["status"], "Partial Success"
				)
			names = frappe.get_all(
				"Data Import Log",
				filters={"data_import": task, "success": 1},
				pluck="docname",
				order_by="log_index",
			)
			docs = [frappe.get_doc(dt, name) for name in names]
			self.assertEqual(
				[(d.items[0].warehouse or None, d.items[0].rate) for d in docs],
				list(zip([*wh[:2], default_warehouse], [10, 0, 12]))
			)
			if is_order:
				self.assertEqual([d.custom_is_high_tech_revenue for d in docs], [1, 0, 1])

	def test_existing_numbers_need_current_permission_and_explicit_split(self):
		customer, code = self.add_customer(), self.add_item(self.prefix, "Item")
		number = self.prefix + "-source"
		for dt, field in (("Sales Order", "po_no"), ("Delivery Note", "custom_excel_delivery_no")):
			existing = frappe.get_doc(
				{
					"doctype": dt,
					"name": self.prefix,
					"company": self.company,
					"customer": customer.name,
					field: number,
				}
			)
			existing.db_insert()
			task = data_import.create_inline_import(dt)["name"]
			url = self.attachment(
				self.workbook([["customer", field, "产品代码", "数量"], [customer.name, number, code, 2]]),
				dt + "-dupe",
			)
			frappe.db.set_single_value("Selling Settings", "allow_against_multiple_purchase_orders", 0)
			p = data_import.preview_inline_import(task, url)
			self.assertEqual((p.sales_summary["eligible"], p.sales_reviews), (0, []))
			self.assertEqual(p.sales_existing_documents[0]["documents"], [existing.name])
			frappe.db.set_single_value("Selling Settings", "allow_against_multiple_purchase_orders", 1)
			p = data_import.preview_inline_import(task, url)
			self.assertEqual(p.sales_summary["eligible"], 0)
			if dt == "Delivery Note":
				self.assertFalse(p.sales_reviews)
				frappe.db.set_value(dt, existing.name, "docstatus", 2)
				self.assertEqual(data_import.preview_inline_import(task, url).sales_summary["eligible"], 1)
				continue
			(review,) = p.sales_reviews
			original_permission = frappe.has_permission
			with patch.object(
				frappe,
				"has_permission",
				side_effect=lambda *args, **kwargs: False
				if kwargs.get("doc") == existing.name
				else original_permission(*args, **kwargs),
			):
				hidden = native_data_import.get_preview_from_template(task, url)
				self.assertEqual(
					(hidden.sales_summary["eligible"], hidden.sales_reviews, hidden.sales_existing_documents),
					(0, [], []),
				)
				with self.assertRaises(frappe.ValidationError):
					data_import.confirm_sales_import_review(task, p.review_revision, review["id"])
			approved = data_import.confirm_sales_import_review(task, p.review_revision, review["id"])
			self.assertEqual(approved.sales_summary["eligible"], 1)
			frappe.get_doc(
				{
					"doctype": dt,
					"name": self.prefix + "-another",
					"company": self.company,
					"customer": customer.name,
					field: number,
				}
			).db_insert()
			result, saved = self.run_worker(
				task, approved.preview_revision, lambda d: frappe._dict(name=self.prefix)
			)
			self.assertEqual((result["status"], saved), ("Error", []))
			p = data_import.preview_inline_import(task, url)
			self.assertNotEqual(p.sales_reviews[0]["id"], review["id"])
			p = data_import.confirm_sales_import_review(task, p.review_revision, p.sales_reviews[0]["id"])
			result, saved = self.run_worker(
				task, p.preview_revision, lambda d: frappe._dict(name=self.prefix)
			)
			self.assertEqual(
				(result["status"], len(saved)), ("Success", 1), data_import.get_inline_import_status(task)
			)

	def test_explicit_zero_survives_native_pricing_and_conflicts_roll_back_the_document(self):
		customer, code = self.draft_customer_and_item()
		wh = self.add_sales_warehouse("-available")
		for dt, field in (("Sales Order", "po_no"), ("Delivery Note", "custom_excel_delivery_no")):
			header = [
				"customer",
				field,
				"items.item_code",
				"items.qty",
				"items.rate",
				"items.price_list_rate",
				"items.discount_percentage",
				"items.warehouse",
			]
			rows = [
				header,
				[customer.name, "free", code, 2, 0, 100, None, wh],
				[customer.name, "list", code, 2, None, 100, None, wh],
				[customer.name, "conflict", code, 2, 20, 20, None, wh],
				[None, None, code, 2, 0, 100, 50, wh],
			]
			frappe.db.set_single_value("Selling Settings", "allow_multiple_items", 1)
			task = data_import.create_inline_import(dt)["name"]
			url = self.attachment(self.workbook(rows), dt + "-zero-rate")
			p = data_import.preview_inline_import(task, url)
			self.assertEqual(p.sales_summary["eligible"], 3, p.warnings)
			self.assertEqual(self.write_drafts(task, p.preview_revision)["status"], "Partial Success")
			saved = {
				d.get(field): frappe.get_doc(dt, d.name).items[0]
				for d in frappe.get_all(dt, filters={"customer": customer.name}, fields=["name", field])
			}
			self.assertEqual(set(saved), {"free", "list"})
			self.assertEqual(
				(saved["free"].rate, saved["free"].amount, saved["free"].discount_percentage), (0, 0, 100)
			)
			self.assertEqual((saved["list"].rate, saved["list"].amount), (100, 200))
			again = data_import.preview_inline_import(task, url)
			self.assertTrue(again.sales_has_failed_documents)
			native_data_import.download_errored_template(task)
			data, reasons = load_workbook(BytesIO(frappe.response.filecontent)).worksheets
			self.assertEqual(list(data.values), [tuple(rows[i]) for i in (0, 3, 4)])
			(warning,) = list(reasons.values)[1:]
			self.assertEqual(warning[1:4], (5, "items.rate", 0))
			self.assertIn("saved unit price", warning[4])

	def test_submit_after_import_keeps_verified_expressly_zero_rate(self):
		customer, code = self.draft_customer_and_item()
		frappe.db.set_value("Item", code, "is_stock_item", 0)
		frappe.get_doc(
			{
				"doctype": "Sales Person",
				"name": self.prefix,
				"sales_person_name": self.prefix,
				"is_group": 0,
				"enabled": 1,
			}
		).db_insert()
		frappe.db.set_value("Customer", customer.name, "custom_responsible_sales_person", self.prefix)
		wh = self.add_sales_warehouse("-available")
		for dt, field in (("Sales Order", "po_no"), ("Delivery Note", "custom_excel_delivery_no")):
			task = data_import.create_inline_import(dt, submit_after_import=1)["name"]
			url = self.attachment(
				self.workbook(
					[
						[
							"customer",
							field,
							"items.item_code",
							"items.qty",
							"items.rate",
							"items.price_list_rate",
							"items.warehouse",
						],
						[customer.name, self.prefix, code, 2, 0, 100, wh],
					]
				),
				dt + "-submit",
			)
			p = data_import.preview_inline_import(task, url, submit_after_import=1)
			# The submitted documents are rolled back; their asynchronous fulfilment jobs must stay in this test.
			with patch.object(frappe, "enqueue"):
				result = self.write_drafts(task, p.preview_revision)
			self.assertEqual(
				result["status"], "Success", data_import.get_inline_import_status(task)["failures"]
			)
			doc = frappe.get_doc(dt, {"customer": customer.name, field: self.prefix})
			self.assertEqual((doc.docstatus, doc.items[0].rate, doc.items[0].amount), (1, 0, 0))

	def test_identical_warehouse_headings_validate_each_mapped_source_cell(self):
		customer, code = self.draft_customer_and_item()
		a, b = self.add_sales_warehouse("-first"), self.add_sales_warehouse("-second")
		for dt, field in (("Sales Order", "po_no"), ("Delivery Note", "custom_excel_delivery_no")):
			header = [
				"customer",
				field,
				"items.item_code",
				"items.qty",
				"items.warehouse",
				"items.warehouse",
				"set_warehouse",
				"set_warehouse",
			]
			rows = [
				header,
				[customer.name, "line", code, 1, None, b, None, None],
				[customer.name, "matched", code, 2, a, a, None, None],
				[customer.name, "header", code, 3, None, None, None, a],
				[customer.name, "line-conflict", code, 4, a, b, None, None],
				[customer.name, "header-conflict", code, 5, None, None, a, b],
			]
			task = data_import.create_inline_import(dt)["name"]
			url = self.attachment(self.workbook(rows), dt + "-duplicate-warehouses")
			p = data_import.preview_inline_import(task, url)
			self.assertEqual(p.sales_summary["eligible"], 3, p.warnings)
			self.assertEqual([(w["row"], w["col"]) for w in p.warnings], [(5, 6), (6, 8)])
			self.assertEqual(self.write_drafts(task, p.preview_revision)["status"], "Partial Success")
			saved = {
				d.get(field): frappe.get_doc(dt, d.name).items[0].warehouse
				for d in frappe.get_all(dt, filters={"customer": customer.name}, fields=["name", field])
			}
			self.assertEqual(saved, {"line": b, "matched": a, "header": a})
			native_data_import.download_errored_template(task)
			data, reasons = load_workbook(BytesIO(frappe.response.filecontent)).worksheets
			self.assertEqual(list(data.values), [tuple(r) for r in (header, *rows[-2:])])
			self.assertEqual(
				[r[1:4] for r in list(reasons.values)[1:]],
				[(5, "items.warehouse", b), (6, "set_warehouse", b)],
			)

	def test_service_warehouse_defaults_and_outgoing_quality_state(self):
		company = self.prefix + "-company"
		frappe.get_doc({"doctype": "Company", "name": company, "company_name": company}).db_insert()
		customer = self.add_customer()
		stock, service = (
			self.add_item(self.prefix + "-stock", "Stock"),
			self.add_item(self.prefix + "-service", "Service"),
		)
		frappe.db.set_value("Item", stock, "is_stock_item", 1)
		frappe.db.set_value("Item", service, "is_stock_item", 0)
		active, quarantine, rejected = [
			self.add_sales_warehouse("-" + state, company=company, custom_aki_stock_state=state)
			for state in ("Available", "Quarantine", "Rejected")
		]
		disabled = self.add_sales_warehouse("-disabled", company=company, disabled=1)
		header = [
			"company",
			"customer",
			"custom_excel_delivery_no",
			"items.item_code",
			"items.qty",
			"items.warehouse",
			"set_warehouse",
			"is_return",
		]
		rows = [
			header,
			[company, customer.name, "default", stock, 1],
			[company, customer.name, "line", stock, 1, quarantine],
			[company, customer.name, "header", stock, 1, None, rejected],
			[company, customer.name, "return", stock, -1, quarantine, None, 1],
		]
		task = data_import.create_inline_import("Delivery Note")["name"]
		p = data_import.preview_inline_import(task, self.attachment(self.workbook(rows), "quality"))
		self.assertEqual(p.sales_summary["eligible"], 2, p.warnings)
		self.assertEqual(p.sales_warehouses, [(2, active, "only"), (5, quarantine, "line")])
		self.assertEqual(
			[(w["row"], w["col"]) for w in p.warnings if "cannot be sold" in w["message"]], [(3, 6), (4, 7)]
		)
		frappe.db.set_value("Warehouse", active, "custom_aki_stock_state", "Quarantine")
		result, docs = self.run_worker(task, p.preview_revision)
		self.assertEqual(
			(result["status"], [d.custom_excel_delivery_no for d in docs]), ("Partial Success", ["return"])
		)
		frappe.db.set_value("Warehouse", active, "custom_aki_stock_state", "Available")
		for dt, field in (("Sales Order", "po_no"), ("Delivery Note", "custom_excel_delivery_no")):
			rows = [
				["company", "customer", field, "items.item_code", "items.qty", "items.warehouse"],
				[company, customer.name, "no-default", service, 1],
				[company, customer.name, "override", service, 1, active],
			]
			task = data_import.create_inline_import(dt)["name"]
			url = self.attachment(self.workbook(rows), dt + "-service")
			p = data_import.preview_inline_import(task, url)
			self.assertEqual(p.sales_summary["eligible"], 2, p.warnings)
			settings = frappe.get_doc(
				{
					"doctype": "Item Default",
					"parent": service,
					"parenttype": "Item",
					"parentfield": "item_defaults",
					"company": company,
					"default_warehouse": disabled,
				}
			)
			settings.db_insert()
			p = data_import.preview_inline_import(task, url)
			self.assertEqual(p.sales_summary["eligible"], 1, p.warnings)
			self.assertTrue(any(w["row"] == 2 and disabled in w["message"] for w in p.warnings))
			self.assertEqual(p.sales_warehouses, [(3, active, "line")])
			frappe.db.delete("Item Default", {"name": settings.name})

	def test_failed_file_drops_resolved_duplicate_and_retains_native_save_failure(self):
		customer, code = self.add_customer(), self.add_item(self.prefix, "Item")
		rows = [
			["customer", "custom_excel_delivery_no", "items.item_code", "items.qty"],
			[customer.name, "duplicate", code, 1],
			[customer.name, "save-error", code, 1],
			[customer.name, "ok", code, 1],
		]
		existing = frappe.get_doc(
			{
				"doctype": "Delivery Note",
				"name": self.prefix,
				"company": self.company,
				"customer": customer.name,
				"custom_excel_delivery_no": "duplicate",
			}
		)
		existing.db_insert()
		url = self.attachment(self.workbook(rows), "resolved-duplicate")
		task = data_import.create_inline_import("Delivery Note")["name"]
		p = data_import.preview_inline_import(task, url)

		def save(doc):
			if doc.custom_excel_delivery_no == "save-error":
				frappe.throw("Native document validation")
			return frappe._dict(name=self.prefix + "-ok")

		result, _ = self.run_worker(task, p.preview_revision, save)
		self.assertEqual(result["status"], "Partial Success")
		# A blocked retry has no new save result and must preserve the previous native validation.
		other = frappe.get_doc(
			{
				"doctype": "Delivery Note",
				"name": self.prefix + "-second",
				"company": self.company,
				"customer": customer.name,
				"custom_excel_delivery_no": "save-error",
			}
		)
		other.db_insert()
		result, docs = self.run_worker(task, p.preview_revision, save)
		self.assertEqual((result["status"], docs), ("Partial Success", []))
		frappe.db.set_value("Delivery Note", other.name, "docstatus", 2)
		frappe.db.set_value("Delivery Note", existing.name, "docstatus", 2)
		p = data_import.preview_inline_import(task, url)
		self.assertEqual(
			(p.sales_summary["eligible"], p.sales_summary["blocked"], p.sales_has_failed_documents),
			(2, 0, True),
		)
		native_data_import.download_errored_template(task)
		data, reasons = load_workbook(BytesIO(frappe.response.filecontent)).worksheets
		self.assertEqual(list(data.values), [tuple(rows[0]), tuple(rows[2])])
		self.assertEqual(
			[(r[1], r[4]) for r in list(reasons.values)[1:]], [(3, "Native document validation")]
		)
		result, docs = self.run_worker(task, p.preview_revision)
		self.assertEqual(
			(result["status"], [d.custom_excel_delivery_no for d in docs]),
			("Success", ["duplicate", "save-error"]),
		)
		self.assertFalse(native_data_import.get_preview_from_template(task, url).sales_has_failed_documents)
		with self.assertRaisesRegex(frappe.ValidationError, "no failed documents"):
			native_data_import.download_errored_template(task)

	def test_warehouse_ambiguity_and_warehouse_change_after_approval(self):
		company = self.prefix + "-company"
		frappe.get_doc({"doctype": "Company", "name": company, "company_name": company}).db_insert()
		customer, code = self.add_customer(), self.add_item(self.prefix, "Stock item")
		frappe.db.set_value("Item", code, "is_stock_item", 1)

		def warehouse(suffix, **values):
			name = self.prefix + suffix
			frappe.get_doc(
				{"doctype": "Warehouse", "name": name, "warehouse_name": name, "company": company, **values}
			).db_insert()
			return name

		first = warehouse("-WH1")
		header = ["company", "customer", "送货单号", "产品代码", "数量", "items.warehouse"]
		task = data_import.create_inline_import("Delivery Note")["name"]
		url = self.attachment(
			self.workbook([header, [company, customer.name, self.prefix, code, 1, None]]), "warehouses"
		)
		p = data_import.preview_inline_import(task, url)
		self.assertEqual(p.sales_warehouses, [(2, first, "only")])
		warehouse("-WH2")
		result, saved = self.run_worker(task, p.preview_revision, lambda doc: frappe._dict(name=self.prefix))
		self.assertEqual((result["status"], saved), ("Error", []))
		p = data_import.preview_inline_import(task, url)
		self.assertTrue(
			any("No unique usable warehouse" in w["message"] and w["row"] == 2 for w in p.warnings)
		)
		for supplied in (
			warehouse("-GROUP", is_group=1),
			frappe.db.get_value("Warehouse", {"company": self.company, "is_group": 0}, "name"),
		):
			p = data_import.preview_inline_import(
				task,
				self.attachment(
					self.workbook([header, [company, customer.name, self.prefix, code, 1, supplied]]),
					"invalid-" + frappe.generate_hash(length=6),
				),
			)
			self.assertEqual(p.sales_summary["eligible"], 0)
			self.assertTrue(
				any(w.get("col") == 6 and "warehouse you can access" in w["message"] for w in p.warnings)
			)

	def test_customer_price_aliases_validate_the_whole_order_before_saving(self):
		customer, code = self.draft_customer_and_item()
		warehouse = self.add_sales_warehouse("-prices")
		# Full-width parentheses are common in customer spreadsheets.
		english, chinese = "Tax Inclusive Unit Price", "含税单价\uff08元\uff09"
		for prices in ((english, chinese), ("items.rate", chinese), (english, "含税单价")):
			self.assertEqual(
				data_import.map_import_headers("Sales Order", prices, sales_insert=True),
				{"0": "items.rate", "1": "items.rate"},
			)
		good, bad = self.prefix + "-good", self.prefix + "-bad"
		rows = [
			["customer", "po_no", "items.item_code", "items.qty", "items.warehouse", english, chinese],
			[customer.name, good, code, 1, warehouse, 120, "120.00"],
			[customer.name, bad, code, 1, warehouse, 120, 120],
			[customer.name, bad, code, 1, warehouse, 120, 121],
			[customer.name, self.prefix + "-zero", code, 1, warehouse, 0, None],
			[customer.name, self.prefix + "-right", code, 1, warehouse, None, 88],
		]
		task = data_import.create_inline_import("Sales Order")["name"]
		preview = data_import.preview_inline_import(task, self.attachment(self.workbook(rows), "prices"))
		self.assertEqual(preview.sales_summary["eligible"], 3, preview.warnings)
		warning = next(w for w in preview.warnings if w.get("row") == 4 and w.get("col") == 7)
		for text in (english, chinese, "120", "121"):
			self.assertIn(text, warning["message"])
		result = self.write_drafts(task, preview.preview_revision)
		self.assertEqual(result["status"], "Partial Success")
		orders = frappe.get_all("Sales Order", filters={"customer": customer.name}, pluck="name")
		saved = [frappe.get_doc("Sales Order", name) for name in orders]
		self.assertEqual(
			{doc.po_no: doc.items[0].rate for doc in saved},
			{good: 120, self.prefix + "-zero": 0, self.prefix + "-right": 88},
		)
		native_data_import.download_errored_template(task)
		failed, reasons = load_workbook(BytesIO(frappe.response.filecontent)).worksheets
		self.assertEqual(list(failed.values), [tuple(rows[i]) for i in (0, 2, 3)])
		self.assertTrue(any(row[1:3] == (4, chinese) for row in reasons.values))

	def test_price_mapping_order_and_explicit_exclusion(self):
		customer, code = self.add_customer(), self.add_item(self.prefix, "Item")
		for reverse in (False, True):
			prices = [("Original price", 10), ("Verified price", 99)]
			if reverse:
				prices.reverse()
			task = data_import.create_inline_import("Sales Order")["name"]
			rows = [
				["customer", "po_no", "items.item_code", "items.qty", *[p[0] for p in prices]],
				[customer.name, self.prefix, code, 1, *[p[1] for p in prices]],
			]
			data_import.preview_inline_import(
				task, self.attachment(self.workbook(rows), "price" + str(reverse))
			)
			p = data_import.update_inline_import_template_options(
				task, {"column_to_field_map": {"4": "items.rate", "5": "items.rate"}}
			)
			self.assertEqual(p.sales_summary["eligible"], 0)
			self.assertTrue(
				all(
					text in p.warnings[0]["message"]
					for text in ("Original price", "10", "Verified price", "99")
				)
			)
			p = data_import.update_inline_import_template_options(
				task, {"column_to_field_map": {str(5 if reverse else 4): "Don't Import"}}
			)
			result, docs = self.run_worker(task, p.preview_revision)
			self.assertEqual(result["status"], "Success")
			self.assertEqual(docs[0]["items"][0].rate, 99)

	def test_import_warehouse_selection_obeys_user_permissions(self):
		code = self.add_item(self.prefix, "Stock item")
		frappe.db.set_value("Item", code, "is_stock_item", 1)
		allowed, other = self.prefix + "-allowed", self.prefix + "-other"
		for name in (allowed, other):
			frappe.get_doc(
				{"doctype": "Warehouse", "name": name, "warehouse_name": name, "company": self.company}
			).db_insert()
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": self.prefix.lower() + "@example.invalid",
				"first_name": "Warehouse QA",
				"user_type": "System User",
				"send_welcome_email": 0,
				"roles": [{"role": "Stock User"}],
			}
		).insert()
		self.addCleanup(frappe.clear_cache, user=user.name)
		self.addCleanup(frappe.set_user, "Administrator")
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": user.name,
				"allow": "Warehouse",
				"for_value": allowed,
				"apply_to_all_doctypes": 1,
				"hide_descendants": 1,
			}
		).insert()
		payload = frappe._dict(
			doc=frappe._dict(company=self.company, items=[frappe._dict(item_code=code)]),
			header_warehouses=[],
			line_warehouse_cells=[(2, 3, other)],
		)
		frappe.set_user(user.name)
		choices = data_import.sales_batch.checks.WarehouseChoices
		for lock in (False, True):
			payload.line_warehouse_cells = [(2, 3, other)]
			lines, errors = choices([payload], lock=lock).resolve(payload, "Delivery Note")
			self.assertEqual(lines, [(2, None, None)])
			self.assertEqual([(w["row"], w["col"]) for w in errors], [(2, 3)])
			payload.line_warehouse_cells = [(2, 3, None)]
			lines, errors = choices([payload], lock=lock).resolve(payload, "Delivery Note")
			self.assertEqual((lines, errors), ([(2, allowed, "only")], []))

	def test_console_reports_unconfirmed_documents_and_writes_the_independent_order(self):
		customer, other = self.add_customer(), self.add_customer("-other")
		code = self.add_item(self.prefix, "Item")
		rows = [
			["customer", "po_no", "产品代码（明细）", "数量", "是否高新收入"],
			[customer.name, "order-A", code, 1, "是"],
			[customer.name, None, code, 1, "是"],
			[other.name, "order-B", code, 2, "是"],
		]
		with (
			NamedTemporaryFile(suffix=".xlsx") as file,
			patch.object(
				Importer, "process_doc", autospec=True, return_value=frappe._dict(name=self.prefix)
			) as save,
			patch.object(Importer, "print_import_log", autospec=True) as report,
			patch.object(data_import.sales_batch, "update_progress_bar"),
			patch.object(frappe.db, "commit"),
			patch.object(frappe.db, "rollback"),
		):
			file.write(self.workbook(rows))
			file.flush()
			native_data_import.import_file("Sales Order", file.name, "Insert", console=True)
			self.assertEqual(
				[(l.row_indexes, l.success) for l in report.call_args.args[1]],
				[([2], False), ([3], False), ([4], True)],
			)
			self.assertEqual(save.call_args.args[1].custom_is_high_tech_revenue, 1)
