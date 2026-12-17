"""Resolve a customer's PO number only in the context of an AKI work or purchase order."""

import frappe
from frappe import _
from frappe.core.doctype.user_permission.user_permission import get_user_permissions
from frappe.permissions import get_allowed_docs_for_doctype
from frappe.utils import cint, flt
from pypika.terms import ExistsCriterion

OPERATOR_ROLE = {"Work Order": "AKI Production Operator", "Purchase Order": "Purchase User"}
PAGE_SIZE = 20
REF_INPUT = "__aki_customer_order_input"
LINE_INPUT = "__aki_customer_order_line"
MANUAL = "custom_aki_manual_sales_link"
SOURCE_PAIRS = (
	("Material Request", "material_request", "items", "material_request_item"),
	("Production Plan", "production_plan", "sub_assembly_items", "production_plan_sub_assembly_item"),
	("Production Plan", "production_plan", "po_items", "production_plan_item"),
)


def ensure_schema():
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(
		{
			"Work Order": [
				{
					"fieldname": MANUAL,
					"label": "Sales Order Selected on Work Order",
					"fieldtype": "Check",
					"read_only": 1,
					"hidden": 1,
					"no_copy": 1,
					"print_hide": 1,
					"default": "0",
					"insert_after": "sales_order_item",
				}
			]
		}
	)


def _deny():
	frappe.throw(_("You cannot select a sales order for this document."), frappe.PermissionError)


def _check_context(doctype, company, docname=None):
	if doctype not in OPERATOR_ROLE or not company or frappe.session.user == "Guest":
		_deny()
	allowed = get_allowed_docs_for_doctype(get_user_permissions().get("Company", []), doctype)
	if (allowed and company not in allowed) or not frappe.has_permission("Company", "select", doc=company):
		_deny()
	if docname:
		doc = frappe.get_doc(doctype, docname)
		doc.check_permission("write")
		if doc.docstatus:
			_deny()
	elif not frappe.has_permission(doctype, "create"):
		_deny()


def _matches(doctype, company, number, production_item, *, by_name=False, selected=None, start=0):
	# The extra role grant is limited to an exact business number. Internal IDs
	# always use the user's native Sales Order select permission and row filters.
	operator = not by_name and OPERATOR_ROLE[doctype] in frappe.get_roles()
	if not operator and not frappe.has_permission("Sales Order", "select"):
		return []
	filters = {"company": company, "docstatus": 1, "name" if by_name else "po_no": number}
	if selected:
		filters["name"] = selected
	if doctype == "Work Order":
		if not production_item:
			frappe.throw(_("Select the finished item before choosing a sales order."))
		filters.update(status=["not in", ["Closed", "On Hold"]], skip_delivery_note=0)

	query = frappe.qb.get_query(
		"Sales Order",
		filters=filters,
		fields=["name", "po_no", "customer_name", "transaction_date"],
		ignore_permissions=operator,
		order_by="name asc",
		limit=PAGE_SIZE + 1,
		offset=start,
	)
	if doctype == "Work Order":
		so = frappe.qb.DocType("Sales Order")
		line = frappe.qb.DocType("Sales Order Item")
		query = query.where(so.name.isin(_production_lines(production_item).select(line.parent)))
	return query.run(as_dict=True)


def _production_lines(production_item):
	"""Use the actual Sales Order Item for both direct products and packed components."""
	line = frappe.qb.DocType("Sales Order Item")
	packed = frappe.qb.DocType("Packed Item")
	bundle = frappe.qb.DocType("Product Bundle Item")
	packages = (
		frappe.qb.from_(packed)
		.select(packed.name)
		.where(
			(packed.parent == line.parent)
			& (packed.parenttype == "Sales Order")
			& (packed.item_code == production_item)
			& (
				(packed.parent_detail_docname == line.name)
				| (
					(packed.parent_detail_docname.isnull() | (packed.parent_detail_docname == ""))
					& (packed.parent_item == line.item_code)
				)
			)
		)
	)
	bundles = frappe.qb.from_(bundle).select(bundle.parent).where(bundle.item_code == production_item)
	return frappe.qb.from_(line).where(
		(line.item_code == production_item) | ExistsCriterion(packages) | line.item_code.isin(bundles)
	)


def _line_options(order, item_code, selected=None, start=0, limit=PAGE_SIZE + 1):
	line = frappe.qb.DocType("Sales Order Item")
	query = (
		_production_lines(item_code)
		.select(line.name, line.idx, line.item_code, line.delivery_date)
		.where(line.parent == order)
	)
	if selected:
		query = query.where(line.name == selected)
	return query.orderby(line.idx, line.name).offset(start).limit(limit).run(as_dict=True)


def _verify_order(dt, company, number, item, order):
	if _matches(dt, company, number, item, selected=order):
		return
	if number == order and _matches(dt, company, number, item, by_name=True):
		return
	frappe.throw(_("The selected sales order no longer matches. Enter the customer order number again."))


@frappe.whitelist()
def work_order_lines(
	company: str,
	number: str,
	sales_order: str,
	production_item: str,
	docname: str | None = None,
	start: int = 0,
):
	_check_context("Work Order", company, docname)
	_verify_order("Work Order", company, _number(number), production_item, sales_order)
	rows = _line_options(sales_order, production_item, start=max(0, cint(start)))
	return {
		"lines": rows[:PAGE_SIZE],
		"has_more": len(rows) > PAGE_SIZE,
		"has_project": bool(frappe.db.get_value("Sales Order", sales_order, "project")),
	}


def _number(value):
	if not isinstance(value, str) or not value.strip() or len(value.strip()) > 140:
		frappe.throw(_("Enter a complete customer order number."))
	return value.strip()


@frappe.whitelist()
def find_orders(
	doctype: str,
	company: str,
	number: str,
	docname: str | None = None,
	production_item: str | None = None,
	start: int = 0,
):
	_check_context(doctype, company, docname)
	number = _number(number)
	start = max(0, cint(start))
	rows = _matches(doctype, company, number, production_item, start=start)
	if not rows and not start:
		rows = _matches(doctype, company, number, production_item, by_name=True)
	page = rows[:PAGE_SIZE]
	if not start and len(rows) == 1:
		page = [frappe._dict(name=rows[0].name, po_no=rows[0].po_no)]
	return {
		"orders": page,
		"has_more": len(rows) > PAGE_SIZE,
		"readable": _readable_orders([r.name for r in page]),
	}


def _readable_orders(names):
	if not names or not frappe.has_permission("Sales Order", "read"):
		return []
	return frappe.get_list("Sales Order", filters={"name": ["in", names]}, pluck="name", limit=len(names))


def _rows(doc):
	return [doc] if doc.doctype == "Work Order" else doc.get("items", [])


def load_numbers(doc, method=None):
	"""Load labels from the saved document. Native line-bound fields are already read-only."""
	if (
		doc.is_new()
		or not doc.has_permission("read")
		or not any(row.sales_order or any(_origins(row)) for row in _rows(doc))
	):
		return
	so = frappe.qb.DocType("Sales Order")
	parent = frappe.qb.DocType(doc.doctype)
	query = frappe.qb.from_(parent)
	source = parent
	if doc.doctype == "Purchase Order":
		source = frappe.qb.DocType("Purchase Order Item")
		query = query.join(source).on((source.parent == parent.name) & (source.parentfield == "items"))
	labels = (
		query.join(so)
		.on((so.name == source.sales_order) & (so.company == parent.company))
		.select(so.name, so.po_no)
		.distinct()
		.where(parent.name == doc.name)
		.run()
	)
	resolver = _Sources(doc.company)
	doc.set_onload(
		"aki_order_source_locks",
		{
			r.name: bool(resolver.bindings(r))
			for r in _rows(doc)
			if any(_origins(r)) and (not any(_details(r)) or (doc.doctype == "Work Order" and r.get(MANUAL)))
		},
	)
	doc.set_onload("aki_customer_order_numbers", dict(labels))
	doc.set_onload("aki_readable_sales_orders", _readable_orders([name for name, _number in labels]))


def _details(row):
	return (row.get("sales_order_item") or None, row.get("sales_order_packed_item") or None)


def _origins(row):
	return tuple(row.get(key) or None for _, parent, _, child in SOURCE_PAIRS for key in (parent, child))


class _Sources:
	"""Resolve persisted source rows once per parent within a save or a preview."""

	def __init__(self, company):
		self.company = company
		self.parents = {}
		self.tables = {}
		self.readable = {}

	def parent(self, dt, name):
		if not isinstance(name, str) or not name:
			return None
		key = (dt, name)
		if key not in self.parents:
			try:
				doc = frappe.get_doc(dt, name)
			except frappe.DoesNotExistError:
				frappe.clear_last_message()
				doc = None
			self.parents[key] = doc if doc and doc.company == self.company else None
		return self.parents[key]

	def children(self, doc, field):
		key = (doc.doctype, doc.name, field)
		if key not in self.tables:
			self.tables[key] = {r.name: r for r in doc.get(field, [])}
		return self.tables[key]

	def can_read(self, doc):
		key = (doc.doctype, doc.name)
		if key not in self.readable:
			self.readable[key] = doc.has_permission("read")
		return self.readable[key]

	def source_rows(self, row, *, strict=False):
		for dt, parent_key, table, child_key in SOURCE_PAIRS:
			child = row.get(child_key)
			if not child or (table == "po_items" and row.get("production_plan_sub_assembly_item")):
				continue
			parent = self.parent(dt, row.get(parent_key)) if row.get(parent_key) else None
			source = (
				self.children(parent, table).get(child)
				if isinstance(child, str) and parent and parent.docstatus == 1
				else None
			)
			if not source:
				if strict:
					frappe.throw(_("The selected sales order does not match the source item."))
				continue
			yield parent, source

	def bindings(self, row, *, strict=False):
		sources = list(self.source_rows(row, strict=strict))
		if row.doctype == "Work Order" and row.get("material_request_item"):
			for parent, source in sources:
				# A plan built from Material Requests copies the request reference, but
				# does not copy its sales link into the plan's finished-item row.
				if (
					source.doctype == "Production Plan Item"
					and source.material_request == row.material_request
					and source.material_request_item == row.material_request_item
					and not source.sales_order
					and not source.sales_order_item
				):
					return [(parent, source)]
		return [(parent, source) for parent, source in sources if self.is_bound(parent, source)]

	def is_bound(self, parent, source):
		if source.sales_order:
			return True
		if not source.sales_order_item or parent.doctype != "Production Plan" or not parent.combine_items:
			return False
		key = (parent.doctype, parent.name, "combined references")
		if key not in self.tables:
			self.tables[key] = {
				r.item_reference
				for r in parent.prod_plan_references
				if r.item_reference == r.sales_order_item
			}
		return source.sales_order_item in self.tables[key]

	def original(self, dt, copied_from, amended_from):
		name = amended_from or copied_from
		if not name:
			return None
		doc = self.parent(dt, name)
		if doc and (not amended_from or doc.docstatus == 2) and self.can_read(doc):
			return doc
		return None

	def original_row(self, doc, row):
		if not doc:
			return None

		def identity(item):
			key = "production_item" if doc.doctype == "Work Order" else "item_code"
			return (item.get(key), item.get("sales_order"), *_details(item))

		if doc.doctype == "Work Order":
			return doc if identity(doc) == identity(row) else None
		if child := row.get("_amended_from"):
			original = self.children(doc, "items").get(child)
			return original if original and identity(original) == identity(row) else None
		key = (doc.doctype, doc.name, "original purchase lines")
		if key not in self.tables:
			self.tables[key] = {identity(r): r for r in doc.items}
		return self.tables[key].get(identity(row))


def _same_binding(row, source):
	return (row.sales_order or None) == (source.sales_order or None) and _details(row) == _details(source)


@frappe.whitelist()
def mapped_numbers(
	doctype: str,
	company: str,
	sources: list[dict] | str,
	docname: str | None = None,
	copied_from: str | None = None,
	amended_from: str | None = None,
):
	"""Resolve labels for mapped draft rows before their first save."""
	_check_context(doctype, company, docname)
	try:
		sources = frappe.parse_json(sources)
	except ValueError:
		frappe.throw(_("Invalid request arguments"))
	if not isinstance(sources, list):
		frappe.throw(_("Invalid request arguments"))
	if len(sources) > 100:
		frappe.throw(_("Too many rows."))
	if not all(
		isinstance(row, dict) and all(v is None or isinstance(v, str) for v in row.values())
		for row in sources
	):
		frappe.throw(_("Invalid request arguments"))
	names = {r["sales_order"] for r in sources if isinstance(r.get("sales_order"), str) and r["sales_order"]}
	if not names:
		return {"numbers": {}, "readable": []}
	filters = {"name": ["in", list(names)], "company": company}
	labels = {}
	if frappe.has_permission("Sales Order", "select"):
		for r in frappe.get_list("Sales Order", filters=filters, fields=["name", "po_no"], limit=100):
			labels[r.name] = r.get("po_no")
	resolver = _Sources(company)
	original = resolver.original(doctype, copied_from, amended_from) if not docname else None
	inherited = set()
	source_locks = {}
	for raw in sources:
		source = frappe._dict(raw)
		if not isinstance(source.sales_order, str) or source.sales_order not in names:
			continue
		parents = [(doc, r) for doc, r in resolver.source_rows(source) if resolver.can_read(doc)]
		if source.name and parents:
			source_locks[source.name] = any(resolver.is_bound(doc, r) for doc, r in parents)
		if resolver.original_row(original, source) or any(
			source.sales_order == r.sales_order for _, r in parents
		):
			inherited.add(source.sales_order)
	if inherited:
		labels.update(
			frappe.get_all(
				"Sales Order",
				filters={**filters, "name": ["in", list(inherited)]},
				fields=["name", "po_no"],
				as_list=True,
			)
		)
	return {
		"numbers": labels,
		"readable": _readable_orders(list(labels)),
		**({"source_locks": source_locks} if source_locks else {}),
	}


def _validate_line_parents(row):
	for dt, detail in zip(("Sales Order Item", "Packed Item"), _details(row), strict=True):
		if not detail:
			continue
		key = {"name": detail, "parenttype": "Sales Order", "parent": row.sales_order or ""}
		if frappe.db.exists(dt, key):
			continue
		# ERPNext's native Sales Order "Work Order" mapping uses the Packed Item
		# name as its line key for components, including in subsequent quantity checks.
		if (
			dt == "Sales Order Item"
			and row.doctype == "Work Order"
			and frappe.db.exists("Packed Item", {**key, "item_code": row.production_item})
		):
			continue
		frappe.throw(_("The selected sales order does not match the source item."))


def _bind_work_line(doc, old):
	selected = doc.get(LINE_INPUT)
	if not selected and (not old or old.sales_order == doc.sales_order):
		selected = doc.sales_order_item
	candidates = _line_options(doc.sales_order, doc.production_item, selected=selected, limit=2)
	if len(candidates) != 1:
		frappe.throw(_("Choose the matching sales order line for this finished item."))
	line = candidates[0]
	doc.sales_order_item = line.name
	doc.product_bundle_item = line.item_code if line.item_code != doc.production_item else None
	doc.set(MANUAL, 1)


def _sync_work_project(doc, project, old):
	changed = doc.project != project or (
		old
		and old.project != project
		and old.get("custom_progress_milestone_code") == doc.get("custom_progress_milestone_code")
	)
	if changed:
		doc.custom_progress_milestone_code = None
		doc.custom_progress_step_name = None
		doc.custom_progress_actual_completed_on = None
	doc.project = project


def validate_selection(doc, method=None):
	previous = doc.get_doc_before_save()
	old_rows = {r.name: r for r in _rows(previous)} if previous else {}
	resolver = _Sources(doc.company)
	prior_sources = _Sources(previous.company) if previous and previous.company != doc.company else resolver
	original = (
		resolver.original(doc.doctype, doc.get("__aki_copy_source"), doc.get("amended_from"))
		if not previous
		else None
	)
	work = doc.doctype == "Work Order"
	if work:
		doc.set(MANUAL, cint(previous.get(MANUAL)) if previous else 0)
	checked = set()
	sales_orders = {}
	context_checked = False
	for row in _rows(doc):
		old = old_rows.get(row.name)
		number = row.get(REF_INPUT)
		details = _details(row)
		same = (
			old
			and previous.company == doc.company
			and old.sales_order == row.sales_order
			and _details(old) == details
			and _origins(old) == _origins(row)
			and (not work or old.production_item == row.production_item)
		)
		if same and not number and not row.get(LINE_INPUT):
			continue

		if old and _origins(old) != _origins(row) and prior_sources.bindings(old):
			frappe.throw(
				_("This sales order comes from a source item. Reselect the source item to change it.")
			)
		manual = work and old and old.get(MANUAL)
		if (
			old
			and any(_details(old))
			and not manual
			and (
				old.sales_order != row.sales_order
				or _details(old) != details
				or (work and old.production_item != row.production_item)
			)
		):
			frappe.throw(
				_("This sales order comes from a source item. Reselect the source item to change it.")
			)
		bindings = (
			resolver.bindings(row, strict=True)
			if (row.sales_order or any(details) or any(_origins(row)))
			else []
		)
		if any(not _same_binding(row, source) for _, source in bindings):
			frappe.throw(_("The selected sales order does not match the source item."))
		if not row.sales_order:
			# Merged plans intentionally leave the header blank. Their native detail is the
			# reference key for the plan's per-order quantities, including subassemblies.
			if bindings and not (
				doc.flags.ignore_permissions
				or resolver.original_row(original, row)
				or any(resolver.can_read(parent) for parent, _ in bindings)
			):
				_deny()
			if not bindings:
				if manual and old.sales_order:
					row.sales_order_item = None
					row.product_bundle_item = None
				else:
					_validate_line_parents(row)
			if work and not bindings and old and old.sales_order:
				doc.set(MANUAL, 0)
				_sync_work_project(doc, None, old)
			continue

		if number is not None:
			number = _number(number)
			if not context_checked:
				_check_context(doc.doctype, doc.company, previous.name if previous else None)
				context_checked = True
			key = (number, row.sales_order)
			if key not in checked:
				_verify_order(doc.doctype, doc.company, number, doc.get("production_item"), row.sales_order)
				checked.add(key)

		original_row = resolver.original_row(original, row)
		if number is None and not (
			doc.flags.ignore_permissions
			or original_row
			or any(resolver.can_read(parent) for parent, _ in bindings)
			or (
				frappe.has_permission("Sales Order", "select")
				and frappe.has_permission("Sales Order", "select", doc=row.sales_order)
			)
		):
			_deny()
		if row.sales_order not in sales_orders:
			# The planners lock this Sales Order before reading existing work. Hold the
			# same lock while recording a newly selected production line.
			sales_orders[row.sales_order] = frappe.db.get_value(
				"Sales Order",
				row.sales_order,
				["company", "project"],
				as_dict=True,
				for_update=bool(work and not bindings and not original_row),
			)
		order = sales_orders[row.sales_order]
		if not order or order.company != doc.company:
			_deny()
		# Manually selected work must participate in the same line-based planning as mapped work.
		editable = (not old or manual or not any(_details(old))) and (
			not original_row or original_row.get(MANUAL) or not any(_details(original_row))
		)
		if (
			work
			and not bindings
			and (not row.sales_order_item or manual or (number is not None and editable))
		):
			_bind_work_line(doc, old)
		else:
			_validate_line_parents(row)
			if work and original_row:
				doc.set(MANUAL, cint(original_row.get(MANUAL)))
		if work and not bindings and (number is not None or (old and old.sales_order != row.sales_order)):
			_sync_work_project(doc, order.project, old)


class WorkOrderSalesLineMixin:
	def validate_work_order_against_so(self):
		from client_akivision.utils import supply_setup

		if not supply_setup.has_stock_build_field():
			return super().validate_work_order_against_so()
		from frappe.query_builder.functions import Sum

		work = frappe.qb.DocType("Work Order")
		other_stock_qty = (
			frappe.qb.from_(work)
			.select(Sum(work[supply_setup.STOCK_BUILD_QTY]))
			.where(
				(work.sales_order == self.sales_order)
				& (work.production_item == self.production_item)
				& (work.docstatus == 1)
				& (work.status != "Closed")
				& (work.name != self.name)
				& (work[supply_setup.STOCK_BUILD_QTY] > 0)
			)
			.run()[0][0]
		)
		if not (other_stock_qty or self.get(supply_setup.STOCK_BUILD_QTY)):
			return super().validate_work_order_against_so()
		# ERPNext adds the full quantities on sibling work orders. Deduct their
		# stock build and pass this work order's sales allocation into that check.
		planned_qty = self.qty
		try:
			self.qty = supply_setup.sales_production_qty(self) - flt(other_stock_qty)
			return super().validate_work_order_against_so()
		finally:
			self.qty = planned_qty

	def update_work_order_qty_in_so(self):
		# Native ERPNext totals by item code. Two order lines for the same item must
		# each receive the quantity of the work specifically bound to that line.
		if not self.sales_order_item or not self.sales_order or self.production_plan_sub_assembly_item:
			return super().update_work_order_qty_in_so()
		from client_akivision.utils import supply_setup

		code = self.product_bundle_item or self.production_item
		per_line = frappe.db.count("Sales Order Item", {"parent": self.sales_order, "item_code": code}) > 1
		with_stock = not self.product_bundle_item and supply_setup.has_stock_build_field() and frappe.db.exists(
			"Work Order",
			{"sales_order": self.sales_order, "production_item": code, supply_setup.STOCK_BUILD_QTY: [">", 0]},
		)
		if not per_line and not with_stock:
			return super().update_work_order_qty_in_so()
		from frappe.query_builder.functions import Coalesce, Sum

		work = frappe.qb.DocType("Work Order")
		product = work.product_bundle_item if self.product_bundle_item else work.production_item
		qty = work.qty - Coalesce(work[supply_setup.STOCK_BUILD_QTY], 0) if with_stock else work.qty
		query = (
			frappe.qb.from_(work)
			.select(Sum(qty))
			.where(
				(work.sales_order == self.sales_order)
				& (product == code)
				& (work.docstatus == 1)
				& (work.status != "Closed")
			)
		)
		if per_line:
			query = query.where(work.sales_order_item == self.sales_order_item)
		total = query.for_update().run()[0][0]
		divisor = 1
		if self.product_bundle_item:
			bundle = frappe.qb.DocType("Product Bundle Item")
			divisor = (
				frappe.qb.from_(bundle).select(Sum(bundle.qty)).where(bundle.parent == code).run()[0][0] or 1
			)
		line = self.sales_order_item if per_line else {"parent": self.sales_order, "item_code": code}
		frappe.db.set_value("Sales Order Item", line, "work_order_qty", flt(flt(total) / flt(divisor), 2))
