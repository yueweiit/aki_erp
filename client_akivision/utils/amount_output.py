"""Explicit, fixed-column output while the temporary protection switch is on."""

from html import escape

import frappe
from frappe import _
from frappe.core.doctype.access_log.access_log import make_access_log
from frappe.model import get_permitted_fields
from frappe.utils import validate_email_address

from client_akivision.utils import amount_protection as policy

SHEETS = {
	"Sales Order": "sales",
	"Delivery Note": "sales",
	"Quotation": "sales",
	"Purchase Order": "purchase",
	"Purchase Receipt": "purchase",
	"Supplier Quotation": "purchase",
	"Sales Invoice": "finance",
	"Purchase Invoice": "finance",
	"Stock Entry": "cost",
	"Material Request": "purchase",
	"Work Order": "cost",
}


def sheet(doctype, name, *, action="print", priced=False):
	if not policy.enabled() or doctype not in SHEETS or action not in {"print", "export", "email"}:
		policy.reject(
			_("This action is unavailable during temporary amount protection."), frappe.PermissionError
		)
	doc = frappe.get_doc(doctype, name)
	doc.check_permission("read")
	doc.check_permission(action)
	if action == "export":
		frappe.permissions.can_export(
			doctype, is_owner=doc.owner == frappe.session.user, raise_exception=True
		)
	if priced:
		from client_akivision.utils.job_scope import warehouse_only_sale
		if warehouse_only_sale(doctype, name):
			policy.reject(_("You do not have permission to view reconciliation amounts."), frappe.PermissionError)
		policy.require(doc.company, SHEETS[doctype], output=True)
	elif action != "print":
		policy.reject(_("Only printing is available for quantity sheets."), frappe.PermissionError)

	table = "required_items" if doctype == "Work Order" else "items"
	child = doc.meta.get_field(table).options
	columns = ["item_code", "required_qty" if table == "required_items" else "qty"]
	meta = frappe.get_meta(child)
	columns += [
		k
		for k in ("uom", "stock_uom", "warehouse", "source_warehouse", "s_warehouse", "t_warehouse")
		if meta.has_field(k)
	]
	if priced:
		if doctype == "Stock Entry":
			columns.extend(["basic_rate", "basic_amount"])
		else:
			columns.extend(["rate", "amount"])
	allowed = set(get_permitted_fields(child, parenttype=doctype, permission_type="read"))
	parent = set(get_permitted_fields(doctype, permission_type="read"))
	level = doc.meta.get_field(table).permlevel
	if (level and level not in doc.meta.get_permlevel_access("read")) or not set(columns) <= allowed:
		policy.reject(_("The sheet requires additional field permissions."), frappe.PermissionError)
	rows = [[_(doctype), doc.name]]
	if priced and doc.meta.has_field("currency") and "currency" in parent:
		rows.append([_("Currency"), doc.currency])
	rows.append([_(meta.get_field(k).label) for k in columns])
	for row in doc.get(table):
		rows.append([row.get(k) for k in columns])
	return rows


def _html(rows):
	body = "".join(
		"<tr>" + "".join("<td>" + escape(str(v if v is not None else "")) + "</td>" for v in row) + "</tr>"
		for row in rows
	)
	return '<meta charset="utf-8"><table cellspacing="0" cellpadding="6" border="1">' + body + "</table>"


def _excel(rows):
	from frappe.utils.xlsxutils import make_xlsx

	def safe(v):
		if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")):
			return "'" + v
		return v

	return make_xlsx([[safe(v) for v in row] for row in rows], _("Items")).getvalue()


@frappe.whitelist(methods=["POST"])
def download(doctype: str, name: str, kind: str = "quantity"):
	from frappe.utils.pdf import get_pdf

	if kind not in ("quantity", "pdf", "xlsx"):
		policy.reject(_("Invalid output format."))
	rows = sheet(doctype, name, action="export" if kind == "xlsx" else "print", priced=kind != "quantity")
	filetype = "xlsx" if kind == "xlsx" else "pdf"
	content = _excel(rows) if kind == "xlsx" else get_pdf(_html(rows))
	make_access_log(doctype=doctype, document=name, method="amount_protection." + kind, file_type=filetype)
	frappe.response.update(filename=f"{name}.{filetype}", filecontent=content, type="binary")
	frappe.flags.aki_authorized_output = True


@frappe.whitelist(methods=["POST"])
def email(doctype: str, name: str, recipient: str):
	address = validate_email_address(recipient.strip(), throw=True)
	if not address or address != recipient.strip() or "," in address:
		policy.reject(_("Choose one email recipient."))
	sheet(doctype, name, action="email", priced=True)
	frappe.enqueue(
		send_sheet,
		enqueue_after_commit=True,
		doctype=doctype,
		name=name,
		recipient=address,
		requested_by=frappe.session.user,
	)


def send_sheet(doctype, name, recipient, requested_by):
	# The job runs after the request committed. Build the queue in this worker,
	# without scheduling a second, unauthenticated after_commit send.
	policy.invalidate()
	if (
		requested_by != frappe.session.user
		or not policy.enabled(lock=True)
		or not frappe.db.get_value("User", requested_by, "enabled")
	):
		policy.reject(_("Temporary amount protection does not allow this action."), frappe.PermissionError)
	rows = sheet(doctype, name, action="email", priced=True)
	queue = frappe.sendmail(
		recipients=[recipient],
		subject=_(doctype) + " " + name,
		message=_html(rows),
		now=False,
		reference_doctype=doctype,
		reference_name=name,
		add_unsubscribe_link=0,
	)
	if not queue or not queue.flags.aki_held:
		policy.reject(_("Controlled email could not be prepared."))
	queue.flags.aki_mail_permit = (doctype, name, recipient)
	queue.send()
	if frappe.db.get_value("Email Queue", queue.name, "status") != "Sent":
		policy.reject(_("Controlled email was not sent. Check the email queue."))
	make_access_log(doctype=doctype, document=name, method="amount_protection.email", file_type="Email")


def _hold():
	# Error is the native non-retrying state. Retain the message for manual
	# review, without letting held rows starve the scheduler's next batch.
	return {"status": "Error", "error": _("Held by temporary amount protection. Review before retrying.")}


def hold_pending_mail():
	frappe.db.set_value("Email Queue", {"status": ["in", ["Not Sent", "Partially Sent"]]}, _hold())


class AmountLoginMailMixin:
	def send_login_mail(self, subject, template, add_args, now=None, custom_template=None):
		if template not in {"password_reset", "new_user"} or not policy.enabled():
			return super().send_login_mail(subject, template, add_args, now, custom_template)
		# Frappe binds the after_commit callback to this exact queue instance.
		queue = super().send_login_mail(subject, template, add_args, True, custom_template)
		if queue:
			queue.flags.aki_mail_permit = (None, None, self.email)
		return queue


def _login_verification_recipient():
	# Native 2FA creates the queue before the login manager finishes. At
	# after_commit, the authenticated account and verification result exist.
	login = getattr(frappe.local, "login_manager", None)
	verification = frappe.response.get("verification") or {}
	if login and login.user and verification.get("method") == "Email" and verification.get("token_delivery"):
		return frappe.db.get_value("User", login.user, "email")


class AmountEmailQueueMixin:
	def before_insert(self):
		if policy.enabled(lock=True) and (not self.status or self.is_to_be_sent()):
			self.update(_hold())
			self.flags.aki_held = True
			request = getattr(frappe.local, "request", None)
			self.flags.aki_login_mail = bool(
				request
				and not getattr(frappe.local, "login_manager", None)
				and (request.path == "/api/method/login" or frappe.form_dict.get("cmd") == "login")
			)

	def send(self, *args, **kwargs):
		if not self.flags.aki_held:
			if not policy.enabled():
				return super().send(*args, **kwargs)
			if self.name and self.is_to_be_sent():
				frappe.db.set_value("Email Queue", {"name": self.name, "status": self.status}, _hold())
			return

		permit = self.flags.pop("aki_mail_permit", None)
		if self.flags.pop("aki_login_mail", False) and (address := _login_verification_recipient()):
			permit = (None, None, address)
		if (
			not permit
			or self.communication
			or self.attachments_list
			or len(self.recipients) != 1
			or self.show_as_cc
			or self.get("show_as_bcc")
			or permit
			!= (self.reference_doctype or None, self.reference_name or None, self.recipients[0].recipient)
		):
			return
		from frappe.email.doctype.email_queue.email_queue import get_email_retry_limit

		# Release only this in-memory instance. A failed delivery must not be
		# retried by the scheduler using stale authorization, even after exit.
		self.status = "Not Sent"
		if not self.can_send_now():
			return
		self.retry = get_email_retry_limit()
		self.update_db(error=None)
		return super().send(*args, **kwargs)


def before_print(doc, method=None, print_settings=None):
	# Background jobs can render unrestricted templates without an HTTP request.
	if policy.enabled() and doc.doctype in SHEETS:
		policy.reject(_("Use Controlled Output to print this document."), frappe.PermissionError)
