"""Shared allocation and observation logic for independent party number series."""

import re

import frappe
from frappe import _
from frappe.model.naming import getseries
from frappe.utils import get_table_name

MAX_SERIES_VALUE = 2_147_483_647


def numeric_code(value, prefix):
	match = re.fullmatch(re.escape(prefix) + r"(\d+)", str(value or "").strip(), re.I)
	return int(match[1]) if match else None


def lock_sequence(series):
	rows = frappe.db.sql("SELECT current FROM `tabSeries` WHERE name=%s FOR UPDATE", series)
	if rows:
		return int(rows[0][0])
	frappe.db.sql("INSERT INTO `tabSeries` (name, current) VALUES (%s, 0)", series)
	return 0


def historical_maximum(doctype, code_field, prefix):
	# The table and field are fixed names supplied by the party numbering modules.
	table = get_table_name(doctype, wrap_in_backticks=True)
	pattern, offset = "^" + re.escape(prefix) + "[0-9]+$", len(prefix) + 1
	value = frappe.db.sql(
		f"""SELECT GREATEST(
			COALESCE(MAX(CASE WHEN name REGEXP %s THEN CAST(SUBSTRING(name,%s) AS UNSIGNED) END),-1),
			COALESCE(MAX(CASE WHEN `{code_field}` REGEXP %s
				THEN CAST(SUBSTRING(`{code_field}`,%s) AS UNSIGNED) END),-1)
		) FROM {table}""",
		(pattern, offset, pattern, offset),
	)[0][0]
	return None if value is None or value < 0 else int(value)


def advance_locked_sequence(series, current, minimum):
	if minimum > current:
		frappe.db.sql("UPDATE `tabSeries` SET current=%s WHERE name=%s", (minimum, series))


def allocate(series, prefix, get_historical_maximum, missing_baseline_message, *, baseline=None):
	current = lock_sequence(series)
	historical = get_historical_maximum()
	if not current and historical is None and baseline is None:
		frappe.throw(missing_baseline_message)
	latest = max(current, historical or 0, baseline or 0)
	if latest >= MAX_SERIES_VALUE:
		frappe.throw(_("The {0} numbering sequence has reached its limit.").format(prefix))
	advance_locked_sequence(series, current, latest)
	return prefix + getseries(series, 3)


def observe(series, prefix, code):
	value = numeric_code(code, prefix)
	if value is None:
		return
	if value > MAX_SERIES_VALUE:
		frappe.throw(_("The {0} numbering sequence has reached its limit.").format(prefix))
	advance_locked_sequence(series, lock_sequence(series), value)
