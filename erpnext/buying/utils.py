# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json
from decimal import Decimal, ROUND_HALF_UP

import frappe
from frappe import _
from frappe.query_builder.functions import Cast_
from frappe.utils import cint, cstr, flt, getdate, now

from erpnext.stock.doctype.item.item import get_last_purchase_details, validate_end_of_life


def update_last_purchase_rate(doc, is_submit) -> None:
	"""updates last_purchase_rate in item table for each item"""

	if doc.get("is_internal_supplier"):
		return

	this_purchase_date = getdate(doc.get("posting_date") or doc.get("transaction_date"))

	rates = {}
	for d in doc.get("items"):
		if not d.item_code or d.get("is_free_item"):
			continue

		# get last purchase details
		last_purchase_details = get_last_purchase_details(d.item_code, doc.name)

		# compare last purchase date and this transaction's date
		last_purchase_rate = None
		if last_purchase_details and (
			doc.get("docstatus") == 2 or last_purchase_details.purchase_date > this_purchase_date
		):
			last_purchase_rate = last_purchase_details["base_net_rate"]
		elif is_submit == 1:
			# even if this transaction is the latest one, it should be submitted
			# for it to be considered for latest purchase rate
			if flt(d.conversion_factor):
				last_purchase_rate = flt(d.base_net_rate) / flt(d.conversion_factor)
			# Check if item code is present
			# Conversion factor should not be mandatory for non itemized items
			else:
				frappe.throw(_("UOM Conversion factor is required in row {0}").format(d.idx))

		# Last line wins when a submitted voucher repeats an item.
		rates[d.item_code] = flt(last_purchase_rate)

	if not rates:
		return

	item = frappe.qb.DocType("Item")
	# A conditional UPDATE can lock the Item even when the rate is equal.
	# Read exact stored decimals in one non-locking query before attempting any writes.
	stored_rates = dict(
		frappe.qb.from_(item)
		.select(item.name, Cast_(item.last_purchase_rate, "varchar"))
		.where(item.name.isin(list(rates)))
		.run()
	)
	for item_code, rate in sorted(rates.items()):
		rate = Decimal(str(rate)).quantize(Decimal("0.000000001"), rounding=ROUND_HALF_UP)
		stored_rate = stored_rates.get(item_code)
		if stored_rate is not None and Decimal(stored_rate) == rate:
			continue
		# Recheck when writing because another purchase may already have changed it to this rate.
		(
			frappe.qb.update(item)
			.set(item.last_purchase_rate, rate)
			.set(item.modified, now())
			.set(item.modified_by, frappe.session.user)
			.where((item.name == item_code) & ((item.last_purchase_rate != rate) | item.last_purchase_rate.isnull()))
		).run()
		if frappe.db._cursor.rowcount:
			frappe.clear_document_cache("Item", item_code)


def defer_purchase_warehouse(doc, *, for_default=False) -> bool:
	"""Suppress item defaults on receipts without ever waiving their warehouse validation."""
	if doc.get("doctype") not in (
		"Material Request", "Request for Quotation", "Supplier Quotation", "Purchase Order"
	) and not (for_default and doc.get("doctype") == "Purchase Receipt"):
		return False
	if doc.get("doctype") == "Material Request" and doc.get("material_request_type") != "Purchase":
		return False
	if cint(doc.get("is_subcontracted")) or cint(doc.get("is_return")):
		return False
	return any(frappe.get_attr(handler)(doc) for handler in frappe.get_hooks("defer_purchase_warehouse"))


def validate_for_items(doc) -> None:
	deferred = defer_purchase_warehouse(doc)
	items = []
	for d in doc.get("items"):
		set_stock_levels(row=d)  # update with latest quantities
		item = validate_item_and_get_basic_data(row=d)
		if not deferred:
			validate_stock_item_warehouse(row=d, item=item)
		validate_end_of_life(d.item_code, item.end_of_life, item.disabled)

		items.append(cstr(d.item_code))

	if (
		items
		and len(items) != len(set(items))
		and not cint(frappe.db.get_single_value("Buying Settings", "allow_multiple_items") or 0)
	):
		frappe.throw(_("Same item cannot be entered multiple times."))


def set_stock_levels(row) -> None:
	projected_qty = frappe.db.get_value(
		"Bin",
		{
			"item_code": row.item_code,
			"warehouse": row.warehouse,
		},
		"projected_qty",
	)

	qty_data = {
		"projected_qty": flt(projected_qty),
		"ordered_qty": 0,
		"received_qty": 0,
	}
	if row.doctype in ("Purchase Receipt Item", "Purchase Invoice Item"):
		qty_data.pop("received_qty")

	for field in qty_data:
		if row.meta.get_field(field):
			row.set(field, qty_data[field])


def validate_item_and_get_basic_data(row) -> dict:
	item = frappe.db.get_values(
		"Item",
		filters={"name": row.item_code},
		fieldname=["is_stock_item", "is_sub_contracted_item", "end_of_life", "disabled"],
		as_dict=1,
	)
	if not item:
		frappe.throw(_("Row #{0}: Item {1} does not exist").format(row.idx, frappe.bold(row.item_code)))

	return item[0]


def validate_stock_item_warehouse(row, item) -> None:
	if item.is_stock_item == 1 and row.qty and not row.warehouse and not row.get("delivered_by_supplier"):
		frappe.throw(
			_("Row #{1}: Warehouse is mandatory for stock Item {0}").format(
				frappe.bold(row.item_code), row.idx
			)
		)


def check_on_hold_or_closed_status(doctype, docname) -> None:
	status = frappe.db.get_value(doctype, docname, "status")

	if status in ("Closed", "On Hold"):
		frappe.throw(
			_("{0} {1} status is {2}.").format(
				frappe.bold(_(doctype)),
				frappe.bold(docname),
				frappe.bold(_(status)),
			),
			frappe.InvalidStatusError,
		)


@frappe.whitelist()
def get_linked_material_requests(items):
	items = json.loads(items)
	mr_list = []
	for item in items:
		material_request = frappe.db.sql(
			"""SELECT distinct mr.name AS mr_name,
				(mr_item.qty - mr_item.ordered_qty) AS qty,
				mr_item.item_code AS item_code,
				mr_item.name AS mr_item
			FROM `tabMaterial Request` mr, `tabMaterial Request Item` mr_item
			WHERE mr.name = mr_item.parent
				AND mr_item.item_code = %(item)s
				AND mr.material_request_type = 'Purchase'
				AND mr.per_ordered < 99.99
				AND mr.docstatus = 1
				AND mr.status != 'Stopped'
                        ORDER BY mr_item.item_code ASC""",
			{"item": item},
			as_dict=1,
		)
		if material_request:
			mr_list.append(material_request)

	return mr_list
