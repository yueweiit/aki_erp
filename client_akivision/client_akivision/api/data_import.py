import hashlib
import json
import re
import unicodedata
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta
from functools import cache, partial
from html import unescape
from io import BytesIO
from math import isfinite
from pathlib import Path
from zipfile import BadZipFile

import frappe
import xlrd
from frappe import _
from frappe.core.doctype.data_import import importer as _frappe_importer
from frappe.core.doctype.data_import.data_import import BLOCKED_DOCTYPES
from frappe.core.doctype.data_import.importer import Row as _DataImportRow
from frappe.core.doctype.data_import.importer import (
	build_fields_dict_for_column_matching,
	column_fieldname,
	df_as_json,
	match_column_header,
	qualified_column_fieldname,
	template_field_label,
)
from frappe.utils import cint, create_batch, escape_html, flt, get_time, getdate, guess_date_format, now, strip_html
from frappe.utils.background_jobs import get_job_status, is_job_enqueued
from frappe.utils.caching import request_cache
from frappe.utils.csvutils import read_csv_content
from frappe.utils.file_manager import get_content_hash
from frappe.utils.xlsxutils import read_xls_file_from_attached_file, read_xlsx_file_from_attached_file as _read_xlsx_file
from openpyxl import load_workbook
from openpyxl.styles.numbers import is_timedelta_format
from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH, from_excel
from pymysql.constants import ER
from pypika.functions import Cast
from pypika.terms import Case, Function

from client_akivision.client_akivision.api import sales_document_batch as sales_batch
from client_akivision.client_akivision.api import sales_import_history as sales_history
from client_akivision.client_akivision.api import sales_import_staging as staging
from client_akivision.utils import excel_reference_resolver
from client_akivision.utils import excel_record_presentation
from client_akivision.utils import customer_excel_import, item_excel_import, supplier_excel_import
from client_akivision.utils import import_pacing, import_rows, legacy_ledger, sample_loan_excel
from client_akivision.utils import access_policy, temporary_customer
from client_akivision.utils.customer_numbering import CODE_FIELD as CUSTOMER_CODE
from client_akivision.utils.data_import_template import (
	DOCUMENT_TEMPLATE_CATEGORY,
	FLAT_LEDGER_DOCTYPES,
	SALES_ORDER_SOURCE_HEADERS,
	document_template_config,
	is_document_template,
)
from client_akivision.utils.item_categories import FINISHED_GOODS_ITEM_GROUP


UPSERT = "Insert or Update Records"
FIXED_IMPORTERS = {
	"Item": ("item_three_columns", item_excel_import),
	"Customer": ("customer_seven_columns", customer_excel_import),
	"Supplier": ("supplier_flat_columns", supplier_excel_import),
}
SALES_IMPORT_DOCTYPES = ("Sales Order", "Delivery Note")
SALES_PREVIEW_KEY = "inline_sales_preview"
SALES_LOG_FROM_KEY = "inline_sales_log_from"
INLINE_DELIVERY_NOTE_KEY = "inline_delivery_note"
DELIVERY_NOTE_CUSTOMER_FIELDS = ("customer", "custom_excel_customer_code", "custom_excel_customer_name")
SALES_ORDER_INTERNAL_MODEL_HEADERS = {"内部机种", "内部型号", "internal model", "items.custom_internal_model"}
# Customer workbooks vary in punctuation, spacing and case. Only use exact,
# unambiguous aliases on new sales orders, never on updates or archived imports.
CUSTOMER_ORDER_HEADERS = {
	"po_no": ("客户采购单号", "客户采购订单号", "客户订单编号", "客户PO号", "客户PO单号", "PO No", "PO Number", "Customer PO"),
	"customer": ("购货单位", "买方名称", "Buyer Name"),
	"transaction_date": ("下单日期", "订购日期", "Sales Order Date"),
	"po_date": ("客户采购单日期", "客户PO日期", "PO Date", "Purchase Order Date"),
	"delivery_date": ("预计交货日期", "期望交货日期", "Requested Delivery Date"),
	"items.item_code": ("我司物料编码", "产品编号", "Product Code", "Supplier Item Code"),
	"items.qty": ("订购数量", "订货数量", "下单数量", "订单数量", "Order Qty", "Order Quantity"),
	"items.uom": ("计量单位", "订购单位", "Order UOM"),
	"items.rate": ("含税单价(元)", "Tax Inclusive Unit Price", "Unit Price Including Tax"),
}


def _customer_header(value):
	return re.sub(r"[\s._-]+", "", unicodedata.normalize("NFKC", value)).casefold()


CUSTOMER_ORDER_ALIASES = {
	_customer_header(title): field for field, titles in CUSTOMER_ORDER_HEADERS.items() for title in titles
}
PAYMENT_IMPORT_DEFAULTS = {
	"payment_received": ("Receive", "Customer"),
	"purchase_payment": ("Pay", "Supplier"),
}
PAYMENT_DIRECTION_WARNING = "payment_import_direction"

# These writable fields are filled by import normalization or the document's
# server-side validation. They can still be selected for particular orders.
IMPORT_DERIVED_FIELDS = {
	"Sales Order": {"conversion_rate", "plc_conversion_rate"},
	"Sales Order Item": {"item_name", "uom"},
	"Delivery Note": {"conversion_rate", "plc_conversion_rate"},
	"Delivery Note Item": {"item_name", "uom"},
	"Purchase Order": {"conversion_rate"},
	"Purchase Order Item": {"item_name", "uom", "conversion_factor", "schedule_date"},
	"Purchase Receipt": {"conversion_rate"},
	"Purchase Receipt Item": {"item_name", "uom", "conversion_factor"},
	"BOM Item": {"uom", "rate"},
	"Payment Entry": {"source_exchange_rate", "target_exchange_rate"},
	"Stock Entry Detail": {"uom", "conversion_factor"},
}


def read_xlsx_file_from_attached_file(*args, **kwargs):
	"""Report invalid workbooks consistently across all import entry points."""
	try:
		return _read_xlsx_file(*args, **kwargs)
	except BadZipFile:
		frappe.throw(_("无法读取 Excel 文件：文件内容不是有效的 XLSX 工作簿，可能格式与扩展名不一致、已加密或文件已损坏。请用 Excel 或 WPS 打开文件，取消密码保护后，另存为“Excel 工作簿（.xlsx）”并重新上传；不要仅修改文件后缀。"), title=_("导入文件格式错误"))


def _xls_cell_value(cell, duration_styles):
	if cell.ctype == xlrd.XL_CELL_BOOLEAN:
		return bool(cell.value)
	if cell.ctype == xlrd.XL_CELL_ERROR:
		return xlrd.error_text_from_code.get(cell.value, "#VALUE!")
	if cell.ctype in (xlrd.XL_CELL_NUMBER, xlrd.XL_CELL_DATE) and cell.xf_index in duration_styles:
		try:
			return from_excel(cell.value, timedelta=True)
		except (OverflowError, ValueError):
			pass
	return cell.value


class _SalesExcelImportFile(_frappe_importer.ImportFile):
	"""Keep Excel date and business-template metadata with the source rows."""

	excel_epoch = WINDOWS_EPOCH
	template_sheet = None
	apply_payment_template = False
	delivery_number_formats = None
	review_unnumbered = False

	def read_file(self, file_path):
		if self.console and self.doctype in (*SALES_IMPORT_DOCTYPES, *sample_loan_excel.DOCTYPES):
			path = Path(file_path)
			extension = path.suffix.lower().lstrip(".")
			if extension in ("xls", "xlsx"):
				return path.read_bytes(), extension
		return super().read_file(file_path)

	def read_content(self, content, extension):
		if self.doctype in sample_loan_excel.DOCTYPES:
			extension = extension.lower()
			if extension in ("xlsx", "xls"):
				rows, self.sample_number_styles, props = sample_loan_excel.read_workbook(content, extension)
				if (props and props.category == DOCUMENT_TEMPLATE_CATEGORY
					and document_template_config(props.keywords, self.doctype)):
					self.template_sheet = props.keywords
				return rows
		if extension == "xlsx" and (
			self.doctype in SALES_IMPORT_DOCTYPES or self.doctype in FLAT_LEDGER_DOCTYPES
		):
			with closing(load_workbook(BytesIO(content), data_only=True, read_only=True)) as workbook:
				self.excel_epoch = workbook.epoch
				props = workbook.properties
				if props.category == DOCUMENT_TEMPLATE_CATEGORY and document_template_config(props.keywords, self.doctype):
					self.template_sheet = props.keywords
				if self.doctype in SALES_IMPORT_DOCTYPES and self.import_type == "Insert New Records":
					self.delivery_number_formats = {}
					self.review_unnumbered = (props.category == sales_batch.CORRECTION
						and props.subject == self.doctype and props.keywords == sales_batch.NUMBERED_SOURCE)
					data = []
					sheet = workbook.worksheets[0] if props.category == sales_batch.CORRECTION else workbook.active
					for row_index, row in enumerate(sheet.iter_rows()):
						data.append([cell.value for cell in row])
						for col_index, cell in enumerate(row):
							if (
								isinstance(cell.value, (int, float, date, time, timedelta))
								and not isinstance(cell.value, bool) and cell.number_format != "General"
							):
								self.delivery_number_formats[row_index, col_index] = cell.number_format
					if self.console and props.category == sales_batch.CORRECTION:
						self.correction_columns = sales_batch.correction_mapping(props, self.doctype, next((r for r in data if any(r)), []))
					return data
				return [list(row) for row in workbook.active.values]
		if self.doctype in SALES_IMPORT_DOCTYPES:
			if extension == "xls":
				with xlrd.open_workbook(file_contents=content, formatting_info=True) as workbook:
					self.excel_epoch = MAC_EPOCH if workbook.datemode else WINDOWS_EPOCH
					sheet = workbook.sheet_by_index(0)
					duration_styles = {
						index for index, style in enumerate(workbook.xf_list)
						if style.format_key in workbook.format_map
						and is_timedelta_format(workbook.format_map[style.format_key].format_str)
					}
					if self.doctype in SALES_IMPORT_DOCTYPES and self.import_type == "Insert New Records":
						formats = {
							index: workbook.format_map[style.format_key].format_str
							for index, style in enumerate(workbook.xf_list) if style.format_key in workbook.format_map
						}
						self.delivery_number_formats = {
							(row_index, col_index): formats[cell.xf_index]
							for row_index in range(sheet.nrows) for col_index, cell in enumerate(sheet.row(row_index))
							if cell.ctype in (xlrd.XL_CELL_NUMBER, xlrd.XL_CELL_DATE)
							and formats.get(cell.xf_index, "General") != "General"
						}
					return [
						[_xls_cell_value(cell, duration_styles) for cell in sheet.row(index)]
						for index in range(sheet.nrows)
					]
		return super().read_content(content, extension)

	def parse_data_from_template(self):
		if self.doctype in SALES_IMPORT_DOCTYPES and not self.google_sheets_url:
			_check_sales_import_sheet(self.raw_data)
		if self.doctype == "Sales Order" or self.doctype in sample_loan_excel.DOCTYPES:
			aliases = SALES_ORDER_SOURCE_HEADERS if self.doctype == "Sales Order" else sample_loan_excel.NUMBER_COLUMNS
			headers = next((row for row in self.raw_data if any(v not in (None, "") for v in row)), ())
			mapping = dict(self.column_to_field_map or {})
			for index, title in enumerate(headers):
				if field := aliases.get(str(title or "").strip()):
					mapping.setdefault(str(index), field)
			self.column_to_field_map = mapping
		super().parse_data_from_template()
		if hasattr(self, "sample_number_styles"):
			self._format_sample_numbers()
		self._resolve_original_customer_numbers()
		if self.doctype == "Sales Order":
			self._track_order_source_amounts()
		if self.doctype not in SALES_IMPORT_DOCTYPES or self.google_sheets_url:
			return
		self.header.excel_epoch = self.excel_epoch
		for column in self.columns:
			if (
				column.df and column.df.fieldtype == "Date" and column.date_format
				and not _is_calendar_date_format(column.date_format)
			):
				column.date_format = "%Y-%m-%d"

	def _format_sample_numbers(self):
		for col in self.columns:
			field = column_fieldname(col.df) if col.df and not col.skip_import else None
			historical = (
				not self.template_sheet and col.header_title in sample_loan_excel.HEADERS and not field
			)
			if field not in ("items.sample_number", "items.serial_no") and not historical:
				continue
			for row in self.data:
				if col.index >= len(row.data):
					continue
				style = self.sample_number_styles.get((row.index, col.index))
				try:
					row.data[col.index] = sample_loan_excel.display_number(
						row.get(col.index), style, row.row_number, col.column_number
					)
				except ValueError as exc:
					row.warnings.append(
						{
							"code": "sample_number_format",
							"type": "warning",
							"row": row.row_number,
							"col": col.column_number,
							"message": str(exc),
						}
					)

	def _track_order_source_amounts(self):
		for col in self.columns:
			if col.df and column_fieldname(col.df) == "items.custom_aki_source_amount_status":
				col.skip_import = True
		column = next((c for c in self.columns if not c.skip_import and c.df
			and column_fieldname(c.df) == "items.custom_excel_order_amount"), None)
		if not column:
			return
		for row in self.data:
			if column.index >= len(row.data):
				continue
			value = row.get(column.index)
			if _source_amount_supplied(value, row.row_number):
				# Both the native importer and the grouped worker parse child rows through this method.
				row.parse_doc = partial(_parse_with_source_amount, row.parse_doc)
			elif value not in (None, ""):
				# Native updates skip empty cells but would otherwise coerce a whitespace string to zero.
				row.data = list(row.data)
				row.data[column.index] = None

	def _resolve_original_customer_numbers(self):
		"""Validate actual Customer links under their current ID, retaining the original workbook."""
		columns = [col for col in self.columns if col.df and not col.skip_import]
		indexes = {column_fieldname(col.df): col.index for col in columns}
		customer_update = self.doctype == "Customer" and self.import_type != _frappe_importer.INSERT
		identity_indexes = {indexes[key] for key in ("name", CUSTOMER_CODE) if customer_update and key in indexes}
		self.protected_customer_rows = set()
		replacements = defaultdict(list)
		for col in columns:
			dynamic = col.df.fieldtype == "Dynamic Link"
			customer_link = col.df.fieldtype == "Link" and col.df.options == "Customer"
			if not (dynamic or customer_link or col.index in identity_indexes):
				continue
			rows = (
				row for row in self.data
				if len(row.data) == len(self.columns) and temporary_customer.reserved(row.get(col.index))
			)
			if dynamic:
				rows = self._dynamic_customer_rows(col, indexes, rows)
			for row in rows:
				replacements[row.get(col.index).strip().upper()].append((row.index, col.index))
		if not replacements or not frappe.get_meta("Customer").has_field(temporary_customer.NUMBER):
			return
		source = self.raw_data
		data = list(source)
		title = indexes.get("customer_name") if customer_update else None
		fields = ["name", temporary_customer.NUMBER]
		if title is not None:
			fields.extend([temporary_customer.TEMP, temporary_customer.SHORT_NAME])
		for batch in create_batch(list(replacements), 500):
			customers = frappe.get_list(
				"Customer", filters={temporary_customer.NUMBER: ["in", batch]}, fields=fields, limit_page_length=0
			)
			for doc in customers:
				original = doc[temporary_customer.NUMBER]
				if original == doc.name:
					continue
				for row_idx, col_idx in replacements[original.upper()]:
					if data[row_idx] is source[row_idx]:
						data[row_idx] = list(source[row_idx])
					data[row_idx][col_idx] = doc.name
					if (col_idx in identity_indexes and title is not None
						and temporary_customer.historical_short_name(doc, original, source[row_idx][title])):
						# Omit the old short name so the writer keeps the latest confirmed title.
						data[row_idx][title] = None
						self.protected_customer_rows.add(row_idx)
		if any(a is not b for a, b in zip(data, source)):
			self.raw_data = data
			try:
				super().parse_data_from_template()
			finally:
				self.raw_data = source

	def _dynamic_customer_rows(self, col, indexes, rows):
		"""Pair a Dynamic Link with its own parent or child table's discriminator."""
		df = col.df
		prefix = column_fieldname(df).removesuffix(df.fieldname)
		type_index = indexes.get(prefix + df.options)
		id_index = indexes.get(prefix + "name")
		by_id = defaultdict(list)

		@cache
		def insert_party_type():
			if self.doctype == "Payment Entry" and not prefix and df.fieldname == "party":
				if defaults := PAYMENT_IMPORT_DEFAULTS.get(self.template_sheet):
					return defaults[1]
			return frappe.new_doc(df.parent, as_dict=True).get(df.options)

		for row in rows:
			party_type = row.get(type_index) if type_index is not None else None
			if not party_type:
				record_id = row.get(id_index) if id_index is not None else None
				if self.import_type == _frappe_importer.UPDATE and record_id:
					by_id[record_id].append(row)
					continue
				if self.import_type == _frappe_importer.INSERT:
					party_type = insert_party_type()
			if party_type == "Customer":
				yield row

		# Updates may omit an unchanged party type. Query through the readable parent,
		# including the specific child table when its row ID appears in the workbook.
		for batch in create_batch(list(by_id), 500):
			records = frappe.get_list(self.doctype, fields=[prefix + "name as record_id"],
				filters={prefix + "name": ["in", batch], prefix + df.options: "Customer"}, limit_page_length=0)
			for record in records:
				yield from by_id[record.record_id]

	def get_payloads_for_import(self):
		payloads = super().get_payloads_for_import()
		if self.protected_customer_rows:
			for payload in payloads:
				if payload.doc and payload.rows[0].index in self.protected_customer_rows:
					payload.doc = _HistoricalCustomerUpdate(payload.doc)
		if not self.apply_payment_template or self.import_type != "Insert New Records":
			return payloads

		party_columns = {
			key: column.index for column in self.columns
			if not column.skip_import and (key := column_fieldname(column.df)) in {"payment_type", "party_type"}
		}
		defaults = PAYMENT_IMPORT_DEFAULTS.get(self.template_sheet)
		for payload in payloads:
			if not payload.doc:
				continue
			first_row = payload.rows[0]
			supplied = {field: first_row.get(index) for field, index in party_columns.items() if index < len(first_row.data)}
			if defaults:
				payment_type, party_type = defaults
				expected = {"payment_type": payment_type, "party_type": party_type}
				if any(value not in (None, "", expected[field]) for field, value in supplied.items()):
					message = _("Row {0} must use payment type {1} and party type {2} for this template.").format(
						first_row.row_number, _(payment_type), _(party_type),
					)
				else:
					payload.doc.update(expected)
					continue
			elif supplied.get("payment_type"):
				continue
			else:
				message = _("Enter the payment type in row {0} or download a new payment template.").format(first_row.row_number)

			warning = {"row": first_row.row_number, "code": PAYMENT_DIRECTION_WARNING, "message": message}
			if warning not in first_row.warnings:
				first_row.warnings.append(warning)
		return payloads


def _source_amount_supplied(value, row_number):
	if value is None or (isinstance(value, str) and not value.strip()):
		return False
	try:
		if isfinite(float(str(value).replace(",", ""))):
			return True
	except (TypeError, ValueError, OverflowError):
		pass
	frappe.throw(_("Enter a numeric source sheet amount in row {0}.").format(row_number))


def _parse_with_source_amount(parse, doctype, parent_doc=None, table_df=None):
	doc = parse(doctype, parent_doc, table_df)
	if doc is not None and doctype == "Sales Order Item" and table_df and table_df.fieldname == "items":
		doc.update({"custom_aki_source_amount_status": "Provided"})
	return doc


_frappe_importer.ImportFile = _SalesExcelImportFile
_original_row_get_date = _DataImportRow.get_date


class _HistoricalCustomerUpdate(frappe._dict):
	"""Import payload with an omitted historical short name, including on replay."""

	__slots__ = ()


def _with_customer_alias_updates(importer):
	"""Use native updates, accepting a permission-checked replay of an old customer workbook."""
	if not importer.import_file.protected_customer_rows:
		return importer
	native_update = importer.update_record

	def update_record(values):
		if isinstance(values, _HistoricalCustomerUpdate):
			customer = frappe.get_doc("Customer", values.name)
			if all(customer.get(key) == value for key, value in values.items()):
				customer.check_permission("write")
				return customer
		return native_update(values)

	importer.update_record = update_record
	return importer


class _DocumentTemplateImporter(_frappe_importer.Importer):
	def get_data_for_import_preview(self):
		self.import_file.get_payloads_for_import()
		return super().get_data_for_import_preview()


class _SalesDocumentImporter(_frappe_importer.Importer):
	def import_data(self):
		# Also covers any native worker queued before the grouped start was installed.
		return run_inline_import(self.data_import.name)

	def export_errored_rows(self):
		if sales_batch.BATCH in self.template_options:
			return sales_batch.export(_get_inline_import_task(self.data_import.name, for_update=True))
		if self.doctype == "Delivery Note" and self.import_type == "Insert New Records":
			header = self.import_file.header
			parent_columns = header.get_columns(header.get_column_indexes("Delivery Note"))
			_apply_delivery_number_formats(self.import_file, parent_columns)
		return super().export_errored_rows()


class AKIDataImportMixin:
	def set_delimiters_flag(self):
		super().set_delimiters_flag()
		if self.import_file and self.use_csv_sniffer:
			frappe.flags.delimiter_options = frappe.flags.delimiter_options.replace(r"\t", "\t")

	def on_trash(self):
		sales_history.require_unarchived(self)
		return super().on_trash()

	def before_rename(self, old, new, merge=False):
		sales_history.require_unarchived(self)
		if parent := getattr(super(), "before_rename", None):
			return parent(old, new, merge)

	def onload(self):
		if parent_onload := getattr(super(), "onload", None):
			parent_onload()
		if history_action := sales_history.action_for(self):
			self.set_onload("sales_history", history_action)
			if history_action == "archived":
				return
		if staging.can_offer(self):
			state = staging.state_of(self)
			mode = "available"
			if state:
				mode = "closed" if state["closed"] else "open"
			self.set_onload("sales_staging", mode)

	def validate(self):
		before = self.get_doc_before_save()
		if before and _legacy_receipt_digest(before):
			prior = frappe.parse_json(before.template_options or "{}")
			options = frappe.parse_json(self.template_options or "{}")
			fields = ("reference_doctype", "import_type", "import_file", "google_sheets_url", "mute_emails",
				"submit_after_import", "use_csv_sniffer", "custom_delimiters", "delimiter_options")
			changed = any(self.get(field) != before.get(field) for field in fields)
			changed |= any(options.get(key) != prior.get(key) for key in ("legacy_company", "column_to_field_map"))
			if changed:
				_check_inline_import_idle(before)
				if _inline_import_has_success(before):
					frappe.throw(_sales_import_retry_file_message())
			for key in (legacy_ledger.RECEIPT_DIGEST, legacy_ledger.RECEIPT_DEFAULT_COMPANY):
				options.pop(key, None)
				if not changed and key in prior:
					options[key] = prior[key]
			self.template_options = json.dumps(options, ensure_ascii=False)
		if before and _effective_import_type(before) == UPSERT and not self.flags.inline_preview:
			if (self.reference_doctype != before.reference_doctype or self.import_type != before.import_type
				or self.google_sheets_url):
				frappe.throw(_("Create a new import task to change this import method."))
			settings = ("import_file", "use_csv_sniffer", "custom_delimiters", "delimiter_options", "mute_emails", "submit_after_import")
			if any(before.get(field) != self.get(field) for field in settings):
				_check_inline_import_idle(before)
				if _inline_import_has_success(before):
					frappe.throw(_sales_import_retry_file_message())
			super().validate()
			if self.import_file:
				_fixed_importer(self, self.import_file, UPSERT)
			self.template_options = json.dumps({"aki_upsert": True, "import_mode": FIXED_IMPORTERS[self.reference_doctype][0]})
			return
		if staging.in_scope(self):
			if before:
				staging.use_workspace(before)
			options = frappe.parse_json(self.template_options or "{}")
			if staging.KEY in options or sales_history.KEY in options:
				options.pop(staging.KEY, None)
				options.pop(sales_history.KEY, None)
				self.template_options = json.dumps(options, ensure_ascii=False)
		if (self.flags.inline_delivery_note_count is not None or self.flags.saving_sales_preview
			or (self.reference_doctype not in SALES_IMPORT_DOCTYPES and not (before and before.reference_doctype in SALES_IMPORT_DOCTYPES))):
			return super().validate()
		options = frappe.parse_json(self.template_options or "{}")
		prior = frappe.parse_json(before.template_options or "{}") if before else {}
		# Approval, generation and the original grouping are owned by the server.
		for key in (sales_batch.BATCH, sales_batch.DECISIONS, SALES_PREVIEW_KEY, SALES_LOG_FROM_KEY, INLINE_DELIVERY_NOTE_KEY):
			options.pop(key, None)
			if key in prior:
				options[key] = prior[key]
		if self.template_options or options:
			self.template_options = json.dumps(options, ensure_ascii=False)
		if before and (sales_batch.BATCH in prior or _is_inline_delivery_note(before) or
			(_uses_sales_import(before) and before.import_type == "Insert New Records" and _inline_import_has_success(before))):
			fields = ("reference_doctype", "import_type", "import_file", "google_sheets_url",
				"submit_after_import", "mute_emails", "delimiter_options", "use_csv_sniffer")
			changed = any(self.get(field) != before.get(field) for field in fields)
			changed |= options.get("column_to_field_map") != prior.get("column_to_field_map")
			if changed:
				_check_inline_import_idle(before)
				if _inline_import_has_success(before):
					frappe.throw(_sales_import_retry_file_message())
				if _is_inline_delivery_note(before) and not sales_batch.applies(self):
					frappe.throw(_("Use the Delivery Note list import dialog to change the file, mapping or options for this task."))
		if sales_batch.applies(self):
			sales_batch.source_file(self)
		super().validate()

	def set_payload_count(self, importer=None):
		if importer is not None and self.is_new():
			# A standalone console import has neither an attachment nor a saved task for log-based retries.
			if (importer.console and importer.import_file.file_path and self.reference_doctype in SALES_IMPORT_DOCTYPES
				and self.import_type == "Insert New Records"):
				importer.import_data = partial(sales_batch.run_console, importer)
				return  # The grouped reader sets the count before reporting progress.
			if importer.import_file.file_path and self.reference_doctype == "Customer" and self.import_type == _frappe_importer.UPDATE:
				# The Bench importer for a standalone file is constructed directly by Frappe.
				_with_customer_alias_updates(importer)
			return super().set_payload_count(importer)
		if self.flags.inline_delivery_note_count is not None:
			self.payload_count = self.flags.inline_delivery_note_count
		elif sales_batch.applies(self):
			before = self.get_doc_before_save()
			replacing = bool(before and before.import_file != self.import_file)
			options = frappe.parse_json(self.template_options or "{}")
			mapping = _source_column_map(self.reference_doctype, self.import_file, sales_insert=True, use_sniffer=self.use_csv_sniffer)
			mapping.update(options.get("column_to_field_map") or {})
			options["column_to_field_map"] = mapping
			self.template_options = json.dumps(options, ensure_ascii=False)
			sales_batch.record_preview(self, options, sales_batch.prepare(self), replacing=replacing)
		elif _is_inline_delivery_note(self) and (before := self.get_doc_before_save()):
			self.payload_count = before.payload_count
		else:
			super().set_payload_count(importer)

	def start_import(self):
		staging.use_workspace(self)
		legacy_receipt = self.reference_doctype == "Purchase Receipt" and self.import_file and (
			_legacy_receipt_digest(self) or not _document_importer(self)
		)
		if legacy_receipt or _effective_import_type(self) == UPSERT or sales_batch.applies(self) or _has_inline_sales_plan(self):
			return start_inline_import(self.name)["queued"]
		return super().start_import()

	def export_errored_rows(self):
		staging.use_workspace(self)
		if sales_batch.BATCH in frappe.parse_json(self.template_options or "{}"):
			return sales_batch.export(_get_inline_import_task(self.name, for_update=True))
		return super().export_errored_rows()

	@frappe.whitelist()
	def get_preview_from_template(self, import_file=None, google_sheets_url=None):
		if _effective_import_type(self) == UPSERT and (import_file or self.import_file):
			self.import_file = import_file or self.import_file
			self.set_delimiters_flag()
			handler = _fixed_importer(self, self.import_file, UPSERT)
			return handler.preview(self.import_file, UPSERT, use_sniffer=self.use_csv_sniffer)
		if staging.state_of(self) or sales_history.state_of(self) or (
			(not import_file or import_file == self.import_file)
			and (sales_history.action_for(self) or staging.can_offer(self))
		):
			return {"sales_staging": True, "sales_task": self.name, "sales_file": self.import_file,
				"columns": [], "data": [], "warnings": []}
		if self.reference_doctype in SALES_IMPORT_DOCTYPES and self.import_type == "Insert New Records" and not google_sheets_url and (import_file or self.import_file):
			task = _get_inline_import_task(self.name)
			current = task.import_file == (import_file or self.import_file)
			if not current and _inline_import_has_success(task):
				frappe.throw(_sales_import_retry_file_message())
			task.import_file = import_file or self.import_file
			if sales_batch.applies(task):
				options = frappe.parse_json(task.template_options or "{}") if current else {}
				if not options.get(sales_batch.BATCH):
					if current:
						task.check_permission("write")
						return preview_inline_import(task.name, task.import_file, task.import_type, task.mute_emails, task.submit_after_import)
					sales_batch.source_file(task)
					task.set_delimiters_flag()
					options["column_to_field_map"] = _source_column_map(task.reference_doctype, task.import_file, sales_insert=True, use_sniffer=task.use_csv_sniffer)
					task.template_options = json.dumps(options, ensure_ascii=False)
				plan = sales_batch.apply_approval(task, sales_batch.prepare(task))
				return _get_inline_import_preview(task, plan)
			if current and _inline_import_has_success(task) and task.status != "Success":
				task.check_permission("write")
				return preview_inline_import(task.name, task.import_file, task.import_type, task.mute_emails, task.submit_after_import)
		if not _has_inline_sales_plan(self) or not self.import_file:
			return super().get_preview_from_template(import_file, google_sheets_url)
		if (import_file and import_file != self.import_file) or google_sheets_url:
			frappe.throw(_sales_import_retry_file_message())
		return _get_inline_import_preview(self, _prepare_sales_import(self))

	def get_importer(self):
		sales_history.require_unarchived(self)
		if staging.state_of(self):
			return staging.importer(self)
		if sales_batch.applies(self) or _has_inline_sales_plan(self):
			return _SalesDocumentImporter(self.reference_doctype, data_import=self, use_sniffer=self.use_csv_sniffer)
		if self.reference_doctype == "Customer" and self.import_type == _frappe_importer.UPDATE:
			return import_pacing.pace_native_rows(_with_customer_alias_updates(super().get_importer()))
		if self.reference_doctype in FLAT_LEDGER_DOCTYPES:
			importer = _DocumentTemplateImporter(self.reference_doctype, data_import=self, use_sniffer=self.use_csv_sniffer)
			importer.import_file.apply_payment_template = self.reference_doctype == "Payment Entry"
			return import_pacing.pace_native_rows(importer)
		return import_pacing.pace_native_rows(super().get_importer())


def _is_calendar_date_format(date_format):
	return bool(date_format and "%d" in date_format and ("%Y" in date_format or "%y" in date_format))


def _sales_excel_serial_date(value, epoch):
	if isinstance(value, int | float) and not isinstance(value, bool) and value >= 1:
		try:
			return from_excel(value, epoch=epoch).date()
		except (OverflowError, ValueError):
			return None


def _get_sales_import_date(row, value, column):
	if isinstance(value, date):
		return value
	time_only = isinstance(value, time)
	if isinstance(value, str):
		value = value.strip()
		if _is_calendar_date_format(column.date_format):
			parsed = _original_row_get_date(row, value, column)
			if isinstance(parsed, date):
				return parsed
		inferred_format = guess_date_format(value)
		if _is_calendar_date_format(inferred_format):
			return datetime.strptime(value, inferred_format).date()
		time_only = bool(inferred_format)
	elif parsed := _sales_excel_serial_date(value, row.header.excel_epoch):
		return parsed

	row_number, col_number = row.row_number, column.column_number
	if time_only:
		message = _("Row {0}, column {1} contains only a time ({2}). Enter a full date (yyyy-mm-dd).").format(
			row_number, col_number, str(value),
		)
	else:
		message = _("Row {0}, column {1} has an invalid date. Enter a full date (yyyy-mm-dd).").format(
			row_number, col_number,
		)
	row.warnings.append(_sales_import_warning(message, row=row_number, col=col_number, field=df_as_json(column.df)))
	return None


def _get_date_with_excel_serial_support(self, value, column):
	if self.doctype in SALES_IMPORT_DOCTYPES and hasattr(self.header, "excel_epoch"):
		return _get_sales_import_date(self, value, column)
	if isinstance(value, (int, float)) and not isinstance(value, bool):
		value = (date(1899, 12, 30) + timedelta(days=float(value))).isoformat()
	return _original_row_get_date(self, value, column)


_DataImportRow.get_date = _get_date_with_excel_serial_support


MODULE_LABELS = {
	"Selling": "销售",
	"Buying": "采购",
	"Stock": "库存",
	"Accounts": "财务",
	"Projects": "项目",
	"Manufacturing": "生产",
	"Assets": "资产",
	"Contacts": "联系人",
}


def _contact_template_options(import_file, import_type, existing_options=None, *, use_sniffer=False):
	"""Map contact-like columns from a mixed business spreadsheet only."""
	options = frappe.parse_json(existing_options or "{}") if existing_options else {}
	if options.get("column_to_field_map"):
		return options
	from frappe.core.doctype.data_import.importer import ImportFile

	reader = ImportFile(
		doctype="Contact",
		file=import_file,
		template_options=frappe._dict(column_to_field_map=frappe._dict()),
		import_type=import_type, use_sniffer=use_sniffer,
	)
	rows = reader.raw_data or []
	headers = next((row for row in rows if any(str(value or "").strip() for value in row)), [])
	aliases = {
		"联系人": "first_name",
		"联系人姓名": "first_name",
		"姓名": "first_name",
		"FirstName": "first_name",
		"first_name": "first_name",
		"LastName": "last_name",
		"last_name": "last_name",
		"公司": "company_name",
		"公司名称": "company_name",
		"CompanyName": "company_name",
		"company_name": "company_name",
		"职务": "designation",
		"designation": "designation",
		"部门": "department",
		"department": "department",
		"状态": "status",
		"status": "status",
		"联系电话": "phone_nos.phone",
		"联系人电话": "phone_nos.phone",
		"电话": "phone_nos.phone",
		"手机": "phone_nos.phone",
		"手机号": "phone_nos.phone",
		"邮箱": "email_ids.email_id",
		"电子邮箱": "email_ids.email_id",
	}
	column_map = {}
	for index, header in enumerate(headers):
		key = re.sub(r"[\s　]+", "", str(header or "")).strip()
		column_map[str(index)] = aliases.get(key, "Don't Import")
	options["column_to_field_map"] = column_map
	return options


def _table_config():
	path = frappe.get_app_path("client_akivision", "config", "excel_import_tables.json")
	with open(path, encoding="utf-8") as handle:
		return json.load(handle)


IMPORT_HEADER_ALIASES = {
	"Customer": {"客户编号": "custom_customer_code", "客户名称": "customer_name", "联系人": "custom_excel_contact_name", "联系电话": "custom_excel_contact_phone", "地址": "custom_excel_address", "负责业务": "custom_responsible_business_name", "业务人员": "custom_responsible_sales_person"},
	"Supplier": {"供应商编号": "custom_supplier_code", "供应商名称": "supplier_name", "联系人": "supplier_primary_contact", "合作状态": "custom_cooperation_status", "供应商评级": "custom_supplier_rating", "账期天数": "custom_credit_days", "备注": "custom_supplier_remarks"},
	"SupplierReview": {"供应商名称":"supplier_name", "采购订单总数":"custom_review_total_orders", "按时到货订单数":"custom_review_on_time_orders", "到货及时率":"custom_review_on_time_rate", "延迟订单数":"custom_review_delayed_orders", "平均延迟天数":"custom_review_average_delay_days", "供应商评级":"custom_review_rating"},
	"Payment Terms Template": {"模式编号": "custom_mode_code", "收款模式名称": "template_name", "默认账期天数": "terms.credit_days"},
	"Project": {"项目编号": "custom_project_code", "项目名称": "project_name", "立项日期": "expected_start_date", "立项日期 (yyyy-mm-dd)": "expected_start_date", "预计结项日期": "expected_end_date", "预计结项日期 (yyyy-mm-dd)": "expected_end_date", "项目负责人": "custom_project_leader", "预算": "estimated_costing", "申请日期": "custom_application_date", "打样测试": "custom_product_attr_proofing", "改造品": "custom_product_attr_refurbished", "新产品": "custom_product_attr_new", "其他产品属性": "custom_product_attr_other", "取代客户现用产品": "custom_replaced_customer_product", "倍率": "custom_magnification", "WD": "custom_working_distance", "分辨率": "custom_resolution", "O/I距": "custom_oi_distance", "TV畸变": "custom_tv_distortion", "业务影响度": "custom_business_impact", "部门经理": "custom_department_manager"},
	"Item": {"产品分类": "custom_product_category", "产品类别": "custom_product_category", "产品名称": "custom_product_name", "对外产品名": "custom_product_name", "No": "item_group", "Product code": "item_code", "Product name": "item_name", "备注（曾用名）": "custom_remarks", "状态": "custom_product_status", "说 明": "description", "说明": "description"},
	"ItemLiveStock": {"物料编码":"item_code", "物料名称":"item_name", "版本":"custom_live_stock_version", "适用机种":"custom_live_stock_applicable_model", "类别":"custom_live_stock_category", "初期":"custom_live_stock_opening_qty", "总入库":"custom_live_stock_total_in_qty", "总出库":"custom_live_stock_total_out_qty", "实时库存":"custom_live_stock_qty", "新货位":"custom_live_stock_new_warehouse", "盘点日期":"custom_live_stock_count_date", "单价":"custom_live_stock_unit_price", "总值":"custom_live_stock_total_value", "备   注":"custom_live_stock_remarks", "备注":"custom_live_stock_remarks", "原库位":"custom_live_stock_old_warehouse"},
	"ItemSafetyStock": {"物料编码":"item_code", "物料名称":"item_name", "物料类型":"item_group", "最低安全库存":"reorder_levels.warehouse_reorder_level", "安全库存预警线":"reorder_levels.warehouse_reorder_level", "最高库存上限":"reorder_levels.custom_max_stock_limit", "备注":"custom_safety_stock_remarks"},
	"Timesheet": {"工单号":"time_logs.custom_work_order", "姓名":"employee", "部门":"department", "日期":"time_logs.custom_excel_date", "开始时间":"time_logs.from_time", "结束时间":"time_logs.to_time", "总工时":"time_logs.custom_excel_total_hours"},
	"Sales Order": {"年份":"custom_excel_year", "月份":"custom_excel_month", "客户代码":"custom_excel_customer_code", "客户名称": "customer", "日期": "transaction_date", "日期 (yyyy-mm-dd)": "transaction_date", "客户订单号": "po_no", "产品代码": "items.item_code", "产品 代码": "items.item_code", "型号":"items.custom_excel_model", "货物名称":"items.custom_excel_goods_name", "数量": "items.qty", "单位": "items.uom", "含税单价": "items.rate", "订单金额":"items.custom_excel_order_amount", "订单完成状态":"custom_excel_order_status", "订单完成标记":"custom_excel_completion_flag", "是否高新收入":"custom_is_high_tech_revenue", "业务员":"custom_excel_sales_person", "收款条件": "payment_terms_template", "帐期":"custom_excel_payment_days", "发票号":"custom_excel_invoice_no", "开票日期":"custom_excel_invoice_date", "备  注":"custom_remarks", "已收金额":"custom_excel_received_amount", "未收金额":"custom_excel_unreceived_amount", "对账周期":"custom_excel_reconcile_cycle", "约定收款日期":"custom_excel_agreed_payment_date", "交货日期":"items.delivery_date", "该型号累计送货量":"items.custom_excel_cumulative_delivery_qty", "型号是否完成":"items.custom_excel_model_completion", "整单全部型号完成":"custom_excel_full_completion", "未送货件数":"items.custom_excel_undelivered_qty"},
	"Purchase Order": {"分类":"custom_excel_category", "单号":"custom_excel_order_no", "订单日期":"transaction_date", "供应商":"supplier", "物料编码":"items.item_code", "物料名称":"items.custom_excel_item_name", "单位":"items.uom", "数量":"items.qty", "含税价":"items.rate", "含税金额":"items.custom_excel_amount", "税率":"items.custom_excel_tax_rate", "含税总额":"items.custom_excel_total_amount", "最新交期":"schedule_date", "机种":"items.custom_excel_model", "订单总数":"items.custom_excel_order_qty", "已交":"items.custom_excel_delivered_qty", "未交":"items.custom_excel_undelivered_qty", "备注":"custom_excel_remarks", "对帐数量":"items.custom_excel_reconciled_qty", "对账/开票状况":"custom_excel_reconciliation_status"},
	"Purchase Receipt": {
		"物料编码": "items.item_code",
		"物料名称": "items.custom_excel_item_name",
		"版本": "items.custom_excel_version",
		"适用机种": "items.custom_excel_applicable_model",
		"物料类别": "items.custom_excel_item_group",
		"入库数量": "items.qty",
		"库位": "items.warehouse",
		"入库日期": "posting_date",
		"入库日期 (yyyy-mm-dd)": "posting_date",
		"退货日期": "posting_date",
		"退货时间": "posting_time",
		"退货数量（负数）": "items.qty",
		"原采购送货单": "return_against",
		"入库类型": "custom_excel_receipt_type",
		"采购单号": "items.custom_excel_purchase_order",
		"送货单": "supplier_delivery_note",
		"供应商": "supplier",
		"镜片入库单/退料单": "custom_lens_receipt_no",
		"单价": "items.rate",
		"总价": "items.custom_excel_total_amount",
		"操作员": "custom_excel_operator",
		"对帐日期": "custom_reconciliation_date",
		"备注": "remarks",
	},
	"Delivery Note": {
		"年份": "custom_excel_year",
		"月份": "custom_excel_month",
		"客户": "custom_excel_customer_name",
		"客户\n代码": "custom_excel_customer_code",
		"客户代码": "custom_excel_customer_code",
		"客户 代码": "custom_excel_customer_code",
		"日期": "posting_date",
		"日期 (yyyy-mm-dd)": "posting_date",
		"业务员": "custom_excel_sales_person",
		"客户订单号": "po_no",
		"产品\n代码": "items.item_code",
		"产品 代码": "items.item_code",
		"产品代码": "items.item_code",
		"型号": "items.custom_excel_model",
		"单位": "items.custom_excel_unit",
		"数量": "items.qty",
		"含税单价": "items.rate",
		"订单金额": "items.custom_excel_order_amount",
		"送货单号": "custom_excel_delivery_no",
		"发票号": "custom_excel_invoice_no",
		"开票日期": "custom_excel_invoice_date",
		"订单状态": "custom_excel_order_status",
		"备  注": "custom_remarks",
		"备\u00a0注": "custom_remarks",
		"备注": "custom_remarks",
		"库位": "items.warehouse",
	},
	"Payment Entry": {"客户代码": "custom_excel_customer_code", "客户名称": "custom_excel_customer_name", "供应商名称": "party", "付款金额": "paid_amount", "收款金额": "received_amount", "已收金额": "received_amount", "总金额": "custom_excel_total_amount", "收款日期": "posting_date", "付款日期": "posting_date", "订单号": "custom_excel_order_no", "采购单号": "references.reference_name"},
	"Stock Entry": {
		"物料编码": "items.item_code", "物料名称": "items.custom_excel_item_name",
		"版本": "items.custom_excel_version", "适用机种": "items.custom_excel_applicable_model",
		"物料类别": "items.custom_excel_item_group", "出库数量": "items.qty",
		"应出库": "items.custom_excel_expected_qty", "出库日期": "posting_date",
		"出库单号": "custom_excel_outbound_no", "出库类型": "stock_entry_type",
		"库位": "items.s_warehouse", "单价": "items.basic_rate", "出库金额": "items.custom_excel_total_amount",
		"操作员": "custom_excel_operator", "机种": "custom_excel_model", "备注": "remarks",
		"出库类别": "custom_excel_issue_category", "说明": "custom_excel_explanation",
	},
	"Finished Goods Status": {"序列号\n(SN)": "serial_no", "序列号(SN)": "serial_no", "入库\n数量": "in_qty", "入库数量": "in_qty", "入库\n时间": "in_date", "入库时间": "in_date", "状态": "status", "子状态": "sub_status", "客  户": "customer", "客户": "customer", "客户\n联系人": "contact_person", "客户联系人": "contact_person", "联系方式": "phone", "借出/销售": "loan_or_sales_by", "借用/销售单号": "loan_or_sales_no", "借出/销售\n日期": "loan_or_sales_date", "借出/销售日期": "loan_or_sales_date", "工单号": "work_order_no", "库  位": "warehouse", "库位": "warehouse", "备  注": "remarks", "备注": "remarks"},
	"Asset": {
		"固定资产编号": "custom_asset_code",
		"固定资产名称": "asset_name",
		"规格型号": "custom_asset_specification",
		"序列号": "custom_asset_serial_no",
		"入帐日期": "purchase_date",
		"入账日期": "purchase_date",
		"折旧年限": "custom_asset_depreciation_years",
		"原值": "net_purchase_amount",
		"使用部门": "custom_asset_department",
		"保管人": "custom_asset_custodian",
		"每月折旧金额": "custom_asset_monthly_depreciation",
		"状态": "custom_asset_status",
		"备注": "custom_asset_remarks",
	},
}

# Excel source values are translated at the import boundary. Core DocType
# validation still receives the canonical Select/Link values.
IMPORT_VALUE_ALIASES = {
	"Project": {},
	"Item": {
		"custom_product_status": {"开发": "Development", "已打样": "Sampled", "已量产": "Mass Produced"},
	},
	"Sample Loan Out": {
		"status": {"已归还": "Returned", "借出中": "Loaned", "转销售": "Converted to Sales"},
	},
}


def _check_sales_import_sheet(rows):
	nonempty = (row for row in rows or () if any(value is not None and str(value).strip() for value in row))
	if next(nonempty, None) is None:
		frappe.throw(_("The import sheet is empty. Add data or open the sheet that contains the data, save the file and upload it again."))
	if next(nonempty, None) is None:
		frappe.throw(_("The import sheet has a header but no data rows. Enter at least one row and upload the file again."))


def legacy_column_aliases(doctype, filename=""):
	alias_key = doctype
	if doctype == "Item" and "实时库存" in filename:
		alias_key = "ItemLiveStock"
	elif doctype == "Item" and "安全库存" in filename:
		alias_key = "ItemSafetyStock"
	elif doctype == "Supplier" and "供应商回顾" in filename:
		alias_key = "SupplierReview"
	aliases = IMPORT_HEADER_ALIASES.get(alias_key, {})
	if doctype in sample_loan_excel.DOCTYPES:
		return {**aliases, **sample_loan_excel.NUMBER_COLUMNS}
	if doctype == "Sales Order":
		return {
			**aliases, "订单类型": "order_type", "物料编码": "items.item_code", "产品\n代码": "items.item_code",
			# In older templates the unqualified model column belonged to the imported value.
			"型号 (明细)": "items.custom_excel_model", "型号 (Items)": "items.custom_excel_model",
			**SALES_ORDER_SOURCE_HEADERS,
		}
	return aliases


def _source_column_map(doctype, import_file, *, sales_insert=False, use_sniffer=False):
	try:
		file_doc = frappe.get_doc("File", {"file_url": import_file})
		content = file_doc.get_content()
	except (frappe.DoesNotExistError, FileNotFoundError):
		frappe.throw(_("The import attachment could not be found. Upload the file again."))
	extension = (file_doc.get_extension()[1] or "").lower().lstrip(".")
	if sales_insert and extension == "xlsx":
		try:
			with closing(load_workbook(BytesIO(content), read_only=True, data_only=True)) as book:
				rows = (book.worksheets[0] if book.properties.category == sales_batch.CORRECTION else book.active).values
				headers = next((row for row in rows if any(_excel_text(cell) for cell in row)), None)
				_check_sales_import_sheet([headers or (), next((row for row in rows if any(_excel_text(cell) for cell in row)), ())])
				mapping = map_import_headers(doctype, headers, file_doc.file_name or "", sales_insert=True)
				mapping.update(sales_batch.correction_mapping(book.properties, doctype, headers))
				return mapping
		except BadZipFile:
			read_xlsx_file_from_attached_file(fcontent=content, read_only=True)
	elif extension == "xlsx":
		rows = read_xlsx_file_from_attached_file(fcontent=content, read_only=True)
	elif extension == "xls":
		rows = read_xls_file_from_attached_file(content)
	elif extension == "csv":
		rows = read_csv_content(content, use_sniffer=use_sniffer)
	else:
		return {}
	if doctype in SALES_IMPORT_DOCTYPES:
		_check_sales_import_sheet(rows)
	headers = next((list(row) for row in rows or () if any(str(value or "").strip() for value in row)), [])
	return map_import_headers(doctype, headers, file_doc.file_name or "", sales_insert=sales_insert)


def _readable_import_file(url):
	try:
		file = frappe.get_doc("File", {"file_url": url})
	except frappe.DoesNotExistError:
		frappe.throw(_("The import attachment could not be found. Upload the file again."))
	file.check_permission("read")
	return file


def map_import_headers(doctype, headers, filename="", *, sales_insert=False):
	# The product workbook contains two identical "Product name" headers. In
	# that workbook the first column is the item group and the third is item
	# name; positional mapping prevents the duplicate-column guard from
	# dropping the actual item name.
	if doctype == "Item" and len(headers) >= 6 and headers[:3] == ["Product name", "Product code", "Product name"]:
		return {
			"0": "item_group",
			"1": "item_code",
			"2": "item_name",
			"3": "custom_remarks",
			"4": "custom_product_status",
			"5": "description",
		}
	aliases = legacy_column_aliases(doctype, filename)
	fields = build_fields_dict_for_column_matching(doctype)
	header_keys = {str(header or "").strip() for header in headers}
	mapped = {}
	customer_aliases = {}
	for index, header in enumerate(headers):
		key = str(header or "").strip()
		fieldname = column_fieldname(match_column_header(fields, key))
		if sales_insert and doctype in SALES_IMPORT_DOCTYPES and key in {"物料名称", "物料名称（明细）", "物料名称 (明细)", "物料名称(明细)"}:
			mapped[str(index)] = "items.item_name"
		elif sales_insert and doctype in SALES_IMPORT_DOCTYPES and key in {"产品代码（明细）", "产品代码 (明细)", "产品代码(明细)"}:
			mapped[str(index)] = "items.item_code"
		elif (doctype == "Sales Order" or (sales_insert and doctype == "Delivery Note")) and _is_model_header(key, sales_insert):
			mapped[str(index)] = "Don't Import"
		elif fieldname and fieldname in (key, qualified_column_fieldname(key)):
			mapped[str(index)] = fieldname
		elif doctype == "Asset" and re.sub(r"[\s\u3000\n]+", "", key).startswith("国标分类编号"):
			mapped[str(index)] = "custom_national_asset_classification_code"
		elif doctype == "Asset" and key == "规格型号" and "custom_asset_specification" in header_keys:
			# The old template used the descriptive heading for the Item link
			# and printed the specification fieldname as the second heading.
			mapped[str(index)] = "item_code"
		elif doctype == "Sales Order" and key == "交货日期" and any(
			column_fieldname(fields.get(other)) == "items.delivery_date" and other != key for other in header_keys
		):
			mapped[str(index)] = "delivery_date"
		elif doctype == "Delivery Note" and key == "客户" and fieldname == "customer":
			mapped[str(index)] = "customer"
		elif key in aliases and (not fieldname or aliases[key] in fields):
			mapped[str(index)] = aliases[key]
		elif sales_insert and doctype == "Sales Order" and (target := CUSTOMER_ORDER_ALIASES.get(_customer_header(key))):
			mapped[str(index)] = target
			customer_aliases[str(index)] = target
		elif fieldname:
			mapped[str(index)] = fieldname
	# Never resolve ambiguous aliases by position. Keep all prices mapped so
	# sales_document_batch can compare each row and reject conflicting orders.
	if customer_aliases:
		counts = Counter(mapped.values())
		for column, target in customer_aliases.items():
			if counts[target] > 1 and target != "items.rate":
				mapped[column] = "Don't Import"
	return mapped


def _apply_import_value_aliases(doctype, doc):
	"""Translate source-only labels before standard DocType validation."""
	if not doc:
		return doc
	for fieldname, aliases in IMPORT_VALUE_ALIASES.get(doctype, {}).items():
		if doc.get(fieldname) in aliases:
			doc[fieldname] = aliases[doc[fieldname]]
	for child in doc.values():
		if isinstance(child, list):
			for row in child:
				if isinstance(row, dict):
					_apply_import_value_aliases(doctype, row)
	return doc


def _filter_source_alias_warnings(doctype, preview, import_type=None):
	if not preview:
		return preview
	if doctype not in IMPORT_VALUE_ALIASES:
		if import_type == _frappe_importer.UPDATE:
			return preview
		if doctype == "Finished Goods Status" and preview:
			# FGS import normalizes source-only statuses, serials, links and warehouses in _normalize_import_doc.
			preview.warnings = [{"type": "info", "message": _( "成品状态导入将自动补建序列号/物料，未知状态、联系人和库位按导入规则处理。" )}]
		# These source values are intentionally normalized by the importer.
		if doctype in ("Sales Order", "Purchase Order", "Purchase Receipt", "Delivery Note", "Payment Entry", "Stock Entry", "Sample Loan Out", "Sample Loan In"):
			kept = []
			for warning in preview.get("warnings", []):
				if doctype in SALES_IMPORT_DOCTYPES and warning.get("code") == "sales_import_input":
					kept.append(warning)
					continue
				message = str(warning.get("message") or "")
				if any(label in message for label in ("Warehouse", "Stock Entry Type", "Work Order", "UOM", "Payment Terms Template")):
					continue
				if doctype in ("Sales Order", "Delivery Note") and "Customer" in message:
					continue
				if doctype == "Purchase Receipt" and "Supplier" in message:
					continue
				if doctype == "Payment Entry" and "货款" in message:
					continue
				if doctype == "Sample Loan Out" and any(label in message for label in ("User", "以下值无效", "借样形式")):
					continue
				kept.append(warning)
			preview.warnings = kept
		return preview
	status_columns = {}
	for column in preview.get("columns", []):
		fieldname = (column.get("df") or {}).get("fieldname") if isinstance(column.get("df"), dict) else None
		if fieldname:
			status_columns[column.get("index")] = fieldname
			status_columns[column.get("column_number")] = fieldname
	kept = []
	translated = False
	defaulted_group = False
	for warning in preview.get("warnings", []):
		if warning.get("code") == "sample_number_format":
			kept.append(warning)
			continue
		message = str(warning.get("message") or "")
		fieldname = status_columns.get(warning.get("col", -1))
		if fieldname in IMPORT_VALUE_ALIASES[doctype] or (doctype == "Item" and "以下值无效" in message and any(value in message for value in IMPORT_VALUE_ALIASES[doctype]["custom_product_status"])):
			translated = True
			continue
		if import_type != _frappe_importer.UPDATE and doctype == "Item" and ("Item Group" in message or "物料组" in message):
			defaulted_group = True
			continue
		if import_type != _frappe_importer.UPDATE and doctype == "Project" and "User" in message:
			kept.append({"type": "info", "message": _("Excel 中不存在的项目负责人将暂用 Administrator，导入后可人工修改。")})
			continue
		kept.append(warning)
	if translated:
		kept.append({"type": "info", "message": _("Excel 产品状态将按列表导入规则转换为系统枚举值。")})
	if defaulted_group:
		kept.append({"type": "info", "message": _("Excel 中不存在的物料组将使用系统默认物料组，导入后可人工修改。")})
	preview.warnings = kept
	return preview


def _prepare_standard_import_options(doctype, import_file):
	return json.dumps({"column_to_field_map": _source_column_map(doctype, import_file)}, ensure_ascii=False)


def _first_existing(doctype, filters=None):
	return frappe.db.get_value(doctype, filters or {}, "name", order_by="modified desc")


def _default_warehouse(company=None):
	filters = {"is_group": 0}
	if company and frappe.db.has_column("Warehouse", "company"):
		filters["company"] = company
	return _first_existing("Warehouse", filters)


def _resolve_reference(doctype, value):
	"""Resolve Excel business codes to Frappe names without changing source values."""
	if not value or frappe.db.exists(doctype, value):
		return value
	if doctype == "Customer" and (name := temporary_customer.original_number_match(value)):
		return name
	code_fields = {"Customer": "custom_customer_code", "Supplier": "custom_supplier_code"}
	fieldname = code_fields.get(doctype)
	return frappe.db.get_value(doctype, {fieldname: value}, "name") if fieldname else value


def _normalize_import_doc(doctype, doc, filename="", *, resolve_sales_warehouses=True):
	"""Apply safe defaults and code-to-Link resolution after Excel parsing."""
	if not doc:
		return doc
	_apply_import_value_aliases(doctype, doc)
	if doctype == "Supplier":
		doc.supplier_type = doc.get("supplier_type") or "Company"
		doc.supplier_group = doc.get("supplier_group") or _first_existing("Supplier Group")
	if doctype == "Item":
		item_group = doc.get("item_group")
		if not item_group or not frappe.db.exists("Item Group", item_group):
			if item_group and not doc.get("custom_remarks"):
				doc.custom_remarks = f"Excel产品分类：{item_group}"
			doc.item_group = _first_existing("Item Group", {"is_group": 0}) or _first_existing("Item Group")
		doc.stock_uom = doc.get("stock_uom") or _first_existing("UOM") or "Nos"
		if "实时库存" in (filename or ""):
			doc.item_name = doc.get("item_name") or doc.get("item_code")
			doc.item_group = doc.get("item_group") or _first_existing("Item Group", {"is_group": 0}) or _first_existing("Item Group")
	if doctype == "Project":
		leader = doc.get("custom_project_leader")
		if not leader or not frappe.db.exists("User", leader):
			doc.custom_project_leader = "Administrator"
	if doctype == "Sales Order":
		# Sales Order validation requires a delivery date for every item.  The
		# workbook's delivery-date column is optional, so use the order date as
		# a deterministic fallback while retaining the source values in custom fields.
		order_date = doc.get("transaction_date")
		default_warehouse = None
		if resolve_sales_warehouses:
			default_warehouse = _first_existing("Warehouse", {"is_group": 0, "company": doc.get("company"), "warehouse_name": ["not like", "%样品%"]}) or _first_existing("Warehouse", {"company": doc.get("company")})
		for item in doc.get("items") or []:
			if not item.get("delivery_date"):
				item["delivery_date"] = doc.get("delivery_date") or order_date
			if not item.get("warehouse") and default_warehouse:
				item["warehouse"] = default_warehouse
	if doctype == "Asset":
		# The source workbook is an asset register, not an ERPNext purchase
		# receipt. Keep every source value while supplying the standard links
		# required by Asset so historical rows can be imported safely.
		asset_code = doc.get("custom_asset_code")
		asset_name = doc.get("asset_name") or asset_code or "未命名资产"
		specification = doc.get("custom_asset_specification")
		item_code = doc.get("item_code")
		if not item_code or not frappe.db.exists("Item", item_code):
			item_code = frappe.db.get_value("Item", {"item_name": specification or asset_name}, "name")
		if not item_code:
			item_code = f"FA-{asset_code}" if asset_code else f"FA-{frappe.generate_hash(length=10)}"
		asset_category = doc.get("asset_category") or _first_existing("Asset Category")
		if not frappe.db.exists("Item", item_code):
			access_policy.require_item_maintenance()
			item_group = _first_existing("Item Group", {"is_group": 0}) or _first_existing("Item Group")
			uom = _first_existing("UOM") or "Nos"
			frappe.get_doc({
				"doctype": "Item",
				"item_code": item_code,
				"item_name": specification or asset_name,
				"item_group": item_group,
				"stock_uom": uom,
				"is_stock_item": 0,
				"is_fixed_asset": 1,
				"asset_category": asset_category,
			}).insert()
		doc.item_code = item_code
		if frappe.db.has_column("Item", "is_fixed_asset") and not frappe.db.get_value("Item", item_code, "is_fixed_asset"):
			access_policy.require_item_maintenance()
			frappe.has_permission("Item", "write", doc=item_code, throw=True)
			frappe.db.set_value("Item", item_code, "is_fixed_asset", 1)
		doc.asset_name = asset_name
		doc.company = doc.get("company") or _first_existing("Company")
		doc.asset_category = asset_category
		if frappe.db.has_column("Item", "asset_category") and not frappe.db.get_value("Item", item_code, "asset_category"):
			access_policy.require_item_maintenance()
			frappe.has_permission("Item", "write", doc=item_code, throw=True)
			frappe.db.set_value("Item", item_code, "asset_category", asset_category)
		doc.location = doc.get("location") or _first_existing("Location")
		if not doc.location:
			doc.location = "默认位置"
			if not frappe.db.exists("Location", doc.location):
				frappe.get_doc({"doctype": "Location", "location_name": doc.location, "is_group": 0}).insert(ignore_permissions=True)
		doc.asset_quantity = doc.get("asset_quantity") or 1
		doc.calculate_depreciation = cint(doc.get("calculate_depreciation"))
		if not doc.get("available_for_use_date") and doc.get("purchase_date"):
			doc.available_for_use_date = doc.get("purchase_date")
		# Preserve the human-entered names even when the corresponding master
		# data does not exist yet; use a Link only when it resolves cleanly.
		department = doc.get("custom_asset_department")
		if department and frappe.db.exists("Department", department):
			doc.department = department
		custodian = doc.get("custom_asset_custodian")
		if custodian and frappe.db.exists("Employee", custodian):
			doc.custodian = custodian
		years = cint(doc.get("custom_asset_depreciation_years"))
		if years and not doc.get("total_number_of_depreciations"):
			doc.total_number_of_depreciations = years * 12
			doc.frequency_of_depreciation = doc.get("frequency_of_depreciation") or 1
	if doctype == "Payment Terms Template":
		for term in doc.get("terms") or []:
			if not term.get("payment_term"):
				term.payment_term = _ensure_payment_term(doc.get("template_name"), term.get("credit_days") or 0)
			term.invoice_portion = term.get("invoice_portion") or 100
			term.due_date_based_on = term.get("due_date_based_on") or "Day(s) after invoice date"
			term.credit_days = term.get("credit_days") if term.get("credit_days") is not None else 0
	if doctype in ("Sales Order", "Delivery Note"):
		if doctype == "Sales Order" and doc.get("customer"):
			doc.customer = _resolve_reference("Customer", doc.customer)
		for item in doc.get("items") or []:
			if not item.get("uom") and item.get("item_code"):
				item.uom = frappe.get_cached_value("Item", item.item_code, "stock_uom")
			if resolve_sales_warehouses:
				item.warehouse = item.get("warehouse") or _default_warehouse(doc.get("company"))
				if item.get("warehouse") and not frappe.db.exists("Warehouse", item.warehouse):
					item.warehouse = _default_warehouse()
		if doctype == "Sales Order" and doc.get("payment_terms_template") and not frappe.db.exists("Payment Terms Template", doc.payment_terms_template):
			doc.payment_terms_template = _first_existing("Payment Terms Template")
	if doctype == "Purchase Order":
		if doc.get("supplier"):
			doc.supplier = _resolve_reference("Supplier", doc.supplier)
		for item in doc.get("items") or []:
			item.uom = item.get("uom") or "Nos"
			if item.get("item_code") and not frappe.db.exists("Item", item.item_code):
				item.item_code = frappe.db.get_value("Item", {"item_name": item.item_code}, "name")
			if item.get("schedule_date") and not isinstance(item.schedule_date, (date, datetime)):
				item.schedule_date = _excel_date(item.schedule_date)
		if not doc.get("schedule_date"):
			doc.schedule_date = doc.get("transaction_date") or date.today()
	if doctype == "Purchase Receipt":
		if doc.get("supplier"):
			doc.supplier = _resolve_reference("Supplier", doc.supplier)
		for item in doc.get("items") or []:
			item.uom = item.get("uom") or "Nos"
	if doctype == "Payment Entry":
		is_purchase_payment = "采购付款" in (filename or "")
		doc.payment_type = doc.get("payment_type") or ("Pay" if is_purchase_payment else "Receive")
		if doc.payment_type == "货款":
			doc.payment_type = "Pay"
		doc.party_type = doc.get("party_type") or ("Supplier" if is_purchase_payment else "Customer")
		party = doc.get("party")
		if not party and doc.party_type == "Customer":
			party = doc.get("custom_excel_customer_code") or doc.get("custom_excel_customer_name")
		if party:
			doc.party = _resolve_reference(doc.party_type, party)
		company = doc.get("company") or _first_existing("Company")
		doc.company = doc.get("company") or company
		if company:
			if doc.payment_type == "Receive":
				doc.paid_from = doc.get("paid_from") or frappe.db.get_value("Company", company, "default_receivable_account")
				doc.paid_to = doc.get("paid_to") or frappe.db.get_value("Company", company, "default_cash_account")
			else:
				doc.paid_from = doc.get("paid_from") or frappe.db.get_value("Company", company, "default_cash_account")
				doc.paid_to = doc.get("paid_to") or frappe.db.get_value("Company", company, "default_payable_account")
	if doctype == "Stock Entry":
		doc.stock_entry_type = doc.get("stock_entry_type") or "Material Issue"
		for item in doc.get("items") or []:
			item.uom = item.get("uom") or "Nos"
			for warehouse_field in ("s_warehouse", "t_warehouse"):
				warehouse = item.get(warehouse_field)
				if warehouse and not frappe.db.exists("Warehouse", warehouse):
					item[warehouse_field] = _default_warehouse()
	if doctype == "Finished Goods Status":
		item_code = doc.get("item_code")
		if not item_code:
			frappe.throw(_("Item Code is required."))
		if not frappe.db.exists("Item", item_code):
			access_policy.require_item_maintenance()
			group = _first_existing("Item Group", {"is_group": 0}) or _first_existing("Item Group")
			uom = frappe.db.get_value("UOM", "Nos", "name") or _first_existing("UOM")
			frappe.get_doc({"doctype": "Item", "item_code": item_code, "item_name": item_code, "item_group": group, "stock_uom": uom, "is_stock_item": 1}).insert()
		doc.item_code = item_code
		doc.warehouse = doc.get("warehouse") if doc.get("warehouse") and frappe.db.exists("Warehouse", doc.get("warehouse")) else _default_warehouse()
		if not doc.get("serial_no"):
			doc.serial_no = f"FGS-ERP-{frappe.generate_hash(length=8)}"
		if not frappe.db.exists("Serial No", doc.serial_no):
			frappe.get_doc({"doctype": "Serial No", "serial_no": doc.serial_no, "item_code": item_code}).insert(ignore_permissions=True)
		if doc.get("status") not in ("借出样品", "样品", "销售品"):
			doc.status = "销售品"
		if doc.get("sub_status") not in ("已借出", "for-sample", "已销售", "转销售", "旧款"):
			doc.sub_status = None
		if doc.get("customer") and doc.get("contact_person") and frappe.db.exists("Customer", doc.customer):
			contact = frappe.db.get_value("Contact", {"first_name": doc.contact_person}, "name")
			if not contact:
				contact_doc = frappe.get_doc({"doctype": "Contact", "first_name": doc.contact_person, "mobile_no": doc.get("phone"), "links": [{"link_doctype": "Customer", "link_name": doc.customer}]})
				contact_doc.insert(ignore_permissions=True)
			elif not frappe.db.exists("Dynamic Link", {"parenttype": "Contact", "parent": contact, "link_doctype": "Customer", "link_name": doc.customer}):
				frappe.get_doc("Contact", contact).append("links", {"link_doctype": "Customer", "link_name": doc.customer}).save(ignore_permissions=True)
	if doctype == "Sample Loan Out":
		status_map = {"已归还": "Returned", "借出中": "Loaned", "转销售": "Converted to Sales"}
		doc.status = status_map.get(doc.get("status"), doc.get("status") or "Draft")
		for row in doc.get("items") or []:
			row.status = {"已归还": "已归还", "借出中": "借出中", "转销售": "已转销售"}.get(row.get("status"), row.get("status") or "借出中")
			if row.get("loan_form") not in ("书面合同", "口头协议", "免费试用", "付费借用"):
				row.loan_form = None
	return doc


def _normalize_import_payloads(doctype, payloads, filename="", import_type=None, *, resolve_sales_warehouses=True):
	party = {"Sales Order": "Customer", "Purchase Order": "Supplier", "Purchase Receipt": "Supplier"}.get(doctype)
	for payload in payloads:
		if import_type == _frappe_importer.UPDATE:
			_apply_import_value_aliases(doctype, payload.doc)
			if party and payload.doc and (value := payload.doc.get(party.lower())):
				payload.doc[party.lower()] = _resolve_reference(party, value) or value
		else:
			payload.doc = _normalize_import_doc(doctype, payload.doc, filename, resolve_sales_warehouses=resolve_sales_warehouses)
	return payloads


def _raw_excel_matrix(import_file, *, sample_ledger=False, use_sniffer=False):
	"""Read the source matrix without converting duplicate headers to a dict."""
	file_doc = _readable_import_file(import_file)
	content = file_doc.get_content()
	return _excel_matrix(file_doc, content, sample_ledger=sample_ledger, use_sniffer=use_sniffer)


def _excel_matrix(file_doc, content, *, sample_ledger=False, use_sniffer=False):
	extension = (file_doc.get_extension()[1] or "").lower().lstrip(".")
	if sample_ledger and extension in ("xls", "xlsx"):
		return sample_loan_excel.ledger_rows(content, extension)
	if extension == "xlsx":
		return read_xlsx_file_from_attached_file(fcontent=content, read_only=True)
	if extension == "xls":
		return read_xls_file_from_attached_file(content)
	if extension == "csv":
		return read_csv_content(content, use_sniffer=use_sniffer)
	return []


def _apply_item_source_values(payloads, import_file, *, use_sniffer=False):
	"""Restore positional Item columns before standard validation."""
	if "实时库存" in (import_file or ""):
		return payloads
	rows = _raw_excel_matrix(import_file, use_sniffer=use_sniffer)
	if not rows:
		return payloads
	header_index = next((index for index, row in enumerate(rows) if any(str(value or "").strip() for value in row)), None)
	if header_index is None:
		return payloads
	headers = [str(value or "").strip() for value in rows[header_index]]
	if len(headers) < 6 or headers[:3] != ["Product name", "Product code", "Product name"]:
		return payloads
	values_by_row = {
		index + 1: list(row)
		for index, row in enumerate(rows[header_index + 1:], start=header_index + 1)
		if any(str(value or "").strip() for value in row)
	}
	for payload in payloads:
		if not payload.rows:
			continue
		values = values_by_row.get(payload.rows[0].row_number)
		if not values:
			continue
		get_value = lambda position: (str(values[position]).strip() if position < len(values) and values[position] not in (None, "") else None)
		payload.doc.item_group = get_value(0)
		payload.doc.item_code = get_value(1)
		payload.doc.item_name = get_value(2)
		payload.doc.custom_remarks = get_value(3)
		payload.doc.custom_product_status = get_value(4)
		payload.doc.description = get_value(5)
	return payloads


def _legacy_workbook(doc):
	file_doc = _readable_import_file(doc.import_file)
	content = file_doc.get_content()
	digest = legacy_ledger.file_digest(content)
	matrix = _excel_matrix(file_doc, content, use_sniffer=doc.use_csv_sniffer)
	# Frappe's attachment hash preserves the original bytes of non-UTF-8 CSV files.
	source_hash = (file_doc.content_hash or get_content_hash(content)) if doc.reference_doctype == "Purchase Receipt" else None
	return digest, legacy_ledger.numbered_rows(matrix), source_hash


def _row_value(row, *names):
	for name in names:
		value = row.get(name)
		if value not in (None, ""):
			return value
	return None


def _excel_text(value):
	"""Keep source values readable without turning empty cells into strings."""
	if value in (None, ""):
		return None
	if isinstance(value, float) and value.is_integer():
		return str(int(value))
	return str(value).strip()


class _CollatedItemInput(Cast):
	def __init__(self, value, character_set, collation):
		super().__init__(value, f"CHAR CHARACTER SET {character_set}")
		self.collation = collation

	def get_function_sql(self, **kwargs):
		return f"{super().get_function_sql(**kwargs)} COLLATE {self.collation}"


@request_cache
def _sales_item_column_collations():
	# The MySQL client can assign a different collation to derived columns than the Item columns use.
	return {
		field: (charset, collation)
		for field, charset, collation in frappe.db.sql("""
			select column_name, character_set_name, collation_name
			from information_schema.columns
			where table_schema = database() and table_name = 'tabItem'
			and column_name in ('name', 'item_code', 'item_name', 'custom_internal_model')
		""")
		if all(value and re.fullmatch(r"[A-Za-z0-9_]+", value) for value in (charset, collation))
	}


def _find_sales_import_items(values, fieldname, *, for_update, finished_model=False):
	"""Associate candidates with each input using the Item column's comparison rules."""
	if not values:
		return {}
	item = frappe.qb.DocType("Item")
	db_type = frappe.db.db_type
	postgres = db_type == "postgres"
	cast_type = "TEXT" if postgres else "CHAR"
	collation = _sales_item_column_collations().get(fieldname) if db_type == "mariadb" else None
	lookup = _trimmed_model(item[fieldname]) if finished_model else item[fieldname]
	matches = defaultdict(list)
	for batch in create_batch(values, 500):
		sources = [
			frappe.qb.select((_CollatedItemInput(value, *collation) if collation else Cast(value, cast_type)).as_("lookup_value"))
			for value in batch
		]
		inputs = sources[0]
		for source in sources[1:]:
			inputs = inputs.union_all(source)
		inputs = inputs.as_("import_values")
		query = (
			frappe.qb.from_(inputs).join(item).on(lookup == inputs.lookup_value)
			.select(inputs.lookup_value, item.name, item.disabled, item.item_group, item.item_name, item.stock_uom)
		)
		if finished_model:
			query = query.where((item.item_group == FINISHED_GOODS_ITEM_GROUP) & (item.disabled == 0))
		if for_update:
			lock_tables = (item.get_table_name(),) if postgres else ()
			query = query.orderby(item.name).for_update(of=lock_tables)
		for match in query.run(as_dict=True):
			matches[match.lookup_value].append(match)
	return matches


def _resolve_sales_import_item_codes(values, *, unmatched=None, for_update=False):
	"""Resolve IDs before aliases, keeping matched but unusable values out of model lookup."""
	remaining = list(values)
	resolved = {}
	aliases = {}
	for fieldname in ("name", "item_code", "item_name"):
		matches = _find_sales_import_items(remaining, fieldname, for_update=for_update)
		for value, candidates in matches.items():
			if len(candidates) != 1:
				continue
			item = candidates[0]
			if fieldname == "name":
				resolved[value] = item.name
			elif not item.disabled:
				aliases[value] = item.name
		remaining = [value for value in remaining if value not in matches]
	if unmatched is not None:
		unmatched.update(remaining)
	if aliases and frappe.has_permission("Item", "read"):
		readable = set(frappe.get_list(
			"Item", filters={"name": ["in", sorted(set(aliases.values()))]}, pluck="name", limit_page_length=0,
		))
		resolved.update({value: name for value, name in aliases.items() if name in readable})
	return resolved


def _sales_import_warning(message, **location):
	return {"type": "warning", "code": "sales_import_input", "message": message, **location}


def _trimmed_model(lookup):
	# Match the whitespace removed from Excel cells before counting candidates.
	spaces = "\t-\r\x1c- \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000"
	pattern = f"^[{spaces}]+|[{spaces}]+$"
	flags = ("g",) if frappe.db.db_type == "postgres" else ()
	return Function("REGEXP_REPLACE", lookup, pattern, "", *flags)


def _resolve_finished_goods(values, fieldname, *, for_update=False):
	if not values or not frappe.has_permission("Item", "read"):
		return {}
	db_type = frappe.db.db_type
	key = str.lower if db_type == "mariadb" else str
	item = frappe.qb.DocType("Item")
	lookup = item[fieldname]
	if fieldname == "custom_internal_model":
		lookup = _trimmed_model(lookup)
	resolved = {}
	for batch in create_batch(sorted(values), 500):
		query = (
			frappe.qb.from_(item).select(item.name, lookup.as_("lookup_value"))
			.where((item.item_group == FINISHED_GOODS_ITEM_GROUP) & (item.disabled == 0) & lookup.isin(batch))
		)
		if for_update:
			query = query.orderby(item.name).for_update()
		by_value = defaultdict(list)
		for match in query.run(as_dict=True):
			by_value[key(match.lookup_value.strip())].append(match.name)
		# An internal model must identify one finished good before applying read scope.
		matches = {
			value: candidates[0]
			for value in batch if len(candidates := by_value.get(key(value), ())) == 1
		}
		if matches:
			codes = sorted(set(matches.values()))
			if for_update:
				readable = {record.name for record in _lock_import_finished_goods(codes)}
			else:
				readable = set(frappe.get_list("Item", filters={"name": ["in", codes]}, pluck="name", limit_page_length=0))
			resolved.update({value: name for value, name in matches.items() if name in readable})
	return resolved


def _is_model_header(title, sales_insert=False):
	key = str(title or "").strip().lower()
	if sales_insert:
		key = re.sub(r"\s*[(（](?:明细|items|sales order item|delivery note item)[)）]$", "", key).strip()
		if _customer_header(key) in {"内部机型", "内部机种", "内部型号", "internalmodel"}:
			return True
	return key in SALES_ORDER_INTERNAL_MODEL_HEADERS


def _sales_order_model_columns(import_file, *, sales_insert=False):
	columns = [
		column for column in import_file.columns
		if _is_model_header(column.header_title, sales_insert)
	]
	for column in columns:
		# The header identifies a lookup input. Older tasks may map it to an order field.
		column.skip_import = True
		column.warnings.clear()
	return columns


def _existing_sales_order_item_codes(importer, detail_columns):
	id_field = _frappe_importer.get_id_field("Sales Order Item").fieldname
	id_column = next((column for column in detail_columns if column.df.fieldname == id_field), None)
	if not id_column:
		return {}, None
	ids = {_excel_text(row.get(id_column.index)) for row in importer.import_file.data}
	ids.discard(None)
	ids.discard("")
	existing = {}
	for batch in create_batch(sorted(ids), 500):
		existing.update({
			item.name: item.item_code for item in frappe.get_all(
				"Sales Order Item", filters={"name": ["in", batch]}, fields=["name", "item_code"],
			)
		})
	return existing, id_column


def _normalize_sales_import_items(importer, model_columns):
	import_file = importer.import_file
	item_doctype = frappe.get_meta(importer.doctype).get_field("items").options
	item_indexes = import_file.header.get_column_indexes(item_doctype)
	detail_columns = import_file.header.get_columns(item_indexes)
	item_columns = [
		column for column in detail_columns
		if column.df.fieldname == "item_code" and column.df.options == "Item"
	]
	is_order = importer.doctype == "Sales Order"
	if len(model_columns) > 1:
		import_file.warnings.append(_sales_import_warning(_("Use only one internal model column in the Sales Order file.")))
		return
	model_column = model_columns[0] if model_columns else None
	inserting = importer.import_type == "Insert New Records"
	if len(item_columns) > 1 or (inserting and not item_columns and not model_column):
		message = (
			_("Use an Internal Model column or map a single Item Code (Items) column before importing Sales Orders.")
			if is_order else _("Map exactly one column to Item Code (Items) before importing sales documents.")
		)
		import_file.warnings.append(_sales_import_warning(message))
		return
	if not item_columns and not model_column:
		return

	if item_columns:
		column = item_columns[0]
	else:
		# A model-only workbook still needs the resolved Item link in the preview and payload.
		column = _frappe_importer.Column(
			len(import_file.columns), _("Resolved Item Code"), importer.doctype, [], "items.item_code",
		)
		import_file.columns.append(column)
		import_file.derived_item_code_column = column
		item_table = (item_doctype, column.df.child_table_df)
		if item_table not in import_file.header.doctypes:
			import_file.header.doctypes.append(item_table)
		for row in import_file.data:
			row.data.append(None)

	source_values = [
		(row, _excel_text(row.get(model_column.index)) if model_column else None, row.get(column.index))
		for row in import_file.data
	]
	values = {text for _, model, raw in source_values if not model and (text := _excel_text(raw))}
	delivery_model_inputs = (
		set()
		if importer.doctype == "Delivery Note" and inserting and frappe.get_meta("Item").has_field("custom_internal_model")
		else None
	)
	codes = (
		_resolve_finished_goods(values, "item_code") if is_order
		else _resolve_sales_import_item_codes(sorted(values), unmatched=delivery_model_inputs)
	)
	models = _resolve_finished_goods({model for _, model, _ in source_values if model}, "custom_internal_model")
	delivery_models = _resolve_finished_goods(delivery_model_inputs, "custom_internal_model")
	existing, id_column = {}, None
	if is_order and importer.import_type == _frappe_importer.UPDATE:
		existing, id_column = _existing_sales_order_item_codes(importer, detail_columns)
	missing = 0
	for row, model, raw in source_values:
		value = _excel_text(raw)
		source_column = model_column if model or not item_columns else column
		if code := (models.get(model) if model else codes.get(value) or delivery_models.get(value)):
			existing_code = existing.get(_excel_text(row.get(id_column.index))) if id_column else None
			if not existing_code or existing_code == code:
				row.data[column.index] = code
				if is_order:
					row.resolved_item_code = code
				elif value in delivery_models:
					row.delivery_note_model_match = (value, code)
				continue
			message = _("Row {0} changes the item on an existing Sales Order line. Replace the item in the order form first.")
		elif not model and raw in (None, "") and not (inserting and any(_excel_text(cell) for cell in row.get_values(item_indexes))):
			continue
		elif model:
			message = _("No unique enabled finished goods item you can access matches the internal model in row {0} ({1}).")
		elif delivery_model_inputs and value in delivery_model_inputs:
			message = _(
				"No item code or name matches row {0} ({1}), and the internal model does not identify a unique enabled finished good you can access. Enter the complete item code."
			)
		elif value:
			message = (
				_("No enabled finished goods item you can access matches the item code in row {0} ({1}).")
				if is_order else _("No unique item you can access matches the value in row {0} ({1}). Enter an existing item code.")
			)
		else:
			message = (
				_("Enter an internal model or a finished goods item code in row {0}.")
				if is_order else _("Enter an item code in row {0}.")
			)
		missing += 1
		if missing <= 20:
			row.warnings.append(_sales_import_warning(
				message.format(row.row_number, escape_html(model or value or "")),
				row=row.row_number, col=source_column.column_number,
			))
	if missing > 20:
		message = (
			_("{0} more rows have item errors. Check the internal model and item code columns.")
			if is_order else _("{0} more rows have unmatched item values. Check the item code column.")
		)
		import_file.warnings.append(_sales_import_warning(message.format(missing - 20)))
	# Keep field mapping notes. The row messages replace the native grouped
	# missing-value warning for this column and keep its original row numbers.
	column.warnings = [warning for warning in column.warnings if warning.get("type") == "info"]


def _normalize_sales_order_type(columns, rows):
	for column in columns:
		if column.df.fieldname != "order_type":
			continue
		for row in rows:
			if (_excel_text(row.get_values([column.index])[0]) or "").upper() == "SO":
				row.data[column.index] = "Sales"
		column.column_values = [row.get_values([column.index])[0] for row in rows]
		column.warnings = [warning for warning in column.warnings if warning.get("type") == "info"]
		column.validate_values()
		for warning in column.warnings:
			if warning.get("type") != "info":
				warning["code"] = "sales_import_input"


def _delivery_note_customers_by_name(value):
	matches = temporary_customer.customers_named(value)
	if len(matches) == 1:
		frappe.get_doc("Customer", matches[0]).check_permission("read")
	return matches


def _resolve_delivery_note_customer_value(field, value):
	if field == "custom_excel_customer_name" and (matches := _delivery_note_customers_by_name(value)):
		return matches[0] if len(matches) == 1 else None
	if name := temporary_customer.original_number_match(value):
		return name
	if field == "custom_excel_customer_code":
		return (
			frappe.db.get_value("Customer", {"custom_customer_code": value}, "name")
			or frappe.db.get_value("Customer", value, "name")
		)
	party = (
		frappe.db.get_value("Customer", value, "name")
		or frappe.db.get_value("Customer", {"custom_customer_code": value}, "name")
	)
	if party or field != "customer":
		return party
	matches = _delivery_note_customers_by_name(value)
	return matches[0] if len(matches) == 1 else None


def _resolve_delivery_note_customer(source, code, label):
	if source:
		party = _resolve_delivery_note_customer_value("customer", source)
	elif code:
		party = _resolve_delivery_note_customer_value("custom_excel_customer_code", code)
	else:
		party = None
	return party or (label and _resolve_delivery_note_customer_value("custom_excel_customer_name", label))


def _apply_delivery_number_formats(import_file, parent_columns, number_field="custom_excel_delivery_no"):
	formats = import_file.delivery_number_formats
	if not formats:
		return
	for column in parent_columns:
		if column.df.fieldname != number_field:
			continue
		for row in import_file.data:
			cell_format = formats.get((row.index, column.index))
			if not cell_format:
				continue
			value = row.get(column.index)
			if isinstance(value, str):
				continue
			is_integer = isinstance(value, int) or isinstance(value, float) and value.is_integer()
			if is_integer and re.fullmatch(r"0+", cell_format):
				sign = "-" if value < 0 else ""
				row.data[column.index] = sign + str(abs(int(value))).zfill(len(cell_format))
			elif cell_format != "@":
				message = (
					_("The customer order number in Excel row {0}, column {1} uses an unsupported number format. Enter it as text.")
					if number_field == "po_no" else
					_("The delivery note number in Excel row {0}, column {1} uses an unsupported number format. Enter it as text.")
				)
				row.warnings.append(_sales_import_warning(
					message.format(
						row.row_number, column.column_number,
					),
					row=row.row_number, col=column.column_number,
				))


def _delivery_note_header_conflict(number, column, first_row, row):
	if row.doctype == "Sales Order":
		message = _("Sales order {0} has conflicting values for {1} in Excel rows {2} and {3}.").format(
			escape_html(number), escape_html(_(column.df.label)), first_row, row.row_number,
		)
	elif first_row == row.row_number:
		message = _("The customer fields for delivery note {0} refer to different customers in Excel row {1}.").format(
			escape_html(number), row.row_number,
		)
	else:
		message = _("Delivery note {0} has conflicting values for {1} in Excel rows {2} and {3}.").format(
			escape_html(number), escape_html(_(column.df.label)), first_row, row.row_number,
		)
	warning = _sales_import_warning(
		message, row=row.row_number, col=column.column_number,
	)
	if warning not in row.warnings:
		row.warnings.append(warning)


def _merge_delivery_note_headers(number, blocks, resolve_customer):
	"""Fill header values from their first supplied cells and compare repeated values."""
	note = blocks[0][0].doc
	fields_seen = {}
	customer_seen = None
	for block, columns in blocks:
		row = block.rows[0]
		for column in columns:
			field = column.df.fieldname
			if field in ("company", "custom_excel_delivery_no") or (row.doctype == "Sales Order" and field == "po_no"):
				continue
			value = block.doc.get(field)
			comparison = value
			if field in DELIVERY_NOTE_CUSTOMER_FIELDS:
				value = _excel_text(row.get(column.index))
				customer = resolve_customer(field, value)
				if not customer:
					row.warnings.append(_sales_import_warning(
						_("The value for {0} in Excel row {1} does not identify a unique customer.").format(
							escape_html(_(column.df.label)), row.row_number,
						),
						row=row.row_number, col=column.column_number,
					))
					continue
				if customer_seen and customer != customer_seen[0]:
					_delivery_note_header_conflict(number, column, customer_seen[1], row)
					continue
				customer_seen = customer_seen or (customer, row.row_number)
				comparison = customer
				if field == "customer":
					value = customer
			elif column.df.fieldtype == "Date" and isinstance(value, datetime):
				comparison = value.date()
			elif column.df.fieldtype == "Time":
				try:
					comparison = get_time(value)
					value = comparison.isoformat()
				except (IndexError, OverflowError, TypeError, ValueError):
					row.warnings.append(_sales_import_warning(
						_("The time in Excel row {0}, column {1} is invalid.").format(row.row_number, column.column_number),
						row=row.row_number, col=column.column_number,
					))
					continue
			if field not in fields_seen:
				fields_seen[field] = (comparison, row.row_number)
				note[field] = value
			elif comparison != fields_seen[field][0]:
				_delivery_note_header_conflict(number, column, fields_seen[field][1], row)


def _group_delivery_note_rows(import_file):
	"""Use the original delivery number to combine native-style header and detail blocks."""
	header = import_file.header
	parent_columns = header.get_columns(header.get_column_indexes("Delivery Note"))
	number_indexes = [column.index for column in parent_columns if column.df.fieldname == "custom_excel_delivery_no"]
	if not number_indexes or not any(
		_excel_text(value) for row in import_file.data for value in row.get_values(number_indexes)
	):
		return None

	child_tables = [(doctype, df) for doctype, df in header.doctypes if df]
	blocks = []
	companies_by_number = defaultdict(set)
	company_name = cache(lambda value: frappe.db.get_value("Company", value, "name") or value)
	for row in import_file.data:
		note = row.parse_doc("Delivery Note")
		if not note and blocks and child_tables:
			blocks[-1][0].rows.append(row)
			continue
		payload = frappe._dict(doc=note, rows=[row])
		columns = {column.df.fieldname: column for column in parent_columns if _excel_text(row.get(column.index))}
		number_column = columns.get("custom_excel_delivery_no")
		number = _excel_text(row.get(number_column.index)) if number_column else None
		company = company_name(_excel_text(row.get(columns["company"].index))) if number and "company" in columns else None
		if company:
			companies_by_number[number].add(company)
		blocks.append((payload, columns, number, company))

	payloads = []
	groups = {}
	default_company = cache(lambda: _first_existing("Company"))
	for block, columns, number, company in blocks:
		if number:
			companies = companies_by_number[number]
			if not company and len(companies) > 1:
				row = block.rows[0]
				warning = _sales_import_warning(
					_("Delivery note {0} occurs in multiple companies. Enter the company in Excel row {1}.").format(
						escape_html(number), row.row_number,
					),
					row=row.row_number,
				)
				if warning not in row.warnings:
					row.warnings.append(warning)
			else:
				company = company or next(iter(companies), None) or block.doc.get("company") or default_company()
				block.doc.company = company
				block.doc.custom_excel_delivery_no = number
				key = (company, number)
				if key in groups:
					groups[key].append((block, columns))
					continue
				groups[key] = [(block, columns)]
		payloads.append(block)

	resolve_customer = cache(_resolve_delivery_note_customer_value)
	for (_company, number), group in groups.items():
		_merge_delivery_note_headers(number, [(block, columns.values()) for block, columns in group], resolve_customer)
		first_block = group[0][0]
		for block, _columns in group[1:]:
			first_block.rows.extend(block.rows)

	# Parse children with the final parent so defaults such as cost center use
	# the correct company, even when it was supplied on a later header row.
	for payload in payloads:
		if not payload.doc:
			continue
		for doctype, table_df in child_tables:
			children = [
				child for row in payload.rows if (child := row.parse_doc(doctype, payload.doc, table_df)) is not None
			]
			if children:
				payload.doc.setdefault(table_df.fieldname, []).extend(children)
	return payloads


def _normalize_delivery_notes(importer, payloads, columns, *, use_legacy_company_default=True):
	"""Resolve the legacy customer columns and defaults on the mapped document."""
	customer_indexes = [column.index for column in columns if column.df.fieldname == "customer"]
	posting_indexes = [column.index for column in columns if column.df.fieldname in ("posting_date", "posting_time")]
	customers = {}
	uoms = {}
	inserting = importer.import_type == "Insert New Records"
	company = _first_existing("Company") if inserting and use_legacy_company_default else None
	for payload in payloads:
		note = payload.doc
		row = payload.rows[0]
		if any(_excel_text(value) for member in payload.rows for value in member.get_values(posting_indexes)):
			# ERPNext preserves explicit posting values when this option is enabled.
			note.set_posting_time = 1
		source_row, source_index, source = next((
			(member, index, text) for member in payload.rows for index in customer_indexes
			if (text := _excel_text(member.get(index)))
		), (row, None, None))
		code = _excel_text(note.get("custom_excel_customer_code"))
		label = _excel_text(note.get("custom_excel_customer_name"))
		if source or code or label:
			key = (source, code, label)
			if key not in customers:
				party = _resolve_delivery_note_customer(source, code, label)
				customers[key] = (party, frappe.db.get_value("Customer", party, "customer_name")) if party else (None, None)
			party, name = customers[key]
			if party:
				note.customer = party
				if inserting and frappe.get_meta("Delivery Note").has_field("custom_excel_customer_name"):
					note.custom_excel_customer_name = name or label
				if source_index is not None:
					source_row.data[source_index] = party
				elif customer_indexes:
					row.data[customer_indexes[0]] = party
			else:
				source_row.warnings.append(_sales_import_warning(
					_("The customer in row {0} could not be matched. Enter an existing customer code.").format(source_row.row_number),
					row=source_row.row_number,
				))
		elif inserting:
			row.warnings.append(_sales_import_warning(
				_("Enter a customer in row {0}.").format(row.row_number), row=row.row_number
			))
		if inserting:
			note.company = note.get("company") or company
			for item in note.get("items") or []:
				if item.get("uom"):
					continue
				raw_unit = _excel_text(item.get("custom_excel_unit"))
				code = item.get("item_code")
				if raw_unit and frappe.db.exists("UOM", raw_unit):
					item.uom = raw_unit
				elif code:
					if code not in uoms:
						uoms[code] = frappe.db.get_value("Item", code, "stock_uom") or "Nos"
					item.uom = uoms[code]


def _check_repeated_delivery_items(import_file, payloads):
	if cint(frappe.get_single_value("Selling Settings", "allow_multiple_items")):
		return
	header = import_file.header
	item_table = next((df for _doctype, df in header.doctypes if df and df.fieldname == "items"), None)
	if not item_table:
		return
	item_indexes = header.get_column_indexes("Delivery Note Item", item_table)
	code_col = next((column.column_number for column in header.get_columns(item_indexes) if column.df.fieldname == "item_code"), None)
	repeated = []
	for payload in payloads:
		items = payload.doc.get("items") or []
		if len(items) < 2:
			continue
		rows = [
			row for row in payload.rows
			if any(value not in _frappe_importer.INVALID_VALUES for value in row.get_values(item_indexes))
		]
		if len(rows) != len(items):
			# Use the worker's validation when item rows cannot be mapped safely.
			continue
		seen = {}
		for item, row in zip(items, rows, strict=True):
			if not item.item_code:
				continue
			# Flag identical input lines apart from quantity and rate. ERPNext
			# still checks lines whose descriptions or warehouses become equal at save.
			key = _import_fingerprint({field: value for field, value in item.items() if field not in ("qty", "rate")})
			if key in seen:
				repeated.append((item, seen[key], row))
			else:
				seen[key] = row.row_number
	if not repeated:
		return

	batched = set()
	for codes in create_batch(sorted({item.item_code for item, _number, _row in repeated}), 500):
		batched.update(frappe.get_all("Item", {"name": ["in", codes], "has_batch_no": 1}, pluck="name"))
	for item, first_row, row in repeated:
		# Batch selection can depend on quantity and only takes place on save.
		if item.item_code in batched and not item.get("batch_no"):
			continue
		row.warnings.append(_sales_import_warning(
			_("Item {0} is repeated on this delivery note in Excel rows {1} and {2}. Check the item lines and the duplicate-item rule in Selling Settings.").format(
				escape_html(item.item_code), first_row, row.row_number,
			),
			row=row.row_number, col=code_col,
		))


def _import_fingerprint(value):
	return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def _sales_import_warnings(importer):
	preview = _filter_source_alias_warnings(
		importer.doctype, frappe._dict(warnings=importer.import_file.get_warnings()), importer.import_type,
	)
	return [warning for warning in preview.warnings if warning.get("type") != "info"]


def _uses_sales_import(doc):
	return doc.reference_doctype in SALES_IMPORT_DOCTYPES and not doc.google_sheets_url


def _is_inline_delivery_note(doc):
	if doc.reference_doctype != "Delivery Note":
		return False
	options = frappe.parse_json(doc.template_options or "{}")
	return INLINE_DELIVERY_NOTE_KEY in options or SALES_PREVIEW_KEY in options


def _has_inline_sales_plan(doc):
	return _is_inline_delivery_note(doc) or (
		doc.reference_doctype == "Sales Order" and doc.import_type == "Insert New Records"
		and SALES_PREVIEW_KEY in frappe.parse_json(doc.template_options or "{}")
	)


def _prepare_sales_import(doc):
	doc.set_delimiters_flag()
	delivery_note_insert = doc.reference_doctype == "Delivery Note" and doc.import_type == "Insert New Records"
	importer = doc.get_importer()
	import_file = importer.import_file
	if uneven := next((row for row in import_file.data if len(row.data) != len(import_file.columns)), None):
		frappe.throw(_("Row {0} has a different number of cells than the header. Check the file and upload it again.").format(
			uneven.row_number
		))
	parent_indexes = import_file.header.get_column_indexes(doc.reference_doctype)
	parent_columns = import_file.header.get_columns(parent_indexes)
	if delivery_note_insert:
		_apply_delivery_number_formats(import_file, parent_columns)
		# Native format guessing can break ties differently in the web and
		# worker processes. Time fields use the same comparison format in both.
		for column in parent_columns:
			if column.df.fieldtype == "Time":
				column.date_format = "%H:%M:%S"
	source_data = import_file.raw_data
	if import_file.excel_epoch != WINDOWS_EPOCH:
		source_data = [import_file.excel_epoch, source_data]
	source = _import_fingerprint(source_data)
	model_columns = _sales_order_model_columns(import_file) if doc.reference_doctype == "Sales Order" else []
	first_row = import_file.data[0]
	if not any(_excel_text(value) for value in first_row.get_values(parent_indexes)):
		frappe.throw(_("Row {0} needs a value in a document header column before its item rows. Check the column headings and the first data row.").format(
			first_row.row_number
		))
	if doc.reference_doctype == "Sales Order":
		_normalize_sales_order_type(parent_columns, import_file.data)
	_normalize_sales_import_items(importer, model_columns)
	warnings = _sales_import_warnings(importer)
	payloads = []
	revision = None
	delivery_note_summary = None
	if not warnings:
		payloads = _group_delivery_note_rows(import_file) if delivery_note_insert else None
		if payloads is None:
			payloads = import_file.get_payloads_for_import()
		if doc.reference_doctype == "Delivery Note":
			_normalize_delivery_notes(importer, payloads, parent_columns)
		warnings = _sales_import_warnings(importer)
	if not warnings:
		_normalize_import_payloads(doc.reference_doctype, payloads, doc.import_file, import_type=doc.import_type)
		if delivery_note_insert:
			_check_repeated_delivery_items(import_file, payloads)
			warnings = _sales_import_warnings(importer)
	if not warnings:
		revision = _import_fingerprint([
			doc.reference_doctype, doc.import_file, source, doc.import_type, doc.submit_after_import,
			doc.mute_emails, doc.delimiter_options, doc.use_csv_sniffer,
			import_file.column_to_field_map or {},
			[(col.df.parent, col.df.fieldname, col.date_format) if col.df and not col.skip_import else None
				for col in import_file.columns],
			[
				([row.row_number for row in payload.rows], payload.doc.get("customer"), payload.doc.get("company"),
					[(item.get("item_code"), item.get("uom"), item.get("warehouse"))
						for item in payload.doc.get("items") or []])
				for payload in payloads
			],
		])
		if delivery_note_insert:
			delivery_note_summary = {
				"document_count": len(payloads),
				"item_count": sum(len(payload.doc.get("items") or []) for payload in payloads),
			}
	return frappe._dict(
		importer=importer, payloads=payloads, warnings=warnings, revision=revision, model_columns=model_columns,
		delivery_note_summary=delivery_note_summary,
	)


def _uses_document_template(importer):
	source = importer.import_file
	headers = [column.header_title for column in source.columns]
	return bool(source.template_sheet or is_document_template(importer.doctype, headers))


def _document_importer(doc):
	"""Return the native importer when this file uses a document template."""
	if doc.reference_doctype not in FLAT_LEDGER_DOCTYPES or not doc.import_file:
		return None
	doc.set_delimiters_flag()
	importer = doc.get_importer()
	return importer if _uses_document_template(importer) else None


def _document_import_warnings(importer):
	importer.import_file.get_payloads_for_import()
	return [warning for warning in importer.import_file.get_warnings() if warning.get("type") != "info"]


def _get_inline_import_preview(doc, plan=None):
	if plan:
		preview = plan.importer.get_data_for_import_preview()
		for column in plan.model_columns:
			preview.columns[column.column_number].update({
				"lookup_only": True, "skip_import": False,
				"df": {
					"fieldname": f"internal_model_source_{column.index}", "fieldtype": "Data", "label": _("Internal Model"),
				},
			})
		if column := getattr(plan.importer.import_file, "derived_item_code_column", None):
			preview.columns[column.column_number].generated = True
		preview.preview_revision = plan.revision
		if plan.sales_summary:
			preview.sales_summary = plan.sales_summary
			preview.sales_has_failed_documents = bool(plan.sales_summary["blocked"] or (
				doc.status in ("Partial Success", "Error", "Timed Out") and any(
					not (plan.completed_rows or set()).issuperset(rows) for rows in sales_batch.save_failures(doc)
				)))
			preview.sales_review_count = plan.review_count or 0
			preview.sales_reviews = plan.pending_reviews or []
			preview.sales_existing_documents = [
				{"row": p.rows[0].row_number, "documents": p.collision.documents}
				for p in plan.payloads if p.collision and not p.collision.can_confirm and p.collision.documents
				and p.rows[0].row_number not in (plan.completed_rows or set())
			]
			preview.review_revision = plan.review_revision
			visible_rows = {r[0] for r in preview.data}
			preview.sales_warehouses = [
				line for p in plan.payloads for line in p.warehouse_lines
				if line[0] in visible_rows and (line[1] or line[2] == "pending")
			]
			preview.sales_file = doc.import_file
			preview.sales_task = doc.name
			preview.warnings = plan.warnings[:20]
			preview.sales_issue_count = len(plan.warnings)
			if preview.import_log:
				# The preview table uses these entries for row checkmarks and its export action.
				visible = {row[0] for row in preview.data}
				preview.import_log = [
					{"success": log.success, "row_indexes": log.row_indexes}
					for log in _sales_import_outcomes(doc)
					if not visible.isdisjoint(frappe.parse_json(log.row_indexes or "[]") or [])
				]
			source = plan.importer.import_file
			codes = [col for col in source.columns if col.df and not col.skip_import and column_fieldname(col.df) == "items.item_code"]
			if len(codes) == 1 and codes[0].index < len(plan.headers):
				col = codes[0]
				for displayed in preview.data:
					if displayed[col.column_number] is None:
						displayed[col.column_number] = plan.raw[displayed[0]][col.index]
			if plan.delivery_note_summary:
				preview.delivery_note_summary = plan.delivery_note_summary
			return preview
		if plan.delivery_note_summary:
			preview.delivery_note_summary = plan.delivery_note_summary
	elif doc.reference_doctype in FLAT_LEDGER_DOCTYPES:
		doc.set_delimiters_flag()
		importer = doc.get_importer()
		preview = importer.get_data_for_import_preview()
		if _uses_document_template(importer):
			return preview
		if doc.reference_doctype == "Payment Entry":
			# The historical ledger derives its direction separately. Keep
			# explicit-type warnings for standard document imports only.
			preview.warnings = [
				warning for warning in preview.warnings if warning.get("code") != PAYMENT_DIRECTION_WARNING
			]
	else:
		preview = doc.get_preview_from_template()
	return _filter_source_alias_warnings(doc.reference_doctype, preview, doc.import_type)


def _ensure_payment_term(payment_term_name, credit_days=0):
	"""Return the Payment Term linked to an imported settlement-mode row."""
	name = _excel_text(payment_term_name)
	if not name:
		return None
	existing = frappe.db.get_value("Payment Term", {"payment_term_name": name}, "name")
	if existing:
		return existing
	if frappe.db.exists("Payment Term", name):
		return name
	term = frappe.new_doc("Payment Term")
	term.payment_term_name = name
	term.invoice_portion = 100
	term.due_date_based_on = "Day(s) after invoice date"
	term.credit_days = cint(credit_days)
	term.insert(ignore_permissions=True)
	return term.name


def _excel_date(value):
	"""Accept openpyxl dates as well as unformatted Excel serial dates."""
	if value in (None, ""):
		return None
	if isinstance(value, datetime):
		return value.date()
	if isinstance(value, date):
		return value
	if isinstance(value, (int, float)):
		return date(1899, 12, 30) + timedelta(days=float(value))
	if isinstance(value, str):
		text = value.strip()
		try:
			return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
		except ValueError:
			try:
				return frappe.utils.getdate(text)
			except Exception:
				return None
	return None


def _ensure_excel_supplier(value, *, ignore_permissions=True):
	"""Resolve a supplier by code/name, creating a minimal master when needed."""
	value = _excel_text(value)
	if not value:
		return None
	resolved = _resolve_reference("Supplier", value)
	if resolved and frappe.db.exists("Supplier", resolved):
		return resolved
	by_name = frappe.db.get_value("Supplier", {"supplier_name": value}, "name")
	if by_name:
		return by_name
	group = _first_existing("Supplier Group")
	if not group:
		return None
	supplier = frappe.get_doc({
		"doctype": "Supplier",
		"supplier_name": value,
		"supplier_group": group,
		"supplier_type": "Company",
		"custom_supplier_code": value,
	})
	supplier.insert(ignore_permissions=ignore_permissions)
	return supplier.name


def _ensure_excel_customer(value, *, ignore_permissions=True):
	if not value:
		return None
	resolved = _resolve_reference("Customer", value)
	if resolved:
		return resolved
	if temporary_customer.is_managed_number(value):
		frappe.throw(_("Temporary customer not found."))
	candidates = _delivery_note_customers_by_name(value)
	if len(candidates) > 1:
		frappe.throw(_("Multiple customers match {0}. Enter a customer number in the workbook.").format(value))
	if candidates:
		return candidates[0]
	group = _first_existing("Customer Group", {"is_group": 0})
	territory = _first_existing("Territory", {"is_group": 0})
	if not group or not territory:
		frappe.throw(_("Set up a customer group and territory before importing a new customer."))
	return frappe.get_doc({
		"doctype": "Customer",
		"customer_name": value,
		"customer_type": "Company",
		"customer_group": group,
		"territory": territory,
	}).insert(ignore_permissions=ignore_permissions).name


def _ensure_excel_item(row):
	"""Create a minimal Item so historical receipt rows never lose source data."""
	code = _excel_text(_row_value(row, "物料编码"))
	if not code:
		return None
	if frappe.db.exists("Item", code):
		return code
	access_policy.require_item_maintenance()
	group = _first_existing("Item Group", {"is_group": 0}) or _first_existing("Item Group")
	if not group:
		return None
	item = frappe.get_doc({
		"doctype": "Item",
		"item_code": code,
		"item_name": _excel_text(_row_value(row, "物料名称")) or code,
		"item_group": group,
		"stock_uom": "Nos",
		"is_stock_item": 1,
	})
	for fieldname, source_name in (("custom_version", "版本"), ("custom_applicable_model", "适用机种")):
		if frappe.get_meta("Item").has_field(fieldname):
			setattr(item, fieldname, _excel_text(_row_value(row, source_name)))
	item.insert()
	return item.name


def _set_if_field(doc, fieldname, value):
	if value not in (None, "") and frappe.get_meta(doc.doctype).has_field(fieldname):
		setattr(doc, fieldname, value)


def _run_purchase_order_import(doc):
	digest, rows, _source_hash = _legacy_workbook(doc)
	selected = frappe.parse_json(doc.template_options or "{}").get("legacy_company")
	fallback_company = selected
	if not selected and any(not legacy_ledger.company_column(row) for _, row in rows):
		fallback_company = legacy_ledger.default_company()
	groups = {}
	for index, old_number, row in legacy_ledger.with_old_row_numbers(rows):
		number = _excel_text(_row_value(row, "单号"))
		order_no = number or f"ROW-{digest[:24]}-{index}"
		key = (legacy_ledger.company_column(row) or fallback_company, order_no, None if number else old_number)
		groups.setdefault(key, []).append((index, row))

	def save(group):
		(source_company, order_no, old_number), source_rows = group
		company = legacy_ledger.resolve_company(source_company, selected)
		frappe.db.get_value("Company", company, "name", for_update=True)
		return _save_legacy_purchase_order(doc, company, order_no, source_rows, old_number)

	units = [([index for index, row in records], (key, records)) for key, records in groups.items()]
	return import_rows.run(doc, units, save)


def _save_legacy_purchase_order(doc, company, order_no, source_rows, old_number):
	matches = frappe.db.get_values("Purchase Order", {"company": company, "custom_excel_order_no": order_no},
		["name", "docstatus"], as_dict=True, for_update=True)
	active = [match.name for match in matches if match.docstatus != 2]
	if matches and not active:
		frappe.throw(_("The purchase order for source number {0} was cancelled. Review it before importing again.").format(order_no))
	if len(active) > 1:
		frappe.throw(_("Source number {0} matches more than one active purchase order in this company.").format(order_no))
	existing = frappe.get_doc("Purchase Order", active[0], for_update=True) if active else None
	if existing:
		existing.check_permission("read")
	elif old_number is not None:
		legacy_ledger.check_old_document_number("Purchase Order", company, "custom_excel_order_no",
			"ROW", source_rows[0][0], old_number)

	warehouse = _default_warehouse(company)
	first = source_rows[0][1]
	suppliers = {_excel_text(_row_value(row, "供应商")) for _, row in source_rows} - {None, ""}
	if len(suppliers) > 1:
		frappe.throw(_("Source purchase order {0} lists more than one supplier.").format(order_no))
	supplier_value = next(iter(suppliers), None)
	supplier = _ensure_excel_supplier(supplier_value)
	if not supplier:
		frappe.throw(_("采购订单 {0} 无法建立供应商：{1}").format(order_no, supplier_value or "空值"))
	po = frappe.new_doc("Purchase Order")
	po.company = company
	po.supplier = supplier
	source_date = _excel_date(_row_value(first, "订单日期"))
	po.transaction_date = source_date or (existing.transaction_date if existing else frappe.utils.today())
	po.schedule_date = _excel_date(_row_value(first, "最新\n交期", "最新交期")) or po.transaction_date
	_set_if_field(po, "custom_excel_category", _excel_text(_row_value(first, "分类")))
	_set_if_field(po, "custom_excel_order_no", order_no)
	_set_if_field(po, "custom_excel_import_status", "导入")
	_set_if_field(po, "custom_excel_source_file", Path(doc.import_file or "").name)
	_set_if_field(po, "custom_excel_source_rows", ",".join(str(i) for i, _ in source_rows))
	_set_if_field(po, "custom_excel_remarks", _excel_text(_row_value(first, "备注")))
	_set_if_field(po, "custom_excel_reconciliation_status", _excel_text(_row_value(first, "对账\n/开票\n状况", "对账/开票\n状况", "对账/开票状况")))
	order_total = 0
	for source_index, row in source_rows:
		item_code = _ensure_excel_item({"物料编码": _row_value(row, "物料编码"), "物料名称": _row_value(row, "物料名称"), "版本": None, "适用机种": _row_value(row, "机种")})
		if not item_code:
			frappe.throw(_("第 {0} 行无法建立物料：{1}").format(source_index, _row_value(row, "物料编码") or "空值"))
		qty = float(_row_value(row, "数量") or 0)
		rate = float(_row_value(row, "含税价") or 0)
		amount = _row_value(row, "含税\n金额", "含税金额")
		amount = float(amount) if amount not in (None, "") and not (isinstance(amount, str) and amount.startswith("=")) else qty * rate
		order_total += amount
		line = po.append("items", {})
		line.item_code = item_code
		line.qty = qty
		raw_uom = _excel_text(_row_value(row, "单位"))
		line.uom = raw_uom if raw_uom and frappe.db.exists("UOM", raw_uom) else (frappe.db.get_value("Item", item_code, "stock_uom") or "Nos")
		line.rate = rate
		line.schedule_date = _excel_date(_row_value(row, "最新\n交期", "最新交期")) or po.schedule_date
		for field, value in {
			"custom_excel_sequence": int(float(_row_value(row, "序号") or 0)),
			"custom_excel_item_name": _excel_text(_row_value(row, "物料名称")),
			"custom_excel_amount": amount,
			"custom_excel_tax_rate": _row_value(row, "税率"),
			"custom_excel_model": _excel_text(_row_value(row, "机种")),
			"custom_excel_order_qty": _row_value(row, "订单\n总数", "订单总数"),
			"custom_excel_delivered_qty": _row_value(row, "已交"),
			"custom_excel_undelivered_qty": _row_value(row, "未交"),
			"custom_excel_reconciled_qty": _row_value(row, "对帐\n数量", "对帐数量"),
			"custom_excel_reconciliation_status": _excel_text(_row_value(row, "对账\n/开票\n状况", "对账/开票\n状况", "对账/开票状况")),
			"custom_excel_item_remarks": _excel_text(_row_value(row, "备注")),
			"custom_excel_source_row": source_index,
		}.items():
			_set_if_field(line, field, value)
		for n in range(1, 8):
			_set_if_field(line, f"custom_excel_delivery_{n}_qty", _row_value(row, f"交货{n}"))
			date_key = "日期" if n == 1 else f"日期.{n - 1}"
			_set_if_field(line, f"custom_excel_delivery_{n}_date", _excel_date(_row_value(row, date_key)))
		for n in range(1, 3):
			_set_if_field(line, f"custom_excel_return_{n}_qty", _row_value(row, f"退货{n}"))
			_set_if_field(line, f"custom_excel_return_{n}_date", _excel_date(_row_value(row, f"日期.{6 + n}")))
		_set_if_field(line, "custom_excel_replenished_qty", _row_value(row, "已补"))
		_set_if_field(line, "custom_excel_replenished_date", _excel_date(_row_value(row, "日期.9")))
		_set_if_field(line, "custom_excel_pending_replenishment_qty", _row_value(row, "待补"))
		if not line.warehouse and warehouse:
			line.warehouse = warehouse
	_set_if_field(po, "custom_excel_total_amount", _row_value(first, "含税总额") or order_total)
	if existing:
		if (existing.supplier != po.supplier
			or getdate(existing.transaction_date) != getdate(po.transaction_date)
			or _purchase_order_line_counts(existing) != _purchase_order_line_counts(po)):
			frappe.throw(_("Source purchase order {0} differs from the existing order. Review its supplier and lines before importing.").format(order_no))
		return existing.name
	po.insert()
	return po.name


def _purchase_order_line_counts(order):
	return Counter(
		(line.item_code, line.uom, flt(line.qty, line.precision("qty")), getdate(line.schedule_date),
		 flt(line.rate, line.precision("rate")), flt(line.get("custom_excel_amount"), line.precision("amount")))
		for line in order.items
	)


def _legacy_receipt_digest(doc):
	if doc.reference_doctype == "Purchase Receipt":
		return frappe.parse_json(doc.template_options or "{}").get(legacy_ledger.RECEIPT_DIGEST)


def _completed_receipt_source(doc):
	source = _legacy_receipt_digest(doc)
	if source and _inline_import_has_success(doc):
		return source


def _check_receipt_source(expected, current):
	if expected != current:
		frappe.throw(_("The receipt workbook has changed since rows were imported. Start a new import task."))


def _run_row_based_import(doc):
	digest, rows, source_hash = _legacy_workbook(doc)
	options = frappe.parse_json(doc.template_options or "{}")
	selected = options.get("legacy_company")
	fallback = None
	if doc.reference_doctype == "Purchase Receipt":
		if _inline_import_has_success(doc):
			_check_receipt_source(options.get(legacy_ledger.RECEIPT_DIGEST), digest)
			fallback = options.get(legacy_ledger.RECEIPT_DEFAULT_COMPANY)
		else:
			if not selected and any(not legacy_ledger.company_column(row) for _, row in rows):
				fallback = legacy_ledger.default_company()
			options[legacy_ledger.RECEIPT_DIGEST] = digest
			options[legacy_ledger.RECEIPT_DEFAULT_COMPANY] = fallback
			doc.db_set("template_options", json.dumps(options, ensure_ascii=False))

	def save(record):
		index, old_number, row = record
		if doc.reference_doctype == "Payment Terms Template":
			return _save_legacy_payment_terms(row)
		company = legacy_ledger.resolve_company(legacy_ledger.company_column(row) or fallback, selected)
		if doc.reference_doctype == "Payment Entry":
			return _save_legacy_payment(doc, row, index, company)
		warehouse = _default_warehouse(company)
		if doc.reference_doctype == "Stock Entry":
			return _save_legacy_outbound(row, index, company, warehouse, digest, old_number)
		return _save_legacy_receipt(row, index, company, warehouse, digest, old_number, source_hash)

	units = [([record[0]], record) for record in legacy_ledger.with_old_row_numbers(rows)]
	return import_rows.run(doc, units, save, retry_conflicts=doc.reference_doctype == "Purchase Receipt")


def _save_legacy_outbound(row, index, company, warehouse, digest, old_number):
	outbound_no = _excel_text(_row_value(row, "出库单号"))
	if not outbound_no:
		legacy_ledger.check_old_document_number("Stock Entry", company, "custom_excel_outbound_no",
			"EXCEL-OUT", index, old_number)
		outbound_no = f"EXCEL-OUT-{digest[:24]}-{index}"
	existing = frappe.db.get_value("Stock Entry", {"company": company, "custom_excel_outbound_no": outbound_no}, "name")
	entry = frappe.get_doc("Stock Entry", existing) if existing else frappe.new_doc("Stock Entry")
	if not existing:
		entry.company = company
	raw_type = _excel_text(_row_value(row, "出库类型")) or "Material Issue"
	# Chinese business labels are preserved in custom_issue_category;
	# Stock Entry.purpose receives a valid ERPNext purpose.
	entry.stock_entry_type = raw_type if frappe.db.exists("Stock Entry Type", raw_type) else "Material Issue"
	if not frappe.db.exists("Stock Entry Type", entry.stock_entry_type):
		entry.stock_entry_type = "Material Issue"
	entry.posting_date = _excel_date(_row_value(row, "出库日期")) or frappe.utils.today()
	entry.remarks = _excel_text(_row_value(row, "备注")) or _excel_text(_row_value(row, "说明"))
	for fieldname, value in {
		"custom_excel_outbound_no": outbound_no,
		"custom_excel_issue_category": _excel_text(_row_value(row, "出库类别")),
		"custom_excel_model": _excel_text(_row_value(row, "机种")),
		"custom_excel_explanation": _excel_text(_row_value(row, "说明")),
		"custom_excel_operator": _excel_text(_row_value(row, "操作员")),
		"custom_excel_source_row": index,
	}.items():
		if not existing:
			_set_if_field(entry, fieldname, value)
	item_code = _ensure_excel_item(row)
	if not item_code:
		frappe.throw(_("第 {0} 行无法建立物料：{1}").format(index, _row_value(row, "物料编码") or "空值"))
	qty = float(_row_value(row, "出库数量") or 0)
	line = entry.append("items", {})
	line.item_code = item_code
	line.qty = abs(qty)
	line.uom = frappe.db.get_value("Item", item_code, "stock_uom") or "Nos"
	raw_warehouse = _excel_text(_row_value(row, "库位"))
	line.s_warehouse = raw_warehouse if raw_warehouse and frappe.db.exists("Warehouse", raw_warehouse) else warehouse
	line.basic_rate = float(_row_value(row, "单价") or 0)
	for fieldname, value in {
		"custom_excel_item_name": _excel_text(_row_value(row, "物料名称")),
		"custom_excel_version": _excel_text(_row_value(row, "版本")),
		"custom_excel_applicable_model": _excel_text(_row_value(row, "适用机种")),
		"custom_excel_item_group": _excel_text(_row_value(row, "物料类别")),
		"custom_excel_expected_qty": _row_value(row, "应出库"),
		"custom_excel_source_qty": qty,
		"custom_excel_total_amount": _row_value(row, "出库金额"),
		"custom_excel_warehouse": raw_warehouse,
		"custom_excel_model": _excel_text(_row_value(row, "机种")),
		"custom_excel_issue_category": _excel_text(_row_value(row, "出库类别")),
		"custom_excel_explanation": _excel_text(_row_value(row, "说明")),
		"custom_excel_source_row": index,
	}.items():
		_set_if_field(line, fieldname, value)
	if existing:
		entry.save()
	else:
		entry.insert()
	return entry.name


def _save_legacy_payment_terms(row):
	code = _row_value(row, "模式编号")
	name = _row_value(row, "收款模式名称")
	existing_name = frappe.db.get_value("Payment Terms Template", {"custom_mode_code": code}, "name") if code else None
	template = frappe.get_doc("Payment Terms Template", existing_name) if existing_name else frappe.new_doc("Payment Terms Template")
	template.template_name = name or template.template_name or f"Excel付款模式-{code}"
	template.custom_mode_code = code
	template.set("terms", [])
	term = template.append("terms", {})
	term.credit_days = int(float(_row_value(row, "默认账期天数") or 0))
	term.payment_term = _ensure_payment_term(name or template.template_name, term.credit_days)
	term.invoice_portion = 100
	term.due_date_based_on = "Day(s) after invoice date"
	template.save(ignore_permissions=True) if existing_name else template.insert(ignore_permissions=True)
	return template.name


def _save_legacy_payment(doc, row, index, company):
	is_purchase = "供应商名称" in row
	party_type = "Supplier" if is_purchase else "Customer"
	party_value = _excel_text(_row_value(row, "供应商名称") if is_purchase
		else _row_value(row, "客户代码", "客户名称"))
	party = _legacy_payment_party(party_type, party_value, index)
	raw_amount = _row_value(row, "付款金额") if is_purchase else _row_value(row, "已收金额", "收款金额")
	try:
		amount = float(raw_amount) if not isinstance(raw_amount, bool) else 0
	except (TypeError, ValueError, OverflowError):
		amount = 0
	if not isfinite(amount) or amount <= 0:
		frappe.throw(_("Enter an actual payment or receipt amount greater than zero on workbook row {0}.").format(index))
	payment = frappe.new_doc("Payment Entry")
	payment.payment_type = "Pay" if is_purchase else "Receive"
	payment.party_type = party_type
	payment.party = party
	payment.company = company
	payment.posting_date = _excel_date(_row_value(row, "付款日期", "收款日期", "送货日期")) or frappe.utils.today()
	payment.paid_amount = amount
	payment.received_amount = amount
	if not is_purchase:
		payment.paid_from = frappe.db.get_value("Company", company, "default_receivable_account")
		payment.paid_to = frappe.db.get_value("Company", company, "default_cash_account")
	else:
		payment.paid_from = frappe.db.get_value("Company", company, "default_cash_account")
		payment.paid_to = frappe.db.get_value("Company", company, "default_payable_account")
	if not is_purchase and "回款记录" in (doc.import_file or ""):
		for field, column in {
			"custom_excel_year": "年份", "custom_excel_month": "月份",
			"custom_excel_customer_name": "客户名称", "custom_excel_customer_code": "客户代码",
			"custom_excel_order_no": "订单号", "custom_excel_delivery_note": "送货单号",
			"custom_excel_internal_model": "内部机号", "custom_excel_model": "型号",
			"custom_excel_total_amount": "总金额", "custom_excel_unreceived_amount": "未收金额",
			"custom_excel_receivable_days": "应收账天数", "custom_excel_payment_term_range": "账期区间",
			"custom_excel_sales_person": "业务员", "custom_excel_invoice_issued": "是否开发票",
			"custom_excel_payment_status": "收款状态",
		}.items():
			_set_if_field(payment, field, _row_value(row, column))
		for field, column in {
			"custom_excel_delivery_date": "送货日期", "custom_excel_agreed_payment_date": "约定收款日期",
			"custom_excel_invoice_date": "开票日期",
		}.items():
			_set_if_field(payment, field, _excel_date(_row_value(row, column)))
	payment.insert()
	return payment.name


def _legacy_payment_party(doctype, value, row_number):
	if value:
		if frappe.db.exists(doctype, value):
			doc = frappe.get_doc(doctype, value)
			doc.check_permission("read")
			return doc.name
		if doctype == "Customer" and (name := temporary_customer.original_number_match(value)):
			return name
		codes, label = ("custom_customer_code", "customer_name") if doctype == "Customer" else (
			"custom_supplier_code", "supplier_name")
		matches = frappe.get_all(doctype, or_filters={codes: value, label: value}, pluck="name", limit_page_length=2)
		if len(matches) == 1:
			doc = frappe.get_doc(doctype, matches[0])
			doc.check_permission("read")
			return doc.name
	frappe.throw(_("Workbook row {0} must identify one existing {1}.").format(row_number, _(doctype)))


def _save_legacy_receipt(row, index, company, warehouse, digest, old_number, source_hash=None):
	receipt_type = _excel_text(_row_value(row, "入库类型")) or "采购入库"
	target = "Stock Entry" if receipt_type == "借样出库" else "Purchase Receipt"
	key = legacy_ledger.receipt_identity(company, digest, index)
	if existing := legacy_ledger.existing_receipt(target, company, key, index):
		return existing
	frappe.has_permission(target, "create", throw=True)
	item_code = _ensure_excel_item(row)
	if not item_code:
		frappe.throw(_("第 {0} 行无法建立物料：{1}").format(index, _row_value(row, "物料编码") or "空值"))
	supplier_value = _row_value(row, "供应商")
	supplier = _ensure_excel_supplier(supplier_value)
	if not supplier:
		frappe.throw(_("第 {0} 行无法建立供应商：{1}").format(index, supplier_value or "空值"))
	qty_source = float(_row_value(row, "入库数量") or 0)
	if not isfinite(qty_source) or not qty_source:
		frappe.throw(_("Enter a valid nonzero receipt quantity on workbook row {0}.").format(index))
	is_return = target == "Purchase Receipt" and (receipt_type == "采购退料" or qty_source < 0)
	posting_date = _excel_date(_row_value(row, "入库日期"))
	delivery_note = _excel_text(_row_value(row, "送货单"))
	lens_receipt = _excel_text(_row_value(row, "镜片入库单/退料单"))
	reconciliation_date = _excel_date(_row_value(row, "对帐日期"))
	source_warehouse = _excel_text(_row_value(row, "库位"))
	purchase_order = _excel_text(_row_value(row, "采购单号"))
	original_receipt = _excel_text(_row_value(row, "原采购入库单", "Original Purchase Receipt"))
	original_item = _excel_text(_row_value(row, "原入库明细编号", "Original Receipt Item ID"))

	def matches(older):
		if older.get("custom_excel_receipt_type") != receipt_type or bool(older.get("is_return")) != is_return:
			return False
		if older.get("supplier") != supplier and older.get("custom_excel_supplier_name") != _excel_text(supplier_value):
			return False
		if posting_date and getdate(older.posting_date) != getdate(posting_date):
			return False
		if delivery_note and older.get("custom_excel_delivery_note") != delivery_note:
			return False
		if lens_receipt and (older.get("custom_lens_receipt_no") or older.get("custom_excel_lens_receipt_no")) != lens_receipt:
			return False
		if original_receipt and older.get("return_against") and older.return_against != original_receipt:
			return False
		if len(older.items) != 1:
			return False
		line = older.items[0]
		return (
			line.item_code == item_code
			and flt(line.get("custom_excel_source_qty") or line.qty, 6) == flt(qty_source, 6)
			and (not source_warehouse or line.get("custom_excel_warehouse") == source_warehouse)
			and (not purchase_order or line.get("custom_excel_purchase_order") == purchase_order)
			and (not original_item or not line.get("purchase_receipt_item") or line.purchase_receipt_item == original_item)
		)

	confirmed = _excel_text(_row_value(row, "旧单据编号", "Existing Receipt Document"))
	if existing := legacy_ledger.recover_receipt(
		target, company, key, index, old_number, source_hash, matches, confirmed=confirmed,
	):
		return existing

	linked_order = purchase_order if purchase_order and frappe.db.exists("Purchase Order", purchase_order) else None
	if is_return:
		doc = _make_legacy_purchase_return(
			company, supplier, item_code, qty_source, index, original_receipt, original_item,
			delivery_note=delivery_note, warehouse=source_warehouse, purchase_order=linked_order,
		)
		line = doc.items[0]
	else:
		doc = frappe.new_doc(target)
		doc.company = company
		price = float(_row_value(row, "单价") or 0)
		if source_warehouse and frappe.db.exists("Warehouse", source_warehouse):
			warehouse = source_warehouse
		line = doc.append("items", {
			"item_code": item_code, "qty": abs(qty_source),
			"uom": frappe.db.get_value("Item", item_code, "stock_uom") or "Nos",
		})
		if linked_order and target == "Purchase Receipt":
			line.purchase_order = linked_order

	doc.posting_date = posting_date or frappe.utils.today()
	doc.remarks = _excel_text(_row_value(row, "备注"))
	doc.set(legacy_ledger.RECEIPT_KEY, key)
	if target == "Stock Entry":
		doc.stock_entry_type = "Material Issue"
		doc.allow_zero_valuation_rate = 1
		line.s_warehouse = warehouse
		line.basic_rate = price
		line.allow_zero_valuation_rate = 1
		_set_if_field(doc, "custom_excel_lens_receipt_no", lens_receipt)
		_set_if_field(doc, "custom_excel_reconciliation_date", reconciliation_date)
	else:
		doc.supplier = supplier
		doc.supplier_delivery_note = delivery_note
		if not is_return:
			line.warehouse = warehouse
			line.rate = price
		_set_if_field(doc, "custom_lens_receipt_no", lens_receipt)
		_set_if_field(doc, "custom_reconciliation_date", reconciliation_date)

	for field, value in {
		"custom_excel_receipt_type": receipt_type, "custom_excel_delivery_note": delivery_note,
		"custom_excel_supplier_name": _excel_text(supplier_value), "custom_excel_source_row": index,
		"custom_excel_operator": _excel_text(_row_value(row, "操作员")),
	}.items():
		_set_if_field(doc, field, value)
	for field, value in {
		"custom_excel_item_name": _excel_text(_row_value(row, "物料名称")),
		"custom_excel_version": _excel_text(_row_value(row, "版本")),
		"custom_excel_applicable_model": _excel_text(_row_value(row, "适用机种")),
		"custom_excel_item_group": _excel_text(_row_value(row, "物料类别")),
		"custom_excel_source_qty": qty_source, "custom_excel_total_amount": _row_value(row, "总价"),
		"custom_excel_delivery_note": delivery_note, "custom_excel_purchase_order": purchase_order,
		"custom_excel_warehouse": source_warehouse, "custom_excel_source_row": index,
	}.items():
		_set_if_field(line, field, value)
	doc.insert()
	return doc.name


def _make_legacy_purchase_return(company, supplier, item_code, qty_source, index, original, original_item,
	*, delivery_note, warehouse, purchase_order):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	filters = {"company": company, "supplier": supplier, "docstatus": 1, "is_return": 0}
	if original:
		filters["name"] = original
	elif delivery_note:
		filters["supplier_delivery_note"] = delivery_note
	else:
		frappe.throw(_("Enter the original purchase receipt on workbook row {0}.").format(index))
	sources = frappe.get_list("Purchase Receipt", filters=filters, pluck="name", limit_page_length=2)
	if len(sources) != 1:
		frappe.throw(_("Workbook row {0} must identify one submitted original purchase receipt for this supplier and company.").format(index))
	source = frappe.get_doc("Purchase Receipt", sources[0], for_update=True)
	lines = [line for line in source.items if line.item_code == item_code
		and (not original_item or line.name == original_item)
		and (not warehouse or warehouse in (line.warehouse, line.rejected_warehouse))
		and (not purchase_order or line.purchase_order == purchase_order)]
	if len(lines) != 1:
		frappe.throw(_("Workbook row {0} must identify one original purchase receipt item. Enter the original receipt item ID when needed.").format(index))
	original_line = lines[0]
	from_rejected = bool(warehouse and warehouse == original_line.rejected_warehouse and warehouse != original_line.warehouse)
	selected_children = frappe.flags.selected_children
	try:
		frappe.flags.selected_children = {"items": [original_line.name]}
		doc = make_return_doc("Purchase Receipt", source.name, return_against_rejected_qty=from_rejected)
	finally:
		frappe.flags.selected_children = selected_children
	if not doc.items or flt(original_line.conversion_factor) <= 0:
		frappe.throw(_("The original purchase receipt on workbook row {0} has no returnable quantity.").format(index))
	line = doc.items[0]
	factor = original_line.conversion_factor
	qty_precision, stock_precision = line.precision("qty"), line.precision("stock_qty")
	qty = flt(-abs(qty_source) / factor, qty_precision)
	stock_qty = flt(qty * factor, stock_precision)
	if qty >= 0 or qty < flt(line.qty, qty_precision) or stock_qty != flt(-abs(qty_source), stock_precision):
		frappe.throw(_("The quantity on workbook row {0} exceeds the original receipt's returnable quantity or precision.").format(index))
	line.qty = line.received_qty = qty
	line.stock_qty = line.received_stock_qty = stock_qty
	line.rejected_qty = 0
	line.rejected_warehouse = None
	line.rejected_serial_no = None
	return doc


def _can_import(doctype):
	if doctype in access_policy.ITEM_MASTERS and not access_policy.can_maintain_items():
		return False
	if not doctype or not frappe.db.exists("DocType", doctype):
		return False
	meta = frappe.get_meta(doctype)
	return bool(doctype not in BLOCKED_DOCTYPES and meta.allow_import and frappe.has_permission(doctype, "import"))


def _validate_inline_import_target(doctype):
	"""Validate the target using the same permission boundary as standard Data Import."""
	if not doctype or not frappe.db.exists("DocType", doctype):
		frappe.throw(_("导入目标不存在：{0}").format(doctype or _("未指定")))
	if doctype in BLOCKED_DOCTYPES:
		frappe.throw(_("不允许导入 {0}。").format(doctype))
	meta = frappe.get_meta(doctype)
	if not cint(meta.allow_import):
		frappe.throw(_("表单 {0} 未开启数据导入。").format(doctype))
	if doctype in access_policy.ITEM_MASTERS:
		access_policy.require_item_maintenance()
	if not frappe.has_permission(doctype, "import"):
		frappe.throw(_("当前用户没有 {0} 的导入权限。").format(doctype), frappe.PermissionError)
	return meta


def _get_inline_import_task(data_import, *, for_update=False):
	"""Allow the modal to operate only on its own task (or System Manager tasks)."""
	if not isinstance(data_import, str) or not data_import.strip():
		frappe.throw(_("Invalid import request."))
	doc = frappe.get_doc("Data Import", data_import, for_update=for_update)
	if doc.owner != frappe.session.user and "System Manager" not in frappe.get_roles():
		frappe.throw(_("无权访问此导入任务。"), frappe.PermissionError)
	_validate_inline_import_target(doc.reference_doctype)
	return doc


def _sales_import_job_id(data_import):
	return f"client_akivision.inline_sales_import|{data_import}"


def _inline_import_job_id(doc):
	if _uses_sales_import(doc) and not (_is_inline_delivery_note(doc) or sales_batch.applies(doc)):
		return _sales_import_job_id(doc.name)
	return f"data_import||{doc.name}"


def _inline_import_job_ids(doc):
	job_id = _inline_import_job_id(doc)
	if _is_inline_delivery_note(doc) or sales_batch.applies(doc):
		return (job_id, _sales_import_job_id(doc.name))
	return (job_id,)


def _inline_import_job_state(doc):
	state = None
	for job_id in _inline_import_job_ids(doc):
		current = get_job_status(job_id)
		if current in ("queued", "started"):
			return current
		state = state or current
	return state


def _check_inline_import_idle(doc):
	if any(is_job_enqueued(job_id) for job_id in _inline_import_job_ids(doc)):
		frappe.throw(_("The import is queued or running. Wait for it to finish before changing the file or mapping."))


def _sales_import_logs(doc, *, success_only=False, for_update=False, include_messages=False, include_failure_origin=False):
	filters = {"data_import": doc.name}
	log_from = frappe.parse_json(doc.template_options or "{}").get(SALES_LOG_FROM_KEY)
	if log_from and not success_only:
		filters["creation"] = [">=", log_from]
	if success_only:
		filters["success"] = 1
	fields = ["log_index", "row_indexes", "success"]
	if include_messages:
		fields.append("messages")
	if include_failure_origin:
		log = frappe.qb.DocType("Data Import Log")
		fields.append(Case().when(log.exception.notnull(), 1).else_(0).as_("had_exception"))
	return frappe.db.get_values(
		"Data Import Log", filters, fields,
		as_dict=True, order_by="creation asc", for_update=success_only or for_update,
	)


def _sales_import_outcomes(doc, *, for_update=False, include_messages=False):
	"""Keep the success or the latest failure for each original document in this file."""
	outcomes = {}
	staged = staging.state_of(doc)
	if staged:
		# Revision dates limit failures only. A draft is successful across every subsequent revision.
		for rows in staging.completed_documents(doc, lock=for_update):
			outcomes[rows] = frappe._dict(success=1, row_indexes=json.dumps(rows))
	for log in _sales_import_logs(doc, for_update=for_update, include_messages=include_messages):
		if staged and log.success:
			continue
		rows = tuple(frappe.parse_json(log.row_indexes or "[]") or ())
		key = rows or ("log", log.log_index)
		if key not in outcomes or not outcomes[key].success:
			outcomes[key] = log
	return outcomes.values()


@frappe.whitelist()
def get_import_status(data_import_name: str):
	"""Supply document counts to the standard Data Import form for grouped sales imports."""
	from frappe.core.doctype.data_import.data_import import get_import_status as native_status

	doc = frappe.get_doc("Data Import", data_import_name)
	if not _uses_sales_import(doc) or not (
		staging.state_of(doc) or sales_batch.BATCH in frappe.parse_json(doc.template_options or "{}")
	):
		return native_status(data_import_name)
	doc.check_permission("read")
	outcomes = _sales_import_outcomes(doc)
	success = sum(bool(log.success) for log in outcomes)
	return {"status": doc.status, "total_records": doc.payload_count, "success": success, "failed": len(outcomes) - success}


def _inline_import_has_success(doc):
	return doc.status in ("Success", "Partial Success") or bool(frappe.db.get_value(
		"Data Import Log", {"data_import": doc.name, "success": 1}, "name", for_update=True
	))


def _sales_import_retry_file_message():
	return _("This import has successful rows. Keep its confirmed file and mapping to retry, or start a new import with the remaining rows.")


def _sales_import_changed_message():
	return _("The file, mapping or resolved records have changed since the preview. Reload the file and review the preview again.")


def _save_sales_import_preview(doc, options, *, replacing_file=False):
	previous_revision = options.get(SALES_PREVIEW_KEY)
	has_success = _inline_import_has_success(doc)
	if has_success and not previous_revision:
		frappe.throw(_("This task already has imported rows and has no confirmed preview. Import the remaining rows as a new task."))
	doc.template_options = json.dumps(options, ensure_ascii=False)
	if (has_success and doc.import_type == "Insert New Records" and not options.get(sales_batch.BATCH)
		and doc.status != "Success"):
		legacy = _prepare_sales_import(doc)
		if legacy.revision != previous_revision or not legacy.payloads:
			frappe.throw(_sales_import_retry_file_message())
		rows = [[r.row_number for r in p.rows] for p in legacy.payloads]
		done = sales_batch.successes(doc)
		if not done.issubset({tuple(group) for group in rows}):
			frappe.throw(_sales_import_retry_file_message())
		options[sales_batch.BATCH] = {"legacy_rows": rows}
		doc.template_options = json.dumps(options, ensure_ascii=False)
		upgraded = sales_batch.prepare(doc)
		sales_batch.preserve_legacy_choices(upgraded, legacy, done)
		options[sales_batch.BATCH] = upgraded.manifest
		options[SALES_PREVIEW_KEY] = _import_fingerprint([previous_revision, upgraded.manifest])
		doc.template_options = json.dumps(options, ensure_ascii=False)
	if sales_batch.applies(doc):
		plan = sales_batch.prepare(doc)
		sales_batch.record_preview(doc, options, plan, replacing=replacing_file)
		doc.flags.inline_delivery_note_count = doc.payload_count
		try:
			if replacing_file:
				frappe.db.set_value("Data Import", doc.name, "import_file", doc.import_file, update_modified=False)
			doc.save(ignore_permissions=True)
		finally:
			doc.flags.pop("inline_delivery_note_count", None)
		return _get_inline_import_preview(doc, plan)
	plan = _prepare_sales_import(doc)
	if has_success and plan.revision != previous_revision:
		frappe.throw(_sales_import_retry_file_message())
	if plan.revision != previous_revision or replacing_file:
		options[SALES_LOG_FROM_KEY] = now()
	options[SALES_PREVIEW_KEY] = plan.revision
	doc.template_options = json.dumps(options, ensure_ascii=False)
	doc.template_warnings = ""
	if replacing_file:
		# The new attachment and its mapping are validated and saved in this same
		# transaction. Stage the attachment so Data Import uses the new mapping
		# when its native validation counts payloads.
		frappe.db.set_value("Data Import", doc.name, "import_file", doc.import_file, update_modified=False)
	delivery_count = (len(plan.payloads) if plan.revision else 0) if _is_inline_delivery_note(doc) else None
	doc.flags.inline_delivery_note_count = delivery_count
	doc.flags.saving_sales_preview = True
	try:
		doc.save(ignore_permissions=True)
	finally:
		doc.flags.pop("saving_sales_preview", None)
		doc.flags.pop("inline_delivery_note_count", None)
	if delivery_count is not None and doc.payload_count != delivery_count:
		doc.db_set("payload_count", delivery_count, update_modified=False)
	return _get_inline_import_preview(doc, plan)


FLAT_BOM_HEADERS = ("型号", "层级", "物料名称", "图纸号", "用量")


def _flat_bom_options(doc):
	options = frappe.parse_json(doc.template_options or "{}")
	return options if options.get("import_mode") == "bom_flattened" else None


def _flat_bom_file_rows(import_file, *, use_sniffer=False):
	file_doc = frappe.get_doc("File", {"file_url": import_file})
	content = file_doc.get_content()
	name = file_doc.file_name or import_file
	extension = Path(name).suffix.lower().lstrip(".")
	if extension == "xlsx":
		return read_xlsx_file_from_attached_file(fcontent=content, read_only=True)
	if extension == "xls":
		return read_xls_file_from_attached_file(content)
	if extension == "csv":
		return read_csv_content(content, use_sniffer=use_sniffer)
	frappe.throw(_("BOM 展开表仅支持 CSV、XLS、XLSX 文件。"), frappe.ValidationError)


def _clean_flat_bom_value(value):
	return str(value).strip() if value is not None else ""


def _item_candidates(value):
	value = _clean_flat_bom_value(value)
	if not value:
		return []
	or_filters = [
		["Item", "name", "=", value],
		["Item", "item_code", "=", value],
		["Item", "item_name", "=", value],
	]
	item_meta = frappe.get_meta("Item")
	if item_meta.has_field("custom_engineering_drawing_no"):
		or_filters.append(["Item", "custom_engineering_drawing_no", "=", value])
	fields = ["name", "item_code", "item_name", "stock_uom"]
	for fieldname in ("custom_engineering_drawing_no", "custom_engineering_drawing_revision"):
		if item_meta.has_field(fieldname):
			fields.append(fieldname)
	rows = frappe.get_all(
		"Item",
		filters={"disabled": 0},
		or_filters=or_filters,
		fields=fields,
		limit_page_length=50,
	)
	seen = set()
	rows = [row for row in rows if not (row.name in seen or seen.add(row.name))]
	# A drawing number equal to an item code is an explicit identity mapping.
	# Names and drawing aliases must not make that exact match ambiguous.
	exact = [row for row in rows if row.name == value or row.item_code == value]
	return exact or rows


def _ensure_flat_bom_item(row):
	"""Create a lightweight Item when a BOM component is only present in Excel."""
	candidates = _item_candidates(row.get("drawing_no")) or _item_candidates(row.get("item_name"))
	if len(candidates) == 1:
		return candidates[0]
	item_code = _clean_flat_bom_value(row.get("drawing_no")) or _clean_flat_bom_value(row.get("item_name"))
	if not item_code:
		return None
	existing = frappe.db.get_value("Item", item_code, ["name", "item_code", "item_name", "stock_uom"], as_dict=True)
	if existing:
		return existing
	access_policy.require_item_maintenance()
	group = _first_existing("Item Group", {"is_group": 0}) or _first_existing("Item Group")
	uom = _first_existing("UOM", "Nos") or _first_existing("UOM") or "Nos"
	doc = frappe.get_doc({
		"doctype": "Item",
		"item_code": item_code,
		"item_name": _clean_flat_bom_value(row.get("item_name")) or item_code,
		"item_group": group,
		"stock_uom": uom,
		"is_stock_item": 1,
	})
	if frappe.get_meta("Item").has_field("custom_engineering_drawing_no"):
		doc.custom_engineering_drawing_no = _clean_flat_bom_value(row.get("drawing_no"))
	if frappe.get_meta("Item").has_field("custom_engineering_drawing_revision"):
		doc.custom_engineering_drawing_revision = (
		_clean_flat_bom_value(row.get("drawing_no")).rsplit("-", 1)[-1]
		if "-" in _clean_flat_bom_value(row.get("drawing_no")) else None
	)
	doc.insert()
	return frappe.db.get_value("Item", doc.name, ["name", "item_code", "item_name", "stock_uom"], as_dict=True)


def _flat_bom_preview(import_file, options):
	rows = _flat_bom_file_rows(import_file, use_sniffer=options.get("use_csv_sniffer", False))
	warnings = []
	if not rows:
		return {"custom_mode": "bom_flattened", "data": [], "columns": [], "warnings": [{"type": "error", "message": _("文件没有数据。")}]}
	headers = tuple(_clean_flat_bom_value(value) for value in rows[0][:5])
	if headers != FLAT_BOM_HEADERS:
		return {
			"custom_mode": "bom_flattened",
			"data": [],
			"columns": [],
			"warnings": [{"type": "error", "message": _("BOM 展开表表头必须为：{0}").format(" | ".join(FLAT_BOM_HEADERS))}],
		}
	data_rows = []
	for index, raw in enumerate(rows[1:], start=2):
		values = list(raw[:5]) + [None] * max(0, 5 - len(raw))
		if not any(_clean_flat_bom_value(value) for value in values):
			continue
		model, level, item_name, drawing_no, qty = (_clean_flat_bom_value(value) for value in values[:5])
		try:
			level_number = int(float(level))
		except (TypeError, ValueError):
			level_number = None
			warnings.append({"type": "error", "message": _("第 {0} 行层级必须是整数。 ").format(index)})
		try:
			qty_number = float(qty)
		except (TypeError, ValueError):
			qty_number = None
			warnings.append({"type": "error", "message": _("第 {0} 行用量必须是数字。 ").format(index)})
		if not model or not item_name or not drawing_no:
			warnings.append({"type": "error", "message": _("第 {0} 行的型号、物料名称、图纸号不能为空。 ").format(index)})
		if qty_number is not None and qty_number <= 0:
			warnings.append({"type": "error", "message": _("第 {0} 行用量必须大于 0。 ").format(index)})
		if level_number not in (0, 1):
			warnings.append({"type": "error", "message": _("第 {0} 行层级只能是 0 或 1；多层结构请拆分子 BOM。 ").format(index)})
		data_rows.append({"excel_row": index, "model": model, "level": level_number, "item_name": item_name, "drawing_no": drawing_no, "qty": qty_number})
	if sum(row["level"] == 0 for row in data_rows) != 1:
		warnings.append({"type": "error", "message": _("文件必须且只能有一行层级为 0 的顶层型号。 ")})
	root = next((row for row in data_rows if row["level"] == 0), None)
	components = [row for row in data_rows if row["level"] == 1]
	if root:
		root_candidates = _item_candidates(root["model"])
		if len(root_candidates) != 1:
			warnings.append({"type": "error", "message": _("顶层型号 {0} 无法唯一匹配启用物料。 ").format(root["model"])})
		else:
			root["item"] = root_candidates[0]
	for row in components:
		candidates = _item_candidates(row["drawing_no"]) or _item_candidates(row["item_name"])
		row["item"] = _ensure_flat_bom_item(row)
		if not row["item"]:
			warnings.append({"type": "error", "message": _("第 {0} 行无法创建物料：{1}。 ").format(row["excel_row"], row["item_name"])})
	company = _clean_flat_bom_value(options.get("company")) or _first_existing("Company")
	if not company:
		warnings.append({"type": "error", "message": _("请在导入窗口选择公司。 ")})
	elif not frappe.db.exists("Company", company):
		warnings.append({"type": "error", "message": _("公司不存在：{0}。 ").format(company)})
	quantity = options.get("quantity") or 1
	try:
		quantity = float(quantity)
	except (TypeError, ValueError):
		quantity = None
	if quantity is None or quantity <= 0:
		warnings.append({"type": "error", "message": _("BOM 生产数量必须大于 0。 ")})
	if root and root.get("item") and frappe.db.exists("BOM", {"item": root["item"].name, "docstatus": ["<", 2]}):
		warnings.append({"type": "error", "message": _("型号 {0} 已存在 BOM，不能直接覆盖。 ").format(root["model"])})
	preview_rows = []
	for row in data_rows:
		item = row.get("item") or {}
		preview_rows.append([
			row["excel_row"], row["model"], row["level"], row["item_name"], row["drawing_no"], row["qty"],
			item.get("item_code", ""), item.get("stock_uom", ""),
			"已匹配" if item else "待匹配",
		])
	return {
		"custom_mode": "bom_flattened",
		"summary": {"root": root["model"] if root else "", "components": len(components), "company": company, "quantity": quantity},
		"data": preview_rows,
		"columns": [{"header_title": title} for title in ("Excel 行号", "型号", "层级", "物料名称", "图纸号", "用量", "匹配物料编码", "单位", "匹配状态")],
		"warnings": warnings,
		"import_log": [],
		"payload_count": 1,
		"_rows": data_rows,
	}


def _run_flat_bom_import(doc):
	options = _flat_bom_options(doc) or {}
	# Tasks created before company auto-selection may have an empty option.
	# Resolve the first available company at execution time as well.
	if not _clean_flat_bom_value(options.get("company")):
		options["company"] = _first_existing("Company")
	preview = _flat_bom_preview(doc.import_file, options)
	warnings = [warning for warning in preview.get("warnings", []) if warning.get("type") != "info"]
	if warnings:
		doc.db_set("template_warnings", json.dumps(warnings, ensure_ascii=False))
		doc.db_set("status", "Error")
		return {"queued": False, "name": doc.name, "status": "Error"}
	root = next(row for row in preview["_rows"] if row["level"] == 0)
	bom = frappe.new_doc("BOM")
	bom.item = root["item"].name
	bom.custom_excel_model = root["model"]
	bom.custom_excel_item_name = root["item_name"]
	bom.custom_excel_drawing_no = root["drawing_no"]
	bom.company = options["company"]
	bom.quantity = preview["summary"]["quantity"]
	bom.is_active = 1
	bom.is_default = cint(options.get("is_default"))
	for row in preview["_rows"]:
		if row["level"] != 1:
			continue
		bom.append("items", {
			"item_code": row["item"].name,
			"item_name": row["item_name"],
			"custom_excel_model": row["model"],
			"custom_excel_item_name": row["item_name"],
			"custom_excel_drawing_no": row["drawing_no"],
			"custom_excel_level": row["level"],
			"custom_engineering_drawing_no": row["drawing_no"],
			"qty": row["qty"],
			"uom": row["item"].stock_uom,
			"custom_import_level": row["level"],
		})
	bom.flags.updater_reference = {"doctype": "Data Import", "docname": doc.name, "label": _("via BOM 展开表导入")}
	bom.insert()
	from frappe.core.doctype.data_import.importer import create_import_log
	create_import_log(doc.name, 0, {"success": True, "docname": bom.name, "row_indexes": [row["excel_row"] for row in preview["_rows"]]})
	doc.db_set("payload_count", 1)
	doc.db_set("status", "Success")
	return {"queued": False, "name": doc.name, "status": "Success", "docname": bom.name}


def _effective_import_type(doc):
	if doc.reference_doctype in FIXED_IMPORTERS and doc.import_type == _frappe_importer.INSERT:
		if frappe.parse_json(doc.template_options or "{}").get("aki_upsert"):
			return UPSERT
	return doc.import_type


def _native_import_type(doctype, import_type):
	if import_type in (_frappe_importer.INSERT, _frappe_importer.UPDATE):
		return import_type
	if import_type == UPSERT and doctype in FIXED_IMPORTERS:
		return _frappe_importer.INSERT
	frappe.throw(_("无效的导入方式。"))


def _fixed_importer(doc, url, import_type):
	if config := FIXED_IMPORTERS.get(doc.reference_doctype):
		if config[1].matches(url, use_sniffer=doc.use_csv_sniffer):
			return config[1]
	if import_type == UPSERT:
		frappe.throw(_("Use the recommended template for this import method."))


def _inline_task_name(doctype, request_key):
	if not isinstance(request_key, str) or not re.fullmatch(r"[0-9a-f]{32}", request_key):
		frappe.throw(_("Invalid import request."))
	identity = hashlib.sha256(f"{frappe.session.user}\0{doctype}\0{request_key}".encode()).hexdigest()[:24]
	return f"{doctype} Import {identity}"


@frappe.whitelist()
def create_inline_import(
	doctype, import_type="Insert New Records", mute_emails=1, submit_after_import=0,
	import_mode="standard", company=None, quantity=1, is_default=0, request_key=None, google_sheets_url=None, legacy_company=None,
):
	"""Create a standard Data Import task without navigating to its form route."""
	meta = _validate_inline_import_target(doctype)
	native_type = _native_import_type(doctype, import_type)
	if google_sheets_url and (import_type == UPSERT or import_mode != "standard"):
		frappe.throw(_("Select a standard import method for Google Sheets."))
	if cint(submit_after_import) and not meta.is_submittable:
		frappe.throw(_("{0} 不是可提交表单，不能导入后自动提交。").format(doctype))

	task_name = None
	if request_key is not None:
		task_name = _inline_task_name(doctype, request_key)
		if frappe.cache.get_value(f"discarded_import:{task_name}"):
			frappe.throw(_("This upload has been cleared."))
		if frappe.db.exists("Data Import", task_name):
			task = _get_inline_import_task(task_name)
			return {"name": task.name, "doctype": doctype, "is_submittable": bool(meta.is_submittable)}

	doc = frappe.new_doc("Data Import")
	doc.reference_doctype = doctype
	doc.import_type = native_type
	doc.google_sheets_url = google_sheets_url
	doc.mute_emails = cint(mute_emails)
	doc.submit_after_import = cint(submit_after_import)
	options = {}
	if legacy_company and doctype in legacy_ledger.COMPANY_LEDGERS:
		options["legacy_company"] = legacy_ledger.resolve_company(None, legacy_company)
	if import_type == UPSERT:
		options["aki_upsert"] = True
	if doctype == "Delivery Note" and not google_sheets_url:
		options[INLINE_DELIVERY_NOTE_KEY] = True
	if doctype == "BOM" and import_mode == "bom_flattened":
		options.update({
			"import_mode": "bom_flattened",
			"company": company or "",
			"quantity": quantity or 1,
			"is_default": cint(is_default),
		})
	if task_name:
		frappe.db.savepoint("create_inline_import")
	try:
		doc.insert(ignore_permissions=True, set_name=task_name)
	except frappe.DuplicateEntryError:
		if not task_name:
			raise
		frappe.db.rollback(save_point="create_inline_import")
		task = _get_inline_import_task(task_name, for_update=True)
		return {"name": task.name, "doctype": doctype, "is_submittable": bool(meta.is_submittable)}
	if task_name and frappe.cache.get_value(f"discarded_import:{task_name}", use_local_cache=False):
		frappe.throw(_("This upload has been cleared."))
	if options:
		doc.db_set("template_options", json.dumps(options), update_modified=False)
	return {"name": doc.name, "doctype": doctype, "is_submittable": bool(meta.is_submittable)}


@frappe.whitelist()
def download_customer_import_template(columns=None):
	_validate_inline_import_target("Customer")
	from frappe.utils.xlsxutils import make_xlsx
	from client_akivision.utils.customer_excel_import import template_headers
	frappe.response["filename"] = "客户清单.xlsx"
	frappe.response["filecontent"] = make_xlsx([list(template_headers(columns))], "客户清单").getvalue()
	frappe.response["type"] = "binary"


@frappe.whitelist()
def download_supplier_import_template(columns=None):
	_validate_inline_import_target("Supplier")
	from frappe.utils.xlsxutils import make_xlsx
	from client_akivision.utils.supplier_excel_import import template_headers
	frappe.response["filename"] = "供应商清单.xlsx"
	frappe.response["filecontent"] = make_xlsx([list(template_headers(columns))], "供应商清单").getvalue()
	frappe.response["type"] = "binary"


@frappe.whitelist()
def download_item_import_template():
	_validate_inline_import_target("Item")
	from frappe.utils.xlsxutils import make_xlsx
	from client_akivision.utils.item_excel_import import template_headers
	frappe.response["filename"] = "物料清单.xlsx"
	frappe.response["filecontent"] = make_xlsx([list(template_headers())], "物料清单").getvalue()
	frappe.response["type"] = "binary"


@frappe.whitelist()
def preview_inline_import(
	data_import,
	import_file,
	import_type=None,
	mute_emails=1,
	submit_after_import=0,
	import_mode="standard",
	company=None,
	quantity=1,
	is_default=0,
	use_csv_sniffer=None, custom_delimiters=None, delimiter_options=None, legacy_company=None,
):
	"""Save the uploaded file and return the standard importer preview for the modal."""
	doc = _get_inline_import_task(data_import, for_update=True)
	staging.use_workspace(doc)
	previous_type = _effective_import_type(doc)
	import_type = import_type or previous_type
	native_type = _native_import_type(doc.reference_doctype, import_type)
	meta = _validate_inline_import_target(doc.reference_doctype)
	if cint(submit_after_import) and not meta.is_submittable:
		frappe.throw(_("{0} 不是可提交表单，不能导入后自动提交。").format(doc.reference_doctype))
	_check_inline_import_idle(doc)
	_readable_import_file(import_file)
	previous_csv = (doc.use_csv_sniffer, doc.custom_delimiters, doc.delimiter_options)
	if use_csv_sniffer is not None:
		doc.use_csv_sniffer = cint(use_csv_sniffer)
	if custom_delimiters is not None:
		doc.custom_delimiters = cint(custom_delimiters)
		doc.delimiter_options = (delimiter_options if doc.custom_delimiters else None) or doc.meta.get_field("delimiter_options").default
	if previous_csv != (doc.use_csv_sniffer, doc.custom_delimiters, doc.delimiter_options) and _inline_import_has_success(doc):
		frappe.throw(_sales_import_retry_file_message())
	same_file = doc.import_file == import_file
	doc.import_file = import_file
	doc.set_delimiters_flag()
	if doc.reference_doctype == "BOM" and import_mode == "bom_flattened":
		if import_type != "Insert New Records":
			frappe.throw(_("BOM 展开表直接导入仅支持新建模式。"), frappe.ValidationError)
		options = {
			"import_mode": "bom_flattened",
			"use_csv_sniffer": doc.use_csv_sniffer,
			"company": company or "",
			"quantity": quantity or 1,
			"is_default": cint(is_default),
		}
		doc.db_set("import_type", import_type)
		doc.db_set("mute_emails", cint(mute_emails))
		doc.db_set("submit_after_import", cint(submit_after_import))
		doc.db_set({"import_file": import_file, "use_csv_sniffer": doc.use_csv_sniffer,
			"custom_delimiters": doc.custom_delimiters, "delimiter_options": doc.delimiter_options})
		doc.db_set("template_options", json.dumps(options, ensure_ascii=False))
		preview = _flat_bom_preview(import_file, options)
		doc.db_set("payload_count", preview.get("payload_count", 1))
		preview.pop("_rows", None)
		return preview

	if _inline_import_has_success(doc):
		if (
			not same_file or previous_type != import_type or cint(doc.mute_emails) != cint(mute_emails)
			or cint(doc.submit_after_import) != cint(submit_after_import)
		):
			frappe.throw(_sales_import_retry_file_message())
	doc.import_type = native_type
	doc.flags.inline_preview = True
	doc.mute_emails = cint(mute_emails)
	doc.submit_after_import = cint(submit_after_import)
	doc.template_warnings = ""
	options = frappe.parse_json(doc.template_options or "{}")
	if doc.reference_doctype in legacy_ledger.COMPANY_LEDGERS and legacy_company is not None:
		if (options.get("legacy_company") or "") != legacy_company and _inline_import_has_success(doc):
			frappe.throw(_sales_import_retry_file_message())
		if legacy_company:
			options["legacy_company"] = legacy_ledger.resolve_company(None, legacy_company)
		else:
			options.pop("legacy_company", None)
	options.pop("aki_upsert", None)
	if doc.reference_doctype == "Purchase Receipt" and not same_file:
		options.pop(legacy_ledger.RECEIPT_DIGEST, None)
		options.pop(legacy_ledger.RECEIPT_DEFAULT_COMPANY, None)
	if fixed := _fixed_importer(doc, import_file, import_type):
		options = {"import_mode": FIXED_IMPORTERS[doc.reference_doctype][0]}
		if import_type == UPSERT:
			options["aki_upsert"] = True
		doc.save(ignore_permissions=True)
		doc.db_set("template_options", json.dumps(options))
		return fixed.preview(import_file, import_type, use_sniffer=doc.use_csv_sniffer)
	if doc.reference_doctype in FIXED_IMPORTERS:
		options.pop("import_mode", None)
	if not options.get("import_mode"):
		sales_insert = sales_batch.applies(doc)
		if sales_insert:
			sales_batch.source_file(doc)
			doc.set_delimiters_flag()
		column_map = _source_column_map(doc.reference_doctype, import_file, sales_insert=sales_insert, use_sniffer=doc.use_csv_sniffer)
		if same_file:
			column_map.update(options.get("column_to_field_map") or {})
		options["column_to_field_map"] = column_map
		if _uses_sales_import(doc):
			return _save_sales_import_preview(doc, options, replacing_file=not same_file)
		computed_options = json.dumps(options, ensure_ascii=False)
		doc.template_options = computed_options
		doc.save(ignore_permissions=True)
		# DataImport.validate clears options when the uploaded file changes;
		# persist the computed mapping after that validation step.
		doc.db_set("template_options", computed_options)
		doc.template_options = computed_options
	if doc.reference_doctype == "Contact":
		doc.template_options = json.dumps(
			_contact_template_options(import_file, import_type, doc.template_options, use_sniffer=doc.use_csv_sniffer),
			ensure_ascii=False,
		)
		doc.save(ignore_permissions=True)
	return _get_inline_import_preview(doc)


@frappe.whitelist()
def update_inline_import_template_options(data_import, template_options):
	"""Persist column remapping made from the modal preview."""
	doc = _get_inline_import_task(data_import, for_update=True)
	staging.use_workspace(doc)
	_check_inline_import_idle(doc)
	options = frappe.parse_json(template_options or "{}")
	if not isinstance(options, dict):
		frappe.throw(_("导入列映射格式无效。"))
	column_map = options.get("column_to_field_map", {})
	if not isinstance(column_map, dict):
		frappe.throw(_("导入列映射格式无效。"))
	current = frappe.parse_json(doc.template_options or "{}")
	previous_map = current.get("column_to_field_map") or {}
	current["column_to_field_map"] = {**previous_map, **column_map}
	if previous_map != current["column_to_field_map"] and _inline_import_has_success(doc):
		frappe.throw(_sales_import_retry_file_message())
	if _uses_sales_import(doc):
		return _save_sales_import_preview(doc, current)
	doc.template_options = json.dumps(current, ensure_ascii=False)
	doc.template_warnings = ""
	doc.save(ignore_permissions=True)
	return _get_inline_import_preview(doc)


@frappe.whitelist(methods=["POST"])
def confirm_sales_import_review(data_import: str, review_revision: str, review_id: str):
	"""Approve one currently visible decision without altering the frozen source or row groups."""
	doc = _get_inline_import_task(data_import, for_update=True)
	staging.use_workspace(doc)
	doc.check_permission("write")
	_check_inline_import_idle(doc)
	options = frappe.parse_json(doc.template_options or "{}")
	if not options.get(sales_batch.BATCH) or not sales_batch.applies(doc):
		frappe.throw(_sales_import_changed_message())
	plan = sales_batch.apply_approval(doc, sales_batch.prepare(doc))
	if plan.review_revision != review_revision or not any(r["id"] == review_id for r in plan.pending_reviews):
		frappe.throw(_sales_import_changed_message())
	plan.decisions[review_id] = {"user": frappe.session.user, "time": now()}
	options[sales_batch.DECISIONS] = plan.decisions
	options[SALES_PREVIEW_KEY] = _import_fingerprint([review_revision, review_id])
	doc.db_set("template_options", json.dumps(options, ensure_ascii=False))
	return _get_inline_import_preview(doc, sales_batch.apply_approval(doc, plan))


@frappe.whitelist()
def start_inline_import(data_import, preview_revision=None):
	"""Queue the import task while keeping the user on the current list view."""
	doc = _get_inline_import_task(data_import, for_update=True)
	staging.use_workspace(doc)
	if not doc.import_file:
		frappe.throw(_("请先上传 CSV 或 Excel 文件。"))
	reply = {"queued": True, "name": doc.name}
	if any(is_job_enqueued(job_id) for job_id in _inline_import_job_ids(doc)):
		return reply
	if doc.status not in ("Pending", "Partial Success", "Error", "Timed Out"):
		frappe.throw(_("当前导入任务状态为 {0}，不能重复启动。").format(doc.status))
	if _flat_bom_options(doc):
		doc.set_delimiters_flag()
		return _run_flat_bom_import(doc)
	if _effective_import_type(doc) == UPSERT:
		doc.set_delimiters_flag()
		_fixed_importer(doc, doc.import_file, UPSERT)
	sales_options = {}
	if (_uses_sales_import(doc) and doc.import_type == "Insert New Records" and not sales_batch.applies(doc)
		and _inline_import_has_success(doc)):
		frappe.throw(_sales_import_changed_message())
	if sales_batch.applies(doc):
		sales_options["sales_preview_revision"] = sales_batch.check_start(doc, preview_revision)
	elif _uses_sales_import(doc):
		approved = frappe.parse_json(doc.template_options or "{}").get(SALES_PREVIEW_KEY)
		if preview_revision and preview_revision != approved:
			frappe.throw(_sales_import_changed_message())
		plan = _prepare_sales_import(doc)
		if plan.warnings:
			frappe.throw(plan.warnings[0]["message"])
		if not approved or plan.revision != approved:
			frappe.throw(_sales_import_changed_message())
		sales_options["sales_preview_revision"] = approved
	elif source := _completed_receipt_source(doc):
		_check_receipt_source(source, legacy_ledger.file_digest(_readable_import_file(doc.import_file).get_content()))
	elif importer := _document_importer(doc):
		warnings = _document_import_warnings(importer)
		if warnings:
			frappe.throw(warnings[0]["message"])
	elif _inline_import_has_success(doc):
		frappe.throw(_("This import has successful rows. Start a new task containing only the remaining rows."))
	return _enqueue_inline_job(doc, **sales_options)


def _enqueue_inline_job(doc, **sales_options):
	# Publish the job under the same row lock used by edits and starts.
	frappe.enqueue(
		"client_akivision.client_akivision.api.data_import.run_inline_import",
		queue="long",
		data_import=doc.name,
		job_id=_inline_import_job_id(doc),
		deduplicate=True,
		**sales_options,
	)
	return {"queued": True, "name": doc.name}


def _import_customer_row(importer, payload):
	from client_akivision.utils.customer_numbering import CODE_FIELD

	row = payload.doc
	customer_id = _excel_text(row.get("name"))
	code = _excel_text(row.get(CODE_FIELD))
	name_by_code = frappe.db.get_value("Customer", {CODE_FIELD: code}, "name") if code else None
	name_by_code = name_by_code or temporary_customer.original_number_match(code)
	identifier = customer_id or code
	name_by_id = frappe.db.exists("Customer", identifier) if identifier else None
	name_by_id = name_by_id or temporary_customer.original_number_match(identifier)
	if name_by_code and (customer_id or name_by_id) and name_by_id != name_by_code:
		frappe.throw(_("The imported Customer ID and customer number refer to different records."))
	if existing_name := name_by_code or name_by_id:
		if code and not name_by_code and code != existing_name:
			frappe.throw(_("The imported Customer ID and customer number refer to different records."))
		customer = frappe.get_doc("Customer", existing_name)
		# The insert template includes defaults for fields omitted from the source row.
		source = payload.rows[0]
		columns = source.header.get_columns(source.header.get_column_indexes("Customer"))
		fields = {column.df.fieldname for column in columns if source.get(column.index) not in (None, "")}
		fields.update(table.fieldname for _, table in source.header.doctypes if table and row.get(table.fieldname))
		# A native update payload already contains the current ID. Use the source identifiers
		# to recognize the old short name without overwriting the confirmed formal title.
		raw = importer.import_file.raw_data[source.index]
		if any(temporary_customer.historical_short_name(customer, raw[col.index], row.get("customer_name"))
			for col in columns if col.df.fieldname in {"name", CODE_FIELD}):
			fields.discard("customer_name")
		customer.update({
			field: row[field]
			for field in fields.difference({"name", CODE_FIELD})
			if row.get(field) is not None
		})
		return customer.save()

	row.customer_type = row.get("customer_type") or "Company"
	row.customer_group = row.get("customer_group") or _first_existing("Customer Group", {"is_group": 0})
	row.territory = row.get("territory") or _first_existing("Territory", {"is_group": 0})
	previous = frappe.flags.in_import
	frappe.flags.in_import = True
	try:
		if importer.import_type == "Insert or Update Records":
			return importer.insert_record(row)
		return importer.process_doc(row)
	finally:
		frappe.flags.in_import = previous


def _fail_sales_import(doc, warnings):
	doc.db_set({"template_warnings": json.dumps(warnings, ensure_ascii=False), "status": "Error"})
	_publish_inline_delivery_note_result(doc)
	return {"name": doc.name, "status": "Error"}


def _publish_inline_delivery_note_result(doc):
	if _is_inline_delivery_note(doc) or sales_batch.BATCH in frappe.parse_json(doc.template_options or "{}"):
		frappe.publish_realtime(
			"data_import_refresh", {"data_import": doc.name}, doctype=doc.doctype, docname=doc.name, after_commit=True,
		)


def _lock_import_finished_goods(codes):
	if not frappe.has_permission("Item", "read"):
		return []
	items = frappe.qb.get_query(
		"Item", fields=["name", "item_group", "disabled"], filters={"name": ["in", codes]},
		order_by="name asc", ignore_permissions=False, for_update=True,
	).run(as_dict=True)
	return [item for item in items if item.item_group == FINISHED_GOODS_ITEM_GROUP and not item.disabled]


def _validate_sales_order_items_before_save(importer, payload):
	row_number = payload.rows[0].row_number
	order_name = payload.doc.get("name")
	items = payload.doc.get("items") or []
	if items and order_name and importer.import_type == _frappe_importer.UPDATE:
		order = frappe.get_doc("Sales Order", order_name, for_update=True)
		order.check_permission("write")
		existing = {item.name: item.item_code for item in order.items}
		if any(existing.get(item.get("name")) not in (None, item.get("item_code")) for item in items):
			frappe.throw(_("The items on the Sales Order at row {0} have changed. Reload the import preview.").format(row_number))

	codes = sorted({code for row in payload.rows if (code := getattr(row, "resolved_item_code", None))})
	if not codes:
		return
	# Check the current Item records and hold their locks until this order and its import log commit.
	if len(_lock_import_finished_goods(codes)) != len(codes):
		frappe.throw(_(
			"The Sales Order at row {0} contains an item that is no longer an enabled finished good you can access."
		).format(row_number))


def _validate_delivery_note_models_before_save(payload):
	matches = [
		(row.row_number, *match) for row in payload.rows
		if (match := getattr(row, "delivery_note_model_match", None))
	]
	if not matches:
		return
	models = sorted({model for _, model, _ in matches})
	unmatched = set()
	# Lock the lookups themselves so they read current candidates, including any new matches.
	try:
		_resolve_sales_import_item_codes(models, unmatched=unmatched, for_update=True)
		resolved = _resolve_finished_goods(unmatched, "custom_internal_model", for_update=True)
	except frappe.QueryDeadlockError as error:
		# MariaDB snapshot isolation may reject a lock on a newer row version.
		if frappe.db.db_type == "mariadb" and getattr(error.__cause__, "args", ())[:1] == (ER.CHECKREAD,):
			frappe.throw(_sales_import_changed_message())
		raise
	for row_number, model, code in matches:
		if resolved.get(model) != code:
			frappe.throw(_(
				"The item match for internal model {0} in Excel row {1} has changed. Reload the import preview."
			).format(escape_html(model), row_number))


def run_inline_import(data_import, sales_preview_revision=None):
	"""Run the standard importer with Excel-specific defaults and idempotent masters."""
	from frappe.core.doctype.data_import.importer import create_import_log

	doc = _get_inline_import_task(data_import, for_update=True)
	sales_history.require_unarchived(doc)
	if sales_preview_revision and not _uses_sales_import(doc):
		return _fail_sales_import(doc, [_sales_import_warning(_sales_import_changed_message())])
	if doc.status == "Success":
		return {"name": doc.name, "status": doc.status}
	staging.check_worker(doc, sales_preview_revision)
	if (_uses_sales_import(doc) and doc.import_type == "Insert New Records" and not sales_batch.applies(doc)
		and _inline_import_has_success(doc)):
		return _fail_sales_import(doc, [_sales_import_warning(_sales_import_changed_message())])
	if sales_batch.applies(doc):
		muted, importing = frappe.flags.mute_emails, frappe.flags.in_import
		try:
			frappe.flags.mute_emails, frappe.flags.in_import = doc.mute_emails, True
			return sales_batch.run(doc, sales_preview_revision)
		finally:
			frappe.flags.mute_emails, frappe.flags.in_import = muted, importing
	doc.set_delimiters_flag()
	import_type = _effective_import_type(doc)
	if fixed := _fixed_importer(doc, doc.import_file, import_type):
		return fixed.run(doc, import_type)
	if _completed_receipt_source(doc):
		return _run_row_based_import(doc)
	if importer := _document_importer(doc):
		import_pacing.pace_native_rows(importer, inline=True).import_data()
		return {"name": doc.name, "status": doc.status}
	if doc.reference_doctype in ("Sample Loan In", "Sample Loan Out") and doc.import_file and doc.import_type == "Insert New Records":
		matrix = _raw_excel_matrix(doc.import_file, use_sniffer=doc.use_csv_sniffer)
		populated = (i for i, row in enumerate(matrix) if any(_excel_text(v) for v in row))
		first = next(populated, None)
		header = {_excel_text(v) for v in matrix[first]} if first is not None else set()
		if sample_loan_excel.is_legacy_ledger(header):
			try:
				result = import_sample_loan_excel(doc.import_file, doctype=doc.reference_doctype, use_sniffer=doc.use_csv_sniffer)
			except frappe.ValidationError as exc:
				doc.db_set({"status": "Error", "template_warnings": frappe.as_json([{"message": str(exc)}])})
				return {"name": doc.name, "status": "Error"}
			for index, (row, name) in enumerate(zip(populated, result["names"], strict=True)):
				create_import_log(doc.name, index, {"success": True, "docname": name, "row_indexes": [row + 1]})
			doc.db_set({"status": "Success", "payload_count": result["count"], "template_warnings": ""})
			return {"name": doc.name, **result}
	if doc.reference_doctype == "Purchase Order":
		return _run_purchase_order_import(doc)
	if doc.reference_doctype in ("Payment Terms Template", "Payment Entry", "Stock Entry", "Purchase Receipt"):
		return _run_row_based_import(doc)
	sales_import = _uses_sales_import(doc)
	successful_rows = set()
	if sales_import:
		approved = frappe.parse_json(doc.template_options or "{}").get(SALES_PREVIEW_KEY)
		if sales_preview_revision and sales_preview_revision != approved:
			return _fail_sales_import(doc, [_sales_import_warning(_sales_import_changed_message())])
		try:
			plan = _prepare_sales_import(doc)
		except frappe.ValidationError as error:
			return _fail_sales_import(doc, [_sales_import_warning(str(error))])
		except (BadZipFile, FileNotFoundError):
			return _fail_sales_import(doc, [_sales_import_warning(_sales_import_changed_message())])
		if plan.warnings:
			return _fail_sales_import(doc, plan.warnings)
		if not approved or plan.revision != approved:
			return _fail_sales_import(doc, [_sales_import_warning(_sales_import_changed_message())])
		importer, raw_payloads = plan.importer, plan.payloads
		successful_rows = {
			row for log in _sales_import_logs(doc, success_only=True)
			for row in (frappe.parse_json(log.row_indexes or "[]") or [])
		}
		for payload in raw_payloads:
			row_numbers = {row.row_number for row in payload.rows}
			if successful_rows.intersection(row_numbers) and not row_numbers.issubset(successful_rows):
				return _fail_sales_import(doc, [_sales_import_warning(_sales_import_retry_file_message())])
		doc.db_set("template_warnings", "")
	else:
		doc.set_delimiters_flag()
		importer = doc.get_importer()
		if doc.reference_doctype in sample_loan_excel.DOCTYPES:
			for warning in importer.import_file.get_warnings():
				if warning.get("code") == "sample_number_format":
					frappe.throw(warning["message"])
		raw_payloads = importer.import_file.get_payloads_for_import()
	if doc.reference_doctype == "Item":
		raw_payloads = _apply_item_source_values(raw_payloads, doc.import_file or "", use_sniffer=doc.use_csv_sniffer)
	payloads = raw_payloads if sales_import else _normalize_import_payloads(
		doc.reference_doctype, raw_payloads, doc.import_file or "", import_type=doc.import_type,
	)
	doc.db_set("payload_count", len(payloads))
	pacing = import_pacing.for_job(sum(len(payload.rows) for payload in payloads))
	logs = []
	for index, payload in enumerate(payloads):
		row_indexes = [row.row_number for row in payload.rows]
		if successful_rows.intersection(row_indexes):
			logs.append(True)
			continue
		try:
			if not payload.doc:
				frappe.throw(_("第 {0} 行无法生成主表数据，请检查字段映射。 ").format(row_indexes[0]))
			# Purchase workbooks often contain a trailing summary/blank row. Do
			# not create an invalid empty order for it.
			if doc.reference_doctype == "Purchase Order" and (not payload.doc.get("supplier") or not payload.doc.get("items")):
				create_import_log(doc.name, index, {"success": True, "docname": "Skipped blank purchase row", "row_indexes": row_indexes})
				logs.append(True)
				continue
			if doc.reference_doctype in ("Supplier", "Payment Terms Template", "Project"):
				_validate_master_identity(importer, payload.doc)
			if doc.reference_doctype == "Customer":
				created = _import_customer_row(importer, payload)
			elif doc.reference_doctype == "Item":
				created = _import_item_row(importer, payload.doc)
			else:
				if sales_import and doc.reference_doctype == "Sales Order":
					_validate_sales_order_items_before_save(importer, payload)
				elif sales_import and doc.reference_doctype == "Delivery Note":
					_validate_delivery_note_models_before_save(payload)
				created = importer.process_doc(payload.doc)
			create_import_log(doc.name, index, {"success": True, "docname": created.name, "row_indexes": row_indexes})
			logs.append(True)
			frappe.db.commit()
		except Exception as error:
			frappe.db.rollback()
			if sales_import and isinstance(error, (frappe.QueryDeadlockError, frappe.QueryTimeoutError, frappe.RetryBackgroundJobError)):
				raise
			messages = frappe.local.message_log
			if _is_inline_delivery_note(doc) and isinstance(error, frappe.ValidationError):
				message = re.sub(r"<br\s*/?>", " ", str(error), flags=re.IGNORECASE)
				messages = [{
					"message": escape_html(unescape(strip_html(message))),
					"inline_delivery_note_validation": True,
				}]
			create_import_log(doc.name, index, {
				"success": False, "exception": frappe.get_traceback(), "messages": messages, "row_indexes": row_indexes,
			})
			frappe.clear_messages()
			logs.append(False)
		else:
			if pacing:
				pacing.after_commit()
	status = "Success" if logs and all(logs) else ("Partial Success" if any(logs) else "Error")
	doc.db_set({"status": status, "payload_count": len(payloads)})
	_publish_inline_delivery_note_result(doc)
	return {"name": doc.name, "status": status}


def _validate_master_identity(importer, values):
	field = {"Supplier": "custom_supplier_code", "Payment Terms Template": "custom_mode_code",
		"Project": "custom_project_code"}[importer.doctype]
	code = _excel_text(values.get(field))
	if not code:
		return
	matches = frappe.get_all(importer.doctype, filters={field: code}, pluck="name", limit=2, for_update=True)
	if not matches:
		return
	id_field = _frappe_importer.get_id_field(importer.doctype).fieldname
	if len(matches) != 1 or importer.import_type != _frappe_importer.UPDATE or matches[0] != values.get(id_field):
		frappe.throw(_("The business code is already in use. To update a record, use its matching ID."))


def _import_item_row(importer, values):
	access_policy.require_item_maintenance()
	frappe.has_permission("Item", "import", throw=True)
	item_code = values.get("item_code")
	if importer.import_type == "Insert New Records":
		if item_code and frappe.db.exists("Item", {"item_code": item_code}):
			frappe.throw(_("Item {0} already exists. Use Update Existing Records.").format(item_code))
	elif importer.import_type == "Update Existing Records":
		values = frappe._dict({fieldname: value for fieldname, value in values.items() if value not in (None, "")})
		# Historical product and stock workbooks identify the item by its
		# code. The standard updater uses the DocType's ID field.
		id_field = _frappe_importer.get_id_field("Item").fieldname
		if not values.get(id_field) and item_code:
			values[id_field] = frappe.db.get_value("Item", {"item_code": item_code}, "name")
	else:
		frappe.throw(_("Use the three-column item template for inserting or updating records together."))
	return importer.process_doc(values)

def _sample_opening_balance(row):
	from math import isfinite

	status = _excel_text(row.get("状态"))
	raw_returned = _row_value(row, "归还数量", "已还数量", "已归还数量")
	closed = status in ("已归还", "已还", "Returned")
	try:
		qty = float(_row_value(row, "借出数量", "借回数量", "数量"))
		returned = float(raw_returned) if raw_returned is not None else (qty if closed else 0)
	except (TypeError, ValueError):
		frappe.throw(_("Enter valid loan and return quantities in the workbook."))
	if not isfinite(qty) or not isfinite(returned) or qty <= 0 or not 0 <= returned <= qty:
		frappe.throw(_("Enter valid loan and return quantities in the workbook."))
	if (closed and returned != qty) or (status in ("部分归还", "部分已还", "Partially Returned") and not 0 < returned < qty):
		frappe.throw(_("The workbook return quantity does not match the historical status."))
	actual = _row_value(row, "实际归还日期", "归还日期") if returned else None
	date = _excel_date(actual)
	if actual and not date:
		frappe.throw(_("Enter a valid actual return date in the workbook."))
	return dict(historical_loan_qty=qty, historical_returned_qty=returned, historical_return_date=date)


@frappe.whitelist()
def import_sample_loan_excel(import_file, company=None, doctype=None, use_sniffer=False):
	"""Load a historical ledger as drafts. A later submission always checks live stock and ownership."""
	from hashlib import sha256
	from client_akivision.utils import sample_loan_access, sample_loan_settings
	if not doctype:
		doctype = "Sample Loan In" if "借回" in import_file or "Sample Loan In" in import_file else "Sample Loan Out"
	if doctype not in ("Sample Loan Out", "Sample Loan In"):
		frappe.throw(_("Select a sample loan type."))
	frappe.has_permission(doctype, "create", throw=True)
	file_doc = frappe.get_doc("File", {"file_url": import_file})
	file_doc.check_permission("read")
	matrix = _raw_excel_matrix(import_file, sample_ledger=True, use_sniffer=cint(use_sniffer))
	first = next((i for i, r in enumerate(matrix) if any(_excel_text(v) for v in r)), None)
	if first is None:
		frappe.throw(_("The sample workbook contains no data."))
	headers = [_excel_text(v) for v in matrix[first]]
	inward = doctype == "Sample Loan In"
	own_only = not inward and sample_loan_access.sales_only(frappe.session.user)
	names = []
	frappe.db.savepoint("aki_sample_import")
	try:
		for index, raw in enumerate(matrix[first + 1:], start=first + 2):
			if not any(_excel_text(v) for v in raw):
				continue
			row = dict(zip(headers, raw))
			number = _excel_text(_row_value(row, *sample_loan_excel.HEADERS))
			row_company = _excel_text(row.get("公司")) or company or frappe.defaults.get_user_default("Company")
			if not row_company:
				frappe.throw(_("Select a company for the sample import."))
			if not sample_loan_settings.storage_warehouses(row_company, visible=True):
				frappe.throw(_("No accessible sample warehouse is marked for this company."))
			key = sha256(f"{file_doc.name}|{doctype}|{row_company}|{index}".encode()).hexdigest()
			existing = frappe.db.get_value(doctype, {"custom_sample_import_key": key}, "name")
			if existing:
				previous = frappe.get_doc(doctype, existing, for_update=True)
				previous.check_permission("read")
				already_imported = previous.docstatus or all(r.historical_loan_qty for r in previous.items)
				detail = previous.items[0] if len(previous.items) == 1 else None
				saved_number = (detail.sample_number or detail.serial_no or "") if detail else ""
				if number and (saved_number or already_imported) and number.casefold() != saved_number.casefold():
					frappe.throw(_("The sample number on {0} differs from the workbook. Check the existing loan before retrying.").format(escape_html(existing)))
				if already_imported:
					names.append(existing)
					continue
				previous.check_permission("write")
			person = _excel_text(_row_value(row, "借用人", "借出人")) if inward else _excel_text(
				_row_value(row, "handled_by", "Sample Handler", "经办人", "借出人", "借用人")
			)
			if own_only and person != frappe.session.user:
				frappe.throw(_("Enter your own system account as the sample handler in the outgoing loan workbook."))
			party_type = "Supplier" if _excel_text(row.get("供应商")) else "Customer"
			party = (_ensure_excel_supplier(row.get("供应商"), ignore_permissions=False) if party_type == "Supplier" else
				_ensure_excel_customer(_excel_text(row.get("客户")), ignore_permissions=False))
			if not party:
				frappe.throw(_("Select the customer or supplier for this sample loan."))
			frappe.get_doc(party_type, party).check_permission("read")
			model = _excel_text(_row_value(row, "型号", "机种", "对应阿基型号", "物料编码"))
			item_code = _excel_text(row.get("物料编码"))
			if not item_code and model:
				matches = frappe.get_list("Item", filters={"custom_external_model": model},
					pluck="name", limit_page_length=2)
				if len(matches) > 1:
					frappe.throw(_("Several items match this model. Enter the item code."))
				item_code = matches[0] if matches else model
			if not item_code:
				frappe.throw(_("Item Code is required."))
			if not frappe.db.exists("Item", item_code):
				access_policy.require_item_maintenance()
				item = frappe.get_doc(dict(doctype="Item",item_code=item_code,item_name=model,is_stock_item=1,
					item_group=_first_existing("Item Group", {"is_group": 0}),stock_uom=_first_existing("UOM", {"name":"Nos"}) or _first_existing("UOM"),
					custom_internal_model=_excel_text(_row_value(row, "机种", "对应阿基型号")),custom_external_model=model))
				item.insert()
			frappe.get_doc("Item", item_code).check_permission("read")
			opening = _sample_opening_balance(row)
			qty = opening["historical_loan_qty"]
			loan_date = _excel_date(_row_value(row, "借用日期", "借出日期"))
			actual_date = opening["historical_return_date"]
			if loan_date and actual_date and actual_date < loan_date:
				frappe.throw(_("The actual return date in the workbook precedes the loan date."))
			expected = _excel_date(_row_value(row, "预计归还日期", "计划归还日期") or (row.get("归还日期") if not opening["historical_returned_qty"] else None))
			if existing:
				party_row = previous if inward else detail
				if not detail or detail.item_code != item_code or detail.qty != qty or party_row.get(party_type.lower()) != party:
					frappe.throw(_("The saved draft differs from this workbook row. Reconcile it before importing."))
				detail.update(opening)
				if number and not saved_number:
					detail.sample_number = number
				previous.loan_date = loan_date or actual_date or previous.loan_date
				previous.expected_return_date = expected
				previous.flags.aki_sample_history_import = True
				previous.save()
				names.append(existing)
				continue
			doc = frappe.new_doc(doctype)
			doc.company = row_company
			doc.custom_sample_import_key = key
			doc.loan_date = loan_date or actual_date or frappe.utils.today()
			doc.expected_return_date = expected
			doc.remarks = _excel_text(row.get("备注"))
			doc.contract_no = _excel_text(_row_value(row, "合同号/单号", "合同号"))
			if not inward and doc.contract_no:
				# New outgoing loans are named by their own generated contract number.
				doc.remarks = "\n".join(filter(None, [doc.remarks, _("Original contract number: {0}").format(doc.contract_no)]))
			doc.contact_person = _excel_text(_row_value(row, "联系人", "客户联系人"))
			doc.phone = _excel_text(_row_value(row, "供应商电话", "客户电话"))
			# None triggers Frappe's __user default again on insert. Explicitly leave unknown handlers blank.
			account = person if person and frappe.db.get_value("User", person, "name") == person else ""
			doc.loaned_by = account if inward else person
			if not inward:
				doc.handled_by = account
			elif person and not account:
				sample_loan_access.remember_handler(doc, person)
			form = _excel_text(row.get("借样形式"))
			if form in ("书面合同", "口头协议", "免费试用", "付费借用"):
				doc.loan_form = form
			elif form:
				doc.remarks = (doc.remarks + "\n" if doc.remarks else "") + form
			detail = doc.append("items", dict(item_code=item_code,qty=qty,**opening,
				sample_number=number or None,batch_no=_excel_text(row.get("批次")) or None))
			party_row = doc if inward else detail
			party_row.party_type = party_type
			party_row.set(party_type.lower(),party)
			if not inward:
				doc.customer = detail.customer
				detail.loan_in_item = _excel_text(row.get("原借回明细")) or None
				if detail.loan_in_item:
					from client_akivision.utils.sample_loan_ui import row_details
					original = row_details("Sample Loan In Item", detail.loan_in_item, row_company)
					if original["item_code"] != item_code:
						frappe.throw(_("Row {0}: select a matching open borrowed sample row.").format(index))
				detail.source_warehouse = _excel_text(_row_value(row,"借出样品仓","借出来源仓","样品仓")) or None
				detail.loan_warehouse = _excel_text(row.get("外借在外仓")) or None
			else:
				detail.loan_warehouse = _excel_text(_row_value(row,"存放样品仓","样品仓")) or None
				detail.supplier_part_no = _excel_text(row.get("品名"))
				detail.supplier_model = model
			sample_loan_settings.routing(doc)
			for target in (doc,detail):
				for field,value in (("custom_excel_source_row",index),("custom_excel_source_status",_excel_text(row.get("状态"))),
					("custom_excel_is_loaned",_excel_text(row.get("是否借出"))),("custom_excel_latest_disposition",_excel_text(row.get("最新去向"))),
					("custom_excel_source_item_name",_excel_text(row.get("品名"))),("custom_excel_source_model",model),
					("custom_excel_machine_model",_excel_text(row.get("机种"))),("custom_excel_source_internal_model",_excel_text(row.get("对应阿基型号")))):
					_set_if_field(target,field,value)
			doc.flags.aki_sample_history_import = True
			doc.insert()
			if own_only:
				doc.check_permission("read")
			names.append(doc.name)
	except Exception as exc:
		frappe.db.rollback(save_point="aki_sample_import")
		if isinstance(exc, frappe.ValidationError):
			frappe.throw(_("Sample import row {0}: {1}").format(index, str(exc)))
		raise
	return {"status": "Success", "count": len(names), "names": names}


def import_sample_loan_in_excel(import_file):
	return import_sample_loan_excel(import_file, doctype="Sample Loan In")


def _sales_order_excel_item(doc, row, index):
	code = _excel_text(_row_value(row, "产品代码", "产品 代码", "物料编码", "items.item_code"))
	candidates = [item for item in doc.items if not code or item.item_code == code]
	if len(candidates) == 1:
		return candidates[0]
	matches = [item for item in candidates if item.custom_excel_source_row == index]
	if len(matches) == 1:
		return matches[0]
	frappe.throw(_("Row {0} does not identify a single sales order item.").format(index))


@frappe.whitelist()
def sync_sales_order_excel(import_file):
	frappe.get_doc("File", {"file_url": import_file}).check_permission("read")
	rows = enumerate(_raw_excel_matrix(import_file), start=1)
	headers = next((cells for _, cells in rows if any(_excel_text(v) for v in cells)), ())
	labels = [str(v or "").strip() for v in headers]
	headers = [qualified_column_fieldname(label) or SALES_ORDER_SOURCE_HEADERS.get(label, label) for label in labels]
	updated = 0
	for index, cells in rows:
		row = dict(zip(headers, cells, strict=False))
		po = _excel_text(_row_value(row, "客户订单号", "po_no"))
		if not po:
			continue
		filters = {"po_no": po}
		if company := _excel_text(_row_value(row, "公司", "Company", "company")):
			filters["company"] = company
		names = frappe.get_list("Sales Order", filters=filters, pluck="name", limit_page_length=2)
		if not names:
			continue
		if len(names) != 1:
			frappe.throw(_("Row {0} matches multiple sales orders.").format(index))
		doc = frappe.get_doc("Sales Order", names[0])
		doc.check_permission("write")
		item = _sales_order_excel_item(doc, row, index)
		_set_if_field(doc, "custom_excel_import_status", "导入")
		# Keep the ERP Link field as the customer name; preserve the Excel code separately.
		customer_name = _excel_text(row.get("客户名称"))
		if customer_name and frappe.db.exists("Customer", customer_name):
			doc.customer = customer_name
		_set_if_field(doc, "custom_excel_payment_terms", row.get("收款条件"))
		_set_if_field(doc, "custom_excel_payment_days", row.get("帐期"))
		_set_if_field(doc, "custom_excel_customer_code", row.get("客户代码"))
		for field, value in (("custom_excel_year",row.get("年份")),("custom_excel_month",row.get("月份")),("custom_excel_order_status",row.get("订单完成状态")),("custom_excel_completion_flag",row.get("订单完成标记")),("custom_excel_sales_person",row.get("业务员")),("custom_excel_invoice_no",row.get("发票号")),("custom_excel_invoice_date",_excel_date(row.get("开票日期"))), ("custom_excel_received_amount",row.get("已收金额")),("custom_excel_unreceived_amount",row.get("未收金额")),("custom_excel_reconcile_cycle",row.get("对账周期")),("custom_excel_agreed_payment_date",_excel_date(row.get("约定收款日期"))), ("custom_excel_full_completion",row.get("整单全部型号完成")),("custom_excel_payment_days",row.get("帐期"))): _set_if_field(doc, field, value)
		goods = _excel_text(row.get("货物名称"))
		if goods:
			item.item_name = goods
		amount = _row_value(row, "items.custom_excel_order_amount", "订单金额")
		if _source_amount_supplied(amount, index):
			item.custom_excel_order_amount = frappe.utils.flt(amount)
			item.custom_aki_source_amount_status = "Provided"
		_set_if_field(item, "custom_excel_model", _row_value(row, "items.custom_excel_model", "型号"))
		_set_if_field(item, "custom_excel_source_row", index)
		for field, label in (
			("custom_excel_cumulative_delivery_qty", "该型号累计送货量"),
			("custom_excel_model_completion", "型号是否完成"),
			("custom_excel_goods_name", "货物名称"),
			("custom_excel_undelivered_qty", "未送货件数"),
		):
			_set_if_field(item, field, row.get(label))
		doc.save()
		updated += 1
	return {"status":"Success", "updated":updated}

@frappe.whitelist()
def import_finished_goods_excel(import_file):
	path = frappe.get_site_path("private","files",import_file.rsplit('/',1)[-1])
	with open(path,'rb') as h: rows=read_xlsx_file_from_attached_file(fcontent=h.read(),read_only=True)
	headers=[str(v or '').replace('\n','').replace(' ','') for v in rows[0]]; made=0
	for i, raw in enumerate(rows[1:],2):
		if not any(raw): continue
		v={headers[j]: raw[j] if j<len(raw) else None for j in range(len(headers))}; code=_excel_text(v.get('序列号(SN)')) or f'FG-{i}'
		if frappe.db.exists('Finished Goods Status',code): continue
		d=frappe.get_doc({'doctype':'Finished Goods Status','name':code,'serial_no':code,'item_code':_excel_text(v.get('外部型号')) or _excel_text(v.get('内部机种')),'internal_model':_excel_text(v.get('内部机种')),'external_model':_excel_text(v.get('外部型号')),'in_qty':float(v.get('入库数量') or 0),'in_date':_excel_date(v.get('入库时间')),'status':_excel_text(v.get('状态')) or '样品','sub_status':_excel_text(v.get('子状态')),'loan_or_sales_by':_excel_text(v.get('借出/销售')),'loan_or_sales_no':_excel_text(v.get('借用/销售单号')),'loan_or_sales_date':_excel_date(v.get('借出/销售日期')),'work_order_no':_excel_text(v.get('工单号')),'work_order_status':_excel_text(v.get('工单状态')),'remarks':_excel_text(v.get('备 注'))})
		for f,val in [('warehouse',v.get('库 位')),('custom_excel_customer_name',v.get('客 户')),('custom_excel_contact_name',v.get('客户联系人')),('custom_excel_contact_phone',v.get('联系方式')),('custom_excel_source_row',i)]: _set_if_field(d,f,val)
		if not frappe.db.exists('Serial No',code): frappe.get_doc({'doctype':'Serial No','serial_no':code,'item_code':d.item_code}).insert(ignore_permissions=True)
		d.insert(ignore_permissions=True); made+=1
	return {'status':'Success','count':made}


@frappe.whitelist()
def get_inline_import_status(data_import):
	"""Return task status and row counts for the modal progress state."""
	doc = _get_inline_import_task(data_import)
	job_state = _inline_import_job_state(doc)
	running = job_state in ("queued", "started")
	if not running:
		# The worker may have committed after the first read. Recheck the
		# result and any concurrent restart under the task lock.
		doc = _get_inline_import_task(data_import, for_update=True)
		job_state = _inline_import_job_state(doc)
		running = job_state in ("queued", "started")

	failures = []
	legacy_receipt = bool(_legacy_receipt_digest(doc))
	if _uses_sales_import(doc):
		batch = sales_batch.BATCH in frappe.parse_json(doc.template_options or "{}")
		include_messages = (batch or _is_inline_delivery_note(doc)) and not running
		outcomes = _sales_import_outcomes(doc, for_update=not running, include_messages=include_messages)
		success = sum(bool(log.success) for log in outcomes)
		failed = len(outcomes) - success
		for log in outcomes:
			if not include_messages or log.success:
				continue
			validation_message = next((
				entry["message"] for entry in reversed(frappe.parse_json(log.messages or "[]") or [])
				if isinstance(entry, dict) and isinstance(entry.get("message"), str)
				and (entry.get("sales_document_error") or entry.get("inline_delivery_note_validation") or entry.get("raise_exception"))
			), None)
			failures.append({
				"rows": frappe.parse_json(log.row_indexes or "[]") or [],
				"message": validation_message or _("The delivery note could not be saved. See the data import log for details."),
				"retryable": not validation_message,
			})
	else:
		logs = frappe.db.get_values(
			"Data Import Log", {"data_import": doc.name}, ["success"], as_dict=True, for_update=not running,
		)
		success = sum(cint(row.success) for row in logs)
		failed = len(logs) - success
		if failed and not running and legacy_receipt:
			for log in frappe.get_all("Data Import Log", filters={"data_import": doc.name, "success": 0},
					fields=["row_indexes", "messages"], order_by="log_index", limit_page_length=20):
				messages = frappe.parse_json(log.messages or "[]") or []
				reason = next((entry["message"] for entry in reversed(messages) if isinstance(entry, dict)
					and entry.get("raise_exception") and entry.get("message")), None)
				failures.append({"rows": frappe.parse_json(log.row_indexes or "[]"), "retryable": True,
					"message": reason or _("The row could not be imported. See the data import log for details.")})


	status = doc.status
	warnings = frappe.parse_json(doc.template_warnings or "[]") or []
	retryable = not warnings and (not failures or any(failure["retryable"] for failure in failures))
	if not running and status != "Success":
		if warnings:
			status = "Error"
		elif (not staging.state_of(doc) or frappe.parse_json(doc.template_options).get(SALES_PREVIEW_KEY)) and (
			job_state in ("failed", "stopped", "canceled") or (job_state == "finished" and status == "Pending")
		):
			status = "Error"
			warnings = [_sales_import_warning(
				_("The background import stopped before completion. Check the import log and retry this task.")
			)]
	return {
		"name": doc.name,
		"status": status,
		"total": cint(doc.payload_count),
		"success": success,
		"failed": failed,
		"running": running,
		"job_state": job_state,
		"warnings": warnings,
		"failures": failures,
		"retryable": retryable,
		"legacy_receipt": legacy_receipt,
	}


@frappe.whitelist(methods=["POST"])
def discard_inline_import(data_import=None, doctype=None, request_key=None):
	"""Remove an abandoned, still-pending modal task created before upload."""
	if request_key is not None:
		_validate_inline_import_target(doctype)
		name = _inline_task_name(doctype, request_key)
		if data_import and data_import != name:
			frappe.throw(_("Invalid import request."))
		# A clear can reach the server before the outstanding create request.
		frappe.cache.set_value(f"discarded_import:{name}", True, expires_in_sec=3600)
		data_import = frappe.db.get_value("Data Import", name, "name", for_update=True)
		if not data_import:
			return {"discarded": True}
	doc = _get_inline_import_task(data_import, for_update=True)
	staging.use_workspace(doc)
	_check_inline_import_idle(doc)
	if doc.status != "Pending":
		return {"discarded": False}
	if frappe.db.get_value("Data Import Log", {"data_import": doc.name}, "name", for_update=True):
		return {"discarded": False}
	doc.delete(ignore_permissions=True)
	return {"discarded": True}


@frappe.whitelist()
def get_import_tables(module=None, doctype=None, include_standard=0):
	result = []
	presentations = excel_record_presentation.get_registry()["records"]
	target = doctype
	catalog = _table_config()
	for sheet_id, entry in catalog.items():
		if target and entry.get("doctype") != target:
			continue
		module_key = entry.get("module_key") or entry["module"].lower()
		if module and module_key != module and entry["module"] != module:
			continue
		doctype = entry.get("doctype")
		available = bool(doctype and frappe.db.exists("DocType", doctype) and _can_import(doctype))
		meta = frappe.get_meta(doctype) if available else None
		result.append({
			"sheet_id": sheet_id,
			"sheet": entry["sheet"],
			"doctype": doctype,
			"module": entry["module"],
			"module_key": module_key,
			"module_label": entry.get("module_label") or MODULE_LABELS.get(entry["module"], entry["module"]),
			"label": entry.get("table_label") or entry["sheet"],
			"table_label": entry.get("table_label") or entry["sheet"],
			"has_presentation": sheet_id in presentations,
			"sort_order": entry.get("sort_order", 999),
			"allowed_import_types": entry.get("allowed_import_types", ["Insert New Records", "Update Existing Records"]),
			"importable": bool(entry.get("importable", True) and available),
			"disabled_reason": entry.get("disabled_reason") or (None if available else "站点不存在该表单或当前用户没有导入权限"),
			"is_submittable": bool(meta and meta.is_submittable),
		})
	if cint(include_standard) and not target:
		user = frappe.get_user()
		if not user.can_read:
			user.build_permissions()
		known = {entry.get("doctype") for entry in catalog.values()}
		for dt in frappe.get_all("DocType", fields=["name", "module"], filters={
			"name": ["in", user.can_import], "allow_import": 1, "issingle": 0, "istable": 0, "is_virtual": 0,
		}):
			if dt.name in known or dt.name in BLOCKED_DOCTYPES or (module and module not in (dt.module, dt.module.lower())):
				continue
			result.append({"doctype": dt.name, "sheet_id": dt.name, "table_label": _(dt.name), "label": _(dt.name),
				"module_key": dt.module.lower(), "module_label": MODULE_LABELS.get(dt.module, _(dt.module)),
				"sort_order": 10000, "standard": True, "importable": True})
	return sorted(result, key=lambda row: (row["sort_order"], row["module_label"], row["label"]))


@frappe.whitelist()
def get_import_modules():
	"""Return module groups without exposing unauthorized DocTypes as import targets."""
	tables = get_import_tables()
	modules = {}
	for table in tables:
		group = modules.setdefault(table["module_key"], {
			"module_key": table["module_key"],
			"module_label": table["module_label"],
			"table_count": 0,
			"importable_count": 0,
		})
		group["table_count"] += 1
		group["importable_count"] += int(table["importable"])
	return sorted(modules.values(), key=lambda row: row["module_label"])


def _import_child_tables(meta):
	read_levels = meta.get_permlevel_access("read")
	write_levels = meta.get_permlevel_access("write")
	for table in meta.get_table_fields():
		restricted = frappe.session.user != "Administrator" and table.permlevel
		if restricted and table.permlevel not in read_levels:
			continue
		yield table, bool(table.read_only or (restricted and table.permlevel not in write_levels))


@frappe.whitelist()
def get_import_fields(sheet_id, import_type="Insert New Records", fixed_template=0):
	config = _table_config().get(sheet_id)
	if not config:
		frappe.throw(_("Excel 工作表配置不存在"))
	doctype = config.get("doctype")
	if not doctype:
		frappe.throw(_("工作表 {0} 没有关联可导入的站点表单").format(config["sheet"]))
	if not frappe.db.exists("DocType", doctype):
		frappe.throw(_("导入表 {0} 不存在").format(doctype))
	meta = frappe.get_meta(doctype)
	if not meta.allow_import:
		frappe.throw(_("{0} 尚未开启数据导入").format(doctype))
	if doctype in access_policy.ITEM_MASTERS:
		access_policy.require_item_maintenance()
	if not frappe.has_permission(doctype, "import"):
		frappe.throw(_("当前角色没有 {0} 的导入权限").format(doctype), frappe.PermissionError)
	if import_type not in config.get("allowed_import_types", ["Insert New Records", "Update Existing Records"]):
		frappe.throw(_("工作表 {0} 不支持该导入方式").format(config["sheet"]))

	if cint(fixed_template) and sheet_id in ("customer_list", "supplier_list"):
		from client_akivision.utils import customer_excel_import, supplier_excel_import

		workbook = customer_excel_import if sheet_id == "customer_list" else supplier_excel_import
		return [{
			"key": doctype, "label": _(doctype), "doctype": _(doctype), "is_business_group": True,
			"fields": [{
				"fieldname": fieldname, "label": label, "writable": True,
				"reqd": fieldname in workbook.REQUIRED_HEADERS,
				"input_required": fieldname in workbook.REQUIRED_HEADERS,
				"locked": fieldname in workbook.REQUIRED_HEADERS,
				"default_selected": import_type == "Update Existing Records" or fieldname in workbook.REQUIRED_HEADERS,
			} for fieldname, label in zip(workbook.HEADERS, workbook.template_headers(), strict=True)],
		}]

	insert_fields = config.get("insert_fields") if import_type == "Insert New Records" else None
	default_fields = insert_fields if insert_fields is not None else config.get("default_fields")
	parent_defaults = frappe.new_doc(doctype, as_dict=True) if insert_fields is not None else None
	groups = [_field_group(
		meta, doctype, doctype, import_type, is_child=False,
		default_fields=(default_fields or {}).get(doctype),
		use_legacy_defaults=default_fields is None,
		is_business_group=True,
		record_defaults=parent_defaults,
	)]
	for table_field, read_only in _import_child_tables(meta):
		child_meta = frappe.get_meta(table_field.options)
		is_business_group = default_fields is None or table_field.fieldname in default_fields or bool(table_field.reqd)
		child_defaults = None
		if parent_defaults is not None:
			child_defaults = frappe.new_doc(
				table_field.options, parent_doc=parent_defaults, parentfield=table_field.fieldname, as_dict=True,
			)
		groups.append(
			_field_group(
				child_meta, table_field.fieldname, _(table_field.label), import_type, is_child=True,
				default_fields=(default_fields or {}).get(table_field.fieldname),
				use_legacy_defaults=default_fields is None,
				is_business_group=is_business_group,
				record_defaults=child_defaults, parenttype=doctype, table_read_only=read_only,
			)
		)
	return groups


@frappe.whitelist()
def get_standard_import_fields(doctype, import_type="Insert New Records"):
	"""Use the same field picker for importable DocTypes without a business template."""
	meta = _validate_inline_import_target(doctype)
	if import_type not in ("Insert New Records", "Update Existing Records"):
		frappe.throw(_("无效的导入方式。"))
	groups = [_field_group(meta, doctype, doctype, import_type, False, use_legacy_defaults=True)]
	if import_type == "Insert New Records":
		from frappe.core.doctype.data_import.importer import get_id_field

		if get_id_field(doctype).fieldname == "name":
			required = meta.autoname == "prompt"
			groups[0]["fields"].insert(0, {"fieldname": "name", "label": _("ID"), "writable": True,
				"locked": required, "input_required": required, "default_selected": required})
	for df, read_only in _import_child_tables(meta):
		groups.append(_field_group(frappe.get_meta(df.options), df.fieldname, df.label,
			import_type, True, use_legacy_defaults=True, parenttype=doctype, table_read_only=read_only))
	return groups


@frappe.whitelist()
def get_import_presentation(sheet_id):
	"""Tell the importer where selected fields can be found after import."""
	config = _table_config().get(sheet_id)
	if not config:
		frappe.throw(_("Excel 工作表配置不存在"))
	presentation = excel_record_presentation.get_presentation(sheet_id, config)
	return {
		"sheet_id": sheet_id,
		"sheet": config.get("sheet"),
		"doctype": config.get("doctype"),
		"importable": bool(config.get("importable", True)),
		**presentation,
	}


@frappe.whitelist()
def audit_import_presentation_config():
	"""Report presentation registry issues without changing metadata."""
	return excel_record_presentation.audit_presentation_config()


@frappe.whitelist()
def audit_import_field_config():
	"""Report invalid default-field entries without changing import behavior."""
	issues = []
	for sheet_id, config in _table_config().items():
		if not config.get("importable") or not config.get("doctype"):
			continue
		if not frappe.db.exists("DocType", config["doctype"]):
			issues.append({"sheet_id": sheet_id, "issue": "doctype_missing", "field": config["doctype"]})
			continue
		meta = frappe.get_meta(config["doctype"])
		group_meta = {config["doctype"]: meta}
		group_meta.update({field.fieldname: frappe.get_meta(field.options) for field in meta.get_table_fields()})
		for group_key, fieldnames in (config.get("default_fields") or {}).items():
			child_meta = group_meta.get(group_key)
			if not child_meta:
				issues.append({"sheet_id": sheet_id, "issue": "group_missing", "field": group_key})
				continue
			for fieldname in fieldnames:
				field = child_meta.get_field(fieldname)
				if not field:
					issues.append({"sheet_id": sheet_id, "issue": "field_missing", "field": f"{group_key}.{fieldname}"})
				elif field.read_only or field.fetch_from:
					issues.append({"sheet_id": sheet_id, "issue": "field_not_writable", "field": f"{group_key}.{fieldname}"})
	return issues


@frappe.whitelist()
def validate_import_context(sheet_id, import_type="Insert New Records", fields=None):
	"""Validate the wizard selection before calling Frappe's standard template endpoint."""
	# Keep this endpoint narrow: it validates metadata, not uploaded file contents.
	config = _table_config().get(sheet_id)
	if not config or not config.get("importable"):
		frappe.throw(_("该业务表不可导入"), frappe.ValidationError)
	groups = get_import_fields(sheet_id, import_type)
	try:
		requested = frappe.parse_json(fields or "{}")
	except Exception:
		frappe.throw(_("字段选择格式无效"), frappe.ValidationError)
	allowed = {
		group["key"]: {field["fieldname"] for field in group["fields"] if field["writable"]}
		for group in groups
	}
	validated = {}
	for group_key, values in requested.items():
		if group_key not in allowed or not isinstance(values, list):
			frappe.throw(_("字段分组无效：{0}").format(group_key), frappe.ValidationError)
		unknown = set(values) - allowed[group_key]
		if unknown:
			frappe.throw(_("包含不可导入字段：{0}").format(", ".join(sorted(unknown))), frappe.ValidationError)
		validated[group_key] = list(dict.fromkeys(values))
	if not any(validated.values()):
		frappe.throw(_("至少选择一个可导入字段"), frappe.ValidationError)
	return {"doctype": config["doctype"], "sheet_id": sheet_id, "import_type": import_type, "fields": validated}


@frappe.whitelist()
def preview_reference_resolution(sheet_id, file_url):
	"""Preflight controlled reference creation without writing business data."""
	config = _table_config().get(sheet_id)
	if not config or not config.get("reference_resolver", {}).get("enabled"):
		frappe.throw(_("该业务表暂不支持关联数据预检"))
	doctype = config.get("doctype")
	if doctype in access_policy.ITEM_MASTERS:
		access_policy.require_item_maintenance()
	if not frappe.has_permission(doctype, "import"):
		frappe.throw(_("当前用户没有 {0} 的导入权限").format(doctype), frappe.PermissionError)
	plan = excel_reference_resolver.preview_customer_references(file_url, sheet_id=sheet_id)
	token = frappe.generate_hash(length=32)
	frappe.cache().set_value(
		"client_akivision:reference_plan:{0}".format(token),
		frappe.as_json({"user": frappe.session.user, "sheet_id": sheet_id, "file_url": file_url, "plan": plan}),
		expires_in_sec=3600,
	)
	plan["token"] = token
	return plan


@frappe.whitelist()
def confirm_reference_resolution(token, decisions=None, create_sales_people=True, create_existing_customer_contacts=False):
	"""Execute only an approved, cached reference plan."""
	raw = frappe.cache().get_value("client_akivision:reference_plan:{0}".format(token))
	if not raw:
		frappe.throw(_("关联预检已过期，请重新上传并预检"))
	payload = frappe.parse_json(raw)
	if payload.get("user") != frappe.session.user:
		frappe.throw(_("只能确认自己创建的关联预检"), frappe.PermissionError)
	plan = payload["plan"]
	try:
		decisions = frappe.parse_json(decisions or "{}")
	except Exception:
		frappe.throw(_("关联处理决定格式无效"), frappe.ValidationError)
	allowed = {"create", "skip", "reuse"}
	plan_references = {
		f"{item['item_id']}:{part_name}": item.get(part_name)
		for item in plan["rows"]
		for part_name in ("contact", "address", "sales_person")
		if item.get(part_name)
	}
	for key, decision in decisions.items():
		if (decision not in allowed and not decision.startswith("link:")) or ":" not in key:
			frappe.throw(_("存在无效的关联处理决定"), frappe.ValidationError)
		reference = plan_references.get(key)
		if not reference:
			frappe.throw(_("关联处理项目已失效，请重新预检"), frappe.ValidationError)
		if decision == "create" and reference.get("action") != "create":
			frappe.throw(_("该关联项目不能新建"), frappe.ValidationError)
		if decision.startswith("link:"):
			candidate_name = decision.removeprefix("link:")
			candidates = {candidate.get("name") for candidate in reference.get("candidates") or []}
			if candidate_name not in candidates:
				frappe.throw(_("所选关联记录已失效，请重新预检"), frappe.ValidationError)
			if key.endswith(":sales_person") and not frappe.db.get_value("Sales Person", candidate_name, "enabled"):
				frappe.throw(_("不能关联已禁用的销售人员"), frappe.ValidationError)
	if plan["summary"]["conflicts"]:
		unresolved = [item for item in plan["rows"] for part_name in ("contact", "address", "sales_person")
			if (part := item.get(part_name)) and part.get("action") in ("conflict", "choose")
			and decisions.get(f"{item['item_id']}:{part_name}") not in (allowed - {"reuse"})
			and not str(decisions.get(f"{item['item_id']}:{part_name}", "")).startswith("link:")]
		if unresolved:
			frappe.throw(_("仍有 {0} 个关联项未处理，请逐项选择新建、关联或跳过").format(len(unresolved)), frappe.ValidationError)
	result = {"sales_people": [], "contacts": [], "addresses": [], "pending_customer_rows": plan["summary"]["pending_customer_rows"]}
	if frappe.parse_json(create_sales_people):
		result["sales_people"] = excel_reference_resolver.create_sales_people(plan, decisions)
	if frappe.parse_json(create_existing_customer_contacts):
		created = excel_reference_resolver.create_customer_contacts_and_addresses(plan, decisions)
		result.update(created)
	frappe.cache().delete_value("client_akivision:reference_plan:{0}".format(token))
	return result


def _field_group(
	meta, key, label, import_type, is_child, default_fields=None,
	use_legacy_defaults=False, is_business_group=False, record_defaults=None, parenttype=None, table_read_only=False,
):
	from frappe.model import no_value_fields

	read_levels = meta.get_permlevel_access("read", parenttype=parenttype)
	write_levels = meta.get_permlevel_access("write", parenttype=parenttype)
	admin = frappe.session.user == "Administrator"
	configured_defaults = set(default_fields or [])
	fields = []
	if import_type == "Update Existing Records" and not table_read_only:
		fields.append({
			"fieldname": "name",
			"label": _("ID"),
			"fieldtype": "Data",
			"options": None,
			"reqd": True,
			"input_required": True,
			"locked": True,
			"read_only": False,
			"writable": True,
			"default_selected": True,
		})
	for field in meta.fields:
		if (field.fieldtype in (*no_value_fields, "Password") or field.fieldname in ("lft", "rgt") or field.is_virtual
			or (not admin and field.permlevel and field.permlevel not in read_levels)):
			continue
		is_read_only = bool(table_read_only or field.read_only or field.fetch_from or field.fieldtype == "Read Only"
			or (not admin and field.permlevel and field.permlevel not in write_levels))
		is_system = field.fieldname in {"owner", "creation", "modified", "modified_by"}
		writable = not is_read_only and not is_system and field.fieldtype != "Table"
		if import_type == "Update Existing Records" and field.fieldname == "name":
			writable = True
		input_required = bool(field.reqd) and writable
		if input_required and record_defaults is not None:
			value = record_defaults.get(field.fieldname)
			has_default = value not in (None, "", 0) and (
				field.fieldtype != "Link" or frappe.db.exists(field.options, value, cache=True)
			)
			input_required = not has_default and field.fieldname not in IMPORT_DERIVED_FIELDS.get(meta.name, ())
		locked = input_required and (record_defaults is None or is_business_group)
		fields.append({
			"fieldname": field.fieldname,
			"label": template_field_label(field),
			"fieldtype": field.fieldtype,
			"options": field.options,
			"reqd": bool(field.reqd),
			"input_required": input_required,
			"locked": locked,
			"read_only": is_read_only,
			"writable": writable,
			"import_hint": _get_import_hint(field, is_read_only, key),
			"default_selected": writable and not (
				import_type == "Insert New Records"
				and (parenttype or meta.name) in {"Material Request", "Purchase Order", "Request for Quotation", "Supplier Quotation"}
				and field.fieldname in {"warehouse", "set_warehouse"} and not locked
			) and (
				locked
				or field.fieldname in configured_defaults
				or (use_legacy_defaults and bool(field.in_list_view))
			),
		})
	return {
		"key": key,
		"label": _(label or meta.name),
		"doctype": _(meta.name),
		"is_business_group": is_business_group,
		"fields": fields,
	}


def _get_import_hint(field, is_read_only, group_key=None):
	if group_key == "items" and field.fieldname == "item_name":
		return _("仅用于人工核对；保存时以物料编码对应的物料主数据为准")
	if group_key == "items" and field.fieldname == "custom_import_level":
		return _("直接组件固定填写 1；多层结构请拆分为独立 BOM，并填写子 BOM 编码")
	if group_key == "items" and field.fieldname in {
		"custom_engineering_drawing_no",
		"custom_engineering_drawing_revision",
	}:
		return _("由已定稿工程图纸自动快照，模板不能覆盖")
	if is_read_only:
		return _("只读，由系统自动生成")
	if field.fieldtype in {"Link", "Dynamic Link"}:
		target = field.options or _("关联记录")
		return _("关联：{0}，目标记录必须已存在").format(target)
	if field.fieldtype in {"Data", "Small Text", "Text", "Long Text", "Text Editor"}:
		return _("文本，可直接填写")
	return None
