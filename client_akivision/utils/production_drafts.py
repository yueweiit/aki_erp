"""Prepare a single reviewable production batch. Stock moves only on native submission."""

from collections import defaultdict
from fractions import Fraction
from math import floor, lcm

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.query_builder.functions import Coalesce
from frappe.utils import cint, flt
from pypika.terms import Case, ExistsCriterion

from client_akivision.utils import automatic_delivery, fulfilment_queue, quality_release, supply_setup, supply_stock
from client_akivision.utils import purchase_receiving_automation as receiving
from client_akivision.utils.auto_draft_origin import register_generated_draft
from client_akivision.utils.sample_loan_settings import reserved_warehouses
from client_akivision.utils.stock_entry_types import STOCK_ENTRY_REASON_MAP, is_work_order_return
from client_akivision.utils.submit_retry import retry_job
from client_akivision.utils.supply_planning import (
	DEMAND, EPSILON, demand_key, production_shares, work_references,
)

SWITCH = "custom_aki_auto_production_entries"
GENERATED = "custom_aki_production_draft"
EDITED = "custom_aki_production_edited"
ISSUE = "custom_aki_production_issue"
TRANSFER = "Material Transfer for Manufacture"
MAKE = "Manufacture"
PRODUCTION_PURPOSES = (TRANSFER, MAKE)
ACTIVE_WORK = ("Not Started", "In Process", "Stock Reserved", "Stock Partially Reserved")
_SYSTEM_SAVE = object()


def ensure_schema():
	internal = dict(hidden=1, read_only=1, no_copy=1)
	create_custom_fields({
		"Company": [dict(fieldname=SWITCH, fieldtype="Check", default="0",
			label="Automatically Prepare Production Transfer and Receipt Drafts",
			insert_after=receiving.AUTO_PRODUCTION_QUALITY)],
		"Stock Entry": [
			dict(fieldname=GENERATED, fieldtype="Check", default="0", label="Generated Production Draft", **internal),
			dict(fieldname=EDITED, fieldtype="Check", default="0", label="Manually Edited Production Draft", **internal),
		],
		"Work Order": [dict(fieldname=ISSUE, fieldtype="Small Text", label="Production Draft Issue", **internal)],
	}, update=True)


def schema_ready():
	return receiving._fields_ready([("Company", SWITCH), ("Work Order", ISSUE), ("Stock Entry", GENERATED), ("Stock Entry", EDITED)])


def enabled(company):
	return bool(company and frappe.get_meta("Company").has_field(SWITCH)
		and frappe.get_cached_value("Company", company, SWITCH) and supply_setup.enabled(company))


def service_ready(user, company):
	return receiving.service_ready(user, company, production=True) and frappe.has_permission(
		"Stock Entry", "write", user=user
	)


def validate_company(doc, method=None):
	previous = doc.get_doc_before_save()
	if cint(doc.get(SWITCH)) != cint(previous and previous.get(SWITCH)):
		frappe.only_for("System Manager")
	if not doc.get(SWITCH):
		return
	if not schema_ready():
		frappe.throw(_("Production draft automation is awaiting site synchronization."))
	if not (doc.get(supply_setup.PLAN_SUPPLY_FIELD) and doc.get("custom_enable_layered_manufacturing")
		and doc.get("custom_aki_quality_hold")):
		frappe.throw(_("Enable sales supply planning, layered manufacturing and quarantine receiving first."))
	if not service_ready(doc.get("custom_aki_fulfilment_user"), doc):
		frappe.throw(_("The fulfilment service user needs permission to create and update production drafts."))


def managed(work):
	return bool(work.docstatus == 1 and work.status in ACTIVE_WORK and work.get("custom_aki_supply_demand")
		and work.get("custom_direct_component_supply") and not work.track_semi_finished_goods
		and not (work.operations and work.transfer_material_against == "Job Card") and enabled(work.company))


def _active_work_query(*, draft=False):
	work = frappe.qb.DocType("Work Order")
	demand = frappe.qb.DocType(DEMAND)
	order = frappe.qb.DocType("Sales Order")
	root = frappe.qb.DocType("Work Order").as_("independent_root")
	parent = frappe.qb.DocType("Work Order").as_("component_work")
	active = demand.status != "Released"
	if supply_setup.has_stock_build_field():
		active |= Coalesce(work[supply_setup.STOCK_BUILD_QTY], 0) > 0
	sales_source = ((order.company == work.company) & (order.docstatus == 1)
		& order.status.notin(("Closed", "On Hold", "Cancelled"))
		& (Coalesce(order.custom_aki_fulfilment_paused, 0) == 0))
	work_source = ((Coalesce(demand.sales_order, "") == "") & (root.company == work.company)
		& (root.docstatus == 1) & root.status.isin(ACTIVE_WORK)
		& (parent.company == work.company) & (parent.docstatus < 2)
		& parent.status.notin(("Closed", "Stopped", "Completed", "Cancelled")))
	root_name = Case().when(Coalesce(parent.custom_root_work_order, "") == "", parent.name).else_(
		parent.custom_root_work_order
	)
	return (frappe.qb.from_(work).join(demand).on(demand.name == work[supply_setup.SUPPLY_DEMAND_FIELD])
		.left_join(order).on(order.name == demand.sales_order)
		.left_join(parent).on(parent.name == demand.work_order)
		.left_join(root).on(root.name == root_name)
		.select(work.name).where(
			((work.docstatus == 0) if draft else ((work.docstatus == 1) & work.status.isin(ACTIVE_WORK)))
			& (work.company == demand.company) & (work.production_item == demand.item_code) & active
			& (sales_source | work_source)
		))


def active_source(work, *, lock=True):
	table = frappe.qb.DocType("Work Order")
	query = _active_work_query(draft=work.docstatus == 0).where(table.name == work.name)
	return bool((query.for_update() if lock else query).run())


def filter_active_drafts(query):
	if not frappe.get_meta("Stock Entry").has_field(GENERATED):
		return query
	entry = frappe.qb.DocType("Stock Entry")
	work = frappe.qb.DocType("Work Order")
	active = _active_work_query().where((work.name == entry.work_order) & (work.company == entry.company))
	return query.where((Coalesce(entry[GENERATED], 0) == 0) | ExistsCriterion(active))


def _sales_share(work, *, lock, demand):
	"""Use the same production priority as planning, capped by the live order line."""
	if demand.status == "Released":
		return 0
	order = None
	if demand.get("root_work_order"):
		order, row = supply_stock.demand_source(demand, lock=lock)
		if not order:
			return 0
	else:
		row = frappe.db.get_value("Sales Order Item", {"name": demand.sales_order_item,
			"parent": demand.sales_order}, ["name", "item_code", "stock_qty", "delivered_qty", "conversion_factor"],
			as_dict=True, for_update=lock)
		if not row:
			return 0
	parent = frappe.get_doc("Work Order", demand.work_order, for_update=lock) if demand.work_order else None
	required = supply_stock.live_required_qty(demand, row, parent, lock=lock)
	if required <= EPSILON:
		return 0
	refs, on_hand = demand.supplies, demand.stock_qty
	if lock:
		# A delivery, receipt or sibling work order can commit before replanning runs.
		order = order or frappe.get_doc("Sales Order", demand.sales_order, for_update=True)
		on_hand = supply_stock.current_demand_stock(demand, required, order)
		ambiguous = bool(row and sum(r.item_code == row.item_code for r in order.items) > 1)
		refs = work_references(order, row, parent, demand, ambiguous)
		refs.extend(r for r in demand.supplies if r.kind != "Production")
	return next((qty for ref, qty in production_shares(required, on_hand, refs)
		if ref.reference_name == work.name), 0)


def _components(work, purpose):
	parts = defaultdict(float)
	rows = [row for row in work.required_items if purpose != TRANSFER or row.include_item_in_manufacturing]
	items = supply_stock.component_items(row.item_code for row in rows)
	for row in rows:
		if (item := items.get(row.item_code)) and item.is_stock_item:
			source = work.wip_warehouse if purpose == MAKE and not work.skip_transfer else supply_stock.component_source(work, row)
			parts[(row.item_code, source)] += flt(row.required_qty)
	return parts, items


def _kit_capacity(work, purpose, maximum, *, lock, demand=None):
	source = demand.sales_order_item if demand else work.sales_order_item
	excluded = reserved_warehouses(work.company)
	precision = 0 if frappe.get_cached_value("UOM", work.stock_uom, "must_be_whole_number") else work.precision("qty")
	scale, step = 10 ** precision, 1
	checked_warehouses = set()
	components = []
	parts, items = _components(work, purpose)
	for (code, warehouse), required in sorted(parts.items(), key=lambda part: str(part[0])):
		if required <= 0:
			continue
		if not warehouse or warehouse in excluded:
			frappe.throw(_("Select an available production material warehouse outside sample storage."))
		if warehouse not in checked_warehouses:
			quality_release.warehouse_allowed(warehouse, work.company, "Available")
			checked_warehouses.add(warehouse)
		components.append(frappe._dict(name=demand_key(source, work.name, code, warehouse), company=work.company,
			work_order=work.name, item_code=code, warehouse=warehouse, required_qty=required))
	available_components = list(zip(
		components, supply_stock.component_quantities(components, lock=lock), strict=True,
	))
	posted = supply_stock.posted_component_balances(
		(component.item_code, component.warehouse)
		for component, available in available_components if available > EPSILON
	) if lock else {}
	whole_units = {
		unit: frappe.get_cached_value("UOM", unit, "must_be_whole_number")
		for unit in {items[component.item_code].stock_uom for component in components}
	}
	for component, available in available_components:
		code, warehouse, required = component.item_code, component.warehouse, component.required_qty
		if lock and available > EPSILON and posted[code, warehouse] + EPSILON < available:
			frappe.throw(_("Available stock and the stock ledger disagree. Check the posting time and retry."))
		maximum = min(maximum, available * flt(work.qty) / required)
		if whole_units[items[code].stock_uom]:
			# In output precision units, an integral component requires a multiple
			# of the reduced ratio's denominator. Intersect all such multiples.
			ratio = Fraction(str(flt(required, 9))) / Fraction(str(work.qty)) / scale
			step = lcm(step, ratio.denominator)
	return max(0, (floor(maximum * scale + 1e-8) // step) * step / scale)


def batch_step(work, *, lock=True, sales_share=None, source_checked=False, demand=None):
	finished = flt(work.produced_qty) + flt(work.process_loss_qty)
	remaining = flt(work.qty) - finished
	if work.docstatus != 1 or work.status not in ACTIVE_WORK or remaining <= EPSILON:
		return None, 0
	if work.track_semi_finished_goods or (work.operations and work.transfer_material_against == "Job Card"):
		return None, 0
	if work.get("custom_aki_supply_demand"):
		if not source_checked and not active_source(work, lock=lock):
			return None, 0
		if demand is None:
			demand = frappe.get_doc(DEMAND, work.custom_aki_supply_demand, for_update=lock)
		if sales_share is None:
			sales_share = _sales_share(work, lock=lock, demand=demand)
		remaining = min(remaining, sales_share + supply_setup.remaining_stock_build(work))
		if remaining <= EPSILON:
			return None, 0
	transferred = flt(work.material_transferred_for_manufacturing)
	ready = transferred - finished
	purpose = MAKE if work.skip_transfer or ready > EPSILON else TRANSFER
	maximum = min(remaining, ready) if purpose == MAKE and not work.skip_transfer else remaining
	if work.required_items and supply_setup.enabled(work.company):
		maximum = _kit_capacity(work, purpose, maximum, lock=lock, demand=demand)
	return purpose, maximum


def preview(work):
	"""A read-only decision for the list and form. Submission always rechecks under lock."""
	muted = frappe.flags.mute_messages
	try:
		frappe.flags.mute_messages = True
		return batch_step(work, lock=False)
	except (frappe.PermissionError, frappe.ValidationError, frappe.DoesNotExistError):
		# An invalid warehouse must not prevent viewing other tasks. The worker
		# records the preparation error against this work order.
		return None, 0
	finally:
		frappe.flags.mute_messages = muted


def build_entry(work, purpose, qty):
	from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry_from_work_order

	entry = frappe.get_doc(make_stock_entry_from_work_order(work, purpose, qty))
	if not entry.stock_entry_type:
		reason = "生产入库" if purpose == MAKE else "生产领料"
		configured = STOCK_ENTRY_REASON_MAP[reason]["stock_entry_type"]
		entry.stock_entry_type = frappe.db.get_value("Stock Entry Type", {
			"name": ["in", [configured, purpose]], "purpose": purpose,
		}, "name", order_by="is_standard desc, name asc")
		if not entry.stock_entry_type:
			frappe.throw(_("Configure a Stock Entry Type for {0} first.").format(_(purpose)))
	for warehouse in {row.get(field) for row in entry.items for field in ("s_warehouse", "t_warehouse")} - {None, ""}:
		quality_release.warehouse_allowed(warehouse, work.company)
	register_generated_draft(entry)
	return entry


def batch_draft_condition(entry):
	# Supplemental transfers and returns use the same native purpose. They cannot
	# fulfil a kit and must never be opened or overwritten as a production batch.
	return (
		(entry.docstatus == 0)
		& entry.purpose.isin(PRODUCTION_PURPOSES)
		& (Coalesce(entry.is_return, 0) == 0)
		& (Coalesce(entry.is_additional_transfer_entry, 0) == 0)
	)


def _drafts(work, purpose=None, *, lock=True, limit=2):
	entry = frappe.qb.DocType("Stock Entry")
	query = frappe.qb.from_(entry).select(entry.name).where(
		(entry.work_order == work.name) & (entry.company == work.company) & batch_draft_condition(entry)
	)
	if purpose:
		query = query.where(entry.purpose == purpose)
	query = query.limit(limit)
	return (query.for_update() if lock else query).run(pluck=True)


def _validate_wip(doc, work):
	quality_release.warehouse_allowed(work.wip_warehouse, work.company, "Available")
	if (work.wip_warehouse in reserved_warehouses(work.company)
		or (doc.to_warehouse and doc.to_warehouse != work.wip_warehouse)
		or any(row.t_warehouse != work.wip_warehouse for row in doc.items)):
		frappe.throw(_("Transfer the production materials to this work order's available WIP warehouse."))


def _validate_materials(doc, work):
	if doc.purpose == TRANSFER:
		_validate_wip(doc, work)
	actual = defaultdict(float)
	precision = doc.items[0].precision("transfer_qty") if doc.items else 6
	for row in doc.items:
		if doc.purpose == MAKE and not row.s_warehouse:
			continue  # Finished goods and secondary outputs are validated by ERPNext.
		actual[(row.item_code, row.s_warehouse)] += flt(row.qty) * (flt(row.conversion_factor) or 1)
	error = _("Check the component quantities and source warehouses for this production batch.")
	parts, _items = _components(work, doc.purpose)
	for key, required in parts.items():
		expected = flt(required * flt(doc.fg_completed_qty) / work.qty, precision)
		if abs(flt(actual.pop(key, 0), precision) - expected) > EPSILON:
			frappe.throw(error)
	if actual:
		frappe.throw(error)


def validate_entry(doc, method=None):
	doc.flags.aki_stock_build_used = 0
	if not doc.meta.has_field(GENERATED):
		return
	previous = doc.get_doc_before_save()
	save_context = doc.flags.get("aki_production_save")
	system = (isinstance(save_context, tuple) and len(save_context) == 3
		and save_context[0] is _SYSTEM_SAVE and save_context[1] == frappe.session.user)
	generated = bool(system or (previous and previous.get(GENERATED)))
	doc.set(GENERATED, int(generated))
	doc.set(EDITED, int(generated and not system and (doc.docstatus == 0 or previous.get(EDITED))))
	if generated and (cint(doc.is_return) or cint(doc.is_additional_transfer_entry)
		or (previous and any(doc.get(key) != previous.get(key) for key in ("company", "work_order", "purpose")))):
		frappe.throw(_("The source of a generated production draft cannot be changed."))
	if not doc.work_order or doc.purpose not in PRODUCTION_PURPOSES or not (generated or enabled(doc.company)):
		return
	work = save_context[2] if system and doc.docstatus == 0 else None
	if not work or (work.name, work.company) != (doc.work_order, doc.company):
		work = frappe.get_doc("Work Order", doc.work_order, for_update=True)
	if not generated and not managed(work):
		return
	# ERPNext also uses the transfer purpose for reversing issued materials and
	# supplemental transfers. Neither operation represents a new production kit.
	if not generated and doc.purpose == TRANSFER:
		if is_work_order_return(doc):
			if doc.docstatus == 1 and any(r.s_warehouse != work.wip_warehouse for r in doc.items):
				frappe.throw(_("Return the materials from this work order's WIP warehouse."))
			return
		if cint(doc.is_additional_transfer_entry):
			if doc.docstatus == 1:
				if not active_source(work) or flt(work.material_transferred_for_manufacturing) + EPSILON < flt(work.qty):
					frappe.throw(_("The production batch has changed. Refresh and confirm the quantity again."))
				_validate_wip(doc, work)
			return
	if generated and (work.docstatus != 1 or work.status not in ACTIVE_WORK):
		frappe.throw(_("The source demand is inactive. Review its linked documents."))
	if doc.is_new() and _drafts(work, doc.purpose):
		frappe.throw(_("Review the existing drafts linked to this document."))
	if doc.docstatus == 1:
		demand = frappe.get_doc(DEMAND, work.custom_aki_supply_demand, for_update=True)
		share = _sales_share(work, lock=True, demand=demand)
		purpose, maximum = batch_step(work, sales_share=share, demand=demand)
		if (not doc.from_bom or doc.bom_no != work.bom_no or doc.purpose != purpose
			or not 0 < flt(doc.fg_completed_qty) <= maximum + EPSILON):
			frappe.throw(_("The production batch has changed. Refresh and confirm the quantity again."))
		_validate_materials(doc, work)
		if purpose == MAKE and work.get(supply_setup.STOCK_BUILD_QTY):
			doc.flags.aki_stock_build_used = max(flt(doc.fg_completed_qty) - share, 0)


def protect_issue(doc, method=None):
	if doc.meta.has_field(ISSUE):
		previous = doc.get_doc_before_save()
		doc.set(ISSUE, previous and previous.get(ISSUE))


def _prepare(work):
	company = frappe.get_cached_doc("Company", work.company)
	if not service_ready(company.custom_aki_fulfilment_user, company):
		frappe.throw(_("The fulfilment service user needs permission to create and update production drafts."))
	with automatic_delivery.service_user(work.company):
		work.check_permission("read")
		names = _drafts(work)
		old = frappe.get_doc("Stock Entry", names[0], for_update=True) if names else None
		if old and (len(names) > 1 or not old.get(GENERATED) or old.get(EDITED)):
			return _("A manual or edited production draft exists. Review it before preparing another batch.")
		purpose, qty = batch_step(work, source_checked=True)
		if old and not purpose:
			return _("The source demand is inactive. Review its linked documents.")
		if not purpose or qty <= EPSILON:
			return _("Insufficient materials for the existing draft. Review the batch before submitting.") if old else ""
		if old:
			old.check_permission("read")
			if old.purpose == purpose and abs(flt(old.fg_completed_qty) - qty) <= EPSILON:
				return ""
			if old.purpose != purpose or any(row.serial_and_batch_bundle for row in old.items):
				return _("Review the existing drafts linked to this document.")
		entry = build_entry(work, purpose, qty)
		if purpose == TRANSFER:
			_validate_wip(entry, work)
		if old:
			old.check_permission("write")
			old.set("items", [])
			for row in entry.items:
				old.append("items", row.as_dict(no_nulls=True))
			for key in ("fg_completed_qty", "process_loss_qty", "process_loss_percentage", "from_warehouse", "to_warehouse"):
				old.set(key, entry.get(key))
			entry = old
			register_generated_draft(entry)
		entry.flags.aki_production_save = (_SYSTEM_SAVE, frappe.session.user, work)
		try:
			entry.save()
		finally:
			entry.flags.pop("aki_production_save", None)
		return ""


@retry_job
def process(work_order, source_entry=None):
	from client_akivision.utils.auto_draft_read import notify_follow_up

	company = frappe.db.get_value("Work Order", work_order, "company")
	if not enabled(company):
		return
	# Warm the shared metadata and configuration used to construct the stock document.
	for doctype in ("Work Order", "Stock Entry", "Stock Entry Detail"):
		frappe.get_meta(doctype)
	frappe.get_cached_doc("Stock Settings")
	frappe.get_cached_doc("Company", company)
	supply_stock.lock_company(company)
	work = frappe.get_doc("Work Order", work_order, for_update=True)
	if work.company != company or not managed(work) or not active_source(work):
		return
	issue = receiving._attempt(_prepare, work, savepoint="aki_production_batch") or ""
	if issue != (work.get(ISSUE) or ""):
		frappe.db.set_value("Work Order", work.name, ISSUE, frappe.utils.strip_html(issue), update_modified=False)
	notify_follow_up("Work Order", work.name)
	if source_entry:
		notify_follow_up("Stock Entry", source_entry)


def enqueue(work, source_entry=None, *, queue="short"):
	if managed(work):
		fulfilment_queue.enqueue(process, queue=queue, work_order=work.name,
			**({"coalesce_company": work.company} if queue == "default" and not source_entry else {}),
			**({"source_entry": source_entry} if source_entry else {}))


def _record_stock_build(doc, method):
	# Store the stock portion by receipt so a cancellation restores just its
	# own quantity. The approved quantity on the work order remains unchanged.
	used = flt(doc.flags.aki_stock_build_used)
	field = supply_setup.PLAN_QUANTITY_BASIS
	if (method != "on_cancel" and used <= EPSILON) or not frappe.get_meta("Work Order").has_field(field):
		return
	basis = frappe.parse_json(frappe.db.get_value("Work Order", doc.work_order, field, for_update=True)) or {}
	if not basis:
		return
	batches = basis.setdefault("stock_build_batches", {})
	if method == "on_cancel":
		if batches.pop(doc.name, None) is None:
			return
	else:
		batches[doc.name] = used
	frappe.db.set_value("Work Order", doc.work_order, field, frappe.as_json(basis), update_modified=False)


def changed(doc, method=None):
	if doc.doctype == "Work Order":
		enqueue(doc)
	elif doc.work_order and doc.purpose in PRODUCTION_PURPOSES:
		if doc.purpose == MAKE:
			_record_stock_build(doc, method)
		if enabled(doc.company):
			enqueue(frappe.get_doc("Work Order", doc.work_order), source_entry=doc.name)


@frappe.whitelist(methods=["POST"])
def retry(work_order: str):
	work = frappe.get_doc("Work Order", work_order)
	work.check_permission("read")
	work.check_permission("write")
	frappe.has_permission("Stock Entry", "create", throw=True)
	if not managed(work) or not set(frappe.get_roles()).intersection(("Manufacturing User", "Manufacturing Manager", "System Manager")):
		frappe.throw(_("You do not have access to this production action."), frappe.PermissionError)
	purpose, maximum = batch_step(work, lock=False)
	if not purpose:
		frappe.throw(_("The source demand is inactive. Review its linked documents."))
	if maximum <= EPSILON:
		frappe.throw(_("The production batch has changed. Refresh and confirm the quantity again."))
	enqueue(work)
