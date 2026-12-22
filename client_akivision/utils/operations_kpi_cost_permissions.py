"""Authorization shared by the operational overview, costs and exports."""
import frappe
from frappe import _


def check_cost_dashboard_access():
    from client_akivision.client_akivision.api.operations_kpi import check_dashboard_access
    check_dashboard_access()


def check_cost_company(company):
    if not isinstance(company, str) or not company or not frappe.get_list(
        "Company", filters={"name": company}, limit_page_length=1
    ):
        frappe.throw(_("Select a company you can access."), frappe.PermissionError)
