"""Plan purchase and manufacture drafts against actual sales rows and first-level BOM requirements."""

import hashlib
from collections import defaultdict
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.model import child_table_fields, default_fields, optional_fields
from frappe.utils import flt, get_datetime, getdate, now_datetime, nowdate

from client_akivision.utils import sales_order_auto_fulfilment as fulfilment
from client_akivision.utils import supply_routing, supply_setup
from client_akivision.utils import supply_stock as stock
from client_akivision.utils.quality_release import warehouse_allowed

DEMAND = "AKI Supply Demand"
EPSILON = stock.EPSILON
OPEN_WORK = ("Closed", "Stopped", "Completed", "Cancelled")
PLAN_METADATA = set(default_fields + child_table_fields + optional_fields) - {"docstatus"}


@contextmanager
def creating_supply():
	previous = frappe.flags.aki_building_supply
	try:
		frappe.flags.aki_building_supply = True
		yield
	finally:
		frappe.flags.aki_building_supply = previous


def demand_key(sales_row, work, item, warehouse):
	parts = (sales_row, work or "", item, warehouse or "")
	return hashlib.sha256(frappe.as_json(parts).encode()).hexdigest()[:32]


def get_demand(order, row, work, item, warehouse):
	root = order.name if order.doctype == "Work Order" else None
	key = demand_key(row.name if row else f"Work Order:{root}", work and work.name, item, warehouse)
	if frappe.db.get_value(DEMAND, key, "name", for_update=True):
		return frappe.get_doc(DEMAND, key, for_update=True)
	d = frappe.new_doc(DEMAND)
	d.update(
		dict(
			company=order.company,
			sales_order=order.name if row else None,
			sales_order_item=row.name if row else None,
			root_work_order=root,
			work_order=work and work.name,
			item_code=item,
			warehouse=warehouse,
			status="Open",
		)
	)
	d.insert(ignore_permissions=True, set_name=key)
	return d


def mark_review(d, reason):
	d.status = "Review"
	d.route_basis = d.get("route_basis") or "Blocked"
	d.reason = reason


def clear_resolved_note(d):
	if not d.buying_note:
		return
	from client_akivision.utils.supply_buying import orders_by_request

	rows = frappe.db.sql("""SELECT i.name, i.stock_qty FROM `tabMaterial Request Item` i
		JOIN `tabMaterial Request` mr ON mr.name=i.parent
		WHERE mr.custom_aki_supply_demand=%s AND mr.company=%s AND mr.docstatus=1
		AND mr.status NOT IN ('Stopped','Cancelled') FOR UPDATE""", (d.name, d.company), as_dict=True)
	ordered = defaultdict(float)
	for order in orders_by_request([row.name for row in rows], lock=True):
		ordered[order.request_row] += flt(order.stock_qty)
	if all(flt(row.stock_qty) - ordered[row.name] <= EPSILON for row in rows):
		d.buying_note = ""


def plan_state(d):
	def values(doc):
		fields = doc.get_valid_dict(convert_dates_to_str=True, ignore_virtual=True)
		return {
			key: flt(value, 9, rounding_method="Commercial Rounding") if isinstance(value, float) else value
			for key, value in fields.items()
			if key not in PLAN_METADATA and value not in (None, "")
		}

	# Order matters for claims with equal priority. Child names and audit fields
	# are regenerated on a save and do not describe the allocation.
	return values(d), [values(ref) for ref in d.supplies]


def save_demand(d, previous, *, quantity_changed_at=None):
	clear_resolved_note(d)
	current = plan_state(d)
	if current != previous:
		# Only internal planning metadata is maintained with elevated access.
		d.save(ignore_permissions=True)
	elif quantity_changed_at and get_datetime(d.modified) < quantity_changed_at:
		# Approvals require a replan after the root work order changes, even
		# when that pass leaves the allocation and child rows identical.
		d.modified = now_datetime()
		frappe.db.set_value(DEMAND, d.name, {}, modified=d.modified)
	sync_review(d)
	return current


def sync_review(d):
	needed = (
		d.status in ("Choose Source", "Review")
		or (d.status == "Released" and bool(d.reason))
		or bool(d.buying_note)
	)
	task = frappe.db.get_value(
		"ToDo",
		{"custom_aki_supply_demand": d.name, "status": "Open"},
		["name", "reference_type", "reference_name", "allocated_to", "description"],
		as_dict=True,
		for_update=True,
	)
	if not needed:
		if task:
			frappe.db.set_value("ToDo", task.name, "status", "Closed")
		return
	target_type, target = ("Work Order", d.work_order) if d.work_order else ("Sales Order", d.sales_order)
	if d.buying_note or d.status == "Released" or (d.status == "Review" and d.arranged_qty > d.required_qty):
		ref = next(
			(
				r
				for r in d.supplies
				if r.reference_type in ("Material Request", "Work Order", "Purchase Order")
			),
			None,
		)
		if ref:
			target_type, target = ref.reference_type, ref.reference_name
	assigned = frappe.db.get_value(
		"ToDo",
		{
			"reference_type": target_type,
			"reference_name": target,
			"status": "Open",
			"allocated_to": ["is", "set"],
		},
		"allocated_to",
	)
	if (
		not assigned
		and target_type in ("Material Request", "Purchase Order")
		and frappe.get_meta("Supplier").has_field("custom_responsible_buyer")
	):
		field = "supplier" if target_type == "Purchase Order" else "custom_preferred_supplier"
		supplier = frappe.db.get_value(target_type, target, field)
		if supplier:
			assigned = frappe.db.get_value("Supplier", supplier, "custom_responsible_buyer")
	assigned = assigned or frappe.db.get_value(target_type, target, "owner")
	if not assigned or not frappe.has_permission(target_type, "read", doc=target, user=assigned):
		assigned = frappe.session.user
	values = dict(
		reference_type=target_type,
		reference_name=target,
		allocated_to=assigned,
		description=frappe.utils.escape_html(_(d.buying_note or d.reason or "Review the supply plan.")),
	)
	if task:
		if any(task.get(key) != value for key, value in values.items()):
			frappe.db.set_value("ToDo", task.name, values)
	else:
		frappe.get_doc(dict(doctype="ToDo", custom_aki_supply_demand=d.name, **values)).insert(
			ignore_permissions=True
		)


def _legacy_waiting(order, d):
	"""A temporary release, full coverage or review cannot resolve a pending manual decision."""
	return (
		order.doctype == "Sales Order" and not order.get(supply_setup.INFER_SUPPLY_FIELD)
		and not d.route_choice
		and (d.status == "Choose Source" or d.get("route_basis") == "Legacy")
	)


def release(d, reason=None, *, keep_waiting=False):
	previous = plan_state(d)
	# A receipt, material issue or finished work order can end demand before the queued refresh runs.
	# Retain only linked documents that still have an open commitment at the time of release.
	refs = (
		stock.purchase_coverage(d, 0) if any(r.kind in ("Request", "Dedicated") for r in d.supplies) else []
	)
	names = {r.reference_name for r in d.supplies if r.kind == "Production"}
	if names:
		held = stock.quarantine_quantities("Work Order", names)
		for work in frappe.qb.get_query(
			"Work Order",
			filters={"name": ["in", list(names)], "docstatus": ["<", 2]},
			fields=["name", "status", "qty", "produced_qty", "process_loss_qty"],
			for_update=True,
		).run(as_dict=True):
			qty = (
				0
				if work.status in OPEN_WORK
				else max(flt(work.qty) - flt(work.produced_qty) - flt(work.process_loss_qty), 0)
			)
			refs.append(
				stock.reference("Production", "Work Order", work.name, qty=qty, held=held.get(work.name, 0))
			)
	executed = [r for r in refs if r.kind != "Incoming" and r.qty + r.held_qty > EPSILON]
	d.set("supplies", executed)
	d.update(
		dict(
			status="Released",
			route_basis="Legacy" if keep_waiting else None,
			reason=reason or "",
			soft_qty=0,
			required_qty=0,
			stock_qty=0,
			incoming_qty=0,
			held_qty=0,
			arranged_qty=0,
			shortage_qty=0,
			buying_note="",
		)
	)
	if executed:
		d.reason = reason or _("Demand ended. Review the linked production or purchasing documents.")
	save_demand(d, previous)


def release_unused(order, seen=(), sales_rows=None):
	source = "root_work_order" if order.doctype == "Work Order" else "sales_order"
	filters = {"company": order.company, source: order.name, "status": ["!=", "Released"]}
	if sales_rows is not None:
		filters["sales_order_item"] = ["in", list(sales_rows)]
	freed = set()
	for name in frappe.get_all(DEMAND, filters=filters, pluck="name"):
		if name in seen:
			continue
		d = frappe.get_doc(DEMAND, name, for_update=True)
		if d.soft_qty or any(r.kind == "Incoming" and r.qty + r.held_qty > EPSILON for r in d.supplies):
			freed.add(d.item_code)
		release(d, keep_waiting=_legacy_waiting(order, d))
	if freed:
		from client_akivision.utils import fulfilment_queue
		from client_akivision.utils.supply_events import replan_affected

		fulfilment_queue.enqueue(
			replan_affected,
			company=order.company,
			items=sorted(freed),
			queue="default",
			coalesce_company=order.company,
			**({"supply_only": True} if frappe.flags.aki_supply_planning_only else {}),
		)


def work_references(order, row, parent, d, ambiguous):
	if parent:
		filters = {
			"custom_parent_work_order": parent.name,
			"production_item": d.item_code,
			"fg_warehouse": d.warehouse,
		}
	else:
		filters = {"sales_order": order.name, "production_item": row.item_code}
	fields = ["name", "qty", "produced_qty", "process_loss_qty", "status", "sales_order_item"]
	if not parent and supply_setup.has_stock_build_field():
		fields.append(supply_setup.STOCK_BUILD_QTY)
		if frappe.db.has_column("Work Order", supply_setup.PLAN_QUANTITY_BASIS):
			fields.append(supply_setup.PLAN_QUANTITY_BASIS)
	works = frappe.qb.get_query(
		"Work Order",
		filters={**filters, "docstatus": ["<", 2]},
		fields=fields,
		order_by="creation,name",
		for_update=True,
	).run(as_dict=True)
	if not parent:
		works = [
			w for w in works if w.sales_order_item == row.name or (not w.sales_order_item and not ambiguous)
		]
	held = stock.quarantine_quantities("Work Order", [w.name for w in works])
	refs = []
	for w in works:
		sales_qty = supply_setup.sales_production_qty(w)
		produced = flt(w.produced_qty)
		lost = flt(w.process_loss_qty)
		held_qty = flt(held.get(w.name))
		open_qty = 0 if w.status in OPEN_WORK else supply_setup.remaining_sales_production_qty(w)
		if w.get(supply_setup.STOCK_BUILD_QTY):
			# Released and rejected quantities are already outside the held balance.
			held_qty = min(held_qty, max(sales_qty - max(produced - held_qty, 0) - lost, 0))
		if open_qty or held_qty:
			refs.append(
				stock.reference("Production", "Work Order", w.name, qty=open_qty, held=held_qty)
			)
	return refs


def create_request(d, order, info):
	mr = frappe.new_doc("Material Request")
	date = max(getdate(nowdate()), getdate(d.need_date))
	mr.update(
		dict(
			company=d.company,
			material_request_type="Purchase",
			schedule_date=date,
			custom_aki_supply_demand=d.name,
			custom_production_shortage_request=1,
			custom_layered_work_order=d.work_order,
			custom_shortage_source_work_order=d.work_order,
			custom_shortage_source_sales_order=d.sales_order,
		)
	)
	mr.custom_preferred_supplier = frappe.db.get_value(
		"Item Default", {"parent": d.item_code, "company": d.company}, "default_supplier"
	)
	item = mr.append(
		"items",
		dict(
			item_code=d.item_code,
			qty=d.shortage_qty,
			uom=info.stock_uom,
			stock_uom=info.stock_uom,
			conversion_factor=1,
			schedule_date=date,
			project=order.project,
		),
	)
	if not d.work_order:
		item.sales_order, item.sales_order_item = order.name, d.sales_order_item
	mr.append(
		"custom_shortage_source_allocations",
		dict(
			source_doctype="Work Order" if d.work_order else "Sales Order",
			source_name=d.work_order or order.name,
			source_row=None if d.work_order else d.sales_order_item,
			work_order=d.work_order,
			item_code=d.item_code,
			warehouse=d.warehouse,
			qty=d.shortage_qty,
		),
	)
	mr.insert()
	return stock.reference("Request", "Material Request", mr.name, mr.items[0].name, d.shortage_qty)


def create_work(d, order, row, parent, bom, result):
	from erpnext.manufacturing.doctype.work_order.work_order import make_work_order

	from client_akivision.utils.automatic_delivery import assign_production

	if parent:
		work = make_work_order(
			bom,
			d.item_code,
			qty=d.shortage_qty,
			company=d.company,
			project=parent.project,
			use_multi_level_bom=0,
		)
		work.update(
			dict(
				custom_aki_supply_demand=d.name,
				custom_direct_component_supply=1,
				custom_layered_mode=1,
				custom_parent_work_order=parent.name,
				custom_root_work_order=parent.custom_root_work_order or parent.name,
				source_warehouse=parent.source_warehouse,
				wip_warehouse=parent.wip_warehouse,
				fg_warehouse=d.warehouse,
				expected_delivery_date=d.need_date,
			)
		)
		work.insert()
	else:
		work = fulfilment._create_draft_work_order(
			order, row, d.shortage_qty, bom, ignore_permissions=False, supply_demand=d.name
		)
	assign_production(work, result)
	result["work_orders"].append(work.name)
	return stock.reference("Production", "Work Order", work.name, qty=d.shortage_qty)


def arrange(d, order, row, work, ancestors, result, *, waiting=False):
	source = supply_routing.sources(
		d.company,
		[d],
		lock=True,
		order=order,
		paths={d.name: tuple(reversed(ancestors))},
		sales_boms={row.name: row.get("bom_no")} if row else {},
	)[d.name]
	route, d.route_basis, error = supply_routing.decide(
		source, d.route_choice, infer=bool(d.get("root_work_order") or order.get(supply_setup.INFER_SUPPLY_FIELD)),
		waiting=waiting,
	)
	if error:
		mark_review(d, error)
		return
	if not route:
		d.status = "Choose Source"
		d.reason = (
			source.bom_error if source.bom_error else
			_("Submit an active BOM to resume manufacturing.") if d.route_basis == "Finished" else
			_("Choose whether to purchase or manufacture this shortage.")
		)
		return
	if route == "Purchase":
		ref = create_request(d, order, source.item)
		result.setdefault("material_requests", []).append(ref.reference_name)
	else:
		ref = create_work(d, order, row, work, source.bom, result)
	d.append("supplies", ref)
	d.arranged_qty += ref.qty
	d.shortage_qty = 0


def production_shares(required, on_hand, refs):
	"""Distribute the uncovered sales/component quantity in work order creation order."""
	budget = max(required - on_hand - sum(
		flt(r.held_qty) + (0 if r.kind == "Production" else flt(r.qty)) for r in refs
	), 0)
	for ref in refs:
		if ref.kind == "Production" and ref.qty > EPSILON:
			needed = min(ref.qty, budget)
			budget -= needed
			yield ref, needed


def _reassign_incoming(displaced):
	"""Apply the other side of a priority change under the same company lock as the new plan."""
	from client_akivision.utils.supply_events import enqueue_order

	allocations, demands, orders = {}, {}, set()
	for r, released, posted in displaced:
		a = allocations.setdefault(r.allocation, dict(qty=flt(r.qty), held_qty=flt(r.held_qty)))
		a["qty"] = max(a["qty"] - released - posted, 0)
		a["held_qty"] += posted
		d = demands.setdefault(r.name, dict(incoming_qty=flt(r.incoming_qty), held_qty=flt(r.held_total)))
		d["incoming_qty"] = max(d["incoming_qty"] - released - posted, 0)
		d["held_qty"] += posted
		d["shortage_qty"] = max(
			flt(r.required_qty) - flt(r.stock_qty) - flt(r.arranged_qty) - d["incoming_qty"] - d["held_qty"], 0
		)
		if r.status == "Covered" and d["shortage_qty"] > EPSILON:
			d["status"] = "Open"
		orders.add(r.sales_order)
	frappe.db.bulk_update("AKI Supply Allocation", allocations, update_modified=False)
	# Displacing incoming stock also invalidates the quantity shown in an open choice dialog.
	frappe.db.bulk_update(DEMAND, demands, update_modified=True)
	for name in sorted(orders):
		enqueue_order(name, bulk=True)


def plan_line(
	order,
	row,
	work,
	item,
	wh,
	required,
	date,
	seen,
	result,
	ancestors=(),
	root_stock=0,
	root_soft=0,
	ambiguous=False,
	sales_production=None,
	coverage_inputs=None,
	quantity_changed_at=None,
):
	d = get_demand(order, row, work, item, wh)
	previous = plan_state(d)
	seen.add(d.name)
	waiting = _legacy_waiting(order, d)
	previous_basis = d.get("route_basis")
	previous_docs = {(r.reference_type, r.reference_name) for r in d.supplies if r.qty > EPSILON}
	d.update(
		dict(
			status="Covered",
			route_basis="Legacy" if waiting else None,
			reason="",
			need_date=date,
			required_qty=required,
			stock_qty=0,
			soft_qty=0,
			incoming_qty=0,
			held_qty=0,
			arranged_qty=0,
			shortage_qty=required,
		)
	)
	d.set("supplies", [])
	if not wh:
		mark_review(d, _("Set the source warehouse on the demand before planning."))
		save_demand(d, previous)
		return
	displaced = []
	try:
		warehouse_allowed(wh, order.company, "Available")
		if work:
			d.stock_qty, d.soft_qty = stock.component_stock(d)
		else:
			d.stock_qty = min(required, root_stock)
			d.soft_qty = min(d.stock_qty, root_soft)
		production = work_references(order, row, work, d, ambiguous)
		net = required - d.stock_qty - sum(r.qty + r.held_qty for r in production)
		refs = production + stock.purchase_coverage(
			d, net, sales_idx=row.idx if row else None,
			sales_submitted=(order.get(supply_setup.SUPPLY_SUBMITTED) or order.creation) if row else None,
			displaced=displaced, inputs=coverage_inputs,
		)
		for ref in refs:
			d.append("supplies", ref)
			d.held_qty += ref.held_qty
			if ref.kind == "Incoming":
				d.incoming_qty += ref.qty
			else:
				d.arranged_qty += ref.qty
		net = required - d.stock_qty - d.arranged_qty - d.held_qty - d.incoming_qty
		d.shortage_qty = max(net, 0)
		if any(r.kind == "Unassigned" for r in refs):
			mark_review(d, _("Confirm the sales order line of existing purchase documents before planning."))
		elif ambiguous:
			mark_review(d, _("Confirm the sales order line of existing work orders before planning."))
		elif net < -EPSILON:
			mark_review(d, _("Existing supply exceeds the outstanding demand. Review the linked documents."))
		elif d.shortage_qty > EPSILON:
			# One invalid BOM or supplier setup must not roll back another line's fulfilment.
			frappe.db.savepoint("aki_supply_draft")
			try:
				with creating_supply():
					arrange(d, order, row, work, ancestors, result, waiting=waiting)
			except (frappe.ValidationError, frappe.PermissionError) as exc:
				frappe.db.rollback(save_point="aki_supply_draft")
				mark_review(d, frappe.utils.strip_html(str(exc)))
		elif d.arranged_qty > EPSILON and any(
			r.qty > EPSILON and (r.reference_type, r.reference_name) in previous_docs
			for r in refs
			if r.kind in ("Production", "Request", "Dedicated")
		):
			d.route_basis = previous_basis
	except (frappe.ValidationError, frappe.PermissionError) as exc:
		mark_review(d, frappe.utils.strip_html(str(exc)))
	if waiting and d.route_basis not in ("ItemManufacture", "MakeOnly", "PreferManufacture"):
		d.route_basis = "Legacy"
	previous = save_demand(d, previous, quantity_changed_at=quantity_changed_at)
	if displaced:
		_reassign_incoming(displaced)
	for ref, needed_work in production_shares(d.required_qty, d.stock_qty, d.supplies):
		if needed_work <= EPSILON:
			continue
		child = frappe.get_doc("Work Order", ref.reference_name)
		if sales_production is not None and child.get(supply_setup.STOCK_BUILD_QTY):
			sales_production[child.name] = needed_work
			continue
		if (
			child.bom_no in ancestors
			or len(ancestors) >= supply_routing.MAX_DEPTH
			or not child.get("custom_direct_component_supply")
		):
			mark_review(d, _("Review the first-level BOM and supply mode of the linked work order."))
			previous = save_demand(d, previous)
			continue
		plan_components(
			order, row, child, date, seen, result, ancestors, ref.qty - needed_work,
			coverage_inputs=coverage_inputs,
			quantity_changed_at=quantity_changed_at,
		)


def plan_components(
	order, row, work, date, seen, result, ancestors=(), unused_output=0, *,
	coverage_inputs=None, quantity_changed_at=None,
):
	if coverage_inputs is None:
		coverage_inputs = stock.PurchaseCoverageInputs()
	if not work.get("custom_root_work_order"):
		quantity_changed_at = supply_setup.plan_quantity_changed_at(work)
	material_date = (
		getdate(work.planned_start_date)
		if work.planned_start_date
		and (
			work.docstatus == 1
			or not work.get("custom_aki_supply_demand")
			or getdate(work.planned_start_date) != getdate(work.creation)
		)
		else getdate(date)
	)
	grouped = defaultdict(float)
	components = [row for row in work.required_items if not row.is_customer_provided_item]
	items = stock.component_items(row.item_code for row in components)
	for component in components:
		item = items.get(component.item_code)
		if not item or not item.is_stock_item:
			continue
		remaining = stock.component_remaining(work, component, unused_output=unused_output)
		grouped[(component.item_code, stock.component_source(work, component))] += remaining
	if row and grouped:
		from client_akivision.utils import supply_work_orders

		supply_work_orders.earlier(order.company, {code for (code, _warehouse), qty in grouped.items() if qty > EPSILON},
			material_date, supply_work_orders.submitted_at(order), order.name)
	for (code, warehouse), qty in grouped.items():
		if qty > EPSILON:
			plan_line(
				order, row, work, code, warehouse, qty, material_date, seen, result, (*ancestors, work.bom_no),
				coverage_inputs=coverage_inputs,
				quantity_changed_at=quantity_changed_at,
			)

	# Re-evaluate only after the complete allocation transaction commits.
	from client_akivision.utils.production_drafts import enqueue

	enqueue(work, queue="default")


def plan_order(order, shortages, ambiguous, result, unreserved, sales_rows=None):
	seen = set()
	sales_production = {}
	coverage_inputs = stock.PurchaseCoverageInputs()
	for row in sorted(order.items, key=lambda r: (getdate(r.delivery_date or order.delivery_date), r.idx)):
		if sales_rows is not None and row.name not in sales_rows:
			continue
		if not fulfilment._is_production_candidate(row):
			continue
		qty = fulfilment._get_pending_stock_qty(row)
		if qty <= EPSILON:
			continue
		plan_line(
			order,
			row,
			None,
			row.item_code,
			row.warehouse or order.set_warehouse,
			qty,
			row.delivery_date or order.delivery_date,
			seen,
			result,
			root_stock=max(qty - shortages.get(row.name, qty), 0),
			root_soft=unreserved.get(row.name, 0),
			ambiguous=row.item_code in ambiguous,
			sales_production=sales_production,
			coverage_inputs=coverage_inputs,
		)
	if supply_setup.has_stock_build_field():
		rows = {row.name: row for row in order.items if sales_rows is None or row.name in sales_rows}
		for linked in frappe.get_all("Work Order", filters={
			"company": order.company, "sales_order": order.name, "docstatus": 1,
			"status": ["not in", OPEN_WORK], supply_setup.STOCK_BUILD_QTY: [">", 0],
		}, fields=["name", "sales_order_item"], order_by="name"):
			if row := rows.get(linked.sales_order_item):
				work = frappe.get_doc("Work Order", linked.name, for_update=True)
				# Keep the approved stock build and the share of production still needed for sales.
				unused_output = supply_setup.remaining_sales_production_qty(work) - sales_production.get(work.name, 0)
				plan_components(
					order, row, work, row.delivery_date or order.delivery_date, seen, result,
					unused_output=max(unused_output, 0),
					coverage_inputs=coverage_inputs,
				)
	release_unused(order, seen, sales_rows)
