"""Schema ownership for local procurement and material issue workflows."""

import json

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.custom.doctype.property_setter.property_setter import make_property_setter


DETAIL = "AKI Material Request Item Detail"
LEGACY_DETAIL = "MES Material Request Item Detail"


def ensure_schema():
	frappe.reload_doc("client_akivision", "doctype", "aki_material_request_item_detail")
	# Preserve the row identity and parent links before retiring the legacy owner.
	if frappe.db.exists("DocType", LEGACY_DETAIL):
		for row in frappe.db.sql(f"SELECT * FROM `tab{LEGACY_DETAIL}`", as_dict=True):
			if frappe.db.exists(DETAIL, row.name):
				existing = frappe.db.get_value(DETAIL, row.name, list(row), as_dict=True)
				if any(existing.get(key) != value for key, value in row.items()):
					frappe.throw(_("Conflicting material detail row: {0}").format(row.name))
			else:
				frappe.get_doc(dict(row, doctype=DETAIL)).db_insert()
	path = frappe.get_app_path("client_akivision", "config", "local_procurement_fields.json")
	with open(path) as stream:
		create_custom_fields(json.load(stream), update=True)
	options = frappe.get_meta("Material Request").get_field("material_request_type").options.splitlines()
	missing = [name for name in ("Material Transfer for Manufacture", "Injection Molding Issuance") if name not in options]
	if missing:
		make_property_setter("Material Request", "material_request_type", "options", "\n".join(options + missing), "Text")
	# Local movement types keep native ERP purposes; no integration switch applies.
	for name, purpose in {
		"Injection Molding Issuance": "Material Issue",
		"Semi Finished Goods Receipt": "Material Receipt",
		"Finished Goods Receipt": "Material Receipt",
	}.items():
		if not frappe.db.exists("Stock Entry Type", name):
			frappe.get_doc({"doctype": "Stock Entry Type", "name": name, "purpose": purpose}).insert(ignore_permissions=True)
	frappe.clear_cache()


def retire_mes_metadata():
	"""Run after schema transfer; remove obsolete metadata, retaining physical columns."""
	fieldnames = {
		"Company": ["custom_enable_mes_integration"],
		"Stock Entry": ["custom_material_request_no", "custom_stock_entry_no", "custom_mes_status"],
		"Material Request": ["custom_material_request_no", "custom_stock_entry_no", "custom_odt"],
		"Item": ["custom_mes_issue_uom"],
		"Delivery Note": ["custom_delivery_readiness_status"],
	}
	if frappe.db.has_column("Company", "custom_enable_mes_integration"):
		frappe.db.sql("UPDATE `tabCompany` SET custom_enable_mes_integration=0")
	for doctype, fields in fieldnames.items():
		for fieldname in fields:
			name = frappe.db.get_value("Custom Field", {"dt": doctype, "fieldname": fieldname})
			if name:
				frappe.delete_doc("Custom Field", name, ignore_permissions=True)
	# Only the retired module markers; role and business permissions stay intact.
	for row in frappe.get_all("Block Module", filters={"module": "Mes Integration"}, fields=["name"]):
		frappe.delete_doc("Block Module", row.name, ignore_permissions=True)
	frappe.clear_cache()
