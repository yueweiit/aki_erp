"""Run independent production and sales component demands through one supply planner."""

from contextlib import contextmanager
from itertools import groupby

import frappe
from frappe import _
from frappe.utils import getdate

from client_akivision.utils import fulfilment_queue, supply_setup, supply_stock
from client_akivision.utils.supply_planning import plan_components, release_unused
from client_akivision.utils.submit_retry import run_job

OPEN = ("Closed", "Stopped", "Completed", "Cancelled")
ROOT = "root_work_order"


def enqueue(name, company, *, queue="default"):
	fulfilment_queue.enqueue(
		process, work_order=name, company=company, queue=queue,
		**({"coalesce_company": company} if queue == "default" else {}),
	)


def changed(doc, method=None):
	if frappe.flags.aki_fulfilment_running:
		return
	if method == "on_change" and getattr(doc, "_action", None) == "submit" and (
		(doc.doctype, doc.name) in (frappe.flags.currently_saving or ())
	):
		# The same save runs on_submit and queues the root plan on short.
		return
	if not supply_setup.enabled(doc.company):
		return
	root = supply_setup.standalone_root(doc)
	if not root:
		return
	if doc.name == root and doc.docstatus != 1 and not frappe.db.exists("AKI Supply Demand", {ROOT: root}):
		return
	enqueue(root, doc.company, queue="short" if method == "on_submit" else "default")


def process(work_order, company=None):
	return run_job(_process, work_order, company=company)


def _process(work_order, company=None):
	from client_akivision.utils import automatic_delivery
	from client_akivision.utils.auto_draft_read import notify_follow_up
	from client_akivision.utils.supply_events import planning_only

	company = company or frappe.db.get_value("Work Order", work_order, "company")
	if not company:
		return None
	# Queued jobs carry the company so the priority read starts after waiting
	# for the previous sales or production submission to commit.
	supply_stock.lock_company(company)
	if not supply_setup.enabled(company) or not supply_setup.independent_ready():
		return None
	with automatic_delivery.service_user(company), planning_only():
		work = frappe.get_doc("Work Order", work_order, for_update=True)
		work.check_permission("read")
		if work.company != company or not supply_setup.is_independent(work):
			return None
		seen = set()
		result = dict(work_orders=[], material_requests=[], issues=[])
		if supply_setup.active_work(work, root=True):
			date = getdate(work.planned_start_date or work.expected_delivery_date)
			codes = {row.item_code for row in work.required_items if row.item_code}
			earlier(company, codes, date, submitted_at(work), work.name, include_sales=True)
			plan_components(work, None, work, date, seen, result)
		release_unused(work, seen)
		notify_follow_up("Work Order", work.name)
	return result


def submitted_at(doc):
	return doc.get(supply_setup.SUPPLY_SUBMITTED) or doc.creation


@contextmanager
def _priority_scan():
	previous = frappe.flags.aki_supply_priority_scan
	frappe.flags.aki_supply_priority_scan = True
	try:
		yield
	finally:
		frappe.flags.aki_supply_priority_scan = previous


def _products_using(company, items):
	"""Find manufactured products that can require these items before a sales plan exists."""
	from client_akivision.utils.supply_routing import MAX_DEPTH

	known = set(items)
	frontier = known.copy()
	for _level in range(MAX_DEPTH):
		parents = frappe.db.sql(
			"""SELECT DISTINCT b.item FROM `tabBOM Item` i JOIN `tabBOM` b ON b.name=i.parent
			WHERE i.item_code IN %s AND b.company=%s AND b.docstatus=1 AND b.is_active=1
				AND COALESCE(i.sourced_by_supplier,0)=0""",
			(tuple(sorted(frontier)), company), pluck=True,
		)
		frontier = set(parents) - known
		if not frontier:
			break
		known.update(frontier)
	return known


def earlier(company, items, need_date, submitted, source, *, include_sales=False):
	"""Allocate before a later demand starts, even if its worker acquired the lock first.

	Keep existing claims in the shared stock planner. Query only orders that share
	the relevant component, and process earlier sources in business priority order.
	"""
	if not items or not submitted or frappe.flags.aki_supply_priority_scan or not supply_setup.independent_ready():
		return
	params = dict(
		company=company, items=tuple(sorted(items)), date=need_date, submitted=submitted,
		source=source, inactive=OPEN,
	)
	work_sql = """SELECT 'Work Order' AS kind,w.name,NULL AS sales_line,0 AS line_idx,
		DATE(COALESCE(w.planned_start_date,w.expected_delivery_date,w.creation)) need_date,
		COALESCE(w.custom_aki_supply_submitted_on,w.creation) submitted
		FROM `tabWork Order` w
		WHERE w.company=%(company)s AND w.docstatus=1 AND w.name!=%(source)s AND w.status NOT IN %(inactive)s
			AND COALESCE(w.sales_order,'')='' AND COALESCE(w.custom_parent_work_order,'')=''
			AND COALESCE(w.custom_aki_supply_demand,'')=''
			AND EXISTS (SELECT 1 FROM `tabWork Order Item` i WHERE i.parent=w.name AND i.item_code IN %(items)s
				AND i.required_qty>CASE WHEN w.skip_transfer=1 THEN i.consumed_qty
					ELSE i.transferred_qty-i.returned_qty END
				AND NOT EXISTS (SELECT 1 FROM `tabAKI Supply Demand` d
					WHERE d.root_work_order=w.name AND d.work_order=w.name AND d.company=w.company
					AND d.item_code=i.item_code AND d.warehouse=CASE WHEN w.skip_transfer=1 AND w.from_wip_warehouse=1
						THEN w.wip_warehouse ELSE COALESCE(NULLIF(i.source_warehouse,''),w.source_warehouse) END
					AND d.status='Covered' AND d.shortage_qty<=0
					AND d.required_qty>=i.required_qty-CASE WHEN w.skip_transfer=1 THEN i.consumed_qty
						ELSE i.transferred_qty-i.returned_qty END))"""
	sales_sql = ""
	if include_sales:
		from client_akivision.utils import sales_warehouse

		params["products"] = tuple(sorted(_products_using(company, items)))
		ready = f"AND COALESCE(s.{sales_warehouse.PENDING},0)=0" if sales_warehouse.configured() else ""
		# Include earlier sales even when their component demands have not been created yet.
		# Keep priority at the line level so a later line cannot inherit an earlier date.
		sales_sql = f"""UNION ALL SELECT 'Sales Order',s.name,si.name,si.idx,
			COALESCE(candidate.need_date,si.delivery_date,s.delivery_date),
			COALESCE(s.custom_aki_supply_submitted_on,s.creation)
			FROM `tabSales Order` s JOIN `tabSales Order Item` si ON si.parent=s.name
			LEFT JOIN (
				SELECT d.sales_order_item AS line,MIN(d.need_date) need_date
				FROM `tabAKI Supply Demand` d WHERE d.company=%(company)s AND d.item_code IN %(items)s
					AND d.status NOT IN ('Released','Covered') AND d.required_qty>0 AND COALESCE(d.sales_order,'')!=''
				GROUP BY d.sales_order_item
			) candidate ON candidate.line=si.name
			WHERE s.company=%(company)s AND s.docstatus=1 AND s.custom_aki_plan_supply=1
				AND s.status NOT IN ('Closed','On Hold','Cancelled','Completed')
				AND COALESCE(s.custom_aki_fulfilment_paused,0)=0
				AND si.qty>si.delivered_qty AND si.delivered_by_supplier=0 {ready}
				AND (candidate.line IS NOT NULL OR si.item_code IN %(items)s OR (
					si.item_code IN %(products)s AND NOT EXISTS (
						SELECT 1 FROM `tabAKI Supply Demand` planned
						WHERE planned.company=%(company)s AND planned.sales_order_item=si.name AND planned.status!='Released'
							AND ((planned.item_code IN %(items)s AND COALESCE(planned.work_order,'')!='')
								OR (COALESCE(planned.work_order,'')='' AND planned.stock_qty>=planned.required_qty))
					)
				))"""
	rows = frappe.db.sql(
		f"""SELECT kind,name,sales_line FROM ({work_sql} {sales_sql}) candidates
		WHERE (need_date,submitted,name)<(%(date)s,%(submitted)s,%(source)s)
		ORDER BY need_date,submitted,name,line_idx""", params, as_dict=True,
	)
	if not rows:
		return
	from client_akivision.utils import automatic_delivery
	from client_akivision.utils.auto_draft_read import notify_follow_up

	with _priority_scan():
		for (kind, name), group in groupby(rows, key=lambda row: (row.kind, row.name)):
			if kind == "Work Order":
				_process(name, company=company)
			else:
				automatic_delivery._process(name, sales_rows={row.sales_line for row in group},
					locked_company=company, supply_only=True)
				notify_follow_up("Sales Order", name)


@frappe.whitelist(methods=["POST"])
def replan_work_order(work_order: str):
	doc = frappe.get_doc("Work Order", work_order)
	doc.check_permission("read")
	doc.check_permission("write")
	root = supply_setup.standalone_root(doc)
	if not root or not supply_setup.enabled(doc.company):
		frappe.throw(_("The source demand is inactive. Review its linked documents."))
	enqueue(root, doc.company, queue="short")
	return {"queued": True}
