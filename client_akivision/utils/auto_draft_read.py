"""Personal unread drafts shared by the Desk menus, lists and document forms."""

import frappe
from frappe import _
from frappe.permissions import get_allowed_docs_for_doctype, get_role_permissions, get_user_permissions
from frappe.query_builder.functions import Coalesce, Count
from frappe.realtime import get_doc_room, get_site_room, get_user_room
from frappe.utils import cint, now_datetime
from pypika import Order
from pypika.terms import Criterion, ExistsCriterion

from client_akivision.utils import subcontracting_view
from client_akivision.utils.auto_draft_rules import (
	DRAFT_REVISION,
	FINANCE_SOURCE,
	MANUAL_ENTRY,
	READ_REVISION,
	REVISION_DOCTYPES,
	SOURCE_FIELDS,
)
from client_akivision.utils.finance_auto_draft_settings import get_enabled_at

SAVEDOCS = "frappe.desk.form.save.savedocs"
READ_RECORD = "Auto Draft Read Record"
CHANGED_EVENT = "aki_unread_drafts_changed"
FOLLOW_UP_EVENT = "aki_follow_up_changed"
COUNT_KEYS = {doctype: frappe.scrub(doctype) for doctype in SOURCE_FIELDS}


def notify_follow_up(doctype, name):
	"""Invalidate just the source form; linked documents are fetched under the viewer's permissions."""
	frappe.publish_realtime(
		FOLLOW_UP_EVENT, {"doctype": doctype, "name": name},
		room=get_doc_room(doctype, name), after_commit=True,
	)


def extend_bootinfo(bootinfo):
	bootinfo.aki_unread_drafts = {
		"types": {
			key.replace("_", "-"): doctype
			for doctype, key in COUNT_KEYS.items()
			if frappe.db.exists("DocType", doctype, cache=True)
		},
		"revision_field": DRAFT_REVISION,
		"revision_doctypes": REVISION_DOCTYPES,
	}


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


def document_link_conditions(doctype, user, *, include_parent=False, parent=None):
	"""Check stored links in bulk. Read queries already check parent links unless shared."""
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

	if parent is None:
		parent = frappe.qb.DocType(doctype)
	conditions = []
	if include_parent:
		if doctype in allowed:
			conditions.append(parent.name.isin(allowed[doctype]))
		conditions.extend(
			Coalesce(parent[link.fieldname], "").isin(allowed[link.options])
			for link in frappe.get_meta(doctype).get_link_fields()
			if not link.ignore_user_permissions and not link.is_virtual and link.options in allowed
		)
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
		conditions = document_link_conditions(doctype, user)
		if not conditions:
			return query
		visible = Criterion.all(conditions)
	from client_akivision.utils.job_shares import managed
	if managed(doctype, user):
		return query.where(visible if visible is not None else parent.docstatus < 0)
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


def _draft_query(doctype, fields, *, names=None, unread=True, scoped=False):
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
	if source == FINANCE_SOURCE:
		start = get_enabled_at()
		if not start:
			return None
		filters.update({source: ["is", "set"], "creation": [">=", start]})
	elif source == DRAFT_REVISION:
		if not frappe.get_meta(READ_RECORD).has_field(READ_REVISION):
			return None
		filters[source] = ["is", "set"]
	if doctype == "Sales Order" and not _sales_managers(user):
		filters["owner"] = user
	if names is not None:
		if not names:
			return None
		filters["name"] = ["in", names]

	from client_akivision.utils.job_scope import dispatch_lookup
	with dispatch_lookup():
		query = frappe.qb.get_query(
			doctype, fields=fields, filters=filters, distinct=True, ignore_permissions=False
		)
	query = _apply_document_read(query, doctype, user)
	if scoped:
		query = query.where(subcontracting_view.condition(doctype))
	if doctype == "Delivery Note":
		from client_akivision.utils import sales_warehouse

		if sales_warehouse.configured():
			delivery = frappe.qb.DocType(doctype)
			query = query.where(
				(Coalesce(delivery[sales_warehouse.STATUS], "") != sales_warehouse.AWAITING)
				| sales_warehouse.active_draft_source(delivery)
			)
	if source == DRAFT_REVISION:
		from client_akivision.utils.purchase_receiving_automation import filter_active_unread_drafts

		query = filter_active_unread_drafts(query, doctype)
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
		if source == DRAFT_REVISION:
			seen = seen.where(receipt[READ_REVISION] == table[DRAFT_REVISION])
		query = query.where(~ExistsCriterion(seen))
	return query


def _count(query):
	return frappe.qb.from_(query).select(Count("*")).run()[0][0] if query is not None else 0


def unread_count(doctype, *, scoped=False):
	return _count(_draft_query(doctype, ["name"], scoped=scoped))


@frappe.whitelist()
def get_unread_auto_draft_counts(aki_subcontracting: int = 0):
	counts = {key: unread_count(dt) for dt, key in COUNT_KEYS.items()}
	result = {**counts, "unread_total": sum(counts.values())}
	if aki_subcontracting:
		result["subcontracting"] = {
			COUNT_KEYS[dt]: unread_count(dt, scoped=True) for dt in subcontracting_view.DOCTYPES
		}
	return result


@frappe.whitelist()
def get_unread_auto_draft_names(doctype: str, names=None, aki_subcontracting: int = 0):
	names = frappe.parse_json(names) if isinstance(names, str) else names
	if not isinstance(names, list) or not names or not all(isinstance(name, str) for name in names):
		return []
	query = _draft_query(doctype, ["name"], names=names, scoped=bool(aki_subcontracting))
	return query.run(pluck=True) if query is not None else []


@frappe.whitelist()
def get_unread_draft_page(doctype: str, page: int = 1, page_size: int = 20, aki_subcontracting: int = 0):
	if doctype not in SOURCE_FIELDS or page < 1 or page_size not in (20, 100, 500):
		frappe.throw(_("Invalid unread draft page."))
	fields = ["name", "creation"]
	if doctype == "Sales Order":
		fields += ["customer", "customer_name", "po_no"]
	query = _draft_query(doctype, fields, scoped=bool(aki_subcontracting))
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
def mark_auto_draft_read(doctype: str, name: str, revision: str | None = None):
	if doctype not in SOURCE_FIELDS:
		frappe.throw(_("Unsupported unread draft type."))
	doc = frappe.get_doc(doctype, name)
	doc.check_permission("read")
	query = _draft_query(doctype, ["name"], names=[name], unread=False)
	if query is None or not query.run():
		return {"read": False}
	user = frappe.session.user
	identity = {"user": user, "reference_doctype": doctype, "reference_name": name}
	revision_managed = doctype in REVISION_DOCTYPES
	if revision_managed:
		# A form may still display the previous contents of a merged purchase draft.
		# Compare the displayed revision with the locked row before acknowledging it.
		current = frappe.db.get_value(
			doctype, name, ["docstatus", DRAFT_REVISION], as_dict=True, for_update=True
		)
		if not current or current.docstatus != 0 or not revision or revision != current.get(DRAFT_REVISION):
			return {"read": False}
		record = frappe.db.get_value(READ_RECORD, identity, ["name", READ_REVISION], as_dict=True)
		if record:
			if record.get(READ_REVISION) != revision:
				frappe.db.set_value(
					READ_RECORD, record.name, {"last_read_at": now_datetime(), READ_REVISION: revision}
				)
				_notify(get_user_room(user))
			return {"read": True, "doctype": doctype, "name": name}
		identity[READ_REVISION] = revision

	# Legacy reminders have one read per document. Revision-aware reads use the
	# document lock above and have one acknowledgement of the current revision.
	if revision_managed or not frappe.db.exists(READ_RECORD, identity):
		now = now_datetime()
		record = frappe.get_doc(
			{"doctype": READ_RECORD, **identity, "first_read_at": now, "last_read_at": now}
		).insert(ignore_permissions=True, ignore_if_duplicate=True)
		if revision_managed:
			# The snapshot may predate another read of this document. Resolve an
			# insert conflict without taking a gap lock on missing receipts.
			frappe.db.set_value(
				READ_RECORD,
				{"name": record.name, READ_REVISION: ["!=", revision]},
				{"last_read_at": now, READ_REVISION: revision},
			)
		_notify(get_user_room(user))
	return {"read": True, "doctype": doctype, "name": name}


def _notify(room):
	# Other tabs re-query with their own current permissions. Nothing identifying is sent.
	frappe.publish_realtime(CHANGED_EVENT, {}, room=room, after_commit=True)


def draft_changed(doc, method=None):
	source = SOURCE_FIELDS.get(doc.doctype)
	if not source:
		return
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
