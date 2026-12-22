"""Access rules for restricted pages in the KPI dashboard sidebar."""

import frappe
from frappe import _
from frappe.desk.reportview import build_match_conditions
from frappe.utils.caching import request_cache

from client_akivision.utils import access_policy, amount_protection

PROJECT_TIMEOUT_VIEWER_ROLE = "项目节点超时表查看者"
BUSINESS_FORM_OVERVIEW_VIEWER_ROLE = "业务表单总表查看者"
MANAGER_ROLES = {"System Manager"}
DASHBOARD_PAGE = "operations-kpi-dashboard"


@request_cache
def _row_condition(user, doctype):
	# Reuse across indicators only within this user's current Desk request.
	if not frappe.has_permission(doctype, "read", user=user):
		return None
	return build_match_conditions(doctype, user=user)


def readable_rows(doctype, name_field):
	"""Apply the same row permissions as Desk to a KPI source, including aliases.

	Both arguments are fixed SQL identifiers provided by the query author. Keep
	Frappe's conditions inside their native table so nested queries, shared
	records and owner restrictions keep the same meaning as in the list.
	"""
	condition = _row_condition(frappe.session.user, doctype)
	if condition is None:
		return " AND 1=0"
	if not condition:
		return ""
	return f" AND {name_field} IN (SELECT name FROM `tab{doctype}` WHERE ({condition}))"


def has_dashboard_roles(user=None):
	return access_policy.is_admin(user) and access_policy.can_view_costs(user)


def can_view_dashboard(user=None):
	"""The original, unrestricted aggregate and its exports require protection to be off."""
	return has_dashboard_roles(user) and not amount_protection.enabled()


def protected_dashboard_grants():
	"""Limit the current user's dashboard to readable companies and independently usable sections."""
	if (
		not amount_protection.enabled()
		or not has_dashboard_roles()
		or not frappe.has_permission("Company", "read")
	):
		return {}
	grants = amount_protection.grants()
	if not grants:
		return {}
	sources = {
		"sales": ("Sales Order",),
		"purchase": ("Purchase Order",),
		"cost": ("Bin", "Warehouse"),
		"finance": ("Sales Invoice", "Payment Entry"),
	}
	readable = {
		key for key, doctypes in sources.items() if all(frappe.has_permission(dt, "read") for dt in doctypes)
	}
	companies = [company for company, rights in grants.items() if rights & readable]
	if not companies:
		return {}
	visible = frappe.get_list(
		"Company",
		filters={"name": ["in", companies]},
		pluck="name",
		order_by="name asc",
		limit_page_length=len(companies),
	)
	return {company: grants[company] & (readable | {"profit"}) for company in visible if company in companies}


def can_open_dashboard():
	if amount_protection.enabled():
		return bool(protected_dashboard_grants())
	return can_view_dashboard() and frappe.has_permission("Company", "read")


def _has_access(required_role, user=None):
	user = user or frappe.session.user
	if user == "Administrator":
		return True
	return bool(set(frappe.get_roles(user)) & (MANAGER_ROLES | {required_role}))


def can_view_project_timeout(user=None):
	return _has_access(PROJECT_TIMEOUT_VIEWER_ROLE, user)


def can_open_project_timeout(user=None):
	return (can_view_project_timeout(user) and not amount_protection.enabled()
		and frappe.has_permission("Project", "read", user=user))


def check_project_timeout_access(user=None):
	if not can_open_project_timeout(user):
		frappe.throw(_("您没有查看项目节点超时表的权限。"), frappe.PermissionError)


def can_view_business_form_overview(user=None):
	return _has_access(BUSINESS_FORM_OVERVIEW_VIEWER_ROLE, user)


def can_open_business_form_overview(user=None):
	return (can_view_business_form_overview(user) and not amount_protection.enabled()
		and (not access_policy.enabled() or access_policy.is_admin(user)))


def check_business_form_overview_access(user=None):
	if not can_open_business_form_overview(user):
		frappe.throw(_("您没有查看业务表单总表的权限。"), frappe.PermissionError)
