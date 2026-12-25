"""Only the order ledger service may create a confirmed entry."""

import frappe
from frappe import _
from frappe.model.document import Document

REGISTRATION = object()


class AKIOrderPayment(Document):
	def validate(self):
		if not self.is_new() or self.flags.registration is not REGISTRATION:
			frappe.throw(_("Use the order ledger to record or reverse payments."), frappe.PermissionError)

	def on_trash(self):
		frappe.throw(_("Use the order ledger to record or reverse payments."), frappe.PermissionError)
