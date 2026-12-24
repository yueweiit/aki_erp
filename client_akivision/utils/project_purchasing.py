"""Purchase commitments; never feed these amounts into actual project costs."""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.model import get_permitted_fields
from frappe.utils import cint, now_datetime

TABLE = "custom_purchase_links"


def checked_project(name, write=False, for_update=False):
	from client_akivision.utils import amount_protection
	from client_akivision.utils.project_permissions import require_project_finance
	require_project_finance()
	doc = frappe.get_doc("Project", name, for_update=for_update)
	doc.check_permission("write" if write else "read")
	amount_protection.require(doc.company, "purchase", "cost")
	return doc


def validate_links(doc, method=None):
	old = doc.get_doc_before_save()
	previous = {r.purchase_order_item: r for r in old.get(TABLE, [])} if old else {}
	rows = doc.get(TABLE, [])
	current = {r.purchase_order_item: r for r in rows}
	if len(current) != len(rows):
		frappe.throw(_("A purchase order item can only be linked once."))
	changed = set(previous) ^ set(current)
	changed.update(key for key in current.keys() & previous.keys()
		if current[key].purchase_order != previous[key].purchase_order)
	if changed and not frappe.flags.aki_purchase_link_change:
		frappe.throw(_("Use the audited purchase association actions to change historical links."))
	if changed:
		from client_akivision.utils.project_permissions import require_project_finance
		require_project_finance()
	for key, row in current.items():
		if key not in changed:
			row.linked_by, row.linked_on = previous[key].linked_by, previous[key].linked_on
			continue
		frappe.db.sql("SELECT name FROM `tabPurchase Order` WHERE name=%s FOR UPDATE", row.purchase_order)
		po = frappe.get_doc("Purchase Order", row.purchase_order, for_update=True)
		po.check_permission("read")
		item = next((r for r in po.items if r.name == key), None)
		if po.docstatus != 1 or po.company != doc.company or not item:
			frappe.throw(_("Select a submitted purchase order item from the project's company."))
		if item.project or po.project:
			frappe.throw(_("This purchase item already has a native project assignment."))
		if frappe.db.exists("Project Purchase Link", {"purchase_order_item": key, "parent": ["!=", doc.name]}):
			frappe.throw(_("This purchase item is already linked to another project."))
		row.linked_by, row.linked_on = frappe.session.user, now_datetime()


@frappe.whitelist()
def available_items(project, purchase_order):
	doc = checked_project(project, write=True)
	po = frappe.get_doc("Purchase Order", purchase_order)
	po.check_permission("read")
	if po.docstatus != 1 or po.company != doc.company:
		frappe.throw(_("Select a submitted purchase order from the project's company."))
	linked = set(frappe.get_all("Project Purchase Link", filters={"purchase_order": po.name}, pluck="purchase_order_item"))
	readable = get_permitted_fields("Purchase Order Item", parenttype=po.doctype, permission_type="read")
	name_field = frappe.get_meta("Purchase Order Item").get_field("item_name")
	show_items = po.has_permlevel_access_to("items")
	show_item_name = show_items and "item_name" in readable and not name_field.mask
	return [
		{
			"name": r.name,
			"idx": r.idx if show_items and "idx" in readable else None,
			"item_code": r.item_code,
			"item_name": r.item_name if show_item_name else None,
			"qty": r.qty,
			"base_net_amount": r.base_net_amount,
		}
		for r in po.items
		if not (r.project or po.project or r.name in linked)
	]


@frappe.whitelist(methods=["POST"])
def link_items(project, purchase_order, items):
	checked_project(project, write=True)
	frappe.db.sql("SELECT name FROM `tabProject` WHERE name=%s FOR UPDATE", project)
	doc = checked_project(project, write=True, for_update=True)
	items = frappe.parse_json(items) if isinstance(items, str) else items
	if not isinstance(items, list) or not items or len(items) > 200 or not all(isinstance(i, str) for i in items):
		frappe.throw(_("Select between 1 and 200 purchase items."))
	for item in items:
		doc.append(TABLE, {"purchase_order": purchase_order, "purchase_order_item": item})
	with association_change():
		doc.save()
	return {"linked": len(items)}


@frappe.whitelist(methods=["POST"])
def unlink_item(project, purchase_order_item, reason):
	checked_project(project, write=True)
	if not str(reason or "").strip():
		frappe.throw(_("A reason is required to correct a purchase association."))
	frappe.db.sql("SELECT name FROM `tabProject` WHERE name=%s FOR UPDATE", project)
	doc = checked_project(project, write=True, for_update=True)
	row = next((r for r in doc.get(TABLE, []) if r.purchase_order_item == purchase_order_item), None)
	if not row:
		frappe.throw(_("Purchase association not found."))
	frappe.get_doc("Purchase Order", row.purchase_order).check_permission("read")
	doc.remove(row)
	with association_change():
		doc.save()
	doc.add_comment("Comment", frappe.utils.escape_html(str(reason)))
	return {"removed": purchase_order_item}


@frappe.whitelist()
def get_overview(project, start=0, page_length=50):
	from frappe.desk.reportview import get_match_cond
	doc = checked_project(project)
	frappe.has_permission("Purchase Order", "read", throw=True)
	base = """FROM `tabPurchase Order`
		JOIN `tabPurchase Order Item` i ON i.parent=`tabPurchase Order`.name
		LEFT JOIN `tabProject Purchase Link` l ON l.purchase_order_item=i.name
		WHERE `tabPurchase Order`.docstatus=1 AND `tabPurchase Order`.company=%(company)s
		AND COALESCE(NULLIF(i.project,''),NULLIF(`tabPurchase Order`.project,''),l.parent)=%(project)s"""
	args = {"project": project, "company": doc.company,
		"start": max(cint(start), 0), "length": min(max(cint(page_length), 1), 100)}
	permission = get_match_cond("Purchase Order")
	count = frappe.db.sql("SELECT COUNT(*) " + base, args)[0][0]
	visible, amount, orders = frappe.db.sql(
		"SELECT COUNT(*), COALESCE(SUM(i.base_net_amount),0), COUNT(DISTINCT i.parent) " + base + permission, args)[0]
	rows = frappe.db.sql("""SELECT i.name AS purchase_order_item, i.parent AS purchase_order,
		`tabPurchase Order`.supplier, `tabPurchase Order`.status, `tabPurchase Order`.currency,
		i.item_code,i.qty,i.net_amount,i.base_net_amount,
		CASE WHEN NULLIF(i.project,'') IS NOT NULL OR NULLIF(`tabPurchase Order`.project,'') IS NOT NULL
		THEN 'Native' ELSE 'Historical' END AS association_source """ + base + permission +
		" ORDER BY `tabPurchase Order`.transaction_date DESC,i.parent,i.idx LIMIT %(start)s,%(length)s", args, as_dict=True)
	return {"rows": rows, "visible_count": visible, "visible_order_count": orders,
		"restricted": visible != count, "total": amount if visible == count else None,
		"visible_subtotal": amount, "currency": frappe.get_cached_value("Company", doc.company, "default_currency")}


@contextmanager
def association_change():
	previous = frappe.flags.aki_purchase_link_change
	frappe.flags.aki_purchase_link_change = True
	try: yield
	finally: frappe.flags.aki_purchase_link_change = previous
