"""Narrow buyer access to transaction prices, independent of cost, output and review grants."""

import frappe
from frappe import _
from frappe.utils.caching import request_cache

from client_akivision.utils import access_policy as policy
from client_akivision.utils import job_profiles as jobs
from client_akivision.utils import job_scope

RULE = "Item Supplier Pricing Rule"
ORDERS = ("Purchase Order", "Supplier Quotation")

# Never infer an entry grant from the generic 'purchase' category. It also
# covers receipts, last purchase prices, requisitions and payment information.
HEADER = frozenset(
	"""
conversion_rate plc_conversion_rate base_total base_net_total total net_total taxes
total_taxes_and_charges base_taxes_and_charges_added base_taxes_and_charges_deducted
base_total_taxes_and_charges taxes_and_charges_added taxes_and_charges_deducted
grand_total in_words rounding_adjustment rounded_total base_grand_total base_in_words
base_rounding_adjustment base_rounded_total apply_discount_on base_discount_amount
additional_discount_percentage discount_amount other_charges_calculation item_wise_tax_details
""".split()
)
LINE = frozenset(
	"""
rate price_list_rate base_price_list_rate discount_percentage discount_amount
distributed_discount_amount amount base_rate base_amount stock_uom_rate net_rate net_amount
base_net_rate base_net_amount item_tax_rate pricing_rules custom_aki_manual_price custom_aki_agreed_rate
""".split()
)
TAX = frozenset(
	"""
add_deduct_tax included_in_print_rate rate net_amount tax_amount tax_amount_after_discount_amount
total base_net_amount base_tax_amount base_total base_tax_amount_after_discount_amount
""".split()
)


def is_buyer():
	return jobs.BUY in jobs.assigned() and policy.PRICE_ENTRY in policy.roles()


@request_cache
def _companies(user, dt):
	if dt not in (*ORDERS, RULE) or not is_buyer() or not frappe.has_permission(dt, "read"):
		return ()
	if dt == RULE and not frappe.has_permission(dt, "create"):
		return ()
	return tuple(
		sorted(
			company
			for company in job_scope.companies(user, dt)
			if frappe.has_permission("Company", "read", doc=company)
			or frappe.has_permission("Company", "select", doc=company)
		)
	)


def companies(dt):
	return _companies(frappe.session.user, dt)


def access():
	if not is_buyer():
		return {}
	return {dt: list(companies(dt)) for dt in (*ORDERS, RULE)}


def entry_field(parent, dt, key):
	if parent not in ORDERS:
		return False
	if dt == parent:
		return key in HEADER
	if dt == parent + " Item":
		return key in LINE
	return dt == "Purchase Taxes and Charges" and key in TAX


def require_company(dt, company):
	if not company or company not in companies(dt):
		frappe.throw(_("Purchase price entry access is required."), frappe.PermissionError)


def check_supplier(supplier, company):
	if not isinstance(supplier, str) or not supplier:
		frappe.throw(_("Select an existing supplier."))
	doc = frappe.get_doc("Supplier", supplier)
	doc.check_permission("read")
	if doc.disabled or (doc.companies and company not in {row.company for row in doc.companies}):
		frappe.throw(_("Select an active supplier available to this company."), frappe.PermissionError)
	return doc
