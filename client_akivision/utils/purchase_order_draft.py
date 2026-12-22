"""Turn Purchase Recommendation rows into Purchase Order drafts."""

import frappe
from frappe import _
from frappe.utils import flt, getdate

from client_akivision.utils.auto_draft_origin import register_generated_draft


def run_purchase_draft_transaction(action, *args):
	"""Retry a stale snapshot only when the operation owns the request's writes."""
	owns_writes = not frappe.db.transaction_writes
	for attempt in range(3):
		try:
			return action(*args)
		except frappe.QueryDeadlockError:
			if not owns_writes or attempt == 2:
				raise
			frappe.db.rollback()


@frappe.whitelist()
def add_item_to_supplier_po_draft(
	supplier,
	item_code,
	qty,
	rate,
	company,
	payment_terms=None,
	material_request=None,
	material_request_item=None,
	purchase_comparison=None,
	warehouse=None,
	supplier_quotation=None,
	preferred_supplier=None,
	material_request_source=None,
):
	"""Add a purchase recommendation to a draft using the standard manual entry point."""
	return _add_item_to_supplier_po_draft(
		supplier,
		item_code,
		qty,
		rate,
		company,
		payment_terms=payment_terms,
		material_request=material_request,
		material_request_item=material_request_item,
		purchase_comparison=purchase_comparison,
		warehouse=warehouse,
		supplier_quotation=supplier_quotation,
		preferred_supplier=preferred_supplier,
		material_request_source=material_request_source,
	)


def _add_item_to_supplier_po_draft(
	supplier,
	item_code,
	qty,
	rate,
	company,
	payment_terms=None,
	material_request=None,
	material_request_item=None,
	purchase_comparison=None,
	warehouse=None,
	supplier_quotation=None,
	preferred_supplier=None,
	material_request_source=None,
	*,
	generated_shortage=False,
	uom=None,
	conversion_factor=None,
):
	"""Add the recommended item to the supplier's open draft PO, or create one.

	An already-submitted draft is never touched: only docstatus=0 orders are
	reused, otherwise a fresh draft is created. Optional MR line references are
	carried onto the PO item so the Material Request tracks ordering natively,
	and the PO links back to the originating Purchase Comparison. An explicit
	warehouse is preserved for compatibility. New demand has no planned destination.
	"""
	if not frappe.has_permission("Purchase Order", "create"):
		frappe.throw(_("没有创建采购订单的权限"), frappe.PermissionError)
	qty = flt(qty)
	rate = flt(rate)
	if qty <= 0:
		frappe.throw(_("推荐数量必须大于零"))
	if rate < 0:
		frappe.throw(_("推荐单价不能为负数"))

	# Recommendation and comparison rates are in the company's currency.
	# A supplier's default or a foreign-currency draft cannot change that unit.
	currency = frappe.get_cached_value("Company", company, "default_currency")
	draft_filters = {"supplier": supplier, "company": company, "currency": currency, "docstatus": 0}
	if purchase_comparison:
		# Comparison-generated POs only merge into drafts of the same comparison,
		# so unrelated open drafts are never polluted.
		draft_filters["custom_purchase_comparison"] = purchase_comparison
	draft_name = frappe.db.get_value(
		"Purchase Order",
		draft_filters,
		"name",
		order_by="creation desc",
	)
	if draft_name:
		po = frappe.get_doc("Purchase Order", draft_name)
		if not po.has_permission("write"):
			frappe.throw(_("没有修改采购订单 {0} 的权限").format(draft_name), frappe.PermissionError)
		if purchase_comparison and po.get("custom_purchase_comparison") != purchase_comparison:
			po.custom_purchase_comparison = purchase_comparison
		if preferred_supplier and po.get("custom_preferred_supplier") != preferred_supplier:
			po.custom_preferred_supplier = preferred_supplier
		if material_request_source and po.get("custom_material_request") != material_request_source:
			po.custom_material_request = material_request_source
		action = _append_item(
			po, item_code, qty, rate, material_request, material_request_item, warehouse, supplier_quotation,
			uom=uom, conversion_factor=conversion_factor,
		)
		if generated_shortage:
			register_generated_draft(po)
		po.save()
		return {"purchase_order": po.name, "action": action}

	po = frappe.get_doc(
		{
			"doctype": "Purchase Order",
			"supplier": supplier,
			"company": company,
			"currency": currency,
			"conversion_rate": 1,
			"transaction_date": getdate(),
			"payment_terms": payment_terms or None,
			"custom_purchase_comparison": purchase_comparison,
			"custom_preferred_supplier": preferred_supplier,
			"custom_material_request": material_request_source or material_request,
			"items": [_make_item(
				item_code, qty, rate, company, material_request, material_request_item, warehouse, supplier_quotation,
				uom=uom, conversion_factor=conversion_factor,
			)],
		}
	)
	if generated_shortage:
		register_generated_draft(po)
	po.insert()
	return {"purchase_order": po.name, "action": "created"}


def _append_item(
	po, item_code, qty, rate, material_request=None, material_request_item=None, warehouse=None,
	supplier_quotation=None, *, uom=None, conversion_factor=None,
):
	"""Merge the qty into an existing line for the same item, else append a line.

	Lines linked to a different Material Request item are never merged, so
	line-level MR traceability stays intact.
	"""
	for row in po.items:
		if (
			row.item_code == item_code
			and (row.get("material_request_item") or None) == (material_request_item or None)
			and (not uom or (row.uom == uom and flt(row.conversion_factor) == conversion_factor))
		):
			row.qty = flt(row.qty) + qty
			row.rate = rate
			if supplier_quotation:
				row.supplier_quotation = supplier_quotation
			return "merged"
	po.append("items", _make_item(
		item_code, qty, rate, po.company, material_request, material_request_item, warehouse, supplier_quotation,
		uom=uom, conversion_factor=conversion_factor,
	))
	return "updated"


def _make_item(
	item_code, qty, rate, company, material_request=None, material_request_item=None, warehouse=None,
	supplier_quotation=None, *, uom=None, conversion_factor=None,
):
	item = {
		"item_code": item_code,
		"qty": qty,
		"rate": rate,
		"uom": uom or frappe.db.get_value("Item", item_code, "stock_uom"),
		"warehouse": warehouse,
		"schedule_date": getdate(),
	}
	if conversion_factor is not None:
		item["conversion_factor"] = conversion_factor
	if material_request:
		item["material_request"] = material_request
	if material_request_item:
		item["material_request_item"] = material_request_item
	if supplier_quotation:
		item["supplier_quotation"] = supplier_quotation
	return item
