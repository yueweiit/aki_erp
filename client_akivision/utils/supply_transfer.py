"""Cross-warehouse allocations. Only submitted native vouchers move stock."""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt

from client_akivision.utils import access_policy, quality_release, supply_stock
from client_akivision.utils.supply_stock import ACTIVE_CLAIM, EPSILON, lock_company, reference

TABLE = "AKI Supply Transfer"
LINK = "custom_aki_supply_transfer"
ACTIVE = f"""t.remaining_qty > 0 AND (EXISTS (SELECT 1 FROM `tabWork Order` w
	WHERE w.name=t.work_order AND w.company=t.company AND w.docstatus<2
	AND w.status NOT IN ('Closed','Cancelled','Stopped','Completed'))
	OR (IFNULL(t.work_order,'')='' AND EXISTS (SELECT 1 FROM `tabMaterial Request` mr
		WHERE mr.name=t.material_request AND mr.company=t.company AND mr.docstatus=1
		AND mr.auto_created_via_reorder=1 AND mr.status NOT IN ('Stopped','Cancelled'))))
	AND (COALESCE(t.demand,'')='' OR EXISTS (SELECT 1 FROM `tabAKI Supply Demand` d
		WHERE d.name=t.demand AND d.status!='Released' AND d.work_order=t.work_order
		AND d.company=t.company AND d.warehouse=t.target_warehouse AND d.item_code=t.item_code
		AND {ACTIVE_CLAIM}))"""


def _balances(rows, suffix):
	"""Read the shared stock pools once, without recursively counting transfers as soft claims."""
	pairs = {(r.item_code, wh) for r in rows for wh in (r.source_warehouse, r.target_warehouse)}
	params = (tuple(sorted(pairs)),)
	free, reserved, projected = defaultdict(float), defaultdict(float), defaultdict(float)
	for r in frappe.db.sql(
		"""SELECT item_code,warehouse,actual_qty,projected_qty FROM tabBin
		WHERE (item_code,warehouse) IN %s"""
		+ suffix,
		params,
		as_dict=True,
	):
		free[r.item_code, r.warehouse] = flt(r.actual_qty)
		projected[r.item_code, r.warehouse] = flt(r.projected_qty)
	for r in frappe.db.sql(
		f"""SELECT item_code,warehouse,voucher_type,voucher_no,{supply_stock.RESERVED_QTY} qty
		FROM `tabStock Reservation Entry` WHERE docstatus=1 AND (item_code,warehouse) IN %s"""
		+ suffix,
		params,
		as_dict=True,
	):
		free[r.item_code, r.warehouse] -= flt(r.qty)
		if r.voucher_type == "Work Order":
			reserved[r.item_code, r.warehouse, r.voucher_no] += flt(r.qty)
	for r in frappe.db.sql(
		f"""SELECT item_code,warehouse,soft_qty FROM `tabAKI Supply Demand` d
		WHERE (item_code,warehouse) IN %s AND status!='Released' AND soft_qty>0 AND {ACTIVE_CLAIM}"""
		+ suffix,
		params,
		as_dict=True,
	):
		free[r.item_code, r.warehouse] -= flt(r.soft_qty)
	return free, reserved, projected


def _work_needs(rows, suffix):
	works = tuple(sorted({t.work_order for t in rows if t.work_order}))
	needs = defaultdict(float)
	if not works:
		return needs
	for row in frappe.db.sql(
		"""SELECT w.name,w.skip_transfer,w.from_wip_warehouse,w.wip_warehouse,w.source_warehouse,
		i.item_code,i.source_warehouse AS component_source,i.required_qty,i.transferred_qty,
		i.returned_qty,i.consumed_qty FROM `tabWork Order` w JOIN `tabWork Order Item` i ON i.parent=w.name
		WHERE w.name IN %s AND i.item_code IN %s"""
		+ suffix,
		(works, tuple({t.item_code for t in rows})),
		as_dict=True,
	):
		wh = supply_stock.component_source(row, frappe._dict(source_warehouse=row.component_source))
		needs[row.item_code, wh, row.name] += supply_stock.component_remaining(row, row)
	return needs


def _reorder_limits(rows, suffix):
	"""A later receipt cannot restore units already consumed from an old replenishment."""
	names = tuple(t.name for t in rows if not t.work_order)
	if not names:
		return {}
	# The ledger balance since putaway bounds the quantity still attributable to this source.
	# Use live ledger entries so cancellation of an issue/transfer restores its units.
	return {
		r.name: r
		for r in frappe.db.sql(
			"""SELECT t.name,MIN(s.qty_after_transaction) AS retained,
			MAX(COALESCE(mi.projected_on_hand,0)+mi.stock_qty) AS target_level
			FROM `tabAKI Supply Transfer` t
			JOIN `tabMaterial Request Item` mi ON mi.parent=t.material_request AND mi.item_code=t.item_code
				AND mi.custom_aki_demand_warehouse=t.target_warehouse
			JOIN `tabStock Ledger Entry` origin ON origin.voucher_type=t.source_type
				AND origin.voucher_no=t.source_document AND origin.voucher_detail_no=t.source_row
				AND origin.warehouse=t.source_warehouse AND origin.item_code=t.item_code
				AND origin.is_cancelled=0 AND origin.actual_qty>0
			JOIN `tabStock Ledger Entry` s ON s.item_code=origin.item_code AND s.warehouse=origin.warehouse
				AND s.posting_datetime>=origin.posting_datetime AND s.is_cancelled=0
				AND (s.posting_datetime>origin.posting_datetime OR s.creation>=origin.creation)
			WHERE t.name IN %s GROUP BY t.name"""
			+ suffix,
			(names,),
			as_dict=True,
		)
	}


def transferable(company, items, *, lock=False, net_need=None):
	"""Allocate actual, unreserved units once. remaining_qty tracks voucher reversals only."""
	if not items:
		return []
	suffix = " FOR UPDATE" if lock else ""
	rows = frappe.db.sql(
		f"""SELECT t.*,d.required_qty,d.soft_qty FROM `tabAKI Supply Transfer` t
		LEFT JOIN `tabAKI Supply Demand` d ON d.name=t.demand
		WHERE t.company=%s AND t.item_code IN %s AND {ACTIVE}
		ORDER BY d.need_date IS NULL,d.need_date,t.creation,t.name"""
		+ suffix,
		(company, tuple(items)),
		as_dict=True,
	)
	if not rows:
		return []
	free, reserved, projected = _balances(rows, suffix)
	needs = _work_needs(rows, suffix)
	limits = _reorder_limits(rows, suffix)
	allocated_from, allocated_to = defaultdict(float), defaultdict(float)
	budgets = {}
	for t in rows:
		source = (t.item_code, t.source_warehouse)
		key = (t.item_code, t.target_warehouse, t.work_order)
		if t.work_order and key not in budgets:
			# A planner already knows the new net demand before it saves the new snapshot.
			if net_need and t.demand in net_need:
				budgets[key] = net_need[t.demand]
			else:
				required = min(needs[key], flt(t.required_qty)) if t.demand else needs[key]
				on_hand = reserved[key] + max(free[key[:2]] + flt(t.soft_qty), 0)
				budgets[key] = required - on_hand
		if t.work_order:
			limit = budgets[key]
		elif level := limits.get(t.name):
			target = key[:2]
			limit = min(
				flt(level.retained) - allocated_from[source],
				flt(level.target_level) - projected[target] - allocated_to[target],
			)
		else:
			limit = 0
		t.available_qty = max(min(flt(t.remaining_qty), free[source], limit), 0)
		free[source] -= t.available_qty
		if t.work_order:
			budgets[key] -= t.available_qty
		else:
			allocated_from[source] += t.available_qty
			allocated_to[key[:2]] += t.available_qty
	return rows


def outstanding(company, item, warehouse, *, lock=True):
	return sum(
		t.available_qty for t in transferable(company, [item], lock=lock) if t.source_warehouse == warehouse
	)


def coverage(demand, needed):
	if not demand.work_order or needed <= EPSILON:
		return []
	refs = []
	for row in transferable(demand.company, [demand.item_code], lock=True, net_need={demand.name: needed}):
		if row.demand != demand.name or row.available_qty <= EPSILON:
			continue
		take = min(needed, row.available_qty)
		refs.append(reference("Transfer", row.source_type, row.source_document, row.source_row, take))
		needed -= take
		if needed <= EPSILON:
			break
	return refs


def _record(doc, row, target, work, qty, *, demand=None, request=None):
	if not (work or request) or not target or qty <= EPSILON:
		return
	source = row.warehouse if doc.doctype == "Purchase Receipt" else row.t_warehouse
	if source == target:
		return
	# Private planning metadata only. The stock documents use the operator's normal roles.
	frappe.get_doc(
		dict(
			doctype=TABLE,
			company=doc.company,
			item_code=row.item_code,
			work_order=work,
			demand=demand,
			material_request=request,
			source_type=doc.doctype,
			source_document=doc.name,
			source_row=row.name,
			source_warehouse=source,
			target_warehouse=target,
			qty=qty,
			remaining_qty=qty,
		)
	).insert(ignore_permissions=True)


def _dedicated(po_row):
	"""Resolve production and reorder shares once, including consolidated purchases."""
	return frappe.db.sql(
		"""SELECT mr.name request, mr.custom_aki_supply_demand demand,
		src.work_order, COALESCE(src.warehouse,mi.custom_aki_demand_warehouse) warehouse,
		COALESCE(a.qty,i.qty)/NULLIF(i.qty,0) * CASE WHEN mr.auto_created_via_reorder=1 THEN 1
			ELSE src.qty/NULLIF((SELECT SUM(src2.qty) FROM `tabMaterial Request Source Detail` src2
				WHERE src2.parent=mr.name AND src2.item_code=i.item_code),0) END fraction
		FROM `tabPurchase Order Item` i
		LEFT JOIN (SELECT parent, purchase_order_item, material_request_item, SUM(qty) qty
			FROM `tabPurchase Order Source Allocation` WHERE purchase_order_item=%s
			GROUP BY parent,purchase_order_item,material_request_item) a
			ON a.purchase_order_item=i.name AND a.parent=i.parent
		JOIN `tabMaterial Request Item` mi ON mi.name=COALESCE(NULLIF(a.material_request_item,''),i.material_request_item)
		JOIN `tabMaterial Request` mr ON mr.name=mi.parent AND mr.docstatus=1
		LEFT JOIN `tabMaterial Request Source Detail` src ON src.parent=mr.name AND src.item_code=i.item_code
			AND src.parenttype='Material Request' AND src.parentfield='custom_shortage_source_allocations'
			AND mr.custom_production_shortage_request=1 AND COALESCE(mr.auto_created_via_reorder,0)=0
		LEFT JOIN `tabWork Order` w ON w.name=src.work_order AND w.company=mr.company AND w.docstatus<2
		WHERE i.name=%s AND IFNULL(i.warehouse,'')='' AND mi.item_code=i.item_code
		AND ((src.qty>0 AND w.name IS NOT NULL) OR
			(mr.auto_created_via_reorder=1 AND IFNULL(mi.custom_aki_demand_warehouse,'')!=''))
		ORDER BY mr.name,src.idx FOR UPDATE""",
		(po_row, po_row),
		as_dict=True,
	)


def credit_purchase(doc, row, po_row, qty, target):
	if not po_row or qty <= EPSILON:
		return
	lock_company(doc.company)
	if frappe.db.get_value(
		TABLE, {"source_row": row.name, "source_type": doc.doctype}, "name", for_update=True
	):
		return
	dedicated = _dedicated(po_row)
	claims = frappe.db.sql(
		f"""SELECT a.name,a.qty,a.held_qty,d.name demand,d.work_order,d.warehouse
		FROM `tabAKI Supply Allocation` a JOIN `tabAKI Supply Demand` d ON a.parent=d.name
		LEFT JOIN `tabSales Order Item` si ON si.name=d.sales_order_item AND si.parent=d.sales_order
		WHERE a.reference_row=%s AND a.kind IN ('Incoming','Dedicated') AND d.status!='Released'
		AND d.company=%s AND d.item_code=%s AND {ACTIVE_CLAIM}
		ORDER BY d.need_date,d.sales_order,si.idx,d.creation,d.name,a.idx FOR UPDATE""",
		(po_row, doc.company, row.item_code),
		as_dict=True,
	)
	left = qty
	# Dedicated lines keep their respective shares on every partial receipt.
	for part in dedicated:
		take = min(left, qty * flt(part.fraction))
		_record(doc, row, part.warehouse, part.work_order, take, demand=part.demand, request=part.request)
		left -= take
	# An urgent line can take unreceived units, never another line's posted inspection quantity.
	by_demand = {p.demand: p for p in dedicated if p.demand}
	held_left = sum(flt(c.held_qty) for c in claims if c.demand not in by_demand)
	for claim in claims:
		part = by_demand.get(claim.demand)
		if part:
			budget = qty * flt(part.fraction)
		else:
			held_left -= flt(claim.held_qty)
			budget = min(left, max(flt(claim.held_qty), left - held_left))
		take = min(budget, flt(claim.qty) + flt(claim.held_qty))
		if take <= EPSILON:
			continue
		held = min(take, flt(claim.held_qty))
		frappe.db.sql(
			"""UPDATE `tabAKI Supply Allocation` SET held_qty=held_qty-%s, qty=qty-%s
			WHERE name=%s""",
			(held, take - held, claim.name),
		)
		if target == claim.warehouse:
			frappe.db.sql(
				"UPDATE `tabAKI Supply Demand` SET soft_qty=soft_qty+%s WHERE name=%s", (take, claim.demand)
			)
		elif not part:
			_record(doc, row, claim.warehouse, claim.work_order, take, demand=claim.demand)
		if not part:
			left -= take


def record_putaway(doc, method=None):
	if doc.doctype == "Purchase Receipt":
		if not (
			doc.get("is_return") or doc.get("custom_aki_quarantine_receipt") or doc.get("is_subcontracted")
		):
			for row in doc.items:
				if row.purchase_order_item and row.warehouse:
					credit_purchase(doc, row, row.purchase_order_item, flt(row.stock_qty), row.warehouse)
	elif (
		doc.get("custom_quality_inspection")
		and frappe.db.get_value("Quality Inspection", doc.custom_quality_inspection, "reference_type")
		== "Purchase Receipt"
	):
		for row in doc.items:
			if row.custom_aki_release_kind == "Accepted":
				po_row = frappe.db.get_value(
					"Purchase Receipt Item", row.custom_aki_source_row, "purchase_order_item"
				)
				credit_purchase(doc, row, po_row, flt(row.transfer_qty), row.t_warehouse)


def _readable(t):
	return (
		frappe.has_permission("Stock Entry", "create")
		and frappe.has_permission(t.source_type, "read", doc=t.source_document)
		and frappe.has_permission("Company", "read", doc=t.company)
		and all(
			frappe.has_permission("Warehouse", "read", doc=wh) and access_policy.matches("Warehouse", wh)
			for wh in (t.source_warehouse, t.target_warehouse)
		)
	)


def pending(doc):
	if doc.doctype not in ("Stock Entry", "Purchase Receipt") or doc.docstatus != 1:
		return []
	items = frappe.get_all(
		TABLE,
		filters={
			"company": doc.company,
			"source_type": doc.doctype,
			"source_document": doc.name,
			"remaining_qty": [">", 0],
		},
		pluck="item_code",
	)
	return [
		dict(
			name=t.name,
			item_code=t.item_code,
			qty=t.available_qty,
			source=t.source_warehouse,
			target=t.target_warehouse,
		)
		for t in transferable(doc.company, set(items))
		if t.source_type == doc.doctype
		and t.source_document == doc.name
		and t.available_qty > EPSILON
		and _readable(t)
	]


def onload(doc, method=None):
	if rows := pending(doc):
		doc.set_onload("aki_pending_transfers", rows)


def _locked(name, company):
	lock_company(company)
	rows = frappe.db.sql(
		f"""SELECT t.* FROM `tabAKI Supply Transfer` t
		WHERE t.name=%s AND t.company=%s AND {ACTIVE} FOR UPDATE""",
		(name, company),
		as_dict=True,
	)
	if not rows or not _readable(rows[0]):
		frappe.throw(_("This transfer is no longer available."), frappe.PermissionError)
	t = rows[0]
	for warehouse in (t.source_warehouse, t.target_warehouse):
		quality_release.warehouse_allowed(warehouse, company, "Available")
	net = {}
	if t.demand:
		# A saved draft may outlive the sales quantity or work order on which it was based.
		from client_akivision.utils.supply_planning import work_references

		d = frappe.get_doc("AKI Supply Demand", t.demand, for_update=True)
		order = frappe.get_doc("Sales Order", d.sales_order, for_update=True)
		line = next((r for r in order.items if r.name == d.sales_order_item), None)
		if not line:
			frappe.throw(_("This transfer is no longer available."))
		work = frappe.get_doc("Work Order", t.work_order, for_update=True)
		required = supply_stock.live_required_qty(d, line, work)
		stock = supply_stock.component_stock(d, required)[0]
		production = work_references(order, line, work, d, False)
		net[d.name] = required - stock - sum(r.qty + r.held_qty for r in production)
	for live in transferable(company, [t.item_code], lock=True, net_need=net):
		if live.name == name:
			return live
	frappe.throw(_("This transfer is no longer available."))


@frappe.whitelist(methods=["POST"])
def prepare_transfer(name: str, company: str, qty: float):
	"""A warehouse operator explicitly initiates each transfer. Never submit on their behalf."""
	frappe.has_permission("Stock Entry", "create", throw=True)
	frappe.has_permission("Company", "read", doc=company, throw=True)
	t = _locked(name, company)
	if not 0 < flt(qty) <= t.available_qty:
		frappe.throw(_("Transfer quantity exceeds the outstanding demand."))
	existing = frappe.db.get_value(
		"Stock Entry Detail", {LINK: name, "docstatus": 0}, "parent", for_update=True
	)
	if existing:
		frappe.get_doc("Stock Entry", existing).check_permission("read")
		return existing
	uom = frappe.get_cached_value("Item", t.item_code, "stock_uom")
	entry = frappe.new_doc("Stock Entry")
	entry.update(dict(company=company, purpose="Material Transfer", stock_entry_type="Material Transfer"))
	entry.append(
		"items",
		dict(
			item_code=t.item_code,
			s_warehouse=t.source_warehouse,
			t_warehouse=t.target_warehouse,
			uom=uom,
			stock_uom=uom,
			conversion_factor=1,
			qty=qty,
			custom_aki_supply_transfer=t.name,
		),
	)
	entry.insert()
	return entry.name


def validate_move(doc, method=None):
	previous = doc.get_doc_before_save()
	if previous:
		links = {row.name: row.get(LINK) for row in previous.items if row.get(LINK)}
		if links and links != {row.name: row.get(LINK) for row in doc.items if row.get(LINK)}:
			frappe.throw(_("Transfer must match the pending item, warehouses and remaining quantity."))
	seen = set()
	for row in doc.items:
		if not (name := row.get(LINK)):
			continue
		t = _locked(name, doc.company)
		if (
			doc.purpose != "Material Transfer"
			or doc.get("custom_quality_inspection")
			or doc.get("add_to_transit")
			or row.item_code != t.item_code
			or row.s_warehouse != t.source_warehouse
			or row.t_warehouse != t.target_warehouse
			or not 0 < flt(row.transfer_qty) <= t.available_qty
			or name in seen
		):
			frappe.throw(_("Transfer must match the pending item, warehouses and remaining quantity."))
		seen.add(name)


def apply_move(doc, method=None):
	if doc.doctype == "Stock Entry":
		for row in doc.items:
			if not (key := row.get(LINK)):
				continue
			lock_company(doc.company)
			t = frappe.get_doc(TABLE, key, for_update=True)
			delta = flt(row.transfer_qty) * (1 if method == "on_submit" else -1)
			remaining = flt(t.remaining_qty) - delta
			if remaining < -EPSILON or remaining > flt(t.qty) + EPSILON:
				frappe.throw(_("Transfer quantity exceeds the outstanding demand."))
			frappe.db.set_value(TABLE, key, "remaining_qty", max(remaining, 0))
	if method == "on_cancel":
		filters = {"source_type": doc.doctype, "source_document": doc.name}
		transfers = frappe.db.get_values(
			TABLE, filters, ["name", "remaining_qty", "qty"], as_dict=True, for_update=True
		)
		if not transfers:
			return
		for t in transfers:
			if t.remaining_qty != t.qty or frappe.db.exists(
				"Stock Entry Detail", {LINK: t.name, "docstatus": 0}
			):
				frappe.throw(_("Cancel the linked warehouse transfer or remove its draft first."))
		frappe.db.delete(TABLE, filters)
