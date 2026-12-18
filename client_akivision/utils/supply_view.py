"""Permission-scoped planning views and decisions for Desk and the existing shortage dialogs."""

import frappe
from frappe import _
from frappe.utils import flt

from client_akivision.utils import sales_order_auto_fulfilment as fulfilment
from client_akivision.utils import supply_setup
from client_akivision.utils.supply_planning import DEMAND, MODES
from client_akivision.utils.supply_stock import EPSILON, lock_company


def show_plan_on_form(doc, method=None):
	if not supply_setup.enabled(doc.get("company")):
		return
	managed = doc.get("custom_aki_plan_supply") or doc.get("custom_aki_supply_demand")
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


@frappe.whitelist()
def get_plan(doctype, name):
	doc, filters = scope(doctype, name)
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
			"reason",
			"buying_note",
		],
		order_by="creation,name",
	)
	delivery_refs = add_sales_lines(doc, demands) if doctype == "Sales Order" else []
	if not demands:
		return []
	rows = {d.name: d for d in demands}
	can_edit = doc.has_permission("write")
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
	for d in demands:
		d.can_choose = can_edit and d.status == "Choose Source" and doc.doctype != "Material Request"
		d.references = []
		d.stock_uom = units.get(d.item_code)
		d.customer_order_no = po_numbers.get(d.sales_order)
		if d.work_order and not frappe.has_permission("Work Order", "read", doc=d.work_order):
			d.work_order = None
		# Readers of a work order receive only its own component demands. Do not return internal sales links.
		d.pop("sales_order", None)
		if doctype != "Sales Order":
			d.pop("sales_order_item", None)
	refs = frappe.get_all(
		"AKI Supply Allocation",
		filters={"parent": ["in", list(rows)]},
		fields=["parent", "reference_type", "reference_name", "qty", "held_qty", "kind"],
		order_by="idx",
	)
	refs.extend(delivery_refs)
	states = {}
	for dt in ("Work Order", "Material Request", "Purchase Order"):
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
	actions = {name: set() for name in rows}
	seen = set()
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
		if key not in seen and frappe.has_permission(r.reference_type, "read", doc=r.reference_name):
			rows[r.parent].references.append(dict(doctype=r.reference_type, name=r.reference_name))
		seen.add(key)
	for d in demands:
		if d.held_qty:
			actions[d.name].add("Awaiting Quality Release")
		d.next_actions = sorted(actions[d.name]) if d.status != "Released" else []
	return demands


def choose(doc, demand, route):
	if route not in ("Purchase", "Manufacture"):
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
	if d.route_choice == route:
		return d
	frappe.has_permission("Material Request" if route == "Purchase" else "Work Order", "create", throw=True)
	from client_akivision.utils.quality_release import warehouse_allowed

	warehouse_allowed(d.warehouse, d.company, "Available")
	if d.status != "Choose Source" or MODES.get(
		frappe.get_cached_value("Item", d.item_code, "custom_supply_mode")
	):
		frappe.throw(_("Refresh the supply plan before selecting a source."))
	d.db_set("route_choice", route)
	return d


@frappe.whitelist(methods=["POST"])
def choose_source(doctype, name, demand, route):
	doc, _filters = scope(doctype, name, write=True)
	lock_company(doc.company)
	d = choose(doc, demand, route)
	from client_akivision.utils.supply_events import enqueue_order

	enqueue_order(d.sales_order)
	return True


def manual_shortages(wo, selections):
	"""Handle a managed WO through the same locked planner as automatic fulfilment."""
	if not wo or not (
		wo.get("custom_aki_supply_demand") or wo.get("sales_order") or wo.get("custom_root_work_order")
	):
		return None
	if not supply_setup.enabled(wo.company):
		return None
	root = wo.get("sales_order")
	if not root and wo.get("custom_root_work_order"):
		root = frappe.db.get_value("Work Order", wo.custom_root_work_order, "sales_order")
	if not root or not frappe.db.get_value("Sales Order", root, "custom_aki_plan_supply"):
		return None
	wo.check_permission("write")
	lock_company(wo.company)
	from client_akivision.utils.automatic_delivery import process

	def components():
		return frappe.qb.get_query(
			DEMAND,
			filters={"work_order": wo.name, "status": ["!=", "Released"]},
			fields=["name", "item_code", "warehouse", "status"],
			for_update=True,
		).run(as_dict=True)

	rows = components()
	if not rows:
		process(root)
		rows = components()
		if not rows:
			frappe.throw(_("There is no open material demand for this work order."))
	by_item = {(r.item_code, r.warehouse): r for r in rows}
	selected = set()
	for selection in selections:
		key = (selection.get("item_code"), selection.get("warehouse"))
		selected.add(key)
		r = by_item.get(key)
		if not r:
			frappe.throw(_("Refresh the supply plan before selecting a source."))
		if r.status == "Choose Source":
			choose(wo, r.name, "Manufacture" if selection.get("create_work_order") else "Purchase")
	process(root)
	refs = []
	for r in get_plan("Work Order", wo.name):
		if (r.item_code, r.warehouse) in selected:
			refs.extend(
				dict(doctype=s["doctype"], name=s["name"], item_code=r.item_code) for s in r.references
			)
	return refs


def planned_components(wo):
	if not (wo.get("sales_order") or wo.get("custom_root_work_order") or wo.get("custom_aki_supply_demand")):
		return {}
	if not supply_setup.enabled(wo.company):
		return {}
	return {(r.item_code, r.warehouse): r for r in get_plan("Work Order", wo.name) if r.status != "Released"}
