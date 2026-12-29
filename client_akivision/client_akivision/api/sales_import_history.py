"""Read-only archives of the original workbooks for the two historical sales imports."""

import hashlib
import json
import os
import posixpath
import re
from contextlib import closing
from pathlib import Path
from unicodedata import normalize
from urllib.parse import unquote
from uuid import uuid4
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

import frappe
from frappe import _
from frappe.utils import cint, now

from client_akivision.client_akivision.api import data_import as api
from client_akivision.client_akivision.api import sales_import_staging as staging
from client_akivision.client_akivision.api.sales_staging_workbook import merged_ranges

KEY = "aki_sales_history"
PAGE_SIZE = 50
SNAPSHOT_DIRECTORY = ".aki-sales-history"

ORDER_QUANTITY_HEADERS = ("订单数量", "订购数量", "订货数量", "下单数量", "Order Qty", "Order Quantity", "Ordered Quantity")
DELIVERY_QUANTITY_HEADERS = ("发货数量", "送货数量", "出货数量", "Delivered Qty", "Delivered Quantity", "Shipped Quantity")

COMMON_HEADERS = {
	"company": ("公司", "Company"),
	"customer": ("客户", "Customer"),
	"customer_code": ("客户代码", "Customer Code", "custom_excel_customer_code"),
	"customer_name": ("客户名称", "Customer Name", "custom_excel_customer_name"),
	"currency": ("货币", "币种", "单据币种", "交易币种", "Document Currency", "Transaction Currency"),
	"status": ("状态", "单据状态", "订单状态", "订单完成状态", "Status", "custom_excel_order_status"),
	"docstatus": ("单据状态代码", "Document Status"),
	"grand_total": ("含税总计", "整单含税金额", "Grand Total"),
	"base_grand_total": ("本位币含税总计", "Grand Total (Company Currency)"),
	"unclassified_total": ("整单金额", "整单总额", "Total Document Amount"),
	"items.qty": ("数量", "Qty", "Quantity"),
	"items.rate": ("含税单价", "单价(含税)", "Tax Inclusive Price", "Tax Inclusive Unit Price", "Unit Price (Incl. Tax)"),
	"unclassified_rate": ("单价", "Unit Price", "Rate"),
	"net_rate": ("不含税单价", "未含税单价", "未税单价", "税前单价", "单价(不含税)", "单价(未税)",
		"Tax Exclusive Price", "Tax Exclusive Unit Price", "Unit Price (Excl. Tax)"),
	"gross_amount": ("含税金额", "明细含税金额", "含税明细金额", "Tax Inclusive Amount", "Amount (Incl. Tax)"),
	"net_amount": ("不含税金额", "明细不含税金额", "未税金额", "税前金额", "Tax Exclusive Amount", "Amount (Excl. Tax)"),
	"line_tax": ("明细税额", "该行税额", "Line Tax Amount", "items.tax_amount"),
	"unclassified_tax": ("税额", "Tax Amount"),
	"detail": ("items.item_code", "items.item_name", "items.custom_excel_goods_name", "items.custom_internal_model",
		"产品代码", "物料编码", "货物名称", "商品名称", "内部机种", "Item Code", "Item Name"),
}
ORDER_HEADERS = {
	"po_no": ("客户订单号", "客户采购订单号", "Customer Order No", "Customer PO No", "Customer's Purchase Order No"),
	"transaction_date": ("日期", "订单日期", "Date", "Order Date", "Transaction Date"),
	"items.qty": (*COMMON_HEADERS["items.qty"], *ORDER_QUANTITY_HEADERS),
	"gross_amount": (*COMMON_HEADERS["gross_amount"], "订单含税金额", "Tax Inclusive Order Amount"),
	"unclassified_amount": ("订单金额", "原表订单金额", "明细金额", "订单明细金额", "Order Amount",
		"Source Sheet Order Amount", "Line Amount", "items.custom_excel_order_amount"),
}
DELIVERY_HEADERS = {
	"custom_excel_delivery_no": ("送货单号", "原送货单号", "Delivery Note No", "Original Delivery Note No"),
	"posting_date": ("日期", "送货日期", "发货日期", "过账日期", "Date", "Delivery Date", "Posting Date", "Delivery Note Date"),
	"items.qty": (*COMMON_HEADERS["items.qty"], *DELIVERY_QUANTITY_HEADERS),
	"gross_amount": (*COMMON_HEADERS["gross_amount"], "送货含税金额", "出货含税金额", "Tax Inclusive Delivery Amount"),
	"unclassified_amount": ("送货金额", "出货金额", "发货金额", "Delivery Amount", "items.delivery_amount"),
}
FIELD_SUFFIX = re.compile(r"\s*\[([\w.]+)\]$")
TABLE_SUFFIX = re.compile(
	r"\s*\((?:明细|销售出库明细|销售订单明细|items|sales order items?|delivery note items?|yyyy-mm-dd)\)$", re.I,
)


def _header(text):
	return re.sub(r"\s+", "", TABLE_SUFFIX.sub("", text)).lower().replace("’", "'").replace("tax-", "tax")


def source_columns(doctype, headers, *, extra_headers=None):
	aliases = {**COMMON_HEADERS, **(ORDER_HEADERS if doctype == "Sales Order" else DELIVERY_HEADERS)}
	aliases.update(extra_headers or {})
	other_quantity = DELIVERY_QUANTITY_HEADERS if doctype == "Sales Order" else ORDER_QUANTITY_HEADERS
	other_quantity = {_header(label) for label in other_quantity}
	keys = {_header(label): field for field, labels in aliases.items() for label in (field, *labels)}
	keys.update({
		"custom_excel_customer_name": "customer_name", "items.amount": "unclassified_amount", "items.net_amount": "net_amount",
	})
	columns = []
	for index, title in enumerate(headers):
		title = normalize("NFKC", title).strip()
		field = FIELD_SUFFIX.search(title)
		caption = FIELD_SUFFIX.sub("", title)
		heading = _header(caption)
		by_caption = keys.get(heading)
		key = keys.get(field[1].lower()) if field else by_caption
		if key == "items.qty" and heading in other_quantity:
			# A source column explicitly describing the other quantity may be mislabeled as items.qty.
			continue
		if key == "original_order_no" and (table := TABLE_SUFFIX.search(caption)):
			if (
				"order_line" in aliases and table.group().strip().casefold() != "(yyyy-mm-dd)"
				and heading in {"id", "编号", "name"}
			):
				key = "order_line"
			else:
				continue
		if key in ("items.rate", "unclassified_rate"):
			# Keep undetermined rates visible to the zero-price check.
			key = by_caption if by_caption in ("items.rate", "net_rate") and heading != "items.rate" else "unclassified_rate"
		elif key is None and by_caption == "unclassified_rate":
			key = by_caption
		elif key == "unclassified_amount" and by_caption in ("gross_amount", "net_amount"):
			key = by_caption
		elif key == "unclassified_tax" and TABLE_SUFFIX.search(caption):
			key = "line_tax"
		elif key in ("grand_total", "base_grand_total") and re.search(r"不含税|未税|tax[- ]exclusive|excl\.? tax", caption, re.I):
			key = "unclassified_total"
		if key:
			columns.append((index, key))
	return columns


def permitted_source_columns(doctype, headers, requirements, permitted, *, extra_headers=None):
	for index, key in source_columns(doctype, headers, extra_headers=extra_headers):
		required = requirements.get(key)
		if required not in permitted:
			continue
		title = normalize("NFKC", headers[index]).strip()
		if explicit := FIELD_SUFFIX.search(title):
			field = explicit[1].lower()
			if "." not in field and required.startswith("items."):
				field = f"items.{field}"
			if field not in permitted:
				continue
		yield index, key, title


def state_of(doc):
	if not staging.in_scope(doc):
		return
	try:
		options = frappe.parse_json(doc.template_options or "{}")
	except ValueError:
		options = None
	if not isinstance(options, dict):
		frappe.throw(_("The archived workbook could not be read."))

	state = options.get(KEY)
	if state is None:
		return
	if isinstance(state, dict):
		file_key = "file_name" if state.get("snapshot") else "attachment"
		required = (state.get("source_hash"), state.get(file_key))
		if all(isinstance(value, str) and value for value in required):
			return state
	frappe.throw(_("The archived workbook could not be read."))


def require_unarchived(doc):
	if state_of(doc):
		frappe.throw(_("This task is archived. Open the historical records to view its workbook."))


def _snapshot_path(snapshot):
	if not isinstance(snapshot, str) or not re.fullmatch(r"[a-f0-9]{32}", snapshot):
		frappe.throw(_("The archived workbook could not be read."))
	# Keep snapshots in the private-files backup, outside File URL deduplication.
	return Path(frappe.get_site_path("private", "files", SNAPSHOT_DIRECTORY, f"{snapshot}.xlsx"))


def _write_snapshot(doc, file_name, source_hash, row_count, content):
	snapshot = uuid4().hex
	path = _snapshot_path(snapshot)
	path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
	fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
	try:
		with os.fdopen(fd, "wb") as stream:
			stream.write(content)
			stream.flush()
			os.fsync(stream.fileno())
		frappe.db.after_rollback.add(lambda: path.unlink(missing_ok=True))
		options = frappe.parse_json(doc.template_options or "{}")
		options[KEY] = {
			"snapshot": snapshot,
			"file_name": file_name,
			"source_hash": source_hash,
			"row_count": row_count,
			"archived_by": frappe.session.user,
			"archived_at": now(),
		}
		doc.db_set("template_options", json.dumps(options, ensure_ascii=False))
	except BaseException:
		path.unlink(missing_ok=True)
		raise


def _matches_task(doc):
	expected = staging.TASKS.get((frappe.local.site, doc.name))
	return (
		bool(expected)
		and expected == doc.reference_doctype
		and doc.import_type == "Insert New Records"
		and not doc.google_sheets_url
	)


def action_for(doc):
	if not _matches_task(doc) or not doc.has_permission("read"):
		return
	if state_of(doc):
		return "archived"
	if (doc.import_file or "").startswith("/private/files/"):
		return "available" if staging.can_offer(doc) else "preview"


def _configured_task_name(reference_doctype):
	return next(
		(
			task
			for (site, task), doctype in staging.TASKS.items()
			if site == frappe.local.site and doctype == reference_doctype
		),
		None,
	)


@frappe.whitelist(methods=["GET"])
def get_list_history_source(reference_doctype: str):
	"""Resolve the site's configured import task without exposing workbook content."""
	name = _configured_task_name(reference_doctype)
	if not name or not frappe.has_permission(reference_doctype, "read"):
		return
	try:
		doc = frappe.get_doc("Data Import", name)
	except frappe.DoesNotExistError:
		return

	action = action_for(doc)
	if action:
		return {"data_import": name, "archived": action == "archived", "can_archive": action == "available"}


def _task(name, *, lock=False):
	if (frappe.local.site, name) not in staging.TASKS:
		frappe.throw(_("Historical records are unavailable for this import task."), frappe.PermissionError)
	doc = frappe.get_doc("Data Import", name, for_update=lock)
	doc.check_permission("read")
	if not _matches_task(doc):
		frappe.throw(_("Historical records are unavailable for this import task."))
	return doc


def _bound_archive_attachment(doc, state):
	file = frappe.get_doc("File", state["attachment"])
	if not (
		file.is_private
		and (file.file_url or "").startswith("/private/files/")
		and file.attached_to_doctype == doc.doctype
		and file.attached_to_name == doc.name
	):
		frappe.throw(_("The archived workbook does not belong to this task."), frappe.PermissionError)
	return file


def _legacy_attachment(doc, state):
	file = _bound_archive_attachment(doc, state)
	file.check_permission("read")
	return file.file_name, file.get_content(encodings=())


def _company_archive_workbook(task, state):
	"""Read the sealed workbook after the caller establishes a document and company scope."""
	def read_attachment(task, state):
		file = _bound_archive_attachment(task, state)
		return file.file_name, file.get_content(encodings=())

	return _sealed_workbook(task, state, read_attachment)


def _protect_legacy_archive(file):
	if (
		file.attached_to_doctype != "Data Import"
		or (frappe.local.site, file.attached_to_name) not in staging.TASKS
	):
		return
	options = frappe.db.get_value("Data Import", file.attached_to_name, "template_options")
	state = frappe.parse_json(options or "{}").get(KEY) or {}
	if file.name == state.get("attachment") and not state.get("snapshot"):
		frappe.throw(_("Archived workbooks are read-only."))


class SalesHistoryFileMixin:
	"""Keep native File operations away from protected archive storage."""

	def before_insert(self):
		self._protect_history_path()
		return super().before_insert()

	def validate(self):
		self._protect_history_path()
		if before := self.get_doc_before_save():
			_protect_legacy_archive(before)
		return super().validate()

	def on_trash(self):
		_protect_legacy_archive(self)
		return super().on_trash()

	def before_rename(self, old, new, merge=False):
		_protect_legacy_archive(self)
		if parent := getattr(super(), "before_rename", None):
			return parent(old, new, merge)

	def handle_is_private_changed(self):
		# Frappe changes every same-hash File when an old shared file is moved.
		tasks = [name for site, name in staging.TASKS if site == frappe.local.site]
		if tasks and self.content_hash:
			options = frappe.get_all("Data Import", filters={"name": ["in", tasks]}, pluck="template_options")
			states = [frappe.parse_json(value or "{}").get(KEY) or {} for value in options]
			attachments = [
				state["attachment"]
				for state in states
				if state.get("attachment") and not state.get("snapshot")
			]
			if attachments and frappe.db.exists(
				"File", {"name": ["in", attachments], "content_hash": self.content_hash}
			):
				frappe.throw(_("This file shares an archived workbook. Its visibility is protected."))
		return super().handle_is_private_changed()

	def _protect_history_path(self):
		path = posixpath.normpath(unquote(self.file_url or ""))
		directory = f"/private/files/{SNAPSHOT_DIRECTORY}"
		if path == directory or path.startswith(directory + "/"):
			frappe.throw(_("Archived workbooks are read-only."))


def _sealed_workbook(doc, state, read_attachment):
	try:
		if state.get("snapshot"):
			file_name = state["file_name"]
			content = _snapshot_path(state["snapshot"]).read_bytes()
		else:
			file_name, content = read_attachment(doc, state)
		if hashlib.sha256(content).hexdigest() != state["source_hash"]:
			frappe.throw(_("The archived workbook no longer matches the original."))
		return file_name, content
	except FileNotFoundError, frappe.DoesNotExistError:
		frappe.throw(_("The workbook attachment could not be read."))


def _workbook(doc, state):
	if state:
		return _sealed_workbook(doc, state, _legacy_attachment)
	try:
		if not doc.import_file:
			frappe.throw(_("The workbook attachment could not be read."))
		file, content = staging.read_original(doc, staging.state_of(doc), attached_only=True)
		return file.file_name, content
	except FileNotFoundError, frappe.DoesNotExistError:
		frappe.throw(_("The workbook attachment could not be read."))


def _cell_text(cell, cached):
	if cell.data_type != "f":
		return staging._display(cell)
	if cached.value is not None:
		return staging._display(cached)
	if cached.data_type in ("str", "s", "inlineStr") or cell.value == '=""':
		return ""
	if isinstance(cell.value, str):
		return cell.value
	return getattr(cell.value, "text", None) or _("Excel formula result unavailable")


def _mark_blank_rates(rows, columns, sheet):
	"""Identify unmerged blank rates that can be checked against the whole document."""
	rate_columns = [index for index, field in columns if field == "items.rate"]
	detail_columns = {index for index, field in columns if field in ("detail", "items.qty")}
	if not rate_columns or not detail_columns:
		return
	price_columns = {index for index, field in columns if field in ("items.rate", "net_rate", "unclassified_rate")}
	candidates = []
	for row in rows:
		populated = {index for index, value in enumerate(row["values"]) if value.strip()}
		if populated.isdisjoint(price_columns) and not populated.isdisjoint(detail_columns):
			candidates.append(row)
	if not candidates:
		return

	merged_rows = iter(sorted(
		(top, bottom)
		for left, top, right, bottom in merged_ranges(sheet)
		if any(left <= index + 1 <= right for index in price_columns)
	))
	region = next(merged_rows, None)
	covered_through = 0
	for row in candidates:
		while region and region[0] <= row["row"]:
			covered_through = max(covered_through, region[1])
			region = next(merged_rows, None)
		if row["row"] > covered_through:
			row["blank_rate_columns"] = rate_columns


def _matches_search(row_values, search):
	return not search or any(search in value.casefold() for value in row_values)


def _read_rows(content, *, start=0, search="", limit=PAGE_SIZE, include_numbers=False, archive_doctype=None):
	"""Read the source sheet as cells and row numbers. Formula results are never recalculated."""
	try:
		with (
			closing(staging._book(content, read_only=True, data_only=False)) as original,
			closing(staging._book(content, read_only=True)) as cached,
		):
			sheet = staging._sheet(original)
			if sheet not in original.worksheets:
				frappe.throw(_("The workbook must contain a header and at least one data row."))
			cached_sheet = cached[sheet.title]
			columns = None
			rows = []
			total = matched = 0
			for row, (cells, results) in enumerate(
				zip(sheet.iter_rows(), cached_sheet.iter_rows(), strict=True), start=1
			):
				if not any(cell.value not in (None, "") for cell in cells):
					continue
				values = [_cell_text(cell, result) for cell, result in zip(cells, results, strict=True)]
				if not any(values):
					continue
				if columns is None:
					columns = values
					continue
				# Streamed XLSX rows can extend past the header, even outside this page or search.
				if len(values) > len(columns):
					columns.extend([""] * (len(values) - len(columns)))
				total += 1
				if not _matches_search(values, search):
					continue
				if matched >= start and (limit is None or matched < start + limit):
					entry = {"row": row, "values": values}
					if include_numbers:
						entry["numbers"] = {
							index: cell.value for index, cell in enumerate(results) if type(cell.value) in (int, float)
						}
					rows.append(entry)
				matched += 1
			sheet_name = sheet.title
			epoch = original.epoch
			if archive_doctype and rows:
				_mark_blank_rates(rows, source_columns(archive_doctype, columns), sheet)
	except BadZipFile, KeyError, ValueError, ParseError:
		frappe.throw(_("The workbook attachment could not be opened as an XLSX workbook."))
	if not total:
		frappe.throw(_("The workbook must contain a header and at least one data row."))
	data = {"sheet": sheet_name, "columns": columns, "total": total, "matched": matched, "rows": rows}
	if include_numbers:
		data["epoch"] = epoch
	return data


def currency_confirmation(state):
	records = (state or {}).get("currency_confirmations") or []
	return {"revision": len(records), **(records[-1] if records else {"currency": ""})}


def _read_archived_page(content, doctype, state, start, search):
	book = _read_rows(content, limit=None, include_numbers=True, archive_doctype=doctype)
	matches = [row for row in book["rows"] if _matches_search(row["values"], search)]
	rows = matches[start : start + PAGE_SIZE]
	return {"sheet": book["sheet"], "columns": book["columns"], "total": book["total"],
		"matched": len(matches), "rows": _display_archive_rows(book, doctype, state, rows)}


def _display_archive_rows(book, doctype, state, rows):
	from client_akivision.utils.sales_dashboard_history import confirmed_zero_rate_rows

	page_candidates = {row["row"] for row in rows if row.get("blank_rate_columns")}
	confirmed = confirmed_zero_rate_rows(doctype, book, currency_confirmation(state)["currency"], page_candidates)
	result = []
	for row in rows:
		display = {"row": row["row"], "values": row["values"]}
		if row["row"] in confirmed:
			display["zero_rate_columns"] = row.get("blank_rate_columns", ())
		result.append(display)
	return result


@frappe.whitelist(methods=["GET"])
def get_history(data_import: str, start: int = 0, search: str = ""):
	"""Authorize against the task before previewing its attachment or reading its private snapshot."""
	doc = _task(data_import)
	state = state_of(doc)
	file_name, content = _workbook(doc, state)
	start = max(0, cint(start))
	search = (search or "").strip().casefold()
	page = (
		_read_archived_page(content, doc.reference_doctype, state, start, search)
		if state else _read_rows(content, start=start, search=search)
	)
	return {
		**page,
		"file_name": file_name,
		"source_hash": state["source_hash"] if state else hashlib.sha256(content).hexdigest(),
		"archived": bool(state),
		"can_archive": not state and staging.can_offer(doc),
		"can_confirm_currency": bool(state and staging.can_manage_task(doc)),
		"currency_confirmation": currency_confirmation(state) if state else None,
		"start": start,
		"page_size": PAGE_SIZE,
	}


@frappe.whitelist(methods=["POST"])
def archive_source(data_import: str, source_hash: str):
	"""Seal the reviewed original without starting a business import."""
	doc = _task(data_import, lock=True)
	state = state_of(doc)
	if state:
		# A retry shows the already archived rows using the same read boundary.
		_file_name, content = _workbook(doc, state)
		if state["source_hash"] == source_hash:
			return state["row_count"] if state.get("snapshot") else _read_rows(content, limit=0)["total"]
		frappe.throw(_("This task is already archived. Refresh to view the saved workbook."))
	if not staging.can_offer(doc):
		frappe.throw(_("You do not have permission to archive this import task."), frappe.PermissionError)
	api._check_inline_import_idle(doc)
	file_name, content = _workbook(doc, None)
	if hashlib.sha256(content).hexdigest() != source_hash:
		frappe.throw(_("The original workbook changed. Reload the preview before archiving."))
	row_count = _read_rows(content, limit=0)["total"]
	_write_snapshot(doc, file_name, source_hash, row_count, content)
	return row_count


@frappe.whitelist(methods=["POST"])
def confirm_archive_currency(data_import: str, source_hash: str, revision: int, reason: str, currency: str = ""):
	"""Track the currency of missing source values without modifying the snapshot."""
	doc = _task(data_import, lock=True)
	state = state_of(doc)
	if not state or not staging.can_manage_task(doc):
		frappe.throw(_("You do not have permission to confirm the archive currency."), frappe.PermissionError)
	if state["source_hash"] != source_hash:
		frappe.throw(_("The original workbook changed. Reload the preview before archiving."))
	_workbook(doc, state)

	currency = (currency or "").strip().upper()
	reason = reason.strip()
	if currency and not frappe.db.exists("Currency", currency):
		frappe.throw(_("Choose a valid currency for the historical archive."))
	if not reason or len(reason) > 250:
		frappe.throw(_("Enter a confirmation reason of up to 250 characters."))

	current = currency_confirmation(state)
	if current["currency"] == currency:
		return current
	if current["revision"] != revision:
		frappe.throw(_("The archive currency changed. Reload the preview and try again."))

	options = frappe.parse_json(doc.template_options)
	options[KEY].setdefault("currency_confirmations", []).append({
		"currency": currency, "confirmed_by": frappe.session.user, "confirmed_at": now(), "reason": reason,
	})
	doc.db_set("template_options", json.dumps(options, ensure_ascii=False))
	return currency_confirmation(options[KEY])


@frappe.whitelist(methods=["GET"])
def download_source(data_import: str):
	doc = _task(data_import)
	state = state_of(doc)
	if not state:
		frappe.throw(_("Archive the workbook before downloading the saved original."))
	file_name, content = _workbook(doc, state)
	frappe.response.update(filename=file_name, filecontent=content, type="download")
