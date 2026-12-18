"""Adjust the approved production plan of an unstarted sales work order."""

import math
from collections import Counter

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, now_datetime

from client_akivision.utils import supply_setup
from client_akivision.utils.supply_stock import lock_company


def can_adjust(work):
	return (
		work.docstatus == 1
		and work.status == "Not Started"
		and work.get("custom_direct_component_supply")
		and work.get("custom_auto_fulfilment")
		and work.get("custom_aki_supply_demand")
		and work.sales_order_item
		and work.sales_order
		and not (work.production_plan or work.material_request or work.subcontracting_inward_order)
		and supply_setup.enabled(work.company)
		and supply_setup.has_stock_build_field()
		and frappe.db.has_column("Work Order", supply_setup.PLAN_QUANTITY_BASIS)
		and work.has_permission("write")
		and work.has_permission("submit")
	)


def _check_unstarted(work):
	if work.actual_start_date or any(flt(work.get(field)) for field in (
		"produced_qty", "material_transferred_for_manufacturing", "additional_transferred_qty",
	)):
		frappe.throw(_("Resolve this work order's existing stock documents or job cards before adjusting its plan."))
	from client_akivision.utils import production_drafts

	for doctype in ("Stock Entry", "Job Card", "Pick List"):
		if doctype == "Stock Entry" and production_drafts.managed(work):
			entries = frappe.db.get_values(doctype, {"work_order": work.name, "docstatus": ["<", 2]},
				["name", "docstatus", production_drafts.GENERATED, production_drafts.EDITED],
				as_dict=True, for_update=True, limit=2)
			if not entries or (len(entries) == 1 and entries[0].docstatus == 0
				and entries[0][production_drafts.GENERATED] and not entries[0][production_drafts.EDITED]
				and not frappe.db.exists("Stock Entry Detail", {"parent": entries[0].name,
					"serial_and_batch_bundle": ["is", "set"]})):
				continue
		if frappe.db.get_value(
			doctype, {"work_order": work.name, "docstatus": ["<", 2]}, for_update=True, order_by=None,
		):
			frappe.throw(_("Resolve this work order's existing stock documents or job cards before adjusting its plan."))
	if frappe.db.get_value(
		"Stock Reservation Entry", {"voucher_type": "Work Order", "voucher_no": work.name, "docstatus": 1},
		for_update=True, order_by=None,
	):
		frappe.throw(_("Release this work order's stock reservations before adjusting its plan."))


def _production_batches(work):
	from erpnext.stock.doctype.batch.batch import make_batch

	batches = dict(frappe.qb.get_query(
		"Batch", filters={"reference_doctype": "Work Order", "reference_name": work.name, "item": work.production_item},
		fields=["name", "qty_to_produce"], order_by="creation, name", for_update=True,
	).run())
	precision = work.precision("qty")
	shortage = flt(work.qty - sum(flt(qty) for qty in batches.values()), precision)
	if shortage > 0 and not frappe.get_cached_value("Item", work.production_item, "create_new_batch"):
		frappe.throw(_("Set up enough production batches for this work order before adjusting its quantity."))
	batch_size = flt(work.batch_size) if flt(work.batch_size) > 0 else work.qty
	while shortage > 0:
		qty = min(shortage, batch_size)
		name = make_batch(frappe._dict(
			item=work.production_item, qty_to_produce=qty, reference_doctype=work.doctype, reference_name=work.name,
		))
		batches[name] = qty
		shortage = flt(shortage - qty, precision)
	return batches


def _ensure_tracking_capacity(work):
	if work.track_semi_finished_goods or not (work.has_serial_no or work.has_batch_no):
		return
	if not frappe.db.get_single_value("Manufacturing Settings", "make_serial_no_batch_from_work_order"):
		return

	batches = _production_batches(work) if work.has_batch_no else {None: work.qty}
	if not work.has_serial_no:
		return

	from erpnext.stock.doctype.serial_no.serial_no import get_available_serial_nos

	counts = Counter(
		batch or None for batch, in frappe.qb.get_query(
			"Serial No",
			filters={
				"work_order": work.name, "item_code": work.production_item,
				"status": "Inactive", "warehouse": ["is", "not set"],
			},
			fields=["batch_no"], for_update=True,
		).run()
	)
	if counts.keys() - batches.keys():
		frappe.throw(_("Review the serial numbers and batches already assigned to this work order."))
	shortage = cint(work.qty) - counts.total()
	if shortage <= 0:
		return

	item = frappe.get_cached_value(
		"Item", work.production_item, ["serial_no_series", "item_name", "description"], as_dict=True,
	)
	if not item.serial_no_series:
		frappe.throw(_("Set a serial number series on the finished item to generate the additional serial numbers."))
	timestamp = now_datetime()
	user = frappe.session.user
	rows = []
	for batch, capacity in batches.items():
		added = min(shortage, max(cint(capacity) - counts[batch], 0))
		if added <= 0:
			continue
		rows.extend(
			(serial, serial, work.name, work.production_item, work.company, batch, "Inactive",
			 item.item_name, item.description, timestamp, timestamp, user, user)
			for serial in get_available_serial_nos(item.serial_no_series, added)
		)
		shortage -= added
		if shortage == 0:
			break
	if shortage:
		frappe.throw(_("Review the serial numbers and batches already assigned to this work order."))
	frappe.db.bulk_insert("Serial No", fields=(
		"name", "serial_no", "work_order", "item_code", "company", "batch_no", "status",
		"item_name", "description", "creation", "modified", "owner", "modified_by",
	), values=rows)


@frappe.whitelist(methods=["POST"])
def adjust(work_order: str, quantity: float, modified: str):
	work = frappe.get_doc("Work Order", work_order)
	work.check_permission("write")
	work.check_permission("submit")
	company = work.company
	changed = _("The work order or a related document has changed. Reload the work order before adjusting the plan.")
	try:
		lock_company(company)
		work = frappe.get_doc("Work Order", work_order, for_update=True)
		work.check_permission("write")
		work.check_permission("submit")
		if work.company != company or not can_adjust(work):
			frappe.throw(_("This work order is outside the adjustable sales production plan."))
		if not modified or get_datetime(modified) != get_datetime(work.modified):
			frappe.throw(changed, frappe.TimestampMismatchError)
		_check_unstarted(work)
	except frappe.QueryDeadlockError:
		# A record created after the snapshot may prevent a locking read under MariaDB snapshot isolation.
		frappe.throw(changed, frappe.TimestampMismatchError)

	from erpnext.utilities.transaction_base import validate_uom_is_integer

	from client_akivision.utils import supply_events

	supply_events.validate_source(work)
	old_qty = flt(work.qty)
	sales_qty = supply_setup.sales_production_qty(work)
	if not math.isfinite(quantity) or quantity <= 0 or quantity < sales_qty:
		frappe.throw(_("The planned production quantity must be at least the sales production quantity of {0}.").format(sales_qty))
	new_qty = flt(quantity, work.precision("qty"))
	if new_qty == old_qty:
		return

	basis = frappe.parse_json(work.get(supply_setup.PLAN_QUANTITY_BASIS)) or {
		"qty": old_qty, "materials": {}, "operations": {},
	}
	work.qty = new_qty
	work.set(supply_setup.STOCK_BUILD_QTY, flt(new_qty - sales_qty, work.precision("qty")))
	work.validate_qty()
	work.validate_work_order_against_so()
	# Scale the original quantities, including any material quantities set before submission.
	base_factor = basis["qty"] / old_qty
	factor = new_qty / basis["qty"]
	for row in work.required_items:
		required = basis["materials"].setdefault(row.name, flt(row.required_qty) * base_factor)
		row.required_qty = flt(required * factor, row.precision("required_qty"))
		row.amount = flt(row.required_qty * flt(row.rate), row.precision("amount"))
	validate_uom_is_integer(work, "stock_uom", ["required_qty"])
	for row in work.operations:
		if not row.get("fixed_time"):
			time = basis["operations"].setdefault(row.name, flt(row.time_in_mins) * base_factor)
			row.time_in_mins = flt(time * factor, row.precision("time_in_mins"))
	work.calculate_operating_cost()
	_ensure_tracking_capacity(work)

	# The server owns these derived quantities. Generic edits to the submitted form
	# still use ERPNext's update-after-submit validation.
	for row in work.required_items:
		row.db_set({"required_qty": row.required_qty, "amount": row.amount}, update_modified=False)
	for row in work.operations:
		row.db_set({
			"time_in_mins": row.time_in_mins, "hour_rate": row.hour_rate,
			"planned_operating_cost": row.planned_operating_cost,
		}, update_modified=False)
	basis["changed_at"] = str(now_datetime())
	values = {
		"qty": new_qty,
		supply_setup.STOCK_BUILD_QTY: work.get(supply_setup.STOCK_BUILD_QTY),
		supply_setup.PLAN_QUANTITY_BASIS: frappe.as_json(basis),
		"planned_operating_cost": work.planned_operating_cost,
		"total_operating_cost": work.total_operating_cost,
	}
	if work.meta.has_field("custom_expected_loss_qty"):
		values["custom_expected_loss_qty"] = new_qty * flt(work.get("custom_order_loss_rate_snapshot")) / 100
	work.db_set(values, notify=True)
	work.update_reserved_qty_for_production()
	work.update_planned_qty()
	supply_events.enqueue_order(work.sales_order)
	from client_akivision.utils.production_drafts import enqueue

	enqueue(work)
	work.add_comment(
		"Info",
		_("Planned production changed from {0} to {1}. Sales allocation {2}, stock build {3}.").format(
			old_qty, new_qty, sales_qty, work.get(supply_setup.STOCK_BUILD_QTY),
		),
	)
