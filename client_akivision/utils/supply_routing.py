"""One set of sourcing rules for the planner, Desk choices and locked confirmations."""

from collections import defaultdict
from dataclasses import dataclass

import frappe
from frappe import _
from frappe.utils import getdate

from client_akivision.utils import supply_setup
from client_akivision.utils.item_categories import FINISHED_GOODS_ITEM_GROUP, PURCHASE_MATERIAL_GROUPS

# Stored Select values in Item.custom_supply_mode. Demand choices use ERPNext codes.
MODES = {"外购": "Purchase", "自制": "Manufacture"}
TARGETS = {"Purchase": "Material Request", "Manufacture": "Work Order"}
MAX_DEPTH = 20


@dataclass(frozen=True)
class Sources:
	item: dict
	bom: str | None = None
	bom_error: str = ""
	blocked: str = ""

	@property
	def routes(self):
		if self.blocked:
			return []
		return [
			route
			for route, allowed in (("Purchase", self.item.is_purchase_item), ("Manufacture", self.bom))
			if allowed
		]

	def error(self, route):
		if self.blocked:
			return self.blocked
		if route == "Purchase":
			return _("Enable purchasing for this item before creating a purchase request.")
		return self.bom_error or _("An active submitted BOM for this item and company is required.")


def _paths(company, demands, query):
	"""Read each level once for all editable rows, including nested work orders."""
	parents = {}
	names = {d.work_order for d in demands if d.work_order}
	for _level in range(MAX_DEPTH):
		if not names:
			break
		for work in query(
			"Work Order",
			{"name": ["in", sorted(names)], "company": company},
			["name", "bom_no", "custom_parent_work_order", "docstatus", "status"],
		):
			parents[work.name] = work
		names = {parents[n].custom_parent_work_order for n in names if n in parents} - {None, "", *parents}
	paths = {}
	for d in demands:
		name, path = d.work_order, []
		while name:
			work = parents.get(name)
			if (
				not work
				or not work.bom_no
				or work.docstatus == 2
				or work.status in ("Closed", "Stopped", "Completed", "Cancelled")
			):
				path = None
				break
			if work.bom_no in path or len(path) >= MAX_DEPTH:
				path = None
				break
			path.append(work.bom_no)
			name = work.custom_parent_work_order
		paths[d.name] = path
	return paths


def sources(company, demands, *, lock=False, paths=None, sales_boms=None, order=None):
	"""Return capabilities without exposing BOM names. The planner already has the order and BOM path."""
	if not demands:
		return {}

	def query(dt, filters, fields):
		return frappe.qb.get_query(dt, filters=filters, fields=fields, for_update=lock).run(as_dict=True)

	# Inferring an unselected BOM is also a new rule. Reuse the locked order in the planner,
	# and check the same submission flag in bulk for Desk and manual confirmations.
	infer_orders = set()
	if order is not None:
		if order.get(supply_setup.INFER_SUPPLY_FIELD):
			infer_orders.add(order.name)
	elif frappe.get_meta("Sales Order").has_field(supply_setup.INFER_SUPPLY_FIELD):
		filters = {
			"company": company,
			"name": ["in", sorted({d.sales_order for d in demands})],
			supply_setup.INFER_SUPPLY_FIELD: 1,
		}
		infer_orders = {r.name for r in query("Sales Order", filters, ["name"])}

	if paths is None:
		paths = _paths(company, demands, query)
	if sales_boms is None:
		lines = {d.sales_order_item for d in demands if not d.work_order}
		sales_boms = (
			{
				r.name: r.bom_no
				for r in query("Sales Order Item", {"name": ["in", sorted(lines)]}, ["name", "bom_no"])
			}
			if lines
			else {}
		)
	codes = sorted({d.item_code for d in demands})
	items = {
		r.name: r
		for r in query(
			"Item",
			{"name": ["in", codes]},
			[
				"name",
				"item_group",
				"custom_supply_mode",
				"is_purchase_item",
				"stock_uom",
				"default_bom",
				"disabled",
				"end_of_life",
				"is_stock_item",
				"has_variants",
				"is_customer_provided_item",
			],
		)
	}
	linked = defaultdict(set)
	parents = {path[0] for path in paths.values() if path}
	if parents:
		for r in query(
			"BOM Item",
			{"parent": ["in", sorted(parents)], "item_code": ["in", codes]},
			["parent", "item_code", "bom_no"],
		):
			if r.bom_no:
				linked[r.parent, r.item_code].add(r.bom_no)
	valid = defaultdict(set)
	known = set()
	for b in query(
		"BOM", {"company": company, "item": ["in", codes]}, ["name", "item", "is_active", "docstatus"]
	):
		known.add(b.item)
		if b.docstatus == 1 and b.is_active:
			valid[b.item].add(b.name)

	result = {}
	for d in demands:
		item, path = items.get(d.item_code), paths[d.name]
		if (
			not item
			or item.disabled
			or not item.is_stock_item
			or item.has_variants
			or item.is_customer_provided_item
			or (
				item.end_of_life
				and item.end_of_life != "0000-00-00"
				and getdate(item.end_of_life) <= getdate()
			)
		):
			result[d.name] = Sources(
				item, blocked=_("Check the item status and stock settings before planning.")
			)
			continue
		if path is None:
			result[d.name] = Sources(
				item, blocked=_("The source demand is inactive. Review its linked documents.")
			)
			continue
		selected = linked[path[0], d.item_code] if path else set()
		default = (None if path else sales_boms.get(d.sales_order_item)) or item.default_bom
		candidates = selected or ({default} if default else set())
		if not candidates and d.sales_order in infer_orders:
			candidates = valid[d.item_code]
		bom, error = None, ""
		if len(candidates) > 1:
			error = _("Select a single component BOM version for this item.")
		elif candidates and candidates <= valid[d.item_code]:
			bom = next(iter(candidates))
			if bom in path or len(path) >= MAX_DEPTH:
				bom = None
				error = _("Review the cyclic or excessively deep BOM before planning.")
		elif not candidates and valid[d.item_code]:
			error = _("Set a default BOM or select a version for this existing order.")
		elif candidates or d.item_code in known:
			# A stale, cross-company or draft BOM must not turn a manufactured item into a purchase.
			error = _("An active submitted BOM for this item and company is required.")
		result[d.name] = Sources(item, bom, error)
	return result


def decide(source, choice, *, infer, waiting=False):
	"""Return (route, basis, issue). An explicit but unusable route never silently switches."""
	if source.blocked:
		return None, "Blocked", source.blocked
	mode = source.item.custom_supply_mode
	if choice:
		if choice not in source.routes:
			return None, "InvalidChoice", source.error(choice)
		return choice, "Manual", ""
	if mode in MODES and (infer or not waiting):
		route = MODES[mode]
		if route not in source.routes:
			return None, "InvalidDefault", source.error(route)
		return route, "Item" + route, ""
	if not source.routes:
		return (
			None,
			"Blocked",
			source.bom_error or _("Set up an active BOM or enable purchasing for this item."),
		)
	if not infer:
		return None, "Legacy", ""
	if mode:
		return None, "Confirm", ""
	if source.bom and not source.item.is_purchase_item:
		return "Manufacture", "MakeOnly", ""
	if source.bom:
		return None, "Both", ""
	if source.bom_error:
		return None, "CheckBOM", ""
	if source.item.item_group in PURCHASE_MATERIAL_GROUPS:
		return "Purchase", "BuyMaterial", ""
	if source.item.item_group == FINISHED_GOODS_ITEM_GROUP:
		return None, "Finished", ""
	return None, "Confirm", ""


def basis_label(code):
	return {
		"Manual": _("Selected for this demand"),
		"InvalidChoice": _("Selected method unavailable"),
		"InvalidDefault": _("Item default unavailable"),
		"ItemPurchase": _("Item supply setting"),
		"ItemManufacture": _("Item supply setting"),
		"MakeOnly": _("Active BOM and purchasing disabled"),
		"BuyMaterial": _("Purchasable material without a BOM"),
		"Both": _("Both supply methods are available"),
		"Finished": _("Confirm purchasing this finished product without a BOM"),
		"CheckBOM": _("Check the BOM version before choosing a method"),
		"Legacy": _("Existing order requires confirmation"),
		"Confirm": _("Manual confirmation required"),
		"Linked": _("Existing supply documents"),
		"Allocated": _("Covered by stock or incoming supply"),
	}.get(code, "")
