"""Calculate and publish purchase FIFO amounts in the native BOM cost fields."""

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from graphlib import CycleError, TopologicalSorter

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import cint, flt, now_datetime

from client_akivision.utils import amount_protection, bom_cost_permissions, bom_purchase_fifo as fifo, fulfilment_queue
from client_akivision.utils.supply_stock import lock_company
from client_akivision.utils.submit_retry import retry_job

SWITCH = "custom_aki_fifo_bom_cost"
DETAIL = "custom_aki_fifo_cost_detail"
STATE = "custom_aki_fifo_cost_status"
UPDATED = "custom_aki_fifo_cost_updated"
BACKUP = "custom_aki_fifo_cost_backup"
SENSITIVE = {DETAIL, STATE, UPDATED, BACKUP}
PAGE_SIZE = 30
MAX_DEPTH = 20
TOTALS = {"raw_material_cost", "base_raw_material_cost", "secondary_items_cost", "base_secondary_items_cost",
	"total_cost", "base_total_cost"}
LINE_COSTS = {"rate", "base_rate", "amount", "base_amount"}
COST_TABLES = {"items": LINE_COSTS, "secondary_items": {"cost", "base_cost"}, "exploded_items": {"rate", "amount"}}


def ensure_schema():
	create_custom_fields({
		"Company": [dict(fieldname=SWITCH, label="Purchase FIFO BOM Cost", read_only=1,
			fieldtype="Check", insert_after="default_currency", default="0", no_copy=1)],
		"BOM": [
			dict(fieldname=STATE, label="Purchase FIFO Cost Status", fieldtype="Select",
				options="\nComplete\nIncomplete", insert_after="total_cost", read_only=1, permlevel=1, no_copy=1),
			dict(fieldname=UPDATED, label="Purchase FIFO Cost Updated", fieldtype="Datetime",
				insert_after=STATE, read_only=1, permlevel=1, no_copy=1),
			dict(fieldname=DETAIL, label="Purchase FIFO Cost Sources", fieldtype="Long Text",
				insert_after=UPDATED, hidden=1, read_only=1, permlevel=1, no_copy=1, print_hide=1),
			dict(fieldname=BACKUP, label="Previous BOM Cost Snapshot", fieldtype="Long Text",
				insert_after=DETAIL, hidden=1, read_only=1, permlevel=1, no_copy=1, print_hide=1),
		],
	}, update=True)
	frappe.db.add_index("BOM Item", ["item_code", "parent"], "aki_fifo_material")
	frappe.db.add_index("BOM Item", ["bom_no", "parent"], "aki_fifo_parent")


def enabled(company):
	return bool(company and frappe.get_meta("Company").has_field(SWITCH)
		and frappe.get_cached_value("Company", company, SWITCH))


def applies(doc):
	return (
		doc.get("company") and doc.docstatus != 2 and (doc.docstatus == 0 or doc.is_active)
		and not frappe.flags.aki_legacy_bom_cost
		and enabled(doc.company)
	)


@contextmanager
def _legacy_cost():
	previous = frappe.flags.aki_legacy_bom_cost
	frappe.flags.aki_legacy_bom_cost = True
	try:
		yield
	finally:
		frappe.flags.aki_legacy_bom_cost = previous


@dataclass
class Component:
	code: str
	qty: Decimal
	children: list = field(default_factory=list)
	operation: Decimal = fifo.ZERO
	secondary_pct: Decimal = fifo.ZERO
	kind: str = "purchase"

	def total(self, prices):
		if self.kind == "excluded":
			return fifo.ZERO
		if not self.children:
			return self.qty * prices.get(self.code, fifo.ZERO) if self.kind == "purchase" else fifo.ZERO
		material = sum((child.total(prices) for child in self.children), fifo.ZERO)
		return material + self.operation - material * self.secondary_pct / 100


class Calculation:
	def __init__(self, company):
		self.company = company
		self._boms = {}
		self.inputs = {}
		self.prices = {}

	def components(self, bom, factor=1, ancestors=()):
		path = (*ancestors, bom.name)
		lines = []
		for row in bom.items:
			qty = fifo.decimal(row.qty) * fifo.decimal(row.conversion_factor or 1) * factor
			node = Component(row.item_code, qty)
			lines.append(node)
			if row.sourced_by_supplier or frappe.get_cached_value("Item", row.item_code, "is_customer_provided_item"):
				node.kind = "excluded"
				continue
			if not row.bom_no or not (bom.set_rate_of_sub_assembly_item_based_on_bom or row.is_phantom_item):
				continue
			if row.bom_no not in self._boms:
				self._boms[row.bom_no] = (frappe.get_doc("BOM", row.bom_no)
					if frappe.db.exists("BOM", row.bom_no) else None)
			child = self._boms[row.bom_no]
			if (not child or child.company != self.company or child.docstatus != 1
					or child.name in path or len(path) >= MAX_DEPTH or not child.quantity):
				node.kind = "invalid_bom"
				continue
			scale = qty / fifo.decimal(child.quantity)
			node.children = self.components(child, scale, path)
			node.operation = fifo.decimal(child.base_operating_cost) * scale
			node.secondary_pct = sum(
				(fifo.decimal(part.cost_allocation_per) for part in child.secondary_items if not part.is_legacy),
				fifo.ZERO,
			)
		return lines

	def _prepare(self, codes):
		codes = sorted(set(codes) - self.inputs.keys())
		if codes:
			inventory, prices = fifo.cost_inputs(self.company, codes)
			self.inputs.update({code: inventory.get(code, ()) for code in codes})
			self.prices.update(prices)

	def calculate(self, bom):
		components = self.components(bom)
		required = defaultdict(lambda: fifo.ZERO)
		invalid = set()

		def collect(node):
			if node.children:
				for child in node.children:
					collect(child)
			elif node.kind == "purchase":
				required[node.code] += node.qty
			elif node.kind == "invalid_bom":
				invalid.add(node.code)

		for node in components:
			collect(node)
		self._prepare(required)
		rates, details = {}, []
		for code, qty in sorted(required.items()):
			amount, missing, unpriced, sources = fifo.consume_for_cost(code, qty, self.inputs, self.prices)
			rate = amount / qty if qty else fifo.ZERO
			rates[code] = rate
			details.append(dict(item_code=code, qty=str(qty), amount=str(amount), rate=str(rate),
				missing_qty=str(missing), unpriced_qty=str(unpriced), batches=sources))
		return frappe._dict(
			rates=rates, amounts=[node.total(rates) for node in components], items=details,
			invalid_boms=sorted(invalid),
			status="Incomplete" if invalid or any(fifo.decimal(row["missing_qty"]) > fifo.EPSILON
				or fifo.decimal(row["unpriced_qty"]) > fifo.EPSILON for row in details) else "Complete",
		)


def prepare_amounts(doc, *, save=False):
	calculation = doc.flags.get("aki_fifo_calculation") or Calculation(doc.company)
	doc.flags.aki_fifo_calculation = calculation
	pricing = calculation.calculate(doc)
	doc.flags.aki_fifo_pricing = pricing
	conversion = fifo.decimal(doc.conversion_rate or 1)
	doc.raw_material_cost = doc.base_raw_material_cost = 0
	for row, base in zip(doc.items, pricing.amounts, strict=True):
		qty = fifo.decimal(row.qty)
		row.rate = flt(base / (qty * conversion), row.precision("rate")) if qty else 0
		row.amount = flt(base / conversion, row.precision("amount"))
		row.base_amount = flt(base, row.precision("base_amount"))
		row.base_rate = flt(base / qty, row.precision("base_rate")) if qty else 0
		row.qty_consumed_per_unit = flt(row.qty) * (flt(row.conversion_factor) or 1) / (flt(doc.quantity) or 1)
		doc.raw_material_cost += row.amount
		doc.base_raw_material_cost += row.base_amount
		if save:
			_write_values(row, LINE_COSTS)
	payload = frappe.as_json({"items": pricing["items"], "invalid_boms": pricing.invalid_boms}, indent=None)
	if payload != doc.get(DETAIL):
		doc.set(UPDATED, now_datetime())
	doc.set(STATE, pricing.status)
	doc.set(DETAIL, payload)


def exploded_amounts(doc, *, save=False):
	pricing = doc.flags.get("aki_fifo_pricing")
	if pricing is None:
		return
	required = defaultdict(lambda: fifo.ZERO)
	for row in doc.exploded_items:
		if not row.sourced_by_supplier and not frappe.get_cached_value("Item", row.item_code, "is_customer_provided_item"):
			required[row.item_code] += fifo.decimal(row.stock_qty)
	priced_quantities = {row["item_code"]: fifo.decimal(row["qty"]) for row in pricing["items"]}
	# ERPNext still expands a subassembly whose direct BOM line uses its purchase price.
	different = {code: qty for code, qty in required.items()
		if qty > fifo.EPSILON and abs(qty - priced_quantities.get(code, fifo.ZERO)) > fifo.EPSILON}
	rates = dict(pricing.rates)
	if different:
		calculation = doc.flags.aki_fifo_calculation
		calculation._prepare(different)
		for code, qty in different.items():
			amount, _, _, _ = fifo.consume_for_cost(code, qty, calculation.inputs, calculation.prices)
			rates[code] = amount / qty
	for row in doc.exploded_items:
		rate = rates.get(row.item_code, 0) if row.item_code in required and not row.sourced_by_supplier else 0
		row.rate = flt(rate, row.precision("rate"))
		row.amount = flt(row.stock_qty * row.rate, row.precision("amount"))
		if save:
			_write_values(row, COST_TABLES["exploded_items"])


def _write_values(doc, fields):
	values = {key: doc.get(key) for key in fields}
	current = frappe.db.get_value(doc.doctype, doc.name, sorted(values), as_dict=True)
	if current is not None and any(current[key] != value for key, value in values.items()):
		frappe.db.set_value(doc.doctype, doc.name, values, update_modified=False)


def _price_document(doc, calculation):
	"""Use the native cost fields without repricing workstations during stock refresh."""
	doc.flags.aki_fifo_calculation = calculation
	prepare_amounts(doc)
	doc.calculate_secondary_items_costs(save=False)
	exploded_amounts(doc)
	doc.total_cost = flt(doc.operating_cost) + doc.raw_material_cost - doc.secondary_items_cost
	doc.base_total_cost = flt(doc.base_operating_cost) + doc.base_raw_material_cost - doc.base_secondary_items_cost


def _publish_cost(doc, prior):
	for table, fields in COST_TABLES.items():
		for row in doc.get(table) or []:
			_write_values(row, fields)
	_write_values(doc, TOTALS | {DETAIL, STATE, UPDATED})
	if prior != (doc.raw_material_cost, doc.total_cost, doc.get(DETAIL)):
		frappe.clear_document_cache(doc.doctype, doc.name)
		frappe.publish_realtime("aki_bom_cost_updated", {"name": doc.name}, doctype=doc.doctype,
			docname=doc.name, after_commit=True)


def _active(company, names=None):
	filters = {"company": company, "is_active": 1, "docstatus": 1}
	if names is not None:
		filters["name"] = ["in", sorted(names)]
	return filters


def _affected(company, items):
	if not items:
		return []
	rows = frappe.db.sql(
		"""SELECT DISTINCT i.parent FROM `tabBOM Item` i JOIN tabBOM b ON b.name=i.parent
		WHERE b.company=%s AND b.docstatus=1 AND i.item_code IN %s""",
		(company, tuple(sorted(items))), pluck=True,
	)
	seen = set(rows)
	for _level in range(MAX_DEPTH):
		if not rows:
			break
		rows = frappe.db.sql(
			"""SELECT DISTINCT i.parent FROM `tabBOM Item` i JOIN tabBOM b ON b.name=i.parent
			WHERE b.company=%s AND b.docstatus=1 AND i.bom_no IN %s""",
			(company, tuple(sorted(rows))), pluck=True,
		)
		rows = sorted(set(rows) - seen)
		seen.update(rows)
	return seen


def refresh(company, items=None, after=""):
	if not enabled(company):
		return
	# Process affected BOMs in bounded pages and lock their rows in name order.
	filters = _active(company, _affected(company, items) if items is not None else None)
	filters = [[key, *(value if isinstance(value, list) else ["=", value])] for key, value in filters.items()]
	filters.append(["name", ">", after])
	names = frappe.get_all("BOM", filters=filters, pluck="name", order_by="name", limit_page_length=PAGE_SIZE)
	if not names:
		return
	stale = retry_job(_refresh_page)(company, names)
	if stale or len(names) == PAGE_SIZE:
		fulfilment_queue.enqueue(refresh, company=company, items=items, after=after if stale else names[-1],
			queue="default", coalesce_company=company)


def _refresh_page(company, names):
	calculation = Calculation(company)
	batch = []
	for name in names:
		doc = frappe.get_doc("BOM", name)
		if doc.company != company or doc.docstatus != 1 or not doc.is_active:
			continue
		updated = doc.get(UPDATED)
		prior = (doc.raw_material_cost, doc.total_cost, doc.get(DETAIL))
		_price_document(doc, calculation)
		batch.append((doc, updated, prior))
	# Replay the ledger before taking the fulfilment lock. Verify that the
	# switch and each cost snapshot are still current before publishing.
	if not frappe.db.get_value("Company", company, SWITCH, for_update=True):
		return False
	stale = False
	for doc, updated, prior in batch:
		latest = frappe.db.get_value("BOM", doc.name, ["docstatus", "modified", "is_active", UPDATED],
			as_dict=True, for_update=True)
		if not latest or latest.docstatus != 1 or not latest.is_active:
			continue
		if latest.modified != doc.modified or latest.get(UPDATED) != updated:
			stale = True
			continue
		_publish_cost(doc, prior)
	return stale


def schedule(doc, method=None):
	if not enabled(doc.get("company")):
		return
	if doc.doctype == "BOM":
		items = {doc.item} if doc.docstatus in (1, 2) else set()
	elif doc.doctype == "Purchase Order":
		if doc.docstatus not in (1, 2):
			return
		previous = doc.get_doc_before_save()
		items = {r.item_code for r in doc.items}
		if previous:
			items.update(row.item_code for row in previous.items)
	else:
		items = {r.item_code for r in doc.get("items") or [] if r.get("item_code")}
	for group in frappe.utils.create_batch(sorted(filter(None, items)), 40):
		fulfilment_queue.enqueue(refresh, company=doc.company, items=list(group),
			queue="default", coalesce_company=doc.company)


def nightly_refresh():
	if not frappe.get_meta("Company").has_field(SWITCH):
		return
	for company in frappe.get_all("Company", filters={SWITCH: 1}, pluck="name"):
		fulfilment_queue.enqueue(refresh, company=company, queue="default", coalesce_company=company)


def company_validate(doc, method=None):
	previous = doc.get_doc_before_save()
	doc.set(SWITCH, cint(previous.get(SWITCH)) if previous else 0)


def protect_audit_fields(doc, method=None):
	previous = doc.get_doc_before_save()
	for key in SENSITIVE:
		doc.set(key, previous.get(key) if previous else None)


def onload(doc, method=None):
	doc.set_onload("aki_fifo_costs_enabled", enabled(doc.company))
	doc.set_onload("aki_fifo_costs_view", bool(doc.get(DETAIL) and bom_cost_permissions.can_view_costs()
		and amount_protection.allowed(doc.company, "cost")))


def _access(company, manage=False):
	if not bom_cost_permissions.can_view_costs():
		frappe.throw(_("Cost access is required."), frappe.PermissionError)
	amount_protection.require(company, "cost")
	frappe.get_doc("Company", company).check_permission("write" if manage else "read")
	if manage:
		frappe.only_for("System Manager")


@frappe.whitelist()
def detail(name: str):
	doc = frappe.get_doc("BOM", name)
	doc.check_permission("read")
	_access(doc.company)
	return {
		"updated": doc.get(UPDATED), "status": doc.get(STATE), "currency": frappe.get_cached_value(
			"Company", doc.company, "default_currency"),
		**(frappe.parse_json(doc.get(DETAIL)) or {}),
	}


def _snapshot(doc):
	return dict(
		fields={key: doc.get(key) for key in sorted(TOTALS)},
		rows={
			table: {row.name: {key: row.get(key) for key in sorted(keys)} for row in doc.get(table) or []}
			for table, keys in COST_TABLES.items()
		},
		signature=_structure(doc),
	)


def _structure(doc):
	return frappe.as_json([
		doc.rm_cost_as_per, doc.currency, doc.conversion_rate, doc.quantity, doc.operating_cost,
		[tuple(row.get(key) for key in ("name", "item_code", "qty", "conversion_factor", "bom_no", "sourced_by_supplier"))
			for row in doc.items],
		[(row.name, row.cost_allocation_per) for row in doc.secondary_items],
		[(row.name, row.stock_qty) for row in doc.exploded_items],
	], indent=None)


def _preview(company, names):
	calculation = Calculation(company)
	result = []
	for name in names:
		doc = frappe.get_doc("BOM", name)
		doc.check_permission("read")
		pricing = calculation.calculate(doc)
		factor = fifo.decimal(doc.conversion_rate or 1)
		raw = sum((flt(base / factor, row.precision("amount"))
			for row, base in zip(doc.items, pricing.amounts, strict=True)), 0)
		secondary = sum(flt(raw * flt(row.cost_allocation_per) / 100, doc.precision("raw_material_cost"))
			for row in doc.secondary_items if not row.is_legacy)
		result.append(dict(name=doc.name, currency=doc.currency, old_material=doc.raw_material_cost,
			new_material=raw, old_total=doc.total_cost, new_total=raw + doc.operating_cost - secondary,
			status=pricing.status, incomplete=[
				{"item_code": row["item_code"], "missing": row["missing_qty"], "unpriced": row["unpriced_qty"]}
				for row in pricing["items"] if fifo.decimal(row["missing_qty"]) or fifo.decimal(row["unpriced_qty"])
			], invalid_boms=pricing.invalid_boms))
	return result


@frappe.whitelist()
def preview_switch(company: str, after: str = ""):
	_access(company, manage=True)
	names = frappe.get_all("BOM", filters={**_active(company), "name": [">", after]},
		pluck="name", order_by="name", limit_page_length=PAGE_SIZE)
	rows = _preview(company, names)
	return {"rows": rows, "next": names[-1] if len(names) == PAGE_SIZE else None, "enabled": enabled(company)}


def _restore(doc):
	snapshot = frappe.parse_json(doc.get(BACKUP)) if doc.get(BACKUP) else None
	if snapshot and snapshot["signature"] == _structure(doc):
		frappe.db.set_value(doc.doctype, doc.name, snapshot["fields"], update_modified=False)
		for table, rows in snapshot["rows"].items():
			for row in doc.get(table) or []:
				if keys := rows.get(row.name):
					frappe.db.set_value(row.doctype, row.name, keys, update_modified=False)
	else:
		# A BOM created or structurally edited after the switch keeps its own
		# structure and returns to its original pricing method.
		with _legacy_cost():
			doc.update_cost(update_parent=False, from_child_bom=True, update_hour_rate=False)
	frappe.db.set_value(doc.doctype, doc.name, {key: None for key in SENSITIVE}, update_modified=False)
	frappe.clear_document_cache("BOM", doc.name)


def _restore_company(company, names):
	boms = {}
	for name in names:
		doc = frappe.get_doc("BOM", name, for_update=True)
		if doc.company == company and doc.docstatus < 2 and any(doc.get(field) for field in SENSITIVE):
			boms[name] = doc
	dependencies = {
		name: sorted({row.bom_no for row in doc.items if row.bom_no in boms})
		for name, doc in boms.items()
	}
	try:
		ordered = tuple(TopologicalSorter(dependencies).static_order())
	except CycleError:
		frappe.throw(_("Cannot restore BOM costs because BOM dependencies contain a cycle."))
	for name in ordered:
		_restore(boms[name])


@frappe.whitelist(methods=["POST"])
def switch_costing(company: str, activate: int):
	_access(company, manage=True)
	if activate not in (0, 1):
		frappe.throw(_("Invalid cost action."))
	return {"job": fulfilment_queue.enqueue(apply_switch, company=company, activate=activate, queue="default")}


def apply_switch(company, activate):
	_access(company, manage=True)
	lock_company(company)
	was_enabled = bool(frappe.db.get_value("Company", company, SWITCH, for_update=True))
	if activate:
		if was_enabled:
			return
		names = frappe.get_all("BOM", filters=_active(company), pluck="name", order_by="name")
	else:
		# Drafts and inactive BOMs may already contain FIFO values. Canceled
		# documents retain their historical snapshot.
		names = frappe.get_all("BOM", filters={"company": company, "docstatus": ["<", 2]},
			or_filters={field: ["is", "set"] for field in sorted(SENSITIVE)}, pluck="name", order_by="name")
		if not names and not was_enabled:
			return
	if was_enabled != bool(activate):
		frappe.db.set_value("Company", company, SWITCH, activate)
		frappe.clear_document_cache("Company", company)
	if activate:
		calculation = Calculation(company)
		for name in names:
			bom = frappe.get_doc("BOM", name, for_update=True)
			if bom.company != company or bom.docstatus != 1 or not bom.is_active:
				continue
			if not any(bom.get(field) for field in SENSITIVE):
				frappe.db.set_value("BOM", bom.name, BACKUP, frappe.as_json(_snapshot(bom), indent=None),
					update_modified=False)
			prior = (bom.raw_material_cost, bom.total_cost, bom.get(DETAIL))
			_price_document(bom, calculation)
			_publish_cost(bom, prior)
	else:
		_restore_company(company, names)
	frappe.get_doc("Company", company).add_comment("Info", _("Purchase FIFO BOM costing enabled.") if activate
		else _("Purchase FIFO BOM costing restored to the previous method."))
