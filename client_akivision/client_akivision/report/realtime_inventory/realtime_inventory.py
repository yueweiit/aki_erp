import frappe
from frappe import _
from frappe.utils import flt, getdate, nowdate

from erpnext.stock.report.stock_balance.stock_balance import execute as execute_stock_balance

from client_akivision.utils.access_policy_inventory import (
    get_finished_goods_bins,
    pending_production_column,
    show_current_zero_finished_goods,
    visible_item_groups,
    visible_warehouse_names,
)
from client_akivision.utils.item_categories import FINISHED_GOODS_ITEM_GROUP


def execute(filters=None):
    from client_akivision.utils import access_policy as policy
    if policy.enabled() and (not policy.is_admin() or not policy.can_view_costs()):
        from client_akivision.utils.access_policy_inventory import execute as scoped_inventory
        return scoped_inventory(frappe._dict(filters or {}))
    filters = frappe._dict(filters or {})
    company = filters.get("company") or frappe.defaults.get_user_default("Company")
    if not company:
        frappe.throw(_("请先选择公司"))
    frappe.has_permission("Company", "read", doc=company, throw=True)

    from_date = filters.get("from_date") or nowdate()
    to_date = filters.get("to_date") or nowdate()
    warehouse = filters.get("warehouse")
    item_group = filters.get("item_group")
    show_zero = show_current_zero_finished_goods(filters)
    columns = get_columns(show_zero)

    warehouses = visible_warehouse_names(company, warehouse)
    if not warehouses:
        return columns, []
    item_groups = visible_item_groups(item_group) if item_group else None

    _columns, stock_rows = execute_stock_balance(
        frappe._dict(
            {
                "company": company,
                "from_date": from_date,
                "to_date": to_date,
                "item_group": item_group,
                "warehouse": [warehouse] if warehouse else None,
                "ignore_closing_balance": 0,
                "include_zero_stock_items": int(show_zero),
                "show_stock_ageing_data": 0,
                "show_variant_attributes": 0,
                "show_alt_uom_balance": 0,
            }
        )
    )

    stock_rows = [
        row for row in stock_rows
        if row.warehouse in warehouses
        and (not show_zero or row.bal_qty or row.bal_val or row.item_group == FINISHED_GOODS_ITEM_GROUP)
    ]
    planned_qty = {}
    if show_zero:
        stock_positions = {(row.item_code, row.warehouse) for row in stock_rows}
        for row in get_finished_goods_bins(warehouses, item_groups):
            planned_qty[row.item_code] = planned_qty.get(row.item_code, 0.0) + flt(row.planned_qty)
            if (row.item_code, row.warehouse) not in stock_positions:
                stock_rows.append(frappe._dict(
                    item_code=row.item_code, warehouse=row.warehouse, item_group=FINISHED_GOODS_ITEM_GROUP,
                ))
    in_transit = get_purchase_in_transit(company, to_date, warehouses, item_groups)
    pending = {}
    if not warehouse:
        pending, unassigned = unassigned_purchase(company, to_date, item_groups)
        columns.extend(purchase_columns(to_date, include_transit=False))
        for code in pending.keys() | unassigned.keys():
            in_transit[code] = in_transit.get(code, 0) + unassigned.get(code, 0)
    codes = {row.item_code for row in stock_rows} | in_transit.keys()
    historical_locations = get_historical_locations(company, from_date, warehouses, codes)
    rows = summarize_by_item(stock_rows, from_date, to_date, in_transit, historical_locations)
    if pending:
        for row in rows:
            row.pending_purchase_qty = pending.get(row.item_code, 0.0)
    if show_zero:
        for row in rows:
            row.planned_qty = planned_qty.get(row.item_code, 0.0)
    return columns, rows


def get_columns(show_zero=False):
    columns = [
        {"label": "物料编码", "fieldname": "item_code", "fieldtype": "Link", "options": "Item", "width": 150},
        {"label": "物料名称", "fieldname": "item_name", "fieldtype": "Data", "width": 180},
        {"label": "版本", "fieldname": "version", "fieldtype": "Data", "width": 70},
        {"label": "适用机种", "fieldname": "applicable_model", "fieldtype": "Data", "width": 100},
        {"label": "类别", "fieldname": "item_group", "fieldtype": "Link", "options": "Item Group", "width": 100},
        {"label": "期初库存", "fieldname": "opening_qty", "fieldtype": "Float", "width": 100},
        {"label": "总入库", "fieldname": "in_qty", "fieldtype": "Float", "width": 90},
        {"label": "总出库", "fieldname": "out_qty", "fieldtype": "Float", "width": 90},
        {"label": "期末库存", "fieldname": "actual_qty", "fieldtype": "Float", "width": 100},
        {"label": "采购在途数量", "fieldname": "in_transit_qty", "fieldtype": "Float", "width": 110},
        {"label": "新库位", "fieldname": "new_location", "fieldtype": "Data", "width": 180},
        {"label": "历史库位", "fieldname": "historical_location", "fieldtype": "Data", "width": 180},
        {"label": "仓库", "fieldname": "warehouses", "fieldtype": "Data", "width": 180},
        {"label": "盘点日期", "fieldname": "count_date", "fieldtype": "Date", "width": 100},
        {"label": "单位成本", "fieldname": "valuation_rate", "fieldtype": "Currency", "width": 100},
        {"label": "库存金额", "fieldname": "stock_value", "fieldtype": "Currency", "width": 110},
        {"label": "理论余数", "fieldname": "theoretical_qty", "fieldtype": "Float", "width": 100},
        {"label": "差值", "fieldname": "difference_qty", "fieldtype": "Float", "width": 80},
    ]
    if show_zero:
        columns.insert(9, pending_production_column())
    return columns


def purchase_columns(to_date, *, include_transit):
    columns = []
    if getdate(to_date) == getdate(nowdate()):
        columns.append({"label": _("Unassigned Qty to Purchase"), "fieldname": "pending_purchase_qty",
                        "fieldtype": "Float", "width": 155})
    if include_transit:
        columns.append({"label": _("Unassigned Qty in Transit"), "fieldname": "in_transit_qty",
                        "fieldtype": "Float", "width": 155})
    return columns


def _permitted(doctype, company):
    from client_akivision.utils.auto_draft_read import _apply_document_read

    if not frappe.has_permission(doctype, "read"):
        return None
    query = frappe.qb.get_query(doctype, fields=["name"], filters={"company": company, "docstatus": 1},
                                ignore_permissions=False, distinct=True)
    # Additional named parameters in the containing SQL are bound by the driver.
    return _apply_document_read(query, doctype, frappe.session.user).get_sql().replace("%", "%%")


def unassigned_purchase(company, to_date, item_groups=None):
    """Company-level only. Never post projected balances to a placeholder Bin."""
    from collections import defaultdict
    from client_akivision.utils.supply_buying import orders_by_request

    pending = defaultdict(float)
    transit = get_purchase_in_transit(company, to_date, (), item_groups, unassigned=True)
    if getdate(to_date) != getdate(nowdate()) or not (allowed := _permitted("Material Request", company)):
        return pending, transit
    group = "AND i.item_group IN %(groups)s" if item_groups is not None else ""
    requests = frappe.db.sql(f"""SELECT r.name, r.item_code, r.stock_qty
        FROM `tabMaterial Request Item` r JOIN `tabMaterial Request` m ON m.name=r.parent
        JOIN tabItem i ON i.name=r.item_code
        WHERE m.company=%(company)s AND m.docstatus=1 AND m.material_request_type='Purchase'
        AND m.name IN ({allowed}) AND m.status NOT IN ('Stopped','Cancelled','Received','Completed')
        AND i.is_stock_item=1 AND COALESCE(r.warehouse,'')='' {group}""",
        {"company": company, "groups": tuple(item_groups or ())}, as_dict=True)
    ordered = defaultdict(float)
    for row in orders_by_request([r.name for r in requests]):
        if row.docstatus == 1:
            ordered[row.request_row] += flt(row.stock_qty)
    for r in requests:
        remaining = flt(r.stock_qty) - ordered[r.name]
        if remaining > 0:
            pending[r.item_code] += remaining
    return pending, transit


def get_purchase_in_transit(company, to_date, warehouses, item_groups=None, *, unassigned=False):
    if unassigned:
        if not (allowed := _permitted("Purchase Order", company)):
            return {}
        location = f"""COALESCE(poi.warehouse,'')='' AND po.name IN ({allowed}) AND i.is_stock_item=1
            AND COALESCE(poi.delivered_by_supplier,0)=0 AND COALESCE(po.is_subcontracted,0)=0"""
    else:
        location = "poi.warehouse IN %(warehouses)s"
    if not warehouses and not unassigned:
        return {}
    params = {"company": company, "to_date": to_date, "warehouses": tuple(warehouses)}
    group_condition = ""
    if item_groups is not None:
        group_condition = "AND i.item_group IN %(item_groups)s"
        params["item_groups"] = tuple(item_groups)
    rows = frappe.db.sql(
        f"""WITH order_lines AS (
            SELECT poi.name, poi.item_code, poi.stock_qty
            FROM `tabPurchase Order` po
            JOIN `tabPurchase Order Item` poi ON poi.parent = po.name
            JOIN `tabItem` i ON i.name = poi.item_code
            WHERE po.docstatus = 1 AND po.status NOT IN ('Closed','Cancelled','On Hold') AND po.company = %(company)s
              AND po.transaction_date <= %(to_date)s AND {location}
              {group_condition}
        ), receipt_quantities AS (
            SELECT ri.purchase_order_item AS order_line, SUM(COALESCE(ri.received_qty, 0)
                * COALESCE(NULLIF(ri.conversion_factor, 0), 1)) AS received
            FROM order_lines ordered
            JOIN `tabPurchase Receipt Item` ri ON ri.purchase_order_item = ordered.name
            JOIN `tabPurchase Receipt` pr ON pr.name = ri.parent
            WHERE pr.docstatus = 1 AND pr.company = %(company)s AND pr.posting_date <= %(to_date)s
            GROUP BY ri.purchase_order_item
            UNION ALL
            SELECT ii.po_detail AS order_line, SUM(COALESCE(ii.received_qty, 0)
                * COALESCE(NULLIF(ii.conversion_factor, 0), 1)) AS received
            FROM order_lines ordered
            JOIN `tabPurchase Invoice Item` ii ON ii.po_detail = ordered.name
            JOIN `tabPurchase Invoice` pi ON pi.name = ii.parent
            WHERE pi.docstatus = 1 AND pi.update_stock = 1 AND pi.company = %(company)s
              AND pi.posting_date <= %(to_date)s
            GROUP BY ii.po_detail
        ), received_per_line AS (
            SELECT order_line, SUM(received) AS received
            FROM receipt_quantities GROUP BY order_line
        )
        SELECT ordered.item_code,
            SUM(GREATEST(ordered.stock_qty - COALESCE(receipts.received, 0), 0)) AS in_transit_qty
        FROM order_lines ordered
        LEFT JOIN received_per_line receipts ON receipts.order_line = ordered.name
        GROUP BY ordered.item_code HAVING in_transit_qty > 0""",
        params, as_dict=True,
    )
    return {row.item_code: flt(row.in_transit_qty) for row in rows}


def get_historical_locations(company, from_date, warehouses, item_codes):
    if not item_codes or not warehouses:
        return {}
    rows = frappe.db.sql(
        """SELECT DISTINCT item_code, warehouse FROM `tabStock Ledger Entry`
        WHERE company = %(company)s AND warehouse IN %(warehouses)s AND item_code IN %(item_codes)s
          AND posting_date < %(from_date)s AND is_cancelled = 0""",
        {"company": company, "from_date": from_date, "warehouses": tuple(warehouses),
         "item_codes": tuple(item_codes)}, as_dict=True,
    )
    locations = {}
    for row in rows:
        locations.setdefault(row.item_code, []).append(row.warehouse)
    return {item_code: ", ".join(sorted(set(warehouses))) for item_code, warehouses in locations.items()}


def summarize_by_item(stock_rows, from_date, to_date, in_transit=None, historical_locations=None):
    in_transit = in_transit or {}
    historical_locations = historical_locations or {}
    item_codes = list({row.item_code for row in stock_rows} | set(in_transit))
    if not item_codes:
        return []

    item_fields = ["name", "item_group", "item_name"]
    item_meta = frappe.get_meta("Item")
    if item_meta.has_field("custom_version"):
        item_fields.append("custom_version")
    if item_meta.has_field("custom_applicable_model"):
        item_fields.append("custom_applicable_model")

    item_details = {
        row.name: row
        for row in frappe.get_list(
            "Item",
            filters={"name": ["in", item_codes]},
            fields=item_fields, limit_page_length=0,
        )
    }

    summary = {}
    for row in stock_rows:
        if row.item_code not in item_details:
            continue
        data = summary.setdefault(
            row.item_code,
            frappe._dict(
                {
                    "item_code": row.item_code,
                    "item_name": row.item_name or item_details[row.item_code].get("item_name") or row.item_code,
                    "version": item_details[row.item_code].get("custom_version") or "",
                    "applicable_model": item_details[row.item_code].get("custom_applicable_model") or "",
                    "item_group": row.item_group,
                    "opening_qty": 0.0,
                    "in_qty": 0.0,
                    "out_qty": 0.0,
                    "actual_qty": 0.0,
                    "stock_value": 0.0,
                    "warehouses": [],
                    "new_location": "",
                    "historical_location": historical_locations.get(row.item_code, ""),
                    "count_date": to_date,
                    "in_transit_qty": flt(in_transit.get(row.item_code, 0)),
                },
            ),
        )
        data.opening_qty += flt(row.opening_qty)
        data.in_qty += flt(row.in_qty)
        data.out_qty += flt(row.out_qty)
        data.actual_qty += flt(row.bal_qty)
        data.stock_value += flt(row.bal_val)
        if row.warehouse:
            data.warehouses.append(row.warehouse)

    result = []
    for row in summary.values():
        row.warehouses = ", ".join(sorted(set(row.warehouses)))
        row.new_location = row.warehouses
        row.valuation_rate = flt(row.stock_value / row.actual_qty) if row.actual_qty else 0.0
        row.theoretical_qty = flt(row.opening_qty + row.in_qty - row.out_qty)
        row.difference_qty = flt(row.actual_qty - row.theoretical_qty)
        result.append(row)

    for item_code, qty in in_transit.items():
        if item_code in summary or item_code not in item_details:
            continue
        details = item_details[item_code]
        result.append(
            frappe._dict(
                {
                    "item_code": item_code,
                    "item_name": details.get("item_name") or item_code,
                    "version": details.get("custom_version") or "",
                    "applicable_model": details.get("custom_applicable_model") or "",
                    "item_group": details.get("item_group") or "",
                    "opening_qty": 0.0,
                    "in_qty": 0.0,
                    "out_qty": 0.0,
                    "actual_qty": 0.0,
                    "stock_value": 0.0,
                    "warehouses": "",
                    "new_location": "",
                    "historical_location": historical_locations.get(item_code, ""),
                    "count_date": to_date,
                    "valuation_rate": 0.0,
                    "theoretical_qty": 0.0,
                    "difference_qty": 0.0,
                    "in_transit_qty": flt(qty),
                }
            )
        )

    return sorted(result, key=lambda row: row.item_code)
