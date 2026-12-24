"""Purchase Comparison: MR entry point, basket comparison, and PO draft creation.

The pricing engine is reused from the Purchase Recommendation report module so
report and document stay consistent.
"""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, today

from erpnext.stock.get_item_details import get_conversion_factor

from custom_filters.pricing_formula import evaluate_supplier_rule, get_active_rule
from custom_filters.quote_pricing import TIER_RULE_MARKER_PREFIXES

from client_akivision.client_akivision.report.purchase_recommendation import (
	purchase_recommendation as engine,
)
from client_akivision.utils.purchase_order_draft import _add_item_to_supplier_po_draft, run_purchase_draft_transaction

COMPARISON_DOCTYPE = "Purchase Comparison"


@frappe.whitelist()
def create_from_material_request(mr_name):
	"""Create (or reopen) a Purchase Comparison for a Material Request. Idempotent."""
	mr = frappe.get_doc("Material Request", mr_name)
	if mr.get("custom_aki_supply_demand"):
		from client_akivision.utils.supply_stock import lock_company
		mr.check_permission("read")
		lock_company(mr.company)
	existing = frappe.db.get_value(
		COMPARISON_DOCTYPE,
		{"material_request": mr_name, "status": ("!=", "PO Created"), "docstatus": ("<", 2)},
		"name", order_by="creation desc,name desc", for_update=bool(mr.get("custom_aki_supply_demand")),
	)
	if existing:
		comparison = frappe.get_doc(COMPARISON_DOCTYPE, existing)
		preferred_supplier = frappe.db.get_value("Material Request", mr_name, "custom_preferred_supplier")
		if not mr.get("custom_aki_supply_demand") and comparison.get("custom_preferred_supplier") != preferred_supplier:
			comparison.db_set("custom_preferred_supplier", preferred_supplier or None, update_modified=False)
		return comparison.name

	if mr.docstatus == 2:
		frappe.throw(_("The selected Material Request is cancelled."))
	if mr.docstatus != 1:
		frappe.throw(_("Please submit the Material Request before comparing suppliers."))
	if mr.material_request_type != "Purchase":
		frappe.throw(_("Supplier comparison is only available for Purchase Material Requests."))
	if mr.get("custom_purchase_scene") == "零星采购":
		frappe.throw(_("Supplier comparison is not available for miscellaneous purchase requests."))

	doc = frappe.get_doc(
		{
			"doctype": COMPARISON_DOCTYPE,
			"company": mr.company,
			"date": getdate(),
			"status": "Draft",
			"material_request": mr_name,
		}
	)
	doc.custom_preferred_supplier = mr.get("custom_preferred_supplier")
	for row in mr.items:
		if not row.item_code:
			continue
		remaining_qty = _remaining_mr_qty(row, mr)
		if remaining_qty <= 0:
			continue
		doc.append(
			"items",
			{
				"item_code": row.item_code,
				"item_name": row.item_name,
				"qty": remaining_qty,
				"uom": row.uom,
				"warehouse": row.get("warehouse"),
				"material_request_item": row.name,
			},
		)
	if not doc.items:
		frappe.throw(_("The selected Material Request has no items."))

	run_comparison(doc)
	doc.insert()
	return doc.name


@frappe.whitelist()
def get_material_request_comparison(mr_name):
	"""Return the current comparison rows for display on a submitted Material Request."""
	from client_akivision.utils.source_line_display import fields_readable

	mr = frappe.get_doc("Material Request", mr_name)
	mr.check_permission("read")
	comparison_name = create_from_material_request(mr_name)
	doc = frappe.get_doc(COMPARISON_DOCTYPE, comparison_name)
	doc.check_permission("read")
	sources = set()
	if (
		doc.material_request == mr.name
		and doc.company == mr.company
		and fields_readable(doc, "material_request", table="rows", line_fields=("material_request_item", "item_code"))
		and fields_readable(doc, table="items", line_fields=("material_request_item", "item_code"))
		and fields_readable(mr, table="items", line_fields=("item_code",))
	):
		sources = {(row.name, row.item_code) for row in mr.items} & {
			(row.material_request_item, row.item_code) for row in doc.items
		}
	return {
		"comparison": doc.name,
		"preferred_supplier": doc.get("custom_preferred_supplier"),
		"rows": [
			{
				"item_code": row.item_code,
				"item_name": row.item_name,
				"supplier": row.supplier,
				"supplier_name": row.supplier_name,
				"demanded_qty": row.demanded_qty,
				"recommended_qty": row.recommended_qty,
				"recommended_rate": row.recommended_rate,
				"recommended_total": row.recommended_total,
				"price_source": row.price_source,
				"supplier_quotation": row.get("supplier_quotation"),
				"is_best_item": row.is_best_item,
				"selected": row.selected,
				**({
					"material_request_item": row.material_request_item,
					"material_request_item_verified": cint(row.get("material_request_item_verified")),
				} if (row.material_request_item, row.item_code) in sources else {}),
			}
			for row in doc.get("rows", [])
		],
	}


@frappe.whitelist()
def run_comparison_for(comparison_name):
	"""Re-run the comparison on a saved document (clears and refills the rows).

	When the demand list is empty but a source (Material Request / BOM) is set,
	the source items are pulled automatically first.
	"""
	doc = frappe.get_doc(COMPARISON_DOCTYPE, comparison_name)
	doc.check_permission("write")
	fetched = 0
	if not doc.get("items") and (doc.material_request or doc.bom):
		fetched = _fetch_source_items(doc)
	elif doc.material_request:
		_sync_remaining_mr_items(doc)
	unquoted_items = run_comparison(doc)
	doc.save()
	return {
		"unquoted_items": unquoted_items,
		"row_count": len(doc.get("rows", [])),
		"fetched": fetched,
	}


def run_comparison(doc, *, for_supply_plan=False):
	"""Fill the comparison rows from the demand items via the report engine.

	Only supplier rows with an actual price source are stored; the best-priced
	row per item is pre-selected and flagged. Returns item codes with no quote.
	"""
	if doc.material_request and not for_supply_plan:
		_sync_remaining_mr_items(doc)
	items = [
		{
			"item_code": row.item_code,
			"item_name": row.item_name,
			"qty": flt(row.qty),
			"uom": row.uom,
			"material_request_item": row.material_request_item,
		}
		for row in doc.get("items", [])
	]
	doc.set("rows", [])
	doc.set("supplier_summary", [])
	if not items:
		doc.status = "Draft"
		return []

	on_date = getdate(today())
	company_currency = (
		frappe.get_cached_value("Company", doc.company, "default_currency") if doc.company else None
	)
	item_codes = [item["item_code"] for item in items]
	rules_by_item = engine._get_tier_rules_by_item(item_codes, doc.company, on_date)
	quotes = engine._get_quotation_rows_by_item(item_codes, company=doc.company, currency=company_currency, on_date=on_date)
	prices = engine._get_item_prices_by_item(item_codes, on_date, stock_currency=company_currency)
	# Historical transaction rates do not authorize an automatic purchase.
	po_rates = {} if for_supply_plan else engine._get_po_rates_by_item(item_codes)
	suppliers = engine._get_suppliers_universe(rules_by_item, quotes, prices)
	formula_suppliers = _get_formula_supplier_names(item_codes, doc.company, on_date)
	for supplier in frappe.get_all(
		"Supplier",
		filters={"name": ("in", list(formula_suppliers))},
		fields=["name", "supplier_name", "supplier_group", "payment_terms"],
	):
		suppliers[supplier.name] = supplier

	unquoted_items = []
	item_rows_by_index = {}
	for item_index, item in enumerate(items):
		item_rows = []
		code = item["item_code"]
		stock_uom = frappe.get_cached_value("Item", code, "stock_uom")
		unit = item["uom"] or stock_uom
		factor = get_conversion_factor(code, unit)["conversion_factor"] if unit != stock_uom else 1
		rules = [r for r in rules_by_item.get(code, []) if (r.uom or stock_uom) == unit]
		stock_rules = [r for r in rules_by_item.get(code, []) if not r.uom or r.uom == stock_uom]
		for name, supplier in suppliers.items():
			formula = comparison_formula(code, name, doc.company, on_date, item["qty"], unit, rules=rules)
			if formula:
				row_data = _build_formula_supplier_row(formula, supplier, item, company_currency)
			else:
				# Quote and Item Price fallbacks are in stock units. Prefer an
				# exact purchase-unit rule, then convert both quantity and rate once.
				exact = unit != stock_uom and any(
					r.supplier == name and r.currency == company_currency for r in rules
				)
				scale = 1 if exact else factor
				row_data = engine._build_supplier_row(
					name, supplier, code, item["qty"] * scale, rules if exact else stock_rules,
					None if exact else quotes.get((code, name)), None if exact else prices.get((code, name)),
					po_rates.get((code, name)), company_currency, on_date,
				)
				if for_supply_plan and row_data.get("price_source") == _("Supplier Quotation"):
					quote = quotes[(code, name)]
					eligible = [r for r in quote["rows"] if flt(r.rate) == flt(row_data["recommended_rate"])
						and (len(quote["rows"]) == 1 or flt(r.qty) <= flt(row_data["recommended_qty"]))]
					if eligible:
						source = max(eligible, key=lambda r: flt(r.qty))
						row_data.update(supplier_quotation=source.quotation, quote_valid_till=source.valid_till)
				if scale != 1:
					for field in ("demanded_qty", "recommended_qty", "min_order_qty", "baseline_qty"):
						if row_data.get(field) is not None:
							row_data[field] /= scale
					for field in ("direct_rate", "recommended_rate"):
						if row_data.get(field) is not None:
							row_data[field] *= scale
			if row_data.get("price_source") and row_data.get("recommended_total") is not None:
				item_rows.append(row_data)

		if not item_rows:
			unquoted_items.append(item["item_code"])
			continue

		item_rows.sort(
			key=lambda row: (
				row["recommended_total"] is None,
				row["recommended_total"] if row["recommended_total"] is not None else 0,
				row["supplier"],
			)
		)
		item_rows_by_index[item_index] = item_rows

	# Prefer one supplier only when it has a valid price for every demand row.
	supplier_totals = {}
	supplier_indexes = {}
	for item_index, item_rows in item_rows_by_index.items():
		for row_data in item_rows:
			supplier = row_data["supplier"]
			supplier_indexes.setdefault(supplier, set()).add(item_index)
			supplier_totals[supplier] = supplier_totals.get(supplier, 0) + flt(row_data["recommended_total"])
	full_indexes = set(range(len(items)))
	full_suppliers = [supplier for supplier, indexes in supplier_indexes.items() if indexes == full_indexes]
	preferred_supplier = None
	preferred_suppliers = set()
	if full_suppliers:
		preferred_supplier = sorted(full_suppliers, key=lambda supplier: (supplier_totals[supplier], supplier))[0]
		preferred_suppliers.add(preferred_supplier)
	else:
		# When no supplier covers every item, suppliers with the same coverage
		# set compete as a basket; keep only the cheapest supplier for each set.
		coverage_groups = {}
		for supplier, indexes in supplier_indexes.items():
			coverage_groups.setdefault(frozenset(indexes), []).append(supplier)
		for suppliers_in_group in coverage_groups.values():
			winner = sorted(suppliers_in_group, key=lambda supplier: (supplier_totals[supplier], supplier))[0]
			preferred_suppliers.add(winner)

	for supplier in sorted(supplier_indexes):
		coverage_count = len(supplier_indexes[supplier])
		doc.append("supplier_summary", {
			"supplier": supplier,
			"coverage_count": coverage_count,
			"coverage_rate": coverage_count * 100 / len(items),
			"recommended_total": supplier_totals[supplier],
			"full_coverage": 1 if coverage_count == len(items) else 0,
			"is_preferred": 1 if supplier in preferred_suppliers else 0,
		})

	for item_index, item_rows in item_rows_by_index.items():
		item = items[item_index]
		source = item["material_request_item"]
		candidate_suppliers = [row["supplier"] for row in item_rows if row["supplier"] in preferred_suppliers]
		selected_supplier = sorted(candidate_suppliers, key=lambda supplier: (supplier_totals[supplier], supplier))[0] if candidate_suppliers else item_rows[0]["supplier"]
		for row_data in item_rows:
			row = doc.append(
				"rows",
				{
					"selected": 1 if row_data["supplier"] == selected_supplier else 0,
					"material_request_item": source,
					"is_best_item": 1 if row_data["supplier"] == selected_supplier else 0,
					"item_code": item["item_code"],
					"item_name": item["item_name"],
					"supplier": row_data["supplier"],
					"supplier_name": row_data["supplier_name"],
					"price_source": row_data["price_source"],
					"demanded_qty": item["qty"],
					"recommended_qty": row_data["recommended_qty"],
					"recommended_rate": row_data["recommended_rate"],
					"recommended_total": row_data["recommended_total"],
					"order_qty": row_data["recommended_qty"],
					"order_total": (
						flt(row_data["recommended_qty"]) * flt(row_data["recommended_rate"])
						if row_data["recommended_qty"] is not None and row_data["recommended_rate"] is not None
						else None
					),
					"direct_total": row_data["direct_total"],
					"savings": row_data["savings"],
					"min_order_qty": row_data["min_order_qty"],
					"quote_valid_till": row_data["quote_valid_till"],
					"quote_expired": (
						1
						if row_data.get("quote_valid_till") and getdate(row_data["quote_valid_till"]) < on_date
						else 0
					),
					"payment_terms": row_data["payment_terms"],
					"item_supplier_pricing_rule": row_data.get("item_supplier_pricing_rule"),
					"supplier_quotation": row_data.get("supplier_quotation"),
					"pricing_rule_type": row_data.get("pricing_rule_type"),
					"pricing_formula": row_data.get("pricing_formula"),
					"matched_tier": row_data.get("matched_tier"),
					"calculation_qty": row_data.get("calculation_qty"),
					"source_currency": row_data.get("source_currency"),
					"calculated_at": row_data.get("calculated_at"),
					"note": row_data["note"],
				},
			)
			row.flags.verified_material_request_item = source

	doc.status = "Compared" if doc.get("rows") else "Draft"
	return unquoted_items


@frappe.whitelist()
def fetch_source_items(comparison_name):
	"""Replace the demand items from the linked Material Request or BOM.

	Clears comparison rows and resets the status to Draft so the comparison is
	re-run against the fresh demand list.
	"""
	doc = frappe.get_doc(COMPARISON_DOCTYPE, comparison_name)
	doc.check_permission("write")
	if doc.status == "PO Created":
		frappe.throw(_("This comparison has already generated Purchase Orders."))
	count = _fetch_source_items(doc)
	doc.save()
	return count


def _fetch_source_items(doc):
	"""Pull demand items from the document's Material Request or BOM. Returns the count."""
	items = []
	if doc.material_request:
		mr = frappe.get_doc("Material Request", doc.material_request)
		if mr.docstatus == 2:
			frappe.throw(_("The selected Material Request is cancelled."))
		if mr.material_request_type != "Purchase":
			frappe.throw(_("Supplier comparison is only available for Purchase Material Requests."))
		if mr.get("custom_purchase_scene") == "零星采购":
			frappe.throw(_("Supplier comparison is not available for miscellaneous purchase requests."))
		for row in mr.items:
			if not row.item_code:
				continue
			remaining_qty = _remaining_mr_qty(row, mr)
			if remaining_qty <= 0:
				continue
			items.append(
				{
					"item_code": row.item_code,
					"item_name": row.item_name,
					"qty": remaining_qty,
					"uom": row.uom,
					"warehouse": row.get("warehouse"),
					"material_request_item": row.name,
				}
			)
	elif doc.bom:
		bom_items, error = engine._get_basket_items(
			frappe._dict({"compare_by": "BOM", "bom": doc.bom, "bom_qty": doc.bom_qty})
		)
		if error:
			frappe.throw(error)
		items = bom_items
	else:
		frappe.throw(_("Please set a Material Request or a BOM first."))

	if not items:
		frappe.throw(_("The source document has no items."))

	doc.set("items", [])
	for item in items:
		doc.append("items", item)
	doc.set("rows", [])
	doc.status = "Draft"
	return len(doc.get("items", []))


def _remaining_mr_qty(row, mr=None):
	"""Return the un-ordered quantity in the Material Request row's UOM."""
	conversion = flt(row.get("conversion_factor")) or 1
	stock_qty = flt(row.get("stock_qty")) or flt(row.get("qty")) * conversion
	ordered_qty = flt(row.get("ordered_qty"))
	if mr and mr.get("custom_aki_supply_demand"):
		from client_akivision.utils.supply_buying import ordered_rows
		ordered_qty = sum(flt(r.stock_qty) for r in ordered_rows(row.name))
	return max(flt(stock_qty - ordered_qty) / conversion, 0)


def _get_formula_supplier_names(item_codes, company, on_date):
	filters = {
		"item_code": ("in", item_codes),
		"disabled": 0,
		"valid_from": ("<=", on_date),
	}
	if company:
		filters["company"] = ("in", ["", company])
	rows = frappe.get_all(
		"Item Supplier Pricing Rule", filters=filters, fields=["supplier", "valid_upto"]
	)
	return {row.supplier for row in rows if not row.valid_upto or getdate(row.valid_upto) >= on_date}


def comparison_formula(item_code, supplier, company, on_date, qty, uom, *, rules=None):
	"""Use a formula only for this demand unit and while no published quotation takes priority."""
	stock_uom = frappe.get_cached_value("Item", item_code, "stock_uom")
	uom = uom or stock_uom
	currency = frappe.get_cached_value("Company", company, "default_currency") if company else None
	rule = get_active_rule(item_code, supplier, company, on_date, uom=uom, currency=currency)
	if not rule:
		return None
	if rules is None:
		rules = engine._get_tier_rules_by_item([item_code], company, getdate(on_date)).get(item_code, [])
	tiers = engine._normalize_tiers([
		r for r in rules if r.supplier == supplier and r.currency == rule.currency and (r.uom or stock_uom) == uom
	])
	hit = engine._hit_tier(tiers, qty)
	if hit and hit["rule_description"].startswith(TIER_RULE_MARKER_PREFIXES):
		return None
	return rule


def _build_formula_supplier_row(rule, supplier, item, company_currency):
	if company_currency and rule.currency != company_currency:
		return {"supplier": supplier.name, "supplier_name": supplier.supplier_name, "price_source": "", "recommended_total": None}
	try:
		result = evaluate_supplier_rule(rule, item["qty"])
	except ValueError:
		return {"supplier": supplier.name, "supplier_name": supplier.supplier_name, "price_source": "", "recommended_total": None}
	recommended_qty = result["calculation_qty"]
	direct = evaluate_supplier_rule(rule, item["qty"])
	return {
		"supplier": supplier.name,
		"supplier_name": supplier.supplier_name,
		"price_source": _("Supplier Formula"),
		"demanded_qty": item["qty"],
		"recommended_qty": recommended_qty,
		"recommended_rate": result["rate"],
		"recommended_total": result["total"],
		"direct_total": direct["total"],
		"savings": direct["total"] - result["total"],
		"min_order_qty": rule.minimum_order_qty,
		"quote_valid_till": rule.valid_upto,
		"payment_terms": supplier.payment_terms,
		"note": "",
		"item_supplier_pricing_rule": rule.name,
		"supplier_quotation": rule.source_supplier_quotation,
		"pricing_rule_type": rule.rule_type,
		"pricing_formula": result["formula"],
		"matched_tier": result["matched_tier"],
		"calculation_qty": result["calculation_qty"],
		"source_currency": result["source_currency"],
		"calculated_at": result["calculated_at"],
	}


def _sync_remaining_mr_items(doc):
	"""Refresh saved comparison demand from the linked MR before re-comparing."""
	mr = frappe.get_doc("Material Request", doc.material_request)
	remaining = {row.name: _remaining_mr_qty(row, mr) for row in mr.items if row.item_code}
	kept = []
	for row in doc.get("items", []):
		if row.material_request_item in remaining:
			qty = remaining[row.material_request_item]
			if qty <= 0:
				continue
			row.qty = qty
		kept.append(row)
	doc.set("items", kept)


@frappe.whitelist()
def create_po_drafts(comparison_name):
	"""Create PO drafts from the selected comparison rows.

	Rows are merged into each supplier's open draft PO (see purchase_order_draft);
	MR line references are carried over so the Material Request tracks ordering.
	"""
	return run_purchase_draft_transaction(_create_po_drafts, comparison_name)


def _create_po_drafts(comparison_name):
	doc = frappe.get_doc(COMPARISON_DOCTYPE, comparison_name)
	doc.check_permission("write")
	if (doc.material_request and frappe.get_meta("Material Request").has_field("custom_aki_supply_demand")
		and frappe.db.get_value("Material Request", doc.material_request, "custom_aki_supply_demand")):
		from client_akivision.utils.supply_buying import handle_request
		suppliers = {r.supplier for r in doc.rows if r.selected}
		supplier = doc.get("custom_preferred_supplier") or (suppliers.pop() if len(suppliers) == 1 else None)
		if not supplier:
			frappe.throw(_("Confirm a supplier on the request or supplier comparison."))
		return handle_request(doc.material_request, selected_supplier=supplier, comparison_name=doc.name)

	# The consolidation page locks requests before comparisons and purchase allocations.
	request_name = doc.material_request
	if request_name:
		frappe.db.get_value("Material Request", request_name, "name", for_update=True)
	doc = frappe.get_doc(COMPARISON_DOCTYPE, comparison_name, for_update=True)
	doc.check_permission("write")
	if doc.material_request != request_name:
		frappe.throw(_("Refresh the supply plan before selecting a source."))
	if doc.status == "PO Created" and doc.purchase_orders:
		return [name.strip() for name in doc.purchase_orders.split(",") if name.strip()]

	rows = [row for row in doc.get("rows", []) if row.selected]
	preferred_supplier = doc.get("custom_preferred_supplier")
	if preferred_supplier:
		preferred_rows = [row for row in doc.get("rows", []) if row.supplier == preferred_supplier]
		if preferred_rows:
			rows = preferred_rows
		else:
			frappe.throw(_("预选供应商 {0} 没有有效的比价结果，请重新比价或清空预选供应商。" ).format(preferred_supplier))
	if not rows:
		frappe.throw(_("Please select at least one comparison row."))

	from client_akivision.utils.supplier_purchase_consolidation import (
		remaining_shortage_order_qty,
		shortage_order_quantities,
	)
	from client_akivision.utils.supply_stock import EPSILON

	request_items, shortage_items = _order_request_items(doc)
	order_rows, skipped = _prepare_order_rows(doc, rows, request_items)
	existing_orders, ordered, batches = shortage_order_quantities(shortage_items, shortage_items, lock=True)
	covered_rows = set()
	purchase_orders = []
	for row, qty, demand, mr_item in order_rows:
		unit = {}
		if shortage_items:
			request_item = shortage_items.get(mr_item)
			if not request_item or request_item.item_code != row.item_code:
				frappe.throw(_("Refresh the supply plan before selecting a source."))
			if demand and demand.uom and demand.uom != request_item.uom:
				frappe.throw(_("The comparison unit does not match the purchase request."))
			conversion = flt(request_item.conversion_factor) or 1
			batch = (mr_item, doc.name, row.supplier)
			qty = remaining_shortage_order_qty(
				flt(request_item.stock_qty), conversion, qty, ordered[mr_item], batches[batch]
			)
			if qty <= EPSILON:
				covered_rows.add(mr_item)
				continue
			unit = {"uom": request_item.uom, "conversion_factor": conversion}

		elif demand and demand.uom and demand.uom != frappe.get_cached_value("Item", row.item_code, "stock_uom"):
			unit = {"uom": demand.uom, **get_conversion_factor(row.item_code, demand.uom)}

		verified_rate = _verify_formula_row(row, qty, doc.company, unit.get("uom"))
		result = _add_item_to_supplier_po_draft(
			supplier=row.supplier,
			item_code=row.item_code,
			qty=qty,
			rate=verified_rate,
			company=doc.company,
			payment_terms=row.payment_terms,
			material_request=doc.material_request,
			material_request_item=mr_item,
			purchase_comparison=doc.name,
			warehouse=demand.get("warehouse") if demand else None,
			supplier_quotation=row.get("supplier_quotation"),
			preferred_supplier=preferred_supplier,
			material_request_source=doc.material_request,
			generated_shortage=bool(shortage_items),
			**unit,
		)
		if shortage_items:
			ordered[mr_item] += qty * conversion
			batches[batch] += qty * conversion
		if result["purchase_order"] not in purchase_orders:
			purchase_orders.append(result["purchase_order"])

	if skipped:
		frappe.msgprint(_("Rows without a recommended price were skipped: {0}").format(", ".join(skipped)))
	if not purchase_orders:
		if covered_rows:
			existing_names = sorted({
				order.name for order in existing_orders if order.request_row in covered_rows and flt(order.stock_qty) > 0
			})
			if readable := [name for name in existing_names if frappe.has_permission("Purchase Order", "read", doc=name)]:
				return readable
			frappe.throw(_("Existing purchase orders already cover this request quantity."))
		frappe.throw(_("No Purchase Order could be created from the selected rows."))

	doc.db_set("purchase_orders", ", ".join(purchase_orders))
	doc.db_set("status", "PO Created")
	return purchase_orders


def _prepare_order_rows(comparison, rows, request_items):
	demand_by_item = defaultdict(list)
	for demand in comparison.items:
		demand_by_item[demand.item_code].append(demand)
	prepared, skipped = [], []
	for row in rows:
		qty = flt(row.get("order_qty")) or flt(row.recommended_qty)
		if qty <= 0 or row.recommended_rate is None:
			skipped.append(f"{row.item_code} / {row.supplier}")
			continue
		candidates = demand_by_item[row.item_code]
		ref = row.material_request_item
		matches = [d for d in candidates if d.material_request_item == ref] if ref else candidates
		demand = matches[-1] if matches else None
		if not comparison.material_request:
			prepared.append((row, qty, demand or (candidates[-1] if candidates else None), None))
			continue
		source = ref or (demand and demand.material_request_item)
		if (
			(len(candidates) > 1 and not (ref and cint(row.get("material_request_item_verified"))))
			or (ref and len(matches) != 1)
			or (source and (source not in request_items or request_items[source].item_code != row.item_code))
		):
			frappe.throw(_("Run the comparison again to verify the source row for item {0}.").format(row.item_code))
		prepared.append((row, qty, demand, source))
	return prepared, skipped


def _order_request_items(comparison):
	if not comparison.material_request:
		return {}, {}
	request = frappe.get_doc("Material Request", comparison.material_request, for_update=True)
	items = {row.name: row for row in request.items if row.item_code}
	if request.company != comparison.company:
		frappe.throw(_("Refresh the supply plan before selecting a source."))
	if not cint(request.get("custom_production_shortage_request")):
		return items, {}
	request.check_permission("read")
	if request.docstatus != 1 or request.material_request_type != "Purchase":
		frappe.throw(_("Refresh the supply plan before selecting a source."))
	return items, items


@frappe.whitelist()
def recalculate_comparison_row(comparison_name, row_name, order_qty):
	"""Re-evaluate one formula-priced row after the intended order quantity changes."""
	doc = frappe.get_doc(COMPARISON_DOCTYPE, comparison_name)
	doc.check_permission("write")
	row = next((candidate for candidate in doc.rows if candidate.name == row_name), None)
	if not row:
		frappe.throw(_("Comparison row not found."))
	qty = flt(order_qty)
	if qty <= 0:
		frappe.throw(_("Order quantity must be greater than zero."))
	if not row.item_supplier_pricing_rule:
		row.order_qty = qty
		row.order_total = qty * flt(row.recommended_rate)
		doc.save()
		return {"order_qty": qty, "recommended_rate": row.recommended_rate, "order_total": row.order_total}

	demand = next((d for d in doc.items if d.item_code == row.item_code and d.material_request_item == row.material_request_item), None)
	rule = comparison_formula(row.item_code, row.supplier, doc.company, doc.date, qty, demand and demand.uom)
	if not rule or rule.name != row.item_supplier_pricing_rule:
		frappe.throw(_("The supplier pricing rule has changed. Please run the comparison again."))
	result = evaluate_supplier_rule(rule, qty)
	row.order_qty = result["calculation_qty"]
	row.recommended_qty = result["calculation_qty"]
	row.recommended_rate = result["rate"]
	row.recommended_total = result["total"]
	row.order_total = result["total"]
	row.matched_tier = result["matched_tier"]
	row.calculation_qty = result["calculation_qty"]
	row.pricing_formula = result["formula"]
	row.calculated_at = result["calculated_at"]
	_rebuild_supplier_summary(doc)
	doc.save()
	return {
		"order_qty": row.order_qty,
		"recommended_rate": row.recommended_rate,
		"order_total": row.order_total,
		"matched_tier": row.matched_tier,
	}


def _verify_formula_row(row, qty, company, uom=None):
	if not row.item_supplier_pricing_rule:
		return row.recommended_rate
	rule = comparison_formula(row.item_code, row.supplier, company, today(), qty, uom)
	if not rule or rule.name != row.item_supplier_pricing_rule:
		frappe.throw(_("Pricing for {0} / {1} has changed. Run supplier comparison again.").format(row.item_code, row.supplier))
	result = evaluate_supplier_rule(rule, qty)
	if abs(flt(result["rate"]) - flt(row.recommended_rate)) > 0.000001 or abs(flt(result["calculation_qty"]) - flt(qty)) > 0.000001:
		frappe.throw(_("Pricing for {0} / {1} changed to quantity {2} at rate {3}. Run supplier comparison again.").format(row.item_code, row.supplier, result["calculation_qty"], result["rate"]))
	return result["rate"]


def _rebuild_supplier_summary(doc):
	totals = {}
	coverage = {}
	item_count = len(doc.items)
	for row in doc.rows:
		totals[row.supplier] = totals.get(row.supplier, 0) + flt(row.order_total or row.recommended_total)
		coverage.setdefault(row.supplier, set()).add(row.item_code)
	doc.set("supplier_summary", [])
	full = [supplier for supplier, items in coverage.items() if len(items) == item_count]
	preferred = min(full, key=lambda supplier: (totals[supplier], supplier)) if full else None
	for supplier in sorted(coverage):
		count = len(coverage[supplier])
		doc.append("supplier_summary", {"supplier": supplier, "coverage_count": count, "coverage_rate": count * 100 / item_count if item_count else 0, "recommended_total": totals[supplier], "full_coverage": count == item_count, "is_preferred": supplier == preferred})


@frappe.whitelist()
def create_rfq(comparison_name, suppliers):
	"""Create a Request for Quotation for the comparison's unquoted items."""
	doc = frappe.get_doc(COMPARISON_DOCTYPE, comparison_name)
	doc.check_permission("write")
	if isinstance(suppliers, str):
		suppliers = frappe.parse_json(suppliers)
	suppliers = [supplier for supplier in (suppliers or []) if supplier]
	if not suppliers:
		frappe.throw(_("Please select at least one supplier."))

	unquoted = _get_unquoted_items(doc)
	if not unquoted:
		frappe.throw(_("No unquoted items to request for quotation."))

	rfq = frappe.get_doc(
		{
			"doctype": "Request for Quotation",
			"company": doc.company,
			"transaction_date": getdate(),
			"status": "Draft",
			"subject": _("Request for quotation of unquoted items ({0})").format(doc.name),
			"suppliers": [{"supplier": supplier} for supplier in suppliers],
			"items": [_rfq_item(doc, item) for item in unquoted],
		}
	)
	rfq.insert()
	return rfq.name


def _get_unquoted_items(doc):
	"""Demand items that no comparison row priced."""
	quoted = {row.item_code for row in doc.get("rows", [])}
	return [row for row in doc.get("items", []) if row.item_code not in quoted]


def _rfq_item(doc, item):
	stock_uom = item.get("uom") or frappe.db.get_value("Item", item.item_code, "stock_uom")
	return {
		"item_code": item.item_code,
		"qty": flt(item.qty),
		"uom": stock_uom,
		"stock_uom": stock_uom,
		"conversion_factor": 1,
		"schedule_date": getdate(),
		"material_request": doc.material_request or None,
		"material_request_item": item.get("material_request_item") or None,
	}


# Dashboard connections
# ---------------------


def get_material_request_dashboard(data):
	"""Show linked Purchase Comparisons on the Material Request connections panel."""
	data.transactions.append({"label": _("Purchase Comparison"), "items": ["Purchase Comparison"]})
	return data


def get_purchase_comparison_dashboard(data):
	"""Show generated Purchase Orders on the Purchase Comparison connections panel."""
	data.transactions.append({"label": _("Purchase Orders"), "items": ["Purchase Order"]})
	return data
