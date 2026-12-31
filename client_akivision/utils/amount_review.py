"""Review the original order in place. No copies or changes to workflow/docstatus."""

import hashlib

import frappe
from frappe import _
from frappe.model import get_permitted_fields
from frappe.utils import cint, flt, now_datetime

from client_akivision.utils import amount_protection as policy


def key(doctype, name):
	return hashlib.sha256(f"{doctype}/{name}".encode()).hexdigest()


def pending(doc):
	return (
		doc.doctype in policy.ORDERS
		and not doc.docstatus
		and (policy.enabled() or bool(open_review(doc.doctype, doc.name)))
	)


def open_review(dt, name, *, lock=False):
	if not name or not frappe.db.table_exists(policy.REVIEW):
		return None
	return frappe.db.get_value(
		policy.REVIEW,
		{"name": key(dt, name), "reviewed_by": ["is", "not set"]},
		["name", "company"],
		as_dict=True,
		for_update=lock,
	)


def _register(dt, rows):
	# Internal index, not a user-writable status on the order. This never updates
	# an order, its modified timestamp or any accounting/fulfilment record.
	ts, actor = now_datetime(), frappe.session.user
	frappe.db.bulk_insert(
		policy.REVIEW,
		["name", "voucher_type", "voucher_no", "company", "creation", "modified", "owner", "modified_by"],
		[(key(dt, row.name), dt, row.name, row.company, ts, ts, actor, actor) for row in rows],
		ignore_duplicates=True,
	)


def register_drafts():
	"""Keyset pages avoid both unbounded loading and order-by-order writes."""
	for dt in policy.ORDERS:
		last = ""
		while rows := frappe.get_all(
			dt,
			fields=["name", "company"],
			filters={"docstatus": 0, "name": [">", last]},
			order_by="name asc",
			page_length=500,
		):
			_register(dt, rows)
			last = rows[-1].name


def register_new(doc, method=None):
	if not doc.docstatus and policy.enabled(lock=True):
		_register(doc.doctype, [doc])


def remove_pending(doc, method=None):
	if not doc.docstatus and frappe.db.table_exists(policy.REVIEW):
		frappe.db.delete(
			policy.REVIEW, {"name": key(doc.doctype, doc.name), "reviewed_by": ["is", "not set"]}
		)


def prevent_rename(doc, method=None, *args, **kwargs):
	if pending(doc):
		policy.reject(_("Review the order before renaming it."))


def can_review(doc):
	if not policy.reviewer(doc.doctype, doc.company):
		return False
	if not all(
		frappe.has_permission(doc.doctype, action, doc=doc, user=frappe.session.user)
		for action in ("read", "write", "submit")
	):
		return False
	return all(
		"rate" in get_permitted_fields(doc.doctype + " Item", parenttype=doc.doctype, permission_type=action)
		for action in ("read", "write")
	)


def onload(doc, method=None):
	if pending(doc):
		doc.set_onload("aki_price_review", {"pending": True, "can_review": can_review(doc)})


def before_submit(doc, method=None):
	active = policy.enabled(lock="shared")
	outstanding = None if active else open_review(doc.doctype, doc.name, lock=True)
	if not active and not outstanding:
		return
	policy.invalidate()
	if not can_review(doc):
		policy.reject(
			_("An authorized reviewer must check the prices and submit this order."), frappe.PermissionError
		)
	for row in doc.items:
		if not flt(row.rate) and not cint(row.get("is_free_item")):
			policy.reject(_("Row {0} needs a price or an explicit free item designation.").format(row.idx))
	if active:
		# Insert before a locking read. Locking a missing key can take a gap lock
		# that conflicts with concurrent inserts for other orders in the same gap.
		_register(doc.doctype, [doc])
		outstanding = open_review(doc.doctype, doc.name, lock=True)
	if outstanding and outstanding.company != doc.company:
		policy.reject(_("The company of an order awaiting price review cannot be changed."))
	frappe.db.set_value(
		policy.REVIEW,
		key(doc.doctype, doc.name),
		{"reviewed_by": frappe.session.user, "reviewed_at": now_datetime()},
	)
	# The update and native stock/order processing commit or roll back together.


def freeze_company(doc, method=None):
	if not doc.is_new() and doc.has_value_changed("company") and open_review(doc.doctype, doc.name):
		policy.reject(_("The company of an order awaiting price review cannot be changed."))


@frappe.whitelist(methods=["GET"])
def pending_purchase_orders():
	dt = "Purchase Order"
	frappe.has_permission(dt, "read", throw=True)
	if policy.enabled():
		return {"all_drafts": True}
	# Disclose only names that would be visible in the user's own purchasing list.
	names = policy.pending_names(dt)
	return {
		"names": frappe.get_list(
			dt, filters={"name": ["in", names], "docstatus": 0}, pluck="name", limit_page_length=0
		)
		if names
		else []
	}
