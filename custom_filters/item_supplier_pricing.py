import frappe
from frappe import _
from frappe.utils import getdate, today

from custom_filters.pricing_formula import evaluate_rule
from custom_filters.quote_pricing import (
	RULE_MARKER,
	buying_price_list,
	company_specific_prices,
	publish_supplier_rules,
	use_company_rules,
)


@frappe.whitelist()
def get_item_supplier_pricing_overview(item_code):
	"""Read linked supplier quotations without changing the existing pricing APIs."""
	item = frappe.get_doc("Item", item_code)
	item.check_permission("read")
	if not item.has_permlevel_access_to("supplier_items"):
		frappe.throw(_("缺少供应商信息读取权限"), frappe.PermissionError)
	suppliers = [row.supplier for row in item.supplier_items if row.supplier]
	supplier_names = {
		row.name: row.supplier_name for row in frappe.get_list(
			"Supplier", filters={"name": ["in", suppliers]}, fields=["name", "supplier_name"], limit_page_length=0,
		)
	} if suppliers and frappe.has_permission("Supplier", "read") else {}
	if not frappe.has_permission("Item Supplier Pricing Rule", "read"):
		return {"rules": {}, "no_permission": True, "supplier_names": supplier_names}
	names = [row.custom_active_pricing_rule for row in item.supplier_items if row.custom_active_pricing_rule]
	allowed = frappe.get_list(
		"Item Supplier Pricing Rule", filters={"name": ["in", names], "item_code": item.name},
		pluck="name", limit_page_length=0,
	) if names else []
	rules = {}
	for name in allowed:
		doc = frappe.get_doc("Item Supplier Pricing Rule", name)
		doc.check_permission("read")
		rules[name] = {**_serialize_rule(doc), "disabled": doc.disabled}
	return {"rules": rules, "no_permission": False, "supplier_names": supplier_names}


@frappe.whitelist()
def get_pricing_dialog_context(item_code, supplier=None, item_supplier_row=None):
	item = frappe.get_doc("Item", item_code)
	item.check_permission("read")
	supplier_name = frappe.db.get_value("Supplier", supplier, "supplier_name") if supplier else ""
	active_rule = None
	if item_supplier_row and frappe.db.exists("Item Supplier", item_supplier_row):
		_validate_item_supplier(item, item_supplier_row, supplier)
		active_name = frappe.db.get_value("Item Supplier", item_supplier_row, "custom_active_pricing_rule")
		if active_name and frappe.db.exists("Item Supplier Pricing Rule", active_name):
			rule = frappe.get_doc("Item Supplier Pricing Rule", active_name)
			rule.check_permission("read")
			active_rule = _serialize_rule(rule)
	return {
		"item_code": item.name,
		"item_name": item.item_name,
		"description": item.description,
		"stock_uom": item.stock_uom,
		"supplier": supplier,
		"supplier_name": supplier_name,
		"active_rule": active_rule,
	}


@frappe.whitelist()
def save_item_supplier_pricing_rule(item_code, item_supplier_row, supplier, values):
	item = frappe.get_doc("Item", item_code)
	item.check_permission("write")
	values = frappe.parse_json(values)
	_validate_item_supplier(item, item_supplier_row, supplier)
	return create_item_supplier_pricing_rule(item, item_supplier_row, supplier, values)


def create_item_supplier_pricing_rule(item, item_supplier_row, supplier, values):
	"""Persist a new version for an already validated Item Supplier row."""
	frappe.has_permission("Item Supplier Pricing Rule", "create", throw=True)

	doc = frappe.get_doc(
		{
			"doctype": "Item Supplier Pricing Rule",
			"item_code": item.name,
			"supplier": supplier,
			"supplier_part_no": values.get("supplier_part_no"),
			"rule_type": values.get("rule_type"),
			"uom": values.get("uom") or item.stock_uom,
			"currency": values.get("currency"),
			"company": values.get("company"),
			"minimum_order_qty": values.get("minimum_order_qty"),
			"valid_from": values.get("valid_from") or getdate(today()),
			"valid_upto": values.get("valid_upto"),
			"rule_parameters": frappe.as_json(values.get("parameters") or {}),
			"source_supplier_quotation": values.get("source_supplier_quotation"),
			"attachment": values.get("attachment"),
			"remarks": values.get("remarks"),
		}
	)
	for tier in (values.get("tiers") or []) if values.get("rule_type") in ("Quantity Range", "Tier Table") else []:
		doc.append("tiers", {field: tier.get(field) for field in ("min_qty", "max_qty", "rate", "discount_percent")})
	doc.insert()
	_sync_standard_price_engine(doc)
	frappe.db.set_value(
		"Item Supplier",
		item_supplier_row,
		{
			"supplier_part_no": values.get("supplier_part_no"),
			"custom_active_pricing_rule": doc.name,
			"custom_pricing_rule_summary": doc.summary,
		},
		update_modified=False,
	)
	return _serialize_rule(doc)


def _sync_standard_price_engine(rule):
	"""Mirror simple rule results into standard ERPNext price records."""
	scoped = company_specific_prices(rule.company)
	tiers = rule.tiers if rule.rule_type in ("Quantity Range", "Tier Table") else []
	if use_company_rules(rule.company) and rule.rule_type == "Fixed Rate":
		tiers = [dict(min_qty=0, rate=evaluate_rule(rule.as_formula_payload(), 1)["rate"])]
	publish_supplier_rules(rule, rule.item_code, rule.uom, tiers, RULE_MARKER)
	if scoped:
		return
	price_list = buying_price_list(rule.currency)
	if not price_list:
		return
	filters = {
		"item_code": rule.item_code, "price_list": price_list, "supplier": rule.supplier,
		"uom": rule.uom, "buying": 1, "currency": rule.currency, "batch_no": ["is", "not set"],
	}
	if rule.rule_type != "Fixed Rate":
		# Only retire the mirror of the superseded version in this list and unit.
		if use_company_rules(rule.company):
			for name in frappe.get_all("Item Price", filters={
				**filters, "custom_item_supplier_pricing_rule": ["is", "set"],
			}, pluck="name"):
				frappe.delete_doc("Item Price", name, ignore_permissions=True)
		return
	values = {
		"price_list_rate": evaluate_rule(rule.as_formula_payload(), 1)["rate"],
		"currency": rule.currency,
		"valid_from": rule.valid_from,
		"valid_upto": rule.valid_upto,
		"custom_item_supplier_pricing_rule": rule.name,
	}
	existing = frappe.get_all(
		"Item Price", filters=filters,
		fields=["name", "reference", "custom_item_supplier_pricing_rule"], order_by="modified desc", limit=1,
	)
	if existing and _owned_item_price(existing[0], rule.company):
		if use_company_rules(rule.company):
			# A cancelled older quotation must not remove this newly published price.
			values["reference"] = None
		frappe.db.set_value("Item Price", existing[0].name, values, update_modified=False)
	elif not existing:
		frappe.get_doc({
			"doctype": "Item Price", "item_code": rule.item_code, "price_list": price_list,
			"supplier": rule.supplier, "uom": rule.uom, "buying": 1, **values,
		}).insert(ignore_permissions=True)


def _owned_item_price(row, company):
	if row.custom_item_supplier_pricing_rule:
		return True
	if use_company_rules(company):
		return bool(row.reference and frappe.db.exists("Supplier Quotation", row.reference))
	return not row.reference or row.reference.startswith(RULE_MARKER) or frappe.db.exists("Item Supplier Pricing Rule", row.reference)


def _validate_item_supplier(item, row_name, supplier):
	row = frappe.db.get_value("Item Supplier", row_name, ["parent", "supplier"], as_dict=True)
	if not row or row.parent != item.name or row.supplier != supplier:
		frappe.throw(_("The selected supplier row does not belong to this item."))


def _serialize_rule(doc):
	parameters = frappe.parse_json(doc.rule_parameters or "{}")
	return {
		"name": doc.name,
		"item_code": doc.item_code,
		"supplier": doc.supplier,
		"supplier_part_no": doc.supplier_part_no,
		"rule_type": doc.rule_type,
		"uom": doc.uom,
		"currency": doc.currency,
		"company": doc.company,
		"minimum_order_qty": doc.minimum_order_qty,
		"valid_from": doc.valid_from,
		"valid_upto": doc.valid_upto,
		"parameters": parameters,
		"tiers": [{"min_qty": row.min_qty, "max_qty": row.max_qty, "rate": row.rate} for row in doc.tiers],
		"formula": doc.formula,
		"summary": doc.summary,
		"source_supplier_quotation": doc.source_supplier_quotation,
		"remarks": doc.remarks,
	}


@frappe.whitelist()
def preview_item_supplier_rule(rule_type, parameters, tiers=None, test_qty=1):
	parameters = frappe.parse_json(parameters or "{}")
	if rule_type in ("Quantity Range", "Tier Table"):
		parameters["tiers"] = frappe.parse_json(tiers or "[]")
	try:
		return evaluate_rule({"rule_type": rule_type, "parameters": parameters}, test_qty)
	except ValueError as exc:
		frappe.throw(str(exc))
