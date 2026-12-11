"""Use Desk labels and disambiguate headings that overlap old Excel aliases."""

from contextlib import closing
from io import BytesIO

import frappe
import xlsxwriter
from frappe import _
from frappe.core.doctype.data_import.exporter import Exporter
from frappe.core.doctype.data_import.importer import (
	build_fields_dict_for_column_matching,
	column_fieldname,
	get_id_field,
	match_column_header,
	qualified_column_fieldname,
)
from frappe.utils import create_batch
from openpyxl import load_workbook

FLAT_LEDGER_DOCTYPES = frozenset({
	"Purchase Order", "Purchase Receipt", "Payment Entry", "Payment Terms Template", "Stock Entry", "Sample Loan Out",
})
DOCUMENT_TEMPLATE_CATEGORY = "AKI Data Import"
SALES_ORDER_SOURCE_LABELS = {
	"items.custom_excel_model": ("Source Sheet Model", "原表型号"),
	"items.custom_excel_order_amount": ("Source Sheet Order Amount", "原表订单金额"),
}
SALES_ORDER_SOURCE_HEADERS = {
	label + suffix: fieldname
	for fieldname, labels in SALES_ORDER_SOURCE_LABELS.items()
	for label in labels
	for suffix in ("", " (明细)", " (Items)")
}


def document_template_config(sheet_id, doctype):
	from client_akivision.client_akivision.api.data_import import _table_config

	if not sheet_id or doctype not in FLAT_LEDGER_DOCTYPES:
		return None
	config = _table_config().get(sheet_id, {})
	if config.get("doctype") == doctype and config.get("importable"):
		return config
	return None


def fixed_template_headers(headers, labels, context=None):
	return tuple(_(labels[header], context=context) if header in labels else header for header in headers)


def normalize_fixed_headers(row, labels, context=None):
	aliases = {
		display: header
		for header, label in labels.items()
		for display in (label, _(label, context=context), _(label, lang="zh", context=context))
	}
	headers = [str(cell or "").strip() for cell in row]
	return [aliases.get(header, header) for header in headers]


def select_fixed_template_columns(columns, headers, required):
	if columns is None:
		return headers
	try:
		columns = frappe.parse_json(columns)
	except (TypeError, ValueError):
		frappe.throw(_("Invalid field selection."))
	if not isinstance(columns, list) or any(column not in headers for column in columns):
		frappe.throw(_("Invalid field selection."))
	return tuple(header for header in headers if header in required or header in columns)


def is_document_template(doctype, headers):
	from client_akivision.client_akivision.api.data_import import legacy_column_aliases

	headers = [str(value or "").strip() for value in headers]
	fields = build_fields_dict_for_column_matching(doctype)
	matches = [match_column_header(fields, header) for header in headers]
	if doctype == "Payment Entry":
		# Only historical party/amount headings opt into the flat payment
		# ledger. Unmarked document templates still require a payment type.
		native_keys = {column_fieldname(field) for field in matches if field}
		if native_keys.intersection({"payment_type", "party_type", "paid_from", "paid_to"}):
			return True
		names = set(headers)
		legacy_party = names.intersection({"供应商名称", "客户名称", "客户代码"})
		legacy_amount = names.intersection({"付款金额", "已收金额", "收款金额", "总金额"})
		return not (legacy_party and legacy_amount)

	aliases = legacy_column_aliases(doctype)
	has_structure = False
	for header, field in zip(headers, matches, strict=True):
		key = column_fieldname(field)
		# Older flat ledgers may contain a few copied Desk columns. Their
		# source-only headings still identify the original ledger layout.
		if header in aliases and aliases[header] != key:
			return False
		if field and (key == qualified_column_fieldname(header) or field.get("is_child_table_field")):
			has_structure = True
	return has_structure


class DeskWorkbookExporter(Exporter):
	"""Write document values as literal cells, including codes starting with '='."""

	template_sheet_name = None

	def get_data_as_docs(self):
		parent_rows = super().get_data_as_docs()

		def unique_parents():
			seen = set()
			for doc in parent_rows:
				if doc["name"] not in seen:
					seen.add(doc["name"])
					yield doc

		records = unique_parents()
		# The native owner-only export check reads the records before writing them.
		return records if frappe.permissions.can_export(self.doctype) else list(records)

	def build_response(self):
		from frappe.desk.utils import provide_binary_file
		from frappe.utils.xlsxutils import get_default_xlsx_styles, make_xlsx

		if self.file_type != "Excel" or not self.data:
			return super().build_response()
		rows = self.get_csv_array_for_export()
		styles = get_default_xlsx_styles(columns=self.fields, data=rows[1:], currency_formatting=False)
		output = BytesIO()
		with xlsxwriter.Workbook(output, {"constant_memory": True, "strings_to_formulas": False,
			"strings_to_urls": False}) as workbook:
			make_xlsx(rows, self.template_sheet_name or _(self.doctype), wb=workbook, styles=styles)
		provide_binary_file(self.doctype, "xlsx", output.getvalue())


class AKIDataImportExporter(DeskWorkbookExporter):
	# Frappe preserves literal cell text on this sheet when writing a populated template.
	template_sheet_name = "Data Import Template"

	def __init__(self, doctype, *, template_sheet=None, **kwargs):
		self.template_sheet = template_sheet
		super().__init__(doctype, **kwargs)

	def serialize_exportable_fields(self):
		fields = super().serialize_exportable_fields()
		for field in fields:
			# The base exporter converts Text Editor values to Markdown. An update
			# workbook must carry the stored HTML for both parent and child rows.
			if field.fieldtype == "Text Editor":
				field.fieldtype = "Long Text"
		return fields

	def add_header(self):
		from client_akivision.client_akivision.api.data_import import legacy_column_aliases

		self.legacy_aliases = legacy_column_aliases(self.doctype, _(self.doctype))
		super().add_header()
		# Even a compact template without child columns must be distinguishable
		# from the historical flat ledgers accepted by the inline importer.
		if self.doctype in FLAT_LEDGER_DOCTYPES and self.fields:
			headers = self.csv_array[-1]
			if not any(qualified_column_fieldname(header) for header in headers):
				fieldname = column_fieldname(self.fields[0])
				if fieldname == "name":
					fieldname = get_id_field(self.doctype).fieldname
				headers[0] = f"{headers[0]} [{fieldname}]"

	def needs_fieldname(self, label, fieldname, fields_by_header):
		if self.doctype == "Sales Order" and fieldname in SALES_ORDER_SOURCE_LABELS:
			return True
		return self.legacy_aliases.get(label, fieldname) != fieldname or super().needs_fieldname(
			label, fieldname, fields_by_header
		)

	def group_children_data_by_parent(self, children_data):
		# A populated template must not turn an unknown or omitted amount into an explicit zero.
		if self.doctype == "Sales Order":
			zero_rows = [row for row in children_data.get("items", ()) if row.get("custom_excel_order_amount") == 0]
			for batch in create_batch(zero_rows, 500):
				provided = set(frappe.get_all("Sales Order Item", filters={
					"name": ["in", [row.name for row in batch]], "custom_aki_source_amount_status": "Provided",
				}, pluck="name"))
				for row in batch:
					if row.name not in provided:
						row.custom_excel_order_amount = None
		return super().group_children_data_by_parent(children_data)

	def build_response(self):
		super().build_response()
		if self.file_type != "Excel" or not (config := document_template_config(self.template_sheet, self.doctype)):
			return
		# Mark the blank workbook itself so that reopening or renaming the
		# downloaded file preserves the selected business template.
		with closing(load_workbook(BytesIO(frappe.response["filecontent"]))) as workbook:
			workbook.properties.category = DOCUMENT_TEMPLATE_CATEGORY
			workbook.properties.keywords = self.template_sheet
			output = BytesIO()
			workbook.save(output)
		frappe.response["filecontent"] = output.getvalue()
		frappe.response["filename"] = f"{config.get('table_label') or config['sheet']}.xlsx"
