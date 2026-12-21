"""Desk landing destinations. A navigation preference never grants access."""

from typing import NamedTuple

import frappe
from frappe import _

from client_akivision.utils import access_policy, custom_module_navigation
from client_akivision.utils.master_data_sidebar import SIDEBAR_NAME as MASTER_DATA
from client_akivision.utils.operations_management import DASHBOARD_SIDEBAR_NAME
from client_akivision.utils.workspace_sidebar import is_plain_link

DEFAULT_JOB_FIELD = "custom_aki_default_job_profile"
LAST_JOB_KEY = "aki_last_job_profile"


class Destination(NamedTuple):
	sidebar: str
	entity: str
	kind: str = "DocType"
	view: str = ""


DASHBOARD = Destination(DASHBOARD_SIDEBAR_NAME, "operations-kpi-dashboard", "Page")
SALES = Destination("Selling", "Sales Order", view="pending")
JOB_HOMES = {
	"AKI Sales": SALES,
	"AKI Sales Lead": SALES,
	"AKI Purchasing": Destination("Buying", "Material Request", view="actionable"),
	"AKI Production": Destination("Manufacturing", "Work Order", view="actionable"),
	"AKI Quality": Destination("Quality", "Quality Inspection", view="actionable"),
	"AKI Warehouse": Destination("Stock", "Bin"),
	"AKI Engineering": Destination("Projects", "project-workbench", "Page"),
	"AKI Master Data": Destination(MASTER_DATA, "Item"),
}


def validate_default(doc, profiles):
	value = doc.get(DEFAULT_JOB_FIELD)
	if not value:
		return
	if value in JOB_HOMES and value in profiles and doc.user_type == "System User":
		return
	old = doc.get_doc_before_save()
	if old and old.get(DEFAULT_JOB_FIELD) == value:
		# Removing a profile must not leave a stale default or prevent revocation.
		doc.set(DEFAULT_JOB_FIELD, None)
		return
	frappe.throw(_("Select a default job from this user's assigned business profiles."))


def _dashboard_access():
	from client_akivision.client_akivision.api.operations_kpi import KPI_ROLES

	roles = access_policy.roles()
	if not roles.intersection(KPI_ROLES):
		return False
	if access_policy.is_admin() and access_policy.can_view_costs():
		return True
	# With the responsibility policy enabled, the aggregate API also requires
	# business administrator access, even for a native System Manager.
	return "System Manager" in roles and (access_policy.is_admin() or not access_policy.enabled())


def _available(destination, bootinfo, blocked):
	sidebar = bootinfo.get("workspace_sidebar_item", {}).get(destination.sidebar.lower())
	if not sidebar or destination.sidebar in blocked or sidebar.get("module") in blocked:
		return False
	if not any(is_plain_link(row, destination.kind, destination.entity) for row in sidebar.get("items", [])):
		return False
	if destination.kind == "Page":
		return (
			destination.entity in bootinfo.get("page_info", {})
			and frappe.get_cached_doc("Page", destination.entity).is_permitted()
		)
	return destination.entity in bootinfo["user"]["can_read"] and frappe.has_permission(
		destination.entity, "read"
	)


def _resolve(user, bootinfo):
	if bootinfo.get("aki_inventory", {}).get("landing"):
		from client_akivision.utils.inventory_navigation import REPORT
		return {"target": Destination("Stock", REPORT, "Report")._asdict(), "jobs": []}
	blocked = custom_module_navigation.blocked_modules(user)
	if _dashboard_access() and _available(DASHBOARD, bootinfo, blocked):
		return {"target": DASHBOARD._asdict(), "jobs": []}

	profiles = {row.role_profile for row in user.role_profiles}
	assigned = user.get(DEFAULT_JOB_FIELD)
	last = frappe.defaults.get_user_default(LAST_JOB_KEY) if len(profiles) > 1 else None
	# Two sales profiles share a single entry. Keep the preferred label if both are present.
	destinations = {}
	for profile in (assigned, last, *JOB_HOMES):
		if profile in profiles and profile in JOB_HOMES:
			destinations.setdefault(JOB_HOMES[profile], profile)

	jobs = []
	for destination, profile in destinations.items():
		if not _available(destination, bootinfo, blocked):
			continue
		job = dict(profile=profile, **destination._asdict())
		if destination.view == "actionable" and not bootinfo.get("aki_fulfilment_views", {}).get(
			destination.entity, {}
		).get("actionable"):
			job["view"] = ""
		jobs.append(job)
	pinned = bool(jobs and jobs[0]["profile"] == assigned)
	target = jobs[0] if len(jobs) == 1 or pinned or (jobs and jobs[0]["profile"] == last) else None
	return {"target": target, "jobs": jobs, "pinned": pinned}


def extend_bootinfo(bootinfo):
	# This hook runs after the cached, permission-filtered Desk menu has been loaded.
	if frappe.session.user == "Guest" or not bootinfo.get("sysdefaults", {}).get("setup_complete"):
		return
	user = frappe.get_cached_doc("User", frappe.session.user)
	if user.enabled and user.user_type == "System User":
		bootinfo["aki_job_home"] = _resolve(user, bootinfo)


@frappe.whitelist(methods=["POST"])
def choose_job(profile: str):
	"""Only accept a current choice for this session, never a user name or URL."""
	from frappe.sessions import get

	home = get().get("aki_job_home") or {}
	job = next((row for row in home.get("jobs", []) if row["profile"] == profile), None)
	if not job:
		frappe.throw(
			_("This job is no longer available. Refresh the page and try again."), frappe.PermissionError
		)
	if not home["pinned"]:
		frappe.defaults.set_user_default(LAST_JOB_KEY, profile)
		home = {**home, "target": job}
	# Preserve the selected route for existing clients. The login destination
	# can differ when an administrator changed the default during this session.
	return {**job, "home": home}
