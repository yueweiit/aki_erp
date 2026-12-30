"""Opt-in sales fulfilment using native reservations and submitted Delivery Notes."""
from collections import defaultdict
from contextlib import contextmanager
from functools import partial
from itertools import groupby

import frappe
from frappe import _
from frappe.model import child_table_fields, default_fields, optional_fields
from frappe.utils import cint, cstr, flt, now_datetime

from client_akivision.utils import sales_order_auto_fulfilment as legacy
from client_akivision.utils import fulfilment_queue, supply_setup, supply_stock
from client_akivision.utils.quality_release import state, warehouse_allowed
from client_akivision.utils.sample_loan_settings import check_sales_warehouse, reserved_warehouses as sample_warehouses
from client_akivision.utils.submit_retry import run_job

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
		# Earlier demand can re-enter the planner as the same service user.
		if user != previous:
			frappe.set_user(user)
		yield
	finally:
		if frappe.session.user != previous:
			frappe.set_user(previous)
		frappe.flags.aki_fulfilment_running = previous_flag


SERVICE_PERMISSIONS = (
	("Sales Order", "read"),
	("Delivery Note", "submit"),
	("Delivery Note", "create"),
	("Stock Reservation Entry", "submit"),
	("Work Order", "create"),
)


def site_requirements():
	return frappe._dict(
		split_orders=bool(frappe.db.get_single_value("Selling Settings", "allow_against_multiple_purchase_orders")),
		stock_reservation=bool(frappe.db.get_single_value("Stock Settings", "enable_stock_reservation")),
		partial_reservation=bool(frappe.db.get_single_value("Stock Settings", "allow_partial_reservation")),
		negative_stock_disabled=not frappe.db.get_single_value("Stock Settings", "allow_negative_stock"),
	)


def is_active_service_user(user):
	return bool(user and frappe.db.get_value("User", {"name": user, "enabled": 1, "user_type": "System User"}, "name"))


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
		requirements = site_requirements()
		if not requirements.split_orders:
			frappe.throw(_("Enable multiple sales orders against a customer's purchase order before automatic delivery."))
		if not doc.get("custom_aki_quality_hold"):
			frappe.throw(_("Enable quarantine receipt processing before automatic delivery."))
		if not requirements.stock_reservation or not requirements.partial_reservation:
			frappe.throw(_("Enable stock reservation and partial reservation first."))
		if not requirements.negative_stock_disabled:
			frappe.throw(_("Automatic delivery requires negative stock to be disabled."))
		user = doc.get("custom_aki_fulfilment_user")
		if not is_active_service_user(user):
			frappe.throw(_("Configure an enabled fulfilment service user."))
		for doctype, ptype in SERVICE_PERMISSIONS:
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
	return reservations_by_row(doc, [row.name])[row.name]


def reservations_by_row(doc, names=None, *, verify_snapshot=False):
	detail_filter = ""
	values = (doc.name,)
	if names and len(names) == 1:
		detail_filter = "AND voucher_detail_no=%s"
		values += (names[0],)
	elif names:
		detail_filter = "AND voucher_detail_no IN %s"
		values += (tuple(names),)
	available_qty = "reserved_qty-delivered_qty-transferred_qty-consumed_qty"
	active = f"{available_qty}>0"
	# The native mapping reads every undelivered reservation, even when this job
	# only allocates one order line. Lock that same set before comparing snapshots.
	if verify_snapshot:
		active = f"({active} OR reserved_qty>delivered_qty)"
	query = f"""SELECT name,modified,warehouse,voucher_detail_no,has_serial_no,has_batch_no,reservation_based_on,
		reserved_qty,delivered_qty,{available_qty} AS qty
		FROM `tabStock Reservation Entry` WHERE docstatus=1 AND voucher_type='Sales Order'
		AND voucher_no=%s {detail_filter} AND {active}
		ORDER BY voucher_detail_no,warehouse,name"""
	current = frappe.db.sql(f"{query} FOR UPDATE", values, as_dict=True)
	if verify_snapshot and frappe.db.sql(query, values, as_dict=True) != current:
		raise SalesSourceSnapshotChanged(doc.name)
	reservations = defaultdict(list)
	for row in current:
		if flt(row.qty) > 0:
			reservations[row.voucher_detail_no].append(row)
	return reservations


class SalesSourceSnapshotChanged(frappe.QueryDeadlockError):
	"""The native mapper would read an older version of the locked delivery inputs."""


def _check_delivery_order_snapshot(snapshot, doc):
	# The native mapper uses a regular read. Another order or warehouse
	# operation may have committed while this worker was acquiring locks.
	if not snapshot or snapshot.docstatus != doc.docstatus or cstr(snapshot.modified) != cstr(doc.modified):
		raise SalesSourceSnapshotChanged(doc.name)


def _check_delivery_item_snapshot(doc):
	# ERPNext can update fulfilment quantities on the line without changing its
	# sales order. Compare those inputs as well as the line's version.
	fields = ("modified", "item_code", "warehouse")
	quantities = ("qty", "stock_qty", "delivered_qty", "stock_reserved_qty", "conversion_factor")
	snapshot = frappe.get_all(
		"Sales Order Item",
		filters={"parent": doc.name, "parentfield": "items", "parenttype": "Sales Order"},
		fields=["name", *fields, *quantities, "delivered_by_supplier", "idx"],
	)

	def versions(items):
		return {item.name: (
			*(cstr(item.get(field)) for field in fields),
			*(flt(item.get(field)) for field in quantities),
			cint(item.get("delivered_by_supplier")), cint(item.get("idx")),
		) for item in items}

	if versions(snapshot) != versions(doc.items):
		raise SalesSourceSnapshotChanged(doc.name)


class ReservationBalanceChanged(frappe.ValidationError):
	"""Bin includes quantities the stock ledger cannot yet reserve."""


def allocate(doc, row, needed, reserve=True, planned=None, sales_rows=(), *, existing=None, stock=None,
	checked_warehouses=None, excluded=None):
	from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import get_available_qty_to_reserve
	from client_akivision.utils.sales_warehouse import CONFIRMED_ON, excluded_warehouses, validate_source_warehouse
	planned = {} if planned is None else planned
	checked = set() if checked_warehouses is None else checked_warehouses
	confirmed = doc.get(CONFIRMED_ON)
	if excluded is None:
		excluded = excluded_warehouses(doc.company) if confirmed else sample_warehouses(doc.company)

	def check_available(warehouse):
		if warehouse not in checked:
			if confirmed:
				validate_source_warehouse(warehouse, doc.company, excluded=excluded)
			else:
				warehouse_allowed(warehouse, doc.company, "Available")
			checked.add(warehouse)

	allocations = defaultdict(float)
	for sre in (reserved(doc, row) if existing is None else existing):
		if confirmed and sre.warehouse != row.warehouse:
			frappe.throw(_("Use the source warehouse confirmed for this sales order line."))
		if not confirmed:
			check_sales_warehouse(doc.company, sre.warehouse, excluded=excluded)
		check_available(sre.warehouse)
		allocations[sre.warehouse] += flt(sre.qty)
	if sum(allocations.values()) > needed + EPSILON:
		frappe.throw(_("Existing reservations exceed outstanding demand. Review them before retrying."))
	left = max(needed - sum(allocations.values()), 0)
	if left <= EPSILON:
		return allocations
	if confirmed:
		check_available(row.warehouse)
	warehouses = stock.warehouses[row.item_code] if stock else supply_stock.available_bins(
		doc.company, row.item_code, warehouse=row.warehouse if confirmed else None, excluded=excluded,
	)
	if confirmed:
		# The same item may appear on several lines confirmed to different warehouses.
		warehouses = [warehouse for warehouse in warehouses if warehouse == row.warehouse]
	for warehouse in warehouses:
		if left <= EPSILON: break
		if not reserve and doc.get("custom_aki_plan_supply") and warehouse != (row.warehouse or doc.set_warehouse):
			continue
		check_available(warehouse)
		if stock or supply_setup.enabled(doc.company):
			if stock:
				available = stock.available(row.item_code, warehouse)
			else:
				free, _own_reserved = supply_stock.available_stock(row.item_code, warehouse)
				other = supply_stock.soft_claims(doc.company, row.item_code, warehouse, sales_rows=sales_rows or (row.name,))
				available = max(free - other, 0)
			# Never plan replacement production from a temporary ledger discrepancy.
			if reserve and available > EPSILON and flt(get_available_qty_to_reserve(
				row.item_code, warehouse
			)) + EPSILON < min(available, left):
				raise ReservationBalanceChanged(_("Available stock and the stock ledger disagree. Check the posting time and retry."))
		else:
			available = max(flt(get_available_qty_to_reserve(row.item_code, warehouse)), 0)
		key = (row.item_code, warehouse)
		if not reserve:
			available = max(available - planned.get(key, 0), 0)
		qty = min(left, available)
		if qty <= EPSILON: continue
		if not reserve:
			# Manual drafts are not supply. Share available stock across order rows
			# for planning without changing the operator's reservation workflow.
			planned[key] = planned.get(key, 0) + qty
			allocations[warehouse] += qty
			left -= qty
			continue
		props = frappe.get_cached_value("Item", row.item_code, ["has_serial_no", "has_batch_no"], as_dict=True)
		sre = frappe.get_doc({"doctype": "Stock Reservation Entry", "item_code": row.item_code,
			"warehouse": warehouse, "voucher_type": "Sales Order", "voucher_no": doc.name,
			"voucher_detail_no": row.name, "available_qty": available, "voucher_qty": row.stock_qty,
			"reserved_qty": qty, "stock_uom": row.stock_uom, "company": doc.company, "project": doc.project,
			"has_serial_no": props.has_serial_no, "has_batch_no": props.has_batch_no})
		sre.insert()
		sre.submit()
		qty = flt(sre.reserved_qty)
		if stock:
			stock.consume(row.item_code, warehouse, qty)
		allocations[warehouse] += qty
		left -= qty
	return allocations


def drafts(doc, *, lock=True):
	query = """SELECT DISTINCT dn.name,dn.custom_auto_fulfilment FROM `tabDelivery Note` dn
		JOIN `tabDelivery Note Item` i ON i.parent=dn.name WHERE dn.docstatus=0 AND i.against_sales_order=%s
		ORDER BY dn.name"""
	return frappe.db.sql(query + (" FOR UPDATE" if lock else ""), doc.name, as_dict=True)


def _draft_contents(doc):
	"""Compare stored fields, including custom fields and the order of child rows."""
	excluded = set(default_fields + child_table_fields + optional_fields)

	def values(row):
		return {key: value for key, value in row.get_valid_dict(
			convert_dates_to_str=True, ignore_nulls=True, ignore_virtual=True,
		).items() if key not in excluded}

	return values(doc), [
		(df.fieldname, [values(row) for row in doc.get(df.fieldname) or ()])
		for df in doc.meta.get_table_fields() if not df.is_virtual
	]


def _validate_waiting_draft(doc):
	# The persisted draft is already locked. Validate it in the save context
	# because warehouse, item and other linked settings may have changed.
	doc.check_if_locked()
	doc.check_permission("write", "save")
	doc.load_doc_before_save(raise_exception=True)
	doc.check_docstatus_transition(doc.get_doc_before_save().docstatus)
	doc.validate_higher_perm_levels()
	doc._validate_links()
	# Follow Frappe's validation order and leave the read markers to a real save.
	doc.run_method("before_validate")
	if not doc.flags.ignore_validate:
		doc.run_method("validate")
		doc.run_method("before_save")
		doc.set_title_field()
	doc._validate()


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
	# The posting path and lines with derived child references use native save.
	can_reuse = (
		existing and not use_reserved and dn.docstatus == 0 and dn.custom_auto_fulfilment
		and not (dn.packed_items or mapped.packed_items)
		and not any(row.get("serial_no") or row.get("batch_no") or row.get("serial_and_batch_bundle")
			for row in [*dn.items, *mapped.items])
	)
	if can_reuse:
		previous_items = list(dn.items)
		before = _draft_contents(dn)
	if use_reserved:
		# A reused shortage draft may predate the stock that has just been released.
		posting = now_datetime()
		dn.update({"posting_date": posting.date(), "posting_time": posting.time(), "set_posting_time": 0})
	dn.set("items", items)
	set_delivery_discount(doc, dn, mapped)
	legacy._set_auto_fulfilment_source(dn, doc.name)
	dn.custom_aki_dispatch_status = "Awaiting Stock"
	dn.run_method("calculate_taxes_and_totals")
	if can_reuse:
		# Native validation populates this field after mapping. Compare the
		# derived rate as stored so it still detects a real change in price.
		dn.set_rate_of_stock_uom()
		if before == _draft_contents(dn):
			dn.set("items", previous_items)
			posting = None if dn.set_posting_time else (dn.posting_date, dn.posting_time)
			_validate_waiting_draft(dn)
			if posting and not dn.set_posting_time:
				# Native validation checks the current posting time. A new
				# timestamp by itself does not require rewriting a draft.
				dn.posting_date, dn.posting_time = posting
			if before == _draft_contents(dn):
				return dn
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
	from client_akivision.utils.sales_warehouse import AWAITING

	if dn.doctype == "Delivery Note" and dn.custom_aki_dispatch_status != status:
		dn.db_set("custom_aki_dispatch_status", status, update_modified=False)
	assignee = operational_assignee(dn, "warehouse")
	if not assignee and status == AWAITING:
		return  # The pending draft is still available in the delivery work list.
	assignee = assignee or frappe.session.user
	text = {AWAITING: _("Confirm Sales Delivery Warehouse"), "Awaiting Dispatch": _("Warehouse dispatch confirmation"),
		"Blocked": _("Automatic delivery needs review")}.get(status, _("Awaiting replenishment"))
	values = dict(description=text, status="Open", allocated_to=assignee, assigned_by=frappe.session.user)
	task = frappe.db.get_value("ToDo", {"reference_type": dn.doctype, "reference_name": dn.name,
		"custom_aki_warehouse_task": 1}, ["name", *values], as_dict=True)
	if task:
		if any(task[key] != value for key, value in values.items()):
			frappe.db.set_value("ToDo", task.name, values)
	else:
		frappe.get_doc({"doctype": "ToDo", "reference_type": dn.doctype, "reference_name": dn.name,
			"custom_aki_warehouse_task": 1, **values}).insert()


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


def waiting_delivery(doc, pending, existing, result, *, error=None, keep_reservations=False):
	frappe.db.savepoint("aki_delivery_waiting")
	try:
		draft = delivery(doc, pending, existing)
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		raise
	except Exception as draft_error:
		frappe.db.rollback(save_point="aki_delivery_waiting")
		if keep_reservations:
			frappe.db.rollback(save_point="aki_delivery_allocation")
		baseline = frappe.get_doc("Delivery Note", existing) if existing else None
		block_delivery(doc, baseline, result, draft_error)
		return None
	result["draft"] = draft.name
	if error:
		block_delivery(doc, draft, result, error)
	return draft


def process(sales_order, notify_user=None, priority_after=None, *, balance_retry=False, background_queue="short",
	supply_only=False):
	from client_akivision.utils.sales_warehouse import uses_warehouse_workflow

	# On retry, take this lock before the first regular read establishes the
	# new snapshot. Otherwise waiting behind another planner can stale it again.
	before_retry = None
	if getattr(frappe.local, "job", None):
		company = frappe.db.get_value("Sales Order", sales_order, "company")
		if supply_setup.enabled(company) or uses_warehouse_workflow(sales_order):
			before_retry = partial(supply_stock.lock_company, company)
	return run_job(_process_and_notify, sales_order, notify_user, priority_after=priority_after,
		balance_retry=balance_retry, background_queue=background_queue, supply_only=supply_only, before_retry=before_retry)


def _process_and_notify(sales_order, notify_user, *, priority_after, balance_retry, background_queue, supply_only=False):
	from client_akivision.utils.auto_draft_read import notify_follow_up

	result = _process(sales_order, notify_user, priority_after=priority_after,
		balance_retry=balance_retry, background_queue=background_queue, supply_only=supply_only)
	if result is not None:
		notify_follow_up("Sales Order", sales_order)
	return result


def process_earlier_lines(order, result, after, balance_retry, background_queue):
	from client_akivision.utils.auto_draft_read import notify_follow_up
	from client_akivision.utils.supply_events import earlier_lines
	from client_akivision.utils.supply_work_orders import submitted_at

	rows = earlier_lines(order, after)
	if not rows:
		return None
	page = rows[:20]

	def priority(r):
		return (str(r.need_date), str(r.submitted), r.sales_order, r.idx)

	# Include our own earlier rows if this order has two dates on opposite sides of a competitor.
	# Match earlier_lines: an unassigned PO lot is shared by item across the company.
	last_by_item = {r.item_code: priority(r) for r in page}
	contenders = list(page)
	for row in order.items:
		last = last_by_item.get(row.item_code)
		key = (str(row.delivery_date or order.delivery_date), str(submitted_at(order)), order.name, row.idx)
		if (
			last and key < last and (not after or len(after) != 4 or key > tuple(after))
			and not row.delivered_by_supplier and legacy._get_pending_stock_qty(row) > EPSILON
		):
			contenders.append(frappe._dict(
				name=row.name, sales_order=order.name, idx=row.idx, need_date=key[0], submitted=key[1]
			))
	for name, group in groupby(sorted(contenders, key=priority), key=lambda r: r.sales_order):
		partial = _process(
			name, sales_rows={r.name for r in group}, balance_retry=balance_retry, locked_company=order.company,
		)
		if name != order.name and partial is not None:
			notify_follow_up("Sales Order", name)
		if partial and partial.get("balance_changed"):
			# Stop the whole priority pass. A later line must not take this stock.
			if not balance_retry:
				queue_balance_retry(order.name, after, background_queue)
				result["queued"] = True
			else:
				result["issues"].append(_("An earlier order is blocked by a stock balance discrepancy."))
			return True
		if name == order.name and partial:
			result["work_orders"].extend(partial.get("work_orders", []))
			if partial.get("material_requests"):
				result.setdefault("material_requests", []).extend(partial["material_requests"])
			result["issues"].extend(partial.get("issues", []))
			result["delivery_note"] = partial.get("delivery_note") or result["delivery_note"]
			result["draft"] = partial.get("draft")
	if len(rows) > len(page):
		fulfilment_queue.enqueue(
			process, sales_order=order.name, priority_after=priority(page[-1]),
			queue="default", background_queue="default", coalesce_company=order.company,
		)
		result["queued"] = True
		return True
	return False


def queue_balance_retry(sales_order, after, background_queue):
	fulfilment_queue.enqueue(process, sales_order=sales_order, balance_retry=True,
		queue=background_queue, **({"background_queue": background_queue} if background_queue != "short" else {}),
		**({"priority_after": after} if after else {}))


def _delivery_work_coverage(doc, issues):
	# The supply planner reads its own quantities. It only needs this legacy
	# lookup to detect work orders whose product appears on multiple lines.
	if doc.get("custom_aki_plan_supply") and len({row.item_code for row in doc.items}) == len(doc.items):
		return {}, set()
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
	return legacy.work_order_coverage(doc, [*work, *held], issues)


def _plan_sales_only(doc, result, sales_rows):
	from client_akivision.utils import sales_warehouse
	from client_akivision.utils.supply_events import planning_only
	from client_akivision.utils.supply_planning import plan_order

	rows = sorted(
		(r for r in doc.items if (sales_rows is None or r.name in sales_rows)
			and legacy._is_production_candidate(r) and legacy._get_pending_stock_qty(r) > EPSILON),
		key=lambda r: (r.delivery_date or doc.delivery_date, r.idx),
	)
	names = [row.name for row in rows]
	existing = reservations_by_row(doc, names) if rows else {}
	excluded = (sales_warehouse.excluded_warehouses(doc.company)
		if doc.get(sales_warehouse.CONFIRMED_ON) else sample_warehouses(doc.company))
	source_pairs = {(r.item_code, r.warehouse or doc.set_warehouse) for r in rows if r.warehouse or doc.set_warehouse}
	available = supply_stock.SalesAllocationStock(
		doc.company, {code for code, _warehouse in source_pairs}, names, source_pairs=source_pairs, excluded=excluded,
	) if len(source_pairs) > 1 else None
	planned, shortages, soft_claims = {}, {}, {}
	checked = set()
	for row in rows:
		needed = legacy._get_pending_stock_qty(row)
		reservations = existing[row.name]
		stock = allocate(doc, row, needed, reserve=False, planned=planned, sales_rows=names,
			existing=reservations, stock=available, checked_warehouses=checked, excluded=excluded)
		warehouse = row.warehouse or doc.set_warehouse
		already_reserved = sum(flt(r.qty) for r in reservations if r.warehouse == warehouse)
		soft_claims[row.name] = max(stock.get(warehouse, 0) - already_reserved, 0)
		shortages[row.name] = max(needed - sum(stock.values()), 0)

	with planning_only():
		_work_qty, ambiguous = _delivery_work_coverage(doc, result["issues"])
		plan_order(doc, shortages, ambiguous, result, soft_claims, sales_rows)
	return finish(doc, result)


def _process(sales_order, notify_user=None, *, sales_rows=None, priority_after=None, balance_retry=False,
	background_queue="short", locked_company=None, supply_only=False):
	from client_akivision.utils import sales_warehouse

	fields = ("company", "docstatus", "modified", *sales_warehouse.ORDER_SCOPE_FIELDS)
	snapshot = frappe.db.get_value("Sales Order", sales_order, fields, as_dict=True)
	company = locked_company or (snapshot and snapshot.company)
	if not enabled(company):
		return None
	supply_only = supply_only or frappe.flags.aki_supply_planning_only
	with service_user(company):
		plan_enabled = supply_setup.enabled(company)
		# Load shared policy and document metadata before taking the planning lock.
		settings = frappe.get_cached_doc("Stock Settings")
		for doctype in ("Sales Order", "Sales Order Item", "Delivery Note", "Delivery Note Item", "Stock Reservation Entry"):
			frappe.get_meta(doctype)
		if not locked_company and (
			plan_enabled or (snapshot and sales_warehouse.regular_order(snapshot, doctype="Sales Order"))
		):
			supply_stock.lock_company(company)
		doc = frappe.get_doc("Sales Order", sales_order, for_update=True)
		if doc.company != company:
			return {"skipped": True}
		result = {"delivery_note": None, "draft": None, "work_orders": [], "issues": []}
		if doc.get(sales_warehouse.PENDING) and sales_warehouse.active_order(doc):
			if supply_only:
				return result
			frappe.has_permission("Delivery Note", "create", throw=True)
			_check_delivery_order_snapshot(snapshot, doc)
			_check_delivery_item_snapshot(doc)
			with sales_warehouse.draft_source_reader(doc):
				result["draft"] = sales_warehouse.prepare_draft(doc)
			return result
		doc.check_permission("read")
		managed = doc.get("custom_aki_plan_supply") and plan_enabled
		if doc.docstatus != 1 or doc.status in ("Closed", "On Hold", "Cancelled") or doc.get("custom_aki_fulfilment_paused"):
			if managed:
				from client_akivision.utils.supply_events import planning_only
				from client_akivision.utils.supply_planning import release_unused
				with planning_only(supply_only):
					release_unused(doc)
			return {"skipped": True}
		if doc.get(sales_warehouse.PENDING):
			return {"skipped": True}
		_check_delivery_order_snapshot(snapshot, doc)
		if supply_only:
			return _plan_sales_only(doc, result, sales_rows) if managed else result
		if sales_rows is None and managed:
			priority_pass = process_earlier_lines(doc, result, priority_after, balance_retry, background_queue)
			if priority_pass:
				return result
			if priority_pass is not None:
				# The priority pass may have fulfilled some of this order's rows.
				doc.reload()
				if doc.get("custom_aki_fulfilment_paused"):
					return result
		if not (settings.enable_stock_reservation and settings.allow_partial_reservation):
			frappe.throw(_("Enable stock reservation and partial reservation first."))
		if settings.allow_negative_stock or not frappe.get_cached_value("Company", company, "custom_aki_quality_hold"):
			frappe.throw(_("Automatic delivery requires quarantine processing and non-negative stock."))
		open_drafts = drafts(doc)
		delivery_blocked = any(not d.custom_auto_fulfilment for d in open_drafts) or len(open_drafts) > 1
		existing = open_drafts[0].name if open_drafts and not delivery_blocked else None
		pending, allocations, shortages, unreserved = {}, {}, {}, {}
		for row in sorted(doc.items, key=lambda r: (r.item_code, r.idx)):
			if not legacy._is_production_candidate(row): continue
			needed = legacy._get_pending_stock_qty(row)
			if needed <= EPSILON: continue
			pending[row.name] = needed
		if not pending:
			if managed:
				from client_akivision.utils.supply_planning import plan_order

				plan_order(doc, {}, set(), result, {}, sales_rows)
			frappe.db.set_value("ToDo", {"reference_type": "Sales Order", "reference_name": doc.name,
				"custom_aki_warehouse_task": 1, "status": ["!=", "Closed"]}, "status", "Closed")
			return result
		recalculating = set(pending) if sales_rows is None else pending.keys() & sales_rows
		if managed and recalculating:
			from client_akivision.utils import supply_work_orders

			dates = {}
			for row in doc.items:
				if row.name in recalculating:
					date = row.delivery_date or doc.delivery_date
					dates.setdefault(date, set()).add(row.item_code)
			for date, codes in sorted(dates.items()):
				supply_work_orders.earlier(company, codes, date, supply_work_orders.submitted_at(doc), doc.name)
		if not recalculating:
			if managed:
				from client_akivision.utils.supply_planning import plan_order

				plan_order(doc, {}, set(), result, {}, sales_rows)
			return result
		if delivery_blocked:
			result["issues"].append(_("Review existing delivery drafts before automatic fulfilment."))
			todo(doc, "Blocked")
		else:
			frappe.db.set_value("ToDo", {"reference_type": "Sales Order", "reference_name": doc.name,
				"custom_aki_warehouse_task": 1, "status": ["!=", "Closed"]}, "status", "Closed")
		frappe.db.savepoint("aki_delivery_allocation")
		try:
			planned = {}
			checked_warehouses = set()
			rows = sorted(
				(r for r in doc.items if r.name in recalculating),
				key=lambda r: (r.item_code, (r.delivery_date or doc.delivery_date) if managed else "", r.idx),
			)
			if delivery_blocked:
				existing_reservations = reservations_by_row(doc, sorted(recalculating))
			else:
				_check_delivery_item_snapshot(doc)
				existing_reservations = reservations_by_row(doc, verify_snapshot=True)
			uncovered = [
				row for row in rows
				if pending[row.name] - sum(flt(sre.qty) for sre in existing_reservations[row.name]) > EPSILON
			]
			confirmed = doc.get(sales_warehouse.CONFIRMED_ON)
			excluded = sales_warehouse.excluded_warehouses(company) if confirmed else sample_warehouses(company)
			stock = None
			if plan_enabled and len(rows) > 1 and uncovered:
				source_pairs = {(row.item_code, row.warehouse) for row in uncovered if row.warehouse} if confirmed else None
				stock = supply_stock.SalesAllocationStock(
					company, {row.item_code for row in uncovered}, recalculating, source_pairs=source_pairs, excluded=excluded,
				)
			for row in rows:
				existing_for_row = existing_reservations[row.name]
				allocation = allocate(
					doc, row, pending[row.name], reserve=not delivery_blocked,
					planned=planned, sales_rows=recalculating, existing=existing_for_row, stock=stock,
					checked_warehouses=checked_warehouses, excluded=excluded,
				)
				if delivery_blocked and doc.get("custom_aki_plan_supply"):
					warehouse = row.warehouse or doc.set_warehouse
					already_reserved = sum(flt(r.qty) for r in existing_for_row if r.warehouse == warehouse)
					unreserved[row.name] = max(allocation.get(warehouse, 0) - already_reserved, 0)
				for wh, qty in allocation.items(): allocations[(row.name, wh)] = qty
				shortages[row.name] = max(pending[row.name] - sum(allocation.values()), 0)
		except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
			raise
		except Exception as error:
			frappe.db.rollback(save_point="aki_delivery_allocation")
			baseline = waiting_delivery(doc, pending, existing, result) if not delivery_blocked else None
			if not baseline and not delivery_blocked:
				return finish(doc, result)
			if isinstance(error, ReservationBalanceChanged):
				if sales_rows is not None:
					result["balance_changed"] = True
					if not balance_retry:
						return result
				elif not balance_retry:
					queue_balance_retry(sales_order, priority_after, background_queue)
					return {**result, "queued": True}
			block_delivery(doc, baseline, result, error)
			return finish(doc, result)
		if allocations and not delivery_blocked:
			frappe.db.savepoint("aki_delivery_submit")
			try:
				dn = delivery(doc, allocations, existing, use_reserved=True)
				dn.submit()
			except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
				raise
			except Exception as error:
				frappe.db.rollback(save_point="aki_delivery_submit")
				if not waiting_delivery(doc, pending, existing, result, error=error, keep_reservations=True):
					return finish(doc, result)
			else:
				result["delivery_note"] = dn.name
				result["draft"] = None
				todo(dn, "Awaiting Dispatch")
				doc.reload()
				pending = {r.name: legacy._get_pending_stock_qty(r) for r in doc.items if r.name in pending and legacy._get_pending_stock_qty(r) > EPSILON}
				if pending:
					if remaining := waiting_delivery(doc, pending, None, result):
						todo(remaining, "Awaiting Stock")
		elif not delivery_blocked:
			baseline = waiting_delivery(doc, pending, existing, result)
			if not baseline:
				return finish(doc, result)
			todo(baseline, "Awaiting Stock")
		work_qty, unassigned = _delivery_work_coverage(doc, result["issues"])
		if doc.get("custom_aki_plan_supply"):
			if managed and not doc.get("custom_aki_fulfilment_paused"):
				from client_akivision.utils.supply_planning import plan_order
				plan_order(doc, shortages, unassigned, result, unreserved, sales_rows)
			return finish(doc, result)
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
	excluded = sample_warehouses(doc.company)
	for row in doc.items:
		if is_reconciliation and flt(row.quantity_difference) <= 0:
			continue
		warehouse = row.get("t_warehouse") or row.get("warehouse")
		if warehouse and state(warehouse) == "Available" and warehouse not in excluded:
			items.add(row.item_code)
	if items:
		fulfilment_queue.enqueue("client_akivision.utils.automatic_delivery.replan_items", company=doc.company,
			items=sorted(items), queue="default", coalesce_company=doc.company)


def replan_items(company, items, after=""):
	from client_akivision.utils import sales_warehouse
	from client_akivision.utils.supply_events import enqueue_order

	# Bounded batches, with continuations rather than an unbounded event scan.
	warehouse_ready = f" AND COALESCE(so.{sales_warehouse.PENDING},0)=0" if sales_warehouse.configured() else ""
	orders = frappe.db.sql(f"""SELECT DISTINCT so.name FROM `tabSales Order` so JOIN `tabSales Order Item` i ON i.parent=so.name
		WHERE so.company=%s AND so.docstatus=1 AND so.status NOT IN ('Closed','On Hold','Cancelled')
		{warehouse_ready}
		AND COALESCE(so.custom_aki_fulfilment_paused,0)=0 AND i.item_code IN %s AND i.qty>i.delivered_qty
		AND so.name>%s ORDER BY so.name LIMIT 100""", (company, tuple(items), after), pluck=True)
	for name in orders:
		enqueue_order(name, bulk=True, company=company)
	if len(orders) == 100:
		fulfilment_queue.enqueue(replan_items, company=company, items=items,
			after=orders[-1], queue="default", coalesce_company=company)


def delivery_cancelled(doc, method=None):
	if not doc.get("custom_auto_fulfilment") and not enabled(doc.company): return
	if not frappe.get_meta("Sales Order").has_field("custom_aki_fulfilment_paused"): return
	pause_delivery_orders(doc)
	frappe.db.set_value("ToDo", {"reference_type": "Delivery Note", "reference_name": doc.name,
		"custom_aki_warehouse_task": 1}, "status", "Cancelled")


@frappe.whitelist(methods=["POST"])
def resume(sales_order):
	doc = frappe.get_doc("Sales Order", sales_order); doc.check_permission("write")
	if not enabled(doc.company) or doc.docstatus != 1 or doc.status in ("Closed", "On Hold", "Cancelled"):
		frappe.throw(_("Only an active submitted order can resume fulfilment."))
	if frappe.db.exists("Serial No", {"custom_akivision_sales_order": doc.name, "custom_akivision_loan_out": ["is", "set"]}):
		frappe.throw(_("Settle converted samples using their lent serial numbers in the on-loan warehouse."))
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
		pause_delivery_orders(doc)


def pause_delivery_orders(doc):
	if supply_setup.enabled(doc.company):
		supply_stock.lock_company(doc.company)
	for order in sorted({r.against_sales_order for r in doc.items if r.against_sales_order}):
		# db_set runs Sales Order.on_change, including the release of shared supply.
		frappe.get_doc("Sales Order", order, for_update=True).db_set("custom_aki_fulfilment_paused", 1)


def order_status_changed(doc, method=None):
	from client_akivision.utils.sales_warehouse import PENDING

	if (not enabled(doc.company) and not doc.get(PENDING)) or doc.status not in ("Closed", "On Hold", "Cancelled"):
		return
	frappe.db.set_value("ToDo", {"reference_type": "Sales Order", "reference_name": doc.name,
		"custom_aki_warehouse_task": 1}, "status", "Cancelled")
	for row in drafts(doc):
		if row.custom_auto_fulfilment:
			frappe.db.set_value("ToDo", {"reference_type": "Delivery Note", "reference_name": row.name,
				"custom_aki_warehouse_task": 1}, "status", "Cancelled")


def operational_assignee(doc, kind):
	from client_akivision.utils import access_policy as policy
	from client_akivision.utils.sales_warehouse import awaiting_draft, can_handle_draft
	roles = ("Stock User", "Stock Manager") if kind == "warehouse" else ("AKI Production Operator",)
	users = frappe.db.sql("""SELECT DISTINCT u.name FROM `tabUser` u JOIN `tabHas Role` r
		ON r.parent=u.name AND r.parenttype='User' WHERE u.enabled=1 AND u.user_type='System User'
		AND r.role IN %s AND u.name NOT IN ('Administrator', %s) ORDER BY u.name""",
		(roles, frappe.session.user), pluck=True)
	warehouses = {r.warehouse for r in doc.items if r.get("warehouse")} if kind == "warehouse" else {doc.fg_warehouse}
	for user in users:
		if policy.is_admin(user) or (policy.enabled() and policy.WAREHOUSE_SCOPE not in policy.roles(user)):
			continue
		if kind == "warehouse" and awaiting_draft(doc):
			if can_handle_draft(doc, user) and all(
				frappe.has_permission("Delivery Note", action, doc=doc, user=user) for action in ("read", "write", "submit")
			):
				return user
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
