"""Defer warehouse selection on AKI orders until the warehouse team takes the delivery."""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.query_builder.functions import Coalesce
from frappe.utils import cint, escape_html, flt, get_datetime, now_datetime
from pypika.terms import ExistsCriterion

from client_akivision.utils.quality_release import warehouse_allowed
from client_akivision.utils.sample_loan_settings import reserved_warehouses

AWAITING = "Awaiting Warehouse"
STATUS = "custom_aki_dispatch_status"
SOURCE = "custom_auto_fulfilment_sales_order"
PENDING = "custom_aki_awaiting_warehouse"
CONFIRMED_BY = "custom_aki_warehouse_confirmed_by"
CONFIRMED_ON = "custom_aki_warehouse_confirmed_on"
INACTIVE = ("Closed", "On Hold", "Cancelled", "Completed")
WAREHOUSE_ROLES = {"Stock Manager", "Stock User"}
ORDER_SCOPE_FIELDS = ("order_type", "is_subcontracted", "is_internal_customer", "skip_delivery_note",
	"inter_company_order_reference")
SOURCE_WAREHOUSE_FIELDS = ("name", "disabled", "is_group", "warehouse_type", "custom_aki_stock_state")


def configured():
	return frappe.get_meta("Sales Order").has_field(PENDING)


def regular_order(doc, *, doctype=None):
	return (
		(doctype or doc.get("doctype")) == "Sales Order"
		and configured()
		and (doc.get("order_type") or "Sales") == "Sales"
		and not (
			cint(doc.get("is_subcontracted"))
			or cint(doc.get("is_internal_customer"))
			or cint(doc.get("skip_delivery_note"))
			or doc.get("inter_company_order_reference")
		)
	)


def uses_warehouse_workflow(order_name):
	if not configured():
		return False
	order = frappe.db.get_value("Sales Order", order_name, ORDER_SCOPE_FIELDS, as_dict=True)
	return bool(order and regular_order(order, doctype="Sales Order"))


def physical_item(row, *, item_code=None, stock_item=None):
	code = item_code or row.get("item_code")
	if not code or cint(row.get("delivered_by_supplier")):
		return False
	if stock_item is None:
		stock_item = frappe.get_cached_value("Item", code, "is_stock_item")
	return bool(stock_item)


def outstanding(order):
	return [
		row for row in order.items
		if flt(row.qty) > flt(row.delivered_qty) and physical_item(row)
	]


def active_order(doc):
	return (
		doc.docstatus == 1 and doc.status not in INACTIVE and not doc.get("custom_aki_fulfilment_paused")
	)


def awaiting_draft(doc):
	return (
		doc.get("doctype") == "Delivery Note" and cint(doc.get("docstatus")) == 0
		and doc.get(STATUS) == AWAITING and doc.get("custom_auto_fulfilment")
		and doc.get(SOURCE) and not cint(doc.get("is_return"))
	)


def creating_draft(doc):
	return awaiting_draft(doc) and getattr(doc, "flags", {}).get("aki_create_warehouse_draft")


def refreshing_draft(doc):
	return awaiting_draft(doc) and getattr(doc, "flags", {}).get("aki_refresh_warehouse_draft")


def defer_warehouse(doc, row):
	"""ERPNext calls this for both item defaults and the missing-warehouse check."""
	if doc.get("doctype") == "Sales Order":
		if not regular_order(doc):
			return False
		if row.get("child_docname") and isinstance(doc.get("items"), list):
			source = next((r for r in doc.get("items") if r.get("name") == row.get("child_docname")), None)
			if source and cint(source.get("delivered_by_supplier")):
				return False
		return physical_item(row)
	if not awaiting_draft(doc):
		return False
	return (creating_draft(doc) or refreshing_draft(doc)
		or frappe.db.get_value("Delivery Note", doc.get("name"), STATUS) == AWAITING)


class SalesOrderWarehouseMixin:
	def _set_defaults(self):
		if not regular_order(self):
			return super()._set_defaults()
		header = self.set_warehouse
		warehouses = [(row, row.warehouse) for row in self.items if physical_item(row)]
		super()._set_defaults()
		self.set_warehouse = header
		for row, warehouse in warehouses:
			row.warehouse = warehouse

	def has_unreserved_stock(self):
		return not self.get(PENDING) and super().has_unreserved_stock()


class DeliveryWarehouseMixin:
	def _set_defaults(self):
		if not awaiting_draft(self):
			return super()._set_defaults()
		header = self.set_warehouse
		warehouses = [(row, row.warehouse) for row in self.items]
		super()._set_defaults()
		self.set_warehouse = header
		for row, warehouse in warehouses:
			row.warehouse = warehouse

	def check_if_latest(self):
		# Confirmation and workers always take the order lock before the delivery lock.
		if not self.is_new() and self.get(SOURCE) and configured():
			order = frappe.db.get_value("Sales Order", self.get(SOURCE), ["company", PENDING, CONFIRMED_ON])
			if order and (order[1] or order[2]):
				_lock_order(self.get(SOURCE), order[0])
		return super().check_if_latest()


def before_validate_order(doc, method=None):
	if regular_order(doc) and doc.set_warehouse:
		for row in doc.items:
			if not row.warehouse and physical_item(row):
				row.warehouse = doc.set_warehouse


def before_validate_delivery(doc, method=None):
	if awaiting_draft(doc) and doc.set_warehouse:
		for row in doc.items:
			if not row.warehouse:
				row.warehouse = doc.set_warehouse


def protect_order(doc, method=None):
	if not configured():
		return
	old = doc.get_doc_before_save()
	if any((doc.get(key) or None) != ((old.get(key) or None) if old else None)
		for key in (PENDING, CONFIRMED_BY, CONFIRMED_ON)):
		frappe.throw(_("Use the delivery note to confirm the source warehouse."))


def stamp_order(doc, method=None):
	if regular_order(doc):
		warehouses = {row.warehouse for row in doc.items if row.warehouse and physical_item(row)}
		if doc.set_warehouse:
			warehouses.add(doc.set_warehouse)
		for warehouse in sorted(warehouses):
			validate_source_warehouse(warehouse, doc.company)
		mark_pending(doc)


def mark_pending(doc):
	if any(not row.warehouse for row in outstanding(doc)):
		doc.set(PENDING, 1)
		doc.reserve_stock = 0
		# The native submitted-item editor can cancel and recreate existing reservations.
		for row in doc.items:
			row.reserve_stock = 0


def lock_item_update(doc, method=None):
	if doc.docstatus != 1 or not regular_order(doc):
		return
	from client_akivision.utils.supply_stock import lock_company

	lock_company(doc.company)
	doc.flags.for_update = True
	doc.reload()
	doc.check_permission("write")


def update_order(doc, method=None):
	protect_order(doc)
	if regular_order(doc):
		mark_pending(doc)


def refresh_pending_draft(doc, method=None):
	if doc.get(PENDING) and active_order(doc):
		from client_akivision.utils.sales_order_auto_fulfilment import enqueue_on_submit

		enqueue_on_submit(doc)


def has_warehouse_role(user=None):
	user = user or frappe.session.user
	roles = set(frappe.get_roles(user))
	return "Stock Manager" in roles or ("Stock User" in roles and "AKI Warehouse Operator" in roles)


def excluded_warehouses(company):
	excluded = reserved_warehouses(company)
	sample_retention = frappe.db.get_single_value("Stock Settings", "sample_retention_warehouse")
	return excluded | ({sample_retention} if sample_retention else set())


def is_source_warehouse(warehouse, excluded):
	return (
		not warehouse.get("disabled") and not warehouse.get("is_group")
		and warehouse.get("warehouse_type") != "Transit"
		and (warehouse.get("custom_aki_stock_state") or "Available") == "Available"
		and warehouse.get("name") not in excluded
	)


def valid_source_warehouses(company, names):
	names = sorted(set(names) - {None, ""})
	if not names:
		return set()
	excluded = excluded_warehouses(company)
	return {
		row.name for row in frappe.get_all("Warehouse", filters={"company": company, "name": ["in", names]},
			fields=SOURCE_WAREHOUSE_FIELDS)
		if is_source_warehouse(row, excluded)
	}


def _eligible_warehouses(company, user):
	cache = frappe.flags.setdefault("aki_sales_source_warehouses", {})
	key = (company, user)
	if key in cache:
		return cache[key]
	excluded = excluded_warehouses(company)
	cache[key] = {
		row.name for row in frappe.get_list(
			"Warehouse", filters={"company": company, "disabled": 0, "is_group": 0},
			fields=SOURCE_WAREHOUSE_FIELDS, limit_page_length=0, user=user,
		) if is_source_warehouse(row, excluded)
	}
	return cache[key]


@contextmanager
def draft_source_reader(order):
	"""Allow only the configured worker to read the locked order for draft mapping."""
	from client_akivision.utils.job_scope import companies

	user = frappe.session.user
	previous = frappe.flags.aki_warehouse_draft_source
	if (frappe.flags.aki_fulfilment_running and active_order(order) and order.get(PENDING)
		and regular_order(order) and not order.has_permission("read")
		and user == frappe.get_cached_value("Company", order.company, "custom_aki_fulfilment_user")
		and all(order.company in companies(user, dt) for dt in ("Sales Order", "Delivery Note"))):
		eligible = _eligible_warehouses(order.company, user)
		fixed = valid_source_warehouses(order.company, (r.warehouse for r in outstanding(order)))
		if eligible and fixed <= eligible:
			frappe.flags.aki_warehouse_draft_source = (user, order.company, order.name)
	try:
		order.check_permission("read")
		yield
	finally:
		frappe.flags.aki_warehouse_draft_source = previous


def is_draft_source_reader(order, user):
	return (frappe.flags.aki_warehouse_draft_source == (user, order.company, order.name)
		and order.get(PENDING) and active_order(order))


def _warehouse_companies(user):
	from client_akivision.utils.job_scope import companies

	if user == "Administrator":
		return set(frappe.get_all("Company", pluck="name"))
	return companies(user, "Delivery Note")


def warehouse_task_companies(user=None):
	user = user or frappe.session.user
	if not has_warehouse_role(user) or not frappe.has_permission("Warehouse", "read", user=user):
		return set()
	return {company for company in _warehouse_companies(user) if _eligible_warehouses(company, user)}


def active_draft_source(delivery):
	order = frappe.qb.DocType("Sales Order").as_("warehouse_order")
	return ExistsCriterion(frappe.qb.from_(order).select(order.name).where(
		(order.name == delivery[SOURCE]) & (order.company == delivery.company)
		& (order.docstatus == 1) & (order[PENDING] == 1) & order.status.notin(INACTIVE)
		& (Coalesce(order.custom_aki_fulfilment_paused, 0) == 0)
	))


def draft_scope(alias, user):
	"""Only open, system-created drafts in the operator's company and warehouse scope."""
	if not configured():
		return "1=0"
	companies = warehouse_task_companies(user)
	if not companies:
		return "1=0"
	warehouses = set().union(*(_eligible_warehouses(company, user) for company in companies))
	company_sql = ", ".join(map(frappe.db.escape, sorted(companies)))
	warehouse_sql = ", ".join(map(frappe.db.escape, sorted(warehouses)))
	delivery = frappe.qb.DocType("Delivery Note")
	if alias != "`tabDelivery Note`":
		delivery = delivery.as_(alias)
	active_source = active_draft_source(delivery).get_sql(quote_char="`", with_namespace=True, subquery=True)
	return f"""({alias}.docstatus=0 AND {alias}.is_return=0 AND {alias}.custom_auto_fulfilment=1
		AND {alias}.{STATUS}='Awaiting Warehouse' AND {alias}.company IN ({company_sql})
		AND {active_source}
		AND NOT EXISTS (SELECT 1 FROM `tabDelivery Note Item` line
			WHERE line.parent={alias}.name AND COALESCE(line.warehouse,'')!=''
			AND line.warehouse NOT IN ({warehouse_sql})))"""


def can_handle_draft(doc, user=None):
	user = user or frappe.session.user
	if not awaiting_draft(doc) or not has_warehouse_role(user):
		return False
	return bool(frappe.db.sql(
		f"SELECT 1 FROM `tabDelivery Note` dn WHERE dn.name=%s AND {draft_scope('dn', user)}",
		doc.name,
	))


def _lock_order(name, company):
	from client_akivision.utils.supply_stock import lock_company

	lock_company(company)
	return frappe.get_doc("Sales Order", name, for_update=True)


def validate_source_warehouse(warehouse, company):
	warehouse_allowed(warehouse, company, "Available")
	if (frappe.get_cached_value("Warehouse", warehouse, "warehouse_type") == "Transit"
		or warehouse in excluded_warehouses(company)):
		frappe.throw(_("Select an available source warehouse for sales deliveries."))


def _matches_order_line(line, row, order_name):
	return (
		row and line.against_sales_order == order_name and line.item_code == row.item_code and line.uom == row.uom
		and flt(line.conversion_factor) == flt(row.conversion_factor)
		and flt(line.qty, line.precision("qty")) == flt(flt(row.qty) - flt(row.delivered_qty), line.precision("qty"))
	)


def _draft_rows(doc, order, *, complete=False):
	rows = {row.name: row for row in outstanding(order)}
	fixed_warehouses = valid_source_warehouses(order.company, (row.warehouse for row in rows.values()))
	choices = {}
	for line in doc.items:
		row = rows.get(line.so_detail)
		if line.so_detail in choices or not _matches_order_line(line, row, order.name):
			frappe.throw(_("The delivery draft no longer matches the outstanding sales order lines. Refresh the draft before confirming."))
		warehouse = line.warehouse or doc.set_warehouse
		if row.warehouse in fixed_warehouses and row.warehouse != warehouse:
			frappe.throw(_("Row {0}: keep the warehouse already specified on the sales order.").format(line.idx))
		if complete and not warehouse:
			frappe.throw(_("Row {0} ({1}): select a source warehouse.").format(line.idx, escape_html(line.item_code)))
		line.warehouse = warehouse
		choices[line.so_detail] = warehouse
	if not rows or set(choices) != set(rows):
		frappe.throw(_("The delivery draft no longer matches the outstanding sales order lines. Refresh the draft before confirming."))
	return choices


def validate_draft(doc, method=None):
	old = doc.get_doc_before_save()
	if not awaiting_draft(doc):
		if old and awaiting_draft(old):
			frappe.throw(_("Confirm the source warehouse before submitting this delivery note."))
		return
	order = frappe.get_doc("Sales Order", doc.get(SOURCE))
	if not order.get(PENDING) or not active_order(order) or order.company != doc.company or order.customer != doc.customer:
		frappe.throw(_("The sales order is no longer waiting for warehouse confirmation."))
	if not creating_draft(doc) and not (
		old and old.get(SOURCE) == doc.get(SOURCE)
		and (refreshing_draft(doc) or can_handle_draft(old))
	):
		frappe.throw(_("Only an authorized warehouse operator can edit this delivery draft."), frappe.PermissionError)
	choices = _draft_rows(doc, order)
	for warehouse in sorted({wh for wh in choices.values() if wh}):
		validate_source_warehouse(warehouse, doc.company)


def prepare_draft(order):
	"""Create one native Delivery Note while the caller holds the order lock."""
	from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

	from client_akivision.utils import automatic_delivery, sales_order_auto_fulfilment

	rows = {row.name: row for row in outstanding(order)}
	if not rows:
		return None
	existing = None
	saved = {}
	if open_drafts := automatic_delivery.drafts(order):
		if len(open_drafts) != 1:
			frappe.throw(_("Review existing delivery drafts before automatic fulfilment."))
		existing = frappe.get_doc("Delivery Note", open_drafts[0].name, for_update=True)
		if (not existing.get("custom_auto_fulfilment") or existing.get(SOURCE) != order.name
			or existing.get(STATUS) not in (None, "", AWAITING, "Awaiting Stock", "Blocked")
			or any(line.against_sales_order != order.name for line in existing.items)):
			frappe.throw(_("Review existing delivery drafts before automatic fulfilment."))
		if awaiting_draft(existing):
			saved = {row.so_detail: row.warehouse for row in existing.items}
	usable = valid_source_warehouses(order.company, [*(r.warehouse for r in rows.values()), *saved.values()])
	choices = {name: next((wh for wh in (row.warehouse, saved.get(name)) if wh in usable), None)
		for name, row in rows.items()}
	same_lines = existing and awaiting_draft(existing) and len(existing.items) == len(rows) and saved.keys() == rows.keys()
	if same_lines and all(
		_matches_order_line(line, rows.get(line.so_detail), order.name)
		and flt(line.rate) == flt(rows[line.so_detail].rate) and (line.warehouse or None) == choices[line.so_detail]
		for line in existing.items
	):
		automatic_delivery.todo(existing, AWAITING)
		return existing.name
	target = frappe.new_doc("Delivery Note")
	target.set(STATUS, AWAITING)
	target.set(SOURCE, order.name)
	target.custom_auto_fulfilment = 1
	target.flags.aki_create_warehouse_draft = True
	# This submitted order is already authorized. The worker creates a linked draft
	# even when the approver's Sales Order role cannot create Delivery Notes.
	target.flags.ignore_permissions = True
	target.set_warehouse = None
	draft = make_delivery_note(order.name, target_doc=target, kwargs={"filtered_children": list(rows)})
	sales_order_auto_fulfilment._set_auto_fulfilment_source(draft, order.name)
	for row in draft.items:
		row.warehouse = choices[row.so_detail]
	draft.set_warehouse = None
	if existing:
		# Keep the same draft and the operator's saved selections when the order changes.
		existing.flags.aki_refresh_warehouse_draft = True
		existing.set(STATUS, AWAITING)
		existing.set("items", [row.as_dict(no_default_fields=True) for row in draft.items])
		existing.set_warehouse = None
		automatic_delivery.set_delivery_discount(order, existing, draft)
		existing.save(ignore_permissions=True)
		automatic_delivery.todo(existing, AWAITING)
		return existing.name
	automatic_delivery.set_delivery_discount(order, draft, draft)
	draft.insert()
	automatic_delivery.todo(draft, AWAITING)
	return draft.name


@frappe.whitelist(methods=["POST"])
def confirm_delivery_warehouse(delivery_note: str, modified: str):
	from client_akivision.utils import automatic_delivery, auto_draft_read, sales_order_auto_fulfilment

	if not has_warehouse_role():
		frappe.throw(_("Only an authorized warehouse operator can confirm the source warehouse."), frappe.PermissionError)
	first = frappe.get_doc("Delivery Note", delivery_note)
	first.check_permission("read")
	if not first.get("custom_auto_fulfilment") or not first.get(SOURCE):
		frappe.throw(_("This delivery note is not waiting for warehouse confirmation."))
	order = _lock_order(first.get(SOURCE), first.company)
	doc = frappe.get_doc("Delivery Note", delivery_note, for_update=True)
	doc.check_permission("read")
	if order.get(CONFIRMED_ON) and not order.get(PENDING) and doc.get(SOURCE) == order.name:
		return {"confirmed": True, "already_confirmed": True}
	doc.check_permission("write")
	doc.check_permission("submit")
	if not can_handle_draft(doc) or doc.get(SOURCE) != order.name or doc.company != order.company:
		frappe.throw(_("Only an authorized warehouse operator can confirm the source warehouse."), frappe.PermissionError)
	if get_datetime(modified) != get_datetime(doc.modified):
		frappe.throw(_("The delivery draft has changed. Reload it and confirm again."), frappe.TimestampMismatchError)
	choices = _draft_rows(doc, order, complete=True)
	for warehouse in sorted(set(choices.values())):
		validate_source_warehouse(warehouse, doc.company)
	changed_rows = [row for row in order.items if row.name in choices and row.warehouse != choices[row.name]]
	previous_bins = sorted({(row.item_code, row.warehouse) for row in changed_rows if row.warehouse})
	changes = {row.name: {"warehouse": choices[row.name]} for row in changed_rows}
	if changes:
		frappe.db.bulk_update("Sales Order Item", changes)
	queued = automatic_delivery.enabled(order.company)
	frappe.db.set_value("Sales Order", order.name, {PENDING: 0, CONFIRMED_BY: frappe.session.user, CONFIRMED_ON: now_datetime()})
	frappe.db.set_value("Delivery Note", doc.name, STATUS, "Awaiting Stock" if queued else "")
	frappe.db.set_value("ToDo", {"reference_type": "Delivery Note", "reference_name": doc.name,
		"custom_aki_warehouse_task": 1, "status": "Open"}, "status", "Closed")
	order.reload()
	order.update_reserved_qty(so_item_rows=set(choices))
	if previous_bins:
		from erpnext.stock.stock_balance import get_reserved_qty_by_bin, update_bin_qty

		reserved = get_reserved_qty_by_bin(previous_bins)
		for item, warehouse in previous_bins:
			if frappe.db.exists("Bin", {"item_code": item, "warehouse": warehouse}):
				update_bin_qty(item, warehouse, {"reserved_qty": reserved.get((item, warehouse), 0)})
	doc.add_comment("Info", _("Source warehouse confirmed for sales order {0}.").format(escape_html(order.name)))
	auto_draft_read.notify_follow_up("Sales Order", order.name)
	if queued:
		sales_order_auto_fulfilment.enqueue_on_submit(order)
	return {"confirmed": True, "queued": queued}


def onload(doc, method=None):
	if not can_handle_draft(doc):
		return
	doc.set_onload("aki_can_confirm_warehouse", doc.has_permission("write") and doc.has_permission("submit"))
	eligible = _eligible_warehouses(doc.company, frappe.session.user)
	doc.set_onload("aki_source_warehouses", sorted(eligible))
	source_rows = {row.name: row for row in frappe.get_all(
		"Sales Order Item", filters={"parent": doc.get(SOURCE)},
		fields=["name", "warehouse", "quotation_item", "prevdoc_docname"],
	)}
	doc.set_onload("aki_fixed_warehouses", {
		name: row.warehouse for name, row in source_rows.items() if row.warehouse in eligible
	})
	from erpnext.stock.get_item_details import get_item_warehouse_

	# Use the native master defaults as suggestions without assigning them.
	missing = [row for row in doc.items if not row.warehouse]
	quote_items = {source.quotation_item for row in missing if (source := source_rows.get(row.so_detail))
		and source.quotation_item}
	quoted = {row.name: row for row in frappe.get_all(
		"Quotation Item", filters={"name": ["in", sorted(quote_items)]},
		fields=["name", "parent", "warehouse", "item_code"],
	)} if quote_items else {}
	quote_suggestions = {}
	for row in missing:
		source = source_rows.get(row.so_detail)
		quote = source and quoted.get(source.quotation_item)
		if (quote and quote.parent == source.prevdoc_docname and quote.item_code == row.item_code
			and quote.warehouse in eligible):
			quote_suggestions.setdefault(row.item_code, set()).add(quote.warehouse)
	suggestions = {}
	for item_code in sorted({row.item_code for row in missing}):
		if item_code in quote_suggestions:
			suggestions[item_code] = ", ".join(sorted(quote_suggestions[item_code]))
			continue
		item = frappe.get_cached_doc("Item", item_code)
		default = get_item_warehouse_({"doctype": "Quotation", "company": doc.company}, item, True)
		if not default:
			default = frappe.get_cached_value("Company", doc.company, "default_fg_warehouse")
		if default in eligible:
			suggestions[item_code] = default
	doc.set_onload("aki_warehouse_suggestions", suggestions)


def guard_fulfilment(doc, method=None):
	"""Keep alternate linked stock and supply entry points subject to the same decision."""
	if not configured() or cint(doc.get("is_return")):
		return
	links = []
	if doc.doctype in ("Delivery Note", "Sales Invoice"):
		if doc.doctype == "Sales Invoice" and not doc.get("update_stock"):
			return
		if doc.doctype == "Delivery Note" and awaiting_draft(doc):
			return
		links = [(row.against_sales_order if doc.doctype == "Delivery Note" else row.sales_order,
			row.so_detail, row.warehouse) for row in doc.items]
	elif doc.doctype == "Stock Reservation Entry" and doc.voucher_type == "Sales Order":
		links = [(doc.voucher_no, doc.voucher_detail_no, doc.warehouse)]
	elif doc.doctype == "Pick List":
		links = [(row.sales_order, row.sales_order_item, row.warehouse) for row in doc.locations]
	elif doc.doctype == "Work Order":
		links = [(doc.sales_order, doc.sales_order_item, None)]
	elif doc.doctype == "Material Request":
		links = [(row.sales_order, row.get("sales_order_item"), None) for row in doc.items]
	orders = sorted({name for name, _, _ in links if name})
	if not orders:
		return
	sources = frappe.get_all("Sales Order", filters={"name": ["in", orders]}, fields=["name", PENDING, CONFIRMED_ON])
	if any(order.get(PENDING) for order in sources):
		frappe.throw(_("Confirm the source warehouse on the delivery note first."))
	confirmed = {order.name for order in sources if order.get(CONFIRMED_ON)}
	locations = [(name, line, warehouse) for name, line, warehouse in links if name in confirmed and line and warehouse]
	if locations:
		rows = frappe.get_all("Sales Order Item", filters={"name": ["in", sorted({line for _, line, _ in locations})]},
			fields=["name", "parent", "warehouse"])
		chosen = {(row.parent, row.name): row.warehouse for row in rows}
		if any(warehouse != chosen.get((name, line)) for name, line, warehouse in locations):
			frappe.throw(_("Use the source warehouse confirmed for this sales order line."))
