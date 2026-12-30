# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
from frappe.query_builder.functions import Coalesce, Sum
from frappe.utils import cint, create_batch, cstr, flt, nowdate, nowtime
from pypika.terms import Tuple

from erpnext.controllers.stock_controller import create_repost_item_valuation_entry


def repost(only_actual=False, allow_negative_stock=False, allow_zero_rate=False, only_bin=False):
	"""
	Repost everything!
	"""
	frappe.db.auto_commit_on_many_writes = 1

	if allow_negative_stock:
		existing_allow_negative_stock = frappe.get_single_value("Stock Settings", "allow_negative_stock")
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)

	item_warehouses = frappe.db.sql(
		"""
		select distinct item_code, warehouse
		from
			(select item_code, warehouse from tabBin
			union
			select item_code, warehouse from `tabStock Ledger Entry`) a
	"""
	)
	for d in item_warehouses:
		try:
			repost_stock(d[0], d[1], allow_zero_rate, only_actual, only_bin, allow_negative_stock)
			if not frappe.in_test:
				frappe.db.commit()
		except Exception:
			frappe.db.rollback()

	if allow_negative_stock:
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", existing_allow_negative_stock)
	frappe.db.auto_commit_on_many_writes = 0


def repost_stock(
	item_code,
	warehouse,
	allow_zero_rate=False,
	only_actual=False,
	only_bin=False,
	allow_negative_stock=False,
):
	if not only_bin:
		repost_actual_qty(item_code, warehouse, allow_zero_rate, allow_negative_stock)

	if item_code and warehouse and not only_actual:
		qty_dict = {
			"reserved_qty": get_reserved_qty(item_code, warehouse),
			"indented_qty": get_indented_qty(item_code, warehouse),
			"ordered_qty": get_ordered_qty(item_code, warehouse),
			"planned_qty": get_planned_qty(item_code, warehouse),
		}
		if only_bin:
			qty_dict.update({"actual_qty": get_balance_qty_from_sle(item_code, warehouse)})

		update_bin_qty(item_code, warehouse, qty_dict)


def repost_actual_qty(item_code, warehouse, allow_zero_rate=False, allow_negative_stock=False):
	create_repost_item_valuation_entry(
		{
			"item_code": item_code,
			"warehouse": warehouse,
			"posting_date": "1900-01-01",
			"posting_time": "00:01",
			"allow_negative_stock": allow_negative_stock,
			"allow_zero_rate": allow_zero_rate,
		}
	)


def get_balance_qty_from_sle(item_code, warehouse):
	balance_qty = frappe.db.sql(
		"""select qty_after_transaction from `tabStock Ledger Entry`
		where item_code=%s and warehouse=%s and is_cancelled=0
		order by posting_datetime desc, creation desc
		limit 1""",
		(item_code, warehouse),
	)

	return flt(balance_qty[0][0]) if balance_qty else 0.0


def get_reserved_qty(item_code, warehouse):
	quantities = get_reserved_qty_by_bin([(item_code, warehouse)])
	return next(iter(quantities.values()), 0.0)


def get_reserved_qty_by_bin(item_warehouses):
	pairs = tuple(item_warehouses)
	if not pairs:
		return {}
	dont_reserve_on_return = cint(
		frappe.get_cached_value("Selling Settings", "Selling Settings", "dont_reserve_sales_order_qty_on_sales_return")
	)
	values = {"dont_reserve_on_return": dont_reserve_on_return}
	if len(pairs) == 1:
		condition = "{line}.item_code=%(item)s AND {line}.warehouse=%(warehouse)s"
		values["item"], values["warehouse"] = pairs[0]
	else:
		condition = "{line}.item_code IN %(items)s AND ({line}.item_code,{line}.warehouse) IN %(pairs)s"
		values["items"] = tuple(dict.fromkeys(item for item, _warehouse in pairs))
		values["pairs"] = pairs
	totals = get_bin_quantities(
		pairs,
		f"""SELECT item_code, warehouse,
			SUM(stock_qty * ((qty - delivered_qty
				- CASE WHEN %(dont_reserve_on_return)s!=0 THEN returned_qty ELSE 0 END) / qty)) AS qty
		FROM (
			SELECT p.item_code, p.warehouse, p.qty AS stock_qty, i.qty, i.delivered_qty,
				i.returned_qty, p.parent, p.name
			FROM `tabPacked Item` p
			JOIN `tabSales Order` so ON so.name=p.parent
			JOIN `tabSales Order Item` i ON i.name=p.parent_detail_docname AND i.delivered_by_supplier=0
			WHERE {condition.format(line="p")} AND p.parenttype='Sales Order'
			AND p.item_code!=p.parent_item AND so.docstatus=1 AND so.status NOT IN ('On Hold','Closed')
			UNION
			SELECT i.item_code, i.warehouse, i.stock_qty, i.qty, i.delivered_qty,
				i.returned_qty, i.parent, i.name
			FROM `tabSales Order Item` i JOIN `tabSales Order` so ON so.name=i.parent
			WHERE {condition.format(line="i")} AND COALESCE(i.delivered_by_supplier,0)=0
			AND so.docstatus=1 AND so.status NOT IN ('On Hold','Closed')
		) rows_to_reserve WHERE qty>=delivered_qty GROUP BY item_code,warehouse""",
		values,
	)
	return {pair: flt(qty) for pair, qty in totals.items()}


def get_bin_quantities(pairs, query, values):
	"""Map grouped item_code, warehouse and qty results to the requested bin keys."""
	return {pair: qty for pair, (qty,) in _get_bin_values(pairs, query, values, "qty").items()}


def get_bin_stock_levels(item_warehouses):
	"""Read recorded and projected quantities for the requested item and warehouse pairs."""
	result = {}
	bin = frappe.qb.DocType("Bin")
	for pairs in create_batch(sorted(set(item_warehouses)), 100):
		query = frappe.qb.from_(bin).select(bin.item_code, bin.warehouse, bin.actual_qty, bin.projected_qty)
		if len(pairs) == 1:
			item, warehouse = pairs[0]
			query = query.where((bin.item_code == item) & (bin.warehouse == warehouse))
		else:
			query = query.where(
				bin.item_code.isin(list(dict.fromkeys(item for item, _ in pairs)))
				& Tuple(bin.item_code, bin.warehouse).isin(pairs)
			)
		result.update(_get_bin_values(pairs, *query.walk(), "actual_qty", "projected_qty"))
	return result


def _get_bin_values(pairs, query, values, *fields):
	if len(pairs) == 1:
		return {pairs[0]: tuple(row[2:]) for row in frappe.db.sql(query, values)}

	# Match in SQL so historical link spellings follow the database collation.
	# The ordinal preserves each input key even when several spellings match one bin.
	parameters = dict(values)
	keys = []
	for index, (item, warehouse) in enumerate(pairs):
		item_param = f"bin_item_{index}"
		warehouse_param = f"bin_warehouse_{index}"
		parameters[item_param] = item
		parameters[warehouse_param] = warehouse
		keys.append(
			f"SELECT {index} AS bin_index, %({item_param})s AS item_code, %({warehouse_param})s AS warehouse"
		)
	bins = " UNION ALL ".join(keys)
	columns = ", ".join(f"totals.{field}" for field in fields)
	rows = frappe.db.sql(
		f"""SELECT bins.bin_index, {columns} FROM ({query}) totals
		JOIN ({bins}) bins ON totals.item_code=bins.item_code AND totals.warehouse=bins.warehouse""",
		parameters,
	)
	return {pairs[row[0]]: tuple(row[1:]) for row in rows}


def get_indented_qty(item_code, warehouse):
	# Ordered Qty is always maintained in stock UOM
	inward_qty = frappe.db.sql(
		"""
		select sum(mr_item.stock_qty - mr_item.ordered_qty)
		from `tabMaterial Request Item` mr_item, `tabMaterial Request` mr
		where mr_item.item_code=%s and mr_item.warehouse=%s
			and mr.material_request_type in ('Purchase', 'Manufacture', 'Customer Provided', 'Material Transfer')
			and mr_item.stock_qty > mr_item.ordered_qty and mr_item.parent=mr.name
			and mr.status!='Stopped' and mr.docstatus=1
	""",
		(item_code, warehouse),
	)
	inward_qty = flt(inward_qty[0][0]) if inward_qty else 0

	outward_qty = frappe.db.sql(
		"""
		select sum(mr_item.stock_qty - mr_item.ordered_qty)
		from `tabMaterial Request Item` mr_item, `tabMaterial Request` mr
		where mr_item.item_code=%s and mr_item.warehouse=%s
			and mr.material_request_type = 'Material Issue'
			and mr_item.stock_qty > mr_item.ordered_qty and mr_item.parent=mr.name
			and mr.status!='Stopped' and mr.docstatus=1
	""",
		(item_code, warehouse),
	)
	outward_qty = flt(outward_qty[0][0]) if outward_qty else 0

	requested_qty = inward_qty - outward_qty

	return requested_qty


def get_ordered_qty(item_code, warehouse):
	"""Return the pending Purchase Order and Subcontracting Order quantity for one bin."""
	return flt(get_purchase_order_qty(item_code, warehouse)) + flt(get_subcontracting_order_qty(item_code, warehouse))


def get_ordered_qty_by_bin(item_warehouses):
	pairs = list(item_warehouses)
	if not pairs:
		return {}
	purchased = _pending_order_qty(pairs, "Purchase Order", "Delivered")
	subcontracted = _pending_order_qty(pairs, "Subcontracting Order", "Completed")
	return {key: flt(purchased.get(key)) + flt(subcontracted.get(key)) for key in pairs}


def get_purchase_order_qty(item_code, warehouse):
	quantities = _pending_order_qty([(item_code, warehouse)], "Purchase Order", "Delivered")
	return next(iter(quantities.values()), None)


def get_subcontracting_order_qty(item_code, warehouse):
	quantities = _pending_order_qty([(item_code, warehouse)], "Subcontracting Order", "Completed")
	return next(iter(quantities.values()), None)


def _pending_order_qty(pairs, doctype, completed_status):
	order = frappe.qb.DocType(doctype)
	line = frappe.qb.DocType(f"{doctype} Item")
	if len(pairs) == 1:
		item, warehouse = pairs[0]
		match = (line.item_code == item) & (line.warehouse == warehouse)
	else:
		items = list(dict.fromkeys(item for item, _warehouse in pairs))
		match = line.item_code.isin(items) & Tuple(line.item_code, line.warehouse).isin(pairs)
	query = (
		frappe.qb.from_(line)
		.join(order)
		.on(line.parent == order.name)
		.select(
			line.item_code,
			line.warehouse,
			Sum((line.qty - line.received_qty) * line.conversion_factor).as_("qty"),
		)
		.where(
			match
			& (line.qty > line.received_qty)
			& (order.status.notin(["Closed", completed_status]))
			& (order.docstatus == 1)
		)
		.groupby(line.item_code, line.warehouse)
	)
	if doctype == "Purchase Order":
		query = query.where(Coalesce(line.delivered_by_supplier, 0) == 0)
	return get_bin_quantities(pairs, *query.walk())


def get_planned_qty(item_code, warehouse):
	planned_qty = frappe.db.sql(
		"""
		select sum(qty - produced_qty) from `tabWork Order`
		where production_item = %s and fg_warehouse = %s and status not in ('Stopped', 'Completed', 'Closed')
		and docstatus=1 and qty > produced_qty""",
		(item_code, warehouse),
	)

	return flt(planned_qty[0][0]) if planned_qty else 0


def update_bin_qty(item_code, warehouse, qty_dict=None):
	from erpnext.stock.utils import get_bin

	bin = get_bin(item_code, warehouse)
	changes = {field: flt(value) for field, value in qty_dict.items() if flt(bin.get(field)) != flt(value)}
	if changes:
		bin.update(changes)
		bin.set_projected_qty()
		changes["projected_qty"] = bin.projected_qty
		frappe.db.set_value("Bin", bin.name, changes)


def set_stock_balance_as_per_serial_no(
	item_code=None, posting_date=None, posting_time=None, fiscal_year=None
):
	if not posting_date:
		posting_date = nowdate()
	if not posting_time:
		posting_time = nowtime()

	condition = " and item.name=%s" % frappe.db.escape(item_code, percent=False) if item_code else ""

	bin = frappe.db.sql(
		"""select bin.item_code, bin.warehouse, bin.actual_qty, item.stock_uom
		from `tabBin` bin, tabItem item
		where bin.item_code = item.name and item.has_serial_no = 1 %s"""
		% condition
	)

	for d in bin:
		serial_nos = frappe.db.sql(
			"""select count(name) from `tabSerial No`
			where item_code=%s and warehouse=%s and docstatus < 2""",
			(d[0], d[1]),
		)

		sle = frappe.db.sql(
			"""select valuation_rate, company from `tabStock Ledger Entry`
			where item_code = %s and warehouse = %s and is_cancelled = 0
			order by posting_date desc limit 1""",
			(d[0], d[1]),
		)

		sle_dict = {
			"doctype": "Stock Ledger Entry",
			"item_code": d[0],
			"warehouse": d[1],
			"transaction_date": nowdate(),
			"posting_date": posting_date,
			"posting_time": posting_time,
			"voucher_type": "Stock Reconciliation (Manual)",
			"voucher_no": "",
			"voucher_detail_no": "",
			"actual_qty": flt(serial_nos[0][0]) - flt(d[2]),
			"stock_uom": d[3],
			"incoming_rate": sle and flt(serial_nos[0][0]) > flt(d[2]) and flt(sle[0][0]) or 0,
			"company": sle and cstr(sle[0][1]) or 0,
			"batch_no": "",
			"serial_no": "",
		}

		sle_doc = frappe.get_doc(sle_dict)
		sle_doc.flags.ignore_validate = True
		sle_doc.flags.ignore_links = True
		sle_doc.insert()

		args = sle_dict.copy()
		args.update({"sle_id": sle_doc.name})

		create_repost_item_valuation_entry(
			{
				"item_code": d[0],
				"warehouse": d[1],
				"posting_date": posting_date,
				"posting_time": posting_time,
			}
		)
