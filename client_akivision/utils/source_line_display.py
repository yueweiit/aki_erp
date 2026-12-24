"""Describe saved references for Desk using the viewer's document and field permissions."""

from collections import Counter, defaultdict
from typing import NamedTuple

import frappe
from frappe.model import get_permitted_fields
from frappe.utils import cint

ONLOAD_KEY = "aki_source_lines"
RECEIPTS = {"Purchase Receipt", "Stock Entry"}
ITEM_TABLES = {
	"Sales Order": ("items", "Sales Order Item"),
	"Delivery Note": ("items", "Delivery Note Item"),
	"Purchase Order": ("items", "Purchase Order Item"),
	"Material Request": ("items", "Material Request Item"),
	"Purchase Receipt": ("items", "Purchase Receipt Item"),
	"Stock Entry": ("items", "Stock Entry Detail"),
	"Work Order": ("required_items", "Work Order Item"),
	"Production Plan": ("po_items", "Production Plan Item"),
}
REQUEST_SOURCES = {"Sales Order", "Stock Entry", "Work Order"}
REQUEST_ALLOCATIONS = "custom_shortage_source_allocations"
SOURCE_PICKERS = {
	"Material Request": (REQUEST_ALLOCATIONS, ("source_row", "source_doctype", "source_name", "item_code"), REQUEST_SOURCES),
	"Sales Order": ("items", ("material_request_item", "material_request", "item_code"), {"Material Request"}),
	"Delivery Note": ("items", ("material_request_item", "material_request", "item_code"), {"Material Request"}),
}
LOOKUP_PAGE_SIZE = 20


class Reference(NamedTuple):
	doctype: str | None
	parent: str | None
	line: str | None
	item_code: str | None = None
	ambiguous: bool = False
	context: dict | None = None
	counterparty_company: str | None = None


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


def _company_filter(company, counterparty_company):
	if counterparty_company and counterparty_company != company:
		return ["in", [company, counterparty_company]]
	return company


def _counterparty_company(doc, partytype):
	party_field = partytype.lower()
	internal_field = f"is_internal_{party_field}"
	if not doc.get(party_field) or not cint(doc.get(internal_field)):
		return None
	return frappe.db.get_value(partytype, {"name": doc.get(party_field), internal_field: 1}, "represents_company")


def _read_headers(doctype, names, company, fields=(), *, counterparty_company=None):
	if not names or not frappe.has_permission(doctype, "read"):
		return {}
	meta = frappe.get_meta(doctype)
	allowed = set(get_permitted_fields(doctype, permission_type="read"))
	if "company" not in allowed or meta.get_field("company").mask:
		return {}
	select = ["name", *(f for f in fields if f in allowed and not meta.get_field(f).mask)]
	try:
		records = frappe.get_list(
			doctype, filters={"name": ["in", sorted(names)], "company": _company_filter(company, counterparty_company)},
			fields=select, page_length=0,
		)
	except frappe.PermissionError:
		return {}
	return _readable_docs(doctype, records)


def _readable_docs(doctype, records):
	readable = {}
	for record in records:
		try:
			# The source link must respect any document-specific read check too.
			if frappe.has_permission(doctype, "read", doc=record.name):
				readable[record.name] = record
		except (frappe.DoesNotExistError, frappe.PermissionError):
			frappe.clear_last_message()
	return readable


def _item_projection(doctype):
	meta = frappe.get_meta(doctype)
	parentfield, child = ITEM_TABLES[doctype]
	table = meta.get_field(parentfield)
	if not table or table.options != child or not _visible(meta, (parentfield,), meta.get_permlevel_access("read")):
		return None
	allowed = set(get_permitted_fields(child, parenttype=doctype, permission_type="read"))
	mask = {field.fieldname for field in frappe.get_meta(child).get_masked_fields()}
	fields = [field for field in ("idx", "item_code", "item_name") if field in allowed - mask]
	if "idx" not in fields:
		return None
	return child, parentfield, fields


def _read_items(doctype, references, readable):
	targets = [ref for ref in references if ref.parent in readable and ref.line and not ref.ambiguous]
	if not targets:
		return {}
	projection = _item_projection(doctype)
	if not projection:
		return None
	_, _, fields = projection
	# The unrestricted child query is bounded to already-readable parent documents
	# and the exact saved child references from this form.
	return _reference_items(doctype, targets, fields)


def _reference_items(doctype, references, fields):
	parentfield, child = ITEM_TABLES[doctype]
	rows = frappe.get_all(
		child,
		filters={
			"name": ["in", sorted({ref.line for ref in references})],
			"parent": ["in", sorted({ref.parent for ref in references})],
			"parenttype": doctype,
			"parentfield": parentfield,
		},
		fields=["name", "parent", *fields],
	)
	return {(row.parent, row.name): row for row in rows}


def _plan_item_names(items):
	# The native Production Plan Item stores a code, so read its item name with Item permissions.
	codes = {row.item_code for row in items.values() if row.get("item_code")}
	if not codes or not frappe.has_permission("Item", "read"):
		return {}
	if "item_name" not in get_permitted_fields("Item", permission_type="read") or frappe.get_meta("Item").get_field("item_name").mask:
		return {}
	try:
		rows = frappe.get_list("Item", filters={"name": ["in", sorted(codes)]}, fields=["name", "item_name"], page_length=0)
	except frappe.PermissionError:
		return {}
	return {name: row.item_name for name, row in _readable_docs("Item", rows).items()}


def _labels(company, references):
	groups = defaultdict(dict)
	result = {}
	for name, ref in references.items():
		if ref.doctype in ITEM_TABLES and ref.parent:
			groups[ref.doctype, ref.counterparty_company][name] = ref
		result[name] = {"line": ref.line, "status": "unavailable"}
		if ref.context:
			result[name]["context"] = ref.context
	for (doctype, counterparty_company), refs in groups.items():
		headers = _read_headers(
			doctype,
			{ref.parent for ref in refs.values()},
			company,
			("po_no",) if doctype == "Sales Order" else (),
			counterparty_company=counterparty_company,
		)
		items = _read_items(doctype, refs.values(), headers)
		names = _plan_item_names(items) if doctype == "Production Plan" and items else {}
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
			entry.update(status="resolved", idx=row.idx, item_code=row.get("item_code"),
				item_name=row.get("item_name") or names.get(row.get("item_code")))
	return result


def _stock_sources(doc):
	if fields_readable(doc, "custom_sales_order", "custom_sales_order_item") and (
		doc.get("custom_sales_order") or doc.get("custom_sales_order_item")
	):
		order = doc.get("custom_sales_order")
		yield "custom_sales_order_item", {"custom_sales_order": order}, {
			doc.name: Reference("Sales Order", order, doc.get("custom_sales_order_item"))
		}
	if fields_readable(doc, table="items", line_fields=("ste_detail", "against_stock_entry", "item_code")):
		yield "items.ste_detail", {}, {
			row.name: Reference(
				"Stock Entry", row.against_stock_entry, row.ste_detail, row.item_code,
				context={"against_stock_entry": row.against_stock_entry, "item_code": row.item_code},
			)
			for row in doc.items if row.ste_detail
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


def _purchase_sources(doc):
	table = "custom_source_allocations"
	rows = doc.get(table) or []
	if not rows:
		return
	order_lines = fields_readable(doc, table=table, line_fields=("purchase_order_item",))
	if fields_readable(doc, table=table, line_fields=("material_request", "material_request_item")):
		items = {row.name: row.item_code for row in doc.items} if order_lines and fields_readable(
			doc, table="items", line_fields=("item_code",)
		) else {}
		yield f"{table}.material_request_item", {}, {
			row.name: Reference(
				"Material Request", row.material_request, row.material_request_item,
				items.get(row.get("purchase_order_item")) if items else None,
				context={"material_request": row.material_request, **(
					{"purchase_order_item": row.purchase_order_item} if order_lines else {}
				)},
			)
			for row in rows if row.material_request_item
		}
	if order_lines:
		yield f"{table}.purchase_order_item", {}, {
			row.name: Reference("Purchase Order", doc.name, row.purchase_order_item)
			for row in rows if row.purchase_order_item
		}


def _request_sources(doc):
	yield from _comparison_sources(doc)
	header = "custom_shortage_source_item_row"
	stock = "custom_shortage_source_stock_entry"
	allocations = doc.get(REQUEST_ALLOCATIONS) or []
	if doc.get(header) and fields_readable(doc, header, stock) and (
		not allocations or any(row.source_doctype == "Stock Entry" and row.source_name == doc.get(stock)
			and row.source_row == doc.get(header) for row in allocations)
	):
		yield header, {stock: doc.get(stock)}, {
			doc.name: Reference("Stock Entry", doc.get(stock), doc.get(header))
		}
	if fields_readable(doc, table=REQUEST_ALLOCATIONS, line_fields=SOURCE_PICKERS[doc.doctype][1]):
		yield f"{REQUEST_ALLOCATIONS}.source_row", {}, {
			row.name: Reference(
				row.source_doctype if row.source_doctype in REQUEST_SOURCES else None, row.source_name, row.source_row,
				row.item_code,
				context={"source_doctype": row.source_doctype, "source_name": row.source_name, "item_code": row.item_code},
			)
			for row in allocations if row.source_row
		}


def _sales_sources(doc):
	links = [("purchase_order_item", "purchase_order", "Purchase Order")]
	if doc.doctype != "Sales Invoice":
		links.append(("material_request_item", "material_request", "Material Request"))
	counterparty = _counterparty_company(doc, "Customer") if any(
		row.get(field) for field, _, _ in links for row in doc.items
	) else None
	context = {"customer": doc.get("customer"), "is_internal_customer": doc.get("is_internal_customer")} if counterparty else {}
	for field, parent_field, source_doctype in links:
		if fields_readable(doc, table="items", line_fields=(field, parent_field, "item_code")):
			yield f"items.{field}", context, {
				row.name: Reference(source_doctype, row.get(parent_field), row.get(field), row.item_code,
					context={parent_field: row.get(parent_field), "item_code": row.item_code}, counterparty_company=counterparty)
				for row in doc.items if row.get(field)
			}


def _purchase_receipt_sources(doc):
	rows = [row for row in doc.items if row.delivery_note_item]
	if not rows or not fields_readable(doc, "inter_company_reference", table="items", line_fields=("delivery_note_item", "item_code")):
		return
	parent = doc.inter_company_reference
	counterparty = _counterparty_company(doc, "Supplier") if parent else None
	context = {"inter_company_reference": parent}
	if counterparty:
		context.update(supplier=doc.supplier, is_internal_supplier=doc.is_internal_supplier)
	yield "items.delivery_note_item", context, {
		row.name: Reference("Delivery Note", parent, row.delivery_note_item, row.item_code, counterparty_company=counterparty)
		for row in rows
	}


def _work_order_sources(doc):
	if doc.get("production_plan_item") and fields_readable(doc, "production_plan", "production_plan_item", "production_item"):
		yield "production_plan_item", {"production_plan": doc.production_plan, "production_item": doc.production_item}, {
			doc.name: Reference("Production Plan", doc.production_plan, doc.production_plan_item, doc.production_item)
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
		"Sales Order": _sales_sources,
		"Sales Invoice": _sales_sources,
		"Delivery Note": _sales_sources,
		"Work Order": _work_order_sources,
		"Stock Entry": _stock_sources,
		"Quality Inspection": _inspection_source,
		"Purchase Receipt": _purchase_receipt_sources,
		"Purchase Order": _purchase_sources,
		"Purchase Comparison": _comparison_sources,
		"Material Request": _request_sources,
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


def validate_source_lines(doc, method=None):
	"""Validate added or edited references, without preventing saves of unrelated historical data."""
	table, fields, source_types = SOURCE_PICKERS[doc.doctype]
	rows = doc.get(table) or []
	if not rows:
		return
	previous = doc.get_doc_before_save()
	old_rows = {row.name: row for row in (previous.get(table) or [])} if previous else {}
	same_company = previous and previous.company == doc.company
	is_request = doc.doctype == "Material Request"
	if same_company and not is_request:
		same_company = (previous.customer, previous.is_internal_customer) == (doc.customer, doc.is_internal_customer)
	pending = defaultdict(list)
	for row in rows:
		old = old_rows.get(row.name)
		if same_company and old and all((old.get(f) or "") == (row.get(f) or "") for f in fields):
			continue
		if is_request:
			ref = Reference(row.source_doctype, row.source_name, row.source_row, row.item_code)
		else:
			ref = Reference("Material Request", row.material_request, row.material_request_item, row.item_code)
			if not ref.line:
				continue
		if ref.doctype not in source_types or not ref.parent:
			_invalid_source(row)
		pending[ref.doctype].append((row, ref))
	if not pending:
		return
	counterparty = None if is_request else _counterparty_company(doc, "Customer")
	for doctype, pairs in pending.items():
		# This is an integrity check for both Desk and automatic mappings. No source data is returned.
		parents = set(frappe.get_all(doctype, filters={"name": ["in", sorted({ref.parent for _, ref in pairs})],
			"company": _company_filter(doc.company, counterparty)}, pluck="name"))
		lines = [ref for _, ref in pairs if ref.line and ref.parent in parents]
		items = _reference_items(doctype, lines, ("item_code",)) if lines else {}
		for row, ref in pairs:
			if ref.parent not in parents:
				_invalid_source(row)
			if ref.line:
				item = items.get((ref.parent, ref.line))
				if not item or not ref.item_code or item.item_code != ref.item_code:
					_invalid_source(row)


def _invalid_source(row):
	frappe.throw(frappe._("Row {0}: Select a source line that matches the item and source document.").format(row.idx))


def _check_picker(doctype, docname, company):
	if doctype not in SOURCE_PICKERS:
		frappe.throw(frappe._("Source line unavailable"), frappe.PermissionError)
	table, line_fields, sources = SOURCE_PICKERS[doctype]
	if docname:
		doc = frappe.get_doc(doctype, docname)
		doc.check_permission("read")
		doc.check_permission("write")
		if doc.docstatus != 0 or doc.company != company:
			frappe.throw(frappe._("Source line unavailable"), frappe.PermissionError)
		meta = doc.meta
		levels = doc.get_permlevel_access("write")
	else:
		frappe.has_permission(doctype, "create", throw=True)
		meta = frappe.get_meta(doctype)
		levels = meta.get_permlevel_access("write")
	df = meta.get_field(table)
	if not df or df.read_only or df.hidden or not _visible(meta, (table,), levels):
		frappe.throw(frappe._("Source line unavailable"), frappe.PermissionError)
	child = frappe.get_meta(df.options)
	if not _visible(child, line_fields, levels) or child.get_field(line_fields[0]).read_only:
		frappe.throw(frappe._("Source line unavailable"), frappe.PermissionError)
	return sources


@frappe.whitelist(methods=["POST"])
def get_source_rows(
	doctype: str, company: str, source_doctype: str, source_name: str, docname: str | None = None,
	text: str = "", start: int = 0, item_code: str = "",
):
	"""Page through the items of one readable source for an editable row reference."""
	if source_doctype not in _check_picker(doctype, docname, company) or not company or not source_name or not item_code:
		return {"rows": [], "has_more": False}
	headers = _read_headers(source_doctype, {source_name}, company)
	projection = _item_projection(source_doctype) if source_name in headers else None
	if not projection or "item_code" not in projection[2]:
		frappe.throw(frappe._("Source line unavailable"), frappe.PermissionError)
	child, parentfield, fields = projection
	text = text.strip()
	matches = [[key, "like", f"%{text}%"] for key in fields if key != "idx"] if text else []
	if text.isdecimal():
		matches.append(["idx", "=", cint(text)])
	if text and not matches:
		return {"rows": [], "has_more": False}
	rows = frappe.get_all(
		child,
		filters={"parent": source_name, "parenttype": source_doctype, "parentfield": parentfield, "item_code": item_code},
		or_filters=matches,
		fields=["name", *fields],
		order_by="idx, name",
		start=max(start, 0),
		page_length=LOOKUP_PAGE_SIZE + 1,
	)
	return {"rows": rows[:LOOKUP_PAGE_SIZE], "has_more": len(rows) > LOOKUP_PAGE_SIZE}
