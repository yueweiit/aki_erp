"""Retry transient conflicts before committing a native submit or fulfilment job."""

from functools import partial, wraps
from hashlib import sha256
from random import uniform
from time import monotonic, sleep

import frappe
from frappe.client import submit as native_submit
from frappe.desk.form.save import savedocs as native_savedocs
from frappe.utils import cint, cstr
from redis.exceptions import RedisError

from client_akivision.utils.short_redis_connection import short_redis_connection

FULFILMENT_DOCUMENTS = {
	"Sales Order", "Delivery Note", "Purchase Order", "Purchase Receipt",
	"Material Request", "Quality Inspection", "Work Order", "Stock Entry",
}
RETRY_DELAYS = (0.04, 0.08, 0.16, 0.32, 0.55)
GATE_WAIT_SECONDS = 25


@frappe.whitelist(methods=["POST", "PUT"])
def savedocs(doc, action):
	if action == "Submit":
		return _submit(native_savedocs, doc, action)
	return native_savedocs(doc, action)


@frappe.whitelist(methods=["POST", "PUT"])
def submit(doc):
	return _submit(native_submit, doc)


def _submit(operation, doc, *args):
	data = frappe.parse_json(doc) if frappe.request else None
	if not isinstance(data, dict) or not data.get("name") or data.get("__islocal"):
		return operation(doc, *args)
	doctype = data.get("doctype")
	if doctype not in FULFILMENT_DOCUMENTS:
		return operation(doc, *args)
	lock_purchase_stock = None
	if frappe.db.db_type == "mariadb":
		if doctype == "Purchase Receipt":
			lock_purchase_stock = partial(_lock_receipt_ordered_bins, data)
		elif doctype == "Purchase Order":
			lock_purchase_stock = partial(_lock_ordered_bins_for_purchase_order, data)
	planning_company = _planning_company(data)
	if doctype == "Work Order" and planning_company and not data.get("custom_aki_supply_demand"):
		# Independent production also updates shared Bin balances. Acquire the
		# company lock before the handler opens a stock or document snapshot.
		if company := planning_company():
			from client_akivision.utils.supply_stock import lock_company

			_restart_read_transaction()
			lock_company(company, wait_seconds=GATE_WAIT_SECONDS)
	if doctype == "Sales Order" and frappe.db.db_type == "mariadb":
		operation = _allow_unassigned_submit_once(operation, data["name"])
	return _retry(
		operation, doc, *args, lock_keys=_retry_keys(data), planning_company=planning_company,
		lock_purchase_stock=lock_purchase_stock,
	)


def _allow_unassigned_submit_once(operation, name):
	"""Only the original request attempt can submit without the company lock."""
	first_attempt = True

	def submit_sales_order(*args):
		nonlocal first_attempt
		previous = frappe.flags.get("aki_unassigned_sales_submit")
		frappe.flags.aki_unassigned_sales_submit = name if first_attempt else None
		first_attempt = False
		try:
			return operation(*args)
		finally:
			frappe.flags.aki_unassigned_sales_submit = previous

	return submit_sales_order


def _planning_company(data):
	doctype, name, company = data["doctype"], data.get("name"), data.get("company")
	if doctype not in ("Sales Order", "Work Order", "Material Request") or not all(
		isinstance(value, str) and value for value in (name, company)
	):
		return None
	if doctype == "Material Request" and not data.get("custom_aki_supply_demand"):
		return None
	return partial(_authorized_planning_company, doctype, name, company, data)


def _authorized_planning_company(doctype, name, company, data):
	from client_akivision.utils import supply_setup

	try:
		source = frappe.get_doc(doctype, name)
	except frappe.DoesNotExistError:
		return  # The native handler reports a deleted or invalid source.
	if source.company != company or source.docstatus != 0 or not source.has_permission("submit"):
		return
	if doctype == "Sales Order":
		if not (data.get("custom_aki_plan_supply") or supply_setup.enabled(company)):
			return
	elif not source.get("custom_aki_supply_demand") and not (
		doctype == "Work Order" and supply_setup.enabled(company) and supply_setup.is_independent(source)
		and supply_setup.independent_ready()
	):
		return

	return company


def _retry_keys(data):
	company = data.get("company")
	fallback = (f"aki_fulfilment_submit:{company}",) if isinstance(company, str) and company else ()
	doctype = data["doctype"]
	planning_document = doctype in ("Work Order", "Material Request") and data.get("custom_aki_supply_demand")
	if (
		(not planning_document and doctype not in ("Sales Order", "Purchase Order", "Purchase Receipt"))
		or data.get("is_subcontracted") or data.get("is_return") or data.get("inter_company_order_reference")
		or data.get("packed_items") or data.get("custom_source_allocations")
	):
		return fallback
	rows = data.get("required_items" if doctype == "Work Order" else "items")
	if not isinstance(rows, list) or not rows or len(rows) > 100:
		return fallback
	codes = [data.get("production_item")] if doctype == "Work Order" else []
	for row in rows:
		codes.append(row.get("item_code") if isinstance(row, dict) else None)
	if any(not isinstance(code, str) or not code or len(code) > 140 for code in codes):
		return fallback
	items = set(codes)
	if len(items) > 16:
		return fallback
	# Same-item submissions can contend on the Item master across companies.
	return tuple(f"aki_fulfilment_submit_item:{sha256(code.encode()).hexdigest()}" for code in sorted(items))


def retry_job(operation):
	@wraps(operation)
	def run(*args, **kwargs):
		return run_job(operation, *args, **kwargs)

	return run


def run_job(operation, *args, before_retry=None, **kwargs):
	failures = (frappe.QueryDeadlockError, frappe.QueryTimeoutError)
	if getattr(frappe.local, "job", None):
		# Stay in the original worker context and effective user. Restart
		# only the database transaction, not the entire RQ job.
		return _retry(operation, *args, retry_on=failures, before_retry=before_retry, **kwargs)
	try:
		return operation(*args, **kwargs)
	except failures as error:
		frappe.db.rollback()
		raise frappe.RetryBackgroundJobError from error


def _retry(
	operation, *args, retry_on=None, lock_keys=(), before_retry=None, planning_company=None,
	lock_purchase_stock=None, **kwargs,
):
	retry_on = retry_on or (frappe.QueryDeadlockError,)
	committed = False
	locks = []
	gates = None
	gate_client = None
	gate_deadline = None
	defer_release = False
	message_count = len(frappe.local.message_log)
	saving_count = len(frappe.flags.currently_saving)

	def release():
		if locks:
			frappe.local.aki_submit_retry_cleanup = None
			_release_gates(locks)

	def finish():
		nonlocal gate_client
		try:
			release()
		finally:
			if gate_client is not None:
				gate_client.close()
				gate_client = None

	def release_after_transaction():
		if defer_release:
			finish()

	def mark_committed():
		nonlocal committed
		committed = True
		release_after_transaction()

	try:
		for attempt, delay in enumerate((*RETRY_DELAYS, None)):
			try:
				if attempt and before_retry:
					before_retry()
				if attempt and lock_purchase_stock and gate_deadline is not None:
					lock_purchase_stock(gate_deadline)
				# Register after preparing the retry transaction and before the
				# native handler adds its own enqueue callbacks.
				frappe.db.after_commit.add(mark_committed)
				if locks:
					frappe.db.after_rollback.add(release_after_transaction)
				# Native handlers reparse the original payload. Workers reread the
				# source by name and perform their original locked balance checks.
				result = operation(*args, **kwargs)
			except retry_on:
				if delay is None or committed:
					raise
				if lock_keys and gate_deadline is None:
					gate_deadline = monotonic() + GATE_WAIT_SECONDS
				try:
					frappe.db.rollback()
				finally:
					release()
				_clear_read_caches()
				del frappe.local.message_log[message_count:]
				del frappe.flags.currently_saving[saving_count:]
				backoff = uniform(delay / 2, delay)
				if gate_deadline is None:
					sleep(backoff)
					continue
				remaining = gate_deadline - monotonic()
				if remaining <= 0:
					raise
				sleep(min(backoff, remaining))
				if monotonic() >= gate_deadline:
					raise
				if gates is None:
					gate_client, gates = _open_gates(lock_keys)
				if not _acquire_gates(gates, locks, None, gate_deadline, planning_company=planning_company):
					raise
			else:
				if locks and not committed:
					defer_release = True
					frappe.local.aki_submit_retry_cleanup = finish
				return result
	finally:
		if not defer_release:
			try:
				if locks and not committed:
					frappe.db.rollback()
			finally:
				finish()


def _clear_read_caches():
	frappe.local.cache.clear()
	if request_cache := getattr(frappe.local, "request_cache", None):
		request_cache.clear()


def _restart_read_transaction():
	frappe.db.rollback()
	_clear_read_caches()


def _lock_with_deadline(deadline, query, values, *, nowait=False):
	remaining = deadline - monotonic()
	if remaining <= 0:
		raise frappe.QueryTimeoutError()
	seconds = 0 if nowait else int(remaining)
	wait = f"WAIT {seconds}" if seconds else "NOWAIT"
	return frappe.db.sql(f"{query} FOR UPDATE {wait}", values)


def _standalone_purchase_rows(order):
	"""Return stable identifiers for a saved order whose stock writes have no linked source."""
	if (
		order.get("custom_source_allocations") or order.get("inter_company_order_reference")
		or any(cint(order.get(field)) for field in ("is_subcontracted", "is_internal_supplier"))
	):
		return None
	rows = order.get("items")
	if not isinstance(rows, list) or not rows or len(rows) > 100:
		return None
	keys = set()
	for row in rows:
		if cint(row.get("delivered_by_supplier")) or any(row.get(link) for link in (
			"material_request", "material_request_item", "sales_order", "sales_order_item",
			"production_plan", "production_plan_sub_assembly_item", "blanket_order", "supplier_quotation",
		)):
			return None
		name, item, warehouse = row.get("name"), row.get("item_code"), row.get("warehouse")
		if not all(isinstance(value, str) and value for value in (name, item)):
			return None
		if warehouse is not None and not isinstance(warehouse, str):
			return None
		keys.add((name, item, warehouse or None, cint(row.get("is_free_item"))))
	return keys


def _lock_ordered_bins_for_purchase_order(data, deadline):
	"""Keep the purchase order's stock balance current across a native retry."""
	name, company = data.get("name"), data.get("company")
	if not all(isinstance(value, str) and value for value in (name, company)):
		return
	if not isinstance(data.get("items"), list) or not all(isinstance(row, dict) for row in data["items"]):
		return
	rows = _standalone_purchase_rows(data)
	if not rows:
		return
	source = frappe.get_doc("Purchase Order", name)
	if (
		source.docstatus != 0 or source.company != company or cstr(source.modified) != cstr(data.get("modified"))
		or cstr(source.get("set_warehouse")) != cstr(data.get("set_warehouse"))
		or rows != _standalone_purchase_rows(source) or not source.has_permission("submit")
	):
		return

	default_warehouse = source.get("set_warehouse")
	candidates = {
		(item, warehouse or default_warehouse)
		for _row, item, warehouse, _free in rows
		if warehouse or default_warehouse
	}
	codes = {item for item, _warehouse in candidates}
	if len(codes) > 1:
		from client_akivision.utils.supply_stock import component_items

		stock_codes = {code for code, item in component_items(codes).items() if item and item.is_stock_item}
	else:
		stock_codes = {code for code in codes if frappe.get_cached_value("Item", code, "is_stock_item")}
	pairs = sorted(pair for pair in candidates if pair[0] in stock_codes)
	warehouses = {warehouse for _, warehouse in pairs}
	if any(frappe.get_cached_value("Warehouse", warehouse, "company") != company for warehouse in warehouses):
		return
	bins = _purchase_bin_names(pairs)
	if not bins:
		return
	rate_items = set()
	if not cint(frappe.db.get_single_value("Buying Settings", "disable_last_purchase_rate")):
		rate_items = {item for _row, item, _warehouse, free in rows if not free}

	# End the authorization snapshot before locking. Native submission locks
	# the saved order before updating Item purchase rates and stock balances.
	_restart_read_transaction()
	lock_rows = partial(_lock_with_deadline, deadline)
	if not lock_rows(
		"SELECT name FROM `tabPurchase Order` WHERE name=%s AND company=%s AND docstatus=0 AND modified=%s",
		(name, company, source.modified),
	):
		return
	try:
		for item in sorted(rate_items):
			lock_rows("SELECT name FROM `tabItem` WHERE name=%s", item, nowait=True)
	except frappe.QueryTimeoutError:
		# Native submission may skip the rate write. Release every SQL lock from
		# the preflight before retrying natively, so Item still comes before Bin.
		_restart_read_transaction()
		if monotonic() >= deadline:
			raise
		return
	for balance in bins:
		lock_rows("SELECT name FROM `tabBin` WHERE name=%s", balance)


def _purchase_bin_names(pairs):
	if not pairs:
		return ()
	if len(pairs) == 1:
		item, warehouse = pairs[0]
		name = frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, "name")
		return (name,) if name else ()

	from erpnext.stock.stock_balance import _get_bin_values

	# Match pairs with the database collation and lock by the original order.
	bins = _get_bin_values(pairs, """SELECT item_code,warehouse,name FROM `tabBin`
		WHERE item_code IN %(items)s AND (item_code,warehouse) IN %(pairs)s""",
		{"items": tuple(dict.fromkeys(item for item, _warehouse in pairs)), "pairs": tuple(pairs)}, "name")
	return tuple(dict.fromkeys(bins[pair][0] for pair in pairs if pair in bins))


def _receipt_order_items(items):
	return {
		(order, detail) for row in items
		if isinstance(order := row.get("purchase_order"), str) and order
		and isinstance(detail := row.get("purchase_order_item"), str) and detail
	}


def _lock_receipt_ordered_bins(data, deadline):
	"""Protect the purchase order warehouses before the retried native stock read."""
	items = data.get("items")
	company, name = data.get("company"), data.get("name")
	if not (isinstance(items, list) and all(isinstance(row, dict) for row in items)
		and isinstance(name, str) and isinstance(company, str)):
		return
	references = _receipt_order_items(items)
	if not references:
		return

	source = frappe.get_doc("Purchase Receipt", name)
	item_codes = {code for row in items if isinstance(code := row.get("item_code"), str) and code}
	eligible = (
		source.company == company and source.docstatus == 0
		and item_codes == {row.item_code for row in source.items if row.item_code}
		and _receipt_order_items(source.items) == references and source.has_permission("submit")
	)
	rate_items = set()
	if eligible and not (
		cint(data.get("is_return")) or cint(data.get("is_internal_supplier"))
		or cint(frappe.db.get_single_value("Buying Settings", "disable_last_purchase_rate"))
	):
		rate_items = {
			code for row in items if isinstance(code := row.get("item_code"), str) and code
			and not cint(row.get("is_free_item"))
		}
	# The permission and source reads opened a snapshot. Only locking reads
	# should precede the native handler once the stock locks are being taken.
	_restart_read_transaction()
	if not eligible:
		return

	lock_rows = partial(_lock_with_deadline, deadline)
	orders = tuple(sorted({order for order, _detail in references}))
	for order in orders:
		if not lock_rows("SELECT name FROM `tabPurchase Order` WHERE name=%s AND company=%s", (order, company)):
			return
	if not lock_rows(
		"SELECT name FROM `tabPurchase Receipt` WHERE name=%s AND docstatus=0 AND modified=%s",
		(name, source.modified),
	):
		return

	# BuyingController updates the last purchase rate before updating Bin.
	for item in sorted(rate_items):
		lock_rows("SELECT name FROM `tabItem` WHERE name=%s", (item,))

	# A quarantine receipt can post elsewhere, but ERPNext recomputes ordered
	# quantity in the original PO item's warehouse.
	details = tuple(sorted({detail for _order, detail in references}))
	rows = lock_rows(
		"""SELECT parent, name, item_code, warehouse FROM `tabPurchase Order Item`
			WHERE name IN %s AND parent IN %s AND parenttype='Purchase Order'
			AND parentfield='items' AND COALESCE(delivered_by_supplier,0)=0""",
		(details, orders),
	)
	bins = {
		(item, warehouse) for order, detail, item, warehouse in rows
		if item and warehouse and (order, detail) in references
	}
	for item, warehouse in sorted(bins):
		lock_rows("SELECT name FROM `tabBin` WHERE item_code=%s AND warehouse=%s LIMIT 1", (item, warehouse))


def _open_gates(keys):
	client = short_redis_connection(frappe.cache)
	try:
		# Resolve Redis and do its initial handshake before taking the company lock.
		client.ping()
	except RedisError:
		client.close()
		_warn_gate_unavailable()
		return None, []
	return client, [client.lock(frappe.cache.make_key(key), timeout=120) for key in keys]


def _acquire_gates(gates, locks, company, deadline, *, planning_company=None):
	max_pause = 0.08
	while monotonic() < deadline:
		using_redis = bool(gates)
		try:
			# This observation acquires no locks. Skip the company queue while
			# another transaction holds an item gate. The actual acquisitions
			# still use company first and then the sorted item gates.
			busy = (company or planning_company) and gates and gates[0].redis.exists(*(gate.name for gate in gates))
		except RedisError:
			gates.clear()
			_warn_gate_unavailable()
			continue
		if not busy:
			if planning_company:
				company = planning_company()
				planning_company = None
				# Read the authorized source only when the item gates may be available.
				# End that read snapshot before locking or calling the native handler.
				_restart_read_transaction()
			acquired = False
			try:
				acquired = _try_gates(gates, locks, company, deadline)
				if acquired:
					return True
			finally:
				if not acquired:
					try:
						if company:
							frappe.db.rollback()
					finally:
						_release_gates(locks)
			if using_redis and not gates:
				_warn_gate_unavailable()
				continue
		if (remaining := deadline - monotonic()) > 0:
			sleep(min(remaining, uniform(max_pause / 2, max_pause)))
			max_pause = min(max_pause * 2, 0.24)
	return False


def _try_gates(gates, locks, company, deadline):
	if company:
		from client_akivision.utils.supply_stock import lock_company

		try:
			# Join the company lock wait before acquiring any Redis gate.
			# A nonblocking probe alone can starve behind native submissions
			# that are already queued on this row.
			remaining = max(0, min(deadline - monotonic(), GATE_WAIT_SECONDS))
			lock_company(company, wait_seconds=remaining)
		except (frappe.QueryTimeoutError, frappe.QueryDeadlockError):
			return False
	try:
		for gate in gates:
			if monotonic() >= deadline or not gate.acquire(blocking=False):
				return False
			locks.append(gate)
	except RedisError:
		gates.clear()
		return False
	return monotonic() < deadline


def _warn_gate_unavailable():
	frappe.logger("aki_fulfilment").warning("Submit retry gate unavailable. Continuing with database retries.")


def _release_gates(locks):
	while locks:
		_release_gate(locks.pop())


def cleanup_request(response=None, request=None):
	"""Release the gate even when commit fails before the transaction callbacks run."""
	if cleanup := getattr(frappe.local, "aki_submit_retry_cleanup", None):
		try:
			frappe.db.rollback()
		finally:
			cleanup()


def _release_gate(lock):
	try:
		lock.release()
	except RedisError:
		frappe.logger("aki_fulfilment").warning("Submit retry gate could not be released; it will expire.")
