from client_akivision.utils import branding as _branding
from client_akivision.utils.auto_draft_rules import REVISION_DOCTYPES as _unread_revision_doctypes
from client_akivision.utils.auto_draft_rules import SOURCE_FIELDS as _unread_draft_sources
from client_akivision.utils.auto_draft_rules import TEMPLATE_SOURCE_FIELDS as _unread_draft_template_origins

app_name = "client_akivision"
app_title = "Client Akivision"
app_publisher = "yuewei"
app_description = "akivision"
app_email = "akivision@example.com"
app_license = "mit"

# Render company branding in the initial HTML, before Desk JavaScript loads.
splash_image = _branding.SPLASH_IMAGE
favicon = _branding.ICON_URL
update_website_context = "client_akivision.utils.branding.update_context"
deeplinkerp_brand_assets = {
	"name": "AKI VISION",
	"icon": favicon,
	"favicon": favicon,
	"apple_touch_icon": "/assets/client_akivision/images/aki_app_icon_180.png",
	"manifest": "/assets/client_akivision/manifest.webmanifest",
}

fixtures = [
	{"dt": "Custom Field", "filters": [["name", "=", "User-custom_department"]]},
]

# Apps
# ------------------

required_apps = ["erpnext", "custom_filters"]

# Each item in the list will be shown as an app in the apps page
# add_to_apps_screen = [
# 	{
# 		"name": "client_akivision",
# 		"logo": "/assets/client_akivision/logo.png",
# 		"title": "Client Akivision",
# 		"route": "/client_akivision",
# 		"has_permission": "client_akivision.api.permission.has_app_permission"
# 	}
# ]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/client_akivision/css/client_akivision.css"
manual_sales_order_pricing = True
app_include_js = [
	"/assets/client_akivision/js/inventory_navigation.js?v=2026122210",
	"/assets/client_akivision/js/job_home.js?v=2026122206",
	"/assets/client_akivision/js/customer_quick_entry.js?v=2026122201",
	"/assets/client_akivision/js/temporary_customer.js?v=2026121102",
	"/assets/client_akivision/js/supplier_quick_entry.js?v=2026103002",
	"/assets/client_akivision/js/company_header_logo.js?v=2026122203",
	"/assets/client_akivision/js/toolbar_hover_dropdown.js?v=2026101301",
	"/assets/client_akivision/js/form_layout.js?v=2026122404",
	"/assets/client_akivision/js/source_line_display.js?v=2026122405",
	"/assets/client_akivision/js/layered_shortage_dialog.js?v=2026122901",
	"/assets/client_akivision/js/stock_entry_shortage_dialog.js?v=20261130",
	"/assets/client_akivision/js/item_module_context.js",
	"/assets/client_akivision/js/item_quick_entry.js",
	"/assets/client_akivision/js/stock_settings_naming.js",
	"/assets/client_akivision/js/company_desktop_icons.js?v=2026110201",
	"/assets/client_akivision/js/desktop_icon_logo.js?v=2026110402",
	"/assets/client_akivision/js/sidebar_icons.js?v=2026122201",
	"/assets/client_akivision/js/subcontracting_view.js?v=2026123105",
	"/assets/client_akivision/js/auto_fulfilment_badges.js?v=2026123103",
	"/assets/client_akivision/js/project_progress_click_fix.js?v=2026091501",
	"/assets/client_akivision/js/project_list_stage.js?v=2026092904",
	"/assets/client_akivision/js/project_link_create_binding.js?v=2026091601",
	"/assets/client_akivision/js/data_transfer_fields.js?v=2026121101",
	"/assets/client_akivision/js/desk_data_export.js?v=2026123101",
	"/assets/client_akivision/js/inline_data_import.js?v=2026121503",
	"/assets/client_akivision/js/zh_ui_translations.js?v=2026121701",
	"/assets/client_akivision/js/desk_amount_format.js?v=2026122903",
	"/assets/client_akivision/js/list_horizontal_scroll.js?v=2026112701",
	"/assets/client_akivision/js/list_identifier_columns.js?v=2026121102",
	"/assets/client_akivision/js/list_pagination.js?v=2026123101",
	"/assets/client_akivision/js/list_field_selector_search.js?v=2026092301",
	"/assets/client_akivision/js/list_quick_entry.js?v=2026121404",
]
app_include_css = [
	"/assets/client_akivision/css/order_ledger.css?v=2026122803",
	"/assets/client_akivision/css/job_home.css?v=2026122204",
	"/assets/client_akivision/css/desk_layout.css?v=2026123001",
	"/assets/client_akivision/css/sales_product_ranking.css?v=2026122504",
	"/assets/client_akivision/css/list_quick_entry.css?v=2026121402",
	"/assets/client_akivision/css/bom_form.css?v=2026120202",
	"/assets/client_akivision/css/company_login_logo.css?v=2026110202",
	"/assets/client_akivision/css/hide_fieldname_tooltips.css?v=2026102201",
	"/assets/client_akivision/css/company_header_logo.css?v=2026122202",
	"/assets/client_akivision/css/project_form_layout.css?v=2026122401",
	"/assets/client_akivision/css/purchase_order_form.css?v=2026122401",
	"/assets/client_akivision/css/stock_entry_form.css?v=2026122201",
	"/assets/client_akivision/css/purchase_return_form.css?v=2026101301",
	"/assets/client_akivision/css/data_import.css?v=2026122201",
	"/assets/client_akivision/css/sidebar_width.css?v=2026091401",
	"/assets/client_akivision/css/sidebar_section_titles.css?v=2026101501",
	"/assets/client_akivision/css/auto_fulfilment_badges.css?v=2026121701",
	"/assets/client_akivision/css/auto_draft_read_badge.css",
	"/assets/client_akivision/css/project_files.css?v=2026112701",
	"/assets/client_akivision/css/sales_order_products.css?v=2026102102",
	"/assets/client_akivision/css/list_field_selector_search.css?v=2026092301",
	"/assets/client_akivision/css/list_pagination.css?v=2026121006",
	"/assets/client_akivision/css/white_form_controls.css?v=2026101301",
	"/assets/client_akivision/css/work_order_form.css?v=2026122201",
	"/assets/client_akivision/css/quality_inspection_layout.css?v=2026112701",
	"/assets/client_akivision/css/purchase_receipt_form_layout.css?v=2026110302",
]

# include js, css files in header of web template
web_include_css = "/assets/client_akivision/css/company_login_logo.css?v=2026110202"
# web_include_js = "/assets/client_akivision/js/client_akivision.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "client_akivision/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}
page_js = {
	"order-receivables": "public/js/order_ledger.js",
	"order-payables": "public/js/order_ledger.js",
	"supplier-purchase-consolidation": "public/js/supplier_purchase_consolidation.js",
	"project-workbench": "public/js/project_completion_time.js",
}

# include js in doctype views
doctype_js = {
	"User": ["public/js/user_form.js", "public/js/user_staff.js"],
	"Payment Entry": "public/js/payment_entry_layout.js",
	"Company": "public/js/company.js",
	"Data Export": "public/js/data_export.js",
	"Data Import": [
		"public/js/data_import.js", "public/js/sales_import_staging.js", "public/js/sales_import_history.js",
	],
	"Asset": "public/js/asset_import_labels.js",
	"Supplier Scorecard": "public/js/supplier_scorecard.js",
	"Material Request": "public/js/material_request.js",
	"Work Order": ["public/js/customer_order_reference.js", "public/js/work_order.js", "public/js/work_order_warehouses.js"],
	"Job Card": "public/js/job_card_layout.js",
	"Purchase Invoice": "public/js/purchase_invoice.js",
	"Purchase Order": ["public/js/customer_order_reference.js", "public/js/purchase_order.js"],
	"Quality Inspection": ["public/js/purchase_quality_flow.js", "public/js/quality_inspection_layout.js"],
	"BOM": "public/js/bom.js",
	"Sales Order": "public/js/sales_order_delivery.js",
	"Delivery Note": "public/js/delivery_note.js",
	"Customer": "public/js/customer.js",
	"Stock Entry": "public/js/stock_entry_labor.js",
	"Purchase Receipt": "public/js/purchase_receipt_quality_gate.js",
	"Engineering Drawing": "public/js/engineering_drawing.js",
	"Project": ["public/js/project_cost_detail.js", "public/js/project_completion_time.js", "public/js/project_progress.js", "public/js/project_files.js", "public/js/project_development_application_visibility.js"],
	"Timesheet": "public/js/timesheet_hide_company_customer.js?v=2026102101",
}

for _sample_form in ("Sample Loan In", "Sample Loan Out", "Sample Loan In Return", "Sample Loan Out Return"):
	doctype_js[_sample_form] = "public/js/sample_custody.js"

# Apply the current Desk labels to conventionally named imports as well as old site metadata.
data_import_field_labels = {
	"Item": {"item_code": "Item Code", "stock_uom": "Unit"},
	"Asset": {"item_code": "Item Code"},
}

for _project_progress_doctype in (
	"Sales Order", "Purchase Order", "Material Request", "BOM", "Work Order",
	"Delivery Note", "Purchase Receipt", "Sales Invoice", "Purchase Invoice", "Stock Entry",
):
	_existing_scripts = doctype_js.get(_project_progress_doctype)
	if not _existing_scripts:
		doctype_js[_project_progress_doctype] = "public/js/project_progress_reference.js"
	elif isinstance(_existing_scripts, list):
		_existing_scripts.append("public/js/project_progress_reference.js")
	else:
		doctype_js[_project_progress_doctype] = [_existing_scripts, "public/js/project_progress_reference.js"]
for _estimated_cost_doctype in ("BOM", "Work Order"):
	doctype_js[_estimated_cost_doctype].append("public/js/estimated_material_cost.js")
_item_scripts = doctype_js.get("Item", [])
_item_scripts = [_item_scripts] if isinstance(_item_scripts, str) else list(_item_scripts)
doctype_js["Item"] = _item_scripts + ["public/js/item_purchase_average.js", "public/js/sales_product_stock.js", "public/js/item_role_view.js", "public/js/item_form_layout.js"]
doctype_js["Sales Order"].append("public/js/sales_product_stock.js")
doctype_js["Sales Order"].append("public/js/sales_order_pricing.js")
doctype_js["Sales Order"].append("public/js/sales_order_export.js")
for _dt in ("Sales Order", "Purchase Order"):
	doctype_js[_dt].append("public/js/order_ledger_link.js")
doctype_list_js = {
	"Sample Loan Out": "public/js/sample_loan_list.js",
	"Sample Loan In": "public/js/sample_loan_list.js",
	"Sample Loan Out Return": "public/js/sample_loan_list.js",
	"Sample Loan In Return": "public/js/sample_loan_list.js",
	"UOM": "public/js/uom_list.js",
	"Material Request": ["public/js/material_request_list.js"],
	"Purchase Order": "public/js/purchase_order_list.js",
	"Delivery Note": [
		"public/js/delivery_note_list.js", "public/js/auto_draft_read_badge.js",
		"public/js/sales_import_history.js", "public/js/unified_sales_order_list.js", "public/js/sales_history_list.js",
	],
	"Supplier": ["public/js/party_list_codes.js", "public/js/supplier_list.js"],
	"Customer": ["public/js/party_list_codes.js", "public/js/customer_list.js"],
	"Finished Goods Status": "public/js/finished_goods_status_list.js",
	"Stock Entry": "public/js/document_export_list.js",
	"Material Stocktake Summary": "public/js/document_export_list.js",
	"Work Order": ["public/js/document_export_list.js"],
	"Purchase Receipt": "public/js/document_export_list.js",
	"Item": ["public/js/document_export_list.js", "public/js/sales_product_item_list.js"],
	"Project": "public/js/document_export_list.js",
	"Sales Order": [
		"public/js/document_export_list.js", "public/js/sales_order_products_list.js",
		"public/js/sales_import_history.js", "public/js/unified_sales_order_list.js", "public/js/sales_history_list.js",
	],
	"Price List": "public/js/document_export_list.js",
	"Asset": "public/js/document_export_list.js",
	"BOM": ["public/js/document_export_list.js", "public/js/bom_list.js"],
	"Timesheet": "public/js/document_export_list.js",
}

doctype_css = {
	"Sales Order": "public/css/sales_order_products.css",
}

for _auto_draft_doctype in _unread_draft_sources:
	_scripts = doctype_js.get(_auto_draft_doctype, [])
	_scripts = [_scripts] if isinstance(_scripts, str) else list(_scripts)
	doctype_js[_auto_draft_doctype] = _scripts + ["public/js/auto_draft_form_read.js"]
	_scripts = doctype_list_js.get(_auto_draft_doctype, [])
	_scripts = [_scripts] if isinstance(_scripts, str) else list(_scripts)
	if "public/js/auto_draft_read_badge.js" not in _scripts:
		doctype_list_js[_auto_draft_doctype] = _scripts + ["public/js/auto_draft_read_badge.js"]

# Keep the Selling workspace configuration in the database, but limit what is
# returned in the sidebar payload sent to desk users.
boot_session = ["client_akivision.utils.workspace_sidebar.hide_selling_pos_and_non_delivery_reports",
	"client_akivision.utils.branding.apply_boot_branding",
	"client_akivision.utils.product_cost_navigation.configure_entries",
	"client_akivision.utils.custom_module_navigation.configure_entries",
	"client_akivision.utils.fulfilment_tasks.configure_sidebar",
	"client_akivision.utils.workspace_sidebar.configure_user_role_sidebar"]
extend_bootinfo = [
	"client_akivision.utils.list_quick_entry.extend_bootinfo",
	"client_akivision.utils.auto_draft_read.extend_bootinfo",
	"client_akivision.utils.inventory_navigation.configure",
	"client_akivision.utils.job_home.extend_bootinfo",
]

# Separate costing branches; preserve every existing form script and API.
for _pcq_doctype in ("Item", "Project", "Work Order"):
	_pcq_scripts = doctype_js.get(_pcq_doctype, [])
	_pcq_scripts = [_pcq_scripts] if isinstance(_pcq_scripts, str) else list(_pcq_scripts)
	doctype_js[_pcq_doctype] = _pcq_scripts + ["public/js/product_cost_entry.js"]
doctype_js["Sales Order"].append("public/js/sales_order_cost_quote.js")
after_migrate = [
	"client_akivision.utils.list_quick_entry.ensure_schema",
	"client_akivision.utils.customer_order_reference.ensure_schema",
	"client_akivision.utils.sample_loan_settings.ensure_schema",
	"client_akivision.utils.custom_module_navigation.ensure_schema",
	"client_akivision.utils.supplier_fields.ensure_schema",
	"client_akivision.utils.uom_chinese_labels.ensure_chinese_labels",
	"client_akivision.utils.uom_chinese_labels.ensure_item_code_naming",
	"client_akivision.utils.supplier_layout.ensure_layout",
	"client_akivision.utils.supplier_excel_import.ensure_schema",
	"client_akivision.utils.layered_manufacturing.ensure_schema",
	"client_akivision.utils.item_module_view.ensure_schema",
	"client_akivision.utils.delivery_trip_express.ensure_schema",
	"client_akivision.utils.custom_field_schema.sync_standard_custom_fields",
	"client_akivision.utils.purchase_order_fields.ensure_schema",
	"client_akivision.utils.item_categories.sync_item_categories",
	"client_akivision.utils.sales_order_product_cost.ensure_schema",
	"client_akivision.utils.item_product_identity.ensure_sales_product_permissions",
	"client_akivision.utils.item_purchase_average.ensure_schema",
	"client_akivision.utils.stock_entry_types.sync_stock_entry_types",
	"client_akivision.utils.deployment_defaults.sync_deployment_defaults",
	"client_akivision.utils.order_numbering.sync_order_naming_series",
	"client_akivision.utils.misc_purchase.sync_misc_purchase_item_name",
	"client_akivision.utils.operations_management.sync_operations_management_desktop_icon",
	"client_akivision.utils.master_data_sidebar.sync_master_data_sidebar",
	"client_akivision.utils.branding.sync_login_logo",
	"client_akivision.utils.selling_sidebar.sync_selling_sidebar_entries",
	"client_akivision.utils.selling_sidebar.hide_selling_item_entry",
	"client_akivision.utils.selling_sidebar.persist_selling_groups",
	"client_akivision.utils.buying_sidebar.sync_buying_sidebar_entries",
	"client_akivision.utils.stock_sidebar.sync_stock_sidebar_entries",
	"client_akivision.utils.report_sidebar.sync_report_sidebar_entries",
	"client_akivision.utils.manufacturing_sidebar.sync_manufacturing_sidebar_entries",
	"client_akivision.utils.quality_sidebar.sync_quality_sidebar_entries",
	"client_akivision.utils.accounts_setup_sidebar.sync_accounts_setup_sidebar_entries",
	"client_akivision.utils.other_forms_sidebar.sync_other_forms_sidebar_entries",
	"client_akivision.utils.misc_purchase.ensure_schema",
	"client_akivision.utils.selling_dashboard_metrics.ensure_selling_dashboard_cards",
	"client_akivision.utils.buying_dashboard_metrics.ensure_buying_dashboard_chart",
	"client_akivision.utils.manufacturing_dashboard_metrics.ensure_manufacturing_dashboard_cards",
	"client_akivision.utils.manufacturing_dashboard_layout.ensure_manufacturing_dashboard_chart_widths",
	"client_akivision.utils.timesheet_fields.hide_legacy_timesheet_fields",
	"client_akivision.utils.sales_order_list_fields.ensure_sales_order_list_fields",
	"client_akivision.utils.item_list_fields.ensure_item_list_fields",
	"client_akivision.utils.sales_order_fields.backfill_sales_order_period_fields",
	"client_akivision.utils.sales_order_fields.ensure_sales_order_layout",
	"client_akivision.utils.work_order_labor.ensure_schema",
	"client_akivision.utils.supplier_purchase_consolidation.ensure_schema",
	"client_akivision.utils.sales_order_production_cost.ensure_schema",
	"client_akivision.utils.manufacture_quality_gate.ensure_schema",
	"client_akivision.utils.purchase_quality_flow.ensure_schema",
	"client_akivision.utils.inspection_defects.ensure_schema",
	"client_akivision.utils.quality_inspection_layout.ensure_layout",
	"client_akivision.utils.purchase_order_payment_flow.ensure_schema",
	"client_akivision.utils.bom_version.ensure_schema",
	"client_akivision.utils.project_permissions.ensure_schema",
	"client_akivision.client_akivision.doctype.material_stocktake_summary.material_stocktake_summary.ensure_stocktake_difference_reasons",
	"client_akivision.utils.inventory_impairment.ensure_schema",
	"client_akivision.utils.sales_product_field_permissions.ensure_schema",
]

override_doctype_class = {
	"Quality Inspection": "client_akivision.overrides.quality_inspection.WorkOrderQualityInspection",
	"Delivery Trip": "client_akivision.overrides.delivery_trip.ExpressDeliveryTrip",
	"Purchase Receipt": "client_akivision.overrides.purchase_receipt.QualityCheckedPurchaseReceipt",
	"Supplier": "client_akivision.overrides.supplier.ManuallyNumberedSupplier",
}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "client_akivision/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# automatically load and sync documents of this doctype from downstream apps
# importable_doctypes = [doctype_1]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "client_akivision.utils.jinja_methods",
# 	"filters": "client_akivision.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "client_akivision.install.before_install"
# after_install = "client_akivision.install.after_install"

# Uninstallation
# ------------

# before_uninstall = "client_akivision.uninstall.before_uninstall"
# after_uninstall = "client_akivision.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "client_akivision.utils.before_app_install"
# after_app_install = "client_akivision.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "client_akivision.utils.before_app_uninstall"
# after_app_uninstall = "client_akivision.utils.after_app_uninstall"

# Build
# ------------------
# To hook into the build process

# after_build = "client_akivision.build.after_build"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "client_akivision.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

permission_query_conditions = {
	"Item": "client_akivision.utils.item_product_identity.sales_item_query_conditions",
	"Item Price": "client_akivision.utils.item_product_identity.sales_price_query_conditions",
	"Sales Order": "client_akivision.utils.order_record_permissions.permission_query_conditions",
	"Purchase Order": "client_akivision.utils.order_record_permissions.permission_query_conditions",
	"Project": "client_akivision.utils.project_permissions.project_permission_query",
}
# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
has_permission = {
	"Custom HTML Block": "client_akivision.utils.sales_product_ranking.has_ranking_block_permission",
	"Dashboard Chart": "client_akivision.utils.order_dashboard_metrics.has_order_dashboard_permission",
	"Number Card": "client_akivision.utils.order_dashboard_metrics.has_order_dashboard_permission",
	"Product Cost Quotation": "client_akivision.utils.product_cost_permissions.has_permission",
	"Item": "client_akivision.utils.item_product_identity.sales_item_has_permission",
	"Item Price": "client_akivision.utils.item_product_identity.sales_price_has_permission",
	"Sales Order": "client_akivision.utils.order_record_permissions.sales_order_has_permission",
	"Purchase Order": "client_akivision.utils.order_record_permissions.purchase_order_has_permission",
	"Project": "client_akivision.utils.project_permissions.project_has_permission",
}
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# Document Events
# ---------------
# Hook on document methods and events

doc_events = {
	"Role": {
		event: "client_akivision.utils.access_policy_setup.revoke_inventory_value_role"
		for event in ("on_update", "on_trash", "after_rename")
	},
	"Customer": {"after_insert": "client_akivision.utils.quick_party_entry.after_customer_insert"},
	"Supplier": {"after_insert": "client_akivision.utils.quick_party_entry.after_supplier_insert"},
	"User": {
		"onload": [
			"client_akivision.utils.custom_module_navigation.add_module_options",
			"client_akivision.utils.user_form.load_module_defaults",
		],
		"before_validate": "client_akivision.utils.user_form.prepare_job_roles",
		"on_update": "client_akivision.utils.job_profiles.invalidate",
		"populate_role_profile_roles": "client_akivision.utils.user_form.load_job_role_preview",
		"validate": [
			"client_akivision.utils.user_form.apply_module_defaults",
			"client_akivision.utils.access_policy_setup.sync_inventory_value_role",
		],
	},
	"Item": {
		"before_rename": "client_akivision.utils.access_policy.require_item_maintenance",
		"on_trash": "client_akivision.utils.access_policy.require_item_maintenance",
		"before_validate": [
			"client_akivision.utils.item_product_identity.validate_item_product_identity",
			"client_akivision.utils.item_serial_settings.validate_item_serial_settings",
		],
		"validate": "client_akivision.utils.inventory_impairment.assess_item",
	},
	"Product List": {
		"before_rename": "client_akivision.utils.access_policy.require_item_maintenance",
		"on_trash": "client_akivision.utils.access_policy.require_item_maintenance",
	},
	"Contact": {
		"before_validate": "client_akivision.utils.contact.ensure_primary_contact_numbers",
	},
	"Stock Entry": {
		"before_submit": "client_akivision.utils.layered_manufacturing.before_submit_stock_entry",
		"before_validate": [
			"client_akivision.utils.stock_entry_types.apply_stock_entry_reason",
			"client_akivision.utils.stock_entry_batch.ensure_inward_batches",
		],
		"validate": [
			"client_akivision.utils.layered_manufacturing.validate_stock_entry",
			"client_akivision.utils.stock_entry_labor.apply_work_order_labor_cost",
			"client_akivision.utils.sales_order_production_cost.set_stock_entry_sales_order",
		],
		"on_submit": [
			"client_akivision.utils.sample_loan.on_stock_entry_submit",
			"client_akivision.utils.sample_loan.on_stock_entry_submit_for_fgs",
			"client_akivision.utils.production_reorder.on_production_stock_entry_submit",
			"client_akivision.utils.work_order_completion.sync_work_order_after_manufacture_entry",
			"client_akivision.utils.sales_order_production_cost.refresh_from_stock_entry",
		],
		"on_cancel": [
			"client_akivision.utils.sample_loan.on_stock_entry_cancel",
			"client_akivision.utils.work_order_completion.sync_work_order_after_manufacture_entry",
			"client_akivision.utils.sales_order_production_cost.refresh_from_stock_entry",
		],
	},
	"Purchase Receipt": {
		"before_cancel": "client_akivision.utils.purchase_order_payment_flow.prevent_cancel_reconciled_receipt",
		"on_submit": [
			"client_akivision.utils.sample_loan.on_purchase_receipt_submit",
			"client_akivision.utils.purchase_quality_flow.update_receiving_notice_status",
			"client_akivision.utils.purchase_order_payment_flow.sync_purchase_order_flow",
		],
		"on_cancel": [
			"client_akivision.utils.purchase_quality_flow.update_receiving_notice_status",
			"client_akivision.utils.purchase_order_payment_flow.sync_purchase_order_flow",
		],
		"validate": [
			"client_akivision.utils.purchase_receipt.set_purchase_order_from_items",
		],
	},
	"Purchase Follow Up": {
		"before_cancel": "client_akivision.utils.purchase_order_payment_flow.prevent_cancel_invoiced_reconciliation",
		"on_submit": "client_akivision.utils.purchase_order_payment_flow.sync_purchase_order_flow",
		"on_cancel": "client_akivision.utils.purchase_order_payment_flow.sync_purchase_order_flow",
	},
	"Payment Entry": {
		"on_submit": "client_akivision.utils.purchase_order_payment_flow.sync_purchase_order_flow",
		"on_cancel": "client_akivision.utils.purchase_order_payment_flow.sync_purchase_order_flow",
	},
	"Quality Inspection": {
		"validate": [
			"client_akivision.utils.purchase_quality_flow.validate_purchase_order_source",
			"client_akivision.utils.manufacture_quality_gate.validate_quality_inspection",
		],
	},
	"Purchase Order": {
		"onload": "client_akivision.utils.customer_order_reference.load_numbers",
		"before_validate": [
			"client_akivision.utils.customer_order_reference.validate_selection",
			"client_akivision.utils.purchase_order_drawing.sync_drawings",
			"client_akivision.utils.purchase_order_fields.set_and_validate_procurement_specialist",
			"client_akivision.utils.purchase_order_payment_flow.clear_draft_flow_status",
			"client_akivision.utils.supplier_purchase_consolidation.sync_purchase_order_sources",
		],
		"validate": "client_akivision.utils.purchase_order_tracking.validate_delivery_plans",
		"before_update_after_submit": "client_akivision.utils.supplier_purchase_consolidation.sync_purchase_order_sources",
		"on_submit": "client_akivision.utils.purchase_order_payment_flow.sync_purchase_order_flow",
	},
	"Supplier Scorecard": {
		"on_update": "client_akivision.utils.supplier_scorecard.update_supplier_rating",
	},
	"Supplier Scorecard Period": {
		"on_submit": "client_akivision.utils.supplier_scorecard.refresh_supplier_rating_from_period",
		"on_cancel": "client_akivision.utils.supplier_scorecard.refresh_supplier_rating_from_period",
	},
	"BOM": {
		"validate": ["client_akivision.utils.engineering_drawing.validate_bom_drawing", "client_akivision.utils.bom_version.validate_version"],
		"before_submit": "client_akivision.utils.bom_version.before_submit",
		"on_submit": "client_akivision.utils.bom_version.record_activation",
		"before_cancel": "client_akivision.utils.bom_version.before_cancel",
		"on_cancel": "client_akivision.utils.bom_version.on_cancel",
	},
	"Material Request": {
		"onload": "client_akivision.utils.material_request_sources.onload",
		"validate": [
			"client_akivision.utils.source_line_display.validate_source_lines",
			"client_akivision.utils.supplier_purchase_consolidation.sync_legacy_shortage_header",
			"client_akivision.utils.material_request_sources.capture_source_units",
			"client_akivision.utils.engineering_drawing.set_material_request_drawing_reference",
			"client_akivision.utils.misc_purchase.validate_misc_purchase_request",
		],
	},
	"Purchase Invoice": {
		"before_submit": "client_akivision.utils.purchase_order_payment_flow.validate_invoice_reconciliation",
		"on_update_after_submit": "client_akivision.utils.purchase_order_payment_flow.sync_purchase_order_flow",
		"on_submit": [
			"client_akivision.utils.misc_purchase.mark_request_completed_on_invoice_submit",
			"client_akivision.utils.purchase_order_payment_flow.sync_purchase_order_flow",
		],
		"on_update": "client_akivision.utils.misc_purchase.sync_misc_purchase_request_links",
		"on_cancel": [
			"client_akivision.utils.misc_purchase.reset_request_after_invoice_removed",
			"client_akivision.utils.purchase_order_payment_flow.sync_purchase_order_flow",
		],
		"on_trash": "client_akivision.utils.misc_purchase.reset_request_after_invoice_removed",
	},
	"Work Order": {
		"onload": "client_akivision.utils.customer_order_reference.load_numbers",
		"before_validate": [
			"client_akivision.utils.layered_manufacturing.initialize_direct_component_work_order",
			"client_akivision.utils.customer_order_reference.validate_selection",
		],
		"validate": [
			"client_akivision.utils.layered_manufacturing.validate_work_order",
			"client_akivision.utils.engineering_drawing.set_work_order_drawing_reference",
			"client_akivision.utils.work_order_labor.calculate_labor_cost",
			"client_akivision.utils.sales_order_production_cost.validate_work_order_loss",
		],
	},
	"Job Card": {
		"validate": "client_akivision.utils.sales_order_production_cost.validate_job_card_loss",
	},
	"Delivery Note": {
		"on_submit": "client_akivision.utils.sales_order_production_cost.refresh_from_delivery_note",
		"on_cancel": "client_akivision.utils.sales_order_production_cost.refresh_from_delivery_note",
	},
	"Project": {
		"before_insert": "client_akivision.utils.project_number.assign_project_number",
		"before_validate": "client_akivision.utils.project_permissions.validate_project_finance_access",
		"validate": [
			"client_akivision.utils.project_cost.validate_project_cost_details",
			"client_akivision.utils.project_development_application.validate_project_application",
			"client_akivision.utils.project_progress.validate_project_progress",
			"client_akivision.utils.project_files.validate_project_files",
		],
		"before_print": [
			"client_akivision.utils.project_permissions.filter_project_print_fields",
			"client_akivision.utils.project_progress_summary.filter_project_progress",
		],
		"on_update": [
			"client_akivision.utils.project_files.log_project_file_changes",
			"client_akivision.utils.project_permissions._sync_auto_members",
		],
	},
	"Sales Order": {
		"before_validate": [
			"client_akivision.utils.sales_order_fields.enforce_tax_inclusive_sales_pricing",
			"client_akivision.utils.sales_order_fields.sync_sales_order_period",
			"client_akivision.utils.sales_order_fields.set_source_amount_status",
			"client_akivision.utils.sales_order_fields.sync_customer_code",
			"client_akivision.utils.sales_order_fields.set_and_validate_sales_person",
		],
		"validate": "client_akivision.utils.sales_order_product_cost.validate_quote_snapshots",
		"on_update": [
			"client_akivision.utils.sales_order_fields.validate_sales_order_handoff",
			"client_akivision.utils.sales_order_product_cost.save_quote_snapshots",
		],
		"on_submit": "client_akivision.utils.sales_order_auto_fulfilment.enqueue_on_submit",
	},
	"Supplier": {
		"before_insert": "client_akivision.utils.supplier.use_imported_supplier_code_as_name",
		"after_insert": "client_akivision.utils.supplier_scorecard.create_supplier_scorecard",
	},
}

for _project_progress_doctype in (
	"Sales Order", "Purchase Order", "Material Request", "BOM", "Work Order",
	"Delivery Note", "Purchase Receipt", "Sales Invoice", "Purchase Invoice", "Stock Entry",
):
	_events = doc_events.setdefault(_project_progress_doctype, {})
	for _event_name, _progress_handler in (
		("validate", "client_akivision.utils.project_progress.validate_progress_selection"),
		("on_update", "client_akivision.utils.project_progress.sync_progress_selection"),
		("on_trash", "client_akivision.utils.project_progress.remove_progress_selection"),
	):
		_handler = _events.get(_event_name)
		if not _handler:
			_events[_event_name] = _progress_handler
		elif isinstance(_handler, list):
			_handler.append(_progress_handler)
		else:
			_events[_event_name] = [_handler, _progress_handler]
	for _event_name in ("on_submit", "on_cancel"):
		_handler = _events.get(_event_name)
		if not _handler:
			_events[_event_name] = "client_akivision.utils.project_progress.sync_progress_from_reference"
		elif isinstance(_handler, list):
			_handler.append("client_akivision.utils.project_progress.sync_progress_from_reference")
		else:
			_events[_event_name] = [_handler, "client_akivision.utils.project_progress.sync_progress_from_reference"]

# Scheduled Tasks
# New business-driven project mode observes downstream events without replacing
# any existing stock, accounting or legacy progress handlers.
for _business_dt in ("Purchase Order", "Work Order", "Sales Order", "Purchase Receipt", "Purchase Invoice", "Stock Entry", "Delivery Note", "Sales Invoice", "Quality Inspection", "Purchase Receiving Notice"):
	_business_events = doc_events.setdefault(_business_dt, {})
	for _business_event in ("on_update", "on_submit", "on_cancel", "on_update_after_submit", "on_trash"):
		_existing_business = _business_events.get(_business_event)
		_business_handler = "client_akivision.utils.project_progress_events.on_business_change"
		_business_events[_business_event] = ([*_existing_business, _business_handler] if isinstance(_existing_business, list) else [_existing_business, _business_handler] if _existing_business else _business_handler)
_project_update = doc_events["Project"].get("on_update")
doc_events["Project"]["on_update"] = ([_project_update] if isinstance(_project_update, str) else (_project_update or [])) + ["client_akivision.utils.project_progress_events.after_project_update"]

# Scheduled Tasks
# ---------------

scheduler_events = {
	"all": ["client_akivision.utils.fulfilment_queue.recover_pending"],
	"cron": {"*/10 * * * *": ["client_akivision.utils.project_business_progress.refresh_active_projects"]},
	# 每日自检：是否到达设置的评级周期（周/月/季），未到期立即返回。
	"daily": [
		"client_akivision.utils.supplier_rating.scheduled_update_supplier_ratings",
		"client_akivision.utils.temporary_customer.clear_retired_search_entries",
		"client_akivision.utils.project_progress.scheduled_recalculate_project_progress",
		"client_akivision.utils.auto_draft_origin.clear_expired_templates",
	],
	"daily_long": [
		"client_akivision.utils.inventory_impairment.scheduled_assess_items",
		"client_akivision.utils.purchase_order_payment_flow.backfill_purchase_order_flow_status",
	],
}

# scheduler_events = {
# 	"all": [
# 		"client_akivision.tasks.all"
# 	],
# 	"daily": [
# 		"client_akivision.tasks.daily"
# 	],
# 	"hourly": [
# 		"client_akivision.tasks.hourly"
# 	],
# 	"weekly": [
# 		"client_akivision.tasks.weekly"
# 	],
# 	"monthly": [
# 		"client_akivision.tasks.monthly"
# 	],
# }

# Testing
# -------

# before_tests = "client_akivision.install.before_tests"

# Extend DocType Class
# ------------------------------
#
# Specify custom mixins to extend the standard doctype controller.
# extend_doctype_class = {
# 	"Task": "client_akivision.custom.task.CustomTaskMixin"
# }
extend_doctype_class = {
	"User": ["client_akivision.utils.user_form.JobModuleUserMixin"],
	"Sales Order": [
		"client_akivision.utils.job_scope.SalesPriceMixin",
		"client_akivision.utils.supply_stock.SalesOrderSupplyLockMixin",
	],
	"Delivery Note": ["client_akivision.utils.job_scope.SalesPriceMixin"],
	"Recorder": ["client_akivision.overrides.virtual_pagination.PagedRecorderMixin"],
	"RQ Job": ["client_akivision.overrides.virtual_pagination.PagedRQJobMixin"],
	"Bulk Transaction Log": ["client_akivision.overrides.bulk_transaction_log.PagedBulkTransactionLogMixin"],
	"Purchase Order": ["client_akivision.utils.supply_buying.SupplyPurchaseOrderMixin"],
	"Work Order": [
		"client_akivision.utils.customer_order_reference.WorkOrderSalesLineMixin",
		"client_akivision.utils.supply_stock.SupplyDemandLockMixin",
		"client_akivision.utils.access_policy_output.WorkOrderAdditionalItemsMixin",
	],
	"Material Request": ["client_akivision.utils.supply_stock.SupplyDemandLockMixin"],
	"Job Card": ["client_akivision.utils.auto_draft_origin.JobCardDraftOriginMixin"],
	"Customer": ["client_akivision.overrides.customer.CustomerNumberingMixin"],
	"Data Import": ["client_akivision.client_akivision.api.data_import.AKIDataImportMixin"],
	"File": ["client_akivision.client_akivision.api.sales_import_history.SalesHistoryFileMixin"],
	"Page": ["client_akivision.utils.sales_order_entry.SalesOrderEntryPageMixin"],
	"Project": [
		"client_akivision.overrides.project.ProjectInvitationMixin",
		"client_akivision.overrides.project.ProjectProgressMixin",
	],
	"Timesheet": ["client_akivision.overrides.project.TimesheetProjectUpdateMixin"],
	"BOM": ["client_akivision.utils.bom.AkivisionBOMMixin"],
}

# Overriding Methods
# ------------------------------
#
override_whitelisted_methods = {
	"frappe.core.doctype.data_import.data_import.get_import_status": "client_akivision.client_akivision.api.data_import.get_import_status",
	"erpnext.stock.get_item_details.get_item_details": "client_akivision.api.sales_product_item_details.get_item_details",
	"erpnext.stock.get_item_details.get_valuation_rate": "client_akivision.api.sales_product_item_details.get_valuation_rate",
	"erpnext.stock.doctype.item.item.get_item_details": "client_akivision.api.sales_product_item_details.get_item_master_details",
	"erpnext.stock.utils.get_stock_balance": "client_akivision.api.sales_product_item_details.get_stock_balance",
	"erpnext.stock.get_item_details.get_bin_details": "client_akivision.api.sales_product_item_details.get_bin_details",
	"erpnext.stock.get_item_details.get_projected_qty": "client_akivision.api.sales_product_item_details.get_projected_qty",
	"erpnext.stock.get_item_details.apply_price_list": "client_akivision.api.sales_product_item_details.apply_price_list",
}
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "client_akivision.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
override_doctype_dashboards = {
	"Material Request": "client_akivision.utils.purchase_comparison.get_material_request_dashboard",
	"Purchase Comparison": "client_akivision.utils.purchase_comparison.get_purchase_comparison_dashboard",
	"Work Order": "client_akivision.utils.work_order_dashboard.get_work_order_dashboard",
}

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["client_akivision.utils.before_request"]
# after_request = ["client_akivision.utils.after_request"]

# Job Events
# ----------
# before_job = ["client_akivision.utils.before_job"]
# after_job = ["client_akivision.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"client_akivision.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []

# BOM costs have a separate read-only role; keep native calculation untouched.
before_request = ["client_akivision.utils.bom_cost_permissions.scope_operation_queries"]
after_request = ["client_akivision.utils.bom_cost_permissions.after_request"]
has_permission["Version"] = "client_akivision.utils.bom_cost_permissions.version_has_permission"
permission_query_conditions["Version"] = "client_akivision.utils.bom_cost_permissions.version_query"
_bom_events = doc_events.setdefault("BOM", {})
_bom_events["before_validate"] = "client_akivision.utils.bom_cost_permissions.preserve_cost_inputs"
_bom_events["before_print"] = "client_akivision.utils.bom_cost_permissions.before_print"
override_whitelisted_methods.update({
	"frappe.core.doctype.data_export.exporter.export_data": "client_akivision.utils.bom_cost_permissions.export_data",
	"frappe.core.doctype.data_import.data_import.download_template": "client_akivision.utils.bom_cost_permissions.download_template",
	"erpnext.manufacturing.doctype.bom.bom.get_bom_items": "client_akivision.utils.bom_cost_permissions.get_bom_items",
	"erpnext.manufacturing.doctype.bom.bom.get_bom_diff": "client_akivision.utils.bom_cost_permissions.get_bom_diff",
})

after_migrate.append("client_akivision.utils.bom_cost_permissions.ensure_schema")
after_migrate.append("client_akivision.utils.user_form.ensure_schema")
after_migrate.append("client_akivision.utils.project_progress_events.ensure_indexes")
after_install = [
	"client_akivision.utils.custom_field_schema.sync_standard_custom_fields",
	"client_akivision.utils.manufacture_quality_gate.ensure_schema",
	"client_akivision.utils.list_quick_entry.ensure_schema",
	"client_akivision.utils.manufacturing_dashboard_metrics.ensure_manufacturing_dashboard_cards",
	"client_akivision.utils.customer_order_reference.ensure_schema",
	"client_akivision.utils.user_form.ensure_schema",
	"client_akivision.utils.local_procurement.ensure_schema",
	"client_akivision.utils.selling_dashboard_metrics.ensure_selling_dashboard_cards",
	"client_akivision.utils.buying_dashboard_metrics.ensure_buying_dashboard_chart",
	"client_akivision.utils.order_numbering.sync_order_naming_series",
	"client_akivision.utils.other_forms_sidebar.sync_sales_receivables_label",
	"client_akivision.utils.project_progress_events.ensure_indexes",
]

# Procurement and stock helpers belong to this App, independent of MES.
for _doctype, _script in {
	"Material Request": "public/js/material_request_workflow.js",
	"Purchase Order": "public/js/purchase_order_pricing.js",
}.items():
	_scripts = doctype_js.get(_doctype, [])
	doctype_js[_doctype] = ([_scripts] if isinstance(_scripts, str) else list(_scripts)) + [_script]
_scripts = doctype_list_js.get("Material Request", [])
doctype_list_js["Material Request"] = ([_scripts] if isinstance(_scripts, str) else list(_scripts)) + ["public/js/material_request_workflow_list.js"]
app_include_css.append("/assets/client_akivision/css/purchase_order_pricing.css?v=20261130")
for _doctype, _event, _method in [
	("Material Request", "validate", "client_akivision.utils.material_request_workflow.validate_item_details"),
	("Purchase Order", "validate", "client_akivision.utils.purchase_order_pricing.validate_aggregate_item_pricing"),
	("Stock Entry", "on_submit", "client_akivision.utils.material_issue_status.update_material_request_transferred_qty"),
	("Stock Entry", "on_cancel", "client_akivision.utils.material_issue_status.update_material_request_transferred_qty"),
]:
	_events = doc_events.setdefault(_doctype, {})
	_methods = _events.get(_event, [])
	_events[_event] = ([_methods] if isinstance(_methods, str) else list(_methods)) + [_method]
after_migrate.append("client_akivision.utils.local_procurement.ensure_schema")

# Opt-in business responsibility policy; native role and User Permissions remain in force.
permission_query_conditions["*"] = "client_akivision.utils.access_policy.query_conditions"
inventory_quantity_query = "client_akivision.utils.inventory_read_scope.company_inventory_query"
has_permission["*"] = "client_akivision.utils.access_policy.has_permission"
for _event in ("before_insert", "validate", "before_submit", "before_cancel"):
	_events = doc_events.setdefault("*", {})
	_methods = _events.get(_event, [])
	_events[_event] = ([_methods] if isinstance(_methods, str) else list(_methods)) + ["client_akivision.utils.access_policy.validate"]
doc_events["*"].setdefault("before_validate", []).append("client_akivision.utils.access_policy.protect_cost_inputs")
before_request.append("client_akivision.utils.access_policy.before_request")
after_request.append("client_akivision.utils.access_policy_output.after_request")
after_request.append("client_akivision.utils.sample_loan_access.after_request")
after_request.append("client_akivision.utils.project_progress_summary.after_request")
after_migrate.append("client_akivision.utils.access_policy_setup.ensure_schema")
after_install.append("client_akivision.utils.access_policy_setup.ensure_schema")
for _event in ("before_print",):
	doc_events.setdefault("*", {}).setdefault(_event, []).append("client_akivision.utils.access_policy_output.before_print")
override_whitelisted_methods.update({
	"frappe.core.doctype.data_export.exporter.export_data": "client_akivision.utils.access_policy_output.export_data",
	"frappe.core.doctype.data_import.data_import.download_template": "client_akivision.utils.access_policy_output.download_template",
	"custom_filters.item_supplier_pricing.save_item_supplier_pricing_rule": "client_akivision.utils.access_policy_pricing.save_price",
	"custom_filters.item_supplier_pricing.get_item_supplier_pricing_overview": "client_akivision.utils.access_policy_pricing.overview",
	"custom_filters.item_supplier_pricing.get_pricing_dialog_context": "client_akivision.utils.access_policy_pricing.dialog_context",
})

auth_hooks = ["client_akivision.utils.access_policy.auth_guard"]
doctype_js["Item"].append("public/js/access_policy_item.js")

boot_session.append("client_akivision.utils.access_policy.boot_session")
boot_session.append("client_akivision.utils.customer_numbering.boot_session")

override_whitelisted_methods.update({
	"frappe.desk.desktop.get_desktop_page": "client_akivision.utils.inventory_navigation.get_desktop_page",
	"frappe.desk.reportview.get": "client_akivision.utils.subcontracting_view.get_list",
	"frappe.desk.reportview.get_count": "client_akivision.utils.subcontracting_view.get_count",
	"frappe.desk.query_report.export_query": "client_akivision.utils.access_policy_inventory.export_query",
	"erpnext.stock.utils.get_latest_stock_qty": "client_akivision.utils.access_policy_inventory.latest_stock_qty",
	"erpnext.stock.dashboard.item_dashboard.get_data": "client_akivision.utils.access_policy_inventory.stock_dashboard",
})

# Phased ERP rollout: additive schema and server-side association validation.
after_migrate.append("client_akivision.utils.erp_rollout.ensure_rollout_fields")
after_install.append("client_akivision.utils.erp_rollout.ensure_rollout_fields")
after_migrate.append("client_akivision.utils.stock_movement.backfill")
after_install.append("client_akivision.utils.stock_movement.backfill")
after_migrate.append("client_akivision.utils.customer_numbering.ensure_schema")
after_install.append("client_akivision.utils.customer_numbering.ensure_schema")
after_migrate.append("client_akivision.utils.temporary_customer.ensure_schema")
after_install.append("client_akivision.utils.temporary_customer.ensure_schema")
after_migrate.append("client_akivision.utils.sales_order_entry.ensure_schema")
after_install.append("client_akivision.utils.sales_order_entry.ensure_schema")
after_install.append("client_akivision.utils.order_ledger.install")
after_migrate.append("client_akivision.utils.order_ledger.install")
doctype_js["Project"].append("public/js/project_purchasing.js")
doc_events["Project"]["validate"].append("client_akivision.utils.project_purchasing.validate_links")

# Preserve existing handlers; quality holds apply to all native entry channels.
def _aki_add_event(doctype, event, handler):
	mapping = doc_events.setdefault(doctype, {})
	previous = mapping.get(event, [])
	mapping[event] = ([previous] if isinstance(previous, str) else list(previous)) + [handler]


for _dt in (
	"Sales Order", "Sales Invoice", "Delivery Note", "Work Order", "Stock Entry", "Quality Inspection",
	"Purchase Order", "Purchase Receipt", "Purchase Comparison", "Material Request", "Project",
):
	_aki_add_event(_dt, "onload", "client_akivision.utils.source_line_display.onload")

for _dt in ("Sales Order", "Delivery Note"):
	_aki_add_event(_dt, "validate", "client_akivision.utils.source_line_display.validate_source_lines")


for _dt in ("Delivery Note", "Sales Invoice"):
	_aki_add_event(_dt, "before_mapping", "client_akivision.utils.sales_order_fields.keep_target_pricing_policy")


for _dt in ("Customer", "Supplier"):
	_aki_add_event(_dt, "after_rename", "client_akivision.utils.order_ledger.rename_party")

for _dt in ("Sales Order", "Purchase Order"):
	for _event in ("on_trash", "before_rename", "after_rename", "after_insert"):
		_aki_add_event(_dt, _event, "client_akivision.utils.order_ledger.guard_order_identity")
	_aki_add_event(_dt, "autoname", "client_akivision.utils.order_numbering.assign_order_name")
	_aki_add_event(_dt, "before_validate", "client_akivision.utils.order_numbering.observe_explicit_order_name")
	_aki_add_event(_dt, "on_trash", "client_akivision.utils.order_numbering.use_issued_prefix_for_delete")
	_aki_add_event(_dt, "after_delete", "client_akivision.utils.order_numbering.restore_deleted_order_template")

after_install.append("client_akivision.patches.enable_manual_order_reminders.execute")
after_install.append("client_akivision.utils.finance_auto_draft_settings.ensure_schema")
after_migrate.append("client_akivision.utils.finance_auto_draft_settings.ensure_schema")
after_install.append("client_akivision.utils.auto_draft_origin.ensure_schema")
after_migrate.append("client_akivision.utils.auto_draft_origin.ensure_schema")
after_app_install = "client_akivision.utils.finance_auto_draft_settings.after_app_install"
setup_wizard_complete = "client_akivision.utils.finance_auto_draft_settings.initialize_on_setup"
for _event in ("validate", "before_update_after_submit", "before_cancel"):
	_aki_add_event("Stock Entry", _event, "client_akivision.utils.stock_movement.set_classification")
_aki_add_event("Sales Order", "before_validate", "client_akivision.utils.auto_draft_read.stamp_sales_order")
for _dt in _unread_draft_sources:
	for _event in ("on_update", "on_cancel", "on_discard", "on_trash"):
		_aki_add_event(_dt, _event, "client_akivision.utils.auto_draft_read.draft_changed")
for _dt in _unread_revision_doctypes:
	_aki_add_event(_dt, "before_validate", "client_akivision.utils.auto_draft_origin.retain_generated_draft_revision")
for _dt in _unread_draft_template_origins:
	_aki_add_event(_dt, "before_insert", "client_akivision.utils.auto_draft_origin.lock_generated_draft_template")

override_whitelisted_methods.update({
	"frappe.desk.form.save.savedocs": "client_akivision.utils.submit_retry.savedocs",
	"frappe.client.submit": "client_akivision.utils.submit_retry.submit",
	"erpnext.manufacturing.doctype.work_order.work_order.make_stock_entry":
		"client_akivision.utils.auto_draft_origin.make_work_order_stock_entry",
	"erpnext.manufacturing.doctype.work_order.work_order.stop_unstop":
		"client_akivision.utils.quality_work_orders.stop_unstop",
	"erpnext.manufacturing.doctype.work_order.work_order.close_work_order":
		"client_akivision.utils.quality_work_orders.close_work_order",
	"erpnext.manufacturing.doctype.work_order.work_order.make_stock_reservation_entries":
		"client_akivision.utils.quality_work_orders.make_stock_reservation_entries",
	"erpnext.manufacturing.doctype.work_order.work_order.cancel_stock_reservation_entries":
		"client_akivision.utils.quality_work_orders.cancel_stock_reservation_entries",
	"erpnext.buying.doctype.purchase_order.purchase_order.make_purchase_receipt":
		"client_akivision.utils.auto_draft_origin.make_purchase_receipt",
	"erpnext.stock.doctype.pick_list.pick_list.create_stock_entry":
		"client_akivision.utils.auto_draft_origin.make_pick_list_stock_entry",
	"erpnext.manufacturing.doctype.job_card.job_card.make_stock_entry":
		"client_akivision.utils.auto_draft_origin.make_job_card_stock_entry",
	"erpnext.controllers.stock_controller.make_quality_inspections":
		"client_akivision.utils.auto_draft_origin.make_quality_inspections",
	"erpnext.stock.doctype.quality_inspection.quality_inspection.make_quality_inspection":
		"client_akivision.utils.auto_draft_origin.make_bom_quality_inspection",
})

for _dt in ("Purchase Receipt", "Stock Entry"):
	_aki_add_event(_dt, "before_validate", "client_akivision.utils.quality_release.prepare_receipt")
	_aki_add_event(_dt, "validate", "client_akivision.utils.quality_release.validate_receipt")
	_aki_add_event(_dt, "before_cancel", "client_akivision.utils.quality_release.before_cancel")
for _dt in ("Stock Entry", "Delivery Note", "Sales Invoice", "Stock Reservation Entry", "Purchase Invoice"):
	_aki_add_event(_dt, "validate", "client_akivision.utils.quality_release.validate_transfer")
	_aki_add_event(_dt, "before_submit", "client_akivision.utils.quality_release.validate_transfer")
_aki_add_event("Quality Inspection", "validate", "client_akivision.utils.quality_release.validate_inspection")
_aki_add_event("Quality Inspection", "validate", "client_akivision.utils.quality_work_orders.validate_receipt_reference")
_aki_add_event("Quality Inspection", "onload", "client_akivision.utils.quality_work_orders.onload")
_aki_add_event("Quality Inspection", "before_cancel", "client_akivision.utils.quality_release.before_cancel")
_aki_add_event("Work Order", "before_submit", "client_akivision.utils.quality_release.validate_work_order_sources")
override_doctype_class["Stock Entry"] = "client_akivision.overrides.stock_entry.QuarantineStockEntry"

for _event in ("before_submit", "before_cancel"):
	_aki_add_event("Stock Entry", _event, "client_akivision.utils.sample_custody.protect_stock_entry")
for _dt in ("Stock Entry", "Stock Reconciliation", "Delivery Note", "Sales Invoice", "Purchase Receipt",
	"Purchase Invoice", "Subcontracting Receipt", "Asset Capitalization"):
	for _event in ("on_submit", "on_cancel"):
		_aki_add_event(_dt, _event, "client_akivision.utils.sample_custody.check_posted_stock")
_aki_add_event("Company", "validate", "client_akivision.utils.sample_loan_settings.validate_company")
_aki_add_event("Company", "on_update", "client_akivision.utils.sample_loan_settings.sync_company_storage")
_aki_add_event("Warehouse", "validate", "client_akivision.utils.sample_loan_settings.validate_warehouse")
_aki_add_event("Company", "before_validate", "client_akivision.utils.fulfilment_settings.apply_company_defaults")
_aki_add_event("Company", "validate", "client_akivision.utils.automatic_delivery.validate_company")
_aki_add_event("Selling Settings", "validate", "client_akivision.utils.customer_numbering.validate_settings")
_aki_add_event("Customer", "before_naming", "client_akivision.utils.customer_numbering.prepare_customer_name")
_aki_add_event("Customer", "validate", "client_akivision.utils.customer_numbering.validate_customer_number")
_aki_add_event("Sales Order", "before_submit", "client_akivision.utils.automatic_delivery.validate_order")
_aki_add_event("Delivery Note", "before_submit", "client_akivision.utils.delivery_note_number.assign_delivery_number")
_aki_add_event("Delivery Note", "before_print", "client_akivision.utils.delivery_note_number.before_print")
after_install.append("client_akivision.utils.delivery_note_number.sync_print_formats")
after_migrate.append("client_akivision.utils.delivery_note_number.sync_print_formats")
_aki_add_event("Delivery Note", "on_cancel", "client_akivision.utils.automatic_delivery.delivery_cancelled")
_sales_warehouse = "client_akivision.utils.sales_warehouse"
defer_sales_warehouse = [_sales_warehouse + ".defer_warehouse"]
extend_doctype_class["Sales Order"].append(_sales_warehouse + ".SalesOrderWarehouseMixin")
extend_doctype_class["Delivery Note"].append(_sales_warehouse + ".DeliveryWarehouseMixin")
_aki_add_event("Sales Order", "before_validate", _sales_warehouse + ".before_validate_order")
_aki_add_event("Sales Order", "validate", _sales_warehouse + ".protect_order")
_aki_add_event("Sales Order", "before_update_items", _sales_warehouse + ".lock_item_update")
_aki_add_event("Sales Order", "before_update_after_submit", _sales_warehouse + ".update_order")
_aki_add_event("Sales Order", "on_update_after_submit", _sales_warehouse + ".refresh_pending_draft")
_aki_add_event("Sales Order", "before_submit", _sales_warehouse + ".stamp_order")
_aki_add_event("Delivery Note", "before_validate", _sales_warehouse + ".before_validate_delivery")
_aki_add_event("Delivery Note", "validate", _sales_warehouse + ".validate_draft")
_aki_add_event("Delivery Note", "onload", _sales_warehouse + ".onload")
app_include_js.append("/assets/client_akivision/js/sales_warehouse.js?v=2026122901")
for _dt in ("Delivery Note", "Sales Invoice", "Stock Reservation Entry", "Pick List", "Work Order", "Material Request"):
	for _event in ("validate", "before_submit"):
		_aki_add_event(_dt, _event, _sales_warehouse + ".guard_fulfilment")
for _dt in ("Stock Entry", "Purchase Receipt", "Stock Reconciliation"):
	_aki_add_event(_dt, "on_submit", "client_akivision.utils.automatic_delivery.stock_changed")
for _dt in ("Purchase Receipt", "Stock Entry", "Quality Inspection", "Delivery Note", "Sales Order"):
	_previous_js = doctype_js.get(_dt, [])
	doctype_js[_dt] = ([_previous_js] if isinstance(_previous_js, str) else list(_previous_js)) + ["public/js/erp_rollout.js"]

for _dt in ("Project", "Sales Order"):
	_aki_add_event(_dt, "validate", "client_akivision.utils.rollout_selling.validate_project_order")
for _dt in ("Sales Order", "Delivery Note"):
	_aki_add_event(_dt, "validate", "client_akivision.utils.rollout_selling.protect_states")
	_aki_add_event(_dt, "before_update_after_submit", "client_akivision.utils.rollout_selling.protect_states")
_aki_add_event("Warehouse", "validate", "client_akivision.utils.quality_release.validate_warehouse")
_aki_add_event("Purchase Receipt", "before_submit", "client_akivision.utils.quality_release.guard_return")
_aki_add_event("Delivery Note", "on_submit", "client_akivision.utils.automatic_delivery.pause_on_return")
_aki_add_event("Sales Order", "on_update_after_submit", "client_akivision.utils.automatic_delivery.order_status_changed")
_aki_add_event("Sales Order", "on_change", "client_akivision.utils.automatic_delivery.order_status_changed")
_aki_add_event("Sales Order", "on_cancel", "client_akivision.utils.automatic_delivery.order_status_changed")

_aki_add_event("Purchase Receipt", "validate", "client_akivision.utils.quality_release.validate_notice_receipt")
_aki_add_event("Purchase Receipt", "before_submit", "client_akivision.utils.quality_release.validate_notice_receipt")
for _dt in ("Purchase Order", "Purchase Receiving Notice"):
	_previous_js = doctype_js.get(_dt, [])
	doctype_js[_dt] = ([_previous_js] if isinstance(_previous_js, str) else list(_previous_js)) + ["public/js/erp_rollout.js"]

_purchase_receiving = "client_akivision.utils.purchase_receiving_automation"
has_permission["Purchase Receipt"] = _purchase_receiving + ".receipt_permission"
after_install.append(_purchase_receiving + ".ensure_schema")
after_migrate.append(_purchase_receiving + ".ensure_schema")
_aki_add_event("Company", "validate", _purchase_receiving + ".validate_company")
_aki_add_event("Purchase Order", "before_validate", _purchase_receiving + ".set_receiving_route")
_aki_add_event("Purchase Order", "on_change", _purchase_receiving + ".refresh_order_drafts")
_aki_add_event("Purchase Order", "on_update_after_submit", _purchase_receiving + ".queue_order_refresh")
_aki_add_event("Purchase Receipt", "on_cancel", _purchase_receiving + ".queue_order_refresh")
_aki_add_event("Purchase Receipt", "before_submit", _purchase_receiving + ".validate_receipt_batch")
_aki_add_event("Stock Entry", "on_submit", _purchase_receiving + ".enqueue_remaining_release")
for _dt in ("Purchase Order", "Purchase Receiving Notice", "Purchase Receipt", "Quality Inspection", "Stock Entry"):
	_aki_add_event(_dt, "on_submit", _purchase_receiving + ".enqueue_next")
	_aki_add_event(_dt, "on_cancel", _purchase_receiving + ".invalidate_downstream_drafts")
	_previous_js = doctype_js.get(_dt, [])
	doctype_js[_dt] = ([_previous_js] if isinstance(_previous_js, str) else list(_previous_js)) + [
		"public/js/purchase_receiving_drafts.js"
	]
after_install.extend([
	"client_akivision.utils.inspection_defects.ensure_schema",
	"client_akivision.utils.quality_inspection_layout.ensure_layout",
	"client_akivision.utils.quality_sidebar.sync_quality_sidebar_entries",
])
_aki_add_event("Quality Inspection", "before_validate", "client_akivision.utils.inspection_defects.prepare")
for _dt in ("Purchase Receiving Notice", "Purchase Receipt", "Quality Inspection", "Stock Entry"):
	_aki_add_event(_dt, "before_validate", _purchase_receiving + ".validate_confirmation")

_aki_add_event("Purchase Receipt", "before_validate", "client_akivision.utils.access_policy.preserve_receipt_prices")
_aki_add_event("Stock Settings", "validate", "client_akivision.utils.access_policy.validate_stock_settings")
for _dt, _event in (("Work Order", "on_update"), ("Work Order", "on_update_after_submit"),
	("Work Order", "on_cancel"), ("Stock Entry", "on_submit"), ("Stock Entry", "on_cancel")):
	_aki_add_event(_dt, _event, "client_akivision.utils.automatic_delivery.sync_production_task")

after_install.append("client_akivision.utils.supply_setup.ensure_schema")
after_install.append("client_akivision.utils.sample_loan_settings.ensure_schema")
after_install.append("client_akivision.patches.v0_0_1.stabilize_sample_unit_identity.ensure_unique_index")
after_migrate.append("client_akivision.utils.supply_setup.ensure_schema")
scheduler_events["daily"].append("client_akivision.utils.supply_events.refresh_due_supply")
scheduler_events["daily"].append("client_akivision.utils.supply_events.refresh_due_work_orders")
_aki_add_event("Company", "validate", "client_akivision.utils.supply_setup.validate_company")
_aki_add_event("Sales Order", "before_submit", "client_akivision.utils.supply_setup.stamp_order")
_aki_add_event("Work Order", "before_submit", "client_akivision.utils.supply_setup.stamp_supply_date")
for _dt in ("Sales Order", "Work Order"):
	_aki_add_event(_dt, "before_validate", "client_akivision.utils.supply_setup.protect_supply_date")
for _event in ("on_submit", "on_update_after_submit", "on_change", "on_cancel"):
	_aki_add_event("Work Order", _event, "client_akivision.utils.supply_work_orders.changed")
for _dt in ("Work Order", "Material Request"):
	_aki_add_event(_dt, "before_validate", "client_akivision.utils.supply_setup.protect_source")
for _dt, _events in {
	"Sales Order": ("on_change", "on_cancel"),
	"Work Order": ("on_change", "on_trash"),
	"Material Request": ("on_change", "on_trash"),
	"Purchase Order": ("on_change", "on_trash"),
	"Delivery Note": ("on_submit", "on_cancel"),
	"Stock Entry": ("on_submit", "on_cancel"),
	"Stock Reconciliation": ("on_submit", "on_cancel"),
	"Purchase Receipt": ("on_submit", "on_cancel"),
	"Quality Inspection": ("on_submit", "on_cancel"),
}.items():
	for _event in _events:
		_aki_add_event(_dt, _event, "client_akivision.utils.supply_events.changed")
for _dt in ("Material Request", "Purchase Comparison"):
	_aki_add_event(_dt, "on_update", "client_akivision.utils.supply_buying.queue_purchase")
_aki_add_event("Material Request", "on_update_after_submit", "client_akivision.utils.supply_buying.queue_purchase")
for _dt in ("BOM", "Item", "Item Price", "Supplier Quotation", "Item Supplier Pricing Rule"):
	for _event in ("on_update", "on_cancel"):
		_aki_add_event(_dt, _event, "client_akivision.utils.supply_events.master_changed")
_aki_add_event("BOM", "on_update_after_submit", "client_akivision.utils.supply_events.master_changed")
_aki_add_event("Purchase Order", "validate", "client_akivision.utils.supply_buying.validate_order")
for _dt in ("Work Order", "Material Request"):
	_aki_add_event(_dt, "before_submit", "client_akivision.utils.supply_events.validate_source")
for _dt in ("Sales Order", "Work Order", "Material Request"):
	_aki_add_event(_dt, "onload", "client_akivision.utils.supply_view.show_plan_on_form")
	_scripts = doctype_js.get(_dt, [])
	doctype_js[_dt] = ([_scripts] if isinstance(_scripts, str) else list(_scripts)) + ["public/js/sales_supply_plan.js"]

_production_drafts = "client_akivision.utils.production_drafts"
after_install.append(_production_drafts + ".ensure_schema")
after_migrate.append(_production_drafts + ".ensure_schema")
_aki_add_event("Company", "validate", _production_drafts + ".validate_company")
_aki_add_event("Work Order", "before_validate", _production_drafts + ".protect_issue")
_aki_add_event("Stock Entry", "before_validate", _production_drafts + ".validate_entry")
for _dt, _event in (("Work Order", "on_submit"), ("Stock Entry", "on_submit"), ("Stock Entry", "on_cancel")):
	_aki_add_event(_dt, _event, _production_drafts + ".changed")

for _dt in ("Sales Order", "Work Order", "Material Request", "Purchase Order", "Purchase Receiving Notice",
	"Purchase Receipt", "Quality Inspection", "Stock Entry", "Delivery Note"):
	if _dt not in ("Material Request", "Delivery Note"):
		_aki_add_event(_dt, "onload", "client_akivision.utils.fulfilment_tasks.onload")
	if _dt == "Purchase Receiving Notice":
		continue
	_scripts = doctype_list_js.get(_dt, [])
	doctype_list_js[_dt] = ([_scripts] if isinstance(_scripts, str) else list(_scripts)) + ["public/js/fulfilment_list.js"]
	if _dt in ("Sales Order", "Work Order", "Material Request"):
		doctype_js[_dt].append("public/js/purchase_receiving_drafts.js")

# Destination selection is deferred only for AKI purchasing, never for stock posting.
defer_purchase_warehouse = ["client_akivision.utils.purchase_destination.deferred"]
after_install.append("client_akivision.utils.purchase_destination.ensure_schema")
after_migrate.append("client_akivision.utils.purchase_destination.ensure_schema")
_aki_add_event("Material Request", "before_validate", "client_akivision.utils.purchase_destination.prepare_request")
for _dt in ("Material Request", "Request for Quotation", "Supplier Quotation", "Purchase Comparison", "Purchase Order"):
	for _event in ("after_mapping", "before_validate"):
		_aki_add_event(_dt, _event, "client_akivision.utils.purchase_destination.clear_warehouse_defaults")
for _dt in ("Material Request", "Request for Quotation", "Supplier Quotation", "Purchase Comparison",
	"Purchase Order", "Purchase Receiving Notice"):
	_scripts = doctype_js.get(_dt, [])
	doctype_js[_dt] = ([_scripts] if isinstance(_scripts, str) else list(_scripts)) + ["public/js/purchase_destination.js"]

_supply_transfer = "client_akivision.utils.supply_transfer"
for _dt in ("Stock Entry", "Purchase Receipt"):
	_aki_add_event(_dt, "onload", _supply_transfer + ".onload")
	_aki_add_event(_dt, "on_submit", _supply_transfer + ".record_putaway")
	_aki_add_event(_dt, "on_cancel", _supply_transfer + ".apply_move")
for _event in ("validate", "before_submit"):
	_aki_add_event("Stock Entry", _event, _supply_transfer + ".validate_move")
_aki_add_event("Stock Entry", "on_submit", _supply_transfer + ".apply_move")

doctype_js["Work Order"].append("public/js/material_watch.js")
_aki_add_event("Work Order", "on_trash", "client_akivision.utils.material_watch.remove_work_order_watches")
for _dt in ("Stock Entry", "Purchase Receipt", "Stock Reconciliation"):
	_aki_add_event(_dt, "on_submit", "client_akivision.utils.material_watch.stock_changed")
scheduler_events["cron"].setdefault("*/10 * * * *", []).append("client_akivision.utils.material_watch.check_arrivals")

after_install.append("client_akivision.utils.customer_documents.ensure_schema")
after_migrate.append("client_akivision.utils.customer_documents.ensure_schema")
after_install.append("client_akivision.utils.purchase_order_print.ensure_schema")
after_migrate.append("client_akivision.utils.purchase_order_print.ensure_schema")
jinja = {"methods": ["client_akivision.utils.purchase_order_print.get_purchase_order_print_data"]}
doctype_js["Purchase Order"].append("public/js/purchase_order_print.js")
_aki_add_event("Purchase Order", "onload", "client_akivision.utils.purchase_order_print.onload")
_bom_fifo = "client_akivision.utils.bom_fifo_costs"
after_install += [_bom_fifo + ".ensure_schema", "client_akivision.utils.bom_cost_permissions.ensure_schema"]
after_migrate.insert(after_migrate.index("client_akivision.utils.bom_cost_permissions.ensure_schema"), _bom_fifo + ".ensure_schema")
_aki_add_event("Company", "validate", _bom_fifo + ".company_validate")
_aki_add_event("BOM", "before_validate", _bom_fifo + ".protect_audit_fields")
_aki_add_event("BOM", "onload", _bom_fifo + ".onload")
for _dt in ("Purchase Receipt", "Purchase Invoice", "Stock Entry", "Stock Reconciliation", "Delivery Note"):
	for _event in ("on_submit", "on_cancel"):
		_aki_add_event(_dt, _event, _bom_fifo + ".schedule")
for _dt in ("Purchase Order", "BOM"):
	for _event in ("on_submit", "on_update_after_submit", "on_cancel"):
		_aki_add_event(_dt, _event, _bom_fifo + ".schedule")
scheduler_events["daily"].append(_bom_fifo + ".nightly_refresh")
for _dt in ("BOM", "Company"):
	_script = doctype_js.get(_dt) or []
	doctype_js[_dt] = ([_script] if isinstance(_script, str) else _script) + ["public/js/bom_fifo_costs.js"]
_aki_add_event("Customer", "validate", "client_akivision.utils.customer_documents.validate_format")
_aki_add_event("Delivery Note", "onload", "client_akivision.utils.customer_documents.onload")
_aki_add_event("Delivery Note", "before_print", "client_akivision.utils.customer_documents.before_print")
for _dt in ("Sales Order", "Delivery Note", "Quality Inspection"):
	doctype_js[_dt].append("public/js/customer_documents.js")

# Item Price is global. Use company-bound buying rules on multi-company sites.
company_scoped_supplier_prices = True

# Temporary rollout guard. No role, field permission or document share changes.
app_include_js.append("/assets/client_akivision/js/amount_protection.js?v=2026123103")
app_include_js.append("/assets/client_akivision/js/protected_desk.js?v=2026122204")
auth_hooks.append("client_akivision.utils.amount_guard.authorize")
after_request.insert(0, "client_akivision.utils.amount_guard.after_request")
after_request.insert(0, "client_akivision.utils.submit_retry.cleanup_request")
extend_bootinfo.append("client_akivision.utils.amount_protection.boot")
for _dt in ("AKI Temporary Amount Protection", "AKI Amount Grant", "AKI Price Review"):
	has_permission[_dt] = "client_akivision.utils.amount_protection.settings_permission"
	permission_query_conditions[_dt] = "client_akivision.utils.amount_protection.settings_condition"
_aki_add_event("*", "onload", "client_akivision.utils.amount_fields.remember_form_access")
for _event in ("before_validate", "before_update_after_submit", "before_cancel"):
	_aki_add_event("*", _event, "client_akivision.utils.amount_fields.protect_inputs")
for _dt in ("Purchase Order", "Supplier Quotation"):
	extend_doctype_class.setdefault(_dt, []).append("client_akivision.utils.purchase_order_pricing.EnteredPriceMixin")
_aki_add_event("*", "before_validate", "client_akivision.utils.purchase_order_pricing.prepare_manual_prices")
for _dt in ("Sales Order", "Purchase Order"):
	for _event, _handler in (
		("after_insert", "register_new"), ("on_trash", "remove_pending"), ("before_rename", "prevent_rename"),
		("validate", "freeze_company"), ("onload", "onload"), ("before_submit", "before_submit"),
	):
		_aki_add_event(_dt, _event, "client_akivision.utils.amount_review." + _handler)
extend_doctype_class.setdefault("Email Queue", []).append("client_akivision.utils.amount_output.AmountEmailQueueMixin")
extend_doctype_class["User"].append("client_akivision.utils.amount_output.AmountLoginMailMixin")
_aki_add_event("*", "before_print", "client_akivision.utils.amount_output.before_print")
