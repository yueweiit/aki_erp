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
	if data["doctype"] != "Sales Order" or not isinstance(data.get("company"), str) or not data["company"]:
		return None
	from client_akivision.utils import supply_setup, supply_stock

	if data.get("custom_aki_plan_supply") or supply_setup.enabled(data["company"]):
		# A waiting request must acquire the planner's lock before its next
		# consistent read fixes the snapshot used for native bin calculations.
		return partial(supply_stock.lock_company, data["company"])
	return None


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
			# Register before the native handler adds any enqueue callbacks.
			frappe.db.after_commit.add(mark_committed)
			if locks:
				frappe.db.after_rollback.add(release_after_transaction)
			try:
				if attempt and before_retry:
					before_retry()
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
				if not locks:
					deadline = monotonic() + 25
					for index, key in enumerate(lock_keys):
						remaining = deadline - monotonic() if index else 25
						if remaining <= 0:
							raise
						candidate = frappe.cache.lock(frappe.cache.make_key(key), timeout=120,
							blocking_timeout=remaining)
						if not candidate.acquire():
							raise
						locks.append(candidate)
			else:
				if locks and not committed:
					defer_release = True
					frappe.local.aki_submit_retry_cleanup = release
				return result
	finally:
		if not defer_release:
			release()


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
