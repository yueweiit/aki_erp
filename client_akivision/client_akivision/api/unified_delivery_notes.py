"""Delivery register and order progress, backed by the existing ERP and archive records."""

from collections import defaultdict
from decimal import Decimal

import frappe
from frappe import _
from frappe.model import get_permitted_fields
from frappe.query_builder.functions import Coalesce
from frappe.utils import cint

from client_akivision.client_akivision.api import sales_delivery_history as reconciliation
from client_akivision.client_akivision.api import sales_import_history as archive
from client_akivision.client_akivision.api import unified_sales_orders as orders
from client_akivision.utils import amount_protection, fulfilment_tasks, job_scope, sales_archive_items
from client_akivision.utils import sales_dashboard_history as history
from client_akivision.utils.delivery_note_number import visible_delivery_number

DOCTYPE = "Delivery Note"
ITEM_DOCTYPE = "Delivery Note Item"
DISPATCH_FIELD = "custom_aki_dispatch_status"
DISPATCH_STATUSES = ("Awaiting Stock", "Awaiting Dispatch", "Blocked", "Dispatched", "Awaiting Warehouse")
DELIVERY_FIELDS = (
	"name", "custom_excel_delivery_no", "company", "customer", "customer_name", "posting_date", "po_no",
	"docstatus", "status", "is_return", DISPATCH_FIELD, "custom_auto_fulfilment",
)
DELIVERY_ITEM_FIELDS = (
	"name", "item_code", "item_name", "qty", "uom", "custom_external_model", "against_sales_order",
)
POSTED_ITEM_FIELDS = {"name", "item_code", "qty", "uom", "against_sales_order", "so_detail"}
ORDER_LINK_FIELDS = {"company", "customer", "po_no", "transaction_date", "docstatus"}
ORDER_LINE_FIELDS = {"item_code", "uom", "qty"}
ARCHIVE_FIELDS = {
	**{key: key for key in ("company", "customer", "customer_name", "posting_date", "custom_excel_delivery_no",
		"docstatus", "status", "po_no", "is_return", "return_against")},
	"customer_code": "customer",
	"order_number": "items.against_sales_order",
	"order_line": "items.so_detail",
	"delivery_line": "items.name",
	"item_code": "items.item_code",
	"goods_name": "items.item_name",
	"internal_model": "items.custom_internal_model",
	"external_model": "items.custom_external_model",
	"source_model": "items.custom_external_model",
	"items.qty": "items.qty",
	"uom": "items.uom",
}


def _delivery_archive_columns(book):
	item_fields = orders._readable_child_fields(ITEM_DOCTYPE, "items", DOCTYPE)
	permitted = set(get_permitted_fields(DOCTYPE)) | {f"items.{field}" for field in item_fields}
	if ("item_code" in item_fields and frappe.has_permission("Item", "read")
		and "custom_internal_model" in get_permitted_fields("Item")):
		permitted.add("items.custom_internal_model")
	return {index: key for index, key, _title in archive.permitted_source_columns(
		DOCTYPE, book["columns"], ARCHIVE_FIELDS, permitted, extra_headers=reconciliation.DELIVERY_HEADERS,
	)}


def _archive_view(doctype, companies):
	source = archive.get_list_history_source(doctype)
	if not companies or (source and source["archived"] and any(
		history._can_use_archive(doctype, company) for company in companies
	)):
		return reconciliation.read_archive(doctype, source), source

	snapshot = reconciliation.read_archive(doctype, None, companies=companies)
	if snapshot:
		if doctype == DOCTYPE:
			snapshot.visible_columns = _delivery_archive_columns(snapshot.book)
		source = {"archived": True, "can_archive": False}
	return snapshot, source


def _available_archive(doctype, companies=()):
	try:
		snapshot, source = _archive_view(doctype, companies)
		return snapshot, source, False
	except frappe.PermissionError:
		frappe.clear_last_message()
		return None, None, False
	except (frappe.ValidationError, frappe.DoesNotExistError, OSError):
		frappe.clear_last_message()
		return None, None, True


def _delivery_items(names, fields):
	if not names or not fields:
		return []
	return orders._order_children(ITEM_DOCTYPE, "items", names, fields, DOCTYPE)


def _deliveries_without_form_access(names):
	if not names or not frappe.flags.aki_delivery_read_companies:
		return set()
	with job_scope.dispatch_lookup():
		readable = frappe.get_list(DOCTYPE, filters={"name": ["in", sorted(names)]}, pluck="name", page_length=0)
	return set(names) - set(readable)


def _formal_orders(names, fields):
	if not names or not frappe.has_permission("Sales Order", "read"):
		return {}
	permitted = set(get_permitted_fields("Sales Order"))
	return {row.name: row for row in frappe.get_list(
		"Sales Order", filters={"name": ["in", sorted(names)]},
		fields=["name", *(field for field in fields if field in permitted)], page_length=0,
	)}


def _parents_with_order(linked_orders=None):
	child = frappe.qb.DocType(ITEM_DOCTYPE)
	filters = [["parenttype", "=", DOCTYPE], ["parentfield", "=", "items"],
		["against_sales_order", "is", "set"]]
	if linked_orders is not None:
		filters.append(child.against_sales_order.isin(linked_orders))
	return frappe.get_list(ITEM_DOCTYPE, parent_doctype=DOCTYPE, fields=["parent"], filters=filters,
		order_by="", page_length=0, run=False)


def _linked_deliveries(term, child_fields, search_fields):
	"""Use permission-filtered subqueries instead of loading all matching orders and lines."""
	if "against_sales_order" not in child_fields or not frappe.has_permission("Sales Order", "read"):
		return None
	fields = set(get_permitted_fields("Sales Order"))
	search = [orders._text_filter("Sales Order", field, term) for field in search_fields if field in fields]
	if not search:
		return None
	linked = frappe.get_list("Sales Order", fields=["name"], or_filters=search,
		order_by="", page_length=0, run=False)
	return frappe.qb.DocType(DOCTYPE).name.isin(_parents_with_order(linked))


def _po_condition(po_no, child_fields, traced):
	"""Match the displayed order per line. A linked delivery does not inherit the header PO."""
	table = frappe.qb.DocType(DOCTYPE)
	match = orders._contains(DOCTYPE, "po_no", po_no)
	if "against_sales_order" in child_fields:
		match &= table.name.notin(_parents_with_order())
		linked = _linked_deliveries(po_no, child_fields, ["po_no"])
		if linked is not None:
			match |= linked
	originals = [name for name, record in traced.items() if any(
		line.get("posted") and not line.posted.get("against_sales_order")
		and po_no.lower() in (line.get("matched_po") or line.po_no or "").lower() for line in record.lines
	)]
	return match | table.name.isin(originals) if originals else match


def _pending_dispatch(fields):
	if not {"docstatus", "is_return", "status"} <= fields:
		return ["name", "=", ""]
	table = frappe.qb.DocType(DOCTYPE)
	waiting = table.docstatus == 0
	if {DISPATCH_FIELD, "custom_auto_fulfilment"} <= fields:
		waiting &= (Coalesce(table.custom_auto_fulfilment, 0) == 0) | (Coalesce(table[DISPATCH_FIELD], "") != "Dispatched")
		waiting |= ((table.docstatus == 1) & (table.custom_auto_fulfilment == 1)
			& table[DISPATCH_FIELD].isin(DISPATCH_STATUSES[:3]))
	return (Coalesce(table.is_return, 0) == 0) & Coalesce(table.status, "").notin(
		("Closed", "Cancelled", "Return", "Return Issued")
	) & waiting


def _delivery_filters(fields, company, start_date, end_date, term, child_fields, original_numbers):
	filters = []
	for field, operator, value in (
		("company", "=", company), ("posting_date", ">=", start_date), ("posting_date", "<=", end_date),
	):
		if value:
			filters.append([field, operator, value] if field in fields else ["name", "=", ""])
	if not term:
		return filters, []
	extra = []
	linked = _linked_deliveries(term, child_fields, ["name", "po_no"] if "po_no" in fields else ["name"])
	if linked is not None:
		extra.append(linked)
	if original_numbers:
		extra.append(frappe.qb.DocType(DOCTYPE).name.isin(original_numbers))
	header_keys = ("name", "custom_excel_delivery_no", "customer", "customer_name", "po_no")
	return filters, orders._keyword_matches(DOCTYPE, term, fields, header_keys, child_fields, extra=extra)


def _formal_deliveries(rows, child_fields, traced, *, read_po_no=True):
	read_only = _deliveries_without_form_access({row.name for row in rows})
	items = _delivery_items([row.name for row in rows], [field for field in DELIVERY_ITEM_FIELDS if field in child_fields])
	linked = _formal_orders({item.against_sales_order for item in items if item.get("against_sales_order")},
		["po_no"] if read_po_no else [])
	models = orders._readable_item_models({item.item_code for item in items if item.get("item_code")})
	per_line_orders = {item.parent for item in items if item.get("against_sales_order")}
	original_lines = {
		(name, line.posted.name): line for name, record in traced.items() for line in record.lines
		if line.get("posted")
	}
	grouped = defaultdict(list)
	for item in items:
		sales_order = linked.get(item.get("against_sales_order"))
		master = models.get(item.get("item_code"), {})
		original_line = original_lines.get((item.parent, item.get("name")))
		reference = {"source": "formal", "number": sales_order.name} if sales_order else None
		po_no = "" if item.parent in per_line_orders else None
		if sales_order:
			po_no = sales_order.get("po_no") or ""
		elif original_line and not item.get("against_sales_order"):
			reference = original_line.get("order")
			po_no = original_line.get("matched_po") or original_line.po_no or po_no
		grouped[item.parent].append({
			"order": reference,
			"po_no": po_no if read_po_no else "",
			"internal_model": master.get("custom_internal_model"),
			"external_model": item.get("custom_external_model") or master.get("custom_external_model"),
			"goods_name": item.get("item_name"), "qty": item.get("qty"), "uom": item.get("uom"),
		})
	for row in rows:
		status = {0: "Draft", 2: "Cancelled"}.get(row.get("docstatus"))
		archive_record = traced.get(row.name)
		original = archive_record.summary if archive_record else {}
		original_number = original.get("original_number") or row.get("custom_excel_delivery_no")
		yield {
			"source": "formal", "number": row.name,
			"original_number": original_number, "display_number": visible_delivery_number(row, original_number),
			"date": row.get("posting_date"), "customer_name": row.get("customer_name") or row.get("customer"),
			"po_no": row.get("po_no") if read_po_no else "", "docstatus": row.get("docstatus"),
			"status": status or ("Return" if row.get("is_return") else row.get("status")),
			"dispatch_status": row.get(DISPATCH_FIELD) if row.get("custom_auto_fulfilment") and not row.get("is_return") else "",
			"items": grouped[row.name], "history": original.get("history", []),
			**({"read_only": True} if row.name in read_only else {}),
		}


def _archive_orders_for_matching(snapshot):
	if not snapshot:
		return []
	fields = set(get_permitted_fields("Sales Order")) if snapshot.companies else frozenset()
	columns = orders._order_archive_columns(
		snapshot.book, fields, orders._readable_child_fields(orders.ITEM_DOCTYPE, "items"),
		read_sales_person=False, read_amounts=False,
	) if snapshot.companies else None
	return list(orders._archived_orders(snapshot.book, snapshot.state, False, read_prices=False,
		supervisor_companies=snapshot.companies or None, visible_columns=columns, parent_fields=fields))


def _available_order_archive(*, allow_scoped=False):
	companies = history.sales_lead_archive_companies() if allow_scoped else ()
	return _available_archive("Sales Order", companies)


def _formal_order_candidates(deliveries, linked_orders):
	companies = {record.summary["company"] for record in deliveries}
	source_lines = [line for record in deliveries for line in record.lines]
	numbers = {number for line in source_lines for number in (
		line.order_number, (line.get("posted") or {}).get("against_sales_order"),
	) if number}
	numbers.update(doc.name for doc in linked_orders.values())
	pos = {line.po_no for line in source_lines if line.po_no}
	line_names = {name for line in source_lines for name in (
		line.order_line, (line.get("posted") or {}).get("so_detail"),
	) if name}
	if line_names:
		numbers.update(frappe.get_list(
			orders.ITEM_DOCTYPE, parent_doctype="Sales Order", pluck="parent", page_length=0,
			filters={"name": ["in", sorted(line_names)], "parenttype": "Sales Order", "parentfield": "items"},
		))
	search = []
	if numbers:
		search.append(["name", "in", sorted(numbers)])
	if pos:
		search.append(["po_no", "in", sorted(pos)])
	if not search:
		return {}
	headers = frappe.get_list(
		"Sales Order", fields=["name", *sorted(ORDER_LINK_FIELDS)], page_length=0, or_filters=search,
		filters={"company": ["in", sorted(companies)], "docstatus": 1},
	)
	lines = defaultdict(list)
	if headers:
		for row in orders._order_children(
			orders.ITEM_DOCTYPE, "items", [doc.name for doc in headers], ["name", *sorted(ORDER_LINE_FIELDS)],
		):
			lines[row.parent].append(frappe._dict(
				row=row.name, order_line=row.name, item_code=row.item_code, uom=row.uom, qty=row.qty,
			))
	return {doc.name: frappe._dict(
		key=("formal", doc.name), reference={"source": "formal", "number": doc.name},
		company=doc.company, customer=doc.customer, numbers=[doc.name], po_no=doc.po_no,
		date=doc.transaction_date, lines=lines[doc.name], review=False,
	) for doc in headers}


def _apply_archive_item_matches(lines, doctype, item_fields):
	matches = sales_archive_items.resolve_items({row.lookup for row in lines if row.lookup is not None}, doctype, item_fields)
	for row in lines:
		if row.lookup is not None:
			row.item_code, issue = matches[row.lookup]
			row.review = row.review or bool(issue)


def _resolve_delivery_items(lines):
	if not lines:
		return
	fields = orders._readable_child_fields(ITEM_DOCTYPE, "items", DOCTYPE)
	for row in lines:
		names = frozenset([row.goods_name]) if row.goods_name and "item_name" in fields else frozenset()
		row.lookup = sales_archive_items.ItemLookup(row.internal_model, row.item_code, names) if (
			row.item_code or row.internal_model
		) else None
	_apply_archive_item_matches(lines, DOCTYPE, fields)


def _posted_line_matches(record, items):
	"""Pair a traced workbook row to one posted delivery item with evidence from both."""
	by_item = defaultdict(list)
	by_name = {item.name: item for item in items}
	for item in items:
		by_item[reconciliation.item_and_unit(item)].append(item)
	proposals = defaultdict(list)
	for line in record.lines:
		if not (line.item_code and line.uom) or line.review:
			continue
		choices = by_item[reconciliation.item_and_unit(line)]
		if explicit := by_name.get(line.delivery_line):
			choices = [explicit] if explicit in choices else []
		elif len(choices) > 1 and line.order_line:
			choices = [item for item in choices if item.so_detail == line.order_line] or choices
		if len(choices) > 1:
			choices = [item for item in choices if item.qty is not None and Decimal(str(item.qty)) == line.qty]
		if len(choices) == 1:
			item = choices[0]
			proposals[item.name].append((line, item))
	for candidates in proposals.values():
		if len(candidates) == 1:
			line, item = candidates[0]
			if item.qty is not None:
				qty = Decimal(str(item.qty))
				if not qty or record.is_return == (qty < 0):
					line.posted, line.qty = item, qty
	for line in record.lines:
		line.review = line.review or not line.get("posted")


def _attach_posted_items(deliveries):
	posted = {record.posted.name: record for record in deliveries if record.posted and record.active}
	if not posted:
		return
	fields = orders._readable_child_fields(ITEM_DOCTYPE, "items", DOCTYPE)
	items = defaultdict(list)
	if POSTED_ITEM_FIELDS <= fields:
		for item in _delivery_items(sorted(posted), sorted(POSTED_ITEM_FIELDS)):
			items[item.parent].append(item)
	for name, record in posted.items():
		if "is_return" in record.posted and record.is_return != bool(cint(record.posted.is_return)):
			record.summary["review"] = True
		_posted_line_matches(record, items[name])


def _history_matches(archived_orders, order_task, deliveries, *, order_companies=()):
	if not deliveries or not frappe.has_permission("Sales Order", "read"):
		return {}
	if not ORDER_LINK_FIELDS <= set(get_permitted_fields("Sales Order")):
		return {}
	item_fields = orders._readable_child_fields(orders.ITEM_DOCTYPE, "items")
	if not ORDER_LINE_FIELDS <= item_fields:
		return {}
	companies = {record.summary["company"] for record in deliveries if record.summary["company"]}
	allowed = companies.intersection(order_companies) if order_companies else {
		company for company in companies if order_task and history._can_use_archive("Sales Order", company)
	}
	archived_orders = [order for order in archived_orders if order.summary["company"] in allowed]
	linked, uncertain = reconciliation.trace_documents(archived_orders, order_task, "Sales Order") if archived_orders else ({}, set())
	_resolve_delivery_items([line for record in deliveries if record.active for line in record.lines])
	_attach_posted_items(deliveries)
	formal = _formal_order_candidates([record for record in deliveries if record.active], linked)
	candidates, archived_lines = list(formal.values()), []
	for record in archived_orders:
		summary = record.summary
		key = record.origins[0]
		if key in linked:
			if target := formal.get(linked[key].name):
				target.numbers.append(summary["number"])
			continue
		if reconciliation.document_state(record.rows):
			continue
		lines = []
		for archive_line in record.item_lines:
			row = archive_line.fields
			unit, unit_conflict = history._collapse(row["uom"])
			line_id, id_conflict = history._collapse(row["order_line"])
			lookup = history.archive_item_lookup(row, item_fields)
			lines.append(frappe._dict(
				row=archive_line.row, item_code=None, lookup=lookup, uom=unit, order_line=line_id,
				qty=history._single_amount(row["items.qty"]),
				review=archive_line.conflicting_id or lookup is None or unit_conflict or id_conflict,
			))
		candidates.append(frappe._dict(
			key=("archive", key), reference={"source": "archive", "number": summary["number"], **summary["history"][0]},
			company=summary["company"], customer=record.customer, numbers=[summary["number"]], po_no=summary["po_no"],
			date=summary["date"], lines=lines, review=record.source_review or key in uncertain,
		))
		archived_lines.extend(lines)
	_apply_archive_item_matches(archived_lines, "Sales Order", item_fields)
	return reconciliation.match_deliveries(deliveries, candidates, po_companies=allowed)


def _archived_delivery_results(snapshot):
	deliveries = list(reconciliation.archived_deliveries(snapshot, frappe.get_all("Company", pluck="name")))
	finalized = reconciliation.review_overlaps(deliveries, snapshot)
	read_only = _deliveries_without_form_access({doc.name for doc in finalized.values()})
	remaining, traced = [], {}
	for record in deliveries:
		if doc := finalized.get(record.origins[0]):
			if doc.name in read_only:
				doc.read_only = True
			record.posted = doc
			record.active = record.active and doc.docstatus == 1
			traced[doc.name] = record
		else:
			remaining.append(record)
	return remaining, traced


def _history_progress(archived_orders, order_task, *, order_companies=(), delivery_companies=()):
	if not frappe.has_permission(DOCTYPE, "read"):
		return {}
	snapshot, _source, _unavailable = _available_archive(DOCTYPE, delivery_companies)
	if not snapshot:
		return {}
	deliveries, traced = _archived_delivery_results(snapshot)
	return _history_matches(archived_orders, order_task, [*deliveries, *traced.values()], order_companies=order_companies)


def _archived_progress_item(record, line, progress, *, with_deliveries=False):
	value = progress.get(("archive", record.origins[0], line.row))
	row = line.fields
	qty = history._single_amount(row["items.qty"])
	result = {
		"qty": qty, "uom": history._collapse(row["uom"])[0],
		"matched_qty": value.qty if value else None,
		"review": line.conflicting_id or not value or value.review or value.qty is None or qty is None or not 0 <= value.qty <= qty,
	}
	if with_deliveries:
		result["deliveries"] = value.deliveries if value else []
	return result


def archived_order_delivery_statuses(snapshot, selected):
	if not selected or not frappe.has_permission(DOCTYPE, "read"):
		return {}
	if not {"qty", "uom"} <= orders._readable_child_fields(ITEM_DOCTYPE, "items", DOCTYPE):
		return {}
	records = _archive_orders_for_matching(snapshot)
	# Reconcile against all candidate orders before limiting the result to the selected period.
	progress = _history_progress(records, snapshot.task)
	if not progress:
		return {}
	statuses = {}
	for record in records:
		key = record.origins[0]
		if key not in selected:
			continue
		lines = [_archived_progress_item(record, line, progress) for line in record.item_lines]
		if not lines or any(line["review"] or line["qty"] <= 0 for line in lines):
			continue
		if all(line["matched_qty"] == line["qty"] for line in lines):
			statuses[key] = "fully_delivered"
		elif all(line["matched_qty"] == 0 for line in lines):
			statuses[key] = "not_delivered"
		else:
			statuses[key] = "partly_delivered"
	return statuses


def add_archive_progress(page, archived_orders, task, *, order_companies=None):
	selected = {row["history"][0]["row"] for row in page if row["source"] == "archive"}
	records = [record for record in archived_orders if record.origins[0] in selected and record.rows
		and (record.summary["company"] in order_companies if order_companies is not None
			else history._can_use_archive("Sales Order", record.summary["company"]))]
	if not records:
		return
	if order_companies is None:
		progress = _history_progress(archived_orders, task)
	else:
		archive_companies = history.sales_lead_archive_companies(DOCTYPE)
		with job_scope.dispatch_lookup(delivery_companies=job_scope.delivery_overview_companies()):
			progress = _history_progress(archived_orders, task, order_companies=order_companies,
				delivery_companies=archive_companies)
	for record in records:
		for item, line in zip(record.summary["items"], record.item_lines, strict=True):
			item["delivery_progress"] = _archived_progress_item(record, line, progress)


@frappe.whitelist(methods=["GET"])
def get_deliveries(keyword: str = "", source: str = "formal", company: str = "",
	from_date: str = "", to_date: str = "", start: int = 0, pending_only: int = 0, po_no: str = "",
	dispatch_status: str = "", task_view: str = ""):
	overview = not (cint(pending_only) or task_view)
	companies = job_scope.delivery_overview_companies() if overview else ()
	archive_companies = history.sales_lead_archive_companies(DOCTYPE) if overview and source != "formal" else ()
	with job_scope.dispatch_lookup(delivery_companies=companies):
		return _query_deliveries(keyword, source, company, from_date, to_date, start, pending_only, po_no,
			dispatch_status, task_view, archive_companies=archive_companies)


def _query_deliveries(keyword="", source="formal", company="", from_date="", to_date="", start=0,
	pending_only=0, po_no="", dispatch_status="", task_view="", *, export_filters=None, system_only=False,
	archive_companies=()):
	_check_delivery_read()
	limit = orders._page_size(export_filters)
	if source not in ("all", "formal", "archive"):
		frappe.throw(_("Invalid sales data source."))
	if dispatch_status and dispatch_status not in DISPATCH_STATUSES:
		frappe.throw(_("Invalid dispatch status."))
	if cint(pending_only) or task_view:
		source = "formal"
	term, start = (keyword or "").strip(), max(0, cint(start))
	po_no = (po_no or "").strip()
	first, last = orders._dates(from_date, to_date)
	fields = set(get_permitted_fields(DOCTYPE))
	child_fields = orders._readable_child_fields(ITEM_DOCTYPE, "items", DOCTYPE)
	read_po_no = "po_no" in fields
	read_dispatch = {DISPATCH_FIELD, "custom_auto_fulfilment", "is_return"} <= fields
	stage = ""
	archived_rows, traced, history_source, unavailable = [], {}, None, False
	expanded = bool(frappe.flags.aki_delivery_read_companies)
	scoped_archive = False
	if source != "formal" and not dispatch_status and (not po_no or read_po_no):
		snapshot, history_source, unavailable = _available_archive(DOCTYPE, archive_companies)
		if snapshot:
			scoped_archive = bool(getattr(snapshot, "companies", None))
			deliveries, traced = _archived_delivery_results(snapshot)
			if deliveries or traced:
				order_snapshot, _source, order_unavailable = _available_order_archive(allow_scoped=bool(archive_companies))
				unavailable |= order_unavailable
				_history_matches(
					_archive_orders_for_matching(order_snapshot), order_snapshot.task if order_snapshot else None,
					[*deliveries, *traced.values()],
					order_companies=order_snapshot.companies if order_snapshot else (),
				)
			# Selected records may match by an archived delivery number. Keep the trace for
			# those system records, without ever treating an archive row as an editable ID.
			for record in (() if system_only else deliveries):
				row = record.summary
				date = row["date"]
				if company and (row["company"] != company or (scoped_archive and "company" not in fields)):
					continue
				if (first and (not date or date < first)) or (last and (not date or date > last)):
					continue
				if term and not _matches_keyword(record, term, read_po_no=read_po_no, item_fields=child_fields):
					continue
				if po_no and not any(po_no.lower() in (line.po_no or line.get("matched_po") or "").lower()
					for line in record.lines):
					continue
				row["items"] = [{
					**{field: line.get(field) for field in (
						"order", "internal_model", "external_model", "goods_name", "qty", "uom",
					)},
					"po_no": (line.po_no or line.get("matched_po")) if read_po_no else "",
					"review": record.active and not line.get("order"),
				} for line in record.lines]
				archived_rows.append(row)
	rows = list(archived_rows)
	formal_count, skipped = 0, 0
	filters, search = [], []
	dispatch_filters = []
	if source != "archive":
		original_numbers = [name for name, record in traced.items()
			if term and _matches_keyword(record, term, read_po_no=read_po_no, item_fields=child_fields)]
		filters, search = _delivery_filters(fields, company, first, last, term, child_fields, original_numbers)
		filters.extend(export_filters or [])
		if task_view:
			stage, company, condition = fulfilment_tasks.sales_step_filter(DOCTYPE, task_view, company)
			filters.append(condition)
		elif cint(pending_only):
			from client_akivision.utils import sales_warehouse

			filters.append(_pending_dispatch(fields))
			if read_dispatch and sales_warehouse.configured():
				delivery = frappe.qb.DocType(DOCTYPE)
				filters.append(
					(Coalesce(delivery[DISPATCH_FIELD], "") != sales_warehouse.AWAITING)
					| sales_warehouse.active_draft_source(delivery)
				)
		if dispatch_status:
			if read_dispatch:
				dispatch_filters = [[DISPATCH_FIELD, "=", dispatch_status], ["custom_auto_fulfilment", "=", 1],
					["is_return", "=", 0]]
			else:
				dispatch_filters = [["name", "=", ""]]
			filters.extend(dispatch_filters)
		if po_no:
			filters.append(_po_condition(po_no, child_fields, traced) if read_po_no else ["name", "=", ""])
		formal_count = frappe.get_list(DOCTYPE, fields=[{"COUNT": "name", "as": "total"}],
			filters=filters, or_filters=search, order_by="", page_length=1)[0].total
		skipped = max(0, start - len(archived_rows))
		if skipped < formal_count:
			records = frappe.get_list(
				DOCTYPE, fields=[field for field in DELIVERY_FIELDS if field == "name" or field in fields],
				filters=filters, or_filters=search, start=skipped, page_length=start - skipped + limit,
				order_by="posting_date desc, name desc" if "posting_date" in fields else "name desc",
			)
			rows.extend(_formal_deliveries(records, child_fields, traced, read_po_no=read_po_no))
	rows.sort(key=orders._sort_key, reverse=True)
	offset = start - skipped
	page = rows[offset:offset + limit]
	fulfilment_tasks.annotate_sales_steps(page, stage, company)
	owner_export_total, export_total = None, None
	export_source = None
	if export_filters is None and (expanded or scoped_archive or unavailable):
		export_total = 0
		if source != "archive":
			export_source = "formal"
			# Count only the system records the export query can read independently of the archive.
			with job_scope.dispatch_lookup(enabled=False):
				export_scope, export_search = _delivery_filters(fields, company, first, last, term, child_fields, [])
				export_scope.extend(dispatch_filters)
				if po_no:
					export_scope.append(_po_condition(po_no, child_fields, {}) if read_po_no else ["name", "=", ""])
				export_total = frappe.get_list(DOCTYPE, fields=[{"COUNT": "name", "as": "total"}],
					filters=export_scope, or_filters=export_search, order_by="", page_length=1)[0].total
				owner_export_total = orders._owner_export_total(DOCTYPE, export_scope, export_search, export_total, export_filters)
				if owner_export_total is not None:
					export_total = owner_export_total
	else:
		owner_export_total = orders._owner_export_total(DOCTYPE, filters, search, formal_count, export_filters)
	if (expanded or scoped_archive) and "company" not in fields:
		for row in page:
			row.pop("company", None)
	return {
		"rows": page, "total": len(archived_rows) + formal_count, "read_po_no": read_po_no,
		"owner_export_total": owner_export_total, "export_total": export_total, "export_source": export_source,
		"task_company": company if task_view else "", "read_dispatch": read_dispatch,
		"can_reconcile": orders.AMOUNT_FIELDS <= fields and {"rate", "amount"} <= child_fields,
		"page_size": limit, "history_source": history_source, "history_unavailable": unavailable,
	}


def _matches_keyword(record, term, *, read_po_no=True, item_fields=()):
	values = [record.summary.get("original_number"), record.customer, record.summary.get("customer_name")]
	for line in record.lines:
		values.append(line.order_number)
		values.extend(line.get(key) for key in ("internal_model", "external_model", "goods_name"))
		if "item_code" in item_fields:
			values.append(line.get("item_code"))
		if line.get("order"):
			values.append(line.order["number"])
		if read_po_no:
			values.extend((line.po_no, line.get("matched_po")))
	return any(term.lower() in str(value).lower() for value in values if value)


def _check_delivery_read():
	if not frappe.has_permission(DOCTYPE, "read"):
		frappe.throw(_("You are not permitted to view these sales documents."), frappe.PermissionError)


def _require_archive(doctype, source_hash, *, companies=()):
	snapshot, _source = _archive_view(doctype, companies)
	if not snapshot:
		frappe.throw(_("Historical records are unavailable for this import task."), frappe.PermissionError)
	if snapshot.state["source_hash"] != source_hash:
		frappe.throw(_("The archived workbook has changed. Refresh the list."))
	return snapshot


@frappe.whitelist(methods=["GET"])
def get_archived_delivery(row: int, source_hash: str):
	_check_delivery_read()
	snapshot = _require_archive(DOCTYPE, source_hash, companies=history.sales_lead_archive_companies(DOCTYPE))
	protected = amount_protection.enabled()
	for record in reconciliation.archived_deliveries(snapshot, frappe.get_all("Company", pluck="name")):
		if record.origins[0] == row:
			origins = set(record.origins)
			entries = [entry for entry in snapshot.book["rows"] if entry["row"] in origins]
			if snapshot.companies or protected:
				visible = snapshot.visible_columns if snapshot.companies else _delivery_archive_columns(snapshot.book)
				columns, rows = orders._project_archive_detail(snapshot.book, snapshot.state, entries, visible, doctype=DOCTYPE)
				if protected:
					frappe.flags.aki_protected_delivery_detail = "get_archived_delivery"
				return {
					"data_import": None, "file_name": snapshot.file_name, "sheet": snapshot.book["sheet"],
					"columns": columns, "rows": rows,
				}
			fields = set(get_permitted_fields(DOCTYPE))
			return {
				"data_import": snapshot.task.name, "file_name": snapshot.file_name, "sheet": snapshot.book["sheet"],
				"columns": snapshot.book["columns"],
				"rows": orders._display_rows(snapshot.book, DOCTYPE, snapshot.state, entries, {
					"read_po_no": "po_no" in fields, "read_amounts": orders.AMOUNT_FIELDS <= fields,
					"read_prices": "rate" in orders._readable_child_fields(ITEM_DOCTYPE, "items", DOCTYPE),
				}),
			}
	frappe.throw(_("This historical delivery was not found."), frappe.DoesNotExistError)


@frappe.whitelist(methods=["GET"])
def get_delivery_detail(delivery_note: str):
	"""Return the non-financial detail from the authorised delivery register."""
	_check_delivery_read()
	fields = set(get_permitted_fields(DOCTYPE))
	item_fields = orders._readable_child_fields(ITEM_DOCTYPE, "items", DOCTYPE)
	companies = job_scope.delivery_overview_companies()
	with job_scope.dispatch_lookup(delivery_companies=companies, enabled=bool(companies)):
		rows = frappe.get_list(DOCTYPE,
			fields=[field for field in DELIVERY_FIELDS if field == "name" or field in fields],
			filters=[["name", "=", delivery_note]], page_length=1)
		if not rows:
			frappe.throw(_("You are not permitted to view these sales documents."), frappe.PermissionError)
		detail, = _formal_deliveries(rows, item_fields, {}, read_po_no="po_no" in fields)
	if amount_protection.enabled():
		frappe.flags.aki_protected_delivery_detail = "get_delivery_detail"
	return detail


def _formal_delivery_evidence(sales_order, line_names):
	if not line_names or not frappe.has_permission(DOCTYPE, "read"):
		return {}
	permitted = orders._readable_child_fields(ITEM_DOCTYPE, "items", DOCTYPE)
	if not {"against_sales_order", "so_detail"} <= permitted:
		return {}
	items = frappe.get_list(
		ITEM_DOCTYPE, parent_doctype=DOCTYPE, page_length=0, order_by="idx asc",
		fields=["parent", "so_detail", *(field for field in ("qty", "uom") if field in permitted)],
		filters={"parenttype": DOCTYPE, "parentfield": "items", "against_sales_order": sales_order,
			"so_detail": ["in", sorted(line_names)]},
	)
	if not items:
		return {}
	fields = set(get_permitted_fields(DOCTYPE))
	notes = {note.name: note for note in frappe.get_list(
		DOCTYPE, fields=["name", *(field for field in ("posting_date", "is_return", "status") if field in fields)],
		filters={"docstatus": 1, "name": ["in", sorted({item.parent for item in items})]}, page_length=0,
	)}
	read_only = _deliveries_without_form_access(notes)
	result = defaultdict(list)
	for item in items:
		if note := notes.get(item.parent):
			result[item.so_detail].append({
				"reference": {"source": "formal", "number": note.name,
					**({"read_only": True} if note.name in read_only else {})},
				"date": note.get("posting_date"),
				"qty": item.get("qty"), "uom": item.get("uom"),
				"status": "Return" if note.get("is_return") else note.get("status"),
			})
	return result


def _formal_order_progress(sales_order, delivery_companies):
	header = _formal_orders({sales_order}, ["per_delivered", "docstatus"]).get(sales_order)
	if not header:
		frappe.throw(_("You are not permitted to view these sales documents."), frappe.PermissionError)
	fields = orders._readable_child_fields(orders.ITEM_DOCTYPE, "items")
	lines = orders._order_children(orders.ITEM_DOCTYPE, "items", [sales_order],
		["name", *(field for field in ("item_code", "item_name", "qty", "uom", "delivered_qty") if field in fields)],
	) if fields else []
	native = _formal_delivery_evidence(sales_order, {line.name for line in lines})
	historical = {}
	if header.get("docstatus") == 1 and frappe.has_permission(DOCTYPE, "read"):
		snapshot, _source, _unavailable = _available_order_archive(allow_scoped=bool(delivery_companies))
		historical = _history_progress(_archive_orders_for_matching(snapshot), snapshot.task if snapshot else None,
			order_companies=snapshot.companies if snapshot else (), delivery_companies=delivery_companies)
	items = []
	for line in lines:
		entry = historical.get(("formal", sales_order, line.name))
		items.append({
			**{field: line.get(field) for field in ("item_code", "item_name", "qty", "uom", "delivered_qty")},
			"deliveries": native.get(line.name, []),
			"matched_qty": entry.qty if entry else None,
			"review": bool(entry and (entry.review or entry.qty is None or line.qty is None or not 0 <= entry.qty <= line.qty)),
			"historical_deliveries": entry.deliveries if entry else [],
		})
	return {"source": "formal", "percent": header.get("per_delivered"), "items": items}


@frappe.whitelist(methods=["GET"])
def get_order_delivery_progress(sales_order: str = "", row: int = 0, source_hash: str = ""):
	orders._check_read()
	companies = job_scope.delivery_overview_companies()
	delivery_archive_companies = history.sales_lead_archive_companies(DOCTYPE)
	with job_scope.dispatch_lookup(delivery_companies=companies, enabled=bool(companies)):
		if sales_order:
			return _formal_order_progress(sales_order, delivery_archive_companies)
		order_companies = history.sales_lead_archive_companies()
		snapshot = _require_archive("Sales Order", source_hash, companies=order_companies)
		records = _archive_orders_for_matching(snapshot)
		for record in records:
			if record.origins[0] != row or (not snapshot.companies
				and not history._can_use_archive("Sales Order", record.summary["company"])):
				continue
			progress = _history_progress(records, snapshot.task, order_companies=snapshot.companies,
				delivery_companies=delivery_archive_companies)
			items = []
			for line in record.item_lines:
				item = _archived_progress_item(record, line, progress, with_deliveries=True)
				item["item_code"] = history._collapse(line.fields["item_code"])[0]
				item["item_name"] = history._collapse(line.fields["goods_name"] or line.fields["item_name"])[0]
				items.append(item)
			return {"source": "archive", "items": items}
	frappe.throw(_("This historical order was not found."), frappe.DoesNotExistError)
