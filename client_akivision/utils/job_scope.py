"""Row and action rules for standard job profiles, in addition to native permissions."""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.permissions import get_allowed_docs_for_doctype, get_user_permissions
from frappe.utils.caching import request_cache

from client_akivision.utils import job_profiles as jobs, sample_loan_access
from client_akivision.utils.item_categories import FINISHED_GOODS_ITEM_GROUP

DENY = "1=0"
PROJECT_DOCS = {"Project", "Task", "Project Progress Reference"}
PRODUCTION_DOCS = {"Work Order", "Job Card", "Stock Entry", "BOM"}
STOCK_DOCS = {"Bin", "Stock Ledger Entry", "Stock Reservation Entry"}
SUPPLIER_PRICES = {"Item Price", "Item Supplier Pricing Rule", "Pricing Rule"}
AMOUNTS = {"Purchase Order", "Purchase Receipt", "Purchase Invoice", "Supplier Quotation",
	"Sales Order", "Delivery Note", "Sales Invoice", "Quotation"}
COMPANY_DOCS = AMOUNTS | {"Work Order", "Job Card", "Quality Inspection", "Project", "Stock Entry",
	"Stock Reconciliation", "Material Request", "Purchase Receiving Notice", "BOM", "Warehouse", "Production Plan"}
SCOPED = COMPANY_DOCS | PROJECT_DOCS | STOCK_DOCS | SUPPLIER_PRICES | sample_loan_access.DOCUMENTS | {
	"Item", "Supplier", "Company", "Operation", "Workstation", "Routing", "Project Progress Template",
}
OPERATORS = {jobs.WAREHOUSE, jobs.PRODUCTION}


def _values(values):
	return ", ".join(frappe.db.escape(v) for v in sorted(values))


def companies(user, doctype):
	"""An explicit company grant wins. Never let a change of personal defaults widen access."""
	rules = get_user_permissions(user).get("Company", [])
	allowed = get_allowed_docs_for_doctype(rules, doctype)
	if allowed:
		return set(allowed)
	cache = frappe.flags.setdefault("aki_job_companies", {})
	if user not in cache:
		links = set(frappe.get_all("Employee", filters={"user_id": user, "status": "Active"}, pluck="company"))
		if not links:
			sites = frappe.get_all("Company", pluck="name", limit=2)
			links = set(sites) if len(sites) == 1 else set()
		cache[user] = links - {None, ""}
	return cache[user]


@request_cache
def can_read_or_select_company(user, company):
	return frappe.has_permission("Company", "read", doc=company, user=user) or frappe.has_permission(
		"Company", "select", doc=company, user=user
	)


def _company(field, user, doctype):
	names = companies(user, doctype)
	return f"{field} IN ({_values(names)})" if names else DENY


def sales_lead_companies(doctype, user):
	from client_akivision.utils import access_policy as p

	if jobs.LEAD in jobs.assigned(user) and p.SALES_READER in p.roles(user):
		return frozenset(companies(user, doctype))
	return frozenset()


def delivery_overview_companies():
	"""Company grants for the read-only delivery overview, before checking document links."""
	from client_akivision.utils import access_policy as p

	user = frappe.session.user
	if p.enabled() or p.can_view_inventory_value(user):
		return frozenset()
	return sales_lead_companies("Delivery Note", user)


def _allowed_link_conditions(meta, alias, allowed, allow_empty):
	return [
		f"COALESCE({alias}.`{df.fieldname}`, '') IN ({_values(allowed[df.options] | allow_empty)})"
		for df in meta.get_link_fields() if not df.ignore_user_permissions and df.options in allowed
	]


def _delivery_overview_condition(alias, user, authorised):
	# Native list permissions check header links. Also apply native document User
	# Permissions to child links before the overview counts and paginates its rows.
	doctype = "Delivery Note"
	filters = [f"{alias}.company IN ({_values(authorised)})"]
	allowed = {
		link: set(names) for link, rules in get_user_permissions(user).items()
		if (names := get_allowed_docs_for_doctype(rules, doctype))
	}
	if not allowed:
		return filters[0]
	allow_empty = set() if frappe.get_system_settings("apply_strict_user_permissions") else {""}
	meta = frappe.get_meta(doctype)
	if doctype in allowed:
		filters.append(f"{alias}.name IN ({_values(allowed[doctype])})")
	filters.extend(_allowed_link_conditions(meta, alias, allowed, allow_empty))
	for field in meta.get_table_fields():
		conditions = _allowed_link_conditions(frappe.get_meta(field.options), "scope_row", allowed, allow_empty)
		if conditions:
			filters.append(f"""NOT EXISTS (SELECT 1 FROM `tab{field.options}` scope_row
				WHERE scope_row.parent={alias}.name AND scope_row.parenttype='Delivery Note'
				AND scope_row.parentfield={frappe.db.escape(field.fieldname)}
				AND NOT ({" AND ".join(conditions)}))""")
	return " AND ".join(filters)


def workshop_only(profiles):
	return jobs.PRODUCTION in profiles and not profiles & (jobs.MANAGERS | {jobs.WAREHOUSE, jobs.BUY, jobs.ENGINEERING})


def finished_only(profiles):
	return bool(profiles & jobs.SELLERS) and not profiles & (jobs.MANAGERS | OPERATORS | {jobs.BUY, jobs.ENGINEERING})


def sales_inventory_summary():
	from client_akivision.utils import access_policy as policy

	return finished_only(jobs.assigned()) and not policy.can_view_inventory_value()


def finished_item(item_alias):
	return f"{item_alias}.item_group={frappe.db.escape(FINISHED_GOODS_ITEM_GROUP)}"


def _projects(alias, user, profiles):
	u = frappe.db.escape(user)
	owner = f"{alias}.owner={u} OR " if profiles & jobs.ENGINEERS else ""
	return f"""({_company(alias + '.company', user, 'Project')}) AND ({owner}{alias}.custom_project_leader={u}
		OR EXISTS (SELECT 1 FROM `tabProject User` member_row
			WHERE member_row.parent={alias}.name AND member_row.parenttype='Project' AND member_row.user={u})
		OR EXISTS (SELECT 1 FROM `tabProject Progress Item` node_row WHERE node_row.parent={alias}.name
			AND node_row.parenttype='Project' AND node_row.responsible_user={u}))"""


def _linked_project(alias, user, profiles):
	return f"EXISTS (SELECT 1 FROM tabProject jp WHERE jp.name={alias}.project AND ({_projects('jp', user, profiles)}))"


def _own_sales(alias, user):
	from client_akivision.utils.order_record_permissions import individual_order_condition

	return individual_order_condition("Sales Order", user, "job_order").replace("job_order.", f"{alias}.")


def _sales_lines(dt, alias, user):
	# One hidden order must exclude the whole header, including totals and child rows.
	link = "against_sales_order" if dt == "Delivery Note" else "sales_order"
	table = f"`tab{dt} Item`"
	return f"""EXISTS (SELECT 1 FROM {table} line WHERE line.parent={alias}.name AND line.parenttype='{dt}')
		AND NOT EXISTS (SELECT 1 FROM {table} line WHERE line.parent={alias}.name AND line.parenttype='{dt}'
			AND NOT EXISTS (SELECT 1 FROM `tabSales Order` so_origin WHERE so_origin.name=line.{link}
				AND so_origin.company={alias}.company AND ({_own_sales('so_origin', user)})))"""


def mixed_sales(user=None):
	from client_akivision.utils import access_policy as p

	profiles = jobs.assigned(user)
	return bool(jobs.WAREHOUSE in profiles and profiles & jobs.SELLERS and not p.can_view_inventory_value(user))


@contextmanager
def dispatch_lookup(*, delivery_companies=(), enabled=True):
	"""Only for fixed, non-financial delivery queries. Never accept a client-selected field list here."""
	previous = frappe.flags.aki_dispatch_lookup, frappe.flags.aki_delivery_read_companies
	frappe.flags.aki_dispatch_lookup = enabled
	frappe.flags.aki_delivery_read_companies = delivery_companies
	try:
		yield
	finally:
		frappe.flags.aki_dispatch_lookup, frappe.flags.aki_delivery_read_companies = previous


def sales_price_condition(dt, alias, user):
	"""Generic queries may include prices, aggregates or price filters. Keep them in the sales scope."""
	if dt == "Sales Order":
		return "1=1" if jobs.LEAD in jobs.assigned(user) else _own_sales(alias, user)
	return _sales_lines("Delivery Note", alias, user)


def warehouse_only_sale(dt, name, user=None):
	"""Use the stored source, never a caller-provided replacement team or order number."""
	if dt not in {"Sales Order", "Delivery Note"} or not mixed_sales(user):
		return False
	if not name:
		return True
	scope = sales_price_condition(dt, "sale", user or frappe.session.user)
	return not frappe.db.sql(f"SELECT 1 FROM `tab{dt}` sale WHERE sale.name=%s AND ({scope})", (name,))


class SalesPriceMixin:
	"""Native forms restore protected prices before validation and drop them when reading."""

	def get_permlevel_access(self, permission_type="write"):
		levels = super().get_permlevel_access(permission_type)
		if 7 in levels and not self.is_new() and warehouse_only_sale(self.doctype, self.name):
			return [level for level in levels if level != 7]
		return levels


def _work(alias, user, profiles, read):
	from client_akivision.utils import access_policy as p

	options = []
	if read and jobs.ENGINEERING in profiles:
		options.append(_linked_project(alias, user, profiles))
	if jobs.PRODUCTION in profiles or (read and jobs.WAREHOUSE in profiles):
		checks = [p.warehouse_condition(alias, user, "fg_warehouse")]
		for field in ("source_warehouse", "wip_warehouse", "scrap_warehouse"):
			checks.append(f"(COALESCE({alias}.{field},'')='' OR ({p.warehouse_condition(alias, user, field)}))")
		checks.append(f"""NOT EXISTS (SELECT 1 FROM `tabWork Order Item` component
			WHERE component.parent={alias}.name AND COALESCE(component.source_warehouse,'')!=''
			AND NOT ({p.warehouse_condition('component', user, 'source_warehouse')}))""")
		options.append(" AND ".join(checks))
	return " OR ".join(f"({opt})" for opt in options) or DENY


def _production_request(alias, user, profiles):
	"""An unassigned purchasing destination is not a warehouse grant.

	Automatic shortages keep their demand warehouses on the allocation rows.
	Require an authorized work order for *every* allocation and cover every item.
	"""
	from client_akivision.utils import access_policy as p

	items = f"""mi.parent={alias}.name AND mi.parenttype='Material Request' AND mi.parentfield='items'"""
	sources = f"""src.parent={alias}.name AND src.parenttype='Material Request'
		AND src.parentfield='custom_shortage_source_allocations'"""
	return f"""{alias}.material_request_type='Purchase' AND {alias}.custom_production_shortage_request=1
		AND EXISTS (SELECT 1 FROM `tabMaterial Request Item` mi WHERE {items})
		AND NOT EXISTS (SELECT 1 FROM `tabMaterial Request Item` mi WHERE {items} AND (
			(COALESCE(mi.warehouse,'')!='' AND NOT ({p.warehouse_condition('mi', user, 'warehouse')}))
			OR (COALESCE(mi.from_warehouse,'')!='' AND NOT ({p.warehouse_condition('mi', user, 'from_warehouse')}))
			OR NOT EXISTS (SELECT 1 FROM `tabMaterial Request Source Detail` src
				WHERE {sources} AND src.item_code=mi.item_code)))
		AND NOT EXISTS (SELECT 1 FROM `tabMaterial Request Source Detail` src WHERE {sources}
			AND NOT EXISTS (SELECT 1 FROM `tabWork Order` demand_work
				JOIN tabWarehouse demand_wh ON demand_wh.name=src.warehouse AND demand_wh.company={alias}.company
				WHERE src.source_doctype='Work Order' AND src.source_name=src.work_order AND src.qty>0
				AND demand_work.name=src.work_order AND demand_work.company={alias}.company
				AND (COALESCE({alias}.custom_shortage_source_work_order,'')=''
					OR {alias}.custom_shortage_source_work_order=demand_work.name)
				AND ({_company('demand_work.company', user, 'Work Order')})
				AND ({p.warehouse_condition('demand_wh', user)})
				AND ({_work('demand_work', user, profiles, False)})))"""


def _supplier(alias, user):
	# ERPNext shares suppliers with an empty 'companies' table across companies.
	allowed = _company("sc.company", user, "Supplier")
	if allowed == DENY:
		return DENY
	return f"""NOT EXISTS (SELECT 1 FROM `tabAllowed To Transact With` sc WHERE sc.parent={alias}.name
		AND sc.parenttype='Supplier') OR EXISTS (SELECT 1 FROM `tabAllowed To Transact With` sc
		WHERE sc.parent={alias}.name AND sc.parenttype='Supplier' AND ({allowed}))"""


def can_query_quantity(item_code, warehouse):
	"""Scope scalar stock RPCs that do not query Bin through Frappe."""
	profiles = jobs.assigned()
	if not profiles or profiles & jobs.MANAGERS:
		return True
	if not item_code or not warehouse or not frappe.has_permission("Bin", "read"):
		return False
	if not frappe.has_permission("Item", "read", doc=item_code) or not frappe.has_permission("Warehouse", "read", doc=warehouse):
		return False
	if finished_only(profiles) and frappe.db.get_value("Item", item_code, "item_group") != FINISHED_GOODS_ITEM_GROUP:
		return False
	if workshop_only(profiles):
		company = frappe.db.get_value("Warehouse", warehouse, "company")
		return bool(company and warehouse == frappe.db.get_value("Company", company, "default_wip_warehouse"))
	return True


def _quantity(alias, user, profiles):
	from client_akivision.utils import access_policy as p

	checks = [_company("loc.company", user, "Warehouse")]
	if profiles & OPERATORS:
		checks.append(p.warehouse_condition("loc", user))
	if workshop_only(profiles):
		checks.append("loc.name=co.default_wip_warehouse")
	if finished_only(profiles):
		checks.append(f"EXISTS (SELECT 1 FROM tabItem fg WHERE fg.name={alias}.item_code AND {finished_item('fg')})")
	if not profiles & (jobs.SELLERS | OPERATORS | {jobs.BUY, jobs.ENGINEERING}):
		return DENY
	return f"""EXISTS (SELECT 1 FROM tabWarehouse loc JOIN tabCompany co ON co.name=loc.company
		WHERE loc.name={alias}.warehouse AND {" AND ".join(checks)})"""


def read_only(profiles):
	if not profiles or profiles & jobs.MANAGERS:
		return set()
	blocked = {"Project Progress Template"}
	if not profiles & jobs.ENGINEERS:
		blocked.update(PROJECT_DOCS)
	if jobs.DATA not in profiles:
		blocked.update({"BOM", "Operation", "Workstation", "Routing"})
	if jobs.PRODUCTION not in profiles:
		blocked.update({"Work Order", "Job Card", "Production Plan"})
	if not profiles & OPERATORS:
		blocked.add("Stock Entry")
	if jobs.QUALITY not in profiles:
		blocked.add("Quality Inspection")
	if jobs.BUY not in profiles:
		blocked.update(SUPPLIER_PRICES)
		blocked.update({"Purchase Order", "Purchase Receiving Notice", "Purchase Invoice", "Supplier Quotation"})
	if not profiles & jobs.SELLERS:
		blocked.update({"Sales Order", "Sales Invoice", "Quotation"})
	elif jobs.WAREHOUSE not in profiles:
		blocked.update(sample_loan_access.INBOUND)
	if jobs.WAREHOUSE not in profiles and not profiles & jobs.SELLERS:
		blocked.add("Delivery Note")
	return blocked


def condition(dt, alias, user, profiles, ptype):
	from client_akivision.utils import access_policy as p

	if dt not in SCOPED or not profiles or p.can_view_inventory_value(user):
		return ""
	read = ptype in p.READ
	if not read and dt in read_only(profiles):
		return DENY
	clause = _rows(dt, alias, user, profiles, read, ptype)
	if dt in COMPANY_DOCS:
		scope = _company(alias + ".company", user, dt)
		return f"({scope}) AND ({clause})" if clause else scope
	return clause


def _rows(dt, a, user, profiles, read, ptype):
	from client_akivision.utils import access_policy as p

	if dt == "Company":
		return _company(a + ".name", user, dt)
	if dt in PROJECT_DOCS:
		if dt == "Task" and not profiles & jobs.ENGINEERS:
			return DENY
		if not profiles & (jobs.SELLERS | jobs.ENGINEERS | {jobs.BUY}):
			return DENY
		return _projects(a, user, profiles) if dt == "Project" else _linked_project(a, user, profiles)
	if dt == "Sales Order":
		if read and jobs.LEAD in profiles:
			return ""
		own = _own_sales(a, user) if jobs.SELLERS & profiles else DENY
		if read and jobs.WAREHOUSE in profiles:
			return f"({own}) OR ({p.warehouse_rows_condition('Sales Order Item', a, user)})"
		return own
	if dt in {"Delivery Note", "Sales Invoice"}:
		if (dt == "Delivery Note" and ptype in (None, "read") and user == frappe.session.user
			and frappe.flags.aki_dispatch_lookup
			and jobs.LEAD in profiles and (authorised := frappe.flags.aki_delivery_read_companies)):
			return _delivery_overview_condition(a, user, authorised)
		allowed = []
		if profiles & jobs.SELLERS:
			allowed.append(_sales_lines(dt, a, user))
		if dt == "Delivery Note" and jobs.WAREHOUSE in profiles:
			from client_akivision.utils import sales_warehouse

			warehouses = p.warehouse_rows_condition("Delivery Note Item", a, user)
			if sales_warehouse.configured():
				allowed.append(sales_warehouse.draft_scope(a, user))
				warehouses = f"COALESCE({a}.{sales_warehouse.STATUS},'')!='Awaiting Warehouse' AND ({warehouses})"
			allowed.append(warehouses)
		return " OR ".join(f"({c})" for c in allowed) or DENY
	if dt == "Supplier":
		return _supplier(a, user)
	if dt == "Supplier Quotation":
		if jobs.BUY not in profiles:
			return DENY
		return f"EXISTS (SELECT 1 FROM tabSupplier party WHERE party.name={a}.supplier AND ({_supplier('party', user)}))"
	if dt in SUPPLIER_PRICES:
		if jobs.BUY not in profiles:
			return DENY
		party = f"EXISTS (SELECT 1 FROM tabSupplier party WHERE party.name={a}.supplier AND ({_supplier('party', user)}))"
		if dt == "Item Price":
			return party
		# A supplier rule may be shared or restricted to one company.
		return f"{party} AND (COALESCE({a}.company, '')='' OR ({_company(a + '.company', user, dt)}))"
	if dt in {"Purchase Order", "Purchase Receipt", "Purchase Receiving Notice"}:
		if jobs.BUY in profiles:
			return ""
		return p.operational_purchase_condition(dt, a, user, ptype) or DENY
	if dt == "Warehouse" and profiles & OPERATORS:
		return p.warehouse_condition(a, user)
	if dt in STOCK_DOCS:
		return _quantity(a, user, profiles)
	if dt == "Work Order":
		return _work(a, user, profiles, read)
	if dt == "Job Card":
		return f"""EXISTS (SELECT 1 FROM `tabWork Order` job_work WHERE job_work.name={a}.work_order
			AND job_work.company={a}.company AND ({_work('job_work', user, profiles, read)}))"""
	if dt == "BOM" and jobs.DATA not in profiles:
		allowed = [f"""EXISTS (SELECT 1 FROM `tabWork Order` bom_work WHERE bom_work.bom_no={a}.name
			AND bom_work.company={a}.company AND ({_work('bom_work', user, profiles, True)}))"""]
		if jobs.ENGINEERING in profiles:
			allowed.append(_linked_project(a, user, profiles))
		if jobs.QUALITY in profiles:
			allowed.append(f"EXISTS (SELECT 1 FROM `tabQuality Inspection` qi WHERE qi.item_code={a}.item AND qi.company={a}.company)")
		return " OR ".join(f"({c})" for c in allowed)
	if dt == "Quality Inspection" and jobs.QUALITY not in profiles:
		if jobs.WAREHOUSE in profiles and read:
			return f"{a}.docstatus=1 AND ({p._inspection_receipt_scope(a, user, require_receipt_read=False)})"
		return DENY
	if dt == "Stock Entry":
		allowed = []
		if jobs.QUALITY in profiles and read:
			allowed.append(p._quality_stock_receipts(a, user))
		if profiles & OPERATORS:
			wh = p.warehouse_rows_condition("Stock Entry Detail", a, user, ("s_warehouse", "t_warehouse"))
			if jobs.WAREHOUSE not in profiles:
				wh += f""" AND EXISTS (SELECT 1 FROM `tabWork Order` source_work WHERE source_work.name={a}.work_order
					AND source_work.company={a}.company AND ({_work('source_work', user, profiles, False)}))"""
			allowed.append(wh)
		return " OR ".join(f"({c})" for c in allowed) or DENY
	if dt == "Stock Reconciliation" and jobs.WAREHOUSE in profiles:
		return p.warehouse_rows_condition("Stock Reconciliation Item", a, user)
	if dt == "Material Request" and profiles & OPERATORS and jobs.BUY not in profiles:
		locations = p.warehouse_rows_condition("Material Request Item", a, user, ("warehouse", "from_warehouse"))
		if read and jobs.PRODUCTION in profiles:
			unassigned = f"""EXISTS (SELECT 1 FROM `tabMaterial Request Item` pending
				WHERE pending.parent={a}.name AND COALESCE(pending.warehouse,'')='')"""
			shortage = f"{a}.material_request_type='Purchase' AND COALESCE({a}.custom_production_shortage_request,0)=1"
			return f"""(({locations}) AND NOT ({shortage} AND {unassigned}))
				OR ({_production_request(a, user, profiles)})"""
		return locations
	return ""


WAREHOUSE_SOURCES = {
	"Delivery Note": ("Sales Order", "against_sales_order", "so_detail", "customer"),
	"Purchase Receipt": ("Purchase Order", "purchase_order", "purchase_order_item", "supplier"),
}


def _warehouse_projects_match(doc, user):
	"""A stock operator can carry a source project forward, never assign an arbitrary project."""
	source_type, link, detail, party = WAREHOUSE_SOURCES[doc.doctype]
	rows = [r for r in doc.items if doc.get("project") or r.get("project")]
	if not rows or not doc.get(party):
		return False
	keys = {row.get(link) for row in rows}
	if not all(keys) or not all(row.get(detail) for row in rows):
		return False
	# Read the permitted headers in one query. Do not grant access to Project or expose order prices.
	with dispatch_lookup():
		orders = frappe.get_list(source_type, user=user, filters={
			"name": ["in", sorted(keys)], "company": doc.company, "docstatus": 1, party: doc.get(party),
		}, fields=["name", "project"], limit_page_length=0)
	if len(orders) != len(keys):
		return False
	headers = {order.name: order.project for order in orders}
	items = frappe.get_all(source_type + " Item", filters={
		"parent": ["in", sorted(keys)], "parenttype": source_type, "parentfield": "items",
		"name": ["in", [row.get(detail) for row in rows]],
	}, fields=["name", "parent", "item_code", "project"])
	details = {item.name: item for item in items}
	projects = set()
	for row in rows:
		item = details.get(row.get(detail))
		if not item or item.parent != row.get(link) or item.item_code != row.item_code:
			return False
		project = item.project or headers[item.parent]
		if not project or any(value and value != project for value in (doc.get("project"), row.get("project"))):
			return False
		projects.add(project)
	return frappe.db.count("Project", {"name": ["in", sorted(projects)], "company": doc.company}) == len(projects)


def _own_order_lines(doc, user):
	from client_akivision.utils import access_policy as p

	field = "against_sales_order" if doc.doctype == "Delivery Note" else "sales_order"
	orders = {row.get(field) for row in doc.items}
	if not orders or not all(orders):
		return False
	scope = p.condition("Sales Order", user, "src_so", "write") or "1=1"
	return frappe.db.sql(
		f"""SELECT COUNT(*) FROM `tabSales Order` src_so WHERE src_so.name IN %s
			AND src_so.company=%s AND ({scope})""",
		(tuple(sorted(orders)), doc.company),
	)[0][0] == len(orders)


def _validate_sales_source(doc, user, profiles):
	"""Return whether the seller may handle these lines. Otherwise require a valid dispatch route."""
	if doc.doctype not in {"Delivery Note", "Sales Invoice"} or not profiles & jobs.SELLERS:
		return False
	owned = _own_order_lines(doc, user)
	if doc.doctype == "Delivery Note" and jobs.WAREHOUSE in profiles:
		# Do not expose or overwrite prices by relinking an existing dispatch to a different seller.
		if not doc.is_new():
			was_owned = not warehouse_only_sale(doc.doctype, doc.name, user)
			if was_owned != owned:
				frappe.throw(_("This document is outside your responsibility scope."), frappe.PermissionError)
		if not owned and any(row.get("warehouse") for row in doc.items):
			return False  # validate() also checks every proposed warehouse below.
	if not owned:
		frappe.throw(_("This document is outside your responsibility scope."), frappe.PermissionError)
	return True


def validate(doc, user, profiles):
	"""Check both the persisted record and replacement links before a business write."""
	from client_akivision.utils import access_policy as p

	dt = doc.doctype
	if dt in sample_loan_access.DOCUMENTS:
		sample_loan_access.validate(doc, user)
		return
	if not profiles or p.can_view_inventory_value(user):
		return

	def deny():
		frappe.throw(_("This document is outside your responsibility scope."), frappe.PermissionError)

	if doc.flags.ignore_permissions and dt not in {"BOM", "Project", "Task", "Work Order", "Job Card"}:
		# Native controllers create downstream vouchers under their own permission checks.
		return
	if dt in read_only(profiles):
		deny()
	if p.enabled():
		# Explicit legacy responsibility rules are additional, stricter site settings.
		return
	if not doc.is_new() and not p.matches(dt, doc.name, user, "write"):
		deny()
	if dt == "Delivery Note" and jobs.WAREHOUSE in profiles:
		from client_akivision.utils.sales_warehouse import can_handle_draft

		old = doc.get_doc_before_save()
		if old and can_handle_draft(old, user):
			return
	if dt in COMPANY_DOCS | SUPPLIER_PRICES and doc.get("company") and doc.company not in companies(user, dt):
		deny()
	own_sale = _validate_sales_source(doc, user, profiles)
	warehouse = dt in WAREHOUSE_SOURCES and jobs.WAREHOUSE in profiles
	if warehouse and (doc.get("project") or any(row.get("project") for row in doc.items)):
		projects = {r.get("project") for r in [doc, *doc.items] if r.get("project")}
		also_authorized = own_sale or (dt == "Purchase Receipt" and jobs.BUY in profiles)
		authorized_projects = also_authorized and all(p.matches("Project", project, user) for project in projects)
		if not authorized_projects and not _warehouse_projects_match(doc, user):
			deny()
	elif dt in {"Task", "Project Progress Reference"} or (dt in AMOUNTS and doc.get("project")):
		if not doc.get("project") or not p.matches("Project", doc.project, user):
			deny()
	if dt in SUPPLIER_PRICES and not doc.get("supplier"):
		deny()
	if dt in SUPPLIER_PRICES | {"Purchase Order", "Purchase Receipt", "Purchase Receiving Notice", "Supplier Quotation", "Purchase Invoice"}:
		if doc.get("supplier") and not p.matches("Supplier", doc.supplier, user):
			deny()
	if dt in {"Stock Entry", "Job Card"} and jobs.PRODUCTION in profiles and jobs.WAREHOUSE not in profiles:
		if not doc.work_order or not p.matches("Work Order", doc.work_order, user, "write"):
			deny()
		if dt == "Stock Entry":
			from client_akivision.utils.production_drafts import PRODUCTION_PURPOSES
			if doc.purpose not in PRODUCTION_PURPOSES:
				deny()
	if profiles & OPERATORS and dt in {"Work Order", "Stock Entry", "Stock Reconciliation", "Material Request",
		"Delivery Note", "Purchase Receipt"}:
		if dt == "Material Request" and jobs.BUY in profiles:
			return
		locations = {row.get(field) for row in [doc, *doc.get_all_children()]
			for field in ("source_warehouse", "wip_warehouse", "fg_warehouse", "scrap_warehouse",
				"s_warehouse", "t_warehouse", "warehouse", "from_warehouse", "rejected_warehouse")}
		if not all(p.matches("Warehouse", location, user) for location in locations if location):
			deny()
