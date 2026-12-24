import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt


class PurchaseComparison(Document):
	def validate(self):
		previous = self.get_doc_before_save()
		if (
			previous
			and previous.status == "PO Created"
			and previous.material_request
			and frappe.get_meta("Material Request").has_field("custom_aki_supply_demand")
			and frappe.db.get_value("Material Request", previous.material_request, "custom_aki_supply_demand")
			and self.confirmed_batch() != previous.confirmed_batch()
		):
			frappe.throw(
				_(
					"This purchase batch has been confirmed. Create a new comparison for the remaining quantity."
				)
			)
		verified_sources = {}
		if previous and previous.material_request == self.material_request:
			verified_sources = {
				row.name: (row.item_code, row.material_request_item)
				for row in previous.rows
				if cint(row.get("material_request_item_verified"))
			}
		for row in self.get("rows", []):
			source = row.material_request_item
			row.material_request_item_verified = int(bool(source) and (
				row.flags.get("verified_material_request_item") == source
				or verified_sources.get(row.name) == (row.item_code, source)
			))
			qty = flt(row.get("order_qty")) or flt(row.get("recommended_qty"))
			row.order_total = (
				qty * flt(row.get("recommended_rate")) if row.get("recommended_rate") is not None else None
			)

	def confirmed_batch(self):
		return (
			self.material_request,
			self.status,
			self.get("custom_preferred_supplier"),
			[(r.item_code, r.material_request_item, r.uom) for r in self.items],
			[(r.item_code, r.supplier, r.selected, flt(r.order_qty)) for r in self.rows],
		)
