from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import today

from client_akivision.client_akivision.api import data_import
from client_akivision.client_akivision.report.realtime_inventory import realtime_inventory
from client_akivision.utils import import_rows, legacy_ledger


class TestLegacyLedger(IntegrationTestCase):
	def test_purchase_ledger_replays_exact_order_and_submits_linked_return(self):
		from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt

		from client_akivision.utils.test_rollout_workflow import setup_company

		with patch.object(frappe, "enqueue"):
			company, warehouses = setup_company()
			tag = uuid4().hex[:10]
			uom = f"Ledger Box {tag}"
			frappe.get_doc({"doctype": "UOM", "uom_name": uom, "must_be_whole_number": 1}).insert()
			item = frappe.get_doc({"doctype": "Item", "item_code": f"LEDGER-{tag}", "item_name": f"Ledger {tag}",
				"item_group": frappe.db.get_value("Item Group", {"is_group": 0}, "name"),
				"stock_uom": "Nos", "is_stock_item": 1, "is_purchase_item": 1,
				"inspection_required_before_purchase": 1,
				"uoms": [{"uom": uom, "conversion_factor": 4}]}).insert()
			supplier = data_import._ensure_excel_supplier(f"LEDGER-VENDOR-{tag}")
			task = frappe._dict(import_file="/private/files/order.xlsx")
			order_rows = [(2, {"供应商": supplier, "物料编码": item.name, "数量": 2, "含税价": 20,
				"单位": uom, "订单日期": today()})]

			def save_order(number, rows=order_rows):
				return data_import._save_legacy_purchase_order(task, company.name, number, rows, None)

			name = save_order("existing")
			self.assertEqual(save_order("existing"), name)
			with self.assertRaises(frappe.ValidationError):
				save_order("existing", [*order_rows, (3, {**order_rows[0][1], "数量": 1})])

			cancelled = frappe.get_doc("Purchase Order", save_order("cancelled"))
			cancelled.submit()
			cancelled.cancel()
			with self.assertRaises(frappe.ValidationError):
				save_order("cancelled")

			order = frappe.get_doc("Purchase Order", name)
			order.items[0].warehouse = warehouses["Available"]
			order.submit()
			receipt = make_purchase_receipt(order.name)
			receipt.supplier_delivery_note = f"source-{tag}"
			receipt.custom_excel_receipt_type = "采购入库"
			receipt.custom_excel_supplier_name = supplier
			receipt.custom_excel_source_row = 2
			receipt.items[0].custom_excel_source_qty = 8
			receipt.insert()
			inspection = frappe.get_doc({"doctype": "Quality Inspection", "inspection_type": "Incoming",
				"reference_type": "Purchase Receipt", "reference_name": receipt.name, "item_code": item.name,
				"sample_size": 1, "status": "Accepted", "inspected_by": "Administrator", "report_date": today()}).insert()
			inspection.submit()
			receipt.reload()
			receipt.items[0].quality_inspection = inspection.name
			receipt.submit()

			row = {"入库类型": "采购退料", "物料编码": item.name, "供应商": supplier,
				"入库数量": -4, "库位": warehouses["Available"], "入库日期": today(),
				"原采购入库单": receipt.name}
			return_name = data_import._save_legacy_receipt(row, 2, company.name, warehouses["Available"], tag, 2)
			return_doc = frappe.get_doc("Purchase Receipt", return_name)
			self.assertEqual((return_doc.return_against, return_doc.items[0].purchase_receipt_item), (
				receipt.name, receipt.items[0].name,
			))
			self.assertEqual((return_doc.items[0].qty, return_doc.items[0].stock_qty), (-1, -4))
			return_doc.submit()
			self.assertEqual(frappe.get_all("Stock Ledger Entry", filters={"voucher_no": return_name},
				pluck="actual_qty"), [-4])
			self.assertEqual(realtime_inventory.get_purchase_in_transit(
				company.name, today(), {warehouses["Available"]}).get(item.name), 4)
			self.assertEqual(data_import._save_legacy_receipt(row, 2, company.name, warehouses["Available"], tag, 2),
				return_name)

			new_receipt = data_import._save_legacy_receipt({
				"供应商": supplier, "物料编码": item.name, "入库数量": 3, "入库类型": "采购入库",
				"入库日期": today(), "单价": 5,
			}, 2, company.name, warehouses["Available"], tag + "-second", 2)
			self.assertNotIn(new_receipt, {receipt.name, return_name})
			payment_id = data_import._save_legacy_payment(task,
				{"供应商名称": supplier, "付款金额": 23.15, "总金额": 99}, 2, company.name)
			payment = frappe.get_doc("Payment Entry", payment_id)
			self.assertEqual((payment.payment_type, payment.party, payment.paid_amount), ("Pay", supplier, 23.15))

	def test_row_identity_and_duplicate_headers(self):
		rows = legacy_ledger.numbered_rows([[], [None], ["日期", "日期", "数量"], [], [1, 2, 0], [], [0]])
		self.assertEqual(rows, [(5, {"日期": 1, "日期.1": 2, "数量": 0}), (7, {"日期": 0, "日期.1": None, "数量": None})])
		self.assertEqual(legacy_ledger.numbered_rows([[], [" "]]), [])
		self.assertEqual([(n, old) for n, old, _ in legacy_ledger.with_old_row_numbers(rows)], [(5, 2), (7, 7)])
		keys = {legacy_ledger.receipt_identity(company, digest, row)
			for company in ("a", "b") for digest in ("one", "two") for row in (2, 4)}
		self.assertEqual(len(keys), 8)

	def test_receipt_lookup_checks_company_content_cancellation_and_legacy_rows(self):
		company = "QA-" + uuid4().hex[:9]
		frappe.get_doc({"doctype": "Company", "name": company, "company_name": company,
			"abbr": company[-4:]}).db_insert()
		for target in ("Purchase Receipt", "Stock Entry"):
			with self.subTest(target=target):
				row = 5
				key = legacy_ledger.receipt_identity(company, "first workbook", row)
				other = legacy_ledger.receipt_identity(company, "second workbook", row)
				doc = frappe.get_doc({"doctype": target, "name": uuid4().hex, "company": company,
					"custom_excel_receipt_type": "借样出库" if target == "Stock Entry" else "采购入库",
					"custom_excel_source_row": row, legacy_ledger.RECEIPT_KEY: key})
				doc.db_insert()
				self.assertEqual(legacy_ledger.existing_receipt(target, company, key, row), doc.name)
				self.assertIsNone(legacy_ledger.existing_receipt(target, company, other, row))
				frappe.db.set_value(target, doc.name, "docstatus", 2)
				with self.assertRaises(frappe.ValidationError):
					legacy_ledger.existing_receipt(target, company, key, row)
				frappe.db.set_value(target, doc.name, {"docstatus": 0, legacy_ledger.RECEIPT_KEY: None,
					"custom_excel_source_row": 2})
				self.assertIsNone(legacy_ledger.recover_receipt(target, company, other, row, 2, "new",
					lambda candidate: False))
				with self.assertRaises(frappe.ValidationError):
					legacy_ledger.recover_receipt(target, company, other, row, 2, "unverified", lambda candidate: True)
				self.assertEqual(legacy_ledger.recover_receipt(target, company, other, row, 2, "unverified",
					lambda candidate: True, confirmed=doc.name), doc.name)
				self.assertEqual(legacy_ledger.existing_receipt(target, company, other, row), doc.name)

	def test_old_receipt_uses_original_attachment_instead_of_later_success_log(self):
		name = uuid4().hex
		company = "QA-" + name[:10]
		frappe.get_doc({"doctype": "Company", "name": company, "company_name": company, "abbr": company[-6:]}).db_insert()
		receipt = frappe.get_doc({"doctype": "Purchase Receipt", "company": company, "name": name,
			"custom_excel_source_row": 2})
		receipt.db_insert()
		for suffix, created in (("original", "2020-01-01"), ("later", "2020-02-01")):
			url = f"/private/files/{name}-{suffix}.xlsx"
			digest = f"{name}-{suffix}"
			task = frappe.get_doc({"doctype": "Data Import", "reference_doctype": "Purchase Receipt",
				"name": f"import-{digest}", "import_file": url})
			task.db_insert()
			frappe.get_doc({"doctype": "File", "name": f"file-{digest}", "file_url": url,
				"content_hash": digest}).db_insert()
			frappe.get_doc({"doctype": "Data Import Log", "name": f"log-{digest}", "data_import": task.name,
				"creation": created, "docname": receipt.name, "success": 1, "row_indexes": "[2]"}).db_insert()

		key = legacy_ledger.receipt_identity(company, "original workbook", 2)
		with self.assertRaises(frappe.ValidationError):
			legacy_ledger.recover_receipt("Purchase Receipt", company, key, 2, 2, f"{name}-later", lambda doc: True)
		self.assertEqual(legacy_ledger.recover_receipt(
			"Purchase Receipt", company, key, 2, 2, f"{name}-original", lambda doc: True),
			receipt.name)

	def test_legacy_payment_requires_actual_positive_amount_and_unique_party(self):
		task = frappe._dict(import_file="/private/files/回款记录.xlsx")
		with patch.object(data_import, "_legacy_payment_party", return_value="customer"), patch.object(frappe, "new_doc") as create:
			for amount in (None, 0, -1, "NaN", "Infinity", "invalid"):
				with self.subTest(amount=amount), self.assertRaises(frappe.ValidationError):
					data_import._save_legacy_payment(task, {"客户名称": "Customer", "已收金额": amount,
						"总金额": 99}, 2, "Company")
			create.assert_not_called()
		with (
			patch.object(frappe.db, "exists", return_value=None),
			patch.object(frappe, "get_all", return_value=["customer1", "customer2"]),
			self.assertRaises(frappe.ValidationError),
		):
			data_import._legacy_payment_party("Customer", "Duplicate name", 2)

	def test_receipt_task_form_retries_the_legacy_worker(self):
		token = uuid4().hex[:12]
		company = f"Ledger Retry {token}"
		frappe.get_doc({"doctype": "Company", "company_name": company, "name": company, "abbr": token[-6:]}).db_insert()
		attachment = frappe.get_doc({"doctype": "File", "file_name": f"{token}-receipt.csv", "is_private": 1,
			"content": "入库类型,物料编码,供应商,入库数量\n采购入库,I1,S,1\n采购入库,I2,S,2\n"}).insert()
		task = data_import.create_inline_import("Purchase Receipt", legacy_company=company)["name"]
		data_import.preview_inline_import(task, attachment.file_url, legacy_company=company)
		failed = {3}
		attempts = []

		def save(_row, number, *_source):
			attempts.append(number)
			if number in failed:
				frappe.throw("Synthetic import validation")
			return frappe.get_doc({"doctype": "ToDo", "description": token}).insert().name

		rollback = frappe.db.rollback
		with (
			patch.object(frappe.db, "commit", side_effect=lambda: frappe.db.savepoint("receipt_form_retry")),
			patch.object(frappe.db, "rollback", side_effect=lambda: rollback(save_point="receipt_form_retry")),
			patch.object(data_import, "_save_legacy_receipt", side_effect=save),
			patch.object(data_import, "is_job_enqueued", return_value=False),
			patch.object(data_import, "get_job_status", return_value="finished"),
			patch.object(frappe, "enqueue") as enqueue,
		):
			self.assertEqual(data_import.run_inline_import(task)["status"], "Partial Success")
			progress = data_import.get_inline_import_status(task)
			self.assertTrue(progress["legacy_receipt"] and progress["retryable"])
			self.assertEqual((progress["success"], progress["failures"][0]["rows"]), (1, [3]))
			doc = frappe.get_doc("Data Import", task)
			doc.import_file = "/private/files/different.csv"
			with self.assertRaises(frappe.ValidationError):
				doc.save()
			frappe.clear_messages()
			frappe.get_doc("Data Import", task).start_import()
			enqueue.assert_called_once()
			self.assertEqual(enqueue.call_args.args[0], "client_akivision.client_akivision.api.data_import.run_inline_import")
			failed.clear()
			self.assertEqual(data_import.run_inline_import(task)["status"], "Success")
		self.assertEqual(attempts, [2, 3, 3])
		self.assertEqual(frappe.db.count("ToDo", {"description": token}), 2)

	def test_ambiguous_or_conflicting_company(self):
		with patch.object(frappe.defaults, "get_user_default", return_value=None), patch.object(
			frappe, "get_list", return_value=["Company A", "Company B"]
		):
			with self.assertRaises(frappe.ValidationError):
				legacy_ledger.resolve_company(None, None)
			with self.assertRaises(frappe.ValidationError):
				legacy_ledger.resolve_company("Company A", "Company B")

	def test_missing_business_number_flags_an_old_generated_number_in_the_same_company(self):
		company = uuid4().hex
		for target, field, prefix in (("Purchase Order", "custom_excel_order_no", "ROW"),
				("Stock Entry", "custom_excel_outbound_no", "EXCEL-OUT")):
			with self.subTest(target=target):
				frappe.get_doc({"doctype": target, "name": uuid4().hex, "company": company,
					field: f"{prefix}-2"}).db_insert()
				with self.assertRaises(frappe.ValidationError):
					legacy_ledger.check_old_document_number(target, company, field, prefix, 5, 2)
				legacy_ledger.check_old_document_number(target, company + "-other", field, prefix, 5, 2)

	def test_receipt_conflict_restarts_only_the_current_unit(self):
		task = frappe.get_doc({"doctype": "Data Import", "reference_doctype": "Purchase Receipt",
			"import_type": "Insert New Records"}).insert()
		token = uuid4().hex
		attempts = []
		def save(number):
			attempts.append(number)
			doc = frappe.get_doc({"doctype": "ToDo", "description": token}).insert()
			if len(attempts) == 2:
				raise frappe.QueryDeadlockError("test conflict")
			return doc.name

		rollback = frappe.db.rollback
		with patch.object(frappe.db, "commit", side_effect=lambda: frappe.db.savepoint("receipt_unit")), patch.object(
			frappe.db, "rollback", side_effect=lambda: rollback(save_point="receipt_unit")
		):
			result = import_rows.run(task, [([2], 2), ([3], 3)], save, retry_conflicts=True)
		self.assertEqual((result["status"], attempts), ("Success", [2, 3, 3]))
		self.assertEqual(frappe.db.count("ToDo", {"description": token}), 2)
		self.assertEqual(frappe.db.count("Data Import Log", {"data_import": task.name}), 2)

	def test_consecutive_failures_and_retry_keep_one_outcome_per_unit(self):
		task = frappe.get_doc({"doctype": "Data Import", "reference_doctype": "Item",
			"import_type": "Insert New Records"}).insert()
		token = uuid4().hex
		failing = {3, 5}
		def save(row):
			doc = frappe.get_doc({"doctype": "ToDo", "description": f"{token}-{row}"}).insert()
			if row in failing:
				frappe.throw(f"Invalid test row {row}")
			return doc.name

		# Model commits inside the outer test transaction so the fixtures roll back after the test.
		rollback = frappe.db.rollback
		with patch.object(frappe.db, "commit", side_effect=lambda: frappe.db.savepoint("import_unit")), patch.object(
			frappe.db, "rollback", side_effect=lambda: rollback(save_point="import_unit")
		):
			units = [([row], row) for row in (3, 5, 7)]
			self.assertEqual(import_rows.run(task, units, save)["status"], "Partial Success")
			logs = frappe.get_all("Data Import Log", filters={"data_import": task.name},
				fields=["success", "row_indexes"], order_by="log_index")
			self.assertEqual([(r.success, frappe.parse_json(r.row_indexes)) for r in logs],
				[(0, [3]), (0, [5]), (1, [7])])
			self.assertEqual(frappe.db.count("ToDo", {"description": ["like", f"{token}%"]}), 1)
			failing.clear()
			self.assertEqual(import_rows.run(task, units, save)["status"], "Success")
			self.assertEqual(task.payload_count, 3)
			self.assertEqual(frappe.db.count("Data Import Log", {"data_import": task.name}), 3)
			self.assertEqual(frappe.db.count("ToDo", {"description": ["like", f"{token}%"]}), 3)
