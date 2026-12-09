"""Read the sales archive for dashboard totals without importing business documents."""

import re
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from unicodedata import normalize

import frappe
from frappe.permissions import get_role_permissions, get_user_permissions

from client_akivision.client_akivision.api.data_import import _sales_excel_serial_date
from client_akivision.client_akivision.api import sales_import_history as archive
from client_akivision.client_akivision.api import sales_import_staging as staging
from client_akivision.utils import access_policy, order_record_permissions


DOCUMENT_FIELDS = {
	"Sales Order": ("transaction_date", "po_no"),
	"Delivery Note": ("posting_date", "custom_excel_delivery_no"),
}
COMMON_HEADERS = {
	"company": ("公司", "Company"),
	"customer": ("客户", "Customer"),
	"customer_code": ("客户代码", "Customer Code", "custom_excel_customer_code"),
	"customer_name": ("客户名称", "Customer Name", "custom_excel_customer_name"),
	"currency": ("货币", "币种", "单据币种", "交易币种", "Document Currency", "Transaction Currency"),
	"status": ("状态", "单据状态", "订单状态", "订单完成状态", "Status", "custom_excel_order_status"),
	"docstatus": ("单据状态代码", "Document Status"),
	"grand_total": ("含税总计", "整单含税金额", "Grand Total"),
	"base_grand_total": ("本位币含税总计", "Grand Total (Company Currency)"),
	"unclassified_total": ("整单金额", "整单总额", "Total Document Amount"),
	"items.qty": ("数量", "发货数量", "送货数量", "Qty", "Quantity"),
	"items.rate": ("含税单价", "单价(含税)", "Tax Inclusive Price", "Tax Inclusive Unit Price", "Unit Price (Incl. Tax)"),
	"net_rate": ("不含税单价", "未含税单价", "未税单价", "税前单价", "单价(不含税)", "单价(未税)",
		"Tax Exclusive Price", "Tax Exclusive Unit Price", "Unit Price (Excl. Tax)"),
	"gross_amount": ("含税金额", "明细含税金额", "含税明细金额", "Tax Inclusive Amount", "Amount (Incl. Tax)"),
	"net_amount": ("不含税金额", "明细不含税金额", "未税金额", "税前金额", "Tax Exclusive Amount", "Amount (Excl. Tax)"),
	"line_tax": ("明细税额", "该行税额", "Line Tax Amount", "items.tax_amount"),
	"unclassified_tax": ("税额", "Tax Amount"),
	"detail": ("items.item_code", "items.item_name", "items.custom_excel_goods_name", "items.custom_internal_model",
		"产品代码", "物料编码", "货物名称", "商品名称", "内部机种", "Item Code", "Item Name"),
}
ORDER_HEADERS = {
	"po_no": ("客户订单号", "客户采购订单号", "Customer Order No", "Customer PO No", "Customer's Purchase Order No"),
	"transaction_date": ("日期", "订单日期", "Date", "Order Date", "Transaction Date"),
	"gross_amount": (*COMMON_HEADERS["gross_amount"], "订单含税金额", "Tax Inclusive Order Amount"),
	"unclassified_amount": ("订单金额", "明细金额", "订单明细金额", "Order Amount", "Line Amount", "items.custom_excel_order_amount"),
}
DELIVERY_HEADERS = {
	"custom_excel_delivery_no": ("送货单号", "原送货单号", "Delivery Note No", "Original Delivery Note No"),
	"posting_date": ("日期", "送货日期", "发货日期", "过账日期", "Date", "Delivery Date", "Posting Date", "Delivery Note Date"),
	"gross_amount": (*COMMON_HEADERS["gross_amount"], "送货含税金额", "出货含税金额", "Tax Inclusive Delivery Amount"),
	"unclassified_amount": ("送货金额", "出货金额", "发货金额", "Delivery Amount", "items.delivery_amount"),
}
CUSTOMER_FIELDS = ("customer", "customer_code", "customer_name")
FIELD_SUFFIX = re.compile(r"\s*\[([\w.]+)\]$")
TABLE_SUFFIX = re.compile(
	r"\s*\((?:明细|销售出库明细|销售订单明细|items|sales order items?|delivery note items?|yyyy-mm-dd)\)$", re.I,
)
DECIMAL_TEXT = re.compile(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?(?:[eE][+-]?\d{1,2})?")
CANCELLED = {"cancelled", "canceled", "void", "voided", "已取消", "取消", "已作废", "作废", "已撤销", "撤销"}
CLOSED = {"closed", "已关闭", "关闭"}
CURRENCY_ALIASES = {
	"人民币": "CNY", "rmb": "CNY", "美元": "USD", "欧元": "EUR", "港币": "HKD", "港元": "HKD", "日元": "JPY",
}


def _header(text):
	return re.sub(r"\s+", "", TABLE_SUFFIX.sub("", text)).lower().replace("’", "'").replace("tax-", "tax")


def _source_columns(doctype, headers):
	aliases = {**COMMON_HEADERS, **(ORDER_HEADERS if doctype == "Sales Order" else DELIVERY_HEADERS)}
	keys = {_header(label): field for field, labels in aliases.items() for label in (field, *labels)}
	keys.update({
		"custom_excel_customer_name": "customer_name", "items.amount": "unclassified_amount", "items.net_amount": "net_amount",
	})
	columns = []
	for index, title in enumerate(headers):
		title = normalize("NFKC", title).strip()
		field = FIELD_SUFFIX.search(title)
		caption = FIELD_SUFFIX.sub("", title)
		by_caption = keys.get(_header(caption))
		key = keys.get(field[1].lower()) if field else by_caption
		if key == "items.rate":
			# A qualified rate field still needs a clear tax label.
			key = by_caption if by_caption in ("items.rate", "net_rate") and _header(caption) != "items.rate" else None
		elif key == "unclassified_amount" and by_caption in ("gross_amount", "net_amount"):
			key = by_caption
		elif key == "unclassified_tax" and TABLE_SUFFIX.search(caption):
			key = "line_tax"
		elif key in ("grand_total", "base_grand_total") and re.search(r"不含税|未税|tax[- ]exclusive|excl\.? tax", caption, re.I):
			key = "unclassified_total"
		if key:
			columns.append((index, key))
	return columns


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


def _identity(value):
	return normalize("NFKC", str(value or "")).strip().casefold()


def _collapse(values, default=""):
	"""Return a consistent nonempty header value and flag conflicting repeats."""
	unique = {_identity(value): value for value in values if value}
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
	meta = frappe.get_meta(doctype)
	roles = get_role_permissions(meta, user=user)
	if not roles.get("read") or roles.get("if_owner", {}).get("read") is not None:
		return False
	links = {df.options for df in meta.get_link_fields() if not df.ignore_user_permissions}
	for link, entries in get_user_permissions(user).items():
		applicable = [e["doc"] for e in entries if e.get("applicable_for") in (None, "", doctype)]
		if not applicable:
			continue
		if link == "Company" and company not in applicable:
			return False
		if link != "Company" and link in links | {doctype}:
			return False
	return True


def _source_rows(doctype, book):
	columns = _source_columns(doctype, book["columns"])
	date_field = DOCUMENT_FIELDS[doctype][0]
	for row in book["rows"]:
		values = defaultdict(list)
		for index, key in columns:
			if index < len(row["values"]) and (value := row["values"][index].strip()):
				if key == date_field:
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


def _group_rows(doctype, rows, companies, customers):
	date_field, number_field = DOCUMENT_FIELDS[doctype]
	company_by_id = {_identity(name): name for name in companies}
	sole_company = companies[0] if len(companies) == 1 else ""
	blocks = []
	for row_number, fields in rows:
		number, number_conflict = _collapse(fields[number_field])
		company, company_conflict = _collapse(fields["company"])
		party, label, candidates, customer_conflict = _source_customer(fields, customers)
		date, date_conflict = _collapse(fields[date_field])
		if not (number or company or party or date) and blocks:
			blocks[-1].rows.append((row_number, fields))
			continue
		blocks.append(frappe._dict(
			number=number, company=company_by_id.get(_identity(company), "") if company else sole_company,
			unassigned=bool(company and _identity(company) not in company_by_id),
			customer=party, label=label, rows=[(row_number, fields)],
			conflict=number_conflict or company_conflict or date_conflict,
			customer_conflict=customer_conflict, candidates={_identity(c) for c in candidates if c},
		))

	scopes = defaultdict(set)
	customer_conflicts = defaultdict(list)
	for block in blocks:
		if block.number:
			number = _identity(block.number)
			scopes[number].add((block.company, _identity(block.customer)))
			if block.customer_conflict:
				customer_conflicts[number].append((block.company, block.candidates))
	groups = defaultdict(list)
	for block in blocks:
		scope = (block.company, _identity(block.customer))
		number = _identity(block.number)
		if block.number and not block.unassigned:
			compatible = [
				candidate for candidate in scopes[number]
				if all(not a or not b or a == b for a, b in zip(scope, candidate, strict=True))
			]
			choices = [set(candidate[i] for candidate in compatible if candidate[i]) for i in range(2)]
			block.conflict |= any(len(values) > 1 for values in choices)
			scope = tuple(value or (next(iter(c)) if len(c) == 1 else "") for value, c in zip(scope, choices, strict=True))
			block.customer_conflict |= any(
				(not company or not scope[0] or company == scope[0])
				and (not scope[1] or scope[1] in candidates)
				for company, candidates in customer_conflicts[number]
			)
		# Delivery numbers are unique per company even when customer names vary across rows.
		key = (scope[0], number, scope[1] if doctype == "Sales Order" else "")
		groups[key if block.number and not block.unassigned else (block.rows[0][0],)].append(block)
	return groups.values()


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


def _amount(rows, base_currency, valid_currencies, confirmed_currency=""):
	currency, conflict = _collapse(
		CURRENCY_ALIASES.get(_identity(value), _identity(value).upper())
		for _, row in rows for value in row["currency"]
	)
	if conflict:
		return None, ""
	source_currency = currency
	currency = currency or confirmed_currency
	gross_totals = [v for _, row in rows for v in row["grand_total"]]
	base_totals = [v for _, row in rows for v in row["base_grand_total"]]
	if not gross_totals and base_totals and source_currency in ("", base_currency) and base_currency in valid_currencies:
		return _single_amount(base_totals), base_currency
	if currency not in valid_currencies:
		return None, ""
	if gross_totals:
		return _single_amount(gross_totals), currency

	details = [
		row for _, row in rows if any(row[key] for key in (
			"detail", "items.qty", "items.rate", "net_rate", "gross_amount", "net_amount", "unclassified_amount",
		))
	]
	values = [_line_amount(row, only_detail=len(details) == 1) for row in details]
	if not values or any(value is None for value in values):
		return None, currency
	total = sum(values, Decimal(0))
	unclassified_totals = [value for _, row in rows for value in row["unclassified_total"]]
	return (None if unclassified_totals and _single_amount(unclassified_totals) != total else total), currency


def get_archive_orders(doctype, company, base_currency, *, include_closed=False, read_amounts=True):
	source = archive.get_list_history_source(doctype)
	if not source or not source["archived"] or not _can_use_archive(doctype, company):
		return [], False

	try:
		task = archive._task(source["data_import"])
		state = archive.state_of(task)
		_, content = archive._workbook(task, state)
		book = archive._read_rows(content, limit=None, include_numbers=True)
	except frappe.PermissionError:
		frappe.clear_last_message()
		return [], False
	except (frappe.ValidationError, frappe.DoesNotExistError):
		frappe.clear_last_message()
		return [], True
	except OSError:
		return [], True

	rows = list(_source_rows(doctype, book))
	companies = frappe.get_all("Company", pluck="name")
	customers = _customers(rows)
	groups = _group_rows(doctype, rows, companies, customers)
	date_field, number_field = DOCUMENT_FIELDS[doctype]
	completed = staging.completed_documents(task)
	finalized = set()
	if completed:
		finalized = set(frappe.get_list(
			doctype, filters={"docstatus": ["in", [1, 2]], "name": ["in", list(set(completed.values()))]},
			pluck="name", page_length=0,
		))
	linked_rows = {row for indexes, name in completed.items() if name in finalized for row in indexes}
	numbers = {block.number for members in groups for block in members if block.number}
	possible = defaultdict(set)
	if numbers:
		fields = [number_field, "customer", "customer_name"]
		for match in frappe.get_list(
			doctype, filters={"docstatus": 1, "company": company, number_field: ["in", list(numbers)]},
			fields=fields, page_length=0,
		):
			parties = {_identity(match.customer), _identity(match.customer_name)} - {""}
			possible[_identity(match[number_field])].update(parties or {""})

	currencies = set(frappe.get_all("Currency", pluck="name")) if read_amounts else set()
	confirmed_currency = archive.currency_confirmation(state)["currency"]
	result = []
	for members in groups:
		first = members[0]
		group_rows = [row for block in members for row in block.rows]
		origins = {index for index, _ in group_rows}
		if origins <= linked_rows:
			continue
		company_name = next((m.company for m in members if m.company), "")
		if company_name != company and (company_name or frappe.session.user != "Administrator"):
			continue
		statuses = {_identity(v) for _, row in group_rows for v in row["status"]}
		if statuses & CANCELLED or any("2" in row["docstatus"] for _, row in group_rows):
			continue
		if not include_closed and statuses & CLOSED:
			continue
		dates = {_date(v) for _, row in group_rows for v in row[date_field]}
		day = next(iter(dates)) if len(dates) == 1 else None
		party = next((m.customer for m in members if m.customer), "")
		label = next((m.label for m in members if m.label), party)
		parties = {_identity(block.customer) for block in members if block.customer}
		issue = ""
		if len(parties) > 1 or any(m.customer_conflict for m in members):
			issue = "customer"
		elif origins & linked_rows or (
			possible[_identity(first.number)] and (
				doctype == "Delivery Note"
				or "" in possible[_identity(first.number)]
				or bool(({_identity(party), _identity(label)} - {""}) & possible[_identity(first.number)])
			)
		):
			issue = "overlap"
		elif any(m.conflict or m.unassigned for m in members) or not (
			company_name and first.number and party and day
		):
			issue = "header"

		amount, currency = _amount(group_rows, base_currency, currencies, confirmed_currency) if read_amounts and not issue else (None, "")
		result.append(frappe._dict(
			source="archive", task=task.name, row=min(origins), date=day, number=first.number,
			customer=label, currency=currency, amount=amount, counted=not issue,
			issue=issue or ("amount" if read_amounts and amount is None else ""),
		))
	return result, False
