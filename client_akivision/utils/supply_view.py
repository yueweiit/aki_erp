"""Permission-scoped planning views and decisions for Desk and the existing shortage dialogs."""

import frappe
from frappe import _
from frappe.utils import flt

from client_akivision.utils import sales_order_auto_fulfilment as fulfilment
from client_akivision.utils import supply_routing, supply_setup, supply_stock
from client_akivision.utils.quality_release import warehouse_allowed
from client_akivision.utils.supply_planning import DEMAND, sync_review
from client_akivision.utils.supply_stock import EPSILON, lock_company


def show_plan_on_form(doc, method=None):
	if not supply_setup.enabled(doc.get("company")):
		return
	managed = doc.get("custom_aki_plan_supply") or doc.get("custom_aki_supply_demand")
	if (doc.doctype == "Work Order" and doc.docstatus == 1 and supply_setup.is_independent(doc)
			and supply_setup.independent_ready()):
		managed = True
		doc.set_onload("aki_independent_supply", True)
	if not managed and doc.doctype == "Work Order" and doc.get("custom_direct_component_supply"):
		managed = frappe.db.exists(DEMAND, {"work_order": doc.name, "company": doc.company})
	if managed:
		doc.set_onload("aki_has_supply_plan", True)
		if doc.doctype == "Work Order":
			from client_akivision.utils.work_order_plan_quantity import can_adjust

			if can_adjust(doc):
				doc.set_onload("aki_can_adjust_planned_production", True)


def scope(doctype, name, write=False):
	if doctype not in ("Sales Order", "Work Order", "Material Request"):
		frappe.throw(_("Unsupported supply planning document."))
	doc = frappe.get_doc(doctype, name)
	doc.check_permission("write" if write else "read")
	if doctype == "Sales Order":
		return doc, {"sales_order": name}
	if doctype == "Material Request":
		return doc, {"name": doc.get("custom_aki_supply_demand") or ""}
	return doc, {"work_order": name}


def add_sales_lines(order, demands):
	"""Include lines shipped entirely from stock, which need no persistent planning record."""
	roots = {d.sales_order_item: d for d in demands if not d.work_order and d.status != "Released"}
	for d in demands:
		if not d.work_order:
			roots.setdefault(d.sales_order_item, d)
	delivery_refs = []
	for r in order.items:
		if not fulfilment._is_production_candidate(r):
			continue
		pending = fulfilment._get_pending_stock_qty(r)
		if r.name not in roots:
			status = "Delivered" if pending <= EPSILON else "Awaiting supply planning"
			if order.docstatus == 2 or order.status in ("Closed", "Cancelled", "On Hold"):
				status = "Released"
			roots[r.name] = frappe._dict(
				name=r.name,
				sales_order=order.name,
				sales_order_item=r.name,
				item_code=r.item_code,
				warehouse=r.warehouse or order.set_warehouse,
				need_date=r.delivery_date or order.delivery_date,
				status=status,
				required_qty=pending,
			)
			demands.append(roots[r.name])
		d = roots[r.name]
		d.ordered_qty = flt(r.stock_qty)
		d.delivered_qty = flt(r.delivered_qty) * (flt(r.conversion_factor) or 1)
		if d.status == "Released" and not d.reason and pending <= EPSILON:
			d.status = "Delivered"
	for r in frappe.get_all(
		"Delivery Note Item",
		filters={"against_sales_order": order.name, "docstatus": 1},
		fields=["so_detail", "parent"],
		order_by="creation,idx",
	):
		if r.so_detail in roots:
			delivery_refs.append(
				frappe._dict(
					parent=roots[r.so_detail].name, reference_type="Delivery Note", reference_name=r.parent
				)
			)
	return delivery_refs


def _may_choose(d):
	if not d.warehouse or flt(d.shortage_qty) <= EPSILON or d.buying_note:
		return False
	if d.status == "Choose Source":
		return not d.route_choice
	# Old demands have no basis. Re-evaluate the saved choice, never the translated error text.
	return (
		d.status == "Review"
		and flt(d.arranged_qty) <= EPSILON
		and (
			d.get("route_basis") in ("InvalidChoice", "InvalidDefault")
			or (not d.get("route_basis") and bool(d.route_choice))
		)
	)


def _routes(d, source):
	if not _may_choose(d) or not source.routes:
		return []
	if d.status == "Review":
		rejected = d.route_choice or supply_routing.MODES.get(source.item.custom_supply_mode)
		if not rejected or rejected in source.routes:
			return []
	elif supply_routing.MODES.get(source.item.custom_supply_mode) and d.get("route_basis") != "Legacy":
		return []  # The item was changed after the last calculation.
	return source.routes


def _set_methods(doc, demands, refs):
	from client_akivision.utils import access_policy

	methods = {d.name: set() for d in demands}
	unassigned = set()
	for r in refs:
		if r.get("kind") == "Unassigned":
			unassigned.add(r.parent)
		if flt(r.qty) + flt(r.held_qty) <= EPSILON:
			continue
		if r.kind == "Production":
			methods[r.parent].add("Manufacture")
		elif r.kind in ("Dedicated", "Request"):
			methods[r.parent].add("Purchase")

	can_edit = doc.doctype != "Material Request" and doc.has_permission("write")
	candidates = [
		d
		for d in demands
		if can_edit
		and d.name not in unassigned
		and _may_choose(d)
		and not (d.status == "Review" and methods[d.name])
	]
	allowed = {
		route
		for route, dt in supply_routing.TARGETS.items()
		if candidates and frappe.has_permission(dt, "create")
	}
	warehouses = {
		wh
		for wh in {d.warehouse for d in candidates}
		if frappe.has_permission("Warehouse", "read", doc=wh) and access_policy.matches("Warehouse", wh)
	}
	sources = (
		supply_routing.sources(
			doc.company,
			[d for d in candidates if d.warehouse in warehouses],
			order=doc if doc.doctype == "Sales Order" else None,
		)
		if allowed
		else {}
	)
	for d in demands:
		basis = d.get("route_basis")
		if basis == "Legacy" and d.status != "Choose Source":
			basis = None
		routes = methods[d.name]
		if d.status not in ("Released", "Delivered") and not d.get("recalculation_pending"):
			if d.route_choice and d.shortage_qty:
				basis = basis or ("InvalidChoice" if d.status == "Review" else "Manual")
				routes.add(d.route_choice)
			elif not routes and basis in ("ItemPurchase", "BuyMaterial"):
				routes.add("Purchase")
			elif not routes and basis in ("ItemManufacture", "MakeOnly", "PreferManufacture"):
				routes.add("Manufacture")
			if not basis and d.status == "Choose Source":
				basis = "Confirm"
			if not basis and routes:
				basis = "Linked"
			if not basis and d.status == "Covered":
				basis = "Allocated"
		d.supply_methods = sorted(routes)
		d.decision_reason = supply_routing.basis_label(basis)
		d.available_routes = (
			[r for r in _routes(d, sources[d.name]) if r in allowed] if d.name in sources else []
		)
		d.can_choose = bool(d.available_routes)
		revision = d.pop("modified", "")
		d.choice_revision = str(revision) if d.can_choose else None


def _active_allocations(rows, refs):
	"""Discount cancelled supply during the gap before replanning, without rewriting the audit trail."""
	states = {}
	tracked = ("Work Order", "Material Request", "Purchase Order")
	for dt in tracked:
		names = {r.reference_name for r in refs if r.reference_type == dt}
		if names:
			states.update(
				{
					(dt, n): status
					for n, status in frappe.get_all(
						dt, filters={"name": ["in", list(names)]}, fields=["name", "docstatus"], as_list=True
					)
				}
			)
	active = []
	for r in refs:
		if r.reference_type not in tracked or states.get((r.reference_type, r.reference_name)) in (0, 1):
			active.append(r)
			continue
		d = rows[r.parent]
		# A completed replan retains zero-quantity references for traceability.
		if d.status in ("Released", "Delivered") or flt(r.qty) + flt(r.held_qty) <= EPSILON:
			continue
		field = "incoming_qty" if r.kind == "Incoming" else "arranged_qty"
		d[field] = max(flt(d[field]) - flt(r.qty), 0)
		d.held_qty = max(flt(d.held_qty) - flt(r.held_qty), 0)
		d.shortage_qty = max(d.required_qty - d.stock_qty - d.incoming_qty - d.held_qty - d.arranged_qty, 0)
		d.status = "Open"
		d.recalculation_pending = True
		d.route_basis = None
		d.reason = ""
	return active, states


@frappe.whitelist()
def get_plan(doctype, name):
	doc, filters = scope(doctype, name)
	return _get_plan(doc, filters)


def _get_plan(doc, filters):
	doctype = doc.doctype
	if not supply_setup.enabled(doc.company) or (
		doctype == "Sales Order" and not doc.get("custom_aki_plan_supply")
	):
		return []
	demands = frappe.get_all(
		DEMAND,
		filters={**filters, "company": doc.company},
		fields=[
			"name",
			"sales_order",
			"sales_order_item",
			"work_order",
			"item_code",
			"warehouse",
			"need_date",
			"required_qty",
			"stock_qty",
			"incoming_qty",
			"held_qty",
			"arranged_qty",
			"shortage_qty",
			"status",
			"route_choice",
			"modified",
			*(["route_basis"] if frappe.get_meta(DEMAND).has_field("route_basis") else []),
			"reason",
			"buying_note",
		],
		order_by="creation,name",
	)
	delivery_refs = add_sales_lines(doc, demands) if doctype == "Sales Order" else []
	if not demands:
		return []
	rows = {d.name: d for d in demands}
	units = dict(
		frappe.get_all(
			"Item",
			filters={"name": ["in", {d.item_code for d in demands}]},
			fields=["name", "stock_uom"],
			as_list=True,
		)
	)
	po_numbers = dict(
		frappe.get_all(
			"Sales Order",
			filters={"name": ["in", {d.sales_order for d in demands}]},
			fields=["name", "po_no"],
			as_list=True,
		)
	)
	refs = frappe.get_all(
		"AKI Supply Allocation",
		filters={"parent": ["in", list(rows)]},
		fields=["parent", "reference_type", "reference_name", "qty", "held_qty", "kind"],
		order_by="idx",
	)
	refs, states = _active_allocations(rows, refs)
	_set_methods(doc, demands, refs)
	for d in demands:
		d.references = []
		d.stock_uom = units.get(d.item_code)
		d.customer_order_no = po_numbers.get(d.sales_order)
		if d.work_order and not frappe.has_permission("Work Order", "read", doc=d.work_order):
			d.work_order = None
		# Readers of a work order receive only its own component demands. Do not return internal sales links.
		d.pop("sales_order", None)
		if doctype != "Sales Order":
			d.pop("sales_order_item", None)
	refs.extend(delivery_refs)
	actions = {name: set() for name in rows}
	seen = set()
	read_access = {}
	for r in refs:
		if r.get("kind") == "Incoming" and flt(r.qty) + flt(r.held_qty) <= EPSILON:
			continue
		key = (r.parent, r.reference_type, r.reference_name)
		if r.get("kind") == "Transfer":
			actions[r.parent].add("Awaiting Warehouse Transfer")
		elif flt(r.qty) > 0:
			action = {
				("Work Order", 0): "Production to release work order",
				("Work Order", 1): "Production in progress",
				("Material Request", 0): "Approve purchase request",
				("Material Request", 1): "Purchasing to confirm terms",
				("Purchase Order", 0): "Purchasing to submit order",
				("Purchase Order", 1): "Awaiting receipt",
			}.get((r.reference_type, states.get((r.reference_type, r.reference_name))))
			if action:
				actions[r.parent].add(action)
		if key not in seen:
			target = r.reference_type, r.reference_name
			if target not in read_access:
				read_access[target] = frappe.has_permission(r.reference_type, "read", doc=r.reference_name)
			if read_access[target]:
				rows[r.parent].references.append(dict(doctype=r.reference_type, name=r.reference_name))
		seen.add(key)
	for d in demands:
		if d.held_qty:
			actions[d.name].add("Awaiting Quality Release")
		d.next_actions = sorted(actions[d.name]) if d.status != "Released" else []
	return demands


def _check_open_gap(d):
	"""Recheck live commitments while holding the company lock, before recording a decision."""
	order, row = supply_stock.demand_source(d)
	if (
		not order
		or (row and not fulfilment._is_production_candidate(row))
		or (
			not d.work_order
			and (not row or row.item_code != d.item_code or (row.warehouse or order.set_warehouse) != d.warehouse)
		)
	):
		frappe.throw(_("The source demand is inactive. Review its linked documents."))
	balance, refs = supply_stock.current_supply_balance(d, order, row, for_choice=True)
	if (
		balance >= -EPSILON
		or abs(balance + flt(d.shortage_qty)) > EPSILON
		or any(r.kind == "Unassigned" for r in refs)
		or (
			d.status == "Review"
			and any(
				r.kind in ("Dedicated", "Request", "Production") and r.qty + r.held_qty > EPSILON
				for r in refs
			)
		)
	):
		frappe.throw(_("Refresh the supply plan before selecting a source."))


def choose(doc, demand, route, revision=None):
	if not isinstance(route, str) or route not in supply_routing.TARGETS:
		frappe.throw(_("Choose whether to purchase or manufacture this shortage."))
	d = frappe.get_doc(DEMAND, demand, for_update=True)
	if (
		d.company != doc.company
		or not supply_setup.enabled(doc.company)
		or (doc.doctype == "Sales Order" and d.sales_order != doc.name)
		or (doc.doctype == "Work Order" and d.work_order != doc.name)
		or doc.doctype not in ("Sales Order", "Work Order")
	):
		frappe.throw(_("This demand is outside the selected document."), frappe.PermissionError)
	frappe.has_permission(supply_routing.TARGETS[route], "create", throw=True)
	if d.route_choice == route and d.status in ("Open", "Covered"):
		return None  # A repeated confirmation must not queue another job.
	if (
		not _may_choose(d)
		or (revision and str(d.modified) != revision)
		or (d.status == "Review" and not revision)
	):
		frappe.throw(_("Refresh the supply plan before selecting a source."))
	warehouse_allowed(d.warehouse, d.company, "Available")
	source = supply_routing.sources(d.company, [d], lock=True)[d.name]
	if route not in source.routes:
		frappe.throw(source.error(route))
	if route not in _routes(d, source):
		frappe.throw(_("Refresh the supply plan before selecting a source."))
	_check_open_gap(d)
	# Claim the choice before releasing the lock. The worker will recheck stock before drafting.
	values = dict(route_choice=route, status="Open", reason="")
	if d.meta.has_field("route_basis"):
		values["route_basis"] = "Manual"
	d.db_set(values)
	sync_review(d)
	return d


@frappe.whitelist(methods=["POST"])
def choose_source(doctype, name, demand, route, revision=None):
	doc, _filters = scope(doctype, name, write=True)
	lock_company(doc.company)
	d = choose(doc, demand, route, revision)
	if d:
		from client_akivision.utils.supply_events import enqueue_demand

		enqueue_demand(d)
	return True


def _managed_order(wo):
	if wo and supply_setup.enabled(wo.company) and (work := supply_setup.standalone_root(wo)):
		return "Work Order", work
	if not wo or not (
		wo.get("custom_aki_supply_demand") or wo.get("sales_order") or wo.get("custom_root_work_order")
	):
		return None
	root = wo.get("sales_order")
	if not root and wo.get("custom_root_work_order"):
		root = frappe.db.get_value("Work Order", wo.custom_root_work_order, "sales_order")
	if (
		not root
		or not frappe.get_meta("Sales Order").has_field(supply_setup.PLAN_SUPPLY_FIELD)
		or not frappe.db.get_value(
			"Sales Order", {"name": root, "company": wo.company}, supply_setup.PLAN_SUPPLY_FIELD
		)
	):
		if wo.get("custom_aki_supply_demand"):
			frappe.throw(_("The source demand is inactive. Review its linked documents."))
		return None
	return "Sales Order", root


def manual_shortages(wo, selections, *, detailed=False):
	"""Handle a managed WO through the same locked planner as automatic fulfilment."""
	root = _managed_order(wo)
	if not root:
		return None
	wo.check_permission("write")
	lock_company(wo.company)
	if not supply_setup.enabled(wo.company):
		frappe.throw(_("The source demand is inactive. Review its linked documents."))
	root_type, root_name = root
	source_field = "root_work_order" if root_type == "Work Order" else "sales_order"

	rows = frappe.qb.get_query(
		DEMAND,
		filters={
			"company": wo.company,
			source_field: root_name,
			"work_order": wo.name,
			"status": ["!=", "Released"],
		},
		fields=["name", "item_code", "warehouse", "status", "route_choice"],
		for_update=True,
	).run(as_dict=True)
	by_item = {(r.item_code, r.warehouse): r for r in rows}
	components = {(r.item_code, supply_stock.component_source(wo, r)) for r in wo.required_items}
	selected = set()
	for selection in selections:
		key = (selection.get("item_code"), selection.get("warehouse"))
		if not all(isinstance(value, str) for value in key) or key in selected:
			frappe.throw(_("Refresh the supply plan before selecting a source."))
		# A resumed order may have no active demands until the worker runs. The old dialog's
		# unchecked "make" box is never consent to purchase a newly calculated shortage.
		if key not in by_item and (key not in components or not selection.get("plan_only")):
			frappe.throw(_("Refresh the supply plan before selecting a source."))
		selected.add(key)
	for selection in selections:
		if selection.get("plan_only"):
			continue
		r = by_item[selection["item_code"], selection["warehouse"]]
		route = "Manufacture" if selection.get("create_work_order") else "Purchase"
		if r.status in ("Choose Source", "Review"):
			if not selection.get("revision") or selection.get("create_work_order") not in (True, False, 0, 1):
				frappe.throw(_("Refresh the supply plan before selecting a source."))
			choose(wo, r.name, route, selection.get("revision"))
		elif (
			selection.get("revision") or (r.status == "Open" and r.route_choice)
		) and route != r.route_choice:
			frappe.throw(_("Refresh the supply plan before selecting a source."))
	created = set()
	if root_type == "Work Order":
		from client_akivision.utils.supply_work_orders import process
	else:
		from client_akivision.utils.automatic_delivery import process
	result = process(root_name) or {}
	for dt, key in (("Work Order", "work_orders"), ("Material Request", "material_requests")):
		created.update((dt, name) for name in result.get(key, []))
	out = dict(created=[], existing=[], unresolved=[])
	current = planned_components(wo)
	if not current and not rows:
		frappe.throw(_("There is no open material demand for this work order."))
	for component, r in current.items():
		if component not in selected:
			continue
		if r.shortage_qty > EPSILON or r.status == "Review":
			out["unresolved"].append(
				dict(
					item_code=r.item_code,
					warehouse=r.warehouse,
					qty=r.shortage_qty,
					reason=r.reason or _("Review the supply plan."),
				)
			)
		for ref in r.references:
			group = "created" if (ref["doctype"], ref["name"]) in created else "existing"
			out[group].append(dict(**ref, item_code=r.item_code))
	return out if detailed else out["created"] + out["existing"]


def planned_components(wo):
	"""None means standalone. An empty managed plan must never use standalone defaults."""
	if not _managed_order(wo):
		return None
	return {(r.item_code, r.warehouse): r for r in get_plan("Work Order", wo.name) if r.status != "Released"}
