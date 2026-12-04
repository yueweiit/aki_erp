from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt


def prorated_amount(amount, total_qty, settled_qty, qty, precision):
	if not total_qty:
		return 0
	previous = flt(amount * settled_qty / total_qty, precision)
	current = flt(amount * (settled_qty + qty) / total_qty, precision)
	return flt(current - previous, precision)


def _allocate_amount(amount, weights, precision):
	total = sum(weights)
	if not total:
		return [0] * (len(weights) - 1) + [amount]
	used = 0
	shares = []
	for weight in weights:
		shares.append(prorated_amount(amount, total, used, weight, precision))
		used += weight
	return shares


def delivery_settlement_amounts(delivery):
	"""Allocate the posted net amount, taxes and final discount by delivery detail."""
	precision = delivery.precision("grand_total")
	details = defaultdict(dict)
	for detail in delivery.get("item_wise_tax_details") or []:
		by_item = details[detail.tax_row]
		by_item[detail.item_row] = by_item.get(detail.item_row, 0) + flt(detail.amount)

	items = delivery.items
	if not items:
		return {}
	lines = [frappe._dict(net_amount=flt(item.net_amount, precision), taxes={}, discount_amount=0) for item in items]
	for tax in delivery.taxes:
		amount = flt(tax.tax_amount_after_discount_amount, precision)
		if not amount:
			continue
		stored = details.get(tax.name) or {}
		weights = [stored.get(item.name, 0) for item in items]
		if not sum(weights):
			# Older delivery notes may predate native item-wise tax details.
			if len(items) == 1 or tax.charge_type == "Actual":
				weights = [line.net_amount for line in lines]
			elif tax.charge_type == "On Net Total" and not any(
				frappe.parse_json(item.item_tax_rate or "{}").get(tax.account_head) not in (None, tax.rate)
				for item in items
			):
				weights = [line.net_amount for line in lines]
			else:
				frappe.throw(_("Delivery Note {0} has no usable item-wise tax breakdown.").format(delivery.name))
		for line, share in zip(lines, _allocate_amount(amount, weights, precision), strict=True):
			line.taxes[tax.idx] = share

	for line in lines:
		line.tax_amount = flt(sum(line.taxes.values()), precision)
		line.amount = flt(line.net_amount + line.tax_amount, precision)
	remainder = flt(sum(line.amount for line in lines) - delivery.grand_total, precision)
	if delivery.get("is_cash_or_non_trade_discount"):
		shares = _allocate_amount(remainder, [line.amount for line in lines], precision)
		for line, share in zip(lines, shares, strict=True):
			line.discount_amount = share
			line.amount = flt(line.amount - share, precision)
	elif remainder:
		# Native inclusive-tax rounding can leave a minor-unit difference.
		if abs(remainder) > 10 ** -precision:
			frappe.throw(_("Delivery Note {0} does not balance to its posted item amounts.").format(delivery.name))
		lines[-1].net_amount = flt(lines[-1].net_amount - remainder, precision)
		lines[-1].amount = flt(lines[-1].amount - remainder, precision)
	return {item.name: line for item, line in zip(items, lines, strict=True)}
