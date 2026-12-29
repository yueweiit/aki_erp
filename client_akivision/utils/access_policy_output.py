"""Protect transport/export boundaries without changing persisted accounting data."""

from functools import cache

import frappe
from frappe import _

from client_akivision.utils import access_policy as policy
from client_akivision.utils import job_scope
from client_akivision.utils.access_policy_setup import operation_doctypes, protected_fields as base_protected_fields
from client_akivision.utils.item_categories import product_table_filters


class WorkOrderAdditionalItemsMixin:
	"""Apply cost protection when Frappe recomputes the virtual child tables."""

	@property
	def non_stock_items(self):
		return _mask_additional_item_costs(super().non_stock_items)

	@property
	def secondary_items(self):
		return _mask_additional_item_costs(super().secondary_items)


def _mask_additional_item_costs(rows):
	if policy.protect_amounts():
		for row in rows:
			row.update({"rate": None, "amount": None})
	return rows


def export_permission_filters(doctype):
	frappe.has_permission(doctype, "read", throw=True)
	if frappe.permissions.can_export(doctype):
		return []
	frappe.permissions.can_export(doctype, is_owner=True, raise_exception=True)
	return [[doctype, "owner", "in", [frappe.session.user]]]


def protected_fields(doctype, parenttype=None, *, warehouse_only=False):
	fields = base_protected_fields(doctype)
	if not policy.can_view_costs():
		meta = frappe.get_meta(doctype)
		if warehouse_only or ((parenttype or doctype) == "Supplier Quotation" and not policy.can_view_purchase_prices()):
			fields = fields | {df.fieldname for df in meta.fields if df.fieldtype == "Currency"}
			fields = fields | {"in_words", "base_in_words", "taxes_and_charges_calculation", "item_wise_tax_detail"}
		allowed = set(meta.get_permlevel_access("read", parenttype=parenttype)) if not meta.istable or parenttype else set()
		fields = fields | {df.fieldname for df in meta.fields if df.permlevel == 7 and 7 not in allowed}
	return fields


def before_print(doc, method=None, print_settings=None):
	if doc.doctype == "Bin" and not policy.can_view_inventory_value():
		doc.set("stock_value", None)
		doc.set("valuation_rate", None)
		return
	if not policy.protect_amounts():
		return
	doctypes = operation_doctypes()
	warehouse_only = job_scope.warehouse_only_sale(doc.doctype, doc.get("name"))
	for row in [doc, *doc.get_all_children()]:
		if row.doctype in doctypes:
			for field in protected_fields(row.doctype, row.get("parenttype"), warehouse_only=warehouse_only):
				row.set(field, None)


def common_cost_fields(doctypes):
	# Untyped item-details/controller responses use these stable cost keys. Transaction
	# rate/amount are intentionally absent: their party-scoped prices remain available.
	common = {"valuation_rate", "last_purchase_rate", "stock_value", "gross_profit", "gross_margin",
		"total_costing_amount", "total_purchase_cost", "costs", "cost_per_unit", "base_cost_per_unit",
		"customer_outstanding_amount", "total_unpaid", "credit_limit", "supplier_outstanding_amount"}
	return common | {field for dt in doctypes for field in base_protected_fields(dt) if field.startswith("custom_")}


def after_request(response, request=None):
	if not response.is_json or not policy.protect_amounts():
		return
	form = frappe.form_dict
	cmd = form.get("cmd") or (request.path.split("/method/")[-1] if request else "")
	if cmd == "erpnext.stock.utils.get_incoming_rate":
		# The native stock-entry client requests a scalar here. It cannot receive a
		# valuation scalar; authoritative rates are recalculated on server save.
		data = response.get_json()
		if isinstance(data, dict) and "message" in data:
			data["message"] = None
			response.set_data(frappe.as_json(data))
		return
	fields = operation_doctypes()
	common = common_cost_fields(fields)
	default_dt = form.get("doctype") or form.get("dt")
	if not default_dt and request and "/resource/" in request.path:
		from urllib.parse import unquote
		default_dt = unquote(request.path.split("/resource/", 1)[1].split("/", 1)[0])

	@cache
	def blocked_fields(doctype, parenttype, warehouse_only):
		return common | protected_fields(doctype, parenttype, warehouse_only=warehouse_only)

	def visit(value, parent_dt=None, transaction_parent=None, warehouse_only=False):
		if isinstance(value, list):
			return [visit(row, parent_dt, transaction_parent, warehouse_only) for row in value]
		if not isinstance(value, dict):
			return value
		dt = value.get("doctype") or parent_dt
		if not isinstance(dt, str):
			dt = None
		meta = frappe.get_meta(dt) if dt in fields else None
		if meta is not None and not meta.istable:
			transaction_parent = dt
		if value.get("doctype") in ("Sales Order", "Delivery Note"):
			warehouse_only = job_scope.warehouse_only_sale(dt, value.get("name"))
		blocked = common
		if meta is not None:
			parent = value.get("parenttype") or transaction_parent or form.get("parent")
			if parent is None or isinstance(parent, str):
				blocked = blocked_fields(dt, parent, warehouse_only)
			else:
				blocked = common | protected_fields(dt, parent, warehouse_only=warehouse_only)
		result = {}
		for key, child in value.items():
			if key in blocked:
				continue
			child_dt = dt
			if meta is not None:
				df = meta.get_field(key)
				if df and df.fieldtype in ("Table", "Table MultiSelect"):
					child_dt = df.options
			if key == "versions":
				child = []  # Historical JSON snapshots can contain hidden amounts.
			result[key] = visit(child, child_dt, transaction_parent, warehouse_only)
		return result

	response.set_data(frappe.as_json(visit(response.get_json(), default_dt)))


def export_fields(mapping, doctype):
	mapping = frappe.parse_json(mapping) if isinstance(mapping, str) else mapping
	if mapping is not None and not isinstance(mapping, dict):
		frappe.throw(_("Invalid export field selection."))
	meta = frappe.get_meta(doctype)
	allowed = {doctype} | {df.options for df in meta.get_table_fields()}
	operations = operation_doctypes()
	common = common_cost_fields(operations)
	result = {}
	for dt in allowed:
		selected = (mapping or {}).get(dt)
		if selected is None:
			selected = ["name", *[df.fieldname for df in frappe.get_meta(dt).fields]]
		blocked = common | (protected_fields(dt, doctype if dt != doctype else None) if dt in operations else set())
		result[dt] = [field for field in selected if field not in blocked]
	return result


@frappe.whitelist()
def export_data(doctype=None, parent_doctype=None, all_doctypes=True, with_data=False,
	select_columns=None, file_type="CSV", template=False, filters=None, export_without_column_meta=False):
	from client_akivision.utils.bom_cost_permissions import export_data as original

	# The shared legacy implementation also protects direct calls to its URL.
	return original(doctype, parent_doctype, all_doctypes, with_data, select_columns, file_type,
		template, filters, export_without_column_meta)


@frappe.whitelist()
def download_template(doctype, export_fields=None, export_records=None, export_filters=None, file_type="CSV", template_sheet=None):
	from client_akivision.utils.bom_cost_permissions import download_template as original

	return original(doctype, export_fields, export_records, export_filters, file_type, template_sheet=template_sheet)


@frappe.whitelist()
def download_product_table_template(
	export_fields, export_records="all", export_filters=None, file_type="CSV", product_scope=None,
):
	filters = []
	if export_records == "by_filter" and export_filters:
		filters = frappe.parse_json(export_filters)
		if not isinstance(filters, list):
			frappe.throw(_("筛选条件无效。"))
	return download_template(
		"Item", export_fields, export_records or "all", [*product_table_filters(product_scope), *filters], file_type
	)
