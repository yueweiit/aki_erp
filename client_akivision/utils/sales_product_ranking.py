"""Ordered quantities for the Selling workspace."""

from collections import Counter, defaultdict
from decimal import Decimal
from functools import cache

import frappe
from erpnext.stock.doctype.item.item import get_uom_conv_factor
from frappe import _
from frappe.utils import cint, create_batch

from client_akivision.client_akivision.api.unified_sales_orders import _order_children, _readable_child_fields
from client_akivision.utils import amount_protection, sales_archive_items
from client_akivision.utils.order_dashboard_metrics import _sales_filters, _sales_scope
from client_akivision.utils.sales_dashboard_history import get_archive_orders

RANKING_BLOCK = "Top 10 Selling Products"
ORDER = "Sales Order"
ORDER_ITEM = "Sales Order Item"
QUANTITY_FIELDS = ("item_code", "qty", "uom", "stock_qty", "stock_uom")
BATCH_SIZE = 500
REVIEW_PAGE_SIZE = 30


def _can_read(user=None):
	return not amount_protection.enabled() and frappe.has_permission(ORDER, "read", user=user)


def has_ranking_block_permission(doc, ptype="read", user=None):
	if doc.name == RANKING_BLOCK and ptype in ("read", "select") and not _can_read(user):
		return False


def _formal_quantities(scope, fields):
	quantities = defaultdict(Decimal)
	names = {}
	stock_units = defaultdict(set)
	filters = _sales_filters(ORDER, scope)
	last = ""
	while True:
		orders = frappe.get_list(
			ORDER,
			filters=[*filters, [ORDER, "name", ">", last]],
			pluck="name",
			order_by="name asc",
			page_length=BATCH_SIZE,
		)
		if not orders:
			break
		for row in _order_children(ORDER_ITEM, "items", orders, fields):
			if not row.item_code or not row.qty or row.qty <= 0:
				continue
			if row.get("item_name"):
				names.setdefault(row.item_code, row.item_name)
			if row.stock_uom:
				stock_units[row.item_code].add(row.stock_uom)
			use_stock = row.stock_uom and (row.stock_qty or 0) > 0
			unit, qty = (row.stock_uom, row.stock_qty) if use_stock else (row.uom, row.qty)
			if unit:
				quantities[row.item_code, unit] += Decimal(str(qty))
		if len(orders) < BATCH_SIZE:
			break
		last = orders[-1]
	return quantities, names, stock_units


def _item_masters(codes):
	if not codes:
		return {}
	permitted = sales_archive_items.readable_master_fields()
	if "stock_uom" not in permitted:
		return {}
	fields = ["name", "stock_uom"]
	fields.extend(field for field in ("item_name", "custom_internal_model", "variant_of") if field in permitted)
	return {
		item.name: item
		for batch in create_batch(sorted(codes), BATCH_SIZE)
		for item in frappe.get_list("Item", filters={"name": ["in", batch]}, fields=fields, page_length=0)
		if item.stock_uom
	}


def _item_conversions(codes):
	doctype = "UOM Conversion Detail"
	fields = ["uom", "conversion_factor"]
	if not codes or not set(fields).issubset(_readable_child_fields(doctype, "uoms", "Item")):
		return {}
	return {
		(row.parent, row.uom): row.conversion_factor
		for batch in create_batch(sorted(codes), BATCH_SIZE)
		for row in _order_children(doctype, "uoms", batch, fields, "Item")
	}


def _ranking_context(filters):
	if not _can_read():
		frappe.throw(_("You are not permitted to view these sales documents."), frappe.PermissionError)
	fields = _readable_child_fields(ORDER_ITEM, "items")
	if not set(QUANTITY_FIELDS).issubset(fields):
		frappe.throw(_("You are not permitted to view these sales documents."), frappe.PermissionError)
	return _sales_scope(frappe._dict(frappe.parse_json(filters) or {})), fields


def _archived_quantities(scope, fields):
	archive, unavailable = get_archive_orders(
		ORDER,
		scope.company,
		scope.currency,
		include_closed=scope.include_closed_orders,
		read_amounts=False,
		product_line_fields=fields,
		allow_sales_lead=True,
	)
	lines = []
	for order in archive:
		if scope.start and (not order.date or not scope.start <= order.date <= scope.end):
			continue
		for line in order.product_lines or [frappe._dict(row=order.row, issue="missing_detail")]:
			if not order.counted:
				line.issue = order.issue or "header"
			lines.append(line)

	matches = sales_archive_items.resolve_items({line.lookup for line in lines if not line.issue}, ORDER, fields)
	for line in lines:
		if not line.issue:
			line.item_code, line.issue = matches[line.lookup]
	return lines, unavailable


def _quantity_totals(official, recorded_units, archive_lines):
	archive_units = {(line.item_code, line.uom) for line in archive_lines if not line.issue}
	product_units = official.keys() | archive_units
	items = _item_masters({code for code, _ in product_units})
	units = {code: next(iter(recorded)) for code, recorded in recorded_units.items() if len(recorded) == 1}
	units.update((code, item.stock_uom) for code, item in items.items())
	needs_conversion = {code for code, unit in product_units if code in items and unit != units[code]}
	templates = _item_masters({items[code].variant_of for code in needs_conversion if items[code].variant_of})
	template_for = {
		code: template.name
		for code in needs_conversion
		if (template := templates.get(items[code].variant_of)) and template.stock_uom == units[code]
	}
	conversions = _item_conversions(needs_conversion | set(template_for.values()))
	unit_factor = cache(get_uom_conv_factor)
	totals = defaultdict(Decimal)

	def add_quantity(code, unit, qty):
		stock_unit = units.get(code)
		if not stock_unit or not unit or qty is None or qty <= 0:
			return False
		factor = 1
		if unit != stock_unit:
			factor = conversions.get((code, unit))
			if factor is None:
				factor = conversions.get((template_for.get(code), unit))
			if factor is None:
				factor = unit_factor(unit, stock_unit)
		if not factor or factor <= 0:
			return False
		totals[code] += qty * Decimal(str(factor))
		return True

	for (code, unit), qty in official.items():
		add_quantity(code, unit, qty)
	for line in archive_lines:
		if line.issue:
			continue
		if line.item_code not in items:
			line.issue = "stock_uom_unavailable"
		elif not add_quantity(line.item_code, line.uom, line.quantity):
			line.issue = "missing_conversion"
	return totals, units, items


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
def get_sales_product_ranking(filters=None):
	scope, fields = _ranking_context(filters)
	if not scope:
		return {"rows": []}

	official, names, recorded_units = _formal_quantities(scope, [*QUANTITY_FIELDS, *sorted(fields & {"item_name"})])
	archive_lines, unavailable = _archived_quantities(scope, fields)
	totals, units, items = _quantity_totals(official, recorded_units, archive_lines)
	reasons = Counter(line.issue for line in archive_lines if line.issue)
	review_count = sum(reasons.values())
	included_count = len(archive_lines) - review_count
	return {
		"company": scope.company,
		"fiscal_year": scope.fiscal_year,
		"history_included": bool(included_count),
		"history_incomplete": bool(review_count),
		"history_included_count": included_count,
		"history_review_count": review_count,
		"history_review_reasons": dict(reasons),
		"history_unavailable": unavailable,
		"rows": [
			{
				"item_code": code,
				"item_name": getattr(items.get(code), "item_name", None) or names.get(code),
				"internal_model": getattr(items.get(code), "custom_internal_model", None) or None,
				"quantity": totals[code],
				"uom": units[code],
			}
			for code in sorted(totals, key=lambda code: (-totals[code], code))[:10]
		],
	}


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
def get_sales_product_ranking_reviews(filters=None, start: int = 0):
	scope, fields = _ranking_context(filters)
	if not scope:
		return {"rows": [], "total": 0, "page_size": REVIEW_PAGE_SIZE}
	lines, unavailable = _archived_quantities(scope, fields)
	_quantity_totals({}, {}, lines)
	pending = sorted((line for line in lines if line.issue), key=lambda line: line.row)
	start = max(0, cint(start))
	return {
		"rows": [
			{
				"row": line.row, "product_code": line.source_item_code or "",
				"quantity": line.source_quantity or "", "uom": line.source_uom or "",
				"reason": line.issue,
				**({"source_rows": list(line.source_rows)} if line.source_rows and len(line.source_rows) > 1 else {}),
			}
			for line in pending[start:start + REVIEW_PAGE_SIZE]
		],
		"total": len(pending),
		"page_size": REVIEW_PAGE_SIZE,
		"reasons": dict(Counter(line.issue for line in pending)),
		"history_unavailable": unavailable,
	}
