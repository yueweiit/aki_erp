"""The standard order cards and trends use the same company and fiscal-year scope."""

import json
from datetime import timedelta

import frappe
from dateutil.relativedelta import relativedelta
from frappe import _
from frappe.desk.doctype.number_card.number_card import get_result
from frappe.model import get_permitted_fields
from frappe.utils import cint, today

from erpnext.accounts.utils import get_fiscal_year


CHART_SOURCE = "Order Amount by Fiscal Period"
ORDER_CARD_METHOD = "client_akivision.utils.order_dashboard_metrics.get_order_card"
ORDER_DOCTYPES = {"Sales Order Trends": "Sales Order", "Purchase Order Trends": "Purchase Order"}
PERIOD_MONTHS = {"Monthly": 1, "Quarterly": 3, "Half-Yearly": 6, "Yearly": 12}
AMOUNT_FIELD = "base_grand_total"
COMPANY_DEFAULT = 'frappe.defaults.get_user_default("Company") || ""'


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
	elif doc.doctype == "Number Card" and doc.method == ORDER_CARD_METHOD and doc.function != "Count":
		doctype = doc.document_type
	else:
		return True

	return not doctype or AMOUNT_FIELD in get_permitted_fields(doctype, user=user)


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


@frappe.whitelist(methods=["GET", "POST"])
def get_order_card(name: str, company: str | None = None):
	card = frappe.get_doc("Number Card", name)
	card.check_permission("read")
	if card.type != "Document Type" or card.method != ORDER_CARD_METHOD:
		frappe.throw(_("Invalid Number Card"))

	if not has_order_dashboard_permission(card):
		return {"value": None, "filters": []}
	scope = get_order_scope(company)
	if not scope:
		return {"value": None, "filters": []}

	company, _year, start_date, end_date = scope
	filters = [
		*(frappe.parse_json(card.filters_json) or []),
		*get_scope_filters(card.document_type, company, start_date, end_date),
	]
	return {"value": get_result(card.as_dict(), filters), "filters": filters}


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
		if period == "Yearly":
			label = year
		elif period == "Monthly":
			label = _(start.strftime("%b"))
		else:
			label = f"{_(start.strftime('%b'))}–{_(end.strftime('%b'))}"
		labels.append(label)
		values.append(sum(row.amount for row in rows if start <= row.transaction_date <= end))

	return {
		"labels": labels,
		"datasets": [{"name": _("Tax-inclusive Order Amount"), "values": values}],
		"currency": frappe.get_cached_value("Company", company, "default_currency"),
		"company": company,
		"fiscal_year": year,
		"include_closed_orders": include_closed,
	}
