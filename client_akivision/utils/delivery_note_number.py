"""Assign the outward delivery number when a regular delivery note is submitted."""

import re

import frappe
from frappe import _
from frappe.model import get_permitted_fields
from frappe.utils import cint, cstr, formatdate, getdate
from markupsafe import escape


DOCTYPE = "Delivery Note"
NUMBER_FIELD = "custom_excel_delivery_no"
NUMBER = re.compile(r"(AKI[0-9]{8})([0-9]{3})", re.IGNORECASE)
PRINT_NUMBER = "{{ (doc.sub_heading or doc.name) | e }}"
PRINT_NUMBER_MARKUP = {
	"Delivery Note with Item Image": '<div class="info-text">{{ doc.name }}</div>',
	"Delivery Note Standard": '<td><span class="heading">{{ _("Delivery Note") }}:</span> {{ doc.name }}</td>',
}


@frappe.request_cache
def _has_snapshot_isolation():
	return frappe.db.db_type == "mariadb" and bool(
		frappe.db.sql("SHOW SESSION VARIABLES LIKE 'innodb_snapshot_isolation'")
	)


def _current_sql(statement, values):
	# The locked rows must use their current values even if other reads started earlier.
	if _has_snapshot_isolation():
		statement = "SET STATEMENT innodb_snapshot_isolation=OFF FOR " + statement
	return frappe.db.sql(statement, values)


def _last_issued_number(prefix):
	notes = frappe.qb.DocType(DOCTYPE)
	original = notes[NUMBER_FIELD]
	pattern = prefix + "%"
	rows = (
		frappe.qb.from_(notes).select(notes.name, original)
		.where(notes.docstatus.isin((1, 2)))
		.where(notes.name.like(pattern) | original.like(pattern))
		.run()
	)
	return max((
		int(match[2])
		for row in rows for value in row
		if (match := NUMBER.fullmatch(cstr(value).strip())) and match[1].upper() == prefix
	), default=0)


def _lock_day(prefix):
	# Start a new counter from issued records because the old counter included saved drafts.
	series = "AKI-DELIVERY-ISSUED-" + prefix[3:]
	if frappe.db.db_type == "postgres":
		insert = 'INSERT INTO "tabSeries" (name, current) VALUES (%s, 0) ON CONFLICT (name) DO NOTHING'
	else:
		insert = "INSERT INTO `tabSeries` (name, current) VALUES (%s, 0) ON DUPLICATE KEY UPDATE name = name"
	_current_sql(insert, (series,))

	table = frappe.qb.DocType("Series")
	query = frappe.qb.from_(table).select(table.current).where(table.name == series).for_update()
	current = cint(_current_sql(*query.walk())[0][0])
	return series, current or _last_issued_number(prefix)


def _set_counter(series, number):
	table = frappe.qb.DocType("Series")
	query = frappe.qb.update(table).set(table.current, number).where(table.name == series)
	_current_sql(*query.walk())


def _reserve_original_number(doc, number):
	if not (match := NUMBER.fullmatch(number)):
		return

	series, current = _lock_day(match[1].upper())
	notes = frappe.qb.DocType(DOCTYPE)
	submitted = (
		frappe.qb.from_(notes).select(notes.name)
		.where((notes.company == doc.company) & (notes.docstatus == 1) & (notes.name != doc.name))
	)
	for field in (notes[NUMBER_FIELD], notes.name):
		query = submitted.where(field == number).limit(1).for_update()
		if _current_sql(*query.walk()):
			frappe.throw(_("An active delivery note already has this original delivery number in this company."))
	_set_counter(series, max(current, int(match[2])))


def assign_delivery_number(doc, method=None):
	if doc.docstatus != 1 or cint(doc.get("is_return")) or not doc.meta.has_field(NUMBER_FIELD):
		return
	original = cstr(doc.get(NUMBER_FIELD)).strip()
	if original and original != doc.flags.get("aki_generated_delivery_number"):
		_reserve_original_number(doc, original)
		return

	day = getdate(doc.posting_date)
	prefix = f"AKI{day:%Y%m%d}"
	series, current = _lock_day(prefix)
	next_sequence = current + 1
	if next_sequence > 999:
		frappe.throw(_("The delivery note sequence for {0} has reached 999.").format(formatdate(day)))
	_set_counter(series, next_sequence)
	number = f"{prefix}{next_sequence:03d}"
	doc.set(NUMBER_FIELD, number)
	doc.flags.aki_generated_delivery_number = number


def visible_delivery_number(row, original_number=None):
	if cint(row.get("is_return")):
		return row.name
	return cstr(original_number or row.get(NUMBER_FIELD)).strip() or row.name


def before_print(doc, method=None, print_settings=None):
	number = visible_delivery_number(doc) if NUMBER_FIELD in get_permitted_fields(DOCTYPE) else doc.name
	doc.sub_heading = escape(number or "")


def sync_print_formats():
	for name, old_markup in PRINT_NUMBER_MARKUP.items():
		html = frappe.db.get_value("Print Format", {"name": name, "doc_type": DOCTYPE}, "html")
		if html and old_markup in html:
			new_markup = old_markup.replace("{{ doc.name }}", PRINT_NUMBER)
			frappe.db.set_value("Print Format", name, "html", html.replace(old_markup, new_markup, 1))
