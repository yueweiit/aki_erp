"""The same category map controls Desk metadata, returned data and untrusted writes."""

import re

import frappe
from frappe import _
from frappe.utils import cint
from frappe.utils.caching import request_cache

from client_akivision.utils import amount_protection as policy
from client_akivision.utils import purchase_price_entry as entry

FORM_ACCESS_VERSION = "aki_form_access_version"

SALES = {"Sales Order", "Quotation", "Delivery Note", "Sales Invoice", "Blanket Order", "Opportunity"}
BUYING = {
	"Purchase Order",
	"Purchase Receipt",
	"Supplier Quotation",
	"Purchase Invoice",
	"Request for Quotation",
	"Purchase Receiving Notice",
	"Material Request",
}
FINANCE = {
	"Payment Entry",
	"Journal Entry",
	"Sales Invoice",
	"Purchase Invoice",
	"GL Entry",
	"Payment Ledger Entry",
}
OPERATIONS = {
	"Stock Entry",
	"Stock Reconciliation",
	"Bin",
	"Stock Ledger Entry",
	"BOM",
	"Work Order",
	"Job Card",
	"Production Plan",
	"Item",
	"Project",
	"Timesheet",
	"Task",
	"Routing",
	"Workstation",
}
# Unstructured content and snapshots can embed a previously formatted price.
PRIVATE = {
	"versions",
	"_comments",
	"communications",
	"attachments",
	"_liked_by",
	"_assign",
	"_user_tags",
	"comments",
	"dashboard_info",
	"additional_info",
	"activity_log",
	"_link_titles",
	"_server_messages",
	"_debug_messages",
	"exc",
	"exception",
	"traceback",
	"sql",
	"_error_message",
	"_warnings",
	"_docs",
	"_comment_count",
}
# Only queue metadata is needed for the pre-exit audit. The MIME body, headers,
# recipients and error trace can all contain prices or authentication links.
QUEUE_METADATA = {
	"doctype",
	"name",
	"status",
	"sender",
	"owner",
	"reference_doctype",
	"reference_name",
	"send_after",
	"creation",
	"modified",
	"modified_by",
	"retry",
	"priority",
	"docstatus",
	"idx",
}


def private_field(parent, key):
	return key in PRIVATE or (parent == "Email Queue" and key not in QUEUE_METADATA)


INPUT_FLAGS = {
	"custom_aki_manual_price",
	"is_free_item",
	"allow_zero_valuation_rate",
	"set_basic_rate_manually",
	"ignore_pricing_rule",
	"set_warehouse_rate",
	"use_transaction_date_exchange_rate",
	"pricing_rules",
	"apply_discount_on",
}
FINANCIAL_TABLES = {
	"taxes",
	"payment_schedule",
	"advances",
	"pricing_rules",
	"additional_costs",
	"deductions",
	"credit_limits",
	"packed_item_prices",
}
VALUE = re.compile(
	r"(?:^|_)(?:rate|rates|price|prices|pricing|amount|amounts|amt|total|value|cost|costs|"
	r"valuation|costing|sales_target|margin|profit|revenue|discount|commission|balance|outstanding|"
	r"credit_limit|debit|credit|expense|budget|salary|tax|paid|unpaid|in_words|payment|income|turnover|"
	r"refunded|advance|royalty|billing_amount|rounded_total|write_off|rounding_adjustment|"
	r"grand_total|base_total|balance_sheet|charges)(?:_|$)"
)
NON_MONEY = {
	"attribute_value",
	"price_list_name",
	"default_price_list",
	"valuation_method",
	"payment_terms",
	"mode_of_payment",
	"for_value",
	"custom_credit_days",
	"custom_review_total_orders",
	"cost_center_number",
	"company_tax_id",
	"custom_excel_agreed_payment_date",
	"custom_excel_payment_days",
	"parent_cost_center",
	"custom_live_stock_total_in_qty",
	"custom_live_stock_total_out_qty",
	"custom_review_on_time_rate",
	"update_consumed_material_cost_in_project",
	"aki_price_review",
	"company_total_stock",
	"custom_is_high_tech_revenue",
	"custom_enable_production_cost",
	"total_qty",
	"total_stock_qty",
	"total_net_weight",
	"total_weight",
	"total_time_in_mins",
	"total_hours",
	"total_operating_time",
	"total_completed_qty",
	"total_rejected_qty",
	"total_accepted_qty",
	"total_no_of_boxes",
	"total_box",
	"total_packages",
	"total_weightage",
	"total_count",
	"total_items",
	"cost_center",
	"is_cost_center",
	"project",
	"company",
	"doctype",
	"name",
	"currency",
	"tax_id",
	"charge_type",
	"price_list_currency",
	"payment_terms_template",
	"payment_term",
	"tax_category",
	"taxes_and_charges",
	"selling_price_list",
	"buying_price_list",
	"price_list",
	"taxes_and_charges_added_deducted",
	"stock_uom",
	"uom",
	"qty",
	"status",
	"payment_status",
	"per_billed",
	"per_delivered",
	"per_received",
	"quantity",
	"stock_qty",
	"actual_qty",
	"item_group",
	"weight_per_unit",
	"expense_account",
	"income_account",
	"item_tax_template",
	"tax_withholding_category",
	"tax_withholding_group",
	"cost_center_name",
}
STRUCTURAL = {"Tab Break", "Column Break", "Section Break", "HTML", "Button", "Heading", "Fold"}


def category(parent):
	if parent in policy.ORDERS:
		return policy.ORDERS[parent]
	if parent in FINANCE:
		return "finance"
	if parent in SALES:
		return "sales"
	if parent in BUYING:
		return "purchase"
	if parent in OPERATIONS:
		return "cost"
	return "finance"


def classify(parent, field, fieldtype=None):
	if not isinstance(field, str) or fieldtype in STRUCTURAL:
		return ()
	k = field.lower()
	# ERPNext generates these snapshots and descriptions from monetary values.
	# They are strings, including JSON and formatted currency embedded in prose.
	if k == "stock_queue":
		return ("cost",)
	if k == "sales_monthly_history":
		return ("sales", "finance")
	if k in {"remark", "remarks"} and (not parent or parent in FINANCE):
		return ("finance",)
	if fieldtype != "Currency" and parent in {"Quality Inspection", "Quality Inspection Template", "Item"}:
		if k in {"reading_value", "value"}:
			return ()
	if fieldtype != "Currency" and (
		k in NON_MONEY
		or (
			k.startswith("total_")
			and k.endswith(("_qty", "_count", "_hours", "_weight", "_time", "_minutes"))
		)
	):
		return ()
	if k in {"custom_order_loss_rate", "custom_scrap_recovery", "custom_manufacturing_overhead"}:
		return ("cost",)
	if k == "custom_recognized_revenue":
		return ("finance",)
	if parent == "Project" and k == "total_sales_amount":
		return ("sales", "cost")
	if "profit" in k or "gross_margin" in k:
		return ("profit",)
	if k in {"last_purchase_rate", "purchase_rate", "buying_rate", "purchase_price", "supplier_price"}:
		return ("purchase",)
	if k in {
		"selling_rate",
		"selling_price",
		"sales_amount",
		"total_sales_amount",
		"sales_price",
		"standard_rate",
	}:
		return ("sales",)
	if parent == "Project" and "sales" in k and "amount" in k:
		return ("sales",)
	if parent == "Project" and "purchase" in k and ("amount" in k or "cost" in k):
		return ("purchase", "cost")
	if any(
		t in k
		for t in (
			"valuation",
			"stock_value",
			"costing",
			"basic_rate",
			"basic_amount",
			"operating_cost",
			"cost_per",
			"incoming_rate",
			"outgoing_rate",
			"landed_cost",
			"moving_average_rate",
		)
	) or re.search(r"(^|_)cost(_|$)", k):
		return ("cost",)
	if any(
		t in k
		for t in (
			"outstanding",
			"unpaid",
			"credit_limit",
			"paid_amount",
			"advance_paid",
			"settled_amount",
			"billed_amt",
			"receivable",
			"payable",
			"balance",
			"salary",
			"payment_amount",
		)
	):
		return ("finance",)
	if fieldtype == "Currency" or k in INPUT_FLAGS or k in FINANCIAL_TABLES or VALUE.search(k):
		return (category(parent),)
	return ()


@request_cache
def fields(doctype, parent):
	from client_akivision.utils.access_policy_setup import protected_fields

	meta = frappe.get_meta(doctype)
	values = {}
	for df in meta.fields:
		required = classify(parent, df.fieldname, df.fieldtype)
		if required:
			values[df.fieldname] = required
	if doctype in {"Sales Order", "Project", "Item Supplier"}:
		for k in protected_fields(doctype):
			if k not in NON_MONEY and meta.get_field(k).fieldtype not in STRUCTURAL:
				if doctype == "Sales Order" and values.get(k) == ("sales",):
					values[k] = ("cost",)
				else:
					values.setdefault(k, ("cost",))
	return values


def permitted(company, parent, dt, key, required, *, allow_entry=True):
	return policy.allowed(company, *required) or (
		allow_entry and required == ("purchase",)
		and entry.entry_field(parent, dt, key)
		and company in entry.companies(parent)
	)


def field_map(dt):
	"""Supply the exact same rules as the HTTP response filter to the Desk."""
	return {
		child: {
			key: ("purchase_entry",) if required == ("purchase",) and entry.entry_field(dt, child, key) else required
			for key, required in fields(child, dt).items()
		}
		for child in {dt, *(df.options for df in frappe.get_meta(dt).get_table_fields())}
	}


def scrub(value, parent=None, company=None, dt=None, *, typed=False):
	"""Only a trusted document header can supply the company. Child rows inherit it."""
	if isinstance(value, list):
		return [scrub(v, parent, company, dt, typed=typed) for v in value]
	if not isinstance(value, dict):
		return value
	dt = dt or parent
	meta = frappe.get_meta(dt) if typed and dt else None
	rules = fields(dt, parent) if meta else {}
	result = {}
	for k, v in value.items():
		if private_field(parent, k):
			continue
		required = rules.get(k) or classify(parent, k)
		if required and not permitted(company, parent, dt if typed else None, k, required):
			continue
		df = meta.get_field(k) if meta else None
		child = df.options if df and df.fieldtype in {"Table", "Table MultiSelect"} else None
		result[k] = scrub(v, parent, company, child, typed=bool(child)) if isinstance(v, (list, dict)) else v
	return result


def sanitize_document(data):
	if not isinstance(data, dict):
		return {}
	dt = data.get("doctype")
	if not dt:
		return scrub(data)
	if dt in policy.INTERNAL:
		policy.require_admin()
		return data
	result = scrub(data, dt, data.get("company"), typed=True)
	onload = result["__onload"] = result.get("__onload") or {}
	onload["aki_amount_fields"] = field_map(dt)
	if any(onload["aki_amount_fields"].values()):
		onload[FORM_ACCESS_VERSION] = form_access_version(dt, data.get("company"))
	return result


def form_access_version(doctype, company):
	active = policy.enabled()
	rights = policy.grants().get(company, ()) if active and isinstance(company, str) else ()
	return policy.access_version([
		active,
		sorted(set(rights).intersection(policy.CATEGORIES)),
		bool(active and company and company in entry.companies(doctype)),
		policy.native_access_version(frappe.session.user),
	])


def remember_form_access(doc, method=None):
	if doc.doctype in policy.ORDER_ACCESS_FORMS:
		doc.set_onload(FORM_ACCESS_VERSION, form_access_version(doc.doctype, doc.get("company")))


def check_form_access(doc):
	onload = doc.get("__onload")
	if doc.is_new() or not isinstance(onload, dict):
		return
	version = onload.get(FORM_ACCESS_VERSION)
	if version is None and not onload.get("aki_amount_fields"):
		return
	if version != form_access_version(doc.doctype, doc.get("company")):
		# A form loaded with fewer readable fields can carry pricing defaults.
		# Reject its stale payload before normal validation can recalculate it.
		policy.reject(_("Reload Desk before saving. Your amount or document permissions have changed."))


def protect_inputs(doc, method=None):
	"""Restore server fields only on the submitted HTTP payload, never on downstream drafts."""
	check_form_access(doc)
	if frappe.flags.get("aki_protected_save") != doc.doctype or not policy.enabled():
		return
	previous = doc.get_doc_before_save()
	company = doc.get("company")
	if previous and company != previous.get("company"):
		policy.reject(_("Keep the original company while amount protection is enabled."))
	old_rows = {(r.parentfield, r.name): r for r in previous.get_all_children()} if previous else {}
	for row in [doc, *doc.get_all_children()]:
		old = previous if row is doc else old_rows.get((row.parentfield, row.name))
		if (
			row is not doc
			and old
			and (old.get("item_code") != row.get("item_code") or old.get("uom") != row.get("uom"))
		):
			old = None
		for k, required in fields(row.doctype, doc.doctype).items():
			if permitted(company, doc.doctype, row.doctype, k, required,
				allow_entry=not (previous and previous.docstatus)):
				continue
			df = row.meta.get_field(k)
			if df.fieldtype in {"Table", "Table MultiSelect"}:
				if row is doc:
					row.set(k, [child.as_dict() for child in (old.get(k) or [])] if old else [])
				continue
			row.set(k, old.get(k) if old else (cint(df.default) if df.fieldtype == "Check" else None))
	if doc.doctype in SALES | BUYING and not permitted(company, doc.doctype, doc.doctype, "conversion_rate", (category(doc.doctype),)):
		# Conversion rates never come from the browser for blind entry.
		if previous and previous.get("currency") != doc.get("currency"):
			policy.reject(_("Ask a price reviewer to change the currency."))
		if not previous and company and doc.meta.has_field("conversion_rate"):
			if doc.currency == frappe.get_cached_value("Company", company, "default_currency"):
				doc.conversion_rate = 1
		if doc.doctype == "Purchase Receipt" and not previous:
			from client_akivision.utils.access_policy import (
				apply_receipt_prices,
				validate_warehouse_purchase_receipt,
			)

			validate_warehouse_purchase_receipt(doc, frappe.session.user)
			if doc.get("is_return"):
				policy.reject(_("Ask an authorized buyer to confirm this return."))
			apply_receipt_prices(doc, frappe.get_doc("Purchase Order", doc.items[0].purchase_order))
