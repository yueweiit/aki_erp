"""Export the permitted sales register rows using the same filters as the screen."""

from io import BytesIO

import frappe
import xlsxwriter
from frappe import _
from frappe.desk.utils import provide_binary_file

from client_akivision.client_akivision.api import unified_delivery_notes, unified_sales_orders
from client_akivision.utils.access_policy_output import export_permission_filters
from client_akivision.utils.document_export import MAX_DOCUMENTS, MAX_ROWS

FILTERS = {"keyword", "po_no", "company", "from_date", "to_date", "source", "pending_only", "task_view"}
EXTRA = {"Sales Order": "sales_person", "Delivery Note": "dispatch_status"}


def _register(doctype, filters, names, purpose):
	if doctype not in EXTRA or purpose not in ("view", "update"):
		frappe.throw(_("Invalid export scope."))
	conditions = list(export_permission_filters(doctype))
	owner_only = bool(conditions)
	args = frappe.parse_json(filters)
	if (
		not isinstance(args, dict)
		or args.keys() - FILTERS - {EXTRA[doctype]}
		or any(not isinstance(value, str) for key, value in args.items() if key != "pending_only")
		or args.get("pending_only", 0) not in (0, 1, "0", "1")
	):
		frappe.throw(_("Invalid export filters."))
	args = dict(args)
	selected = set()
	if names is not None:
		names = frappe.parse_json(names)
		if (
			not isinstance(names, list)
			or not names
			or len(names) > MAX_DOCUMENTS
			or any(not isinstance(name, str) or not name.strip() for name in names)
		):
			frappe.throw(_("Invalid export scope."))
		selected = set(names)
		conditions.append([doctype, "name", "in", names])
	system_only = purpose == "update" or bool(conditions)
	if system_only:
		# An archive has no ERP owner and cannot supply an editable document ID.
		if args.get("source") == "archive":
			frappe.throw(_("Only system records can be used for this operation."))
		if doctype == "Delivery Note" and args.get("source") == "all":
			args["system_only"] = True
		else:
			args["source"] = "formal"
	query = (
		unified_sales_orders._query_orders
		if doctype == "Sales Order"
		else unified_delivery_notes._query_deliveries
	)
	page = query(**args, export_filters=conditions)
	if page["history_unavailable"]:
		frappe.throw(_("The archive could not be loaded. Retry before exporting."))
	if page["total"] > MAX_DOCUMENTS:
		frappe.throw(_("Export is limited to {0} documents. Narrow the filters.").format(MAX_DOCUMENTS))
	rows = page["rows"]
	if owner_only and selected and selected != {r["number"] for r in rows}:
		frappe.throw(_("Select only your own system documents for export."), frappe.PermissionError)
	if (
		(system_only and any(r["source"] != "formal" for r in rows))
		or len(rows) != page["total"]
		or (selected and selected != {r["number"] for r in rows})
	):
		frappe.throw(_("The selection has changed. Refresh and select the documents again."))
	if not rows:
		frappe.throw(_("No matching documents to export."))
	if sum(max(1, len(row["items"])) for row in rows) > MAX_ROWS:
		frappe.throw(_("Export is limited to {0} rows. Narrow the filters.").format(MAX_ROWS))
	return page


def _progress(row, line):
	if row["source"] == "formal":
		state = row["indicator"]
		return state.get("per_delivered") if state.get("docstatus") == 1 else None
	value = line.get("delivery_progress") or {}
	if value.get("review") or not value.get("qty") or value.get("matched_qty") is None:
		return _("Archive needs review")
	return value["matched_qty"] * 100 / value["qty"]


def _columns(delivery, page):
	columns = [("source", _("Source"))]
	if delivery:
		columns.append(("delivery", _("Delivery Note No")))
	columns.extend([("po_no", _("Customer PO No")), ("order", _("System Order No"))])
	if delivery:
		columns.append(("date", _("Delivery Note Date", context="Sales history")))
	else:
		columns.extend(
			[
				("original", _("Original Order No")),
				("date", _("Order Date", context="Sales history")),
				("delivery_date", _("Delivery Date")),
			]
		)
	columns.extend(
		[
			("customer_name", _("Customer")),
			("internal_model", _("Internal Model", context="Sales order list")),
			("external_model", _("External Model")),
			("goods_name", _("Goods Name")),
			("qty", _("Quantity")),
		]
	)
	if delivery:
		columns.extend([("uom", _("UOM")), ("dispatch", _("Dispatch Status"))])
	else:
		if page["read_prices"]:
			columns.extend(
				[("unit_price", _("Tax Inclusive Price")), ("price_currency", _("Price Currency"))]
			)
		if page["read_amounts"]:
			columns.extend([("amount", _("Order Total Amount")), ("currency", _("Currency"))])
		columns.append(("progress", _("Delivery Progress (%)")))
	columns.append(("status", _("Status")))
	if any(row.get("review") or any(item.get("review") for item in row["items"]) for row in page["rows"]):
		columns.append(("review", _("Review Status")))
	if not delivery and page["read_sales_person"]:
		columns.append(("sales_person", _("Sales Person")))
	if page.get("task_company"):
		columns.extend([("stage", _("Current Task")), ("issue", _("Issue", context="Sales register"))])
	return columns


def _lines(row, delivery):
	formal = row["source"] == "formal"
	status = row.get("display_status") or row.get("status") or ""
	if delivery and not formal and not status:
		status = "Archived sales records"
	for index, line in enumerate(row["items"] or [{}]):
		values = {
			"source": _("System record") if formal else _("Archived sales records"),
			"date": row.get("date"),
			"customer_name": row.get("customer_name") or row.get("customer_code"),
			"status": _(status) if status and (formal or delivery) else status,
			"review": _("Archive needs review") if row.get("review") or line.get("review") else "",
			"po_no": row.get("po_no") if line.get("po_no") is None else line["po_no"],
			"stage": row.get("task_label"),
			"issue": row.get("task_issue"),
			**{
				key: line.get(key) for key in ("internal_model", "external_model", "goods_name", "qty", "uom")
			},
		}
		if delivery:
			order = line.get("order") or {}
			values.update(
				delivery=row.get("display_number") or row.get("original_number") or row["number"],
				order=order.get("number") if order.get("source") == "formal" else "",
				dispatch=_(row["dispatch_status"]) if row.get("dispatch_status") else "",
			)
		else:
			values.update(
				order=row["number"] if formal else "",
				original="" if formal else row["number"],
				delivery_date=row.get("delivery_date"),
				unit_price=line.get("unit_price"),
				price_currency=row.get("currency" if formal else "unit_price_currency"),
				currency=row.get("currency"),
				progress=_progress(row, line),
				sales_person=", ".join(row.get("sales_person") or ()),
			)
			if not index:
				values["amount"] = (
					_("Archive needs review") if row.get("amount_review") else row.get("amount")
				)
		yield values


def _workbook(doctype, page):
	delivery = doctype == "Delivery Note"
	columns = _columns(delivery, page)
	output = BytesIO()
	options = {
		"constant_memory": True,
		"strings_to_formulas": False,
		"strings_to_urls": False,
		"default_date_format": "yyyy-mm-dd",
	}
	with xlsxwriter.Workbook(output, options) as book:
		sheet = book.add_worksheet()
		sheet.freeze_panes(1, 1)
		sheet.set_column(0, len(columns) - 1, 19)
		sheet.write_row(0, 0, [label for key, label in columns], book.add_format({"bold": True}))
		count = 0
		for row in page["rows"]:
			for line in _lines(row, delivery):
				count += 1
				sheet.write_row(count, 0, [line.get(key) for key, label in columns])
		sheet.autofilter(0, 0, count, len(columns) - 1)
	return output.getvalue()


@frappe.whitelist(methods=["POST"])
def download_register(
	doctype: str,
	filters,
	names=None,
	purpose="view",
	fields=None,
	file_type="Excel",
	expected_total: int | None = None,
):
	page = _register(doctype, filters, names, purpose)
	if expected_total is not None and page["total"] != expected_total:
		frappe.throw(_("The selection has changed. Refresh and select the documents again."))
	if purpose == "update":
		from client_akivision.utils.desk_data_export import download_desk_export

		return download_desk_export(
			doctype,
			fields,
			purpose="update",
			file_type=file_type,
			scope="selected",
			names=[row["number"] for row in page["rows"]],
		)
	provide_binary_file(_(doctype), "xlsx", _workbook(doctype, page))
