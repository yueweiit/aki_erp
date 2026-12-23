import frappe
from frappe import _
from frappe.utils import cint, flt

from client_akivision.utils import job_scope
from client_akivision.utils.access_policy_inventory import sales_warehouses
from client_akivision.utils.item_categories import product_table_filters


MAX_ITEM_CODES = 100


def _parse_item_codes(item_codes):
	parsed = frappe.parse_json(item_codes or [])
	if not isinstance(parsed, list):
		frappe.throw(_("item_codes must be a list."))
	codes = list(dict.fromkeys(str(code).strip() for code in parsed if str(code).strip()))
	if len(codes) > MAX_ITEM_CODES:
		frappe.throw(_("A maximum of {0} items can be requested.").format(MAX_ITEM_CODES))
	return codes


def _sales_locations(company):
	# Older product lookups have no company selector. Never mix balances of two
	# companies or make editing a product depend on having a default company.
	company = company or frappe.defaults.get_user_default("Company")
	if not company:
		companies = frappe.get_list("Warehouse", filters={"disabled": 0, "is_group": 0},
			pluck="company", distinct=True, order_by="company", limit_page_length=2)
		if len(companies) != 1 or not companies[0]:
			return set()
		company = companies[0]
	frappe.has_permission("Company", "select", doc=company, throw=True)
	finished, samples = sales_warehouses(company)
	return finished | samples


@frappe.whitelist()
def get_item_list_stock_context(
	item_codes=None, warehouse=None, include_zero_qty=0, view=None, product_scope=None, company=None,
):
	"""Return read-only warehouse stock and reorder context for Item List rows."""
	if view == "sales_product":
		from client_akivision.utils.item_product_identity import can_view_products
		if not can_view_products():
			frappe.throw(_("You do not have access to the product list."), frappe.PermissionError)
	item_codes = _parse_item_codes(item_codes)
	if not item_codes:
		return {"items": {}}
	for doctype in (("Item", "Bin", "Warehouse") if view == "sales_product" else ("Item", "Bin", "Item Reorder", "Warehouse")):
		parent_doctype = "Item" if doctype == "Item Reorder" else None
		if not frappe.has_permission(doctype, "read", parent_doctype=parent_doctype):
			frappe.throw(_("You do not have permission to read {0}.").format(doctype), frappe.PermissionError)
	if view != "sales_product" and frappe.session.user != "Administrator":
		item_meta = frappe.get_meta("Item")
		reorder_permlevel = item_meta.get_field("reorder_levels").permlevel
		if reorder_permlevel and reorder_permlevel not in item_meta.get_permlevel_access("read"):
			frappe.throw(
				_("You do not have permission to read {0}.").format(_("Item Reorder")),
				frappe.PermissionError,
			)

	item_filters = [["Item", "name", "in", item_codes]]
	if view == "sales_product":
		item_filters.extend(
			product_table_filters(product_scope) if product_scope
			else [["Item", "is_sales_item", "=", 1], ["Item", "disabled", "=", 0]]
		)
	item_rows = frappe.get_list(
		"Item",
		filters=item_filters,
		fields=["name", "stock_uom"],
		limit_page_length=MAX_ITEM_CODES,
	)
	allowed_codes = {row.name for row in item_rows}
	if not allowed_codes:
		return {"items": {}}
	sales_summary = view == "sales_product" and job_scope.sales_inventory_summary()
	if sales_summary:
		# Product details and older order forms still call this endpoint directly.
		allowed_warehouses = _sales_locations(company)
	else:
		allowed_warehouses = set(frappe.get_list("Warehouse", pluck="name", limit_page_length=0))
	if warehouse and warehouse not in allowed_warehouses:
		frappe.throw(_("You do not have permission to read this warehouse."), frappe.PermissionError)
	if not allowed_warehouses:
		empty = {row.name: {"stock_uom": row.stock_uom, "warehouses": [], "reorder_levels": []} for row in item_rows}
		return {"items": empty, "warehouse": warehouse, **({"stock_unavailable": True} if sales_summary else {})}

	bin_filters = {"item_code": ["in", list(allowed_codes)], "warehouse": ["in", list(allowed_warehouses)]}
	if warehouse:
		bin_filters["warehouse"] = warehouse
	if not cint(include_zero_qty):
		bin_filters["actual_qty"] = ["!=", 0]
	bin_rows = frappe.get_list(
		"Bin",
		filters=bin_filters,
		fields=["item_code", "warehouse", "actual_qty", "reserved_qty", "projected_qty"],
		order_by="item_code asc, warehouse asc",
		limit_page_length=0,
	)

	reorder_filters = {
		"parenttype": "Item",
		"parentfield": "reorder_levels",
		"parent": ["in", list(allowed_codes)],
		"warehouse": ["in", list(allowed_warehouses)],
	}
	if warehouse:
		reorder_filters["warehouse"] = warehouse
	reorder_rows = [] if view == "sales_product" else frappe.get_list(
		"Item Reorder",
		filters=reorder_filters,
		fields=["parent as item_code", "warehouse", "warehouse_reorder_level"],
		order_by="parent asc, idx asc",
		parent_doctype="Item",
		limit_page_length=0,
	)

	result = {
		row.name: {"stock_uom": row.stock_uom, "warehouses": [], "reorder_levels": []}
		for row in item_rows
	}
	for row in bin_rows:
		result[row.item_code]["warehouses"].append(
			{"warehouse": row.warehouse, "actual_qty": flt(row.actual_qty),
			 "reserved_qty": flt(row.reserved_qty), "projected_qty": flt(row.projected_qty)}
		)
	for row in reorder_rows:
		result[row.item_code]["reorder_levels"].append(
			{"warehouse": row.warehouse, "warehouse_reorder_level": flt(row.warehouse_reorder_level)}
		)

	return {"items": result, "warehouse": warehouse}
