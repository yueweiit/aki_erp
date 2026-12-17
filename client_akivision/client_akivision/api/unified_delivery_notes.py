"""Delivery register and order progress, backed by the existing ERP and archive records."""

from collections import defaultdict
from decimal import Decimal

import frappe
from frappe import _
from frappe.model import get_permitted_fields
from frappe.utils import cint

from client_akivision.client_akivision.api import sales_delivery_history as reconciliation
from client_akivision.client_akivision.api import sales_import_history as archive
from client_akivision.client_akivision.api import unified_sales_orders as orders
from client_akivision.utils import sales_dashboard_history as history
from client_akivision.utils.delivery_note_number import visible_delivery_number


DOCTYPE = "Delivery Note"
ITEM_DOCTYPE = "Delivery Note Item"
DELIVERY_FIELDS = (
	"name", "custom_excel_delivery_no", "company", "customer", "customer_name", "posting_date", "po_no",
	"docstatus", "status", "is_return",
)
DELIVERY_ITEM_FIELDS = (
	"name", "item_code", "item_name", "qty", "uom", "custom_external_model", "against_sales_order",
)
POSTED_ITEM_FIELDS = {"name", "item_code", "qty", "uom", "against_sales_order", "so_detail"}
ORDER_LINK_FIELDS = {"company", "customer", "po_no", "transaction_date", "docstatus"}
ORDER_LINE_FIELDS = {"item_code", "uom", "qty"}


def _available_archive(doctype):
	try:
		source = archive.get_list_history_source(doctype)
		return reconciliation.read_archive(doctype, source), source, False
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


def _formal_orders(names, fields):
	if not names or not frappe.has_permission("Sales Order", "read"):
		return {}
	permitted = set(get_permitted_fields("Sales Order"))
	return {row.name: row for row in frappe.get_list(
		"Sales Order", filters={"name": ["in", sorted(names)]},
		fields=["name", *(field for field in fields if field in permitted)], page_length=0,
	)}


def _linked_deliveries(pattern, child_fields):
	"""Supply a search hit through a readable order number or PO on a delivery line."""
	if "against_sales_order" not in child_fields or not frappe.has_permission("Sales Order", "read"):
		return []
	fields = set(get_permitted_fields("Sales Order"))
	search = [[field, "like", pattern] for field in ("name", "po_no") if field in fields]
	if not search:
		return []
	names = frappe.get_list(
		"Sales Order", pluck="name", page_length=0,
		or_filters=search,
	)
	if not names:
		return []
	return frappe.get_list(
		ITEM_DOCTYPE, parent_doctype=DOCTYPE, pluck="parent", page_length=0,
		filters={"parenttype": DOCTYPE, "parentfield": "items", "against_sales_order": ["in", names]},
	)


def _delivery_filters(fields, company, start_date, end_date, term, child_fields):
	filters = []
	for field, operator, value in (
		("company", "=", company), ("posting_date", ">=", start_date), ("posting_date", "<=", end_date),
	):
		if value:
			filters.append([field, operator, value] if field in fields else ["name", "=", ""])
	if not term:
		return filters, []
	pattern = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
	search = [[field, "like", pattern] for field in (
		"name", "custom_excel_delivery_no", "customer", "customer_name", "po_no",
	) if field in fields]
	if matched := _linked_deliveries(pattern, child_fields):
		search.append(["name", "in", sorted(set(matched))])
	aliases = orders._customer_alias_fields() if "customer" in fields else []
	if aliases and (customers := frappe.get_list("Customer", pluck="name", page_length=0,
		or_filters=[[field, "like", pattern] for field in aliases])):
		search.append(["customer", "in", customers])
	return filters, search


def _formal_deliveries(rows, child_fields, traced):
	items = _delivery_items([row.name for row in rows], [field for field in DELIVERY_ITEM_FIELDS if field in child_fields])
	linked = _formal_orders({item.against_sales_order for item in items if item.get("against_sales_order")}, ["po_no"])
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
			"po_no": po_no,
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
			"po_no": row.get("po_no"), "status": status or ("Return" if row.get("is_return") else row.get("status")),
			"items": grouped[row.name], "history": original.get("history", []),
		}


def _archive_orders_for_matching(snapshot):
	return list(orders._archived_orders(snapshot.book, snapshot.state, False, read_prices=False)) if snapshot else []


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


def _resolve_archive_items(lines, doctype):
	from client_akivision.client_akivision.api.sales_document_batch import ItemLookup, _item_matches

	permitted = set(get_permitted_fields("Item")) if frappe.has_permission("Item", "read") else set()
	read_model = "custom_internal_model" in permitted
	lookups = []
	for row in lines:
		if not (row.item_code or row.internal_model):
			continue
		if not permitted or (row.internal_model and not read_model):
			row.item_code, row.review = None, True
			continue
		names = frozenset([row.goods_name]) if row.goods_name and "item_name" in permitted else frozenset()
		lookups.append((row, ItemLookup(row.internal_model, row.item_code, names)))
	if not lookups:
		return
	matches = _item_matches({key for _, key in lookups}, doctype, match_models=read_model)
	for row, key in lookups:
		row.item_code = matches[key][0]
		row.review = row.review or not row.item_code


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


def _history_matches(archived_orders, order_task, deliveries):
	if not deliveries or not frappe.has_permission("Sales Order", "read"):
		return {}
	if not ORDER_LINK_FIELDS <= set(get_permitted_fields("Sales Order")):
		return {}
	if not ORDER_LINE_FIELDS <= orders._readable_child_fields(orders.ITEM_DOCTYPE, "items"):
		return {}
	companies = {record.summary["company"] for record in deliveries if record.summary["company"]}
	allowed = {company for company in companies if order_task and history._can_use_archive("Sales Order", company)}
	archived_orders = [order for order in archived_orders if order.summary["company"] in allowed]
	linked, uncertain = reconciliation.trace_documents(archived_orders, order_task, "Sales Order") if archived_orders else ({}, set())
	_resolve_archive_items([line for record in deliveries if record.active for line in record.lines], DOCTYPE)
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
		for index, row in orders._archive_item_rows(record.rows):
			code, code_conflict = history._collapse(row["item_code"])
			unit, unit_conflict = history._collapse(row["uom"])
			line_id, id_conflict = history._collapse(row["order_line"])
			model, model_conflict = history._collapse(row["internal_model"])
			lines.append(frappe._dict(
				row=index, item_code=code, uom=unit, order_line=line_id,
				internal_model=model, goods_name=history._collapse(row["goods_name"] or row["item_name"])[0],
				qty=history._single_amount(row["items.qty"]),
				review=code_conflict or unit_conflict or id_conflict or model_conflict,
			))
		candidates.append(frappe._dict(
			key=("archive", key), reference={"source": "archive", "number": summary["number"], **summary["history"][0]},
			company=summary["company"], customer=record.customer, numbers=[summary["number"]], po_no=summary["po_no"],
			date=summary["date"], lines=lines, review=record.source_review or key in uncertain,
		))
		archived_lines.extend(lines)
	_resolve_archive_items(archived_lines, "Sales Order")
	return reconciliation.match_deliveries(deliveries, candidates, po_companies=allowed)


def _archived_delivery_results(snapshot):
	deliveries = list(reconciliation.archived_deliveries(snapshot, frappe.get_all("Company", pluck="name")))
	finalized = reconciliation.review_overlaps(deliveries, snapshot)
	remaining, traced = [], {}
	for record in deliveries:
		if doc := finalized.get(record.origins[0]):
			record.posted = doc
			record.active = record.active and doc.docstatus == 1
			traced[doc.name] = record
		else:
			remaining.append(record)
	return remaining, traced


def _history_progress(archived_orders, order_task):
	if not frappe.has_permission(DOCTYPE, "read"):
		return {}
	snapshot, _source, _unavailable = _available_archive(DOCTYPE)
	if not snapshot:
		return {}
	deliveries, traced = _archived_delivery_results(snapshot)
	return _history_matches(archived_orders, order_task, [*deliveries, *traced.values()])


def _archived_progress_item(record, index, row, progress, *, with_deliveries=False):
	value = progress.get(("archive", record.origins[0], index))
	qty = history._single_amount(row["items.qty"])
	result = {
		"qty": qty, "uom": history._collapse(row["uom"])[0],
		"matched_qty": value.qty if value else None,
		"review": not value or value.review or value.qty is None or qty is None or not 0 <= value.qty <= qty,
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
		lines = [_archived_progress_item(record, index, row, progress)
			for index, row in orders._archive_item_rows(record.rows)]
		if not lines or any(line["review"] or line["qty"] <= 0 for line in lines):
			continue
		if all(line["matched_qty"] == line["qty"] for line in lines):
			statuses[key] = "fully_delivered"
		elif all(line["matched_qty"] == 0 for line in lines):
			statuses[key] = "not_delivered"
		else:
			statuses[key] = "partly_delivered"
	return statuses


def add_archive_progress(page, archived_orders, task):
	selected = {row["history"][0]["row"] for row in page if row["source"] == "archive"}
	records = [record for record in archived_orders if record.origins[0] in selected and record.rows
		and history._can_use_archive("Sales Order", record.summary["company"])]
	if not records:
		return
	progress = _history_progress(archived_orders, task)
	for record in records:
		for item, (index, row) in zip(record.summary["items"], orders._archive_item_rows(record.rows), strict=True):
			item["delivery_progress"] = _archived_progress_item(record, index, row, progress)


@frappe.whitelist(methods=["GET"])
def get_deliveries(keyword: str = "", source: str = "formal", company: str = "",
	from_date: str = "", to_date: str = "", start: int = 0):
	_check_delivery_read()
	if source not in ("all", "formal", "archive"):
		frappe.throw(_("Invalid sales data source."))
	term, start = history._identity(keyword), max(0, cint(start))
	first, last = orders._dates(from_date, to_date)
	fields = set(get_permitted_fields(DOCTYPE))
	child_fields = orders._readable_child_fields(ITEM_DOCTYPE, "items", DOCTYPE)
	archived_rows, traced, history_source, unavailable = [], {}, None, False
	if source != "formal":
		snapshot, history_source, unavailable = _available_archive(DOCTYPE)
		if snapshot:
			deliveries, traced = _archived_delivery_results(snapshot)
			if deliveries or traced:
				order_snapshot, _source, _unavailable = _available_archive("Sales Order")
				_history_matches(
					_archive_orders_for_matching(order_snapshot), order_snapshot.task if order_snapshot else None,
					[*deliveries, *traced.values()],
				)
			for record in deliveries:
				row = record.summary
				date = row["date"]
				if company and row["company"] != company:
					continue
				if (first and (not date or date < first)) or (last and (not date or date > last)):
					continue
				if term and not _matches_keyword(record, term):
					continue
				row["items"] = [{
					**{field: line.get(field) for field in (
						"order", "internal_model", "external_model", "goods_name", "qty", "uom",
					)},
					"po_no": line.po_no or line.get("matched_po"),
					"review": record.active and not line.get("order"),
				} for line in record.lines]
				archived_rows.append(row)
	rows = list(archived_rows)
	formal_count, skipped = 0, 0
	if source != "archive":
		filters, search = _delivery_filters(fields, company, first, last, term, child_fields)
		if term:
			original_numbers = [name for name, record in traced.items() if _matches_keyword(record, term)]
			if original_numbers:
				search.append(["name", "in", original_numbers])
		formal_count = frappe.get_list(DOCTYPE, fields=[{"COUNT": "name", "as": "total"}],
			filters=filters, or_filters=search, order_by="", page_length=1)[0].total
		skipped = max(0, start - len(archived_rows))
		if skipped < formal_count:
			records = frappe.get_list(
				DOCTYPE, fields=[field for field in DELIVERY_FIELDS if field == "name" or field in fields],
				filters=filters, or_filters=search, start=skipped, page_length=start - skipped + orders.PAGE_SIZE,
				order_by="posting_date desc, name desc" if "posting_date" in fields else "name desc",
			)
			rows.extend(_formal_deliveries(records, child_fields, traced))
	rows.sort(key=orders._sort_key, reverse=True)
	offset = start - skipped
	return {
		"rows": rows[offset:offset + orders.PAGE_SIZE], "total": len(archived_rows) + formal_count,
		"page_size": orders.PAGE_SIZE, "history_source": history_source, "history_unavailable": unavailable,
	}


def _matches_keyword(record, term):
	linked_numbers = (value for line in record.lines if line.get("order")
		for value in (line.order["number"], line.get("matched_po")))
	return any(term in history._identity(value) for value in (*record.search_values, *linked_numbers))


def _check_delivery_read():
	if not frappe.has_permission(DOCTYPE, "read"):
		frappe.throw(_("You are not permitted to view these sales documents."), frappe.PermissionError)


def _require_archive(doctype, source_hash):
	snapshot = reconciliation.read_archive(doctype, archive.get_list_history_source(doctype))
	if not snapshot:
		frappe.throw(_("Historical records are unavailable for this import task."), frappe.PermissionError)
	if snapshot.state["source_hash"] != source_hash:
		frappe.throw(_("The archived workbook has changed. Refresh the list."))
	return snapshot


@frappe.whitelist(methods=["GET"])
def get_archived_delivery(row: int, source_hash: str):
	_check_delivery_read()
	snapshot = _require_archive(DOCTYPE, source_hash)
	for record in reconciliation.archived_deliveries(snapshot, frappe.get_all("Company", pluck="name")):
		if record.origins[0] == row:
			origins = set(record.origins)
			entries = [entry for entry in snapshot.book["rows"] if entry["row"] in origins]
			return {
				"data_import": snapshot.task.name, "file_name": snapshot.file_name, "sheet": snapshot.book["sheet"],
				"columns": snapshot.book["columns"],
				"rows": archive._display_archive_rows(snapshot.book, DOCTYPE, snapshot.state, entries),
			}
	frappe.throw(_("This historical delivery was not found."), frappe.DoesNotExistError)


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
	result = defaultdict(list)
	for item in items:
		if note := notes.get(item.parent):
			result[item.so_detail].append({
				"reference": {"source": "formal", "number": note.name}, "date": note.get("posting_date"),
				"qty": item.get("qty"), "uom": item.get("uom"),
				"status": "Return" if note.get("is_return") else note.get("status"),
			})
	return result


def _formal_order_progress(sales_order):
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
		snapshot, _source, _unavailable = _available_archive("Sales Order")
		historical = _history_progress(_archive_orders_for_matching(snapshot), snapshot.task if snapshot else None)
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
	if sales_order:
		return _formal_order_progress(sales_order)
	snapshot = _require_archive("Sales Order", source_hash)
	records = _archive_orders_for_matching(snapshot)
	for record in records:
		if record.origins[0] != row or not history._can_use_archive("Sales Order", record.summary["company"]):
			continue
		progress = _history_progress(records, snapshot.task)
		items = []
		for index, line in orders._archive_item_rows(record.rows):
			item = _archived_progress_item(record, index, line, progress, with_deliveries=True)
			item["item_code"] = history._collapse(line["item_code"])[0]
			item["item_name"] = history._collapse(line["goods_name"] or line["item_name"])[0]
			items.append(item)
		return {"source": "archive", "items": items}
	frappe.throw(_("This historical order was not found."), frappe.DoesNotExistError)
