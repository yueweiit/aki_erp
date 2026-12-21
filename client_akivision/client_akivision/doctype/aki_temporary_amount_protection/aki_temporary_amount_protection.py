import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from client_akivision.utils import amount_protection as policy
from client_akivision.utils.amount_output import hold_pending_mail
from client_akivision.utils.amount_review import register_drafts


class AKITemporaryAmountProtection(Document):
	def validate(self):
		policy.require_admin()
		policy.validate_grants(self.get("grants") or [])
		was_enabled = policy.enabled(lock=True)
		self.flags.protection_changed = was_enabled != bool(cint(self.enabled))
		if was_enabled and not cint(self.enabled) and not cint(self.get("__confirm_amount_exit")):
			policy.reject(_("Review permissions and outstanding drafts before turning off protection."))

	def on_update(self):
		policy.require_admin()
		if self.flags.protection_changed:
			register_drafts()
			if cint(self.enabled):
				hold_pending_mail()
		policy.publish_change()
