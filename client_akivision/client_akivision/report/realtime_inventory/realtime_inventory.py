from collections import defaultdict
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import flt, getdate, nowdate

from custom_filters.custom_filters.warehouse import inventory_locations
from erpnext.stock.report.stock_balance.stock_balance import execute as execute_stock_balance

from client_akivision.utils import access_policy as policy, job_profiles, job_scope
from client_akivision.utils.access_policy_inventory import (
    get_finished_goods_bins,
    pending_production_column,
    sales_warehouses,
    show_current_zero_finished_goods,
    visible_item_groups,
    visible_warehouse_names,
)
from client_akivision.utils.inventory_read_scope import REPORT_WAREHOUSE_FILTER, can_view_company_inventory
from client_akivision.utils.item_categories import FINISHED_GOODS_ITEM_GROUP


def execute(filters=None):
    return _inventory_report(frappe._dict(filters or {}), include_values=policy.can_view_inventory_value())


def _item_scope(filters, item_groups, *, sales=False):
    requested = filters.get("item_code")
    if isinstance(requested, str):
        requested = frappe.parse_json(requested) if requested.startswith("[") else [requested]
    item_filters = {"is_stock_item": 1}
    if requested:
        if not isinstance(requested, list) or not all(isinstance(v, str) and v for v in requested):
            frappe.throw(_("Invalid item selection."))
        item_filters["name"] = ["in", requested]
    if item_groups is not None:
        item_filters["item_group"] = ["in", item_groups]
    # The site's configured finished groups are enforced by the responsibility policy.
    # Without that policy the dedicated sales role still means finished goods only.
    profiles = job_profiles.assigned()
    if job_scope.finished_only(profiles) or (
        not profiles and not policy.enabled() and not policy.is_admin() and policy.FINISHED_STOCK in policy.roles()
    ):
        if item_groups is not None and FINISHED_GOODS_ITEM_GROUP not in item_groups:
            return {}
        item_filters["item_group"] = FINISHED_GOODS_ITEM_GROUP
    fields = ["name", "item_name", "stock_uom", "item_group"]
    meta = frappe.get_meta("Item")
    if sales:
        if not meta.has_field("custom_internal_model"):
            return {}
        item_filters["disabled"] = 0
        fields = ["name", "stock_uom", "custom_internal_model"]
    else:
        fields.extend(field for field in ("custom_version", "custom_applicable_model") if meta.has_field(field))
    return {r.name: r for r in frappe.get_list("Item", filters=item_filters, fields=fields, limit_page_length=0)}


def inventory_rows(filters, *, include_values):
    """Keep the two-value contract for quantity-only callers."""
    return _inventory_report(filters, include_values=include_values)[:2]


def _source_scope(filters):
    items = filters.get("item_code") or filters.get("item_group")
    if filters.get("warehouse"):
        return _("Selected items and warehouses") if items else _("Selected warehouses")
    return _("Selected items") if items else None


def _sales_inventory(company, filters, scope):
    search = filters.get("internal_model")
    if search is not None and not isinstance(search, str):
        frappe.throw(_("Enter the internal model as text."))
    search = (search or "").strip().casefold()
    finished, samples = sales_warehouses(company)
    # A category outside a link's scope is unknown, not a zero balance.
    locations = finished | samples
    if filters.get("warehouse"):
        locations &= visible_warehouse_names(company, filters.warehouse, include_disabled=False)
    show_finished = bool(finished & locations)
    show_samples = bool(samples & locations)

    def quantity_column(label, fieldname, included):
        # Preserve the scope in print, CSV and Excel even when filter captions are off.
        return {
            "label": _("{0} ({1})").format(label, scope) if scope else label,
            "fieldname": fieldname, "fieldtype": "Float" if included else "Data",
            "width": 260 if scope else 150,
        }

    columns = [
        {"label": _("Internal Model", context="Sales inventory"), "fieldname": "internal_model",
         "fieldtype": "Data", "width": 220},
        quantity_column(_("Finished Goods Inventory"), "finished_qty", show_finished),
        quantity_column(_("Sample Stock"), "sample_qty", show_samples),
        {"label": _("Unit"), "fieldname": "stock_uom", "fieldtype": "Data", "width": 90},
    ]
    if not locations:
        return columns, []
    groups = visible_item_groups(filters.item_group) if filters.get("item_group") else None
    items = _item_scope(filters, groups, sales=True)
    models = {}
    for code, item in items.items():
        model = (item.custom_internal_model or "").strip()
        if model and search in model.casefold():
            models[code] = (model, item.stock_uom or "")
    if not models:
        return columns, []

    # Current physical balances only. Read neither valuation nor purchase/production projections.
    bins = frappe.get_list(
        "Bin", filters={"warehouse": ["in", sorted(locations)], "item_code": ["in", list(models)]},
        fields=["item_code", "warehouse", "actual_qty"], limit_page_length=0,
    )
    finished_totals, sample_totals = defaultdict(Decimal), defaultdict(Decimal)
    for position in bins:
        totals = sample_totals if position.warehouse in samples else finished_totals
        totals[models[position.item_code]] += Decimal(str(position.actual_qty or 0))

    missing_finished = "—" if finished else _("Not configured")
    missing_samples = "—" if samples else _("Not configured")
    rows = []
    for model, unit in sorted(set(models.values())):
        finished_qty, sample_qty = finished_totals[model, unit], sample_totals[model, unit]
        if not (finished_qty or sample_qty or search or filters.get("item_code")):
            continue
        rows.append(frappe._dict(
            internal_model=model, stock_uom=unit,
            finished_qty=flt(finished_qty) if show_finished else missing_finished,
            sample_qty=flt(sample_qty) if show_samples else missing_samples,
        ))
    return columns, rows


def _inventory_report(filters, *, include_values):
    company = filters.get("company") or frappe.defaults.get_user_default("Company")
    if not company:
        frappe.throw(_("Please select a company."))
    frappe.has_permission("Company", "select", doc=company, throw=True)
    for doctype in ("Item", "Bin", "Warehouse"):
        frappe.has_permission(doctype, "read", throw=True)
    if filters.get(REPORT_WAREHOUSE_FILTER):
        filters = frappe._dict(filters)
        filters.warehouse = filters.get("warehouse") or filters[REPORT_WAREHOUSE_FILTER]
        if not isinstance(filters.warehouse, str):
            frappe.throw(_("Select a warehouse you can read in this company."), frappe.PermissionError)
        if not can_view_company_inventory():
            frappe.has_permission("Warehouse", "read", doc=filters.warehouse, throw=True)

    if job_scope.sales_inventory_summary():
        scope = _source_scope(filters)
        columns, rows = _sales_inventory(company, filters, scope)
        message = _("Scope: {0}. A dash means this stock was excluded by the filter.").format(scope) if scope else None
        # Never total across different units in the Desk table or its exports.
        return columns, rows, message, None, None, True

    to_date = getdate(filters.get("to_date") or nowdate())
    from_date = getdate(filters.get("from_date") or to_date)
    if from_date > to_date:
        frappe.throw(_("From Date cannot be after To Date."))
    warehouse = filters.get("warehouse")
    show_zero = show_current_zero_finished_goods(filters)
    columns = get_columns(show_zero, include_values)
    company_totals = not warehouse and not job_scope.workshop_only(job_profiles.assigned())
    if company_totals:
        columns.extend(purchase_columns(to_date, include_transit=False))
    warehouses = visible_warehouse_names(company, warehouse, include_disabled=include_values)
    if not warehouses:
        return columns, []
    item_groups = visible_item_groups(filters.item_group) if filters.item_group else None
    items = _item_scope(filters, item_groups)
    if not items:
        return columns, []

    # Pass the permitted leaves and codes to both closing-balance and ledger queries.
    _columns, balances = execute_stock_balance(frappe._dict(
        company=company, from_date=from_date, to_date=to_date, item_code=list(items),
        warehouse=sorted(warehouses), warehouse_leaves_only=True, include_zero_stock_items=1,
        show_stock_ageing_data=0, show_variant_attributes=0, show_alt_uom_balance=0,
    ))
    positions = {}
    for row in balances:
        if row.warehouse not in warehouses or row.item_code not in items:
            continue
        if (row.bal_qty or row.in_qty or row.out_qty or (include_values and row.bal_val)
                or (show_zero and row.item_group == FINISHED_GOODS_ITEM_GROUP)):
            positions[row.item_code, row.warehouse] = row
    planned = {}
    if show_zero:
        for row in get_finished_goods_bins(warehouses, item_groups):
            if row.item_code in items and row.warehouse in warehouses:
                key = (row.item_code, row.warehouse)
                planned[key] = flt(row.planned_qty)
                positions.setdefault(key, frappe._dict())

    transit = get_purchase_in_transit(company, to_date, warehouses, item_groups,
                                      by_position=True, item_codes=tuple(items))
    pending = {}
    if company_totals:
        pending, unassigned = unassigned_purchase(company, to_date, item_groups, item_codes=tuple(items))
        for code in (pending.keys() | unassigned.keys()) & items.keys():
            transit[code, None] = unassigned.get(code, 0)
    for key in transit:
        if key[0] in items and (key[1] is None or key[1] in warehouses):
            positions.setdefault(key, frappe._dict())

    locations = inventory_locations({wh for code, wh in positions if wh}) if positions else {}
    history = get_historical_locations(company, from_date, warehouses, {code for code, wh in positions})
    result = []
    for (code, wh), row in sorted(positions.items(), key=lambda pair: (pair[0][0], pair[0][1] or "")):
        item = items[code]
        _warehouse_group, location, label = locations.get(wh, (None, None, wh))
        data = frappe._dict(
            item_code=code, item_name=item.item_name or code, stock_uom=item.stock_uom,
            version=item.get("custom_version"), applicable_model=item.get("custom_applicable_model"),
            item_group=item.item_group, warehouse=wh, warehouses=label if wh else _("Unassigned warehouse"),
            new_location=location, historical_location=history.get(code, ""), count_date=to_date,
            opening_qty=flt(row.opening_qty), in_qty=flt(row.in_qty), out_qty=flt(row.out_qty),
            actual_qty=flt(row.bal_qty), in_transit_qty=flt(transit.get((code, wh))),
        )
        data.theoretical_qty = flt(data.opening_qty + data.in_qty - data.out_qty)
        data.difference_qty = flt(data.actual_qty - data.theoretical_qty)
        if show_zero:
            data.planned_qty = planned.get((code, wh), 0.0)
        if company_totals and to_date == getdate(nowdate()):
            data.pending_purchase_qty = 0.0 if wh else flt(pending.get(code))
        if include_values:
            data.stock_value = flt(row.bal_val)
            data.valuation_rate = data.stock_value / data.actual_qty if data.actual_qty else 0.0
        result.append(data)
    return columns, result


def get_columns(show_zero=False, include_values=False):
    columns = [
        {"label": _("Item Code"), "fieldname": "item_code", "fieldtype": "Link", "options": "Item", "width": 155},
        {"label": _("Item Name"), "fieldname": "item_name", "fieldtype": "Data", "width": 165},
        {"label": _("Warehouse"), "fieldname": "warehouses", "fieldtype": "Data", "width": 145},
        {"label": _("Stock Location"), "fieldname": "new_location", "fieldtype": "Data", "width": 125},
        {"label": _("Opening Stock Qty"), "fieldname": "opening_qty", "fieldtype": "Float", "width": 105},
        {"label": _("Total Inbound Qty"), "fieldname": "in_qty", "fieldtype": "Float", "width": 105},
        {"label": _("Total Outbound Qty"), "fieldname": "out_qty", "fieldtype": "Float", "width": 105},
        {"label": _("Closing Stock Qty"), "fieldname": "actual_qty", "fieldtype": "Float", "width": 105},
        {"label": _("Purchase Qty in Transit"), "fieldname": "in_transit_qty", "fieldtype": "Float", "width": 125},
        {"label": _("Stock UOM"), "fieldname": "stock_uom", "fieldtype": "Data", "width": 90},
        {"label": _("Item Version"), "fieldname": "version", "fieldtype": "Data", "width": 90},
        {"label": _("Applicable Model"), "fieldname": "applicable_model", "fieldtype": "Data", "width": 120},
        {"label": _("Item Group"), "fieldname": "item_group", "fieldtype": "Data", "width": 120},
        {"label": _("Historical Locations"), "fieldname": "historical_location", "fieldtype": "Data", "width": 180},
        {"label": _("Stock Count Date"), "fieldname": "count_date", "fieldtype": "Date", "width": 115},
        {"label": _("Theoretical Qty"), "fieldname": "theoretical_qty", "fieldtype": "Float", "width": 115},
        {"label": _("Difference Qty"), "fieldname": "difference_qty", "fieldtype": "Float", "width": 105},
    ]
    if show_zero:
        columns.insert(9, pending_production_column())
    if include_values:
        columns.extend([
            # Keep the numeric value. Server-side CSV/XLSX totals sum every Currency
            # column regardless of disable_total, so format this non-additive rate in Desk.
            {"label": _("Unit Cost"), "fieldname": "valuation_rate", "fieldtype": "Data",
             "align": "right", "disable_total": 1, "width": 115},
            {"label": _("Stock Value"), "fieldname": "stock_value", "fieldtype": "Currency", "width": 130},
        ])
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


def unassigned_purchase(company, to_date, item_groups=None, *, item_codes=None):
    """Company-level only. Never post projected balances to a placeholder Bin."""
    from client_akivision.utils.supply_buying import orders_by_request

    pending = defaultdict(float)
    transit = get_purchase_in_transit(company, to_date, (), item_groups, unassigned=True, item_codes=item_codes)
    if getdate(to_date) != getdate(nowdate()) or not (allowed := _permitted("Material Request", company)):
        return pending, transit
    group = "AND i.item_group IN %(groups)s" if item_groups is not None else ""
    if item_codes:
        group += " AND r.item_code IN %(codes)s"
    requests = frappe.db.sql(f"""SELECT r.name, r.item_code, r.stock_qty
        FROM `tabMaterial Request Item` r JOIN `tabMaterial Request` m ON m.name=r.parent
        JOIN tabItem i ON i.name=r.item_code
        WHERE m.company=%(company)s AND m.docstatus=1 AND m.material_request_type='Purchase'
        AND m.name IN ({allowed}) AND m.status NOT IN ('Stopped','Cancelled','Received','Completed')
        AND i.is_stock_item=1 AND COALESCE(r.warehouse,'')='' {group}""",
        {"company": company, "groups": tuple(item_groups or ()), "codes": item_codes}, as_dict=True)
    ordered = defaultdict(float)
    for row in orders_by_request([r.name for r in requests]):
        if row.docstatus == 1:
            ordered[row.request_row] += flt(row.stock_qty)
    for r in requests:
        remaining = flt(r.stock_qty) - ordered[r.name]
        if remaining > 0:
            pending[r.item_code] += remaining
    return pending, transit


def get_purchase_in_transit(company, to_date, warehouses, item_groups=None, *, unassigned=False, by_position=False, item_codes=None):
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
    if item_codes:
        group_condition += " AND poi.item_code IN %(codes)s"
        params["codes"] = tuple(item_codes)
    warehouse_column = ", ordered.warehouse" if by_position else ""
    rows = frappe.db.sql(
        f"""WITH order_lines AS (
            SELECT poi.name, poi.item_code, poi.warehouse, poi.stock_qty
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
        SELECT ordered.item_code{warehouse_column},
            SUM(GREATEST(ordered.stock_qty - COALESCE(receipts.received, 0), 0)) AS in_transit_qty
        FROM order_lines ordered
        LEFT JOIN received_per_line receipts ON receipts.order_line = ordered.name
        GROUP BY ordered.item_code{warehouse_column} HAVING in_transit_qty > 0""",
        params, as_dict=True,
    )
    if by_position:
        return {(row.item_code, row.warehouse): flt(row.in_transit_qty) for row in rows}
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
