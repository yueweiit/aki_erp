"""Project invitations and business progress integration."""
import frappe
from frappe import _
from frappe.email.doctype.email_account.email_account import EmailAccount
from frappe.utils import flt

from client_akivision.utils import access_policy


class ProjectInvitationMixin:
	def send_welcome_email(self):
		if access_policy.enabled() and any(not row.welcome_email_sent for row in self.users):
			if not EmailAccount.find_outgoing():
				frappe.msgprint(_("Project saved without sending invitations. Configure outgoing email and save again to send pending invitations."), alert=True, indicator="orange")
				return
		return super().send_welcome_email()


class ProjectProgressMixin:
	def update_percent_complete(self):
		from client_akivision.utils.project_business_progress import MODE

		if not self.get("custom_project_progress_items") or (
			self.get("custom_progress_mode") != MODE and self.get("custom_project_stage") != "已完成"
		):
			return super().update_percent_complete()

		self.percent_complete = flt(self.custom_actual_process_progress)
		if self.status != "Cancelled":
			self.status = "Completed" if self.custom_project_stage == "已完成" else "Open"
