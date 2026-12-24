from math import ceil
import json

import frappe
from frappe import _
from frappe.model.mapper import get_mapped_doc
from frappe.utils import cint, flt, now

CUSTOM_ISSUE_MATERIAL_REQUEST_TYPES = ("Material Issue", "Material Transfer for Manufacture", "Injection Molding Issuance")

@frappe.whitelist()
def make_merged_purchase_order(material_requests=None, supplier=None, selected_items=None):
	"""Build one unsaved Purchase Order from multiple submitted purchase requests.

	The standard ERPNext mapper remains the source of truth for quantities and
	field mapping. This wrapper only validates the multi-source contract before
	passing the same target document through the standard mapper.
	"""
	from erpnext.stock.doctype.material_request.material_request import (
		make_purchase_order as erpnext_make_purchase_order,
	)

	from client_akivision.utils.purchase_order_payment_flow import clear_draft_flow_status
	from client_akivision.utils.supplier_purchase_consolidation import sync_purchase_order_sources

	names = _parse_unique_names(material_requests, "采购申请")
	if len(names) > 50:
		frappe.throw(_("单次最多合并 50 张采购申请。"))

	if not supplier:
		frappe.throw(_("请选择供应商。"))

	item_names = set(_parse_unique_names(selected_items, "采购申请明细"))
	frappe.has_permission("Purchase Order", "create", throw=True)
	supplier_doc = frappe.get_cached_doc("Supplier", supplier)
	supplier_doc.check_permission("read")

	requests = []
	all_item_names = set()
	company = None
	for name in names:
		material_request = frappe.get_doc("Material Request", name)
		material_request.check_permission("read")
		if material_request.docstatus != 1:
			frappe.throw(_("采购申请 {0} 必须是已提交状态。").format(name))
		if material_request.material_request_type != "Purchase":
			frappe.throw(_("采购申请 {0} 不是采购类型，不能合并。").format(name))
		if material_request.status in ("Stopped", "Cancelled"):
			frappe.throw(_("采购申请 {0} 当前状态为 {1}，不能合并。").format(name, material_request.status))
		if company and material_request.company != company:
			frappe.throw(_("只能合并同一公司的采购申请。"))
		company = company or material_request.company
		request_item_names = {row.name for row in material_request.get("items", [])}
		all_item_names.update(request_item_names)
		requests.append(material_request)

	if not item_names:
		item_names = all_item_names
	unknown_items = item_names - all_item_names
	if unknown_items:
		frappe.throw(_("存在不属于所选采购申请的明细：{0}").format(", ".join(sorted(unknown_items))))

	target_doc = frappe.new_doc("Purchase Order")
	target_doc.company = company
	target_doc.supplier = supplier
	for material_request in requests:
		request_item_names = {
			row.name
			for row in material_request.get("items", [])
			if row.name in item_names and flt(row.stock_qty) > flt(row.ordered_qty)
		}
		if not request_item_names:
			frappe.throw(_("采购申请 {0} 没有可下单的剩余明细。").format(material_request.name))
		target_doc = erpnext_make_purchase_order(
			material_request.name,
			target_doc=target_doc,
			args={"filtered_children": list(request_item_names)},
		)

	if not target_doc.get("items"):
		frappe.throw(_("选中的采购申请没有可下单明细。"))

	target_doc.company = company
	target_doc.supplier = supplier
	clear_draft_flow_status(target_doc)
	sync_purchase_order_sources(target_doc)
	target_doc.set_onload("load_after_mapping", False)
	return target_doc



def _parse_unique_names(value, label):

	value = parse_json_if_needed(value)
	if value is None or value == "":
		return []
	if isinstance(value, str):
		value = [value]
	if not isinstance(value, (list, tuple, set)):
		frappe.throw(_("{0} 参数格式不正确。").format(label))

	names = []
	for name in value:
		if not isinstance(name, str) or not name.strip():
			frappe.throw(_("{0} 包含空值或无效名称。").format(label))
		name = name.strip()
		if name not in names:
			names.append(name)
	if not names and label == "采购申请":
		frappe.throw(_("请至少选择一张采购申请。"))
	return names



@frappe.whitelist()
def make_stock_entry_from_material_request(source_name, target_doc=None):
    material_request_type = frappe.db.get_value("Material Request", source_name, "material_request_type")

    if material_request_type in CUSTOM_ISSUE_MATERIAL_REQUEST_TYPES:
        return make_issue_stock_entry(source_name, target_doc)

    from erpnext.stock.doctype.material_request.material_request import make_stock_entry

    return make_stock_entry(source_name, target_doc)



@frappe.whitelist()
def make_issue_stock_entry(source_name, target_doc=None):
    def update_item(source, target, source_parent):
        qty = (
            flt(flt(source.stock_qty) - flt(source.ordered_qty)) / target.conversion_factor
            if flt(source.stock_qty) > flt(source.ordered_qty)
            else 0
        )
        stock_entry_purpose = get_stock_entry_purpose(source_parent)
        target.qty = qty
        target.transfer_qty = qty * source.conversion_factor
        target.conversion_factor = source.conversion_factor

        if stock_entry_purpose == "Material Issue":
            target.s_warehouse = source.get("warehouse") or source_parent.get("set_warehouse")
        else:
            target.s_warehouse = source.get("from_warehouse") or source_parent.get("set_from_warehouse")
            target.t_warehouse = source_parent.get("set_warehouse") or source.get("warehouse")

    def set_missing_values(source, target):
        stock_entry_purpose = get_stock_entry_purpose(source)
        target.purpose = stock_entry_purpose
        target.stock_entry_type = get_stock_entry_type(source)
        if stock_entry_purpose == "Material Issue":
            target.from_warehouse = (
                source.get("set_warehouse")
                or get_single_material_request_item_source_warehouse(source)
            )
        else:
            target.from_warehouse = source.get("set_from_warehouse")
            target.to_warehouse = source.get("set_warehouse")
        target.set_transfer_qty()
        target.set_actual_qty()
        target.calculate_rate_and_amount(raise_error_if_no_rate=False)
        target.set_job_card_data()

    return get_mapped_doc(
        "Material Request",
        source_name,
        {
            "Material Request": {
                "doctype": "Stock Entry",
                "validation": {
                    "docstatus": ["=", 1],
                    "material_request_type": ["in", CUSTOM_ISSUE_MATERIAL_REQUEST_TYPES],
                },
            },
            "Material Request Item": {
                "doctype": "Stock Entry Detail",
                "field_map": {
                    "name": "material_request_item",
                    "parent": "material_request",
                    "uom": "stock_uom",
                    "job_card_item": "job_card_item",
                },
                "field_no_map": ["expense_account"],
                "postprocess": update_item,
                "condition": lambda doc: (
                    flt(doc.ordered_qty, doc.precision("ordered_qty"))
                    < flt(doc.stock_qty, doc.precision("ordered_qty"))
                ),
            },
        },
        target_doc,
        set_missing_values,
    )



def get_stock_entry_purpose(material_request):
    if material_request.material_request_type in ("Material Issue", "Injection Molding Issuance"):
        return "Material Issue"

    return "Material Transfer for Manufacture"



def get_stock_entry_type(material_request):
    if material_request.material_request_type == "Injection Molding Issuance":
        return "Injection Molding Issuance"

    return get_stock_entry_purpose(material_request)



def get_single_material_request_item_source_warehouse(material_request):
    warehouses = {
        row.get("from_warehouse") or row.get("warehouse")
        for row in material_request.get("items", [])
        if row.get("from_warehouse") or row.get("warehouse")
    }

    return warehouses.pop() if len(warehouses) == 1 else None



@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def issue_warehouse_query(doctype, txt, searchfield, start, page_len, filters):
    filters = filters or {}
    item_code = filters.get("item_code")
    company = filters.get("company")

    if not item_code:
        return []

    from frappe.desk.reportview import get_match_cond

    return frappe.db.sql(
        """
        SELECT
            `tabWarehouse`.name,
            CONCAT_WS(' : ', 'Actual Qty', IFNULL(ROUND(bin.actual_qty, 2), 0)) AS actual_qty
        FROM `tabWarehouse`
        LEFT JOIN `tabBin` bin
            ON bin.warehouse = `tabWarehouse`.name
            AND bin.item_code = %(item_code)s
        WHERE `tabWarehouse`.is_group = 0
            AND IFNULL(`tabWarehouse`.disabled, 0) = 0
            AND (%(company)s IS NULL OR %(company)s = '' OR IFNULL(`tabWarehouse`.company, '') IN ('', %(company)s))
            AND `tabWarehouse`.name LIKE %(txt)s
            {mcond}
        ORDER BY IFNULL(bin.actual_qty, 0) DESC, `tabWarehouse`.name ASC
        LIMIT %(page_len)s OFFSET %(start)s
        """.format(mcond=get_match_cond("Warehouse")),
        {
            "item_code": item_code,
            "company": company,
            "txt": f"%{txt}%",
            "page_len": page_len,
            "start": start,
        },
    )



@frappe.whitelist()
def get_item_warehouse_actual_qty(item_code, warehouse):
	frappe.has_permission("Stock Entry", "read", throw=True)
	if warehouse:
		frappe.get_cached_doc("Warehouse", warehouse).check_permission("read")
	if not item_code or not warehouse:
		return 0
	frappe.get_cached_doc("Item", item_code).check_permission("read")

	return flt(
		frappe.db.get_value(
			"Bin",
			{"item_code": item_code, "warehouse": warehouse},
			"actual_qty",
		)
	)



@frappe.whitelist()
def get_issue_dialog_stock_shortages(material_request_name, items=None):
	"""Return current stock shortages for the issue dialog.

	This is a read-only companion endpoint.  The existing issue/submit endpoint
	continues to enforce the final stock check and keeps its original contract.
	"""
	mr = frappe.get_doc("Material Request", material_request_name)
	mr.check_permission("read")
	can_create_purchase_request = frappe.has_permission("Material Request", "create")

	issue_rows = get_issue_dialog_rows(items)
	mr_items = {row.name: row for row in mr.get("items", [])}
	grouped = {}
	for index, issue_row in enumerate(issue_rows, start=1):
		mr_item_name = issue_row.get("material_request_item")
		mr_item = mr_items.get(mr_item_name)
		if not mr_item:
			frappe.throw(_("第 {0} 行物料需求明细不存在或不属于当前物料需求").format(index))

		if issue_row.get("item_code") and issue_row.get("item_code") != mr_item.item_code:
			frappe.throw(_("第 {0} 行物料编码与物料需求明细不一致").format(index))

		warehouse = issue_row.get("s_warehouse")
		if not warehouse:
			continue

		uom = get_issue_dialog_row_uom(issue_row, mr_item)
		conversion_factor = get_issue_dialog_row_conversion_factor(mr_item, uom)
		key = (mr_item.item_code, warehouse)
		bucket = grouped.setdefault(
			key,
			{
				"item_code": mr_item.item_code,
				"item_name": mr_item.get("item_name") or mr_item.item_code,
				"warehouse": warehouse,
				"uom": uom,
				"stock_uom": mr_item.get("stock_uom") or uom,
				"schedule_date": mr_item.get("schedule_date"),
				"conversion_factor": conversion_factor,
				"material_request_items": [],
				"requested_stock_qty": 0,
			},
		)
		bucket["requested_stock_qty"] += flt(issue_row.get("qty")) * conversion_factor
		if mr_item_name and mr_item_name not in bucket["material_request_items"]:
			bucket["material_request_items"].append(mr_item_name)

	shortages = []
	for bucket in grouped.values():
		available_stock_qty = get_item_warehouse_actual_qty(bucket["item_code"], bucket["warehouse"])
		shortage_stock_qty = flt(bucket["requested_stock_qty"]) - flt(available_stock_qty)
		if shortage_stock_qty <= 0:
			continue

		conversion_factor = flt(bucket["conversion_factor"]) or 1
		shortages.append(
			{
				"item_code": bucket["item_code"],
				"item_name": bucket["item_name"],
				"warehouse": bucket["warehouse"],
				"uom": bucket["uom"],
				"stock_uom": bucket["stock_uom"],
				"conversion_factor": conversion_factor,
				"requested_qty": flt(bucket["requested_stock_qty"]) / conversion_factor,
				"requested_stock_qty": flt(bucket["requested_stock_qty"]),
				"available_qty": flt(available_stock_qty) / conversion_factor,
				"available_stock_qty": flt(available_stock_qty),
				"shortage_qty": flt(shortage_stock_qty) / conversion_factor,
				"shortage_stock_qty": flt(shortage_stock_qty),
				"material_request_item": bucket["material_request_items"][0]
				if bucket["material_request_items"]
				else None,
				"material_request_items": bucket["material_request_items"],
				"schedule_date": bucket["schedule_date"],
			}
		)

	return {
		"has_shortage": bool(shortages),
		"can_create_purchase_request": can_create_purchase_request,
		# Backward-compatible alias for callers not yet migrated to the purchase
		# request terminology. It now reflects Material Request permission.
		"can_create_purchase_order": can_create_purchase_request,
		"material_request": material_request_name,
		"items": shortages,
	}



@frappe.whitelist()
def get_stock_entry_submit_stock_shortages(stock_entry=None):
	"""Return a Stock Entry draft's current shortages after a failed submit.

	This is deliberately a read-only companion to ERPNext's stock validation.
	The submit path and its ``NegativeStockError`` remain unchanged.
	"""

	stock_entry = parse_json_if_needed(stock_entry)
	if not isinstance(stock_entry, dict) or stock_entry.get("doctype") != "Stock Entry":
		frappe.throw(_("缺少有效的物料移动数据"))

	if not frappe.has_permission("Stock Entry", "write"):
		frappe.throw(_("当前用户缺少 Stock Entry 的写入权限"), frappe.PermissionError)

	items = [row for row in stock_entry.get("items", []) if isinstance(row, dict)]
	item_codes = list({row.get("item_code") for row in items if row.get("item_code")})
	item_details = {
		item.name: item
		for item in frappe.get_all(
			"Item", filters={"name": ["in", item_codes]}, fields=["name", "item_name", "stock_uom"]
		)
	} if item_codes else {}

	grouped = {}
	for row in items:
		item_code = row.get("item_code")
		warehouse = row.get("s_warehouse")
		item = item_details.get(item_code)
		if not item or not warehouse:
			continue

		requested_stock_qty = flt(row.get("transfer_qty"))
		if requested_stock_qty <= 0:
			requested_stock_qty = flt(row.get("qty")) * (flt(row.get("conversion_factor")) or 1)
		if requested_stock_qty <= 0:
			continue

		key = (item_code, warehouse)
		bucket = grouped.setdefault(
			key,
			{
				"item_code": item_code,
				"item_name": item.get("item_name") or item_code,
				"warehouse": warehouse,
				"stock_uom": item.get("stock_uom") or row.get("stock_uom") or row.get("uom"),
				"requested_stock_qty": 0,
			},
		)
		bucket["requested_stock_qty"] += requested_stock_qty

	shortages = []
	for bucket in grouped.values():
		available_stock_qty = get_item_warehouse_actual_qty(bucket["item_code"], bucket["warehouse"])
		shortage_stock_qty = flt(bucket["requested_stock_qty"]) - flt(available_stock_qty)
		if shortage_stock_qty <= 0:
			continue

		shortages.append(
			{
				"item_code": bucket["item_code"],
				"item_name": bucket["item_name"],
				"warehouse": bucket["warehouse"],
				"uom": bucket["stock_uom"],
				"stock_uom": bucket["stock_uom"],
				"conversion_factor": 1,
				"requested_qty": flt(bucket["requested_stock_qty"]),
				"available_qty": flt(available_stock_qty),
				"shortage_qty": flt(shortage_stock_qty),
			}
		)

	return {
		"has_shortage": bool(shortages),
		"can_create_purchase_request": frappe.has_permission("Material Request", "create"),
		"can_create_purchase_order": frappe.has_permission("Material Request", "create"),
		"items": shortages,
	}



def lock_material_request_for_issue(material_request_name):
    frappe.db.sql(
        "SELECT name FROM `tabMaterial Request` WHERE name = %s FOR UPDATE",
        material_request_name,
    )
    frappe.db.sql(
        "SELECT name FROM `tabMaterial Request Item` WHERE parent = %s FOR UPDATE",
        material_request_name,
    )



def validate_material_request_can_issue(mr):
    if mr.docstatus != 1:
        frappe.throw(_("物料需求必须已提交"))

    if mr.status in ("Stopped", "Cancelled"):
        frappe.throw(_("已停止或已取消的物料需求不能发料"))

    if mr.material_request_type not in CUSTOM_ISSUE_MATERIAL_REQUEST_TYPES:
        frappe.throw(_("只有物料发料、工单发料、注塑发料可以发料"))



def get_issue_dialog_rows(items):

    rows = parse_json_if_needed(items)
    if not isinstance(rows, list):
        frappe.throw(_("缺少发料明细或发料明细格式不正确"))

    return [row for row in rows if isinstance(row, dict) and flt(row.get("qty")) > 0]



def build_stock_entry_from_material_request_issue_rows(mr, issue_rows):
    if not issue_rows:
        frappe.throw(_("没有可发料的明细"))

    mr_items = {row.name: row for row in mr.get("items", [])}
    real_time_issued_stock_qty = get_realtime_issued_stock_qty_by_mr_item(mr_items.keys())
    validate_issue_dialog_rows_not_duplicated(issue_rows)
    validate_issue_dialog_stock_availability(issue_rows, mr_items)

    stock_entry = frappe.new_doc("Stock Entry")
    stock_entry.company = mr.company
    stock_entry.stock_entry_type = get_stock_entry_type(mr)
    stock_entry.purpose = get_stock_entry_purpose(mr)
    stock_entry.from_warehouse = get_stock_entry_source_warehouse(mr, issue_rows, mr_items)
    if stock_entry.purpose != "Material Issue":
        stock_entry.to_warehouse = get_stock_entry_target_warehouse(mr, issue_rows, mr_items)

    for index, issue_row in enumerate(issue_rows, start=1):
        mr_item = validate_issue_dialog_row(mr, mr_items, issue_row, index, real_time_issued_stock_qty)
        qty = flt(issue_row.get("qty"))
        uom = get_issue_dialog_row_uom(issue_row, mr_item)
        conversion_factor = get_issue_dialog_row_conversion_factor(mr_item, uom)
        stock_entry.append(
            "items",
            {
                "item_code": mr_item.item_code,
                "item_name": mr_item.get("item_name"),
                "description": mr_item.get("description"),
                "qty": qty,
                "transfer_qty": qty * conversion_factor,
                "uom": uom,
                "stock_uom": mr_item.get("stock_uom"),
                "conversion_factor": conversion_factor,
                "s_warehouse": issue_row.get("s_warehouse"),
                "t_warehouse": issue_row.get("t_warehouse") if stock_entry.purpose != "Material Issue" else None,
                "material_request": mr.name,
                "material_request_item": mr_item.name,
            },
        )

    stock_entry.set_transfer_qty()
    stock_entry.set_actual_qty()
    stock_entry.calculate_rate_and_amount(raise_error_if_no_rate=False)
    stock_entry.set_job_card_data()
    return stock_entry



def validate_issue_dialog_row(mr, mr_items, issue_row, index, real_time_issued_stock_qty=None):
    mr_item_name = issue_row.get("material_request_item")
    if not mr_item_name or mr_item_name not in mr_items:
        frappe.throw(_("第 {0} 行物料需求明细不存在或不属于当前物料需求").format(index))

    mr_item = mr_items[mr_item_name]
    if issue_row.get("item_code") and issue_row.get("item_code") != mr_item.item_code:
        frappe.throw(_("第 {0} 行物料编码与物料需求明细不一致").format(index))

    qty = flt(issue_row.get("qty"))
    if qty <= 0:
        frappe.throw(_("第 {0} 行本次发料数量必须大于 0").format(index))

    uom = get_issue_dialog_row_uom(issue_row, mr_item)
    conversion_factor = get_issue_dialog_row_conversion_factor(mr_item, uom)
    remaining_stock_qty = get_material_request_item_remaining_stock_qty(
        mr_item,
        real_time_issued_stock_qty,
    )
    issue_stock_qty = qty * conversion_factor
    max_issue_stock_qty = get_issue_dialog_max_issue_stock_qty(remaining_stock_qty, conversion_factor)
    if issue_stock_qty > max_issue_stock_qty:
        remaining_qty = flt(max_issue_stock_qty / conversion_factor)
        frappe.throw(
            _("第 {0} 行本次发料数量 {1} 超过剩余数量 {2}").format(
                index,
                qty,
                remaining_qty,
            )
        )

    if not issue_row.get("s_warehouse"):
        frappe.throw(_("第 {0} 行缺少发料仓").format(index))

    if get_stock_entry_purpose(mr) != "Material Issue" and not issue_row.get("t_warehouse"):
        frappe.throw(_("第 {0} 行缺少目标仓库").format(index))

    return mr_item



def validate_issue_dialog_rows_not_duplicated(issue_rows):
    seen = set()
    for row in issue_rows:
        mr_item_name = row.get("material_request_item")
        if not mr_item_name:
            continue

        if mr_item_name in seen:
            frappe.throw(_("物料需求明细 {0} 在本次发料中重复").format(mr_item_name))

        seen.add(mr_item_name)



def validate_issue_dialog_stock_availability(issue_rows, mr_items):
    requested_stock_qty_by_item_warehouse = {}
    row_indexes_by_item_warehouse = {}

    for index, row in enumerate(issue_rows, start=1):
        mr_item = mr_items.get(row.get("material_request_item"))
        if not mr_item or not row.get("s_warehouse"):
            continue

        uom = get_issue_dialog_row_uom(row, mr_item)
        conversion_factor = get_issue_dialog_row_conversion_factor(mr_item, uom)
        key = (mr_item.item_code, row.get("s_warehouse"))
        requested_stock_qty_by_item_warehouse[key] = flt(
            requested_stock_qty_by_item_warehouse.get(key)
        ) + flt(row.get("qty")) * conversion_factor
        row_indexes_by_item_warehouse.setdefault(key, []).append(index)

    for (item_code, warehouse), requested_stock_qty in requested_stock_qty_by_item_warehouse.items():
        actual_qty = get_item_warehouse_actual_qty(item_code, warehouse)
        if requested_stock_qty > actual_qty:
            frappe.throw(
                _("第 {0} 行物料 {1} 发料数量 {2} 超过仓库 {3} 实际数量 {4}").format(
                    ", ".join(str(row_index) for row_index in row_indexes_by_item_warehouse[(item_code, warehouse)]),
                    item_code,
                    flt(requested_stock_qty),
                    warehouse,
                    flt(actual_qty),
                )
            )



def get_realtime_issued_stock_qty_by_mr_item(mr_item_names):
    mr_item_names = tuple(mr_item_names or [])
    if not mr_item_names:
        return {}

    placeholders = ", ".join(["%s"] * len(mr_item_names))
    rows = frappe.db.sql(
        f"""
        SELECT
            sed.material_request_item,
            SUM(
                CASE
                    WHEN IFNULL(se.is_return, 0) = 1 THEN -IFNULL(sed.transfer_qty, 0)
                    ELSE IFNULL(sed.transfer_qty, 0)
                END
            ) AS issued_stock_qty
        FROM `tabStock Entry Detail` sed
        INNER JOIN `tabStock Entry` se ON se.name = sed.parent
        WHERE sed.material_request_item IN ({placeholders})
            AND sed.docstatus = 1
            AND se.docstatus = 1
            AND IFNULL(sed.s_warehouse, '') != ''
        GROUP BY sed.material_request_item
        FOR UPDATE
        """,
        mr_item_names,
        as_dict=True,
    )

    return {row.material_request_item: flt(row.issued_stock_qty) for row in rows}



def get_material_request_item_remaining_qty(
    mr_item,
    real_time_issued_stock_qty=None,
    conversion_factor=None,
):
    conversion_factor = flt(conversion_factor) or flt(mr_item.get("conversion_factor")) or 1
    remaining_stock_qty = get_material_request_item_remaining_stock_qty(
        mr_item,
        real_time_issued_stock_qty,
    )
    return flt(remaining_stock_qty / conversion_factor)



def get_material_request_item_remaining_stock_qty(mr_item, real_time_issued_stock_qty=None):
    conversion_factor = flt(mr_item.get("conversion_factor")) or 1
    requested_stock_qty = flt(mr_item.get("stock_qty")) or flt(mr_item.get("qty")) * conversion_factor

    if real_time_issued_stock_qty is not None:
        issued_stock_qty = flt(real_time_issued_stock_qty.get(mr_item.name))
    else:
        issued_stock_qty = flt(mr_item.get("custom_transferred_qty") or mr_item.get("ordered_qty"))

    return max(requested_stock_qty - issued_stock_qty, 0)



def get_issue_dialog_max_issue_stock_qty(remaining_stock_qty, conversion_factor):
    remaining_stock_qty = flt(remaining_stock_qty)
    conversion_factor = flt(conversion_factor) or 1
    if remaining_stock_qty <= 0:
        return 0

    return ceil(remaining_stock_qty / conversion_factor) * conversion_factor



def get_issue_dialog_row_uom(issue_row, mr_item):
    return issue_row.get("uom") or mr_item.get("uom") or mr_item.get("stock_uom")



def get_issue_dialog_row_conversion_factor(mr_item, uom):
    from erpnext.stock.get_item_details import get_conversion_factor

    conversion_factor = flt(get_conversion_factor(mr_item.item_code, uom).get("conversion_factor"))
    if not conversion_factor:
        frappe.throw(
            _("物料 {0} 缺少单位 {1} 的换算设置").format(mr_item.item_code, uom)
        )

    return conversion_factor



def get_stock_entry_source_warehouse(mr, issue_rows, mr_items):
    warehouses = {
        row.get("s_warehouse")
        for row in issue_rows
        if row.get("s_warehouse") and row.get("material_request_item") in mr_items
    }
    return next(iter(warehouses)) if len(warehouses) == 1 else None



def get_stock_entry_target_warehouse(mr, issue_rows, mr_items):
    warehouses = {
        row.get("t_warehouse")
        for row in issue_rows
        if row.get("t_warehouse") and row.get("material_request_item") in mr_items
    }
    if len(warehouses) == 1:
        return next(iter(warehouses))

    return mr.get("set_warehouse")



def validate_batch_issue_material_request(mr):
    if mr.docstatus != 1:
        frappe.throw(_("物料需求 {0} 必须已提交。").format(mr.name))
    if mr.per_ordered >= 100:
        frappe.throw(_("物料需求 {0} 已发料完成。").format(mr.name))



def build_batch_issue_rows(mr):
    issue_rows = []
    for row in mr.items:
        conversion_factor = flt(row.conversion_factor) or 1
        remaining_stock_qty = max(flt(row.stock_qty) - flt(row.ordered_qty), 0)
        if remaining_stock_qty <= 0:
            continue

        issue_rows.append(
            {
                "material_request_item": row.name,
                "item_code": row.item_code,
                "item_name": row.item_name,
                "uom": row.uom or row.stock_uom,
                "request_uom": row.uom or row.stock_uom,
                "stock_uom": row.stock_uom or row.uom,
                "conversion_factor": conversion_factor,
                "qty": remaining_stock_qty / conversion_factor,
                "s_warehouse": row.from_warehouse or row.warehouse or mr.set_from_warehouse or mr.set_warehouse,
                "t_warehouse": row.warehouse or mr.set_warehouse,
            }
        )

    if not issue_rows:
        frappe.throw(_("物料需求 {0} 没有可发料的明细。").format(mr.name))
    return issue_rows



def _align_purchase_detail_rows(doc, details):
    """Follow child IDs across reordering, including temporary IDs during the first save."""
    by_id = {ref: row for row in doc.items for ref in (row.name, row.get("localname")) if ref}
    previous = doc.get_doc_before_save()
    old_items = {row.name: row for row in previous.items} if previous else {}
    old_indexes = {cint(row.idx): row for row in old_items.values()}
    old_details = {d.name: d for d in previous.get("custom_item_details") or []} if previous else {}

    for detail in details:
        ref = detail.get("material_request_item")
        old = old_details.get(detail.name)
        if (
            old and ref == old.get("material_request_item")
            and (ref or detail.material_request_item_idx == old.material_request_item_idx)
        ):
            # Imports sometimes retained only an index or an expired temporary ID.
            original = old_items.get(ref) or old_indexes.get(cint(old.material_request_item_idx))
            if original:
                ref = original.name
        row = by_id.get(ref)
        if row:
            detail.material_request_item_idx = row.idx
        elif ref in old_items:
            frappe.throw(
                _("Material detail row {0} refers to a removed item. Select the request line again or remove the detail.").format(detail.idx)
            )


def validate_item_details(doc, method=None):
    details = doc.get("custom_item_details") or []
    if not details:
        return

    if doc.material_request_type == "Purchase":
        _align_purchase_detail_rows(doc, details)

    item_rows_by_idx = {cint(row.idx): row for row in doc.get("items") if row.idx}
    item_codes = {row.item_code for row in doc.get("items") if row.item_code}

    for detail in details:
        if flt(detail.order_qty) < 0:
            frappe.throw(_("Row {0}: Order Qty cannot be negative").format(detail.idx))

        if flt(detail.issue_qty) < 0:
            frappe.throw(_("Row {0}: Issue Qty cannot be negative").format(detail.idx))

        if detail.material_request_item_idx:
            item_row = item_rows_by_idx.get(cint(detail.material_request_item_idx))

            if not item_row:
                frappe.throw(
                    _("Row {0}: Material Request Item Row {1} does not exist").format(
                        detail.idx, detail.material_request_item_idx
                    )
                )

            if detail.item_code and detail.item_code != item_row.item_code:
                frappe.throw(
                    _("Row {0}: Item Code must match Material Request Item Row {1}").format(
                        detail.idx, detail.material_request_item_idx
                    )
                )

            detail.item_code = item_row.item_code
            detail.item_name = item_row.item_name
            detail.uom = detail.get("uom") or item_row.get("uom") or item_row.get("stock_uom")
            detail.material_request_item = item_row.name
        elif detail.item_code not in item_codes:
            frappe.throw(
                _("Row {0}: Item Code {1} is not in this Material Request").format(
                    detail.idx, detail.item_code
                )
            )
        elif not detail.get("uom") and detail.item_code:
            detail.uom = frappe.db.get_value("Item", detail.item_code, "stock_uom")



def parse_json_if_needed(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            frappe.throw(_("Invalid JSON payload."))
    return value


@frappe.whitelist(methods=["POST"])
def issue_from_dialog(material_request_name, items=None):
    """Create and submit a local issue using native stock permissions and validation."""
    frappe.has_permission("Stock Entry", "create", throw=True)
    frappe.has_permission("Stock Entry", "submit", throw=True)
    mr = frappe.get_doc("Material Request", material_request_name, for_update=True)
    mr.check_permission("read")
    validate_material_request_can_issue(mr)
    issue_rows = get_issue_dialog_rows(items)
    for row in issue_rows:
        for field in ("s_warehouse", "t_warehouse"):
            if row.get(field):
                warehouse = frappe.get_cached_doc("Warehouse", row[field])
                warehouse.check_permission("read")
                if warehouse.company != mr.company or warehouse.is_group or warehouse.disabled:
                    frappe.throw(_("The warehouse must be an enabled leaf warehouse in the same company."))
    stock_entry = build_stock_entry_from_material_request_issue_rows(mr, issue_rows)
    stock_entry.insert()
    stock_entry.submit()
    return {"status": "success", "message": _("Stock Entry {0} created and submitted.").format(stock_entry.name),
            "material_request": mr.name, "stock_entry": stock_entry.name}


@frappe.whitelist(methods=["POST"])
def submit_and_issue(material_request_name):
    mr = frappe.get_doc("Material Request", material_request_name, for_update=True)
    mr.check_permission("submit")
    if mr.docstatus != 0:
        frappe.throw(_("Material Request must be a draft."))
    mr.submit()
    return issue_from_dialog(mr.name, build_batch_issue_rows(mr))


@frappe.whitelist(methods=["POST"])
def batch_issue_material_requests(material_requests=None, items=None):
    names = parse_json_if_needed(material_requests)
    grouped_items = parse_json_if_needed(items) if items else {}
    if not isinstance(names, list) or not names or len(names) > 50 or not all(isinstance(n, str) and n for n in names):
        frappe.throw(_("Select between 1 and 50 Material Requests."))
    results = []
    for index, name in enumerate(sorted(set(names))):
        savepoint = f"local_issue_{index}"
        frappe.db.savepoint(savepoint)
        try:
            mr = frappe.get_doc("Material Request", name, for_update=True)
            mr.check_permission("read")
            validate_batch_issue_material_request(mr)
            rows = grouped_items.get(name) if isinstance(grouped_items, dict) else None
            results.append(issue_from_dialog(name, rows or build_batch_issue_rows(mr)))
        except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
            frappe.db.rollback()
            raise
        except (frappe.ValidationError, frappe.PermissionError) as exc:
            frappe.db.rollback(save_point=savepoint)
            results.append({"material_request": name, "status": "failed", "message": str(exc)})
    return {"status": "success" if all(r["status"] == "success" for r in results) else "partial", "results": results}
