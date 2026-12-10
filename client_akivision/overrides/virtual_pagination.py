"""Ordering for Desk lists whose native virtual controllers sort a single slice."""

from itertools import batched, islice

import frappe
from frappe.core.doctype.recorder.recorder import Recorder
from frappe.core.doctype.rq_job import rq_job
from frappe.utils import cint


def _order(order_by, default):
	# Desk's sort selector supplies one field followed by an optional name tie-breaker.
	first = order_by.split(",")[0] if isinstance(order_by, str) else ""
	parts = first.rsplit(".", 1)[-1].replace("`", "").split()
	field = parts[0] if parts else default
	return field, len(parts) < 2 or parts[1].lower() != "asc"


def _rank(value, name):
	# Incomplete jobs and background requests may have no value for a column.
	present = value is not None and value != ""
	return present, value if present else None, name


def _page(records, start, length):
	start = max(cint(start), 0)
	return records[start : start + max(0, cint(length))]


class PagedRecorderMixin:
	@staticmethod
	def get_list(filters=None, start=0, page_length=20, order_by="duration desc"):
		frappe.has_permission("Recorder", "read", throw=True)
		field, descending = _order(order_by, "duration")
		rows = Recorder.get_filtered_requests(filters)
		rows.sort(key=lambda row: _rank(row.get(field), row.name), reverse=descending)
		return _page(rows, start, page_length)

	@staticmethod
	def get_count(filters=None):
		frappe.has_permission("Recorder", "read", throw=True)
		return Recorder.get_count(filters)


class _SortJob(rq_job.Job):
	"""Use the fetched hash when deriving a sort key with Frappe's job serializer."""

	def get_status(self, refresh=False):
		return super().get_status(refresh=False)

	def latest_result(self, timeout=0):
		# Only the exception field uses the result stream. Its sort uses the full Job.
		return None


def _site_jobs(ids, connection, job_type=rq_job.Job, batch_size=100):
	for batch in batched(ids, batch_size, strict=False):
		for job in job_type.fetch_many(job_ids=batch, connection=connection):
			if job and rq_job.for_current_site(job):
				yield job


def _matching_job_ids(filters):
	frappe.has_permission("RQ Job", "read", throw=True)
	return dict.fromkeys(rq_job.RQJob.get_matching_job_ids(filters))


class PagedRQJobMixin:
	@staticmethod
	def get_list(filters=None, start=0, page_length=20, order_by="creation desc"):
		ids = _matching_job_ids(filters)
		length = max(0, cint(page_length))
		if not length or not ids:
			return []
		field, descending = _order(order_by, "creation")
		conn = rq_job.get_redis_conn()
		# Keep only sort keys across batches. Jobs can expire, move between
		# registries, or share another site's ID prefix.
		jobs = _site_jobs(ids, conn, rq_job.Job if field == "exc_info" else _SortJob)
		ranks = sorted((_rank(_job_sort_value(job, field), job.id) for job in jobs), reverse=descending)
		page_ids = (name for _, _, name in islice(ranks, max(0, cint(start)), None))
		visible = _site_jobs(page_ids, conn, batch_size=min(length, 100))
		return [rq_job.serialize_job(job) for job in islice(visible, length)]

	@staticmethod
	def get_count(filters=None, limit=None):
		ids = _matching_job_ids(filters)
		jobs = _site_jobs(ids, rq_job.get_redis_conn())
		return sum(1 for _ in islice(jobs, max(0, cint(limit)) or None))


def _job_sort_value(job, field):
	# Sorting by the usual Desk fields only needs the already fetched Redis hash.
	if field == "creation":
		return job.created_at
	if field == "modified":
		return job.last_heartbeat or job.ended_at or job.started_at or job.created_at
	if field in ("name", "job_id"):
		return job.id
	if field == "queue":
		return job.origin.rsplit(":", 1)[-1]
	if field == "status":
		return job.get_status(refresh=False)
	if field == "idx":
		return None
	return rq_job.serialize_job(job).get(field)
