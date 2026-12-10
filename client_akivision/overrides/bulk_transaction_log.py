import frappe
from erpnext.bulk_transaction.doctype.bulk_transaction_log.bulk_transaction_log import (
	parse_list_filters,
	serialize_transaction_log,
)
from frappe.query_builder.functions import Count
from frappe.utils import cint
from pypika import Order


class PagedBulkTransactionLogMixin:
	"""The native virtual list groups by date but only implements the limit."""

	@staticmethod
	def _dates(args):
		frappe.has_permission("Bulk Transaction Log", "read", throw=True)
		detail = frappe.qb.DocType("Bulk Transaction Log Detail")
		query = frappe.qb.from_(detail).where(detail.date.isnotnull())
		if date := parse_list_filters({"filters": args.get("filters") or []}):
			query = query.where(detail.date == date)
		return detail, query

	@classmethod
	def get_list(cls, args):
		detail, query = cls._dates(args)
		rows = (
			query.select(detail.date, Count(detail.date).as_("count"))
			.groupby(detail.date).orderby(detail.date, order=Order.desc)
			.offset(max(0, cint(args.get("start")))).limit(cint(args.get("page_length")) or 20)
		).run(as_dict=True)
		return [serialize_transaction_log(row) for row in rows]

	@classmethod
	def get_count(cls, args):
		detail, query = cls._dates(args)
		return query.select(Count(detail.date).distinct()).run()[0][0]
