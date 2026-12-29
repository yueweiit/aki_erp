"""Optional sales warehouse policy for applications that assign stock later."""

import frappe


def defer_sales_warehouse(doc, row):
	if doc.get("doctype") not in ("Sales Order", "Delivery Note"):
		return False
	return any(
		frappe.get_attr(handler)(doc, row) for handler in frappe.get_hooks("defer_sales_warehouse")
	)
