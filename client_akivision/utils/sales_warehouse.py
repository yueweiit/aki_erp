"""Defer warehouse selection on AKI orders until the warehouse team takes the delivery."""

from contextlib import contextmanager, nullcontext
from copy import deepcopy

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
_LOCKED_DRAFT_SOURCE = object()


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


def _system_delivery_draft(doc):
	return (
		doc.get("doctype") == "Delivery Note" and cint(doc.get("docstatus")) == 0
		and doc.get("custom_auto_fulfilment") and doc.get(SOURCE) and not cint(doc.get("is_return"))
	)


def awaiting_draft(doc):
	return _system_delivery_draft(doc) and doc.get(STATUS) == AWAITING


def _manual_delivery_draft(doc):
	return _system_delivery_draft(doc) and not doc.get(STATUS)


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
	if creating_draft(doc) or refreshing_draft(doc):
		return True
	if hasattr(doc, "get_doc_before_save") and (previous := doc.get_doc_before_save()):
		return previous.get(STATUS) == AWAITING
	return frappe.db.get_value("Delivery Note", doc.get("name"), STATUS) == AWAITING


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

	def set_missing_lead_customer_details(self, for_validate=False):
		previous = self.get_doc_before_save() if for_validate else None
		if previous and (awaiting_draft(self) or _manual_delivery_draft(previous)):
			party_fields = (SOURCE, "company", "customer", "customer_address", "shipping_address_name", "company_address")
			if (
				not any(self.has_value_changed(field) for field in party_fields)
				and (not self.set_posting_time or not self.has_value_changed("posting_date"))
				and can_handle_draft(previous, include_confirmed=True)
			):
				# Warehouse operations reuse the party details already mapped to this draft.
				# The operator needs access to this draft and the chosen warehouses.
				return
		return super().set_missing_lead_customer_details(for_validate=for_validate)

	def _get_customer_party_details(self, customer, **options):
		get_details = super()._get_customer_party_details
		if not self.flags.aki_reuse_mapped_party_details or not (self.is_new() and creating_draft(self)):
			return get_details(customer, **options)

		key = (frappe.session.user, customer, options)
		if (cached := self.flags.aki_mapped_party_details) and cached[0] == key:
			return deepcopy(cached[1])
		details = get_details(customer, **options)
		self.flags.aki_mapped_party_details = (key, deepcopy(details))
		return details

	def check_if_latest(self):
		# Confirmation and workers always take the order lock before the delivery lock.
		if not self.is_new():
			self.flags.pop("aki_locked_draft_source", None)
			if self.get(SOURCE) and configured():
				order = frappe.db.get_value("Sales Order", self.get(SOURCE), ["company", PENDING, CONFIRMED_ON])
				if order and (order[1] or order[2]):
					source = _lock_order(self.get(SOURCE), order[0])
					self.flags.aki_locked_draft_source = (_LOCKED_DRAFT_SOURCE, source)
		if (
			self.docstatus == 0
			and getattr(self, "_action", None) != "discard"
			and not awaiting_draft(self)
			and configured()
		):
			# A draft can link an order through its items without a system source.
			# Take those source locks before the delivery lock or naming series.
			orders = sorted({row.against_sales_order for row in self.items if row.against_sales_order})
			if orders:
				frappe.db.get_values(
					"Sales Order", {"name": ["in", orders], "company": self.company}, "name",
					order_by="name", for_update=True,
				)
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
	if doc.flags.ignore_validate:
		# Native bulk mapping skips the regular validate hook.
		guard_fulfilment(doc)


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
		validate_source_warehouses(warehouses, doc.company)
		mark_pending(doc)


def mark_pending(doc):
	if any(not row.warehouse for row in outstanding(doc)):
		doc.set(PENDING, 1)
		doc.reserve_stock = 0
		# The native submitted-item editor can cancel and recreate existing reservations.
		for row in doc.items:
			row.reserve_stock = 0


class SalesSubmitNeedsCompanyLock(frappe.QueryDeadlockError):
	"""Retry an ineligible sales submit with the normal lock order."""


def unassigned_submit_shape(doc):
	if (
		not regular_order(doc) or doc.get(CONFIRMED_ON)
		or any(doc.get(field) for field in (
			"set_warehouse", "packed_items", "project", "coupon_code", "custom_aki_fulfilment_paused",
		))
		or not doc.items
	):
		return False
	return all(
		physical_item(row) and flt(row.qty) > 0
		and not any(row.get(field) for field in (
			"warehouse", "stock_reserved_qty", "delivered_qty", "prevdoc_docname", "blanket_order",
			"project", "serial_and_batch_bundle",
		))
		for row in doc.items
	)


def can_submit_unassigned(doc):
	"""Identify a saved draft that can submit without shared stock or credit work."""
	from erpnext.selling.doctype.customer.customer import get_credit_limit

	if not unassigned_submit_shape(doc):
		return False
	stored = frappe.db.get_value("Sales Order", doc.name, ("company", "customer", "docstatus"))
	if stored != (doc.company, doc.customer, 0):
		return False
	# Outstanding orders enter ERPNext's credit checks. Keep them on the
	# existing company path whenever a customer, group or company limit applies.
	if get_credit_limit(doc.customer, doc.company) > 0:
		return False
	return not frappe.db.exists(
		"Stock Reservation Entry", {"voucher_type": "Sales Order", "voucher_no": doc.name, "docstatus": 1},
	)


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


def warehouse_task_companies(user=None, *, company=None):
	user = user or frappe.session.user
	if not has_warehouse_role(user) or not frappe.has_permission("Warehouse", "read", user=user):
		return set()
	companies = _warehouse_companies(user)
	if company:
		companies = companies & {company}
	return {name for name in companies if _eligible_warehouses(name, user)}


def active_draft_source(delivery, *, confirmed=False):
	order = frappe.qb.DocType("Sales Order").as_("warehouse_order")
	warehouse_state = (Coalesce(order[PENDING], 0) == 0) & order[CONFIRMED_ON].notnull() & (
		order.customer == delivery.customer
	) if confirmed else (order[PENDING] == 1)
	return ExistsCriterion(frappe.qb.from_(order).select(order.name).where(
		(order.name == delivery[SOURCE]) & (order.company == delivery.company)
		& (order.docstatus == 1) & warehouse_state & order.status.notin(INACTIVE)
		& (Coalesce(order.custom_aki_fulfilment_paused, 0) == 0)
	))


def draft_scope(alias, user, *, company=None, include_confirmed=False):
	"""Only open, system-created drafts in the operator's company and warehouse scope."""
	if not configured():
		return "1=0"
	companies = warehouse_task_companies(user, company=company)
	if not companies:
		return "1=0"
	warehouses = set().union(*(_eligible_warehouses(company, user) for company in companies))
	company_sql = ", ".join(map(frappe.db.escape, sorted(companies)))
	warehouse_sql = ", ".join(map(frappe.db.escape, sorted(warehouses)))
	delivery = frappe.qb.DocType("Delivery Note")
	if alias != "`tabDelivery Note`":
		delivery = delivery.as_(alias)
	active_source = active_draft_source(delivery).get_sql(quote_char="`", with_namespace=True, subquery=True)
	state = f"{alias}.{STATUS}='Awaiting Warehouse' AND {active_source}"
	if include_confirmed:
		confirmed_source = active_draft_source(delivery, confirmed=True).get_sql(
			quote_char="`", with_namespace=True, subquery=True,
		)
		state = f"""({state}) OR (
			COALESCE({alias}.{STATUS},'')='' AND {confirmed_source}
			AND EXISTS (SELECT 1 FROM `tabDelivery Note Item` l WHERE l.parent={alias}.name)
			AND NOT EXISTS (SELECT 1 FROM `tabDelivery Note Item` l
				LEFT JOIN `tabSales Order Item` approved ON approved.name=l.so_detail
					AND approved.parent={alias}.{SOURCE} AND approved.parent=l.against_sales_order
					AND approved.item_code=l.item_code AND approved.warehouse=l.warehouse
				WHERE l.parent={alias}.name AND (approved.name IS NULL OR COALESCE(l.warehouse,'')=''))
		)"""
	return f"""({alias}.docstatus=0 AND {alias}.is_return=0 AND {alias}.custom_auto_fulfilment=1
		AND {alias}.company IN ({company_sql}) AND ({state})
		AND NOT EXISTS (SELECT 1 FROM `tabDelivery Note Item` line
			WHERE line.parent={alias}.name AND COALESCE(line.warehouse,'')!=''
			AND line.warehouse NOT IN ({warehouse_sql})))"""


def can_handle_draft(doc, user=None, *, include_confirmed=False):
	user = user or frappe.session.user
	if not (awaiting_draft(doc) or (include_confirmed and _manual_delivery_draft(doc))):
		return False
	scope = draft_scope("dn", user, company=doc.company, include_confirmed=include_confirmed)
	if scope == "1=0":
		return False
	return bool(frappe.db.sql(
		f"SELECT 1 FROM `tabDelivery Note` dn WHERE dn.name=%s AND {scope}",
		doc.name,
	))


def _lock_order(name, company):
	from client_akivision.utils.supply_stock import lock_company

	lock_company(company)
	return frappe.get_doc("Sales Order", name, for_update=True)


def validate_source_warehouse(warehouse, company, *, excluded=None):
	warehouse_allowed(warehouse, company, "Available")
	if excluded is None:
		excluded = excluded_warehouses(company)
	if (frappe.get_cached_value("Warehouse", warehouse, "warehouse_type") == "Transit"
		or warehouse in excluded):
		frappe.throw(_("Select an available source warehouse for sales deliveries."))


def validate_source_warehouses(warehouses, company):
	names = sorted({name for name in warehouses if name})
	if names:
		excluded = excluded_warehouses(company)
		for name in names:
			validate_source_warehouse(name, company, excluded=excluded)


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


def take_locked_draft_source(doc):
	locked = doc.flags.pop("aki_locked_draft_source", None)
	if isinstance(locked, tuple) and len(locked) == 2 and locked[0] is _LOCKED_DRAFT_SOURCE:
		order = locked[1]
		if order.name == doc.get(SOURCE) and order.company == doc.company:
			return order


def validate_draft(doc, method=None):
	locked_order = take_locked_draft_source(doc)
	old = doc.get_doc_before_save()
	if old and _manual_delivery_draft(old) and can_handle_draft(old, include_confirmed=True):
		_validate_manual_delivery(doc, old, locked_order)
		return
	if not awaiting_draft(doc):
		if old and awaiting_draft(old):
			frappe.throw(_("Confirm the source warehouse before submitting this delivery note."))
		return
	order = locked_order or frappe.get_doc("Sales Order", doc.get(SOURCE))
	if not order.get(PENDING) or not active_order(order) or order.company != doc.company or order.customer != doc.customer:
		frappe.throw(_("The sales order is no longer waiting for warehouse confirmation."))
	if not creating_draft(doc) and not (
		old and old.get(SOURCE) == doc.get(SOURCE)
		and (refreshing_draft(doc) or can_handle_draft(old))
	):
		frappe.throw(_("Only an authorized warehouse operator can edit this delivery draft."), frappe.PermissionError)
	choices = _draft_rows(doc, order)
	validate_source_warehouses(choices.values(), doc.company)


def _validate_manual_delivery(doc, previous, order):
	if (
		not order or not order.get(CONFIRMED_ON) or order.get(PENDING) or not active_order(order)
		or doc.get(SOURCE) != previous.get(SOURCE) or doc.customer != order.customer
		or not doc.get("custom_auto_fulfilment") or cint(doc.get("is_return")) or doc.get(STATUS)
	):
		frappe.throw(_("Confirm the source warehouse on the delivery note first."))
	approved = {row.name: (row.item_code, row.warehouse) for row in order.items if row.warehouse}
	if any(row.against_sales_order != order.name or approved.get(row.so_detail) != (row.item_code, row.warehouse)
		for row in doc.items):
		frappe.throw(_("Use the source warehouse confirmed for this sales order line."))
	validate_source_warehouses((row.warehouse for row in doc.items), doc.company)


def first_draft_candidate(order):
	return bool(
		order and order.get(PENDING) and not order.get(CONFIRMED_ON) and not order.get("set_warehouse")
		and active_order(order) and regular_order(order, doctype="Sales Order")
	)


def try_first_draft(name, snapshot, durable_job):
	"""Try preparing an unassigned draft independently of company planning."""
	from client_akivision.utils import automatic_delivery
	from client_akivision.utils.submit_retry import RETRY_DELAYS, _restart_read_transaction, run_job

	attempts_left = len(RETRY_DELAYS)

	def prepare():
		nonlocal attempts_left
		parallel = attempts_left > 0
		attempts_left -= 1
		if not frappe.db.sql("SELECT name FROM `tabAKI Fulfilment Job` WHERE name=%s FOR UPDATE", durable_job):
			return {"skipped": True}
		if not parallel:
			return
		try:
			return _prepare_first_draft(name, snapshot)
		except automatic_delivery.SalesSourceSnapshotChanged:
			attempts_left = 0
			raise

	# Reserve the last attempt for the company-first flow when the source changes
	# or contention persists. Reacquire the intent before handing off.
	_restart_read_transaction()
	return run_job(prepare)


def _prepare_first_draft(name, snapshot):
	from client_akivision.utils import automatic_delivery
	from client_akivision.utils.auto_draft_read import notify_follow_up

	if not frappe.db.sql("SELECT name FROM `tabSales Order` WHERE name=%s FOR UPDATE", name):
		raise automatic_delivery.SalesSourceSnapshotChanged(name)
	automatic = automatic_delivery.enabled(snapshot.company)
	actor = automatic_delivery.service_user(snapshot.company) if automatic else nullcontext()
	with actor:
		order = frappe.get_doc("Sales Order", name, for_update=True)
		automatic_delivery._check_delivery_order_snapshot(snapshot, order)
		if (
			order.company != snapshot.company or not first_draft_candidate(order) or order.get("packed_items")
			or any(row.warehouse or flt(row.stock_reserved_qty) > 0 or flt(row.delivered_qty) > 0
				for row in order.items)
		):
			raise automatic_delivery.SalesSourceSnapshotChanged(name)
		automatic_delivery._check_delivery_item_snapshot(order)
		if frappe.db.sql(
			"""SELECT name FROM `tabStock Reservation Entry` WHERE voucher_type='Sales Order' AND voucher_no=%s
			AND docstatus=1 AND reserved_qty>delivered_qty LIMIT 1""", name,
		):
			raise automatic_delivery.SalesSourceSnapshotChanged(name)
		if automatic:
			frappe.has_permission("Delivery Note", "create", throw=True)
		else:
			order.check_permission("read")
		with draft_source_reader(order):
			draft = prepare_draft(order, first_only=True)
	notify_follow_up("Sales Order", name)
	return {"draft": draft, "delivery_note": None, "work_orders": [], "issues": []}


def prepare_draft(order, *, first_only=False):
	"""Create one native Delivery Note while the caller holds the order lock."""
	from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note_from_order

	from client_akivision.utils import automatic_delivery, sales_order_auto_fulfilment

	rows = {row.name: row for row in outstanding(order)}
	if not rows:
		return None
	existing = None
	saved = {}
	# Draft writers take the same source lock before saving their order links.
	if open_drafts := automatic_delivery.drafts(order, lock=not first_only):
		if first_only:
			raise automatic_delivery.SalesSourceSnapshotChanged(order.name)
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
	target.flags.aki_locked_draft_source = (_LOCKED_DRAFT_SOURCE, order)
	target.flags.aki_reuse_mapped_party_details = first_only
	# This submitted order is already authorized. The worker creates a linked draft
	# even when the approver's Sales Order role cannot create Delivery Notes.
	target.flags.ignore_permissions = True
	target.set_warehouse = None
	draft = make_delivery_note_from_order(order, target_doc=target, kwargs={"filtered_children": set(rows)})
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
	try:
		draft.insert()
	finally:
		draft.flags.pop("aki_reuse_mapped_party_details", None)
		draft.flags.pop("aki_mapped_party_details", None)
	automatic_delivery.todo(draft, AWAITING)
	return draft.name


@frappe.whitelist(methods=["POST"])
def confirm_delivery_warehouse(delivery_note: str, modified: str):
	from client_akivision.utils.submit_retry import _retry

	# A concurrent confirmation can commit while this request waits for the
	# source lock. Use a fresh snapshot so the second request can return the
	# existing result without registering another dispatch.
	return _retry(_confirm_delivery_warehouse, delivery_note, modified)


def _confirm_delivery_warehouse(delivery_note, modified):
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
	validate_source_warehouses(choices.values(), doc.company)
	changed_rows = [row for row in order.items if row.name in choices and row.warehouse != choices[row.name]]
	previous_bins = sorted({(row.item_code, row.warehouse) for row in changed_rows if row.warehouse})
	changes = {row.name: {"warehouse": choices[row.name]} for row in changed_rows}
	if changes:
		frappe.db.bulk_update("Sales Order Item", changes)
		for row in changed_rows:
			row.warehouse = choices[row.name]
	queued = automatic_delivery.enabled(order.company)
	confirmed = {PENDING: 0, CONFIRMED_BY: frappe.session.user, CONFIRMED_ON: now_datetime()}
	frappe.db.set_value("Sales Order", order.name, confirmed)
	order.update(confirmed)
	frappe.db.set_value("Delivery Note", doc.name, STATUS, "Awaiting Stock" if queued else "")
	frappe.db.set_value("ToDo", {"reference_type": "Delivery Note", "reference_name": doc.name,
		"custom_aki_warehouse_task": 1, "status": "Open"}, "status", "Closed")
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
	# A draft save may have waited for an order update. Validate against the
	# current rows under the source locks instead of the earlier save snapshot.
	lock_sources = doc.doctype == "Delivery Note" and doc.docstatus == 0
	sources = frappe.db.get_values(
		"Sales Order", {"name": ["in", orders]}, ["name", PENDING, CONFIRMED_ON],
		as_dict=True, order_by="name", for_update=lock_sources,
	)
	if any(order.get(PENDING) for order in sources):
		frappe.throw(_("Confirm the source warehouse on the delivery note first."))
	confirmed = {order.name for order in sources if order.get(CONFIRMED_ON)}
	locations = [(name, line, warehouse) for name, line, warehouse in links if name in confirmed and line and warehouse]
	if locations:
		rows = frappe.db.get_values(
			"Sales Order Item", {"name": ["in", sorted({line for _, line, _ in locations})]},
			["name", "parent", "warehouse"], as_dict=True, order_by="name", for_update=lock_sources,
		)
		chosen = {(row.parent, row.name): row.warehouse for row in rows}
		if any(warehouse != chosen.get((name, line)) for name, line, warehouse in locations):
			frappe.throw(_("Use the source warehouse confirmed for this sales order line."))
