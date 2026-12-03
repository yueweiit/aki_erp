import frappe
from frappe import _

from client_akivision.utils.sales_order_entry import can_create_sales_order


@frappe.whitelist()
def get_context():
	"""This page has no write API: orders use native savedocs and its permissions."""
	if not can_create_sales_order():
		frappe.throw(_("You do not have permission to create Sales Orders."), frappe.PermissionError)
	return {"doctype": "Sales Order"}
