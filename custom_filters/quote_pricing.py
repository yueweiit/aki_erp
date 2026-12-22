"""Sync quantity-tier Pricing Rules from supplier quotations.

When a quotation (or a Supplier Quote Import) prices the same item at multiple
quantities (price breaks), each break becomes one buying Pricing Rule so ERPNext
native picking, the Purchase Recommendation report, and the Purchase Comparison
document all share the same tiered prices.
"""

import frappe
from frappe import _
from frappe.utils import flt, getdate, today

# Marker written to auto-generated rules' rule_description: "<marker> <doc name>".
# New rules use TIER_RULE_MARKER; older imports used the legacy marker, which is
# still recognized so deployed rules keep being maintained.
RULE_MARKER = "由物料供应商报价规则生成"
TIER_RULE_MARKER = "由供应商报价生成"
TIER_RULE_MARKER_PREFIXES = ("由供应商报价导入", "由供应商报价生成")


def company_specific_prices(company):
	"""Item Price has no company field. Do not share a company's quote across a group."""
	return bool(use_company_rules(company) and frappe.get_all("Company", pluck="name", limit=1, start=1))


def use_company_rules(company):
	"""Use one native price priority order for AKI, including single-company sites."""
	return bool(company and any(frappe.get_hooks("company_scoped_supplier_prices")))


def _unit(row):
	return row.get("uom") or frappe.get_cached_value("Item", row.get("item_code"), "stock_uom")


def sync_pricing_rules(doc):
	"""Publish tiered rows from a supplier quote import, separately for each UOM."""
	_sync_quote_tiers(doc, _build_tiers(doc.get("items") or []))


def _sync_quote_tiers(doc, tiers_by_item):
	for (item_code, uom), tiers in tiers_by_item.items():
		publish_supplier_rules(doc, item_code, uom, tiers, TIER_RULE_MARKER)


def _build_tiers(rows):
	"""Different units never form a price break together. Last row wins at the same quantity."""
	by_item = {}
	for row in rows:
		item_code = (row.get("item_code") or "").strip()
		qty = flt(row.get("qty"))
		rate = flt(row.get("rate"))
		if not row.get("valid", 1) or not item_code or not qty or not rate:
			continue
		by_item.setdefault((item_code, _unit(row)), {})[qty] = rate

	tiers_by_item = {}
	for key, qty_rates in by_item.items():
		if len(qty_rates) < 2:
			continue
		sorted_qtys = sorted(qty_rates)
		epsilon = 1 if frappe.get_cached_value("UOM", key[1], "must_be_whole_number") else 0.000001
		tiers = []
		for index, qty in enumerate(sorted_qtys):
			next_qty = sorted_qtys[index + 1] if index + 1 < len(sorted_qtys) else None
			tiers.append({
				"min_qty": qty,
				"max_qty": (next_qty - epsilon) if next_qty is not None else 0,
				"rate": qty_rates[qty],
			})
		tiers_by_item[key] = tiers
	return tiers_by_item


def publish_supplier_rules(doc, item_code, uom, tiers, marker):
	"""Replace only this automatic source's rules for one company, supplier, currency and unit."""
	# Legacy quotation tiers had a blank unit and used stock quantities.
	stock_uom = frappe.get_cached_value("Item", item_code, "stock_uom")
	existing = frappe.db.sql("""
		SELECT p.name, p.min_qty, p.disable, p.priority, p.rule_description, i.uom, i.name AS child
		FROM `tabPricing Rule` p JOIN `tabPricing Rule Item Code` i ON i.parent=p.name
		WHERE p.buying=1 AND p.supplier=%s AND i.item_code=%s
		  AND IFNULL(p.company, '')=%s AND p.currency=%s
		  AND COALESCE(NULLIF(i.uom, ''), %s)=%s
		  AND NOT EXISTS (SELECT 1 FROM `tabPricing Rule Item Code` other
		                  WHERE other.parent=p.name AND other.name!=i.name)
		ORDER BY p.disable, p.creation DESC
	""", (doc.supplier, item_code, doc.company or "", doc.currency, stock_uom, uom), as_dict=True)
	owned = []
	priority = {"priority": "1", "has_priority": 1} if tiers and use_company_rules(doc.company) else {}
	for row in existing:
		description = row.rule_description or ""
		if description.startswith(TIER_RULE_MARKER_PREFIXES):
			source = TIER_RULE_MARKER
		elif description.startswith(RULE_MARKER + " "):
			source = RULE_MARKER
		else:
			continue
		if source == marker:
			owned.append(row)
		elif priority and not row.disable and row.priority == "1":
			# Keep the other automatic source available on cancellation or expiry.
			frappe.db.set_value("Pricing Rule", row.name, {"priority": "", "has_priority": 0}, update_modified=False)

	used = set()
	for tier in tiers:
		if not tier.get("rate"):
			continue
		match = next((r for r in owned if flt(r.min_qty) == flt(tier.get("min_qty"))), None)
		if match:
			used.add(match.name)
			if not match.uom:
				frappe.db.set_value("Pricing Rule Item Code", match.child, "uom", uom, update_modified=False)
		_upsert_tier_rule(doc, item_code, uom, tier, priority, marker, match)
	for old in owned:
		if old.name not in used and not old.disable:
			frappe.db.set_value("Pricing Rule", old.name, "disable", 1, update_modified=False)
	if tiers or owned:
		frappe.clear_cache(doctype="Pricing Rule")


def _upsert_tier_rule(doc, item_code, uom, tier, priority, marker, match):
	valid_from = doc.get("valid_from") or doc.get("quote_date") or doc.get("transaction_date")
	valid_upto = doc.get("valid_upto") or doc.get("valid_till")
	values = {
		"max_qty": tier.get("max_qty") or 0,
		"rate": tier.get("rate"),
		"rate_or_discount": "Rate",
		"currency": doc.currency,
		"company": doc.company or None,
		"valid_from": getdate(valid_from) if valid_from else None,
		"valid_upto": getdate(valid_upto) if valid_upto else None,
		"rule_description": f"{marker} {doc.name}",
		"disable": 0,
		**priority,
	}
	if match:
		frappe.db.set_value("Pricing Rule", match.name, values, update_modified=False)
		return

	rule = frappe.get_doc({
		"doctype": "Pricing Rule",
		"title": f"{doc.supplier} {item_code} {flt(tier.get('min_qty')):g}+",
		"apply_on": "Item Code",
		"items": [{"item_code": item_code, "uom": uom}],
		"price_or_product_discount": "Price",
		"buying": 1,
		"selling": 0,
		"applicable_for": "Supplier",
		"supplier": doc.supplier,
		"min_qty": tier.get("min_qty") or 0,
		**values,
	})
	rule.insert(ignore_permissions=True)


# Supplier Quotation integration
# ------------------------------


def sync_quotation_tiers(doc, *, units=None):
	"""Sync a submitted Supplier Quotation's prices and stamp its sync status.

	Each item and unit has its own breaks. AKI publishes flat prices as a
	zero-threshold rule too, so both sources use the native priority system.
	Only single-company sites may mirror prices to a matching Item Price.
	"""
	# Submission deliberately survives a sync failure. Roll back all price
	# changes together, including priority changes on the previous source.
	point = "quote_" + frappe.generate_hash(length=12)
	frappe.db.savepoint(point)
	try:
		return _publish_quotation_prices(doc, units)
	except Exception:
		frappe.db.rollback(save_point=point)
		raise
	finally:
		frappe.db.release_savepoint(point)


def _publish_quotation_prices(doc, units):
	rows = doc.get("items") or []
	if units is not None:
		rows = [row for row in rows if (row.item_code, _unit(row)) in units]
	tiers_by_item = _build_tiers(rows)
	flat_rows = _flat_price_rows(rows)
	scoped = company_specific_prices(doc.company)
	flat_count = 0 if scoped else _sync_flat_item_prices(doc, flat_rows)
	if tiers_by_item:
		_sync_quote_tiers(doc, tiers_by_item)
		if not scoped:
			_delete_item_prices_for_items(doc, tiers_by_item.keys())
	use_rules = use_company_rules(doc.company)
	for row in flat_rows:
		tiers = [{"min_qty": 0, "rate": row.get("rate")}] if use_rules else []
		publish_supplier_rules(doc, row.item_code, _unit(row), tiers, TIER_RULE_MARKER)
	if use_rules:
		flat_count = len(flat_rows)
	if units is None and (tiers_by_item or flat_count):
		doc.db_set("custom_tier_sync_status", "Synced", update_modified=False)
	return len(tiers_by_item) + flat_count


def _sync_flat_item_prices(doc, flat_rows):
	"""Upsert supplier Item Prices for rows whose item has no quantity tiers.

	Flat quote rows become one buying, supplier-specific Item Price each, so
	native price picking and the comparison engines share the same price. The
	`reference` field carries the document name as the ownership marker (used
	by cancel cleanup and by the tier-conversion cleanup below).
	"""
	price_list = buying_price_list(doc.currency, doc.get("buying_price_list"))
	if not price_list:
		return 0
	valid_from = doc.get("quote_date") or doc.get("transaction_date")
	synced = 0
	for row in flat_rows:
		if _upsert_item_price(doc, row, price_list, valid_from):
			synced += 1
	if synced:
		frappe.clear_cache(doctype="Item Price")
	return synced


def _flat_price_rows(items):
	"""Rows whose item is quoted at a single quantity point (tier items are skipped)."""
	rows_by_item = {}
	for row in items:
		item_code = (row.get("item_code") or "").strip()
		if not row.get("valid", 1) or not item_code or not flt(row.get("rate")):
			continue
		rows_by_item.setdefault((item_code, _unit(row)), []).append(row)

	flat = []
	for rows in rows_by_item.values():
		if len({flt(row.get("qty")) for row in rows}) != 1:
			continue
		flat.append(rows[-1])
	return flat


def buying_price_list(currency, price_list=None):
	"""Item Price inherits its list currency. Never relabel a supplier's nominal rate."""
	price_list = price_list or frappe.db.get_single_value("Buying Settings", "buying_price_list")
	filters = {"buying": 1, "enabled": 1, "currency": currency}
	if price_list:
		filters["name"] = price_list
	return frappe.db.get_value("Price List", filters, "name")


def _upsert_item_price(doc, row, price_list, valid_from):
	item_code = row.get("item_code")
	uom = row.get("uom") or frappe.db.get_value("Item", item_code, "stock_uom")
	values = {
		"price_list_rate": flt(row.get("rate")),
		# Keep the supplier's quoted delivery lead time together with the
		# price.  ERPNext's buying price picker reads this field from Item
		# Price when building purchase recommendations and purchase orders.
		"lead_time_days": flt(row.get("lead_time_days")),
		"currency": doc.currency,
		"valid_from": getdate(valid_from) if valid_from else None,
		"valid_upto": getdate(doc.valid_till) if doc.get("valid_till") else None,
		"reference": doc.name,
	}
	existing = frappe.get_all(
		"Item Price",
		filters={
			"item_code": item_code,
			"price_list": price_list,
			"currency": doc.currency,
			"buying": 1,
			"batch_no": ["is", "not set"],
			"supplier": doc.supplier,
			"uom": uom,
		},
		fields=["name", "reference", "custom_item_supplier_pricing_rule"],
		order_by="creation desc, name desc",
		limit=1,
	)
	if existing:
		reference = (existing[0].reference or "").strip()
		if use_company_rules(doc.company):
			owned_reference = existing[0].custom_item_supplier_pricing_rule or (
				reference and frappe.db.exists("Supplier Quotation", reference)
			)
		else:
			owned_reference = not reference or reference == doc.supplier or frappe.db.exists("Supplier Quotation", reference)
		if not owned_reference:
			# Explicitly user-maintained price (reference is not one of our
			# quotation names): never overwrite, never create a duplicate.
			return None
		if any(frappe.get_hooks("company_scoped_supplier_prices")):
			values["custom_item_supplier_pricing_rule"] = None
		frappe.db.set_value("Item Price", existing[0].name, values, update_modified=False)
		return existing[0].name
	price = frappe.get_doc(
		{
			"doctype": "Item Price",
			"item_code": item_code,
			"uom": uom,
			"price_list": price_list,
			"buying": 1,
			"supplier": doc.supplier,
			**values,
		}
	).insert(ignore_permissions=True)
	# ItemPrice.before_save replaces reference with the supplier on insertion.
	# An explicit marker lets us preserve manually entered prices and cancel safely.
	frappe.db.set_value("Item Price", price.name, "reference", doc.name, update_modified=False)
	return price.name


def _delete_item_prices_for_items(doc, item_units):
	"""Remove only our quotation mirrors, never an unrelated list, currency, unit or manual price."""
	price_list = buying_price_list(doc.currency, doc.get("buying_price_list"))
	if not price_list:
		return
	for item_code, uom in item_units:
		prices = frappe.get_all(
			"Item Price",
			filters={
				"supplier": doc.supplier, "buying": 1, "item_code": item_code, "uom": uom,
				"currency": doc.currency, "price_list": price_list, "batch_no": ["is", "not set"],
			},
			fields=["name", "reference"],
		)
		for price in prices:
			if price.reference and frappe.db.exists("Supplier Quotation", price.reference):
				frappe.delete_doc("Item Price", price.name, ignore_permissions=True)
	frappe.clear_cache(doctype="Item Price")


def _delete_item_prices_for_doc(doc):
	"""Delete supplier Item Prices marked with this document's name."""
	prices = frappe.get_all(
		"Item Price",
		filters={"supplier": doc.supplier, "buying": 1, "currency": doc.currency, "reference": doc.name},
		fields=["name", "item_code", "uom"],
	)
	for price in prices:
		frappe.delete_doc("Item Price", price.name, ignore_permissions=True)
	frappe.clear_cache(doctype="Item Price")
	return {(price.item_code, price.uom) for price in prices}


def sync_quotation_tiers_on_submit(doc, method=None):
	"""doc_events hook: sync a Supplier Quotation's tier rows into Pricing Rules on submit.

	Sync failures never block the quotation's submission; they are logged, the
	sync status is stamped as failed, and a non-blocking alert is shown instead.
	"""
	try:
		sync_quotation_tiers(doc)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Supplier quotation tier price sync failed")
		doc.db_set("custom_tier_sync_status", "Sync Failed", update_modified=False)
		frappe.msgprint(
			_("Tier price sync failed; the quotation was submitted. Use the Sync Tier Prices button to retry."),
			indicator="orange",
			alert=True,
		)


def disable_quotation_tiers_on_cancel(doc, method=None):
	"""doc_events hook: remove this quotation's prices and roll back to the previous one."""
	affected = disable_pricing_rules_for_doc(doc)
	affected.update(_delete_item_prices_for_doc(doc))
	doc.db_set("custom_tier_sync_status", "", update_modified=False)
	if affected:
		_rollback_to_previous_quotation(doc, affected)


def _restore_item_entries(doc, affected, quotations):
	"""The most recent valid price before the cancellation may come from the Item form."""
	from custom_filters.item_supplier_pricing import _sync_standard_price_engine

	entries = frappe.get_all(
		"Item Supplier Pricing Rule",
		filters={
			"company": doc.company, "currency": doc.currency, "supplier": doc.supplier,
			"item_code": ["in", list({item for item, unit in affected})],
			"disabled": 0, "valid_from": ["<=", today()],
			"rule_type": ["in", ["Fixed Rate", "Quantity Range", "Tier Table"]],
		},
		fields=["name", "item_code", "uom", "creation", "valid_upto"],
	)
	for entry in entries:
		key = (entry.item_code, entry.uom)
		if key not in affected or (entry.valid_upto and getdate(entry.valid_upto) < getdate()):
			continue
		quote = quotations.get(key)
		if quote and quote.published >= entry.creation:
			continue
		# Reuse the saved version without changing the Item or creating a new version.
		_sync_standard_price_engine(frappe.get_doc("Item Supplier Pricing Rule", entry.name))
		quotations.pop(key, None)


def _rollback_to_previous_quotation(doc, affected):
	"""Restore only units for which cancellation actually removed the leading source."""
	point = "restore_" + frappe.generate_hash(length=12)
	frappe.db.savepoint(point)
	try:
		rows = frappe.db.sql("""
			SELECT DISTINCT quotation, item_code, uom, published FROM (
				SELECT q.name AS quotation, i.item_code, i.uom, q.modified AS published,
					DENSE_RANK() OVER (PARTITION BY i.item_code, i.uom
						ORDER BY q.modified DESC, q.creation DESC, q.name DESC) AS position_no
				FROM `tabSupplier Quotation` q
				JOIN `tabSupplier Quotation Item` i ON i.parent=q.name
				WHERE q.docstatus=1 AND q.name!=%(name)s AND q.supplier=%(supplier)s
				  AND q.company=%(company)s AND q.currency=%(currency)s
				  AND IFNULL(q.buying_price_list, '')=%(price_list)s AND i.item_code IN %(items)s
				  AND q.transaction_date<=%(date)s AND (q.valid_till IS NULL OR q.valid_till>=%(date)s)
				  AND IFNULL(q.custom_tier_sync_status, '')!='Sync Failed' AND i.rate>0
			) candidates WHERE position_no=1
		""", dict(name=doc.name, supplier=doc.supplier, company=doc.company, currency=doc.currency,
			price_list=doc.get("buying_price_list") or "", items=tuple({code for code, unit in affected}), date=today()),
			as_dict=True)
		quotations = {(r.item_code, r.uom): r for r in rows if (r.item_code, r.uom) in affected}
		if use_company_rules(doc.company):
			_restore_item_entries(doc, affected, quotations)
		by_quote = {}
		for key, row in quotations.items():
			by_quote.setdefault(row.quotation, set()).add(key)
		for name, keys in by_quote.items():
			sync_quotation_tiers(frappe.get_doc("Supplier Quotation", name), units=keys)
	except Exception:
		frappe.db.rollback(save_point=point)
		frappe.log_error(frappe.get_traceback(), "Supplier quotation price rollback failed")
		frappe.msgprint(
			_("Rollback to the previous quotation failed; only the cancelled quotation's prices were removed."),
			indicator="orange",
			alert=True,
		)
	else:
		for name in by_quote:
			frappe.msgprint(_("Prices rolled back to quotation {0}.").format(name), alert=True)
	finally:
		frappe.db.release_savepoint(point)


def disable_pricing_rules_for_doc(doc):
	"""Disable this source only. A superseded rule must not cause another price to be published."""
	rules = frappe.get_all(
		"Pricing Rule",
		filters={"buying": 1, "disable": 0, "supplier": doc.supplier, "company": doc.company,
			"currency": doc.currency, "rule_description": ["in", [f"{m} {doc.name}" for m in TIER_RULE_MARKER_PREFIXES]]},
		fields=["name", "priority"],
	)
	leading = [r.name for r in rules if r.priority or not use_company_rules(doc.company)]
	for rule in rules:
		frappe.db.set_value("Pricing Rule", rule.name, "disable", 1, update_modified=False)
	frappe.clear_cache(doctype="Pricing Rule")
	if not leading:
		return set()
	items = frappe.get_all("Pricing Rule Item Code", filters={"parent": ["in", leading]}, fields=["item_code", "uom"])
	return {(row.item_code, _unit(row)) for row in items}


@frappe.whitelist()
def sync_quotation_pricing_rules(sq_name):
	"""Manually (re)sync a Supplier Quotation's prices (tier rules + item prices). Idempotent."""
	doc = frappe.get_doc("Supplier Quotation", sq_name)
	doc.check_permission("read")
	if doc.docstatus != 1:
		frappe.throw(_("Tier prices can only be synced for submitted quotations."))
	for doctype in ("Pricing Rule", "Item Price"):
		if not frappe.has_permission(doctype, "write"):
			frappe.throw(
				_("You do not have permission to write {0}.").format(doctype), frappe.PermissionError
			)
	synced = sync_quotation_tiers(doc)
	if not synced:
		frappe.throw(_("No price rows were found to sync in this quotation."))
	return synced
