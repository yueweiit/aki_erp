"""AKI orders plan quantities. Receiving and transfer vouchers determine physical locations."""

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import cint


def deferred(doc):
	return (
		doc.get("doctype")
		in ("Purchase Order", "Request for Quotation", "Supplier Quotation", "Purchase Comparison", "Purchase Receipt")
		or (doc.get("doctype") == "Material Request" and doc.get("material_request_type") == "Purchase")
	) and not (cint(doc.get("is_subcontracted")) or cint(doc.get("is_return")))


def ensure_schema():
	create_custom_fields(
		{
			"Stock Entry Detail": [
				dict(
					fieldname="custom_aki_supply_transfer",
					label="Pending Supply Transfer",
					fieldtype="Data",
					insert_after="t_warehouse",
					read_only=1,
					no_copy=1,
					hidden=1,
					search_index=1,
				)
			],
			"Material Request Item": [
				dict(
					fieldname="custom_aki_demand_warehouse",
					label="Demand Source Warehouse",
					fieldtype="Data",
					insert_after="warehouse",
					hidden=1,
					read_only=1,
					no_copy=1,
				)
			],
		},
		update=True,
	)


def clear_warehouse_defaults(doc, method=None, source_doc=None):
	"""Frappe also applies user-permission defaults at insert, independently of item defaults."""
	if not deferred(doc) or doc.get("auto_created_via_reorder") or frappe.flags.in_import:
		return
	if doc.is_new() and doc.get("set_warehouse"):
		if doc.set_warehouse == frappe.new_doc(doc.doctype, as_dict=True).get("set_warehouse"):
			doc.set_warehouse = None
	if doc.get("set_warehouse"):
		return
	rows = [r for r in doc.get("items") or [] if r.is_new() and r.get("warehouse")]
	if not rows:
		return
	default = frappe.new_doc(rows[0].doctype, parent_doc=doc, parentfield="items", as_dict=True).get("warehouse")
	rows = [r for r in rows if r.warehouse == default]
	# Preserve locations deliberately carried forward from existing purchase documents.
	for link, source in (
		("material_request_item", "Material Request Item"),
		("request_for_quotation_item", "Request for Quotation Item"),
		("supplier_quotation_item", "Supplier Quotation Item"),
	):
		if names := {r.get(link) for r in rows if r.get(link)}:
			fixed = set(
				frappe.get_all(source, filters={"name": ["in", list(names)], "warehouse": default}, pluck="name")
			)
			rows = [r for r in rows if r.get(link) not in fixed]
	for row in rows:
		row.warehouse = None


def prepare_request(doc, method=None):
	"""Keep the trigger of a replenishment separate from the future receiving location."""
	if not doc.meta.get_field("items") or not frappe.get_meta("Material Request Item").has_field(
		"custom_aki_demand_warehouse"
	):
		return
	previous = doc.get_doc_before_save()
	original = {r.name: r for r in previous.items} if previous else {}
	reorder = doc.is_new() and deferred(doc) and doc.get("auto_created_via_reorder")
	for row in doc.items:
		old = original.get(row.name)
		row.custom_aki_demand_warehouse = (
			old.get("custom_aki_demand_warehouse") if old and deferred(doc) else None
		)
		if reorder and row.warehouse:
			if frappe.get_cached_value("Warehouse", row.warehouse, "company") != doc.company:
				frappe.throw(_("Select a warehouse belonging to the company."))
			row.custom_aki_demand_warehouse = row.warehouse
			row.warehouse = None
	if reorder:
		doc.set_warehouse = None


def matches_demand(mr, demand):
	if (
		mr.material_request_type != "Purchase"
		or mr.company != demand.company
		or len(mr.items) != 1
		or mr.items[0].item_code != demand.item_code
	):
		return False
	if mr.items[0].warehouse:
		return mr.items[0].warehouse == demand.warehouse
	sources = mr.get("custom_shortage_source_allocations") or []
	if len(sources) != 1:
		return False
	row = sources[0]
	return (
		row.item_code == demand.item_code
		and row.warehouse == demand.warehouse
		and row.source_doctype == ("Work Order" if demand.work_order else "Sales Order")
		and row.source_name == (demand.work_order or demand.sales_order)
		and (bool(demand.work_order) or row.source_row == demand.sales_order_item)
	)
