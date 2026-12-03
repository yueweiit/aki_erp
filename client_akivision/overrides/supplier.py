import frappe
from frappe import _
from frappe.model.rename_doc import rename_doc

from erpnext.buying.doctype.supplier.supplier import Supplier


class ManuallyNumberedSupplier(Supplier):
	"""Allocate new supplier codes while preserving explicit legacy imports."""

	def autoname(self):
		code = str(self.get("custom_supplier_code") or "").strip()
		from client_akivision.utils.supplier_numbering import allocate
		code = code or allocate()
		self.custom_supplier_code = code
		self.name = code

	def validate(self):
		super().validate()
		code = str(self.get("custom_supplier_code") or "").strip()
		previous = self.get_doc_before_save()
		if previous and code == str(previous.get("custom_supplier_code") or "").strip():
			# Historical records may have no business code. Ordinary edits keep their identifier.
			self.custom_supplier_code = previous.get("custom_supplier_code")
			return
		if not code:
			frappe.throw(_("供应商编号必填，并作为系统编号使用。"))
		self.custom_supplier_code = code
		from client_akivision.utils.supplier_numbering import observe
		observe(code)

	def on_update(self):
		super().on_update()
		code = str(self.get("custom_supplier_code") or "").strip()
		previous = self.get_doc_before_save()
		if previous and code == str(previous.get("custom_supplier_code") or "").strip():
			return
		if code and self.name != code:
			old_key = (self.doctype, self.name)
			self.name = rename_doc(doc=self, new=code, show_alert=False)
			# Keep the rest of the save and its cleanup on the renamed document.
			saving = frappe.flags.currently_saving
			if old_key in saving:
				saving[saving.index(old_key)] = (self.doctype, self.name)
			self.reload()

	def after_rename(self, old, new, merge=False):
		if not merge and self.custom_supplier_code != new:
			frappe.db.set_value("Supplier", new, "custom_supplier_code", new, update_modified=False)
			self.custom_supplier_code = new
