"""Derive Desk entry points after native permissions and AKI module opt-outs."""

from copy import deepcopy
from urllib.parse import parse_qs, unquote, urlsplit

import frappe

from client_akivision.utils import access_policy as policy
from client_akivision.utils import amount_protection, inventory_read_scope, job_scope, sample_loan_access
from client_akivision.utils import job_profiles as jobs
from client_akivision.utils import kpi_page_permissions as kpi
from client_akivision.utils import order_ledger
from client_akivision.utils.operations_management import DASHBOARD_SIDEBAR_NAME
from client_akivision.utils.workspace_sidebar import is_plain_link

REPORT = "Realtime Inventory"
READER_ROLES = {
	policy.STOCK_READER, policy.FINISHED_STOCK, policy.SALES_READER,
	kpi.PROJECT_TIMEOUT_VIEWER_ROLE, kpi.BUSINESS_FORM_OVERVIEW_VIEWER_ROLE,
}
COMMON = {"All", "Guest", "Desk User", "Employee", "System User", policy.WAREHOUSE_SCOPE}
HEADINGS = {"Section Break", "Card Break", "Sidebar Item Group"}
JOB_PAGES = {"operations-kpi-dashboard", "project-progress-timeout", "business-form-overview",
	"sales-products", "sales-order-entry", "project-workbench", *order_ledger.PAGES}


def page_available(name):
	"""Additional AKI constraints, shared with Page.is_permitted and the route guard."""
	if name in order_ledger.PAGES:
		return bool(order_ledger.companies(order_ledger.PAGES[name]))
	if name == "sales-order-entry":
		from client_akivision.utils.sales_order_entry import can_create_sales_order
		return can_create_sales_order()
	if name not in JOB_PAGES:
		return True
	if name == kpi.DASHBOARD_PAGE:
		return kpi.can_open_dashboard()
	if amount_protection.enabled():
		return False
	if name == "project-progress-timeout":
		return kpi.can_open_project_timeout()
	if name == "business-form-overview":
		return kpi.can_open_business_form_overview()
	if name == "sales-products":
		from client_akivision.utils.item_product_identity import can_view_products
		return can_view_products() and frappe.has_permission("Item", "read")
	profiles = jobs.assigned()
	return (not profiles or bool(profiles & (jobs.MANAGERS | jobs.ENGINEERS | jobs.SELLERS | {jobs.BUY}))) and frappe.has_permission("Project", "read")


def _apply_job_rules(bootinfo):
	"""Recheck current permissions after loading a cached boot payload."""
	from client_akivision.utils.product_cost_permissions import can_use_cost_quotes
	from client_akivision.utils.project_permissions import is_project_finance_user

	user = bootinfo["user"]
	maintains = policy.can_maintain_items()
	protected = amount_protection.enabled()
	hidden = set()
	profiles = jobs.assigned()
	readonly = job_scope.read_only(profiles)
	if policy.protect_amounts():
		hidden.update(policy.COST_DOCUMENTS)
	if profiles and not policy.can_view_inventory_value():
		if not profiles & jobs.ENGINEERS:
			hidden.add("Task")
		if not profiles & (job_scope.OPERATORS | {jobs.ENGINEERING, jobs.BUY} | jobs.SELLERS):
			hidden.add("Bin")
		if jobs.BUY not in profiles:
			hidden.update(job_scope.SUPPLIER_PRICES)
			hidden.add("Supplier Quotation")
		if not profiles & (jobs.SELLERS | jobs.ENGINEERS | {jobs.BUY}):
			hidden.update(job_scope.PROJECT_DOCS)
		if not profiles & (job_scope.OPERATORS | {jobs.ENGINEERING}):
			hidden.update({"Job Card", "Production Plan"})
			if jobs.QUALITY not in profiles or jobs.QUALITY_WORK_ORDER_READER not in policy.roles():
				hidden.add("Work Order")
		if not profiles & (job_scope.OPERATORS | {jobs.QUALITY}):
			hidden.add("Stock Entry")
		if jobs.DATA not in profiles:
			hidden.update({"Operation", "Workstation", "Routing"})
		hidden.add("Project Progress Template")
	if profiles and "System Manager" not in policy.roles():
		hidden.update({"Role", "Role Profile", "User Permission", "System Settings", "AKI Permission Settings"})
	if not can_use_cost_quotes():
		hidden.add("Product Cost Quotation")
	if protected:
		from client_akivision.utils import amount_guard
		available = amount_guard.TYPES
		if frappe.session.user == "Administrator":
			available = available | amount_guard.ADMIN_FORMS | amount_guard.ADMIN_READ | amount_protection.INTERNAL
		hidden.update(set(user.get("can_read", ())) - available)
		# The guard only accepts controlled, per-document output during protection.
		hidden.update({"Data Import", "Data Export"})
		user["can_import"] = []
		user["can_export"] = []
	for key in ("can_read", "can_create", "in_create", "can_write", "can_delete", "can_import",
			"can_export", "can_print", "can_get_report", "can_submit", "can_cancel", "can_amend"):
		blocked = hidden
		if key in {"can_create", "in_create", "can_write", "can_delete", "can_import", "can_submit", "can_cancel", "can_amend"}:
			blocked = hidden | readonly | (set() if maintains else policy.ITEM_MASTERS)
		if key in user:
			user[key] = [dt for dt in user[key] if dt not in blocked]
	access = bootinfo.setdefault("aki_permission_policy", {})
	from client_akivision.utils.job_home import JOB_HOMES
	known = hidden | policy.ITEM_MASTERS | {"Bin", "Project", "BOM", "User", "Role", "Stock Entry",
		"Delivery Note", "Purchase Order", "Purchase Receipt", "Sales Invoice", "Purchase Invoice"}
	known.update(job.entity for job in JOB_HOMES.values() if job.kind == "DocType")
	known.update(sample_loan_access.DOCUMENTS)
	access.update({
		"sales_samples": sample_loan_access.sales_only(frappe.session.user),
		"can_maintain_items": maintains,
		"read_only_doctypes": sorted(readonly),
		"project_finance": is_project_finance_user(),
		"cost_quotes": not protected and "Product Cost Quotation" not in hidden,
		"hidden_doctypes": sorted(hidden),
		"restricted_routes": {dt.lower().replace(" ", "-"): dt for dt in sorted(known)
			if dt in hidden or dt not in user.get("can_read", ())},
	})
	return hidden


def _allowed_url(url, user, pages):
	"""AKI sidebar links to list views and new documents use both Desk prefixes."""
	try:
		parts = urlsplit(url or "")
	except ValueError:
		return False
	if not parts.path.startswith(("/app/", "/desk/")):
		return True
	if parts.netloc:
		request = getattr(frappe.local, "request", None)
		if not request or parts.netloc.lower() != request.host.lower():
			return True
	path = unquote(parts.path).strip("/").split("/")[1:]
	if path[:1] == ["page"]:
		path = path[1:]
	if not path:
		return True
	if path[0] == "dashboard-view" and amount_protection.enabled():
		return False
	if path[0] in JOB_PAGES:
		return path[0] in pages
	target = {"item": "Item", "stock-entry": "Stock Entry"}.get(path[0])
	if not target:
		return True
	if target == "Item" and parse_qs(parts.query).get("item_view") == ["full"]:
		from client_akivision.utils.item_module_view import FULL_ROLE
		if not policy.roles() & {FULL_ROLE, "System Manager"}:
			return False
	creating = len(path) > 1 and (path[1] == "new" or path[1].startswith("new-"))
	return target in user.get("can_create" if creating else "can_read", ())


def _protect_workspaces(bootinfo):
	"""Desk reads block positions from boot, independently of get_desktop_page."""
	bootinfo["dashboards"] = []
	workspaces = bootinfo.get("workspaces")
	if not workspaces:
		return
	# Only prune this response. The same cached layout is needed after protection ends.
	pages = []
	for page in workspaces.get("pages", []):
		try:
			blocks = frappe.parse_json(page.get("content") or "[]")
		except ValueError:
			blocks = None
		if not isinstance(blocks, list):
			# An invalid personal layout must not prevent the entire Desk from booting.
			frappe.logger("client_akivision").warning("Invalid workspace layout during amount protection")
			blocks = []
		content = [
			block
			for block in blocks
			if isinstance(block, dict)
			and block.get("type") in ("card", "shortcut")
			and isinstance(block.get("data"), dict)
			and isinstance(block["data"].get(block["type"] + "_name"), str)
		]
		pages.append(frappe._dict(page, content=content))
	bootinfo["workspaces"] = frappe._dict(workspaces, pages=pages, has_access=False, has_create_access=False)


def _workspace_permissions():
	"""Apply the same menu rules without running every login hook on every workspace visit."""
	from frappe.boot import get_bootinfo

	source = None if frappe.conf.disable_session_cache else frappe.cache.hget("bootinfo", frappe.session.user)
	if not source:
		source = get_bootinfo()
	# Never prune the shared session object or run the job-home resolver here.
	boot = {key: deepcopy(source[key]) for key in (
		"sysdefaults", "user", "page_info", "allowed_reports", "workspace_sidebar_item",
	) if key in source}
	configure(boot)
	return boot


def _protected_workspace_links(page):
	"""Use native link permissions without parsing onboarding or loading statistics."""
	from frappe.desk.desktop import Workspace, get_table_with_counts

	try:
		workspace = Workspace(page, minimal=True)
	except frappe.DoesNotExistError:
		# The cached sidebar can outlive the workspace. Keep the native retry response.
		frappe.logger("client_akivision").warning("Protected workspace no longer exists")
		return {}
	doc = workspace.doc
	if not doc.public and doc.for_user != frappe.session.user:
		raise frappe.PermissionError
	if not workspace.workspace_manager and (
		not workspace.is_permitted()
		or (doc.public and doc.is_hidden)
		or (doc.restrict_to_domain and doc.restrict_to_domain not in frappe.get_active_domains())
	):
		raise frappe.PermissionError
	# Native get_links uses these counts for link dependencies even in a minimal workspace.
	workspace.table_counts = get_table_with_counts()
	data = {
		"cards": {"items": workspace.get_links()},
		"shortcuts": {"items": workspace.get_shortcuts()},
	}
	# Keep the native response shape. An empty charts.items avoids a Dashboard Settings request.
	for key in ("charts", "number_cards", "custom_blocks", "quick_lists", "onboardings"):
		data[key] = {"items": []}
	return data


@frappe.whitelist()
@frappe.read_only()
def get_desktop_page(page):
	"""Workspace cards are loaded separately from the permission-filtered sidebar."""
	from frappe.desk.desktop import get_desktop_page as original

	protected = amount_protection.enabled()
	parsed_page = frappe.parse_json(page)
	data = _protected_workspace_links(parsed_page) if protected else original(page)
	if not data:
		return data

	workspace = parsed_page.get("name")
	boot = _workspace_permissions()
	pages = boot.get("page_info", {})
	user = boot.get("user", {})
	permissions = boot.get("aki_permission_policy", {})
	hidden = set(permissions.get("hidden_doctypes", ()))
	if workspace == "Selling":
		hidden.add("Item Price")
	inventory = boot.get("aki_inventory", {})
	if not inventory.get("details"):
		hidden.add("Bin")

	def visible(link, field="link_to"):
		target = link.get(field)
		kind = link.get("link_type") or link.get("type")
		if not _job_link((workspace or "").lower(), target, jobs.assigned()):
			return False
		if target in hidden or (target in JOB_PAGES and target not in pages):
			return False
		if protected:
			if kind == "Dashboard" or (kind == "Page" and target not in pages):
				return False
			if kind == "DocType":
				right = "can_create" if link.get("doc_view") == "New" else "can_read"
				if target not in user.get(right, ()):
					return False
		if workspace == "Stock" and not inventory.get("details"):
			return target == REPORT and inventory.get("report")
		if kind == "URL":
			return _allowed_url(link.get("url") or target, user, pages)
		if kind == "Report":
			return target in boot.get("allowed_reports", {})
		if inventory.get("reader"):
			return target in user.get("can_search", ()) or target in pages
		return True

	cards = data.get("cards", {}).get("items", [])
	for card in cards:
		card["links"] = [link for link in card.get("links", []) if visible(link)]
	if "cards" in data:
		data["cards"]["items"] = [card for card in cards if card["links"]]
	for key, field in (("shortcuts", "link_to"), ("quick_lists", "document_type")):
		if key in data:
			data[key]["items"] = [row for row in data[key]["items"] if visible(row, field)]
	if workspace == "Subcontracting":
		from client_akivision.utils.subcontracting_view import configure_workspace

		configure_workspace(data)
	numbers = data.get("number_cards", {}).get("items", [])
	if numbers and kpi.DASHBOARD_PAGE not in pages:
		denied = set(frappe.get_all("Number Card", filters={"name": ["in", [n.get("number_card_name") for n in numbers]],
			"method": ["like", "client_akivision.client_akivision.api.operations_kpi.%"]}, pluck="name"))
		data["number_cards"]["items"] = [n for n in numbers if n.get("number_card_name") not in denied]
	if inventory.get("reader") or (workspace == "Stock" and not inventory.get("details")):
		for key in ("number_cards", "charts", "custom_blocks"):
			if key in data:
				data[key]["items"] = []
	return data


def has_report(bootinfo):
	if REPORT not in bootinfo.get("allowed_reports", {}):
		return False
	return can_view_realtime_inventory()


def can_view_realtime_inventory():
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


def _job_link(key, target, profiles):
	if not profiles:
		return True
	if target in {"User", "Role"} and "System Manager" not in policy.roles():
		return False
	if profiles & jobs.MANAGERS:
		return True
	if key == "projects":
		return target in {"Project", "project-workbench"} or (target == "Task" and bool(profiles & jobs.ENGINEERS))
	if key == "manufacturing":
		if jobs.PRODUCTION in profiles:
			return target in {"Work Order", "Job Card", "BOM", "Stock Entry", "Material Request"}
		return jobs.ENGINEERING in profiles and target in {"Work Order", "Job Card", "BOM"}
	if key == "quality" and jobs.QUALITY in profiles:
		return target in {"Quality Inspection", "Work Order"}
	return True


def configure(bootinfo):
	if frappe.session.user == "Guest" or not bootinfo.get("sysdefaults", {}).get("setup_complete"):
		return
	user = bootinfo["user"]
	hidden = _apply_job_rules(bootinfo)
	roles = policy.roles()
	full = policy.can_view_inventory_value()
	profiles = jobs.assigned()
	warehouse = full or bool(roles & {"Stock User", "Stock Manager"})
	limited = bool(roles & READER_ROLES) and not (roles - READER_ROLES - COMMON)
	sidebars = bootinfo.get("workspace_sidebar_item", {})
	stock = sidebars.get("stock", {})
	report = next((row for row in stock.get("items", []) if is_plain_link(row, "Report", REPORT)), None)
	available = bool(report and report.get("report") and "Bin" not in hidden and has_report(bootinfo))
	only_stock = limited and policy.STOCK_READER in roles and not (
		roles & {policy.SALES_READER, kpi.PROJECT_TIMEOUT_VIEWER_ROLE, kpi.BUSINESS_FORM_OVERVIEW_VIEWER_ROLE}
	)
	# Bin's enhanced list requests stock valuations via a separate endpoint.
	# Only the filtered realtime report is supported during temporary protection.
	protected = amount_protection.enabled()
	details = not protected and warehouse and "Bin" in user.get("can_read", ())
	bootinfo["aki_inventory"] = {
		"report": available, "details": details,
		"values": full, "landing": only_stock and available, "reader": limited,
		"sales_summary": job_scope.sales_inventory_summary(),
		"company_warehouse_scope": inventory_read_scope.can_view_company_inventory(),
	}
	if protected and available:
		# QueryReport normally opens the full Report document, including script and roles.
		# Supply only the standard report metadata. Run and get_script still check access.
		doc = frappe.get_cached_doc("Report", REPORT)
		bootinfo["aki_inventory"]["report_meta"] = {
			key: doc.get(key) for key in ("name", "report_name", "report_type", "ref_doctype", "is_standard", "module")
		}
	bootinfo["aki_order_pricing"] = True

	allowed_targets = set()
	if policy.STOCK_READER in roles and available:
		allowed_targets.add(REPORT)
	if policy.SALES_READER in roles:
		allowed_targets.add("Sales Order")
	pages = bootinfo.get("page_info", {})
	if protected:
		_protect_workspaces(bootinfo)
	for target in JOB_PAGES:
		standalone = target in {"project-progress-timeout", "business-form-overview", *order_ledger.PAGES}
		if target in pages and (not limited or standalone) and page_available(target):
			allowed_targets.add(target)
		else:
			pages.pop(target, None)

	hidden.add("Item Price")
	if not details:
		hidden.add("Bin")
	can_report = set(user.get("can_get_report", ()))
	block_reports = protected or policy.protect_amounts()

	def visible_report(name, doc):
		if name == REPORT:
			return available
		if not warehouse and name in {"Stock Balance", "Stock Ledger", "Stock Projected Qty"}:
			return False
		if name == "High-tech Revenue Analysis" and not bootinfo["aki_permission_policy"]["project_finance"]:
			return False
		return (not limited and not block_reports and doc.get("ref_doctype") not in hidden
			and (not doc.get("ref_doctype") or doc["ref_doctype"] in can_report))

	for reports in (user.get("all_reports", {}), bootinfo.get("allowed_reports", {})):
		for name, doc in list(reports.items()):
			if not visible_report(name, doc):
				reports.pop(name)
	user["can_search"] = [dt for dt in user.get("can_search", [])
		if dt not in hidden and (not limited or dt in allowed_targets)]
	if limited or protected:
		for name in list(pages):
			if name not in allowed_targets and name not in {"query-report", "desktop"}:
				pages.pop(name)
	denied_pages = JOB_PAGES - pages.keys()
	if protected:
		denied_pages.add("dashboard-view")
	bootinfo["aki_permission_policy"]["denied_pages"] = sorted(denied_pages)
	order_ledger.add_sidebar_entries(bootinfo)

	def allowed(row, key):
		target, kind = row.get("link_to"), row.get("link_type")
		if row.get("type") in HEADINGS:
			return True
		if protected and kind == "Dashboard":
			return False
		if profiles:
			if not _job_link(key, target, profiles):
				return False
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
		if kind == "URL":
			return _allowed_url(row.get("url") or target, user, pages)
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
		and not (protected and icon.get("link_type") == "Dashboard")
		and (not protected or icon.get("link_type") != "External" or _allowed_url(icon.get("link"), user, pages))
		and (icon.get("link_type") != "Page" or icon.get("link_to") in pages)
		and (icon.get("link_type") != "Workspace Sidebar" or (icon.get("link_to") or "").lower() in sidebars)
		and not any((icon.get(field) or "").lower() in removed for field in ("label", "parent_icon", "link_to"))]
	parents = {icon.get("parent_icon") for icon in icons if icon.get("parent_icon")}
	bootinfo["desktop_icons"] = [icon for icon in icons
		if icon.get("icon_type") != "Folder" or icon.get("label") in parents]
