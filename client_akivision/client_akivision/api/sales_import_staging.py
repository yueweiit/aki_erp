"""Private, editable workbook revisions for the two customer import tasks."""

import hashlib
import json
import re
from contextlib import closing
from datetime import date, datetime
from io import BytesIO
from zipfile import BadZipFile

import frappe
from frappe import _
from frappe.utils import now
from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter

from client_akivision.client_akivision.api import data_import as api
from client_akivision.client_akivision.api import sales_document_batch as batch
from client_akivision.client_akivision.api import sales_staging_workbook as workbook

KEY = "aki_sales_staging"
TASKS = {
	("aki_test.localhost", "Delivery Note Import on 2026-12-08 12:14:06.376729"): "Delivery Note",
	("aki_test.localhost", "Sales Order Import on 2026-12-08 12:12:44.844792"): "Sales Order",
}


def in_scope(doc):
	return (frappe.local.site, doc.name) in TASKS


def can_manage_task(doc):
	return (
		in_scope(doc)
		and TASKS[frappe.local.site, doc.name] == doc.reference_doctype
		and doc.import_type == "Insert New Records"
		and not doc.google_sheets_url
		and (doc.owner == frappe.session.user or "System Manager" in frappe.get_roles())
		and doc.has_permission("write")
		and api._can_import(doc.reference_doctype)
	)


def can_offer(doc):
	return bool(doc.import_file and can_manage_task(doc))


def state_of(doc):
	if in_scope(doc):
		return frappe.parse_json(doc.template_options or "{}").get(KEY)


def use_workspace(doc):
	api.sales_history.require_unarchived(doc)
	if state_of(doc):
		frappe.throw(_("Use the staging workspace for this import task."))


def _task(name, *, lock=False):
	expected = TASKS.get((frappe.local.site, name))
	if not expected:
		frappe.throw(_("Staging is not available for this task."), frappe.PermissionError)
	doc = api._get_inline_import_task(name, for_update=lock)
	api.sales_history.require_unarchived(doc)
	doc.check_permission("write")
	if doc.reference_doctype != expected or doc.import_type != "Insert New Records" or doc.google_sheets_url:
		frappe.throw(_("Staging is not available for this task."))
	return doc


def _available(doc):
	state = state_of(doc)
	if not state or state["closed"]:
		frappe.throw(_("This staging workspace is not open for editing."))
	return state


def _for_change(name, version):
	doc = _task(name, lock=True)
	state = _available(doc)
	if state["version"] != version:
		frappe.throw(_("The staging copy changed. Reload it before saving your changes."))
	api._check_inline_import_idle(doc)
	return doc, state


def read_original(doc, state, *, attached_only=False):
	"""Read the original private attachment, including the fingerprint of any staged copy."""
	if state and not attached_only:
		source = frappe.get_doc("File", state["source"])
		source.check_permission("read")
		if source.file_url != doc.import_file:
			frappe.throw(_("The original workbook has changed. Check the attachment before continuing."))
	else:
		source = batch.source_file(doc, attached_only=attached_only)
	if (
		not source.is_private
		or not (source.file_url or "").startswith("/private/files/")
		or not source.file_name.lower().endswith(".xlsx")
	):
		frappe.throw(_("This workspace requires the original private XLSX attachment."))
	content = source.get_content(encodings=())
	if state and hashlib.sha256(content).hexdigest() != state["source_hash"]:
		frappe.throw(_("The original workbook has changed. Check the attachment before continuing."))
	return source, content


def _files(doc, state):
	"""Read the frozen original and the authorized working File, checking their bytes before use."""
	source, content = read_original(doc, state)
	if not state or not state.get("revision_file"):
		return content, source, content
	revision = frappe.get_doc("File", state["revision_file"])
	revision.check_permission("read")
	if not (
		revision.is_private
		and (revision.file_url or "").startswith("/private/files/")
		and revision.attached_to_doctype == doc.doctype
		and revision.attached_to_name == doc.name
	):
		frappe.throw(_("The staging attachment does not belong to this task."))
	working = revision.get_content(encodings=())
	if hashlib.sha256(working).hexdigest() != state["revision_hash"]:
		frappe.throw(_("The staging attachment has changed. Check the revision before continuing."))
	return content, revision, working


def importer(doc):
	state = state_of(doc)
	original, file, _working = _files(doc, state)
	reader = api._SalesDocumentImporter(
		doc.reference_doctype, data_import=doc, file_path=file.file_url, use_sniffer=doc.use_csv_sniffer
	)
	source = reader.import_file
	rows = {row.row_number: row for row in source.data}
	confirmed = set(state.get("confirmed_formulas", ()))
	for address in _formulas(original, state):
		n, col = coordinate_to_tuple(address)
		if n <= source.header.row_number or col > len(source.columns) or address in confirmed:
			continue
		column = source.columns[col - 1]
		# The native sales reader also consumes model headers and explicitly mapped duplicate columns.
		if (
			column.skip_import
			and column.map_to_field not in ("items.qty", "items.rate", "items.warehouse", "set_warehouse")
			and not api._is_model_header(column.header_title, True)
		):
			continue
		row = rows.get(n)
		if not state.get("revision_file") and row and row.get(col - 1) not in (None, ""):
			continue
		message = _("Verify the Excel formula result in cell {0} before generating this document.").format(
			address
		)
		(row.warnings if row else source.warnings).append(api._sales_import_warning(message, row=n, col=col))
	return reader


def _book(content, *, read_only, data_only=True):
	try:
		return load_workbook(BytesIO(content), read_only=read_only, data_only=data_only)
	except BadZipFile, KeyError, ValueError:
		frappe.throw(_("The staging attachment could not be opened as an XLSX workbook."))


def _sheet(book):
	return book.worksheets[0] if book.properties.category == batch.CORRECTION else book.active


def _display(cell):
	value = cell.value
	if value is None:
		return ""
	if isinstance(value, datetime):
		return value.isoformat(sep=" ")
	if isinstance(value, date):
		return value.isoformat()
	if type(value) in (int, float) and int(value) == value:
		sections = (cell.number_format or "").split(";")
		section = 1 if value < 0 and len(sections) > 1 else 0
		if value == 0 and len(sections) > 2:
			section = 2
		if padded := re.fullmatch(r"([+-]?)(0+)", sections[section]):
			sign, digits = padded.groups()
			if value < 0 and section == 0:
				sign = "-"
			return sign + str(abs(int(value))).zfill(len(digits))
	return str(value)


def _formulas(original, state):
	if state is not None and "formulas" in state:
		return state["formulas"]
	with closing(_book(original, read_only=True, data_only=False)) as book:
		return workbook.formula_cells(_sheet(book))


def _table(content, formulas=()):
	formula_rows = {coordinate_to_tuple(address)[0] for address in formulas}
	with closing(_book(content, read_only=True)) as book:
		rows = {
			n: [_display(c) for c in cells]
			for n, cells in enumerate(_sheet(book).iter_rows(), 1)
			if n in formula_rows or any(c.value not in (None, "") for c in cells)
		}
	if len(rows) < 2:
		frappe.throw(_("The workbook must contain a header and at least one data row."))
	return rows.pop(next(iter(rows))), rows


def completed_documents(doc, *, lock=False):
	"""The transactional task record is authoritative. Adopt legacy logs only for existing documents."""
	state = state_of(doc) or {}
	if "documents" in state:
		entries = list(state["documents"].items())
	else:
		entries = frappe.db.get_values(
			"Data Import Log",
			{"data_import": doc.name, "success": 1},
			["row_indexes", "docname"],
			order_by="creation asc",
			for_update=lock,
		)
	names = {name for _, name in entries if name}
	existing = (
		set(
			frappe.db.get_values(
				doc.reference_doctype,
				{"name": ["in", sorted(names)]},
				"name",
				pluck=True,
				for_update=lock,
			)
		)
		if names
		else set()
	)
	return {tuple(json.loads(key)): name for key, name in entries if name in existing}


def approval_snapshot(doc):
	options = frappe.parse_json(doc.template_options)
	# Another worker may commit a group of the same approved revision between two row locks.
	options[KEY].pop("documents", None)
	return options


def record_document(doc, rows, name):
	options = frappe.parse_json(doc.template_options)
	state = options[KEY]
	if "documents" not in state:
		state["documents"] = {json.dumps(k): v for k, v in completed_documents(doc, lock=True).items()}
	state["documents"][json.dumps(rows)] = name
	doc.db_set("template_options", json.dumps(options, ensure_ascii=False), update_modified=False)


def group_completed(doc, rows):
	state = state_of(doc)
	if "documents" not in state:
		return completed_documents(doc, lock=True).get(tuple(rows))
	name = state["documents"].get(json.dumps(rows))
	return name and frappe.db.get_value(doc.reference_doctype, name, "name", for_update=True)


def _persist(doc, options, **fields):
	doc.db_set({"template_options": json.dumps(options, ensure_ascii=False), **fields})


@frappe.whitelist(methods=["POST"])
def open_sheet(data_import: str):
	doc = _task(data_import, lock=True)
	options = frappe.parse_json(doc.template_options or "{}")
	state = options.get(KEY)
	original, source, working = _files(doc, state)
	formulas = _formulas(original, state)
	headers, original_rows = _table(original, formulas)
	done = completed_documents(doc, lock=True)
	completed_rows = {row for group in done for row in group}
	if not state:
		api._check_inline_import_idle(doc)
		if done:
			prior = options.get(batch.BATCH) or {}
			if prior.get("source") != batch.prepare(doc).manifest["source"] or not set(done).issubset(
				tuple(g["rows"]) for g in prior.get("groups", [])
			):
				frappe.throw(_("The earlier successful rows cannot be verified against this workbook."))
		mapping = api.map_import_headers(doc.reference_doctype, headers, source.file_name, sales_insert=True)
		with closing(_book(original, read_only=True)) as book:
			mapping.update(batch.correction_mapping(book.properties, doc.reference_doctype, headers))
		mapping.update(options.get("column_to_field_map") or {})
		options["column_to_field_map"] = mapping
		state = options[KEY] = {
			"source": source.name,
			"source_hash": hashlib.sha256(original).hexdigest(),
			"version": 1,
			"closed": False,
		}
		options.pop(api.SALES_PREVIEW_KEY, None)
		state["documents"] = {json.dumps(k): v for k, v in done.items()}
		state["formulas"] = formulas
		_persist(doc, options, submit_after_import=0)
	elif "documents" not in state or "formulas" not in state:
		state.setdefault("documents", {json.dumps(k): v for k, v in done.items()})
		state["formulas"] = formulas
		_persist(doc, options)
	if (state["closed"] or doc.status == "Success") and completed_rows != original_rows.keys():
		state.update(closed=False, version=state["version"] + 1)
		options.pop(api.SALES_PREVIEW_KEY, None)
		_persist(doc, options, status="Partial Success" if done else "Pending")
	current = _table(working, formulas)[1] if state.get("revision_file") else original_rows
	names = {name for name in done.values() if name}
	readable = (
		set(
			frappe.get_list(
				doc.reference_doctype,
				filters={"name": ["in", list(names)]},
				pluck="name",
				limit_page_length=0,
			)
		)
		if names
		else set()
	)
	locked = {row: name if name in readable else "" for group, name in done.items() for row in group}
	numbers = {
		row: group["number"]
		for group in (options.get(batch.BATCH) or {}).get("groups", [])
		for row in group["rows"]
		if row in locked
	}
	status = api.get_inline_import_status(doc.name)
	formula_columns = {}
	pending_formulas = {}
	confirmed = set(state.get("confirmed_formulas", ()))
	for address in formulas:
		n, col = coordinate_to_tuple(address)
		if n not in current or n in locked:
			continue
		formula_columns.setdefault(n, []).append(col)
		mapped = options.get("column_to_field_map", {}).get(str(col - 1))
		if not api._is_model_header(headers[col - 1], True) and mapped in (None, "Don't Import"):
			continue
		if address not in confirmed and (state.get("revision_file") or not current[n][col - 1]):
			pending_formulas.setdefault(n, []).append(col)
	return {
		"headers": headers,
		"version": state["version"],
		"closed": state["closed"],
		"running": status["running"],
		"job_state": status["job_state"],
		"job_warnings": [batch._plain(w["message"]) for w in status["warnings"] if w.get("message")],
		"job_failed": status["status"] in ("Error", "Timed Out") and not status["running"],
		"mapping": options.get("column_to_field_map", {}),
		"lookup_columns": [i for i, header in enumerate(headers) if api._is_model_header(header, True)],
		"can_remap": not done and not state["closed"],
		"rows": [
			{
				"row": n,
				"original": cells,
				"values": current[n],
				"locked": n in locked,
				"document": locked.get(n),
				"number": numbers.get(n),
				"pending_formulas": pending_formulas.get(n, []),
				"formula_columns": formula_columns.get(n, []),
			}
			for n, cells in original_rows.items()
		],
	}


@frappe.whitelist(methods=["POST"])
def save_cells(data_import: str, version: int, changes: list | str):
	doc, state = _for_change(data_import, version)
	changes = frappe.parse_json(changes)
	if not isinstance(changes, list):
		frappe.throw(_("Invalid staging cell."))
	original, _file, working = _files(doc, state)
	formulas = set(_formulas(original, state))
	headers, rows = _table(working, formulas)
	locked = {row for group in completed_documents(doc, lock=True) for row in group}
	confirmed = set(state.get("confirmed_formulas", ()))
	explicit = set()
	values_changed = False
	with closing(_book(working, read_only=False, data_only=False)) as book:
		sheet = _sheet(book)
		touched = set()
		seen = set()
		for change in changes:
			if not isinstance(change, dict):
				frappe.throw(_("Invalid staging cell."))
			row, col, value = (change.get(key) for key in ("row", "col", "value"))
			if (
				type(row) is not int
				or type(col) is not int
				or row not in rows
				or not 1 <= col <= len(headers)
				or not isinstance(value, str)
				or len(value) > 32767
			):
				frappe.throw(_("Invalid staging cell."))
			if row in locked:
				frappe.throw(_("Excel row {0} already belongs to a generated document.").format(row))
			cell = sheet.cell(row, col)
			address = f"{get_column_letter(col)}{row}"
			if address in seen:
				frappe.throw(_("Invalid staging cell."))
			seen.add(address)
			if address in formulas and change.get("confirm") is True:
				if not value.strip() or value.lstrip().startswith("="):
					frappe.throw(_("Enter a calculated value for Excel cell {0}.").format(address))
				explicit.add(address)
			changed = rows[row][col - 1] != value
			if changed or (address in explicit and cell.data_type == "f"):
				if isinstance(cell, MergedCell):
					frappe.throw(
						_("Edit the top-left cell of the merged range in Excel row {0}.").format(row)
					)
				cell.value = value or None
				if value:
					cell.data_type = "s"
				touched.add(row)
			values_changed |= changed
		if not touched and explicit.issubset(confirmed):
			return state["version"]
		for row in touched:
			if not any(sheet.cell(row, col).value not in (None, "") for col in range(1, len(headers) + 1)):
				frappe.throw(_("Keep at least one value in original Excel row {0}.").format(row))
		next_version = state["version"] + 1
		book.properties.revision = str(next_version)
		book.properties.lastModifiedBy = frappe.session.user
		content = workbook.save_workbook(book, working)
	file = frappe.get_doc(
		{
			"doctype": "File",
			"is_private": 1,
			"attached_to_doctype": doc.doctype,
			"attached_to_name": doc.name,
			"file_name": f"staging-{state['source']}-v{next_version}.xlsx",
			"content": content,
		}
	).insert()
	options = frappe.parse_json(doc.template_options)
	options[KEY] = {
		**state,
		"version": next_version,
		"revision_file": file.name,
		"revision_hash": hashlib.sha256(content).hexdigest(),
		"confirmed_formulas": sorted(explicit if values_changed else confirmed | explicit),
	}
	options.pop(api.SALES_PREVIEW_KEY, None)
	options.pop(batch.DECISIONS, None)
	options[api.SALES_LOG_FROM_KEY] = now()
	_persist(doc, options, template_warnings="", status="Partial Success" if locked else "Pending")
	return next_version


def _mapping_fields(doctype):
	meta = frappe.get_meta(doctype)
	fields = {"Don't Import": _("Don't Import")}
	parent_levels = set(meta.get_permlevel_access(permission_type="write"))
	for table in [None, *meta.get_table_fields()]:
		group = frappe.get_meta(table.options) if table else meta
		if table and (table.permlevel not in parent_levels or table.read_only):
			continue
		allowed = set(
			group.get_permitted_fieldnames(
				parenttype=doctype if table else None, permission_type="write", with_virtual_fields=False
			)
		)
		for field in group.fields:
			if (
				field.fieldname not in allowed
				or field.read_only
				or field.fetch_from
				or field.fieldtype in ("Table", "Table MultiSelect", "Password")
			):
				continue
			key = f"{table.fieldname}.{field.fieldname}" if table else field.fieldname
			label = api.template_field_label(field)
			fields[key] = f"{label} ({api.template_field_label(table)})" if table else label
	return fields


@frappe.whitelist()
def mapping_fields(data_import: str):
	doc = _task(data_import)
	_available(doc)
	return _mapping_fields(doc.reference_doctype)


@frappe.whitelist(methods=["POST"])
def update_mapping(data_import: str, version: int, changes: dict | str):
	doc, state = _for_change(data_import, version)
	if completed_documents(doc, lock=True):
		frappe.throw(_("Column mapping is locked after the first draft is generated."))
	changes = frappe.parse_json(changes)
	original, _file, _working = _files(doc, state)
	headers, _rows = _table(original, _formulas(original, state))
	fields = _mapping_fields(doc.reference_doctype)
	columns = {str(i) for i in range(len(headers))}
	if not isinstance(changes, dict) or any(
		key not in columns or not isinstance(value, str) or value not in fields
		for key, value in changes.items()
	):
		frappe.throw(_("Invalid staging column mapping."))
	if any(
		api._is_model_header(headers[int(key)], True) and value != "Don't Import"
		for key, value in changes.items()
	):
		frappe.throw(_("The internal model column is used for item lookup."))
	options = frappe.parse_json(doc.template_options)
	mapping = options.get("column_to_field_map") or {}
	if all(mapping.get(key) == value for key, value in changes.items()):
		return version
	options["column_to_field_map"] = {**mapping, **changes}
	options[KEY] = {**state, "version": version + 1}
	for key in (batch.BATCH, batch.DECISIONS, api.SALES_PREVIEW_KEY):
		options.pop(key, None)
	options[api.SALES_LOG_FROM_KEY] = now()
	_persist(doc, options, template_warnings="", payload_count=0, status="Pending")
	return version + 1


def _preview(doc, *, lock=False):
	# Stage a new approval in memory. The original task keeps its successful row groups across revisions.
	options = frappe.parse_json(doc.template_options)
	working = options.copy()
	working.pop(batch.BATCH, None)
	working.pop(api.SALES_PREVIEW_KEY, None)
	doc.template_options = json.dumps(working, ensure_ascii=False)
	try:
		plan = batch.prepare(doc)
		done = set(completed_documents(doc, lock=lock))
		if not done.issubset(tuple(g["rows"]) for g in plan.manifest["groups"]):
			frappe.throw(
				_("These edits regroup rows of a document already generated. Correct the remaining rows.")
			)
		plan = batch.apply_approval(doc, plan, done)
		plan.review_revision = api._import_fingerprint([options[KEY]["version"], plan.review_revision])
		return plan
	finally:
		doc.template_options = json.dumps(options, ensure_ascii=False)


@frappe.whitelist()
def review(data_import: str, version: int):
	doc = _task(data_import)
	state = _available(doc)
	if version != state["version"]:
		frappe.throw(_("The staging copy changed. Reload it before saving your changes."))
	# A file-level business error prevents generation but must leave the raw grid editable.
	log_size = len(frappe.local.message_log)
	try:
		plan = _preview(doc)
	except frappe.ValidationError as exc:
		del frappe.local.message_log[log_size:]
		return {"problem": batch._plain(str(exc))}

	def issue(w):
		return {"row": w.get("row"), "col": w.get("col"), "message": batch._plain(w["message"])}

	return {
		"summary": plan.sales_summary,
		"review_count": plan.review_count,
		"revision": plan.review_revision,
		"reviews": plan.pending_reviews,
		"warnings": [issue(w) for w in plan.warnings],
		"groups": [{"number": g["number"], "rows": g["rows"]} for g in plan.manifest["groups"]],
		"save_failures": [issue(w) for warnings in batch.save_failures(doc).values() for w in warnings],
	}


def _reviewed(doc, revision):
	plan = _preview(doc, lock=True)
	if revision != plan.review_revision:
		frappe.throw(api._sales_import_changed_message())
	return plan


@frappe.whitelist(methods=["POST"])
def confirm_review(data_import: str, version: int, revision: str, review_id: str):
	doc, state = _for_change(data_import, version)
	plan = _reviewed(doc, revision)
	if review_id not in {r["id"] for r in plan.pending_reviews}:
		frappe.throw(api._sales_import_changed_message())
	options = frappe.parse_json(doc.template_options)
	options.setdefault(batch.DECISIONS, {})[review_id] = {"user": frappe.session.user, "time": now()}
	options[KEY] = {**state, "version": version + 1}
	options.pop(api.SALES_PREVIEW_KEY, None)
	_persist(doc, options)
	return version + 1


@frappe.whitelist(methods=["POST"])
def generate_drafts(data_import: str, version: int, revision: str):
	doc, _state = _for_change(data_import, version)
	if not frappe.has_permission(doc.reference_doctype, "create"):
		frappe.throw(_("You need create permission to generate drafts."), frappe.PermissionError)
	plan = _reviewed(doc, revision)
	if not plan.sales_summary["eligible"]:
		frappe.throw(_("There are no complete documents ready to generate."))
	options = frappe.parse_json(doc.template_options)
	options[batch.BATCH] = {**plan.manifest, "completed_before_run": sorted(plan.completed_rows)}
	options[api.SALES_PREVIEW_KEY] = revision
	_persist(
		doc,
		options,
		submit_after_import=0,
		payload_count=plan.sales_summary["total"],
		template_warnings="",
		status="Partial Success" if plan.sales_summary["successful"] else "Pending",
	)
	return api._enqueue_inline_job(doc, sales_preview_revision=revision)


def check_worker(doc, revision):
	if not state_of(doc):
		return
	_available(doc)
	doc.check_permission("write")
	if (
		doc.submit_after_import
		or not revision
		or revision != frappe.parse_json(doc.template_options).get(api.SALES_PREVIEW_KEY)
	):
		frappe.throw(api._sales_import_changed_message())


@frappe.whitelist(methods=["POST"])
def close_sheet(data_import: str, version: int):
	doc, state = _for_change(data_import, version)
	original, _file, _working = _files(doc, state)
	_headers, rows = _table(original, _formulas(original, state))
	if set(rows) != {row for group in completed_documents(doc, lock=True) for row in group}:
		frappe.throw(_("Generate all remaining documents before closing staging."))
	options = frappe.parse_json(doc.template_options)
	options[KEY] = {**state, "version": version + 1, "closed": True}
	options.pop(api.SALES_PREVIEW_KEY, None)
	_persist(doc, options, status="Success")
	return version + 1
