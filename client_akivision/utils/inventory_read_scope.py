"""Company-level inventory reads for the Warehouse job."""

import frappe
from frappe.database.query import Engine
from frappe.permissions import get_allowed_docs_for_doctype, get_user_permissions

from client_akivision.utils import job_profiles, job_scope

REPORT = "Realtime Inventory"
REPORT_WAREHOUSE_FILTER = "inventory_warehouse"
WAREHOUSE_SEARCH = "custom_filters.custom_filters.warehouse.search_inventory_warehouses"
WAREHOUSE_LEAVES = "custom_filters.custom_filters.warehouse.get_leaf_warehouses"


def can_view_company_inventory(user=None):
	return _inventory_companies(user or frappe.session.user) is not None


def _inventory_companies(user):
	from client_akivision.utils import access_policy

	if job_profiles.WAREHOUSE not in job_profiles.assigned(user) or access_policy.can_view_inventory_value(user):
		return None
	if not all(
		frappe.has_permission(dt, "read", user=user, ignore_share_permissions=True)
		for dt in ("Warehouse", "Item", "Bin")
	):
		return None

	companies = job_scope.companies(user, "Warehouse")
	if not companies:
		# An existing Warehouse grant still applies through the native stock query.
		return None
	rules = get_user_permissions(user).get("Company", [])
	if bin_companies := get_allowed_docs_for_doctype(rules, "Bin"):
		companies = companies & set(bin_companies)
	return companies


class InventoryQuantityQuery(Engine):
	def get_doctype_link_fields(self, doctype=None):
		return [df for df in super().get_doctype_link_fields(doctype) if df.get("options") != "Warehouse"]


def _quantity_query(doctype, user, **options):
	previous = frappe.flags.get("aki_inventory_quantity_query")
	frappe.flags.aki_inventory_quantity_query = (doctype, user)
	try:
		return InventoryQuantityQuery().get_query(
			doctype, user=user, ignore_permissions=False, db_query_compat=True, **options,
		)
	finally:
		frappe.flags.aki_inventory_quantity_query = previous


def company_inventory_query(doctype, **options):
	if doctype not in {"Warehouse", "Bin"}:
		return None
	user = frappe.session.user
	companies = _inventory_companies(user)
	if companies is None:
		return None

	query = _quantity_query(doctype, user, **options)
	warehouse = frappe.qb.DocType("Warehouse")
	# Apply the company boundary outside any alternatives added by the list query.
	company_scope = warehouse.company.isin(sorted(companies)) if companies else warehouse.name.isnull()
	if doctype == "Warehouse":
		return query.where(company_scope)

	bin_row = frappe.qb.DocType("Bin")
	warehouses = _quantity_query("Warehouse", user, fields=["name"], order_by=None).where(company_scope)
	items = frappe.qb.get_query("Item", fields=["name"], order_by=None, ignore_permissions=False, user=user)
	return query.where(bin_row.warehouse.isin(warehouses) & bin_row.item_code.isin(items))


def company_inventory_report_filters(filters):
	"""Accept the warehouse through the report's inventory validation instead of its Link filter."""
	if not filters or not can_view_company_inventory():
		return filters
	values = frappe.parse_json(filters)
	if not isinstance(values, dict) or not values.get("warehouse"):
		return filters
	values = dict(values)
	values[REPORT_WAREHOUSE_FILTER] = values.pop("warehouse")
	return values
