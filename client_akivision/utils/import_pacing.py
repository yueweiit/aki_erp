"""Yield between committed import units while shared short jobs are waiting."""

from datetime import UTC, datetime
from functools import wraps
from time import monotonic, sleep

import frappe
from frappe.utils.background_jobs import generate_qname
from redis.exceptions import RedisError
from rq import Queue, get_current_job

from client_akivision.utils.short_redis_connection import IO_TIMEOUT, short_redis_connection

MIN_ROWS = 100
QUEUE_THRESHOLD = 3
CHECK_INTERVAL = 0.5
MAX_PAUSE = 0.05
MAX_TIMEOUT_FRACTION = 0.05
NATIVE_JOB = "frappe.core.doctype.data_import.data_import.start_import"


class ImportPacing:
	def __init__(self, short_queue, timeout, remaining):
		self.short_queue = short_queue
		self.pause_budget = timeout * MAX_TIMEOUT_FRACTION
		self.stop_at = monotonic() + remaining - CHECK_INTERVAL
		self.next_check = 0
		self.waiting = False

	def after_commit(self):
		if self.pause_budget <= 0 or (now := monotonic()) >= self.stop_at:
			return
		if now >= self.next_check and min(self.pause_budget, self.stop_at - now) >= IO_TIMEOUT:
			try:
				self.waiting = self.short_queue.count >= QUEUE_THRESHOLD
			except RedisError:
				self.waiting = False
			finally:
				finished = monotonic()
				self.pause_budget -= finished - now
				self.next_check = finished + CHECK_INTERVAL
		elif now >= self.next_check:
			return
		if self.waiting:
			start = monotonic()
			pause = min(MAX_PAUSE, self.pause_budget, self.stop_at - start)
			if pause > 0:
				sleep(pause)
				self.pause_budget -= max(pause, monotonic() - start)


def for_job(row_count):
	if row_count < MIN_ROWS or not (job := get_current_job()) or not job.timeout or job.timeout < 0:
		return None
	pacing = getattr(job, "_aki_import_pacing", None)
	if pacing is None:
		remaining = job.timeout
		if job.started_at:
			started = job.started_at if job.started_at.tzinfo else job.started_at.replace(tzinfo=UTC)
			remaining -= (datetime.now(UTC) - started).total_seconds()
		pacing = job._aki_import_pacing = ImportPacing(_short_queue(job.connection), job.timeout, remaining)
	# Frappe can retry within the same RQ job. The new execution context
	# handles cleanup, while the RQ job keeps its original pause budget.
	if context := getattr(frappe.local, "job", None):
		context.after_job.add(pacing.short_queue.connection.close)
	return pacing


def _short_queue(connection):
	return Queue(generate_qname("short"), connection=short_redis_connection(connection))


def pace_native_rows(importer, *, inline=False):
	"""Use the native importer's per-record commit without changing its write path."""
	if not inline and getattr(getattr(frappe.local, "job", None), "method", None) != NATIVE_JOB:
		return importer
	if not (pacing := for_job(len(importer.import_file.data))):
		return importer
	process_doc = importer.process_doc
	get_payloads = importer.import_file.get_payloads_for_import
	committed = False

	def mark_committed():
		nonlocal committed
		committed = True

	def before_next_payload():
		nonlocal committed
		if committed:
			committed = False
			pacing.after_commit()

	@wraps(process_doc)
	def process_and_mark(doc):
		saved = process_doc(doc)
		frappe.db.after_commit.add(mark_committed)
		return saved

	@wraps(get_payloads)
	def paced_payloads():
		return _NativePayloads(get_payloads(), before_next_payload)

	importer.process_doc = process_and_mark
	importer.import_file.get_payloads_for_import = paced_payloads
	return importer


class _NativePayloads:
	"""Frappe slices payloads into batches and iterates each outside its write handler."""

	def __init__(self, payloads, before_next):
		self.payloads = payloads
		self.before_next = before_next

	def __len__(self):
		return len(self.payloads)

	def __getitem__(self, index):
		payloads = self.payloads[index]
		return self._iterate(payloads) if isinstance(index, slice) else payloads

	def _iterate(self, payloads):
		for payload in payloads:
			self.before_next()
			yield payload
