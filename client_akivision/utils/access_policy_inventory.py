"""Permission-aware historical inventory quantities for operational staff."""

import frappe
from frappe import _
from frappe.utils import flt, getdate, nowdate
from frappe.utils.nestedset import get_descendants_of

from client_akivision.utils import access_policy as policy


def visible_warehouse_names(company, requested=None, *, include_disabled=True):
	filters = {"company": company}
	if not include_disabled:
		filters["disabled"] = 0
	rows = frappe.get_list("Warehouse", filters=filters, fields=["name", "is_group", "lft", "rgt"],
		limit_page_length=0)
	if requested:
		branch = next((row for row in rows if row.name == requested), None)
		if not branch:
			frappe.throw(_("Select a warehouse you can read in this company."), frappe.PermissionError)
		if not branch.is_group:
			return {branch.name}
		rows = [row for row in rows if branch.lft < row.lft < branch.rgt]
	return {row.name for row in rows if not row.is_group}


def visible_item_groups(item_group):
	frappe.has_permission("Item Group", "read", doc=item_group, throw=True)
	return [item_group, *get_descendants_of("Item Group", item_group)]


def execute(filters):
	company = filters.get("company") or frappe.defaults.get_user_default("Company")
	if not company:
		frappe.throw(_("Please select a company."))
	frappe.has_permission("Company", "read", doc=company, throw=True)
	frappe.has_permission("Bin", "read", throw=True)
	warehouses = visible_warehouse_names(company, filters.get("warehouse"), include_disabled=False)
	item_filters = {"is_stock_item": 1}
	if filters.get("item_group"):
		item_filters["item_group"] = ["in", visible_item_groups(filters["item_group"])]
	items = frappe.get_list("Item", filters=item_filters,
		fields=["name", "item_name", "stock_uom"], limit_page_length=0)
	columns = [{"label": _(label), "fieldname": name, "fieldtype": kind, **extra} for label, name, kind, extra in [
		("Item Code", "item_code", "Link", {"options": "Item", "width": 180}),
		("Item Name", "item_name", "Data", {"width": 180}),
		("Warehouse", "warehouse", "Link", {"options": "Warehouse", "width": 180}),
		("Actual Qty", "actual_qty", "Float", {"width": 120}),
		("Stock UOM", "stock_uom", "Link", {"options": "UOM", "width": 90}),
	]]
	if not warehouses or not items:
		return columns, []
	to_date = getdate(filters.get("to_date") or nowdate())
	# Explicit allowed sets precede aggregation. Do not aggregate globally then filter totals.
	quantities = frappe.db.sql("""SELECT item_code,warehouse,SUM(actual_qty) AS actual_qty
		FROM `tabStock Ledger Entry` WHERE company=%s AND warehouse IN %s AND item_code IN %s
		AND posting_date<=%s AND is_cancelled=0 GROUP BY item_code,warehouse
		HAVING ABS(SUM(actual_qty))>0.000001 ORDER BY item_code,warehouse""",
		(company, tuple(warehouses), [i.name for i in items], to_date), as_dict=True)
	by_code = {i.name: i for i in items}
	return columns, [{**row, "item_name": by_code[row.item_code].item_name,
		"stock_uom": by_code[row.item_code].stock_uom, "actual_qty": flt(row.actual_qty)} for row in quantities]


@frappe.whitelist()
def latest_stock_qty(item_code, warehouse=None):
	from erpnext.stock.utils import get_latest_stock_qty as original
	if not policy.enabled():
		return original(item_code, warehouse)
	frappe.get_doc("Item", item_code).check_permission("read")
	filters = {"item_code": item_code}
	if warehouse:
		group = frappe.get_doc("Warehouse", warehouse)
		group.check_permission("read")
		filters["warehouse"] = ["in", frappe.get_list("Warehouse", filters={"lft": [">=", group.lft],
			"rgt": ["<=", group.rgt]}, pluck="name", limit_page_length=0)]
	return sum(flt(row.actual_qty) for row in frappe.get_list("Bin", filters=filters,
		fields=["actual_qty"], limit_page_length=0))


@frappe.whitelist()
def stock_dashboard(item_code=None, warehouse=None, item_group=None, start=0, sort_by="actual_qty", sort_order="desc"):
	from erpnext.stock.dashboard.item_dashboard import get_data as original
	from frappe.utils import cint, escape_html
	if not policy.enabled():
		return original(item_code, warehouse, item_group, start, sort_by, sort_order)
	quantity_fields = ["projected_qty", "reserved_qty", "reserved_qty_for_production", "reserved_qty_for_sub_contract", "actual_qty"]
	if sort_by not in ["item_code", "warehouse", *quantity_fields] or sort_order.lower() not in {"asc", "desc"}:
		frappe.throw(_("Invalid inventory sort order."))
	item_filters = {"name": item_code} if item_code else {}
	if item_group:
		item_filters["item_group"] = item_group
	items = frappe.get_list("Item", filters=item_filters, fields=["name", "item_name", "stock_uom", "has_batch_no", "has_serial_no"], limit_page_length=0)
	by_code = {row.name: row for row in items}
	warehouses = frappe.get_list("Warehouse", filters={"name": warehouse} if warehouse else {}, pluck="name", limit_page_length=0)
	if not items or not warehouses:
		return []
	fields = ["item_code", "warehouse", *quantity_fields]
	if policy.can_view_costs():
		fields.append("valuation_rate")
	rows = frappe.get_list("Bin", filters={"item_code": ["in", list(by_code)], "warehouse": ["in", warehouses]},
		or_filters={field: ["!=", 0] for field in quantity_fields}, fields=fields,
		order_by=f"{sort_by} {sort_order}", limit_start=max(cint(start), 0), limit_page_length=21)
	from erpnext.stock.dashboard.item_dashboard import get_reserved_stock_details
	reserved = get_reserved_stock_details([r.item_code for r in rows], [r.warehouse for r in rows])
	for row in rows:
		item = by_code[row.item_code]
		row.update(item_name=escape_html(item.item_name or ""), stock_uom=escape_html(item.stock_uom or ""),
			disable_quick_entry=bool(item.has_batch_no or item.has_serial_no), reserved_stock=flt(reserved.get((row.item_code, row.warehouse))))
		row.item_code = escape_html(row.item_code)
		row.warehouse = escape_html(row.warehouse)
	return rows
