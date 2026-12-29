"""The standard order cards and trends use the same company and fiscal-year scope."""

import json
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

import frappe
from dateutil.relativedelta import relativedelta
from frappe import _
from frappe.desk.doctype.number_card.number_card import get_result
from frappe.model import get_permitted_fields
from frappe.utils import cint, format_date, getdate, today

from erpnext.accounts.utils import get_fiscal_year

from client_akivision.utils.sales_dashboard_history import DOCUMENT_FIELDS, get_archive_orders

CHART_SOURCE = "Order Amount by Fiscal Period"
ORDER_CARD_METHOD = "client_akivision.utils.order_dashboard_metrics.get_order_card"
ORDER_DOCTYPES = {"Sales Order Trends": "Sales Order", "Purchase Order Trends": "Purchase Order"}
PERIOD_MONTHS = {"Monthly": 1, "Quarterly": 3, "Half-Yearly": 6, "Yearly": 12}
AMOUNT_FIELD = "base_grand_total"
SALES_AMOUNT_FIELD = "grand_total"
COMPANY_DEFAULT = 'frappe.defaults.get_user_default("Company") || ""'
SALES_CHART = "Sales Order Trends"
SALES_CARDS = {
	"Annual Sales": "Sum",
	"Sales Orders Count": "Count",
	"Total Sales Amount": "Sum",
	"Average Sales Order Value": "Average",
	"总订单数": "Count",
	"总销售额": "Sum",
}
DETAIL_PAGE_SIZE = 30


def get_order_filters(doctype, include_closed=False):
	filters = [[doctype, "docstatus", "=", 1]]
	if not include_closed:
		filters.append([doctype, "status", "!=", "Closed"])
	if doctype == "Purchase Order":
		filters.append([doctype, "is_subcontracted", "=", 0])
	return filters


def get_order_card_values(doctype, function, extra_filters=()):
	return {
		"type": "Document Type",
		"method": ORDER_CARD_METHOD,
		"document_type": doctype,
		"function": function,
		"aggregate_function_based_on": AMOUNT_FIELD if function != "Count" else "",
		"currency": None,
		"filters_json": json.dumps([*get_order_filters(doctype), *extra_filters]),
		"dynamic_filters_json": "[]",
		"show_full_number": 1,
	}


def sync_order_dashboard(chart_name, cards):
	doctype = ORDER_DOCTYPES[chart_name]
	for card, function in cards.items():
		if frappe.db.exists("Number Card", card):
			frappe.db.set_value(
				"Number Card", card, get_order_card_values(doctype, function), update_modified=False
			)
			frappe.clear_document_cache("Number Card", card)

	if not frappe.db.exists("Dashboard Chart", chart_name):
		return

	frappe.db.set_value(
		"Dashboard Chart",
		chart_name,
		{
			"chart_type": "Custom",
			"source": CHART_SOURCE,
			"document_type": doctype,
			"report_name": None,
			"use_report_chart": 0,
			"filters_json": json.dumps({"period": "Monthly"}),
			"dynamic_filters_json": json.dumps({"company": COMPANY_DEFAULT}),
		},
		update_modified=False,
	)
	frappe.clear_document_cache("Dashboard Chart", chart_name)


def has_order_dashboard_permission(doc, ptype="read", user=None):
	"""Apply the amount-field permission to the dashboard entries that sum it."""
	if ptype not in ("read", "select"):
		return True

	if doc.doctype == "Dashboard Chart" and doc.source == CHART_SOURCE:
		doctype = ORDER_DOCTYPES.get(doc.name)
		if doc.name == SALES_CHART:
			return _can_read_sales_amounts(doctype, user=user)
	elif doc.doctype == "Number Card" and doc.method == ORDER_CARD_METHOD and doc.function != "Count":
		doctype = doc.document_type
		if _combined_card(doc):
			return _can_read_sales_amounts(doctype, user=user)
	else:
		return True

	return not doctype or AMOUNT_FIELD in get_permitted_fields(doctype, user=user)


def _can_read_sales_amounts(doctype, *, user=None):
	fields = {AMOUNT_FIELD, SALES_AMOUNT_FIELD, "currency"}
	return fields.issubset(get_permitted_fields(doctype, user=user))


def get_order_scope(company=None, fiscal_year=None):
	company = company or frappe.defaults.get_user_default("Company")
	if not company:
		return
	year = get_fiscal_year(
		date=None if fiscal_year else today(),
		fiscal_year=fiscal_year,
		company=company,
		raise_on_missing=False,
	)
	if year:
		return (company, *year)


def get_scope_filters(doctype, company, start_date, end_date):
	return [
		[doctype, "company", "=", company],
		[doctype, "transaction_date", "between", [start_date, end_date]],
	]


def get_period_ranges(start_date, end_date, period):
	if period == "Yearly":
		yield start_date, end_date
		return

	months = PERIOD_MONTHS[period]
	offset = months
	start = start_date
	day = timedelta(days=1)
	while start <= end_date:
		# Anchor boundaries to the original start to preserve month-end dates.
		end = min(start_date + relativedelta(months=offset) - day, end_date)
		yield start, end
		if end == end_date:
			break
		start = end + day
		offset += months


def _period_label(start, end, period, year):
	if period == "Yearly":
		return year
	month = format_date(start, "MMM")
	if period == "Monthly":
		return month
	return f"{month}–{format_date(end, 'MMM')}"


@frappe.whitelist(methods=["GET", "POST"])
def get_order_card(name: str, company: str | None = None, fiscal_year=None, all_years=0, include_closed_orders=0):
	card = _order_card(name)
	if not has_order_dashboard_permission(card):
		return {"value": None, "filters": []}
	if _combined_card(card):
		return _sales_card(card, frappe._dict(
			company=company, fiscal_year=fiscal_year, all_years=all_years, include_closed_orders=include_closed_orders,
		))

	scope = get_order_scope(company)
	if not scope:
		return {"value": None, "filters": []}

	company, _year, start_date, end_date = scope
	filters = [
		*(frappe.parse_json(card.filters_json) or []),
		*get_scope_filters(card.document_type, company, start_date, end_date),
	]
	return {"value": get_result(card.as_dict(), filters), "filters": filters}


def _order_card(name):
	card = frappe.get_doc("Number Card", name)
	card.check_permission("read")
	if card.type != "Document Type" or card.method != ORDER_CARD_METHOD:
		frappe.throw(_("Invalid Number Card"))
	return card


def _combined_card(card):
	return (
		card.document_type == "Sales Order"
		and SALES_CARDS.get(card.name) == card.function
		and (frappe.parse_json(card.filters_json) or []) == get_order_filters("Sales Order")
	)


@frappe.whitelist(methods=["GET", "POST"])
def get_order_trend(chart_name: str, filters=None):
	doctype = ORDER_DOCTYPES.get(chart_name)
	if not doctype:
		frappe.throw(_("Invalid Dashboard Chart"))

	chart = frappe.get_doc("Dashboard Chart", chart_name)
	chart.check_permission("read")
	if not has_order_dashboard_permission(chart):
		return {}

	filters = frappe._dict(frappe.parse_json(filters) or {})
	if chart_name == SALES_CHART:
		return _sales_trend(filters)

	scope = get_order_scope(filters.company, filters.fiscal_year)
	if not scope:
		return {}

	period = filters.period or "Monthly"
	if period not in PERIOD_MONTHS:
		frappe.throw(_("Invalid Period"))

	company, year, start_date, end_date = scope
	include_closed = bool(cint(filters.include_closed_orders))
	order_filters = [
		*get_order_filters(doctype, include_closed),
		*get_scope_filters(doctype, company, start_date, end_date),
	]
	rows = frappe.get_list(
		doctype,
		fields=["transaction_date", {"SUM": AMOUNT_FIELD, "as": "amount"}],
		filters=order_filters,
		group_by="transaction_date",
		order_by="transaction_date asc",
		page_length=0,
	)

	labels, values = [], []
	for start, end in get_period_ranges(start_date, end_date, period):
		labels.append(_period_label(start, end, period, year))
		values.append(sum(row.amount for row in rows if start <= row.transaction_date <= end))

	return {
		"labels": labels,
		"datasets": [{"name": _("Tax-inclusive Order Amount"), "values": values}],
		"currency": frappe.get_cached_value("Company", company, "default_currency"),
		"company": company,
		"fiscal_year": year,
		"include_closed_orders": include_closed,
	}


def _sales_scope(filters):
	company = filters.company or frappe.defaults.get_user_default("Company")
	if not company or not frappe.db.exists("Company", company) or not frappe.has_permission("Company", "select", doc=company):
		return None
	scope = frappe._dict(company=company, currency=frappe.get_cached_value("Company", company, "default_currency"))
	scope.include_closed_orders = bool(cint(filters.include_closed_orders))
	if cint(filters.all_years):
		return scope
	fiscal = get_order_scope(company, filters.fiscal_year)
	if fiscal:
		_, scope.fiscal_year, scope.start, scope.end = fiscal
	elif str(filters.fiscal_year or "").isdecimal() and len(str(filters.fiscal_year)) == 4:
		year = cint(filters.fiscal_year)
		if not 1 <= year <= 9998:
			return None
		scope.start, scope.end = date(year, 1, 1), date(year, 12, 31)
		scope.fiscal_year = str(year)
	else:
		return None
	return scope


def _sales_doctype(filters):
	doctype = filters.sales_document or "Sales Order"
	if doctype not in DOCUMENT_FIELDS:
		frappe.throw(_("Invalid Dashboard Chart"))
	return doctype


def _sales_filters(doctype, scope):
	date_field = DOCUMENT_FIELDS[doctype][0]
	filters = [*get_order_filters(doctype, scope.include_closed_orders), [doctype, "company", "=", scope.company]]
	if scope.start:
		filters.append([doctype, date_field, "between", [scope.start, scope.end]])
	return filters


def _sales_data(doctype, scope, *, read_amounts):
	if not frappe.has_permission(doctype, "read"):
		frappe.throw(_("You are not permitted to view these sales documents."), frappe.PermissionError)
	date_field = DOCUMENT_FIELDS[doctype][0]
	filters = _sales_filters(doctype, scope)
	fields = [date_field, {"COUNT": "name", "as": "count"}]
	group = date_field
	if read_amounts:
		fields.extend(["currency", {"SUM": SALES_AMOUNT_FIELD, "as": "amount"},
			{"COUNT": SALES_AMOUNT_FIELD, "as": "amount_count"}])
		group += ", currency"
	formal = frappe.get_list(
		doctype, fields=fields, filters=filters, group_by=group, order_by=f"{date_field} asc", page_length=0,
	)
	history, unavailable = get_archive_orders(
		doctype, scope.company, scope.currency, include_closed=scope.include_closed_orders, read_amounts=read_amounts,
		allow_sales_lead=doctype == "Sales Order",
	)
	history = [
		row for row in history if row.date is None or not scope.start or scope.start <= row.date <= scope.end
	]
	return frappe._dict(formal=formal, history=history, unavailable=unavailable, filters=filters)


def _money(value):
	return Decimal(str(value or 0))


def _sales_card(card, filters):
	scope = _sales_scope(filters)
	if not scope:
		return {"value": None, "filters": []}

	read_amounts = _can_read_sales_amounts("Sales Order")
	if card.function != "Count" and not read_amounts:
		return {"value": None, "filters": []}
	data = _sales_data("Sales Order", scope, read_amounts=read_amounts)
	official_count = sum(row["count"] for row in data.formal)
	archive_count = sum(row.counted for row in data.history)
	amounts = []
	value = official_count + archive_count
	if card.function != "Count":
		totals = defaultdict(lambda: [Decimal(0), 0])
		for row in data.formal:
			if row.currency and row.amount_count:
				totals[row.currency][0] += _money(row.amount)
				totals[row.currency][1] += row.amount_count
		for row in data.history:
			if row.counted and row.amount is not None:
				totals[row.currency][0] += row.amount
				totals[row.currency][1] += 1
		if not totals:
			totals[scope.currency] = [Decimal(0), 0]
		for currency in sorted(totals, key=lambda code: (code != scope.currency, code)):
			amount, count = totals[currency]
			amounts.append({"currency": currency, "value": amount / count if card.function == "Average" and count else amount})
		value = amounts[0]["value"]
	return {
		"value": value,
		"filters": data.filters,
		"sales_summary": {
			"amounts": amounts,
			"official_count": official_count,
			"archive_count": archive_count,
			"review_count": sum(bool(row.issue) for row in data.history),
			"review_counted": sum(bool(row.issue) and row.counted for row in data.history),
			"history_unavailable": data.unavailable,
			"company": scope.company,
			"fiscal_year": scope.fiscal_year,
		},
	}


def _sales_trend(filters):
	doctype = _sales_doctype(filters)
	if not frappe.has_permission(doctype, "read") or not _can_read_sales_amounts(doctype):
		return {}
	scope = _sales_scope(filters)
	if not scope:
		return {}
	period = filters.period or "Monthly"
	if period not in PERIOD_MONTHS:
		frappe.throw(_("Invalid Period"))
	date_field = DOCUMENT_FIELDS[doctype][0]
	data = _sales_data(doctype, scope, read_amounts=True)
	available_currencies = {row.currency for row in data.formal if row.currency and row.amount_count}
	available_currencies.update(row.currency for row in data.history if row.counted and row.amount is not None)
	default_currency = scope.currency
	if available_currencies and default_currency not in available_currencies:
		default_currency = min(available_currencies)
	currency = str(filters.currency or default_currency or "").strip().upper()
	daily = defaultdict(Decimal)
	dates = [getdate(row[date_field]) for row in data.formal]
	for row in data.formal:
		if row.currency == currency and row.amount_count:
			daily[getdate(row[date_field])] += _money(row.amount)
	for row in data.history:
		if row.counted:
			dates.append(row.date)
			if row.currency == currency and row.amount is not None:
				daily[row.date] += row.amount
	if scope.start:
		start, end = scope.start, scope.end
	elif dates:
		start, end = date(min(dates).year, 1, 1), date(max(dates).year, 12, 31)
		# Across fiscal years, each series point is explicitly labelled with its calendar year.
		period = "Yearly"
	else:
		start = end = None

	labels, values = [], []
	if start:
		ranges = (
			get_period_ranges(start, end, period) if scope.start
			else ((date(year, 1, 1), date(year, 12, 31)) for year in range(start.year, end.year + 1))
		)
		for first, last in ranges:
			labels.append(_period_label(first, last, period, scope.fiscal_year or str(first.year)))
			values.append(sum(amount for day, amount in daily.items() if first <= day <= last))

	return {
		"labels": labels or None,
		"datasets": [{"name": _("Tax-inclusive Delivery Amount") if doctype == "Delivery Note" else _("Tax-inclusive Order Amount"),
			"values": values}],
		"company": scope.company,
		"currency": currency,
		"fiscal_year": scope.fiscal_year,
		"all_years": not scope.start,
		"include_closed_orders": scope.include_closed_orders,
		"sales_document": doctype,
		"review_count": sum(bool(row.issue) for row in data.history),
		"history_unavailable": data.unavailable,
	}


@frappe.whitelist(methods=["GET", "POST"])
def get_sales_dashboard_details(filters=None, card_name=None, start: int = 0, source="all"):
	filters = frappe._dict(frappe.parse_json(filters) or {})
	if card_name:
		card = _order_card(card_name)
		if not _combined_card(card) or not has_order_dashboard_permission(card):
			frappe.throw(_("Invalid Number Card"))
		doctype = "Sales Order"
	else:
		chart = frappe.get_doc("Dashboard Chart", SALES_CHART)
		chart.check_permission("read")
		if not has_order_dashboard_permission(chart):
			frappe.throw(_("You are not permitted to view these sales documents."), frappe.PermissionError)
		doctype = _sales_doctype(filters)
	if source not in ("all", "formal", "archive", "review"):
		frappe.throw(_("Invalid sales data source."))
	scope = _sales_scope(filters)
	if not scope:
		return {"rows": [], "total": 0, "page_size": DETAIL_PAGE_SIZE}

	read_amounts = _can_read_sales_amounts(doctype)
	data = _sales_data(doctype, scope, read_amounts=read_amounts)
	start = max(0, start)
	date_field, number_field = DOCUMENT_FIELDS[doctype]
	formal_rows = data.formal
	formal_filters = data.filters
	history = sorted(
		(row for row in data.history if source in ("all", "archive") or (source == "review" and row.issue)),
		key=lambda row: (row.date or date.min, row.row),
		reverse=True,
	)
	if not card_name and filters.currency and read_amounts:
		currency = str(filters.currency).strip().upper()
		formal_rows = [row for row in formal_rows if row.currency == currency]
		formal_filters = [*formal_filters, [doctype, "currency", "=", currency]]
		history = [row for row in history if row.currency == currency or (row.issue and not row.currency)]
	current_count = sum(row["count"] for row in formal_rows) if source in ("all", "formal") else 0
	rows = history[start:start + DETAIL_PAGE_SIZE]
	if any(not row.task for row in rows) and date_field not in get_permitted_fields(doctype):
		rows = [row if row.task else frappe._dict(row, date=None) for row in rows]
	if len(rows) < DETAIL_PAGE_SIZE and current_count:
		fields = ["name", "customer_name", date_field, number_field]
		if read_amounts:
			fields.extend([SALES_AMOUNT_FIELD, "currency"])
		formal = frappe.get_list(
			doctype, fields=fields, filters=formal_filters, order_by=f"{date_field} desc, name desc",
			start=max(0, start - len(history)), page_length=DETAIL_PAGE_SIZE - len(rows),
		)
		rows.extend(frappe._dict(
			source="formal", name=row.name, number=row.get(number_field) or row.name, customer=row.customer_name,
			date=row[date_field], currency=row.get("currency"),
			amount=row.get(SALES_AMOUNT_FIELD) if row.get("currency") else None,
			issue="amount" if read_amounts and (not row.get("currency") or row.get(SALES_AMOUNT_FIELD) is None) else "",
			counted=True,
		) for row in formal)
	return {"rows": rows, "total": current_count + len(history), "page_size": DETAIL_PAGE_SIZE,
		"read_amounts": read_amounts, "doctype": doctype, "history_unavailable": data.unavailable}
