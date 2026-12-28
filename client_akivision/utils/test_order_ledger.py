"""Integration tests for an initialized QA site. Fixtures and registrations roll back."""

import base64
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier, local
from unittest.mock import patch

import frappe
from frappe.handler import execute_cmd
from frappe.model.rename_doc import rename_doc
from frappe.utils import add_days, get_datetime, nowdate
from openpyxl import load_workbook
from PIL import Image, ImageFile
from werkzeug.datastructures import FileStorage
from werkzeug.wrappers import Request, Response

from client_akivision.utils import amount_guard
from client_akivision.utils import amount_protection as protection
from client_akivision.utils import order_ledger as ledger
from client_akivision.utils import order_ledger_attachments as attachments
from client_akivision.utils import order_ledger_files as files
from client_akivision.utils import order_payments as payments


class OrderLedgerTest(unittest.TestCase):
	def setUp(self):
		if "qa" not in frappe.local.site and not frappe.local.site.startswith("test"):
			self.skipTest("Requires a QA site")
		self.user = frappe.session.user
		self.response = frappe.local.response
		frappe.set_user("Administrator")
		frappe.db.savepoint("order_ledger_test")
		self.company = frappe.db.get_value("Company", {}, "name")
		self.prefix = "QA-" + frappe.generate_hash(length=12)
		self.party = self.prefix + "-P"
		self.order_type = ledger.SALES
		self.started = get_datetime(frappe.db.get_global(ledger.START))
		self.assertTrue(self.company)
		self.first = self.fixture("A")
		self.second = self.fixture("B")

	def tearDown(self):
		frappe.db.rollback(save_point="order_ledger_test")
		frappe.local.response = self.response
		frappe.set_user(self.user)
		for key in ("aki_ledger_response", "aki_authorized_output", "aki_amount_notice", "aki_amount_route"):
			frappe.flags.pop(key, None)
		frappe.clear_messages()
		protection.invalidate()

	def fixture(self, suffix, *, old=False, currency="CNY", party=None, submitted=1):
		# Synthetic order headers only. Avoid stock, tax, and fulfilment side effects.
		name = self.prefix + "-" + suffix
		column, label, _, _progress = ledger.identifiers(self.order_type)
		frappe.db.sql(
			f"""INSERT INTO `tab{self.order_type}`
				(name,company,{column},{label},currency,docstatus,status,grand_total,creation,transaction_date)
				VALUES (%s,%s,%s,%s,%s,%s,'To Bill',100,%s,%s)""",
			(name, self.company, party or self.party, self.prefix, currency, submitted,
				add_days(self.started, -2 if old else 1), nowdate()),
		)
		return name

	def payload(self, lines, **kwargs):
		return {
			"kind": "Payment", "party": self.party, "currency": "CNY", "date": nowdate(), "method": "Bank",
			"amount": str(sum(value for value in lines.values())),
			"lines": [dict(order_no=k, amount=str(v)) for k, v in lines.items()], **kwargs,
		}

	def record(self, payload, key=None):
		return ledger.register(self.order_type, self.company, json.dumps(payload), key or frappe.generate_hash())

	def upload_request(self, proof=None, *, opening_workbook=None, filename="银行回单.pdf"):
		parts = {}
		if opening_workbook is not None:
			parts["file"] = (BytesIO(opening_workbook), "opening.xlsx")
		if proof is not None:
			parts["proof" if opening_workbook is not None else "file"] = (BytesIO(proof), filename)
		request = Request.from_values(method="POST", data=parts)
		return patch.object(frappe.local, "request", request, create=True)

	def reverse(self, entry):
		return ledger.reverse(self.order_type, self.company, entry, "QA correction", frappe.generate_hash())

	def report(self, view="orders", **filters):
		return ledger.query(self.order_type, self.company, view, json.dumps({"keyword": self.prefix, **filters}))

	def row(self, name):
		return self.report(order=name)["rows"][0]

	def confirmation(self, name, previous, current, paid):
		payload = self.payload({name: 0}, kind="Reconcile", remarks="QA price change")
		payload["lines"][0].update(previous_total=previous, order_total=current, paid=paid)
		return payload

	def test_customer_promotion_keeps_payments_and_reversals(self):
		from client_akivision.utils import customer_numbering as numbering
		from client_akivision.utils import temporary_customer

		frappe.db.set_single_value(numbering.SETTINGS, {
			numbering.ENABLED_FIELD: 1, numbering.BASELINE_FIELD: "AC000",
		})
		frappe.db.value_cache[numbering.SETTINGS].clear()
		self.addCleanup(frappe.db.value_cache[numbering.SETTINGS].clear)
		old = self.party = temporary_customer.create(self.prefix + " Test")
		frappe.db.set_value(self.order_type, self.first, "customer", old)
		entry = self.record(self.payload({self.first: 30}))
		self.reverse(self.record(self.payload({self.first: 4}, kind="Refund")))
		self.party = temporary_customer.promote(old, self.prefix + " Test Ltd")["name"]
		self.assertNotEqual(self.party, old)
		row = self.row(self.first)
		self.assertEqual((row.party, row.paid, row.balance), (self.party, 30, 70))
		self.assertEqual(len(self.report("entries", order=self.first)["rows"]), 3)
		self.record(self.payload({self.first: 5}))
		self.reverse(entry)
		self.assertEqual(self.row(self.first).paid, 5)

	def test_supplier_merge_does_not_touch_same_customer_code(self):
		sale = self.record(self.payload({self.first: 20}))
		self.order_type = ledger.PURCHASE
		po = self.fixture("PO")
		new = self.party + "-NEW"
		for code in (self.party, new):
			supplier = frappe.new_doc("Supplier")
			supplier.name = supplier.supplier_name = code
			supplier.db_insert()
		entry = self.record(self.payload({po: 50}))
		rename_doc("Supplier", self.party, new, merge=True, show_alert=False, rebuild_search=False)
		self.assertEqual(frappe.db.get_value(ledger.ENTRY, sale, "party"), self.party)
		self.assertEqual((self.row(po).party, self.row(po).paid), (new, 50))
		self.reverse(entry)
		self.assertEqual(self.row(po).paid, 0)

	def test_cancelled_order_with_history_cannot_be_recycled(self):
		entry = self.record(self.payload({self.first: 20, self.second: 35}))
		frappe.db.set_value(self.order_type, self.first, {"docstatus": 2, "status": "Cancelled"})
		with self.assertRaises(frappe.LinkExistsError):
			frappe.delete_doc(self.order_type, self.first)
		self.assertEqual(self.row(self.first).paid, 20)
		self.reverse(entry)
		self.assertEqual(self.row(self.second).paid, 0)
		with self.assertRaises(frappe.LinkExistsError):
			frappe.delete_doc(self.order_type, self.first)
		original = frappe.get_doc(self.order_type, self.first)
		with self.assertRaises(frappe.LinkExistsError):
			original.run_method("before_rename", self.first, self.prefix + "-OTHER", False)
		with self.assertRaises(frappe.LinkExistsError):
			original.run_method("after_insert")
		# Identical order numbers in different DocTypes are independent.
		self.order_type = ledger.PURCHASE
		po = self.fixture("A")
		ledger.guard_order_identity(frappe.get_doc(self.order_type, po), "after_insert")
		self.record(self.payload({po: 0}, kind="Terms", due_date=nowdate()))
		with self.assertRaises(frappe.LinkExistsError):
			frappe.get_doc(self.order_type, po).run_method("on_trash")

	def test_change_requires_current_totals_reason_and_cashier(self):
		self.record(self.payload({self.first: 30}))
		frappe.db.set_value(self.order_type, self.first, "grand_total", 160)
		row = self.row(self.first)
		self.assertEqual((row.state, row.reference_total, row.balance), ("exception", 100, 130))
		self.assertIsNone(self.report(order=self.first)["summary"][0].balance)
		data = self.confirmation(self.first, 100, 160, 30)
		for bad in (
			self.payload({self.first: 130}), {**data, "remarks": "  "},
			self.confirmation(self.first, 101, 160, 30), self.confirmation(self.first, 100, 150, 30),
			self.confirmation(self.first, 100, 160, 31), self.payload({self.first: 0, self.second: 0}, kind="Reconcile"),
		):
			with self.assertRaises(frappe.ValidationError):
				self.record(bad)
		with patch.object(ledger, "cashier", return_value=False), self.assertRaises(frappe.PermissionError):
			self.record(data)
		key = frappe.generate_hash()
		confirmation = self.record(data, key)
		self.assertEqual(self.record(data, key), confirmation)
		with self.assertRaises(frappe.ValidationError):
			self.record(data)
		with self.assertRaises(frappe.ValidationError):
			self.reverse(confirmation)
		self.assertEqual(self.report(order=self.first)["summary"][0].balance, 130)
		self.record(self.payload({self.first: 130}))
		self.assertEqual(self.row(self.first).state, "settled")
		frappe.db.set_value(self.order_type, self.first, "grand_total", 190)
		self.record(self.confirmation(self.first, 160, 190, 160))
		self.assertEqual(self.report("parties", order=self.first)["rows"][0].balance, 30)
		entries = self.report("entries", order=self.first)
		self.assertEqual(entries["summary"][0].payments, 160)
		record = next(r for r in entries["rows"] if r.entry_id == confirmation)
		self.assertEqual((record.previous_total, record.order_total, record.amount), (100, 160, 0))
		book = load_workbook(BytesIO(files._export(self.order_type, "entries", entries["rows"])))
		self.assertTrue(any(100 in row and 160 in row and confirmation in row for row in book.active.values))
		book.close()

	def test_price_cut_allows_refund_correction_but_not_dependent_overpayment(self):
		self.order_type = ledger.PURCHASE
		po = self.fixture("PO")
		self.record(self.payload({po: 100}))
		frappe.db.set_value(self.order_type, po, "grand_total", 80)
		with self.assertRaises(frappe.ValidationError):
			self.record(self.confirmation(po, 100, 80, 100))
		refund = self.record(self.payload({po: 30}, kind="Refund"))
		self.reverse(refund)
		self.assertEqual((self.row(po).state, self.row(po).balance), ("exception", -20))
		correct = self.record(self.payload({po: 20}, kind="Refund"))
		self.record(self.confirmation(po, 100, 80, 80))
		self.assertEqual(self.row(po).state, "settled")
		self.reverse(correct)
		self.assertEqual((self.row(po).state, self.row(po).balance), ("exception", -20))
		refund = self.record(self.payload({po: 30}, kind="Refund"))
		self.record(self.payload({po: 10}))
		with self.assertRaises(frappe.ValidationError):
			self.reverse(refund)
		self.assertEqual(self.row(po).state, "settled")

	def test_concurrent_registrations_on_distinct_orders(self):
		# Race the two first inserts even on an empty ledger. Both workers create
		# their own order inside each attempt so no test fixture needs a commit.
		site, sites_path = frappe.local.site, frappe.local.sites_path
		ready = Barrier(2, timeout=10)
		worker = local()
		insert = payments._insert

		def simultaneous_insert(*args):
			if not getattr(worker, "started", False):
				worker.started = True
				ready.wait()
			return insert(*args)

		def register(order_type, company, suffix, key):
			name = self.fixture(suffix, old=True)
			payload = self.payload({name: 20}, kind="Opening")
			entry = payments.prepare(order_type, company, payload, key)
			self.assertEqual(payments.prepare(order_type, company, payload, key), entry)
			self.assertEqual(self.row(name).paid, 20)
			return entry

		def run(suffix):
			frappe.init(site=site, sites_path=sites_path, force=True)
			frappe.connect()
			try:
				return payments.run_write(register, self.order_type, self.company, suffix, frappe.generate_hash())
			finally:
				frappe.db.rollback()
				frappe.destroy()

		with patch.object(payments, "_insert", simultaneous_insert), ThreadPoolExecutor(2) as workers:
			self.assertEqual(len(set(workers.map(run, ("worker1", "worker2")))), 2)

	def test_nested_writes_do_not_roll_back_the_caller(self):
		with patch.object(payments, "_insert", side_effect=frappe.QueryTimeoutError) as insert:
			with self.assertRaises(frappe.QueryTimeoutError):
				self.record(self.payload({self.first: 15}))
		insert.assert_called_once()
		self.assertEqual(self.row(self.first).paid, 0)

	def test_split_refund_retry_and_whole_reversal(self):
		before = [frappe.db.count(dt) for dt in ("Payment Entry", "GL Entry", "Stock Ledger Entry")]
		data = self.payload({self.first: 30, self.second: 60}, reference=self.prefix)
		key = frappe.generate_hash()
		entry = self.record(data, key)
		self.assertEqual(entry, self.record(data, key))
		self.assertEqual(len(ledger.review(self.order_type, self.company, entry)), 2)
		with self.assertRaises(frappe.ValidationError):
			self.record({**data, "remarks": "changed"}, key)
		with self.assertRaises(frappe.ValidationError):
			self.record(data)
		self.assertEqual(self.row(self.first).state, "partial")
		self.assertEqual(self.report("parties")["rows"][0].balance, 110)
		self.assertEqual(self.report("entries")["summary"][0].payments, 90)
		refund = self.record(self.payload({self.first: 12}, kind="Refund"))
		self.assertEqual(self.row(self.first).balance, 82)
		with self.assertRaises(frappe.ValidationError):
			self.reverse(entry)
		self.reverse(refund)
		self.reverse(entry)
		self.assertEqual(self.row(self.first).paid, 0)
		self.assertEqual(self.row(self.second).paid, 0)
		self.assertEqual(self.report("entries")["summary"][0].payments, 0)
		with self.assertRaises(frappe.ValidationError):
			self.reverse(entry)
		self.record(data)
		self.assertEqual(before, [frappe.db.count(dt) for dt in ("Payment Entry", "GL Entry", "Stock Ledger Entry")])

	def test_purchase_due_dates_and_exceptions(self):
		self.order_type = ledger.PURCHASE
		name = self.fixture("PO")
		self.assertIsNone(self.row(name).due_date)
		self.assertEqual(self.row(name).overdue_days, 0)
		terms = self.record(self.payload({name: 0}, kind="Terms", due_date=add_days(nowdate(), -3)))
		self.assertEqual(self.report(state="overdue")["rows"][0].overdue_days, 3)
		self.record(self.payload({name: 100}))
		self.assertEqual(self.row(name).state, "settled")
		self.assertEqual(self.row(name).overdue_days, 0)
		self.reverse(terms)
		self.assertIsNone(self.row(name).due_date)
		frappe.db.set_value(self.order_type, name, "grand_total", 80)
		self.assertEqual(self.row(name).state, "exception")
		self.record(self.payload({name: 0}, kind="Terms", due_date=add_days(nowdate(), -5)))
		self.record(self.payload({name: 40}, kind="Refund"))
		self.assertFalse(self.report(state="overdue")["rows"])
		frappe.db.set_value(self.order_type, name, {"docstatus": 2, "status": "Cancelled"})
		self.assertIsNone(self.row(name).balance)
		self.assertEqual(self.row(name).paid, 60)
		self.record(self.payload({name: 60}, kind="Refund"))
		self.assertEqual(self.row(name).paid, 0)

	def test_opening_and_order_boundaries(self):
		old = self.fixture("old", old=True)
		self.assertIsNone(self.row(old).balance)
		self.assertIsNone(self.report(order=old)["summary"][0].balance)
		with self.assertRaises(frappe.ValidationError):
			self.record(self.payload({old: 1}))
		opening = self.record(self.payload({old: 0}, kind="Opening"))
		self.assertEqual(self.row(old).balance, 100)
		with self.assertRaises(frappe.ValidationError):
			self.record(self.payload({old: 0}, kind="Opening"))
		self.record(self.payload({old: 10}))
		with self.assertRaises(frappe.ValidationError):
			self.reverse(opening)
		draft = self.fixture("draft", submitted=0)
		self.assertFalse(self.report(order=draft)["rows"])
		with self.assertRaises(frappe.PermissionError):
			self.record(self.payload({draft: 1}))
		closed = self.fixture("closed")
		frappe.db.set_value(self.order_type, closed, "status", "Closed")
		for bad in (
			self.payload({self.first: 10, self.fixture("other", party="other"): 10}),
			self.payload({self.first: 2, self.fixture("usd", currency="USD"): 2}),
			self.payload({self.first: 10}, amount=11),
			self.payload({self.first: 12}, kind="Refund"),
			self.payload({self.first: -2}),
			self.payload({self.first: 101}),
			self.payload({closed: 1}),
			self.payload({self.first: 1}, date=add_days(nowdate(), 1)),
		):
			with self.assertRaises(frappe.ValidationError):
				self.record(bad)
		self.assertEqual(len(self.report()["summary"]), 2)
		for raw in ("NaN", "1e10", "Inf", "10.001"):
			with self.assertRaises(frappe.ValidationError):
				payments.money(raw, 2)

	def test_excel_preview_validation_and_idempotency(self):
		old = self.fixture("old", old=True)
		second = self.fixture("old2", old=True)
		ledger.download(self.order_type, self.company, "template", filters=json.dumps({"keyword": self.prefix}))
		book = load_workbook(BytesIO(frappe.response.filecontent))
		self.assertEqual(book.active.max_row, 3)
		self.assertEqual({r[0].value for r in list(book.active.rows)[1:]}, {old, second})
		book.close()
		key = frappe.generate_hash()

		def upload(value, token=""):
			data = files._spreadsheet([files._headers(), [old, self.party, "CNY", 25], [second, self.party, "CNY", value]])
			with self.upload_request(opening_workbook=data):
				return ledger.openings(self.order_type, self.company, key, token)

		with self.assertRaises(frappe.ValidationError):
			upload(1000)
		preview = upload(0)
		self.assertEqual(self.row(old).state, "pending")
		with self.assertRaises(frappe.ValidationError):
			upload(1, preview["token"])
		self.assertEqual(upload(0, preview["token"]), {"count": 2})
		self.assertEqual(upload(0, preview["token"]), {"count": 2})
		self.assertEqual(self.row(old).paid, 25)
		self.assertEqual(self.row(second).paid, 0)
		self.assertEqual(self.report("entries")["summary"][0].payments, 0)

	def test_opening_confirmation_saves_one_private_proof(self):
		old = self.fixture("old-proof", old=True)
		pdf = b"%PDF-1.4\nopening evidence\n%%EOF"
		data = self.payload({old: 25}, kind="Opening")
		key = frappe.generate_hash()
		with self.upload_request(pdf):
			entry = self.record(data, key)
		with self.upload_request(pdf):
			self.assertEqual(self.record(data, key), entry)
		info = ledger.list_proofs(self.order_type, self.company, entry)
		self.assertEqual(len(info["rows"]), 1)
		proof = info["rows"][0]
		self.assertEqual((proof["file_name"], proof["scope"], proof["uploaded_by"]), ("银行回单.pdf", "Entry", "Administrator"))
		self.assertEqual(self.row(old).paid, 25)
		ledger.download(self.order_type, self.company, "proof", entry_id=entry, attachment_id=proof["attachment_id"])
		self.assertEqual(frappe.response.filecontent, pdf)

	def test_batch_proof_is_bound_to_preview_and_requires_all_orders(self):
		old = self.fixture("batch-old", old=True)
		second = self.fixture("batch-other", old=True, party=self.party + "-OTHER")
		pdf = b"%PDF-1.4\nbatch evidence\n%%EOF"
		key = frappe.generate_hash()
		book = files._spreadsheet([files._headers(), [old, self.party, "CNY", 15], [second, self.party + "-OTHER", "CNY", 20]])

		def opening(proof, token="", filename="批次凭证.pdf"):
			with self.upload_request(proof, opening_workbook=book, filename=filename):
				return ledger.openings(self.order_type, self.company, key, token)

		initial_count = frappe.db.count(attachments.ATTACHMENT)
		preview = opening(pdf)
		self.assertEqual(preview["proof_name"], "批次凭证.pdf")
		self.assertEqual(self.row(old).state, "pending")
		self.assertEqual(frappe.db.count(attachments.ATTACHMENT), initial_count)
		for proof, filename in ((None, "批次凭证.pdf"), (pdf + b"\n ", "批次凭证.pdf"), (pdf, "换名.pdf")):
			with self.assertRaises(frappe.ValidationError):
				opening(proof, preview["token"], filename)
		self.assertEqual(opening(pdf, preview["token"]), {"count": 2})
		self.assertEqual(opening(pdf, preview["token"]), {"count": 2})
		self.assertEqual(frappe.db.count(attachments.ATTACHMENT), initial_count + 1)
		first_entry = self.report("entries", order=old)["rows"][0].entry_id
		second_entry = self.report("entries", order=second)["rows"][0].entry_id
		batch = ledger.list_proofs(self.order_type, self.company, first_entry)["rows"][0]
		self.assertEqual(batch["scope"], "Batch")
		self.assertEqual(ledger.list_proofs(self.order_type, self.company, second_entry)["rows"], [batch])
		ledger.download(self.order_type, self.company, "proof", entry_id=second_entry, attachment_id=batch["attachment_id"])
		self.assertEqual(frappe.response.filecontent, pdf)

		with patch.object(ledger, "scope", return_value=" AND o.name=" + frappe.db.escape(old)):
			self.assertEqual(ledger.list_proofs(self.order_type, self.company, first_entry)["rows"], [])
			with self.assertRaises(frappe.PermissionError):
				ledger.download(self.order_type, self.company, "proof", entry_id=first_entry, attachment_id=batch["attachment_id"])
			with self.upload_request(pdf, filename="订单补充.pdf"):
				individual = ledger.upload_proof(self.order_type, self.company, first_entry, frappe.generate_hash())
			self.assertEqual(ledger.list_proofs(self.order_type, self.company, first_entry)["rows"][0]["attachment_id"], individual)
			ledger.download(self.order_type, self.company, "proof", entry_id=first_entry, attachment_id=individual)
		with self.assertRaises(frappe.PermissionError):
			ledger.download(self.order_type, self.company, "proof", entry_id=second_entry, attachment_id=individual)
		self.assertEqual(self.row(old).paid, 15)
		self.assertEqual(self.row(second).paid, 20)

	def test_supplement_keeps_legacy_proof_and_cannot_change_amount(self):
		entry = self.record(self.payload({self.first: 10}))
		original = b"%PDF-1.4\nlegacy evidence\n%%EOF"
		pdf = b"%PDF-1.4\nsupplement\n%%EOF"
		frappe.db.set_value(ledger.ENTRY, entry, {
			"proof_type": "pdf", "proof_content": base64.b64encode(original).decode("ascii"),
		})
		key = frappe.generate_hash()
		with self.upload_request(pdf):
			proof = ledger.upload_proof(self.order_type, self.company, entry, key)
		with self.upload_request(pdf):
			self.assertEqual(ledger.upload_proof(self.order_type, self.company, entry, key), proof)
		with self.upload_request(pdf, filename="另一个文件.pdf"), self.assertRaises(frappe.ValidationError):
			ledger.upload_proof(self.order_type, self.company, entry, key)
		with self.upload_request(pdf, filename="补传第二份.pdf"):
			second = ledger.upload_proof(self.order_type, self.company, entry, frappe.generate_hash())
		proofs = ledger.list_proofs(self.order_type, self.company, entry)["rows"]
		self.assertEqual({p["attachment_id"] for p in proofs}, {"", proof, second})
		self.assertEqual(frappe.db.get_value(ledger.ENTRY, entry, "amount"), 10)
		self.assertEqual(self.row(self.first).balance, 90)
		ledger.download(self.order_type, self.company, "proof", entry_id=entry)
		self.assertEqual(frappe.response.filecontent, original)
		ledger.download(self.order_type, self.company, "proof", entry_id=entry, attachment_id=proof)
		self.assertEqual(frappe.response.filecontent, pdf)
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(attachments.ATTACHMENT, proof).save()
		with patch.object(ledger, "cashier", return_value=False), self.upload_request(pdf):
			with self.assertRaises(frappe.PermissionError):
				ledger.upload_proof(self.order_type, self.company, entry, frappe.generate_hash())
			with self.assertRaises(frappe.PermissionError):
				ledger.list_proofs(self.order_type, self.company, entry)
		with patch.object(protection, "enabled", return_value=True), patch.object(
			protection, "grants", return_value={self.company: {"sales", "finance"}},
		):
			self.assertFalse(ledger.list_proofs(self.order_type, self.company, entry)["can_download"])
			with self.assertRaises(frappe.PermissionError):
				ledger.download(self.order_type, self.company, "proof", entry_id=entry, attachment_id=proof)

	def test_proof_upload_rejects_invalid_files_and_non_cash_events(self):
		entry = self.record(self.payload({self.first: 10}))
		terms = self.record(self.payload({self.first: 0}, kind="Terms", due_date=nowdate()))
		initial_count = frappe.db.count(attachments.ATTACHMENT)
		for content in (None, b"not even a PDF", b"x" * (files.MAX_SIZE + 1)):
			with self.upload_request(content), self.assertRaises(frappe.ValidationError):
				ledger.upload_proof(self.order_type, self.company, entry, frappe.generate_hash())
		request = Request.from_values(method="POST", data={
			"file": [(BytesIO(b"%PDF-1.4\nQA\n%%EOF"), filename) for filename in ("one.pdf", "two.pdf")],
		})
		with patch.object(frappe.local, "request", request, create=True), self.assertRaises(frappe.ValidationError):
			ledger.upload_proof(self.order_type, self.company, entry, frappe.generate_hash())
		with self.upload_request(b"%PDF-1.4\nQA\n%%EOF"), self.assertRaises(frappe.ValidationError):
			ledger.upload_proof(self.order_type, self.company, terms, frappe.generate_hash())
		self.assertEqual(frappe.db.count(attachments.ATTACHMENT), initial_count)
		for image_format, extension in (("PNG", "png"), ("JPEG", "jpg")):
			with BytesIO() as output:
				Image.new("RGB", (2, 2)).save(output, image_format)
				content = output.getvalue()
			with self.upload_request(content, filename=f"回单.{extension}"):
				proof = ledger.upload_proof(self.order_type, self.company, entry, frappe.generate_hash())
			ledger.download(self.order_type, self.company, "proof", entry_id=entry, attachment_id=proof)
			self.assertEqual(frappe.response.filecontent, content)
			self.assertEqual(frappe.response.filename, f"order-proof.{extension}")

	def test_incomplete_jpeg_is_rejected_when_pillow_allows_truncation(self):
		entry = self.record(self.payload({self.first: 10}))
		with BytesIO() as output:
			Image.effect_noise((64, 64), 50).convert("RGB").save(output, "JPEG")
			jpeg = output.getvalue()

		args = (self.order_type, self.company, entry)
		with patch.object(ImageFile, "LOAD_TRUNCATED_IMAGES", True):
			with self.upload_request(jpeg[:-80], filename="incomplete.jpg"), self.assertRaises(frappe.ValidationError):
				ledger.upload_proof(*args, request_id=frappe.generate_hash())
			self.assertEqual(ledger.list_proofs(*args)["rows"], [])
			with self.upload_request(jpeg, filename="complete.jpg"):
				proof = ledger.upload_proof(*args, request_id=frappe.generate_hash())
			self.assertTrue(ImageFile.LOAD_TRUNCATED_IMAGES)
		ledger.download(self.order_type, self.company, "proof", entry_id=entry, attachment_id=proof)
		self.assertEqual(frappe.response.filecontent, jpeg)

	def test_proof_cursor_stays_stable_when_another_proof_is_added(self):
		entry = self.record(self.payload({self.first: 10}))
		other = self.record(self.payload({self.second: 10}))
		pdf = b"%PDF-1.4\nQA\n%%EOF"
		names = []
		for index in range(3):
			proof = files.ProofUpload("pdf", pdf, f"proof-{index}.pdf")
			name = attachments.save(proof, entry_id=entry, key=f"{self.prefix}-proof-{index}")
			# Exercise the stable ordering by name when creation times match.
			frappe.db.set_value(attachments.ATTACHMENT, name, "creation", add_days(nowdate(), -1))
			names.append(name)
		frappe.db.set_value(ledger.ENTRY, entry, {
			"proof_type": "pdf", "proof_content": base64.b64encode(pdf).decode("ascii"),
		})

		args = (self.order_type, self.company, entry)
		with patch.object(ledger, "PAGE_SIZE", 2):
			first = ledger.list_proofs(*args)
			self.assertEqual([row["attachment_id"] for row in first["rows"]], [names[2], names[1], ""])
			self.assertEqual(first["next_cursor"], names[1])
			offset_page = ledger.list_proofs(*args, start=first["next_start"])
			self.assertEqual([row["attachment_id"] for row in offset_page["rows"]], [names[0]])
			with self.upload_request(pdf, filename="new.pdf"):
				new_proof = ledger.upload_proof(*args, request_id=frappe.generate_hash())
			second = ledger.list_proofs(*args, cursor=first["next_cursor"])
			self.assertEqual([row["attachment_id"] for row in second["rows"]], [names[0]])
			self.assertIsNone(second["next_cursor"])
			self.assertEqual(ledger.list_proofs(*args)["rows"][0]["attachment_id"], new_proof)
			with self.assertRaises(frappe.PermissionError):
				ledger.list_proofs(self.order_type, self.company, other, cursor=first["next_cursor"])

	def test_private_proof_and_protected_access(self):
		pdf = b"%PDF-1.4\nQA\n%%EOF"
		with patch.object(files, "_upload", return_value=FileStorage(stream=BytesIO(pdf))):
			entry = self.record(self.payload({self.first: 10}, reference=self.prefix))
		ledger.download(self.order_type, self.company, "proof", entry_id=entry)
		self.assertEqual(frappe.response.filecontent, pdf)
		with patch.object(ledger, "cashier", return_value=False):
			row = self.report("entries")["rows"][0]
			self.assertFalse({"bank_reference", "owner", "proof_type", "remarks"} & set(row))
			with self.assertRaises(frappe.PermissionError):
				ledger.download(self.order_type, self.company, "proof", entry_id=entry)
			with self.assertRaises(frappe.PermissionError):
				self.reverse(entry)
		with patch.object(protection, "enabled", return_value=True), patch.object(
			protection, "grants", return_value={self.company: {"sales"}}
		) as grants:
			with self.assertRaises(frappe.PermissionError):
				self.report()
			grants.return_value = {self.company: {"sales", "finance"}}
			self.assertEqual(self.row(self.first).paid, 10)
			with self.assertRaises(frappe.PermissionError):
				ledger.download(self.order_type, self.company, "export")
			with self.assertRaises(frappe.PermissionError):
				ledger.query(ledger.PURCHASE, self.company)
			self.assertEqual(amount_guard.filter_payload({"message": 1, "docs": ["private"]}, ledger.API + "query"), {"message": 1})
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(ledger.ENTRY, entry).save()
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			self.report()

	def test_profile_cashier_and_order_readers(self):
		if frappe.local.site != "aki-access-qa.localhost":
			self.skipTest("Requires disposable AKI role profiles")
		from client_akivision.utils import inventory_navigation, job_profiles as jobs
		from client_akivision.utils.test_job_access import TestJobAccess

		for profile, expected in (
			(jobs.SALES, {"order-receivables"}), (jobs.BUY, {"order-payables"}),
			(jobs.WAREHOUSE, set()), (jobs.FINANCE, set(ledger.PAGES)),
		):
			frappe.set_user("Administrator")
			frappe.set_user(TestJobAccess.user(profile))
			self.assertFalse(ledger.cashier())
			self.assertEqual({p for p in ledger.PAGES if inventory_navigation.page_available(p)}, expected)
			with self.assertRaises(frappe.PermissionError):
				self.record(self.payload({self.first: 1}))

		frappe.set_user("Administrator")
		frappe.set_user(TestJobAccess.user(jobs.FINANCE, ledger.CASHIER))
		self.assertTrue(ledger.cashier())
		entry = self.record(self.payload({self.first: 19.99}))
		self.assertEqual(str(self.row(self.first).balance), "80.01")
		self.reverse(entry)
		self.assertEqual(self.row(self.first).paid, 0)

	def test_protected_routes_and_response(self):
		self.addCleanup(setattr, frappe.local, "request", getattr(frappe.local, "request", None))
		self.addCleanup(setattr, frappe.local, "form_dict", frappe.local.form_dict)

		def authorize(method, verb="POST", **args):
			frappe.local.request = Request.from_values(path="/api/method/" + method, method=verb)
			frappe.local.form_dict = frappe._dict(args)
			amount_guard.authorize()

		with patch.object(protection, "enabled", return_value=True), patch.object(
			protection, "grants", return_value={self.company: {"sales", "finance"}}
		):
			authorize("frappe.desk.desk_page.getpage", "GET", name="order-receivables")
			with self.assertRaises(frappe.PermissionError):
				authorize("frappe.desk.desk_page.getpage", "GET", name="order-payables")
			with self.assertRaises(frappe.PermissionError):
				authorize(ledger.API + "register", "GET")
			authorize(ledger.API + "context", "GET", order_type=self.order_type)
			self.assertEqual(execute_cmd(ledger.API + "context")["output"], [])
			args = dict(order_type=self.order_type, company=self.company, view="orders", filters=json.dumps({"order": self.first}))
			authorize(ledger.API + "register", **args, request_id=frappe.generate_hash(),
				payload=json.dumps(self.payload({self.first: 24})))
			entry = execute_cmd(ledger.API + "register")
			self.assertTrue(entry)
			authorize(ledger.API + "list_proofs", **args, entry_id=entry)
			self.assertFalse(execute_cmd(ledger.API + "list_proofs")["can_download"])
			with self.assertRaises(frappe.PermissionError):
				authorize(ledger.API + "upload_proof", "GET", **args, entry_id=entry)
			authorize(ledger.API + "query", **args)
			result = execute_cmd(ledger.API + "query")
			self.assertEqual(result["rows"][0].balance, 76)
			response = Response(frappe.as_json({"message": result, "docs": ["private"]}), mimetype="application/json")
			amount_guard.after_request(response)
			self.assertEqual(response.status_code, 200)
			self.assertEqual(set(response.get_json()), {"message"})
			frappe.flags.pop("aki_ledger_response", None)
			amount_guard.after_request(response)
			self.assertEqual(response.status_code, 403)

	def test_row_visibility_and_output_safety(self):
		entry = self.record(self.payload({self.first: 20, self.second: 30}, remarks="=SUM(1+1)", reference=self.prefix))
		self.assertEqual(self.report("entries", order=self.first)["rows"][0].bank_reference, self.prefix)
		expr = " AND o.name=" + frappe.db.escape(self.first)
		with patch.object(ledger, "scope", return_value=expr):
			self.assertEqual(self.report("parties")["summary"][0].paid, 20)
			entries = self.report("entries")
			self.assertEqual(entries["summary"][0].payments, 20)
			self.assertTrue(entries["rows"][0].restricted)
			self.assertIsNone(entries["rows"][0].bank_reference)
			self.assertIsNone(entries["rows"][0].remarks)
			with self.assertRaises(frappe.PermissionError):
				ledger.review(self.order_type, self.company, entry)
			with self.assertRaises(frappe.PermissionError):
				self.reverse(entry)
		ledger.download(self.order_type, self.company, "export", "entries", json.dumps({"keyword": self.prefix}))
		book = load_workbook(BytesIO(frappe.response.filecontent))
		self.assertEqual(book.active.max_row, 3)
		self.assertFalse(any(c.data_type == "f" for row in book.active for c in row))
		book.close()
