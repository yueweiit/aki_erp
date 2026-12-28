"""Retry transient conflicts before committing a native submit or fulfilment job."""

from functools import partial, wraps
from hashlib import sha256
from random import uniform
from time import monotonic, sleep

import frappe
from frappe.client import submit as native_submit
from frappe.desk.form.save import savedocs as native_savedocs
from redis.exceptions import RedisError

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
	return _retry(operation, doc, *args, lock_keys=_retry_keys(data), before_retry=_planning_lock(data))


def _planning_lock(data):
	doctype, name, company = data["doctype"], data.get("name"), data.get("company")
	if doctype not in ("Sales Order", "Work Order", "Material Request") or not all(
		isinstance(value, str) and value for value in (name, company)
	):
		return None
	if doctype != "Sales Order" and not data.get("custom_aki_supply_demand"):
		return None
	return partial(_lock_planning_company, doctype, name, company, data)


def _lock_planning_company(doctype, name, company, data):
	from client_akivision.utils import supply_setup, supply_stock

	try:
		source = frappe.get_doc(doctype, name)
	except frappe.DoesNotExistError:
		return  # The native handler reports a deleted or invalid source.
	if source.company != company or source.docstatus != 0 or not source.has_permission("submit"):
		return
	if doctype == "Sales Order":
		if not (data.get("custom_aki_plan_supply") or supply_setup.enabled(company)):
			return
	elif not source.get("custom_aki_supply_demand"):
		return

	# The eligibility check above ran after the failed transaction rolled
	# back. Start the retry with the company lock ahead of its read snapshot.
	frappe.db.rollback()
	supply_stock.lock_company(company)


def _retry_keys(data):
	company = data.get("company")
	fallback = (f"aki_fulfilment_submit:{company}",) if isinstance(company, str) and company else ()
	if (
		data["doctype"] not in ("Sales Order", "Purchase Order", "Purchase Receipt")
		or data.get("is_subcontracted") or data.get("is_return") or data.get("inter_company_order_reference")
		or data.get("packed_items") or data.get("custom_source_allocations")
	):
		return fallback
	rows = data.get("items")
	if not isinstance(rows, list) or not rows or len(rows) > 100:
		return fallback
	items = set()
	for row in rows:
		code = row.get("item_code") if isinstance(row, dict) else None
		if not isinstance(code, str) or not code or len(code) > 140:
			return fallback
		items.add(code)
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


def _retry(operation, *args, retry_on=None, lock_keys=(), before_retry=None, **kwargs):
	retry_on = retry_on or (frappe.QueryDeadlockError,)
	committed = False
	locks = []
	gate_required = bool(lock_keys)
	defer_release = False
	message_count = len(frappe.local.message_log)
	saving_count = len(frappe.flags.currently_saving)

	def release():
		if locks:
			frappe.local.aki_submit_retry_cleanup = None
			while locks:
				_release_gate(locks.pop())

	def release_after_transaction():
		if defer_release:
			release()

	def mark_committed():
		nonlocal committed
		committed = True
		release_after_transaction()

	try:
		for attempt, delay in enumerate((*RETRY_DELAYS, None)):
			try:
				if attempt and before_retry:
					before_retry()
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
				frappe.db.rollback()
				frappe.local.cache.clear()
				if request_cache := getattr(frappe.local, "request_cache", None):
					request_cache.clear()
				del frappe.local.message_log[message_count:]
				del frappe.flags.currently_saving[saving_count:]
				sleep(uniform(delay / 2, delay))
				if gate_required and not locks:
					try:
						acquired = _acquire_gates(lock_keys, locks)
					except RedisError:
						release()
						gate_required = False
						frappe.logger("aki_fulfilment").warning(
							"Submit retry gate unavailable. Continuing with database retries."
						)
					else:
						if not acquired:
							raise
			else:
				if locks and not committed:
					defer_release = True
					frappe.local.aki_submit_retry_cleanup = release
				return result
	finally:
		if not defer_release:
			release()


def _acquire_gates(keys, locks):
	deadline = monotonic() + GATE_WAIT_SECONDS
	candidates = [
		frappe.cache.lock(frappe.cache.make_key(key), timeout=120, blocking_timeout=GATE_WAIT_SECONDS)
		for key in keys
	]
	if len(candidates) == 1:
		if not candidates[0].acquire():
			return False
		locks.append(candidates[0])
		return True

	while monotonic() < deadline:
		for candidate in candidates:
			if monotonic() >= deadline or not candidate.acquire(blocking=False):
				break
			locks.append(candidate)
		else:
			return True
		# Never wait for a busy item while holding a different item's gate.
		while locks:
			_release_gate(locks.pop())
		if (remaining := deadline - monotonic()) > 0:
			sleep(min(remaining, uniform(0.025, 0.075)))
	return False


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
