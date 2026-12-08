"""Opt-in sales fulfilment using native reservations and submitted Delivery Notes."""
from collections import defaultdict
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime

from client_akivision.utils import sales_order_auto_fulfilment as legacy
from client_akivision.utils.quality_release import state, warehouse_allowed

EPSILON = 0.000001


def enabled(company):
	return bool(company and frappe.get_meta("Company").has_field("custom_aki_auto_delivery")
		and frappe.get_cached_value("Company", company, "custom_aki_auto_delivery"))


@contextmanager
def service_user(company):
	user = frappe.get_cached_value("Company", company, "custom_aki_fulfilment_user")
	if not user or user == "Guest" or not frappe.db.get_value("User", user, "enabled"):
		frappe.throw(_("Configure an enabled fulfilment service user."))
	previous = frappe.session.user
	previous_flag = frappe.flags.aki_fulfilment_running
	try:
		frappe.flags.aki_fulfilment_running = True
		frappe.set_user(user)
		yield
	finally:
		frappe.set_user(previous)
		frappe.flags.aki_fulfilment_running = previous_flag


def validate_company(doc, method=None):
	previous = doc.get_doc_before_save()
	fields = ("custom_aki_auto_delivery", "custom_aki_quality_hold", "custom_aki_fulfilment_user",
		"custom_aki_quarantine_warehouse", "custom_aki_rejected_warehouse")
	if any((doc.get(f) or None) != ((previous.get(f) or None) if previous else None) for f in fields):
		frappe.only_for("System Manager")
	if doc.get("custom_aki_quality_hold"):
		warehouse_allowed(doc.custom_aki_quarantine_warehouse, doc.name, "Quarantine")
		warehouse_allowed(doc.custom_aki_rejected_warehouse, doc.name, "Rejected")
	if doc.get("custom_aki_auto_delivery"):
		if not frappe.db.get_single_value("Selling Settings", "allow_against_multiple_purchase_orders"):
			frappe.throw(_("Enable multiple sales orders against a customer's purchase order before automatic delivery."))
		if not doc.get("custom_aki_quality_hold"):
			frappe.throw(_("Enable quarantine receipt processing before automatic delivery."))
		if not frappe.db.get_single_value("Stock Settings", "enable_stock_reservation") or not frappe.db.get_single_value("Stock Settings", "allow_partial_reservation"):
			frappe.throw(_("Enable stock reservation and partial reservation first."))
		if frappe.db.get_single_value("Stock Settings", "allow_negative_stock"):
			frappe.throw(_("Automatic delivery requires negative stock to be disabled."))
		user = doc.get("custom_aki_fulfilment_user")
		if not user or not frappe.db.get_value("User", {"name": user, "enabled": 1, "user_type": "System User"}, "name"):
			frappe.throw(_("Configure an enabled fulfilment service user."))
		for doctype, ptype in (("Delivery Note", "submit"), ("Delivery Note", "create"), ("Stock Reservation Entry", "submit"), ("Work Order", "create")):
			frappe.has_permission(doctype, ptype, user=user, throw=True)


def validate_order(doc, method=None):
	if not enabled(doc.company):
		return
	if not str(doc.po_no or "").strip():
		frappe.throw(_("Customer Purchase Order is required before submission."))
	duplicate = frappe.db.exists("Sales Order", {"company": doc.company, "customer": doc.customer,
		"po_no": doc.po_no, "docstatus": ["<", 2], "name": ["!=", doc.name]})
	if duplicate:
		frappe.msgprint(_("Another order uses this customer purchase order number. Split orders are allowed."), alert=True)


def reserved(doc, row):
	return frappe.db.sql("""SELECT name,warehouse,reserved_qty-delivered_qty-transferred_qty-consumed_qty AS qty
		FROM `tabStock Reservation Entry` WHERE docstatus=1 AND voucher_type='Sales Order'
		AND voucher_no=%s AND voucher_detail_no=%s
		AND reserved_qty-delivered_qty-transferred_qty-consumed_qty>0 ORDER BY warehouse,name FOR UPDATE""",
		(doc.name, row.name), as_dict=True)


def allocate(doc, row, needed, reserve=True, planned=None):
	from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import get_available_qty_to_reserve
	planned = {} if planned is None else planned
	allocations = defaultdict(float)
	for sre in reserved(doc, row):
		warehouse_allowed(sre.warehouse, doc.company, "Available")
		allocations[sre.warehouse] += flt(sre.qty)
	if sum(allocations.values()) > needed + EPSILON:
		frappe.throw(_("Existing reservations exceed outstanding demand. Review them before retrying."))
	left = max(needed - sum(allocations.values()), 0)
	bins = frappe.db.sql("""SELECT b.name,b.warehouse FROM `tabBin` b JOIN `tabWarehouse` w ON w.name=b.warehouse
		WHERE b.item_code=%s AND w.company=%s AND w.is_group=0 AND w.disabled=0
		AND COALESCE(NULLIF(w.custom_aki_stock_state,''),'Available')='Available'
		AND b.actual_qty>0 ORDER BY b.warehouse FOR UPDATE""", (row.item_code, doc.company), as_dict=True)
	for bin_row in bins:
		if left <= EPSILON: break
		warehouse_allowed(bin_row.warehouse, doc.company, "Available")
		available = max(flt(get_available_qty_to_reserve(row.item_code, bin_row.warehouse)), 0)
		key = (row.item_code, bin_row.warehouse)
		if not reserve:
			available = max(available - planned.get(key, 0), 0)
		qty = min(left, available)
		if qty <= EPSILON: continue
		if not reserve:
			# Manual drafts are not supply. Share available stock across order rows
			# for planning without changing the operator's reservation workflow.
			planned[key] = planned.get(key, 0) + qty
			allocations[bin_row.warehouse] += qty
			left -= qty
			continue
		props = frappe.get_cached_value("Item", row.item_code, ["has_serial_no", "has_batch_no"], as_dict=True)
		sre = frappe.get_doc({"doctype": "Stock Reservation Entry", "item_code": row.item_code,
			"warehouse": bin_row.warehouse, "voucher_type": "Sales Order", "voucher_no": doc.name,
			"voucher_detail_no": row.name, "available_qty": available, "voucher_qty": row.stock_qty,
			"reserved_qty": qty, "stock_uom": row.stock_uom, "company": doc.company, "project": doc.project,
			"has_serial_no": props.has_serial_no, "has_batch_no": props.has_batch_no})
		sre.insert(); sre.submit()
		allocations[bin_row.warehouse] += qty
		left -= qty
	return allocations


def drafts(doc):
	return frappe.db.sql("""SELECT DISTINCT dn.name,dn.custom_auto_fulfilment FROM `tabDelivery Note` dn
		JOIN `tabDelivery Note Item` i ON i.parent=dn.name WHERE dn.docstatus=0 AND i.against_sales_order=%s
		ORDER BY dn.name FOR UPDATE""", doc.name, as_dict=True)


def delivery(doc, quantities, existing=None, use_reserved=False):
	from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
	mapped = make_delivery_note(doc.name, kwargs={"for_reserved_stock": use_reserved})
	remaining = dict(quantities)
	items = []
	for row in mapped.items:
		key = (row.so_detail, row.warehouse) if use_reserved else row.so_detail
		qty = min(flt(row.stock_qty or row.qty * (row.conversion_factor or 1)), remaining.get(key, 0))
		if qty <= EPSILON: continue
		row.qty = qty / (flt(row.conversion_factor) or 1)
		row.stock_qty = qty
		remaining[key] -= qty
		items.append(row.as_dict())
	if any(qty > EPSILON for qty in remaining.values()):
		frappe.throw(_("The delivery mapping did not cover all planned quantities; review the order."))
	if not items: return None
	dn = frappe.get_doc("Delivery Note", existing, for_update=True) if existing else mapped
	dn.set("items", items)
	set_delivery_discount(doc, dn, mapped)
	legacy._set_auto_fulfilment_source(dn, doc.name)
	dn.custom_aki_dispatch_status = "Awaiting Stock"
	dn.run_method("calculate_taxes_and_totals")
	dn.save()
	return dn


def set_delivery_discount(order, delivery_note, mapped):
	# Refresh reused drafts too: their old header describes a different batch.
	for field in ("apply_discount_on", "additional_discount_percentage", "discount_amount"):
		delivery_note.set(field, mapped.get(field))
	if order.additional_discount_percentage or not mapped.discount_amount:
		return
	# Native mapping has already deducted discounts on submitted deliveries.
	# Split that remaining fixed discount by the undiscounted row values; the
	# final delivery receives the rounding remainder in transaction currency.
	by_name = {row.name: row for row in order.items}
	remaining_value = sum(
		flt(row.amount) * legacy._get_pending_stock_qty(row) / flt(row.stock_qty)
		for row in order.items if flt(row.stock_qty) > EPSILON
	)
	batch_value = sum(
		flt(by_name[row.so_detail].amount) * flt(row.stock_qty) / flt(by_name[row.so_detail].stock_qty)
		for row in delivery_note.items if flt(by_name[row.so_detail].stock_qty) > EPSILON
	)
	delivery_note.discount_amount = flt(
		flt(mapped.discount_amount) * min(batch_value / remaining_value, 1) if remaining_value > EPSILON else 0,
		delivery_note.precision("discount_amount"),
	)


def todo(dn, status):
	if dn.doctype == "Delivery Note":
		dn.db_set("custom_aki_dispatch_status", status, update_modified=False)
	assignee = operational_assignee(dn, "warehouse") or frappe.session.user
	name = frappe.db.get_value("ToDo", {"reference_type": dn.doctype, "reference_name": dn.name,
		"custom_aki_warehouse_task": 1}, "name")
	text = {"Awaiting Dispatch": _("Warehouse dispatch confirmation"), "Blocked": _("Automatic delivery needs review")}.get(status, _("Awaiting replenishment"))
	if name:
		frappe.db.set_value("ToDo", name, {"description": text, "status": "Open", "allocated_to": assignee, "assigned_by": frappe.session.user})
	else:
		frappe.get_doc({"doctype": "ToDo", "reference_type": dn.doctype, "reference_name": dn.name,
			"allocated_to": assignee, "assigned_by": frappe.session.user,
			"description": text, "custom_aki_warehouse_task": 1}).insert()


def block_delivery(doc, draft, result, error):
	result["issues"].append(str(error))
	doc.db_set("custom_aki_fulfilment_paused", 1, update_modified=False)
	if draft:
		draft.reload()
		result["draft"] = draft.name
	# A permanently invalid draft must not be saved by bypassing validation.
	# Keep an order-level review task even when native draft validation fails.
	todo(draft or doc, "Blocked")


def finish(doc, result):
	if result["issues"]:
		doc.add_comment("Comment", frappe.utils.escape_html("\n".join(result["issues"])))
	return result


def process(sales_order, notify_user=None):
	try:
		return _process(sales_order, notify_user)
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError) as error:
		# Frappe converts driver errors; RQ retries RetryBackgroundJobError explicitly.
		frappe.db.rollback()
		raise frappe.RetryBackgroundJobError from error


def _process(sales_order, notify_user=None):
	company = frappe.db.get_value("Sales Order", sales_order, "company")
	if not enabled(company): return None
	with service_user(company):
		frappe.db.sql("SELECT name FROM `tabSales Order` WHERE name=%s FOR UPDATE", sales_order)
		doc = frappe.get_doc("Sales Order", sales_order, for_update=True); doc.check_permission("read")
		if doc.docstatus != 1 or doc.status in ("Closed", "On Hold", "Cancelled") or doc.get("custom_aki_fulfilment_paused"):
			return {"skipped": True}
		if not frappe.db.get_single_value("Stock Settings", "enable_stock_reservation") or not frappe.db.get_single_value("Stock Settings", "allow_partial_reservation"):
			frappe.throw(_("Enable stock reservation and partial reservation first."))
		if frappe.db.get_single_value("Stock Settings", "allow_negative_stock") or not frappe.get_cached_value("Company", company, "custom_aki_quality_hold"):
			frappe.throw(_("Automatic delivery requires quarantine processing and non-negative stock."))
		open_drafts = drafts(doc)
		delivery_blocked = any(not d.custom_auto_fulfilment for d in open_drafts) or len(open_drafts) > 1
		existing = open_drafts[0].name if open_drafts and not delivery_blocked else None
		pending, allocations, shortages = {}, {}, {}
		for row in sorted(doc.items, key=lambda r: (r.item_code, r.idx)):
			if not legacy._is_production_candidate(row): continue
			needed = legacy._get_pending_stock_qty(row)
			if needed <= EPSILON: continue
			pending[row.name] = needed
		result = {"delivery_note": None, "draft": None, "work_orders": [], "issues": []}
		if not pending:
			frappe.db.set_value("ToDo", {"reference_type": "Sales Order", "reference_name": doc.name,
				"custom_aki_warehouse_task": 1}, "status", "Closed")
			return result
		baseline = None
		if delivery_blocked:
			result["issues"].append(_("Review existing delivery drafts before automatic fulfilment."))
			todo(doc, "Blocked")
		else:
			frappe.db.set_value("ToDo", {"reference_type": "Sales Order", "reference_name": doc.name,
				"custom_aki_warehouse_task": 1}, "status", "Closed")
			# Persist the complete demand before mapping/saving/submitting a batch.
			frappe.db.savepoint("aki_delivery_draft")
			try:
				baseline = delivery(doc, pending, existing)
				result["draft"] = baseline.name
			except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
				raise
			except Exception as error:
				frappe.db.rollback(save_point="aki_delivery_draft")
				baseline = frappe.get_doc("Delivery Note", existing) if existing else None
				block_delivery(doc, baseline, result, error)
				return finish(doc, result)
		frappe.db.savepoint("aki_delivery_allocation")
		try:
			planned = {}
			for row in sorted(doc.items, key=lambda r: (r.item_code, r.idx)):
				if row.name not in pending: continue
				allocation = allocate(doc, row, pending[row.name], reserve=not delivery_blocked, planned=planned)
				for wh, qty in allocation.items(): allocations[(row.name, wh)] = qty
				shortages[row.name] = max(pending[row.name] - sum(allocation.values()), 0)
		except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
			raise
		except Exception as error:
			frappe.db.rollback(save_point="aki_delivery_allocation")
			block_delivery(doc, baseline, result, error)
			return finish(doc, result)
		if allocations and not delivery_blocked:
			frappe.db.savepoint("aki_delivery_submit")
			try:
				dn = delivery(doc, allocations, baseline.name, use_reserved=True)
				dn.submit()
			except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
				raise
			except Exception as error:
				frappe.db.rollback(save_point="aki_delivery_submit")
				block_delivery(doc, baseline, result, error)
			else:
				result["delivery_note"] = dn.name
				result["draft"] = None
				todo(dn, "Awaiting Dispatch")
				doc.reload()
				pending = {r.name: legacy._get_pending_stock_qty(r) for r in doc.items if r.name in pending and legacy._get_pending_stock_qty(r) > EPSILON}
				if pending:
					frappe.db.savepoint("aki_remaining_delivery")
					try:
						remaining = delivery(doc, pending)
						result["draft"] = remaining.name
						todo(remaining, "Awaiting Stock")
					except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
						raise
					except Exception as error:
						frappe.db.rollback(save_point="aki_remaining_delivery")
						result["draft"] = None
						block_delivery(doc, None, result, error)
		elif not delivery_blocked:
			todo(baseline, "Awaiting Stock")
		work = frappe.db.sql("""SELECT sales_order_item, production_item, SUM(GREATEST(qty-produced_qty-process_loss_qty,0)) qty
			FROM `tabWork Order` WHERE sales_order=%s AND docstatus<2 AND status NOT IN ('Closed','Stopped','Completed','Cancelled')
			GROUP BY sales_order_item, production_item FOR UPDATE""", doc.name, as_dict=True)
		# Finished output awaiting inspection/release is still committed supply.
		held = frappe.db.sql("""SELECT wo.sales_order_item, wo.production_item, SUM(GREATEST(i.transfer_qty
			-COALESCE((SELECT SUM(q.custom_rejected_qty) FROM `tabQuality Inspection` q
			WHERE q.docstatus=1 AND q.reference_type='Stock Entry' AND q.reference_name=s.name
			AND q.custom_aki_source_row=i.name),0)
			-COALESCE((SELECT SUM(r.transfer_qty) FROM `tabStock Entry Detail` r
			JOIN `tabStock Entry` release_doc ON release_doc.name=r.parent WHERE release_doc.docstatus=1
			AND r.custom_aki_source_row=i.name AND r.custom_aki_release_kind='Accepted'),0),0)) qty
			FROM `tabStock Entry` s JOIN `tabStock Entry Detail` i ON i.parent=s.name
			JOIN `tabWork Order` wo ON wo.name=s.work_order
			WHERE s.docstatus=1 AND s.custom_aki_quarantine_receipt=1 AND i.is_finished_item=1
			AND wo.sales_order=%s GROUP BY wo.sales_order_item, wo.production_item""", doc.name, as_dict=True)
		work_qty, unassigned = legacy.work_order_coverage(doc, [*work, *held], result["issues"])
		for name in frappe.get_all("Work Order", filters={"sales_order": doc.name, "custom_auto_fulfilment": 1,
			"docstatus": ["<", 2], "status": ["not in", ["Closed", "Stopped", "Completed", "Cancelled"]]}, pluck="name"):
			assign_production(frappe.get_doc("Work Order", name), result)
		for row in doc.items:
			if row.item_code in unassigned:
				continue
			qty = max(shortages.get(row.name, 0) - work_qty.get(row.name, 0), 0)
			if qty <= EPSILON: continue
			bom = legacy._get_valid_bom(row)
			if not bom:
				result["issues"].append(_("Item {0} is short by {1} and has no active submitted BOM.").format(row.item_code, qty))
				continue
			wo = legacy._create_draft_work_order(doc, row, qty, bom, ignore_permissions=False)
			assign_production(wo, result)
			result["work_orders"].append(wo.name)
		return finish(doc, result)


def stock_changed(doc, method=None):
	if not enabled(doc.company) or doc.docstatus != 1:
		return
	is_reconciliation = doc.doctype == "Stock Reconciliation"
	items = set()
	for row in doc.items:
		if is_reconciliation and flt(row.quantity_difference) <= 0:
			continue
		warehouse = row.get("t_warehouse") or row.get("warehouse")
		if warehouse and state(warehouse) == "Available":
			items.add(row.item_code)
	if items:
		frappe.enqueue("client_akivision.utils.automatic_delivery.replan_items", company=doc.company, items=sorted(items),
			enqueue_after_commit=True, queue="short")


def replan_items(company, items, after=""):
	# Bounded batches, with continuations rather than an unbounded event scan.
	orders = frappe.db.sql("""SELECT DISTINCT so.name FROM `tabSales Order` so JOIN `tabSales Order Item` i ON i.parent=so.name
		WHERE so.company=%s AND so.docstatus=1 AND so.status NOT IN ('Closed','On Hold','Cancelled')
		AND COALESCE(so.custom_aki_fulfilment_paused,0)=0 AND i.item_code IN %s AND i.qty>i.delivered_qty
		AND so.name>%s ORDER BY so.name LIMIT 100""", (company, tuple(items), after), pluck=True)
	for name in orders:
		# Do not deduplicate against an already running job: it may have read
		# stock before this receipt committed. The order lock makes repeats safe.
		frappe.enqueue("client_akivision.utils.automatic_delivery.process", sales_order=name, enqueue_after_commit=True,
			queue="short")
	if len(orders) == 100:
		frappe.enqueue("client_akivision.utils.automatic_delivery.replan_items", company=company, items=items,
			after=orders[-1], enqueue_after_commit=True, queue="short")


def delivery_cancelled(doc, method=None):
	if not doc.get("custom_auto_fulfilment") and not enabled(doc.company): return
	if not frappe.get_meta("Sales Order").has_field("custom_aki_fulfilment_paused"): return
	for order in sorted({r.against_sales_order for r in doc.items if r.against_sales_order}):
		frappe.db.set_value("Sales Order", order, "custom_aki_fulfilment_paused", 1)
	frappe.db.set_value("ToDo", {"reference_type": "Delivery Note", "reference_name": doc.name,
		"custom_aki_warehouse_task": 1}, "status", "Cancelled")


@frappe.whitelist(methods=["POST"])
def resume(sales_order):
	doc = frappe.get_doc("Sales Order", sales_order); doc.check_permission("write")
	if not enabled(doc.company) or doc.docstatus != 1 or doc.status in ("Closed", "On Hold", "Cancelled"):
		frappe.throw(_("Only an active submitted order can resume fulfilment."))
	doc.db_set("custom_aki_fulfilment_paused", 0)
	doc.add_comment("Comment", _("Automatic fulfilment was explicitly resumed."))
	legacy.enqueue_on_submit(doc)
	return {"queued": True}


@frappe.whitelist(methods=["POST"])
def confirm_dispatch(delivery_note):
	if not frappe.get_meta("Delivery Note").has_field("custom_aki_dispatch_status"):
		frappe.throw(_("Warehouse dispatch tracking is not enabled on this site."))
	frappe.db.sql("SELECT name FROM `tabDelivery Note` WHERE name=%s FOR UPDATE", delivery_note)
	doc = frappe.get_doc("Delivery Note", delivery_note, for_update=True)
	doc.check_permission("read")
	frappe.only_for(("Stock User", "Stock Manager"))
	if doc.docstatus != 1 or not doc.get("custom_auto_fulfilment") or doc.is_return:
		frappe.throw(_("Only a submitted automatic delivery can be confirmed as dispatched."))
	for row in doc.items: warehouse_allowed(row.warehouse, doc.company, "Available")
	if doc.custom_aki_dispatch_status != "Dispatched":
		doc.db_set({"custom_aki_dispatch_status": "Dispatched", "custom_aki_dispatched_by": frappe.session.user,
			"custom_aki_dispatched_on": now_datetime()})
		doc.add_comment("Comment", _("Physical dispatch confirmed; no additional stock posting."))
		frappe.db.set_value("ToDo", {"reference_type": "Delivery Note", "reference_name": doc.name,
			"custom_aki_warehouse_task": 1}, "status", "Closed")
	return {"status": "Dispatched"}


def pause_on_return(doc, method=None):
	if doc.get("is_return") and enabled(doc.company):
		for order in sorted({r.against_sales_order for r in doc.items if r.against_sales_order}):
			frappe.db.set_value("Sales Order", order, "custom_aki_fulfilment_paused", 1)


def order_status_changed(doc, method=None):
	if not enabled(doc.company) or doc.status not in ("Closed", "On Hold", "Cancelled"):
		return
	frappe.db.set_value("ToDo", {"reference_type": "Sales Order", "reference_name": doc.name,
		"custom_aki_warehouse_task": 1}, "status", "Cancelled")
	for row in drafts(doc):
		if row.custom_auto_fulfilment:
			frappe.db.set_value("ToDo", {"reference_type": "Delivery Note", "reference_name": row.name,
				"custom_aki_warehouse_task": 1}, "status", "Cancelled")


def operational_assignee(doc, kind):
	from client_akivision.utils import access_policy as policy
	roles = ("Stock User", "Stock Manager") if kind == "warehouse" else ("AKI Production Operator",)
	users = frappe.db.sql("""SELECT DISTINCT u.name FROM `tabUser` u JOIN `tabHas Role` r
		ON r.parent=u.name AND r.parenttype='User' WHERE u.enabled=1 AND u.user_type='System User'
		AND r.role IN %s AND u.name NOT IN ('Administrator', %s) ORDER BY u.name""",
		(roles, frappe.session.user), pluck=True)
	warehouses = {r.warehouse for r in doc.items if r.get("warehouse")} if kind == "warehouse" else {doc.fg_warehouse}
	for user in users:
		if policy.is_admin(user) or (policy.enabled() and policy.WAREHOUSE_SCOPE not in policy.roles(user)):
			continue
		if not warehouses or not all(w and policy.matches("Warehouse", w, user)
			and frappe.has_permission("Warehouse", "read", doc=w, user=user) for w in warehouses):
			continue
		if kind == "warehouse":
			if frappe.has_permission(doc.doctype, "read", doc=doc, user=user):
				return user
		elif frappe.has_permission("Work Order", "submit", user=user):
			return user
	return None


def assign_production(work_order, result):
	assignee = operational_assignee(work_order, "production")
	if not assignee:
		message = _("No production operator is assigned to the work order warehouse. Assign a responsible operator before production.")
		if message not in result["issues"]:
			result["issues"].append(message)
		assignee = frappe.session.user
	# Serialize callers via the sales order lock; the same plan has one assignment.
	name = frappe.db.get_value("ToDo", {"reference_type": "Work Order", "reference_name": work_order.name,
		"custom_aki_warehouse_task": 1}, "name")
	values = {"allocated_to": assignee, "assigned_by": frappe.session.user,
		"description": _("Review and schedule replenishment production"), "status": "Open"}
	if name:
		frappe.db.set_value("ToDo", name, values)
	else:
		frappe.get_doc({"doctype": "ToDo", "reference_type": "Work Order", "reference_name": work_order.name,
			"custom_aki_warehouse_task": 1, **values}).insert()


def sync_production_task(doc, method=None):
	work_order = doc.name if doc.doctype == "Work Order" else doc.get("work_order")
	if not work_order:
		return
	work = frappe.db.get_value("Work Order", work_order, ["docstatus", "status", "custom_auto_fulfilment"], as_dict=True)
	if not work or not work.custom_auto_fulfilment:
		return
	status = "Cancelled" if work.docstatus == 2 else "Closed" if work.status in {"Completed", "Closed", "Stopped"} else "Open"
	frappe.db.set_value("ToDo", {"reference_type": "Work Order", "reference_name": work_order,
		"custom_aki_warehouse_task": 1}, "status", status)
