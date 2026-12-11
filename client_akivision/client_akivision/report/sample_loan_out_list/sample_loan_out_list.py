import frappe
from frappe import _
from frappe.desk.reportview import get_match_cond
from client_akivision.utils import sample_loan_ui, sample_units
from frappe.utils import flt
from frappe.utils.formatters import format_value


def execute(filters=None):
    filters = frappe._dict(filters or {})
    return get_columns(), get_data(filters)


def get_columns():
    return [
        {"label": _("借出单号 / 物料编码"), "fieldname": "name", "fieldtype": "Data", "width": 190},
        {"label": _("客户"), "fieldname": "customer", "fieldtype": "Link", "options": "Customer", "width": 150},
        {"label": _("Serial No / Sample ID"), "fieldname": "sample_number", "fieldtype": "Data", "width": 145},
        {"label": _("机种"), "fieldname": "internal_model", "fieldtype": "Data", "width": 130},
        {"label": _("型号"), "fieldname": "external_model", "fieldtype": "Data", "width": 150},
        {"label": _("借出数量"), "fieldname": "qty", "fieldtype": "Float", "width": 95},
        {"label": _("Original Lender"), "fieldname": "original_owner", "fieldtype": "Data", "width": 155},
        {"label": _("Current Borrower"), "fieldname": "borrower", "fieldtype": "Data", "width": 155},
        {"label": _("Lending Source Warehouse"), "fieldname": "source_warehouse", "fieldtype": "Link", "options": "Warehouse", "width": 155},
        {"label": _("Samples on Loan Warehouse"), "fieldname": "loan_warehouse", "fieldtype": "Link", "options": "Warehouse", "width": 155},
        {"label": _("Current Location"), "fieldname": "current_location", "fieldtype": "Data", "width": 155},
        {"label": _("Receipt Warehouse History"), "fieldname": "receipt_locations", "fieldtype": "Data", "width": 155},
        {"label": _("Outstanding Qty"), "fieldname": "outstanding", "fieldtype": "Float", "width": 155},
        {"label": _("状态"), "fieldname": "status", "fieldtype": "Data", "width": 105},
        {"label": _("归还数量"), "fieldname": "returned_qty", "fieldtype": "Float", "width": 95},
        {"label": _("借出日期"), "fieldname": "loan_date", "fieldtype": "Date", "width": 100},
        {"label": _("归还日期"), "fieldname": "return_date", "fieldtype": "Date", "width": 100},
        {"label": _("借出人"), "fieldname": "loaned_by", "fieldtype": "Link", "options": "User", "width": 130},
        {"label": _("客户联系人"), "fieldname": "contact_person", "fieldtype": "Data", "width": 120},
        {"label": _("客户电话"), "fieldname": "phone", "fieldtype": "Data", "width": 120},
        {"label": _("借样形式"), "fieldname": "loan_form", "fieldtype": "Data", "width": 105},
        {"label": _("合同号"), "fieldname": "contract_no", "fieldtype": "Data", "width": 160},
        {"label": _("备注"), "fieldname": "remarks", "fieldtype": "Data", "width": 180},
    ]


def get_data(filters):
    frappe.has_permission("Sample Loan Out", "read", throw=True)
    conditions = get_conditions(filters) + get_match_cond("Sample Loan Out")
    loans = frappe.db.sql(
        f"""
        SELECT name, company, loan_date, contract_no, status, remarks, total_qty, returned_qty
        FROM `tabSample Loan Out`
        WHERE docstatus = 1 {conditions}
        ORDER BY loan_date DESC, name DESC
        """,
        filters,
        as_dict=True,
    )
    if not loans:
        return []

    loan_names = [loan.name for loan in loans]
    item_conditions = ["parent IN %(loan_names)s"]
    item_filters = dict(filters, loan_names=loan_names)
    if filters.get("customer"):
        item_conditions.append("customer = %(customer)s")
    if filters.get("item_code"):
        item_conditions.append("item_code = %(item_code)s")

    items_by_loan = {}
    for item in frappe.db.sql(
        f"""
        SELECT name, parent, idx, customer, item_code, internal_model, external_model,
            qty, status, return_date, loaned_by, contact_person, phone, loan_form,
            returned, returned_qty, disposition, supplier, loan_in_item, source_warehouse, loan_warehouse,
            serial_no,sample_number,historical_loan_qty,historical_returned_qty,
            EXISTS (SELECT 1 FROM `tabSample Loan Out` loan JOIN `tabStock Entry` se ON se.name=loan.stock_entry_reference
                JOIN `tabStock Entry Detail` d ON d.parent=se.name
                WHERE loan.name=`tabSample Loan Out Item`.parent AND se.docstatus=1
                AND d.custom_aki_sample_row=`tabSample Loan Out Item`.name) AS tracked
        FROM `tabSample Loan Out Item`
        WHERE {' AND '.join(item_conditions)}
        ORDER BY parent, idx
        """,
        item_filters,
        as_dict=True,
    ):
        items_by_loan.setdefault(item.parent, []).append(item)

    owners = sample_loan_ui.visible_original_owners([r for group in items_by_loan.values() for r in group])
    receipts, confirmed, moved = sample_loan_ui.return_locations(loan_names)
    recheck = {r.loan_in_item for group in items_by_loan.values() for r in group if r.name in moved and r.loan_in_item in owners}
    origin_locations = sample_loan_ui.current_origin_locations([owners[name] for name in recheck])
    serials = {r.serial_no for group in items_by_loan.values() for r in group if r.serial_no and r.returned}
    serial_wh = dict(frappe.get_list("Serial No", filters={"name": ["in", list(serials)]},
        fields=["name", "warehouse"], as_list=True, limit_page_length=0)) if serials and frappe.has_permission("Serial No", "read") else {}
    body_keys = {r.name: (loan.company, r.item_code, sample_units.number_key(r.sample_number))
        for loan in loans for r in items_by_loan.get(loan.name, [])
        if r.sample_number and not r.serial_no and r.returned and not r.historical_returned_qty}
    units = {(u.company, u.item_code, u.number_key): u for u in frappe.db.sql(
        """SELECT company,item_code,number_key,warehouse,origin_row FROM `tabAKI Sample Unit`
        WHERE (company,item_code,number_key) IN %s""", (tuple(set(body_keys.values())),), as_dict=True
    )} if body_keys else {}
    visible = sample_loan_ui.visible_warehouses(({u.warehouse for u in units.values()} | set(serial_wh.values())) - {None, ""})
    data = []
    for loan in loans:
        items = items_by_loan.get(loan.name, [])
        if (filters.get("customer") or filters.get("item_code")) and not items:
            continue
        data.append(
            {
                "name": loan.name,
                "parent": None,
                "indent": 0,
                "is_group": 1,
                "name_display": loan.contract_no or loan.name,
                "qty": flt(loan.total_qty),
                "returned_qty": flt(loan.returned_qty),
                "status": _(loan.status) if loan.status else "",
                "loan_date": loan.loan_date,
                "contract_no": loan.contract_no or loan.name,
                "remarks": loan.remarks,
            }
        )
        legacy_loan = None
        for item in items:
            returned = flt(item.qty if item.returned else item.returned_qty)
            outstanding = 0 if item.disposition in ("Sold", "Scrapped") else max(flt(item.qty) - returned, 0)
            source, away = item.source_warehouse, item.loan_warehouse
            original = owners.get(item.loan_in_item)
            owner = (original.party if original else None) if item.loan_in_item else loan.company
            if not item.tracked and not item.historical_loan_qty:
                legacy_loan = legacy_loan or frappe.get_doc("Sample Loan Out", loan.name)
                source, away, owner = sample_loan_ui.legacy_outgoing(legacy_loan, next(row for row in legacy_loan.items if row.name == item.name))
            locations = []
            if outstanding:
                locations.append(f"{away} ({format_value(outstanding, {'fieldtype': 'Float'})})" if away else _("Original stock voucher needs review"))
            if returned:
                unit = units.get(body_keys.get(item.name))
                if original and original.returned:
                    locations.append(_("Returned to original lender ({0})").format(format_value(returned, {"fieldtype": "Float"})))
                elif item.serial_no in serial_wh and not item.historical_returned_qty:
                    wh = serial_wh[item.serial_no]
                    locations.append((wh if wh in visible else _("Restricted warehouse")) if wh else _("No longer in stock"))
                elif unit and (unit.origin_row or "") == (item.loan_in_item or ""):
                    wh = unit.warehouse
                    locations.append((wh if wh in visible else _("Restricted warehouse")) if wh else _("No longer in stock"))
                elif item.name in moved and original:
                    balance = origin_locations[original.name]
                    if item.qty == original.qty and not item.historical_returned_qty:
                        locations = [balance]
                    else:
                        locations.append(_("Original loan balance: {0}").format(balance))
                else:
                    locations.extend(confirmed.get(item.name, []))
                    if item.historical_returned_qty:
                        locations.append(_("Returned before opening ({0})").format(format_value(item.historical_returned_qty, {"fieldtype": "Float"})))
            data.append(
                {
                    "name": f"{loan.name}#{item.name}",
                    "parent": loan.name,
                    "indent": 1,
                    "is_group": 0,
                    "name_display": item.item_code,
                    "item_code": item.item_code,
                    "customer": item.customer,
                    "internal_model": item.internal_model,
                    "external_model": item.external_model,
                    "qty": flt(item.qty),
                    "sample_number": item.sample_number or item.serial_no,
                    "status": get_item_status(item),
                    "returned_qty": returned, "outstanding": outstanding,
                    "borrower": (item.supplier or item.customer) if outstanding else None,
                    "original_owner": owner,
                    "source_warehouse": source, "loan_warehouse": away,
                    "current_location": ", ".join(locations),
                    "receipt_locations": ", ".join(receipts.get(item.name, [])),
                    "loan_date": loan.loan_date,
                    "return_date": item.return_date,
                    "loaned_by": item.loaned_by,
                    "contact_person": item.contact_person,
                    "phone": item.phone,
                    "loan_form": item.loan_form,
                    "contract_no": loan.contract_no or loan.name,
                    "remarks": loan.remarks,
                }
            )
    return data


def get_item_status(item):
    if item.disposition == "Sold":
        return _("已转销售")
    if item.disposition == "Scrapped":
        return _("已报废")
    if item.returned:
        return _("已归还")
    return _(item.status) if item.status else _("借出中")


def get_conditions(filters):
    conditions = []
    if filters.get("company"):
        conditions.append("AND company = %(company)s")
    if filters.get("from_date"):
        conditions.append("AND loan_date >= %(from_date)s")
    if filters.get("to_date"):
        conditions.append("AND loan_date <= %(to_date)s")
    return " ".join(conditions)
