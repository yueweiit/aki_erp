import frappe
from frappe import _


class SalesSettlementInvoiceMixin:
	def precision(self, fieldname, parentfield=None):
		precision = super().precision(fieldname, parentfield)
		if (
			self.flags.get("use_settlement_rate_precision")
			and parentfield == "items"
			and fieldname in ("rate", "price_list_rate", "net_rate")
		):
			# The Currency columns store nine decimal places. Keep unit rates
			# precise enough to produce the confirmed currency-rounded amount.
			return max(precision or 0, 9)
		return precision

	def validate_for_duplicate_items(self):
		settlement = self.get("custom_china_sales_settlement")
		if not settlement or frappe.flags.get("china_sales_settlement_approval") != settlement:
			return super().validate_for_duplicate_items()

		# Settlement rows retain separate source lines for billing and returns.
		delivery_items = [row.dn_detail for row in self.items]
		if (
			any(not row.delivery_note or not row.dn_detail for row in self.items)
			or len(set(delivery_items)) != len(delivery_items)
		):
			frappe.throw(_("A settlement invoice requires a separate source delivery line for each item row."))
