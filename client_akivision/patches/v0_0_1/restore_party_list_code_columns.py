"""Add the restored code columns to existing Customer and Supplier list layouts."""

import frappe


def execute():
	for doctype, fieldname in (
		("Customer", "custom_customer_code"),
		("Supplier", "custom_supplier_code"),
	):
		saved_fields = frappe.db.get_value("List View Settings", doctype, "fields", for_update=True)
		if not saved_fields:
			continue

		try:
			columns = frappe.parse_json(saved_fields)
		except ValueError:
			continue
		if not isinstance(columns, list) or not all(
			isinstance(column, dict) and isinstance(column.get("fieldname"), str) for column in columns
		):
			continue
		if any(column["fieldname"] == fieldname for column in columns):
			continue

		meta = frappe.get_meta(doctype)
		field = meta.get_field(fieldname)
		if not field:
			continue
		fixed_fields = {meta.title_field or "name", "status_field"}
		position = next(
			(index for index, column in enumerate(columns) if column["fieldname"] not in fixed_fields),
			len(columns),
		)
		columns.insert(position, {"fieldname": fieldname, "label": field.label})
		frappe.db.set_value("List View Settings", doctype, "fields", frappe.as_json(columns))
