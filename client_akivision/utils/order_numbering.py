"""AKI sales and purchase order numbers are assigned on the first save."""

import re

import frappe
from frappe import _
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.model.naming import get_default_naming_series, parse_naming_series
from frappe.utils import get_table_name

from client_akivision.utils.numbering import current_numbering_sql


ORDER_TEMPLATES = {
	"Sales Order": "AKISO.YYYY.######",
	"Purchase Order": "AKIPO.YYYY.######",
}


def sync_order_naming_series():
	for doctype in ORDER_TEMPLATES:
		meta = frappe.get_meta(doctype, cached=False)
		if meta.autoname != "naming_series:" or frappe.db.exists(
			"Document Naming Rule", {"document_type": doctype, "disabled": 0}
		):
			frappe.throw(
				_("The AKI order numbering template conflicts with the naming rules for {0}.").format(_(doctype))
			)

	for doctype, template in ORDER_TEMPLATES.items():
		field = frappe.get_meta(doctype, cached=False).get_field("naming_series")
		previous = [option.strip() for option in (field.options or "").splitlines() if option.strip()]
		if template not in previous:
			options = "\n".join(dict.fromkeys([template, *previous]))
			make_property_setter(doctype, "naming_series", "options", options, "Text")
			make_property_setter(doctype, "naming_series", "default", template, "Text")

		if not field.read_only_depends_on or field.read_only_depends_on == "eval:doc.__islocal":
			read_only = (
				"eval:doc.__islocal && "
				f"frappe.meta.get_docfield(doc.doctype, 'naming_series', doc.name)?.default === '{template}'"
			)
			make_property_setter(doctype, "naming_series", "read_only_depends_on", read_only, "Data")


def _issued_number(doc):
	prefix, _, digits = ORDER_TEMPLATES[doc.doctype].split(".")
	number = re.fullmatch(rf"({prefix}[0-9]{{4}})([0-9]{{{len(digits)}}})", doc.name or "", re.IGNORECASE)
	return number if number and int(number[2]) > 0 else None


def assign_order_name(doc, method=None):
	template = ORDER_TEMPLATES[doc.doctype]
	if doc.name or template not in doc.meta.get_naming_series_options():
		return

	field = doc.meta.get_field("naming_series")
	selected = doc.naming_series or get_default_naming_series(doc.doctype)
	if field.default != template and selected != template:
		return

	# Passing no source document uses the site clock even with posting-date naming enabled.
	doc.name = parse_naming_series(
		template, number_generator=lambda prefix, digits: _next_number(doc.doctype, prefix, digits)
	)
	doc.naming_series = template
	doc.flags.aki_order_number = doc.name


def observe_explicit_order_name(doc, method=None):
	if not doc.flags.in_insert or doc.name == doc.flags.aki_order_number:
		return
	if ORDER_TEMPLATES[doc.doctype] in doc.meta.get_naming_series_options() and (number := _issued_number(doc)):
		# Data Import and callers providing an ID may bypass autoname.
		_advance_series(number[1].upper(), int(number[2]))


def use_issued_prefix_for_delete(doc, method=None):
	template = ORDER_TEMPLATES[doc.doctype]
	number = _issued_number(doc)
	if doc.naming_series != template and not (number and template in doc.meta.get_naming_series_options()):
		return

	# Native deletion otherwise recomputes YYYY using the clock or the order's transaction date.
	doc.flags.aki_order_series_before_delete = (doc.naming_series,)
	doc.naming_series = f"{number[1]}.######" if number else None


def restore_deleted_order_template(doc, method=None):
	if previous := doc.flags.pop("aki_order_series_before_delete", None):
		doc.naming_series = previous[0]


def _next_number(doctype, prefix, digits):
	_advance_series(prefix, 0)
	series = frappe.qb.DocType("Series")
	counter = frappe.qb.from_(series).select(series.current).where(series.name == prefix).for_update()
	current = current_numbering_sql(*counter.walk())[0][0]
	order_table = get_table_name(doctype, wrap_in_backticks=True)
	latest = frappe.db.sql(
		f"""SELECT name FROM {order_table}
			WHERE name LIKE %s AND name {frappe.db.REGEX_CHARACTER} %s
			ORDER BY name DESC LIMIT 1""",
		(prefix + "%", rf"^{prefix}[0-9]{{{digits}}}$"),
	)
	# Keep the order lookup non-locking. Deletion takes the order lock before the counter lock.
	last_issued = int(latest[0][0][-digits:]) if latest else 0
	next_number = max(current, last_issued) + 1
	if next_number >= 10**digits:
		frappe.throw(_("The {0} numbering sequence has reached its limit.").format(prefix))
	update = frappe.qb.update(series).set(series.current, next_number).where(series.name == prefix)
	current_numbering_sql(*update.walk())
	return f"{next_number:0{digits}d}"


def _advance_series(prefix, minimum):
	# The upsert serializes the first allocation of the year and preserves any higher counter.
	if frappe.db.db_type == "postgres":
		statement = """INSERT INTO "tabSeries" (name, current) VALUES (%s, %s)
			ON CONFLICT (name) DO UPDATE
			SET current = GREATEST(COALESCE("tabSeries".current, 0), EXCLUDED.current)"""
	else:
		statement = """INSERT INTO `tabSeries` (name, current) VALUES (%s, %s)
			ON DUPLICATE KEY UPDATE current = GREATEST(COALESCE(current, 0), VALUES(current))"""
	current_numbering_sql(statement, (prefix, minimum))
