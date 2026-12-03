"""Keep collaboration usable before an outgoing email account is configured."""
import frappe
from frappe import _
from frappe.email.doctype.email_account.email_account import EmailAccount

from client_akivision.utils import access_policy


class ProjectInvitationMixin:
	def send_welcome_email(self):
		if access_policy.enabled() and any(not row.welcome_email_sent for row in self.users):
			if not EmailAccount.find_outgoing():
				frappe.msgprint(_("Project saved without sending invitations. Configure outgoing email and save again to send pending invitations."), alert=True, indicator="orange")
				return
		return super().send_welcome_email()
