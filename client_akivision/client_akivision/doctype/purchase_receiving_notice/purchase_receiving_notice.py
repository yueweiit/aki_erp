import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt

from client_akivision.utils.purchase_receiving_automation import (
	GENERATED,
	PENDING_QTY,
	enabled as auto_receiving,
	lock_before_document_save,
	require_notice_route,
)
from client_akivision.utils.quality_release import enabled, outstanding_notice_qty


class PurchaseReceivingNotice(Document):
	def before_insert(self):
		frappe.throw(_("Receiving notices are retired. Use Purchase Receipt from the purchase order."))

	def check_if_latest(self):
		lock_before_document_save(self)
		return super().check_if_latest()

	def validate(self):
		previous = self.get_doc_before_save()
		if previous and previous.purchase_order != self.purchase_order:
			frappe.throw(_("The source purchase order of a historical receiving notice cannot be changed."))
		automatic = self.get(GENERATED)
		unconfirmed = automatic and self.docstatus == 0
		if not unconfirmed and not self.posting_date:
			frappe.throw(_("Enter the actual arrival date."))
		if automatic and self.docstatus == 1:
			for row in list(self.items):
				if not flt(row.received_qty):
					self.remove(row)
		serialise = bool(automatic or auto_receiving(self.company))
		po = frappe.get_doc("Purchase Order", self.purchase_order, for_update=serialise)
		require_notice_route(po)
		if po.docstatus != 1 or po.status in ("Closed", "Cancelled"):
			frappe.throw(_("采购订单必须已提交且未关闭"))
		if self.company != po.company or self.supplier != po.supplier:
			frappe.throw(_("收料通知单的公司和供应商必须与采购订单一致"))
		po_rows = {row.name: row for row in po.items}
		if not self.items:
			frappe.throw(_("收料通知单至少需要一条到货明细"))
		seen = set()
		quarantine = enabled(self.company)
		for row in self.items:
			source = po_rows.get(row.purchase_order_item)
			if not source or source.item_code != row.item_code:
				frappe.throw(_("第 {0} 行采购订单明细无效").format(row.idx))
			if row.is_new():
				# The read-only destination mirrors the PO, including an unassigned destination.
				row.warehouse = source.warehouse
			if serialise and row.purchase_order_item in seen:
				frappe.throw(_("Enter the purchase order item only once on this notice."))
			seen.add(row.purchase_order_item)
			if quarantine:
				previously_notified = outstanding_notice_qty(
					self.purchase_order, row.purchase_order_item, self.name or "", lock=serialise
				)
			else:
				previously_notified = flt(frappe.db.sql(
					"""select sum(item.received_qty)
					from `tabPurchase Receiving Notice Item` item
					join `tabPurchase Receiving Notice` notice on notice.name = item.parent
					where notice.docstatus = 1 and notice.purchase_order = %s
						and item.purchase_order_item = %s and notice.name != %s""",
					(self.purchase_order, row.purchase_order_item, self.name or ""),
				)[0][0])
			row.previously_notified_qty = previously_notified
			remaining = max(flt(source.qty) - flt(source.received_qty) - previously_notified, 0)
			if row.meta.has_field(PENDING_QTY):
				row.set(PENDING_QTY, remaining)
			if unconfirmed and flt(row.received_qty) == 0:
				continue
			if flt(row.received_qty) <= 0 or flt(row.received_qty) > remaining:
				frappe.throw(_("第 {0} 行本次到货数量必须大于零且不超过可通知数量 {1}").format(row.idx, remaining))

	def before_submit(self):
		self.status = "Pending Inspection"

	def on_cancel(self):
		self.db_set("status", "Cancelled")
