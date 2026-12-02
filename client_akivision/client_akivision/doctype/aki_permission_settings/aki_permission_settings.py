import frappe
from frappe import _
from frappe.model.document import Document


class AKIPermissionSettings(Document):
	def validate(self):
		if self.centralized_master_data and self.enabled:
			maintainers = frappe.db.sql("""SELECT 1 FROM `tabUser` u JOIN `tabHas Role` r ON r.parent=u.name
				WHERE u.enabled=1 AND u.user_type='System User' AND r.parenttype='User'
				AND r.role='AKI Master Data Maintainer' LIMIT 1""")
			if not maintainers:
				frappe.throw(_("Assign an enabled master data maintainer before centralizing creation."))
		if self.enabled and not self.finished_item_groups:
			frappe.throw(_("Select the finished goods item groups before enabling the policy."))


	def on_update(self):
		from client_akivision.utils.access_policy_setup import ensure_schema
		frappe.clear_document_cache(self.doctype, self.name)
		ensure_schema()
