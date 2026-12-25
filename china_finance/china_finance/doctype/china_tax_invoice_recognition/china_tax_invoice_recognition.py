import frappe
from frappe import _
from frappe.model.document import Document

from china_finance.services.archive import calculate_file_hash


class ChinaTaxInvoiceRecognition(Document):
	def validate(self):
		if self.is_new() and self.status not in (None, "Draft") and not self.flags.allow_recognition_result_insert:
			frappe.throw(_("新识别任务必须从 Draft 状态开始"))
		previous = self.get_doc_before_save()
		if previous and self.status != previous.status:
			frappe.throw(_("Use the invoice recognition actions to change its status."))
		if previous and self.status in ("Queued", "Processing") and (
			(self.company, self.direction, self.source_file)
			!= (previous.company, previous.direction, previous.source_file)
		):
			frappe.throw(_("Wait for invoice recognition before changing the source."))
		self.queued_by = previous.queued_by if previous else None
		self.next_queue_attempt = previous.next_queue_attempt if previous else None
		if self.source_file:
			self.file_hash = calculate_file_hash(self.source_file)
		if self.tax_invoice and self.status != "Converted":
			frappe.throw(_("已关联税务发票的识别任务必须为 Converted 状态"))
