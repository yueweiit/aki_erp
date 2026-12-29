"""Warehouse resolution and document identity checks shared by sales file imports."""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import cint, create_batch, escape_html, get_datetime
from pypika.functions import Cast
from pypika.terms import Function

from client_akivision.client_akivision.api import data_import as api
from client_akivision.utils import quality_release, sales_warehouse


def _records(dt, fields, filters, *, lock=False, readable=False):
	return frappe.qb.get_query(
		dt,
		fields=fields,
		filters=filters,
		order_by="name asc",
		ignore_permissions=not readable,
		for_update=lock,
	).run(as_dict=True)


class WarehouseChoices:
	"""Read the ERPNext default hierarchy once per workbook or under the document's save lock."""

	def __init__(self, payloads, *, lock=False):
		companies = sorted({p.doc.company for p in payloads if p.doc.company})
		codes = sorted(
			{
				item.item_code
				for p in payloads
				if not p.header_warehouses
				for item, (_, _, explicit) in zip(p.doc.get("items", []), p.line_warehouse_cells, strict=True)
				if item.item_code and not explicit and not cint(item.get("delivered_by_supplier"))
			}
		)
		self.available = defaultdict(set)
		self.available_to_ship = defaultdict(set)
		self.warehouse_records = defaultdict(list)
		self.sales_sources = {}
		self.visible = set()
		self.items = {}
		self.defaults = defaultdict(set)
		self.returns = {}
		self.stock_defaults = {}
		if not companies:
			return
		filters = {"company": ["in", companies]}
		if not codes:
			# An explicit selection only needs its own warehouse rows locked and validated.
			named = {
				wh for p in payloads for _, _, wh in (*p.header_warehouses, *p.line_warehouse_cells) if wh
			}
			if not named:
				return
			filters["name"] = ["in", sorted(named)]
		if frappe.has_permission("Warehouse", "read"):
			fields = ["name", "company", "disabled", "is_group", "warehouse_type"]
			if frappe.get_meta("Warehouse").has_field("custom_aki_stock_state"):
				fields.append("custom_aki_stock_state")
			for wh in _records("Warehouse", fields, filters, lock=lock, readable=True):
				self.visible.add(wh.name)
				if wh.disabled or wh.is_group:
					continue
				self.available[wh.company].add(wh.name)
				self.warehouse_records[wh.company].append(wh)
				if (
					not wh.get("custom_aki_stock_state")
					or wh.custom_aki_stock_state == quality_release.AVAILABLE_STOCK_STATE
				):
					self.available_to_ship[wh.company].add(wh.name)
		if not codes:
			return
		for batch in create_batch(codes, 500):
			for item in _records(
				"Item", ["name", "item_group", "brand", "is_stock_item"], {"name": ["in", batch]}, lock=lock
			):
				self.items[item.name] = item
		parents = {
			"Item": codes,
			"Item Group": {v.item_group for v in self.items.values() if v.item_group},
			"Brand": {v.brand for v in self.items.values() if v.brand},
		}
		for dt, names in parents.items():
			for batch in create_batch(sorted(names), 500):
				for setting in _records(
					"Item Default",
					["parent", "company", "default_warehouse"],
					{
						"parenttype": dt,
						"parent": ["in", batch],
						"company": ["in", companies],
					},
					lock=lock,
				):
					if setting.default_warehouse:
						self.defaults[(setting.company, dt, setting.parent)].add(setting.default_warehouse)
		if any(cint(p.doc.get("is_return")) for p in payloads):
			self.returns = {
				c.name: c.default_warehouse_for_sales_return
				for c in _records(
					"Company",
					["name", "default_warehouse_for_sales_return"],
					{"name": ["in", companies]},
					lock=lock,
				)
			}
		stock_default = frappe.db.get_single_value(
			"Stock Settings", "default_warehouse", cache=False, for_update=lock
		)
		if stock_default:
			company = frappe.db.get_value("Warehouse", stock_default, "company", for_update=lock)
			self.stock_defaults[company] = stock_default

	def resolve(self, payload, doctype):
		doc = payload.doc
		deferred = sales_warehouse.regular_order(doc, doctype=doctype)
		active = self.available[doc.company]
		if deferred:
			if doc.company not in self.sales_sources:
				excluded = sales_warehouse.excluded_warehouses(doc.company)
				self.sales_sources[doc.company] = {
					wh.name for wh in self.warehouse_records[doc.company] if sales_warehouse.is_source_warehouse(wh, excluded)
				}
			available = self.sales_sources[doc.company]
		elif quality_release.requires_available_sales_stock(doctype, cint(doc.get("is_return"))):
			available = self.available_to_ship[doc.company]
		else:
			available = active
		lines, errors = [], []

		def invalid_selection(name, row, col):
			if name not in active:
				message = _("Select an enabled warehouse you can access in this company.")
			elif deferred:
				message = _("Select an available source warehouse for sales deliveries.")
			else:
				message = _("Quarantine and rejected stock cannot be sold.")
			return api._sales_import_warning(message, row=row, col=col)

		for row, col, name in payload.header_warehouses:
			if name not in available:
				errors.append(invalid_selection(name, row, col))
		for item, (row, col, explicit) in zip(
			doc.get("items", []), payload.line_warehouse_cells, strict=True
		):
			master = self.items.get(item.item_code)
			warehouse, origin = explicit, "line"
			if not warehouse and payload.header_warehouses:
				warehouse, origin = payload.header_warehouses[0][2], "header"
			if (
				not warehouse and deferred and master
				and sales_warehouse.physical_item(item, stock_item=master.is_stock_item)
			):
				lines.append((row, None, "pending"))
				continue
			if not warehouse and master and not cint(item.get("delivered_by_supplier")):
				configured = (
					({doc.get("set_warehouse")}, "form"),
					({self.returns.get(doc.company)} if cint(doc.get("is_return")) else set(), "return"),
					(self.defaults[(doc.company, "Item", master.name)], "item"),
					(self.defaults[(doc.company, "Item Group", master.item_group)], "item_group"),
					(self.defaults[(doc.company, "Brand", master.brand)], "brand"),
					({self.stock_defaults.get(doc.company)}, "stock"),
				)
				for names, source in configured:
					valid = available.intersection(names)
					if valid:
						if len(valid) == 1:
							warehouse, origin = next(iter(valid)), source
						break
				if not warehouse and master.is_stock_item:
					if len(available) == 1:
						warehouse, origin = next(iter(available)), "only"
					else:
						errors.append(
							api._sales_import_warning(
								_("Enter a line or header warehouse. No unique usable warehouse was found."),
								row=row,
								col=col,
							)
						)
				elif not warehouse:
					# ERPNext fills a blank service line from its defaults again during validation.
					configured_names = {name for names, _source in configured for name in names if name}
					if configured_names:
						visible = sorted(configured_names & self.visible)
						message = (
							_(
								"Default warehouse {0} cannot be used. Enter a valid line or header warehouse."
							).format(", ".join(escape_html(name) for name in visible))
							if visible
							else _(
								"The configured warehouse is unavailable. Enter a valid line or header warehouse."
							)
						)
						errors.append(api._sales_import_warning(message, row=row, col=col))
			if warehouse and warehouse not in available:
				if explicit:
					errors.append(invalid_selection(warehouse, row, col))
				warehouse = None
			lines.append((row, warehouse, origin if warehouse else None))
		return lines, errors


def prepare_warehouses(source, payloads):
	columns = defaultdict(list)
	for col in source.columns:
		if not col.skip_import and col.df:
			columns[api.column_fieldname(col.df)].append(col)
	headers, lines = columns["set_warehouse"], columns["items.warehouse"]
	for p in payloads:
		p.header_warehouses = [
			(r.row_number, c.column_number, w)
			for r in p.rows
			for c in headers
			if (w := api._excel_text(r.get(c.index)))
		]
		if sales_warehouse.regular_order(p.doc, doctype=source.doctype) and not p.header_warehouses:
			p.doc.set_warehouse = None
		p.line_warehouse_cells = []
		for row in p.item_rows:
			values = [(c.column_number, w) for c in lines if (w := api._excel_text(row.get(c.index)))]
			column, warehouse = values[0] if values else (lines[0].column_number if lines else None, None)
			for other, value in values[1:]:
				if value != warehouse:
					row.warnings.append(
						api._sales_import_warning(
							_("Warehouse values in columns {0} and {1} disagree.").format(column, other),
							row=row.row_number,
							col=other,
						)
					)
			p.line_warehouse_cells.append((row.row_number, column, warehouse))
		if len({w for _, _, w in p.header_warehouses}) > 1:
			row, column, _value = next(v for v in p.header_warehouses if v[2] != p.header_warehouses[0][2])
			next(r for r in p.rows if r.row_number == row).warnings.append(
				api._sales_import_warning(
					_("Header warehouse values for this document disagree."), row=row, col=column
				)
			)
	choices = WarehouseChoices(payloads)
	for p in payloads:
		p.warehouse_lines, errors = choices.resolve(p, source.doctype)
		rows = {r.row_number: r for r in p.rows}
		for error in errors:
			rows[error["row"]].warnings.append(error)
		for item, (_row, warehouse, _origin) in zip(p.doc.get("items", []), p.warehouse_lines, strict=True):
			item.warehouse = warehouse


def _input_numbers(batch):
	cast_type = "TEXT" if frappe.db.db_type == "postgres" else "CHAR"
	queries = [frappe.qb.select(Cast(v, cast_type).as_("number")) for v in batch]
	values = queries[0]
	for branch in queries[1:]:
		values = values.union_all(branch)
	return values.as_("input_numbers")


def _set_order_peers(doc, numbered):
	customers = defaultdict(list)
	for p in numbered:
		if p.doc.customer:
			customers[p.doc.customer].append(p)
	candidates = [p for members in customers.values() if len(members) > 1 for p in members]
	keys = {p.number: p.number for p in candidates}
	if len(keys) > 1 and frappe.db.db_type == "mariadb":
		# Compare original numbers under the same collation as ERPNext, including across query batches.
		for batch in create_batch(sorted(keys), 500):
			values = _input_numbers(batch)
			keys.update(
				frappe.qb.from_(values).select(values.number, Function("WEIGHT_STRING", values.number)).run()
			)
	groups = defaultdict(list)
	for p in candidates:
		groups[(p.doc.customer, keys[p.number])].append(p)
	for members in groups.values():
		if len(members) > 1:
			rows = tuple(tuple(r.row_number for r in p.rows) for p in members)
			for p in members:
				p.split_rows = rows
				p.split_task = doc.name


def _existing(dt, numbers, scopes, *, lock=False):
	"""Preserve database collation when associating each input number with its matches."""
	is_order = dt == "Sales Order"
	table = frappe.qb.DocType(dt)
	number = table.po_no if is_order else table.custom_excel_delivery_no
	scope = table.customer if is_order else table.company
	found = defaultdict(list)
	for batch in create_batch(sorted(numbers), 500):
		values = _input_numbers(batch)
		query = (
			frappe.qb.from_(values)
			.join(table)
			.on(number == values.number)
			.select(values.number, scope.as_("scope"), table.name, table.docstatus, table.modified)
			.where((table.docstatus < 2) & scope.isin(scopes))
			.orderby(table.name)
		)
		if lock:
			query = query.for_update(of=(table.get_table_name(),) if frappe.db.db_type == "postgres" else ())
		for row in query.run(as_dict=True):
			found[(row.scope, row.number)].append((row.name, row.docstatus, str(row.modified)))
	return found


def _collision(dt, payload, matches, allow_split, readable, imported):
	peers = payload.split_rows or ()
	if not matches and not peers:
		return None
	# Earlier commits of these exact, approved groups are expected during this import or its retry.
	external = [match for match in matches if imported.get(match[0]) not in peers]
	visible = [name for name, _, _ in external if name in readable]
	all_readable = all(name in readable for name, _, _ in matches)
	source_rows = ", ".join(str(rows[0]) for rows in peers)
	if dt == "Delivery Note":
		message = _("An active delivery note already has this original delivery number in this company.")
	elif peers and not allow_split:
		message = _(
			"Excel rows {0} start separate orders for the same customer and customer order number. Selling Settings disallow splitting them."
		).format(source_rows)
	elif not allow_split:
		message = _(
			"An active sales order already has this customer order number. Selling Settings disallow splitting it."
		)
	elif not all_readable:
		message = _("An existing order requires review by a user who can read it.")
	elif peers:
		message = _(
			"Excel rows {0} start separate orders for the same customer and customer order number. Review these rows and any existing orders before confirming this split."
		).format(source_rows)
	else:
		message = _(
			"Review the existing sales orders before creating a separate order for this customer order number."
		)
	can_confirm = dt == "Sales Order" and allow_split and all_readable
	return frappe._dict(
		kind="split_order",
		row=payload.rows[0].row_number,
		message=message,
		documents=visible,
		can_confirm=bool(can_confirm),
		evidence=api._import_fingerprint([peers, external] if peers else matches),
	)


def collisions(dt, payloads, *, lock=False):
	numbered = [p for p in payloads if p.number]
	if not numbered:
		return
	is_order = dt == "Sales Order"
	scopes = sorted({s for p in numbered if (s := p.doc.customer if is_order else p.doc.company)})
	if not scopes:
		return
	if lock:
		# Serialize even the first insert, when there is no matching document row to lock.
		# Both CLI and queued imports keep this lock through their document commit.
		for scope in scopes:
			frappe.db.get_value("Customer" if is_order else "Company", scope, "name", for_update=True)
	found = _existing(dt, {p.number for p in numbered}, scopes, lock=lock)
	relevant = [found[(p.doc.customer if is_order else p.doc.company, p.number)] for p in numbered]
	modified = {name: version for matches in relevant for name, _, version in matches}
	names = sorted(modified)
	readable = set()
	if names and frappe.has_permission(dt, "read"):
		for batch in create_batch(names, 500):
			readable.update(
				d.name
				for d in _records(dt, ["name"], {"name": ["in", batch]}, readable=True, lock=lock)
				if frappe.has_permission(dt, "read", doc=d.name)
			)
	imported = {}
	task = next((p.split_task for p in numbered if p.split_task), None)
	if task:
		for batch in create_batch(names, 500):
			for log in _records(
				"Data Import Log",
				["docname", "row_indexes", "creation"],
				{
					"data_import": task,
					"success": 1,
					"docname": ["in", batch],
				},
				lock=lock,
			):
				# Later edits to a sibling order are new evidence for the remaining split approvals.
				if get_datetime(modified[log.docname]) <= log.creation:
					imported[log.docname] = tuple(frappe.parse_json(log.row_indexes))
	allow_split = (
		is_order
		and (names or any(p.split_rows for p in numbered))
		and cint(
			frappe.db.get_single_value(
				"Selling Settings", "allow_against_multiple_purchase_orders", cache=False, for_update=lock
			)
		)
	)
	for p, matches in zip(numbered, relevant, strict=True):
		p.collision = _collision(dt, p, matches, allow_split, readable, imported)


def document_reviews(doc, payloads, signature, *, review_unnumbered):
	"""Keep uncertain row blocks and their possible numbered documents out of the writable set."""
	reviews = {}
	numbered = [p for p in payloads if p.number]
	for p in payloads:
		p.required_reviews = []
		p.identity_errors = []
	if doc.reference_doctype == "Sales Order":
		_set_order_peers(doc, numbered)
	collisions(doc.reference_doctype, payloads)
	for p in payloads:
		row = p.rows[0].row_number
		if p.collision:
			check = frappe._dict(p.collision)
			if not check.can_confirm:
				p.identity_errors.append(api._sales_import_warning(check.message, row=row, col=p.number_col))
				continue
			affected = [p]
			check.numbers = [p.number]
		elif not p.number and (numbered or review_unnumbered):
			candidates = [
				q
				for q in numbered
				if (not p.explicit_companies or not q.doc.company or q.doc.company in p.explicit_companies)
				and (
					not p.explicit_customers
					or not q.doc.customer
					or q.doc.customer in p.explicit_customers
					or not p.explicit_customers.isdisjoint(q.explicit_customers)
				)
			]
			numbers = sorted({q.number for q in candidates})
			check = frappe._dict(
				kind="independent",
				row=row,
				documents=[],
				numbers=numbers,
				message=_(
					"Fill in the missing original number in Excel row {0}, or confirm that it starts an independent document."
				).format(row),
				evidence=[
					(q.number, q.rows[0].row_number, q.doc.company, q.doc.customer) for q in candidates
				],
			)
			affected = [p, *candidates]
		else:
			continue
		key = api._import_fingerprint(
			[doc.name, signature, check.kind, row, p.doc.company, p.doc.customer, check.evidence]
		)
		reviews[key] = {k: check[k] for k in ("kind", "row", "message", "numbers", "documents")}
		reviews[key]["col"] = p.number_col
		for member in affected:
			member.required_reviews.append(key)
	return reviews
