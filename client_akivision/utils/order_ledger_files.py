"""Bounded, private proof uploads and review-before-import opening balances."""

import base64
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from zipfile import BadZipFile, ZipFile

import frappe
from frappe import _
from frappe.core.doctype.access_log.access_log import make_access_log

from client_akivision.utils import order_ledger as ledger
from client_akivision.utils import order_ledger_attachments as attachments
from client_akivision.utils import order_payments as payments
from client_akivision.utils.amount_protection import reject

MAX_SIZE = 3 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ProofUpload:
	extension: str
	content: bytes
	filename: str

	def fingerprint(self):
		return [self.filename, sha256(self.content).hexdigest()]


class JPEGProofStream(BytesIO):
	def read(self, size=-1):
		block = super().read(size)
		# Frappe enables Pillow's truncated-image recovery globally. Fail the
		# proof's read before the JPEG decoder can supply a synthetic end marker.
		if not block and size != 0:
			raise OSError("Incomplete JPEG data")
		return block


def _upload(field="file"):
	request = getattr(frappe.local, "request", None)
	files = request.files.getlist(field) if request else []
	if len(files) > 1:
		reject(_("Select one file for each upload field."))
	return files[0] if files else None


def _content(file):
	content = file.stream.read(MAX_SIZE + 1)
	if not content or len(content) > MAX_SIZE:
		reject(_("Choose a non-empty file up to 3 MB."))
	return content


def _proof_name(name, extension):
	name = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
	stem = name.rsplit(".", 1)[0]
	stem = "".join(char for char in stem if unicodedata.category(char)[0] != "C").strip(" .")
	return f"{stem[:120] or 'order-proof'}.{extension}"


def read_proof(field="file"):
	file = _upload(field)
	if file is None:
		return None
	content = _content(file)
	if content.startswith(b"%PDF-") and b"%%EOF" in content[-1024:]:
		return ProofUpload("pdf", content, _proof_name(file.filename, "pdf"))
	from PIL import Image

	stream = JPEGProofStream(content) if content.startswith(b"\xff\xd8") else BytesIO(content)
	try:
		with stream, Image.open(stream, formats=["PNG", "JPEG"]) as image:
			if image.width * image.height <= 25000000:
				if image.format == "JPEG":
					image.load()
					return ProofUpload("jpg", content, _proof_name(file.filename, "jpg"))
				image.verify()
				return ProofUpload("png", content, _proof_name(file.filename, "png"))
	except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
		pass
	reject(_("Choose a PDF, PNG or JPEG payment proof."))


def _headers():
	return [_("System Order Number"), _("Party Code"), _("Currency"), _("Opening Amount")]


def _spreadsheet(rows):
	from openpyxl import Workbook
	from openpyxl.cell import WriteOnlyCell

	book = Workbook(write_only=True)
	sheet = book.create_sheet("Orders")
	for row in rows:
		cells = []
		for value in row:
			cell = WriteOnlyCell(sheet, value=value)
			if isinstance(value, str):
				cell.data_type = "s"  # Never evaluate text from an order or a bank reference as a formula.
			cells.append(cell)
		sheet.append(cells)
	out = BytesIO()
	book.save(out)
	return out.getvalue()


def _parse_xlsx(content):
	from openpyxl import load_workbook

	with ZipFile(BytesIO(content)) as archive:
		if len(archive.infolist()) > 200 or sum(i.file_size for i in archive.infolist()) > 10 * 1024 * 1024:
			raise ValueError
		for info in archive.infolist():
			if info.filename.lower().endswith((".xml", ".rels")):
				raw = archive.read(info)
				if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
					raise ValueError
	book = load_workbook(BytesIO(content), read_only=True, data_only=False, keep_links=False)
	try:
		if len(book.worksheets) != 1:
			raise ValueError
		sheet = book.worksheets[0]
		sheet.reset_dimensions()
		result = []
		for index, cells in enumerate(sheet.iter_rows(), start=1):
			if index > payments.MAX_LINES + 1 or len(cells) > 4 or any(c.data_type in ("f", "e") for c in cells):
				raise ValueError
			row = [c.value for c in cells]
			if index == 1:
				if row != _headers():
					raise ValueError
			elif len(row) == 4 and row[3] is not None:
				if any(v is None for v in row):
					raise ValueError
				result.append([str(v).strip() for v in row])
		if not result:
			raise ValueError
		return result
	finally:
		book.close()


def import_openings(order_type, company, request_id, confirm):
	ledger.check_access(order_type, company, write=True)
	file = _upload()
	if file is None:
		reject(_("Select an opening balance workbook."))
	content = _content(file)
	try:
		rows = _parse_xlsx(content)
	except (ValueError, OSError, KeyError, TypeError, IndexError, BadZipFile, SyntaxError, RuntimeError, OverflowError):
		reject(_("Use the current XLSX template with 1 to 100 complete rows and no formulas."))
	proof = read_proof("proof")
	if confirm:
		return payments.run_write(_process_openings, order_type, company, rows, request_id, confirm, proof)
	return _process_openings(order_type, company, rows, request_id, confirm, proof)


def _process_openings(order_type, company, rows, request_id, confirm, proof=None):
	names = [r[0] for r in rows]
	orders = payments.get_orders(order_type, company, names, lock=bool(confirm))
	preview = []
	for number, party, currency, value in rows:
		order = orders[number]
		if (order.party, order.currency) != (party, currency):
			reject(_("Order, counterparty or currency does not match the workbook."))
		amount = payments.money(value, payments.precision(order_type, currency))
		preview.append(dict(order_no=number, party=party, currency=currency, total=str(order.grand_total), amount=str(amount)))
	snapshot = [order_type, company, frappe.session.user, preview]
	if proof:
		snapshot.append(proof.fingerprint())
	token = payments.digest(snapshot)
	if confirm and confirm != token:
		reject(_("Order data or proof changed. Preview the workbook again."))
	if confirm:
		key, signature = payments._request(order_type, company, request_id, token)
		if payments._retry(key, signature):
			return {"count": len(rows)}
	history = payments.history(order_type, company, names, lock=bool(confirm))
	for row in preview:
		number = row["order_no"]
		payments._checked_amount(orders[number], history[number], "Opening", Decimal(row["amount"]))
	if not confirm:
		result = {"preview": preview, "token": token}
		if proof:
			result["proof_name"] = proof.filename
		return result
	# The enclosing request commits all entries together. No importer job or finance document is created.
	batch_proof = attachments.save(proof) if proof else None
	for i, row in enumerate(preview):
		order = orders[row["order_no"]]
		amount = Decimal(row["amount"])
		payments._insert({
			"order_type": order_type, "company": company, "party": order.party, "currency": order.currency,
			"entry_kind": "Opening", "posting_date": str(frappe.db.get_global(ledger.START))[:10], "amount": amount,
			"opening_batch_proof": batch_proof,
		}, [payments._line(order, amount)], key if i == 0 else payments.digest([key, i]), signature)
	return {"count": len(preview)}


def _export(order_type, view, rows):
	sales = order_type == ledger.SALES
	columns = {
		"order_no": _("System Order Number"), "po_no": _("Customer Order Number"),
		"transaction_date": _("Order Date"), "party": _("Party Code"), "party_name": _("Party Name"),
		"staff": _("Sales Person") if sales else _("Procurement Specialist"), "currency": _("Currency"),
		"progress": _("Delivery Progress (%)") if sales else _("Receipt Progress (%)"),
		"total": _("Order Amount"), "paid": _("Net Received") if sales else _("Net Paid"),
		"reference_total": _("Last Confirmed Order Total"),
		"previous_total": _("Previous Confirmed Order Total"), "order_total": _("Order Total at Registration"),
		"balance": _("Order Balance"), "due_date": _("Agreed Payment Date"), "latest": _("Last Payment Date"),
		"overdue_days": _("Days Overdue"), "state": _("Ledger Status"), "order_count": _("Order Count"),
		"overdue": _("Overdue Amount"), "pending_count": _("Pending Opening Review"), "exceptions": _("Ledger Exception"),
		"entry_id": _("Registration ID"), "entry_kind": _("Entry Kind"), "posting_date": _("Transaction Date"),
		"amount": _("Allocated Amount"), "payment_method": _("Payment Method"), "reverses": _("Reverses Entry"),
		"reversed_by": _("Order Payment Reversed By"), "owner": _("Registered By"), "bank_reference": _("Bank Reference"),
		"remarks": _("Remarks"),
	}
	if not sales:
		columns.pop("po_no")
	if not rows:
		reject(_("No records match the filters."))
	keys = [key for key in columns if key in rows[0]]
	status = {
		"pending": _("Pending Opening Review"), "exception": _("Ledger Exception"),
		"unpaid": _("Not Collected") if sales else _("Order Unpaid"),
		"partial": _("Partly Collected") if sales else _("Order Partly Paid"),
		"settled": _("Collection Complete") if sales else _("Order Paid in Full"),
	}
	activity = {
		"Payment": _("Order Receipt") if sales else _("Order Payment"), "Refund": _("Refund"),
		"Opening": _("Order Opening Balance"), "Terms": _("Agreed Payment Date"), "Reversal": _("Order Payment Reversal"),
		"Reconcile": _("Confirm Order Amount Change"),
		"Bank": _("Bank Transfer"), "Cash": _("Cash"), "Acceptance": _("Acceptance Bill"), "Other": _("Other"),
	}
	def cell(row, key):
		if key == "previous_total" and row.entry_kind != "Reconcile":
			return None
		if key == "state":
			return status[row[key]]
		if key in ("entry_kind", "payment_method") and row[key]:
			return activity[row[key]]
		return row[key]

	return _spreadsheet([[columns[k] for k in keys], *[[cell(row, k) for k in keys] for row in rows]])


def download(order_type, company, kind, view, filters, entry_id, attachment_id=""):
	ledger.check_access(order_type, company, write=kind != "export", output=True)
	if kind == "proof":
		entry, _lines, _orders = payments.linked_entry(order_type, company, entry_id)
		legacy = None
		if not attachment_id and entry.proof_type in attachments.FORMATS:
			legacy = frappe.db.get_value(ledger.ENTRY, entry.name, "proof_content")
		if legacy:
			extension, data = entry.proof_type, base64.b64decode(legacy, validate=True)
		else:
			extension, data = attachments.download_content(order_type, company, entry, attachment_id)
	elif kind == "template":
		extension = "xlsx"
		rows = [_headers()]
		if frappe.permissions.can_export(order_type):
			orders = ledger.report(order_type, company, "orders", {**filters, "state": "pending"},
				export=True, template=True)
			rows.extend([r.order_no, r.party, r.currency, None] for r in orders)
		data = _spreadsheet(rows)
	elif kind == "export":
		extension = "xlsx"
		data = _export(order_type, view, ledger.report(order_type, company, view, filters, export=True))
	else:
		reject(_("Invalid output format."))
	make_access_log(doctype=order_type, document=entry_id if kind == "proof" else None,
		method="order_ledger." + kind, file_type=extension)
	frappe.response.update(filename=f"order-{kind}.{extension}", filecontent=data, type="binary")
	frappe.flags.aki_authorized_output = True
