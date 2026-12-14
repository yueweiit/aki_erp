"""Source identity and company selection for historical flat Excel ledgers."""

import hashlib
import json

import frappe
from frappe import _


COMPANY_LEDGERS = {"Payment Entry", "Purchase Order", "Purchase Receipt", "Stock Entry"}
RECEIPT_KEY = "custom_excel_receipt_import_key"
RECEIPT_DIGEST = "legacy_receipt_digest"
RECEIPT_DEFAULT_COMPANY = "legacy_default_company"


def numbered_rows(matrix):
	"""Retain physical positions, including blank lines before or after the header."""
	populated = ((i, row) for i, row in enumerate(matrix, 1)
		if any(value is not None and str(value).strip() for value in row))
	header = next(populated, None)
	if not header:
		return []
	headers = []
	counts = {}
	for cell in header[1]:
		label = str(cell or "").strip()
		count = counts.get(label, 0)
		headers.append(f"{label}.{count}" if count else label)
		counts[label] = count + 1
	return [(i, {key: row[col] if col < len(row) else None for col, key in enumerate(headers)})
		for i, row in populated]


def with_old_row_numbers(rows):
	"""Old ledgers numbered nonblank data rows from two, ignoring physical gaps."""
	old_number = 1
	for index, row in rows:
		if any(str(value or "").strip() for value in row.values()):
			old_number += 1
			yield index, old_number, row
		else:
			yield index, index, row


def check_old_document_number(doctype, company, field, prefix, index, old_number):
	numbers = [f"{prefix}-{n}" for n in {index, old_number}]
	if frappe.db.get_value(doctype, {"company": company, field: ["in", numbers]}, "name", for_update=True):
		frappe.throw(_("Workbook row {0} has no document number and may match an older ledger. Review the existing document.").format(index))


def company_column(row):
	return next((str(row[key]).strip() for key in ("公司", "Company", "company")
		if row.get(key) is not None and str(row[key]).strip()), None)


def default_company():
	company = frappe.defaults.get_user_default("Company")
	if isinstance(company, str) and company:
		return company
	companies = frappe.get_list("Company", pluck="name", limit_page_length=2)
	return companies[0] if len(companies) == 1 else None


def resolve_company(source_company, selected_company):
	if source_company and selected_company and source_company != selected_company:
		frappe.throw(_("The workbook company differs from the selected ledger company."))
	company = source_company or selected_company or default_company()
	if not company:
		frappe.throw(_("Choose a company for this ledger or add a Company column to the workbook."))
	frappe.get_cached_doc("Company", company).check_permission("read")
	return company


def file_digest(content):
	return hashlib.sha256(content.encode() if isinstance(content, str) else content).hexdigest()


def receipt_identity(company, digest, row_number):
	parts = json.dumps([company, "Purchase Receipt", digest, row_number], ensure_ascii=False)
	return hashlib.sha256(parts.encode()).hexdigest()


def existing_receipt(target, company, key, row_number):
	"""Serialize receipt creation for this company and resolve an exact source key."""
	frappe.db.get_value("Company", company, "name", for_update=True)
	name = frappe.db.get_value(target, {RECEIPT_KEY: key, "company": company}, "name", for_update=True)
	if name:
		return _checked_receipt(target, name, row_number).name


def recover_receipt(target, company, key, row_number, old_number, source_hash, matches, *, confirmed=None):
	"""Recover an old import only with matching business data and source evidence."""
	if confirmed:
		doc = _checked_receipt(target, confirmed, row_number)
		if doc.company != company or not matches(doc) or doc.get(RECEIPT_KEY) not in (None, "", key):
			frappe.throw(_("The existing document entered on workbook row {0} does not match this legacy receipt.").format(row_number))
		return _save_receipt_source(doc, key)

	filters = {"company": company, "custom_excel_source_row": ["in", [row_number, old_number]],
		RECEIPT_KEY: ["is", "not set"]}
	if target == "Stock Entry":
		filters["custom_excel_receipt_type"] = "借样出库"
	candidates = [name for name in frappe.get_all(target, filters=filters, pluck="name")
		if matches(frappe.get_doc(target, name))]
	proven = [name for name in candidates if source_hash and _matches_original_file(name, source_hash)]
	if len(proven) == 1:
		doc = _checked_receipt(target, proven[0], row_number)
		if matches(doc) and doc.get(RECEIPT_KEY) in (None, "", key):
			return _save_receipt_source(doc, key)
	if candidates:
		frappe.throw(_("Workbook row {0} matches an older receipt. Check its source and enter the existing document number, or provide the actual source date or delivery number.").format(row_number))


def _matches_original_file(name, source_hash):
	# Later success logs can refer to a wrong document reused by the old row-number check.
	original = frappe.db.sql("""
		SELECT task.import_file
		FROM `tabData Import Log` log
		JOIN `tabData Import` task ON task.name = log.data_import
		WHERE log.docname = %s AND log.success = 1 AND task.reference_doctype = 'Purchase Receipt'
		ORDER BY log.creation ASC, log.name ASC LIMIT 1
	""", name, pluck=True)
	return bool(original and original[0] and frappe.db.exists("File", {
		"file_url": original[0], "content_hash": source_hash,
	}))


def _checked_receipt(target, name, row_number):
	doc = frappe.get_doc(target, name, for_update=True)
	doc.check_permission("read")
	if doc.docstatus == 2:
		frappe.throw(_("The document for workbook row {0} was cancelled. Review it before importing again.").format(row_number))
	if target == "Purchase Receipt" and doc.is_return and (
		not doc.return_against or not doc.items
		or any(not row.purchase_receipt_item or not row.qty or row.qty > 0 for row in doc.items)
	):
		frappe.throw(_("The older purchase return for workbook row {0} needs a valid original receipt and negative quantities.").format(row_number))
	return doc


def _save_receipt_source(doc, key):
	if not doc.get(RECEIPT_KEY) and doc.has_permission("write"):
		doc.db_set(RECEIPT_KEY, key, update_modified=False)
	return doc.name
