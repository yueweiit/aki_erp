"""Permission-scoped sales metrics and project/order consistency."""
import frappe
from frappe import _
from frappe.utils import getdate, get_first_day, today, flt


def validate_project_order(doc, method=None):
	if doc.doctype == "Sales Order" and doc.get("project"):
		project = frappe.get_doc("Project", doc.project)
		project.check_permission("read")
		if project.company != doc.company or (project.customer and project.customer != doc.customer):
			frappe.throw(_("The sales order and project must have matching company and customer."))
	elif doc.doctype == "Project":
		if doc.get("sales_order"):
			order = frappe.get_doc("Sales Order", doc.sales_order); order.check_permission("read")
			if order.company != doc.company or (doc.customer and doc.customer != order.customer) or (order.project and order.project != doc.name):
				frappe.throw(_("The sales order and project must have matching company and customer."))
		if not doc.is_new() and frappe.db.sql("""SELECT name FROM `tabSales Order` WHERE project=%s
			AND (company!=%s OR (%s!='' AND customer!=%s)) LIMIT 1""", (doc.name, doc.company, doc.customer or "", doc.customer or "")):
			frappe.throw(_("Existing sales orders conflict with the project's company or customer."))


@frappe.whitelist()
def sales_summary(company, from_date=None, to_date=None):
	from frappe.desk.reportview import get_match_cond
	from client_akivision.utils import access_policy
	frappe.has_permission("Sales Order", "read", throw=True)
	frappe.get_doc("Company", company).check_permission("read")
	start, end = getdate(from_date or get_first_day(today())), getdate(to_date or today())
	if start > end: frappe.throw(_("Start date cannot follow end date."))
	values = frappe.db.sql("""SELECT SUM(docstatus=0) drafts,SUM(docstatus=1) submitted,
		SUM(CASE WHEN docstatus=1 THEN base_grand_total ELSE 0 END) amount,
		SUM(docstatus=1 AND per_delivered>=100) delivered_orders,
		SUM(docstatus=1 AND per_billed>=100) billed_orders
		FROM `tabSales Order` WHERE company=%s AND transaction_date BETWEEN %s AND %s""" +
		get_match_cond("Sales Order"), (company, start, end), as_dict=True)[0]
	if not (access_policy.is_admin() and access_policy.can_view_costs()): values.pop("amount", None)
	values.currency = frappe.get_cached_value("Company", company, "default_currency")
	values.from_date, values.to_date = start, end
	return values


@frappe.whitelist()
def order_fulfilment(sales_order):
	doc = frappe.get_doc("Sales Order", sales_order); doc.check_permission("read")
	if not frappe.get_meta("Delivery Note").has_field("custom_aki_dispatch_status"):
		return [{"item_code": r.item_code, "qty": r.qty, "uom": r.uom, "delivered_qty": r.delivered_qty, "dispatched_qty": None} for r in doc.items]
	# SO quantities are already visible to the caller. No downstream prices are returned.
	rows = frappe.db.sql("""SELECT i.so_detail,
		SUM(CASE WHEN d.custom_aki_dispatch_status='Dispatched' THEN i.stock_qty ELSE 0 END) dispatched,
		SUM(CASE WHEN COALESCE(d.custom_auto_fulfilment,0)=0 THEN 1 ELSE 0 END) unknown
		FROM `tabDelivery Note Item` i JOIN `tabDelivery Note` d ON d.name=i.parent
		WHERE d.docstatus=1 AND i.against_sales_order=%s GROUP BY i.so_detail""", doc.name, as_dict=True)
	dispatched = {r.so_detail: r for r in rows}
	return [{"item_code": r.item_code, "qty": r.qty, "uom": r.uom, "delivered_qty": r.delivered_qty,
		"dispatched_qty": None if dispatched.get(r.name, {}).get("unknown") else
		flt(dispatched.get(r.name, {}).get("dispatched")) / (flt(r.conversion_factor) or 1)} for r in doc.items]


def protect_states(doc, method=None):
	fields = {"Sales Order": ("custom_aki_fulfilment_paused",), "Delivery Note": (
		"custom_aki_dispatch_status", "custom_aki_dispatched_by", "custom_aki_dispatched_on")}.get(doc.doctype, ())
	old = doc.get_doc_before_save()
	if doc.doctype == "Delivery Note":
		from client_akivision.utils.automatic_delivery import enabled
		from client_akivision.utils.sales_warehouse import SOURCE, creating_draft, refreshing_draft

		if not old and creating_draft(doc):
			return
		if old and old.get("custom_auto_fulfilment") and old.get(SOURCE) == doc.get(SOURCE) and refreshing_draft(doc):
			return
		automatic = enabled(doc.company)
		service = frappe.get_cached_value("Company", doc.company, "custom_aki_fulfilment_user") if automatic else None
		if frappe.session.user == service and frappe.flags.aki_fulfilment_running: return
		if automatic and doc.get("custom_auto_fulfilment") and (not old or not old.get("custom_auto_fulfilment")):
			frappe.throw(_("Automatic delivery provenance is assigned by the fulfilment service."))
	for field in fields:
		if (doc.get(field) or None) != ((old.get(field) or None) if old else None):
			frappe.throw(_("Use the warehouse or fulfilment actions to change execution status."))
