"""Preserve shortage units and display provenance without changing purchase quantities."""

from collections import defaultdict

import frappe
from frappe.model import get_permitted_fields
from frappe.utils import cint, flt


def _read(doctype, names, company, fields, *, children=None, item_codes=None, table_field="items"):
	"""Read only the linked documents in the viewer's list scope, including field permissions."""
	names = sorted(set(filter(None, names)))
	if not names or not frappe.has_permission(doctype, "read"):
		return []
	allowed = set(get_permitted_fields(doctype, permission_type="read"))
	filters = {"name": ["in", names]}
	if doctype != "Item":
		if "company" not in allowed:
			return []
		filters["company"] = company
	select = ["name", *(key for key in fields if key in allowed)]
	if children:
		meta = frappe.get_meta(doctype)
		table = meta.get_field(table_field)
		if table and table.permlevel in meta.get_permlevel_access("read"):
			line_fields = set(get_permitted_fields(table.options, parenttype=doctype, permission_type="read"))
			select.extend(
				f"{table_field}.{key} as {alias}" for key, alias in children.items() if key in line_fields
			)
			if item_codes and "item_code" in line_fields:
				filters[f"{table_field}.item_code"] = ["in", sorted(item_codes)]
	try:
		return frappe.get_list(doctype, filters=filters, fields=select, order_by="", page_length=0)
	except frappe.PermissionError:
		# Optional sources must not prevent a buyer from opening an otherwise readable request.
		return []


def _match_rows(doc, *, include_unmatched=False):
	"""An allocation's source_row belongs to the originating document, never the MR."""
	by_item = defaultdict(list)
	for item in doc.items:
		if item.item_code:
			by_item[item.item_code].append(item)
	allocations = doc.get("custom_shortage_source_allocations") or []
	for src in allocations:
		matches = by_item.get(src.item_code, [])
		if (
			len(matches) > 1
			and src.source_doctype == "Sales Order"
			and src.source_row
			and any(row.get("sales_order_item") for row in matches)
		):
			matches = [row for row in matches if row.get("sales_order_item") == src.source_row]
		if len(matches) > 1 and src.warehouse:
			matches = [row for row in matches if row.warehouse == src.warehouse]
		if len(matches) == 1:
			yield matches[0], src
		elif include_unmatched and by_item.get(src.item_code):
			# Keep only source-level data until a warehouse edit resolves the item row.
			yield None, src
	if not allocations:
		# Older requests can carry only header or line links.
		for item in doc.items:
			if item.item_code:
				yield item, frappe._dict()


def capture_source_units(doc, method=None):
	"""All three generators create the request line in the unit used for the allocation."""
	if doc.material_request_type != "Purchase" or not doc.get("custom_shortage_source_allocations"):
		return
	if not cint(doc.get("custom_production_shortage_request")):
		return
	previous = doc.get_doc_before_save()
	old_rows = (
		{r.name: r for r in previous.get("custom_shortage_source_allocations") or []} if previous else {}
	)
	new_units = {}
	for item, src in _match_rows(doc):
		if _uses_stock_unit(doc, src):
			new_units[src.name] = item.stock_uom or item.uom
		else:
			new_units[src.name] = item.uom or item.stock_uom
	for src in doc.custom_shortage_source_allocations:
		old = old_rows.get(src.name)
		if not old:
			src.source_uom = new_units.get(src.name)
		elif any(
			(old.get(k) or "") != (src.get(k) or "")
			for k in ("item_code", "source_doctype", "source_name", "source_row")
		):
			src.source_uom = None
		else:
			# Never backfill a historical allocation from a possibly changed purchasing unit.
			src.source_uom = old.get("source_uom")


def _uses_stock_unit(doc, src):
	return src.source_doctype == "Sales Order" or (
		src.source_doctype == "Work Order"
		and (doc.get("custom_layered_work_order") or doc.get("custom_aki_supply_demand"))
	)


def _source_unit(doc, item, src):
	if not src.name:
		return item.uom or item.stock_uom
	if src.get("source_uom"):
		return src.source_uom
	if src.source_doctype == "Stock Entry":
		# Historical stock entries can have a transaction unit different from stock_uom.
		return None
	if (
		src.source_doctype == "Work Order"
		and doc.get("custom_shortage_source_work_order")
		and not _uses_stock_unit(doc, src)
		and item.uom != item.stock_uom
	):
		# An old unsaved Stock Entry could use its work order as the only reference.
		return None
	return item.stock_uom or item.uom


def _sources(doc):
	for item, src in _match_rows(doc, include_unmatched=True):
		if not item:
			item = frappe._dict(item_code=src.item_code)
		work = src.source_name if src.source_doctype == "Work Order" else src.work_order
		order = src.source_name if src.source_doctype == "Sales Order" else item.get("sales_order")
		entry = src.source_name if src.source_doctype == "Stock Entry" else None
		if not src.name:
			work = doc.get("custom_shortage_source_work_order") or doc.get("custom_layered_work_order")
			entry = doc.get("custom_shortage_source_stock_entry")
		if not work or work == doc.get("custom_shortage_source_work_order"):
			order = order or doc.get("custom_shortage_source_sales_order")
		if not (work or order or entry or item.get("bom_no")):
			continue
		yield frappe._dict(
			row=item.name,
			item_code=item.item_code,
			allocation=src.name,
			allocation_company=doc.company if src.name else None,
			allocation_context={key: src.get(key) for key in ("source_doctype", "source_name", "source_row", "work_order")}
			if src.name else None,
			warehouse=src.warehouse or item.warehouse,
			qty=src.qty if src.name else item.qty,
			uom=_source_unit(doc, item, src),
			entry_line=src.source_row if entry else None,
			work_order=work,
			stock_entry=entry,
			sales_order=order,
			bom_no=item.get("bom_no"),
			order_line=src.source_row
			if src.source_doctype == "Sales Order"
			else item.get("sales_order_item"),
		)


def _production(sources, company):
	entry_units = {
		(row.name, row.line, row.component): row.line_uom
		for row in _read(
			"Stock Entry",
			(s.stock_entry for s in sources if s.entry_line and not s.uom),
			company,
			[],
			children={"name": "line", "item_code": "component", "uom": "line_uom"},
			item_codes={s.item_code for s in sources},
		)
		if row.line
	}
	entries = {
		row.name: row
		for row in _read(
			"Stock Entry",
			(s.stock_entry for s in sources),
			company,
			["work_order", "bom_no", "custom_sales_order", "custom_sales_order_item", "use_multi_level_bom"],
		)
	}
	for s in sources:
		entry = entries.get(s.stock_entry)
		line = s.pop("entry_line")
		if entry:
			s.uom = s.uom or entry_units.get((entry.name, line, s.item_code))
			s.exploded = cint(entry.use_multi_level_bom)
			s.work_order = s.work_order or entry.work_order
			s.sales_order = s.sales_order or entry.custom_sales_order
			s.order_line = s.order_line or entry.custom_sales_order_item
			s.bom_no = entry.bom_no or s.bom_no
		else:
			s.stock_entry = None
	works = {
		row.name: row
		for row in _read(
			"Work Order",
			(s.work_order for s in sources),
			company,
			[
				"production_item",
				"qty",
				"stock_uom",
				"bom_no",
				"sales_order",
				"sales_order_item",
				"custom_root_work_order",
				"use_multi_level_bom",
			],
		)
	}
	roots = {
		row.name: row
		for row in _read(
			"Work Order",
			(w.custom_root_work_order for w in works.values() if not w.sales_order_item),
			company,
			["sales_order", "sales_order_item"],
		)
	}
	for s in sources:
		work = works.get(s.work_order)
		if not work:
			s.work_order = None
			continue
		s.product = work.production_item
		s.work_qty, s.work_uom = work.qty, work.stock_uom
		s.exploded = cint(work.use_multi_level_bom)
		s.bom_no = work.bom_no or s.bom_no
		root = roots.get(work.custom_root_work_order) or frappe._dict()
		s.sales_order = work.sales_order or s.sales_order or root.sales_order
		s.order_line = work.sales_order_item or s.order_line or root.sales_order_item


def _sales(sources, company):
	orders, lines = {}, {}
	for order in _read(
		"Sales Order",
		(s.sales_order for s in sources),
		company,
		["po_no"],
		children={
			"name": "line",
			"item_code": "product",
			"qty": "line_qty",
			"uom": "line_uom",
			"custom_external_model": "model",
			"bom_no": "bom_no",
		},
	):
		orders[order.name] = order.po_no
		if order.line:
			lines[order.name, order.line] = order
	for s in sources:
		s.customer_order = orders.get(s.sales_order)
		line = lines.get((s.sales_order, s.pop("order_line")))
		if s.sales_order not in orders:
			s.sales_order = None
		if not line or (not s.product and line.product != s.item_code):
			continue
		s.order_qty, s.order_uom = line.line_qty, line.line_uom
		s.product = s.product or line.product
		if s.product == line.product:
			s.model = line.model
			s.bom_no = s.bom_no or line.bom_no


def _bom(sources, company):
	# Follow ERPNext's work order explosion rule. The same BOM may be used in both modes.
	headers = {
		bom.name: bom
		for bom in _read(
			"BOM",
			(s.bom_no for s in sources),
			company,
			["item", "quantity", "uom", "track_semi_finished_goods"],
		)
	}
	groups = defaultdict(list)
	for s in sources:
		header = headers.get(s.bom_no)
		exploded = s.pop("exploded", False)
		if not header or (s.product and s.product != header.item):
			s.bom_no = None
			continue
		s.product = header.item
		s.output_qty, s.output_uom = header.quantity, header.uom
		table = "exploded_items" if exploded and not cint(header.track_semi_finished_goods) else "items"
		groups[table].append(s)
	for table, rows in groups.items():
		_bom_usage(rows, company, table)
	models = {
		row.name: row.custom_external_model
		for row in _read(
			"Item",
			(s.product for s in sources if not s.model),
			company,
			["custom_external_model"],
		)
	}
	for s in sources:
		s.model = s.model or models.get(s.product)


def _bom_usage(sources, company, table):
	components = defaultdict(list)
	for part in _read(
		"BOM",
		(s.bom_no for s in sources),
		company,
		[],
		table_field=table,
		children={"item_code": "component", "stock_qty": "usage_qty", "stock_uom": "usage_uom"},
		item_codes={s.item_code for s in sources},
	):
		components[part.name, part.component].append(part)
	for s in sources:
		parts = components.get((s.bom_no, s.item_code))
		if not parts:
			continue
		if all(p.usage_qty is not None and p.usage_uom == parts[0].usage_uom for p in parts):
			s.bom_qty = sum(flt(p.usage_qty) for p in parts)
			s.bom_uom = parts[0].usage_uom


def onload(doc, method=None):
	"""Only enrich a saved shortage request, without creating editable duplicate rows."""
	if doc.material_request_type != "Purchase" or not cint(doc.get("custom_production_shortage_request")):
		return
	if doc.is_new() or not doc.company:
		return
	# Desk strips restricted fields *after* onload. Do not re-expose them in __onload.
	if frappe.session.user != "Administrator":
		levels = doc.get_permlevel_access("read")
		for doctype, fields in (
			(
				"Material Request",
				{
					"items",
					"company",
					"custom_production_shortage_request",
					"custom_shortage_source_allocations",
					"custom_shortage_source_work_order",
					"custom_layered_work_order",
					"custom_aki_supply_demand",
					"custom_shortage_source_stock_entry",
					"custom_shortage_source_sales_order",
				},
			),
			(
				"Material Request Item",
				{
					"item_code",
					"qty",
					"uom",
					"stock_uom",
					"warehouse",
					"bom_no",
					"sales_order",
					"sales_order_item",
				},
			),
			(
				"Material Request Source Detail",
				{
					"source_name",
					"source_row",
					"source_doctype",
					"source_uom",
					"work_order",
					"warehouse",
					"item_code",
					"qty",
				},
			),
		):
			if any(df.fieldname in fields and (df.mask or (df.permlevel and df.permlevel not in levels))
				for df in frappe.get_meta(doctype).fields):
				return
	sources = list(_sources(doc))
	if not sources:
		return
	_production(sources, doc.company)
	_sales(sources, doc.company)
	_bom(sources, doc.company)
	by_row = defaultdict(list)
	unmatched = []
	for source in sources:
		if (
			source.allocation
			or source.work_order
			or source.stock_entry
			or source.sales_order
			or source.bom_no
		):
			row = source.pop("row")
			if row:
				by_row[row].append(source)
			else:
				unmatched.append(source)
	if by_row:
		doc.set_onload("aki_material_sources", dict(by_row))
	if unmatched:
		doc.set_onload("aki_unmatched_material_sources", unmatched)
