"""Permission-scoped list filters and the administrator fulfilment exception view."""

from math import isfinite

import frappe
from frappe import _
from frappe.database.query import RawCriterion
from frappe.query_builder.functions import Coalesce
from frappe.utils import cstr, flt
from pypika.functions import Abs, Sum
from pypika.terms import Case, ExistsCriterion, ValueWrapper

from client_akivision.utils import production_drafts, quality_release, sales_warehouse, subcontracting_view, supply_setup
from client_akivision.utils import purchase_receiving_automation as receiving
from client_akivision.utils.auto_draft_read import _apply_document_read, document_link_conditions
from client_akivision.utils.order_record_permissions import permission_query_conditions
from client_akivision.utils.rollout_selling import order_fulfilment
from client_akivision.utils.production_drafts import ACTIVE_WORK, MAKE, PRODUCTION_PURPOSES, TRANSFER
from client_akivision.utils.production_drafts import batch_step as _batch_step
from client_akivision.utils.supply_stock import EPSILON, lock_company

PAGE = "aki-fulfilment-tasks"
PAGE_SIZE = 20
ROLES = {
	"sales": ("Sales User", "Sales Manager"),
	"buying": ("Purchase User", "Purchase Manager"),
	"production": ("Manufacturing User", "Manufacturing Manager"),
	"quality": ("Quality Manager",),
	"warehouse": ("Stock User", "Stock Manager"),
}
OPEN_ORDER = ("Cancelled", "Closed", "On Hold")
ISSUE = receiving.ISSUE
QUALITY_SOURCE = "custom_aki_quarantine_receipt"
RELEASE_SOURCE = "custom_quality_inspection"
MANAGED = "custom_auto_fulfilment"
SUPPLY_DEMAND = supply_setup.SUPPLY_DEMAND_FIELD


def available_roles():
	user_roles = set(frappe.get_roles())
	return [role for role, allowed in ROLES.items() if user_roles.intersection(allowed) or "System Manager" in user_roles]


def configure_sidebar(bootinfo):
	# Desk also uses this list for search, linked fields and the empty list action.
	user = bootinfo.get("user")
	if user and user.get("can_create"):
		user["can_create"] = [dt for dt in user["can_create"] if dt != receiving.NOTICE]
	sidebars = bootinfo.get("workspace_sidebar_item", {})
	if sidebars.get("buying"):
		from client_akivision.utils.workspace_sidebar import is_plain_link

		buying = sidebars["buying"]
		buying["items"] = [row for row in buying.get("items", [])
			if not is_plain_link(row, "DocType", receiving.NOTICE)]
	views = {}
	for role in available_roles():
		for view in ("actionable", "waiting", "blocked"):
			for _stage, dt, _filters in _sources(role, view):
				views.setdefault(dt, {})[view] = True
	bootinfo["aki_fulfilment_views"] = views
	for key in ("selling", "buying", "stock", "manufacturing", "quality"):
		if sidebar := sidebars.get(key):
			sidebar["items"] = [item for item in sidebar.get("items", []) if item.get("link_to") != PAGE]
	settings = sidebars.get("deeplinkerp settings")
	if settings and PAGE in bootinfo.get("page_info", {}) and "System Manager" in frappe.get_roles():
		items = settings.setdefault("items", [])
		if not any(item.get("link_to") == PAGE for item in items):
			items.insert(1, dict(type="Link", link_type="Page", link_to=PAGE, child=0,
				label=_("Fulfilment Exceptions"), icon="list"))
	production = sidebars.get("manufacturing")
	if not production or not frappe.has_permission("Stock Entry", "read"):
		return
	items = production.setdefault("items", [])
	index = next((i for i, item in enumerate(items) if item.get("link_to") == "Stock Entry"), 0)
	for purpose, label in ((TRANSFER, _("Production Material Issue")), (MAKE, _("Production Receipt"))):
		route = frappe.as_json({"purpose": purpose})
		if not any(item.get("link_to") == "Stock Entry" and item.get("route_options") == route for item in items):
			index += 1
			items.insert(index, dict(type="Link", link_type="DocType", link_to="Stock Entry", route_options=route, label=label, child=0, icon="list"))


def _check_company(company, *, warehouse_delivery=False):
	# Match the Company link picker. The records below enforce document and warehouse access.
	# A warehouse operator can handle deliveries without reading a Company form
	# whose unrelated WIP, quarantine or rejected warehouse links are restricted.
	if warehouse_delivery and company in sales_warehouse.warehouse_task_companies():
		return
	if not frappe.get_list("Company", filters={"name": company}, pluck="name", limit=1):
		frappe.throw(_("You do not have permission to access this company."), frappe.PermissionError)


def _default_company(*, warehouse_delivery=False):
	preferred = frappe.defaults.get_user_default("Company")
	if warehouse_delivery and (eligible := sales_warehouse.warehouse_task_companies()):
		return preferred if preferred in eligible else min(eligible)
	if preferred and frappe.get_list("Company", filters={"name": preferred}, pluck="name", limit=1):
		return preferred
	return next(iter(frappe.get_list("Company", pluck="name", order_by="name", limit=1)), None)


def _shortage_request():
	return {
		"material_request_type": "Purchase",
		"status": ["not in", ("Stopped", "Cancelled")],
	}


def _sources(role, view):
	"""Each row points at the document the operator will act on or review."""
	receipt = {"is_return": 0, "docstatus": 1, QUALITY_SOURCE: 1}
	manufacture = {"docstatus": 1, "purpose": MAKE, "work_order": ["is", "set"], QUALITY_SOURCE: 1}
	release = {"docstatus": 0, "purpose": "Material Transfer", RELEASE_SOURCE: ["is", "set"]}
	purchase_order = {"docstatus": 1, "status": ["not in", OPEN_ORDER], "per_received": ["<", 100]}
	active_work = {"docstatus": 1, "status": ["in", ACTIVE_WORK]}
	waiting_delivery = {"is_return": 0, MANAGED: 1, "docstatus": 0, "custom_aki_dispatch_status": "Awaiting Stock"}
	if view == "blocked":
		return {
			"sales": [("sales_exception", "Sales Order", {"docstatus": 1})],
			"buying": [
				("retry", "Purchase Order", {**purchase_order, ISSUE: ["is", "set"]}),
				("purchase_exception", "Material Request", {**_shortage_request(), "docstatus": 1}),
			],
			"production": [("production_exception", "Work Order", active_work)],
			"quality": [
				("retry", "Purchase Receipt", {**receipt, ISSUE: ["is", "set"]}),
				("retry", "Stock Entry", {**manufacture, ISSUE: ["is", "set"]}),
			],
			"warehouse": [
				("receipt_address", "Purchase Receipt", {**receipt, "docstatus": 0, receiving.GENERATED: 1}),
				("retry", "Quality Inspection", {"docstatus": 1, ISSUE: ["is", "set"]}),
				("delivery_exception", "Delivery Note", {**waiting_delivery, "custom_aki_dispatch_status": "Blocked"}),
			],
		}[role]
	if view == "waiting":
		return {
			"sales": [("sales_progress", "Sales Order", {"docstatus": 1, "status": ["not in", (*OPEN_ORDER, "Completed")]})],
			"buying": [("await_arrival", "Purchase Order", purchase_order)],
			"production": [
				("await_material", "Material Request", {**_shortage_request(), "docstatus": 1, "per_received": ["<", 100]}),
				("await_material", "Work Order", active_work),
			],
			"quality": [
				("await_inspection_draft", "Purchase Receipt", receipt),
				("await_inspection_draft", "Stock Entry", manufacture),
			],
			"warehouse": [
				("await_replenishment", "Delivery Note", waiting_delivery),
				("await_release_draft", "Quality Inspection", {"docstatus": 1, "custom_aki_source_row": ["is", "set"]}),
			],
		}[role]
	return {
		"sales": [("review_order", "Sales Order", {"docstatus": 0})],
		"buying": [
			("confirm_purchase", "Material Request", {**_shortage_request(), "docstatus": 1, "per_ordered": ["<", 100]}),
			("review_purchase_order", "Purchase Order", {"docstatus": 0}),
		],
		"production": [
			("review_work_order", "Work Order", {"docstatus": 0}),
			("production_batch", "Work Order", active_work),
			("review_request", "Material Request", {**_shortage_request(), "docstatus": 0}),
			("review_stock_entry", "Stock Entry", {
				"docstatus": 0, "purpose": ["in", PRODUCTION_PURPOSES], "work_order": ["is", "set"],
			}),
		],
		"quality": [
			("inspect", "Quality Inspection", {
				"docstatus": 0, "reference_type": ["in", ("Purchase Receipt", "Stock Entry")],
				"custom_aki_source_row": ["is", "set"],
			}),
		],
		"warehouse": [
			("review_receipt", "Purchase Receipt", {"docstatus": 0, "is_return": 0, QUALITY_SOURCE: 1}),
			("putaway", "Quality Inspection", {"docstatus": 1, "reference_type": "Purchase Receipt",
				"custom_aki_source_row": ["is", "set"], "custom_accepted_qty": [">", 0]}),
			("review_release", "Stock Entry", release),
			("warehouse_transfer", "Stock Entry", {"docstatus": 1, "purpose": "Material Transfer"}),
			("warehouse_transfer", "Purchase Receipt", {"docstatus": 1, "is_return": 0}),
			("dispatch", "Delivery Note", {
				"is_return": 0, "docstatus": 1, MANAGED: 1, "custom_aki_dispatch_status": "Awaiting Dispatch",
			}),
			("confirm_delivery_warehouse", "Delivery Note", {
				"is_return": 0, "docstatus": 0, MANAGED: 1, "custom_aki_dispatch_status": sales_warehouse.AWAITING,
			}),
		],
	}[role]


def _search_condition(doctype, query):
	table = frappe.qb.DocType(doctype)
	pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
	condition = table.name.like(pattern)
	meta = frappe.get_meta(doctype)
	if field := next((key for key in ("production_item", "item_code") if meta.has_field(key)), None):
		condition |= table[field].like(pattern)
	elif item_field := meta.get_field("items"):
		child = frappe.qb.DocType(item_field.options)
		condition |= ExistsCriterion(frappe.qb.from_(child).select(child.name).where(
			(child.parent == table.name) & (child.parenttype == doctype) & child.item_code.like(pattern)
		))
	return condition


def _review_needed(doctype):
	table = frappe.qb.DocType(doctype)
	demand = frappe.qb.DocType("AKI Supply Demand")
	field = demand.sales_order if doctype == "Sales Order" else demand.work_order
	condition = ExistsCriterion(frappe.qb.from_(demand).select(demand.name).where(
		(field == table.name) & (demand.company == table.company) & demand.status.isin(("Review", "Choose Source"))
	))
	if doctype == "Work Order" and frappe.get_meta(doctype).has_field(production_drafts.ISSUE):
		condition |= Coalesce(table[production_drafts.ISSUE], "") != ""
	if doctype == "Sales Order":
		condition |= (table.status == "On Hold") | (table.custom_aki_fulfilment_paused == 1)
	return condition


def _awaiting_draft(stage, doctype, table):
	target_name, field = receiving.STAGES[doctype]
	target = frappe.qb.DocType(target_name)
	drafts = (target[field] == table.name) & (target.docstatus == 0)
	if stage == "await_inspection_draft":
		drafts &= target.reference_type == doctype
		row = frappe.qb.DocType("Purchase Receipt Item" if doctype == "Purchase Receipt" else "Stock Entry Detail")
		quantity = row.stock_qty if doctype == "Purchase Receipt" else row.transfer_qty
		receipt_row = (row.parent == table.name) & (row.parenttype == doctype)
		if doctype == "Purchase Receipt":
			returned = row.as_("returned_item")
			return_receipt = table.as_("return_receipt")
			returned_qty = (frappe.qb.from_(returned).join(return_receipt).on(return_receipt.name == returned.parent)
				.select(Sum(Abs(returned.stock_qty))).where(
					(return_receipt.docstatus == 1) & (return_receipt.is_return == 1)
					& (return_receipt.return_against == table.name) & (returned.purchase_receipt_item == row.name)
				))
			quantity -= Coalesce(returned_qty, 0)
		else:
			receipt_row &= row.is_finished_item == 1
		warehouses = frappe.qb.get_query("Warehouse", fields=["name", "company"], ignore_permissions=False,
			filters={"custom_aki_stock_state": "Quarantine", "disabled": 0, "is_group": 0}).as_("quarantine")
		inspection_row = (drafts & (target.company == table.company)
			& (target.custom_aki_source_row == row.name) & (target.item_code == row.item_code))
		inspected = (frappe.qb.from_(target).select(Sum(target.custom_inspection_qty)).where(
			(target.reference_type == doctype) & (target.reference_name == table.name) & (target.company == table.company)
			& (target.custom_aki_source_row == row.name) & (target.item_code == row.item_code) & (target.docstatus == 1)
		))
		return ExistsCriterion(frappe.qb.from_(row).join(warehouses).on(
			warehouses.name == (row.warehouse if doctype == "Purchase Receipt" else row.t_warehouse)
		).select(row.name).where(
			receipt_row & (warehouses.company == table.company) & (quantity - Coalesce(inspected, 0) > quality_release.EPSILON)
			& ~ExistsCriterion(frappe.qb.from_(target).select(target.name).where(inspection_row))
		))
	if stage in ("await_release_draft", "putaway"):
		detail = frappe.qb.DocType("Stock Entry Detail")
		posted = (frappe.qb.from_(target).join(detail).on(detail.parent == target.name)
			.select(Sum(detail.transfer_qty)).where((target[RELEASE_SOURCE] == table.name) & (target.docstatus == 1)))
		accepted = table.custom_accepted_qty > Coalesce(posted.where(detail.custom_aki_release_kind == "Accepted"), 0)
		receipt = frappe.qb.DocType("Purchase Receipt Item")
		order = frappe.qb.DocType("Purchase Order Item")
		pending = accepted & (table.reference_type == "Purchase Receipt") & ExistsCriterion(
			frappe.qb.from_(receipt).join(order).on(order.name == receipt.purchase_order_item)
			.select(receipt.name).where((receipt.name == table.custom_aki_source_row)
				& (receipt.parent == table.reference_name) & (Coalesce(order.warehouse, "") == ""))
		)
		unreleased = accepted | (
			table.custom_rejected_qty > Coalesce(posted.where(detail.custom_aki_release_kind == "Rejected"), 0)
		)
		return (pending if stage == "putaway" else (unreleased & ~pending)) & ~ExistsCriterion(frappe.qb.from_(target).select(target.name).where(drafts))
	return ~ExistsCriterion(frappe.qb.from_(target).select(target.name).where(drafts))


def _order_submit_condition(table, user):
	"""Apply the submit scope before counting. A read share alone does not grant submission."""
	from client_akivision.utils.job_shares import managed

	doctype = "Sales Order"
	share = frappe.qb.DocType("DocShare")
	shared = ExistsCriterion(frappe.qb.from_(share).select(share.name).where(
		(share.share_doctype == doctype) & (share.share_name == table.name)
		& (share.submit == 1) & ((share.user == user) | (share.everyone == 1))
	))
	if managed(doctype, user):
		shared = table.docstatus < 0
	rights = frappe.permissions.get_role_permissions(doctype, user=user, is_owner=True)
	if rights.get("submit"):
		allowed = table.docstatus == 0
		for condition in document_link_conditions(doctype, user, include_parent=True):
			allowed &= condition
	elif rights.get("if_owner", {}).get("submit"):
		allowed = table.owner == user
	else:
		return shared
	# Use the same controller scope as document submission, including sales leads with wider read access.
	scope = permission_query_conditions(user=user, doctype=doctype, ptype="submit")
	if scope:
		allowed &= RawCriterion(f"({scope})")
	return allowed | shared


def _candidate_query(stage, doctype, filters, company, query, *, names_only=False, scope=None):
	meta = frappe.get_meta(doctype)
	if not frappe.has_permission(doctype, "read") or not all(meta.has_field(key) or key == "docstatus" for key in filters):
		return None
	table = frappe.qb.DocType(doctype)
	from client_akivision.utils.job_scope import dispatch_lookup
	with dispatch_lookup():
		rows = frappe.qb.get_query(doctype, fields=["name"] if names_only else ["name", "modified"], ignore_permissions=False,
			filters={"company": company, **filters}, distinct=True)
	rows = _apply_document_read(rows, doctype, frappe.session.user)
	if scope is not None:
		rows = rows.where(scope)
	if stage == "confirm_delivery_warehouse":
		if not frappe.has_permission("Delivery Note", "submit") or not frappe.has_permission("Delivery Note", "write"):
			return None
		rows = rows.where(RawCriterion(sales_warehouse.draft_scope("`tabDelivery Note`", frappe.session.user)))
	if stage == "review_order" and frappe.session.user != "Administrator":
		rows = rows.where(_order_submit_condition(table, frappe.session.user))
	if filters.get("docstatus") == 0:
		rows = receiving.filter_active_unread_drafts(rows, doctype, blocked_address=stage == "receipt_address")
	if query:
		rows = rows.where(_search_condition(doctype, query))
	if doctype == "Work Order":
		managed = table.sales_order.isnotnull() & (table.sales_order != "")
		if meta.has_field(MANAGED):
			managed |= table[MANAGED] == 1
		# Semi-finished work is linked through its parent component demand.
		if meta.has_field(SUPPLY_DEMAND):
			managed |= Coalesce(table[SUPPLY_DEMAND], "") != ""
		rows = rows.where(managed)
	if doctype == "Material Request":
		shortage = (table.docstatus < 0)
		if meta.has_field(SUPPLY_DEMAND):
			shortage |= table[SUPPLY_DEMAND].isnotnull() & (table[SUPPLY_DEMAND] != "")
		if meta.has_field("custom_production_shortage_request"):
			shortage |= table.custom_production_shortage_request == 1
		rows = rows.where(shortage)
	if stage == "warehouse_transfer":
		transfer = frappe.qb.DocType("AKI Supply Transfer")
		rows = rows.where(ExistsCriterion(frappe.qb.from_(transfer).select(transfer.name).where(
			(transfer.company == table.company) & (transfer.source_type == doctype)
			& (transfer.source_document == table.name) & (transfer.remaining_qty > 0)
		)))
	if stage in ("sales_exception", "production_exception"):
		if not frappe.db.table_exists("AKI Supply Demand"):
			return None
		rows = rows.where(_review_needed(doctype))
	if stage == "purchase_exception":
		if not meta.has_field(SUPPLY_DEMAND) or not frappe.db.table_exists("AKI Supply Demand"):
			return None
		demand = frappe.qb.DocType("AKI Supply Demand")
		rows = rows.where(ExistsCriterion(frappe.qb.from_(demand).select(demand.name).where(
			(demand.name == table[SUPPLY_DEMAND]) & (demand.company == table.company)
			& (Coalesce(demand.buying_note, "") != "") & (demand.status != "Released")
		)))
	if doctype == "Work Order" and stage in ("production_batch", "await_material"):
		entry = frappe.qb.DocType("Stock Entry")
		rows = rows.where(~ExistsCriterion(frappe.qb.from_(entry).select(entry.name).where(
			(entry.work_order == table.name) & production_drafts.batch_draft_condition(entry)
		)))
	if stage in ("await_inspection_draft", "await_release_draft", "putaway"):
		if stage == "await_inspection_draft":
			if not (frappe.has_permission("Warehouse", "read") and frappe.has_permission("Quality Inspection", "create")):
				return None
		elif not meta.has_field(ISSUE):
			return None
		rows = rows.where(_awaiting_draft(stage, doctype, table))
	if names_only:
		return rows
	priority = ValueWrapper(1)
	if doctype in {"Work Order", "Quality Inspection"}:
		todo = frappe.qb.DocType("ToDo")
		assigned = frappe.qb.from_(todo).select(todo.name).where(
			(todo.reference_type == doctype) & (todo.reference_name == table.name) & (todo.status == "Open")
		)
		mine = assigned.where(todo.allocated_to == frappe.session.user)
		priority = Case().when(ExistsCriterion(mine), 0).when(ExistsCriterion(assigned), 2).else_(1)
	return rows.select(ValueWrapper(doctype).as_("doctype"), ValueWrapper(stage).as_("stage"),
		priority.as_("assignment_priority"))


def sales_step_filter(doctype, view, company):
	"""Apply the same role, company and stage rules before register counting and pagination."""
	if doctype not in ("Sales Order", "Delivery Note") or view not in ("actionable", "waiting", "blocked"):
		frappe.throw(_("Invalid fulfilment task filters."))
	sources = list((stage, filters) for role in available_roles()
		for stage, dt, filters in _sources(role, view) if dt == doctype)
	if not sources:
		frappe.throw(_("You do not have access to this fulfilment role."), frappe.PermissionError)
	warehouse_delivery = doctype == "Delivery Note"
	company = company or _default_company(warehouse_delivery=warehouse_delivery)
	if not company:
		frappe.throw(_("Select a company to view fulfilment tasks."))
	_check_company(company, warehouse_delivery=warehouse_delivery)
	table = frappe.qb.DocType(doctype)
	match = None
	for stage, filters in sources:
		rows = _candidate_query(stage, doctype, filters, company, "", names_only=True)
		if rows is not None:
			condition = table.name.isin(rows)
			match = condition if match is None else match | condition
	return sources[0][0], company, match if match is not None else ["name", "=", ""]


def annotate_sales_steps(page, stage, company):
	if not stage:
		return
	labels = {
		"review_order": _("Review Sales Order"), "sales_progress": _("Sales Fulfilment Progress"),
		"sales_exception": _("Review Sales Fulfilment"), "dispatch": _("Confirm Physical Dispatch"),
		"confirm_delivery_warehouse": _("Confirm Sales Delivery Warehouse"),
		"await_replenishment": _("Awaiting Stock"), "delivery_exception": _("Review Stock Issue"),
	}
	issues = {}
	if stage == "sales_exception" and page:
		for row in frappe.get_all("AKI Supply Demand", fields=["sales_order", "reason"], filters={
			"company": company, "status": ["in", ("Review", "Choose Source")],
			"sales_order": ["in", [entry["number"] for entry in page]],
		}, order_by="modified desc, name desc"):
			if row.reason:
				issues.setdefault(row.sales_order, row.reason)
	for entry in page:
		entry_stage = "confirm_delivery_warehouse" if entry.get("dispatch_status") == sales_warehouse.AWAITING else stage
		entry["task_stage"] = entry_stage
		entry["task_label"] = labels[entry_stage]
		if stage == "delivery_exception":
			entry["task_issue"] = _("Automatic delivery needs review")
		if stage == "sales_exception":
			entry["task_issue"] = issues.get(entry["number"]) or _("Automatic fulfilment is paused. Review the sales order.")


def _candidates(company, roles, view, query, page, target=None, purpose=None, scope=None):
	queries = [
		rows for role in roles for stage, doctype, filters in _sources(role, view)
		if (not target or doctype == target) and (not purpose or stage in ("review_stock_entry", "await_inspection_draft", "retry"))
		if not purpose or stage == "review_stock_entry" or purpose == MAKE
		if (rows := _candidate_query(stage, doctype, {**filters, **({"purpose": purpose} if purpose else {})},
			company, query, scope=scope)) is not None
	]
	if not queries:
		return []
	result = queries[0]
	for rows in queries[1:]:
		result = result.union_all(rows)
	return (frappe.qb.from_(result).select("name", "doctype", "stage")
		.orderby("assignment_priority").orderby("modified", order=frappe.qb.desc).orderby("doctype", "name")
		.offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE + 1).run(as_dict=True))


def _inspection_receipt_visible(doc):
	if doc.reference_type not in ("Purchase Receipt", "Stock Entry"):
		return False
	try:
		source = frappe.get_doc(doc.reference_type, doc.reference_name)
	except frappe.DoesNotExistError:
		return False
	if not source.has_permission("read") or source.docstatus != 1 or source.company != doc.company:
		return False
	row = next((row for row in source.items if row.name == doc.custom_aki_source_row and row.item_code == doc.item_code), None)
	warehouse = row and (row.warehouse if source.doctype == "Purchase Receipt" else row.t_warehouse)
	return bool(warehouse and source.get(QUALITY_SOURCE) and frappe.has_permission("Warehouse", "read", doc=warehouse))


def _item_preview(doc):
	if doc.doctype == "Sales Order":
		return order_fulfilment(doc.name)[:4]
	if doc.doctype == "Work Order":
		return [dict(item_code=doc.production_item, qty=doc.qty, uom=doc.stock_uom)]
	if doc.doctype == "Quality Inspection":
		return [dict(item_code=doc.item_code, qty=doc.get("custom_inspection_qty"),
			uom=frappe.get_cached_value("Item", doc.item_code, "stock_uom"))]
	return [dict(item_code=row.item_code, qty=row.get("qty", default=row.get("received_qty")), uom=row.get("uom"))
		for row in (doc.get("items") or [])[:4]]


def _task(candidate, company, view):
	doc = frappe.get_doc(candidate.doctype, candidate.name)
	if doc.company != company or not doc.has_permission("read"):
		return None
	stage = candidate.stage
	if doc.doctype == "Work Order" and doc.get(SUPPLY_DEMAND) and not production_drafts.active_source(doc, lock=False):
		return None
	status = doc.get("custom_aki_dispatch_status") or doc.get("status") or ("Draft" if doc.docstatus == 0 else "Submitted")
	task = dict(doctype=doc.doctype, name=doc.name, stage=stage, status=status,
		action="open", issue=None)
	if (doc.docstatus == 0 and stage != "inspect" and (view == "actionable" or stage == "receipt_address")
		and not doc.has_permission("submit")):
		return None
	if stage in ("review_receipt", "receipt_address"):
		task["issue"] = receiving.receipt_address_issue(doc)
		if bool(task["issue"]) != (stage == "receipt_address"):
			return None
	if stage == "purchase_exception":
		task["issue"] = frappe.db.get_value("AKI Supply Demand", {
			"name": doc.get(SUPPLY_DEMAND), "company": company,
		}, "buying_note")
	if stage in ("sales_exception", "production_exception"):
		if stage == "production_exception" and doc.get(production_drafts.ISSUE):
			task["issue"] = doc.get(production_drafts.ISSUE)
			if (
				doc.has_permission("write") and production_drafts.managed(doc) and frappe.has_permission("Stock Entry", "create")
				and not production_drafts._drafts(doc, lock=False)
				and production_drafts.preview(doc)[1] > quality_release.EPSILON
			):
				task["action"] = "retry_production"
		else:
			task["issue"] = frappe.db.get_value("AKI Supply Demand", {
				"sales_order" if stage == "sales_exception" else "work_order": doc.name,
				"company": company, "status": ["in", ("Review", "Choose Source")],
			}, "reason") or _("Automatic fulfilment is paused. Review the sales order.")
	if stage == "confirm_purchase":
		from client_akivision.utils import supply_buying

		supplier = doc.get("custom_preferred_supplier")
		if not frappe.has_permission("Purchase Order", "create") or (
			supplier and not frappe.has_permission("Supplier", "read", doc=supplier)
		):
			return None
		if supply_buying.can_claim_purchase_draft(doc):
			task["action"] = "claim_purchase"
	if stage == "inspect":
		if not _inspection_receipt_visible(doc) or not frappe.has_permission(doc.doctype, "submit"):
			return None
		if doc.get(receiving.GENERATED) and not frappe.db.exists("ToDo", {
			"reference_type": doc.doctype, "reference_name": doc.name, "status": "Open",
		}):
			task["action"] = "claim"
		elif not doc.has_permission("submit"):
			return None
	elif stage == "await_inspection_draft":
		info = receiving.get_next_step(doc.doctype, doc.name)
		if info and info["issue"]:
			return None
	elif stage in ("retry", "await_release_draft"):
		info = receiving.get_next_step(doc.doctype, doc.name)
		if not info or (stage != "retry" and (info["issue"] or info["drafts"])):
			return None
		if stage == "retry":
			task["issue"] = info["issue"] or _("Open the source document for the draft preparation error.")
			task["action"] = "retry" if info["can_retry"] else "open"
	elif stage == "warehouse_transfer":
		from client_akivision.utils.supply_transfer import pending

		if not pending(doc):
			return None
	elif stage == "putaway":
		info = receiving.get_next_step(doc.doctype, doc.name)
		if not info or not info.get("needs_destination"):
			return None
	elif stage == "review_release":
		inspection = frappe.get_doc("Quality Inspection", doc.get(RELEASE_SOURCE))
		if inspection.docstatus != 1 or not inspection.has_permission("read"):
			return None
	elif doc.doctype == "Work Order" and stage in ("production_batch", "await_material"):
		purpose, maximum = production_drafts.preview(doc)
		if not purpose or (stage == "production_batch") != (maximum > quality_release.EPSILON):
			return None
		if (stage == "production_batch" and not production_drafts.managed(doc)
			and doc.has_permission("write") and frappe.has_permission("Stock Entry", "create")):
			task.update(action="production_batch", purpose=purpose, max_qty=maximum, version=cstr(doc.modified))
	task["items"] = _item_preview(doc)
	return task


@frappe.whitelist(methods=["GET"])
def get_fulfilment_tasks(
	company: str | None = None, role: str | None = None, view: str = "actionable",
	query: str = "", page: int = 1,
):
	return _results(company, role, view, query, page)


@frappe.whitelist(methods=["GET"])
def get_fulfilment_exceptions(company: str | None = None, role: str | None = None, query: str = "", page: int = 1):
	frappe.only_for("System Manager")
	return _results(company, role, "blocked", query, page)


@frappe.whitelist(methods=["GET"])
def get_list_steps(doctype: str, view: str, company: str | None = None, query: str = "", page: int = 1,
	purpose: str | None = None, aki_subcontracting: int = 0):
	if not doctype or (purpose and (doctype != "Stock Entry" or purpose not in PRODUCTION_PURPOSES)):
		frappe.throw(_("Invalid fulfilment task filters."))
	frappe.has_permission(doctype, "read", throw=True)
	scope = subcontracting_view.condition(doctype) if aki_subcontracting else None
	return _results(company, None, view, query, page, doctype, purpose, scope)


def _results(company, role, view, query, page, target=None, purpose=None, scope=None):
	roles = available_roles()
	if not roles or (role and role not in roles):
		frappe.throw(_("You do not have access to this fulfilment role."), frappe.PermissionError)
	if view not in ("actionable", "waiting", "blocked") or not 1 <= page <= 1000 or len(query) > 100:
		frappe.throw(_("Invalid fulfilment task filters."))
	warehouse_delivery = target == "Delivery Note"
	if company is None:
		company = _default_company(warehouse_delivery=warehouse_delivery)
	role = role or roles[0]
	result = dict(company=company, role=role, roles=roles, tasks=[], next_page=None)
	if company:
		_check_company(company, warehouse_delivery=warehouse_delivery)
		rows = _candidates(company, roles if target else [role], view, query.strip(), page, target, purpose, scope)
		for row in rows[:PAGE_SIZE]:
			try:
				if task := _task(row, company, view):
					result["tasks"].append(task)
			except (frappe.DoesNotExistError, frappe.PermissionError):
				continue
		if len(rows) > PAGE_SIZE and page < 1000:
			result["next_page"] = page + 1
	return result


@frappe.whitelist(methods=["POST"])
def prepare_production_entry(work_order: str, purpose: str, qty: float, version: str):
	if "production" not in available_roles() or purpose not in PRODUCTION_PURPOSES:
		frappe.throw(_("You do not have access to this production action."), frappe.PermissionError)
	work = frappe.get_doc("Work Order", work_order)
	work.check_permission("read")
	work.check_permission("write")
	_check_company(work.company)
	frappe.has_permission("Stock Entry", "create", throw=True)
	if supply_setup.enabled(work.company):
		lock_company(work.company)
	work = frappe.get_doc("Work Order", work_order, for_update=True)
	work.check_permission("read")
	work.check_permission("write")
	existing = production_drafts._drafts(work, purpose)
	if len(existing) > 1:
		frappe.throw(_("Review the existing drafts linked to this document."))
	if existing:
		frappe.get_doc("Stock Entry", existing[0]).check_permission("read")
		return existing[0]
	step, maximum = _batch_step(work)
	if (
		version != cstr(work.modified) or purpose != step or not isfinite(qty)
		or qty <= 0 or qty > maximum + quality_release.EPSILON
	):
		frappe.throw(_("The production batch has changed. Refresh and confirm the quantity again."))
	if production_drafts.managed(work) and not production_drafts.active_source(work):
		frappe.throw(_("The source demand is inactive. Review its linked documents."))
	entry = production_drafts.build_entry(work, purpose, qty)
	entry.insert()
	return entry.name


def onload(doc, method=None):
	if doc.doctype == "Sales Order":
		from client_akivision.utils.sales_order_auto_fulfilment import _is_production_candidate

		doc.set_onload("aki_sales_follow_up", any(_is_production_candidate(row) for row in doc.items))
	elif doc.doctype == "Work Order":
		doc.set_onload("aki_auto_entries", production_drafts.managed(doc))
	elif doc.doctype in receiving.STAGES:
		if receiving.direct_order(doc):
			auto_receiving, pending_services = receiving.direct_order_form_status(doc)
			doc.set_onload("aki_pending_services", pending_services)
		else:
			auto_receiving = bool(receiving._applies(doc))
		doc.set_onload("aki_auto_receiving", auto_receiving)
		if (doc.doctype == receiving.RECEIPT and doc.docstatus == 0 and not doc.get(receiving.GENERATED)
			and not doc.is_return and receiving.pinned_order(doc.get("custom_purchase_order"))):
			doc.set_onload("aki_service_receipt", True)
		if (doc.doctype == receiving.RECEIPT and doc.docstatus == 0 and doc.get(receiving.GENERATED)
			and not doc.is_return and not doc.get("custom_receiving_notice")):
			doc.set_onload("aki_receipt_address_blocked", bool(
				doc.has_permission("submit") and receiving.receipt_address_issue(doc)
			))
			if not doc.set_posting_time:
				# Drafts may be prepared days before delivery. Show the same site date the submit path will use.
				doc.validate_posting_time()
		if doc.doctype == "Stock Entry" and doc.work_order:
			if doc.purpose == MAKE:
				doc.set_onload("aki_post_receipt_inspection", quality_release.enabled(doc.company))
			if (doc.purpose == TRANSFER and doc.docstatus == 1 and production_drafts.enabled(doc.company)
				and frappe.has_permission("Work Order", "read", doc=doc.work_order)):
				doc.set_onload("aki_batch_progress", production_drafts.managed(frappe.get_doc("Work Order", doc.work_order)))
		if doc.doctype == "Quality Inspection" and doc.docstatus == 0 and doc.get(receiving.GENERATED):
			doc.set_onload("aki_can_start_inspection", bool(
				frappe.has_permission(doc.doctype, "write") and _inspection_receipt_visible(doc)
				and not frappe.db.exists("ToDo", {
					"reference_type": doc.doctype, "reference_name": doc.name, "status": "Open",
				})
			))


@frappe.whitelist(methods=["GET"])
def get_progress(doctype: str, name: str, waiting: bool = False, links_only: bool = False):
	"""Compact form summary. Cross-document references require independent read access."""
	from client_akivision.utils import supply_buying, supply_view

	doc, filters = supply_view.scope(doctype, name)
	if doc.docstatus != 1:
		return None
	awaiting_warehouse = doctype == "Sales Order" and doc.get(sales_warehouse.PENDING)
	managed = not awaiting_warehouse and supply_setup.enabled(doc.company) and (
		doc.get("custom_aki_plan_supply") or doc.get(SUPPLY_DEMAND)
	)
	if not managed and doctype != "Sales Order":
		return None
	result = frappe._dict(links=[], next_documents=[], steps=[], issues=[], claim_purchase=False, retry_production=False)
	if links_only:
		result.links_only = True
	seen = set()

	def add_link(dt, number, *, next_document=False, read_verified=False):
		key = (dt, number)
		if key in seen or len(result.links) >= 10:
			return
		seen.add(key)
		if read_verified or frappe.has_permission(dt, "read", doc=number):
			link = {"doctype": dt, "name": number}
			result.links.append(link)
			if next_document:
				result.next_documents.append(link)

	if doctype == "Material Request":
		if not links_only:
			result.claim_purchase = supply_buying.can_claim_purchase_draft(doc)
		for order in supply_buying.orders_by_request([row.name for row in doc.items]):
			add_link("Purchase Order", order.name, next_document=True)
		if links_only:
			return result
	elif doctype == "Work Order":
		if not production_drafts.active_source(doc, lock=False):
			if doc.status in ACTIVE_WORK:
				result.production_issue = _("The source demand is inactive. Review its linked documents.")
				result.issues.append(result.production_issue)
			return result
		entries = production_drafts._drafts(doc, lock=False, limit=10)
		for entry in entries:
			add_link("Stock Entry", entry, next_document=True)
		if entries and not result.links and "production" in available_roles():
			result.steps.append(_("A production draft is waiting for another authorized operator."))
		if doc.get(production_drafts.ISSUE) and production_drafts.managed(doc):
			result.production_issue = doc.get(production_drafts.ISSUE)
			result.issues.append(result.production_issue)
		if links_only:
			return result
		if waiting and not entries and not result.issues:
			result.details_deferred = True
			return result
		if (
			not entries and production_drafts.managed(doc) and "production" in available_roles()
			and doc.has_permission("write")
		):
			purpose, capacity = production_drafts.preview(doc)
			result.retry_production = bool(capacity > quality_release.EPSILON and
				frappe.has_permission("Stock Entry", "create"))
			if not result.issues and purpose and capacity <= quality_release.EPSILON:
				result.steps.append(_("No complete kit available. Check inspection, putaway and the material source warehouse."))
			elif not result.issues and not purpose:
				result.steps.append(_("Check the remaining demand and the work order warehouse settings."))
	elif doctype == "Sales Order":
		for entry in frappe.get_all("Delivery Note Item", filters={"against_sales_order": name,
			"docstatus": ["<", 2]}, pluck="parent", distinct=True, order_by="parent", limit=10):
			add_link("Delivery Note", entry, next_document=True)
		if awaiting_warehouse:
			# This response already contains the full summary for this state.
			if links_only:
				result.details_complete = True
			result.steps.append(_("Awaiting Warehouse"))
			return result
		if doc.get("custom_aki_fulfilment_paused"):
			result.issues.append(_("Automatic fulfilment is paused. Review the sales order."))
		if not managed:
			for work in frappe.get_all("Work Order", filters={"sales_order": name, "docstatus": ["<", 2]},
				pluck="name", order_by="name", limit=10):
				add_link("Work Order", work, next_document=True)
			return result
		if links_only:
			if not result.next_documents:
				for dt, number in _sales_follow_up_candidates(doc):
					add_link(dt, number, next_document=True)
			return result
		if waiting and not result.links and not result.issues and not _has_sales_progress(doc):
			return result
	for row in supply_view._get_plan(doc, filters):
		if row.status == "Released":
			continue
		for reason in (row.reason, row.buying_note):
			if reason and reason not in result.issues:
				result.issues.append(reason)
		for action in row.next_actions:
			if action not in result.steps:
				result.steps.append(action)
		for ref in row.references:
			if ref["doctype"] != doctype or ref["name"] != name:
				add_link(ref["doctype"], ref["name"], read_verified=True, next_document=(
					doctype == "Sales Order" and ref["doctype"] in ("Work Order", "Material Request")
				))
	if doctype == "Work Order" and production_drafts.managed(doc) and not entries and not result.issues:
		if not result.steps and not result.retry_production:
			result.steps.append("Awaiting Materials")
	return result


def _sales_follow_up_candidates(doc):
	"""Return actual active references without calculating supply or routing options."""
	return frappe.db.sql(
		"""SELECT a.reference_type,a.reference_name
		FROM `tabAKI Supply Demand` d
		JOIN `tabAKI Supply Allocation` a ON a.parent=d.name
		LEFT JOIN `tabWork Order` wo ON a.reference_type='Work Order' AND wo.name=a.reference_name
			AND wo.company=d.company AND wo.docstatus IN (0,1)
		LEFT JOIN `tabMaterial Request` mr ON a.reference_type='Material Request' AND mr.name=a.reference_name
			AND mr.company=d.company AND mr.docstatus IN (0,1)
		WHERE d.sales_order=%s AND d.company=%s AND d.status!='Released'
		AND (wo.name IS NOT NULL OR mr.name IS NOT NULL)
		AND (COALESCE(a.kind,'')!='Incoming' OR COALESCE(a.qty,0)+COALESCE(a.held_qty,0)>%s)
		GROUP BY a.reference_type,a.reference_name
		ORDER BY MIN(d.creation),MIN(a.idx),a.reference_type,a.reference_name LIMIT 30""",
		(doc.name, doc.company, EPSILON),
	)


def _has_sales_progress(doc):
	"""Check for candidates before building the full, permission-filtered plan."""
	return bool(frappe.db.sql(
		"""SELECT 1 FROM `tabAKI Supply Demand` d
		WHERE d.sales_order=%s AND d.company=%s AND d.status!='Released' AND (
			COALESCE(d.reason,'')!='' OR COALESCE(d.buying_note,'')!='' OR EXISTS (
				SELECT 1 FROM `tabAKI Supply Allocation` a WHERE a.parent=d.name
				AND a.reference_type IN ('Work Order','Material Request')
				AND COALESCE(a.reference_name,'')!=''
			)
		) LIMIT 1""",
		(doc.name, doc.company),
	))
