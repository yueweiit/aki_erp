"""Resolve product identifiers from sales archives within the caller's Item permissions."""

import frappe
from frappe.model import get_permitted_fields

from client_akivision.client_akivision.api.sales_document_batch import ItemLookup, _item_matches

MODEL_FIELD = "custom_internal_model"
ITEM_HEADERS = {
	"item_code": ("items.item_code", "产品代码", "产品编码", "物料编码", "Product Code", "Item Code"),
	"uom": ("items.uom", "items.custom_excel_unit", "单位", "UOM", "Unit"),
	"internal_model": (
		"items.custom_internal_model", "custom_internal_model", "内部机种", "内部型号", "内部机型", "内部机号",
		"Internal Model",
	),
	"item_name": ("物料名称", "商品名称", "产品名称", "Item Name", "Product Name", "items.item_name"),
	"goods_name": ("货物名称", "Goods Name", "items.custom_excel_goods_name"),
}


def readable_master_fields():
	return set(get_permitted_fields("Item")) if frappe.has_permission("Item", "read") else set()


def can_read_model(doctype, line_fields, master_fields):
	return MODEL_FIELD in master_fields and (
		MODEL_FIELD in line_fields or not frappe.get_meta(f"{doctype} Item").has_field(MODEL_FIELD)
	)


def resolve_items(inputs, doctype, line_fields):
	"""Return the canonical Item and a stable reason for each unresolved lookup."""
	if not inputs:
		return {}
	master_fields = readable_master_fields()
	read_model = can_read_model(doctype, line_fields, master_fields)
	results, permitted = {}, {}
	for key in inputs:
		if not (key.code or key.model):
			results[key] = (None, "missing_product")
		elif "item_code" not in line_fields or not master_fields or (key.model and not read_model):
			results[key] = (None, "unmatched_product")
		else:
			permitted[key] = key if "item_name" in master_fields else ItemLookup(key.model, key.code)
	if not permitted:
		return results
	issues = {}
	matches = _item_matches(
		set(permitted.values()), doctype, match_models=read_model,
		# Readable, exact codes verify retired items in either historical document.
		archived=True, issues=issues,
	)
	results.update((key, (matches[value][0], issues.get(value))) for key, value in permitted.items())
	return results
