"""Retry transient conflicts before committing a native submit or fulfilment job."""

from functools import wraps
from random import uniform
from time import sleep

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
	# Only requests already in conflict share the retry gate. The first
	# attempt and submissions for other companies remain concurrent.
	lock_key = f"aki_fulfilment_submit:{data['company']}" if data.get("company") else None
	return _retry(operation, doc, *args, lock_key=lock_key)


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


def _retry(operation, *args, retry_on=None, lock_key=None, before_retry=None, **kwargs):
	retry_on = retry_on or (frappe.QueryDeadlockError,)
	committed = False
	lock = None
	defer_release = False
	message_count = len(frappe.local.message_log)
	saving_count = len(frappe.flags.currently_saving)

	def release():
		nonlocal lock
		if acquired := lock:
			lock = None
			frappe.local.aki_submit_retry_cleanup = None
			_release_gate(acquired)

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
			if lock:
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
				del frappe.local.message_log[message_count:]
				del frappe.flags.currently_saving[saving_count:]
				if lock_key and lock is None:
					candidate = frappe.cache.lock(frappe.cache.make_key(lock_key), timeout=120, blocking_timeout=25)
					if not candidate.acquire():
						raise
					lock = candidate
				sleep(uniform(delay / 2, delay))
			else:
				if lock and not committed:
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
