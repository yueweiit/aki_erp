"""Shared calculation layer for the Operations KPI dashboard and its drill-down reports."""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import (
	add_days,
	add_months,
	cint,
	create_batch,
	date_diff,
	flt,
	get_first_day,
	getdate,
	nowdate,
)
from frappe.utils.caching import request_cache

from client_akivision.utils.kpi_page_permissions import (
	can_view_dashboard,
	check_project_timeout_access,
	readable_rows,
)
from client_akivision.utils.receivable_aging import (
	AGING_CATEGORY_LABELS,
	get_receivable_invoice_balances,
	reserved_aging_labels,
	split_receivable_installments,
)
from client_akivision.utils.sales_order_completion import get_sales_order_invoice_payment_details

DEFAULT_AGING_RULES = [
	{"label": "1-30 Days Overdue", "from_days": 1, "to_days": 30, "risk_level": "低风险"},
	{"label": "31-60天逾期", "from_days": 31, "to_days": 60, "risk_level": "低风险"},
	{"label": "61-90天逾期", "from_days": 61, "to_days": 90, "risk_level": "中风险"},
	{"label": "91-180天逾期", "from_days": 91, "to_days": 180, "risk_level": "高风险"},
	{"label": "180天以上逾期", "from_days": 181, "to_days": None, "risk_level": "高风险"},
]
DEFAULT_PURCHASE_DELAY_RISK_RULES = [
	{"label": "0-30 Days", "from_days": 0, "to_days": 30, "risk_level": "Low Risk"},
	{"label": "31-90 Days", "from_days": 31, "to_days": 90, "risk_level": "Medium Risk"},
	{"label": "91+ Days", "from_days": 91, "to_days": None, "risk_level": "High Risk"},
]
DRILLDOWN_REPORTS = {
	"sales_order_list": "Sales Order List",
	"delivery_list": "Delivery List",
	"receipt_record": "Receipt Record",
	"receivable_aging_analysis": "Receivable Aging Analysis",
	"purchase_delay_analysis": "Purchase Delay Analysis",
	"high_tech_revenue_analysis": "High-tech Revenue Analysis",
}
OPERATION_DRILLDOWNS = {
	"production_completion_rate": {"route": ["List", "Work Order"], "doctype": "Work Order", "date_field": "planned_start_date"},
	"purchase_on_time_rate": {"route": ["query-report", "Purchase Delay Analysis"], "report": "Purchase Delay Analysis"},
	"realtime_inventory_amount": {"route": ["query-report", "Realtime Inventory"], "report": "Realtime Inventory"},
	"safety_stock_warning_count": {"route": ["query-report", "Safety Stock Status"], "report": "Safety Stock Status"},
	"purchase_in_transit_amount": {"route": ["query-report", "Purchase Order Analysis"], "report": "Purchase Order Analysis"},
	"material_over_consumption_rate": {"route": ["List", "Work Order"], "doctype": "Work Order", "date_field": "planned_start_date"},
}


def normalise_filters(filters=None, *, dashboard=False):
	filters = frappe._dict(frappe.parse_json(filters) if isinstance(filters, str) else (filters or {}))
	filters.company = filters.get("company") or frappe.defaults.get_user_default("Company")
	if not filters.company:
		filters.company = next(iter(frappe.get_list("Company", pluck="name", limit_page_length=1)), None)
	if not filters.company:
		frappe.throw(_("请先选择公司。"))
	if dashboard:
		from client_akivision.utils.operations_kpi_cost_permissions import check_cost_company
		check_cost_company(filters.company)
	filters.from_date = getdate(filters.get("from_date") or get_first_day(nowdate()))
	filters.to_date = getdate(filters.get("to_date") or nowdate())
	requested_sales_person = filters.get("sales_person") or ""
	from client_akivision.utils.order_record_permissions import get_current_sales_person, is_scoped_user
	if is_scoped_user("Sales Order"):
		filters.sales_person = get_current_sales_person() or "__NO_MAPPED_SALES_PERSON__"
	else:
		filters.sales_person = requested_sales_person
	filters.project_timeout_page = max(1, cint(filters.get("project_timeout_page") or 1))
	filters.project_timeout_page_length = min(2500, max(1, cint(filters.get("project_timeout_page_length") or 20)))
	if filters.from_date > filters.to_date:
		frappe.throw(_("开始日期不能晚于截止日期。"))
	return filters


def sales_person_exists_clause(parent_alias, filters, team_alias="kpi_sales_team"):
	"""Limit a sales document to one Sales Person when the dashboard filter is set."""
	from client_akivision.utils.order_record_permissions import get_order_scope_condition, is_scoped_user

	doctype = {"so": "Sales Order", "si": "Sales Invoice"}[parent_alias]
	condition = readable_rows(doctype, f"{parent_alias}.name")
	if is_scoped_user("Sales Order") and parent_alias == "so":
		return condition + f" AND ({get_order_scope_condition('Sales Order', alias=parent_alias)})"
	if not filters.get("sales_person"):
		return condition
	return condition + f""" AND EXISTS (
		SELECT 1 FROM `tabSales Team` {team_alias}
		WHERE {team_alias}.parent = {parent_alias}.name AND {team_alias}.parenttype = '{doctype}'
			AND {team_alias}.parentfield = 'sales_team' AND {team_alias}.sales_person = %(sales_person)s
	)"""


def _order_comparison_periods(filters):
	"""Return the previous equal-length range and the matching prior-year range."""
	span = date_diff(filters.to_date, filters.from_date) + 1
	previous_to = add_days(filters.from_date, -1)
	previous_from = add_days(previous_to, -(span - 1))
	return {
		"current": (filters.from_date, filters.to_date),
		"previous": (previous_from, previous_to),
		"year_ago": (add_months(filters.from_date, -12), add_months(filters.to_date, -12)),
	}


def _sales_order_count(filters, date_range):
	from_date, to_date = date_range
	person_clause = sales_person_exists_clause("so", filters, "comparison_sales_team")
	row = frappe.db.sql(
		f"""SELECT COUNT(*) AS order_count FROM `tabSales Order` so
		WHERE so.docstatus = 1 AND so.company = %(company)s
		AND so.transaction_date BETWEEN %(comparison_from)s AND %(comparison_to)s{person_clause}""",
		{**filters, "comparison_from": from_date, "comparison_to": to_date},
		as_dict=True,
	)[0]
	return cint(row.order_count)


def _comparison_rate(current, baseline):
	if not baseline:
		return None
	return flt(current - baseline) / flt(baseline)


def get_sales_order_comparison(filters, *, current=None):
	periods = _order_comparison_periods(filters)
	if current is None:
		current = _sales_order_count(filters, periods["current"])
	previous = _sales_order_count(filters, periods["previous"])
	year_ago = _sales_order_count(filters, periods["year_ago"])
	return {
		"current_count": current,
		"previous_count": previous,
		"year_ago_count": year_ago,
		"mom_rate": _comparison_rate(current, previous),
		"yoy_rate": _comparison_rate(current, year_ago),
		"period": {"from_date": str(periods["current"][0]), "to_date": str(periods["current"][1])},
		"previous_period": {"from_date": str(periods["previous"][0]), "to_date": str(periods["previous"][1])},
		"year_ago_period": {"from_date": str(periods["year_ago"][0]), "to_date": str(periods["year_ago"][1])},
	}


def check_dashboard_access():
	if not can_view_dashboard():
		frappe.throw(_("您没有查看运营指标看板的权限。"), frappe.PermissionError)


@frappe.whitelist()
def get_kpi_dashboard_data(filters=None):
	check_dashboard_access()
	filters = normalise_filters(filters, dashboard=True)
	invoice_balances = get_receivable_invoice_balances(filters)
	aging_rows = get_receivable_aging_rows(filters, invoice_balances)
	purchase_delay_rows = get_purchase_delay_rows(filters)
	sales = get_sales_kpis(filters)
	delivery = get_delivery_kpis(filters)
	salesperson_limit = None if str(filters.get("salesperson_limit") or "top10").lower() in {"all", "全部"} else 10
	return {
		"filters": {
			"company": filters.company,
			"currency": frappe.get_cached_value("Company", filters.company, "default_currency"),
			"from_date": str(filters.from_date),
			"to_date": str(filters.to_date),
			"salesperson_limit": "all" if salesperson_limit is None else salesperson_limit,
			"sales_person": filters.sales_person,
		},
		"drilldown_permissions": get_drilldown_permissions(),
		"operations_drilldowns": get_operations_drilldowns(filters),
		"sales": sales,
		"delivery": delivery,
		"receivable": get_receivable_kpis(filters, aging_rows),
		"salesperson": get_salesperson_kpis(filters, limit=salesperson_limit, invoice_balances=invoice_balances),
		"salesperson_limit": "all" if salesperson_limit is None else salesperson_limit,
		"year_over_year": get_year_over_year_kpis(filters, invoice_balances, sales=sales),
		"reconciliation": get_reconciliation_kpis(filters, delivery=delivery),
		"aging": {"distribution": get_aging_distribution(aging_rows), "top_customers": get_overdue_customers(aging_rows)},
		"operations": get_operations_kpis(filters, purchase_delay_rows),
		"production_trend": get_production_trend(filters),
		"delayed_suppliers": [row for row in purchase_delay_rows if row.delayed_order_count][:10],
		"high_tech": get_high_tech_kpis(filters, sales=sales),
		"high_tech_trend": get_high_tech_trend(filters),
		"high_tech_projects": get_high_tech_project_rows(filters)[:10],
	}


@frappe.whitelist()
def get_project_progress_timeout_data(filters=None):
	check_project_timeout_access()
	filters = normalise_filters(filters)
	return get_project_progress_timeout_rows(filters)


def get_project_progress_timeout_rows(filters, paginate=True):
	"""Return completed project steps whose completion date exceeded the planned date."""
	projects = frappe.get_list(
		"Project",
		filters={"company": filters.company},
		fields=["name", "project_name"],
		limit_page_length=0,
	)
	if not projects:
		return {"rows": [], "total": 0, "page": filters.project_timeout_page, "page_length": filters.project_timeout_page_length}

	project_names = [project.name for project in projects]
	project_titles = {project.name: project.project_name for project in projects}
	rows = frappe.get_all(
		"Project Progress Item",
		filters={
			"parenttype": "Project",
			"parent": ["in", project_names],
			"status": "已完成",
			"actual_completed_on": ["between", [str(filters.from_date), str(add_days(filters.to_date, 1))]],
		},
		fields=["parent as project", "subject as step_name", "expected_end_date", "actual_completed_on", "remarks", "idx"],
		order_by="actual_completed_on desc, parent asc, idx asc",
		limit_page_length=0,
	)
	rows = [
		row for row in rows
		if row.expected_end_date and row.actual_completed_on
		and filters.from_date <= getdate(row.actual_completed_on) <= filters.to_date
		and getdate(row.actual_completed_on) > getdate(row.expected_end_date)
	]
	for row in rows:
		row.project_name = project_titles.get(row.project) or row.project

	total = len(rows)
	if paginate:
		start = (filters.project_timeout_page - 1) * filters.project_timeout_page_length
		rows = rows[start:start + filters.project_timeout_page_length]
	return {
		"rows": rows,
		"total": total,
		"page": filters.project_timeout_page,
		"page_length": filters.project_timeout_page_length,
	}


def _workspace_card(metric_data, route, filters, route_options=None):
	"""Adapt one KPI metric to Frappe's native Number Card response format."""
	options = {"company": filters.company, "from_date": str(filters.from_date), "to_date": str(filters.to_date)}
	options.update(route_options or {})
	return {
		"value": metric_data.get("value"),
		"fieldtype": metric_data.get("datatype", "Float"),
		"route": route,
		"route_options": options,
	}


def _get_workspace_metric(section, key, route, filters=None):
	check_dashboard_access()
	filters = normalise_filters(filters, dashboard=True)
	# A single Number Card must not compute all other dashboard sections.
	if section == "receivable":
		data = get_receivable_kpis(filters, get_receivable_aging_rows(filters))
	elif section == "operations":
		data = get_operations_kpis(filters, keys={key})
	else:
		data = {
			"sales": get_sales_kpis,
			"delivery": get_delivery_kpis,
			"high_tech": get_high_tech_kpis,
		}[section](filters)
	return _workspace_card(data[key], route, filters)


@frappe.whitelist()
def workspace_sales_amount(filters=None):
	return _get_workspace_metric("sales", "total_sales_amount", ["query-report", "Sales Order List"], filters)


@frappe.whitelist()
def workspace_sales_orders(filters=None):
	return _get_workspace_metric("sales", "total_orders", ["query-report", "Sales Order List"], filters)


@frappe.whitelist()
def workspace_delivery_completed(filters=None):
	check_dashboard_access()
	filters = normalise_filters(filters, dashboard=True)
	return _workspace_card(
		get_delivery_kpis(filters)["completed_orders"],
		["query-report", "Sales Order List"],
		filters,
		{"status": "已完成"},
	)


@frappe.whitelist()
def workspace_received_amount(filters=None):
	return _get_workspace_metric("receivable", "received_amount", ["query-report", "Receivable Aging Analysis"], filters)


@frappe.whitelist()
def workspace_receivable_amount(filters=None):
	return _get_workspace_metric("receivable", "receivable_amount", ["query-report", "Receivable Aging Analysis"], filters)


@frappe.whitelist()
def workspace_production_completion(filters=None):
	return _get_workspace_metric("operations", "production_completion_rate", ["List", "Work Order"], filters)


@frappe.whitelist()
def workspace_inventory_value(filters=None):
	return _get_workspace_metric("operations", "realtime_inventory_amount", ["query-report", "Realtime Inventory"], filters)


@frappe.whitelist()
def workspace_high_tech_revenue(filters=None):
	return _get_workspace_metric("high_tech", "high_tech_revenue", ["query-report", "High Tech Revenue Analysis"], filters)


def _sales_totals(filters, person_clause):
	return frappe.db.sql(
		f"""
		SELECT COUNT(*) AS total_orders, COALESCE(SUM(base_grand_total), 0) AS total_sales_amount,
			COALESCE(SUM(CASE WHEN custom_is_high_tech_revenue = 1 THEN base_grand_total ELSE 0 END), 0) AS high_tech_revenue
		FROM `tabSales Order` so
		WHERE docstatus = 1 AND company = %(company)s
			AND transaction_date BETWEEN %(from_date)s AND %(to_date)s{person_clause}
		""",
		filters,
		as_dict=True,
	)[0]


def get_sales_kpis(filters):
	person_clause = sales_person_exists_clause("so", filters)
	row = _sales_totals(filters, person_clause)
	total = flt(row.total_sales_amount)
	status_rows = frappe.db.sql(
		f"""
		SELECT status, COUNT(*) AS order_count, COALESCE(SUM(base_grand_total), 0) AS order_amount,
			COALESCE(SUM(CASE WHEN per_delivered >= 100 AND per_billed >= 100 THEN 1 ELSE 0 END), 0) AS fully_completed,
			COALESCE(SUM(CASE WHEN per_delivered >= 100 AND per_billed >= 100 THEN base_grand_total ELSE 0 END), 0) AS completed_amount
		FROM `tabSales Order` so
		WHERE so.docstatus = 1 AND so.company = %(company)s
			AND so.transaction_date BETWEEN %(from_date)s AND %(to_date)s{person_clause}
		GROUP BY status
		""", filters, as_dict=True,
	)
	status_summary = {row.status or "未指定": {"count": cint(row.order_count), "amount": flt(row.order_amount)} for row in status_rows}
	return {
		"total_orders": metric(row.total_orders, "Int", get_target("total_orders", filters)),
		"total_sales_amount": metric(total, "Currency", get_target("total_sales_amount", filters)),
		"high_tech_revenue": metric(row.high_tech_revenue, "Currency", get_target("high_tech_revenue", filters)),
		"high_tech_ratio": metric(percent(row.high_tech_revenue, total), "Percent", get_target("high_tech_ratio", filters)),
		"fully_completed_orders": metric(sum(cint(r.fully_completed) for r in status_rows), "Int"),
		"fully_completed_amount": metric(flt(sum(r.completed_amount or 0 for r in status_rows)), "Currency"),
		"order_status": metric(" / ".join(f"{status}: {value['count']}" for status, value in status_summary.items()) or "无数据", "Data"),
		"order_comparison": get_sales_order_comparison(filters, current=cint(row.total_orders)),
	}


def get_delivery_kpis(filters):
	person_clause = sales_person_exists_clause("so", filters)
	rows = frappe.db.sql(
		f"""
		SELECT so.name, so.per_billed,
			MIN(CASE WHEN soi.delivered_qty >= soi.qty THEN 1 ELSE 0 END) AS fully_delivered,
			MAX(CASE WHEN soi.delivered_qty > 0 THEN 1 ELSE 0 END) AS any_delivered
		FROM `tabSales Order` so
		INNER JOIN `tabSales Order Item` soi ON soi.parent = so.name
		WHERE so.docstatus = 1 AND so.company = %(company)s
			AND so.transaction_date BETWEEN %(from_date)s AND %(to_date)s{person_clause}
		GROUP BY so.name, so.per_billed
		""",
		filters,
		as_dict=True,
	)
	invoices = get_sales_order_invoice_payment_details([row.name for row in rows], dashboard_company=filters.company)
	fully_delivered = sum(flt(row.fully_delivered) == 1 for row in rows)
	final_completed = sum(
		flt(row.fully_delivered) == 1
		and flt(row.per_billed) >= 100
		and invoices.get(row.name, {}).get("has_invoice")
		and invoices.get(row.name, {}).get("all_paid")
		for row in rows
	)
	in_progress = sum(flt(row.fully_delivered) != 1 and flt(row.any_delivered) == 1 for row in rows)
	undelivered = len(rows) - fully_delivered - in_progress
	return {
		"completed_orders": metric(final_completed, "Int", get_target("completed_orders", filters)),
		"pending_orders": metric(len(rows) - final_completed, "Int", get_target("pending_orders", filters)),
		"fully_delivered_orders": metric(fully_delivered, "Int"),
		# Delivered means at least one item has shipped; fully delivered means all items shipped.
		"delivered_orders": metric(sum(flt(row.any_delivered) == 1 for row in rows), "Int", get_target("delivered_orders", filters)),
		"delivering_orders": metric(in_progress, "Int", get_target("delivering_orders", filters)),
		"undelivered_orders": metric(undelivered, "Int", get_target("undelivered_orders", filters)),
	}


def get_receivable_aging_rows(filters, invoice_balances=None):
	if invoice_balances is None:
		invoice_balances = get_receivable_invoice_balances(filters)
	rules = get_aging_rules()
	fields = (
		"sales_invoice", "customer", "customer_name", "posting_date", "currency",
		"due_date", "installment_number", "grand_total", "outstanding_amount",
	)
	rows = []
	for installment in split_receivable_installments(invoice_balances, filters.to_date):
		row = frappe._dict({field: installment.get(field) for field in fields})
		rows.append(row)
		row.days_until_due = None
		row.receivable_days = 0
		row.aging_key = None
		row.aging_label = None
		row.risk_level = None
		if row.outstanding_amount is None:
			row.status = _("Missing Payment Ledger")
			continue
		if row.outstanding_amount == 0:
			row.status = "已结清"
			continue
		if row.outstanding_amount < 0:
			row.status = _("Unallocated Credit")
			row.aging_key = "credit"
		else:
			row.status = "未结清"
			if not row.due_date:
				row.aging_key = "missing_due_date"
			else:
				row.days_until_due = date_diff(row.due_date, filters.to_date)
				if row.days_until_due >= 0:
					row.aging_key = "not_due"
				else:
					row.receivable_days = -row.days_until_due
					row.aging_key, row.aging_label, row.risk_level = resolve_aging_rule(row.receivable_days, rules)
		if row.aging_key in AGING_CATEGORY_LABELS:
			row.aging_label = _(AGING_CATEGORY_LABELS[row.aging_key])
	return rows


def _base_receipts(company):
	# Payment Entry.Receive allocations are in the party account currency.
	# Match PaymentEntry.calculate_base_allocated_amount_for_reference per reference.
	currency = frappe.get_cached_value("Company", company, "default_currency")
	precision = frappe.get_precision("Payment Entry", "base_paid_amount", currency=currency)
	return f"SUM(ROUND(per.allocated_amount * pe.source_exchange_rate, {int(precision)}))"


def get_receivable_kpis(filters, aging_rows):
	person_clause = sales_person_exists_clause("si", filters, "kpi_collection_sales_team")
	person_clause += readable_rows("Payment Entry", "pe.name")
	receipts = _base_receipts(filters.company)
	collections = frappe.db.sql(
		f"""
		SELECT COALESCE({receipts}, 0) AS received_amount
		FROM `tabPayment Entry` pe
		INNER JOIN `tabPayment Entry Reference` per ON per.parent = pe.name
		INNER JOIN `tabSales Invoice` si ON si.name = per.reference_name AND si.company = pe.company AND si.docstatus = 1
		WHERE pe.docstatus = 1 AND pe.payment_type = 'Receive'
			AND per.reference_doctype = 'Sales Invoice' AND pe.company = %(company)s
			AND pe.posting_date BETWEEN %(from_date)s AND %(to_date)s{person_clause}
		""",
		filters,
		as_dict=True,
	)[0]
	open_rows = [row for row in aging_rows if flt(row.outstanding_amount) > 0]
	gross_balance = sum(row.outstanding_amount for row in open_rows)
	credit_balance = sum(row.outstanding_amount for row in aging_rows if row.aging_key == "credit")
	open_balance = gross_balance + credit_balance
	due_within_30 = sum(
		row.outstanding_amount
		for row in open_rows
		if row.days_until_due is not None and 0 <= row.days_until_due <= 30
	)
	overdue_1_30 = sum(row.outstanding_amount for row in open_rows if 1 <= row.receivable_days <= 30)
	overdue_90 = sum(row.outstanding_amount for row in open_rows if row.receivable_days > 90)
	weighted_days = sum(row.outstanding_amount * row.receivable_days for row in open_rows)
	month_filters = frappe._dict(filters.copy())
	month_filters.from_date = get_first_day(filters.to_date)
	target = get_target("collection_amount_monthly", month_filters)
	month_received = frappe.db.sql(
		f"""SELECT COALESCE({receipts}, 0)
			FROM `tabPayment Entry` pe INNER JOIN `tabPayment Entry Reference` per ON per.parent = pe.name
			INNER JOIN `tabSales Invoice` si ON si.name = per.reference_name AND si.company = pe.company AND si.docstatus = 1
			WHERE pe.docstatus = 1 AND pe.payment_type = 'Receive' AND per.reference_doctype = 'Sales Invoice'
				AND pe.company = %(company)s AND pe.posting_date BETWEEN %(from_date)s AND %(to_date)s{person_clause}""",
		month_filters,
	)[0][0]
	currency = frappe.get_cached_value("Company", filters.company, "default_currency")

	def balance_metric(amount, target=None):
		return dict(metric(amount, "Currency", target), currency=currency)

	return {
		"received_amount": balance_metric(collections.received_amount, get_target("received_amount", filters)),
		"receivable_amount": balance_metric(open_balance, get_target("receivable_amount", filters)),
		"settled_documents": metric(len({row.sales_invoice for row in aging_rows if row.status == "已结清"}), "Int", get_target("settled_documents", filters)),
		"unsettled_documents": metric(len({row.sales_invoice for row in open_rows}), "Int", get_target("unsettled_documents", filters)),
		"average_receivable_days": metric(percent(weighted_days, gross_balance), "Float", get_target("average_receivable_days", filters)),
		"overdue_over_90": balance_metric(overdue_90, get_target("overdue_over_90", filters)),
		"receivable_turnover_days": metric(percent(weighted_days, gross_balance), "Float", get_target("receivable_turnover_days", filters)),
		"total_receivable_balance": balance_metric(open_balance, get_target("receivable_amount", filters)),
		"gross_receivable_balance": balance_metric(gross_balance),
		"unallocated_credits": balance_metric(credit_balance),
		"aging_0_30": balance_metric(due_within_30),
		"aging_overdue_1_30": balance_metric(overdue_1_30),
		"aging_31_90": balance_metric(sum(r.outstanding_amount for r in open_rows if 31 <= r.receivable_days <= 90)),
		"aging_over_90": balance_metric(overdue_90, get_target("overdue_over_90", filters)),
		"monthly_collection_completion": get_monthly_collection_completion(month_received, target),
	}


def get_monthly_collection_completion(month_received, target):
	"""Calculate the monthly collection completion from the configured target."""
	return metric(percent(month_received, target["target_value"]) if target else None, "Percent", target)


def _can_open_report(name):
	if not frappe.db.exists("Report", name):
		return False
	if name == "Realtime Inventory":
		from client_akivision.utils.inventory_navigation import can_view_realtime_inventory
		return can_view_realtime_inventory()
	report = frappe.get_cached_doc("Report", name)
	if report.disabled or not report.is_permitted() or not frappe.has_permission(report.ref_doctype, "report"):
		return False
	if name == "High-tech Revenue Analysis":
		from client_akivision.utils.project_permissions import is_project_finance_user
		return is_project_finance_user()
	return True


def get_drilldown_permissions():
	"""Expose report access flags without duplicating role rules in the browser."""
	return {
		key: _can_open_report(report_name)
		for key, report_name in DRILLDOWN_REPORTS.items()
	}


def get_operations_drilldowns(filters):
	"""Return only permitted, source-aligned routes for operations metrics."""
	result = {}
	for metric_key, definition in OPERATION_DRILLDOWNS.items():
		if definition.get("report"):
			permitted = _can_open_report(definition["report"])
		else:
			permitted = frappe.has_permission(definition["doctype"], "read")
		if not permitted:
			continue

		route_options = {"company": filters.company}
		if definition["route"][0] == "query-report":
			route_options.update({"from_date": str(filters.from_date), "to_date": str(filters.to_date)})
		elif definition.get("date_field"):
			route_options[definition["date_field"]] = ["between", [str(filters.from_date), str(filters.to_date)]]
		result[metric_key] = {"route": definition["route"], "route_options": route_options}
	return result


def get_salesperson_kpis(filters, limit=10, invoice_balances=None):
	person_clause = " AND st.sales_person = %(sales_person)s" if filters.get("sales_person") else ""
	from client_akivision.utils.order_record_permissions import is_scoped_user
	if is_scoped_user("Sales Order"):
		person_clause = " AND st.sales_person = %(sales_person)s"
	delivery_rows = frappe.db.sql(
		f"""
		SELECT st.sales_person, COUNT(DISTINCT dn.name) AS delivery_count,
			COALESCE(SUM(dni.base_amount * COALESCE(st.allocated_percentage, 0) / 100), 0) AS delivery_amount
		FROM `tabDelivery Note` dn
		INNER JOIN `tabDelivery Note Item` dni ON dni.parent = dn.name
		INNER JOIN `tabSales Order` so ON so.name = dni.against_sales_order AND so.company = dn.company
		INNER JOIN `tabSales Team` st ON st.parent = so.name AND st.parenttype = 'Sales Order' AND st.parentfield = 'sales_team'
		WHERE dn.docstatus = 1 AND dn.company = %(company)s
			{readable_rows("Delivery Note", "dn.name")}{readable_rows("Sales Order", "so.name")}
			AND dn.posting_date BETWEEN %(from_date)s AND %(to_date)s{person_clause}
		GROUP BY st.sales_person ORDER BY delivery_amount DESC
		""",
		filters,
		as_dict=True,
	)
	data = {
		row.sales_person: frappe._dict(
			{"sales_person": row.sales_person, "delivery_count": flt(row.delivery_count), "delivery_amount": flt(row.delivery_amount), "personal_received": 0, "personal_receivable": 0, "order_amount": 0}
		)
		for row in delivery_rows
		if row.sales_person
	}
	order_rows = frappe.db.sql(
		f"""SELECT st.sales_person,
			COALESCE(SUM(so.base_grand_total * COALESCE(st.allocated_percentage, 0) / 100), 0) AS order_amount
		FROM `tabSales Order` so INNER JOIN `tabSales Team` st ON st.parent = so.name
			AND st.parenttype = 'Sales Order' AND st.parentfield = 'sales_team'
		WHERE so.docstatus = 1 AND so.company = %(company)s AND so.transaction_date BETWEEN %(from_date)s AND %(to_date)s{person_clause}
			{readable_rows("Sales Order", "so.name")}
		GROUP BY st.sales_person""",
		filters,
		as_dict=True,
	)
	financial_rows = frappe.db.sql(
		f"""SELECT st.sales_person,
			COALESCE(SUM(COALESCE(receipts.received_amount, 0) * COALESCE(st.allocated_percentage, 0) / 100), 0) AS personal_received
		FROM `tabSales Invoice` si INNER JOIN `tabSales Team` st ON st.parent = si.name
			AND st.parenttype = 'Sales Invoice' AND st.parentfield = 'sales_team'
		LEFT JOIN (
			SELECT per.reference_name AS sales_invoice, {_base_receipts(filters.company)} AS received_amount
			FROM `tabPayment Entry` pe INNER JOIN `tabPayment Entry Reference` per ON per.parent = pe.name
			WHERE pe.docstatus = 1 AND pe.payment_type = 'Receive' AND per.reference_doctype = 'Sales Invoice'
				AND pe.company = %(company)s AND pe.posting_date BETWEEN %(from_date)s AND %(to_date)s
				{readable_rows("Payment Entry", "pe.name")}
			GROUP BY per.reference_name
		) receipts ON receipts.sales_invoice = si.name
		WHERE si.docstatus = 1 AND si.company = %(company)s AND si.posting_date BETWEEN %(from_date)s AND %(to_date)s{person_clause}
			{readable_rows("Sales Invoice", "si.name")}
		GROUP BY st.sales_person""",
		filters,
		as_dict=True,
	)
	if invoice_balances is None:
		invoice_balances = get_receivable_invoice_balances(filters)
	open_balances = {invoice.sales_invoice: invoice.outstanding_amount for invoice in invoice_balances if invoice.outstanding_amount}
	salesperson_balances = defaultdict(float)
	for batch in create_batch(list(open_balances), 500):
		team_filters = {"parenttype": "Sales Invoice", "parentfield": "sales_team", "parent": ["in", batch]}
		if filters.get("sales_person"):
			team_filters["sales_person"] = filters.sales_person
		for member in frappe.get_all("Sales Team", filters=team_filters, fields=["parent", "sales_person", "allocated_percentage"]):
			salesperson_balances[member.sales_person] += open_balances[member.parent] * flt(member.allocated_percentage) / 100
	balance_rows = [frappe._dict(sales_person=person, personal_receivable=amount) for person, amount in salesperson_balances.items()]
	for row in order_rows + financial_rows + balance_rows:
		if not row.sales_person:
			continue
		entry = data.setdefault(row.sales_person, frappe._dict({"sales_person": row.sales_person, "delivery_count": 0, "delivery_amount": 0, "personal_received": 0, "personal_receivable": 0, "order_amount": 0}))
		for field in ("order_amount", "personal_received", "personal_receivable"):
			if field in row:
				entry[field] = flt(row[field])
	for row in data.values():
		row.delivery_rate = percent(row.delivery_amount, row.order_amount)
		row.collection_rate = percent(row.personal_received, row.personal_received + row.personal_receivable)
	rows = sorted(data.values(), key=lambda row: row.delivery_amount, reverse=True)
	return rows if limit is None else rows[: max(1, min(int(limit), 500))]


def get_year_over_year_kpis(filters, invoice_balances=None, *, sales=None):
	previous = frappe._dict(filters.copy())
	# Compare the same calendar period instead of subtracting 365 days, which
	# shifts leap-year and month boundaries.
	previous.from_date = add_months(filters.from_date, -12)
	previous.to_date = add_months(filters.to_date, -12)
	clause = sales_person_exists_clause("so", filters)
	current_sales = sales["total_sales_amount"]["value"] if sales is not None else flt(_sales_totals(filters, clause).total_sales_amount)
	previous_sales = flt(_sales_totals(previous, clause).total_sales_amount)
	if invoice_balances is None:
		invoice_balances = get_receivable_invoice_balances(filters)
	current_ar = sum(flt(row.outstanding_amount) for row in invoice_balances)
	previous_ar = sum(flt(row.outstanding_amount) for row in get_receivable_invoice_balances(previous))
	return {
		"prior_sales_amount": metric(previous_sales, "Currency", get_target("prior_sales_amount", filters)),
		"sales_growth_rate": metric(percent(current_sales - previous_sales, previous_sales), "Percent", get_target("sales_growth_rate", filters)),
		"receivable_growth_rate": metric(percent(current_ar - previous_ar, previous_ar), "Percent", get_target("receivable_growth_rate", filters)),
	}


def get_reconciliation_kpis(filters, *, delivery=None):
	if delivery is None:
		delivery = get_delivery_kpis(filters)
	person_clause = sales_person_exists_clause("so", filters)
	mismatches = frappe.db.sql(
		f"""SELECT COUNT(*) FROM (
			SELECT so.name, so.status,
				MIN(CASE WHEN soi.delivered_qty >= soi.qty THEN 1 ELSE 0 END) AS fully_delivered,
				MAX(CASE WHEN soi.delivered_qty > 0 THEN 1 ELSE 0 END) AS any_delivered
			FROM `tabSales Order` so INNER JOIN `tabSales Order Item` soi ON soi.parent = so.name
			WHERE so.docstatus = 1 AND so.company = %(company)s AND so.transaction_date BETWEEN %(from_date)s AND %(to_date)s{person_clause}
			GROUP BY so.name, so.status
			HAVING (
				(so.status IN ('Completed', 'Closed') AND fully_delivered = 0)
				OR (so.status IN ('To Deliver', 'To Deliver and Bill') AND any_delivered = 1)
				OR (so.status = 'Partially Delivered' AND any_delivered = 0)
			)
		) AS mismatched_orders""",
		filters,
	)[0][0]
	return {
		"unfinished_orders": metric(delivery["pending_orders"]["value"], "Int", get_target("unfinished_orders", filters)),
		"status_mismatch_count": metric(mismatches, "Int", get_target("status_mismatch_count", filters)),
	}


def get_aging_distribution(rows):
	buckets = {"not_due": {"label": _(AGING_CATEGORY_LABELS["not_due"]), "amount": 0}}
	buckets.update({rule.key: {"label": rule.label, "amount": 0} for rule in get_aging_rules()})
	for row in rows:
		if row.outstanding_amount:
			bucket = buckets.setdefault(row.aging_key, {"label": row.aging_label, "amount": 0})
			bucket["amount"] += row.outstanding_amount
	gross_balance = sum(bucket["amount"] for key, bucket in buckets.items() if key != "credit")
	currency = rows[0].currency if rows else None
	return [
		{"key": key, **bucket, "currency": currency, "ratio": None if key == "credit" else percent(bucket["amount"], gross_balance)}
		for key, bucket in buckets.items()
	]


def get_overdue_customers(rows):
	customers = defaultdict(lambda: {"overdue_amount": 0, "overdue_days": 0})
	for row in rows:
		if flt(row.outstanding_amount) > 0 and row.receivable_days > 30:
			customer = customers[row.customer]
			customer.update({"customer": row.customer, "customer_name": row.customer_name, "currency": row.currency})
			customer["overdue_amount"] += row.outstanding_amount
			if row.receivable_days > customer["overdue_days"]:
				customer["overdue_days"] = row.receivable_days
				customer["risk_level"] = row.risk_level
	return sorted(customers.values(), key=lambda row: (row["overdue_amount"], row["overdue_days"]), reverse=True)[:10]


def get_operations_kpis(filters, po_rows=None, *, keys=None):
	"""Only run the queries needed for the caller's authorized metrics."""
	metrics = {}

	def add(key, value, datatype):
		metrics[key] = metric(value, datatype, get_target(key, filters))

	if keys is None or "production_completion_rate" in keys:
		work_orders = frappe.db.sql(
			f"""SELECT COALESCE(SUM(qty), 0) AS planned, COALESCE(SUM(produced_qty), 0) AS produced
			FROM `tabWork Order` wo WHERE docstatus = 1 AND company = %(company)s
				AND planned_start_date BETWEEN %(from_date)s AND %(to_date)s{readable_rows("Work Order", "wo.name")}""",
			filters, as_dict=True,
		)[0]
		add("production_completion_rate", percent(work_orders.produced, work_orders.planned), "Percent")
	if keys is None or "purchase_on_time_rate" in keys:
		po_rows = po_rows if po_rows is not None else get_purchase_delay_rows(filters)
		# Future commitments must not dilute the on-time rate.
		total_po = sum(row["evaluated_order_count"] for row in po_rows)
		on_time = sum(row["on_time_order_count"] for row in po_rows)
		add("purchase_on_time_rate", percent(on_time, total_po), "Percent")
	if keys is None or "realtime_inventory_amount" in keys:
		excluded = get_inventory_excluded_warehouses(filters.company)
		exclude = " AND w.name NOT IN %(excluded)s" if excluded else ""
		inventory_value = frappe.db.sql(
			f"""SELECT COALESCE(SUM(b.actual_qty * b.valuation_rate), 0)
			FROM `tabBin` b INNER JOIN `tabWarehouse` w ON w.name = b.warehouse
			WHERE w.company = %(company)s AND w.is_group = 0 AND w.disabled = 0{exclude}
				{readable_rows("Bin", "b.name")}{readable_rows("Warehouse", "w.name")}""",
			{**filters, "excluded": tuple(excluded)},
		)[0][0]
		add("realtime_inventory_amount", inventory_value, "Currency")
	if keys is None or "safety_stock_warning_count" in keys:
		warnings = frappe.db.sql(
			f"""SELECT COUNT(DISTINCT CONCAT(i.name, '|', ir.warehouse))
			FROM `tabItem` i INNER JOIN `tabItem Reorder` ir ON ir.parent = i.name
			LEFT JOIN `tabBin` b ON b.item_code = i.name AND b.warehouse = ir.warehouse
			INNER JOIN `tabWarehouse` w ON w.name = ir.warehouse
			WHERE i.disabled = 0 AND i.is_stock_item = 1 AND w.company = %(company)s AND w.is_group = 0 AND w.disabled = 0
				{readable_rows("Item", "i.name")}{readable_rows("Warehouse", "w.name")}
				AND (b.name IS NULL OR (1=1{readable_rows("Bin", "b.name")}))
				AND ((i.safety_stock > 0 AND COALESCE(b.projected_qty, 0) <= i.safety_stock)
				 OR (ir.warehouse_reorder_level > 0 AND COALESCE(b.projected_qty, 0) <= ir.warehouse_reorder_level))""",
			filters,
		)[0][0]
		add("safety_stock_warning_count", warnings, "Int")
	if keys is None or "purchase_in_transit_amount" in keys:
		in_transit = frappe.db.sql(
			f"""SELECT COALESCE(SUM(GREATEST(poi.qty - COALESCE(poi.received_qty, 0), 0) * poi.base_rate), 0)
			FROM `tabPurchase Order` po INNER JOIN `tabPurchase Order Item` poi ON poi.parent = po.name
			WHERE po.docstatus = 1 AND po.company = %(company)s AND po.transaction_date BETWEEN %(from_date)s AND %(to_date)s
				AND IFNULL(poi.qty, 0) > IFNULL(poi.received_qty, 0)
				AND COALESCE(po.status, '') NOT IN ('Closed', 'Cancelled'){readable_rows("Purchase Order", "po.name")}""",
			filters,
		)[0][0]
		add("purchase_in_transit_amount", in_transit, "Currency")
	if keys is None or "material_over_consumption_rate" in keys:
		consumption = frappe.db.sql(
			f"""SELECT COALESCE(SUM(required_qty), 0) AS required_qty,
				COALESCE(SUM(GREATEST(consumed_qty - required_qty, 0)), 0) AS excess_qty
			FROM `tabWork Order Item` woi INNER JOIN `tabWork Order` wo ON wo.name = woi.parent
			WHERE wo.docstatus = 1 AND wo.company = %(company)s
				AND wo.planned_start_date BETWEEN %(from_date)s AND %(to_date)s{readable_rows("Work Order", "wo.name")}""",
			filters, as_dict=True,
		)[0]
		add("material_over_consumption_rate", percent(consumption.excess_qty, consumption.required_qty), "Percent")
	return metrics


def get_inventory_excluded_warehouses(company=None):
	"""On-loan stock is excluded from this KPI. Sample stock held on site is included."""
	from client_akivision.utils.sample_loan_settings import warehouses

	if company:
		away = warehouses(company)[1]
	else:
		meta = frappe.get_meta("Stock Settings")
		away = frappe.db.get_single_value("Stock Settings", "custom_customer_loan_warehouse") if meta.has_field("custom_customer_loan_warehouse") else None
	return [away] if away else []


def get_production_trend(filters):
	rows = frappe.db.sql(
		f"""SELECT DATE_FORMAT(planned_start_date, '%%Y-%%m') AS period, COALESCE(SUM(qty), 0) AS planned_qty,
			COALESCE(SUM(produced_qty), 0) AS actual_qty FROM `tabWork Order` wo
		WHERE docstatus = 1 AND company = %(company)s AND planned_start_date BETWEEN %(from_date)s AND %(to_date)s
			{readable_rows("Work Order", "wo.name")}
		GROUP BY DATE_FORMAT(planned_start_date, '%%Y-%%m') ORDER BY period""",
		filters,
		as_dict=True,
	)
	for row in rows:
		row.completion_rate = percent(row.actual_qty, row.planned_qty)
	return rows


def get_purchase_delay_item_rows(filters, *, dashboard=False):
	"""Raw PO item rows with receipt aggregates, shared by delay reports and the rating engine."""
	from client_akivision.utils.order_record_permissions import get_order_scope_condition, is_scoped_user

	owner_condition = ""
	receipt_condition = ""
	if dashboard:
		# Supplier ratings use the same base query outside the interactive dashboard.
		owner_condition = readable_rows("Purchase Order", "po.name") + readable_rows("Supplier", "po.supplier")
		receipt_condition = " AND pr.company = po.company" + readable_rows("Purchase Receipt", "pr.name")
	if is_scoped_user("Purchase Order"):
		owner_condition += f" AND ({get_order_scope_condition('Purchase Order', alias='po')})"
	return frappe.db.sql(
		f"""
		SELECT po.supplier, po.supplier_name, po.name AS purchase_order,
			po.transaction_date AS order_date,
			poi.name AS purchase_order_item, poi.qty, poi.schedule_date AS expected_date,
			COALESCE(SUM(CASE WHEN pr.name IS NOT NULL THEN pri.qty ELSE 0 END), 0) AS received_qty,
			MAX(pr.posting_date) AS receipt_date
		FROM `tabPurchase Order` po
		INNER JOIN `tabPurchase Order Item` poi ON poi.parent = po.name
		LEFT JOIN `tabPurchase Receipt Item` pri ON pri.purchase_order_item = poi.name
		LEFT JOIN `tabPurchase Receipt` pr ON pr.name = pri.parent
			AND pr.docstatus = 1 AND pr.posting_date <= %(to_date)s{receipt_condition}
		WHERE po.docstatus = 1 AND po.company = %(company)s AND po.transaction_date BETWEEN %(from_date)s AND %(to_date)s{owner_condition}
		GROUP BY po.supplier, po.supplier_name, po.name, po.transaction_date, poi.name, poi.qty, poi.schedule_date
		""",
		filters,
		as_dict=True,
	)


def get_purchase_delay_rows(filters):
	rows = get_purchase_delay_item_rows(filters, dashboard=True)
	orders = get_purchase_order_delay_status(rows, filters.to_date)
	suppliers = defaultdict(
		lambda: {
			"order_count": 0,
			"evaluated_order_count": 0,
			"on_time_order_count": 0,
			"delayed_order_count": 0,
			"pending_order_count": 0,
			"unevaluable_order_count": 0,
			"total_delay_days": 0,
			"total_delivered_delay_days": 0,
			"open_overdue_days": [],
			"open_overdue_order_count": 0,
			"max_open_overdue_days": 0,
			"completed_order_count": 0,
			"total_lead_time_days": 0,
			"open_overdue_lead_days": 0,
			"max_lead_time_days": 0,
		}
	)
	for row in orders:
		entry = suppliers[row.supplier]
		entry.update({"supplier": row.supplier, "supplier_name": row.supplier_name})
		entry["order_count"] += 1
		if row.status == "on_time":
			entry["on_time_order_count"] += 1
		elif row.status == "delayed":
			entry["delayed_order_count"] += 1
			entry["total_delay_days"] += row.delay_days
			entry["total_delivered_delay_days"] += row.delivered_delay_days
			if row.open_overdue_days > 0:
				entry["open_overdue_days"].append(row.open_overdue_days)
				entry["open_overdue_order_count"] += 1
				entry["max_open_overdue_days"] = max(entry["max_open_overdue_days"], row.open_overdue_days)
		elif row.status == "unevaluable":
			entry["unevaluable_order_count"] += 1
		else:
			entry["pending_order_count"] += 1
		entry["evaluated_order_count"] = entry["on_time_order_count"] + entry["delayed_order_count"]
		if row.lead_time_days is not None:
			entry["max_lead_time_days"] = max(entry["max_lead_time_days"], row.lead_time_days)
			if row.open_overdue_days > 0:
				entry["open_overdue_lead_days"] += row.lead_time_days
			else:
				entry["completed_order_count"] += 1
				entry["total_lead_time_days"] += row.lead_time_days
	result = []
	risk_rules = get_purchase_delay_risk_rules()
	for row in suppliers.values():
		row["average_delay_days"] = percent(row["total_delay_days"], row["delayed_order_count"])
		row["average_lead_time_days"] = percent(
			row["total_lead_time_days"] + row["open_overdue_lead_days"],
			row["completed_order_count"] + row["open_overdue_order_count"],
		)
		row["risk_level"] = resolve_purchase_delay_risk_rule(row["average_delay_days"], risk_rules)
		result.append(frappe._dict(row))
	return sorted(result, key=lambda row: (row.delayed_order_count, row.average_delay_days), reverse=True)


def get_purchase_order_delay_status(item_rows, cutoff_date):
	"""Determine purchase delivery performance at order level as of a cutoff.

	An incomplete item is late only after its planned receipt date. Future or
	unscheduled items stay pending evaluation; this prevents a zero-day delay
	from being displayed as an overdue order. A delayed order uses the greatest
	delay among its delayed items.

	Orders whose items are all fully received also expose the actual lead time
	(last receipt date minus order date), independent of the schedule date.
	"""
	orders = defaultdict(list)
	for row in item_rows:
		if flt(row.get("qty")) > 0:
			orders[row.purchase_order].append(row)

	result = []
	# Overdue days for unreceived items only accrue up to today: a future
	# cutoff must not count time that has not elapsed yet.
	cutoff_date = min(getdate(cutoff_date), getdate(nowdate()))
	for purchase_order, rows in orders.items():
		# Establish the order-level reference row before evaluating open-delay
		# lead time.  The previous implementation assigned this after the loop,
		# which raised UnboundLocalError for overdue open orders.
		first = rows[0]
		delivered_delay = 0
		open_overdue = 0
		all_on_time = True
		fully_delivered = True
		all_qty_received = True
		has_due_item = False
		any_overdue = False
		last_receipt_date = None
		open_overdue_lead_days = None
		for row in rows:
			expected_date = getdate(row.expected_date) if row.expected_date else None
			fully_received = flt(row.received_qty) >= flt(row.qty)
			if not fully_received:
				all_qty_received = False
			if fully_received and row.receipt_date:
				receipt_date = getdate(row.receipt_date)
				last_receipt_date = max(last_receipt_date, receipt_date) if last_receipt_date else receipt_date
			else:
				fully_delivered = False
			if not expected_date:
				# 无承诺交期的行在收齐前会阻止整单判为按时交付。
				if not fully_received:
					all_on_time = False
				continue
			has_due_item = True
			if fully_received and row.receipt_date:
				delivered_delay = max(delivered_delay, max(0, date_diff(row.receipt_date, expected_date)))
			elif fully_received:
				# Receipt quantities without a submitted receipt date cannot be
				# evaluated reliably as on-time.
				all_on_time = False
			elif expected_date < cutoff_date:
				open_overdue = max(open_overdue, date_diff(cutoff_date, expected_date))
				any_overdue = True
				if first.get("order_date"):
					open_overdue_lead_days = max(
						open_overdue_lead_days or 0,
						max(0, date_diff(cutoff_date, first.order_date)),
					)
			else:
				all_on_time = False

		max_delay = max(delivered_delay, open_overdue)
		# 及时率只统计按期交付、逾期补交和截止日已逾期未交的订单。
		# 待评估和无法评估的订单均不计入分母。
		if any_overdue or delivered_delay > 0:
			status = "delayed"
		elif has_due_item and all_on_time:
			status = "on_time"
		elif not has_due_item and all_qty_received:
			status = "unevaluable"
		else:
			status = "pending"
		lead_time_days = None
		if fully_delivered and last_receipt_date and first.get("order_date"):
			lead_time_days = max(0, date_diff(last_receipt_date, first.order_date))
		elif open_overdue_lead_days is not None:
			# 逾期未交订单的实际交期按下单日至截止日的天数计算。
			lead_time_days = open_overdue_lead_days
		result.append(
			frappe._dict(
				{
					"purchase_order": purchase_order,
					"supplier": first.supplier,
					"supplier_name": first.supplier_name,
					"status": status,
					"delay_days": max_delay,
					# 已交付的延迟天数固定。在途逾期按截止日计算。
					"delivered_delay_days": delivered_delay,
					"open_overdue_days": open_overdue,
					"lead_time_days": lead_time_days,
				}
			)
		)
	return result


def get_high_tech_kpis(filters, *, sales=None):
	if sales is None:
		sales = get_sales_kpis(filters)
	projects = frappe.db.sql(
		f"""SELECT COUNT(*) FROM `tabProject` p
		WHERE p.company = %(company)s AND p.status NOT IN ('Completed', 'Cancelled')
			{readable_rows("Project", "p.name")}""",
		filters,
	)[0][0]
	rd_cost = frappe.db.sql(
		f"""SELECT COALESCE(SUM(pi.base_grand_total), 0) FROM `tabPurchase Invoice` pi
		INNER JOIN `tabProject` p ON p.name = pi.project AND p.company = pi.company
		WHERE pi.docstatus = 1 AND pi.company = %(company)s
			AND pi.posting_date BETWEEN %(from_date)s AND %(to_date)s
			{readable_rows("Purchase Invoice", "pi.name")}{readable_rows("Project", "p.name")}""",
		filters,
	)[0][0]
	return {
		"high_tech_revenue": high_tech_compliance_metric(sales["high_tech_revenue"]["value"], "Currency", "high_tech_revenue", filters),
		"total_revenue": high_tech_compliance_metric(sales["total_sales_amount"]["value"], "Currency", "total_revenue", filters),
		"high_tech_ratio": high_tech_compliance_metric(sales["high_tech_ratio"]["value"], "Percent", "high_tech_ratio", filters),
		"rd_project_count": high_tech_compliance_metric(projects, "Int", "rd_project_count", filters),
		"rd_expense_amount": high_tech_compliance_metric(rd_cost, "Currency", "rd_expense_amount", filters),
		"rd_expense_ratio": high_tech_compliance_metric(percent(rd_cost, sales["total_sales_amount"]["value"]), "Percent", "rd_expense_ratio", filters),
	}


def high_tech_compliance_metric(value, datatype, kpi_code, filters):
	"""Apply one consistent compliance vocabulary to the high-tech module."""
	is_ratio = datatype == "Percent"
	return compliance_metric(
		value,
		datatype,
		get_target(kpi_code, filters),
		passed_status="合规" if is_ratio else "达标",
		failed_status="不合规" if is_ratio else "未达标",
	)


def get_high_tech_trend(filters):
	person_clause = sales_person_exists_clause("so", filters)
	rows = frappe.db.sql(
		f"""SELECT YEAR(transaction_date) AS year, COALESCE(SUM(base_grand_total), 0) AS total_revenue,
			COALESCE(SUM(CASE WHEN custom_is_high_tech_revenue = 1 THEN base_grand_total ELSE 0 END), 0) AS high_tech_revenue
		FROM `tabSales Order` so WHERE docstatus = 1 AND company = %(company)s
			AND transaction_date BETWEEN DATE_SUB(DATE_FORMAT(%(to_date)s, '%%Y-01-01'), INTERVAL 2 YEAR) AND %(to_date)s{person_clause}
		GROUP BY YEAR(transaction_date) ORDER BY year""",
		filters,
		as_dict=True,
	)
	for row in rows:
		row.high_tech_ratio = percent(row.high_tech_revenue, row.total_revenue)
	return rows


def get_high_tech_project_rows(filters):
	if not can_view_dashboard():
		from client_akivision.utils.project_permissions import require_project_finance
		require_project_finance()
	person_clause = sales_person_exists_clause("so", filters)
	rows = frappe.db.sql(
		f"""SELECT so.project, COALESCE(p.project_name, so.project) AS project_name,
			COALESCE(SUM(so.base_grand_total), 0) AS high_tech_revenue
		FROM `tabSales Order` so INNER JOIN `tabProject` p ON p.name = so.project AND p.company = so.company
		WHERE so.docstatus = 1 AND so.company = %(company)s AND so.custom_is_high_tech_revenue = 1
			AND so.project IS NOT NULL AND so.project != '' AND so.transaction_date BETWEEN %(from_date)s AND %(to_date)s
			{person_clause}{readable_rows("Project", "p.name")}
		GROUP BY so.project, p.project_name ORDER BY high_tech_revenue DESC""",
		filters,
		as_dict=True,
	)
	total = sum(flt(row.high_tech_revenue) for row in rows)
	for row in rows:
		row.ratio = percent(row.high_tech_revenue, total)
	return rows


def get_aging_rules():
	rules = []
	if frappe.db.exists("DocType", "Aging Period Rule"):
		rules = frappe.get_all(
			"Aging Period Rule",
			filters={"enabled": 1},
			fields=["name", "label", "from_days", "to_days", "risk_level"],
			order_by="from_days, name",
		)
	rules = rules or [frappe._dict(rule) for rule in DEFAULT_AGING_RULES]
	reserved_labels = reserved_aging_labels()
	for rule in rules:
		# Older sites included invoices at or before their due date in the first range.
		if rule.label == "30天内到期" and rule.from_days == 0 and rule.to_days == 30:
			rule.label = "1-30 Days Overdue"
			rule.from_days = 1
		rule.key = f"rule:{rule.name}" if rule.name else f"default:{rule.from_days}:{rule.to_days}"
		label = _(rule.label).strip()
		if label.casefold() in reserved_labels or rule.label.strip().casefold() in reserved_labels:
			first_day = max(1, rule.from_days)
			label = (
				_("Overdue {0}-{1} Days").format(first_day, rule.to_days)
				if rule.to_days else _("Overdue {0}+ Days").format(first_day)
			)
		rule.label = label
	return rules


def get_purchase_delay_risk_rules():
	if not frappe.db.exists("DocType", "Purchase Delay Risk Rule"):
		return [frappe._dict(row) for row in DEFAULT_PURCHASE_DELAY_RISK_RULES]
	rules = frappe.get_all(
		"Purchase Delay Risk Rule",
		filters={"enabled": 1},
		fields=["label", "from_days", "to_days", "risk_level"],
		order_by="from_days",
	)
	return rules or [frappe._dict(row) for row in DEFAULT_PURCHASE_DELAY_RISK_RULES]


def resolve_purchase_delay_risk_rule(days, rules):
	for rule in rules:
		if days >= flt(rule.from_days) and (not rule.to_days or days <= flt(rule.to_days)):
			return rule.risk_level
	return _("Low Risk")


def resolve_aging_rule(days, rules):
	for rule in rules:
		if days >= flt(rule.from_days) and (not rule.to_days or days <= flt(rule.to_days)):
			return rule.key, rule.label, rule.risk_level
	return "unclassified", _(AGING_CATEGORY_LABELS["unclassified"]), _("低风险")


@request_cache
def _period_targets(user, company, month, quarter, year):
	"""One permission-filtered lookup per user, company and period within a request."""
	if not frappe.db.exists("DocType", "KPI Target") or not frappe.has_permission("KPI Target", "read", user=user):
		return {}
	periods = {("Monthly", month): 0, ("Quarterly", quarter): 1, ("Yearly", year): 2}
	rows = frappe.get_list(
		"KPI Target",
		filters={"company": company, "period_value": ["in", [month, quarter, year]]},
		fields=["kpi_code", "period_type", "period_value", "target_value", "warning_threshold",
			"danger_threshold", "evaluation_direction"],
		order_by="creation asc, name asc",
		limit_page_length=0,
	)
	targets = {}
	for row in rows:
		priority = periods.get((row.period_type, row.period_value))
		if priority is not None and (row.kpi_code not in targets or priority < targets[row.kpi_code][0]):
			targets[row.kpi_code] = (priority, row)
	return {key: row for key, (_, row) in targets.items()}


def get_target(kpi_code, filters):
	date = getdate(filters.to_date)
	return _period_targets(
		frappe.session.user, filters.company, date.strftime("%Y-%m"),
		f"{date.year}-Q{((date.month - 1) // 3) + 1}", str(date.year),
	).get(kpi_code)


def metric(value, datatype, target=None):
	value = None if value is None else flt(value) if datatype != "Int" else int(value or 0)
	target_direction = target.get("evaluation_direction") if target else None
	result = {
		"value": value,
		"datatype": datatype,
		"target": target.get("target_value") if target else None,
		"target_direction": target_direction,
		"target_progress": None,
		"status": "未设置",
	}
	if target and value is not None:
		result["achievement"] = get_target_achievement(value, target.target_value, target_direction)
		result["target_progress"] = get_target_progress(value, target.target_value, target_direction)
		result["status"] = "正常"
		if target.evaluation_direction == "Lower Is Better":
			if target.danger_threshold is not None and value >= flt(target.danger_threshold):
				result["status"] = "危险"
			elif target.warning_threshold is not None and value >= flt(target.warning_threshold):
				result["status"] = "预警"
		else:
			if target.danger_threshold is not None and value <= flt(target.danger_threshold):
				result["status"] = "危险"
			elif target.warning_threshold is not None and value <= flt(target.warning_threshold):
				result["status"] = "预警"
	return result


def get_target_achievement(value, target_value, evaluation_direction):
	"""Return a capped, direction-aware target achievement ratio.

	For a lower-is-better KPI, exceeding the target is a lower achievement;
	for example 1,810 against a 1,000 cap is 55.2%, not 181.0%. Values that
	are already better than target are capped at 100% instead of reporting an
	unbounded percentage.
	"""
	value = flt(value)
	target_value = flt(target_value)
	if target_value == 0:
		return 1 if value == 0 else 0

	if evaluation_direction == "Lower Is Better":
		achievement = target_value / value if value else 1
	else:
		achievement = value / target_value
	return max(0, min(1, flt(achievement)))


def get_target_progress(value, target_value, evaluation_direction):
	"""Return the direction-aware achievement as a percentage for progress UI."""
	return get_target_achievement(value, target_value, evaluation_direction) * 100


def compliance_metric(value, datatype, target, passed_status, failed_status):
	"""Return a target-based KPI with compliance-oriented status wording.

	High-tech revenue and ratio are statutory/business compliance indicators.
	They must communicate whether the configured annual target is met, instead of
	appearing as merely 'normal' when no warning thresholds are configured.
	"""
	result = metric(value, datatype, target)
	if not target or result["value"] is None:
		return result

	target_value = flt(target.target_value)
	if not target_value:
		return result

	if target.evaluation_direction == "Lower Is Better":
		is_compliant = flt(result["value"]) <= target_value
	else:
		is_compliant = flt(result["value"]) >= target_value
	result["status"] = passed_status if is_compliant else failed_status
	return result


def percent(numerator, denominator):
	return flt(numerator) / flt(denominator) if flt(denominator) else 0
