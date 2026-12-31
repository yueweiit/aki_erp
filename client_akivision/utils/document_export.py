"""Whitelisted, read-only exports for business documents and filtered lists."""

from datetime import datetime
from io import BytesIO

import frappe
import xlsxwriter
from frappe import _
from frappe.types import Filters
from frappe.utils import add_days, cint, now_datetime
from frappe.utils.xlsxutils import make_xlsx
from frappe.desk.utils import provide_binary_file

from client_akivision.utils import desk_data_export
from client_akivision.utils.access_policy_output import export_permission_filters
from client_akivision.utils.item_categories import product_table_filters

MAX_DOCUMENTS = 500
MAX_ROWS = 10000
CONFIG = {
	"Stock Entry": {"date": "posting_date", "party": "company", "child": "items", "fields": ["item_code", "item_name", "uom", "qty", "s_warehouse", "t_warehouse"]},
	"Material Stocktake Summary": {"date": "posting_date", "party": "company", "child": "items", "fields": ["item_code", "item_name", "warehouse", "system_qty", "counted_qty", "difference_qty", "difference_reason"]},
	"Work Order": {"date": "planned_start_date", "party": "company", "child": "required_items", "fields": ["item_code", "item_name", "required_qty", "transferred_qty", "source_warehouse", "warehouse"]},
	"Purchase Order": {"date": "transaction_date", "party": "supplier_name", "child": "items", "fields": ["item_code", "item_name", "uom", "rate", "qty", "amount", "schedule_date"]},
	"Purchase Receipt": {"date": "posting_date", "party": "supplier_name", "child": "items", "fields": ["item_code", "item_name", "uom", "rate", "qty", "amount", "warehouse"]},
	"Sales Order": {"date": "transaction_date", "party": "customer_name", "child": "items", "fields": ["item_code", "item_name", "uom", "rate", "qty", "amount", "delivery_date"]},
	"Delivery Note": {"date": "posting_date", "party": "customer_name", "child": "items", "fields": ["item_code", "item_name", "uom", "rate", "qty", "amount", "warehouse"]},
	"BOM": {"date": "creation", "party": "item", "child": "items", "fields": ["item_code", "item_name", "uom", "qty", "rate", "amount"]},
}


def _check_document_limit(records):
	if len(records) > MAX_DOCUMENTS:
		frappe.throw(_("Export is limited to {0} documents. Narrow the filters.").format(MAX_DOCUMENTS))


def _names(value):
	if value in (None, ""):
		return None  # Filtered export. An explicitly empty selection must never mean all.
	try:
		value = frappe.parse_json(value)
	except ValueError:
		frappe.throw(_("Invalid document selection."))
	if not isinstance(value, list) or any(not isinstance(v, (str, int)) or isinstance(v, bool) for v in value):
		frappe.throw(_("Invalid document selection."))
	names = list(dict.fromkeys(str(v).strip() for v in value if str(v).strip()))
	if not names:
		frappe.throw(_("Select at least one record."))
	_check_document_limit(names)
	return names


def _response(rows, sheet, prefix, notes):
	if len(rows) > MAX_ROWS:
		frappe.throw(_("Export is limited to {0} rows. Narrow the filters.").format(MAX_ROWS))
	out = BytesIO()
	wb = xlsxwriter.Workbook(out, {"constant_memory": True, "default_date_format": "yyyy-mm-dd"})
	widths = []
	for column in zip(*rows):
		widths.append(min(36, max(12, max(len(str(value or "")) for value in column) + 2)))
	make_xlsx(rows, sheet, wb=wb, column_widths=widths)
	make_xlsx(
		[[_("Exported At"), now_datetime().strftime("%Y-%m-%d %H:%M:%S")], [_("Exported By"), frappe.session.user],
			[], [_("Record"), _("Description")], *notes],
		_("Export Notes"), wb=wb, column_widths=[24, 42],
	)
	detail_sheet = wb.worksheets()[0]
	detail_sheet.freeze_panes(1, 0)
	detail_sheet.autofilter(0, 0, max(0, len(rows) - 1), max(0, len(rows[0]) - 1))
	wb.close()
	provide_binary_file(f"{prefix}-{datetime.now():%Y%m%d%H%M%S}", "xlsx", out.getvalue())


def _list_filters(meta, filters, excluded):
	"""Accept Desk rows (including the old hidden flag) and legacy field mappings."""
	try:
		raw = frappe.parse_json(filters if filters not in (None, "") else [])
		if isinstance(raw, dict):
			if any(isinstance(v, list) and len(v) != 2 for v in raw.values()):
				raise ValueError
			rows = [list(row) for row in Filters(raw, doctype=meta.name)]
			config = CONFIG.get(meta.name)
			if config:
				child = meta.get_field(config["child"]).options
				for row in rows:
					if row[1] in ("from_date", "to_date") and not meta.has_field(row[1]):
						# Date-only end bounds include the entire day, including
						# planned_start_date (Datetime) and BOM creation timestamps.
						end = row[1] == "to_date"
						row[1], row[2] = config["date"], "<=" if end else ">="
						if end and isinstance(row[3], str) and len(row[3]) == 10:
							row[2], row[3] = "<", add_days(row[3], 1)
					elif row[1] in ("item_code", "warehouse") and not meta.has_field(row[1]):
						row[0] = child
		elif isinstance(raw, list):
			rows = []
			for row in raw:
				if not isinstance(row, list) or len(row) not in (3, 4, 5):
					raise ValueError
				rows.append([meta.name, *row] if len(row) == 3 else row[:4])
		else:
			raise ValueError
	except (ValueError, TypeError):
		frappe.throw(_("Invalid export filters."))
	desk_data_export.validate_export_filters(meta, rows, excluded)
	return rows


@frappe.whitelist()
def download_document_export(
	document_type, document_names=None, filters=None, product_table=0, product_scope=None, aki_subcontracting=0
):
	scope = None
	if cint(aki_subcontracting):
		from client_akivision.utils.subcontracting_view import condition

		scope = condition(document_type)
	if document_type == "Item":
		return _download_item_export(document_names, filters, product_table, product_scope)
	if document_type not in CONFIG:
		frappe.throw(_("Unsupported document type for export."))
	permission_filters = export_permission_filters(document_type)
	config = CONFIG[document_type]
	parent_meta = frappe.get_meta(document_type)
	table = parent_meta.get_field(config["child"])
	if not table or not desk_data_export.can_read_table(parent_meta, table):
		frappe.throw(_("Invalid export field selection."), frappe.PermissionError)
	child_meta = frappe.get_meta(table.options)
	excluded = desk_data_export.blocked_columns(parent_meta)
	parent_fields = desk_data_export.readable_columns(parent_meta, excluded)
	child_fields = desk_data_export.readable_columns(child_meta, excluded, document_type)
	main = [f for f in (config["date"], config["party"]) if f in parent_fields]
	details = [f for f in config["fields"] if f in child_fields]
	if not details:
		frappe.throw(_("Invalid export field selection."), frappe.PermissionError)
	names = _names(document_names)
	if names is None or scope is not None:
		conditions = (
			_list_filters(parent_meta, filters, excluded)
			if names is None else [[document_type, "name", "in", names]]
		)
		if scope is not None:
			conditions.append(scope)
		# A child filter can match several rows of the same document. Apply the
		# owner restriction before the limit and export each matching document once.
		names = frappe.get_list(
			document_type, filters=[*conditions, *permission_filters], pluck="name",
			distinct=True, order_by="name asc", limit_page_length=MAX_DOCUMENTS + 1,
		)
		_check_document_limit(names)
		if not names:
			frappe.throw(_("No matching documents to export."))
	headers = [_("Document Number", context="Document Export")]
	headers.extend(_("Date") if f == "creation" else _(parent_meta.get_label(f)) for f in main)
	headers.extend(_(child_meta.get_label(f)) for f in details)
	rows = [headers]
	notes = []
	valid = 0
	for name in names:
		try:
			doc = frappe.get_doc(document_type, name)
			frappe.has_permission(document_type, "read", doc=doc, throw=True)
			if permission_filters and doc.owner != frappe.session.user:
				raise frappe.PermissionError
		except (frappe.DoesNotExistError, frappe.PermissionError):
			notes.append([name, _("Document is unavailable or access is denied.")])
			continue
		if doc.docstatus == 2:
			notes.append([name, _("Cancelled")])
			continue
		# Selected names do not go through the price-scoped list query.
		if document_type in {"Sales Order", "Delivery Note"}:
			doc.apply_fieldlevel_read_permissions()
		valid += 1
		for child in doc.get(config["child"]) or []:
			rows.append([name, *[doc.get(f) for f in main], *[child.get(f) for f in details]])
	if not valid:
		frappe.throw(_("No matching documents to export."))
	_response(rows, _("Document Details"), document_type, notes)


def _download_item_export(document_names=None, filters=None, product_table=0, product_scope=None):
	permission_filters = export_permission_filters("Item")
	fields = ["name", "item_name", "item_group", "brand", "stock_uom", "description",
		"custom_product_name", "custom_internal_model", "custom_external_model"]
	meta = frappe.get_meta("Item")
	excluded = desk_data_export.blocked_columns(meta)
	readable = desk_data_export.readable_columns(meta, excluded)
	fields = [field for field in fields if field in readable]
	names = _names(document_names)
	conditions = [["Item", "name", "in", names]] if names else _list_filters(meta, filters, excluded)
	if cint(product_table):
		conditions.extend(product_table_filters(product_scope))
	items = frappe.get_list("Item", filters=[*conditions, *permission_filters], fields=fields,
		distinct=True, order_by="name asc", limit_page_length=MAX_DOCUMENTS + 1)
	_check_document_limit(items)
	if not items:
		frappe.throw(_("No matching documents to export."))
	headers = [_("Item Code") if f == "name" else _(meta.get_label(f)) for f in fields]
	_response([headers, *[[row.get(f) for f in fields] for row in items]], _("Product Details"), "Item", [])
