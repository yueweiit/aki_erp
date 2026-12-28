"""Keep purchase-order workflow status aligned with reconciliation, invoicing and payment."""

from collections import defaultdict

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import flt

FLOW_STATUS_OPTIONS = "\n待收货\n待对账\n待开票\n待付款\n已完成"


def ensure_schema():
	create_custom_fields({
		"Purchase Order": [
			{"fieldname": "custom_reconciliation_status", "label": "对账状态", "fieldtype": "Select", "options": "未对账\n对账中\n已对账\n对账差异", "read_only": 1, "allow_on_submit": 1, "insert_after": "custom_excel_reconciliation_status"},
			{"fieldname": "custom_invoice_status", "label": "开票状态", "fieldtype": "Select", "options": "未开票\n部分开票\n已开票", "read_only": 1, "allow_on_submit": 1, "insert_after": "custom_reconciliation_status"},
			{"fieldname": "custom_payment_status", "label": "付款状态", "fieldtype": "Select", "options": "未付款\n部分付款\n已付款", "read_only": 1, "allow_on_submit": 1, "insert_after": "custom_invoice_status"},
			{"fieldname": "custom_procurement_flow_status", "label": "采购流程状态", "fieldtype": "Select", "options": FLOW_STATUS_OPTIONS, "read_only": 1, "allow_on_submit": 1, "in_list_view": 1, "insert_after": "custom_payment_status"},
		],
	}, update=True)
	frappe.db.updatedb("Purchase Order")
	frappe.clear_cache(doctype="Purchase Order")


def clear_draft_flow_status(doc, method=None):
	if doc.docstatus == 0 and doc.get("custom_procurement_flow_status"):
		doc.custom_procurement_flow_status = ""


def sync_purchase_order_flow(doc=None, method=None, purchase_order=None):
	orders = {purchase_order} if purchase_order else set()
	if doc:
		if doc.doctype == "Purchase Order":
			orders.add(doc.name)
		for source in doc.get("sources") or []:
			if source.get("purchase_order"):
				orders.add(source.purchase_order)
		details = set()
		for item in doc.get("items") or []:
			if item.get("purchase_order"):
				orders.add(item.purchase_order)
			if item.get("pr_detail"):
				details.add(item.pr_detail)
		if details:
			orders.update(frappe.get_all("Purchase Receipt Item", filters={"name": ["in", details]},
				pluck="purchase_order", distinct=True))
		invoices = {row.reference_name for row in doc.get("references") or []
			if row.reference_doctype == "Purchase Invoice"}
		if invoices:
			orders.update(frappe.get_all("Purchase Invoice Item", filters={"parent": ["in", invoices]},
				pluck="purchase_order", distinct=True))
	for name in sorted(filter(None, orders)):
		values = _recalculate(name)
		if values and doc and doc.doctype == "Purchase Order" and doc.name == name:
			doc.update(values)


def reconciliation_available():
	"""The reconciliation DocTypes are supplied by the optional china_finance app."""
	has_header = frappe.db.exists("DocType", "Purchase Follow Up", cache=True)
	has_lines = frappe.db.exists("DocType", "Purchase Follow Up Item", cache=True)
	if has_header and has_lines:
		return True
	if has_header or has_lines or "china_finance" in frappe.get_installed_apps():
		frappe.throw(_("The purchase reconciliation schema is incomplete. Migrate the finance app before continuing."))
	return False


def _reconciliation_status(name):
	if not reconciliation_available():
		return "未对账"
	receipts = frappe.db.sql("""select i.name,
		exists(select 1 from `tabPurchase Follow Up Item` fi
		join `tabPurchase Follow Up` f on f.name=fi.parent
		where fi.source_type='Purchase Receipt' and fi.source_detail=i.name
		and f.docstatus=1 and f.status in ('待财务处理','财务处理中','部分付款','已结清')) reconciled
		from `tabPurchase Receipt Item` i join `tabPurchase Receipt` p on p.name=i.parent
		where i.purchase_order=%s and p.docstatus=1 and p.is_return=0
	""", name, as_dict=True)
	return "已对账" if receipts and all(r.reconciled for r in receipts) else (
		"对账中" if any(r.reconciled for r in receipts) else "未对账")


def _recalculate(name):
	po = frappe.db.get_value("Purchase Order", name, [
		"docstatus", "per_received", "per_billed", "custom_reconciliation_status",
		"custom_invoice_status", "custom_payment_status", "custom_procurement_flow_status",
	], as_dict=True)
	if not po or po.docstatus != 1:
		return
	received = flt(po.per_received)
	recon_status = _reconciliation_status(name)
	invoices = frappe.db.sql("""select p.name, p.grand_total, p.outstanding_amount
		from `tabPurchase Invoice` p join (
			select parent from `tabPurchase Invoice Item` where purchase_order=%s
			union
			select i.parent from `tabPurchase Receipt Item` ri
			join `tabPurchase Invoice Item` i on i.pr_detail=ri.name where ri.purchase_order=%s
		) links on links.parent=p.name
		where p.docstatus=1 and p.is_return=0
	""", (name, name), as_dict=True)
	# ERPNext per_billed is calculated from this order's own rows, including credits.
	invoice_status = "已开票" if flt(po.per_billed) >= 99.999 else ("部分开票" if flt(po.per_billed) > 0 else "未开票")
	payment_status = "已付款" if invoices and all(abs(flt(r.outstanding_amount)) <= 0.01 for r in invoices) else (
		"部分付款" if any(flt(r.outstanding_amount) < flt(r.grand_total) - 0.01 for r in invoices) else "未付款")
	flow = "待收货" if received < 99.999 else ("待对账" if recon_status != "已对账" else ("待开票" if invoice_status != "已开票" else ("待付款" if payment_status != "已付款" else "已完成")))
	values = {
		"custom_reconciliation_status": recon_status,
		"custom_invoice_status": invoice_status,
		"custom_payment_status": payment_status,
		"custom_procurement_flow_status": flow,
	}
	if any(po.get(field) != value for field, value in values.items()):
		frappe.db.set_value("Purchase Order", name, values, update_modified=False)
	return values


def validate_invoice_reconciliation(doc, method=None):
	"""Order-backed purchases must be received and reconciled before posting an invoice."""
	if doc.get("is_return"):
		return
	rows = [row for row in doc.get("items") or [] if row.get("purchase_order") or row.get("purchase_receipt")]
	if not rows:
		return
	receipt_names = {row.purchase_receipt for row in rows if row.get("purchase_receipt")}
	detail_names = {row.pr_detail for row in rows if row.get("pr_detail")}
	receipts = {row.name: row for row in frappe.get_all("Purchase Receipt", filters={"name": ["in", receipt_names]},
		fields=["name", "docstatus", "company", "supplier", "currency", "is_return"])}
	details = {row.name: row for row in frappe.get_all("Purchase Receipt Item", filters={"name": ["in", detail_names]},
		fields=["name", "parent", "item_code", "purchase_order", "purchase_order_item"])}
	confirmations = None
	for row in rows:
		if doc.get("update_stock") or not row.get("pr_detail") or not row.get("purchase_receipt"):
			frappe.throw(_("第 {0} 行请先完成采购入库和对账，再从入库单生成采购发票。").format(row.idx))
		receipt = receipts.get(row.purchase_receipt)
		source = details.get(row.pr_detail)
		if not receipt or receipt.docstatus != 1 or receipt.is_return or not source or (
			source.parent != row.purchase_receipt or source.item_code != row.item_code
			or source.purchase_order != row.get("purchase_order")
			or source.purchase_order_item != row.get("po_detail")
			or (receipt.company, receipt.supplier, receipt.currency) != (doc.company, doc.supplier, doc.currency)
		):
			frappe.throw(_("第 {0} 行采购入库来源不匹配或尚未提交。").format(row.idx))
		if confirmations is None:
			if not reconciliation_available():
				frappe.throw(_("Purchase reconciliation must be installed and confirmed before submitting an order-backed invoice."))
			confirmations = defaultdict(set)
			keys = tuple(sorted({(item.pr_detail, item.purchase_receipt) for item in rows
				if item.get("pr_detail") and item.get("purchase_receipt")}))
			for detail, receipt_name, reconciliation in frappe.db.sql("""select i.source_detail, i.source_name, f.name
				from `tabPurchase Follow Up` f join `tabPurchase Follow Up Item` i on i.parent=f.name
				where i.source_type='Purchase Receipt' and (i.source_detail, i.source_name) in %s
				and f.docstatus=1 and f.status in ('待财务处理','财务处理中','部分付款','已结清')
				and f.company=%s and f.supplier=%s and f.currency=%s for update
			""", (keys, doc.company, doc.supplier, doc.currency)):
				confirmations[(detail, receipt_name)].add(reconciliation)
		confirmed = confirmations.get((row.pr_detail, row.purchase_receipt))
		if not confirmed or (doc.get("custom_purchase_follow_up") and doc.custom_purchase_follow_up not in confirmed):
			frappe.throw(_("第 {0} 行采购入库明细尚未完成对账确认，不能提交采购发票。").format(row.idx))


def backfill_purchase_order_flow_status(after=""):
	orders = frappe.get_all("Purchase Order", filters={"docstatus": 1, "name": [">", after]},
		pluck="name", order_by="name", limit=100)
	for name in orders:
		_recalculate(name)
	if len(orders) == 100:
		frappe.enqueue(backfill_purchase_order_flow_status, after=orders[-1], queue="long", enqueue_after_commit=True)


def prevent_cancel_reconciled_receipt(doc, method=None):
	if not reconciliation_available():
		return
	if frappe.db.sql("""select f.name from `tabPurchase Follow Up` f
		join `tabPurchase Follow Up Item` i on i.parent=f.name
		where i.source_type='Purchase Receipt' and i.source_name=%s and f.docstatus=1 limit 1
	""", doc.name):
		frappe.throw(_("采购入库单已确认对账，请先取消关联发票和对账单，再取消入库单。"))


def prevent_cancel_invoiced_reconciliation(doc, method=None):
	if frappe.db.sql("""select pi.name from `tabPurchase Invoice` pi
		join `tabPurchase Invoice Item` pii on pii.parent=pi.name
		join `tabPurchase Follow Up Item` fi on fi.source_detail=pii.pr_detail
		where fi.parent=%s and fi.source_type='Purchase Receipt' and pi.docstatus=1 limit 1
	""", doc.name):
		frappe.throw(_("对账明细已生成有效采购发票，请先取消发票，再取消对账单。"))
