"""Store private evidence separately from ledger amounts and allocations."""

import base64

import frappe
from frappe import _
from pypika import Order

from client_akivision.client_akivision.doctype.aki_order_ledger_attachment.aki_order_ledger_attachment import (
	REGISTRATION,
)
from client_akivision.utils import order_ledger as ledger
from client_akivision.utils import order_payments as payments
from client_akivision.utils.amount_protection import reject

ATTACHMENT = "AKI Order Ledger Attachment"
ENTRY_KINDS = {"Opening", "Payment", "Refund"}
FORMATS = {"pdf", "png", "jpg"}
METADATA = ["name", "file_name", "proof_type", "owner", "creation"]


def save(proof, *, entry_id=None, key=None, signature=None):
	record = frappe.get_doc({
		"doctype": ATTACHMENT,
		"payment_entry": entry_id,
		"is_batch_proof": not entry_id,
		"file_name": proof.filename,
		"proof_type": proof.extension,
		"proof_content": base64.b64encode(proof.content).decode("ascii"),
		"request_digest": signature,
	})
	record.flags.registration = REGISTRATION
	return record.insert(ignore_permissions=True, set_name=key).name


def _check_entry(order_type, company, entry_id, *, lock=False):
	entry, _lines, _orders = payments.linked_entry(order_type, company, entry_id, lock=lock)
	if entry.entry_kind not in ENTRY_KINDS:
		reject(_("Select an opening, payment or refund entry for the proof file."))
	return entry


def _batch_visible(order_type, company, attachment_id):
	# Check every member, including those outside the current list filter.
	# A missing source or allocation also prevents access to shared evidence.
	return not frappe.db.sql(
		f"""SELECT 1 FROM `tabAKI Order Payment` e
		LEFT JOIN `tabAKI Order Payment Allocation` a ON a.parent=e.name AND a.parenttype=%(entry)s
		WHERE e.opening_batch_proof=%(proof)s AND (
			e.order_type<>%(order_type)s OR e.company<>%(company)s
			OR NOT EXISTS ({ledger.readable_allocation(order_type)})
		) LIMIT 1""",
		{"entry": ledger.ENTRY, "proof": attachment_id, "order_type": order_type, "company": company},
	)


def _batch_attachment(order_type, company, entry_id):
	proof = frappe.db.get_value(ledger.ENTRY, entry_id, "opening_batch_proof")
	if proof and _batch_visible(order_type, company, proof):
		return proof


def _metadata(row, scope):
	return {
		"attachment_id": row.name, "file_name": row.file_name,
		"uploaded_by": row.owner, "uploaded_at": row.creation, "scope": scope,
	}


def list_proofs(order_type, company, entry_id, start, cursor=""):
	ledger.check_access(order_type, company, write=True)
	entry = _check_entry(order_type, company, entry_id)
	start = max(0, start)
	proof = frappe.qb.DocType(ATTACHMENT)
	query = (
		frappe.qb.from_(proof).select(*(proof[field] for field in METADATA))
		.where((proof.payment_entry == entry.name) & (proof.is_batch_proof == 0))
		.orderby(proof.creation, proof.name, order=Order.desc)
		.limit(ledger.PAGE_SIZE + 1)
	)
	if cursor:
		created = frappe.db.get_value(
			ATTACHMENT, {"name": cursor, "payment_entry": entry.name, "is_batch_proof": 0}, "creation",
		)
		if not created:
			reject(_("You cannot access this proof file."), frappe.PermissionError)
		query = query.where((proof.creation < created) | ((proof.creation == created) & (proof.name < cursor)))
	else:
		query = query.offset(start)
	rows = query.run(as_dict=True)
	more = len(rows) > ledger.PAGE_SIZE
	proofs = [_metadata(row, "Entry") for row in rows[:ledger.PAGE_SIZE]]
	if not cursor and start == 0:
		if entry.proof_type in FORMATS:
			legacy = frappe.db.sql(
				"""SELECT owner, creation FROM `tabAKI Order Payment`
				WHERE name=%s AND proof_content IS NOT NULL AND proof_content!=''""",
				entry.name, as_dict=True,
			)
			if legacy:
				legacy[0].update(name="", file_name=f"order-proof.{entry.proof_type}")
				proofs.append(_metadata(legacy[0], "Legacy"))
		if batch := _batch_attachment(order_type, company, entry.name):
			row = frappe.db.get_value(ATTACHMENT, {"name": batch, "is_batch_proof": 1}, METADATA, as_dict=True)
			if row:
				proofs.append(_metadata(row, "Batch"))
	category = "sales" if order_type == ledger.SALES else "purchase"
	return {
		"rows": proofs,
		"next_cursor": rows[ledger.PAGE_SIZE - 1].name if more else None,
		"next_start": start + ledger.PAGE_SIZE if more and not cursor else None,
		"can_download": ledger.protection.allowed(company, category, "finance", output=True),
	}


def upload_proof(order_type, company, entry_id, request_id):
	from client_akivision.utils.order_ledger_files import read_proof

	ledger.check_access(order_type, company, write=True)
	proof = read_proof()
	if not proof:
		reject(_("Select a payment proof file."))
	return payments.run_write(_append_proof, order_type, company, entry_id, request_id, proof)


def _append_proof(order_type, company, entry_id, request_id, proof):
	entry = _check_entry(order_type, company, entry_id, lock=True)
	key, signature = payments._request(order_type, company, request_id, [entry.name, proof.fingerprint()])
	if existing := frappe.db.get_value(ATTACHMENT, key, "request_digest", for_update=True):
		if existing != signature:
			reject(_("This registration ID has already been used."))
		return key
	return save(proof, entry_id=entry.name, key=key, signature=signature)


def download_content(order_type, company, entry, attachment_id):
	if not attachment_id:
		attachment_id = frappe.db.get_value(
			ATTACHMENT, {"payment_entry": entry.name, "is_batch_proof": 0}, "name", order_by="creation, name",
		)
		if not attachment_id:
			reject(_("No payment proof was attached."))
	row = frappe.db.get_value(
		ATTACHMENT, attachment_id, ["name", "payment_entry", "is_batch_proof", "proof_type"], as_dict=True,
	)
	if (
		not row or row.proof_type not in FORMATS
		or (row.is_batch_proof and row.name != _batch_attachment(order_type, company, entry.name))
		or (not row.is_batch_proof and row.payment_entry != entry.name)
	):
		reject(_("You cannot access this proof file."), frappe.PermissionError)
	content = frappe.db.get_value(ATTACHMENT, row.name, "proof_content")
	return row.proof_type, base64.b64decode(content, validate=True)
