"""Read-only reconciliation between archived sales orders and deliveries."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import frappe
from frappe.model import get_permitted_fields
from frappe.utils import getdate

from client_akivision.client_akivision.api import sales_import_history as archive
from client_akivision.client_akivision.api.sales_import_staging import completed_documents
from client_akivision.utils import sales_dashboard_history as history


ITEM_HEADERS = {
	"item_code": ("items.item_code", "产品代码", "产品编码", "物料编码", "Product Code", "Item Code"),
	"uom": ("items.uom", "items.custom_excel_unit", "单位", "Unit"),
}
ORDER_LINE_HEADERS = {
	"order_line": ("items.name", "销售订单明细行ID", "Sales Order Item ID"),
}
DELIVERY_HEADERS = {
	**ITEM_HEADERS,
	"po_no": archive.ORDER_HEADERS["po_no"],
	"order_number": (
		"items.against_sales_order", "against_sales_order", "系统销售订单号", "系统订单号",
		"原销售订单号", "原订单编号", "Sales Order ID", "Original Sales Order No",
	),
	"order_line": ("items.so_detail", "so_detail", "销售订单明细行ID", "Sales Order Item ID"),
	"delivery_line": ("items.name", "送货单明细行ID", "Delivery Note Item ID"),
	"internal_model": ("items.custom_internal_model", "内部机种", "内部型号", "内部机号", "Internal Model"),
	"external_model": ("items.custom_external_model", "外部型号", "External Model"),
	"source_model": ("items.custom_excel_model", "型号", "Model"),
	"goods_name": (
		"items.item_name", "items.custom_excel_goods_name", "货物名称", "物料名称", "商品名称", "Goods Name", "Item Name",
	),
	"is_return": ("是否退货", "Is Return"),
	"return_against": ("退回原送货单号", "Return Against"),
}
DRAFT = {"draft", "草稿", "未提交"}
RETURN = {"return", "退货", "退回"}


@dataclass
class ArchivedDelivery:
	summary: dict
	origins: tuple
	customer: str
	lines: list
	search_values: tuple
	active: bool
	is_return: bool = False
	return_against: str = ""
	posted: dict | None = None


def read_archive(doctype, source, *, companies=()):
	"""Use the configured task and the existing archived workbook permission checks."""
	if companies:
		name = archive._configured_task_name(doctype)
		if not name:
			return None
		task = frappe.get_doc("Data Import", name)
		if not archive._matches_task(task):
			return None
	else:
		if not source or not source["archived"]:
			return None
		task = archive._task(source["data_import"])
	state = archive.state_of(task)
	if not state:
		return None
	read = archive._company_archive_workbook if companies else archive._workbook
	file_name, content = read(task, state)
	book = archive._read_rows(content, limit=None, include_numbers=True, archive_doctype=doctype)
	return frappe._dict(task=task, state=state, file_name=file_name, book=book, companies=companies)


def document_state(rows):
	statuses = {history._identity(value) for _, row in rows for value in row["status"]}
	states = {history._decimal(value) for _, row in rows for value in row["docstatus"]}
	if 2 in states or statuses & history.CANCELLED:
		return "Cancelled"
	if 0 in states or statuses & DRAFT:
		return "Draft"
	return ""


def _archive_delivery_lines(rows):
	lines = []
	signatures = defaultdict(list)
	defaults = {key: history._collapse((value for _, row in rows for value in row[key]), field=key)
		for key in ("po_no", "order_number")}
	for index, row in rows:
		if not any(row[key] for key in (
			"detail", "item_code", "internal_model", "external_model", "source_model", "goods_name", "items.qty",
		)):
			continue
		values = {key: history._collapse(row[key], field=key) for key in (
			"po_no", "order_number", "order_line", "delivery_line", "item_code", "internal_model", "external_model", "uom",
		)}
		# Repeat only a single, consistent document-level identifier on continuation rows.
		for key, default in defaults.items():
			if not row[key]:
				values[key] = default
		line = frappe._dict({key: value for key, (value, _) in values.items()})
		line.update(
			row=index, qty=history._single_amount(row["items.qty"]),
			review=any(conflict for _, conflict in values.values()),
			goods_name=history._collapse(row["goods_name"])[0],
			external_model=line.external_model or history._collapse(row["source_model"])[0],
		)
		lines.append(line)
		signature = (
			("id", history._identity(line.delivery_line)) if line.delivery_line else
			("item", *(history._identity(line[key], field=key) for key in (
				"po_no", "order_number", "order_line", "item_code", "internal_model", "external_model", "goods_name", "uom",
			)), line.qty)
		)
		signatures[signature].append(line)
	for repeated in signatures.values():
		if len(repeated) > 1:
			for line in repeated:
				line.review = True
	return lines


def archived_deliveries(snapshot, companies):
	"""Group original delivery documents before filtering or reconciling."""
	book = snapshot.book
	headers = book["columns"]
	columns = archive.source_columns("Delivery Note", headers)
	columns.extend((index, key) for index, key in archive.source_columns(
		"Delivery Note", headers, extra_headers=DELIVERY_HEADERS,
	) if key in DELIVERY_HEADERS)
	parsed = dict(history._source_rows("Delivery Note", book, columns=columns))
	rows = [(row["row"], parsed.get(row["row"], defaultdict(list))) for row in book["rows"]]
	scope = snapshot.get("companies")
	allowed_companies = scope or {company for company in companies if history._can_use_archive("Delivery Note", company)}
	projected = snapshot.get("visible_columns")
	if projected is not None:
		visible_rows = dict(history._source_rows("Delivery Note", book, columns=projected.items()))
		visible_customers = history._customers(visible_rows.items())
	for members in history._group_rows("Delivery Note", rows, companies, history._customers(rows)):
		company = next((member.company for member in members if member.company), "")
		if scope or frappe.session.user != "Administrator":
			if not history.group_in_company_scope(members, company, allowed_companies):
				continue
		elif company and company not in allowed_companies:
			continue
		customer = next((member.customer for member in members if member.customer), "")
		label = next((member.label for member in members if member.label), customer)
		group_rows = sorted((row for member in members for row in member.rows), key=lambda row: row[0])
		origins = tuple(index for index, _ in group_rows)
		number_values = (member.number for member in members)
		if projected is not None:
			group_rows = [(index, visible_rows.get(index, defaultdict(list))) for index in origins]
			customer_fields = {key: [value for _, fields in group_rows for value in fields[key]]
				for key in history.CUSTOMER_FIELDS}
			customer, label, _, _ = history._source_customer(customer_fields, visible_customers)
			number_values = (value for _, fields in group_rows for value in fields["custom_excel_delivery_no"])
		dates = {history._date(value) for _, row in group_rows for value in row["posting_date"]}
		day = next(iter(dates)) if len(dates) == 1 else None
		number, number_conflict = history._collapse(number_values)
		status, status_conflict = history._collapse(value for _, row in group_rows for value in row["status"])
		return_against, return_conflict = history._collapse(
			value for _, row in group_rows for value in row["return_against"]
		)
		lifecycle = document_state(group_rows)
		return_flags = {
			history._identity(value) for _, row in group_rows for value in row["is_return"]
		}
		is_return = (
			bool(return_flags & {"1", "true", "yes", "是", "退货"})
			or history._identity(status) in RETURN
			or bool(return_against)
		)
		parties = {history._identity(member.customer) for member in members if member.customer}
		review = (
			not (company and customer and day and number) or number_conflict or status_conflict
			or return_conflict or len(parties) > 1
			or (is_return and bool(return_flags & {"0", "false", "no", "否"}))
			or any(member.conflict or member.customer_conflict or member.unassigned for member in members)
		)
		lines = _archive_delivery_lines(group_rows)
		for line in lines:
			if line.qty is not None and is_return:
				line.qty = -abs(line.qty)
			elif line.qty is not None and line.qty < 0:
				line.review = True
		summary = {
			"source": "archive", "number": "", "original_number": number, "company": company, "date": day,
			"customer_name": label, "status": lifecycle or ("Return" if is_return else status),
			"review": review,
			"history": [{"row": origins[0], "source_hash": snapshot.state["source_hash"]}],
		}
		yield ArchivedDelivery(
			summary, origins, customer, lines,
			(number, customer, label, *(value for line in lines for value in (line.po_no, line.order_number))),
			not lifecycle, is_return=is_return, return_against=return_against,
		)


def trace_documents(records, task, doctype, *, extra_fields=()):
	"""Recognize only whole archive documents traced to one readable, finalized ERP record."""
	rows = defaultdict(set)
	for indexes, name in completed_documents(task).items():
		for index in indexes:
			rows[index].add(name)
	names = sorted({name for values in rows.values() for name in values})
	fields = {"company", "customer", "docstatus"}
	native = {}
	permitted = set(get_permitted_fields(doctype)) if names else set()
	if fields <= permitted:
		native = {doc.name: doc for doc in frappe.get_list(
			doctype, fields=["name", *sorted(fields), *(field for field in extra_fields if field in permitted)],
			filters={"name": ["in", names]}, page_length=0,
		)}
	linked, uncertain = {}, set()
	for record in records:
		parts = [rows[index] for index in record.origins]
		matches = set.union(*parts)
		if len(matches) == 1 and all(parts):
			name = next(iter(matches))
			doc = native.get(name)
			if not doc or doc.company != record.summary["company"] or (
				history._identity(doc.customer) != history._identity(record.customer)
			):
				uncertain.add(record.origins[0])
			elif doc.docstatus in (1, 2):
				linked[record.origins[0]] = doc
		elif matches:
			uncertain.add(record.origins[0])
	# Several source documents traced to one formal document need reconciliation.
	origins = defaultdict(list)
	for row, doc in linked.items():
		origins[doc.name].append(row)
	for group in origins.values():
		if len(group) > 1:
			for row in group:
				uncertain.add(row)
				del linked[row]
	return linked, uncertain


def review_overlaps(deliveries, snapshot):
	"""Guard against counting archive deliveries also present in the formal ledger."""
	if not deliveries:
		return {}
	linked, uncertain = trace_documents(
		deliveries, snapshot.task, "Delivery Note", extra_fields=("posting_date", "is_return", "return_against", "status"),
	)
	fields = set(get_permitted_fields("Delivery Note"))
	companies = {record.summary["company"] for record in deliveries if record.summary["company"]}
	numbers = {record.summary["original_number"] for record in deliveries if record.summary["original_number"]}
	matches = set()
	if numbers and companies and "company" in fields:
		number_fields = ["name"]
		if "custom_excel_delivery_no" in fields:
			number_fields.append("custom_excel_delivery_no")
		for doc in frappe.get_list(
			"Delivery Note", fields=["company", *number_fields],
			filters={"company": ["in", sorted(companies)], "docstatus": ["in", [1, 2]]},
			or_filters=[[field, "in", sorted(numbers)] for field in number_fields], page_length=0,
		):
			matches.update((doc.company, history._identity(doc.get(field))) for field in number_fields)
	for record in deliveries:
		row = record.origins[0]
		key = (record.summary["company"], history._identity(record.summary["original_number"]))
		if row not in linked and (row in uncertain or key in matches):
			record.summary["review"] = True
	return linked


def item_and_unit(line):
	return history._identity(line.item_code), history._identity(line.uom)


def _compatible_item(left, right):
	return all(not a or not b or a == b for a, b in zip(item_and_unit(left), item_and_unit(right), strict=True))


def _delivery_date(record):
	day = (record.posted or {}).get("posting_date") or record.summary["date"]
	return getdate(day) if day else None


def _references_agree(line, order, item):
	identity = history._identity
	posted = line.get("posted") or {}
	return (
		(not line.order_number or identity(line.order_number) in {identity(number) for number in order.numbers})
		and (not line.order_line or identity(line.order_line) == identity(item.order_line))
		and (not line.po_no or identity(line.po_no, field="po_no") == identity(order.po_no, field="po_no"))
		and (not posted.get("against_sales_order") or ("formal", posted["against_sales_order"]) == order.key)
		and (not posted.get("so_detail") or posted["so_detail"] == item.order_line)
	)


def _order_lines(record, line, by_order, by_line, po_companies):
	identity = history._identity
	scope = (record.summary["company"], identity(record.customer))
	posted = line.get("posted") or {}
	number = posted.get("against_sales_order") or line.order_number
	row_id = posted.get("so_detail") or line.order_line
	if number:
		orders = by_order[(*scope, "number", identity(number))]
	elif row_id:
		orders = by_line[(*scope, identity(row_id))].values()
	elif line.po_no and (po_companies is None or scope[0] in po_companies):
		orders = by_order[(*scope, "po", identity(line.po_no, field="po_no"))]
	else:
		orders = []
	referenced = [
		(order, item) for order in orders for item in order.lines
		if not row_id or identity(row_id) == identity(item.order_line)
	]
	options = [(order, item) for order, item in referenced if _compatible_item(line, item)]
	review = options or [(order, item) for order, item in referenced
		if row_id or not line.item_code or not item.item_code or identity(line.item_code) == identity(item.item_code)]
	return options, review


def _valid_target(record, line, order, item):
	day = _delivery_date(record)
	return (
		not (record.summary["review"] or line.review or order.review or item.get("review"))
		and line.qty is not None and item.qty is not None and item.qty > 0
		and item.item_code and (line.item_code or line.order_line or (line.get("posted") or {}).get("so_detail"))
		and line.uom and item.uom
		and _references_agree(line, order, item)
		and order.date and day and day >= order.date
	)


def _original_delivery(record, shipments):
	identity = history._identity
	numbers = {identity(number) for number in (
		record.return_against, (record.posted or {}).get("return_against"),
	) if number}
	if not numbers:
		return None, False
	scope = (record.summary["company"], identity(record.customer))
	sources = [shipments[(*scope, number)] for number in numbers]
	if any(len(source) != 1 for source in sources):
		return None, True
	original = sources[0][0]
	if not original.active or any(source[0] is not original for source in sources):
		return None, True
	return original, True


def _returned_line(record, line, original, matched, returned):
	"""Verify the return against the original shipment, including any separate order references."""
	if not original:
		return None, []
	original_date, return_date = _delivery_date(original), _delivery_date(record)
	lines = [source for source in original.lines if _compatible_item(line, source)]
	pairs = [(source, matched.get((original.origins[0], source.row))) for source in lines]
	known = [target for _, target in pairs if target]
	if len(known) != len(lines) or not original_date or not return_date or return_date < original_date:
		return None, known
	candidates = defaultdict(Decimal)
	for source, (order, item) in pairs:
		if _valid_target(record, line, order, item):
			candidates[(*order.key, item.row)] += source.qty
	if len(candidates) != 1:
		return None, known
	key, shipped_qty = next(iter(candidates.items()))
	balance_key = (original.origins[0], key)
	if returned[balance_key] - line.qty > shipped_qty:
		return None, known
	returned[balance_key] -= line.qty
	return next((order, item) for order, item in known if (*order.key, item.row) == key), known


def _delivery_evidence(record, line):
	summary = record.summary
	if record.posted:
		reference = {"source": "formal", "number": record.posted.name}
		if record.posted.get("read_only"):
			reference["read_only"] = True
	else:
		reference = {"source": "archive", "number": summary["original_number"], **summary["history"][0]}
	return {
		"reference": reference, "date": _delivery_date(record), "qty": line.qty, "uom": line.uom,
		"status": "Return" if record.is_return else (record.posted or {}).get("status") or summary["status"],
	}


def match_deliveries(deliveries, candidates, *, po_companies=None):
	"""Match once per source line, across orders before applying list filters."""
	identity = history._identity
	index = defaultdict(list)
	line_index = defaultdict(dict)
	for order in candidates:
		scope = (order.company, identity(order.customer))
		if order.po_no:
			index[(*scope, "po", identity(order.po_no, field="po_no"))].append(order)
		for number in {identity(value) for value in order.numbers if value}:
			index[(*scope, "number", number)].append(order)
		for item in order.lines:
			if item.order_line:
				line_index[(*scope, identity(item.order_line))][order.key] = order

	shipments = defaultdict(list)
	outgoing, returns = [], []
	for record in deliveries:
		if record.is_return:
			returns.append(record)
			continue
		outgoing.append(record)
		scope = (record.summary["company"], identity(record.customer))
		for number in {identity(value) for value in (
			record.summary["original_number"], (record.posted or {}).get("name"),
		) if value}:
			shipments[(*scope, number)].append(record)
	progress = defaultdict(lambda: frappe._dict(qty=None, review=False, deliveries=[]))
	matched, returned = {}, defaultdict(Decimal)
	returns.sort(key=lambda note: (_delivery_date(note) or date.min, note.origins[0]))
	for record in (*outgoing, *returns):
		if not record.active:
			continue
		original, has_reference = _original_delivery(record, shipments) if record.is_return else (None, False)
		for line in record.lines:
			options, review = _order_lines(record, line, index, line_index, po_companies)
			if has_reference:
				target, origin_targets = _returned_line(record, line, original, matched, returned)
				review = [*review, *origin_targets]
			else:
				target = options[0] if len(options) == 1 and _valid_target(record, line, *options[0]) else None
			if not target:
				line.review = True
				for order, item in review:
					progress[(*order.key, item.row)].review = True
				continue
			order, item = target
			line.order = order.reference
			line.matched_po = order.po_no
			matched[(record.origins[0], line.row)] = target
			# A posted line already linked to this row contributes to ERPNext's delivered quantity.
			posted_row = (line.get("posted") or {}).get("so_detail")
			if posted_row and posted_row == item.order_line and order.key[0] == "formal":
				continue
			entry = progress[(*order.key, item.row)]
			entry.qty = (entry.qty if entry.qty is not None else Decimal(0)) + line.qty
			entry.deliveries.append(_delivery_evidence(record, line))
	return progress
