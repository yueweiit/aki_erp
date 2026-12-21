"""A read-only, permission-aware list of current and archived Sales Orders."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date

import frappe
from frappe import _
from frappe.model import get_permitted_fields
from frappe.query_builder.functions import Cast, Lower
from frappe.utils import cint, getdate

from client_akivision.client_akivision.api import sales_import_history as archive
from client_akivision.client_akivision.api.sales_delivery_history import ITEM_HEADERS, ORDER_LINE_HEADERS
from client_akivision.client_akivision.api.sales_import_staging import completed_documents
from client_akivision.utils import sales_dashboard_history as history

DOCTYPE = "Sales Order"
ITEM_DOCTYPE = "Sales Order Item"
PAGE_SIZE = 20
TERMINAL_ORDER_STATUSES = ("Completed", "Closed", "Cancelled")
SEARCH_FIELDS = ("name", "po_no", "customer", "customer_name", "custom_excel_customer_code")
INDICATOR_FIELDS = (
	"docstatus", "advance_payment_status", "skip_delivery_note", "per_delivered", "per_billed", "delivery_date",
)
FORMAL_FIELDS = (
	*SEARCH_FIELDS, "company", "transaction_date", "status", "currency", "grand_total",
	"custom_sales_person", "custom_excel_sales_person", *INDICATOR_FIELDS,
)
AMOUNT_FIELDS = {"base_grand_total", "grand_total", "currency"}
ITEM_FIELDS = ("item_code", "item_name", "custom_excel_goods_name", "custom_external_model", "qty")
ITEM_MODEL_FIELDS = ("custom_internal_model", "custom_external_model")
ARCHIVE_DISPLAY_HEADERS = {
	**ITEM_HEADERS,
	**ORDER_LINE_HEADERS,
	"internal_model": ("内部机种", "内部型号", "内部机号", "items.custom_internal_model"),
	"external_model": ("外部型号", "items.custom_external_model", "custom_external_model"),
	"source_model": ("型号", "Model", "items.custom_excel_model"),
	"goods_name": ("货物名称", "Goods Name", "items.custom_excel_goods_name"),
	"item_name": ("物料名称", "商品名称", "产品名称", "Item Name", "Product Name", "items.item_name"),
	"sales_person": ("业务员", "业务人员", "Sales Person", "custom_excel_sales_person", "custom_sales_person"),
}


@dataclass
class ArchivedOrder:
	summary: dict
	origins: tuple[int, ...]
	customer: str
	search_values: tuple[str, ...]
	rows: tuple = ()
	source_review: bool = False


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
	return history.sales_order_workbook_groups(book, companies, display_headers=ARCHIVE_DISPLAY_HEADERS)


def _archive_po_columns(book):
	return {index for index, field in archive.source_columns(DOCTYPE, book["columns"]) if field == "po_no"}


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


def _archive_item_rows(rows):
	for index, row in rows:
		if any(row[key] for key in (
			"detail", "internal_model", "external_model", "source_model", "goods_name", "item_name",
			"item_code", "items.qty", "items.rate", "net_rate", "unclassified_rate",
		)):
			yield index, row


def _archived_items(rows, read_prices, zero_rates):
	items = []
	for index, row in _archive_item_rows(rows):
		item = {
			"internal_model": history._collapse(row["internal_model"])[0],
			"external_model": history._collapse(row["external_model"] or row["source_model"])[0],
			"goods_name": history._collapse(row["goods_name"] or row["item_name"])[0],
			"qty": history._single_amount(row["items.qty"]),
		}
		if read_prices:
			item["unit_price"] = 0 if index in zero_rates else history._single_amount(row["items.rate"])
		items.append(item)
	return items


def _archived_orders(book, state, read_amounts, *, read_prices, read_po_no=True):
	companies = {row.name: row.default_currency for row in frappe.get_all("Company", fields=["name", "default_currency"])}
	groups = list(_archive_groups(book, list(companies)))
	customers = _readable_customers({member.customer for group in groups for member in group if member.customer})
	currencies = set(frappe.get_all("Currency", pluck="name")) if read_amounts else set()
	confirmed_currency = archive.currency_confirmation(state)["currency"]
	blank_rates = {row["row"] for row in book["rows"] if row.get("blank_rate_columns")}
	# Search customer numbers separately, using only the visible number on the grouped order.
	po_columns = _archive_po_columns(book)
	raw_values = {row["row"]: row["values"] for row in book["rows"]}
	for members in groups:
		rows = sorted((row for member in members for row in member.rows), key=lambda row: row[0])
		origins = tuple(index for index, _ in rows)
		dates = {history._date(value) for _, row in rows for value in row["transaction_date"]}
		day = next(iter(dates)) if len(dates) == 1 else None
		company = next((member.company for member in members if member.company), "")
		party = next((member.customer for member in members if member.customer), "")
		customer = customers.get(party, {})
		label = next((member.label for member in members if member.label), party)
		po, po_conflict = history._collapse((member.number for member in members), field="po_no")
		original, original_conflict = history._collapse(value for _, row in rows for value in row["original_order_no"])
		code, code_conflict = history._collapse(value for _, row in rows for value in row["customer_code"])
		status, status_conflict = history._collapse(value for _, row in rows for value in row["status"])
		identity_review = (
			not (company and party and day and (po or original))
			or original_conflict or po_conflict or code_conflict
			or any(member.conflict or member.customer_conflict or member.unassigned for member in members)
		)
		amount, currency, zero_rates = None, "", set()
		if read_amounts and not identity_review:
			amount, currency, zero_rates = history._amount(
				rows, companies.get(company, ""), currencies, confirmed_currency,
				blank_rate_rows=blank_rates.intersection(origins),
			)
		price_currency = ""
		if read_prices:
			source_currency, currency_conflict = history._source_currency(rows)
			candidate = source_currency or confirmed_currency
			if not currency_conflict and candidate in currencies:
				price_currency = candidate
		summary = {
			"source": "archive", "number": "" if original_conflict else original,
			"po_no": po if read_po_no and not po_conflict else "",
			"customer_name": label, "customer_code": code or customer.get("custom_customer_code") or "",
			"company": company, "date": day, "status": "" if status_conflict else status,
			"amount": amount, "currency": currency, "amount_review": read_amounts and amount is None,
			"unit_price_currency": price_currency,
			"review": identity_review or status_conflict,
			"sales_person": list(dict.fromkeys(value for _, row in rows for value in row["sales_person"])),
			"items": _archived_items(rows, read_prices, zero_rates),
			"history": [{"row": origins[0], "source_hash": state["source_hash"]}],
		}
		search = tuple(value for index in origins for col, value in enumerate(raw_values[index])
			if value and col not in po_columns)
		yield ArchivedOrder(
			summary, origins, party, (*search, *(str(v) for v in customer.values() if v)),
			tuple(rows), source_review=summary["review"],
		)


def _select_archive(orders, term, company, first_date, last_date, *, po_no=""):
	po_no = history._identity(po_no, field="po_no")
	term = term.strip().lower()
	for order in orders:
		summary = order.summary
		day = summary["date"]
		if company and summary["company"] != company:
			continue
		if (first_date and (not day or day < first_date)) or (last_date and (not day or day > last_date)):
			continue
		number = history._identity(summary.get("po_no"), field="po_no")
		if po_no and po_no not in number:
			continue
		if term and term not in number and not any(term in str(value).lower() for value in order.search_values):
			continue
		yield order


def _contains_pattern(value):
	return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _text_filter(doctype, field, value):
	pattern = _contains_pattern(value)
	if frappe.db.db_type == "mariadb":
		# Unicode collations can also equate single symbols such as ① and 1.
		# Lower both operands before comparing bytes, keeping the original characters.
		return [Cast(Lower(frappe.qb.DocType(doctype)[field]), "BINARY"), "like", Lower(pattern)]
	return [field, "like", pattern]


def _formal_filters(fields, term, company, first_date, last_date, *, po_no=""):
	filters = []
	for field, operation, value in (
		("company", "=", company), ("transaction_date", ">=", first_date), ("transaction_date", "<=", last_date),
	):
		if value:
			# A filter on a restricted field must not reveal matches by the result count.
			filters.append([field, operation, value] if field in fields else ["name", "=", ""])
	if po_no:
		filters.append(_text_filter(DOCTYPE, "po_no", po_no) if "po_no" in fields else ["name", "=", ""])
	search = [_text_filter(DOCTYPE, field, term) for field in SEARCH_FIELDS if term and field in fields]
	if term and "customer" in fields:
		aliases = _customer_alias_fields()
		if aliases and (linked_customers := frappe.get_list("Customer", pluck="name", page_length=0,
			or_filters=[_text_filter("Customer", field, term) for field in aliases])):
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
				matches[(row.company, history._identity(row.po_no, field="po_no"))].add(history._identity(row.customer))
		for order in unresolved:
			key = (order.summary["company"], history._identity(order.summary["po_no"], field="po_no"))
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
	sales_person = row.get("custom_sales_person") or row.get("custom_excel_sales_person")
	return {
		"source": "formal", "number": row.name, "po_no": row.get("po_no") or "",
		"company": row.get("company") or "", "customer_name": row.get("customer_name") or row.get("customer") or "",
		"customer_code": row.get("custom_excel_customer_code") or customer.get("custom_customer_code") or "",
		"date": row.get("transaction_date"),
		"status": row.get("status") or "",
		"indicator": {field: row[field] for field in INDICATOR_FIELDS if field in row},
		"amount": row.get("grand_total") if read_amounts else None,
		"currency": (row.get("currency") or "") if read_amounts else "",
		"sales_person": [sales_person] if sales_person else [],
		"history": [ref for order in confirmed.get(row.name, ()) for ref in order.summary["history"]],
	}


def _readable_child_fields(doctype, parentfield, parenttype=DOCTYPE):
	meta = frappe.get_meta(parenttype)
	table = meta.get_field(parentfield)
	if not table or table.options != doctype:
		return set()
	if table.permlevel and table.permlevel not in meta.get_permlevel_access("read"):
		return set()
	if not frappe.has_permission(doctype, "read", parent_doctype=parenttype):
		return set()
	return set(get_permitted_fields(doctype, parenttype=parenttype))


def _order_children(doctype, parentfield, orders, fields, parenttype=DOCTYPE):
	# Only query children of orders already selected with the caller's list permissions.
	return frappe.get_list(doctype, parent_doctype=parenttype,
		filters={"parent": ["in", orders], "parenttype": parenttype, "parentfield": parentfield},
		fields=["parent", *fields], page_length=0, order_by="idx asc")


def _readable_item_models(codes):
	if not codes or not frappe.has_permission("Item", "read"):
		return {}
	permitted = set(get_permitted_fields("Item"))
	fields = [field for field in ITEM_MODEL_FIELDS if field in permitted]
	if not fields:
		return {}
	return {row.name: row for row in frappe.get_list(
		"Item", fields=["name", *fields], filters={"name": ["in", sorted(codes)]}, page_length=0,
	)}


@frappe.whitelist(methods=["GET"])
def product_progress(keyword: str):
	"""A bounded lookup. Keep the order query on the parent so its visibility rules apply."""
	from client_akivision.client_akivision.api.item_list import get_item_list_stock_context
	from client_akivision.utils.item_categories import product_table_filters

	_check_read()
	term = keyword.strip()
	if not term or len(term) > 140:
		frappe.throw(_("Enter a product code or model (up to 140 characters)."))
	frappe.has_permission("Item", "read", throw=True)
	allowed = set(get_permitted_fields("Item"))
	columns = [field for field in ("name", "item_name", *ITEM_MODEL_FIELDS) if field in allowed]
	pattern = _contains_pattern(term)
	products = frappe.get_list("Item", fields=columns, filters=product_table_filters("sellable"),
		or_filters=[[field, "like", pattern] for field in columns], order_by="name asc", page_length=21)
	codes = [row.name for row in products[:20]]
	stock = get_item_list_stock_context(item_codes=codes, include_zero_qty=1, view="sales_product",
		product_scope="sellable")["items"]
	orders = []
	permitted = set(get_permitted_fields(DOCTYPE))
	if stock and "item_code" in _readable_child_fields(ITEM_DOCTYPE, "items") and "status" in permitted:
		fields = [field for field in ("name", "po_no", "delivery_date", "per_delivered", "status")
			if field in permitted]
		orders = frappe.get_list(DOCTYPE, fields=[*fields, "items.item_code as product"],
			filters=[[ITEM_DOCTYPE, "item_code", "in", list(stock)], ["docstatus", "=", 1],
				["status", "not in", TERMINAL_ORDER_STATUSES]],
			distinct=True, order_by="delivery_date asc, name asc, product asc" if "delivery_date" in fields
			else "name asc, product asc", page_length=51)
	return {
		"products": [dict(row, warehouses=stock[row.name]["warehouses"], uom=stock[row.name]["stock_uom"])
			for row in products[:20] if row.name in stock],
		"orders": orders[:50], "more": len(products) > 20 or len(orders) > 50,
	}


def _inclusive_price_orders(names):
	tax_doctype = "Sales Taxes and Charges"
	permitted = _readable_child_fields(tax_doctype, "taxes")
	if "included_in_print_rate" not in permitted:
		return set()
	fields = [field for field in ("included_in_print_rate", "charge_type", "tax_amount") if field in permitted]
	inclusive = set(names)
	for row in _order_children(tax_doctype, "taxes", names, fields):
		# A zero fixed charge contributes zero to every item.
		zero_fixed_charge = row.get("charge_type") == "Actual" and row.get("tax_amount") == 0
		if not cint(row.get("included_in_print_rate")) and not zero_fixed_charge:
			inclusive.discard(row.parent)
	return inclusive


def _add_formal_details(rows, item_fields, read_prices):
	formal = {row["number"]: row for row in rows if row["source"] == "formal"}
	if not formal:
		return
	names = list(formal)
	for row in formal.values():
		row["items"] = []
	fields = [field for field in ITEM_FIELDS if field in item_fields]
	if read_prices:
		fields.append("rate")
	if fields:
		items = _order_children(ITEM_DOCTYPE, "items", names, fields)
		models = _readable_item_models({item.item_code for item in items if item.get("item_code")})
		inclusive = _inclusive_price_orders(names) if read_prices and items else set()
		for item in items:
			master = models.get(item.get("item_code"), {})
			detail = {
				"internal_model": master.get("custom_internal_model") or "",
				"external_model": item.get("custom_external_model") or master.get("custom_external_model") or "",
				"goods_name": item.get("custom_excel_goods_name") or item.get("item_name") or "",
				"qty": item.get("qty"),
			}
			if read_prices and item.parent in inclusive:
				detail["unit_price"] = item.get("rate")
			formal[item.parent]["items"].append(detail)

	without_salesperson = [name for name, row in formal.items() if not row["sales_person"]]
	if without_salesperson and "sales_person" in _readable_child_fields("Sales Team", "sales_team"):
		for member in _order_children("Sales Team", "sales_team", without_salesperson, ["sales_person"]):
			people = formal[member.parent]["sales_person"]
			if member.sales_person and member.sales_person not in people:
				people.append(member.sales_person)


def _sort_key(row):
	day = getdate(row["date"]) if row["date"] else date.min
	formal = row["source"] == "formal"
	# Preserve the database's name ordering within each formal date across pages.
	return day, formal, 0 if formal else row["history"][0]["row"]


@frappe.whitelist(methods=["GET"])
def get_orders(keyword: str = "", source: str = "all", company: str = "",
	from_date: str = "", to_date: str = "", start: int = 0, pending_only: int = 0, po_no: str = ""):
	_check_read()
	if source not in ("all", "formal", "archive"):
		frappe.throw(_("Invalid sales data source."))
	pending_only = cint(pending_only)
	if pending_only:
		source = "formal"
	term, start = (keyword or "").strip(), max(0, cint(start))
	po_no = (po_no or "").strip()
	first_date, last_date = _dates(from_date, to_date)
	fields = set(get_permitted_fields(DOCTYPE))
	read_po_no = "po_no" in fields
	read_amounts = AMOUNT_FIELDS <= fields
	item_fields = _readable_child_fields(ITEM_DOCTYPE, "items")
	read_prices = read_amounts and "rate" in item_fields
	filters, search = [], []
	if source != "archive":
		filters, search = _formal_filters(fields, term, company, first_date, last_date, po_no=po_no)
	if pending_only:
		if {"docstatus", "status"} <= fields:
			filters.extend([["docstatus", "in", [0, 1]], ["status", "not in", TERMINAL_ORDER_STATUSES]])
		else:
			filters.append(["name", "=", ""])
	historical, confirmed, unavailable = [], {}, False
	all_historical, task = [], None
	history_source = None
	if source != "formal" and (not po_no or read_po_no):
		try:
			history_source = archive.get_list_history_source(DOCTYPE)
			task, state = _archive_task(history_source)
			if state:
				_file_name, content = archive._workbook(task, state)
				book = archive._read_rows(content, limit=None, include_numbers=True, archive_doctype=DOCTYPE)
				all_historical = list(_archived_orders(book, state, read_amounts,
					read_prices=read_prices, read_po_no=read_po_no))
				historical = list(_select_archive(all_historical, term, company, first_date, last_date, po_no=po_no))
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
	page = rows[offset:offset + PAGE_SIZE]
	_add_formal_details(page, item_fields, read_prices)
	if task and any(row["source"] == "archive" for row in page):
		from client_akivision.client_akivision.api.unified_delivery_notes import add_archive_progress

		add_archive_progress(page, all_historical, task)
	return {"rows": page, "total": len(historical) + official_count,
		"page_size": PAGE_SIZE, "history_source": history_source, "history_unavailable": unavailable,
		"read_amounts": read_amounts, "read_prices": read_prices, "read_po_no": read_po_no}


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
			display = archive._display_archive_rows(book, DOCTYPE, state, rows)
			if "po_no" not in get_permitted_fields(DOCTYPE):
				hidden = _archive_po_columns(book)
				for entry in display:
					entry["values"] = ["" if i in hidden else value for i, value in enumerate(entry["values"])]
			return {
				"data_import": task.name, "file_name": file_name, "sheet": book["sheet"], "columns": book["columns"],
				"rows": display,
			}
	frappe.throw(_("This historical order was not found."), frappe.DoesNotExistError)
