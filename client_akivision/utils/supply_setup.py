"""Opt-in settings and server-maintained provenance for sales supply planning."""

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import flt, get_datetime

SERVICE_CREATE_DOCTYPES = ("Work Order", "Material Request", "Purchase Order", "Purchase Comparison")
PLAN_SUPPLY_FIELD = "custom_aki_plan_supply"
INFER_SUPPLY_FIELD = "custom_aki_infer_supply"
DEFAULTS_PENDING = "custom_aki_pending_fulfilment_switches"
SUPPLY_DEMAND_FIELD = "custom_aki_supply_demand"
STOCK_BUILD_QTY = "custom_aki_stock_build_qty"
PLAN_QUANTITY_BASIS = "custom_aki_plan_quantity_basis"
SUPPLY_SUBMITTED = "custom_aki_supply_submitted_on"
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
			),
			dict(
				fieldname=INFER_SUPPLY_FIELD,
				label="Automatic Supply Method Selection",
				fieldtype="Check",
				read_only=1,
				hidden=1,
				no_copy=1,
				default="0",
			),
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
	for doctype in ("Sales Order", "Work Order"):
		fields[doctype].append(dict(fieldname=SUPPLY_SUBMITTED, label="Supply Submitted On",
			fieldtype="Datetime", read_only=1, hidden=1, no_copy=1))
	create_custom_fields(fields, update=True)
	ensure_work_order_plan_schema()
	frappe.db.add_index("AKI Supply Demand", ["company", "item_code", "warehouse"], "supply_stock_lookup")
	frappe.db.add_index(
		"AKI Supply Allocation", ["reference_type", "reference_row", "kind"], "supply_incoming_lookup"
	)


def ensure_work_order_plan_schema():
	create_custom_fields({"Work Order": [
		dict(
			fieldname=STOCK_BUILD_QTY,
			label="Planned Stock Build Quantity",
			fieldtype="Float",
			insert_after="qty",
			read_only=1,
			no_copy=1,
			default="0",
			depends_on=f"eval:doc.{STOCK_BUILD_QTY}",
		),
		dict(
			fieldname=PLAN_QUANTITY_BASIS,
			label="Production Plan Quantity Basis",
			fieldtype="Long Text",
			insert_after=STOCK_BUILD_QTY,
			hidden=1,
			read_only=1,
			no_copy=1,
		),
	]}, update=True)
	ensure_work_order_indexes()


def ensure_work_order_indexes():
	# Keep locking reads confined to records for the selected work order.
	frappe.db.add_index("Pick List", ["work_order"], "aki_plan_pick_work_order")
	frappe.db.add_index("Batch", ["reference_name"], "aki_plan_batch_work_order")
	frappe.db.add_index("Serial No", ["work_order"], "aki_plan_serial_work_order")
	frappe.db.add_index("Work Order", ["sales_order", "production_item", "docstatus"], "aki_work_order_sales_item")
	if frappe.db.has_column("Work Order", "custom_parent_work_order"):
		frappe.db.add_index("Work Order", ["custom_parent_work_order", "production_item", "fg_warehouse", "docstatus"],
			"aki_work_order_parent_item")


def has_stock_build_field():
	return frappe.db.has_column("Work Order", STOCK_BUILD_QTY)


def sales_production_qty(work):
	return flt(work.qty) - flt(work.get(STOCK_BUILD_QTY))


def plan_quantity_changed_at(work):
	basis = frappe.parse_json(work.get(PLAN_QUANTITY_BASIS))
	return get_datetime(basis["changed_at"]) if basis else None


def remaining_stock_build(work):
	approved = flt(work.get(STOCK_BUILD_QTY))
	if not approved:
		return 0
	# A sales reduction can put a batch into the stock build before the original
	# sales quantity is reached. Count each posted batch once, including losses.
	basis = frappe.parse_json(work.get(PLAN_QUANTITY_BASIS)) or {}
	used = sum(flt(qty) for qty in basis.get("stock_build_batches", {}).values())
	remaining = flt(work.qty) - flt(work.produced_qty) - flt(work.process_loss_qty)
	return max(min(approved - used, remaining), 0)


def remaining_sales_production_qty(work):
	return max(flt(work.qty) - flt(work.produced_qty) - flt(work.process_loss_qty) - remaining_stock_build(work), 0)


def schema_ready():
	required_fields = [
		("Company", PLAN_SUPPLY_FIELD),
		("Sales Order", PLAN_SUPPLY_FIELD),
		("Sales Order", INFER_SUPPLY_FIELD),
		("AKI Supply Demand", "route_basis"),
		("AKI Supply Demand", "root_work_order"),
		*((doctype, SUPPLY_DEMAND_FIELD) for doctype in DEMAND_SOURCE_DOCTYPES),
	]
	return all(
		frappe.db.exists("DocType", doctype) and frappe.db.table_exists(doctype)
		for doctype in ("AKI Supply Demand", "AKI Supply Allocation")
	) and all(
		frappe.get_meta(doctype).has_field(fieldname)
		and frappe.db.table_exists(doctype)
		and frappe.db.has_column(doctype, fieldname)
		for doctype, fieldname in required_fields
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
		# Replanning an already submitted order must never opt it into new sourcing rules.
		if doc.meta.has_field(INFER_SUPPLY_FIELD):
			doc.set(INFER_SUPPLY_FIELD, doc.custom_aki_plan_supply)
	stamp_supply_date(doc)


def stamp_supply_date(doc, method=None):
	from frappe.utils import now_datetime

	if doc.meta.has_field(SUPPLY_SUBMITTED):
		doc.set(SUPPLY_SUBMITTED, now_datetime())


def protect_supply_date(doc, method=None):
	if doc.meta.has_field(SUPPLY_SUBMITTED):
		previous = doc.get_doc_before_save()
		doc.set(SUPPLY_SUBMITTED, previous.get(SUPPLY_SUBMITTED) if previous else None)


def is_independent(work):
	return bool(work and not work.get("sales_order") and not work.get("custom_parent_work_order")
		and not work.get(SUPPLY_DEMAND_FIELD))


def independent_ready():
	return bool(frappe.get_meta("AKI Supply Demand").has_field("root_work_order")
		and frappe.get_meta("Work Order").has_field(SUPPLY_SUBMITTED)
		and frappe.get_meta("Sales Order").has_field(SUPPLY_SUBMITTED))


def standalone_root(work):
	if not independent_ready():
		return None
	if is_independent(work):
		return work.name
	if work and work.get(SUPPLY_DEMAND_FIELD):
		return frappe.db.get_value("AKI Supply Demand", work.get(SUPPLY_DEMAND_FIELD), "root_work_order")
	return None


def active_work(work, *, root=False):
	return bool(work and (work.docstatus == 1 if root else work.docstatus < 2)
		and work.status not in ("Closed", "Stopped", "Completed", "Cancelled"))


def protect_source(doc, method=None):
	if not doc.meta.has_field("custom_aki_supply_demand") or frappe.flags.aki_building_supply:
		return
	previous = doc.get_doc_before_save()
	doc.custom_aki_supply_demand = previous.get("custom_aki_supply_demand") if previous else None
	if doc.doctype == "Work Order" and doc.meta.has_field(STOCK_BUILD_QTY):
		doc.set(STOCK_BUILD_QTY, previous.get(STOCK_BUILD_QTY) if previous else 0)
		if doc.meta.has_field(PLAN_QUANTITY_BASIS):
			doc.set(PLAN_QUANTITY_BASIS, previous.get(PLAN_QUANTITY_BASIS) if previous else None)
		if previous and flt(previous.get(STOCK_BUILD_QTY)) and flt(doc.qty) != flt(previous.qty):
			frappe.throw(_("Use Adjust Planned Production Quantity to change this work order."))
