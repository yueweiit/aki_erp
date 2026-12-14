"""Site preference for expanding new-record dialogs opened from Desk lists."""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import cint

SETTINGS = "System Settings"
FIELDNAME = "custom_aki_expand_list_quick_entry"


def ensure_schema():
	create_custom_fields({
		SETTINGS: [{
			"fieldname": FIELDNAME,
			"fieldtype": "Check",
			"label": "Expand New Record Dialogs from Lists",
			"description": "Reload Desk after saving to apply the layout to new record dialogs opened from lists.",
			"insert_after": "disable_product_suggestion",
			"default": "1",
		}],
	})
	# A missing Single value is read as 0 for a Check field, so test for the row itself.
	existing = frappe.qb.get_query(
		"Singles", fields=["value"], filters={"doctype": SETTINGS, "field": FIELDNAME}, limit=1,
	).run()
	if not existing:
		# Invalidate settings forms that were opened before the field was initialized.
		frappe.db.set_single_value(SETTINGS, FIELDNAME, 1)


def extend_bootinfo(bootinfo):
	bootinfo.aki_expand_list_quick_entry = bool(cint(frappe.get_system_settings(FIELDNAME)))
