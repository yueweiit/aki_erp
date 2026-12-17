"""The Desk queue for the operational steps of sales fulfilment."""

from math import isfinite

import frappe
from frappe import _
from frappe.query_builder.functions import Coalesce
from frappe.utils import cstr, flt
from pypika.functions import Abs, Sum
from pypika.terms import ExistsCriterion, ValueWrapper

from client_akivision.utils import auto_draft_origin, quality_release, supply_setup
from client_akivision.utils import purchase_receiving_automation as receiving
from client_akivision.utils.auto_draft_read import _apply_document_read
from client_akivision.utils.rollout_selling import order_fulfilment
from client_akivision.utils.stock_entry_types import STOCK_ENTRY_REASON_MAP
from client_akivision.utils.supply_stock import lock_company

PAGE = "aki-fulfilment-tasks"
PAGE_SIZE = 20
ROLES = {
	"sales": ("Sales User", "Sales Manager"),
	"buying": ("Purchase User", "Purchase Manager"),
	"production": ("Manufacturing User", "Manufacturing Manager"),
	"quality": ("Quality Manager",),
	"warehouse": ("Stock User", "Stock Manager"),
}
SIDEBARS = {
	"sales": "selling", "buying": "buying", "production": "manufacturing",
	"quality": "quality", "warehouse": "stock",
}
TRANSFER = "Material Transfer for Manufacture"
MAKE = "Manufacture"
PRODUCTION_PURPOSES = (TRANSFER, MAKE)
OPEN_ORDER = ("Cancelled", "Closed", "On Hold")
ACTIVE_WORK = ("Not Started", "In Process", "Stock Reserved", "Stock Partially Reserved")
ISSUE = receiving.ISSUE
QUALITY_SOURCE = "custom_aki_quarantine_receipt"
RELEASE_SOURCE = "custom_quality_inspection"
MANAGED = "custom_auto_fulfilment"
SUPPLY_DEMAND = supply_setup.SUPPLY_DEMAND_FIELD


def available_roles():
	user_roles = set(frappe.get_roles())
	return [role for role, allowed in ROLES.items() if user_roles.intersection(allowed) or "System Manager" in user_roles]


def configure_sidebar(bootinfo):
	if PAGE not in bootinfo.get("page_info", {}):
		return
	sidebars = bootinfo.get("workspace_sidebar_item", {})
	for role in available_roles():
		if sidebar := sidebars.get(SIDEBARS[role]):
			items = sidebar.setdefault("items", [])
			if not any(item.get("link_type") == "Page" and item.get("link_to") == PAGE for item in items):
				items.insert(0, dict(type="Link", link_type="Page", link_to=PAGE, child=0,
					label=_("Fulfilment Tasks"), icon="list"))


def _check_company(company):
	# Match the Company link picker. The records below enforce document and warehouse access.
	if not frappe.get_list("Company", filters={"name": company}, pluck="name", limit=1):
		frappe.throw(_("You do not have permission to access this company."), frappe.PermissionError)


def _default_company():
	preferred = frappe.defaults.get_user_default("Company")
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
			"buying": [("retry", "Purchase Order", {**purchase_order, ISSUE: ["is", "set"]})],
			"production": [("production_exception", "Work Order", active_work)],
			"quality": [
				("retry", "Purchase Receipt", {**receipt, ISSUE: ["is", "set"]}),
				("retry", "Stock Entry", {**manufacture, ISSUE: ["is", "set"]}),
			],
			"warehouse": [
				("retry", "Purchase Receiving Notice", {"docstatus": 1, ISSUE: ["is", "set"]}),
				("retry", "Quality Inspection", {"docstatus": 1, ISSUE: ["is", "set"]}),
				("delivery_exception", "Delivery Note", {**waiting_delivery, "custom_aki_dispatch_status": "Blocked"}),
			],
		}[role]
	if view == "waiting":
		return {
			"sales": [("sales_progress", "Sales Order", {"docstatus": 1, "status": ["not in", OPEN_ORDER]})],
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
				("await_receipt_draft", "Purchase Receiving Notice", {"docstatus": 1, "status": ["!=", "Received"]}),
				("await_release_draft", "Quality Inspection", {"docstatus": 1, "custom_aki_source_row": ["is", "set"]}),
			],
		}[role]
	return {
		"sales": [("review_order", "Sales Order", {"docstatus": 0})],
		"buying": [
			("confirm_purchase", "Material Request", {**_shortage_request(), "docstatus": 1, "per_ordered": ["<", 100]}),
			("review_purchase_order", "Purchase Order", {"docstatus": 0}),
			("confirm_arrival", "Purchase Receiving Notice", {"docstatus": 0}),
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
			("review_release", "Stock Entry", release),
			("dispatch", "Delivery Note", {
				"is_return": 0, "docstatus": 1, MANAGED: 1, "custom_aki_dispatch_status": "Awaiting Dispatch",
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
	if doctype == "Sales Order":
		condition |= (table.status == "On Hold") | (table.custom_aki_fulfilment_paused == 1)
	return condition


def _awaiting_material(work):
	demand = frappe.qb.DocType("AKI Supply Demand")
	finished = Coalesce(work.produced_qty, 0) + Coalesce(work.process_loss_qty, 0)
	return (work.material_transferred_for_manufacturing <= finished) & ExistsCriterion(
		frappe.qb.from_(demand).select(demand.name).where(
			(demand.work_order == work.name) & (demand.company == work.company)
			& demand.status.notin(("Released", "Review", "Choose Source"))
			& (demand.required_qty > 0) & (demand.stock_qty <= 0)
			& ((demand.incoming_qty > 0) | (demand.held_qty > 0) | (demand.arranged_qty > 0))
		)
	)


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
	if stage == "await_release_draft":
		detail = frappe.qb.DocType("Stock Entry Detail")
		posted = (frappe.qb.from_(target).join(detail).on(detail.parent == target.name)
			.select(Sum(detail.transfer_qty)).where((target[RELEASE_SOURCE] == table.name) & (target.docstatus == 1)))
		unreleased = (table.custom_accepted_qty > Coalesce(posted.where(detail.custom_aki_release_kind == "Accepted"), 0)) | (
			table.custom_rejected_qty > Coalesce(posted.where(detail.custom_aki_release_kind == "Rejected"), 0)
		)
		return unreleased & ~ExistsCriterion(frappe.qb.from_(target).select(target.name).where(drafts))
	return ~ExistsCriterion(frappe.qb.from_(target).select(target.name).where(drafts))


def _candidate_query(stage, doctype, filters, company, query):
	meta = frappe.get_meta(doctype)
	if not frappe.has_permission(doctype, "read") or not all(meta.has_field(key) or key == "docstatus" for key in filters):
		return None
	table = frappe.qb.DocType(doctype)
	rows = frappe.qb.get_query(doctype, fields=["name", "modified"], ignore_permissions=False,
		filters={"company": company, **filters}, distinct=True)
	rows = _apply_document_read(rows, doctype, frappe.session.user)
	rows = receiving.filter_active_unread_drafts(rows, doctype) if filters.get("docstatus") == 0 else rows
	if query:
		rows = rows.where(_search_condition(doctype, query))
	if doctype == "Work Order":
		managed = table.sales_order.isnotnull() & (table.sales_order != "")
		if meta.has_field(MANAGED):
			managed |= table[MANAGED] == 1
		rows = rows.where(managed)
	if doctype == "Material Request":
		shortage = (table.docstatus < 0)
		if meta.has_field(SUPPLY_DEMAND):
			shortage |= table[SUPPLY_DEMAND].isnotnull() & (table[SUPPLY_DEMAND] != "")
		if meta.has_field("custom_production_shortage_request"):
			shortage |= table.custom_production_shortage_request == 1
		rows = rows.where(shortage)
	if stage in ("sales_exception", "production_exception"):
		if not frappe.db.table_exists("AKI Supply Demand"):
			return None
		rows = rows.where(_review_needed(doctype))
	if stage == "production_batch":
		entry = frappe.qb.DocType("Stock Entry")
		rows = rows.where(~ExistsCriterion(frappe.qb.from_(entry).select(entry.name).where(
			(entry.work_order == table.name) & (entry.docstatus == 0) & entry.purpose.isin(PRODUCTION_PURPOSES)
		)))
		if frappe.db.table_exists("AKI Supply Demand"):
			rows = rows.where(~_awaiting_material(table))
	if stage == "await_material" and doctype == "Work Order":
		if not frappe.db.table_exists("AKI Supply Demand"):
			return None
		rows = rows.where(_awaiting_material(table))
	if stage in ("await_inspection_draft", "await_receipt_draft", "await_release_draft"):
		if stage == "await_inspection_draft":
			if not (frappe.has_permission("Warehouse", "read") and frappe.has_permission("Quality Inspection", "create")):
				return None
		elif not meta.has_field(ISSUE):
			return None
		rows = rows.where(_awaiting_draft(stage, doctype, table))
	return rows.select(ValueWrapper(doctype).as_("doctype"), ValueWrapper(stage).as_("stage"))


def _candidates(company, role, view, query, page):
	queries = [
		rows for stage, doctype, filters in _sources(role, view)
		if (rows := _candidate_query(stage, doctype, filters, company, query)) is not None
	]
	if not queries:
		return []
	result = queries[0]
	for rows in queries[1:]:
		result = result.union_all(rows)
	return (frappe.qb.from_(result).select("name", "doctype", "stage")
		.orderby("modified", order=frappe.qb.desc).orderby("doctype", "name")
		.offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE + 1).run(as_dict=True))


def _batch_step(work):
	finished = flt(work.produced_qty) + flt(work.process_loss_qty)
	remaining = flt(work.qty) - finished
	if work.docstatus != 1 or work.status not in ACTIVE_WORK or remaining <= 0:
		return None, 0
	if work.track_semi_finished_goods or (work.operations and work.transfer_material_against == "Job Card"):
		return None, 0
	transferred = flt(work.material_transferred_for_manufacturing)
	ready = remaining if work.skip_transfer else min(remaining, transferred - finished)
	if ready > quality_release.EPSILON:
		return MAKE, ready
	return TRANSFER, max(flt(work.qty) - transferred, 0)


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
	if doc.doctype == receiving.NOTICE and doc.docstatus == 0 and doc.get(receiving.GENERATED):
		return [dict(item_code=row.item_code, qty=row.get(receiving.PENDING_QTY), uom=row.uom)
			for row in doc.items[:4]]
	return [dict(item_code=row.item_code, qty=row.get("qty", default=row.get("received_qty")), uom=row.get("uom"))
		for row in (doc.get("items") or [])[:4]]


def _task(candidate, company, view):
	doc = frappe.get_doc(candidate.doctype, candidate.name)
	if doc.company != company or not doc.has_permission("read"):
		return None
	stage = candidate.stage
	status = doc.get("custom_aki_dispatch_status") or doc.get("status")
	task = dict(doctype=doc.doctype, name=doc.name, stage=stage, status=status,
		action="open", issue=None)
	if doc.docstatus == 0 and stage != "inspect" and view == "actionable" and not doc.has_permission("submit"):
		return None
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
	elif stage in ("retry", "await_receipt_draft", "await_release_draft"):
		info = receiving.get_next_step(doc.doctype, doc.name)
		if not info or (stage != "retry" and (info["issue"] or info["drafts"])):
			return None
		if stage == "retry":
			task["issue"] = _("Open the source document for the draft preparation error.")
			task["action"] = "retry" if info["can_retry"] else "open"
	elif stage == "review_release":
		inspection = frappe.get_doc("Quality Inspection", doc.get(RELEASE_SOURCE))
		if inspection.docstatus != 1 or not inspection.has_permission("read"):
			return None
	elif stage == "production_batch":
		purpose, maximum = _batch_step(doc)
		if purpose and maximum > 0 and frappe.has_permission("Stock Entry", "create"):
			task.update(action="production_batch", purpose=purpose, max_qty=maximum, version=cstr(doc.modified))
	task["items"] = _item_preview(doc)
	return task


@frappe.whitelist(methods=["GET"])
def get_fulfilment_tasks(
	company: str | None = None, role: str | None = None, view: str = "actionable",
	query: str = "", page: int = 1,
):
	roles = available_roles()
	if not roles or (role and role not in roles):
		frappe.throw(_("You do not have access to this fulfilment role."), frappe.PermissionError)
	if view not in ("actionable", "waiting", "blocked") or not 1 <= page <= 1000 or len(query) > 100:
		frappe.throw(_("Invalid fulfilment task filters."))
	if company is None:
		company = _default_company()
	role = role or roles[0]
	result = dict(company=company, role=role, roles=roles, tasks=[], next_page=None)
	if company:
		_check_company(company)
		rows = _candidates(company, role, view, query.strip(), page)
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
	_check_company(work.company)
	frappe.has_permission("Stock Entry", "create", throw=True)
	if supply_setup.enabled(work.company):
		lock_company(work.company)
	work = frappe.get_doc("Work Order", work_order, for_update=True)
	work.check_permission("read")
	existing = frappe.db.get_values("Stock Entry", {
		"work_order": work.name, "company": work.company, "purpose": purpose, "docstatus": 0,
	}, "name", pluck=True, limit=2, for_update=True)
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
	values = auto_draft_origin.make_work_order_stock_entry(work.name, purpose, qty)
	entry = frappe.get_doc(values)
	if not entry.stock_entry_type:
		reason = "生产入库" if purpose == MAKE else "生产领料"
		configured = STOCK_ENTRY_REASON_MAP[reason]["stock_entry_type"]
		entry.stock_entry_type = frappe.db.get_value("Stock Entry Type", {
			"name": ["in", [configured, purpose]], "purpose": purpose,
		}, "name", order_by="is_standard desc, name asc")
		if not entry.stock_entry_type:
			frappe.throw(_("Configure a Stock Entry Type for {0} first.").format(_(purpose)))
	for warehouse in {row.get(field) for row in entry.items for field in ("s_warehouse", "t_warehouse")} - {None, ""}:
		quality_release.warehouse_allowed(warehouse, work.company)
	entry.insert()
	return entry.name
