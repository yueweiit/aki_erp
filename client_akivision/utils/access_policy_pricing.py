"""Reuse the supplier-price engine with independent, scoped entry permission."""

import frappe
from frappe import _

from client_akivision.utils import access_policy as policy


def purchase_supplier_rows(item):
	"""Preserve the purchase context contract while checking each price reference."""
	supplier_names = [row.supplier for row in item.supplier_items if row.supplier]
	allowed_suppliers = set(frappe.get_list("Supplier", filters={"name": ["in", supplier_names]},
		pluck="name", limit_page_length=0)) if supplier_names and frappe.has_permission("Supplier", "read") else set()
	rule_names = [row.custom_active_pricing_rule for row in item.supplier_items
		if row.supplier in allowed_suppliers and row.custom_active_pricing_rule]
	allowed_rules = set(frappe.get_list("Item Supplier Pricing Rule", filters={
		"name": ["in", rule_names], "item_code": item.name}, pluck="name", limit_page_length=0)
	) if rule_names and frappe.has_permission("Item Supplier Pricing Rule", "read") else set()
	return [{"name": row.name, "supplier": row.supplier, "supplier_part_no": row.supplier_part_no,
		"pricing_rule": row.custom_active_pricing_rule if row.custom_active_pricing_rule in allowed_rules else None,
		"summary": row.custom_pricing_rule_summary if row.custom_active_pricing_rule in allowed_rules else None}
		for row in item.supplier_items if row.supplier in allowed_suppliers]


def _check(item_code, supplier=None):
	item = frappe.get_doc("Item", item_code)
	item.check_permission("read")
	if not policy.is_admin() and policy.PRICE_ENTRY not in policy.roles():
		frappe.throw(_("Purchase price entry access is required."), frappe.PermissionError)
	if supplier:
		frappe.get_doc("Supplier", supplier).check_permission("read")
	return item


@frappe.whitelist()
def save_price(item_code, item_supplier_row, supplier, values):
	from custom_filters import item_supplier_pricing as original
	if not policy.enabled() and not policy.protect_amounts():
		return original.save_item_supplier_pricing_rule(item_code, item_supplier_row, supplier, values)
	item = _check(item_code, supplier)
	original._validate_item_supplier(item, item_supplier_row, supplier)
	values = frappe.parse_json(values)
	if not isinstance(values, dict):
		frappe.throw(_("Invalid price parameters."))
	if values.get("source_supplier_quotation"):
		quote = frappe.get_doc("Supplier Quotation", values["source_supplier_quotation"])
		quote.check_permission("read")
		if quote.supplier != supplier:
			frappe.throw(_("The linked party or project is outside your responsibility scope."), frappe.PermissionError)
	# Mirror records contain the same protected supplier prices and remain scoped.
	return original.create_item_supplier_pricing_rule(item, item_supplier_row, supplier, values)


@frappe.whitelist()
def overview(item_code):
	from custom_filters import item_supplier_pricing as original
	if not policy.enabled() and not policy.protect_amounts():
		return original.get_item_supplier_pricing_overview(item_code)
	item = _check(item_code)
	allowed = frappe.get_list("Item Supplier Pricing Rule", filters={"item_code": item_code},
		pluck="name", limit_page_length=0)
	rules = {}
	for name in allowed:
		doc = frappe.get_doc("Item Supplier Pricing Rule", name)
		doc.check_permission("read")
		rules[name] = {**original._serialize_rule(doc), "disabled": doc.disabled}
	supplier_names = {r.name: r.supplier_name for r in frappe.get_list("Supplier",
		filters={"name": ["in", [r.supplier for r in item.supplier_items]]},
		fields=["name", "supplier_name"], limit_page_length=0)}
	return {"rules": rules, "supplier_names": supplier_names, "no_permission": False}


@frappe.whitelist()
def dialog_context(item_code, supplier=None, item_supplier_row=None):
	from custom_filters import item_supplier_pricing as original
	if not policy.enabled() and not policy.protect_amounts():
		return original.get_pricing_dialog_context(item_code, supplier, item_supplier_row)
	item = _check(item_code, supplier)
	active_rule = None
	if item_supplier_row:
		original._validate_item_supplier(item, item_supplier_row, supplier)
		name = frappe.db.get_value("Item Supplier", item_supplier_row, "custom_active_pricing_rule")
		if name and frappe.db.exists("Item Supplier Pricing Rule", name):
			rule = frappe.get_doc("Item Supplier Pricing Rule", name)
			if rule.has_permission("read"):
				active_rule = original._serialize_rule(rule)
	return {"item_code": item.name, "item_name": item.item_name, "description": item.description,
		"stock_uom": item.stock_uom, "supplier": supplier,
		"supplier_name": frappe.db.get_value("Supplier", supplier, "supplier_name") if supplier else "",
		"active_rule": active_rule}


@frappe.whitelist()
def supplier_rows(item_code):
	if not policy.enabled() and not policy.protect_amounts():
		return []
	item = _check(item_code)
	allowed = set(frappe.get_list("Supplier", pluck="name", limit_page_length=0))
	return [{"name": row.name, "supplier": row.supplier, "supplier_part_no": row.supplier_part_no}
		for row in item.supplier_items if row.supplier in allowed]
