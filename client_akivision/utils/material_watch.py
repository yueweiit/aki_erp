"""One-shot, personal arrival alerts, independent of the unread draft flag."""

from collections import defaultdict
from math import isfinite

import frappe
from frappe import _
from frappe.desk.doctype.notification_settings.notification_settings import is_notifications_enabled
from frappe.utils import flt
from markupsafe import escape

from client_akivision.utils import production_drafts, quality_release, supply_setup, supply_stock
from client_akivision.utils.sample_loan_settings import reserved_warehouses
from client_akivision.utils.supply_planning import DEMAND, demand_key

WATCH = "AKI Material Watch"
WORK = "Work Order"
PAGE_SIZE = 50


def _permitted(work, user):
	return (
		bool({"Manufacturing User", "Manufacturing Manager", "System Manager"} & set(frappe.get_roles(user)))
		and frappe.has_permission(WORK, "read", doc=work, user=user)
		# As on the fulfilment task list, only the company link is needed here.
		and frappe.has_permission("Company", "select", doc=work.company, user=user)
	)


def _work(name, *, lock=False):
	work = frappe.get_doc(WORK, name, for_update=lock)
	if not _permitted(work, frappe.session.user):
		frappe.throw(_("You do not have access to this production action."), frappe.PermissionError)
	if work.docstatus != 1 or work.status not in production_drafts.ACTIVE_WORK:
		frappe.throw(_("The work order is no longer active."))
	return work


def _components(work, user):
	"""Group repeated BOM lines. Only allow alerts on actual, authorized source bins."""
	locations = {supply_stock.component_source(work, row) for row in work.required_items} - {None, ""}
	if not locations or not frappe.has_permission("Item", "select", user=user):
		return {}
	stock_items = set(
		frappe.get_list(
			"Item",
			filters={
				"name": ["in", sorted({row.item_code for row in work.required_items if row.item_code})],
				"disabled": 0,
				"is_stock_item": 1,
			},
			user=user,
			pluck="name",
			page_length=0,
		)
	)
	excluded = reserved_warehouses(work.company)
	allowed = {
		row.name
		for row in frappe.get_all(
			"Warehouse",
			filters={
				"name": ["in", sorted(locations)],
				"company": work.company,
				"is_group": 0,
				"disabled": 0,
			},
			fields=["name"],
		)
		if row.name not in excluded
		and quality_release.state(row.name) == "Available"
		and frappe.has_permission("Warehouse", "read", doc=row.name, user=user)
	}
	totals = defaultdict(float)
	for row in work.required_items:
		warehouse = supply_stock.component_source(work, row)
		if row.item_code in stock_items and warehouse in allowed and flt(row.required_qty) > 0:
			totals[(row.item_code, warehouse)] += flt(row.required_qty)
	return totals


@frappe.whitelist(methods=["GET"])
def get_options(work_order: str):
	work = _work(work_order)
	user = frappe.session.user
	active = {
		(r.item_code, r.warehouse): r.qty
		for r in frappe.get_all(
			WATCH,
			filters={"work_order": work.name, "user": user, "status": "Waiting"},
			fields=["item_code", "warehouse", "qty"],
		)
	}
	return [
		{"item_code": code, "warehouse": wh, "qty": active.get((code, wh))}
		for code, wh in _components(work, user)
	]


def _ready(work, code, warehouse, qty):
	if work.get("custom_aki_supply_demand"):
		if not production_drafts.active_source(work, lock=False):
			return False
		sales_row = frappe.db.get_value(DEMAND, work.custom_aki_supply_demand, "sales_order_item")
	else:
		sales_row = work.sales_order_item
	if supply_setup.enabled(work.company):
		demand = frappe._dict(
			name=demand_key(sales_row, work.name, code, warehouse),
			company=work.company,
			work_order=work.name,
			item_code=code,
			warehouse=warehouse,
			required_qty=qty,
		)
		available, _soft = supply_stock.component_stock(demand, lock=False)
	else:
		free, own = supply_stock.available_stock(code, warehouse, work.name, lock=False)
		available = own + max(0, free)
	return available > 0 and flt(available, 9) >= flt(qty, 9)


@frappe.whitelist(methods=["POST"])
def set_watch(work_order: str, item_code: str, warehouse: str, qty: float):
	# Serialize changes to this work order. Identity and company are never client inputs.
	work = _work(work_order, lock=True)
	user = frappe.session.user
	key = dict(work_order=work.name, user=user, item_code=item_code, warehouse=warehouse)
	name = frappe.db.get_value(WATCH, key, "name", for_update=True)
	if qty == 0:
		if name:
			frappe.db.set_value(WATCH, name, "status", "Closed")
		return
	maximum = _components(work, user).get((item_code, warehouse), 0)
	if not isfinite(qty) or flt(qty, 9) <= 0 or qty > maximum:
		frappe.throw(
			_("Choose a component of this work order and a positive quantity within its requirement.")
		)
	if not is_notifications_enabled(user):
		frappe.throw(_("Enable desk notifications before requesting an arrival alert."))
	if _ready(work, item_code, warehouse, qty):
		frappe.throw(_("This quantity is already available. Refresh the work order to prepare materials."))
	values = dict(qty=qty, status="Waiting", company=work.company)
	if name:
		frappe.db.set_value(WATCH, name, values)
	else:
		# The internal subscription table has no Desk editing permissions.
		frappe.get_doc({"doctype": WATCH, **key, **values}).insert(ignore_permissions=True)


def remove_work_order_watches(doc, method=None):
	# Frappe checks links after on_trash. Only these internal subscriptions
	# follow the work order, including alerts already cancelled or sent.
	if doc.name and frappe.db.table_exists(WATCH):
		frappe.db.delete(WATCH, {"work_order": doc.name})


def stock_changed(doc, method=None):
	if not frappe.db.table_exists(WATCH):
		return
	codes = sorted(
		{r.item_code for r in doc.items if r.item_code and (r.get("t_warehouse") or r.get("warehouse"))}
	)
	if codes and frappe.db.exists(
		WATCH, {"company": doc.company, "status": "Waiting", "item_code": ["in", codes]}
	):
		from client_akivision.utils import fulfilment_queue

		fulfilment_queue.enqueue(check_arrivals, company=doc.company, codes=codes, queue="default")


def check_arrivals(company=None, codes=None, after=""):
	# The periodic pass also catches reservations released without a receipt.
	filters = {"status": "Waiting", "name": [">", after]}
	if company:
		filters.update(company=company, item_code=["in", codes])
	names = frappe.get_all(WATCH, filters=filters, pluck="name", order_by="name asc", limit=PAGE_SIZE)
	for name in names:
		_check_one(name)
	if len(names) == PAGE_SIZE:
		frappe.enqueue(
			check_arrivals,
			company=company,
			codes=codes,
			after=names[-1],
			queue="default",
			enqueue_after_commit=True,
		)


def _check_one(name):
	# The notification and state transition share this transaction. A concurrent
	# stock event or scheduled pass must observe the committed status under lock.
	row = frappe.db.get_value(
		WATCH,
		name,
		["status", "company", "work_order", "user", "item_code", "warehouse", "qty"],
		as_dict=True,
		for_update=True,
	)
	if not row or row.status != "Waiting":
		return
	if not frappe.db.exists(WORK, row.work_order):
		frappe.db.set_value(WATCH, name, "status", "Closed")
		return
	work = frappe.get_doc(WORK, row.work_order)
	if (
		work.docstatus != 1
		or work.status not in production_drafts.ACTIVE_WORK
		or work.company != row.company
		or not frappe.db.get_value("User", row.user, "enabled")
		or not _permitted(work, row.user)
		or (row.item_code, row.warehouse) not in _components(work, row.user)
	):
		frappe.db.set_value(WATCH, name, "status", "Closed")
		return
	if not is_notifications_enabled(row.user) or not _ready(work, row.item_code, row.warehouse, row.qty):
		return
	lang = (
		frappe.get_cached_value("User", row.user, "language")
		or frappe.get_system_settings("language")
		or frappe.local.lang
	)
	subject = _("Material {0} is available for work order {1}. Open it to review the issue.", lang=lang)
	frappe.get_doc(
		{
			"doctype": "Notification Log",
			"type": "Alert",
			"for_user": row.user,
			"document_type": WORK,
			"document_name": work.name,
			"subject": subject.format(escape(row.item_code), escape(work.name)),
		}
	).insert(ignore_permissions=True)
	frappe.db.set_value(WATCH, name, "status", "Notified")
