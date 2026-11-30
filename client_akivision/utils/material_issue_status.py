import frappe
from frappe.utils import flt

from client_akivision.utils.material_request_workflow import CUSTOM_ISSUE_MATERIAL_REQUEST_TYPES


def update_material_request_transferred_qty(stock_entry, method=None):
    mr_item_names = {
        row.material_request_item
        for row in stock_entry.get("items", [])
        if is_material_request_issue_row(row)
    }
    if not mr_item_names:
        return

    request_items = frappe.get_all(
        "Material Request Item",
        filters={"name": ["in", list(mr_item_names)]},
        fields=["name", "parent"],
    )
    local_requests = set(
        frappe.get_all(
            "Material Request",
            filters={
                "name": ["in", list({row.parent for row in request_items})],
                "material_request_type": ["in", CUSTOM_ISSUE_MATERIAL_REQUEST_TYPES],
            },
            pluck="name",
        )
    )
    parents = {row.name: row.parent for row in request_items if row.parent in local_requests}
    if not parents:
        return

    mr_item_names = set(parents)
    transferred_qty_by_item = get_submitted_transferred_qty_by_material_request_item(mr_item_names)
    mr_names = set()

    for mr_item_name in mr_item_names:
        transferred_qty = transferred_qty_by_item.get(mr_item_name, 0)
        mr_name = parents[mr_item_name]

        frappe.db.set_value(
            "Material Request Item",
            mr_item_name,
            {
                "custom_transferred_qty": transferred_qty,
                "ordered_qty": transferred_qty,
            },
            update_modified=False,
        )

        if mr_name:
            mr_names.add(mr_name)

    for mr_name in mr_names:
        update_material_request_issue_status(mr_name)


def get_submitted_transferred_qty_by_material_request_item(mr_item_names):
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
            ) AS transferred_qty
        FROM `tabStock Entry Detail` sed
        INNER JOIN `tabStock Entry` se ON se.name = sed.parent
        WHERE sed.material_request_item IN ({placeholders})
            AND sed.docstatus = 1
            AND se.docstatus = 1
            AND IFNULL(sed.s_warehouse, '') != ''
        GROUP BY sed.material_request_item
        """,
        tuple(mr_item_names),
        as_dict=True,
    )

    return {row.material_request_item: flt(row.transferred_qty) for row in rows}


def is_material_request_issue_row(row):
    return bool(
        row.get("material_request")
        and row.get("material_request_item")
        and row.get("s_warehouse")
    )


def update_material_request_issue_status(mr_name):
    mr = frappe.get_doc("Material Request", mr_name)
    if (
        mr.material_request_type not in CUSTOM_ISSUE_MATERIAL_REQUEST_TYPES
        or mr.docstatus != 1
        or mr.status in ("Stopped", "Cancelled")
    ):
        return None

    total_qty = 0
    issued_qty = 0

    for row in mr.get("items", []):
        total_qty += flt(row.stock_qty or row.qty)
        issued_qty += flt(row.get("custom_transferred_qty"))

    per_ordered = (issued_qty / total_qty) * 100 if total_qty else 0

    if per_ordered >= 100:
        per_ordered = 100
        status = "Issued"
    elif per_ordered > 0:
        status = "Partially Ordered"
    else:
        status = "Pending"

    frappe.db.set_value(
        "Material Request",
        mr_name,
        {
            "per_ordered": per_ordered,
            "status": status,
        },
        update_modified=False,
    )

    return {
        "issued_qty": flt(issued_qty),
        "total_qty": flt(total_qty),
        "per_ordered": flt(per_ordered),
        "status": status,
    }
