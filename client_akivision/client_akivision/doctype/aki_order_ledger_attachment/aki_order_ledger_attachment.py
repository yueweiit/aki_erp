"""Private, append-only evidence for confirmed order ledger entries."""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

REGISTRATION = object()


class AKIOrderLedgerAttachment(Document):
	def validate(self):
		if not self.is_new() or self.flags.registration is not REGISTRATION:
			frappe.throw(_("Use the order ledger to add proof files."), frappe.PermissionError)
		if bool(self.payment_entry) == bool(cint(self.is_batch_proof)):
			frappe.throw(_("A proof file must belong to one entry or one opening import batch."))

	def on_trash(self):
		frappe.throw(_("Order ledger proof files are retained for audit."), frappe.PermissionError)
