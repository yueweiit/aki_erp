"""A read-only, permission-aware list of current and archived Sales Orders."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from unicodedata import normalize

import frappe
from frappe import _
from frappe.model import get_permitted_fields
from frappe.query_builder.functions import Cast, Coalesce, Lower
from frappe.utils import cint, flt, getdate
from pypika.terms import Criterion

from client_akivision.client_akivision.api import sales_import_history as archive
from client_akivision.client_akivision.api.sales_delivery_history import ITEM_HEADERS, ORDER_LINE_HEADERS
from client_akivision.client_akivision.api.sales_import_staging import completed_documents
from client_akivision.utils import amount_protection, fulfilment_tasks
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
	"delivery_date": ("订单交货日期", "订单交期", "交货日期", "Delivery Date"),
}
ARCHIVE_FIELDS = {
	**{key: key for key in ("company", "customer", "customer_name", "docstatus", "status",
		"po_no", "transaction_date", "delivery_date")},
	"customer_code": "custom_excel_customer_code",
	"original_order_no": "name",
	"item_code": "items.item_code",
	"item_name": "items.item_name",
	"goods_name": "items.custom_excel_goods_name",
	"internal_model": "items.custom_internal_model",
	"external_model": "items.custom_external_model",
	"source_model": "items.custom_excel_model",
	"items.qty": "items.qty",
	"uom": "items.uom",
	"order_line": "items.name",
}
ARCHIVE_AMOUNTS = {
	**{key: key for key in AMOUNT_FIELDS},
	"unclassified_total": "total",
	"items.rate": "items.rate",
	"unclassified_rate": "items.rate",
	"net_rate": "items.net_rate",
	"gross_amount": "items.amount",
	"net_amount": "items.net_amount",
	"unclassified_amount": "items.amount",
	"line_tax": "items.tax_amount",
}


@dataclass
class ArchivedOrder:
	summary: dict
	origins: tuple[int, ...]
	customer: str
	search_values: tuple[str, ...]
	rows: tuple = ()
	source_review: bool = False


@dataclass
class SalesOrderArchive:
	source: dict | None
	task: object | None
	state: dict | None
	companies: frozenset[str] | None = None

	def read(self):
		if self.companies is None:
			return archive._workbook(self.task, self.state)

		def read_attachment(task, state):
			file = archive._bound_archive_attachment(task, state)
			return file.file_name, file.get_content(encodings=())

		# The approved company scope authorizes the sales-order view of this sealed archive.
		return archive._sealed_workbook(self.task, self.state, read_attachment)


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


def _order_archive(source):
	task, state = _archive_task(source)
	companies = history.sales_lead_archive_companies()
	if not companies or (state and any(history._can_use_archive(DOCTYPE, company) for company in companies)):
		return SalesOrderArchive(source, task, state)

	if not state and (name := archive._configured_task_name(DOCTYPE)):
		task = frappe.get_doc("Data Import", name)
		if archive._matches_task(task):
			state = archive.state_of(task)
	if not state:
		return SalesOrderArchive(source, None, None)

	return SalesOrderArchive({"archived": True, "can_archive": False}, task, state, companies)


def _archive_groups(book, companies):
	return history.sales_order_workbook_groups(book, companies, display_headers=ARCHIVE_DISPLAY_HEADERS)


def _archive_group_visible(members, company, companies, *, scoped):
	if not scoped:
		return company in companies or (not company and frappe.session.user == "Administrator")
	if company not in companies:
		return False
	# Reject mixed or unresolved source companies even if grouping matched the order number.
	company_key = history._identity(company)
	return all(member.resolved_company == company and all(
		history._identity(value) == company_key for _, fields in member.rows for value in fields["company"]
	) for member in members)


def _restricted_columns(book, doctype, *, read_po_no, read_prices, read_amounts, read_sales_person=True,
	read_delivery_date=True):
	"""Use the same column mask for keyword search and the original-row dialog."""
	extra = {**ARCHIVE_DISPLAY_HEADERS, "po_no": archive.ORDER_HEADERS["po_no"]}
	columns = dict(archive.source_columns(doctype, book["columns"], extra_headers=extra))
	hidden = set()
	for index, title in enumerate(book["columns"]):
		key = columns.get(index)
		if ((key == "po_no" and not read_po_no) or (key == "sales_person" and not read_sales_person)
			or (key == "delivery_date" and not read_delivery_date)):
			hidden.add(index)
		if not (read_prices and read_amounts):
			# A source file can also include nonstandard financial columns without a field ID.
			if key not in {"company", "customer", "customer_name", "customer_code", "po_no", "status",
				"docstatus", "transaction_date", "posting_date", "delivery_date", "sales_person",
				"item_code", "goods_name", "item_name", "internal_model", "external_model", "source_model",
				"items.qty", "uom", "custom_excel_delivery_no", "currency"} and title.strip() not in {
				"原表备注", "备注", "Remarks", "编号", "原订单编号",
			}:
				hidden.add(index)
	return hidden


def _order_archive_columns(book, fields, item_fields, *, read_sales_person, read_amounts):
	"""Resolve approved spreadsheet columns to the same fields used by system orders."""
	permitted = fields | {f"items.{field}" for field in item_fields}
	if read_amounts and "items.tax_amount" in permitted and "total_taxes_and_charges" in fields:
		# Taxes without a document/line qualifier can describe either amount.
		permitted.add("unclassified_tax")
	if read_sales_person:
		permitted.add("sales_person")
	# Internal models in older sheets refer to the linked Item field.
	if ("item_code" in item_fields and not frappe.get_meta(ITEM_DOCTYPE).has_field("custom_internal_model")
		and frappe.has_permission("Item", "read") and "custom_internal_model" in get_permitted_fields("Item")):
		permitted.add("items.custom_internal_model")

	requirements = {**ARCHIVE_FIELDS, "sales_person": "sales_person"}
	if read_amounts:
		requirements.update(ARCHIVE_AMOUNTS, unclassified_tax="unclassified_tax")
	extra = {**ARCHIVE_DISPLAY_HEADERS, **history.ORIGINAL_ORDER_HEADERS}
	visible = {}
	for index, key in archive.source_columns(DOCTYPE, book["columns"], extra_headers=extra):
		required = requirements.get(key)
		if required not in permitted:
			continue
		title = normalize("NFKC", book["columns"][index]).strip()
		explicit = archive.FIELD_SUFFIX.search(title)
		if explicit:
			field = explicit[1].lower()
			if "." not in field and required.startswith("items."):
				field = f"items.{field}"
			if field not in permitted:
				continue
		if key in ("original_order_no", "delivery_date") and not history._is_order_date_header(title):
			continue
		visible[index] = key
	return visible


def _display_rows(book, doctype, state, rows, permissions):
	display = archive._display_archive_rows(book, doctype, state, rows)
	hidden = _restricted_columns(book, doctype, **permissions)
	if hidden:
		for entry in display:
			entry["values"] = ["" if i in hidden else value for i, value in enumerate(entry["values"])]
			if "zero_rate_columns" in entry:
				entry["zero_rate_columns"] = [i for i in entry["zero_rate_columns"] if i not in hidden]
	return display


def _project_archive_detail(book, state, rows, columns):
	visible = {index: position for position, index in enumerate(columns)}
	display = archive._display_archive_rows(book, DOCTYPE, state, rows)
	for entry in display:
		entry["values"] = [entry["values"][index] for index in visible]
		if "zero_rate_columns" in entry:
			entry["zero_rate_columns"] = [visible[i] for i in entry["zero_rate_columns"] if i in visible]
	return [book["columns"][index] for index in visible], display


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


def _archived_orders(book, state, read_amounts, *, read_prices, read_po_no=True, read_sales_person=True,
	read_delivery_date=True, supervisor_companies=None, visible_columns=None, parent_fields=frozenset(),
	require_verified_company=False):
	companies = {row.name: row.default_currency for row in frappe.get_all("Company", fields=["name", "default_currency"])}
	groups = list(_archive_groups(book, list(companies)))
	projected = visible_columns is not None
	visible_fields = set(visible_columns.values()) if projected else set()
	customers = {}
	if not projected or "customer" in visible_fields:
		customers = _readable_customers({member.customer for group in groups for member in group if member.customer})
	if projected:
		customers = {name: {field: value for field, value in row.items() if field in parent_fields}
			for name, row in customers.items()}
	currencies = set(frappe.get_all("Currency", pluck="name")) if read_amounts else set()
	confirmed_currency = archive.currency_confirmation(state)["currency"]
	blank_rates = {row["row"] for row in book["rows"] if row.get("blank_rate_columns")}
	# Search customer numbers separately, using only the visible number on the grouped order.
	if projected:
		visible_rows = dict(history._source_rows(DOCTYPE, book, columns=visible_columns.items()))
		search_columns = {index for index, key in visible_columns.items() if key != "po_no"}
		visible_blank_rates = {row["row"] for row in book["rows"] if any(
			visible_columns.get(index) in ("items.rate", "net_rate", "unclassified_rate")
			for index in row.get("blank_rate_columns", ())
		)}
	else:
		hidden = _restricted_columns(book, DOCTYPE, read_po_no=False, read_prices=read_prices,
			read_amounts=read_amounts, read_sales_person=read_sales_person, read_delivery_date=read_delivery_date)
		search_columns = set(range(len(book["columns"]))) - hidden
	allowed = supervisor_companies
	if allowed is None:
		allowed = {name for name in companies if history._can_use_archive(DOCTYPE, name)}
	raw_values = {row["row"]: row["values"] for row in book["rows"]}
	for members in groups:
		rows = sorted((row for member in members for row in member.rows), key=lambda row: row[0])
		origins = tuple(index for index, _ in rows)
		dates = {history._date(value) for _, row in rows for value in row["transaction_date"]}
		day = next(iter(dates)) if len(dates) == 1 else None
		company = next((member.company for member in members if member.company), "")
		if not _archive_group_visible(members, company, allowed,
			scoped=supervisor_companies is not None or require_verified_company):
			continue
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

		if projected:
			# Keep the original group and its authorized header total intact.
			# Project individual values before returning or searching the order.
			rows = [(index, visible_rows.get(index, defaultdict(list))) for index in origins]
			values = {key: [value for _, row in rows for value in row[key]] for key in (
				"original_order_no", "po_no", "customer_name", "customer", "customer_code", "transaction_date", "status",
			)}
			original, original_conflict = history._collapse(values["original_order_no"])
			po, po_conflict = history._collapse(values["po_no"], field="po_no")
			label = history._collapse(values["customer_name"] or values["customer"])[0]
			code = history._collapse(values["customer_code"])[0]
			status, status_conflict = history._collapse(values["status"])
			dates = {history._date(value) for value in values["transaction_date"]}
			day = next(iter(dates)) if len(dates) == 1 else None
			zero_rates &= visible_blank_rates
		summary = {
			"source": "archive", "number": "" if original_conflict else original,
			"po_no": po if read_po_no and not po_conflict else "",
			"customer_name": label, "customer_code": code or customer.get("custom_customer_code") or "",
			"company": company if not projected or "company" in parent_fields else "",
			"date": day, "status": "" if status_conflict else status,
			"amount": amount, "currency": currency, "amount_review": read_amounts and amount is None,
			"unit_price_currency": price_currency,
			"review": identity_review or status_conflict,
			"sales_person": list(dict.fromkeys(value for _, row in rows for value in row["sales_person"])) if read_sales_person else [],
			"items": _archived_items(rows, read_prices, zero_rates),
			"history": [{"row": origins[0], "source_hash": state["source_hash"]}],
		}
		if read_delivery_date:
			due = {history._date(value) for _, row in rows for value in row["delivery_date"]}
			summary["delivery_date"] = next(iter(due)) if len(due) == 1 else None
		search = tuple(value for index in origins for col, value in enumerate(raw_values[index])
			if value and col in search_columns)
		yield ArchivedOrder(
			summary, origins, party, (*search, *(str(v) for v in customer.values() if v)),
			tuple(rows), source_review=summary["review"],
		)


def _select_archive(orders, term, company, first_date, last_date, *, po_no="", sales_person=""):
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
		if sales_person and not any(sales_person.lower() in v.lower() for v in summary.get("sales_person", [])):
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


def _contains(doctype, field, value):
	column, _, pattern = _text_filter(doctype, field, value)
	if isinstance(column, str):
		return frappe.qb.DocType(doctype)[field].ilike(pattern)
	return column.like(pattern)


def _matching_item_parents(doctype, fields, term):
	"""Match permitted line fields before pagination, without joining duplicate parent rows."""
	child_type = doctype + " Item"
	child = frappe.qb.DocType(child_type)
	keys = ["item_code", "item_name", "custom_external_model"]
	if doctype == DOCTYPE:
		keys.append("custom_excel_goods_name")
	matches = [_contains(child_type, key, term) for key in keys if key in fields]
	if "item_code" in fields and frappe.has_permission("Item", "read"):
		permitted = set(get_permitted_fields("Item"))
		for field in ITEM_MODEL_FIELDS:
			if field not in permitted:
				continue
			codes = frappe.qb.get_query("Item", fields=["name"], ignore_permissions=False).where(
				_contains("Item", field, term)
			)
			match = child.item_code.isin(codes)
			if field == "custom_external_model" and field in fields:
				match &= Coalesce(child[field], "") == ""
			matches.append(match)
	if not matches:
		return None
	parents = frappe.qb.get_query(child_type, parent_doctype=doctype, fields=["parent"],
		ignore_permissions=False, filters={"parenttype": doctype, "parentfield": "items"})
	return frappe.qb.DocType(doctype).name.isin(parents.where(Criterion.any(matches)))


def _owner_export_total(doctype, filters, search, formal_count, export_filters):
	"""Only owner-limited exports need a separate count. The screen can include other people's records."""
	if export_filters is not None or frappe.permissions.can_export(doctype):
		return None
	if not frappe.permissions.can_export(doctype, is_owner=True) or not formal_count:
		return 0
	from client_akivision.utils.access_policy_output import export_permission_filters

	return frappe.get_list(doctype, fields=[{"COUNT": "name", "as": "total"}],
		filters=[*filters, *export_permission_filters(doctype)], or_filters=search,
		order_by="", page_length=1)[0].total


def _sales_person_filter(fields, value, team_readable):
	# Use the same precedence as the displayed value, without multiplying orders by team size.
	table = frappe.qb.DocType(DOCTYPE)
	conditions, missing = [], []
	for key in ("custom_sales_person", "custom_excel_sales_person"):
		if key in fields:
			conditions.append(Criterion.all([*missing, _contains(DOCTYPE, key, value)]))
			missing.append(table[key].isnull() | (table[key] == ""))
	if team_readable:
		team = frappe.get_list("Sales Team", parent_doctype=DOCTYPE, fields=["parent"], filters=[
			["parenttype", "=", DOCTYPE], ["parentfield", "=", "sales_team"],
			_text_filter("Sales Team", "sales_person", value),
		], order_by="", page_length=0, run=False)
		conditions.append(Criterion.all([*missing, table.name.isin(team)]))
	return Criterion.any(conditions) if conditions else ["name", "=", ""]


def _keyword_matches(doctype, term, fields, header_keys, item_fields, *, extra=()):
	# Frappe applies a bare subquery criterion in or_filters as an AND. Group the whole
	# expression explicitly so header, customer, item and linked matches are alternatives.
	matches = [_contains(doctype, key, term) for key in header_keys if key in fields]
	matches.extend(extra)
	items = _matching_item_parents(doctype, item_fields, term)
	if items is not None:
		matches.append(items)
	aliases = _customer_alias_fields() if "customer" in fields else []
	if aliases and (customers := frappe.get_list("Customer", pluck="name", page_length=0,
		or_filters=[_text_filter("Customer", field, term) for field in aliases])):
		matches.append(frappe.qb.DocType(doctype).customer.isin(customers))
	return [Criterion.any(matches)] if matches else [["name", "=", ""]]


def _formal_filters(fields, term, company, first_date, last_date, *, po_no="", item_fields=()):
	filters = []
	for field, operation, value in (
		("company", "=", company), ("transaction_date", ">=", first_date), ("transaction_date", "<=", last_date),
	):
		if value:
			# A filter on a restricted field must not reveal matches by the result count.
			filters.append([field, operation, value] if field in fields else ["name", "=", ""])
	if po_no:
		filters.append(_text_filter(DOCTYPE, "po_no", po_no) if "po_no" in fields else ["name", "=", ""])
	search = _keyword_matches(DOCTYPE, term, fields, SEARCH_FIELDS, item_fields) if term else []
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


def _display_status(row, today):
	"""Mirror ERPNext's Sales Order indicator using only fields visible to this reader."""
	state, status = row.get("indicator") or {}, row.get("status")
	if (not status or state.get("docstatus") != 1
		or status in (*TERMINAL_ORDER_STATUSES, "On Hold")):
		return status
	if state.get("advance_payment_status") == "Requested":
		return "To Pay"
	if not {"advance_payment_status", "skip_delivery_note", "per_delivered", "delivery_date"} <= state.keys():
		return status
	skip = cint(state["skip_delivery_note"])
	delivered = flt(state["per_delivered"])
	if not skip and delivered < 100 and state["delivery_date"] and getdate(state["delivery_date"]) < today:
		return "Overdue"
	if row.get("amount") is None or "per_billed" not in state:
		return status
	to_bill = flt(state["per_billed"]) < 100
	if not skip and delivered < 100:
		return "To Deliver and Bill" if row["amount"] and to_bill else "To Deliver"
	if to_bill and (skip or (delivered == 100 and row["amount"])):
		return "To Bill"
	return status


def _formal_summary(row, confirmed, customers, read_amounts):
	customer = customers.get(row.get("customer"), {})
	sales_person = row.get("custom_sales_person") or row.get("custom_excel_sales_person")
	return {
		"source": "formal", "number": row.name, "po_no": row.get("po_no") or "",
		"company": row.get("company") or "", "customer_name": row.get("customer_name") or row.get("customer") or "",
		"customer_code": row.get("custom_excel_customer_code") or customer.get("custom_customer_code") or "",
		"date": row.get("transaction_date"),
		"delivery_date": row.get("delivery_date"),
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
	today = getdate()
	for row in formal.values():
		row["items"] = []
		row["display_status"] = _display_status(row, today)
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
	from_date: str = "", to_date: str = "", start: int = 0, pending_only: int = 0, po_no: str = "",
	sales_person: str = "", task_view: str = "", review_only: int = 0):
	return _query_orders(keyword, source, company, from_date, to_date, start, pending_only, po_no,
		sales_person, task_view, review_only=review_only)


def _query_orders(keyword="", source="all", company="", from_date="", to_date="", start=0,
	pending_only=0, po_no="", sales_person="", task_view="", *, export_filters=None, review_only=0):
	_check_read()
	limit = _page_size(export_filters)
	if source not in ("all", "formal", "archive"):
		frappe.throw(_("Invalid sales data source."))
	pending_only = cint(pending_only)
	if pending_only or task_view or cint(review_only):
		source = "formal"
	term, start = (keyword or "").strip(), max(0, cint(start))
	po_no = (po_no or "").strip()
	sales_person = (sales_person or "").strip()
	first_date, last_date = _dates(from_date, to_date)
	fields = set(get_permitted_fields(DOCTYPE))
	read_po_no = "po_no" in fields
	read_amounts = AMOUNT_FIELDS <= fields and amount_protection.allowed(company, "sales")
	item_fields = _readable_child_fields(ITEM_DOCTYPE, "items")
	read_prices = read_amounts and "rate" in item_fields
	team_readable = "sales_person" in _readable_child_fields("Sales Team", "sales_team")
	read_sales_person = bool({"custom_sales_person", "custom_excel_sales_person"} & fields) or team_readable
	stage = ""
	filters, search = [], []
	if source != "archive":
		filters, search = _formal_filters(fields, term, company, first_date, last_date,
			po_no=po_no, item_fields=item_fields)
		filters.extend(export_filters or [])
		if sales_person:
			filters.append(_sales_person_filter(fields, sales_person, team_readable))
	if cint(review_only):
		filters.append(["docstatus", "=", 0])
		if not amount_protection.enabled():
			filters.append(["name", "in", amount_protection.pending_names(DOCTYPE) or [""]])
	elif task_view:
		stage, company, condition = fulfilment_tasks.sales_step_filter(DOCTYPE, task_view, company)
		filters.append(condition)
	elif pending_only:
		if {"docstatus", "status"} <= fields:
			filters.extend([["docstatus", "in", [0, 1]], ["status", "not in", TERMINAL_ORDER_STATUSES]])
		else:
			filters.append(["name", "=", ""])
	historical, confirmed, unavailable = [], {}, False
	all_historical, selected_archive = [], None
	history_source = None
	if source != "formal" and (not po_no or read_po_no) and (not sales_person or read_sales_person):
		try:
			history_source = archive.get_list_history_source(DOCTYPE)
			selected_archive = _order_archive(history_source)
			history_source = selected_archive.source
			if selected_archive.state:
				_file_name, content = selected_archive.read()
				book = archive._read_rows(content, limit=None, include_numbers=True, archive_doctype=DOCTYPE)
				protected = amount_protection.enabled()
				visible_columns = None
				if selected_archive.companies is not None or protected:
					visible_columns = _order_archive_columns(book, fields, item_fields,
						read_sales_person=read_sales_person, read_amounts=read_amounts)
				all_historical = list(_archived_orders(book, selected_archive.state, read_amounts,
					read_prices=read_prices, read_po_no=read_po_no, read_sales_person=read_sales_person,
					read_delivery_date="delivery_date" in fields, supervisor_companies=selected_archive.companies,
					visible_columns=visible_columns, parent_fields=fields, require_verified_company=protected and read_amounts))
				historical = list(_select_archive(all_historical, term, company, first_date, last_date,
					po_no=po_no, sales_person=sales_person))
				historical, confirmed = _link_archive_orders(historical, selected_archive.task, fields, filters, search,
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
				start=skipped, page_length=start - skipped + limit)
			customers = _readable_customers({row.customer for row in formal
				if row.get("customer") and not row.get("custom_excel_customer_code")})
			rows.extend(_formal_summary(row, confirmed, customers, read_amounts) for row in formal)
	rows.sort(key=_sort_key, reverse=True)
	offset = start - skipped
	page = rows[offset:offset + limit]
	fulfilment_tasks.annotate_sales_steps(page, stage, company)
	_add_formal_details(page, item_fields, read_prices)
	if selected_archive and selected_archive.task and selected_archive.companies is None and any(
		row["source"] == "archive" for row in page
	):
		from client_akivision.client_akivision.api.unified_delivery_notes import add_archive_progress

		add_archive_progress(page, all_historical, selected_archive.task)
	return {"rows": page, "total": len(historical) + official_count,
		"owner_export_total": _owner_export_total(DOCTYPE, filters, search, official_count, export_filters),
		"page_size": limit, "history_source": history_source, "history_unavailable": unavailable,
		"task_company": company if task_view else "", "read_sales_person": read_sales_person,
		"can_reconcile": read_prices and "amount" in item_fields,
		"read_amounts": read_amounts, "read_prices": read_prices, "read_po_no": read_po_no}


def _page_size(export_filters):
	if export_filters is None:
		return PAGE_SIZE
	from client_akivision.utils.document_export import MAX_DOCUMENTS

	return MAX_DOCUMENTS


@frappe.whitelist(methods=["GET"])
def get_archived_order(row: int, source_hash: str):
	_check_read()
	selected_archive = _order_archive(archive.get_list_history_source(DOCTYPE))
	state = selected_archive.state
	if not state:
		frappe.throw(_("Historical records are unavailable for this import task."), frappe.PermissionError)
	if state["source_hash"] != source_hash:
		frappe.throw(_("The archived workbook has changed. Refresh the order list."))
	file_name, content = selected_archive.read()
	book = archive._read_rows(content, limit=None, include_numbers=True, archive_doctype=DOCTYPE)
	groups = _archive_groups(book, frappe.get_all("Company", pluck="name"))
	for members in groups:
		origins = {index for member in members for index, _ in member.rows}
		if min(origins) == row:
			company = next((member.company for member in members if member.company), "")
			companies = selected_archive.companies
			scoped = companies is not None
			if not scoped:
				companies = {company} if history._can_use_archive(DOCTYPE, company) else set()
			if not _archive_group_visible(members, company, companies, scoped=scoped):
				frappe.throw(_("You are not permitted to view these sales documents."), frappe.PermissionError)
			rows = [entry for entry in book["rows"] if entry["row"] in origins]
			fields = set(get_permitted_fields(DOCTYPE))
			item_fields = _readable_child_fields(ITEM_DOCTYPE, "items")
			protected = amount_protection.enabled()
			amount_allowed = amount_protection.allowed(company, "sales")
			if protected and not _archive_group_visible(members, company, {company} - {""}, scoped=True):
				amount_allowed = False
			permissions = {
				"read_po_no": "po_no" in fields, "read_delivery_date": "delivery_date" in fields,
				"read_sales_person": bool({"custom_sales_person", "custom_excel_sales_person"} & fields)
					or "sales_person" in _readable_child_fields("Sales Team", "sales_team"),
				"read_amounts": amount_allowed and AMOUNT_FIELDS <= fields,
				"read_prices": amount_allowed and "rate" in item_fields,
			}
			if scoped or protected:
				visible_columns = _order_archive_columns(book, fields, item_fields,
					read_sales_person=permissions["read_sales_person"], read_amounts=permissions["read_amounts"])
				columns, display = _project_archive_detail(book, state, rows, visible_columns)
				if protected:
					frappe.flags.aki_protected_order_archive = True
			else:
				columns, display = book["columns"], _display_rows(book, DOCTYPE, state, rows, permissions)
			return {
				"data_import": None if scoped or protected else selected_archive.task.name,
				"file_name": file_name, "sheet": book["sheet"], "columns": columns,
				"rows": display,
			}
	frappe.throw(_("This historical order was not found."), frappe.DoesNotExistError)
