"""Commit one import unit and its audit log together."""

from functools import partial

import frappe
from frappe.core.doctype.data_import.importer import create_import_log

from client_akivision.utils import import_pacing


def run_fixed(task, import_type, plan, save_row):
	import_type = import_type or task.import_type
	rows, warnings = plan(task.import_file, import_type, use_sniffer=task.use_csv_sniffer)
	if warnings:
		frappe.db.delete("Data Import Log", {"data_import": task.name, "success": 0})
		task.db_set({"status": "Error", "payload_count": len(rows)})
		create_import_log(task.name, 0, {"success": False, "messages": warnings, "row_indexes": []})
		return {"name": task.name, "status": "Error"}
	units = [([row["excel_row"]], row) for row in rows]
	return run(task, units, partial(save_row, import_type=import_type))


def run(task, units, save, *, retry_conflicts=False):
	"""Each unit contains its physical workbook row numbers and its input to save()."""
	previous = {tuple(frappe.parse_json(rows)) for rows in frappe.get_all("Data Import Log",
		filters={"data_import": task.name, "success": 1}, pluck="row_indexes")}
	if previous.difference(tuple(rows) for rows, _ in units):
		frappe.throw(frappe._("The workbook rows differ from the completed rows. Start a new import task."))
	frappe.db.delete("Data Import Log", {"data_import": task.name, "success": 0})
	task.db_set("payload_count", len(units))
	frappe.db.commit()
	pacing = import_pacing.for_job(sum(len(rows) for rows, _ in units))
	successes = len(previous)
	for index, (row_numbers, values) in enumerate(units):
		if tuple(row_numbers) in previous:
			continue
		frappe.clear_messages()
		try:
			# Receipt keys make replay safe if MariaDB invalidates the transaction's snapshot.
			try:
				name = save(values)
			except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
				if not retry_conflicts:
					raise
				frappe.db.rollback()
				frappe.clear_messages()
				name = save(values)
			create_import_log(task.name, index, {"success": True, "docname": name, "row_indexes": row_numbers})
			frappe.db.commit()
		except Exception:
			traceback = frappe.get_traceback()
			messages = list(frappe.local.message_log or [])
			frappe.clear_messages()
			frappe.db.rollback()
			create_import_log(task.name, index, {
				"success": False, "exception": traceback, "messages": messages, "row_indexes": row_numbers,
			})
			frappe.db.commit()
		else:
			successes += 1
		if pacing:
			pacing.after_commit()

	status = "Error"
	if successes:
		status = "Success" if successes == len(units) else "Partial Success"
	task.db_set("status", status)
	return {"name": task.name, "status": status}
