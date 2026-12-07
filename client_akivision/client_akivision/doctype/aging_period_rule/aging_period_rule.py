import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import escape_html

from client_akivision.utils.receivable_aging import reserved_aging_labels


class AgingPeriodRule(Document):
	def validate(self):
		if self.to_days and self.to_days < self.from_days:
			frappe.throw(_("截止天数不能小于起始天数。"))
		if (self.label or "").strip().casefold() in reserved_aging_labels():
			frappe.throw(_("The aging label {0} is reserved for a system category.").format(escape_html(self.label)))
