"""Persist fulfilment work with the source transaction and dispatch it after commit."""

from functools import partial
from hashlib import sha256

import frappe
from frappe.utils import add_to_date, now_datetime
from frappe.utils.background_jobs import create_job_id, get_job, get_job_status, get_redis_conn
from redis.exceptions import LockError, RedisError
from rq import Retry, get_current_job
from rq.job import Job, JobStatus

from client_akivision.utils.submit_retry import _retry

DOCTYPE = "AKI Fulfilment Job"
QUEUES = ("short", "default")
TERMINAL_STATES = {JobStatus.FINISHED, JobStatus.FAILED, JobStatus.STOPPED, JobStatus.CANCELED}
TRANSIENT_ERRORS = (frappe.QueryDeadlockError, frappe.QueryTimeoutError)
QUEUE_RETRY_LIMIT = 2
PENDING_FIELDS = ("pending_key", "creation", "modified")
VERSION_EVENT_PREFIX = "aki-fulfilment-version:"
SUPPLY_SCAN = "client_akivision.utils.supply_events.replan_affected"
AVAILABLE_STOCK_SCAN = "client_akivision.utils.automatic_delivery.replan_items"
SALES_DRAFT = "client_akivision.utils.sales_order_auto_fulfilment.create_draft_fulfilment_documents"
SUPPLY_SCAN_BATCH_SIZE = 32
SUPPLY_SCAN_ITEM_LIMIT = 100


class _RecordConflict(Exception):
	"""The durable record needs a fresh transaction before business work can finish."""


def enqueue(method, *, queue, at_front=False, coalesce_company=None, **kwargs):
	"""This write rolls back with its source. Redis is touched only after commit."""
	path = f"{method.__module__}.{method.__qualname__}" if callable(method) else method
	now = now_datetime()
	arguments = frappe.as_json(kwargs, indent=None)
	retry_after = add_to_date(now, minutes=1)
	if queue == "default" and coalesce_company and _supports_coalescing():
		user = frappe.session.user
		identity = frappe.as_json([frappe.local.site, coalesce_company, user, path, kwargs], indent=None)
		key = sha256(identity.encode()).hexdigest()
		name = _upsert_pending(key, user, path, arguments, now, retry_after)
	else:
		name = frappe.get_doc({
			"doctype": DOCTYPE,
			"method": path,
			"arguments": arguments,
			"queue": queue,
			"at_front": at_front,
			"retry_after": retry_after,
		}).insert(ignore_permissions=True).name
	if getattr(frappe.local, "aki_fulfilment_jobs", None) is None:
		frappe.local.aki_fulfilment_jobs = {}
		frappe.db.after_commit.add(_dispatch_committed)
		frappe.db.after_rollback.add(_clear_pending)
	frappe.local.aki_fulfilment_jobs[name] = None
	return name


def _supports_coalescing():
	return frappe.db.db_type == "mariadb" and frappe.db.has_column(DOCTYPE, "pending_key")


def _upsert_pending(key, user, method, arguments, now, retry_after):
	# Keep the unique pending slot locked until the source transaction commits.
	# Its worker claims the slot in a short transaction before taking business locks.
	frappe.db.sql("""INSERT INTO `tabAKI Fulfilment Job`
		(name, owner, modified_by, creation, modified, docstatus, idx, method,
		arguments, queue, at_front, retry_after, coalescing_key, pending_key)
		VALUES (%s, %s, %s, %s, %s, 0, 0, %s, %s, 'default', 0, %s, %s, %s)
		ON DUPLICATE KEY UPDATE modified=GREATEST(VALUES(modified), DATE_ADD(modified, INTERVAL 1 MICROSECOND))""",
		(frappe.generate_hash(length=20), user, user, now, now, method, arguments, retry_after, key, key))
	return frappe.db.get_value(DOCTYPE, {"pending_key": key}, "name", for_update=True)


def _clear_pending():
	frappe.local.aki_fulfilment_jobs = None


def _dispatch_committed():
	names = list(frappe.local.aki_fulfilment_jobs)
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
		records = frappe.get_all(DOCTYPE, filters={"name": ["in", names]}, fields=_dispatch_fields(),
			order_by="creation, name")
	except Exception:
		frappe.logger("aki_fulfilment").warning("Fulfilment jobs are awaiting recovery.", exc_info=True)
		return
	for record in sorted(records, key=lambda job: job.queue != "short"):
		if record.get("pending_key"):
			_dispatch_coalesced(record)
		else:
			_dispatch(record.name, record.queue, record.at_front)


def _dispatch_fields():
	fields = ["name", "queue", "at_front"]
	if _supports_coalescing():
		fields.extend(PENDING_FIELDS)
	return fields


def _dispatch(name, queue, at_front, *, pending=None):
	job_id = f"aki-fulfilment:{name}"
	try:
		# Recovery and the source request can both see the same committed intent.
		with frappe.cache.lock(frappe.cache.make_key(job_id), timeout=30, blocking=False):
			status = get_job_status(job_id)
			options = {}
			if pending:
				# A terminal attempt can still own the pending slot if it never started
				# running business code. A later committed request must rearm that slot.
				# Store the version on the RQ event so deployed workers can still
				# receive the same business arguments while they are being restarted.
				event = f"{VERSION_EVENT_PREFIX}{pending.modified}"
				options["event"] = event
				if status in TERMINAL_STATES:
					job = get_job(job_id)
					if job is None:
						status = None
					elif (job.kwargs.get("event") or f"{VERSION_EVENT_PREFIX}{pending.creation}") < event:
						status = None
						options["deduplicate"] = True
			if status:
				return status
			frappe.enqueue(execute, queue=queue, at_front=bool(at_front and queue != "short"), job_id=job_id,
				name=name, **options)
			return JobStatus.QUEUED
	except LockError:
		return None
	except Exception:
		# The intent is committed. A full or unreachable queue must leave it available for recovery.
		frappe.logger("aki_fulfilment").warning("Fulfilment job %s is awaiting dispatch.", name, exc_info=True)
		return None


def _dispatch_coalesced(pending):
	try:
		key = pending.pending_key
		lock = frappe.cache.make_key(f"aki-fulfilment-coalescing:{key}")
		with frappe.cache.lock(lock, timeout=30, blocking_timeout=1):
			claimed = frappe.get_all(DOCTYPE, filters={"coalescing_key": key,
				"pending_key": ["is", "not set"], "retry_after": ["is", "set"]}, pluck="name")
			for predecessor in claimed:
				status = get_job_status(f"aki-fulfilment:{predecessor}")
				if status and status not in TERMINAL_STATES:
					return None
			return _dispatch(pending.name, "default", False, pending=pending)
	except LockError:
		return None
	except Exception:
		frappe.logger("aki_fulfilment").warning("Coalesced fulfilment job %s is awaiting dispatch.", pending.name, exc_info=True)
		return None


def _dispatch_successor(key):
	try:
		pending = frappe.db.get_value(DOCTYPE, {"pending_key": key}, ["name", *PENDING_FIELDS], as_dict=True)
		if pending:
			_dispatch_coalesced(pending)
	except Exception:
		frappe.logger("aki_fulfilment").warning("Fulfilment successor is awaiting recovery.", exc_info=True)


def execute(name):
	"""Process the latest committed work."""
	try:
		_execute(name)
	except (*TRANSIENT_ERRORS, _RecordConflict):
		job = get_current_job()
		if job is None or (job.number_of_retries or 0) >= QUEUE_RETRY_LIMIT:
			raise
		# The source was already committed. Roll back just this attempt and let
		# RQ put the same job at the queue tail with its original site and actor.
		frappe.db.rollback()
		return Retry(max=QUEUE_RETRY_LIMIT)


def _execute(name):
	record = _retry(_claim, name, retry_on=TRANSIENT_ERRORS)
	if not record:
		return
	# A coalesced claim committed the slot release. The business transaction
	# must lock the record again, including when it retries after a rollback.
	locked_record = None if record.get("pending_key") else record
	batch_scans = bool(record.get("pending_key"))

	def attempt():
		nonlocal locked_record, batch_scans
		current, locked_record = locked_record, None
		try:
			_execute_claimed(name, current, batch_scans=batch_scans)
		finally:
			# If an optional batch races another writer, retry the source scan alone.
			batch_scans = False

	_retry(attempt, retry_on=(_RecordConflict,))


def _execute_claimed(name, record, *, batch_scans=False):
	if record is None:
		try:
			record = _read_record(name)
		except TRANSIENT_ERRORS as error:
			raise _RecordConflict from error
	if not record:
		return
	arguments = frappe.parse_json(record.arguments)
	completed = [name]
	user = frappe.session.user
	try:
		if user != record.owner:
			frappe.set_user(record.owner)
		if record.method in (SUPPLY_SCAN, AVAILABLE_STOCK_SCAN):
			try:
				if batch_scans and not any(arguments.get(key) for key in ("after_date", "after_name", "after")):
					completed.extend(_merge_supply_scans(name, record.owner, arguments, method=record.method))
				frappe.get_attr(record.method)(**arguments)
			except TRANSIENT_ERRORS as error:
				raise _RecordConflict from error
		elif record.method == SALES_DRAFT and frappe.db.db_type == "mariadb":
			frappe.get_attr(record.method)(**arguments, durable_job=name)
		else:
			frappe.get_attr(record.method)(**arguments)
		try:
			filters = {"name": name} if len(completed) == 1 else {"name": ["in", completed]}
			frappe.db.delete(DOCTYPE, filters)
		except TRANSIENT_ERRORS as error:
			# Retry in the same RQ context so the draft and task cleanup commit together.
			raise _RecordConflict from error
		if record.get("coalescing_key"):
			frappe.db.after_commit.add(partial(_dispatch_successor, record.coalescing_key))
	finally:
		if frappe.session.user != user:
			frappe.set_user(user)


def _merge_supply_scans(name, owner, arguments, *, method=SUPPLY_SCAN):
	"""Combine committed first pages for the same method, company and actor."""
	items = set(arguments["items"])
	if len(items) >= SUPPLY_SCAN_ITEM_LIMIT:
		return []
	candidates = frappe.db.sql(
		"""SELECT j.name, j.modified FROM `tabAKI Fulfilment Job` j
		WHERE j.owner=%s AND j.method=%s AND j.queue='default' AND j.name!=%s
		AND j.pending_key IS NOT NULL AND j.retry_after IS NOT NULL
		AND JSON_VALUE(j.arguments, '$.company')=%s
		AND COALESCE(JSON_VALUE(j.arguments, '$.after_date'), '')=''
		AND COALESCE(JSON_VALUE(j.arguments, '$.after_name'), '')=''
		AND COALESCE(JSON_VALUE(j.arguments, '$.after'), '')=''
		AND NOT EXISTS (
			SELECT 1 FROM `tabAKI Fulfilment Job` active
			WHERE active.coalescing_key=j.coalescing_key AND active.pending_key IS NULL
			AND active.retry_after IS NOT NULL
		)
		ORDER BY j.creation,j.name LIMIT %s""",
		(owner, method, name, arguments["company"], SUPPLY_SCAN_BATCH_SIZE - 1),
		as_dict=True,
	)
	if not candidates:
		return []
	# Read RQ before locking the pending slots used by source submissions.
	try:
		with get_redis_conn().pipeline(transaction=False) as pipe:
			for row in candidates:
				pipe.hget(Job.key_for(create_job_id(f"aki-fulfilment:{row.name}")), "status")
			statuses = pipe.execute()
	except RedisError:
		return []
	# Leave prior failures visible to the scheduler and to operators.
	versions = {
		row.name: row.modified for row, status in zip(candidates, statuses, strict=True)
		if status in (None, b"queued", JobStatus.QUEUED)
	}
	if not versions:
		return []
	# Skip claimed or busy slots and requests committed after the Redis check began.
	rows = frappe.db.sql(
		"""SELECT name, arguments FROM `tabAKI Fulfilment Job` FORCE INDEX (PRIMARY)
		WHERE name IN %s AND (name, modified) IN %s
		AND pending_key IS NOT NULL AND retry_after IS NOT NULL
		ORDER BY name FOR UPDATE SKIP LOCKED""",
		(tuple(versions), tuple(versions.items())),
		as_dict=True,
	)
	completed = []
	for row in rows:
		other = frappe.parse_json(row.arguments)
		if bool(other.get("supply_only")) != bool(arguments.get("supply_only")):
			continue
		more = other["items"]
		combined = items.union(more)
		if len(combined) > SUPPLY_SCAN_ITEM_LIMIT:
			continue
		items = combined
		completed.append(row.name)
	if completed:
		arguments["items"] = sorted(items)
	return completed


def _claim(name):
	record = _read_record(name)
	if record and record.get("pending_key"):
		frappe.db.set_value(DOCTYPE, name, "pending_key", None, update_modified=False)
		frappe.db.commit()
	return record


def _read_record(name):
	fields = ["owner", "method", "arguments"]
	if _supports_coalescing():
		fields.extend(("coalescing_key", "pending_key"))
	return frappe.db.get_value(DOCTYPE, name, fields, as_dict=True, for_update=True)


def recover_pending():
	"""Retry each undispatched intent in its own scheduler transaction."""
	now = now_datetime()
	retry_after = add_to_date(now, minutes=1)
	fields = list(dict.fromkeys([*_dispatch_fields(), "modified", "retry_after"]))
	for queue in QUEUES:
		names = frappe.get_all(DOCTYPE, filters={"queue": queue, "retry_after": ["<=", now]},
			order_by="retry_after, name", limit=50, pluck="name")
		# End the enumeration snapshot before trying to take any row locks.
		frappe.db.commit()
		for name in names:
			try:
				_retry(_recover_one, name, now, retry_after, fields, retry_on=TRANSIENT_ERRORS)
			except TRANSIENT_ERRORS:
				frappe.db.rollback()
				frappe.logger("aki_fulfilment").warning("Fulfilment job %s will be checked again by the scheduler.", name)


def _recover_one(name, now, retry_after, fields):
	due = {"name": name, "retry_after": ["<=", now]}
	record = frappe.db.get_value(DOCTYPE, due, fields, as_dict=True)
	if not record:
		frappe.db.commit()
		return
	status = _dispatch_coalesced(record) if record.get("pending_key") else _dispatch(name, record.queue, record.at_front)
	# End the Redis dispatch's read snapshot before checking the current slot.
	frappe.db.commit()
	current = frappe.db.get_value(DOCTYPE, due, fields, as_dict=True, for_update=True, skip_locked=True)
	if current == record:
		values = {"retry_after": retry_after}
		if status in TERMINAL_STATES:
			values["retry_after"] = None
			if record.get("pending_key"):
				# No newer request arrived. Keep the failed job available for inspection.
				values["pending_key"] = None
		frappe.db.set_value(DOCTYPE, name, values, update_modified=False)
	frappe.db.commit()
