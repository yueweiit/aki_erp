"""A read-only, permission-aware list of current and archived Sales Orders."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date

import frappe
from frappe import _
from frappe.model import get_permitted_fields
from frappe.utils import cint, getdate

from client_akivision.client_akivision.api import sales_import_history as archive
from client_akivision.client_akivision.api.sales_import_staging import completed_documents
from client_akivision.utils import sales_dashboard_history as history


DOCTYPE = "Sales Order"
PAGE_SIZE = 20
TERMINAL_ORDER_STATUSES = ("Completed", "Closed", "Cancelled")
SEARCH_FIELDS = ("name", "po_no", "customer", "customer_name", "custom_excel_customer_code")
INDICATOR_FIELDS = (
	"docstatus", "advance_payment_status", "skip_delivery_note", "per_delivered", "per_billed", "delivery_date",
)
FORMAL_FIELDS = (*SEARCH_FIELDS, "company", "transaction_date", "status", "currency", "grand_total", *INDICATOR_FIELDS)
AMOUNT_FIELDS = {"base_grand_total", "grand_total", "currency"}
ORIGINAL_ORDER_HEADERS = {
	"original_order_no": ("name", "编号", "ID", "销售订单编号", "原订单编号", "Original Sales Order No", "Sales Order ID"),
}


@dataclass
class ArchivedOrder:
	summary: dict
	origins: tuple[int, ...]
	customer: str
	search_values: tuple[str, ...]


def _check_read():
	if not frappe.has_permission(DOCTYPE, "read"):
		frappe.throw(_("You are not permitted to view these sales documents."), frappe.PermissionError)


def _dates(from_date, to_date):
	try:
		start = date.fromisoformat(from_date) if from_date else None
		end = date.fromisoformat(to_date) if to_date else None
	except ValueError:
		frappe.throw(_("Choose a valid order date range."))
	if start and end and start > end:
		frappe.throw(_("Choose a valid order date range."))
	return start, end


def _archive_task(source):
	if source and source["archived"]:
		task = archive._task(source["data_import"])
		state = archive.state_of(task)
		if state:
			return task, state
	return None, None


def _archive_groups(book, companies):
	headers = book["columns"]
	columns = archive.source_columns(DOCTYPE, headers, extra_headers=ORIGINAL_ORDER_HEADERS)
	# A line ID in a child table is not the original order number.
	columns = [(index, key) for index, key in columns if key != "original_order_no"
		or not archive.TABLE_SUFFIX.search(archive.FIELD_SUFFIX.sub("", headers[index]))]
	parsed = dict(history._source_rows(DOCTYPE, book, columns=columns))
	rows = [(row["row"], parsed.get(row["row"], defaultdict(list))) for row in book["rows"]]
	return history._group_rows(DOCTYPE, rows, companies, history._customers(rows), original_number_field="original_order_no")


def _customer_alias_fields():
	if not frappe.has_permission("Customer", "read"):
		return []
	permitted = get_permitted_fields("Customer")
	return [field for field in ("customer_name", "custom_customer_code") if field in permitted]


def _readable_customers(ids):
	"""Enrich aliases only from Customer records the caller can read."""
	if not ids:
		return {}
	fields = _customer_alias_fields()
	if not fields:
		return {}
	return {row.name: row for row in frappe.get_list(
		"Customer", fields=["name", *fields], filters={"name": ["in", sorted(ids)]}, page_length=0,
	)}


def _archived_orders(book, state, read_amounts):
	companies = {row.name: row.default_currency for row in frappe.get_all("Company", fields=["name", "default_currency"])}
	groups = list(_archive_groups(book, list(companies)))
	customers = _readable_customers({member.customer for group in groups for member in group if member.customer})
	currencies = set(frappe.get_all("Currency", pluck="name")) if read_amounts else set()
	confirmed_currency = archive.currency_confirmation(state)["currency"]
	blank_rates = {row["row"] for row in book["rows"] if row.get("blank_rate_columns")}
	raw_values = {row["row"]: row["values"] for row in book["rows"]}
	for members in groups:
		rows = [row for member in members for row in member.rows]
		origins = tuple(sorted(index for index, _ in rows))
		dates = {history._date(value) for _, row in rows for value in row["transaction_date"]}
		day = next(iter(dates)) if len(dates) == 1 else None
		company = next((member.company for member in members if member.company), "")
		party = next((member.customer for member in members if member.customer), "")
		customer = customers.get(party, {})
		label = next((member.label for member in members if member.label), party)
		po, po_conflict = history._collapse(member.number for member in members)
		original, original_conflict = history._collapse(value for _, row in rows for value in row["original_order_no"])
		code, code_conflict = history._collapse(value for _, row in rows for value in row["customer_code"])
		status, status_conflict = history._collapse(value for _, row in rows for value in row["status"])
		identity_review = (
			not (company and party and day and (po or original))
			or original_conflict or po_conflict or code_conflict
			or any(member.conflict or member.customer_conflict or member.unassigned for member in members)
		)
		amount, currency = None, ""
		if read_amounts and not identity_review:
			amount, currency, _ = history._amount(
				rows, companies.get(company, ""), currencies, confirmed_currency,
				blank_rate_rows=blank_rates.intersection(origins),
			)
		summary = {
			"source": "archive", "number": "" if original_conflict else original, "po_no": "" if po_conflict else po,
			"customer_name": label, "customer_code": code or customer.get("custom_customer_code") or "",
			"company": company, "date": day, "status": "" if status_conflict else status,
			"amount": amount, "currency": currency, "amount_review": read_amounts and amount is None,
			"review": identity_review or status_conflict,
			"history": [{"row": origins[0], "source_hash": state["source_hash"]}],
		}
		search = tuple(value for index in origins for value in raw_values[index] if value)
		yield ArchivedOrder(summary, origins, party, (*search, *(str(v) for v in customer.values() if v)))


def _select_archive(orders, term, company, first_date, last_date):
	for order in orders:
		summary = order.summary
		day = summary["date"]
		if company and summary["company"] != company:
			continue
		if (first_date and (not day or day < first_date)) or (last_date and (not day or day > last_date)):
			continue
		if term and not any(term in history._identity(value) for value in order.search_values):
			continue
		yield order


def _formal_filters(fields, term, company, first_date, last_date):
	filters = []
	for field, operation, value in (
		("company", "=", company), ("transaction_date", ">=", first_date), ("transaction_date", "<=", last_date),
	):
		if value:
			# A filter on a restricted field must not reveal matches by the result count.
			filters.append([field, operation, value] if field in fields else ["name", "=", ""])
	pattern = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
	search = [[field, "like", pattern] for field in SEARCH_FIELDS if term and field in fields]
	if term and "customer" in fields:
		aliases = _customer_alias_fields()
		if aliases and (linked_customers := frappe.get_list("Customer", pluck="name", page_length=0,
			or_filters=[[field, "like", pattern] for field in aliases])):
			search.append(["customer", "in", linked_customers])
	return filters, search


def _link_archive_orders(orders, task, fields, filters, search, *, collapse=True):
	if not orders:
		return [], {}
	mapped_rows = defaultdict(set)
	for origins, name in completed_documents(task).items():
		for row in origins:
			mapped_rows[row].add(name)

	linked = defaultdict(list)
	for order in orders:
		names = [mapped_rows[row] for row in order.origins]
		name_set = set.union(*names)
		if len(name_set) == 1 and all(names):
			linked[next(iter(name_set))].append(order)
		elif name_set:
			order.summary["review"] = True

	confirmed = {}
	if linked:
		visible = frappe.get_list(DOCTYPE, pluck="name", page_length=0,
			filters=[["name", "in", sorted(linked)], ["docstatus", "in", [1, 2]]])
		confirmed = {name: linked[name] for name in visible}
	resolved = {order.origins[0] for records in confirmed.values() for order in records}
	unresolved = [order for order in orders if order.origins[0] not in resolved]

	if {"company", "customer", "po_no"} <= fields:
		numbers = {order.summary["po_no"] for order in unresolved if order.summary["po_no"]}
		matches = defaultdict(set)
		if numbers:
			for row in frappe.get_list(DOCTYPE, fields=["company", "customer", "po_no"], page_length=0,
				filters={"po_no": ["in", sorted(numbers)]}):
				matches[(row.company, history._identity(row.po_no))].add(history._identity(row.customer))
		for order in unresolved:
			key = (order.summary["company"], history._identity(order.summary["po_no"]))
			if history._identity(order.customer) in matches[key]:
				order.summary["review"] = True
	if not collapse or not confirmed:
		return orders, {}
	if filters or search:
		# Keep the archive row when its linked order is outside the current results.
		matched = frappe.get_list(DOCTYPE, pluck="name", page_length=0, or_filters=search,
			filters=[*filters, ["name", "in", sorted(confirmed)], ["docstatus", "in", [1, 2]]])
		confirmed = {name: confirmed[name] for name in matched}
	collapsed = {order.origins[0] for records in confirmed.values() for order in records}
	return [order for order in orders if order.origins[0] not in collapsed], confirmed


def _formal_summary(row, confirmed, customers, read_amounts):
	customer = customers.get(row.get("customer"), {})
	return {
		"source": "formal", "number": row.name, "po_no": row.get("po_no") or "",
		"company": row.get("company") or "", "customer_name": row.get("customer_name") or row.get("customer") or "",
		"customer_code": row.get("custom_excel_customer_code") or customer.get("custom_customer_code") or "",
		"date": row.get("transaction_date"),
		"status": row.get("status") or "",
		"indicator": {field: row[field] for field in INDICATOR_FIELDS if field in row},
		"amount": row.get("grand_total") if read_amounts else None,
		"currency": (row.get("currency") or "") if read_amounts else "",
		"history": [ref for order in confirmed.get(row.name, ()) for ref in order.summary["history"]],
	}


def _sort_key(row):
	day = getdate(row["date"]) if row["date"] else date.min
	formal = row["source"] == "formal"
	# Preserve the database's name ordering within each formal date across pages.
	return day, formal, 0 if formal else row["history"][0]["row"]


@frappe.whitelist(methods=["GET"])
def get_orders(keyword: str = "", source: str = "all", company: str = "",
	from_date: str = "", to_date: str = "", start: int = 0, pending_only: int = 0):
	_check_read()
	if source not in ("all", "formal", "archive"):
		frappe.throw(_("Invalid sales data source."))
	pending_only = cint(pending_only)
	if pending_only:
		source = "formal"
	term, start = history._identity(keyword), max(0, cint(start))
	first_date, last_date = _dates(from_date, to_date)
	fields = set(get_permitted_fields(DOCTYPE))
	read_amounts = AMOUNT_FIELDS <= fields
	filters, search = _formal_filters(fields, term, company, first_date, last_date) if source != "archive" else ([], [])
	if pending_only:
		if {"docstatus", "status"} <= fields:
			filters.extend([["docstatus", "in", [0, 1]], ["status", "not in", TERMINAL_ORDER_STATUSES]])
		else:
			filters.append(["name", "=", ""])
	historical, confirmed, unavailable = [], {}, False
	history_source = None
	if source != "formal":
		try:
			history_source = archive.get_list_history_source(DOCTYPE)
			task, state = _archive_task(history_source)
			if state:
				_, content = archive._workbook(task, state)
				book = archive._read_rows(content, limit=None, include_numbers=True, archive_doctype=DOCTYPE)
				historical = list(_select_archive(_archived_orders(book, state, read_amounts),
					term, company, first_date, last_date))
				historical, confirmed = _link_archive_orders(historical, task, fields, filters, search,
					collapse=source == "all")
		except frappe.PermissionError:
			frappe.clear_last_message()
			historical, history_source = [], None
		except (frappe.ValidationError, frappe.DoesNotExistError, OSError):
			frappe.clear_last_message()
			historical, unavailable = [], True

	rows = [order.summary for order in historical]
	official_count = 0
	skipped = 0
	if source != "archive":
		official_count = frappe.get_list(DOCTYPE, fields=[{"COUNT": "name", "as": "total"}],
			filters=filters, or_filters=search, order_by="", page_length=1)[0].total
		# At most len(rows) archive entries can precede a formal row on this page.
		skipped = max(0, start - len(rows))
		visible_fields = fields if read_amounts else fields - AMOUNT_FIELDS
		fieldnames = [field for field in FORMAL_FIELDS if field == "name" or field in visible_fields]
		if skipped < official_count:
			formal = frappe.get_list(DOCTYPE, fields=fieldnames, filters=filters, or_filters=search,
				order_by="transaction_date desc, name desc" if "transaction_date" in fields else "name desc",
				start=skipped, page_length=start - skipped + PAGE_SIZE)
			customers = _readable_customers({row.customer for row in formal
				if row.get("customer") and not row.get("custom_excel_customer_code")})
			rows.extend(_formal_summary(row, confirmed, customers, read_amounts) for row in formal)
	rows.sort(key=_sort_key, reverse=True)
	offset = start - skipped
	return {"rows": rows[offset:offset + PAGE_SIZE], "total": len(historical) + official_count,
		"page_size": PAGE_SIZE, "history_source": history_source, "history_unavailable": unavailable,
		"read_amounts": read_amounts}


@frappe.whitelist(methods=["GET"])
def get_archived_order(row: int, source_hash: str):
	_check_read()
	task, state = _archive_task(archive.get_list_history_source(DOCTYPE))
	if not state:
		frappe.throw(_("Historical records are unavailable for this import task."), frappe.PermissionError)
	if state["source_hash"] != source_hash:
		frappe.throw(_("The archived workbook has changed. Refresh the order list."))
	file_name, content = archive._workbook(task, state)
	book = archive._read_rows(content, limit=None, include_numbers=True, archive_doctype=DOCTYPE)
	groups = _archive_groups(book, frappe.get_all("Company", pluck="name"))
	for members in groups:
		origins = {index for member in members for index, _ in member.rows}
		if min(origins) == row:
			rows = [entry for entry in book["rows"] if entry["row"] in origins]
			return {
				"data_import": task.name, "file_name": file_name, "sheet": book["sheet"], "columns": book["columns"],
				"rows": archive._display_archive_rows(book, DOCTYPE, state, rows),
			}
	frappe.throw(_("This historical order was not found."), frappe.DoesNotExistError)
