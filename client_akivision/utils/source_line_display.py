"""Describe saved references for Desk using the viewer's document and field permissions."""

from collections import Counter, defaultdict
from typing import NamedTuple

import frappe
from frappe.model import get_permitted_fields
from frappe.utils import cint

ONLOAD_KEY = "aki_source_lines"
RECEIPTS = {"Purchase Receipt", "Stock Entry"}
ITEM_TABLES = {
	"Sales Order": "Sales Order Item",
	"Purchase Order": "Purchase Order Item",
	"Material Request": "Material Request Item",
	"Purchase Receipt": "Purchase Receipt Item",
	"Stock Entry": "Stock Entry Detail",
}


class Reference(NamedTuple):
	doctype: str | None
	parent: str | None
	line: str | None
	item_code: str | None = None
	ambiguous: bool = False


def _visible(meta, fields, levels):
	return all(
		(df := meta.get_field(field)) and not df.mask and (not df.permlevel or df.permlevel in levels)
		for field in fields
	)


def fields_readable(doc, *fields, table=None, line_fields=()):
	# Desk applies field-level filtering after onload.
	levels = doc.get_permlevel_access("read")
	if not _visible(doc.meta, fields, levels):
		return False
	if not table:
		return True
	df = doc.meta.get_field(table)
	return bool(
		df
		and df.options
		and _visible(doc.meta, (table,), levels)
		and _visible(frappe.get_meta(df.options), line_fields, levels)
	)


def _read_headers(doctype, names, company, fields=()):
	if not names or not frappe.has_permission(doctype, "read"):
		return {}
	meta = frappe.get_meta(doctype)
	allowed = set(get_permitted_fields(doctype, permission_type="read"))
	if "company" not in allowed or meta.get_field("company").mask:
		return {}
	select = ["name", *(f for f in fields if f in allowed and not meta.get_field(f).mask)]
	try:
		records = frappe.get_list(
			doctype, filters={"name": ["in", sorted(names)], "company": company}, fields=select, page_length=0
		)
	except frappe.PermissionError:
		return {}
	readable = {}
	for record in records:
		try:
			# The source link must respect any document-specific read check too.
			if frappe.has_permission(doctype, "read", doc=record.name):
				readable[record.name] = record
		except (frappe.DoesNotExistError, frappe.PermissionError):
			frappe.clear_last_message()
	return readable


def _read_items(doctype, references, readable):
	meta = frappe.get_meta(doctype)
	child = ITEM_TABLES[doctype]
	table = meta.get_field("items")
	if not table or table.options != child:
		return {}
	if not _visible(meta, ("items",), meta.get_permlevel_access("read")):
		return None
	targets = [ref for ref in references if ref.parent in readable and ref.line and not ref.ambiguous]
	if not targets:
		return {}
	allowed = set(get_permitted_fields(child, parenttype=doctype, permission_type="read"))
	mask = {field.fieldname for field in frappe.get_meta(child).get_masked_fields()}
	fields = [field for field in ("idx", "item_code", "item_name") if field in allowed - mask]
	if "idx" not in fields:
		return None
	# The unrestricted child query is bounded to already-readable parent documents
	# and the exact saved child references from this form.
	rows = frappe.get_all(
		child,
		filters={
			"name": ["in", sorted({ref.line for ref in targets})],
			"parent": ["in", sorted({ref.parent for ref in targets})],
			"parenttype": doctype,
			"parentfield": "items",
		},
		fields=["name", "parent", *fields],
	)
	return {(row.parent, row.name): row for row in rows}


def _labels(company, references):
	groups = defaultdict(dict)
	result = {}
	for name, ref in references.items():
		if ref.doctype in ITEM_TABLES and ref.parent:
			groups[ref.doctype][name] = ref
		result[name] = {"line": ref.line, "status": "unavailable"}
	for doctype, refs in groups.items():
		headers = _read_headers(
			doctype,
			{ref.parent for ref in refs.values()},
			company,
			("po_no",) if doctype == "Sales Order" else (),
		)
		items = _read_items(doctype, refs.values(), headers)
		for name, ref in refs.items():
			header = headers.get(ref.parent)
			if not header:
				continue
			entry = result[name]
			entry.update(doctype=doctype, document=header.name, label=header.get("po_no") or header.name)
			if items is None:
				continue
			entry["status"] = "unverified"
			row = items.get((ref.parent, ref.line))
			if ref.ambiguous or not row or not row.get("idx"):
				continue
			if ref.item_code and ref.item_code != row.get("item_code"):
				continue
			entry.update(status="resolved", idx=row.idx, item_code=row.get("item_code"), item_name=row.get("item_name"))
	return result


def _stock_sources(doc):
	if fields_readable(doc, "custom_sales_order", "custom_sales_order_item") and (
		doc.get("custom_sales_order") or doc.get("custom_sales_order_item")
	):
		order = doc.get("custom_sales_order")
		yield "custom_sales_order_item", {"custom_sales_order": order}, {
			doc.name: Reference("Sales Order", order, doc.get("custom_sales_order_item"))
		}
	if not doc.get("custom_quality_inspection") or not fields_readable(
		doc, "custom_quality_inspection", table="items", line_fields=("custom_aki_source_row", "item_code")
	):
		return
	rows = [row for row in doc.items if row.get("custom_aki_source_row")]
	if not rows:
		return
	inspections = _read_headers(
		"Quality Inspection",
		{doc.custom_quality_inspection},
		doc.company,
		("reference_type", "reference_name", "custom_aki_source_row"),
	)
	qi = inspections.get(doc.custom_quality_inspection) or frappe._dict()
	yield "items", {"custom_quality_inspection": doc.custom_quality_inspection}, {
		row.name: Reference(
			qi.reference_type if qi.reference_type in RECEIPTS else None,
			qi.reference_name if qi.custom_aki_source_row == row.custom_aki_source_row else None,
			row.custom_aki_source_row,
			row.item_code,
		)
		for row in rows
	}


def _inspection_source(doc):
	if doc.get("custom_aki_source_row") and fields_readable(
		doc, "custom_aki_source_row", "reference_type", "reference_name", "item_code"
	):
		yield "custom_aki_source_row", {
			"reference_type": doc.reference_type,
			"reference_name": doc.reference_name,
			"item_code": doc.item_code,
		}, {
			doc.name: Reference(
				doc.reference_type if doc.reference_type in RECEIPTS else None,
				doc.reference_name,
				doc.custom_aki_source_row,
				doc.item_code,
			)
		}


def _comparison_sources(doc):
	is_comparison = doc.doctype == "Purchase Comparison"
	table = "rows" if is_comparison else "custom_supplier_comparison_results"
	fields = ("material_request",) if is_comparison else ()
	if not fields_readable(doc, *fields, table=table, line_fields=("material_request_item", "item_code")):
		return
	rows = [row for row in doc.get(table, []) if row.get("material_request_item")]
	demand_fields = ("item_code", "material_request_item") if is_comparison else ("item_code",)
	if not rows or not fields_readable(doc, table="items", line_fields=demand_fields):
		return
	parent = doc.material_request if is_comparison else doc.name
	counts = Counter(row.item_code for row in doc.items)
	demand_rows = {(row.item_code, row.material_request_item if is_comparison else row.name) for row in doc.items}
	yield table, {"material_request": parent} if is_comparison else {}, {
		row.name: Reference(
			"Material Request",
			parent,
			row.material_request_item,
			row.item_code,
			ambiguous=(row.item_code, row.material_request_item) not in demand_rows
			or (counts[row.item_code] > 1 and not cint(row.get("material_request_item_verified"))),
		)
		for row in rows
	}


def _project_sources(doc):
	from client_akivision.utils import amount_protection, project_permissions

	table = "custom_purchase_links"
	if not doc.get(table) or not fields_readable(doc, table=table, line_fields=("purchase_order", "purchase_order_item")):
		return
	if not project_permissions.is_project_finance_user() or not amount_protection.allowed(
		doc.company, "purchase", "cost"
	):
		return
	yield table, {}, {
		row.name: Reference("Purchase Order", row.purchase_order, row.purchase_order_item)
		for row in doc.get(table) if row.purchase_order_item
	}


def onload(doc, method=None):
	if doc.is_new() or not doc.get("company") or not fields_readable(doc, "company"):
		return
	if not frappe.has_permission(doc.doctype, "read", doc=doc):
		return
	collect = {
		"Stock Entry": _stock_sources,
		"Quality Inspection": _inspection_source,
		"Purchase Comparison": _comparison_sources,
		"Material Request": _comparison_sources,
		"Project": _project_sources,
	}.get(doc.doctype)
	if not collect:
		return
	groups = {}
	for field, context, refs in collect(doc):
		if refs:
			groups[field] = {"context": context, "rows": _labels(doc.company, refs)}
	if groups:
		doc.set_onload(ONLOAD_KEY, {"name": doc.name, "company": doc.company, "groups": groups})
