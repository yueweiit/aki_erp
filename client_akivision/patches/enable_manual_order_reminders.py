import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from client_akivision.utils.auto_draft_read import MANUAL_ENTRY, READ_RECORD


def execute():
	create_custom_fields(
		{
			"Sales Order": [
				{
					"fieldname": MANUAL_ENTRY,
					"label": "Manually Entered Order",
					"fieldtype": "Check",
					"insert_after": "po_no",
					"default": "0",
					"hidden": 1,
					"read_only": 1,
					"no_copy": 1,
					"print_hide": 1,
					"report_hide": 1,
				}
			]
		}
	)
	frappe.db.add_index(READ_RECORD, ["user", "reference_doctype", "reference_name"], "aki_unread_receipt")
	frappe.db.add_index("Sales Order", [MANUAL_ENTRY, "docstatus", "creation"], "aki_unread_sales_order")
