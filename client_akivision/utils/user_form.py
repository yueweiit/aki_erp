"""Use the standard full User form when creating an account."""

import frappe
from frappe import _


def ensure_schema():
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	if frappe.get_meta("User").quick_entry:
		make_property_setter("User", None, "quick_entry", 0, "Check", for_doctype=True)
	frappe.clear_cache(doctype="User")


@frappe.whitelist()
def get_module_options():
	"""Load native User module options before the first save, without inserting."""
	frappe.has_permission("User", "create", throw=True)
	if 1 not in frappe.get_meta("User").get_permlevel_access("write"):
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	doc = frappe.new_doc("User")
	doc.run_method("onload")
	return doc.get_onload("all_modules") or []
