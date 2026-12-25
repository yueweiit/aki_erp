"""Persist fulfilment work with the source transaction and dispatch it after commit."""

from functools import partial

import frappe
from frappe.utils import add_to_date, now_datetime
from frappe.utils.background_jobs import get_job_status
from redis.exceptions import LockError
from rq.job import JobStatus

DOCTYPE = "AKI Fulfilment Job"
QUEUES = ("short", "default")
TERMINAL_STATES = {JobStatus.FINISHED, JobStatus.FAILED, JobStatus.STOPPED, JobStatus.CANCELED}


def enqueue(method, *, queue, at_front=False, **kwargs):
	"""This write rolls back with its source. Redis is touched only after commit."""
	path = f"{method.__module__}.{method.__qualname__}" if callable(method) else method
	record = frappe.get_doc({
		"doctype": DOCTYPE,
		"method": path,
		"arguments": frappe.as_json(kwargs),
		"queue": queue,
		"at_front": at_front,
		"retry_after": add_to_date(now_datetime(), minutes=1),
	}).insert(ignore_permissions=True)
	if getattr(frappe.local, "aki_fulfilment_jobs", None) is None:
		frappe.local.aki_fulfilment_jobs = []
		frappe.db.after_commit.add(_dispatch_committed)
		frappe.db.after_rollback.add(_clear_pending)
	frappe.local.aki_fulfilment_jobs.append(record.name)
	return record.name


def _clear_pending():
	frappe.local.aki_fulfilment_jobs = None


def _dispatch_committed():
	names = frappe.local.aki_fulfilment_jobs
	_clear_pending()
	request = getattr(frappe.local, "request", None)
	if after_response := getattr(request, "after_response", None):
		# A slow queue must not delay acknowledgement of a committed Desk/API submission.
		after_response.add(partial(_dispatch_saved_jobs, names))
	else:
		_dispatch_saved_jobs(names)


def _dispatch_saved_jobs(names):
	try:
		# Rollbacks to a savepoint do not remove Frappe's callbacks. Only dispatch
		# records that actually survived the source transaction.
		records = frappe.get_all(DOCTYPE, filters={"name": ["in", names]}, fields=["name", "queue", "at_front"],
			order_by="creation, name")
	except Exception:
		frappe.logger("aki_fulfilment").warning("Fulfilment jobs are awaiting recovery.", exc_info=True)
		return
	for record in records:
		_dispatch(record.name, record.queue, record.at_front)


def _dispatch(name, queue, at_front):
	job_id = f"aki-fulfilment:{name}"
	try:
		# Recovery and the source request can both see the same committed intent.
		with frappe.cache.lock(frappe.cache.make_key(job_id), timeout=30, blocking=False):
			if status := get_job_status(job_id):
				return status
			frappe.enqueue(execute, queue=queue, at_front=bool(at_front), job_id=job_id, name=name)
			return JobStatus.QUEUED
	except LockError:
		return None
	except Exception:
		# The intent is committed. A full or unreachable queue must leave it available for recovery.
		frappe.logger("aki_fulfilment").warning("Fulfilment job %s is awaiting dispatch.", name, exc_info=True)
		return None


def execute(name):
	record = frappe.db.get_value(DOCTYPE, name, ["owner", "method", "arguments"], as_dict=True, for_update=True)
	if not record:
		return
	user = frappe.session.user
	try:
		if user != record.owner:
			frappe.set_user(record.owner)
		frappe.get_attr(record.method)(**frappe.parse_json(record.arguments))
		frappe.db.delete(DOCTYPE, {"name": name})
	finally:
		if frappe.session.user != user:
			frappe.set_user(user)


def recover_pending():
	"""Retry undispatched work. Execution failures stay visible in the native RQ Job."""
	now = now_datetime()
	retry_after = add_to_date(now, minutes=1)
	for queue in QUEUES:
		names = frappe.get_all(DOCTYPE, filters={"queue": queue, "retry_after": ["<=", now]},
			order_by="retry_after, name", limit=50, pluck="name")
		for name in names:
			record = frappe.db.get_value(DOCTYPE, {"name": name, "retry_after": ["<=", now]},
				["at_front"], as_dict=True, for_update=True, skip_locked=True)
			if not record:
				continue
			status = _dispatch(name, queue, record.at_front)
			frappe.db.set_value(DOCTYPE, name, "retry_after", None if status in TERMINAL_STATES else retry_after,
				update_modified=False)
