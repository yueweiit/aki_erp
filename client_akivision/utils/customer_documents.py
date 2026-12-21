"""Native print formats for outgoing customer documents; preserve locally edited templates."""

from pathlib import Path

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.model import get_permitted_fields

DELIVERY_FIELD = "custom_aki_delivery_print_format"
DELIVERY = "Delivery Note"
CONTRACT = "AKI Sales Contract"
FORMATS = {
	CONTRACT: ("Sales Order", "sales_contract.html"),
	"AKI Customer Delivery Note": (DELIVERY, "customer_delivery_note.html"),
}


def ensure_schema():
	create_custom_fields(
		{
			"Customer": [
				{
					"fieldname": DELIVERY_FIELD,
					"fieldtype": "Link",
					"options": "Print Format",
					"label": "Default Delivery Note Format",
					"insert_after": "customer_group",
					"description": "Leave empty to use the company delivery note format.",
					"no_copy": 1,
				}
			]
		},
		update=True,
	)
	for name, (doctype, filename) in FORMATS.items():
		if frappe.db.exists("Print Format", name):
			continue
		template = Path(frappe.get_app_path("client_akivision", "templates", "print_formats", filename))
		frappe.get_doc(
			{
				"doctype": "Print Format",
				"name": name,
				"doc_type": doctype,
				"standard": "No",
				"module": "Client Akivision",
				"custom_format": 1,
				"print_format_type": "Jinja",
				"html": template.read_text(encoding="utf-8"),
			}
		).insert()


def validate_format(doc, method=None):
	name = doc.get(DELIVERY_FIELD)
	if (
		name
		and doc.has_value_changed(DELIVERY_FIELD)
		and not frappe.db.exists(
			"Print Format",
			{
				"name": name,
				"doc_type": DELIVERY,
				"disabled": 0,
				"raw_printing": 0,
				"print_format_type": "Jinja",
			},
		)
	):
		frappe.throw(_("Select an enabled Delivery Note print format."))


def onload(doc, method=None):
	if doc.is_new() or not doc.customer:
		return
	orders = _customer_orders(doc)
	if orders:
		doc.set_onload("aki_customer_orders", orders)
	if not frappe.has_permission(DELIVERY, "print", doc=doc):
		return
	if DELIVERY_FIELD not in get_permitted_fields("Customer"):
		return
	if not frappe.has_permission("Customer", "read", doc=doc.customer):
		return
	name = frappe.db.get_value("Customer", doc.customer, DELIVERY_FIELD)
	# A verified empty preference can use the default. If the customer was
	# outside the reader's scope, Desk must ask for an explicit selection.
	doc.set_onload("aki_print_customer", doc.customer)
	if name:
		doc.set_onload("aki_delivery_print_format", name)


def _customer_orders(doc):
	from client_akivision.client_akivision.api.unified_delivery_notes import _formal_orders

	if "against_sales_order" not in get_permitted_fields("Delivery Note Item", parenttype=DELIVERY):
		return {}
	linked = {row.against_sales_order for row in doc.items if row.against_sales_order}
	return {name: row.po_no for name, row in _formal_orders(linked, ["po_no"]).items() if row.get("po_no")}


def before_print(doc, method=None, print_settings=None):
	# A delivery can contain several customer orders. Never copy the first PO onto every line.
	orders = _customer_orders(doc)
	for row in doc.items:
		row.aki_customer_po = orders.get(row.against_sales_order) if row.against_sales_order else doc.po_no
