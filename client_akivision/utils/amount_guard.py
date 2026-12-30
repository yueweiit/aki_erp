"""Server-side transport guard for the temporary rollout period.

Unknown RPCs, template output and arbitrary reports fail closed. Classify the
resolved route after authentication, including calls using API credentials.
"""

import json
import re

import frappe
from frappe import _

from client_akivision.utils import amount_fields as money
from client_akivision.utils import amount_protection as policy
from client_akivision.utils.inventory_read_scope import WAREHOUSE_SEARCH
from client_akivision.utils import kpi_page_permissions as kpi
from client_akivision.utils import order_ledger, sample_loan_access

PRICE_DIALOG = "custom_filters.item_supplier_pricing.get_pricing_dialog_context"
PRICE_SAVE = "custom_filters.item_supplier_pricing.save_item_supplier_pricing_rule"
PRICE_PREVIEW = "custom_filters.item_supplier_pricing.preview_item_supplier_rule"
ITEM_TAX = "erpnext.stock.get_item_details.get_item_tax_template"
PO_PREVIEW = "client_akivision.utils.purchase_order_pricing.preview_aggregate_item_pricing"
QUOTE_CHECKS = {
	"custom_filters.supplier_quotation_price_check.get_higher_price_items",
	"custom_filters.supplier_quotation_price_check.get_tier_shrinkage",
}
PRICE_METHODS = {PRICE_DIALOG, PRICE_SAVE, PRICE_PREVIEW, PO_PREVIEW} | QUOTE_CHECKS
SAVE = "frappe.desk.form.save.savedocs"
LOAD = "frappe.desk.form.load.getdoc"
ROUTE_HISTORY = "frappe.desk.doctype.route_history.route_history.deferred_insert"
BADGE_STATE = "draft_notifications.notification_log.get_badge_state"
OUTPUT = "client_akivision.utils.amount_output."
PURCHASE_ORDER_OUTPUT = "client_akivision.utils.purchase_order_print.download"
INSPECT = "client_akivision.utils.amount_protection.inspect_access"
PROJECT = "client_akivision.utils.project_purchasing.get_overview"
ORDERS = "client_akivision.client_akivision.api.unified_sales_orders.get_orders"
ARCHIVED_ORDER = "client_akivision.client_akivision.api.unified_sales_orders.get_archived_order"
DELIVERY_DETAILS = {
	"client_akivision.client_akivision.api.unified_delivery_notes.get_archived_delivery",
	"client_akivision.client_akivision.api.unified_delivery_notes.get_delivery_detail",
}
PROTECTED_KPI = "client_akivision.client_akivision.api.operations_kpi_protected.get_dashboard_data"
STOCK_REPORT = "frappe.desk.query_report.run"
STOCK_SCRIPT = "frappe.desk.query_report.get_script"
ADMIN_FORMS = {"AKI Permission Settings", "User", "User Permission", "Role", "Role Profile", "Module Profile"}
ADMIN_READ = {"Email Queue"}
USER_PERMISSIONS = "frappe.core.doctype.user_permission.user_permission."
ADMIN_METHODS = {
	"frappe.apps.get_apps",
	"frappe.core.doctype.user.user.get_module_profile",
	"frappe.core.doctype.user.user.has_email_account",
	"frappe.core.doctype.user.user.get_all_roles",
	"frappe.core.doctype.user.user.get_perm_info",
	"client_akivision.utils.user_form.get_module_options",
	"frappe.desk.form.linked_with.get_linked_doctypes",
	USER_PERMISSIONS + "check_applicable_doc_perm",
	USER_PERMISSIONS + "add_user_permissions",
	USER_PERMISSIONS + "clear_user_permissions",
}
QUERY = {
	"frappe.desk.reportview.get",
	"frappe.desk.reportview.get_list",
	"frappe.desk.reportview.get_count",
	"frappe.client.get_list",
	"frappe.client.get_count",
	"frappe.client.get_value",
	"frappe.client.get_single_value",
	"frappe.client.validate_link_and_fetch",
	"frappe.desk.search.search_link",
	"frappe.desk.search.get_link_title",
}
# Metadata and user settings only. Business data must pass the response filter.
DESK = {
	"frappe.utils.change_log.show_update_popup",
	"login",
	"logout",
	"frappe.auth.get_logged_user",
	"frappe.handler.logout",
	"frappe.ping",
	"frappe.desk.desk_page.getpage",
	"client_akivision.client_akivision.page.sales_order_entry.sales_order_entry.get_context",
	"frappe.desk.desktop.get_workspace_sidebar_items",
	"frappe.desk.desktop.get_desktop_page",
	"frappe.desk.desktop.get_workspace",
	"frappe.desk.desktop.get_sidebar_items",
	"frappe.desk.form.load.getdoctype",
	"frappe.desk.form.load.get_js",
	"frappe.desk.form.load.get_meta",
	"frappe.desk.form.load.get_doctype_map",
	"frappe.desk.form.load.get_doc_permissions",
	"frappe.desk.form.load.get_permissions",
	"frappe.desk.page.desktop.desktop.get_desktop_settings",
	"frappe.desk.reportview.get_list_settings",
	"frappe.desk.listview.get_list_settings",
	"frappe.model.utils.user_settings.save",
	"frappe.desk.doctype.list_view_settings.list_view_settings.get_list_view_settings",
	"frappe.desk.form.document_follow.is_document_followed",
	"frappe.desk.form.document_follow.follow_document",
	"frappe.desk.form.document_follow.unfollow_document",
	"frappe.desk.form.load.get_user_settings",
	"frappe.desk.doctype.notification_log.notification_log.get_unread_count",
	"frappe.desk.doctype.notification_settings.notification_settings.get_notification_settings",
	"frappe.desk.notifications.get_open_count",
	"frappe.core.doctype.user.user.get_timezones",
	"frappe.realtime.get_user_info",
	"frappe.desk.search.get_users_for_mentions",
	"frappe.desk.search.get_user_groups",
	"frappe.core.doctype.user.user.update_password",
	"frappe.core.doctype.user.user.reset_password",
	"frappe.sessions.get_csrf_token",
	"client_akivision.utils.amount_protection.current_access",
	"client_akivision.utils.amount_protection.get_field_map",
	"client_akivision.utils.amount_review.pending_purchase_orders",
	"client_akivision.utils.job_home.choose_job",
}
DATA = {
	"client_akivision.utils.source_line_display.get_source_rows",
	"client_akivision.utils.sample_loan_settings.get_sample_warehouses",
	"client_akivision.utils.sample_loan_ui.sample_numbers",
	"client_akivision.utils.sample_loan_ui.row_details",
	"frappe.desk.notifications.get_notifications",
	BADGE_STATE,
	"frappe.desk.desktop.get_onboarding_data",
	"client_akivision.utils.project_progress.get_reference_progress_links",
	"client_akivision.client_akivision.api.item_list.get_item_list_stock_context",
	"client_akivision.utils.fulfilment_tasks.get_list_steps",
	"client_akivision.utils.fulfilment_tasks.get_progress",
	"client_akivision.utils.fulfilment_tasks.prepare_production_entry",
	"client_akivision.utils.supply_view.get_plan",
	"client_akivision.utils.supply_view.choose_source",
	"client_akivision.utils.supply_buying.claim_purchase_draft",
	"client_akivision.utils.supply_transfer.prepare_transfer",
	"client_akivision.utils.production_drafts.retry",
	"client_akivision.utils.automatic_delivery.confirm_dispatch",
	"client_akivision.utils.automatic_delivery.resume",
	"client_akivision.utils.purchase_receiving_automation.get_next_step",
	"client_akivision.utils.purchase_receiving_automation.retry_next_step",
	"client_akivision.utils.purchase_receiving_automation.prepare_putaway",
	"client_akivision.utils.purchase_receiving_automation.claim_inspection",
	"client_akivision.utils.purchase_receiving_automation.make_service_receipt",
	"client_akivision.utils.quality_release.company_quality_mode",
	"client_akivision.utils.quality_release.sample_release_defaults",
	"client_akivision.utils.quality_release.make_release",
	"client_akivision.utils.quality_release.make_inspection",
	"client_akivision.utils.quality_release.make_quarantine_receipt",
	"erpnext.accounts.doctype.accounting_dimension.accounting_dimension.get_dimensions",
	"erpnext.controllers.taxes_and_totals.get_round_off_applicable_accounts",
	"erpnext.controllers.taxes_and_totals.get_rounding_tax_settings",
	"erpnext.stock.doctype.stock_settings.stock_settings.get_enable_stock_uom_editing",
	"erpnext.selling.doctype.sales_order.sales_order.get_stock_reservation_status",
	"erpnext.setup.doctype.company.company.get_default_company_address",
	"client_akivision.utils.purchase_order_fields.get_current_user_procurement_specialist",
	"erpnext.accounts.custom.address.get_shipping_address",
	"erpnext.setup.doctype.company.company.get_billing_shipping_address",
	"erpnext.stock.get_item_details.apply_price_list",
	"erpnext.stock.get_item_details.get_bin_details",
	"erpnext.stock.get_item_details.get_projected_qty",
	"erpnext.stock.get_item_details.get_item_details",
	"erpnext.accounts.party.get_party_details",
	"erpnext.accounts.party.get_due_date",
	"erpnext.accounts.party.get_party_account",
	"erpnext.accounts.doctype.payment_terms_template.payment_terms_template.get_payment_terms",
	"erpnext.controllers.accounts_controller.get_taxes_and_charges",
	"erpnext.controllers.accounts_controller.get_payment_terms",
	"erpnext.controllers.accounts_controller.get_default_taxes_and_charges",
	"erpnext.controllers.accounts_controller.get_tax_template",
	"erpnext.controllers.accounts_controller.get_shipping_rule",
	"erpnext.controllers.accounts_controller.get_party_shipping_address",
	"erpnext.stock.get_item_details.get_conversion_factor",
	"erpnext.stock.get_item_details.get_default_bom",
	"erpnext.stock.get_item_details.get_item_warehouse_details",
	"erpnext.stock.doctype.stock_entry.stock_entry.get_uom_details",
	"erpnext.stock.utils.get_stock_balance",
	"erpnext.stock.utils.get_latest_stock_qty",
	"erpnext.setup.utils.get_exchange_rate",
	"erpnext.accounts.party.get_default_price_list",
	"frappe.contacts.doctype.address.address.get_address_display",
	"frappe.contacts.doctype.contact.contact.get_contact_details",
	"frappe.contacts.doctype.address.address.get_default_address",
	"frappe.client.get_time_zone",
	"frappe.client.get_doc_permissions",
	"frappe.client.has_permission",
	"client_akivision.utils.sales_order_fields.get_current_user_sales_person",
	"client_akivision.utils.sales_order_fields.get_customer_default_sales_person",
	"client_akivision.utils.sales_order_products.get_sales_order_product_summaries",
	"client_akivision.utils.sales_order_products.get_sales_order_products",
	"client_akivision.utils.auto_draft_read.get_unread_auto_draft_counts",
	"client_akivision.utils.auto_draft_read.get_unread_auto_draft_names",
	"client_akivision.utils.auto_draft_read.get_unread_draft_page",
	"client_akivision.utils.auto_draft_read.mark_auto_draft_read",
	"client_akivision.client_akivision.api.unified_delivery_notes.get_deliveries",
	"client_akivision.client_akivision.api.unified_delivery_notes.get_order_delivery_progress",
}
SAMPLE_LINK_QUERIES = {
	"Item": "client_akivision.utils.sample_loan_ui.available_items",
	"Sample Loan In Item": "client_akivision.utils.sample_loan_ui.loan_rows",
	"Sample Loan Out Item": "client_akivision.utils.sample_loan_ui.loan_rows",
}
LINK_QUERIES = {
	"erpnext.controllers.queries." + q
	for q in (
		"item_query",
		"customer_query",
		"supplier_query",
		"warehouse_query",
		"employee_query",
		"account_query",
		"get_project_name",
		"get_tax_template",
		"get_sales_person",
		"get_filtered_dimensions",
		"get_batch_no",
		"get_contact_query",
		"get_address_query",
		"get_income_account",
		"get_expense_account",
	)
} | {
	"client_akivision.utils.sales_order_entry.search_sales_order_items",
	WAREHOUSE_SEARCH,
	"frappe.contacts.doctype.address.address.address_query",
	"frappe.contacts.doctype.contact.contact.contact_query",
	"frappe.core.doctype.user.user.user_query",
}
MASTERS = {
	"Company",
	"Customer",
	"Supplier",
	"Sales Person",
	"Warehouse",
	"Item Group",
	"Territory",
	"UOM",
	"Customer Group",
	"Supplier Group",
	"Employee",
	"Address",
	"Contact",
	"Country",
	"Currency",
	"Brand",
	"Item Attribute",
	"Bank",
	"Department",
	"Designation",
	"Project Type",
	"Customer Type",
	"Mode of Payment",
	"Sales Taxes and Charges Template",
	"Purchase Taxes and Charges Template",
	"Payment Terms Template",
	"Tax Category",
	"Item Tax Template",
	"Price List",
	"Account",
	"Cost Center",
	"Fiscal Year",
	"Branch",
	"Batch",
	"Serial No",
	"Quality Inspection",
	"Quality Inspection Template",
	"Stock Entry Type",
	"Item Manufacturer",
	"Manufacturer",
	"Operation",
	"Activity Type",
	"Warehouse Type",
	"Shipping Rule",
	"Pick List",
	"Task Type",
	"Project Template",
	"Sales Partner",
	"Terms and Conditions",
	"Incoterm",
	"Payment Term",
	"Tax Withholding Category",
	"Sales Stage",
	"Lead",
	"Source",
	"Market Segment",
	*sample_loan_access.DOCUMENTS,
	"Letter Head",
	"Naming Series",
}
TYPES = MASTERS | money.SALES | money.BUYING | money.FINANCE | money.OPERATIONS
LOOKUP = TYPES | {
	"User",
	"Role",
	"DocType",
	"Print Format",
	"Buying Settings",
	"Selling Settings",
	"Stock Settings",
	"Accounts Settings",
	"Manufacturing Settings",
	"Global Defaults",
	"System Settings",
	"Form Viewers",
	"List Filter",
	"List View Settings",
	"Module Def",
	"Currency Exchange",
	"Language",
	"Workspace",
	"Report",
	"Print Settings",
	"UOM Conversion Factor",
	"Communication Medium",
	"File Type",
}


def deny():
	frappe.throw(_("This action is unavailable during temporary amount protection."), frappe.PermissionError)


def _route(request):
	if frappe.form_dict.get("cmd"):
		return frappe.form_dict.cmd
	if not request.path.startswith("/api/"):
		return ""
	from frappe.api import API_URL_MAP

	endpoint, args = API_URL_MAP.bind_to_environ(request.environ).match()
	if endpoint.__name__ == "handle_rpc_call" and not args.get("doctype"):
		return args["method"].split("/")[0]
	if endpoint.__name__ in {"login", "logout", "ping"}:
		return endpoint.__name__
	deny()


def _authorize_price_method(cmd, request, form):
	from client_akivision.utils import purchase_price_entry as entry

	if request.path not in {f"/api/method/{cmd}", f"/api/v1/method/{cmd}", f"/api/v2/method/{cmd}"}:
		deny()
	if cmd == PO_PREVIEW:
		data = frappe.parse_json(form.get("purchase_order"))
		if not isinstance(data, dict) or data.get("doctype") != "Purchase Order":
			deny()
		company = data.get("company")
		if not policy.allowed(company, "purchase"):
			entry.require_company("Purchase Order", company)
	elif cmd in QUOTE_CHECKS:
		company = form.get("company")
		if not company:
			deny()
		if not policy.allowed(company, "purchase"):
			entry.require_company("Supplier Quotation", company)
		entry.check_supplier(form.get("supplier"), company)
	else:
		if not entry.companies(entry.RULE):
			deny()
		# Only our company-checked wrappers can read or write stored prices.
		if cmd != PRICE_PREVIEW:
			handler = "dialog_context" if cmd == PRICE_DIALOG else "save_price"
			if frappe.override_whitelisted_method(cmd) != "client_akivision.utils.access_policy_pricing." + handler:
				deny()
	frappe.flags.aki_price_method = cmd


def authorize():
	if not policy.enabled():
		return
	request, form = frappe.request, frappe.form_dict
	frappe.flags.aki_amount_route = "blocked"
	cmd = _route(request)
	if not cmd:
		if (
			request.path
			in {
				"/",
				"/login",
				"/logout",
				"/desk",
				"/app",
				"/update-password",
				"/favicon.ico",
			}
			or request.path.startswith(("/desk/", "/app/", "/assets/"))
			or (request.path == "/deeplinkerp-app-icon" and request.method in ("GET", "HEAD"))
		):
			frappe.flags.aki_amount_route = "desk"
			return
		deny()
	if cmd == "frappe.desk.desk_page.getpage":
		# Users without a job landing page fall back to the standard desktop.
		# Frappe still checks Page.is_permitted() before returning its assets.
		name = form.get("name")
		if not frappe.session.user or frappe.session.user == "Guest":
			deny()
		if name in order_ledger.PAGES:
			if not order_ledger.companies(order_ledger.PAGES[name]):
				deny()
		elif name not in ("desktop", "sales-order-entry") and not (
			name == kpi.DASHBOARD_PAGE and kpi.can_open_dashboard()
		):
			deny()
	if cmd == ROUTE_HISTORY:
		# Desk flushes its own route queue on a timer. The native writer binds
		# every row to frappe.session.user. Reading the history stays blocked.
		if request.method != "POST" or not frappe.session.user or frappe.session.user == "Guest":
			deny()
		if request.path not in {f"/api/method/{cmd}", f"/api/v1/method/{cmd}", f"/api/v2/method/{cmd}"}:
			deny()
		try:
			routes = frappe.parse_json(form.get("routes"))
		except ValueError:
			deny()
		if not isinstance(routes, list) or any(
			not isinstance(row, dict)
			or set(row) != {"route", "creation"}
			or not all(isinstance(value, str) for value in row.values())
			for row in routes
		):
			deny()
	elif cmd in order_ledger.METHODS or cmd == PURCHASE_ORDER_OUTPUT:
		if (
			request.method != ("GET" if cmd == order_ledger.API + "context" else "POST")
			or request.path not in {f"/api/method/{cmd}", f"/api/v1/method/{cmd}", f"/api/v2/method/{cmd}"}
			or frappe.override_whitelisted_method(cmd) != cmd
			or frappe.session.user in (None, "", "Guest")
		):
			deny()
	elif cmd == PROTECTED_KPI:
		if not kpi.can_open_dashboard():
			deny()
	elif cmd == ARCHIVED_ORDER or cmd in DELIVERY_DETAILS:
		if (
			request.method != "GET"
			or frappe.session.user in (None, "", "Guest")
			or request.path not in {f"/api/method/{cmd}", f"/api/v1/method/{cmd}", f"/api/v2/method/{cmd}"}
			or frappe.override_whitelisted_method(cmd) != cmd
		):
			deny()
	elif cmd == INSPECT or cmd in ADMIN_METHODS:
		policy.require_admin()
	elif cmd in {"frappe.client.delete", "frappe.desk.reportview.delete_items"}:
		policy.require_admin()
		if form.get("doctype") != "User Permission":
			deny()
	elif cmd in {STOCK_REPORT, STOCK_SCRIPT}:
		if (
			form.get("report_name") != "Realtime Inventory"
			or form.get("custom_columns")
			or form.get("prepared_report_name")
		):
			deny()
		if cmd == STOCK_REPORT:
			form.user = frappe.session.user
			form.ignore_prepared_report = 1
	elif cmd in (OUTPUT + "download", OUTPUT + "email"):
		pass
	elif cmd in {SAVE, LOAD, "frappe.desk.form.save.cancel", "frappe.client.get"}:
		data = json.loads(form.doc) if cmd == SAVE else form
		dt = data.get("doctype")
		if dt in policy.INTERNAL:
			policy.require_admin()
			if cmd == SAVE and dt != policy.SETTINGS:
				deny()
		elif dt in ADMIN_FORMS or dt in ADMIN_READ:
			policy.require_admin()
			if cmd not in {LOAD, "frappe.client.get"} and (
				dt in ADMIN_READ or cmd != SAVE or form.action != "Save"
			):
				deny()
		elif dt not in TYPES:
			deny()
		if cmd in {LOAD, "frappe.client.get"} and form.get("name") and not isinstance(form.name, str):
			deny()
		if cmd == "frappe.client.get" and form.get("filters"):
			# Single-document lookups can also select the first match by filters.
			guard_query(form, cmd)
		if cmd == SAVE and dt not in policy.INTERNAL:
			if dt in money.FINANCE:
				policy.require(data.get("company"), "finance")
			if (
				dt in policy.ORDERS
				and form.get("action") == "Submit"
				and not policy.reviewer(dt, data.get("company"))
			):
				deny()
			frappe.flags.aki_protected_save = dt
		frappe.flags.aki_amount_dt = dt
	elif cmd == "run_doc_method":
		if form.get("dt") or form.get("as_csv"):
			deny()
		doc = frappe.parse_json(form.get("docs"))
		if not isinstance(doc, dict):
			deny()
		if doc.get("doctype") == "User" and form.get("method") == "populate_role_profile_roles":
			policy.require_admin()
		elif (
			form.get("method") != "process_item_selection"
			or doc.get("doctype") not in money.BUYING | money.SALES
		):
			deny()
		elif doc.get("doctype") in ("Purchase Order", "Supplier Quotation"):
			# Native internal transfers can substitute inventory valuation for
			# the price on the returned line. Entry permission never grants cost.
			if (doc.get("is_internal_supplier") or doc.get("is_internal_customer")) and (
				frappe.db.get_single_value("Accounts Settings", "fetch_valuation_rate_for_internal_transaction")
				and not policy.allowed(doc.get("company"), "cost")
			):
				deny()
	elif cmd == ITEM_TAX:
		# Editing a unit price rechecks the tax template. The native method
		# returns only its name. Never accept a caller-supplied item document.
		from client_akivision.utils import purchase_price_entry as entry

		ctx = frappe.parse_json(form.get("ctx"))
		if request.path not in {f"/api/method/{cmd}", f"/api/v1/method/{cmd}", f"/api/v2/method/{cmd}"}:
			deny()
		if not isinstance(ctx, dict) or form.get("item") or form.get("out"):
			deny()
		company = ctx.get("company")
		if not company or not (policy.allowed(company, "purchase")
			or any(company in entry.companies(dt) for dt in entry.ORDERS)):
			deny()
		if not isinstance(ctx.get("item_code"), str) or not ctx.get("item_code"):
			deny()
		frappe.has_permission("Item", "read", doc=ctx["item_code"], throw=True)
	elif cmd in PRICE_METHODS:
		_authorize_price_method(cmd, request, form)
	elif cmd in QUERY:
		guard_query(form, cmd)
	elif cmd in DATA:
		if cmd == "erpnext.stock.utils.get_stock_balance":
			form.with_valuation_rate = False
			form.with_serial_no = False
	elif cmd not in DESK and cmd not in {ORDERS, PROJECT}:
		deny()
	frappe.flags.aki_amount_route = cmd


def _list(value):
	if isinstance(value, str):
		value = json.loads(value) if value.lstrip().startswith(("[", "{")) else [value]
	return value or []


def _column(dt, k):
	if not isinstance(k, str):
		deny()
	k = k.strip().replace(chr(96), "")
	if k.startswith(f"tab{dt}."):
		k = k[len(dt) + 4 :]
	if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", k):
		deny()
	return k


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def search_document_names(doctype, txt, searchfield, start, page_len, filters, as_dict=False):
	"""Native Link labels can include grand totals. Search permitted document names only."""
	if not policy.enabled() or doctype not in TYPES:
		deny()
	frappe.has_permission(doctype, "read", throw=True)
	return frappe.get_list(
		doctype,
		fields=["name"],
		filters=filters,
		or_filters=[["name", "like", "%" + txt + "%"]],
		start=start,
		page_length=min(page_len, 100),
		as_list=not as_dict,
	)


def guard_query(form, cmd):
	dt = form.get("doctype")
	# Allow only the scoped picker for child rows. Do not expose generic child-list queries.
	sample_picker = (
		cmd in {"frappe.desk.search.search_link", "frappe.client.validate_link_and_fetch"}
		and dt in SAMPLE_LINK_QUERIES
		and form.get("query") == SAMPLE_LINK_QUERIES[dt]
	)
	if sample_picker and dt != "Item" and _list(form.get("fields_to_fetch")):
		deny()
	if dt == "Gender" and cmd in {
		"frappe.desk.search.search_link",
		"frappe.client.validate_link_and_fetch",
		"frappe.desk.search.get_link_title",
	}:
		# A protected User form needs the native Gender link for employee setup.
		policy.require_admin()
	elif dt == "Logs To Clear":
		# The native queue list displays the retention period in its sidebar.
		policy.require_admin()
		if (
			cmd != "frappe.client.get_value"
			or form.get("parent") != "Log Settings"
			or form.get("fieldname") != "days"
			or _list(form.get("filters")) != {"ref_doctype": "Email Queue"}
		):
			deny()
	elif dt == "LDAP Settings":
		policy.require_admin()
		if cmd != "frappe.client.get_single_value" or form.get("field") != "enabled":
			deny()
	elif dt in policy.INTERNAL or dt in ADMIN_READ or (dt in ADMIN_FORMS and dt not in LOOKUP):
		policy.require_admin()
	elif dt not in LOOKUP and not sample_picker:
		deny()
	if dt in ADMIN_READ and cmd not in {
		"frappe.desk.reportview.get",
		"frappe.desk.reportview.get_list",
		"frappe.desk.reportview.get_count",
		"frappe.client.get_list",
		"frappe.client.get_count",
	}:
		deny()
	if form.get("query") and not sample_picker and form.query not in LINK_QUERIES:
		if dt != "DocType" or form.query != USER_PERMISSIONS + "get_applicable_for_doctype_list":
			deny()
		policy.require_admin()
	if form.get("searchfield") and form.searchfield != "name":
		deny()
	if any(
		form.get(k)
		for k in (
			"expand",
			"group_by",
			"group_by_field",
			"aggregate_on_field",
			"add_total_row",
			"parent_doctype",
		)
	):
		deny()
	if (
		form.get("ignore_user_permissions") not in (None, 0, "0", False, "false")
		or form.get("ignore_permissions")
		or form.get("pluck")
	):
		deny()
	if form.get("debug"):
		form.debug = False
	rules = money.fields(dt, dt)
	if not sample_picker and cmd in {"frappe.client.validate_link_and_fetch", "frappe.desk.search.search_link"}:
		if set(frappe.get_meta(dt).get_search_fields()) & rules.keys():
			form.query = "client_akivision.utils.amount_guard.search_document_names"

	def safe(field):
		key = _column(dt, field)
		if key in rules or money.private_field(dt, key) or money.classify(dt, key):
			deny()

	for token in ("filters", "or_filters"):
		filters = _list(form.get(token))
		if isinstance(filters, dict):
			for key in filters:
				safe(key)
		elif isinstance(filters, list):
			for f in filters:
				if isinstance(f, str) and cmd == "frappe.client.get_value":
					continue
				if not isinstance(f, (tuple, list)) or len(f) < 3 or (len(f) > 3 and f[0] != dt):
					deny()
				safe(f[1] if len(f) > 3 else f[0])
		else:
			deny()
	if form.get("order_by"):
		for clause in form.order_by.split(","):
			safe(re.sub(r"\s+(asc|desc)$", "", clause.strip(), flags=re.I))
	for arg in ("fields", "fieldname", "fetch", "fields_to_fetch"):
		for field in _list(form.get(arg)):
			if (
				dt == "User Permission"
				and cmd == "frappe.desk.reportview.get"
				and arg == "fields"
				and field == "user.full_name as user_full_name"
			):
				continue
			_column(dt, field)
	if cmd == "frappe.client.get_single_value":
		safe(form.get("field"))
	if cmd in {"frappe.client.get_value", "frappe.client.get_list"}:
		form.as_dict = True
		form.as_list = False
	frappe.flags.aki_amount_dt = dt


def _rows(result, dt):
	if isinstance(result, dict) and {"keys", "values"} <= result.keys():
		keys = result["keys"]
		company = keys.index("company") if "company" in keys else None
		rules = money.fields(dt, dt)
		for row in result["values"]:
			owner = row[company] if company is not None else None
			for i, key in enumerate(keys):
				required = rules.get(key) or money.classify(dt, key)
				if money.private_field(dt, key) or (required and not money.permitted(owner, dt, dt, key, required)):
					row[i] = None
		return result
	if isinstance(result, list):
		if any(not isinstance(row, dict) for row in result):
			deny()
		return [_rows(row, dt) for row in result]
	if isinstance(result, dict):
		return money.scrub(result, dt, result.get("company"), typed=True)
	return result


def _stock_quantities(report):
	# Reports can contain display totals and charts outside the result array.
	safe = {
		"internal_model",
		"finished_qty",
		"sample_qty",
		"item_code",
		"item_name",
		"warehouses",
		"new_location",
		"opening_qty",
		"in_qty",
		"out_qty",
		"actual_qty",
		"in_transit_qty",
		"stock_uom",
		"version",
		"applicable_model",
		"item_group",
		"historical_location",
		"count_date",
		"theoretical_qty",
		"difference_qty",
		"planned_qty",
		"pending_purchase_qty",
	}
	# Frappe returns keyed detail rows but appends a positional total row.
	# Project both from the original columns so hidden amounts cannot shift into quantities.
	indices = [
		i
		for i, column in enumerate(report["columns"])
		if column["fieldname"] in safe and column.get("fieldtype") != "Currency"
	]
	columns = [report["columns"][i] for i in indices]
	keys = {column["fieldname"] for column in columns}
	rows = []
	for row in report.get("result") or []:
		if isinstance(row, dict):
			rows.append({k: v for k, v in row.items() if k in keys})
		elif isinstance(row, (list, tuple)) and len(row) == len(report["columns"]):
			rows.append([row[i] for i in indices])
		else:
			deny()
	return {"result": rows, "columns": columns, "add_total_row": report.get("add_total_row")}


def filter_payload(payload, cmd):
	dt = frappe.flags.get("aki_amount_dt")
	if cmd in order_ledger.METHODS:
		if not frappe.flags.get("aki_ledger_response"):
			deny()
		key = "message" if "message" in payload else "data"
		return {key: payload[key]}
	if cmd in PRICE_METHODS:
		if frappe.flags.get("aki_price_method") != cmd:
			deny()
		key = "message" if "message" in payload else "data"
		return {key: payload[key]}
	if cmd == ROUTE_HISTORY:
		return {}
	if cmd == BADGE_STATE:
		key = "message" if "message" in payload else "data"
		state = payload.get(key)
		if not isinstance(state, dict):
			deny()
		if state.get("session_expired") is True:
			return {key: {"session_expired": True}}
		count = state.get("unread_count")
		if not isinstance(count, int) or isinstance(count, bool) or count < 0:
			deny()
		return {key: {"unread_count": count, "latest": None}}
	if cmd == PROTECTED_KPI:
		# Only the scoped read endpoint can mark its own company-specific result.
		company = frappe.flags.get("aki_kpi_company")
		key = "message" if "message" in payload else "data"
		data = payload.get(key)
		filters = data.get("filters") if isinstance(data, dict) else None
		if not company or not isinstance(filters, dict) or filters.get("company") != company:
			deny()
		return {key: data}
	if cmd == STOCK_REPORT:
		return {k: _stock_quantities(payload[k]) for k in ("message", "data") if k in payload}
	if cmd == ARCHIVED_ORDER:
		key = "message" if "message" in payload else "data"
		if not frappe.flags.get("aki_protected_order_archive"):
			deny()
		return {key: payload[key]}
	if cmd in DELIVERY_DETAILS:
		key = "message" if "message" in payload else "data"
		if frappe.flags.get("aki_protected_delivery_detail") != cmd.rsplit(".", 1)[-1]:
			deny()
		return {key: payload[key]}
	if cmd in DESK or cmd in {INSPECT, PROJECT, ORDERS, STOCK_SCRIPT, OUTPUT + "email"}:
		return payload
	result = {}
	if "docs" in payload:
		result["docs"] = [money.sanitize_document(doc) for doc in payload["docs"]]
	if "docinfo" in payload:
		info = payload["docinfo"] or {}
		result["docinfo"] = {
			k: info[k]
			for k in (
				"doctype",
				"name",
				"permissions",
				"is_document_followed",
				"share",
				"milestones",
				"views",
			)
			if k in info
		}
		result["docinfo"].update(
			{
				k: []
				for k in (
					"versions",
					"attachments",
					"communications",
					"comments",
					"assignments",
					"activity_logs",
					"automated_messages",
					"workflow_logs",
					"info_logs",
					"shared",
					"tags",
					"additional_timeline_content",
					"like_logs",
					"assignment_logs",
					"attachment_logs",
					"custom_perm_types",
				)
			}
		)
		result["docinfo"]["user_info"] = {}
	for k in ("message", "data"):
		if k not in payload:
			continue
		value = payload[k]
		if cmd == "frappe.desk.notifications.get_notifications" and isinstance(value, dict):
			result[k] = {"open_count_doctype": value.get("open_count_doctype", {}), "targets": {}}
		elif cmd == "frappe.desk.search.search_link" and isinstance(value, list):
			result[k] = [{key: row[key] for key in ("value", "label") if key in row} for row in value]
		elif cmd == "erpnext.stock.get_item_details.apply_price_list" and isinstance(value, dict):
			# Omit price-list updates entirely, not partial rows without a stable document ID.
			result[k] = {"parent": {}, "children": []}
		elif cmd in QUERY:
			result[k] = _rows(value, dt)
		elif cmd == "frappe.client.get":
			result[k] = money.sanitize_document(value)
		else:
			result[k] = money.scrub(value)
	return result


def after_request(response, request=None):
	# Frappe suppresses errors from after_request hooks. Replace potentially
	# sensitive responses before parsing, including when an envelope changes.
	cmd = frappe.flags.get("aki_amount_route")
	if not cmd or cmd == "desk":
		return
	response.headers["Cache-Control"] = "private, no-store"
	if (
		cmd in (OUTPUT + "download", order_ledger.API + "download", PURCHASE_ORDER_OUTPUT)
		and frappe.flags.get("aki_authorized_output")
		and response.status_code == 200
	):
		return
	if not response.is_json and cmd in {"login", "logout", "frappe.handler.logout"}:
		return
	code = response.status_code
	is_json = response.is_json
	body = response.get_data() if is_json else None
	response.status_code = code if code >= 400 else 403
	response.headers.pop("Content-Disposition", None)
	response.content_type = "application/json"
	response.set_data('{"exc_type":"PermissionError"}')
	message = frappe.flags.get("aki_amount_notice")
	if not message and cmd == SAVE and code == 417:
		message = _(
			"The document failed validation. Check the required fields and ask a reviewer to verify pricing."
		)
	message = message or _("This action is unavailable during temporary amount protection.")
	response.set_data(
		frappe.as_json(
			{
				"exc_type": "PermissionError",
				"_server_messages": json.dumps([json.dumps({"message": message, "indicator": "orange"})]),
			}
		)
	)
	if not is_json or cmd == "blocked" or code >= 400:
		return
	try:
		payload = filter_payload(json.loads(body), cmd)
		response.set_data(frappe.as_json(payload))
		response.status_code = code
	except Exception:
		frappe.logger("client_akivision").warning("Amount response withheld for %s", cmd)
