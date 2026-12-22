"""Reuse the supplier-price engine with independent, scoped entry permission."""

import frappe
from frappe import _

from client_akivision.utils import access_policy as policy
from client_akivision.utils import amount_protection
from client_akivision.utils import purchase_price_entry as entry


def purchase_supplier_rows(item):
	"""Preserve the purchase context contract while checking each price reference."""
	supplier_names = [row.supplier for row in item.supplier_items if row.supplier]
	allowed_suppliers = set(frappe.get_list("Supplier", filters={"name": ["in", supplier_names]},
		pluck="name", limit_page_length=0)) if supplier_names and frappe.has_permission("Supplier", "read") else set()
	rule_names = [row.custom_active_pricing_rule for row in item.supplier_items
		if row.supplier in allowed_suppliers and row.custom_active_pricing_rule]
	filters = {"name": ["in", rule_names], "item_code": item.name}
	if entry.is_buyer():
		filters["company"] = ["in", list(entry.companies(entry.RULE))]
	allowed_rules = {r.name: r.supplier for r in frappe.get_list(entry.RULE, filters=filters,
		fields=["name", "supplier"], limit_page_length=0)
	} if rule_names and frappe.has_permission(entry.RULE, "read") else {}
	return [{"name": row.name, "supplier": row.supplier, "supplier_part_no": row.supplier_part_no,
		"pricing_rule": row.custom_active_pricing_rule if allowed_rules.get(row.custom_active_pricing_rule) == row.supplier else None,
		"summary": row.custom_pricing_rule_summary if allowed_rules.get(row.custom_active_pricing_rule) == row.supplier else None}
		for row in item.supplier_items if row.supplier in allowed_suppliers]


def _check(item_code, supplier=None):
	item = frappe.get_doc("Item", item_code)
	item.check_permission("read")
	if not policy.is_admin() and policy.PRICE_ENTRY not in policy.roles():
		frappe.throw(_("Purchase price entry access is required."), frappe.PermissionError)
	if supplier:
		frappe.get_doc("Supplier", supplier).check_permission("read")
	return item


def _legacy_row(company, row):
	# Existing responsibility-scoped installations may have no company assignments.
	# Preserve only their existing linked-row workflow while protection is off.
	return (row and not company and policy.enabled() and not amount_protection.enabled()
		and not entry.companies(entry.RULE))


def _company(company):
	available = entry.companies(entry.RULE)
	if not company and len(available) == 1:
		company = available[0]
	entry.require_company(entry.RULE, company)
	return company


def _buyer_item(item_code, supplier, company, row_name, *, lock=False):
	from custom_filters import item_supplier_pricing as original

	if not isinstance(item_code, str) or not item_code:
		frappe.throw(_("This item is not available for purchasing."))
	party = entry.check_supplier(supplier, company)
	item = frappe.get_doc("Item", item_code, for_update=lock)
	item.check_permission("read")
	if item.disabled or not item.is_purchase_item or item.has_variants:
		frappe.throw(_("This item is not available for purchasing."))
	if row_name:
		original._validate_item_supplier(item, row_name, supplier)
	row = next((r for r in item.supplier_items if r.supplier == supplier and (not row_name or r.name == row_name)), None)
	if row_name and not row:
		frappe.throw(_("The selected supplier row does not belong to this item."))
	return item, party, row


def _pricing_units(item):
	return list(dict.fromkeys([item.stock_uom, *(r.uom for r in item.uoms if r.uom and frappe.utils.flt(r.conversion_factor) > 0)]))


def _validate_quote(name, item, supplier, company):
	if not name:
		return
	quote = frappe.get_doc("Supplier Quotation", name)
	quote.check_permission("read")
	if quote.supplier != supplier or (company and (
		quote.company != company or quote.docstatus != 1 or not any(r.item_code == item.name for r in quote.items)
	)):
		frappe.throw(_("The linked party or project is outside your responsibility scope."), frappe.PermissionError)


@frappe.whitelist(methods=["POST"])
def save_price(item_code, item_supplier_row=None, supplier=None, values=None):
	from custom_filters import item_supplier_pricing as original

	values = frappe.parse_json(values)
	if not isinstance(values, dict):
		frappe.throw(_("Invalid price parameters."))
	if not entry.is_buyer() or _legacy_row(values.get("company"), item_supplier_row):
		if not policy.enabled() and not policy.protect_amounts():
			return original.save_item_supplier_pricing_rule(item_code, item_supplier_row, supplier, values)
		item = _check(item_code, supplier)
		original._validate_item_supplier(item, item_supplier_row, supplier)
		_validate_quote(values.get("source_supplier_quotation"), item, supplier, None)
		return original.create_item_supplier_pricing_rule(item, item_supplier_row, supplier, values)

	company = _company(values.get("company"))
	item, _party, row = _buyer_item(item_code, supplier, company, item_supplier_row, lock=True)
	if values.get("uom") and values["uom"] not in _pricing_units(item):
		frappe.throw(_("Select a pricing unit configured for this item."))
	_validate_quote(values.get("source_supplier_quotation"), item, supplier, company)
	# A buyer may link an existing supplier but cannot save arbitrary Item fields.
	# Lock the parent before checking children and invalidate stale Item editors.
	point = "price_" + frappe.generate_hash(length=12)
	frappe.db.savepoint(point)
	try:
		if not row:
			row = item.append("supplier_items", {"supplier": supplier})
			row.db_insert()
		values = dict(values, company=company, supplier_part_no=row.supplier_part_no)
		result = original.create_item_supplier_pricing_rule(item, row.name, supplier, values)
		frappe.db.set_value("Item", item.name, "modified", frappe.utils.now())
	except Exception:
		frappe.db.rollback(save_point=point)
		raise
	finally:
		frappe.db.release_savepoint(point)
	return result


@frappe.whitelist()
def overview(item_code):
	from custom_filters import item_supplier_pricing as original
	if not entry.is_buyer() and not policy.enabled() and not policy.protect_amounts():
		return original.get_item_supplier_pricing_overview(item_code)
	item = _check(item_code)
	filters = {"item_code": item_code}
	if entry.is_buyer():
		filters["company"] = ["in", list(entry.companies(entry.RULE))]
		filters["disabled"] = 0
	allowed = frappe.get_list("Item Supplier Pricing Rule", filters=filters,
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
def dialog_context(item_code, supplier=None, item_supplier_row=None, company=None):
	from custom_filters import item_supplier_pricing as original
	if entry.is_buyer() and not _legacy_row(company, item_supplier_row):
		company = _company(company)
		item, party, row = _buyer_item(item_code, supplier, company, item_supplier_row)
		names = frappe.get_list(entry.RULE, filters={"item_code": item_code, "supplier": supplier,
			"company": company, "disabled": 0}, pluck="name", order_by="valid_from desc, creation desc", limit=1)
		rule = frappe.get_doc(entry.RULE, names[0]) if names else None
		if rule:
			rule.check_permission("read")
		return {"item_code": item.name, "item_name": item.item_name, "description": item.description,
			"stock_uom": item.stock_uom, "uoms": _pricing_units(item), "supplier": supplier, "supplier_name": party.supplier_name,
			"item_supplier_row": row.name if row else None, "supplier_part_no": row.supplier_part_no if row else None,
			"company": company, "currency": frappe.get_cached_value("Company", company, "default_currency"),
			"active_rule": original._serialize_rule(rule) if rule else None}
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
