"""Structured rejection breakdown for both receipt-line and consolidated inspections."""

from collections import defaultdict
from decimal import Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.utils import cstr

TABLE = "custom_aki_defects"


def ensure_schema():
	# Python resolves "__user" before validating Link fields, whereas "user"
	# is resolved only by Desk and becomes a literal user ID on server inserts.
	if frappe.get_meta("Quality Inspection").get_field("inspected_by").default == "user":
		make_property_setter("Quality Inspection", "inspected_by", "default", "__user", "Data")
	create_custom_fields(
		{
			"Quality Inspection": [
				{
					"fieldname": TABLE,
					"fieldtype": "Table",
					"options": "AKI Inspection Defect",
					"label": "Defect Breakdown",
					"insert_after": "custom_rejection_reason",
					"no_copy": 1,
					"description": "If entered, quantities must add up to the rejected quantity for each item.",
				}
			]
		},
		update=True,
	)


def _quantity(value):
	try:
		number = Decimal(str(value or 0))
	except InvalidOperation:
		number = None
	if number is None or not number.is_finite() or number < 0:
		frappe.throw(_("Enter a valid non-negative inspection quantity."))
	return number


def _rejected(doc):
	quantities = defaultdict(Decimal)
	if (
		doc.get("custom_purchase_order")
		and doc.get("custom_purchase_quality_items")
		and not doc.get("custom_aki_source_row")
	):
		for row in doc.custom_purchase_quality_items:
			quantities[row.item_code] += _quantity(row.rejected_qty)
	else:
		quantities[doc.item_code] = _quantity(doc.get("custom_rejected_qty"))
	return {code: qty for code, qty in quantities.items() if qty}


def _summary(rows):
	return "\n".join(f"{r.item_code} · {r.reason} x {_quantity(r.qty).normalize():f}" for r in rows)


def prepare(doc, method=None):
	# Only default a new manual inspection. A later save or submit may be made
	# by a different operator. Generated drafts get their inspector on claim.
	if doc.is_new() and not doc.flags.aki_purchase_receiving_draft and not doc.get("inspected_by"):
		doc.inspected_by = frappe.session.user

	if not doc.meta.has_field(TABLE):
		return
	rows = doc.get(TABLE) or []
	previous = doc.get_doc_before_save()
	old = previous and previous.get(TABLE)
	if old and doc.get("custom_rejection_reason") == _summary(old):
		doc.custom_rejection_reason = ""
	if not rows:
		return  # Retain the existing text-only workflow and historical records.

	expected = _rejected(doc)
	totals = defaultdict(Decimal)
	for row in rows:
		if not row.item_code and len(expected) == 1:
			row.item_code = next(iter(expected))
		row.reason = cstr(row.reason).strip()
		qty = _quantity(row.qty)
		if row.item_code not in expected or not row.reason or qty <= 0:
			frappe.throw(_("Each defect requires a rejected item, a reason and a positive quantity."))
		totals[row.item_code] += qty
		if row.attachment:
			_check_file(doc, row.attachment)
	if totals != expected:
		frappe.throw(_("Defect quantities must match the rejected quantity of each item."))
	if not cstr(doc.get("custom_rejection_reason")).strip():
		doc.custom_rejection_reason = _summary(rows)


def _check_file(doc, url):
	if not url.startswith("/private/files/"):
		frappe.throw(_("Use a private inspection attachment."))
	name = frappe.db.get_value(
		"File",
		{
			"file_url": url,
			"is_private": 1,
			"attached_to_doctype": doc.doctype,
			"attached_to_name": doc.name,
		},
	)
	if not name:
		frappe.throw(_("Attach the evidence to this inspection before saving."))
	frappe.get_doc("File", name).check_permission("read")
