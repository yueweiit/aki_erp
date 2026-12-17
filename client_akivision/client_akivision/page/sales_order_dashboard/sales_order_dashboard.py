"""Permission-scoped order trends, customer comparisons and their source rows."""

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal

import frappe
from frappe import _
from frappe.model import get_permitted_fields
from frappe.utils import add_months, add_years, cint, get_first_day, get_last_day, getdate

from erpnext.accounts.utils import get_fiscal_years

from client_akivision.client_akivision.doctype.kpi_target.kpi_target import annual_sales_target_periods
from client_akivision.utils import order_dashboard_metrics as orders
from client_akivision.utils import sales_dashboard_history as history

DOCTYPE = "Sales Order"
DELIVERY_STATUSES = {
	"not_delivered": "Not Delivered",
	"partly_delivered": "Partly Delivered",
	"fully_delivered": "Fully Delivered",
	"closed": "Closed",
	"not_applicable": "Not Applicable",
}
DELIVERY_KEYS = {value: key for key, value in DELIVERY_STATUSES.items()}
DETAIL_PAGE_SIZE = orders.DETAIL_PAGE_SIZE


def _scope(filters):
	filters = frappe.parse_json(filters) or {}
	if not isinstance(filters, dict):
		frappe.throw(_("Invalid sales dashboard filters."))
	frappe.has_permission(DOCTYPE, "read", throw=True)
	fields = set(get_permitted_fields(DOCTYPE))
	if not {"company", "transaction_date", "status"} <= fields:
		frappe.throw(_("You are not permitted to view these sales documents."), frappe.PermissionError)

	company = filters.get("company") or frappe.defaults.get_user_default("Company")
	if not company:
		company = next(iter(frappe.get_list("Company", pluck="name", order_by="name", page_length=1)), "")
	if not isinstance(company, str) or not frappe.db.exists("Company", company) or not frappe.has_permission(
		"Company", "select", doc=company,
	):
		frappe.throw(_("Select a company you can access."), frappe.PermissionError)
	base_currency = frappe.get_cached_value("Company", company, "default_currency")
	read_amounts = {orders.AMOUNT_FIELD, orders.SALES_AMOUNT_FIELD, "currency"} <= fields
	currency = str(filters.get("currency") or "").strip().upper() if read_amounts else ""
	if currency and not frappe.db.exists("Currency", currency):
		frappe.throw(_("Select a valid transaction currency."))
	customer = str(filters.get("customer") or "")
	if customer and "customer" not in fields:
		frappe.throw(_("You are not permitted to view these sales documents."), frappe.PermissionError)

	today = getdate()
	fiscal_year = str(filters.get("fiscal_year") or "")
	fiscal = orders.get_order_scope(company, fiscal_year)
	if fiscal:
		_, fiscal_year, start, end = fiscal
		start, end = getdate(start), getdate(end)
	else:
		fiscal_year = fiscal_year or str(today.year)
		if not (len(fiscal_year) == 4 and fiscal_year.isdecimal() and 2 <= int(fiscal_year) <= today.year):
			frappe.throw(_("Select a valid fiscal year."))
		start, end = date(int(fiscal_year), 1, 1), date(int(fiscal_year), 12, 31)

	months = _month_windows(start, min(end, today))
	if not months:
		frappe.throw(_("Select a fiscal year with elapsed months."))
	month = str(filters.get("month") or next(reversed(months)))
	if month not in months:
		frappe.throw(_("Select a month within the fiscal year."))
	mode = filters.get("mode") or "month"
	if mode not in ("month", "ytd"):
		frappe.throw(_("Invalid sales dashboard period."))
	return frappe._dict(
		company=company, base_currency=base_currency, currency=currency, customer=customer,
		fiscal_year=fiscal_year, month=month, mode=mode, start=start, end=end, today=today,
		months=months, fields=fields, read_amounts=read_amounts,
		include_closed_orders=bool(cint(filters.get("include_closed_orders"))),
	)


def _month_windows(start, end):
	months = {}
	month = get_first_day(start)
	while month <= end:
		first, last = max(start, month), min(end, get_last_day(month))
		prior_last = add_years(last, -1)
		if last == get_last_day(last):
			prior_last = get_last_day(prior_last)
		months[month.strftime("%Y-%m")] = frappe._dict(
			current=(first, last), previous=(add_years(first, -1), prior_last),
		)
		month = add_months(month, 1)
	return months


def _periods(scope, month):
	window = scope.months[month]
	first = next(iter(scope.months.values()))
	return {
		"month": window,
		"ytd": frappe._dict(
			current=(first.current[0], window.current[1]),
			previous=(first.previous[0], window.previous[1]),
		),
	}


def _archive(scope, delivery_dates):
	return history.get_archive_orders(
		DOCTYPE, scope.company, scope.base_currency, include_closed=scope.include_closed_orders,
		read_amounts=scope.read_amounts, with_customer_key=True,
		delivery_dates=delivery_dates if "delivery_status" in scope.fields else None,
	)


def _formal_filters(scope, dates, customer_key):
	filters = [
		*orders.get_order_filters(DOCTYPE, scope.include_closed_orders),
		*orders.get_scope_filters(DOCTYPE, scope.company, *dates),
	]
	if customer_key:
		filters.append([DOCTYPE, "customer", "=", customer_key.removeprefix("customer:")])
	return filters


def _customer_key(row, scope):
	return "customer:" + (row.get("customer") or "") if "customer" in scope.fields else ""


def _delivery_key(row):
	return DELIVERY_KEYS.get(row.get("delivery_status"), "unverified")


def _formal_summary(scope, dates, customer_key):
	group = ["transaction_date", *(
		field for field in ("customer", "customer_name", "delivery_status") if field in scope.fields
	)]
	fields = [*group, {"COUNT": "name", "as": "count"}]
	if scope.read_amounts:
		group.append("currency")
		fields.extend([
			"currency", {"SUM": orders.SALES_AMOUNT_FIELD, "as": "amount"},
			{"COUNT": orders.SALES_AMOUNT_FIELD, "as": "priced_count"},
		])
	for row in frappe.get_list(
		DOCTYPE, fields=fields, filters=_formal_filters(scope, dates, customer_key),
		group_by=", ".join(group), order_by="", page_length=0,
	):
		yield frappe._dict(
			date=getdate(row.transaction_date), customer_key=_customer_key(row, scope),
			customer=row.get("customer_name") or row.get("customer"), count=row["count"],
			delivery=_delivery_key(row), source="formal", currency=row.get("currency"), amount=row.get("amount"),
			amount_pending=scope.read_amounts and row.priced_count < row["count"],
		)


def _archive_summary(rows, dates, customer_key, can_read_customers):
	for row in rows:
		if row.counted and row.date and dates[0] <= row.date <= dates[1] and (
			not customer_key or row.customer_key == customer_key
		):
			yield frappe._dict(
				row, count=1, delivery=row.get("delivery") or "history_review",
				customer_key=row.customer_key if can_read_customers else "",
				customer=row.customer if can_read_customers else "",
			)


def _totals(rows, currency):
	count = 0
	amount = None
	pending = False
	for row in rows:
		count += row["count"]
		if not currency or (row.currency and row.currency != currency):
			continue
		if not row.currency or row.amount is None or row.get("amount_pending"):
			pending = True
		if row.currency == currency and row.amount is not None:
			amount = (amount or Decimal(0)) + orders._money(row.amount)
	return {"count": count, "amount": amount, "amount_pending": pending}


def _compare(current, previous, currency):
	actual, prior = _totals(current, currency), _totals(previous, currency)
	delta = None
	if prior["amount"] is not None and not (actual["amount_pending"] or prior["amount_pending"]):
		delta = (actual["amount"] or Decimal(0)) - prior["amount"]
	return {
		"actual": actual, "previous": prior,
		"delta": delta, "rate": delta * 100 / prior["amount"] if delta is not None and prior["amount"] else None,
	}


def _in_period(rows, dates):
	return [row for row in rows if dates[0] <= row.date <= dates[1]]


def _customers(current, previous, periods, scope):
	customers = defaultdict(lambda: {"current": [], "previous": []})
	for period, rows in (("current", current), ("previous", previous)):
		for row in rows:
			customers[row.customer_key][period].append(row)
	result = []
	measure = "amount" if scope.read_amounts else "count"
	for key, groups in customers.items():
		this, last = groups["current"], groups["previous"]
		row = (this or last)[0]
		comparison = {
			"key": key, "label": row.customer or _("Unspecified Customer"),
			"month": _compare(_in_period(this, periods["month"].current),
				_in_period(last, periods["month"].previous), scope.currency),
			"ytd": _compare(this, last, scope.currency),
		}
		selected = comparison[scope.mode]
		if any(selected[side][measure] is not None for side in ("actual", "previous")):
			result.append(comparison)
	return sorted(result, key=lambda row: (
		-(row[scope.mode]["actual"][measure] or 0),
		-(row[scope.mode]["previous"][measure] or 0),
		row["label"], row["key"],
	))[:10]


def _annual_target(scope, cutoff):
	if not scope.read_amounts or not history._can_use_archive(DOCTYPE, scope.company):
		return None
	if not frappe.has_permission("KPI Target", "read") or "target_value" not in get_permitted_fields("KPI Target"):
		return None
	# Annual targets are configured for company-wide ERP orders in base currency.
	periods = annual_sales_target_periods(scope.fiscal_year, scope.start, scope.end)
	targets = frappe.get_list(
		"KPI Target", fields=["target_value"], filters={
			"company": scope.company, "kpi_code": "total_sales_amount",
			"period_type": "Yearly", "period_value": ["in", list(periods)],
		}, page_length=2,
	)
	if not targets:
		return {"status": "unconfigured", "currency": scope.base_currency}
	if len(targets) != 1 or not targets[0].target_value or targets[0].target_value <= 0:
		return {"status": "review", "currency": scope.base_currency}
	target = targets[0].target_value

	amounts = frappe.get_list(
		DOCTYPE, fields=[{"SUM": orders.AMOUNT_FIELD, "as": "amount"}],
		filters=[*orders.get_order_filters(DOCTYPE, include_closed=True),
			*orders.get_scope_filters(DOCTYPE, scope.company, scope.start, cutoff)],
		order_by="", page_length=1,
	)
	actual = Decimal(str(amounts[0].amount or 0))
	target = Decimal(str(target))
	return {
		"status": "configured", "currency": scope.base_currency, "target": target, "actual": actual,
		"rate": actual * 100 / target, "remaining": target - actual,
	}


def _fiscal_year_options(scope, archive_rows):
	years = get_fiscal_years(company=scope.company) or []
	options = {year.name: getdate(year.year_start_date) for year in years if getdate(year.year_start_date) <= scope.today}
	options[scope.fiscal_year] = scope.start
	formal_dates = frappe.get_list(
		DOCTYPE, pluck="transaction_date", distinct=True, filters=[
			*orders.get_order_filters(DOCTYPE, scope.include_closed_orders),
			[DOCTYPE, "company", "=", scope.company], [DOCTYPE, "transaction_date", "<=", scope.today],
		], order_by="", page_length=0,
	)
	calendar_years = {getdate(day).year for day in formal_dates if day}
	calendar_years.update(row.date.year for row in archive_rows if row.counted and row.date and row.date <= scope.today)
	for year in calendar_years:
		options.setdefault(str(year), date(year, 1, 1))
	return sorted(options, key=options.__getitem__, reverse=True)


@frappe.whitelist(methods=["GET"])
def get_data(filters=None):
	scope = _scope(filters)
	periods = _periods(scope, scope.month)
	selected = periods[scope.mode]
	archive_rows, unavailable = _archive(scope, selected.current)
	customer_key = "customer:" + scope.customer if scope.customer else ""
	current, previous = (
		[
			*_formal_summary(scope, dates, customer_key),
			*_archive_summary(archive_rows, dates, customer_key, "customer" in scope.fields),
		]
		for dates in (periods["ytd"].current, periods["ytd"].previous)
	)
	currencies = sorted({row.currency for row in (*current, *previous) if row.currency})
	if scope.read_amounts:
		scope.currency = scope.currency or (
			currencies[0] if currencies and scope.base_currency not in currencies else scope.base_currency
		)
		currencies = sorted(set(currencies + [scope.currency]) - {None, ""})

	selected_current = _in_period(current, selected.current)
	selected_previous = _in_period(previous, selected.previous)
	deliveries = Counter()
	sources = Counter()
	for row in selected_current:
		deliveries[row.delivery] += row["count"]
		sources[row.source] += row["count"]
	trend = []
	for month in scope.months:
		windows = _periods(scope, month)[scope.mode]
		trend.append({"month": month, **_compare(
			_in_period(current, windows.current), _in_period(previous, windows.previous), scope.currency,
		)})
		if month == scope.month:
			break

	return {
		"filters": {key: scope[key] for key in ("company", "fiscal_year", "month", "mode", "currency",
			"customer", "include_closed_orders")},
		"years": _fiscal_year_options(scope, archive_rows), "months": list(scope.months), "currencies": currencies,
		"read_amounts": scope.read_amounts, "read_customers": "customer" in scope.fields,
		"period": selected, "summary": _compare(selected_current, selected_previous, scope.currency),
		"trend": trend, "deliveries": dict(deliveries), "sources": dict(sources),
		"customers": _customers(current, previous, periods, scope) if "customer" in scope.fields else [],
		"target": _annual_target(scope, periods["ytd"].current[1]), "history_unavailable": unavailable,
		"review_count": sum(bool(row.issue) for row in archive_rows
			if (not row.date or selected.current[0] <= row.date <= selected.current[1])
			and (not customer_key or row.customer_key == customer_key)),
	}


def _detail_archive(rows, dates, customer_key, source, delivery, currency):
	return sorted(
		(row for row in rows if
			((row.date and dates[0] <= row.date <= dates[1]) or (not row.date and source == "review"))
			and (not customer_key or row.customer_key == customer_key)
			and (bool(row.issue) if source == "review" else row.counted)
			and (not delivery or (row.get("delivery") or "history_review") == delivery)
			and (currency is None or row.currency == currency)),
		key=lambda row: (row.date or date.min, row.row), reverse=True,
	)


def _detail_formal(scope, dates, customer_key, delivery, currency, start):
	filters = _formal_filters(scope, dates, customer_key)
	if delivery:
		if delivery in DELIVERY_STATUSES:
			filters.append([DOCTYPE, "delivery_status", "=", DELIVERY_STATUSES[delivery]])
		elif "delivery_status" in scope.fields:
			filters.append([DOCTYPE, "delivery_status", "not in", list(DELIVERY_STATUSES.values())])
	if currency is not None:
		filters.append([DOCTYPE, "currency", "=", currency])
	count = frappe.get_list(DOCTYPE, fields=[{"COUNT": "name", "as": "count"}], filters=filters,
		order_by="", page_length=1)[0]["count"]
	if start >= count:
		return [], count

	fields = ["name", "transaction_date", *(field for field in
		("po_no", "customer", "customer_name", "delivery_status") if field in scope.fields)]
	if scope.read_amounts:
		fields.extend(["currency", orders.SALES_AMOUNT_FIELD])
	rows = []
	for row in frappe.get_list(
		DOCTYPE, fields=fields, filters=filters,
		order_by="transaction_date desc, name desc", start=start, page_length=DETAIL_PAGE_SIZE,
	):
		amount = row.get(orders.SALES_AMOUNT_FIELD)
		rows.append(frappe._dict(
			source="formal", name=row.name, number=row.get("po_no") or row.name,
			date=row.transaction_date, customer=row.get("customer_name") or row.get("customer"),
			currency=row.get("currency"), amount=orders._money(amount) if amount is not None else None,
			delivery=_delivery_key(row),
		))
	return rows, count


@frappe.whitelist(methods=["GET"])
def get_details(filters=None, period: str = "current", month: str = "", customer_key: str = "",
	delivery: str = "", source: str = "all", measure: str = "count", start: int = 0):
	scope = _scope(filters)
	month = month or scope.month
	if month not in scope.months or month > scope.month or period not in ("current", "previous") or (
		source not in ("all", "formal", "archive", "review") or measure not in ("amount", "count")
	):
		frappe.throw(_("Invalid sales dashboard filters."))
	if customer_key and ("customer" not in scope.fields or not customer_key.startswith(("customer:", "archive:"))):
		frappe.throw(_("Invalid sales dashboard filters."))
	if delivery and delivery not in (*DELIVERY_STATUSES, "unverified", "history_review"):
		frappe.throw(_("Invalid sales dashboard filters."))
	if (measure == "amount" and not scope.read_amounts) or (
		delivery in DELIVERY_STATUSES and "delivery_status" not in scope.fields
	):
		frappe.throw(_("You are not permitted to view these sales documents."), frappe.PermissionError)
	active_customer = "customer:" + scope.customer if scope.customer else ""
	if active_customer and customer_key and active_customer != customer_key:
		frappe.throw(_("Invalid sales dashboard filters."))
	customer_key = active_customer or customer_key
	currency = (scope.currency or scope.base_currency) if measure == "amount" else None
	dates = _periods(scope, month)[scope.mode][period]
	start = max(0, start)
	formal, formal_count = [], 0
	if source in ("all", "formal") and not customer_key.startswith("archive:") and delivery != "history_review":
		formal, formal_count = _detail_formal(scope, dates, customer_key, delivery, currency, start)

	archived, unavailable = [], False
	if source != "formal" and delivery not in ("unverified", "closed", "not_applicable"):
		archive_rows, unavailable = _archive(scope, dates)
		archived = _detail_archive(archive_rows, dates, customer_key, source, delivery, currency)
	archive_start = max(0, start - formal_count)
	archive_page = archived[archive_start:archive_start + DETAIL_PAGE_SIZE - len(formal)]
	for row in archive_page:
		row.delivery = row.get("delivery") or "history_review"
		if "customer" not in scope.fields:
			row.customer = row.customer_key = ""
	return {"rows": [*formal, *archive_page], "total": formal_count + len(archived),
		"page_size": DETAIL_PAGE_SIZE, "read_amounts": scope.read_amounts, "history_unavailable": unavailable,
		"dates": dates}
