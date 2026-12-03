import frappe
from frappe import _
from frappe.model.document import Document


class ProjectPurchaseLink(Document):
	def validate(self):
		self.require_association_action()

	def on_trash(self):
		self.require_association_action()

	def require_association_action(self):
		# REST resource creation/deletion of child rows does not save the parent.
		if not frappe.flags.aki_purchase_link_change:
			frappe.throw(_("Use the audited purchase association actions to change historical links."))
