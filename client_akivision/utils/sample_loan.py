import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, today


def cancel_linked_stock_entry(stock_entry_name):
    """Cancel a linked Stock Entry."""
    if not stock_entry_name:
        return

    se = frappe.get_doc("Stock Entry", stock_entry_name)
    if se.docstatus == 1:
        se.cancel()


def update_serial_no_status(serial_no, status, loan_out=None, customer=None, sales_order=None):
    """Update custom status fields on Serial No."""
    values = {"custom_akivision_status": status}

    if loan_out is not None:
        values["custom_akivision_loan_out"] = loan_out
    if customer is not None:
        values["custom_akivision_customer"] = customer
    if sales_order is not None:
        values["custom_akivision_sales_order"] = sales_order

    frappe.db.set_value("Serial No", serial_no, values)


def get_finished_goods_status(serial_no):
    """Get or create Finished Goods Status record for a Serial No."""
    if frappe.db.exists("Finished Goods Status", serial_no):
        return frappe.get_doc("Finished Goods Status", serial_no)

    sn = frappe.get_doc("Serial No", serial_no)
    item = frappe.get_doc("Item", sn.item_code) if sn.item_code else None

    doc = frappe.get_doc(
        {
            "doctype": "Finished Goods Status",
            "name": serial_no,
            "serial_no": serial_no,
            "item_code": sn.item_code,
            "internal_model": item.custom_internal_model if item else None,
            "external_model": item.custom_external_model if item else None,
            "warehouse": sn.warehouse,
            "in_qty": 1,
        }
    )
    doc.insert(ignore_permissions=True)
    return doc


def upsert_finished_goods_status(serial_no, data):
    """Update Finished Goods Status with given data dict."""
    doc = get_finished_goods_status(serial_no)
    for key, value in data.items():
        doc.set(key, value)
    doc.save(ignore_permissions=True)


def sync_finished_goods_status_from_serial_no(serial_no):
    """Sync warehouse from Serial No to Finished Goods Status."""
    sn = frappe.get_doc("Serial No", serial_no)
    data = {"warehouse": sn.warehouse}
    upsert_finished_goods_status(serial_no, data)


def update_parent_return_status(loan_out_name):
    """Recompute Sample Loan Out status and returned qty without re-validating the parent.

    Items that are sold or scrapped are treated as finalized for the parent status,
    but they do not count toward the physical returned quantity.
    """
    items = frappe.db.sql("""SELECT qty,returned,returned_qty,disposition FROM `tabSample Loan Out Item`
        WHERE parent=%s AND parenttype='Sample Loan Out' FOR UPDATE""", (loan_out_name,), as_dict=True)
    total = sum(flt(row.qty) for row in items)
    if not total:
        return
    returned = sum(flt(row.qty if row.returned else row.returned_qty) for row in items)
    finalized = returned + sum(flt(row.qty) for row in items if row.disposition in ("Sold", "Scrapped"))
    sold = sum(flt(row.qty) for row in items if row.disposition == "Sold")
    scrapped = sum(flt(row.qty) for row in items if row.disposition == "Scrapped")

    if sold == total:
        status = "Converted to Sales"
    elif scrapped == total:
        status = "Scrapped"
    elif finalized == total:
        status = "Returned"
    elif finalized > 0:
        status = "Partially Returned"
    else:
        status = "Loaned"

    current_status = frappe.db.get_value("Sample Loan Out", loan_out_name, "status")
    values = {"returned_qty": returned}

    if current_status not in ["Converted to Sales", "Scrapped"] or finalized == total:
        values["status"] = status

    frappe.db.set_value("Sample Loan Out", loan_out_name, values)


def get_unreturned_serial_nos(loan_out_name):
    """Return list of unreturned serial nos for a Sample Loan Out."""
    rows = frappe.get_all(
        "Sample Loan Out Item",
        filters={"parent": loan_out_name, "parenttype": "Sample Loan Out", "returned": 0},
        fields=["serial_no", "item_code"],
    )
    return rows


def create_sales_order_from_loan(loan_doc, serial_nos, customer_orders=None):
    """Create one Sales Order per customer for selected Sample Loan Out rows."""
    if not isinstance(serial_nos, (list, tuple)) or not serial_nos or any(not isinstance(sn, str) for sn in serial_nos):
        frappe.throw(_("Please select at least one Serial No to convert to sales."))

    from client_akivision.utils import sample_custody as custody
    company = frappe.db.get_value("Sample Loan Out", loan_doc.name, "company")
    if not company:
        frappe.throw(_("Select a submitted sample loan."))
    custody.lock_company(company)
    loan_doc = frappe.get_doc("Sample Loan Out", loan_doc.name, for_update=True)
    loan_doc.check_permission("write")
    custody.check_source(loan_doc)
    selected_items = [row for row in loan_doc.items if row.serial_no and row.serial_no in serial_nos]
    if len(selected_items) != len(serial_nos) or any(row.returned or row.disposition for row in selected_items):
        frappe.throw(_("Select open serial numbers from this sample loan."))
    for row in selected_items:
        if row.loan_in_item or custody.origins(loan_doc.company, row.item_code, serial=row.serial_no, lock=True):
            frappe.throw(_("A sample borrowed from another party cannot be converted to sales."))
    if not selected_items:
        frappe.throw(_("Selected serial numbers are not part of this loan."))

    grouped = {}
    for row in selected_items:
        if row.get("party_type") == "Supplier" or row.get("supplier"):
            frappe.throw(_("Receive samples lent to a supplier before converting them to a customer sale."))
        if not row.customer:
            frappe.throw(
                _("Row {0}: Customer is required before converting to sales.").format(row.idx)
            )
        key = (row.customer, row.item_code, row.loan_warehouse)
        grouped[key] = grouped.get(key, 0) + 1

    from client_akivision.utils.automatic_delivery import enabled
    customers = sorted({row.customer for row in selected_items})
    customer_orders = customer_orders or {}
    if not isinstance(customer_orders, dict) or any(not isinstance(v, str) for v in customer_orders.values()):
        frappe.throw(_("Enter the customer purchase order number for each selected customer."))
    if enabled(company) and any(not customer_orders.get(c, "").strip() for c in customers):
        frappe.throw(_("Enter the customer purchase order number for each selected customer."))
    sales_orders = {}
    for customer in customers:
        items = [
            {
                "item_code": item_code,
                "qty": qty,
                "delivery_date": today(),
                "warehouse": loan_warehouse,
            }
            for (group_customer, item_code, loan_warehouse), qty in grouped.items()
            if group_customer == customer
        ]
        so = frappe.get_doc(
            {
                "doctype": "Sales Order",
                "customer": customer,
                "po_no": customer_orders.get(customer, "").strip() or None,
                "company": loan_doc.company,
                "transaction_date": today(),
                "delivery_date": today(),
                "items": items,
            }
        )
        so.insert()
        so.submit()
        # These serials are already with the customer. Settle them from the on-loan warehouse.
        so.db_set("custom_aki_fulfilment_paused", 1, update_modified=False)
        sales_orders[customer] = so.name

    # Update loan items and serial numbers
    selected_by_serial = {row.serial_no: row for row in selected_items}
    for row in selected_items:
        row.db_set({"disposition": "Sold", "status": "已转销售"})

    for serial_no in serial_nos:
        row = selected_by_serial[serial_no]
        sales_order = sales_orders[row.customer]
        update_serial_no_status(
            serial_no,
            status="Sold",
            loan_out=loan_doc.name,
            customer=row.customer,
            sales_order=sales_order,
        )
        upsert_finished_goods_status(
            serial_no,
            {
                "status": "销售品",
                "sub_status": "转销售",
                "customer": row.customer,
                "loan_or_sales_no": sales_order,
                "loan_or_sales_date": getdate(today()),
                "sample_loan_out": loan_doc.name,
                "sales_order": sales_order,
                "warehouse": frappe.db.get_value("Serial No", serial_no, "warehouse"),
            },
        )

    update_parent_return_status(loan_doc.name)
    loan_doc.reload()

    # If all items are sold, record the sales order reference.
    total = len(loan_doc.items)
    sold = sum(1 for r in loan_doc.items if r.disposition == "Sold")
    if sold == total:
        loan_doc.db_set(
            "sales_order_reference",
            next(iter(sales_orders.values())) if len(sales_orders) == 1 else None,
        )

    return list(sales_orders.values())


def update_parent_return_status_for_loan_in(loan_in_name):
    """Recompute Sample Loan In status based on returned qty."""
    items = frappe.db.sql("""SELECT qty,returned_qty FROM `tabSample Loan In Item`
        WHERE parent=%s AND parenttype='Sample Loan In' FOR UPDATE""", (loan_in_name,), as_dict=True)
    total = sum(flt(item.qty) for item in items)
    returned = sum(flt(item.returned_qty) for item in items)

    if returned == 0:
        status = "Loaned"
    elif returned < total:
        status = "Partially Returned"
    else:
        status = "Returned"

    frappe.db.set_value(
        "Sample Loan In", loan_in_name, {"returned_qty": returned, "status": status}
    )


# Stock Entry hooks
# -----------------


SAMPLE_LOAN_TYPES = ("Sample Loan Out", "Sample Loan Out Return", "Sample Loan In", "Sample Loan In Return")


def is_sample_loan_stock_entry(doc):
    return bool(doc.get("custom_akivision_sample_loan_doc") and
                doc.get("custom_akivision_sample_loan_doctype") in SAMPLE_LOAN_TYPES)


def on_stock_entry_submit(doc, method=None):
    sync_sample_serials(doc, False)


def on_stock_entry_cancel(doc, method=None):
    sync_sample_serials(doc, True)


def sync_sample_serials(entry, cancel):
    kind = entry.get("custom_akivision_sample_loan_doctype")
    if not is_sample_loan_stock_entry(entry) and not entry.get("custom_quality_inspection"):
        return
    for move in entry.items:
        origin = move.get("custom_aki_sample_origin")
        if not kind and not origin:
            continue
        for serial in _get_serial_nos_from_item_row(move):
            warehouse = frappe.db.get_value("Serial No", serial, "warehouse")
            loan_in = frappe.db.get_value("Sample Loan In Item", origin, "parent") if origin else None
            loan_out = None
            docname = entry.get("custom_akivision_sample_loan_doc")
            if kind == "Sample Loan In":
                loan_in = None if cancel else docname
            elif kind == "Sample Loan In Return":
                loan_in = frappe.db.get_value(kind, docname, "sample_loan_in") if cancel else None
            elif kind == "Sample Loan Out" and not cancel:
                loan_out = docname
            elif kind == "Sample Loan Out Return" and cancel:
                loan_out = frappe.db.get_value(kind, docname, "sample_loan_out")
            owner = frappe.get_doc("Sample Loan In", loan_in) if loan_in else None
            borrower = None
            if loan_out:
                borrower = next((r for r in frappe.get_doc("Sample Loan Out", loan_out).items if r.serial_no == serial), None)
            customer = borrower.customer if borrower else (owner.get("customer") if owner else None)
            supplier = borrower.get("supplier") if borrower else (owner.supplier if owner else None)
            frappe.db.set_value("Serial No", serial, dict(custom_akivision_status="On Loan" if loan_out else
                ("In Stock" if warehouse else "Returned"), custom_akivision_loan_in=loan_in, custom_akivision_loan_out=loan_out,
                custom_akivision_supplier=supplier, custom_akivision_customer=customer))
            party = borrower or owner
            contact = party.get("contact_person") if party else None
            if contact and not frappe.db.exists("Contact", contact):
                contact = None
            upsert_finished_goods_status(serial, dict(status="借出样品" if loan_out else "样品",
                sub_status="已借出" if loan_out else "for-sample", warehouse=warehouse, sample_loan_in=loan_in,
                sample_loan_out=loan_out, supplier=supplier, customer=customer, contact_person=contact,
                phone=party.get("phone") if party else None, loan_or_sales_no=loan_out or loan_in,
                loan_or_sales_date=entry.posting_date if party else None, loan_or_sales_by=party.get("loaned_by") if party else None))


# Finished Goods Status auto-creation on receipt
# ----------------------------------------------


def on_purchase_receipt_submit(doc, method):
    """Create Finished Goods Status records when serialized items are received."""
    if doc.get("is_return"):
        return

    for row in doc.items:
        serial_nos = _get_serial_nos_from_item_row(row)
        if not serial_nos:
            continue
        for serial_no in serial_nos:
            create_finished_goods_status_for_receipt(
                serial_no,
                item_code=row.item_code,
                warehouse=row.warehouse,
                posting_date=doc.posting_date,
            )


def on_stock_entry_submit_for_fgs(doc, method):
    """Create Finished Goods Status records when serialized items are received via Stock Entry.

    Skips loan-linked Stock Entries because they are handled by the sample-loan hooks.
    """
    if is_sample_loan_stock_entry(doc):
        return

    if doc.purpose not in ("Material Receipt", "Disassemble"):
        return

    for row in doc.items:
        serial_nos = _get_serial_nos_from_item_row(row)
        if not serial_nos:
            continue
        warehouse = row.get("t_warehouse") or row.get("warehouse")
        if not warehouse:
            continue
        for serial_no in serial_nos:
            create_finished_goods_status_for_receipt(
                serial_no,
                item_code=row.item_code,
                warehouse=warehouse,
                posting_date=doc.posting_date,
            )


def create_finished_goods_status_for_receipt(serial_no, item_code, warehouse, posting_date):
    """Create or update Finished Goods Status when a serialized item is received.

    New records default to status="样品" and sub_status="for-sample".
    Existing records only have their warehouse updated; status/sub_status are preserved.
    """
    if frappe.db.exists("Finished Goods Status", serial_no):
        doc = frappe.get_doc("Finished Goods Status", serial_no)
        doc.warehouse = warehouse
        if not doc.status:
            doc.status = "样品"
        if not doc.sub_status:
            doc.sub_status = "for-sample"
        doc.save(ignore_permissions=True)
        return

    item = frappe.get_cached_doc("Item", item_code) if item_code else None
    frappe.get_doc(
        {
            "doctype": "Finished Goods Status",
            "serial_no": serial_no,
            "item_code": item_code,
            "internal_model": item.custom_internal_model if item else None,
            "external_model": item.custom_external_model if item else None,
            "in_qty": 1,
            "in_date": posting_date,
            "status": "样品",
            "sub_status": "for-sample",
            "warehouse": warehouse,
        }
    ).insert(ignore_permissions=True)


def _get_serial_nos_from_item_row(row):
    """Return serial numbers from a voucher item row (Stock Entry Detail, Purchase Receipt Item, etc.)."""
    if row.get("serial_and_batch_bundle"):
        return frappe.get_all(
            "Serial and Batch Entry",
            filters={"parent": row.serial_and_batch_bundle, "serial_no": ("is", "set")},
            pluck="serial_no",
        )
    if row.get("serial_no"):
        from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

        return get_serial_nos(row.serial_no)
    return []
