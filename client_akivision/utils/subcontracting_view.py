"""Business scope for the Subcontracting workspace's shared document lists."""

import frappe
from frappe import _
from frappe.desk import reportview
from frappe.query_builder.functions import Count
from frappe.types import Filters
from frappe.utils import cint, sbool
from pypika.terms import ExistsCriterion

DOCTYPES = ("Purchase Order", "Stock Entry")
INWARD_ORDER = "Subcontracting Inward Order"
STOCK_PURPOSES = (
	"Send to Subcontractor",
	"Receive from Customer",
	"Return Raw Material to Customer",
	"Subcontracting Delivery",
	"Subcontracting Return",
)


def condition(doctype):
	if doctype not in DOCTYPES:
		frappe.throw(_("Invalid subcontracting list."))
	table = frappe.qb.DocType(doctype)
	if doctype == "Purchase Order":
		return table.is_subcontracted == 1

	purchase = frappe.qb.DocType("Purchase Order")
	legacy_order = frappe.qb.from_(purchase).select(purchase.name).where(
		(purchase.name == table.purchase_order)
		& (purchase.company == table.company)
		& (purchase.is_subcontracted == 1)
	)
	# Supplier material returns use the generic transfer purpose in both ERPNext flows.
	supplier_return = (
		(table.purpose == "Material Transfer") & (table.is_return == 1)
		& ((table.subcontracting_order != "") | ExistsCriterion(legacy_order))
	)

	# Consumption and job-card entries can reference the inward order through
	# their work order without copying it to the Stock Entry header.
	work_order = frappe.qb.DocType("Work Order")
	inward_work_order = frappe.qb.from_(work_order).select(work_order.name).where(
		(work_order.name == table.work_order)
		& (work_order.company == table.company)
		& (work_order.subcontracting_inward_order != "")
	)
	return (
		table.purpose.isin(STOCK_PURPOSES)
		| (table.subcontracting_inward_order != "")
		| supplier_return
		| ExistsCriterion(inward_work_order)
	)


def list_path(doctype):
	return f"/desk/{frappe.scrub(doctype).replace('_', '-')}/view/list/subcontracting"


def _inward_section(label):
	return label in {
		"Inward Order", INWARD_ORDER, "来料加工", "来料加工订单",
		_("Inward Order"), _(INWARD_ORDER),
	}


def _general_inward_link(row):
	return row.get("link_to") == "Sales Order" or (
		row.get("link_to") == "Stock Entry"
		and row.get("label") in {"Subcontracting Delivery", _("Subcontracting Delivery"), "委外送货"}
	)


def configure_sidebar(sidebar):
	if not sidebar:
		return
	inward = False
	items = []
	for row in sidebar.get("items", ()):
		if row.get("type") == "Section Break":
			inward = _inward_section(row.get("label"))
		if row.get("type") == "Link":
			target = row.get("link_to")
			if _general_inward_link(row) or (inward and row.get("child") and target != INWARD_ORDER):
				continue
			if row.get("link_type") == "DocType" and target in DOCTYPES:
				row = dict(row, aki_subcontracting_route=list_path(target))
		items.append(row)
	sidebar["items"] = items


def configure_workspace(data):
	cards = data.get("cards")
	if cards is not None:
		for card in cards["items"]:
			inward = _inward_section(card.get("label"))
			links = [
				link for link in card.get("links", ())
				if not _general_inward_link(link) and (not inward or link.get("link_to") == INWARD_ORDER)
			]
			for link in links:
				if link.get("link_type") == "DocType" and link.get("link_to") in DOCTYPES:
					link["aki_subcontracting_route"] = list_path(link["link_to"])
			card["links"] = links
		cards["items"] = [card for card in cards["items"] if card["links"]]
	# Workspace shortcuts and quick lists for these DocTypes would use the general list.
	for key, field in (("shortcuts", "link_to"), ("quick_lists", "document_type")):
		if key in data:
			data[key]["items"] = [
				link for link in data[key]["items"] if link.get(field) not in (*DOCTYPES, "Sales Order")
			]


def _report_args():
	# Validate the caller's filters through Report View before adding a server-owned criterion.
	args = reportview.get_form_params()
	args.pop("aki_subcontracting", None)
	args.filters = [*Filters(args.filters or [], doctype=args.doctype), condition(args.doctype)]
	return args


@frappe.whitelist()
@frappe.read_only()
def get_list():
	if not cint(frappe.form_dict.get("aki_subcontracting")):
		return reportview.get()
	args = _report_args()
	return reportview.compress(reportview.execute(**args), args=args)


@frappe.whitelist()
@frappe.read_only()
def get_count():
	if not cint(frappe.form_dict.get("aki_subcontracting")):
		return reportview.get_count()
	args = _report_args()
	args.fields = [f"`tab{args.doctype}`.name"]
	args.distinct = sbool(args.distinct)
	args.limit = cint(args.limit)
	args.order_by = None
	query = frappe.qb.from_(reportview.execute(**args, run=False)).select(Count("*"))
	if not args.limit or frappe.db.db_type != "mariadb":
		return query.run()[0][0]
	# Use the same short deadline as the native List View's bounded count.
	sql, parameters = query.walk()
	try:
		return frappe.db.sql("SET STATEMENT max_statement_time=1 FOR " + sql, parameters)[0][0]
	except Exception as error:
		if not frappe.db.is_statement_timeout(error):
			raise
		return None
