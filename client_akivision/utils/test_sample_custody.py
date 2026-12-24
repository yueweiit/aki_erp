"""Native warehouse, owner and quality movements, including the 10/8/5/3 acceptance case."""

import unittest

import frappe
from frappe.utils import add_days, flt, getdate, today

from client_akivision.utils import quality_release, supply_stock
from client_akivision.utils import sample_custody as custody
from client_akivision.utils import sample_loan_settings as config
from client_akivision.utils import test_rollout_workflow as rollout


class TestSampleCustody(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		rollout.TestNativeRollout.setUpClass()
		cls.fixture = rollout.TestNativeRollout()
		cls.company = cls.fixture.company
		cls.storage = cls.fixture.warehouses["Available"]
		cls.away = (
			frappe.get_doc(
				dict(
					doctype="Warehouse",
					company=cls.company.name,
					warehouse_name="Samples on Loan",
					custom_aki_stock_state="Available",
				)
			)
			.insert()
			.name
		)
		cls.company.update({config.SAMPLE: cls.storage, config.AWAY: cls.away})
		cls.company.save()

	@classmethod
	def tearDownClass(cls):
		rollout.TestNativeRollout.tearDownClass()

	def setUp(self):
		self.fixture.setUp()
		self.addCleanup(setattr, frappe.local, "lang", frappe.local.lang)
		frappe.local.lang = "en"  # Validation message assertions use the source language.
		self.item = self.fixture.item.name
		self.customer = self.fixture.customer.name
		self.supplier = self.fixture.supplier().name

	def tearDown(self):
		self.fixture.tearDown()

	def post(self, doctype, items, **values):
		doc = frappe.get_doc(dict(doctype=doctype, company=self.company.name, items=items, **values))
		doc.insert()
		doc.submit()
		return doc

	def borrow(self, qty, **row):
		return self.post(
			"Sample Loan In",
			[dict(item_code=self.item, qty=qty, **row)],
			supplier=self.supplier,
			party_type="Supplier",
			loan_date=today(),
		)

	def lend(self, qty, source=None, **row):
		return self.post(
			"Sample Loan Out",
			[dict(item_code=self.item, qty=qty, customer=self.customer, loan_in_item=source, **row)],
			loan_date=today(),
		)

	def qty(self, warehouse):
		return flt(frappe.db.get_value("Bin", {"item_code": self.item, "warehouse": warehouse}, "actual_qty"))

	def direct_receipts(self):
		company = frappe.get_doc("Company", self.company.name)
		company.update({"custom_aki_auto_delivery": 0, "custom_aki_quality_hold": 0})
		company.save()

	def movement(self, qty, source=None, target=None, date=None, posting_time=None, **fields):
		entry = frappe.new_doc("Stock Entry")
		purpose = (
			"Material Transfer" if source and target else ("Material Issue" if source else "Material Receipt")
		)
		entry.update(
			dict(
				company=self.company.name,
				stock_entry_type=purpose,
				purpose=purpose,
				posting_date=date or today(),
				set_posting_time=1,
			)
		)
		if posting_time:
			entry.posting_time = posting_time
		entry.append(
			"items",
			dict(
				item_code=self.item,
				qty=qty,
				s_warehouse=source,
				t_warehouse=target,
				basic_rate=10,
				allow_zero_valuation_rate=1,
				**fields,
			),
		)
		entry.insert()
		entry.submit()
		return entry

	def serial_item(self, count):
		frappe.db.set_single_value("Stock Settings", "enable_serial_and_batch_no_for_item", 1)
		item = frappe.copy_doc(self.fixture.item)
		item.item_code = "SAMPLE-REVIEW-" + frappe.generate_hash(length=8)
		item.has_serial_no = 1
		item.insert()
		self.item = item.name
		return [
			frappe.get_doc(
				dict(
					doctype="Serial No",
					serial_no="SN-" + frappe.generate_hash(length=8),
					item_code=self.item,
					company=self.company.name,
				)
			)
			.insert()
			.name
			for _ in range(count)
		]

	def second_storage(self):
		return (
			frappe.get_doc(
				dict(
					doctype="Warehouse",
					company=self.company.name,
					warehouse_name="Secondary Samples",
					custom_aki_is_sample_warehouse=1,
				)
			)
			.insert()
			.name
		)

	def test_per_line_warehouse_and_owned_machine_first_lending(self):
		from client_akivision.utils import sample_loan_ui, sample_units

		self.direct_receipts()
		second = self.second_storage()
		roles = config.get_sample_warehouses(self.company.name)
		self.assertEqual(set(roles["storages"]), {self.storage, second})
		self.assertIsNone(roles["storage"])
		for wh in (self.storage, second):
			self.movement(1, target=wh)
		with self.assertRaisesRegex(frappe.ValidationError, "select a sample warehouse"):
			self.lend(1)
		numbers = ["00037", "SN-0042"]
		out = self.post(
			"Sample Loan Out",
			[
				dict(source_warehouse=w, customer=self.customer, item_code=self.item, qty=1, sample_number=n)
				for w, n in zip((self.storage, second), numbers, strict=True)
			],
			loan_date=today(),
		)
		self.assertEqual(self.qty(self.away), 2)
		# A legacy loan may have no disposition and no stock left at its original warehouse.
		frappe.db.set_value("Sample Loan Out Item", out.items[1].name, "disposition", None)
		warehouse = frappe.get_doc("Warehouse", second)
		warehouse.set(config.MARK, 0)
		with self.assertRaisesRegex(frappe.ValidationError, "Reconcile existing sample stock"):
			warehouse.save()
		for row, number in zip(out.items, numbers, strict=True):
			self.assertEqual(row.loan_warehouse, self.away)
			self.assertEqual(sample_units.current(self.company.name, self.item, number).warehouse, self.away)
			self.assertFalse(row.serial_no)
		with self.assertRaises(frappe.ValidationError):
			self.lend(1, source_warehouse=second, sample_number=numbers[0])
		back = self.post(
			"Sample Loan Out Return",
			[dict(loan_out_item=r.name, qty=1) for r in out.items],
			sample_loan_out=out.name,
			return_date=today(),
		)
		self.assertEqual([r.source_warehouse for r in back.items], [self.storage, second])
		self.assertEqual([r.sample_number for r in back.items], numbers)
		self.assertEqual(
			sample_loan_ui.sample_numbers(self.company.name, self.item, second, outward=1),
			[{"value": numbers[1], "label": numbers[1]}],
		)
		self.assertFalse(
			set(roles["storages"]) & set(supply_stock.available_bins(self.company.name, self.item))
		)
		with self.assertRaises(frappe.ValidationError):
			self.lend(1, source_warehouse=second)
		with self.assertRaises(frappe.ValidationError):
			self.lend(1, source_warehouse=self.storage, sample_number=numbers[1])
		again = self.lend(1, source_warehouse=second, sample_number=numbers[1])
		frappe.db.savepoint("named_sample_in_use")
		with self.assertRaises(frappe.ValidationError):
			back.reload().cancel()
		frappe.db.rollback(save_point="named_sample_in_use")
		again.reload().cancel()
		back.reload().cancel()
		out.reload().cancel()
		self.assertIsNone(sample_units.current(self.company.name, self.item, numbers[0]))
		self.assertEqual((self.qty(self.storage), self.qty(second)), (1, 1))

	def test_body_number_follows_inspection_onward_lending_and_original_lender(self):
		from client_akivision.utils import sample_units

		second = self.second_storage()
		number = "SUP-0004"
		incoming = self.borrow(1, loan_warehouse=second, sample_number=number)

		def unit():
			return sample_units.current(self.company.name, self.item, number)

		self.assertEqual(unit().warehouse, self.fixture.warehouses["Quarantine"])
		with self.assertRaises(frappe.ValidationError):
			self.lend(1, source_warehouse=second, sample_number=number)
		receipt = frappe.get_doc("Stock Entry", incoming.stock_entry_reference)
		qi = self.fixture.inspect(receipt, 1, 1)
		release = frappe.get_doc(quality_release.make_release(qi.name, 1)).insert().submit()
		self.assertEqual((release.items[0].t_warehouse, unit().warehouse), (second, second))
		out = self.lend(1, source_warehouse=second, sample_number=number)
		self.assertEqual(out.items[0].loan_in_item, incoming.items[0].name)
		self.post(
			"Sample Loan Out Return",
			[dict(loan_out_item=out.items[0].name, qty=1)],
			sample_loan_out=out.name,
			return_date=today(),
		)
		back = self.post(
			"Sample Loan In Return",
			[dict(loan_in_item=incoming.items[0].name, qty=1)],
			sample_loan_in=incoming.name,
			return_date=today(),
		)
		self.assertEqual(back.items[0].sample_number, number)
		self.assertFalse(unit().warehouse)
		self.movement(1, target=second)
		with self.assertRaisesRegex(frappe.ValidationError, "unavailable for the selected warehouse"):
			self.lend(1, source_warehouse=second, sample_number=number)
		back.cancel()
		self.assertEqual(unit().warehouse, second)

	def test_scan_new_native_serial_at_receipt_and_reject_quantity_for_labelled_samples(self):
		self.direct_receipts()
		with self.assertRaisesRegex(frappe.ValidationError, "quantity of one"):
			self.borrow(2, sample_number="00193")
		self.serial_item(0)
		number = "SCAN-" + frappe.generate_hash(length=9)
		doc = self.borrow(1, sample_number=number)
		self.assertEqual(doc.reload().items[0].serial_no, number)
		self.assertEqual(frappe.db.get_value("Serial No", number, "warehouse"), self.storage)
		self.assertEqual(self.lend(1, sample_number=number).items[0].serial_no, number)

	def test_sales_serial_choices_keep_warehouse_owner_and_user_permissions(self):
		from client_akivision.utils.sample_loan_ui import sample_numbers

		self.direct_receipts()
		second = self.second_storage()
		self.serial_item(0)
		item = frappe.get_doc("Item", self.item)
		item.serial_no_series = f"QA-LEND-{frappe.generate_hash(length=8)}-.#####"
		item.save()
		self.movement(2, target=self.storage)
		self.movement(1, target=second)
		owned = frappe.get_all(
			"Serial No", filters={"item_code": self.item, "warehouse": self.storage},
			order_by="name asc", pluck="name",
		)
		elsewhere = frappe.db.get_value("Serial No", {"item_code": self.item, "warehouse": second}, "name")
		self.assertEqual(len(owned), 2)
		self.assertTrue(elsewhere)
		borrowed = f"QA-BORROWED-{frappe.generate_hash(length=8)}"
		self.borrow(1, sample_number=borrowed, loan_warehouse=self.storage)
		user = frappe.get_doc({
			"doctype": "User", "email": f"sample-picker-{frappe.generate_hash(length=10)}@example.test",
			"first_name": "Sample picker", "send_welcome_email": 0, "roles": [{"role": "Sales User"}],
		}).insert().name

		def choices(warehouse, txt=""):
			return [
				choice["value"]
				for choice in sample_numbers(self.company.name, self.item, warehouse, outward=1, txt=txt)
			]

		self.assertEqual(set(choices(self.storage)), {*owned, borrowed})
		frappe.set_user(user)
		self.assertTrue(frappe.has_permission("Sample Loan Out", "create"))
		self.assertFalse(frappe.has_permission("Serial No", "read"))
		self.assertEqual(choices(self.storage), owned)
		self.assertEqual(choices(self.storage, borrowed), [])
		self.assertEqual(choices(second), [elsewhere])
		self.assertFalse(frappe.has_permission("Serial No", "read"))

		frappe.set_user("Administrator")
		frappe.get_doc({
			"doctype": "User Permission", "user": user, "allow": "Warehouse", "for_value": self.storage,
			"apply_to_all_doctypes": 0, "applicable_for": "Sample Loan Out",
		}).insert()
		frappe.set_user(user)
		self.assertEqual(choices(self.storage), owned)
		self.assertEqual(choices(second), [])

		frappe.set_user("Administrator")
		frappe.get_doc({
			"doctype": "User Permission", "user": user, "allow": "Serial No", "for_value": owned[0],
			"apply_to_all_doctypes": 0, "applicable_for": "Serial No",
		}).insert()
		frappe.set_user(user)
		self.assertEqual(choices(self.storage), owned[:1])

	def test_item_rename_preserves_unit_identity_and_previous_stock_entry(self):
		from frappe.model.rename_doc import rename_doc
		from client_akivision.utils import sample_units

		self.direct_receipts()
		self.movement(2, target=self.storage)
		out = self.lend(1, sample_number="Self-001")
		self.item = rename_doc("Item", self.item, self.item + "-R", show_alert=False, rebuild_search=False)
		unit = sample_units.current(self.company.name, self.item, "SELF-001")
		self.assertEqual(unit.stock_entry, out.stock_entry_reference)
		with self.assertRaisesRegex(frappe.ValidationError, "unavailable"):
			self.lend(1, sample_number="self-001")
		back = self.post(
			"Sample Loan Out Return",
			[dict(loan_out_item=out.items[0].name, qty=1)],
			sample_loan_out=out.name,
			return_date=today(),
		)
		from client_akivision.client_akivision.report.sample_loan_out_list.sample_loan_out_list import execute

		rows = execute({"company": self.company.name, "item_code": self.item})[1]
		self.assertIn(self.storage, next(r["current_location"] for r in rows if r["indent"]))
		back.cancel()
		self.assertEqual(sample_units.current(self.company.name, self.item, "self-001").name, unit.name)
		out.reload().cancel()
		self.assertEqual(self.qty(self.storage), 2)
		self.assertIsNone(sample_units.current(self.company.name, self.item, "Self-001"))

	def test_cancel_matches_case_but_keeps_fullwidth_and_accented_labels_separate(self):
		from client_akivision.utils import sample_units

		self.direct_receipts()
		ascii_loan = self.borrow(1, sample_number="QA-A01")
		others = [self.borrow(1, sample_number=n) for n in ("QA-Ａ01", "QA-Á01")]
		out = self.lend(1, sample_number="qa-a01")
		out.cancel()
		self.assertEqual(
			sample_units.current(self.company.name, self.item, "qa-a01").stock_entry,
			ascii_loan.stock_entry_reference,
		)
		ascii_loan.reload().cancel()
		self.assertIsNone(sample_units.current(self.company.name, self.item, "QA-A01"))
		for loan in others:
			unit = sample_units.current(self.company.name, self.item, loan.items[0].sample_number)
			self.assertEqual((unit.stock_entry, unit.warehouse), (loan.stock_entry_reference, self.storage))
		self.assertEqual(self.qty(self.storage), 2)

	def test_migration_fills_existing_ledger_keys_without_reidentifying_the_units(self):
		from client_akivision.patches.v0_0_1.stabilize_sample_unit_identity import backfill_identities
		from client_akivision.utils import sample_units

		self.direct_receipts()
		first, second = [self.borrow(1, sample_number=n) for n in ("QA-A3", "QA-Ａ3")]
		unit = sample_units.current(self.company.name, self.item, "QA-A3")
		detail = frappe.get_doc("Stock Entry", first.stock_entry_reference).items[0]
		modified = frappe.db.get_value(sample_units.UNIT, unit.name, "modified")
		frappe.db.set_value(sample_units.UNIT, unit.name, "number_key", None, update_modified=False)
		frappe.db.set_value(
			detail.doctype, detail.name, sample_units.MOVEMENT_KEY, None, update_modified=False
		)
		for _ in range(2):
			backfill_identities()
			self.assertEqual(sample_units.current(self.company.name, self.item, "qa-A3").name, unit.name)
			self.assertEqual(
				frappe.db.get_value(detail.doctype, detail.name, sample_units.MOVEMENT_KEY),
				sample_units.number_key("QA-A3"),
			)
			self.assertEqual(frappe.db.get_value(sample_units.UNIT, unit.name, "modified"), modified)
		frappe.db.set_value(sample_units.UNIT, unit.name, "stock_entry", second.stock_entry_reference)
		with self.assertRaisesRegex(frappe.ValidationError, "Check the stock voucher"):
			backfill_identities()

	def test_saved_warehouses_require_a_new_physical_choice_and_use_current_away(self):
		from client_akivision.utils import sample_units

		self.direct_receipts()
		second = self.second_storage()
		draft = frappe.get_doc(
			dict(
				doctype="Sample Loan In",
				company=self.company.name,
				loan_date=today(),
				supplier=self.supplier,
				items=[dict(item_code=self.item, loan_warehouse=second, qty=1, sample_number="0007")],
			)
		).insert()
		wh = frappe.get_doc("Warehouse", second)
		wh.set(config.MARK, 0)
		wh.save()
		with self.assertRaisesRegex(frappe.ValidationError, "select a sample warehouse"):
			draft.reload().submit()
		self.assertEqual(draft.reload().items[0].sample_number, "0007")
		draft.items[0].loan_warehouse = self.storage
		draft.submit()
		out = frappe.get_doc(
			dict(
				doctype="Sample Loan Out",
				company=self.company.name,
				loan_date=today(),
				items=[dict(customer=self.customer, item_code=self.item, qty=1, sample_number="0007")],
			)
		).insert()
		self.assertEqual(out.items[0].loan_warehouse, self.away)
		company = frappe.get_doc("Company", self.company.name)
		company.set(config.AWAY, second)
		company.save()
		out.reload().submit()
		self.assertEqual(out.reload().items[0].loan_warehouse, second)
		self.assertEqual((self.qty(self.away), self.qty(second)), (0, 1))
		self.assertEqual(sample_units.current(self.company.name, self.item, "0007").warehouse, second)

	def test_numbered_sample_requires_a_whole_inspection_result(self):
		ordinary = self.borrow(1)
		receipt = frappe.get_doc("Stock Entry", ordinary.stock_entry_reference)
		split = self.fixture.inspect(receipt, 1, 0.5)
		self.assertEqual((split.custom_accepted_qty, split.custom_rejected_qty), (0.5, 0.5))
		for number, serialized in (("MACHINE-17", False), ("NATIVE-17", True)):
			if serialized:
				self.serial_item(0)
			receipt = frappe.get_doc(
				"Stock Entry", self.borrow(1, sample_number=number).stock_entry_reference
			)
			for inspected, accepted in ((1, 0.5), (0.5, 0.5)):
				with self.assertRaisesRegex(frappe.ValidationError, "one whole unit"):
					self.fixture.inspect(receipt, inspected, accepted)
			accepted = int(serialized)
			qi = self.fixture.inspect(receipt, 1, accepted)
			release = (
				frappe.get_doc(quality_release.make_release(qi.name, accepted, 1 - accepted))
				.insert()
				.submit()
			)
			target = self.storage if accepted else self.fixture.warehouses["Rejected"]
			self.assertEqual(release.items[0].t_warehouse, target)

	def test_onward_source_picker_returns_only_available_origin_balance(self):
		from client_akivision.utils.sample_loan_ui import loan_rows

		second = self.second_storage()
		pending = self.borrow(1, loan_warehouse=self.storage)
		self.direct_receipts()
		fully_lent = self.borrow(1, loan_warehouse=self.storage)
		self.lend(1, fully_lent.items[0].name, source_warehouse=self.storage)
		other = self.borrow(2, loan_warehouse=second)
		partial = self.borrow(3, loan_warehouse=self.storage)
		self.lend(1, partial.items[0].name, source_warehouse=self.storage)
		self.movement(1, target=self.storage)
		filters = {"company": self.company.name, "item_code": self.item, "loan_date": today(), "onward": 1}

		def sources(**values):
			return loan_rows("Sample Loan In Item", "", "name", 0, 1, {**filters, **values})

		self.assertEqual(sources(), [])
		self.assertEqual(
			[(r[0], r[-1]) for r in sources(warehouse=self.storage)], [(partial.items[0].name, 2)]
		)
		self.assertEqual([r[0] for r in sources(warehouse=second)], [other.items[0].name])
		# Returning a quarantined sample uses the original loan, independent of onward availability.
		self.assertEqual([r[0] for r in sources(parent=pending.name)], [pending.items[0].name])

	def test_import_selects_line_storage_and_preserves_text_machine_number(self):
		from unittest.mock import patch

		from frappe.core.doctype.file.file import File

		from client_akivision.client_akivision.api import data_import
		from client_akivision.utils.test_customer_numbering import TestCustomerNumbering

		self.direct_receipts()
		second = self.second_storage()
		url, content = TestCustomerNumbering().workbook(
			["供应商", "物料编码", "数量", "存放样品仓", "序列号 / 机身号"],
			[[self.supplier, self.item, 1, second, "00017"]],
		)
		read_file = File.get_content

		def read(file, *args, **kwargs):
			return content if file.file_url == url else read_file(file, *args, **kwargs)

		with patch.object(File, "get_content", read):

			def load():
				return data_import.import_sample_loan_excel(url, self.company.name, "Sample Loan In")["names"]

			names = load()
			self.assertEqual(load(), names)
		doc = frappe.get_doc("Sample Loan In", names[0])
		self.assertFalse(doc.loaned_by)
		self.assertEqual((doc.items[0].loan_warehouse, doc.items[0].sample_number), (second, "00017"))
		doc.submit()
		self.assertEqual(self.qty(second), 1)
		with self.assertRaises(frappe.ValidationError):
			self.borrow(1, loan_warehouse=self.storage, sample_number="00017")

	def test_excel_displayed_machine_number_in_ledger_native_preview_and_import(self):
		from io import BytesIO
		from unittest.mock import patch
		from frappe.core.doctype.file.file import File
		from openpyxl import load_workbook
		from client_akivision.client_akivision.api import data_import
		from client_akivision.utils.test_customer_numbering import TestCustomerNumbering

		self.direct_receipts()
		self.movement(1, target=self.storage)
		url, contents = TestCustomerNumbering().workbook(
			["供应商", "物料编码", "数量", "存放样品仓", "机身号", "公司", "客户"],
			[[self.supplier, self.item, 1, self.storage, 17, self.company.name, self.customer]],
		)
		book = load_workbook(BytesIO(contents))
		cell = book.active["E2"]
		cell.number_format = book.active["C2"].number_format = "00000"

		def contents_for(file):
			self.assertEqual(file.file_url, url)
			stream = BytesIO()
			book.save(stream)
			return stream.getvalue()

		def native(doctype):
			mapping = {"1": "items.item_code", "2": "items.qty", "5": "company"}
			if doctype == "Sample Loan In":
				mapping.update({"0": "supplier", "3": "items.loan_warehouse"})
			else:
				mapping.update({"6": "items.customer", "3": "items.source_warehouse"})
			task = frappe.get_doc(
				dict(
					doctype="Data Import",
					reference_doctype=doctype,
					import_type="Insert New Records",
					import_file=url,
					template_options=frappe.as_json({"column_to_field_map": mapping}),
				)
			)
			return task.get_importer()

		with patch.object(File, "get_content", contents_for):
			for dt in ("Sample Loan In", "Sample Loan Out"):
				importer = native(dt)
				source = importer.import_file
				self.assertEqual(source.get_data_for_import_preview().data[0][5], "00017")
				created = importer.insert_record(source.get_payloads_for_import()[0].doc)
				self.assertEqual((created.items[0].sample_number, created.items[0].qty), ("00017", 1))
			task = data_import.create_inline_import("Sample Loan In")["name"]
			self.addCleanup(frappe.db.delete, "Data Import Log", {"data_import": task})
			preview = data_import.preview_inline_import(task, url)
			self.assertEqual(preview.data[0][5], "00017")
			result = data_import.run_inline_import(task)
			status = data_import.get_inline_import_status(task)
			self.assertEqual((status["status"], status["success"], status["total"]), ("Success", 1, 1))
			self.assertEqual(data_import.run_inline_import(task)["status"], "Success")
			loan = frappe.get_doc("Sample Loan In", result["names"][0])
			self.assertEqual(loan.items[0].sample_number, "00017")
			frappe.db.set_value("Sample Loan In Item", loan.items[0].name, "sample_number", "17")
			with self.assertRaisesRegex(frappe.ValidationError, "differs from the workbook"):
				data_import.import_sample_loan_excel(url, self.company.name, "Sample Loan In")
			for value, style in [(17, "00-000"), (1234567890123456, "General"), ("=10+7", "00000")]:
				cell.value, cell.number_format = value, style
				warnings = native("Sample Loan Out").import_file.get_warnings()
				warning = next(w for w in warnings if w.get("code") == "sample_number_format")
				self.assertIn("row 2, column 5", warning["message"])
				with self.assertRaisesRegex(frappe.ValidationError, "Enter it as text"):
					data_import.import_sample_loan_excel(url, self.company.name, "Sample Loan In")

	def test_manual_transfer_can_use_only_company_stock_and_reconciliation_keeps_lender_balance(self):
		self.direct_receipts()
		target = (
			frappe.get_doc(
				dict(
					doctype="Warehouse",
					company=self.company.name,
					warehouse_name="Ordinary Sample Test",
					custom_aki_stock_state="Available",
				)
			)
			.insert()
			.name
		)
		original = self.borrow(3)
		self.movement(2, target=self.storage)
		self.movement(2, self.storage, target)
		frappe.db.savepoint("before_foreign_transfer")
		with self.assertRaisesRegex(frappe.ValidationError, "borrowed samples"):
			self.movement(1, self.storage, target)
		frappe.db.rollback(save_point="before_foreign_transfer")
		self.assertEqual((self.qty(self.storage), self.qty(target)), (3, 2))
		count = frappe.get_doc(
			dict(
				doctype="Stock Reconciliation",
				company=self.company.name,
				purpose="Stock Reconciliation",
				items=[dict(item_code=self.item, warehouse=self.storage, qty=2, valuation_rate=10)],
			)
		)
		count.insert()
		with self.assertRaisesRegex(frappe.ValidationError, "borrowed samples"):
			count.submit()
		frappe.db.rollback(save_point="before_foreign_transfer")
		self.assertEqual(custody.positions(original.items)[original.items[0].name][self.storage], 3)

	def test_serial_selection_cannot_consume_an_external_unit_from_mixed_stock(self):
		self.direct_receipts()
		owned, borrowed = self.serial_item(2)
		self.borrow(1, serial_no=borrowed)
		self.movement(1, target=self.storage, serial_no=owned, use_serial_batch_fields=1)
		frappe.db.savepoint("before_serial_issue")
		with self.assertRaisesRegex(frappe.ValidationError, "borrowed samples"):
			self.movement(1, source=self.storage, serial_no=borrowed, use_serial_batch_fields=1)
		frappe.db.rollback(save_point="before_serial_issue")
		self.movement(1, source=self.storage, serial_no=owned, use_serial_batch_fields=1)
		self.assertEqual(frappe.db.get_value("Serial No", borrowed, "warehouse"), self.storage)

	def test_grouped_historical_serials_can_be_returned_independently(self):
		self.direct_receipts()
		serials = self.serial_item(2)
		loan = frappe.get_doc(
			dict(
				doctype="Sample Loan In",
				company=self.company.name,
				party_type="Supplier",
				supplier=self.supplier,
				loan_date=today(),
				items=[dict(item_code=self.item, qty=1, serial_no=sn) for sn in serials],
			)
		).insert()
		# The previous controller grouped both serials in one native receipt detail.
		receipt = frappe.new_doc("Stock Entry")
		receipt.update(
			dict(
				company=self.company.name,
				stock_entry_type="Sample Loan In",
				purpose="Material Receipt",
				custom_akivision_sample_loan_doctype=loan.doctype,
				custom_akivision_sample_loan_doc=loan.name,
			)
		)
		receipt.append(
			"items",
			dict(
				t_warehouse=self.storage,
				item_code=self.item,
				qty=2,
				allow_zero_valuation_rate=1,
				serial_no="\n".join(serials),
				use_serial_batch_fields=1,
			),
		)
		with custody.posting_sample(loan):
			receipt.insert()
			receipt.submit()
		frappe.db.set_value(loan.doctype, loan.name, dict(stock_entry_reference=receipt.name, docstatus=1))
		loan.reload()
		self.assertEqual([b[self.storage] for b in custody.positions(loan.items).values()], [1, 1])
		for row in loan.items:
			self.post(
				"Sample Loan In Return",
				[dict(loan_in_item=row.name, qty=1)],
				sample_loan_in=loan.name,
				return_date=today(),
			)
		self.assertEqual((self.qty(self.storage), loan.reload().returned_qty), (0, 2))

	def test_protected_batch_and_sales_delivery(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

		self.direct_receipts()
		frappe.db.set_single_value("Stock Settings", "enable_serial_and_batch_no_for_item", 1)
		item = frappe.copy_doc(self.fixture.item)
		item.item_code = "SAMPLE-BATCH-" + frappe.generate_hash(length=8)
		item.has_batch_no = 1
		item.insert()
		self.item = item.name

		def new_batch():
			return (
				frappe.get_doc(
					dict(doctype="Batch", item=self.item, batch_id="B-" + frappe.generate_hash(length=8))
				)
				.insert()
				.name
			)

		foreign, owned = new_batch(), new_batch()
		self.borrow(2, batch_no=foreign)
		# Native batch valuation looks up receipts preceding the issue's posting time.
		self.movement(
			2, target=self.storage, batch_no=owned, use_serial_batch_fields=1, posting_time="00:01:00"
		)
		frappe.db.savepoint("before_batch_issue")
		with self.assertRaisesRegex(frappe.ValidationError, "borrowed samples"):
			self.movement(1, source=self.storage, batch_no=foreign, use_serial_batch_fields=1)
		frappe.db.rollback(save_point="before_batch_issue")
		self.movement(
			2, source=self.storage, batch_no=owned, use_serial_batch_fields=1, posting_time="00:02:00"
		)
		order = self.fixture.order(
			1,
			items=[dict(item_code=self.item, qty=1, rate=100, warehouse=self.storage, delivery_date=today())],
		)
		note = make_delivery_note(order.name)
		note.items[0].update(dict(warehouse=self.storage, batch_no=foreign, use_serial_batch_fields=1))
		note.insert()
		with self.assertRaisesRegex(frappe.ValidationError, "borrowed samples"):
			note.submit()

	def test_return_dates_follow_both_loan_and_actual_posting(self):
		self.direct_receipts()
		earlier = add_days(today(), -2)
		self.movement(2, target=self.storage, date=earlier)
		incoming = self.borrow(1)
		with self.assertRaisesRegex(frappe.ValidationError, "return date"):
			self.post(
				"Sample Loan In Return",
				[dict(loan_in_item=incoming.items[0].name, qty=1)],
				sample_loan_in=incoming.name,
				return_date=earlier,
			)
		# Legacy source dates can be older than the native stock receipt.
		frappe.db.set_value(incoming.doctype, incoming.name, "loan_date", earlier)
		with self.assertRaisesRegex(frappe.ValidationError, "return date"):
			self.post(
				"Sample Loan In Return",
				[dict(loan_in_item=incoming.items[0].name, qty=1)],
				sample_loan_in=incoming.name,
				return_date=earlier,
			)
		outgoing = self.lend(1, incoming.items[0].name)
		with self.assertRaisesRegex(frappe.ValidationError, "return date"):
			self.post(
				"Sample Loan Out Return",
				[dict(loan_out_item=outgoing.items[0].name, qty=1)],
				sample_loan_out=outgoing.name,
				return_date=earlier,
			)

	def test_summary_includes_away_stock_once_and_return_location_follows_owner(self):
		import json

		from client_akivision.client_akivision.report.sample_loan_out_list.sample_loan_out_list import (
			execute as out_report,
		)
		from client_akivision.client_akivision.report.summary_calculation.summary_calculation import (
			execute as summary,
		)

		def item_summary():
			columns, rows = summary({"company": self.company.name})
			return dict(
				zip(
					(c["fieldname"] for c in columns), next(r for r in rows if r[0] == self.item), strict=True
				)
			)

		self.direct_receipts()
		incoming = self.borrow(3)
		row = item_summary()
		self.assertEqual(
			(row["sample_qty"], row["loan_in_qty"], row["total_qty"], row["status"]), (3, 3, 3, "有库存")
		)
		report_file = frappe.get_app_path(
			"client_akivision",
			"client_akivision",
			"report",
			"summary_calculation",
			"summary_calculation.json",
		)
		with open(report_file, encoding="utf-8") as report:
			frappe.db.set_value("Report", "Summary Calculation", "query", json.load(report)["query"])
		self.assertEqual(item_summary(), row)
		outgoing = self.lend(3, incoming.items[0].name)
		self.post(
			"Sample Loan Out Return",
			[dict(loan_out_item=outgoing.items[0].name, qty=3)],
			sample_loan_out=outgoing.name,
			return_date=today(),
		)

		def reported():
			return next(
				r
				for r in out_report(dict(company=self.company.name, item_code=self.item))[1]
				if r.get("indent") == 1
			)

		partial = self.post(
			"Sample Loan In Return",
			[dict(loan_in_item=incoming.items[0].name, qty=2)],
			sample_loan_in=incoming.name,
			return_date=today(),
		)
		self.assertIn(self.storage + " (1", reported()["current_location"])
		self.assertIn("original lender (2", reported()["current_location"])
		partial.cancel()
		owner_return = self.post(
			"Sample Loan In Return",
			[dict(loan_in_item=incoming.items[0].name, qty=3)],
			sample_loan_in=incoming.name,
			return_date=today(),
		)
		self.assertIn("original lender", reported()["current_location"])
		self.assertIn(self.storage, reported()["receipt_locations"])
		owner_return.cancel()
		self.assertIn(self.storage, reported()["current_location"])
		self.post(
			"Sample Loan In Return",
			[dict(loan_in_item=incoming.items[0].name, qty=3)],
			sample_loan_in=incoming.name,
			return_date=today(),
		)
		self.movement(3, target=self.storage)
		self.lend(3)
		row = item_summary()
		self.assertEqual((row["sample_qty"], row["loan_out_qty"], row["total_qty"]), (0, 3, 3))

	def test_backdated_return_preserves_already_posted_onward_loan(self):
		self.direct_receipts()
		dates = [add_days(today(), offset) for offset in (-5, -4, -3, -2)]
		self.movement(2, target=self.storage, date=dates[0])
		incoming = self.post(
			"Sample Loan In",
			[dict(item_code=self.item, qty=1)],
			supplier=self.supplier,
			party_type="Supplier",
			loan_date=dates[0],
		)
		origin = incoming.items[0].name
		out = self.post(
			"Sample Loan Out",
			[dict(item_code=self.item, qty=1, customer=self.customer, loan_in_item=origin)],
			loan_date=dates[2],
		)
		self.post(
			"Sample Loan Out Return",
			[dict(loan_out_item=out.items[0].name, qty=1)],
			sample_loan_out=out.name,
			return_date=dates[3],
		)
		with self.assertRaisesRegex(frappe.ValidationError, "still on loan"):
			self.post(
				"Sample Loan In Return",
				[dict(loan_in_item=origin, qty=1)],
				sample_loan_in=incoming.name,
				return_date=dates[1],
			)
		self.post(
			"Sample Loan In Return",
			[dict(loan_in_item=origin, qty=1)],
			sample_loan_in=incoming.name,
			return_date=today(),
		)
		self.assertEqual(self.qty(self.storage), 2)

	def test_workbook_returns_post_only_the_opening_balance(self):
		from unittest.mock import patch

		from frappe.core.doctype.file.file import File

		from client_akivision.client_akivision.api import data_import
		from client_akivision.utils.test_customer_numbering import TestCustomerNumbering

		self.direct_receipts()
		self.movement(4, target=self.storage, date=add_days(today(), -5))
		for doctype, party, label in (
			("Sample Loan Out", self.customer, "客户"),
			("Sample Loan In", self.supplier, "供应商"),
		):
			headers = [label, "型号", "物料编码", "数量", "归还数量", "归还日期", "状态", "借用日期"]
			date = add_days(today(), -2)
			url, content = TestCustomerNumbering().workbook(
				headers,
				[
					[party, self.item, self.item, 10, 6, date, "部分归还", add_days(today(), -3)],
					[party, self.item, self.item, 2, None, date, "已还", add_days(today(), -3)],
				],
			)
			read_file = File.get_content

			def read_workbook(file, *args, **kwargs):
				if file.file_url == url:
					return content
				return read_file(file, *args, **kwargs)

			with patch.object(File, "get_content", read_workbook):

				def run():
					return data_import.import_sample_loan_excel(
						url, company=self.company.name, doctype=doctype
					)["names"]

				names = run()
				self.assertEqual(run(), names)
				doc = frappe.get_doc(doctype, names[0])
				# The first release imported drafts without a confirmed opening balance.
				frappe.db.set_value(
					doc.items[0].doctype,
					doc.items[0].name,
					{"historical_loan_qty": 0, "historical_returned_qty": 0, "historical_return_date": None},
				)
				with self.assertRaisesRegex(frappe.ValidationError, "Re-import"):
					doc.reload().submit()
				self.assertEqual(run(), names)
				doc.reload()
				self.assertEqual(
					(doc.total_qty, doc.returned_qty, getdate(doc.items[0].return_date)),
					(10, 6, getdate(date)),
				)
				doc.submit()
				entry = frappe.get_doc("Stock Entry", doc.stock_entry_reference)
				self.assertEqual(
					(entry.items[0].transfer_qty, str(entry.posting_date), doc.reload().status),
					(4, str(date), "Partially Returned"),
				)
				archive = frappe.get_doc(doctype, names[1]).submit()
				self.assertFalse(archive.stock_entry_reference)
				self.assertEqual((archive.returned_qty, archive.status), (2, "Returned"))
				inward = doctype == "Sample Loan In"
				parent_field, row_field = (
					("sample_loan_in", "loan_in_item") if inward else ("sample_loan_out", "loan_out_item")
				)
				back = self.post(
					doctype + " Return",
					[{row_field: doc.items[0].name, "qty": 4}],
					**{parent_field: doc.name, "return_date": today()},
				)
				self.assertEqual(doc.reload().returned_qty, 10)
				back.cancel()
				self.assertEqual(
					(doc.reload().returned_qty, getdate(doc.items[0].return_date)), (6, getdate(date))
				)
				doc.cancel()
				self.assertEqual(run(), names)
		self.assertEqual((self.qty(self.storage), self.qty(self.away)), (4, 0))

	def test_converted_company_sample_uses_customer_reference_and_avoids_second_shipment(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

		from client_akivision.utils import automatic_delivery

		serial = self.serial_item(1)[0]
		receipt = self.movement(
			1, target=self.fixture.warehouses["Quarantine"], serial_no=serial, use_serial_batch_fields=1
		)
		qi = self.fixture.inspect(receipt, 1, 1)
		entry = frappe.get_doc(quality_release.make_release(qi.name, 1, accepted_warehouse=self.storage))
		entry.items[0].update(dict(serial_no=serial, use_serial_batch_fields=1))
		entry.insert()
		entry.submit()
		out = self.lend(1, serial_no=serial)
		with self.assertRaisesRegex(frappe.ValidationError, "purchase order number"):
			out.convert_to_sales([serial])
		(order,) = out.convert_to_sales([serial], {self.customer: "SAMPLE-QA-PO"})
		so = frappe.get_doc("Sales Order", order)
		self.assertEqual((so.docstatus, so.po_no, so.items[0].warehouse), (1, "SAMPLE-QA-PO", self.away))
		self.assertEqual(out.reload().status, "Converted to Sales")
		self.assertTrue(automatic_delivery.process(order)["skipped"])
		self.assertFalse(frappe.db.exists("Delivery Note Item", {"against_sales_order": order}))
		with self.assertRaisesRegex(frappe.ValidationError, "lent serial"):
			automatic_delivery.resume(order)
		with self.assertRaises(frappe.ValidationError):
			out.convert_to_sales([serial], {self.customer: "DUPLICATE"})
		note = make_delivery_note(order)
		note.items[0].update(dict(serial_no=serial, use_serial_batch_fields=1))
		note.insert()
		note.submit()
		self.assertEqual(
			(note.items[0].warehouse, self.qty(self.away), so.reload().per_delivered), (self.away, 0, 100)
		)

	def test_quarantine_onward_partial_receipt_and_owner_return(self):
		ordinary = (
			frappe.get_doc(
				dict(
					doctype="Warehouse",
					company=self.company.name,
					warehouse_name="Ordinary Finished Stock",
					custom_aki_stock_state="Available",
				)
			)
			.insert()
			.name
		)
		incoming = self.borrow(10)
		origin = incoming.items[0].name
		receipt = frappe.get_doc("Stock Entry", incoming.stock_entry_reference)
		self.assertEqual(receipt.items[0].t_warehouse, self.fixture.warehouses["Quarantine"])
		with self.assertRaises(frappe.ValidationError):
			self.lend(1, origin)
		qi = self.fixture.inspect(receipt, 10, 8)
		release = frappe.get_doc(quality_release.make_release(qi.name, 8, 2)).insert()
		release.submit()
		frappe.db.savepoint("after_sample_inspection")
		with self.assertRaisesRegex(frappe.ValidationError, "borrowed samples"):
			self.movement(1, self.storage, ordinary)
		frappe.db.rollback(save_point="after_sample_inspection")
		self.assertEqual((self.qty(ordinary), self.qty(self.storage)), (0, 8))
		out = self.lend(5, origin)
		with self.assertRaises(frappe.ValidationError):
			self.lend(1)
		back = self.post(
			"Sample Loan Out Return",
			[dict(loan_out_item=out.items[0].name, qty=3)],
			sample_loan_out=out.name,
			return_date=today(),
		)
		self.assertEqual(
			(self.qty(self.storage), self.qty(self.away), self.qty(self.fixture.warehouses["Rejected"])),
			(6, 2, 2),
		)
		self.assertEqual(out.reload().returned_qty, 3)
		self.assertEqual(out.status, "Partially Returned")
		from client_akivision.client_akivision.report.sample_loan_in_list.sample_loan_in_list import (
			execute as in_report,
		)
		from client_akivision.client_akivision.report.sample_loan_out_list.sample_loan_out_list import (
			execute as out_report,
		)

		query = {"company": self.company.name, "item_code": self.item}
		line = next(r for r in in_report(query)[1] if r["indent"] == 1)
		self.assertEqual(
			(line["in_storage"], line["on_loan"], line["in_rejection"], line["owed"]), (6, 2, 2, 10)
		)
		self.assertIn(self.customer, line["borrower"])
		sent = next(r for r in out_report(query)[1] if r["indent"] == 1)
		self.assertEqual(
			(sent["returned_qty"], sent["outstanding"], sent["original_owner"]), (3, 2, self.supplier)
		)
		self.assertIn(self.storage, sent["current_location"])
		self.assertIn(self.away, sent["current_location"])
		from client_akivision.client_akivision.api.operations_kpi import get_inventory_excluded_warehouses
		from client_akivision.client_akivision.report.summary_calculation.summary_calculation import (
			execute as summary,
		)

		columns, totals = summary(
			{"company": self.company.name, "internal_model": self.fixture.item.custom_internal_model}
		)
		names = [col["fieldname"] for col in columns]
		item_total = next(v for v in totals if v[names.index("item_code")] == self.item)
		self.assertEqual(
			(item_total[names.index("sample_qty")], item_total[names.index("loan_out_qty")]), (6, 2)
		)
		self.assertEqual(get_inventory_excluded_warehouses(self.company.name), [self.away])
		self.assertNotIn(self.storage, supply_stock.available_bins(self.company.name, self.item))
		self.assertNotIn(self.away, supply_stock.available_bins(self.company.name, self.item))
		from client_akivision.utils import automatic_delivery

		order = self.fixture.order(2)
		result = automatic_delivery.process(order.name)
		self.assertTrue(result["draft"])
		self.assertFalse(result["delivery_note"])
		self.assertFalse(
			frappe.db.exists("Stock Reservation Entry", {"voucher_no": order.name, "docstatus": 1})
		)
		self.assertEqual((self.qty(self.storage), self.qty(self.away)), (6, 2))
		frappe.db.savepoint("sample_reverse")
		with self.assertRaises(frappe.ValidationError):
			release.cancel()
		frappe.db.rollback(save_point="sample_reverse")
		with self.assertRaises(frappe.ValidationError):
			self.post(
				"Sample Loan In Return",
				[dict(loan_in_item=origin, qty=7)],
				sample_loan_in=incoming.name,
				return_date=today(),
			)
		owner_return = self.post(
			"Sample Loan In Return",
			[dict(loan_in_item=origin, qty=6)],
			sample_loan_in=incoming.name,
			return_date=today(),
		)
		self.assertEqual(incoming.reload().returned_qty, 6)
		self.assertEqual(self.qty(self.storage), 0)
		owner_return.cancel()
		back.cancel()
		self.assertEqual((self.qty(self.storage), self.qty(self.away)), (3, 5))
		self.assertEqual(out.reload().returned_qty, 0)

	def test_rejected_return_and_repeated_release(self):
		loan = self.borrow(3)
		receipt = frappe.get_doc("Stock Entry", loan.stock_entry_reference)
		qi = self.fixture.inspect(receipt, 3, 1)
		self.assertEqual(
			quality_release.sample_release_defaults(qi.name),
			{
				"accepted_warehouse": self.storage,
				"rejected_warehouse": self.fixture.warehouses["Rejected"],
				"is_sample": True,
			},
		)
		with self.assertRaises(frappe.ValidationError):
			quality_release.make_release(qi.name, 1, accepted_warehouse=self.away)
		release = frappe.get_doc(quality_release.make_release(qi.name, 1, 2)).insert()
		release.submit()
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(quality_release.make_release(qi.name, 1)).insert().submit()
		self.post(
			"Sample Loan In Return",
			[
				dict(
					loan_in_item=loan.items[0].name, qty=2, loan_warehouse=self.fixture.warehouses["Rejected"]
				)
			],
			sample_loan_in=loan.name,
			return_date=today(),
		)
		self.assertEqual((self.qty(self.storage), self.qty(self.fixture.warehouses["Rejected"])), (1, 0))
		self.assertEqual(loan.reload().returned_qty, 2)

	def test_direct_receipt_and_distinct_owners(self):
		frappe.db.set_value("Company", self.company.name, "custom_aki_quality_hold", 0)
		frappe.clear_document_cache("Company", self.company.name)
		first = self.borrow(3)
		second = self.post(
			"Sample Loan In",
			[dict(item_code=self.item, qty=2)],
			party_type="Customer",
			customer=self.customer,
			loan_date=today(),
		)
		self.assertEqual(self.qty(self.storage), 5)
		with self.assertRaises(frappe.ValidationError):
			self.lend(4, first.items[0].name)
		self.lend(2, second.items[0].name)
		self.assertEqual(custody.positions(first.items)[first.items[0].name][self.storage], 3)
		with self.assertRaises(frappe.ValidationError):
			self.lend(1, second.items[0].name)

	def test_serial_and_batch_follow_same_unit_and_cannot_be_sold(self):
		frappe.db.set_single_value("Stock Settings", "enable_serial_and_batch_no_for_item", 1)
		item = frappe.copy_doc(self.fixture.item)
		item.item_code = "SAMPLE-SERIAL-" + frappe.generate_hash(length=6)
		item.has_serial_no = item.has_batch_no = 1
		item.insert()
		self.item = item.name
		batch = (
			frappe.get_doc(
				dict(doctype="Batch", item=self.item, batch_id="SB-" + frappe.generate_hash(length=6))
			)
			.insert()
			.name
		)
		serial = (
			frappe.get_doc(
				dict(
					doctype="Serial No",
					serial_no="SN-" + frappe.generate_hash(length=6),
					item_code=self.item,
					company=self.company.name,
				)
			)
			.insert()
			.name
		)
		incoming = self.borrow(1, batch_no=batch, serial_no=serial)
		qi = self.fixture.inspect(frappe.get_doc("Stock Entry", incoming.stock_entry_reference), 1, 1)
		release = frappe.get_doc(quality_release.make_release(qi.name, 1)).insert()
		release.submit()
		self.assertEqual(
			frappe.db.get_value("Serial No", serial, ["warehouse", "custom_akivision_status"]),
			(self.storage, "In Stock"),
		)
		out = self.lend(1, serial_no=serial, batch_no=batch)
		self.assertEqual(out.items[0].loan_in_item, incoming.items[0].name)
		with self.assertRaises(frappe.ValidationError):
			out.convert_to_sales([serial])
		self.assertEqual(frappe.db.get_value("Serial No", serial, "warehouse"), self.away)
		back = self.post(
			"Sample Loan Out Return",
			[dict(loan_out_item=out.items[0].name, qty=1)],
			sample_loan_out=out.name,
			return_date=today(),
		)
		self.assertEqual(
			frappe.db.get_value("Serial No", serial, ["warehouse", "custom_akivision_loan_in"]),
			(self.storage, incoming.name),
		)
		owner_return = self.post(
			"Sample Loan In Return",
			[dict(loan_in_item=incoming.items[0].name, qty=1)],
			sample_loan_in=incoming.name,
			return_date=today(),
		)
		self.assertFalse(frappe.db.get_value("Serial No", serial, "warehouse"))
		owner_return.cancel()
		back.cancel()
		self.assertEqual(
			frappe.db.get_value("Serial No", serial, ["warehouse", "custom_akivision_loan_out"]),
			(self.away, out.name),
		)

	def test_company_owned_samples_can_be_lent_from_storage(self):
		receipt = self.fixture.receive(3)
		self.fixture.release(self.fixture.inspect(receipt, 3, 3), 3)
		out = self.lend(2)
		self.assertFalse(out.items[0].loan_in_item)
		self.assertEqual((self.qty(self.storage), self.qty(self.away)), (1, 2))
		out.cancel()
		self.assertEqual((self.qty(self.storage), self.qty(self.away)), (3, 0))

	def _sample_actors(self):
		from unittest.mock import patch

		from client_akivision.utils import access_policy, job_profiles as jobs
		from client_akivision.utils.test_job_access import TestJobAccess

		self.direct_receipts()
		self.enterContext(patch.object(access_policy, "enabled", return_value=False))
		self.addCleanup(frappe.set_user, "Administrator")
		seller = TestJobAccess.user(jobs.SALES)
		lead = TestJobAccess.user(jobs.LEAD)
		warehouse = TestJobAccess.user(jobs.WAREHOUSE)
		for user in (seller, lead, warehouse):
			for kind, target in [("Company", self.company.name)] + (
				[("Warehouse", self.storage), ("Warehouse", self.away)] if user == warehouse else []
			):
				frappe.get_doc(doctype="User Permission", user=user, allow=kind, for_value=target,
					apply_to_all_doctypes=1).insert()
			frappe.clear_cache(user=user)
		return seller, lead, warehouse

	def test_sales_workbook_requires_own_handler_and_warehouse_can_resolve_a_name(self):
		from unittest.mock import patch

		from frappe.core.doctype.file.file import File

		from client_akivision.client_akivision.api import data_import
		from client_akivision.utils.test_customer_numbering import TestCustomerNumbering

		seller, lead, warehouse = self._sample_actors()
		self.movement(2, target=self.storage)
		doctype = "Sample Loan Out"

		def load(*handlers):
			url, content = TestCustomerNumbering().workbook(
				["客户", "物料编码", "数量", "借出样品仓", "借出人"],
				[[self.customer, self.item, 1, self.storage, handler] for handler in handlers],
			)
			with patch.object(File, "get_content", return_value=content):
				result = data_import.import_sample_loan_excel(url, self.company.name, doctype)
				self.assertEqual(result, data_import.import_sample_loan_excel(url, self.company.name, doctype))
				return frappe.get_doc(doctype, result["names"][0])

		for actor, invalid in ((seller, None), (lead, seller)):
			frappe.set_user(actor)
			with self.assertRaisesRegex(frappe.ValidationError, "row 3: .*own system account"):
				load(actor, invalid)
			frappe.clear_messages()
			self.assertFalse(frappe.db.exists(doctype, {"company": self.company.name}))
		frappe.set_user(seller)
		own = load(seller)
		own.check_permission("read")
		self.assertEqual(own.handled_by, seller)
		frappe.set_user(warehouse)
		draft = load("Legacy Handler")
		self.assertFalse(draft.handled_by)
		self.assertFalse(frappe.has_permission(doctype, "read", doc=draft.name, user=seller))
		draft.handled_by = seller
		draft.items[0].loaned_by = seller  # Desk already updated this row but left the hidden header.
		draft.save()
		draft.reload().save()
		self.assertEqual(draft.remarks.count("Legacy Handler"), 1)
		self.assertEqual((draft.loaned_by, draft.items[0].loaned_by), (seller, seller))
		frappe.set_user(seller)
		draft.check_permission("read")

	def test_lead_copy_does_not_inherit_the_original_handler(self):
		seller, lead, warehouse = self._sample_actors()
		self.movement(2, target=self.storage)
		frappe.set_user(warehouse)
		source = frappe.get_doc(dict(
			doctype="Sample Loan Out", company=self.company.name, handled_by=seller, loan_date=today(),
			items=[dict(item_code=self.item, customer=self.customer, qty=1)],
		)).insert()
		frappe.set_user(lead)
		source.check_permission("read")
		duplicate = frappe.copy_doc(source, ignore_no_copy=False)
		self.assertFalse(duplicate.handled_by or duplicate.loaned_by or duplicate.items[0].loaned_by)
		duplicate.insert()
		self.assertEqual((duplicate.handled_by, duplicate.loaned_by, duplicate.items[0].loaned_by), (lead,) * 3)
		self.assertEqual(frappe.db.get_value(source.doctype, source.name, "handled_by"), seller)

	def test_sample_numbers_limit_is_applied_after_onward_lending_scope(self):
		from client_akivision.utils import sample_loan_ui as ui

		seller, lead, warehouse = self._sample_actors()
		frappe.set_user(warehouse)
		own = [f"QA-SN-{i:03d}" for i in range(ui.NUMBER_LIMIT)]
		last = "QA-SN-999"
		for actor, numbers in ((seller, own), (lead, [last])):
			self.post("Sample Loan In", [dict(item_code=self.item, qty=1, sample_number=n) for n in numbers],
				supplier=self.supplier, party_type="Supplier", loaned_by=actor, loan_date=today())

		def choices(txt=""):
			return [row["value"] for row in ui.sample_numbers(
				self.company.name, self.item, self.storage, outward=1, txt=txt
			)]

		frappe.set_user(seller)
		self.assertEqual(choices(), own)
		self.assertFalse(choices(last))
		frappe.set_user(lead)
		for txt in ("", "QA-SN", last):
			self.assertEqual(choices(txt), [last])

	def test_sales_handler_can_receive_partial_loans_but_lead_only_observes(self):
		seller, lead, warehouse = self._sample_actors()
		self.movement(3, target=self.storage)
		frappe.set_user(warehouse)
		out = self.post("Sample Loan Out", [dict(item_code=self.item, customer=self.customer, qty=3)],
			handled_by=seller, loan_date=today())
		self.assertEqual(out.items[0].loaned_by, seller)
		self.assertEqual(self.qty(self.away), 3)
		frappe.set_user(lead)
		self.assertTrue(frappe.has_permission(out.doctype, "read", doc=out.name))
		self.assertFalse(frappe.has_permission(out.doctype, "write", doc=out.name))
		with self.assertRaises(frappe.PermissionError):
			self.post("Sample Loan Out Return", [dict(loan_out_item=out.items[0].name, qty=1)],
				sample_loan_out=out.name)
		self.assertEqual(self.qty(self.away), 3)
		frappe.set_user(seller)
		for qty, remaining in ((1, 2), (2, 0)):
			back = self.post("Sample Loan Out Return", [dict(loan_out_item=out.items[0].name, qty=qty)],
				sample_loan_out=out.name)
			self.assertEqual(self.qty(self.away), remaining)
			self.assertEqual(self.qty(self.storage), 3-remaining)
			self.assertTrue(frappe.has_permission(back.doctype, "read", doc=back.name, user=lead))
			self.assertFalse(frappe.has_permission(back.doctype, "write", doc=back.name, user=lead))
		self.assertEqual(frappe.db.get_value(out.doctype, out.name, "returned_qty"), 3)
		frappe.set_user(warehouse)
		incoming = self.post("Sample Loan In", [dict(item_code=self.item, qty=1)],
			supplier=self.supplier, party_type="Supplier", loaned_by=seller, loan_date=today())
		frappe.set_user(lead)
		self.assertTrue(frappe.has_permission(incoming.doctype, "read", doc=incoming.name))
		with self.assertRaises(frappe.PermissionError):
			self.lend(1, incoming.items[0].name)
		frappe.set_user(warehouse)
		returned = self.post("Sample Loan In Return", [dict(loan_in_item=incoming.items[0].name, qty=1)],
			sample_loan_in=incoming.name, return_date=today())
		for user in (lead, seller):
			for doc in (incoming, returned):
				self.assertTrue(frappe.has_permission(doc.doctype, "read", doc=doc.name, user=user))
				self.assertFalse(frappe.has_permission(doc.doctype, "write", doc=doc.name, user=user))
		self.assertEqual(self.qty(self.storage), 3)

	def test_existing_sale_reservation_and_unlinked_stock_entry_are_blocked(self):
		from client_akivision.utils import automatic_delivery

		order = self.fixture.order(1)
		row = order.items[0]
		reservation = frappe.get_doc(
			dict(
				doctype="Stock Reservation Entry",
				docstatus=1,
				company=self.company.name,
				item_code=self.item,
				warehouse=self.storage,
				voucher_type="Sales Order",
				voucher_no=order.name,
				voucher_detail_no=row.name,
				reserved_qty=1,
			)
		)
		with self.assertRaises(frappe.ValidationError):
			quality_release.validate_transfer(reservation)
		# A reservation created before the warehouses were configured must surface for review.
		reservation.db_insert()
		with self.assertRaises(frappe.ValidationError):
			automatic_delivery.allocate(order, row, 1)
		entry = frappe.new_doc("Stock Entry")
		entry.stock_entry_type = "Sample Loan Out"
		with self.assertRaises(frappe.ValidationError):
			custody.protect_stock_entry(entry, "before_submit")
		# Setting the legacy Company link must respect the same reservation guard as the Warehouse form.
		ordinary = frappe.get_doc(
			dict(doctype="Warehouse", company=self.company.name, warehouse_name="Reserved for Sales")
		).insert()
		frappe.db.set_value("Stock Reservation Entry", reservation.name, "warehouse", ordinary.name)
		company = frappe.get_doc("Company", self.company.name)
		company.set(config.SAMPLE, ordinary.name)
		with self.assertRaisesRegex(frappe.ValidationError, "active stock reservations"):
			company.save()
		self.assertFalse(frappe.db.get_value("Warehouse", ordinary.name, config.MARK))

	def test_return_of_legacy_serial_uses_actual_movements_once(self):
		frappe.db.set_single_value("Stock Settings", "enable_serial_and_batch_no_for_item", 1)
		frappe.db.set_value("Company", self.company.name, "custom_aki_quality_hold", 0)
		frappe.clear_document_cache("Company", self.company.name)
		item = frappe.copy_doc(self.fixture.item)
		item.item_code = "SAMPLE-HIST-" + frappe.generate_hash(length=6)
		item.has_serial_no = 1
		item.insert()
		self.item = item.name
		serial = (
			frappe.get_doc(
				dict(
					doctype="Serial No",
					serial_no="SN-" + frappe.generate_hash(length=6),
					item_code=self.item,
					company=self.company.name,
				)
			)
			.insert()
			.name
		)
		incoming = self.borrow(1, serial_no=serial)
		out = self.lend(1, serial_no=serial)
		# Simulate pre-upgrade posted lines, which have native vouchers and serials but no custody keys.
		for voucher in (incoming, out):
			frappe.db.set_value(
				"Stock Entry Detail",
				{"parent": voucher.stock_entry_reference},
				{"custom_aki_sample_origin": None, "custom_aki_sample_row": None},
			)
		frappe.db.set_value("Sample Loan Out Item", out.items[0].name, "loan_in_item", None)
		origin = incoming.items[0].name
		self.assertEqual(custody.positions(incoming.items)[origin][self.away], 1)
		from client_akivision.utils.sample_loan_ui import legacy_outgoing

		self.assertEqual(legacy_outgoing(out, out.items[0]), (self.storage, self.away, self.supplier))
		self.post(
			"Sample Loan Out Return",
			[dict(loan_out_item=out.items[0].name, qty=1)],
			sample_loan_out=out.name,
			return_date=today(),
		)
		balances = custody.positions(incoming.items)[origin]
		self.assertEqual((balances[self.storage], balances[self.away]), (1, 0))
		self.post(
			"Sample Loan In Return",
			[dict(loan_in_item=origin, qty=1)],
			sample_loan_in=incoming.name,
			return_date=today(),
		)
		self.assertEqual(incoming.reload().status, "Returned")


class TestSampleCustodyConcurrency(unittest.TestCase):
	def test_two_lenders_cannot_register_one_body_number_twice_with_spare_stock(self):
		from concurrent.futures import ThreadPoolExecutor
		from threading import Barrier

		from client_akivision.utils import sample_units

		site, path = frappe.local.site, frappe.local.sites_path
		company = frappe.db.get_value("Company", {}, "name")
		item = "BODY-RACE-" + frappe.generate_hash(length=12)
		store, away, number = item + "-IN", item + "-OUT", "00042"
		gate = Barrier(2, timeout=15)

		def connect():
			frappe.init(site=site, sites_path=path, force=True)
			frappe.connect()
			frappe.set_user("Administrator")

		def fixture(remove):
			connect()
			try:
				if remove:
					frappe.db.delete(sample_units.UNIT, {"item_code": item})
					for dt in ("Bin", "Item"):
						frappe.db.delete(dt, {"name": item})
				else:
					frappe.get_doc(
						dict(doctype="Item", name=item, item_code=item, is_stock_item=1)
					).db_insert()
					frappe.get_doc(
						dict(doctype="Bin", name=item, item_code=item, warehouse=store, actual_qty=2)
					).db_insert()
				frappe.db.commit()
			finally:
				frappe.destroy()

		def lend(name):
			connect()
			try:
				doc = frappe.get_doc(
					dict(
						doctype="Sample Loan Out",
						company=company,
						docstatus=1,
						items=[
							dict(
								item_code=item,
								qty=1,
								sample_number=number,
								source_warehouse=store,
								loan_warehouse=away,
							)
						],
					)
				)
				self.assertIsNone(sample_units.current(company, item, number))
				gate.wait()
				try:
					try:
						custody.validate_lending(doc)
					except custody.SampleBalanceChangedError:
						frappe.db.rollback()
						custody.validate_lending(doc)
				except frappe.ValidationError:
					self.assertEqual(sample_units.current(company, item, number, lock=True).warehouse, away)
					return False
				entry = frappe.get_doc(
					dict(
						doctype="Stock Entry",
						company=company,
						name=name,
						custom_akivision_sample_loan_doctype="Sample Loan Out",
						posting_date=today(),
						items=[
							dict(
								item_code=item,
								transfer_qty=1,
								s_warehouse=store,
								t_warehouse=away,
								custom_aki_sample_body_no=number,
							)
						],
					)
				)
				sample_units.move_units(entry)
				frappe.db.commit()
				return True
			finally:
				frappe.db.rollback()
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=2) as pool:
			pool.submit(fixture, False).result()
			try:
				self.assertEqual(sorted(pool.map(lend, (item + "-1", item + "-2"))), [False, True])
			finally:
				pool.submit(fixture, True).result()

	def test_competing_loans_cannot_spend_the_same_owner_balance(self):
		from concurrent.futures import ThreadPoolExecutor
		from threading import Barrier

		site, sites_path = frappe.local.site, frappe.local.sites_path
		key = "SAMPLE-RACE-" + frappe.generate_hash(length=12)
		company = frappe.db.get_value("Company", {}, "name")
		store, away = key + "-STORE", key + "-AWAY"
		transfers = (key + "-A", key + "-B")
		ready = Barrier(2, timeout=15)

		def connect():
			frappe.init(site=site, sites_path=sites_path, force=True)
			frappe.connect()
			frappe.set_user("Administrator")

		def put(doctype, name, **values):
			frappe.get_doc(dict(doctype=doctype, name=name, **values)).db_insert()

		def move(name, source, target):
			put(
				"Stock Entry",
				name,
				company=company,
				docstatus=1,
				custom_akivision_sample_loan_doctype="Sample Loan Out" if source else "Sample Loan In",
			)
			put(
				"Stock Entry Detail",
				name,
				parent=name,
				parenttype="Stock Entry",
				parentfield="items",
				docstatus=1,
				item_code=key,
				transfer_qty=3,
				custom_aki_sample_origin=key,
				s_warehouse=source,
				t_warehouse=target,
			)

		def fixture(remove=False):
			connect()
			try:
				if remove:
					for dt in ("Stock Entry Detail", "Stock Entry"):
						frappe.db.delete(dt, {"name": ["in", (key, *transfers)]})
					for dt in ("Sample Loan In Item", "Sample Loan In", "Bin", "Item"):
						frappe.db.delete(dt, {"name": key})
				else:
					# Three owned by this lender, plus three company-owned units of the same item.
					put("Item", key, item_code=key, is_stock_item=1)
					put("Bin", key, item_code=key, warehouse=store, actual_qty=6)
					put("Sample Loan In", key, company=company, docstatus=1, status="Loaned")
					put(
						"Sample Loan In Item",
						key,
						parent=key,
						parenttype="Sample Loan In",
						parentfield="items",
						docstatus=1,
						item_code=key,
						qty=3,
						returned=0,
						loan_warehouse=store,
					)
					move(key, None, store)
				frappe.db.commit()
			finally:
				frappe.destroy()

		def lend(name):
			connect()
			try:
				doc = frappe.get_doc(
					dict(
						doctype="Sample Loan Out",
						company=company,
						docstatus=1,
						items=[
							dict(
								item_code=key,
								qty=3,
								source_warehouse=store,
								loan_warehouse=away,
								loan_in_item=key,
							)
						],
					)
				)
				# Both transactions have already seen the full balance before either can write.
				self.assertEqual(custody.positions([frappe._dict(name=key)])[key][store], 3)
				ready.wait()
				try:
					try:
						custody.validate_lending(doc)
					except custody.SampleBalanceChangedError:
						# A user retry starts a new transaction after the stale snapshot is rejected.
						frappe.db.rollback()
						custody.validate_lending(doc)
				except frappe.ValidationError as error:
					self.assertIn(
						frappe._(
							"Row {0}: insufficient stock for the selected owner. Select the original borrowed sample row for onward lending."
						).format(1),
						str(error),
					)
					return 0
				move(name, store, away)
				frappe.db.commit()
				return 3
			finally:
				frappe.db.rollback()
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=2) as pool:
			try:
				pool.submit(fixture).result(timeout=30)
				self.assertEqual(sorted(pool.map(lend, transfers, timeout=45)), [0, 3])
			finally:
				pool.submit(fixture, True).result(timeout=30)
