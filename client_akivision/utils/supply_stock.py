"""Stock-unit coverage for one sales or work-order demand, under the company planning lock."""

from collections import defaultdict

import frappe
from frappe import _
from frappe.model.document import get_document_cache_key
from frappe.utils import flt, get_datetime, getdate, now_datetime, today

EPSILON = 0.000001
COMPONENT_BATCH_SIZE = 48

# Ignore obsolete claims immediately, including records paused before the release hook existed.
ACTIVE_CLAIM = """NOT EXISTS (SELECT 1 FROM `tabSales Order` so WHERE so.name=d.sales_order
	AND (so.docstatus!=1 OR so.status IN ('Closed','On Hold','Cancelled') OR so.custom_aki_fulfilment_paused=1))
	AND (COALESCE(d.sales_order,'')!='' OR EXISTS (
		SELECT 1 FROM `tabWork Order` work JOIN `tabWork Order` root
			ON root.name=COALESCE(NULLIF(work.custom_root_work_order,''),work.name)
		WHERE work.name=d.work_order AND work.company=d.company AND work.docstatus<2
			AND work.status NOT IN ('Closed','Stopped','Completed','Cancelled')
			AND root.company=d.company AND root.docstatus=1
			AND root.status NOT IN ('Closed','Stopped','Completed','Cancelled')))"""
RESERVED_QTY = "GREATEST(reserved_qty-delivered_qty-transferred_qty-consumed_qty,0)"


def lock_company(company, *, wait_seconds=None):
	query = "SELECT name FROM tabCompany WHERE name=%s FOR UPDATE"
	if wait_seconds is not None:
		budget = int(wait_seconds)
		# MariaDB can queue the row lock with a per-statement time limit.
		query += f" WAIT {budget}" if frappe.db.db_type == "mariadb" and budget > 0 else " NOWAIT"
	frappe.db.sql(query, company)


class SupplyDemandLockMixin:
	def check_if_latest(self):
		# Native save locks the document before before_submit runs. Follow the
		# same company-first order as replanning and batch generation.
		from client_akivision.utils import supply_setup

		if self.get("custom_aki_supply_demand") or (
			self.doctype == "Work Order" and supply_setup.is_independent(self)
			and supply_setup.enabled(self.company) and supply_setup.independent_ready()
		):
			lock_company(self.company)
		return super().check_if_latest()


class SalesOrderSupplyLockMixin:
	def _uses_supply_plan(self):
		from client_akivision.utils import supply_setup

		return self.get(supply_setup.PLAN_SUPPLY_FIELD) or supply_setup.enabled(self.company)

	def check_if_latest(self):
		from client_akivision.utils import sales_warehouse

		self.flags.aki_unassigned_submit_parties = None
		if self.docstatus != 0 and self._uses_supply_plan():
			request_source = frappe.flags.get("aki_unassigned_sales_submit")
			if (
				self.docstatus == 1 and request_source and self.name == request_source and not self.is_new()
				and sales_warehouse.can_submit_unassigned(self)
			):
				# Keep the company credit limit stable until the native credit check
				# and order commit. Other eligible orders can share this lock.
				limits = frappe.db.sql(
					"SELECT credit_limit FROM tabCompany WHERE name=%s LOCK IN SHARE MODE", self.company
				)
				if not limits or flt(limits[0][0]) > 0:
					frappe.clear_document_cache("Company", self.company)
					raise sales_warehouse.SalesSubmitNeedsCompanyLock(self.name)
				result = super().check_if_latest()
				previous = self.get_doc_before_save()
				parties = (self.company, self.customer)
				if not previous or self._action != "submit" or (previous.company, previous.customer) != parties:
					raise sales_warehouse.SalesSubmitNeedsCompanyLock(self.name)
				self.flags.aki_unassigned_submit_parties = parties
				return result
			# The planner locks the same order and its lines under the company lock.
			lock_company(self.company)
		return super().check_if_latest()

	def run_before_save_methods(self):
		from client_akivision.utils import sales_warehouse

		super().run_before_save_methods()
		parties = self.flags.aki_unassigned_submit_parties
		if parties and (
			parties != (self.company, self.customer)
			or not self.get(sales_warehouse.PENDING) or not sales_warehouse.active_order(self)
			or not sales_warehouse.unassigned_submit_shape(self)
			or self.reserve_stock or any(row.reserve_stock for row in self.items)
		):
			# The Sales Order row is already locked. Retry from a new transaction
			# instead of acquiring the company lock out of order.
			raise sales_warehouse.SalesSubmitNeedsCompanyLock(self.name)

	def update_status(self, status):
		if self._uses_supply_plan():
			lock_company(self.company)
		return super().update_status(status)


def reference(kind, doctype, name, row="", qty=0, held=0, batch=""):
	return frappe._dict(
		kind=kind,
		reference_type=doctype,
		reference_name=name,
		reference_row=row,
		batch_key=batch,
		qty=qty,
		held_qty=held,
	)


def soft_claims(company, item, warehouse, *, demand="", sales_rows=(), lock=True):
	from client_akivision.utils.supply_transfer import outstanding

	return outstanding(company, item, warehouse, lock=lock) + flt(
		frappe.db.sql(
			f"""SELECT SUM(soft_qty) FROM `tabAKI Supply Demand` d
		WHERE company=%s AND item_code=%s AND warehouse=%s AND status!='Released' AND name!=%s
		AND NOT (sales_order_item IN %s AND COALESCE(work_order,'')='') AND {ACTIVE_CLAIM} {"FOR UPDATE" if lock else ""}""",
			(company, item, warehouse, demand, tuple(sales_rows) or ("",)),
		)[0][0]
	)


def available_stock(item, warehouse, work=None, sales_row=None, *, lock=True):
	actual = frappe.db.get_value(
		"Bin", {"item_code": item, "warehouse": warehouse}, "actual_qty", for_update=lock
	)
	reservations = frappe.db.sql(
		f"""SELECT voucher_type,voucher_no,voucher_detail_no, {RESERVED_QTY} qty
		FROM `tabStock Reservation Entry` WHERE docstatus=1 AND item_code=%s AND warehouse=%s""" + (" FOR UPDATE" if lock else ""),
		(item, warehouse),
		as_dict=True,
	)
	own = sum(
		flt(r.qty)
		for r in reservations
		if (work and r.voucher_type == "Work Order" and r.voucher_no == work)
		or (sales_row and r.voucher_type == "Sales Order" and r.voucher_detail_no == sales_row)
	)
	return flt(actual) - sum(flt(r.qty) for r in reservations), own


def component_items(codes):
	"""Read the inventory attributes of the items on one work order."""
	codes = sorted({code for code in codes if code})
	if not codes:
		return {}

	# Frappe invalidates the Item value cache on writes and clears it on transaction boundaries.
	cache = frappe.db.value_cache["Item"].setdefault(("client_akivision", "component_items"), {})
	fields = ["is_stock_item", "stock_uom"]
	details = {}
	missing = []
	for code in codes:
		if code in cache:
			details[code] = cache[code]
		elif item := frappe.local.cache.get(frappe.cache.make_key(get_document_cache_key("Item", code))):
			details[code] = frappe._dict({field: item.get(field) for field in fields})
		else:
			missing.append(code)

	if len(missing) > 1:
		items = frappe.get_all("Item", filters={"name": ["in", missing]}, fields=["name", *fields])
		details.update({item.name: item for item in items})
	# A historical link can differ from the stored name under the database collation.
	for code in missing:
		if code not in details:
			details[code] = frappe.get_cached_value("Item", code, fields, as_dict=True)
	cache.update(details)
	return details


def component_stock(demand, required=None, *, lock=True):
	free, own = available_stock(demand.item_code, demand.warehouse, demand.work_order, lock=lock)
	other = soft_claims(demand.company, demand.item_code, demand.warehouse, demand=demand.name, lock=lock)
	stock = min(demand.required_qty if required is None else required, own + max(free - other, 0))
	return stock, max(stock - own, 0)


def component_quantities(demands, *, lock=True):
	"""Read a work order's component capacity in stock units, in the input order."""
	if len(demands) < 2 or frappe.db.db_type != "mariadb":
		return [component_stock(demand, lock=lock)[0] for demand in demands]

	quantities = []
	for start in range(0, len(demands), COMPONENT_BATCH_SIZE):
		quantities.extend(_component_batch(demands[start:start + COMPONENT_BATCH_SIZE], lock))
	return quantities


def posted_component_balances(pairs):
	"""Read the stock ledger as of one posting time for the requested item and warehouse pairs."""
	from erpnext.stock.utils import get_stock_balance

	pairs = list(dict.fromkeys(pairs))
	if len(pairs) < 2 or frappe.db.db_type != "mariadb":
		return {pair: flt(get_stock_balance(*pair)) for pair in pairs}

	frappe.has_permission("Item", "read", throw=True)
	cutoff = now_datetime()
	# Bind each pair and cutoff directly so MariaDB can use all three in the ledger index range.
	lookup = """SELECT %s AS part_index, (
		SELECT qty_after_transaction FROM `tabStock Ledger Entry`
		WHERE item_code=%s AND warehouse=%s AND is_cancelled=0 AND posting_datetime<=%s
		ORDER BY posting_datetime DESC, creation DESC LIMIT 1
	) AS qty"""
	balances = {}
	for start in range(0, len(pairs), COMPONENT_BATCH_SIZE):
		batch = pairs[start:start + COMPONENT_BATCH_SIZE]
		values = tuple(
			value for index, (item_code, warehouse) in enumerate(batch) for value in (index, item_code, warehouse, cutoff)
		)
		rows = frappe.db.sql(" UNION ALL ".join([lookup] * len(batch)), values)
		balances.update((batch[index], flt(qty)) for index, qty in rows)
	return balances


def _component_batch(demands, lock):
	from client_akivision.utils.supply_transfer import transferable

	company = demands[0].company
	work_order = demands[0].work_order
	suffix = "FOR UPDATE" if lock else ""
	parts = " UNION ALL ".join(
		"SELECT %s AS part_index, %s AS demand_name, %s AS item_code, %s AS warehouse"
		for _ in demands
	)
	parameters = tuple(
		value for index, demand in enumerate(demands)
		for value in (index, demand.name, demand.item_code, demand.warehouse)
	)
	# Keep an indexed equality lookup for each pair. The ordinals map historical
	# spellings using the database's collation, including pairs without a Bin.
	balances = frappe.db.sql(
		f"""SELECT p.part_index,
			(SELECT b.actual_qty FROM tabBin b
			 WHERE b.item_code=p.item_code AND b.warehouse=p.warehouse LIMIT 1 {suffix}) AS actual,
			(SELECT SUM({RESERVED_QTY}) FROM `tabStock Reservation Entry` s
			 WHERE s.item_code=p.item_code AND s.warehouse=p.warehouse AND s.docstatus=1 {suffix}) AS reserved,
			(SELECT SUM({RESERVED_QTY}) FROM `tabStock Reservation Entry` s
			 WHERE s.item_code=p.item_code AND s.warehouse=p.warehouse AND s.docstatus=1
			 AND BINARY s.voucher_type='Work Order' AND BINARY s.voucher_no=BINARY %s {suffix}) AS own,
			(SELECT SUM(d.soft_qty) FROM `tabAKI Supply Demand` d
			 WHERE d.company=%s AND d.item_code=p.item_code AND d.warehouse=p.warehouse
			 AND d.status!='Released' AND d.name!=p.demand_name
			 AND NOT (d.sales_order_item='' AND COALESCE(d.work_order,'')='')
			 AND {ACTIVE_CLAIM} {suffix}) AS soft
		FROM ({parts}) p ORDER BY p.part_index""",
		(work_order, company, *parameters),
		as_dict=True,
	)
	transfers = {
		row.name: row for row in transferable(company, sorted({d.item_code for d in demands}), lock=lock)
		if row.available_qty > 0
	}
	outstanding = defaultdict(float)
	if transfers:
		for index, name in frappe.db.sql(
			f"""SELECT p.part_index, t.name FROM ({parts}) p
			JOIN `tabAKI Supply Transfer` t ON t.item_code=p.item_code AND t.source_warehouse=p.warehouse
			WHERE t.name IN %s {suffix}""",
			(*parameters, tuple(transfers)),
		):
			row = transfers[name]
			if row.source_warehouse == demands[index].warehouse:
				outstanding[index] += row.available_qty
	return [
		min(demands[b.part_index].required_qty, flt(b.own) + max(
			flt(b.actual) - flt(b.reserved) - flt(b.soft) - outstanding[b.part_index], 0
		))
		for b in balances
	]


AVAILABLE_BIN_FILTERS = """w.company=%s AND w.is_group=0 AND w.disabled=0
	AND COALESCE(NULLIF(w.custom_aki_stock_state,''),'Available')='Available'
	AND b.actual_qty>0 AND b.warehouse NOT IN %s"""


def available_bins(company, item, *, warehouse=None, excluded=None):
	from client_akivision.utils.sample_loan_settings import reserved_warehouses

	excluded = tuple(reserved_warehouses(company) if excluded is None else excluded) or ("",)
	by_warehouse = "AND b.warehouse=%s" if warehouse else ""
	values = (item, warehouse, company, excluded) if warehouse else (item, company, excluded)
	return frappe.db.sql(
		f"""SELECT b.warehouse FROM `tabBin` b JOIN `tabWarehouse` w ON w.name=b.warehouse
		WHERE b.item_code=%s {by_warehouse} AND {AVAILABLE_BIN_FILTERS} ORDER BY b.warehouse FOR UPDATE""",
		values,
		pluck=True,
	)


def _available_bin_rows(company, items, *, source_pairs=None, excluded=None):
	from client_akivision.utils.sample_loan_settings import reserved_warehouses

	if source_pairs is not None and not source_pairs:
		return []
	excluded = tuple(reserved_warehouses(company) if excluded is None else excluded) or ("",)
	by_warehouse = "AND (b.item_code,b.warehouse) IN %s" if source_pairs else ""
	values = (tuple(items),)
	if source_pairs:
		values += (tuple(sorted(source_pairs)),)
	return frappe.db.sql(
		f"""SELECT b.item_code,b.warehouse,b.actual_qty FROM `tabBin` b JOIN `tabWarehouse` w ON w.name=b.warehouse
		WHERE b.item_code IN %s {by_warehouse} AND {AVAILABLE_BIN_FILTERS} ORDER BY b.item_code,b.warehouse FOR UPDATE""",
		(*values, company, excluded),
		as_dict=True,
	)


class SalesAllocationStock:
	"""Locked stock pools for one sales priority slice, before any delivery posting."""

	def __init__(self, company, items, sales_rows, *, source_pairs=None, excluded=None):
		self.company = company
		self.warehouses = defaultdict(list)
		self.free = {}
		self.transfers = {}
		for row in _available_bin_rows(company, sorted(items), source_pairs=source_pairs, excluded=excluded):
			self.warehouses[row.item_code].append(row.warehouse)
			self.free[row.item_code, row.warehouse] = flt(row.actual_qty)
		if not self.free:
			return
		pairs = tuple(self.free)
		# Limit the locking read to the relevant item ranges. MariaDB can choose
		# a full scan for a tuple IN, acquiring locks on unrelated reservations.
		items = tuple(self.warehouses)
		item_index = " FORCE INDEX (item_code)" if frappe.db.db_type == "mariadb" else ""
		for row in frappe.db.sql(
			f"""SELECT item_code,warehouse,SUM({RESERVED_QTY}) qty FROM `tabStock Reservation Entry`{item_index}
			WHERE docstatus=1 AND item_code IN %s AND (item_code,warehouse) IN %s
			GROUP BY item_code,warehouse FOR UPDATE""",
			(items, pairs),
			as_dict=True,
		):
			self.free[row.item_code, row.warehouse] -= flt(row.qty)
		self._read_transfers(items)
		for row in frappe.db.sql(
			f"""SELECT item_code,warehouse,SUM(soft_qty) qty FROM `tabAKI Supply Demand` d
			WHERE company=%s AND item_code IN %s AND (item_code,warehouse) IN %s AND status!='Released'
			AND NOT (sales_order_item IN %s AND COALESCE(work_order,'')='') AND {ACTIVE_CLAIM}
			GROUP BY item_code,warehouse FOR UPDATE""",
			(company, items, pairs, tuple(sales_rows)),
			as_dict=True,
		):
			self.free[row.item_code, row.warehouse] -= flt(row.qty)

	def _read_transfers(self, items):
		from client_akivision.utils.supply_transfer import transferable

		for item in items:
			self.transfers[item] = {}
		for row in transferable(self.company, items, lock=True):
			reserved = self.transfers[row.item_code]
			wh = row.source_warehouse
			reserved[wh] = reserved.get(wh, 0) + row.available_qty

	def available(self, item, warehouse):
		if self.transfers[item] is None:
			self._read_transfers([item])
		return max(self.free[item, warehouse] - self.transfers[item].get(warehouse, 0), 0)

	def consume(self, item, warehouse, qty):
		self.free[item, warehouse] -= qty
		# Transfers may share the source or use this warehouse as a target.
		# Re-evaluate their limits after a native reservation changes the pool.
		if self.transfers[item]:
			self.transfers[item] = None


def component_source(work, row):
	if work.skip_transfer and work.from_wip_warehouse:
		return work.wip_warehouse
	return row.source_warehouse or work.source_warehouse


def component_remaining(work, row, unused_output=0):
	required = flt(row.required_qty)
	if unused_output > 0 and flt(work.qty) > 0:
		required *= max(flt(work.qty) - unused_output, 0) / flt(work.qty)
	issued = flt(row.consumed_qty) if work.skip_transfer else flt(row.transferred_qty) - flt(row.returned_qty)
	return max(required - issued, 0)


def current_demand_stock(demand, required, order):
	"""Count usable stock once, including this line's own reservations, under the planning lock."""
	if demand.work_order:
		return component_stock(demand, required)[0]

	from client_akivision.utils.automatic_delivery import drafts

	open_drafts = drafts(order)
	from client_akivision.utils.sample_loan_settings import reserved_warehouses as sample_warehouses
	warehouses = [] if demand.warehouse in sample_warehouses(demand.company) else [demand.warehouse]
	if len(open_drafts) <= 1 and all(d.custom_auto_fulfilment for d in open_drafts):
		warehouses = available_bins(demand.company, demand.item_code)
	available = 0
	for warehouse in warehouses:
		free, own = available_stock(demand.item_code, warehouse, sales_row=demand.sales_order_item)
		other = soft_claims(demand.company, demand.item_code, warehouse, demand=demand.name)
		available += own + max(free - other, 0)
	return min(required, available)


def live_required_qty(demand, row, work, *, lock=True, for_choice=False):
	"""Check the root line before approving a supply document or using a child work order."""
	from client_akivision.utils.sales_order_auto_fulfilment import _get_pending_stock_qty
	from client_akivision.utils.supply_planning import OPEN_WORK
	from client_akivision.utils.supply_setup import active_work, plan_quantity_changed_at, remaining_stock_build

	if demand.get("root_work_order"):
		root = (work if work and work.name == demand.root_work_order else
			frappe.get_doc("Work Order", demand.root_work_order, for_update=lock))
		if (not active_work(root, root=True) or not active_work(work) or work.company != demand.company
				or (work.name != root.name and work.get("custom_root_work_order") != root.name)):
			return 0
		pending = sum(component_remaining(work, component) for component in work.required_items
			if component.item_code == demand.item_code and component_source(work, component) == demand.warehouse)
		if for_choice and abs(pending - flt(demand.required_qty)) > EPSILON:
			frappe.throw(_("Refresh the supply plan before selecting a source."))
		return min(flt(demand.required_qty), pending)

	pending = _get_pending_stock_qty(row)
	# Approval and transfers cap to the planned quantity. A decision must also catch an increase
	# before applying that cap, even when the queued replan has not updated the demand yet.
	if for_choice and not work and abs(pending - flt(demand.required_qty)) > EPSILON:
		frappe.throw(_("Refresh the supply plan before selecting a source."))
	if work:
		root_name = work.get("custom_root_work_order")
		root = frappe.get_doc("Work Order", root_name, for_update=lock) if root_name else work
		same_sales_line = (
			root.company == demand.company and root.sales_order == demand.sales_order and root.sales_order_item == row.name
		)
		stock_build = (
			same_sales_line and root.docstatus == 1 and root.status not in OPEN_WORK
			and remaining_stock_build(root) > EPSILON
		)
		# A child work order can still supply an approved stock build after sales delivery ends.
		changed_at = plan_quantity_changed_at(root) if same_sales_line else None
		recalculate = _(
			"Recalculate supply after the sales or work order quantity change before approving this document."
		)
		if changed_at and get_datetime(demand.modified) < changed_at:
			frappe.throw(recalculate)
		if pending > EPSILON or stock_build:
			root_required = frappe.db.get_value(
				"AKI Supply Demand",
				{
					"sales_order": demand.sales_order,
					"sales_order_item": demand.sales_order_item,
					"work_order": ["is", "not set"],
					"status": ["!=", "Released"],
				},
				"required_qty",
				for_update=lock,
			)
			if for_choice and abs(pending - flt(root_required)) > EPSILON:
				frappe.throw(_("Refresh the supply plan before selecting a source."))
			if pending + EPSILON < flt(root_required) or (root_required is None and pending > EPSILON):
				frappe.throw(recalculate)
		pending = (
			sum(
				component_remaining(work, r)
				for r in work.required_items
				if r.item_code == demand.item_code
				and component_source(work, r) == demand.warehouse
			)
			if (pending > EPSILON or stock_build) and work.docstatus < 2 and work.status not in OPEN_WORK
			else 0
		)
	return min(flt(demand.required_qty), pending)


def demand_source(demand, *, lock=True):
	"""Resolve the actual source document without fabricating a sales reference for production."""
	from client_akivision.utils import supply_setup

	if demand.get("root_work_order"):
		root = frappe.get_doc("Work Order", demand.root_work_order, for_update=lock)
		if (root.company == demand.company and supply_setup.is_independent(root)
				and supply_setup.active_work(root, root=True) and supply_setup.enabled(root.company)):
			return root, None
		return None, None
	if not demand.sales_order:
		return None, None
	order = frappe.get_doc("Sales Order", demand.sales_order, for_update=lock)
	if (
		order.company != demand.company or order.docstatus != 1 or order.status in ("Closed", "On Hold", "Cancelled")
		or order.get("custom_aki_fulfilment_paused") or not order.get(supply_setup.PLAN_SUPPLY_FIELD)
	):
		return None, None
	row = next((r for r in order.items if r.name == demand.sales_order_item), None)
	return (order, row) if row else (None, None)


def excess_supply(demand):
	"""Guard approvals between an order change and its after-commit planning job."""
	order, row = demand_source(demand)
	if not order:
		frappe.throw(_("The source demand is inactive. Review its linked documents."))
	balance, _refs = current_supply_balance(demand, order, row)
	return max(balance, 0)


def current_supply_balance(demand, order, row, *, for_choice=False):
	"""Under the company lock, return signed coverage less demand and the contributing documents."""
	from client_akivision.utils.supply_planning import work_references

	work = frappe.get_doc("Work Order", demand.work_order, for_update=True) if demand.work_order else None
	live_required = live_required_qty(demand, row, work, for_choice=for_choice)

	on_hand = current_demand_stock(demand, live_required, order)
	ambiguous = bool(row and sum(r.item_code == row.item_code for r in order.items) > 1)
	works = work_references(order, row, work, demand, ambiguous)
	work_qty = sum(r.qty + r.held_qty for r in works)
	refs = purchase_coverage(demand, live_required - on_hand - work_qty)
	covered = on_hand + work_qty + sum(r.qty + r.held_qty for r in refs)
	return covered - live_required, [*works, *refs]


def pending_quarantine_qty(source_type, qty, *, include_rejected=False):
	# r is the receipt detail, p its parent. Both inspection and release quantities are stock units.
	# A return from quarantine reduces the uninspected balance. Returns after release
	# come from a different warehouse and have already left this pool.
	returned = ""
	if source_type == "Purchase Receipt":
		returned = """-COALESCE((SELECT SUM(ABS(ret.stock_qty)) FROM `tabPurchase Receipt Item` ret
			JOIN `tabPurchase Receipt` pr ON pr.name=ret.parent WHERE pr.docstatus=1 AND pr.is_return=1
			AND pr.return_against=p.name AND ret.purchase_receipt_item=r.name AND ret.warehouse=r.warehouse),0)"""
	if include_rejected:
		# For a workflow shutdown, rejected units still need to leave quarantine.
		# Supply planning below excludes them as soon as inspection is submitted.
		warehouse = "r.warehouse" if source_type == "Purchase Receipt" else "r.t_warehouse"
		return f"""GREATEST({qty} {returned}
			-COALESCE((SELECT SUM(s.transfer_qty) FROM `tabStock Entry Detail` s WHERE s.docstatus=1
				AND s.custom_aki_release_kind IN ('Accepted','Rejected') AND s.custom_aki_source_row=r.name
				AND s.s_warehouse={warehouse} AND s.item_code=r.item_code),0),0)"""
	return f"""GREATEST({qty} {returned}
		-COALESCE((SELECT SUM(q.custom_rejected_qty) FROM `tabQuality Inspection` q
			WHERE q.docstatus=1 AND q.reference_type='{source_type}' AND q.reference_name=p.name
			AND q.custom_aki_source_row=r.name),0)
		-COALESCE((SELECT SUM(s.transfer_qty) FROM `tabStock Entry Detail` s WHERE s.docstatus=1
			AND s.custom_aki_release_kind='Accepted' AND s.custom_aki_source_row=r.name),0),0)"""


def purchase_rows(demand):
	"""Read each PO item once, including native and consolidated MR attribution."""
	requests = frappe.db.sql(
		"""SELECT i.name, i.parent FROM `tabMaterial Request Item` i
		JOIN `tabMaterial Request` m ON m.name=i.parent
		WHERE m.company=%s AND i.item_code=%s AND (i.warehouse=%s OR COALESCE(i.warehouse,'')='')
			AND m.material_request_type='Purchase' AND (m.custom_aki_supply_demand=%s
			OR i.sales_order=%s OR i.sales_order_item=%s OR m.custom_shortage_source_sales_order=%s
			OR %s IN (m.work_order,m.custom_shortage_source_work_order,m.custom_layered_work_order))
			ORDER BY m.name,i.name FOR UPDATE""",
		(
			demand.company,
			demand.item_code,
			demand.warehouse,
			demand.name,
			demand.sales_order,
			demand.sales_order_item,
			demand.sales_order,
			demand.work_order or None,
		),
		as_dict=True,
	)
	params = dict(
		company=demand.company,
		item=demand.item_code,
		warehouse=demand.warehouse,
		so=demand.sales_order,
		line=demand.sales_order_item,
		requests=tuple({r.parent for r in requests}) or (None,),
		rows=tuple(r.name for r in requests) or (None,),
	)
	held = pending_quarantine_qty("Purchase Receipt", "r.stock_qty")
	return frappe.db.sql(
		f"""SELECT i.name, i.parent, i.stock_qty, i.qty, i.conversion_factor,
		i.received_qty, i.warehouse, i.schedule_date, i.sales_order, i.sales_order_item,
		i.material_request_item, i.material_request, i.project, po.project AS header_project,
		po.docstatus, po.status, po.supplier
		FROM `tabPurchase Order Item` i JOIN `tabPurchase Order` po ON po.name=i.parent
		WHERE po.company=%(company)s AND po.docstatus<2 AND i.item_code=%(item)s
		AND (i.warehouse=%(warehouse)s OR COALESCE(i.warehouse,'')='')
		AND COALESCE(i.delivered_by_supplier,0)=0 AND COALESCE(po.is_subcontracted,0)=0
		AND (i.sales_order=%(so)s OR i.sales_order_item=%(line)s OR i.material_request IN %(requests)s
			OR i.material_request_item IN %(rows)s OR EXISTS (SELECT 1 FROM `tabPurchase Order Source Allocation` a
				WHERE a.purchase_order_item=i.name AND a.material_request_item IN %(rows)s)
			OR (po.docstatus=1 AND ((po.status NOT IN ('Closed','On Hold') AND COALESCE(i.received_qty,0)<i.qty)
				OR EXISTS (SELECT 1 FROM `tabPurchase Receipt Item` r JOIN `tabPurchase Receipt` p ON p.name=r.parent
					WHERE r.purchase_order_item=i.name AND p.docstatus=1 AND p.is_return=0
					AND p.custom_aki_quarantine_receipt=1 AND {held}>0))))
		ORDER BY po.name,i.idx FOR UPDATE""",
		params,
		as_dict=True,
	)


def quarantine_quantities(source, names):
	if not names:
		return {}
	# Both queries use stock units, including inspection quantities keyed to the original receipt row.
	if source == "Purchase Order":
		table, parent, key, qty = (
			"Purchase Receipt Item",
			"Purchase Receipt",
			"r.purchase_order_item",
			"r.stock_qty",
		)
		extra = "AND p.is_return=0"
	else:
		table, parent, key, qty = "Stock Entry Detail", "Stock Entry", "p.work_order", "r.transfer_qty"
		extra = "AND r.is_finished_item=1"
	rows = frappe.db.sql(
		f"""SELECT {key} source, SUM({pending_quarantine_qty(parent, qty)}) held
		FROM `tab{table}` r JOIN `tab{parent}` p ON p.name=r.parent
		WHERE {key} IN %s AND p.docstatus=1 AND p.custom_aki_quarantine_receipt=1 {extra}
		GROUP BY {key} FOR UPDATE""",
		(tuple(names),),
		as_dict=True,
	)
	return {row.source: flt(row.held) for row in rows}


def delivery_lots(row, plans, held):
	"""Consume posted receipts against delivery batches in date order, in stock units."""
	factor = flt(row.conversion_factor) or 1
	batches = [(p.name, getdate(p.planned_date), flt(p.planned_qty) * factor) for p in plans]
	unplanned = flt(row.stock_qty) - sum(qty for _, _, qty in batches)
	if unplanned > EPSILON and row.schedule_date:
		batches.append(("", getdate(row.schedule_date), unplanned))
	received = max(flt(row.received_qty) * factor, 0)
	finished = max(received - held, 0)
	for key, date, qty in sorted(batches, key=lambda b: (b[1], b[0])):
		posted = min(qty, received)
		done = min(posted, finished)
		received -= posted
		finished -= done
		open_qty = 0 if row.status in ("Closed", "On Hold", "Cancelled") else qty - posted
		yield date, key, open_qty, posted - done


class PurchaseCoverageInputs:
	"""Reuse locked PO inputs within a planning pass. Claims are read live for each demand."""

	def __init__(self):
		self.loaded = set()
		self.held = {}
		self.shares = defaultdict(dict)
		self.plans = defaultdict(list)

	def read_quarantine(self, rows):
		names = tuple(row.name for row in rows if row.name not in self.loaded)
		self.held.update(quarantine_quantities("Purchase Order", names))
		return names

	def read_order_links(self, names):
		if not names:
			return
		for row in frappe.db.sql(
			"""SELECT purchase_order_item, material_request_item, SUM(qty) qty
			FROM `tabPurchase Order Source Allocation` WHERE purchase_order_item IN %s
			GROUP BY purchase_order_item,material_request_item FOR UPDATE""",
			(names,),
			as_dict=True,
		):
			self.shares[row.purchase_order_item][row.material_request_item] = flt(row.qty)
		for row in frappe.db.sql(
			"""SELECT name,purchase_order_item,planned_date,planned_qty
			FROM `tabPurchase Order Delivery Plan` WHERE purchase_order_item IN %s FOR UPDATE""",
			(names,),
			as_dict=True,
		):
			self.plans[row.purchase_order_item].append(row)
		self.loaded.update(names)


def purchase_coverage(demand, net_need, *, sales_idx=None, sales_submitted=None, displaced=None, inputs=None):
	"""Dedicated requests and their POs form one chain. Only unbound, submitted PO lots are shared."""
	po_rows = purchase_rows(demand)
	po_names = tuple(p.name for p in po_rows) or ("",)
	if inputs is None:
		inputs = PurchaseCoverageInputs()
	unread_orders = inputs.read_quarantine(po_rows)
	requests = frappe.db.sql(
		"""SELECT i.name, i.parent, i.stock_qty, i.sales_order, i.sales_order_item,
		mr.work_order, mr.custom_shortage_source_work_order AS source_work, mr.custom_layered_work_order AS layered_work,
		mr.custom_aki_supply_demand AS demand, mr.custom_shortage_source_sales_order AS source_order,
		mr.status, mr.docstatus, i.project, i.custom_aki_demand_warehouse AS reorder_source,
		(SELECT MIN(src.warehouse) FROM `tabMaterial Request Source Detail` src
			WHERE src.parent=i.parent AND src.item_code=i.item_code) AS shortage_warehouse
		FROM `tabMaterial Request Item` i JOIN `tabMaterial Request` mr ON mr.name=i.parent
		WHERE mr.company=%s AND mr.material_request_type='Purchase' AND i.item_code=%s
		AND (i.warehouse=%s OR COALESCE(i.warehouse,'')='')
		AND (mr.custom_aki_supply_demand=%s OR i.sales_order=%s OR i.sales_order_item=%s OR mr.custom_shortage_source_sales_order=%s
			OR %s IN (mr.work_order,mr.custom_shortage_source_work_order,mr.custom_layered_work_order)
			OR i.name IN (SELECT material_request_item FROM `tabPurchase Order Item` WHERE name IN %s)
			OR i.parent IN (SELECT material_request FROM `tabPurchase Order Item` WHERE name IN %s)
			OR i.name IN (SELECT material_request_item FROM `tabPurchase Order Source Allocation` WHERE purchase_order_item IN %s))
		ORDER BY mr.name,i.idx FOR UPDATE""",
		(
			demand.company,
			demand.item_code,
			demand.warehouse,
			demand.name,
			demand.sales_order,
			demand.sales_order_item,
			demand.sales_order,
			demand.work_order or None,
			po_names,
			po_names,
			po_names,
		),
		as_dict=True,
	)

	legacy = [
		r
		for r in (*requests, *po_rows)
		if (r.get("sales_order") or r.get("source_order")) == demand.sales_order
		and not r.get("sales_order_item")
		and not (r.get("work_order") or r.get("source_work") or r.get("layered_work"))
	]
	legacy_line = None
	if legacy and not demand.work_order:
		matches = frappe.db.sql(
			"""SELECT i.name FROM `tabSales Order Item` i JOIN `tabSales Order` s ON s.name=i.parent
			WHERE i.parent=%s AND i.item_code=%s AND COALESCE(NULLIF(i.warehouse,''),s.set_warehouse)=%s FOR UPDATE""",
			(demand.sales_order, demand.item_code, demand.warehouse),
			pluck=True,
		)
		if len(matches) == 1:
			legacy_line = matches[0]

	def belongs(row):
		if row.demand:
			return row.demand == demand.name
		if row.shortage_warehouse and row.shortage_warehouse != demand.warehouse:
			return False
		if demand.work_order:
			return demand.work_order in (row.work_order, row.source_work, row.layered_work)
		return row.sales_order_item == demand.sales_order_item or (
			row in legacy and legacy_line == demand.sales_order_item
		)

	own = {r.name: r for r in requests if belongs(r)}
	bound = {
		r.name
		for r in requests
		if r.demand
		or r.sales_order
		or r.source_order
		or r.work_order
		or r.source_work
		or r.layered_work
		or r.project
		or r.sales_order_item
		or r.reorder_source
	}
	inputs.read_order_links(unread_orders)
	ordered = defaultdict(float)
	from client_akivision.utils.supply_transfer import coverage

	refs, lots = coverage(demand, net_need), []
	for p in po_rows:
		sources = inputs.shares[p.name]
		if p.material_request_item and not (set(sources) - {p.material_request_item}):
			sources = {p.material_request_item: p.qty}
		if p.material_request and not sources:
			matches = [r for r in requests if r.parent == p.material_request]
			if len(matches) == 1:
				sources = {matches[0].name: p.qty}
			elif any(r.name in bound for r in matches) or not matches:
				if any(r.name in own for r in matches):
					refs.append(reference("Unassigned", "Purchase Order", p.parent, p.name))
				continue
		covered = sum(flt(q) for key, q in sources.items() if key in own)
		direct = not demand.work_order and (
			p.sales_order_item == demand.sales_order_item
			or (p in legacy and not sources and legacy_line == demand.sales_order_item)
		)
		fraction = 1 if direct else min(covered / p.qty, 1) if p.qty else 0
		factor = flt(p.conversion_factor) or 1
		for key, amount in sources.items():
			if p.status != "Closed":
				ordered[key] += flt(amount) * factor
			else:
				ordered[key] += min(flt(p.received_qty) / p.qty, 1) * flt(amount) * factor if p.qty else 0
		held = inputs.held.get(p.name, 0)
		if fraction:
			open_qty = max(flt(p.stock_qty) - flt(p.received_qty) * factor, 0) if p.status != "Closed" else 0
			refs.append(
				reference(
					"Dedicated", "Purchase Order", p.parent, p.name, open_qty * fraction, held * fraction
				)
			)
		elif p.docstatus == 1 and not (
			p.sales_order or p.sales_order_item or p.project or p.header_project or bound.intersection(sources)
			or (set(sources) - {r.name for r in requests})
		):
			for date, batch, qty, quarantined in delivery_lots(p, inputs.plans[p.name], held):
				if qty > EPSILON or quarantined > EPSILON:
					lots.append((date, p.name, batch, p.parent, qty, quarantined))
	for key, r in own.items():
		unordered = (
			max(flt(r.stock_qty) - ordered[key], 0)
			if r.docstatus < 2 and r.status not in ("Stopped", "Cancelled")
			else 0
		)
		refs.append(reference("Request", "Material Request", r.parent, key, unordered))
	if not demand.work_order and not legacy_line:
		for r in legacy:
			if (
				r.docstatus < 2
				and r.status not in ("Closed", "Stopped", "Cancelled", "Received", "Completed")
				and flt(r.stock_qty) > EPSILON
			):
				doctype = "Purchase Order" if r in po_rows else "Material Request"
				refs.append(reference("Unassigned", doctype, r.parent, r.name))
	# An unplaced request can still be reduced if another order releases a firm, timely PO lot.
	remaining = max(net_need - sum(r.qty + r.held_qty for r in refs if r.kind != "Request"), 0)
	if remaining <= EPSILON or not lots:
		return refs
	shared = {p.name for p in po_rows if not p.warehouse}
	claims = defaultdict(list)
	stamp = "d.creation"
	order_join = ""
	if sales_submitted:
		from client_akivision.utils.supply_setup import SUPPLY_SUBMITTED

		order_join = "LEFT JOIN `tabSales Order` s ON s.name=d.sales_order"
		stamp = "COALESCE(s.creation,d.creation)"
		if frappe.get_meta("Sales Order").has_field(SUPPLY_SUBMITTED):
			stamp = f"COALESCE(s.{SUPPLY_SUBMITTED},s.creation,d.creation)"
	for r in frappe.db.sql(
		f"""SELECT a.name allocation,a.reference_row,a.batch_key,a.qty,a.held_qty,d.name,d.need_date,
			d.sales_order,si.idx,d.incoming_qty,d.held_qty held_total,d.status,d.required_qty,d.arranged_qty,d.stock_qty,
			{stamp} AS submitted
		FROM `tabAKI Supply Allocation` a JOIN `tabAKI Supply Demand` d ON d.name=a.parent
		LEFT JOIN `tabSales Order Item` si ON si.name=d.sales_order_item AND si.parent=d.sales_order
		{order_join}
		WHERE a.kind='Incoming' AND a.reference_row IN %s AND d.company=%s AND d.item_code=%s
			AND d.status!='Released' AND {ACTIVE_CLAIM}
		ORDER BY d.need_date,submitted,d.sales_order,si.idx,d.creation,d.name,a.idx FOR UPDATE""",
		(po_names, demand.company, demand.item_code),
		as_dict=True,
	):
		claims[r.reference_row, r.batch_key or ""].append(r)
	for date, row, batch, parent, qty, held in sorted(lots):
		if date > getdate(demand.need_date) or date < getdate(today()):
			qty = 0
		take, take_held = _allocate_lot(
			demand, remaining, qty, held, claims[row, batch], sales_idx, displaced if row in shared else None,
			sales_submitted=sales_submitted,
		)
		if take + take_held > EPSILON:
			refs.append(reference("Incoming", "Purchase Order", parent, row, take, take_held, batch))
			remaining -= take + take_held
		if remaining <= EPSILON:
			break
	return refs


def _allocate_lot(demand, remaining, qty, held, claims, sales_idx, displaced, *, sales_submitted=None):
	"""A posted receipt stays with its holder. Only planning may move unreceived units."""
	# A receipt can post before its planning job runs. Respect existing held allocations first,
	# then credit newly posted units to the original claimants in sales-line order.
	unassigned = max(held - sum(flt(r.held_qty) for r in claims), 0)
	free, available_held = qty, held
	later = []
	for r in claims:
		posted = min(unassigned, flt(r.qty))
		unassigned -= posted
		if r.name == demand.name:
			continue
		unreceived = flt(r.qty) - posted
		available_held -= flt(r.held_qty) + posted
		free -= unreceived
		# Persist the receipt even when there is enough free stock for the new order.
		# Otherwise its earlier delivery date would claim the receipt on the next run.
		if displaced is not None and posted > EPSILON:
			displaced.append((r, 0, posted))
		if (
			displaced is not None and sales_idx and r.idx and unreceived > EPSILON
			and (getdate(r.need_date), str(r.get("submitted") or ""), r.sales_order, r.idx)
			> (getdate(demand.need_date), str(sales_submitted or ""), demand.sales_order, sales_idx)
		):
			later.append((r, unreceived))
	take_held = min(remaining, max(available_held, 0))
	take = min(remaining - take_held, max(free + sum(q for _, q in later), 0))
	if take > EPSILON and take > free + EPSILON:
		replace = take - free
		for claim, unreceived in reversed(later):
			released = min(replace, unreceived)
			displaced.append((claim, released, 0))
			replace -= released
			if replace <= EPSILON:
				break
	return take, take_held
