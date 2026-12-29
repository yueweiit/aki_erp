"""Read the sales archive for dashboard totals without importing business documents."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from unicodedata import normalize

import frappe
from frappe.model import get_permitted_fields
from frappe.permissions import get_role_permissions, get_user_permissions

from client_akivision.client_akivision.api import sales_import_history as archive
from client_akivision.client_akivision.api import sales_import_staging as staging
from client_akivision.client_akivision.api.data_import import _sales_excel_serial_date
from client_akivision.utils import (
	access_policy,
	amount_protection,
	job_scope,
	order_record_permissions,
	temporary_customer,
)
from client_akivision.utils.sales_archive_items import ITEM_HEADERS, ItemLookup

DOCUMENT_FIELDS = {
	"Sales Order": ("transaction_date", "po_no"),
	"Delivery Note": ("posting_date", "custom_excel_delivery_no"),
}
CUSTOMER_FIELDS = ("customer", "customer_code", "customer_name")
ORIGINAL_ORDER_HEADERS = {
	"original_order_no": ("name", "编号", "ID", "销售订单编号", "原订单编号", "Original Sales Order No", "Sales Order ID"),
}
DECIMAL_TEXT = re.compile(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?(?:[eE][+-]?\d{1,2})?")
CANCELLED = {"cancelled", "canceled", "void", "voided", "已取消", "取消", "已作废", "作废", "已撤销", "撤销"}
CLOSED = {"closed", "已关闭", "关闭"}
CURRENCY_ALIASES = {
	"人民币": "CNY", "rmb": "CNY", "美元": "USD", "欧元": "EUR", "港币": "HKD", "港元": "HKD", "日元": "JPY",
}


def _date(value):
	value = normalize("NFKC", value).strip()
	try:
		return datetime.fromisoformat(value.replace("/", "-")).date()
	except ValueError:
		for fmt in ("%Y/%m/%d", "%Y-%m-%d"):
			try:
				return datetime.strptime(value, fmt).date()
			except ValueError:
				continue
	return None


def _decimal(value):
	text = normalize("NFKC", value).strip()
	if len(text) > 36 or not DECIMAL_TEXT.fullmatch(text):
		return None
	amount = Decimal(text.replace(",", ""))
	return amount if -12 <= amount.as_tuple().exponent and abs(amount) < 10**18 else None


def _identity(value, *, field=None):
	# A customer can issue both PO-Ⅱ and PO-II. Compatibility folding would merge their lines.
	if field == "po_no":
		return str(value or "").strip().lower()
	return normalize("NFKC", str(value or "")).strip().casefold()


def _collapse(values, default="", *, field=None):
	"""Return a consistent nonempty header value and flag conflicting repeats."""
	unique = {_identity(value, field=field): value for value in values if value}
	return next(iter(unique.values()), default), len(unique) > 1


def _can_use_archive(doctype, company):
	# Workbook rows have no ERP owner or warehouse. A scoped user can still use the
	# formal metrics, but must not receive aggregates across their document scope.
	user = frappe.session.user
	if user == "Administrator":
		return True
	if access_policy.condition(doctype, user) or (
		doctype == "Sales Order" and order_record_permissions.is_scoped_user(doctype, user)
		and not access_policy.enabled()
	):
		return False
	return _archive_role_allows_company(doctype, company, user)


def _archive_role_allows_company(doctype, company, user, *, include_children=False):
	meta = frappe.get_meta(doctype)
	roles = get_role_permissions(meta, user=user)
	if not roles.get("read") or roles.get("if_owner", {}).get("read") is not None:
		return False
	metas = [meta]
	if include_children:
		metas.extend(frappe.get_meta(df.options) for df in meta.get_table_fields())
	links = {df.options for record in metas for df in record.get_link_fields() if not df.ignore_user_permissions}
	for link, entries in get_user_permissions(user).items():
		applicable = [e["doc"] for e in entries if e.get("applicable_for") in (None, "", doctype)]
		if not applicable:
			continue
		if link == "Company" and company not in applicable:
			return False
		if link != "Company" and link in links | {doctype}:
			return False
	return True


def sales_lead_archive_companies(doctype="Sales Order"):
	"""Companies whose sales documents a sales lead can read without a row-level restriction."""
	if doctype == "Delivery Note" and access_policy.enabled():
		return frozenset()
	user = frappe.session.user
	return frozenset(
		company for company in job_scope.sales_lead_companies(doctype, user)
		if _archive_role_allows_company(doctype, company, user, include_children=True)
	)


@dataclass
class OrderArchive:
	source: dict | None
	task: object | None
	state: dict | None
	companies: frozenset[str] | None = None

	def read(self):
		if self.companies is None:
			return archive._workbook(self.task, self.state)
		return archive._company_archive_workbook(self.task, self.state)


def _archive_task(source):
	if source and source["archived"]:
		task = archive._task(source["data_import"])
		if state := archive.state_of(task):
			return task, state
	return None, None


def resolve_order_archive(doctype, *, company=None, allow_sales_lead=False):
	"""Resolve the existing sealed archive through task access or company-wide sales access."""
	companies = (
		sales_lead_archive_companies(doctype) if allow_sales_lead and doctype == "Sales Order" else frozenset()
	)
	direct = company is None or _can_use_archive(doctype, company)
	if company is not None:
		companies = companies.intersection({company})
	if not (direct or companies):
		return OrderArchive(None, None, None)

	source = archive.get_list_history_source(doctype) if direct else None
	task, state = _archive_task(source)
	if not companies or (state and (company is not None or any(_can_use_archive(doctype, name) for name in companies))):
		return OrderArchive(source, task, state)

	if not state and (name := archive._configured_task_name(doctype)):
		task = frappe.get_doc("Data Import", name)
		if archive._matches_task(task):
			state = archive.state_of(task)
	if not state:
		return OrderArchive(source, None, None)
	return OrderArchive({"archived": True, "can_archive": False}, task, state, companies)


def group_in_company_scope(members, company, companies):
	"""Only show a group when every row resolves to the same permitted company."""
	return company in companies and all(
		member.resolved_company == company and not (member.unassigned or member.company_conflict)
		for member in members
	)


def _source_rows(doctype, book, *, columns=None):
	if columns is None:
		columns = archive.source_columns(doctype, book["columns"])
	date_field = DOCUMENT_FIELDS[doctype][0]
	for row in book["rows"]:
		values = defaultdict(list)
		for index, key in columns:
			if index < len(row["values"]) and (value := row["values"][index].strip()):
				if key in (date_field, "delivery_date"):
					day = _sales_excel_serial_date(row.get("numbers", {}).get(index), book["epoch"]) or _date(value)
					if day:
						value = day.isoformat()
				values[key].append(value)
		if values:
			yield row["row"], values


def _customers(rows):
	inputs = {value for _, fields in rows for key in CUSTOMER_FIELDS for value in fields.get(key, ())}
	index = defaultdict(set)
	if inputs:
		fields = ["name", "customer_name"]
		if frappe.get_meta("Customer").has_field("custom_customer_code"):
			fields.append("custom_customer_code")
		if frappe.get_meta("Customer").has_field(temporary_customer.NUMBER):
			fields.extend((temporary_customer.NUMBER, temporary_customer.SHORT_NAME))
		for row in frappe.get_all(
			"Customer", fields=fields, or_filters=[[field, "in", list(inputs)] for field in fields], page_length=0,
		):
			for value in row.values():
				if value:
					index[_identity(value)].add(row.name)
	return index


def _source_customer(fields, customers):
	inputs = [fields[key] for key in CUSTOMER_FIELDS]
	matches = [customers[_identity(value)] for values in inputs for value in values if customers[_identity(value)]]
	compatible = set.intersection(*matches) if matches else set()
	label = next(iter(fields["customer_name"]), "")
	if len(compatible) == 1:
		party = next(iter(compatible))
		return party, label or next(value for values in inputs for value in values), {party}, False

	party = next((value for values in inputs for value in values), "")
	candidates = set.union(*matches) if matches else {party}
	conflict = bool(matches) or any(_collapse(values)[1] for values in inputs)
	return party, label or party, candidates | {party}, conflict


def _link_po_only_blocks(blocks):
	"""Use an original order number only when its PO and header identify it uniquely."""
	numbered = defaultdict(list)
	for block in blocks:
		if block.original and block.number and not (block.conflict or block.customer_conflict or block.unassigned):
			numbered[_identity(block.number, field="po_no")].append(block)

	for block in blocks:
		if block.original or not block.reference or block.conflict or block.customer_conflict or block.unassigned:
			continue
		scope = (block.company, _identity(block.customer), block.date)
		candidates = {
			candidate.reference for candidate in numbered[_identity(block.number, field="po_no")]
			if all(not a or not b or a == b for a, b in zip(
				scope, (candidate.company, _identity(candidate.customer), candidate.date), strict=True,
			))
		}
		if len(candidates) == 1:
			block.reference = next(iter(candidates))
		elif candidates:
			block.conflict = True


def _group_rows(doctype, rows, companies, customers, *, original_number_field=None):
	date_field, number_field = DOCUMENT_FIELDS[doctype]
	companies = set(companies)
	names_by_identity = defaultdict(set)
	for name in companies:
		names_by_identity[_identity(name)].add(name)
	unique_names = {key: next(iter(names)) for key, names in names_by_identity.items() if len(names) == 1}
	sole_company = next(iter(companies)) if len(companies) == 1 else ""
	blocks = []
	for row_number, fields in rows:
		number, number_conflict = _collapse(fields[number_field], field=number_field)
		original, original_conflict = _collapse(fields.get(original_number_field, ()))
		company_cells = fields["company"]
		resolved = {value if value in companies else unique_names.get(_identity(value)) for value in company_cells}
		company_conflict = len(resolved) > 1
		unassigned = company_conflict or None in resolved
		company = next(iter(resolved)) if resolved and not unassigned else ""
		party, label, candidates, customer_conflict = _source_customer(fields, customers)
		date, date_conflict = _collapse(fields[date_field])
		if not (original or number or company_cells or party or date) and blocks:
			blocks[-1].rows.append((row_number, fields))
			continue
		reference = ("po", _identity(number, field=number_field)) if number else None
		if original:
			reference = ("original", _identity(original)) if not original_conflict else None
		blocks.append(frappe._dict(
			number=number, original=original, reference=reference, date=date,
			company=company, unassigned=unassigned, company_conflict=company_conflict,
			customer=party, label=label, rows=[(row_number, fields)],
			customer_id=party if not customer_conflict and party in customers.get(_identity(party), ()) else "",
			conflict=original_conflict or number_conflict or company_conflict or date_conflict,
			customer_conflict=customer_conflict, candidates={_identity(c) for c in candidates if c},
		))

	if original_number_field:
		_link_po_only_blocks(blocks)

	scopes = defaultdict(set)
	customer_conflicts = defaultdict(list)
	uncertain_companies = defaultdict(set)
	for block in blocks:
		if block.reference:
			customer_key = _identity(block.customer)
			scopes[block.reference].add((block.company, customer_key))
			if block.customer_conflict:
				customer_conflicts[block.reference].append((block.company, block.candidates))
			if block.unassigned or block.company_conflict:
				uncertain_companies[block.reference].add(customer_key)
	groups = defaultdict(list)
	for block in blocks:
		scope = (block.company, _identity(block.customer))
		reference = block.reference
		if reference and not block.unassigned:
			compatible = [
				candidate for candidate in scopes[reference]
				if all(not a or not b or a == b for a, b in zip(scope, candidate, strict=True))
			]
			choices = [set(candidate[i] for candidate in compatible if candidate[i]) for i in range(2)]
			block.conflict |= any(len(values) > 1 for values in choices)
			scope = tuple(value or (next(iter(c)) if len(c) == 1 else "") for value, c in zip(scope, choices, strict=True))
			block.customer_conflict |= any(
				(not company or not scope[0] or company == scope[0])
				and (not scope[1] or scope[1] in candidates)
				for company, candidates in customer_conflicts[reference]
			)
		# A continuation can inherit a unique company only from reliable source rows.
		block.resolved_company = block.company
		if not (block.company or block.unassigned) and not any(
			not customer or not scope[1] or customer == scope[1]
			for customer in uncertain_companies.get(reference, ())
		):
			block.resolved_company = scope[0] or sole_company
			if not scope[0] and sole_company:
				block.company = sole_company
				scope = (sole_company, scope[1])
		# Delivery numbers are unique per company even when customer names vary across rows.
		key = (scope[0], reference, scope[1] if doctype == "Sales Order" else "")
		groups[key if reference and not block.unassigned else (block.rows[0][0],)].append(block)
	return groups.values()


def sales_order_workbook_groups(book, companies, *, display_headers=None):
	from client_akivision.client_akivision.api.sales_delivery_history import ORDER_LINE_HEADERS

	headers = book["columns"]
	columns = archive.source_columns(
		"Sales Order", headers, extra_headers={**ORIGINAL_ORDER_HEADERS, **ORDER_LINE_HEADERS},
	)
	if display_headers:
		columns.extend((index, key) for index, key in archive.source_columns(
			"Sales Order", headers, extra_headers=display_headers,
		) if key in display_headers and key != "order_line"
			and (key != "delivery_date" or _is_order_date_header(headers[index])))
	parsed = dict(_source_rows("Sales Order", book, columns=columns))
	rows = [(row["row"], parsed.get(row["row"], defaultdict(list))) for row in book["rows"]]
	return _group_rows("Sales Order", rows, companies, _customers(rows), original_number_field="original_order_no")


def _is_order_date_header(title):
	# A date format in parentheses is allowed on a header. Item delivery dates never set it.
	title = normalize("NFKC", title).strip()
	caption = archive.FIELD_SUFFIX.sub("", title)
	return not archive.TABLE_SUFFIX.search(re.sub(r"\s*\(yyyy-mm-dd\)$", "", caption, flags=re.I))


def _workbook_groups(doctype, book, companies, *, display_headers=None):
	if doctype == "Sales Order":
		return sales_order_workbook_groups(book, companies, display_headers=display_headers)
	rows = list(_source_rows(doctype, book))
	return _group_rows(doctype, rows, companies, _customers(rows))


def _single_amount(values):
	numbers = {_decimal(value) for value in values}
	return next(iter(numbers)) if len(numbers) == 1 else None


def _line_amount(row, *, only_detail):
	if row["gross_amount"]:
		return _single_amount(row["gross_amount"])

	quantity = _single_amount(row["items.qty"])
	gross_rate = _single_amount(row["items.rate"])
	net_rate = _single_amount(row["net_rate"])
	net = _single_amount(row["net_amount"]) if row["net_amount"] else (
		quantity * net_rate if quantity is not None and net_rate is not None else None
	)
	tax_fields = row["line_tax"] or (row["unclassified_tax"] if only_detail else [])
	tax = _single_amount(tax_fields)
	if net is not None and tax is not None:
		gross = net + tax
	elif quantity is not None and gross_rate is not None:
		gross = quantity * gross_rate
	else:
		return None
	if row["unclassified_amount"]:
		subtotal = _single_amount(row["unclassified_amount"])
		if subtotal is None or subtotal not in (gross, net):
			return None
	return gross


def _source_currency(rows):
	return _collapse(
		CURRENCY_ALIASES.get(_identity(value), _identity(value).upper())
		for _, row in rows for value in row["currency"]
	)


def _lines_by_source_id(rows):
	"""Group an order's repeated child IDs and preserve independent rows without an ID."""
	lines = defaultdict(list)
	conflicts = defaultdict(set)
	for number, row in rows:
		ids = {_identity(value) for value in row.get("order_line", ()) if value}
		key = min(ids) if ids else number
		lines[key].append((number, row))
		for other in ids - {key}:
			conflicts[key].add(other)
			conflicts[other].add(key)

	# If two IDs appear on one row, keep that row and both sets of duplicate rows for review.
	blocked = []
	while conflicts:
		pending = [next(iter(conflicts))]
		members = []
		while pending:
			key = pending.pop()
			if key in conflicts:
				pending.extend(conflicts.pop(key))
				members.extend(lines.pop(key, ()))
		blocked.append(members)
	return list(lines.values()), blocked


def _merge_line_fields(rows, keys):
	if len(rows) == 1:
		return rows[0][1]
	return {key: [value for _, row in rows for value in row.get(key, ())] for key in keys}


@dataclass(frozen=True)
class ArchiveItemLine:
	rows: tuple[int, ...]
	fields: dict
	conflicting_id: bool

	@property
	def row(self):
		return self.rows[0]


def archive_item_lines(rows, detail_fields):
	"""Build one logical item per explicit child ID, with its original Excel row numbers."""
	lines, conflicts = _lines_by_source_id(
		(number, fields) for number, fields in rows
		if fields.get("order_line") or any(fields.get(key) for key in detail_fields)
	)
	result = []
	for groups, conflicting_id in ((lines, False), (conflicts, True)):
		for group in groups:
			group.sort(key=lambda entry: entry[0])
			keys = {key for _, fields in group for key in fields}
			result.append(ArchiveItemLine(
				tuple(number for number, _ in group),
				defaultdict(list, _merge_line_fields(group, keys)),
				conflicting_id,
			))
	return sorted(result, key=lambda line: line.row)


def _amount(rows, base_currency, valid_currencies, confirmed_currency="", *, blank_rate_rows=frozenset()):
	source_currency, conflict = _source_currency(rows)
	if conflict:
		return None, "", set()
	currency = source_currency or confirmed_currency
	gross_totals = [v for _, row in rows for v in row["grand_total"]]
	base_totals = [v for _, row in rows for v in row["base_grand_total"]]
	if not gross_totals and base_totals and source_currency in ("", base_currency) and base_currency in valid_currencies:
		return _single_amount(base_totals), base_currency, set()
	if currency not in valid_currencies:
		return None, "", set()
	if gross_totals:
		return _single_amount(gross_totals), currency, set()

	line_fields = ("order_line", "detail", "items.qty", "items.rate", "net_rate", "unclassified_rate")
	amount_fields = ("gross_amount", "net_amount", "unclassified_amount")
	tax_fields = ("line_tax", "unclassified_tax")
	detail_fields = (*line_fields, *amount_fields)
	details, conflicting_ids = _lines_by_source_id(
		(number, row) for number, row in rows if any(row.get(key) for key in detail_fields)
	)
	if not details or conflicting_ids:
		return None, currency, set()

	only_detail = len(details) == 1
	allow_zero = bool(blank_rate_rows)
	if allow_zero:
		# Header amounts and unallocated taxes cannot establish the price of an empty line.
		unallocated = [
			value for _, row in rows if not any(row.get(key) for key in line_fields)
			for key in (*amount_fields, *tax_fields) for value in row[key]
		]
		if not only_detail:
			unallocated.extend(value for line in details for _, row in line for value in row["unclassified_tax"])
		allow_zero = all(_decimal(value) == 0 for value in [*base_totals, *unallocated])

	total = Decimal(0)
	defaulted = set()
	numeric_fields = ("items.qty", "items.rate", "net_rate", "unclassified_rate", *amount_fields, *tax_fields)
	for line in details:
		row = _merge_line_fields(line, numeric_fields)
		if len(line) > 1 and any(row[key] and _single_amount(row[key]) is None for key in numeric_fields):
			return None, currency, set()
		amount = _line_amount(row, only_detail=only_detail)
		if (
			amount is None
			and allow_zero
			and (blank_rows := blank_rate_rows.intersection(number for number, _ in line))
			and _single_amount(row["items.qty"]) is not None
			and all(
				_decimal(value) == 0
				for key in ("items.rate", "unclassified_rate", "net_rate", *amount_fields, *tax_fields)
				for value in row[key]
			)
		):
			amount = Decimal(0)
			defaulted.update(blank_rows)
		if amount is None:
			return None, currency, set()
		total += amount
	unclassified_totals = [value for _, row in rows for value in row["unclassified_total"]]
	if unclassified_totals and _single_amount(unclassified_totals) != total:
		return None, currency, set()
	return total, currency, defaulted


def confirmed_zero_rate_rows(doctype, book, confirmed_currency, page_candidates):
	"""Identify display defaults from the same whole-document amount calculation."""
	if not page_candidates:
		return set()
	companies = {
		row.name: row.default_currency for row in frappe.get_all("Company", fields=["name", "default_currency"])
	}
	currencies = set(frappe.get_all("Currency", pluck="name"))
	blank_rate_rows = {row["row"] for row in book["rows"] if row.get("blank_rate_columns")}
	defaulted = set()
	for members in _workbook_groups(doctype, book, list(companies)):
		if any(m.conflict or m.unassigned or m.customer_conflict for m in members):
			continue
		company = next((m.company for m in members if m.company), "")
		group_rows = [row for block in members for row in block.rows]
		origins = {number for number, _ in group_rows}
		if not company or not page_candidates.intersection(origins):
			continue
		_, _, defaulted_rows = _amount(
			group_rows, companies[company], currencies, confirmed_currency,
			blank_rate_rows=origins.intersection(blank_rate_rows),
		)
		defaulted.update(defaulted_rows)
	return defaulted


def _possible_overlaps(doctype, company, number_field, groups, traced):
	numbers = {block.number for members in groups for block in members if block.number}
	originals = {block.original for members in groups for block in members if block.original}
	search = [[number_field, "in", sorted(numbers)]] if numbers else []
	if originals:
		search.append(["name", "in", sorted(originals)])
	by_number, by_original = defaultdict(set), set()
	if not search:
		return by_number, by_original

	for match in frappe.get_list(
		doctype, filters={"docstatus": ["in", [1, 2]] if originals else 1, "company": company},
		or_filters=search, fields=["name", "docstatus", number_field, "customer", "customer_name"], page_length=0,
	):
		by_original.add(_identity(match.name))
		if match.docstatus == 1 and match.name not in traced:
			parties = {_identity(match.customer), _identity(match.customer_name)} - {""}
			by_number[_identity(match.get(number_field), field=number_field)].update(parties or {""})
	return by_number, by_original


def archive_item_lookup(row, item_fields):
	code, code_conflict = _collapse(row.get("item_code", ()))
	model, model_conflict = _collapse(row.get("internal_model", ()))
	if code_conflict or model_conflict:
		return None
	return ItemLookup(
		model, code,
		frozenset(row.get("item_name", ())) if "item_name" in item_fields else frozenset(),
		frozenset(row.get("goods_name", ())) if "custom_excel_goods_name" in item_fields else frozenset(),
	)


PRODUCT_HEADERS = {
	**ITEM_HEADERS,
	"stock_uom": ("items.stock_uom", "库存单位", "库存计量单位", "Stock UOM"),
	"stock_qty": ("items.stock_qty", "数量(库存单位)", "库存单位数量", "按库存单位的数量", "Qty as per Stock UOM"),
	"conversion_factor": ("items.conversion_factor", "单位换算系数", "换算系数", "UOM Conversion Factor"),
}


def _product_quantity(fields, *, read_conversion_factor):
	uom, unit_conflict = _collapse(fields.get("uom", ()))
	stock_uom, stock_conflict = _collapse(fields.get("stock_uom", ()))
	qty = _single_amount(fields.get("items.qty", ()))
	stock_qty = _single_amount(fields.get("stock_qty", ()))
	if unit_conflict or stock_conflict:
		return None, "", "conflicting_line"
	if (
		(qty is None and fields.get("items.qty")) or (stock_qty is None and fields.get("stock_qty"))
		or (qty is not None and qty <= 0)
	):
		return None, "", "invalid_quantity"
	if stock_qty and stock_qty > 0:
		qty, uom = stock_qty, stock_uom
	elif factors := fields.get("conversion_factor"):
		if not qty:
			return None, "", "invalid_quantity"
		factor = _single_amount(factors) if read_conversion_factor else None
		if not factor or factor < 0:
			return None, "", "invalid_conversion"
		qty, uom = qty * factor, stock_uom
	if not qty:
		return None, "", "invalid_quantity"
	if not uom:
		return None, "", "missing_uom"
	return qty, uom, ""


def _product_line(line, item_fields):
	fields = line.fields
	lookup = archive_item_lookup(fields, item_fields)
	conflicting_qty = next((
		key for key in ("items.qty", "stock_qty") if len({_decimal(value) for value in fields[key]} - {None}) > 1
	), None)
	if conflicting_qty:
		qty, uom, issue = None, "", "quantity_conflict"
	else:
		qty, uom, issue = _product_quantity(fields, read_conversion_factor="conversion_factor" in item_fields)
	if line.conflicting_id:
		issue = "conflicting_line"
	elif lookup is None:
		issue = "product_conflict"
	on_stock_basis = conflicting_qty == "stock_qty" or (not fields["items.qty"] and bool(fields["stock_qty"]))

	def original(key):
		return " / ".join(dict.fromkeys(fields[key]))

	return frappe._dict(
		row=line.row, source_rows=line.rows, lookup=lookup, quantity=qty, uom=uom,
		source_item_code=original("item_code"),
		source_quantity=original("stock_qty" if on_stock_basis else "items.qty"),
		source_uom=original("stock_uom" if on_stock_basis else "uom"),
		issue=issue,
	)


def _product_lines(rows, item_fields):
	return [_product_line(line, item_fields) for line in archive_item_lines(rows, (*PRODUCT_HEADERS, "detail", "items.qty"))]


def get_archive_orders(doctype, company, base_currency, *, include_closed=False, read_amounts=True,
	with_customer_key=False, delivery_dates=None, product_line_fields=None, allow_sales_lead=False):
	from client_akivision.client_akivision.api.sales_delivery_history import document_state

	is_sales_order = doctype == "Sales Order"
	with_product_lines = product_line_fields is not None
	display_headers = None
	if with_product_lines:
		if not is_sales_order or (
			frappe.session.user != "Administrator"
			and not _archive_role_allows_company(doctype, company, frappe.session.user, include_children=True)
		):
			return [], False
		display_headers = PRODUCT_HEADERS
	selected_archive = None
	try:
		selected_archive = resolve_order_archive(doctype, company=company, allow_sales_lead=allow_sales_lead)
		if not selected_archive.state:
			return [], False
		_, content = selected_archive.read()
		book = archive._read_rows(content, limit=None, include_numbers=True, archive_doctype=doctype)
	except frappe.PermissionError:
		frappe.clear_last_message()
		return [], selected_archive is not None
	except (frappe.ValidationError, frappe.DoesNotExistError):
		frappe.clear_last_message()
		return [], True
	except OSError:
		return [], True

	task, state = selected_archive.task, selected_archive.state
	groups = _workbook_groups(doctype, book, frappe.get_all("Company", pluck="name"), display_headers=display_headers)
	company_scope = selected_archive.companies
	order_fields = set()
	if company_scope is not None:
		groups = [members for members in groups if group_in_company_scope(members, company, company_scope)]
		order_fields = set(get_permitted_fields(doctype))
		read_amounts = read_amounts and amount_protection.allowed(company, "sales")
	readable_customers = set()
	if with_customer_key and frappe.has_permission("Customer", "select"):
		customer_ids = {block.customer_id for members in groups for block in members if block.customer_id}
		if customer_ids:
			readable_customers = set(frappe.get_list(
				"Customer", filters={"name": ["in", list(customer_ids)]}, pluck="name", page_length=0,
			))
	blank_rate_rows = {row["row"] for row in book["rows"] if row.get("blank_rate_columns")}
	date_field, number_field = DOCUMENT_FIELDS[doctype]
	completed = staging.completed_documents(task)
	finalized = set()
	if completed:
		finalized = set(frappe.get_list(
			doctype, filters={"docstatus": ["in", [1, 2]], "company": company,
				"name": ["in", sorted(set(completed.values()))]},
			pluck="name", page_length=0,
		))
	mapped_rows = defaultdict(set)
	for indexes, name in completed.items():
		if name in finalized:
			mapped_rows[name].update(indexes)
	links_per_row = Counter(row for rows in mapped_rows.values() for row in rows)
	whole_traces = {
		frozenset(rows): name for name, rows in mapped_rows.items()
		if all(links_per_row[index] == 1 for index in rows)
	}
	# A fully traced order with an original ID accounts for its own rows only.
	# Other historical orders can legitimately share its customer PO.
	original_groups = {
		frozenset(index for block in members for index, _ in block.rows)
		for members in groups if any(block.original for block in members)
		and all(not (block.conflict or block.unassigned or block.customer_conflict) for block in members)
	}
	traced = {whole_traces[rows] for rows in original_groups if rows in whole_traces}
	possible, possible_originals = _possible_overlaps(doctype, company, number_field, groups, traced)

	currencies = set(frappe.get_all("Currency", pluck="name")) if read_amounts else set()
	confirmed_currency = archive.currency_confirmation(state)["currency"]
	result = []
	for members in groups:
		group_rows = [row for block in members for row in block.rows]
		origins = {index for index, _ in group_rows}
		fully_traced = frozenset(origins) in whole_traces if is_sales_order else all(
			index in links_per_row for index in origins
		)
		if fully_traced:
			continue
		company_name = next((m.company for m in members if m.company), "")
		if company_name != company and (company_name or frappe.session.user != "Administrator"):
			continue
		statuses = {_identity(v) for _, row in group_rows for v in row["status"]}
		if is_sales_order:
			if document_state(group_rows):
				continue
		elif statuses & CANCELLED or any("2" in row["docstatus"] for _, row in group_rows):
			continue
		if not include_closed and statuses & CLOSED:
			continue
		if with_product_lines and not group_in_company_scope(members, company, {company}):
			continue
		dates = {_date(v) for _, row in group_rows for v in row[date_field]}
		day = next(iter(dates)) if len(dates) == 1 else None
		party = next((m.customer for m in members if m.customer), "")
		label = next((m.label for m in members if m.label), party)
		parties = {_identity(block.customer) for block in members if block.customer}
		number, number_conflict = _collapse((block.number for block in members), field=number_field)
		original, original_conflict = _collapse(block.original for block in members)
		number_matches = possible[_identity(number, field=number_field)] if number else set()
		issue = ""
		if len(parties) > 1 or any(m.customer_conflict for m in members):
			issue = "customer"
		elif any(index in links_per_row for index in origins) or _identity(original) in possible_originals or (
			number_matches and (
				doctype == "Delivery Note"
				or "" in number_matches
				or ({_identity(party), _identity(label)} - {""}) & number_matches
			)
		):
			issue = "overlap"
		elif (
			number_conflict or original_conflict or any(m.conflict or m.unassigned for m in members)
			or not (company_name and (number or original) and party and day)
		):
			issue = "header"

		amount, currency = None, ""
		if read_amounts and not issue:
			amount, currency, _ = _amount(
				group_rows, base_currency, currencies, confirmed_currency,
				blank_rate_rows=origins.intersection(blank_rate_rows),
			)
		order = frappe._dict(
			source="archive", task=task.name if company_scope is None else None,
			row=min(origins), date=day, number=original or number, customer=label,
			currency=currency, amount=amount, counted=not issue,
			issue=issue or ("amount" if read_amounts and amount is None else ""),
		)
		if company_scope is not None:
			order.number = original if "name" in order_fields and not original_conflict else ""
			if not order.number and "po_no" in order_fields and not number_conflict:
				order.number = number
			order.customer = ""
			for field in ("customer_name", "customer"):
				if field in order_fields:
					order.customer = _collapse(value for _, row in group_rows for value in row[field])[0]
					if order.customer:
						break
		if with_customer_key:
			customer_id = next((member.customer_id for member in members if member.customer_id in readable_customers), "")
			order.customer_key = f"customer:{customer_id}" if customer_id else f"archive:{_identity(party or label)}"
		if with_product_lines:
			order.product_lines = _product_lines(group_rows, product_line_fields)
		result.append(order)

	if is_sales_order and delivery_dates:
		selected = {row.row for row in result if row.counted and row.date and delivery_dates[0] <= row.date <= delivery_dates[1]}
		if selected:
			from client_akivision.client_akivision.api.unified_delivery_notes import (
				archived_order_delivery_statuses,
			)

			statuses = archived_order_delivery_statuses(frappe._dict(book=book, state=state, task=task), selected)
			for row in result:
				if row.row in statuses:
					row.delivery = statuses[row.row]
	return result, False
