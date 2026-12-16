"""Personal unread drafts shared by the Desk menus, lists and document forms."""

import frappe
from frappe import _
from frappe.permissions import get_allowed_docs_for_doctype, get_role_permissions, get_user_permissions
from frappe.query_builder.functions import Coalesce, Count
from frappe.realtime import get_site_room, get_user_room
from frappe.utils import cint, now_datetime
from pypika import Order
from pypika.terms import Criterion, ExistsCriterion

from client_akivision.utils.finance_auto_draft_settings import get_enabled_at

MANUAL_ENTRY = "custom_aki_manual_order_entry"
SAVEDOCS = "frappe.desk.form.save.savedocs"
READ_RECORD = "Auto Draft Read Record"
CHANGED_EVENT = "aki_unread_drafts_changed"
SOURCE_FIELDS = {
	"Sales Order": MANUAL_ENTRY,
	"Work Order": "custom_auto_fulfilment",
	"Material Request": "custom_production_shortage_request",
	"Delivery Note": "custom_auto_fulfilment",
	"China Sales Settlement": "auto_reconciliation_statement",
	"Purchase Follow Up": "auto_reconciliation_statement",
}
COUNT_KEYS = {doctype: frappe.scrub(doctype) for doctype in SOURCE_FIELDS}


def stamp_sales_order(doc, method=None):
	"""Only the initial native Desk save may opt an order into reminders."""
	if not doc.meta.has_field(MANUAL_ENTRY):
		return
	previous = doc.get_doc_before_save()
	if previous:
		doc.set(MANUAL_ENTRY, cint(previous.get(MANUAL_ENTRY)))
		if previous.get(MANUAL_ENTRY) and previous.docstatus == 0:
			# AKI responsibility checks query the stored order, which still has its old scope here.
			doc.flags.aki_previous_draft_readers = _sales_order_readers(previous)
		return
	request = getattr(frappe.local, "request", None)
	args = frappe.form_dict or {}
	manual = (
		doc.flags.in_insert
		and not frappe.flags.in_import
		and doc.docstatus == 0
		and request
		and request.path in (f"/api/method/{SAVEDOCS}", f"/api/v1/method/{SAVEDOCS}")
		and args.get("cmd") == SAVEDOCS
		and args.get("action") == "Save"
		and (doc.get("localname") or "").startswith("new-sales-order-")
	)
	doc.set(MANUAL_ENTRY, int(bool(manual)))


def _sales_managers(user=None):
	roles, users = frappe.qb.DocType("Has Role"), frappe.qb.DocType("User")
	query = (
		frappe.qb.from_(roles)
		.join(users)
		.on(users.name == roles.parent)
		.select(users.name)
		.distinct()
		.where(
			(roles.parenttype == "User")
			& (roles.parentfield == "roles")
			& (roles.role == "Sales Manager")
			& (users.enabled == 1)
			& (users.user_type == "System User")
		)
	)
	if user is not None:
		query = query.where(users.name == user)
	return query.run(pluck=True)


def _sales_order_readers(order, previous=()):
	readers = set(previous)
	for user in (set(_sales_managers()) | {order.owner}) - readers:
		if user and frappe.has_permission("Sales Order", "read", doc=order, user=user):
			readers.add(user)
	return readers


def _child_read_conditions(doctype, user):
	"""A persisted document fails its user permissions if any child link falls outside the allowed values."""
	allowed = {
		target: values
		for target, rules in get_user_permissions(user).items()
		if (values := get_allowed_docs_for_doctype(rules, doctype))
	}
	if not allowed:
		return []

	if not frappe.get_system_settings("apply_strict_user_permissions"):
		for values in allowed.values():
			values.append("")

	parent = frappe.qb.DocType(doctype)
	conditions = []
	for field in frappe.get_meta(doctype).get_table_fields():
		child = frappe.qb.DocType(field.options)
		denied = [
			Coalesce(child[link.fieldname], "").notin(allowed[link.options])
			for link in frappe.get_meta(field.options).get_link_fields()
			if not link.ignore_user_permissions and not link.is_virtual and link.options in allowed
		]
		if denied:
			rows = frappe.qb.from_(child).select(child.name).where(
				(child.parent == parent.name)
				& (child.parenttype == doctype)
				& (child.parentfield == field.fieldname)
				& Criterion.any(denied)
			)
			conditions.append(~ExistsCriterion(rows))
	return conditions


def _apply_document_read(query, doctype, user):
	"""The Desk list also accepts select access. Unread documents require read access."""
	if user == "Administrator":
		return query
	parent = frappe.qb.DocType(doctype)
	permissions = get_role_permissions(doctype, user=user, is_owner=True)
	visible = None
	if permissions.get("if_owner", {}).get("read"):
		visible = parent.owner == user
	elif permissions.get("read"):
		conditions = _child_read_conditions(doctype, user)
		if not conditions:
			return query
		visible = Criterion.all(conditions)
	# Match Frappe's explicit read share, including shares with everyone, without loading all shared names.
	share = frappe.qb.DocType("DocShare")
	shared = frappe.qb.from_(share).select(share.name).where(
		(share.share_doctype == doctype)
		& (share.share_name == parent.name)
		& (share.read == 1)
		& ((share.user == user) | (share.everyone == 1))
	)
	read_share = ExistsCriterion(shared)
	return query.where(read_share if visible is None else visible | read_share)


def _draft_query(doctype, fields, *, names=None, unread=True):
	"""One permission-filtered result set for counts, row badges, pages and read receipts."""
	user = frappe.session.user
	source = SOURCE_FIELDS.get(doctype)
	if (
		not source
		or user == "Guest"
		or not frappe.db.exists("DocType", doctype, cache=True)
		or not frappe.has_permission(doctype, "read")
		or not frappe.get_meta(doctype).has_field(source)
	):
		return None
	filters = {"docstatus": 0, source: 1}
	if doctype == "Material Request":
		filters["material_request_type"] = "Purchase"
	if source == "auto_reconciliation_statement":
		start = get_enabled_at()
		if not start:
			return None
		filters.update({source: ["is", "set"], "creation": [">=", start]})
	if doctype == "Sales Order" and not _sales_managers(user):
		filters["owner"] = user
	if names is not None:
		if not names:
			return None
		filters["name"] = ["in", names]

	query = frappe.qb.get_query(
		doctype, fields=fields, filters=filters, distinct=True, ignore_permissions=False
	)
	query = _apply_document_read(query, doctype, user)
	if unread:
		receipt = frappe.qb.DocType(READ_RECORD)
		table = frappe.qb.DocType(doctype)
		seen = (
			frappe.qb.from_(receipt)
			.select(receipt.name)
			.where(
				(receipt.user == user)
				& (receipt.reference_doctype == doctype)
				& (receipt.reference_name == table.name)
			)
		)
		query = query.where(~ExistsCriterion(seen))
	return query


def _count(query):
	return frappe.qb.from_(query).select(Count("*")).run()[0][0] if query is not None else 0


def unread_count(doctype):
	return _count(_draft_query(doctype, ["name"]))


@frappe.whitelist()
def get_unread_auto_draft_counts():
	counts = {key: unread_count(dt) for dt, key in COUNT_KEYS.items()}
	return {**counts, "unread_total": sum(counts.values())}


@frappe.whitelist()
def get_unread_auto_draft_names(doctype: str, names=None):
	names = frappe.parse_json(names) if isinstance(names, str) else names
	if not isinstance(names, list) or not names or not all(isinstance(name, str) for name in names):
		return []
	query = _draft_query(doctype, ["name"], names=names)
	return query.run(pluck=True) if query is not None else []


@frappe.whitelist()
def get_unread_draft_page(doctype: str, page: int = 1, page_size: int = 20):
	if doctype not in SOURCE_FIELDS or page < 1 or page_size not in (20, 100, 500):
		frappe.throw(_("Invalid unread draft page."))
	fields = ["name", "creation"]
	if doctype == "Sales Order":
		fields += ["customer", "customer_name", "po_no"]
	query = _draft_query(doctype, fields)
	total = _count(query)
	offset = (page - 1) * page_size
	if offset >= total:
		return {"rows": [], "total": total}
	table = frappe.qb.DocType(doctype)
	rows = (
		query.orderby(table.creation, table.name, order=Order.desc)
		.limit(page_size)
		.offset(offset)
		.run(as_dict=True)
	)
	return {"rows": rows, "total": total}


@frappe.whitelist()
def mark_auto_draft_read(doctype: str, name: str):
	if doctype not in SOURCE_FIELDS:
		frappe.throw(_("Unsupported unread draft type."))
	doc = frappe.get_doc(doctype, name)
	doc.check_permission("read")
	query = _draft_query(doctype, ["name"], names=[name], unread=False)
	if query is None or not query.run():
		return {"read": False}
	user = frappe.session.user
	identity = {"user": user, "reference_doctype": doctype, "reference_name": name}
	if not frappe.db.exists(READ_RECORD, identity):
		now = now_datetime()
		frappe.get_doc(
			{"doctype": READ_RECORD, **identity, "first_read_at": now, "last_read_at": now}
		).insert(ignore_permissions=True, ignore_if_duplicate=True)
		_notify(get_user_room(user))
	return {"read": True, "doctype": doctype, "name": name}


def _notify(room):
	# Other tabs re-query with their own current permissions. Nothing identifying is sent.
	frappe.publish_realtime(CHANGED_EVENT, {}, room=room, after_commit=True)


def draft_changed(doc, method=None):
	source = SOURCE_FIELDS[doc.doctype]
	previous = doc.get_doc_before_save()
	if not doc.get(source) and not (previous and previous.get(source)):
		return
	if method == "on_trash":
		# A later document can reuse a deleted number, particularly with imported series.
		frappe.db.delete(READ_RECORD, {"reference_doctype": doc.doctype, "reference_name": doc.name})
	if doc.doctype == "Sales Order":
		# The insert hook still holds a new document. Check the persisted order for new readers.
		order = frappe.get_lazy_doc(doc.doctype, doc.name)
		for user in _sales_order_readers(order, doc.flags.pop("aki_previous_draft_readers", ())):
			_notify(get_user_room(user))
	else:
		# Automatic drafts are visible by ordinary document permissions.
		# A single empty invalidation also works for users outside the native list room.
		_notify(get_site_room())
