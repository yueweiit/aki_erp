"""Resume eligible sales shortages when their BOM becomes usable."""

import frappe
from frappe import _

from client_akivision.utils import automatic_delivery, fulfilment_queue, sales_warehouse, supply_routing, supply_setup
from client_akivision.utils.auto_draft_read import notify_follow_up
from client_akivision.utils.sales_order_auto_fulfilment import _get_pending_stock_qty, _is_production_candidate
from client_akivision.utils.supply_stock import EPSILON, lock_company
from client_akivision.utils.submit_retry import run_job

PAGE_SIZE = 40


def _candidates(company, item, after):
	ready = f"AND COALESCE(s.{sales_warehouse.PENDING},0)=0" if sales_warehouse.configured() else ""
	item_filter = "AND i.item_code=%(item)s" if item else ""
	return frappe.db.sql(
		f"""SELECT DISTINCT s.name FROM `tabSales Order` s JOIN `tabSales Order Item` i ON i.parent=s.name
		WHERE s.company=%(company)s AND s.docstatus=1 AND s.name>%(after)s
		AND s.status NOT IN ('Closed','On Hold','Cancelled','Completed')
		AND COALESCE(s.custom_aki_fulfilment_paused,0)=0 AND i.qty>i.delivered_qty AND i.delivered_by_supplier=0
		AND COALESCE(NULLIF(i.warehouse,''),NULLIF(s.set_warehouse,'')) IS NOT NULL
		{ready} {item_filter}
		AND EXISTS (SELECT 1 FROM tabBOM b WHERE b.company=s.company AND b.item=i.item_code
			AND b.docstatus=1 AND b.is_active=1)
		ORDER BY s.name LIMIT {PAGE_SIZE}""",
		dict(company=company, item=item, after=after), pluck=True,
	)


def _eligible_rows(doc, item=None, *, lock=False):
	if (not sales_warehouse.active_order(doc) or doc.get(sales_warehouse.PENDING)
			or doc.order_type not in (None, "", "Sales") or doc.is_internal_customer
			or doc.get("inter_company_order_reference") or doc.get("is_subcontracted") or doc.skip_delivery_note):
		return []
	candidates = []
	for row in doc.items:
		if (item and row.item_code != item or not _is_production_candidate(row)
				or not (row.warehouse or doc.set_warehouse) or _get_pending_stock_qty(row) <= EPSILON):
			continue
		candidates.append(frappe._dict(
			name=row.name, sales_order=doc.name, sales_order_item=row.name, item_code=row.item_code,
			warehouse=row.warehouse or doc.set_warehouse,
		))
	sources = supply_routing.sources(doc.company, candidates, lock=lock)
	return [
		row for row in candidates if sources[row.name].bom and not sources[row.name].blocked
		and supply_routing.MODES.get(sources[row.name].item.custom_supply_mode) != "Purchase"
	]


def scan(company, item=None, after=""):
	if not supply_setup.enabled(company) or not automatic_delivery.enabled(company):
		return
	names = _candidates(company, item, after)
	for name in names:
		fulfilment_queue.enqueue(
			recover, company=company, name=name, item=item, queue="default", coalesce_company=company,
		)
	if len(names) == PAGE_SIZE:
		fulfilment_queue.enqueue(
			scan, company=company, item=item, after=names[-1], queue="default", coalesce_company=company,
		)


def recover(company, name, item=None):
	return run_job(_recover, company, name, item)


def _recover(company, name, item):
	if not supply_setup.enabled(company) or not automatic_delivery.enabled(company):
		return
	lock_company(company)
	with automatic_delivery.service_user(company):
		order = frappe.get_doc("Sales Order", name, for_update=True)
		if order.company != company:
			return
		order.check_permission("read")
		rows = _eligible_rows(order, item, lock=True)
		if not rows:
			return
		if not order.get(supply_setup.PLAN_SUPPLY_FIELD):
			# Opt this eligible order into shortage tracking. The older
			# order keeps its historical purchase-choice policy and only
			# the affected sales lines are processed by this job.
			frappe.db.set_value("Sales Order", order.name, supply_setup.PLAN_SUPPLY_FIELD, 1, update_modified=False)
		result = automatic_delivery._process(
			order.name, sales_rows={r.name for r in rows}, locked_company=company, supply_only=True,
		)
		notify_follow_up("Sales Order", order.name)
		return result


def _check_company(company):
	frappe.only_for("System Manager")
	frappe.get_doc("Company", company).check_permission("write")
	if not supply_setup.enabled(company):
		frappe.throw(_("Enable sales supply planning before reviewing unfulfilled orders."))


@frappe.whitelist()
def preview(company: str, after: str = ""):
	_check_company(company)
	names = _candidates(company, None, after)
	result = []
	for name in names:
		doc = frappe.get_doc("Sales Order", name)
		if doc.has_permission("read"):
			for row in _eligible_rows(doc):
				result.append(dict(order=name, item=row.item_code, warehouse=row.warehouse,
					qty=_get_pending_stock_qty(next(part for part in doc.items if part.name == row.name))))
	return {"rows": result, "next": names[-1] if len(names) == PAGE_SIZE else None}


@frappe.whitelist(methods=["POST"])
def queue_recovery(company: str):
	_check_company(company)
	job = fulfilment_queue.enqueue(scan, company=company, queue="default", coalesce_company=company)
	return {"job": job}
