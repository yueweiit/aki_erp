"""Sales access follows the handler of the original sample document, including warehouse entry."""

import frappe
from frappe import _

from client_akivision.utils import job_profiles as jobs

OUT = "Sample Loan Out"
IN = "Sample Loan In"
RETURNS = {OUT + " Return": (OUT, "sample_loan_out"), IN + " Return": (IN, "sample_loan_in")}
LOANS = {IN, OUT}
DOCUMENTS = LOANS | RETURNS.keys()
INBOUND = {IN, IN + " Return"}


def sales_only(user):
	"""A warehouse assignment keeps its existing stock permissions, including delegated entry."""
	from client_akivision.utils import access_policy as policy

	profiles = jobs.assigned(user)
	return bool(profiles & jobs.SELLERS) and jobs.WAREHOUSE not in profiles and not policy.can_view_inventory_value(user)


def _owned(alias, user):
	# Old imports contain display names. Require an exact account on every line and
	# never grant access by the creator, contact, or a matching subset of rows.
	account = frappe.db.escape(user)
	header = f"NULLIF(TRIM({alias}.loaned_by),'')"
	if frappe.db.has_column(OUT, "handled_by"):
		header = f"COALESCE(NULLIF({alias}.handled_by,''),{header})"
	lines = f"""FROM `tabSample Loan Out Item` detail
		WHERE detail.parent={alias}.name AND detail.parenttype='Sample Loan Out' AND detail.parentfield='items'"""
	return f"""BINARY COALESCE({header},{account})={account}
		AND EXISTS (SELECT 1 {lines})
		AND NOT EXISTS (SELECT 1 {lines}
			AND BINARY COALESCE(NULLIF(TRIM(detail.loaned_by),''),{header},'')!={account})"""


def condition(dt, alias, user, ptype):
	"""Return None to preserve the original policy for other jobs and standalone stock roles."""
	from client_akivision.utils import access_policy as policy, job_scope

	if not sales_only(user):
		# The dedicated reader role alone must never expose company-wide borrowed samples.
		if dt in INBOUND and jobs.SAMPLE_READER in policy.roles(user) and not (
			policy.roles(user) & {"Stock User", "Stock Manager"} or policy.can_view_inventory_value(user)
		):
			return job_scope.DENY
		return None
	if dt in INBOUND and ptype not in policy.READ:
		return job_scope.DENY
	company = job_scope._company(f"{alias}.company", user, dt)
	if dt in RETURNS:
		parent, link = RETURNS[dt]
		source = policy.condition(parent, user, "sample_origin", ptype)
		return f"""({company}) AND EXISTS (SELECT 1 FROM `tab{parent}` sample_origin
			WHERE sample_origin.name={alias}.{link} AND sample_origin.company={alias}.company AND ({source}))"""
	if jobs.LEAD in jobs.assigned(user) and ptype in policy.READ:
		return company
	handler = f"{alias}.loaned_by={frappe.db.escape(user)}" if dt == IN else _owned(alias, user)
	return f"({company}) AND ({handler})"


def receipt_filters():
	"""Onward lending uses the operator's receipts, even for a lead with wider read access."""
	user = frappe.session.user
	return {"loaned_by": user} if sales_only(user) else {}


def check_operable_source(doc):
	if not sales_only(frappe.session.user):
		return
	if doc.doctype == OUT:
		doc.check_permission("write")
	elif doc.doctype == IN and doc.loaned_by != frappe.session.user:
		frappe.throw(_("You can only handle your own sample loans."), frappe.PermissionError)


def after_request(response, request=None):
	"""Desk computes role permissions with ptype=None. Reflect row-specific write access too."""
	from client_akivision.utils import access_policy as policy

	if not response.is_json or response.status_code >= 400 or response.is_streamed:
		return
	info = frappe.response.get("docinfo")
	if not isinstance(info, dict) or info.get("doctype") not in DOCUMENTS or not sales_only(frappe.session.user):
		return
	if not info.get("name") or policy.matches(info["doctype"], info["name"], ptype="write"):
		return
	data = response.get_json()
	permissions = (data.get("docinfo") or {}).get("permissions") if isinstance(data, dict) else None
	if isinstance(permissions, dict):
		for key in ("write", "submit", "cancel", "delete", "amend", "share"):
			permissions[key] = 0
		response.set_data(frappe.as_json(data))


def validate(doc, user):
	"""Validate the stored and proposed relationships before native stock movements."""
	from client_akivision.utils import access_policy as policy, job_scope

	if not sales_only(user):
		return
	dt = doc.doctype
	if (
		dt in INBOUND
		or (not doc.is_new() and not policy.matches(dt, doc.name, user, "write"))
		or (doc.company and doc.company not in job_scope.companies(user, dt))
	):
		frappe.throw(_("This document is outside your responsibility scope."), frappe.PermissionError)
	if dt == OUT:
		if any(value and value != user for value in (doc.get("handled_by"), doc.loaned_by)):
			frappe.throw(_("You can only handle your own sample loans."), frappe.PermissionError)
		if any(row.loaned_by and row.loaned_by != user for row in doc.items):
			frappe.throw(_("You can only handle your own sample loans."), frappe.PermissionError)
	elif not doc.sample_loan_out or not policy.matches(OUT, doc.sample_loan_out, user, "write"):
		frappe.throw(_("You can only receive samples from your own loans."), frappe.PermissionError)


def remember_handler(doc, name):
	note = _("Original sample handler: {0}").format(name)
	if note not in (doc.remarks or "").splitlines():
		doc.remarks = "\n".join(filter(None, [doc.remarks, note]))


def _legacy_handler(previous):
	# Read persisted values: Desk may already have updated the detail rows when the handler changed.
	names = {(row.loaned_by or "").strip() for row in [previous, *previous.items]} - {""}
	if len(names) > 1:
		frappe.throw(_("Use one sample handler per loan. Split different handlers into separate loans."))
	return next(iter(names), None)


def set_outgoing_handler(doc):
	"""Preserve historical free text. Normal new loans use one account across all rows."""
	if doc.flags.aki_sample_history_import:
		return
	previous = doc.get_doc_before_save()
	handler = doc.get("handled_by")
	if not handler and not doc.is_new() and not (previous and previous.get("handled_by")):
		return
	handler = handler or frappe.session.user
	old = previous and previous.get("handled_by")
	if previous and not previous.docstatus and not old:
		legacy = _legacy_handler(previous)
		if legacy and legacy != handler:
			# Only an operator with delegated entry rights may resolve an unmapped historical name.
			from client_akivision.utils import access_policy as policy

			if sales_only(frappe.session.user) or not (
				policy.is_admin() or policy.roles() & {"Stock User", "Stock Manager", "System Manager"}
			):
				frappe.throw(_("You can only handle your own sample loans."), frappe.PermissionError)
			remember_handler(doc, legacy)
			old = legacy
	if doc.loaned_by and doc.loaned_by not in (handler, old):
		frappe.throw(_("Use one sample handler per loan. Split different handlers into separate loans."))
	for row in doc.items:
		if row.loaned_by and row.loaned_by not in (handler, old):
			frappe.throw(_("Use one sample handler per loan. Split different handlers into separate loans."))
		row.loaned_by = handler
	doc.handled_by = doc.loaned_by = handler
