"""Purchase Order extensions kept outside ERPNext's standard pricing flow."""

import json
from collections import defaultdict

import frappe
from frappe import _
from frappe.model import get_permitted_fields
from frappe.utils import cint, flt, getdate, today
from pypika import Order

from client_akivision.utils import amount_protection
from client_akivision.utils import purchase_price_entry as entry

UNSUPPORTED_PRICING_RULE_FIELDS = (
	"warehouse",
	"is_cumulative",
	"mixed_conditions",
	"apply_rule_on_other",
	"apply_recursion",
)


def _group_rows(rows):
	"""Group rows in the item stock unit; warehouse deliberately is not a key."""
	groups = defaultdict(list)
	for row in rows:
		if not row.get("item_code") or row.get("is_free_item") or flt(row.get("stock_qty")) <= 0:
			continue
		groups[(row.item_code, row.get("stock_uom") or row.get("uom"))].append(row)
	return groups


def _rate_from_rule(row, rule_data):
	conversion_factor = flt(row.get("conversion_factor")) or 1
	row_base_rate = flt(row.get("price_list_rate") or row.get("rate")) / conversion_factor
	base_price_list_rate = flt(rule_data.get("price_list_rate") or row_base_rate)
	price_list_rate = base_price_list_rate * conversion_factor
	discount_percentage = flt(rule_data.get("discount_percentage"))
	# ERPNext returns the amount representation of a percentage discount too.
	# As in its tax controller, apply that discount once, with percentage taking precedence.
	discount_amount = (
		price_list_rate * discount_percentage / 100
		if discount_percentage
		else flt(rule_data.get("discount_amount")) * conversion_factor
	)
	rate = price_list_rate - discount_amount
	return price_list_rate, discount_percentage, discount_amount, flt(rate, row.precision("rate"))


def _get_rule_warnings(rule_names):
	warnings = []
	for name in rule_names:
		rule = frappe.get_cached_doc("Pricing Rule", name)
		unsupported = [field for field in UNSUPPORTED_PRICING_RULE_FIELDS if rule.get(field)]
		if unsupported:
			warnings.append(
				_("阶梯报价规则 {0} 含有一期未支持条件：{1}；保留原有行价。").format(
					frappe.bold(name), ", ".join(unsupported)
				)
			)
	return warnings


def _parse_rule_names(value):
	if not value:
		return []
	try:
		names = frappe.parse_json(value)
		return names if isinstance(names, list) else []
	except (TypeError, ValueError, json.JSONDecodeError):
		return []


def _manual(row):
	return bool(cint(row.get("custom_aki_manual_price")))


class EnteredPriceMixin:
	"""Keep user-entered prices during ERPNext's set_missing_item_details step."""

	def _keep_entered_price(self, row, args):
		if args.get("validate_applied_rule") or args.get("price_or_product_discount") != "Price":
			return False
		if self.doctype == "Purchase Order":
			return _manual(row)
		return bool(flt(row.get("rate")) and self.company in entry.companies(self.doctype))

	def apply_pricing_rule_on_items(self, item, pricing_rule_args):
		if not self._keep_entered_price(item, pricing_rule_args):
			return super().apply_pricing_rule_on_items(item, pricing_rule_args)
		item.pricing_rules = ""

	def set_pricing_rule_details(self, item_row, args):
		if not self._keep_entered_price(item_row, args):
			return super().set_pricing_rule_details(item_row, args)


def _apply_manual(row):
	rate = flt(row.custom_aki_agreed_rate, row.precision("rate"))
	row.rate = row.price_list_rate = rate
	row.discount_percentage = row.discount_amount = row.margin_rate_or_amount = 0
	row.margin_type = row.pricing_rules = ""


def prepare_manual_prices(doc, method=None):
	"""Capture the explicit choice after protected inputs, before ERPNext's pricing controller."""
	if doc.doctype != "Purchase Order" or not any(_manual(r) for r in doc.items):
		return
	# Frappe restores high-permission fields on existing children, but a new
	# document's children have no previous values to restore.
	if doc.is_new() and "rate" not in get_permitted_fields(
		"Purchase Order Item", parenttype=doc.doctype, permission_type="write"
	):
		frappe.throw(_("Purchase price entry access is required."), frappe.PermissionError)
	previous = doc.get_doc_before_save()
	old = {r.name: r for r in previous.items} if previous else {}
	changed = previous and any(previous.get(k) != doc.get(k) for k in ("company", "supplier", "currency"))
	for row in doc.items:
		if not _manual(row):
			row.custom_aki_agreed_rate = 0
			continue
		prior = old.get(row.name)
		if not row.meta.has_field("custom_aki_agreed_rate"):
			frappe.throw(_("Update the purchase order price fields before entering a negotiated price."))
		if row.is_free_item:
			row.custom_aki_manual_price = row.custom_aki_agreed_rate = 0
			if prior and row.rate == prior.custom_aki_agreed_rate:
				row.rate = row.price_list_rate = 0
			continue
		if prior and _manual(prior) and (changed or prior.item_code != row.item_code or prior.uom != row.uom):
			# A change event records exactly what was being priced. A stale client
			# carrying the old price must reconfirm it instead of silently saving zero.
			context = [doc.company, doc.supplier, doc.currency, row.item_code, row.uom]
			if row.custom_aki_agreed_rate == prior.custom_aki_agreed_rate and row.get("__aki_price_context") != context:
				frappe.throw(
					_("Row {0}: The pricing details changed. Re-enter the unit price or restore automatic pricing.").format(cint(row.idx))
				)
		if row.custom_aki_agreed_rate is None or flt(row.custom_aki_agreed_rate) < 0:
			frappe.throw(_("Enter a valid negotiated unit price for row {0}.").format(row.idx))
		_apply_manual(row)


def _supplier_prices(doc, groups):
	"""Fetch supplier fallback candidates once per calculation, using the caller's permissions."""
	if not doc.company or not doc.supplier or not doc.currency or not groups:
		return {}
	date = getdate(doc.transaction_date or today())
	filters = {"supplier": doc.supplier, "currency": doc.currency,
		"item_code": ["in", list({k[0] for k in groups})], "valid_from": ["<=", date]}
	prices = {}
	if frappe.has_permission(entry.RULE, "read"):
		for row in frappe.get_list(entry.RULE, filters=dict(filters, company=doc.company, disabled=0),
			fields=["name", "item_code", "uom", "valid_upto", "rule_type"], order_by="valid_from desc, creation desc",
			limit_page_length=0):
			if not row.valid_upto or getdate(row.valid_upto) >= date:
				prices.setdefault((row.item_code, row.uom), row)
	if doc.buying_price_list and frappe.has_permission("Item Price", "read"):
		from custom_filters.quote_pricing import company_specific_prices

		if not company_specific_prices(doc.company):
			for row in frappe.get_list("Item Price", filters=dict(filters, buying=1,
				price_list=doc.buying_price_list, batch_no=["is", "not set"]),
				fields=["item_code", "uom", "price_list_rate", "valid_upto"],
				order_by="valid_from desc, creation desc", limit_page_length=0):
				if not row.valid_upto or getdate(row.valid_upto) >= date:
					# A submitted flat quotation updates the published Item Price.
					# An older fixed formula is still a separate historical version.
					key = (row.item_code, row.uom)
					if key not in prices or prices[key].get("rule_type") == "Fixed Rate":
						prices[key] = row
	return prices


def _fallback_rate(prices, row, stock_uom, total_stock_qty):
	from custom_filters.pricing_formula import evaluate_supplier_rule

	candidate = prices.get((row.item_code, row.uom)) or prices.get((row.item_code, stock_uom))
	if not candidate:
		return None
	factor = 1 if candidate.uom == stock_uom else flt(row.conversion_factor) or 1
	if "price_list_rate" in candidate:
		return flt(candidate.price_list_rate) / factor
	if "rule" not in candidate:
		candidate.rule = frappe.get_doc(entry.RULE, candidate.name)
		candidate.rule.check_permission("read")
	try:
		return evaluate_supplier_rule(candidate.rule, total_stock_qty / factor)["rate"] / factor
	except ValueError:
		# There may be a gap between tiers. Do not erase an existing negotiated rate.
		return None


def _unit_rule(doc, sample, uom, stock_uom, total_stock_qty):
	"""Ask ERPNext for this purchase unit. Quantity breaks use the total in stock units."""
	from erpnext.accounts.doctype.pricing_rule.pricing_rule import get_pricing_rule_for_item

	factor = flt(sample.get("conversion_factor")) or 1
	unit_factor = 1 if uom == stock_uom else factor
	args = frappe._dict(
		doctype=doc.doctype, name=doc.name, parent=doc.name, parenttype=doc.doctype,
		child_docname=sample.name, item_code=sample.item_code, item_group=sample.get("item_group"),
		brand=sample.get("brand"), qty=total_stock_qty / unit_factor, stock_qty=total_stock_qty,
		uom=uom, stock_uom=stock_uom, conversion_factor=unit_factor,
		price_list_rate=flt(sample.get("price_list_rate") or sample.get("rate")) / factor * unit_factor,
		supplier=doc.get("supplier"), supplier_group=doc.get("supplier_group"), transaction_type="buying",
		currency=doc.get("currency"), price_list=doc.get("buying_price_list"), company=doc.get("company"),
		transaction_date=doc.get("transaction_date"), ignore_pricing_rule=doc.get("ignore_pricing_rule"),
	)
	data = get_pricing_rule_for_item(args, doc=doc)
	# ERPNext can report a Rate rule in another currency as matched, but
	# deliberately omits its price. Never reuse the row's old rate in that case.
	if not data.get("has_pricing_rule") or (data.get("pricing_rule_for") == "Rate" and not data.get("price_list_rate")):
		return None
	if unit_factor != 1:
		# _rate_from_rule converts a stock-unit price back into the line's UOM.
		data = dict(data)
		for key in ("price_list_rate", "discount_amount"):
			if data.get(key):
				data[key] = flt(data[key]) / unit_factor
	return data


def _has_supplier_rule(row):
	from custom_filters.quote_pricing import RULE_MARKER, TIER_RULE_MARKER_PREFIXES

	for name in _parse_rule_names(row.get("pricing_rules") or row.get("__aki_previous_rules")):
		if not isinstance(name, str):
			continue
		description = frappe.get_cached_value("Pricing Rule", name, "rule_description") or ""
		if description.startswith((*TIER_RULE_MARKER_PREFIXES, RULE_MARKER + " ")):
			return True
	return False


def build_aggregate_pricing_result(doc, apply_to_doc=False, *, preview=False):
	"""Use the same unit, currency and quantity selection for previews and draft saves."""
	result = {"row_updates": [], "warnings": []}
	groups = _group_rows(doc.get("items", []))
	prices = _supplier_prices(doc, groups) if preview or apply_to_doc else {}
	previous = doc.get_doc_before_save() if apply_to_doc else None
	old = {r.name: r for r in previous.items} if previous else {}
	for (_item_code, stock_uom), rows in groups.items():
		total_stock_qty = sum(flt(row.stock_qty) for row in rows)
		by_unit = defaultdict(list)
		for row in rows:
			if not _manual(row):
				by_unit[row.get("uom") or stock_uom].append(row)
		rules = {}
		for unit, automatic in by_unit.items():
			sample = automatic[0]
			if unit not in rules:
				rules[unit] = _unit_rule(doc, sample, unit, stock_uom, total_stock_qty)
			data = rules[unit]
			if not data and unit != stock_uom and (sample.item_code, unit) not in prices:
				if stock_uom not in rules:
					rules[stock_uom] = _unit_rule(doc, sample, stock_uom, stock_uom, total_stock_qty)
				data = rules[stock_uom]
			if data:
				warnings = _get_rule_warnings(_parse_rule_names(data.get("pricing_rules")))
				if warnings:
					result["warnings"].extend(warnings)
					continue
			else:
				fallback = _fallback_rate(prices, sample, stock_uom, total_stock_qty)
				if fallback:
					data = {"price_list_rate": fallback}
			for row in automatic:
				if not data:
					# Do not erase a legacy/imported rate with no evidence it was automatic.
					prior = old.get(row.name)
					if not (_has_supplier_rule(row) or (prior and _has_supplier_rule(prior))):
						continue
					result.setdefault("unmatched_rows", []).append(row.name)
					result["warnings"].append(_("Row {0}: No matching supplier price. Enter a unit price.").format(cint(row.idx)))
					price_list_rate = discount_percentage = discount_amount = rate = 0
				else:
					price_list_rate, discount_percentage, discount_amount, rate = _rate_from_rule(row, data)
				update = {
					"name": row.name, "item_code": row.item_code, "price_list_rate": price_list_rate,
					"discount_percentage": discount_percentage, "discount_amount": discount_amount, "rate": rate,
					"pricing_rules": (data or {}).get("pricing_rules") or "", "total_stock_qty": total_stock_qty,
				}
				result["row_updates"].append(update)
				if apply_to_doc:
					for field in ("price_list_rate", "discount_percentage", "discount_amount", "rate", "pricing_rules"):
						row.set(field, update[field])
					if not data:
						row.margin_type = ""
						row.margin_rate_or_amount = 0
	return result


@frappe.whitelist()
def preview_aggregate_item_pricing(purchase_order):
	"""Calculate aggregate pricing for an unsaved Purchase Order without writing it."""
	data = frappe.parse_json(purchase_order)
	if not isinstance(data, dict) or data.get("doctype") != "Purchase Order" or cint(data.get("docstatus")):
		frappe.throw(_("Select a draft purchase order."), frappe.PermissionError)
	doc = frappe.get_doc(data)
	if not doc.get("company") or not doc.get("supplier") or doc.get("ignore_pricing_rule"):
		return {"row_updates": [], "warnings": []}
	if doc.is_new() or not doc.name or doc.name.startswith("new-"):
		frappe.has_permission("Purchase Order", "create", throw=True)
	else:
		frappe.get_doc("Purchase Order", doc.name).check_permission("write")
	if "rate" not in get_permitted_fields("Purchase Order Item", parenttype=doc.doctype, permission_type="read"):
		frappe.throw(_("Purchase price entry access is required."), frappe.PermissionError)
	if entry.is_buyer() or not amount_protection.allowed(doc.company, "purchase"):
		entry.require_company(doc.doctype, doc.company)
	else:
		frappe.get_cached_doc("Company", doc.company).check_permission("read")
	entry.check_supplier(doc.supplier, doc.company)
	codes = {row.item_code for row in doc.items if row.item_code}
	if codes:
		visible = frappe.get_list("Item", filters={"name": ["in", sorted(codes)]},
			pluck="name", limit_page_length=0)
		if set(visible) != codes:
			frappe.throw(_("Purchase price entry access is required."), frappe.PermissionError)
	return build_aggregate_pricing_result(doc, preview=True)


def validate_aggregate_item_pricing(doc, method=None):
	if doc.docstatus not in (0, 1) or (doc.docstatus == 1 and doc.get("_action") != "submit"):
		return
	manual = [row for row in doc.get("items") or [] if _manual(row)]
	if not manual and doc.get("ignore_pricing_rule"):
		return
	result = {"row_updates": [], "warnings": []}
	if not doc.get("ignore_pricing_rule"):
		result = build_aggregate_pricing_result(doc, apply_to_doc=True)
		if doc.docstatus == 1:
			if result.get("unmatched_rows"):
				frappe.throw("<br>".join(result["warnings"]))
			previous = doc.get_doc_before_save()
			prior = {row.name: row for row in previous.items} if previous else {}
			for update in result["row_updates"]:
				row = prior.get(update["name"])
				if row and flt(row.rate, row.precision("rate")) != update["rate"]:
					frappe.throw(_("Supplier prices changed. Save and review this purchase order before submitting."))
	for row in manual:
		_apply_manual(row)
	if result["row_updates"] or manual:
		updated = {u["name"] for u in result["row_updates"]} | {r.name for r in manual}
		doc.set("pricing_rules", [r for r in doc.get("pricing_rules") or [] if r.child_docname not in updated])
		for row in doc.items:
			if row.name in updated and row.pricing_rules:
				doc.set_pricing_rule_details(row, {"pricing_rules": row.pricing_rules})
		# DocType validate runs before this hook, so its totals still reflect the old prices.
		doc.calculate_taxes_and_totals()
		doc.set_total_in_words()
		doc.validate_non_invoice_documents_schedule()
	if result["warnings"]:
		frappe.msgprint("<br>".join(result["warnings"]), indicator="orange", title=_("阶梯报价提示"))


def _summarize_arrivals(order_items, order_fields):
	summary = []
	for row in order_items:
		result = {"purchase_order_item": row.name}
		result.update({key: row.get(key) for key in ("item_code", "item_name", "uom") if key in order_fields})
		if "rate" in order_fields:
			result["rate"] = flt(row.rate)
		if "qty" in order_fields:
			result["ordered_qty"] = flt(row.qty)
		if "received_qty" in order_fields:
			# ERPNext records the received quantity on the order in its own UOM.
			result["received_qty"] = flt(row.received_qty)
			if "ordered_qty" in result:
				result["remaining_qty"] = max(result["ordered_qty"] - result["received_qty"], 0)
		summary.append(result)
	return summary


def _readable_fields(doctype, parenttype=None):
	return set(get_permitted_fields(doctype, parenttype=parenttype, permission_type="read")) - {
		df.fieldname for df in frappe.get_meta(doctype).get_masked_fields()
	}


def _arrival_item_fields(doctype, company):
	meta = frappe.get_meta(doctype)
	table = meta.get_field("items")
	if table.permlevel and table.permlevel not in meta.get_permlevel_access("read"):
		return set()
	fields = _readable_fields(table.options, parenttype=doctype)
	if not amount_protection.allowed(company, "purchase"):
		fields -= {"rate", "amount"}
	return fields


def _readable_receipt_arrivals(order, fields):
	from client_akivision.utils.auto_draft_read import _apply_document_read

	if "purchase_order" not in fields:
		return []
	doctype = "Purchase Receipt"
	header_fields = ["name"]
	if "posting_date" in _readable_fields(doctype):
		header_fields.append("posting_date")
	receipts = frappe.qb.get_query(
		doctype,
		fields=header_fields,
		filters={"docstatus": 1, "company": order.company},
		ignore_permissions=False,
	)
	# Read access to an order does not grant access to its receipts or their warehouses.
	receipts = _apply_document_read(receipts, doctype, frappe.session.user).as_("visible_receipts")
	line = frappe.qb.DocType("Purchase Receipt Item")
	columns = ("purchase_order_item", "item_code", "item_name", "qty", "uom", "rate", "amount", "warehouse")
	query = (
		frappe.qb.from_(line)
		.join(receipts)
		.on(receipts.name == line.parent)
		.select(receipts.name.as_("purchase_receipt"), *(line[key] for key in columns if key in fields))
		.where((line.purchase_order == order.name) & (line.parenttype == doctype) & (line.parentfield == "items"))
	)
	if "posting_date" in header_fields:
		query = query.select(receipts.posting_date).orderby(receipts.posting_date, order=Order.desc)
	return query.orderby(line.parent, order=Order.desc).orderby(line.idx).run(as_dict=True)


@frappe.whitelist()
def get_actual_arrival_summary(purchase_order: str):
	"""Return readable receipt rows and the purchase order's readable progress."""
	if not purchase_order:
		frappe.throw(_("缺少采购订单。"))
	order = frappe.get_doc("Purchase Order", purchase_order)
	order.check_permission("read")
	order_fields = _arrival_item_fields(order.doctype, order.company)
	receipt_fields = set()
	if frappe.has_permission("Purchase Receipt", "read"):
		receipt_fields = _arrival_item_fields("Purchase Receipt", order.company)

	arrivals = _readable_receipt_arrivals(order, receipt_fields)
	summary = _summarize_arrivals(order.items, order_fields) if order_fields else []
	return {"arrivals": arrivals, "summary": summary}
