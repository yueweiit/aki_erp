"""Read-only dashboard during temporary protection. Never expose the unrestricted reports or exports."""

import frappe
from frappe import _

from client_akivision.client_akivision.api import operations_kpi as kpi
from client_akivision.client_akivision.api.operations_kpi_cost import normalise_cost_filters
from client_akivision.utils import amount_protection, kpi_page_permissions
from client_akivision.utils.operations_kpi_cost import build_cost_dashboard_data
from client_akivision.utils.project_permissions import is_project_finance_user


def _operations(filters, rights):
	"""The original operations panel mixes purchase prices and inventory valuation."""
	keys = set()
	data = {}
	if all(frappe.has_permission(dt, "read") for dt in ("Item", "Bin", "Warehouse")):
		keys.add("safety_stock_warning_count")
	if frappe.has_permission("Work Order", "read"):
		keys.update({"production_completion_rate", "material_over_consumption_rate"})
		data["production_trend"] = kpi.get_production_trend(filters)
	if "cost" in rights:
		keys.add("realtime_inventory_amount")
	suppliers = []
	if "purchase" in rights:
		keys.add("purchase_in_transit_amount")
	if "purchase" in rights and all(frappe.has_permission(dt, "read") for dt in ("Supplier", "Purchase Receipt")):
		keys.add("purchase_on_time_rate")
		suppliers = kpi.get_purchase_delay_rows(filters)
		data["delayed_suppliers"] = [
			{
				key: row[key]
				for key in ("supplier_name", "delayed_order_count", "average_delay_days", "risk_level")
			}
			for row in suppliers
			if row.delayed_order_count
		][:10]
	metrics = kpi.get_operations_kpis(filters, suppliers, keys=keys)
	data["operations"] = {key: metrics[key] for key in keys}
	return data


def _overview(filters, rights, show_cost):
	data = {
		"filters": {key: str(filters[key]) for key in ("company", "from_date", "to_date")},
		"show_cost": show_cost,
	}
	data["filters"]["currency"] = frappe.get_cached_value("Company", filters.company, "default_currency")
	if "sales" in rights:
		data["sales"] = kpi.get_sales_kpis(filters)
		data["delivery"] = kpi.get_delivery_kpis(filters)
	if "finance" in rights:
		invoices = kpi.get_receivable_invoice_balances(filters)
		aging = kpi.get_receivable_aging_rows(filters, invoices)
		data["receivable"] = kpi.get_receivable_kpis(filters, aging)
		data["aging"] = {
			"distribution": kpi.get_aging_distribution(aging),
			"top_customers": kpi.get_overdue_customers(aging),
		}
		if "sales" in rights:
			data["reconciliation"] = kpi.get_reconciliation_kpis(filters, delivery=data["delivery"])
			data["year_over_year"] = kpi.get_year_over_year_kpis(filters, invoices, sales=data["sales"])
			if frappe.has_permission("Delivery Note", "read"):
				limit = None if filters.get("salesperson_limit") == "all" else 10
				data["salesperson"] = kpi.get_salesperson_kpis(
					filters, limit=limit, invoice_balances=invoices
				)
	if rights & {"purchase", "cost"}:
		data.update(_operations(filters, rights))
	if (
		{"sales", "purchase", "cost", "finance"} <= rights
		and is_project_finance_user()
		and frappe.has_permission("Project", "read")
		and frappe.has_permission("Purchase Invoice", "read")
	):
		data["high_tech"] = kpi.get_high_tech_kpis(filters, sales=data["sales"])
		data["high_tech_trend"] = kpi.get_high_tech_trend(filters)
		data["high_tech_projects"] = kpi.get_high_tech_project_rows(filters)[:10]
	return data


@frappe.whitelist(methods=["GET", "POST"])
def get_dashboard_data(filters=None, section="overview"):
	"""Each request requires an explicit company. Neither browser grants nor default companies are trusted."""
	values = frappe.parse_json(filters) if isinstance(filters, str) else filters
	company = values.get("company") if isinstance(values, dict) else None
	grants = kpi_page_permissions.protected_dashboard_grants()
	if (
		not isinstance(company, str)
		or company not in grants
		or not frappe.get_cached_doc("Page", kpi_page_permissions.DASHBOARD_PAGE).is_permitted()
	):
		amount_protection.reject(_("Select a company you can access."), frappe.PermissionError)

	rights = grants[company]
	show_cost = {"cost", "finance", "profit"} <= rights
	if section == "cost" and show_cost:
		data = build_cost_dashboard_data(normalise_cost_filters(values))
	elif section == "overview":
		params = {key: values.get(key) for key in ("company", "from_date", "to_date", "salesperson_limit")}
		data = _overview(kpi.normalise_filters(params, dashboard=True), rights, show_cost)
	else:
		amount_protection.reject(
			_("Temporary amount protection does not allow this action."), frappe.PermissionError
		)
	frappe.flags.aki_kpi_company = company
	return data
