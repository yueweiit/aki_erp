"""Wake affected sales lines after native documents commit. No synthetic inventory transactions."""

import frappe
from frappe import _
from frappe.utils import flt

from client_akivision.utils import fulfilment_queue, supply_setup
from client_akivision.utils.supply_planning import DEMAND, release_unused
from client_akivision.utils.purchase_destination import matches_demand
from client_akivision.utils.supply_stock import ACTIVE_CLAIM, EPSILON, excess_supply, lock_company


def changed(doc, method=None):
	if doc.doctype == "Sales Order":
		if not doc.get("custom_aki_plan_supply"):
			return
		if (
			doc.docstatus == 2
			or doc.status in ("Closed", "On Hold", "Cancelled")
			or doc.get("custom_aki_fulfilment_paused")
		):
			lock_company(doc.company)
			release_unused(doc)
		elif (
			not frappe.flags.aki_fulfilment_running
			and doc.docstatus == 1
			and supply_setup.enabled(doc.company)
		):
			old = doc.get_doc_before_save()
			if old and old.docstatus == 0:
				return  # The sales submission hook already queues this order after commit.
			enqueue_order(doc.name)
		return
	if frappe.flags.aki_fulfilment_running or not supply_setup.enabled(doc.get("company")):
		return
	if doc.doctype == "Purchase Order" and (doc.docstatus == 2 or doc.status == "Closed"):
		from client_akivision.utils.supply_buying import process_request

		requests = {
			r.material_request
			for r in [*doc.items, *(doc.get("custom_source_allocations") or [])]
			if r.material_request
		}
		if requests:
			for name in frappe.get_all(
				"Material Request",
				filters={"name": ["in", requests], "docstatus": 1, "custom_aki_supply_demand": ["is", "set"]},
				pluck="name",
			):
				confirmations = {
					r.purchase_comparison
					for r in (doc.get("custom_source_allocations") or [])
					if r.material_request == name and r.purchase_comparison
				}
				for confirmation in sorted(confirmations) or [None]:
					frappe.enqueue(
						process_request,
						material_request=name,
						comparison_name=confirmation,
						enqueue_after_commit=True,
						queue="short",
					)
	if doc.doctype == "Stock Entry" and doc.get("custom_quality_inspection"):
		credit_release(doc, method)
	items = set()
	if doc.get("production_item"):
		items.add(doc.production_item)
	for table in ("items", "required_items"):
		items.update(r.item_code for r in (doc.get(table) or []) if r.get("item_code"))
	if doc.get("item_code"):
		items.add(doc.item_code)
	old = doc.get_doc_before_save()
	if old:
		items.update(r.item_code for r in (old.get("items") or []) if r.get("item_code"))
	if items:
		fulfilment_queue.enqueue(
			replan_affected,
			company=doc.company,
			items=sorted(items),
			queue="default",
			coalesce_company=doc.company,
		)


def enqueue_order(order, *, bulk=False, company=None):
	if bulk:
		company = company or frappe.db.get_value("Sales Order", order, "company")
		if not company:
			return
		fulfilment_queue.enqueue("client_akivision.utils.automatic_delivery.process", sales_order=order,
			background_queue="default", queue="default", coalesce_company=company)
		return
	fulfilment_queue.enqueue(
		"client_akivision.utils.automatic_delivery.process",
		sales_order=order,
		queue="short",
	)


def earlier_lines(order, after=None):
	"""Unassigned purchase lots are shared across warehouses of the same company."""
	from client_akivision.utils import sales_warehouse

	items = sorted({
		row.item_code for row in order.items
		if row.item_code and not row.delivered_by_supplier and flt(row.qty) > flt(row.delivered_qty)
	})
	if not items:
		return []
	warehouse_ready = f" AND COALESCE(so.{sales_warehouse.PENDING},0)=0" if sales_warehouse.configured() else ""
	return frappe.db.sql(
		f"""SELECT si.name, so.name sales_order, si.idx, si.item_code,
			COALESCE(NULLIF(si.warehouse,''),so.set_warehouse) warehouse,
			COALESCE(si.delivery_date,so.delivery_date) need_date
		FROM `tabSales Order Item` si JOIN `tabSales Order` so ON si.parent=so.name
		WHERE so.company=%(company)s AND so.name!=%(order)s AND so.docstatus=1 AND so.custom_aki_plan_supply=1
		{warehouse_ready}
		AND COALESCE(so.custom_aki_fulfilment_paused,0)=0 AND so.status NOT IN ('Closed','On Hold','Cancelled')
		AND si.item_code IN %(items)s AND si.qty>si.delivered_qty AND si.delivered_by_supplier=0
		AND EXISTS (SELECT 1 FROM tabItem it WHERE it.name=si.item_code AND it.is_stock_item=1)
		AND NOT EXISTS (SELECT 1 FROM `tabProduct Bundle` pb WHERE pb.name=si.item_code AND pb.disabled=0)
		AND EXISTS (SELECT 1 FROM `tabSales Order Item` t WHERE t.parent=%(order)s
			AND t.item_code=si.item_code AND t.qty>t.delivered_qty AND t.delivered_by_supplier=0
			AND (COALESCE(si.delivery_date,so.delivery_date),so.name,si.idx)
				<(COALESCE(t.delivery_date,%(date)s),%(order)s,t.idx))
		AND (COALESCE(si.delivery_date,so.delivery_date),so.name,si.idx)>(%(after_date)s,%(after_order)s,%(after_idx)s)
		ORDER BY need_date, so.name, si.idx LIMIT 21 FOR UPDATE""",
		dict(
			company=order.company,
			order=order.name,
			items=tuple(items),
			date=order.delivery_date,
			after_date=after[0] if after else "1000-01-01",
			after_order=after[1] if after else "",
			after_idx=after[2] if after else 0,
		),
		as_dict=True,
	)


def refresh_due_supply(after=""):
	# In-transit eligibility changes with the date even when no one edits a document.
	rows = frappe.db.sql(
		"""SELECT DISTINCT d.sales_order,d.company FROM `tabAKI Supply Demand` d
		JOIN tabCompany c ON c.name=d.company AND c.custom_aki_plan_supply=1
		JOIN `tabSales Order` so ON so.name=d.sales_order
		WHERE d.status!='Released' AND d.sales_order>%s AND (d.incoming_qty>0 OR d.shortage_qty>0
			OR so.docstatus!=1 OR so.status IN ('Closed','On Hold','Cancelled') OR so.custom_aki_fulfilment_paused=1)
		ORDER BY d.sales_order LIMIT 100""",
		after,
		as_dict=True,
	)
	for order in rows:
		enqueue_order(order.sales_order, bulk=True, company=order.company)
	if len(rows) == 100:
		fulfilment_queue.enqueue(refresh_due_supply, after=rows[-1].sales_order, queue="default")


def replan_affected(company, items, after_date=None, after_name=""):
	if not supply_setup.enabled(company) or not items:
		return
	# Earlier deployments persisted a date-based cursor. New scans page by the
	# stable order name so a changed need date cannot make an order repeat.
	if after_date:
		cursor = "GROUP BY d.sales_order HAVING (MIN(d.need_date),d.sales_order)>(%s,%s) ORDER BY need_date,d.sales_order"
		values = (company, tuple(items), after_date, after_name)
	else:
		cursor = "AND d.sales_order>%s GROUP BY d.sales_order ORDER BY d.sales_order"
		values = (company, tuple(items), after_name)
	orders = frappe.db.sql(
		f"""SELECT d.sales_order,MIN(d.need_date) need_date FROM `tabAKI Supply Demand` d
		JOIN `tabSales Order` so ON so.name=d.sales_order
		WHERE d.company=%s AND d.item_code IN %s AND d.status!='Released' AND so.docstatus=1
		AND so.status NOT IN ('Closed','On Hold','Cancelled') AND COALESCE(so.custom_aki_fulfilment_paused,0)=0
		{cursor} LIMIT 100""",
		values,
		as_dict=True,
	)
	for r in sorted(orders, key=lambda row: row.sales_order):
		enqueue_order(r.sales_order, bulk=True, company=company)
	if len(orders) == 100:
		fulfilment_queue.enqueue(
			replan_affected,
			company=company,
			items=items,
			after_date=orders[-1].need_date if after_date else None,
			after_name=orders[-1].sales_order,
			queue="default",
			coalesce_company=company,
		)


def credit_release(doc, method):
	"""Protect released stock for its original claim while the after-commit planning jobs are queued."""
	if method != "on_submit":
		return
	inspection = frappe.db.get_value(
		"Quality Inspection",
		doc.custom_quality_inspection,
		["reference_type", "reference_name", "custom_aki_source_row"],
		as_dict=True,
	)
	# Purchase receipts also need cross-warehouse tracking in supply_transfer.record_putaway.
	if not inspection or inspection.reference_type != "Stock Entry":
		return
	target = frappe.db.get_value("Stock Entry", inspection.reference_name, "work_order")
	field, types = "reference_name", ("Production",)
	if not target:
		return
	lock_company(doc.company)
	for r in doc.items:
		if r.custom_aki_release_kind != "Accepted":
			continue
		left = flt(r.transfer_qty)
		claims = frappe.db.sql(
			f"""SELECT a.name,a.qty,a.held_qty,d.name demand FROM `tabAKI Supply Allocation` a
			JOIN `tabAKI Supply Demand` d ON a.parent=d.name WHERE a.{field}=%s AND a.kind IN %s
				AND d.status!='Released' AND d.warehouse=%s AND d.company=%s AND d.item_code=%s AND {ACTIVE_CLAIM}
			ORDER BY d.need_date,d.creation,d.name,a.idx FOR UPDATE""",
			(target, types, r.t_warehouse, doc.company, r.item_code),
			as_dict=True,
		)
		for claim in claims:
			take = min(left, flt(claim.qty) + flt(claim.held_qty))
			if take <= EPSILON:
				continue
			held = min(take, flt(claim.held_qty))
			frappe.db.sql(
				"UPDATE `tabAKI Supply Allocation` SET held_qty=held_qty-%s, qty=qty-%s WHERE name=%s",
				(held, take - held, claim.name),
			)
			frappe.db.sql(
				"UPDATE `tabAKI Supply Demand` SET soft_qty=soft_qty+%s WHERE name=%s", (take, claim.demand)
			)
			left -= take
			if left <= EPSILON:
				break


def validate_source(doc, method=None):
	if not doc.get("custom_aki_supply_demand"):
		return
	lock_company(doc.company)
	d = frappe.get_doc(DEMAND, doc.custom_aki_supply_demand, for_update=True)
	so = frappe.db.get_value(
		"Sales Order",
		d.sales_order,
		["docstatus", "status", "custom_aki_fulfilment_paused"],
		as_dict=True,
		for_update=True,
	)
	if (
		not so
		or so.docstatus != 1
		or so.status in ("Closed", "Cancelled", "On Hold")
		or so.custom_aki_fulfilment_paused
		or d.status == "Released"
	):
		frappe.throw(_("The source demand is inactive. Review its linked documents."))
	if doc.doctype == "Material Request":
		if not matches_demand(doc, d):
			frappe.throw(_("The request no longer matches its source material and warehouse."))
		qty = flt(doc.items[0].stock_qty)
	else:
		if doc.production_item != d.item_code or doc.fg_warehouse != d.warehouse:
			frappe.throw(_("The work order no longer matches its source material and warehouse."))
		qty = supply_setup.sales_production_qty(doc)
	allocated = sum(
		flt(r.qty) for r in d.supplies if r.reference_type == doc.doctype and r.reference_name == doc.name
	)
	surplus = excess_supply(d)
	if qty > max(allocated + d.shortage_qty - surplus, 0) + EPSILON:
		frappe.throw(
			_(
				"The document exceeds the outstanding planned quantity. Recalculate supply and review its quantity."
			)
		)


def master_changed(doc, method=None):
	if frappe.flags.aki_fulfilment_running or not frappe.get_meta("Company").has_field(
		"custom_aki_plan_supply"
	):
		return
	item = doc.name if doc.doctype == "Item" else doc.get("item_code") or doc.get("item")
	items = {item} if item else {r.item_code for r in (doc.get("items") or []) if r.get("item_code")}
	if not items:
		return
	for company in frappe.get_all("Company", filters={"custom_aki_plan_supply": 1}, pluck="name"):
		if doc.get("company") and doc.company != company:
			continue
		fulfilment_queue.enqueue(
			replan_affected, company=company, items=sorted(items), queue="default", coalesce_company=company,
		)
		if doc.doctype not in ("BOM", "Item"):
			fulfilment_queue.enqueue(retry_prices, company=company, items=sorted(items),
				queue="default", coalesce_company=company)


def retry_prices(company, items):
	from client_akivision.utils.supply_buying import process_request

	# A price change may unblock an older replacement or a saved follow-up comparison.
	# Merely opening a fresh comparison leaves its creation and modified timestamps equal.
	requests = frappe.db.sql(
		"""SELECT DISTINCT mr.name,pc.name comparison_name FROM `tabMaterial Request` mr
		JOIN `tabAKI Supply Demand` d ON d.name=mr.custom_aki_supply_demand
		LEFT JOIN `tabPurchase Comparison` pc ON pc.material_request=mr.name AND pc.docstatus<2 AND (
			(pc.status!='PO Created' AND pc.modified!=pc.creation)
			OR (pc.status='PO Created' AND EXISTS (
				SELECT 1 FROM `tabPurchase Order Source Allocation` a
				JOIN `tabPurchase Order` p ON p.name=a.parent
				JOIN `tabPurchase Order Item` i ON i.name=a.purchase_order_item
				WHERE a.purchase_comparison=pc.name AND a.material_request=mr.name
				AND (p.docstatus=2 OR (p.status='Closed' AND i.received_qty<i.qty)))))
		WHERE mr.docstatus=1 AND mr.company=%s AND d.item_code IN %s AND d.status!='Released'
		AND COALESCE(d.buying_note,'')!='' AND mr.status NOT IN ('Stopped','Cancelled','Ordered','Received')""",
		(company, tuple(items)),
		as_dict=True,
	)
	for row in requests:
		frappe.enqueue(
			process_request,
			material_request=row.name,
			comparison_name=row.comparison_name,
			enqueue_after_commit=True,
			queue="default",
		)
