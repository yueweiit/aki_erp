"""Site-wide AKS sequence, serialized with native Series transactions."""
import re

import frappe
from frappe import _
from frappe.model.naming import getseries

SERIES = "AKI-SUPPLIER-AKS"


def numeric_code(value):
	match = re.fullmatch(r"AKS(\d+)", str(value or "").strip(), re.I)
	return int(match[1]) if match else None


def lock_sequence():
	rows = frappe.db.sql("SELECT current FROM `tabSeries` WHERE name=%s FOR UPDATE", SERIES)
	if not rows:
		# The migration creates this lock row without allocating a business number.
		# Keep a transactional fallback for new imports on older installations.
		frappe.db.sql("INSERT INTO `tabSeries` (name, current) VALUES (%s, 0)", SERIES)
		return 0
	return int(rows[0][0])


def historical_maximum():
	value = frappe.db.sql("""SELECT GREATEST(
		COALESCE(MAX(CASE WHEN name REGEXP '^AKS[0-9]+$' THEN CAST(SUBSTRING(name,4) AS UNSIGNED) END),-1),
		COALESCE(MAX(CASE WHEN custom_supplier_code REGEXP '^AKS[0-9]+$'
		THEN CAST(SUBSTRING(custom_supplier_code,4) AS UNSIGNED) END),-1)) FROM `tabSupplier`""")[0][0]
	return None if value is None or value < 0 else int(value)


def allocate():
	current = lock_sequence()
	historical = historical_maximum()
	current = max(current, historical or 0)
	if not current and historical is None:
		frappe.throw(_("No AKS numbering baseline exists. Verify and import the existing supplier codes first."))
	frappe.db.sql("UPDATE `tabSeries` SET current=%s WHERE name=%s", (current, SERIES))
	return "AKS" + getseries(SERIES, 3)


def observe(code):
	value = numeric_code(code)
	if value is not None:
		current = lock_sequence()
		if value > current:
			frappe.db.sql("UPDATE `tabSeries` SET current=%s WHERE name=%s", (value, SERIES))
