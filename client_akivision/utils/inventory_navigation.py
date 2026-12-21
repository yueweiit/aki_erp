"""Derive Desk entry points after native permissions and AKI module opt-outs."""

import frappe

from client_akivision.utils import access_policy as policy
from client_akivision.utils import kpi_page_permissions as kpi
from client_akivision.utils.operations_management import DASHBOARD_SIDEBAR_NAME
from client_akivision.utils.workspace_sidebar import is_plain_link

REPORT = "Realtime Inventory"
READER_ROLES = {
	policy.STOCK_READER, policy.FINISHED_STOCK, policy.SALES_READER,
	kpi.PROJECT_TIMEOUT_VIEWER_ROLE, kpi.BUSINESS_FORM_OVERVIEW_VIEWER_ROLE,
}
COMMON = {"All", "Guest", "Desk User", "Employee", "System User", policy.WAREHOUSE_SCOPE}
HEADINGS = {"Section Break", "Card Break", "Sidebar Item Group"}


@frappe.whitelist()
@frappe.read_only()
def get_desktop_page(page):
	"""Workspace cards are loaded separately from the permission-filtered sidebar."""
	from frappe.desk.desktop import get_desktop_page as original

	data = original(page)
	if not data or frappe.parse_json(page).get("name") != "Selling":
		return data

	cards = data.get("cards", {}).get("items", [])
	for card in cards:
		card["links"] = [link for link in card.get("links", []) if link.get("link_to") != "Item Price"]
	data["cards"]["items"] = [card for card in cards if card["links"]]
	for key, field in (("shortcuts", "link_to"), ("quick_lists", "document_type")):
		if key in data:
			data[key]["items"] = [row for row in data[key]["items"] if row.get(field) != "Item Price"]
	return data


def has_report(bootinfo):
	if REPORT not in bootinfo.get("allowed_reports", {}):
		return False
	doc = frappe.get_cached_doc("Report", REPORT)
	return (
		not doc.disabled and doc.is_permitted() and frappe.has_permission(doc.ref_doctype, "report")
		and frappe.has_permission("Company", "select")
		and all(frappe.has_permission(dt, "read") for dt in ("Item", "Warehouse", "Bin"))
	)


def _tidy(items):
	"""Drop orphaned section headers without moving a child under a different section."""
	result = []
	header = None
	for row in items:
		if row.get("type") in HEADINGS:
			header = row
			continue
		if header and row.get("child"):
			result.append(header)
		header = None
		result.append(row)
	for idx, row in enumerate(result, 1):
		row["idx"] = idx
	return result


def configure(bootinfo):
	if frappe.session.user == "Guest" or not bootinfo.get("sysdefaults", {}).get("setup_complete"):
		return
	user = bootinfo["user"]
	roles = policy.roles()
	full = policy.can_view_inventory_value()
	warehouse = full or bool(roles & {"Stock User", "Stock Manager"})
	limited = bool(roles & READER_ROLES) and not (roles - READER_ROLES - COMMON)
	sidebars = bootinfo.get("workspace_sidebar_item", {})
	stock = sidebars.get("stock", {})
	report = next((row for row in stock.get("items", []) if is_plain_link(row, "Report", REPORT)), None)
	available = bool(report and report.get("report") and has_report(bootinfo))
	only_stock = limited and policy.STOCK_READER in roles and not (
		roles & {policy.SALES_READER, kpi.PROJECT_TIMEOUT_VIEWER_ROLE, kpi.BUSINESS_FORM_OVERVIEW_VIEWER_ROLE}
	)
	bootinfo["aki_inventory"] = {
		"report": available, "details": warehouse and "Bin" in user.get("can_read", ()),
		"values": full, "landing": only_stock and available, "reader": limited,
	}
	bootinfo["aki_order_pricing"] = True

	allowed_targets = set()
	if policy.STOCK_READER in roles and available:
		allowed_targets.add(REPORT)
	if policy.SALES_READER in roles:
		allowed_targets.add("Sales Order")
	pages = bootinfo.get("page_info", {})
	block_aggregates = policy.enabled() and not policy.is_admin()
	for target, allowed in (
		("project-progress-timeout", kpi.can_view_project_timeout()),
		("business-form-overview", kpi.can_view_business_form_overview()),
		("operations-kpi-dashboard", full or "System Manager" in roles),
	):
		if allowed and (target == "project-progress-timeout" or not block_aggregates):
			allowed_targets.add(target)
		else:
			pages.pop(target, None)

	hidden = {"Item Price"}
	if not warehouse:
		hidden.add("Bin")
	can_report = set(user.get("can_get_report", ()))
	block_reports = policy.enabled() and not policy.can_view_costs()
	def visible_report(name, doc):
		if name == REPORT:
			return available
		if not warehouse and name in {"Stock Balance", "Stock Ledger", "Stock Projected Qty"}:
			return False
		return (not limited and not block_reports and doc.get("ref_doctype") not in hidden
			and (not doc.get("ref_doctype") or doc["ref_doctype"] in can_report))

	for reports in (user.get("all_reports", {}), bootinfo.get("allowed_reports", {})):
		for name, doc in list(reports.items()):
			if not visible_report(name, doc):
				reports.pop(name)
	user["can_search"] = [dt for dt in user.get("can_search", [])
		if dt not in hidden and (not limited or dt in allowed_targets)]
	if limited:
		for name in list(pages):
			if name not in allowed_targets and name != "query-report":
				pages.pop(name)

	def allowed(row, key):
		target, kind = row.get("link_to"), row.get("link_type")
		if row.get("type") in HEADINGS:
			return True
		if limited and (target not in allowed_targets or not is_plain_link(row, kind, target)):
			return False
		if kind == "DocType":
			if target == "Item Price" and key == "buying":
				return target in user.get("can_read", ())
			return target not in hidden and target in user.get("can_read", ())
		if kind == "Report":
			return target in bootinfo.get("allowed_reports", {})
		if kind == "Page":
			return target in pages
		return True

	removed = set()
	for key, sidebar in list(sidebars.items()):
		# A report or order may also be linked from generic or subcontracting
		# sidebars. A reader needs just its own module, never an empty workspace.
		if limited and key not in {"stock", "selling", DASHBOARD_SIDEBAR_NAME.lower()}:
			items = []
		elif key == "stock" and not warehouse:
			items = [dict(report, child=0, idx=1)] if available else []
		else:
			items = _tidy([row for row in sidebar.get("items", []) if allowed(row, key)
				and (row.get("link_to") != REPORT or key == "stock" or warehouse)])
		if not items:
			removed.add(key)
			sidebars.pop(key)
		else:
			sidebar["items"] = items
	icons = [icon for icon in bootinfo.get("desktop_icons", [])
		if (not limited or (icon.get("label") or "").lower() in sidebars)
		and not any((icon.get(field) or "").lower() in removed for field in ("label", "parent_icon", "link_to"))]
	parents = {icon.get("parent_icon") for icon in icons if icon.get("parent_icon")}
	bootinfo["desktop_icons"] = [icon for icon in icons
		if icon.get("icon_type") != "Folder" or icon.get("label") in parents]
