"""Read-only archives of the original workbooks for the two historical sales imports."""

import hashlib
import json
import os
import posixpath
import re
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote
from uuid import uuid4
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

import frappe
from frappe import _
from frappe.utils import cint, now

from client_akivision.client_akivision.api import data_import as api
from client_akivision.client_akivision.api import sales_import_staging as staging

KEY = "aki_sales_history"
PAGE_SIZE = 50
SNAPSHOT_DIRECTORY = ".aki-sales-history"


def state_of(doc):
	if staging.in_scope(doc):
		return frappe.parse_json(doc.template_options or "{}").get(KEY)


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


@frappe.whitelist(methods=["GET"])
def get_list_history_source(reference_doctype: str):
	"""Resolve the site's configured import task without exposing workbook content."""
	name = next(
		(
			task
			for (site, task), doctype in staging.TASKS.items()
			if site == frappe.local.site and doctype == reference_doctype
		),
		None,
	)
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


def _legacy_attachment(doc, state):
	file = frappe.get_doc("File", state["attachment"])
	file.check_permission("read")
	if not (
		file.is_private
		and (file.file_url or "").startswith("/private/files/")
		and file.attached_to_doctype == doc.doctype
		and file.attached_to_name == doc.name
	):
		frappe.throw(_("The archived workbook does not belong to this task."), frappe.PermissionError)
	return file.file_name, file.get_content(encodings=())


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


def _workbook(doc, state):
	try:
		if not state:
			if not doc.import_file:
				frappe.throw(_("The workbook attachment could not be read."))
			file, content = staging.read_original(doc, staging.state_of(doc), attached_only=True)
			return file.file_name, content
		if state.get("snapshot"):
			file_name = state["file_name"]
			content = _snapshot_path(state["snapshot"]).read_bytes()
		else:
			file_name, content = _legacy_attachment(doc, state)
		if hashlib.sha256(content).hexdigest() != state["source_hash"]:
			frappe.throw(_("The archived workbook no longer matches the original."))
		return file_name, content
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


def _read_rows(content, *, start=0, search="", limit=PAGE_SIZE, include_numbers=False):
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
				if search and not any(search in value.casefold() for value in values):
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


@frappe.whitelist(methods=["GET"])
def get_history(data_import: str, start: int = 0, search: str = ""):
	"""Authorize against the task before previewing its attachment or reading its private snapshot."""
	doc = _task(data_import)
	state = state_of(doc)
	file_name, content = _workbook(doc, state)
	start = max(0, cint(start))
	return {
		**_read_rows(content, start=start, search=(search or "").strip().casefold()),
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
