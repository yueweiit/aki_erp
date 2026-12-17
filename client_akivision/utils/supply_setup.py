"""Opt-in settings and server-maintained provenance for sales supply planning."""

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


SERVICE_CREATE_DOCTYPES = ("Work Order", "Material Request", "Purchase Order", "Purchase Comparison")
PLAN_SUPPLY_FIELD = "custom_aki_plan_supply"
DEFAULTS_PENDING = "custom_aki_pending_fulfilment_switches"
SUPPLY_DEMAND_FIELD = "custom_aki_supply_demand"
DEMAND_SOURCE_DOCTYPES = ("Work Order", "Material Request", "ToDo")


def ensure_schema():
	fields = {
		"Company": [
			dict(
				fieldname=PLAN_SUPPLY_FIELD,
				label="Plan Supply from Sales Orders",
				fieldtype="Check",
				insert_after="custom_aki_auto_delivery",
				default="0",
			),
			dict(
				fieldname=DEFAULTS_PENDING,
				label="Default Fulfilment Settings Pending",
				fieldtype="Small Text",
				insert_after=PLAN_SUPPLY_FIELD,
				hidden=1,
				read_only=1,
				no_copy=1,
			),
		],
		"Sales Order": [
			dict(
				fieldname=PLAN_SUPPLY_FIELD,
				label="Sales Supply Planning",
				fieldtype="Check",
				read_only=1,
				hidden=1,
				no_copy=1,
				default="0",
			)
		],
	}
	for doctype in DEMAND_SOURCE_DOCTYPES:
		fields[doctype] = [
			dict(
				fieldname=SUPPLY_DEMAND_FIELD,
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


def schema_ready():
	required_fields = {
		"Company": PLAN_SUPPLY_FIELD,
		"Sales Order": PLAN_SUPPLY_FIELD,
		**dict.fromkeys(DEMAND_SOURCE_DOCTYPES, SUPPLY_DEMAND_FIELD),
	}
	return all(
		frappe.db.exists("DocType", doctype) and frappe.db.table_exists(doctype)
		for doctype in ("AKI Supply Demand", "AKI Supply Allocation")
	) and all(
		frappe.get_meta(doctype).has_field(fieldname)
		and frappe.db.table_exists(doctype)
		and frappe.db.has_column(doctype, fieldname)
		for doctype, fieldname in required_fields.items()
	)


def enabled(company):
	return bool(
		company
		and frappe.get_meta("Company").has_field("custom_aki_plan_supply")
		and frappe.get_cached_value("Company", company, "custom_aki_plan_supply")
	)


def validate_company(doc, method=None):
	previous = doc.get_doc_before_save()
	plan_supply = bool(doc.get(PLAN_SUPPLY_FIELD))
	if plan_supply != bool(previous and previous.get(PLAN_SUPPLY_FIELD)):
		frappe.only_for("System Manager")
		if plan_supply and not schema_ready():
			frappe.throw(_("Sales supply planning is awaiting site synchronization."))
	if not plan_supply:
		return
	if not doc.get("custom_aki_auto_delivery") or not doc.get("custom_enable_layered_manufacturing"):
		frappe.throw(
			_("Enable automatic delivery and layered manufacturing before enabling sales supply planning.")
		)
	for doctype in SERVICE_CREATE_DOCTYPES:
		frappe.has_permission(doctype, "create", user=doc.custom_aki_fulfilment_user, throw=True)


def stamp_order(doc, method=None):
	if doc.meta.has_field("custom_aki_plan_supply"):
		doc.custom_aki_plan_supply = int(enabled(doc.company))


def protect_source(doc, method=None):
	if not doc.meta.has_field("custom_aki_supply_demand") or frappe.flags.aki_building_supply:
		return
	previous = doc.get_doc_before_save()
	doc.custom_aki_supply_demand = previous.get("custom_aki_supply_demand") if previous else None
