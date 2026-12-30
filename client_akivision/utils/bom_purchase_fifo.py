"""Read-only, quantity-based FIFO replay for BOM purchasing costs.

The stock ledger remains authoritative for quantities. Layers keep the source
purchase line, so a purchase price amendment can reprice the remaining units.
"""

from collections import defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal

import frappe
from frappe.utils import now_datetime

from client_akivision.utils.sales_warehouse import excluded_warehouses, is_source_warehouse

ZERO = Decimal(0)
EPSILON = Decimal("0.000000001")


def decimal(value):
	return Decimal(str(value or 0))


@dataclass
class Layer:
	qty: Decimal
	arrival: tuple
	purchase_line: str | None
	receipt: str
	receipt_row: str
	serial: str | None = None
	batch: str | None = None
	released: str | None = None
	ready: bool = False
	work_order: str | None = None


class StockLayers:
	def __init__(self, allowed):
		self.allowed = set(allowed)
		self.stock = defaultdict(list)
		self.deficit = defaultdict(Decimal)
		self.moves = defaultdict(list)

	def _consume(self, warehouse, qty, serial, batch, receipt_row, work_order=None):
		pool = self.stock[warehouse]
		pool.sort(key=lambda layer: (
			bool(receipt_row and layer.receipt_row != receipt_row),
			layer.work_order != work_order, bool(layer.work_order), layer.arrival,
		))
		selected = []
		for layer in pool:
			if serial and layer.serial != serial or batch and layer.batch != batch:
				continue
			take = min(qty, layer.qty)
			if take <= EPSILON:
				continue
			selected.append(replace(layer, qty=take))
			layer.qty -= take
			qty -= take
			if qty <= EPSILON:
				break
		self.stock[warehouse] = [layer for layer in pool if layer.qty > EPSILON]
		if qty > EPSILON:
			self.deficit[warehouse, serial, batch] += qty
		return selected

	def _receive(self, warehouse, layer):
		for key in dict.fromkeys(((warehouse, layer.serial, layer.batch), (warehouse, None, None))):
			balance = self.deficit[key]
			covered = min(balance, layer.qty)
			self.deficit[key] -= covered
			layer.qty -= covered
		if layer.qty > EPSILON:
			self.stock[warehouse].append(layer)

	def apply(self, row, qty, serial, batch):
		key = row.voucher_type, row.voucher_no, row.voucher_detail_no
		is_move = row.voucher_type == "Stock Entry" and row.source and row.target
		to_work = row.work_order if is_move and row.purpose == "Material Transfer for Manufacture" and not row.is_return else None
		return_from = row.work_order if row.is_return else None
		from_work = row.work_order if row.purpose in ("Manufacture", "Material Consumption for Manufacture") else return_from
		if qty < 0:
			taken = self._consume(row.warehouse, -qty, serial, batch, row.return_row or row.release_source, from_work)
			if is_move:
				self.moves[key].extend(taken)
			return

		arrival = row.posting_datetime, row.creation, row.name
		ready = row.warehouse in self.allowed
		if is_move:
			for origin in self.moves[key]:
				if qty <= EPSILON:
					break
				if origin.qty <= EPSILON or serial and serial != origin.serial or batch and batch != origin.batch:
					continue
				take = min(qty, origin.qty)
				layer = replace(origin, qty=take,
					work_order=to_work or (origin.work_order if origin.work_order != return_from else None))
				if ready:
					accepted = row.release_kind == "Accepted" and (
						not row.release_source or row.release_source == origin.receipt_row
					)
					# Ordinary transfers preserve first availability. Release from
					# quarantine sets it to the accepted movement's posting time.
					layer.arrival = origin.arrival if origin.ready else arrival
					layer.ready = True
					if accepted:
						layer.released = row.voucher_no
					elif not origin.ready and row.source_state == "Quarantine":
						layer.purchase_line = None
				self._receive(row.warehouse, layer)
				origin.qty -= take
				qty -= take
		if qty > EPSILON:
			self._receive(row.warehouse, Layer(
				qty, arrival, row.purchase_line if not is_move else None, row.voucher_no,
				row.voucher_detail_no, serial, batch, ready=ready, work_order=to_work,
			))

	def available(self):
		return sorted(
			((wh, layer) for wh in self.allowed for layer in self.stock[wh] if not layer.work_order),
			key=lambda pair: pair[1].arrival,
		)


def eligible_warehouses(company):
	excluded = excluded_warehouses(company) | {frappe.get_cached_value("Company", company, "default_wip_warehouse")}
	return {
		row.name for row in frappe.get_all(
			"Warehouse", filters={"company": company, "disabled": 0, "is_group": 0},
			fields=["name", "warehouse_type", "custom_aki_stock_state"],
		)
		if is_source_warehouse(row, excluded)
	}


def _entries(company, codes):
	"""Retain both legs of a transfer, including legs in a warehouse outside the cost pool."""
	return frappe.db.sql(
		"""SELECT l.name,l.item_code,l.warehouse,l.posting_datetime,l.creation,l.actual_qty,
			l.voucher_type,l.voucher_no,l.voucher_detail_no,l.serial_and_batch_bundle,l.batch_no,l.serial_no,
			t.s_warehouse AS source,t.t_warehouse AS target,t.custom_aki_release_kind AS release_kind,
			t.custom_aki_source_row AS release_source,w.custom_aki_stock_state AS source_state,
			se.purpose,se.work_order,se.is_return,
			CASE
				WHEN pr.docstatus=1 AND pr.is_return=0 THEN p.purchase_order_item
				WHEN pi.docstatus=1 AND pi.update_stock=1 AND pi.is_return=0 THEN i.po_detail
				WHEN se.docstatus=1 AND se.purpose='Material Receipt' THEN t.po_detail
			END AS purchase_line,
			CASE WHEN pr.is_return=1 THEN p.purchase_receipt_item WHEN pi.is_return=1 THEN i.purchase_invoice_item END AS return_row
		FROM `tabStock Ledger Entry` l
		LEFT JOIN `tabPurchase Receipt Item` p ON l.voucher_type='Purchase Receipt'
			AND p.parent=l.voucher_no AND p.name=l.voucher_detail_no AND p.item_code=l.item_code
		LEFT JOIN `tabPurchase Receipt` pr ON pr.name=p.parent AND pr.company=l.company
		LEFT JOIN `tabPurchase Invoice Item` i ON l.voucher_type='Purchase Invoice'
			AND i.parent=l.voucher_no AND i.name=l.voucher_detail_no AND i.item_code=l.item_code
		LEFT JOIN `tabPurchase Invoice` pi ON pi.name=i.parent AND pi.company=l.company
		LEFT JOIN `tabStock Entry Detail` t ON l.voucher_type='Stock Entry'
			AND t.parent=l.voucher_no AND t.name=l.voucher_detail_no AND t.item_code=l.item_code
		LEFT JOIN `tabStock Entry` se ON se.name=t.parent AND se.company=l.company
		LEFT JOIN `tabWarehouse` w ON w.name=t.s_warehouse AND w.company=l.company
		WHERE l.company=%s AND l.item_code IN %s AND l.is_cancelled=0 AND l.actual_qty<>0
			AND l.posting_datetime<=%s ORDER BY l.posting_datetime,l.creation,l.name""",
		(company, tuple(codes), now_datetime()), as_dict=True,
	)


def _identities(entries):
	ids = sorted({row.serial_and_batch_bundle for row in entries if row.serial_and_batch_bundle})
	if not ids:
		return {}
	parts = defaultdict(list)
	for start in range(0, len(ids), 300):
		for row in frappe.get_all(
			"Serial and Batch Entry", filters={"parent": ["in", ids[start:start + 300]]},
			fields=["parent", "serial_no", "batch_no", "qty"], order_by="idx",
		):
			parts[row.parent].append((abs(decimal(row.qty)), row.serial_no, row.batch_no))
	return parts


def _replay(entries, allowed):
	warehouses = defaultdict(lambda: StockLayers(allowed))
	identities = _identities(entries)
	# Transfer legs can have different creation timestamps. Process the source
	# first at the time of the original entry, before subsequent transactions.
	first_leg = {}
	for row in entries:
		if row.source and row.target:
			first_leg.setdefault((row.voucher_no, row.voucher_detail_no), row.creation)
	for row in sorted(entries, key=lambda e: (
		e.posting_datetime, first_leg.get((e.voucher_no, e.voucher_detail_no), e.creation),
		e.voucher_no, e.voucher_detail_no, decimal(e.actual_qty) > 0, e.name,
	)):
		qty = abs(decimal(row.actual_qty))
		sign = 1 if decimal(row.actual_qty) > 0 else -1
		pieces = identities.get(row.serial_and_batch_bundle)
		if not pieces and row.serial_no:
			pieces = [(Decimal(1), serial.strip(), row.batch_no) for serial in row.serial_no.splitlines() if serial.strip()]
		for amount, serial, batch in pieces or []:
			take = min(amount, qty)
			warehouses[row.item_code].apply(row, take * sign, serial, batch)
			qty -= take
			if qty <= EPSILON:
				break
		if qty > EPSILON:
			warehouses[row.item_code].apply(row, qty * sign, None, row.batch_no)
		if row.source and row.target and sign > 0:
			warehouses[row.item_code].moves.pop((row.voucher_type, row.voucher_no, row.voucher_detail_no), None)
	return {code: layers.available() for code, layers in warehouses.items()}


def _purchase_prices(company, layers):
	purchase_rows = {
		layer.purchase_line for inventory in layers.values() for _warehouse, layer in inventory if layer.purchase_line
	}
	if not purchase_rows:
		return {}
	rows = frappe.db.sql(
		"""SELECT i.name,i.item_code,i.parent,i.base_net_amount,i.stock_qty
		FROM `tabPurchase Order Item` i JOIN `tabPurchase Order` p ON i.parent=p.name
		WHERE p.docstatus=1 AND p.company=%s AND i.name IN %s AND i.stock_qty>0 AND i.base_net_amount IS NOT NULL""",
		(company, tuple(sorted(purchase_rows))), as_dict=True,
	)
	return {row.name: (row.item_code, row.parent, decimal(row.base_net_amount) / decimal(row.stock_qty)) for row in rows}


def cost_inputs(company, codes):
	allowed = eligible_warehouses(company)
	layers = {}
	for start in range(0, len(codes), 32):
		layers.update(_replay(_entries(company, codes[start:start + 32]), allowed))
	return layers, _purchase_prices(company, layers)


def consume_for_cost(code, qty, layers, prices):
	"""Simulate consumption of one material. Zero price and missing price are distinct."""
	total = ZERO
	remaining = qty
	unpriced = ZERO
	details = []
	for warehouse, layer in layers.get(code, ()):
		take = min(layer.qty, remaining)
		remaining -= take
		if take <= EPSILON:
			break
		source = prices.get(layer.purchase_line)
		order, rate = (source[1], source[2]) if source and source[0] == code else (None, None)
		total += take * (rate or ZERO)
		if rate is None:
			unpriced += take
		details.append({
			"warehouse": warehouse, "qty": str(take), "purchase_order": order,
			"purchase_order_item": layer.purchase_line if order else None,
			"receipt": layer.receipt, "receipt_row": layer.receipt_row, "release": layer.released,
			"available_since": str(layer.arrival[0]), "rate": str(rate) if rate is not None else None,
		})
		if remaining <= EPSILON:
			break
	return total, max(remaining, ZERO), unpriced, details
