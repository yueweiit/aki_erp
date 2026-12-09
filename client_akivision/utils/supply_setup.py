"""Opt-in settings and server-maintained provenance for sales supply planning."""

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def ensure_schema():
	fields = {
		"Company": [
			dict(
				fieldname="custom_aki_plan_supply",
				label="Plan Supply from Sales Orders",
				fieldtype="Check",
				insert_after="custom_aki_auto_delivery",
				default="0",
			)
		],
		"Sales Order": [
			dict(
				fieldname="custom_aki_plan_supply",
				label="Sales Supply Planning",
				fieldtype="Check",
				read_only=1,
				hidden=1,
				no_copy=1,
				default="0",
			)
		],
	}
	for doctype in ("Work Order", "Material Request", "ToDo"):
		fields[doctype] = [
			dict(
				fieldname="custom_aki_supply_demand",
				label="Sales Supply Demand",
				fieldtype="Data",
				read_only=1,
				hidden=1,
				no_copy=1,
				search_index=1,
			)
		]
	create_custom_fields(fields, update=True)
	frappe.db.add_index("AKI Supply Demand", ["company", "item_code", "warehouse"], "supply_stock_lookup")
	frappe.db.add_index(
		"AKI Supply Allocation", ["reference_type", "reference_row", "kind"], "supply_incoming_lookup"
	)


def enabled(company):
	return bool(
		company
		and frappe.get_meta("Company").has_field("custom_aki_plan_supply")
		and frappe.get_cached_value("Company", company, "custom_aki_plan_supply")
	)


def validate_company(doc, method=None):
	previous = doc.get_doc_before_save()
	if bool(doc.get("custom_aki_plan_supply")) != bool(previous and previous.get("custom_aki_plan_supply")):
		frappe.only_for("System Manager")
	if not doc.get("custom_aki_plan_supply"):
		return
	if not doc.get("custom_aki_auto_delivery") or not doc.get("custom_enable_layered_manufacturing"):
		frappe.throw(
			_("Enable automatic delivery and layered manufacturing before enabling sales supply planning.")
		)
	for doctype in ("Work Order", "Material Request", "Purchase Order", "Purchase Comparison"):
		frappe.has_permission(doctype, "create", user=doc.custom_aki_fulfilment_user, throw=True)


def stamp_order(doc, method=None):
	if doc.meta.has_field("custom_aki_plan_supply"):
		doc.custom_aki_plan_supply = int(enabled(doc.company))


def protect_source(doc, method=None):
	if not doc.meta.has_field("custom_aki_supply_demand") or frappe.flags.aki_building_supply:
		return
	previous = doc.get_doc_before_save()
	doc.custom_aki_supply_demand = previous.get("custom_aki_supply_demand") if previous else None
