"""Prepare receiving, inspection and release drafts after confirmed events."""

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.desk.form import assign_to
from frappe.permissions import get_allowed_docs_for_doctype, get_user_permissions
from frappe.query_builder.functions import Coalesce
from frappe.realtime import get_site_room
from frappe.utils import cint, flt
from pypika import Criterion
from pypika.terms import ExistsCriterion

from client_akivision.utils import access_policy, automatic_delivery, fulfilment_queue, quality_release as quality, supply_setup
from client_akivision.utils.auto_draft_origin import register_generated_draft
from client_akivision.utils.auto_draft_rules import DRAFT_REVISION
from client_akivision.utils.submit_retry import retry_job


AUTO_RECEIVING = "custom_aki_auto_purchase_receiving"
DIRECT_RECEIPT = "custom_aki_direct_purchase_receipt"
AUTO_PRODUCTION_QUALITY = "custom_aki_auto_production_quality"
GENERATED = "custom_aki_purchase_receiving_draft"
ISSUE = "custom_aki_purchase_receiving_issue"
PENDING_QTY = "custom_aki_pending_receipt_qty"
ORDERED_QTY = "custom_aki_ordered_qty"
_LOCKED_ORDER = object()
ORDER = "Purchase Order"
NOTICE = "Purchase Receiving Notice"
RECEIPT = "Purchase Receipt"
INSPECTION = "Quality Inspection"
TRANSFER = "Stock Entry"
PURCHASE_STAGES = {
	ORDER: (RECEIPT, "custom_purchase_order"),
	NOTICE: (RECEIPT, "custom_receiving_notice"),
	RECEIPT: (INSPECTION, "reference_name"),
	INSPECTION: (TRANSFER, "custom_quality_inspection"),
}
STAGES = {**PURCHASE_STAGES, TRANSFER: (INSPECTION, "reference_name")}
# Historical receipts use their notice as the source. Direct receipts require a
# separate permission and balance check against the order in filter_active_unread_drafts.
DRAFT_SOURCES = {target: (source, field) for source, (target, field) in PURCHASE_STAGES.items() if source != ORDER}
SERVICE_PERMISSIONS = (
	(ORDER, "read"), (RECEIPT, "read"), (RECEIPT, "create"), (RECEIPT, "write"),
	(INSPECTION, "read"), (INSPECTION, "create"), (TRANSFER, "create"),
	("Warehouse", "read"),
)
PRODUCTION_SERVICE_PERMISSIONS = (
	("Work Order", "read"), (TRANSFER, "read"), (TRANSFER, "create"),
	(INSPECTION, "read"), (INSPECTION, "create"), ("Warehouse", "read"),
)


def ensure_schema():
	fields = {
		"Company": [
			{
				"fieldname": AUTO_RECEIVING, "fieldtype": "Check", "default": "0",
				"label": "Automatically Prepare Purchase Receiving Drafts",
				"insert_after": "custom_aki_quality_hold",
			},
			{
				"fieldname": DIRECT_RECEIPT, "fieldtype": "Check", "default": "0",
				"label": "Prepare Purchase Receipts Directly from Purchase Orders",
				"insert_after": AUTO_RECEIVING, "hidden": 1, "read_only": 1,
			},
			{
				"fieldname": AUTO_PRODUCTION_QUALITY, "fieldtype": "Check", "default": "0",
				"label": "Automatically Prepare Finished Goods Inspection and Release Drafts",
				"insert_after": DIRECT_RECEIPT,
			},
		],
		ORDER: [{
			"fieldname": DIRECT_RECEIPT, "fieldtype": "Check", "default": "0",
			"label": "Receive Directly Against Purchase Order", "hidden": 1, "read_only": 1, "no_copy": 1,
		}],
		"Purchase Receipt Item": [
			{
				"fieldname": field, "label": label, "fieldtype": "Float", "insert_after": after,
				"read_only": 1, "no_copy": 1, "columns": 1, "print_hide": 1,
				"depends_on": "eval:parent.custom_aki_purchase_receiving_draft && !parent.custom_receiving_notice && !parent.is_return",
			}
			for field, label, after in (
				(ORDERED_QTY, "Ordered Quantity", "item_code"),
				(PENDING_QTY, "Pending Receipt Quantity", ORDERED_QTY),
			)
		],
		"Purchase Receiving Notice Item": [{
			"fieldname": PENDING_QTY, "fieldtype": "Float", "read_only": 1,
			"label": "Pending Receipt Quantity", "insert_after": "ordered_qty", "in_list_view": 1,
		}],
	}
	for doctype in STAGES:
		fields.setdefault(doctype, []).append({
			"fieldname": ISSUE, "fieldtype": "Small Text", "hidden": 1, "read_only": 1,
			"no_copy": 1, "label": "Purchase Receiving Draft Issue",
		})
	for doctype in (*DRAFT_SOURCES, NOTICE):
		fields.setdefault(doctype, []).append({
			"fieldname": GENERATED, "fieldtype": "Check", "default": "0",
			"hidden": 1, "read_only": 1, "no_copy": 1, "label": "Generated Purchase Receiving Draft",
		})
	create_custom_fields(fields, update=True)
	# Unconfirmed drafts keep these fields empty. validate_confirmation and the
	# notice controller enforce the original requirements at confirmation.
	make_property_setter(INSPECTION, "inspected_by", "reqd", 0, "Check")
	make_property_setter(NOTICE, "posting_date", "reqd", 0, "Check")
	ensure_indexes()


def ensure_indexes():
	for doctype, fields, index in (
		(RECEIPT, ["custom_purchase_order", "docstatus"], "aki_receipt_order_status"),
		(RECEIPT, ["custom_receiving_notice", "docstatus"], "aki_receipt_notice_status"),
		(INSPECTION, ["reference_type", "reference_name", "docstatus", "custom_aki_source_row"], "aki_inspection_source_row"),
		(TRANSFER, ["custom_quality_inspection", "docstatus"], "aki_release_inspection_status"),
	):
		# Some source fields arrive through the existing migration hooks on a new site.
		if all(frappe.db.has_column(doctype, field) for field in fields):
			frappe.db.add_index(doctype, fields, index)


def schema_ready():
	fields = [(dt, ISSUE) for dt in PURCHASE_STAGES]
	fields.extend((dt, field) for dt in DRAFT_SOURCES for field in (GENERATED, DRAFT_REVISION))
	fields.extend([("Company", AUTO_RECEIVING), (NOTICE, GENERATED), ("Purchase Receiving Notice Item", PENDING_QTY)])
	return _fields_ready(fields) and not (
		frappe.get_meta(INSPECTION).get_field("inspected_by").reqd
		or frappe.get_meta(NOTICE).get_field("posting_date").reqd
	)


def direct_schema_ready():
	return _fields_ready([
		(ORDER, DIRECT_RECEIPT), (RECEIPT, "custom_purchase_order"),
		("Purchase Receipt Item", ORDERED_QTY), ("Purchase Receipt Item", PENDING_QTY),
	])


def production_schema_ready():
	return _fields_ready([
		("Company", AUTO_PRODUCTION_QUALITY), ("Work Order", supply_setup.SUPPLY_DEMAND_FIELD),
		*((dt, field) for dt in (INSPECTION, TRANSFER) for field in (ISSUE, GENERATED, DRAFT_REVISION)),
	]) and not frappe.get_meta(INSPECTION).get_field("inspected_by").reqd


def _fields_ready(fields):
	return all(
		frappe.get_meta(dt).has_field(field) and frappe.db.has_column(dt, field)
		for dt, field in fields
	)


def enabled(company):
	return _enabled(company, AUTO_RECEIVING)


def production_enabled(company):
	return _enabled(company, AUTO_PRODUCTION_QUALITY)


def _enabled(company, field):
	return bool(company and frappe.get_meta("Company").has_field(field)
		and frappe.db.has_column("Company", field) and frappe.db.get_value("Company", company, field))


def _service_issue(user, company, *, production=False):
	required = PRODUCTION_SERVICE_PERMISSIONS if production else SERVICE_PERMISSIONS
	if not automatic_delivery.is_active_service_user(user) or not all(
		frappe.has_permission(doctype, action, user=user) for doctype, action in required
	):
		if production:
			return _("The fulfilment service user needs permission to prepare finished goods quality drafts.")
		return _("The fulfilment service user needs permission to read purchase orders, create and update receipts, and prepare inspections and releases.")
	if not production and not _warehouse_role(user):
		return _("The fulfilment service user needs a warehouse role and permission to update purchase receipts.")
	# The company switch covers orders from all buyers, including suppliers
	# that are outside an individual buyer's responsibility scope.
	if access_policy.enabled() and not access_policy.is_admin(user):
		if production:
			return _("The fulfilment service user needs company-wide production access under AKI responsibility rules.")
		return _("The fulfilment service user needs company-wide procurement access under AKI responsibility rules.")
	if company and user != "Administrator":
		company_rules = get_user_permissions(user).get("Company", [])
		for doctype, _action in required:
			allowed = get_allowed_docs_for_doctype(company_rules, doctype)
			if allowed and company.name not in allowed:
				return _("The fulfilment service user's Company permissions exclude this company.")
		for field in ("custom_aki_quarantine_warehouse", "custom_aki_rejected_warehouse"):
			if (warehouse := company.get(field)) and not frappe.has_permission("Warehouse", "read", doc=warehouse, user=user):
				return _("The fulfilment service user cannot access the configured quarantine or rejected warehouse.")
	return None


def service_ready(user, company=None, *, production=False):
	return not _service_issue(user, company, production=production)


def _pending_purchase_receiving(company, *, automatic_only):
	"""The PO can be fully received while its stock still awaits inspection or release."""
	from client_akivision.utils.supply_stock import pending_quarantine_qty

	if not frappe.db.has_column(RECEIPT, GENERATED):
		return False
	# Cancelled or closed orders can retain unposted drafts. Only a live order
	# needs those drafts, whereas posted stock still needs release after closure.
	if frappe.db.sql(
		f"""SELECT n.name FROM `tabPurchase Receiving Notice` n
		JOIN `tabPurchase Order` po ON po.name = n.purchase_order AND po.company = n.company
		WHERE n.company = %s AND po.docstatus = 1 AND po.status NOT IN ('Closed','Cancelled')
			AND ((n.docstatus = 0 AND n.{GENERATED} = 1) OR (n.docstatus = 1 AND n.status != 'Received'))
			{"AND n." + GENERATED + " = 1" if automatic_only else ""} LIMIT 1""",
		(company,),
	):
		return True
	balance = pending_quarantine_qty(RECEIPT, "r.stock_qty", include_rejected=True)
	return bool(frappe.db.sql(
		f"""SELECT p.name FROM `tabPurchase Receipt` p
		JOIN `tabPurchase Receipt Item` r ON r.parent = p.name
		JOIN `tabWarehouse` w ON w.name = r.warehouse AND w.company = p.company
		JOIN `tabItem` i ON i.name = r.item_code AND i.is_stock_item = 1
		WHERE p.company = %s AND p.docstatus < 2 AND p.is_return = 0
			AND p.custom_aki_quarantine_receipt = 1 AND w.custom_aki_stock_state = 'Quarantine'
			{"AND p." + GENERATED + " = 1" if automatic_only else ""}
			AND ((p.docstatus = 0 AND EXISTS (
				SELECT 1 FROM `tabPurchase Order` po
				WHERE po.name = r.purchase_order AND po.company = p.company AND po.docstatus = 1
					AND po.status NOT IN ('Closed','Cancelled') AND po.per_received < 100
			)) OR (p.docstatus = 1 AND {balance} > %s)) LIMIT 1""",
		(company, quality.EPSILON),
	))


def validate_company(doc, method=None):
	_validate_switch(doc, AUTO_RECEIVING)
	_validate_switch(doc, AUTO_PRODUCTION_QUALITY)
	previous = doc.get_doc_before_save()
	# The retired Company flag is retained only for compatibility. Submitted orders
	# keep their own route and still require quarantine when automation is turned off.
	if cint(doc.get(AUTO_RECEIVING)):
		return
	dependencies = ("custom_aki_quality_hold", "custom_aki_fulfilment_user",
		"custom_aki_quarantine_warehouse", "custom_aki_rejected_warehouse")
	if not previous or not any(doc.get(key) != previous.get(key) for key in dependencies):
		return
	keep_running = frappe.db.has_column(ORDER, DIRECT_RECEIPT) and frappe.db.exists(ORDER, {
		"company": doc.name, "docstatus": 1, DIRECT_RECEIPT: 1, "per_received": ["<", 100],
		"status": ["not in", ("Closed", "Cancelled")],
	})
	if not cint(doc.get("custom_aki_quality_hold")):
		if keep_running:
			frappe.throw(_("Keep quarantine enabled until outstanding direct orders have been received."))
		if previous.get("custom_aki_quality_hold") and _pending_purchase_receiving(doc.name, automatic_only=False):
			frappe.throw(_("Keep quarantine enabled until pending receipts, inspections and stock releases are complete."))
	elif keep_running or _pending_purchase_receiving(doc.name, automatic_only=True):
		if issue := _service_issue(doc.custom_aki_fulfilment_user, doc):
			frappe.throw(issue)


def _validate_switch(doc, field):
	previous = doc.get_doc_before_save()
	is_enabled = bool(cint(doc.get(field)))
	if is_enabled != bool(cint(previous and previous.get(field))):
		frappe.only_for("System Manager")
	if not is_enabled:
		return
	production = field == AUTO_PRODUCTION_QUALITY
	if production:
		if not production_schema_ready():
			frappe.throw(_("Finished goods quality automation is awaiting site synchronization."))
		if not doc.get("custom_aki_quality_hold"):
			frappe.throw(_("Enable quarantine receiving before preparing finished goods quality drafts."))
	else:
		if not schema_ready() or not direct_schema_ready():
			frappe.throw(_("Purchase receiving automation is awaiting site synchronization."))
		if not doc.get("custom_aki_quality_hold"):
			frappe.throw(_("Enable quarantine receiving before preparing purchase receiving drafts automatically."))
	if not (doc.custom_aki_quarantine_warehouse and doc.custom_aki_rejected_warehouse):
		if production:
			frappe.throw(_("Configure the quarantine and rejected warehouses for finished goods quality."))
		frappe.throw(_("Configure the quarantine and rejected warehouses for purchase receiving."))
	quality.warehouse_allowed(doc.custom_aki_quarantine_warehouse, doc.name, "Quarantine")
	quality.warehouse_allowed(doc.custom_aki_rejected_warehouse, doc.name, "Rejected")
	if issue := _service_issue(doc.custom_aki_fulfilment_user, doc, production=production):
		frappe.throw(issue)


def _is_purchase_inspection(doc):
	return bool(
		doc.reference_type == RECEIPT and doc.reference_name and doc.get("custom_aki_source_row")
		and frappe.db.get_value("Purchase Receipt Item", {
			"name": doc.custom_aki_source_row, "parent": doc.reference_name, "parenttype": RECEIPT,
		}, "purchase_order")
	)


def _production_work_order(receipt):
	if (
		receipt.get("purpose") != "Manufacture" or not receipt.get("work_order")
		or not receipt.get("custom_aki_quarantine_receipt") or receipt.get("docstatus") != 1
		or not frappe.db.has_column("Work Order", supply_setup.SUPPLY_DEMAND_FIELD)
	):
		return None
	return frappe.db.get_value("Work Order", {
		"name": receipt.work_order, "company": receipt.company, "docstatus": 1,
		supply_setup.SUPPLY_DEMAND_FIELD: ["is", "set"],
	}, ("name", "production_item", "fg_warehouse"), as_dict=True)


def _inspection_source(doc):
	if _is_purchase_inspection(doc):
		return RECEIPT
	if doc.reference_type != TRANSFER or not doc.reference_name or not doc.get("custom_aki_source_row"):
		return None
	receipt = frappe.db.get_value(TRANSFER, doc.reference_name, (
		"company", "purpose", "work_order", "docstatus", "custom_aki_quarantine_receipt",
	), as_dict=True)
	if not receipt or receipt.company != doc.company or not (work := _production_work_order(receipt)):
		return None
	if frappe.db.exists("Stock Entry Detail", {
		"name": doc.custom_aki_source_row, "parent": doc.reference_name, "parenttype": TRANSFER,
		"is_finished_item": 1, "item_code": work.production_item,
	}):
		return TRANSFER


def _release_inspection(doc):
	if doc.get("purpose") != "Material Transfer" or not doc.get("custom_quality_inspection"):
		return None
	if locked := quality.locked_release_source(doc):
		return locked[0]
	inspection = frappe.db.get_value(INSPECTION, doc.custom_quality_inspection, (
		"name", "company", "reference_type", "reference_name", "custom_aki_source_row",
	), as_dict=True)
	return inspection if inspection and _inspection_source(inspection) else None


def _order_rows_by_stock_type(order):
	candidates = [row for row in order.items if not row.get("delivered_by_supplier") and flt(row.qty) > 0]
	codes = {r.item_code for r in candidates if r.item_code}
	rows = {0: {}, 1: {}}
	if not codes:
		return rows
	stock_types = dict(frappe.db.get_values(
		"Item", {"name": ["in", sorted(codes)]}, ["name", "is_stock_item"], order_by=None,
	))
	for row in candidates:
		if (stock_type := stock_types.get(row.item_code)) in rows:
			rows[stock_type][row.name] = row
	return rows


def stock_order_rows(order):
	return _order_rows_by_stock_type(order)[1]


def set_receiving_route(doc, method=None):
	"""Pin the workflow on first submission, including when a copied order is submitted."""
	if doc.docstatus == 0:
		if doc.meta.has_field(DIRECT_RECEIPT):
			doc.set(DIRECT_RECEIPT, 0)
		return
	previous = doc.get_doc_before_save()
	if doc.docstatus != 1 or (previous and previous.docstatus == 1):
		return
	direct = _should_receive_directly(doc)
	if doc.meta.has_field(DIRECT_RECEIPT):
		doc.set(DIRECT_RECEIPT, int(direct))


def _should_receive_directly(order):
	if order.get("is_subcontracted") or not enabled(order.company) or not stock_order_rows(order):
		return False
	if not direct_schema_ready() or not schema_ready():
		frappe.throw(_("Purchase receiving automation is awaiting site synchronization."))
	if not quality.enabled(order.company):
		frappe.throw(_("Enable quarantine receiving before preparing purchase receiving drafts automatically."))
	return True


def direct_order(doc):
	return doc.doctype == ORDER and bool(cint(doc.get(DIRECT_RECEIPT)))


def adopt_pending_order(name, company):
	"""Explicit one-order cutover. The caller owns the transaction. Never run during migration."""
	frappe.only_for("System Manager")
	order = _lock_source(ORDER, name)
	order.check_permission("read")
	order.check_permission("write")
	if order.company != company or not _open_order(order):
		frappe.throw(_("This purchase order is no longer available for direct receiving."))
	if direct_order(order):
		return False
	if (not _should_receive_directly(order) or flt(order.per_received)
		or any(flt(row.received_qty) for row in order.items)):
		frappe.throw(_("Only unreceived stock orders can switch to direct receiving."))
	# Include cancelled documents and drafts, even for receipts covering multiple orders.
	for doctype, filters in (
		(NOTICE, {"purchase_order": name}),
		(RECEIPT, {"custom_purchase_order": name}),
		("Purchase Receipt Item", {"purchase_order": name}),
		(INSPECTION, {"custom_purchase_order": name}),
		(INSPECTION, {"reference_type": ORDER, "reference_name": name}),
	):
		if frappe.db.get_value(doctype, filters, "name", for_update=True):
			frappe.throw(_("This order already has receiving or inspection records. Keep its original workflow."))
	frappe.db.savepoint("aki_adopt_order")
	try:
		frappe.db.set_value(ORDER, name, {DIRECT_RECEIPT: 1, ISSUE: ""})
		order.set(DIRECT_RECEIPT, 1)
		_prepare_as_service(order)
		if len(_draft_names(order, lock=True)) != 1:
			frappe.throw(_("Review the existing drafts linked to this document."))
		return True
	except Exception:
		frappe.db.rollback(save_point="aki_adopt_order")
		raise


def pinned_order(name):
	return bool(name and frappe.db.has_column(ORDER, DIRECT_RECEIPT)
		and frappe.db.get_value(ORDER, name, DIRECT_RECEIPT))


def _pinned_receipt(name, company):
	return bool(name and frappe.db.has_column(RECEIPT, GENERATED) and frappe.db.exists(RECEIPT, {
		"name": name, "company": company, "docstatus": 1, "is_return": 0, GENERATED: 1,
		"custom_purchase_order": ["is", "set"],
	}))


def _pinned_source(doc):
	"""Keep already generated receiving chains operational when the default changes."""
	if direct_order(doc):
		return True
	if doc.doctype == NOTICE:
		return doc.get(GENERATED) or frappe.db.exists(RECEIPT, {
			"custom_receiving_notice": doc.name, "company": doc.company, "is_return": 0,
			"docstatus": ["<", 2], GENERATED: 1,
		})
	if doc.doctype == RECEIPT:
		return doc.get(GENERATED) and not doc.is_return
	return doc.doctype == INSPECTION and doc.reference_type == RECEIPT and _pinned_receipt(
		doc.reference_name, doc.company
	)


def _open_order(order):
	return order.docstatus == 1 and order.status not in ("Closed", "On Hold", "Cancelled")


def pending_services(order):
	if not direct_order(order) or not _open_order(order):
		return {}
	return {key: row for key, row in _order_rows_by_stock_type(order)[0].items()
		if flt(row.qty) > flt(row.received_qty)}


def direct_order_form_status(order):
	"""Evaluate both receipt actions from the same item classification on form load."""
	if not _open_order(order) or not frappe.has_permission(RECEIPT, "create"):
		return bool(_applies(order)), False
	rows = _order_rows_by_stock_type(order)
	pending = any(flt(row.qty) > flt(row.received_qty) for row in rows[0].values())
	return bool(_applies(order, order_rows=rows[1])), pending


@frappe.whitelist(methods=["POST"])
def make_service_receipt(source_name: str):
	"""Map just the non-stock lines. Stock is reserved for the warehouse's automatic draft."""
	from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt_from_order

	frappe.has_permission(RECEIPT, "create", throw=True)
	order = _read_source(ORDER, source_name)
	services = pending_services(order)
	if not services:
		frappe.throw(_("This order has no outstanding service items."))
	doc = make_purchase_receipt_from_order(order, args={"filtered_children": list(services)})
	if not doc.items:
		frappe.throw(_("This order has no outstanding service items."))
	doc.custom_purchase_order = order.name
	doc.set_onload("aki_service_receipt", True)
	doc.apply_fieldlevel_read_permissions()
	return doc


def _origin(doc):
	if doc.doctype == NOTICE and doc.get("purchase_order"):
		return "Purchase Order", doc.purchase_order, None
	if doc.doctype == RECEIPT and doc.get("custom_receiving_notice") and not doc.is_return:
		return NOTICE, doc.custom_receiving_notice, None
	if doc.doctype == RECEIPT and doc.get(GENERATED) and not doc.is_return:
		orders = {row.purchase_order for row in doc.items}
		if len(orders) == 1 and None not in orders:
			return ORDER, orders.pop(), None
	if doc.doctype == INSPECTION and (source := _inspection_source(doc)):
		return source, doc.reference_name, doc.custom_aki_source_row
	if doc.doctype == TRANSFER and (inspection := _release_inspection(doc)):
		return INSPECTION, inspection.name, None
	return None


def _production_source(doc):
	return doc.doctype == TRANSFER or (doc.doctype == INSPECTION and doc.reference_type == TRANSFER)


def _origin_key(doc):
	if doc.doctype == INSPECTION:
		return doc.reference_type, doc.reference_name, doc.get("custom_aki_source_row")
	if doc.doctype == TRANSFER:
		return doc.purpose, doc.get("custom_quality_inspection")
	return _origin(doc)


def _applies(doc, *, order_rows=None):
	if doc.docstatus != 1:
		return False
	if _production_source(doc):
		if doc.doctype == TRANSFER and (doc.purpose != "Manufacture" or not doc.work_order):
			return False
		if not production_enabled(doc.company) or not production_schema_ready():
			return False
		return bool(_production_work_order(doc) if doc.doctype == TRANSFER else _inspection_source(doc))
	if not (enabled(doc.get("company")) or _pinned_source(doc)) or not schema_ready():
		return False
	if doc.doctype == ORDER:
		if not direct_order(doc) or not _open_order(doc):
			return False
		rows = stock_order_rows(doc) if order_rows is None else order_rows
		return any(flt(r.qty) > flt(r.received_qty) for r in rows.values())
	if doc.doctype == RECEIPT:
		return doc.get("custom_aki_quarantine_receipt") and not doc.is_return and any(
			row.purchase_order for row in doc.items
		)
	if doc.doctype == INSPECTION:
		return bool(_origin(doc))
	return doc.doctype == NOTICE


def _draft_names(source, row=None, *, lock=False):
	target, filters = _draft_filters(source, row)
	return frappe.db.get_values(
		target, filters, "name", pluck=True, for_update=lock, order_by="creation asc, name asc"
	)


def _draft_filters(source, row=None):
	target, field = STAGES[source.doctype]
	filters = {field: source.name, "docstatus": 0}
	if target == INSPECTION:
		filters["reference_type"] = source.doctype
		if row:
			filters["custom_aki_source_row"] = row
		else:
			filters["custom_aki_source_row"] = ["is", "set"]
	if target == RECEIPT:
		filters["is_return"] = 0
		if direct_order(source):
			filters.update({GENERATED: 1, "custom_receiving_notice": ["is", "not set"]})
	if target == TRANSFER:
		filters["purpose"] = "Material Transfer"
	return target, filters


def lock_purchase_orders(orders):
	for name in sorted({name for name in orders if name}):
		frappe.db.get_value("Purchase Order", name, "name", for_update=True)


def _receipt_orders(name):
	return frappe.db.get_values("Purchase Receipt Item", {
		"parent": name, "parenttype": RECEIPT,
	}, "purchase_order", pluck=True)


def lock_before_document_save(doc):
	"""Take locks before Frappe locks the previous version of a document."""
	if doc.doctype == TRANSFER and (inspection := _release_inspection(doc)):
		if not quality.locked_release_source(doc) and (doc.get(GENERATED) or _enabled_inspection(inspection)):
			_lock_source(INSPECTION, inspection.name)
		return
	if doc.doctype == NOTICE:
		previous = frappe.db.get_value(NOTICE, doc.name, "purchase_order") if not doc.is_new() else None
		lock_purchase_orders((doc.purchase_order, previous))
	elif doc.doctype == RECEIPT:
		if _locked_receipt_order(doc):
			return
		previous = _receipt_orders(doc.name) if not doc.is_new() else []
		lock_purchase_orders([*(row.purchase_order for row in doc.items), *previous])
	elif doc.doctype == INSPECTION and not quality.locked_inspection_source(doc) and (source := _inspection_source(doc)) and (
		doc.get(GENERATED) or _enabled_inspection(doc)
	):
		_lock_inspection_receipt(source, doc.reference_name)


def _enabled_inspection(inspection):
	if inspection.reference_type == TRANSFER:
		return production_enabled(inspection.company)
	return enabled(inspection.company) or _pinned_receipt(inspection.reference_name, inspection.company)


def _lock_inspection_receipt(doctype, name):
	if doctype == TRANSFER:
		_lock_production_company(name)
	frappe.db.get_value(doctype, name, "name", for_update=True)


def _lock_production_company(name):
	from client_akivision.utils.supply_stock import lock_company

	company = frappe.db.get_value(TRANSFER, name, "company")
	if supply_setup.enabled(company):
		# First-time inspections for separate entries can lock the same empty index range.
		lock_company(company)


def _lock_source(doctype, name):
	if doctype == NOTICE:
		lock_purchase_orders((frappe.db.get_value(NOTICE, name, "purchase_order"),))
	elif doctype == RECEIPT:
		lock_purchase_orders(_receipt_orders(name))
	elif doctype == TRANSFER:
		_lock_production_company(name)
	if doctype == INSPECTION:
		# The stock validator locks the receipt before the inspection.
		reference_type, receipt = frappe.db.get_value(
			INSPECTION, name, ("reference_type", "reference_name")
		) or (None, None)
		if reference_type in (RECEIPT, TRANSFER) and receipt:
			_lock_inspection_receipt(reference_type, receipt)
	return frappe.get_doc(doctype, name, for_update=True)


def _reuse_draft(source):
	# A manual notice can also have an existing receipt. It does not opt the
	# company into background generation when automation is disabled.
	return (source.doctype == NOTICE and source.docstatus == 1 and quality.enabled(source.company)) or _applies(source)


def existing_draft(source, row=None):
	"""Reopen the existing draft after checking the source under its lock."""
	if not _reuse_draft(source):
		return None
	source = _lock_source(source.doctype, source.name)
	if not _reuse_draft(source):
		return None
	names = _draft_names(source, row, lock=True)
	if not names:
		return None
	target = STAGES[source.doctype][0]
	if len(names) > 1:
		frappe.throw(_("Review the existing drafts linked to this document."))
	doc = frappe.get_doc(target, names[0])
	doc.check_permission("read")
	return doc


def validate_confirmation(doc, method=None):
	is_generated = False
	if doc.meta.has_field(GENERATED):
		previous = doc.get_doc_before_save()
		is_generated = bool(cint(previous and previous.get(GENERATED))) or (
			doc.is_new() and doc.docstatus == 0 and bool(doc.flags.aki_purchase_receiving_draft)
		)
		doc.set(GENERATED, int(is_generated))
		if is_generated and doc.is_new() and doc.doctype == INSPECTION:
			doc.inspected_by = None
		if is_generated and previous and _origin_key(previous) != _origin_key(doc):
			frappe.throw(_("The source of an automatically prepared draft cannot be changed."))

	if doc.doctype == INSPECTION and (not is_generated or doc.docstatus == 1) and not doc.inspected_by:
		frappe.throw(_("Enter the actual inspector before submitting the inspection."))
	if doc.doctype == RECEIPT:
		# Never carry pricing state from a previous save or a mapped return.
		doc.flags.pop("aki_receipt_prices_applied", None)
		if not doc.is_return and not doc.get("custom_receiving_notice"):
			_validate_direct_receipt(doc, is_generated)
	if is_generated and doc.doctype == TRANSFER and doc.docstatus == 1:
		for row in doc.items:
			item = frappe.get_cached_doc("Item", row.item_code)
			if not row.serial_and_batch_bundle and (
				(item.has_serial_no and not row.serial_no) or (item.has_batch_no and not row.batch_no)
			):
				frappe.throw(_("Select the serial numbers and batches from the inspected receipt before submitting."))
	if not doc.is_new() or doc.docstatus != 0:
		return
	if doc.doctype == RECEIPT:
		validate_receipt_batch(doc)
	if origin := _origin(doc):
		source_type, name, row = origin
		locked = quality.locked_release_source(doc) if source_type == INSPECTION else None
		source = locked[0] if locked else _lock_source(source_type, name)
		if _reuse_draft(source) and _draft_names(source, row, lock=True):
			frappe.throw(_("A draft already exists for this step. Open the draft from the source document."))


def noticed_order_items(orders):
	if not orders:
		return set()
	return set(frappe.db.sql(
		"""SELECT item.purchase_order_item
		FROM `tabPurchase Receiving Notice Item` item
		JOIN `tabPurchase Receiving Notice` notice ON notice.name = item.parent
		WHERE notice.purchase_order IN %s AND notice.docstatus = 1 AND notice.status != 'Received' FOR UPDATE""",
		(tuple(orders),), pluck=True,
	))


def require_notice_route(order):
	if direct_order(order):
		frappe.throw(_("This order uses direct receiving. Open the receipt from the purchase order."))


def _warehouse_role(user=None):
	return bool(access_policy.roles(user) & {"Stock User", "Stock Manager"})


def receipt_permission(doc, ptype=None, user=None, debug=False):
	"""Keep ordinary purchase users in tracking mode even when their native role can submit receipts."""
	if (ptype in {"write", "submit", "delete", "cancel", "amend"} and not doc.is_new() and doc.get(GENERATED)
		and not doc.get("is_return") and not doc.get("custom_receiving_notice")):
		if not _warehouse_role(user):
			return False
		if ptype in {"write", "submit"} and doc.docstatus != 2:
			return bool(doc.get("custom_purchase_order") and frappe.has_permission(
				ORDER, "read", doc=doc.custom_purchase_order, user=user
			))
	return True


def receipt_address_issue(doc):
	"""BuyingController renders the supplier address again as the confirming user."""
	if (doc.get(GENERATED) and not doc.is_return and not doc.get("custom_receiving_notice")
		and doc.supplier_address and not frappe.has_permission("Address", "read", doc=doc.supplier_address)):
		return _("You need read access to the supplier address to confirm this receipt. Ask an administrator to check your permissions.")


def use_locked_receipt_order(doc, order):
	"""Keep the worker's current purchase order available during its draft insert."""
	doc.flags.aki_locked_receipt_order = (_LOCKED_ORDER, order, frappe.session.user)


def _locked_receipt_order(doc):
	locked = doc.flags.get("aki_locked_receipt_order")
	if (
		doc.is_new() and doc.docstatus == 0 and isinstance(locked, tuple) and len(locked) == 3
		and locked[0] is _LOCKED_ORDER
		and locked[2] == frappe.session.user and doc.items
		and all(row.purchase_order == locked[1].name for row in doc.items)
	):
		return locked[1]


def _validate_direct_receipt(doc, generated):
	"""Recheck item identity, quantity and commercial terms under the source order lock."""
	orders = {r.purchase_order for r in doc.items if r.purchase_order}
	if not orders or not frappe.get_meta(ORDER).has_field(DIRECT_RECEIPT):
		return
	if not generated and not frappe.db.get_value(
		ORDER, {"name": ["in", sorted(orders)], DIRECT_RECEIPT: 1}, "name", for_update=True
	):
		return
	if len(orders) != 1:
		frappe.throw(_("The source of an automatically prepared draft cannot be changed."))
	if generated and not doc.is_new() and not _warehouse_role():
		frappe.throw(_("Only warehouse staff can confirm direct receipts."), frappe.PermissionError)
	order = _locked_receipt_order(doc) or _lock_source(ORDER, next(iter(orders)))
	order.check_permission("read")
	if not direct_order(order) or order.company != doc.company or order.supplier != doc.supplier:
		frappe.throw(_("Receipt items must belong to an accessible purchase order."))
	if not _open_order(order) or not quality.enabled(order.company):
		frappe.throw(_("This purchase order is no longer available for direct receiving."))
	if generated and not doc.is_new() and (issue := receipt_address_issue(doc)):
		frappe.throw(issue, frappe.PermissionError)
	sources = stock_order_rows(order) if generated else pending_services(order)
	seen = set()
	for row in doc.items:
		source = sources.get(row.purchase_order_item)
		if not generated and not source:
			frappe.throw(_("This order uses direct receiving. Open the receipt from the purchase order."))
		if (not source or row.purchase_order != order.name or row.item_code != source.item_code
			or source.name in seen or row.uom != source.uom
			or flt(row.conversion_factor) != flt(source.conversion_factor)):
			frappe.throw(_("Check the source order line, item and unit on row {0}.").format(row.idx))
		seen.add(source.name)
		remaining = flt(source.qty) - flt(source.received_qty)
		if flt(row.qty) <= 0 or flt(row.qty) - remaining > quality.EPSILON:
			frappe.throw(_("Actual quantity on row {0} must be positive and cannot exceed {1}.").format(
				row.idx, max(remaining, 0)
			))
		if generated:
			row.set(ORDERED_QTY, source.qty)
			row.set(PENDING_QTY, remaining)
		row.received_qty = row.qty
	doc.custom_purchase_order = order.name
	access_policy.apply_receipt_prices(doc, order)
	doc.flags.aki_receipt_prices_applied = True


def _active_notice_filters(order_name):
	return {"purchase_order": order_name, "docstatus": 1, "status": ["!=", "Received"]}


def use_receipt_flow(order_name, company):
	"""Keep the native mapper for manual orders without an outstanding notice."""
	return (enabled(company) or pinned_order(order_name) or (
		quality.enabled(company) and bool(frappe.db.exists(NOTICE, _active_notice_filters(order_name)))
	))


def open_notice_for_order(order):
	"""Resolve the order's receipt button to its active arrival, if unique."""
	lock_purchase_orders((order.name,))
	notices = frappe.db.get_values(NOTICE, _active_notice_filters(order.name),
		"name", pluck=True, limit=2, for_update=True, order_by="name")
	if len(notices) > 1:
		frappe.throw(_("Open the receiving notice for this arrival to continue receiving."))
	return notices[0] if notices else None


def validate_receipt_batch(doc, method=None):
	# A manual receipt can still be for the balance of a historical order.
	# Lock and check the same order lines regardless of the current company switch.
	if doc.is_return:
		return
	items = {row.purchase_order_item for row in doc.items if row.purchase_order and row.purchase_order_item}
	if not items:
		return
	orders = {row.purchase_order for row in doc.items if row.purchase_order}
	lock_purchase_orders(orders)
	notice = doc.get("custom_receiving_notice") or ""
	if not notice and items.intersection(noticed_order_items(orders)):
		frappe.throw(_("These purchase order items already receive against notices. Open the notice for this arrival."))

	delivery_note = (doc.get("supplier_delivery_note") or "").strip()
	if doc.docstatus == 1 and delivery_note and frappe.db.sql(
		"""SELECT pr.name FROM `tabPurchase Receipt` pr
		JOIN `tabPurchase Receipt Item` item ON item.parent = pr.name
		WHERE pr.docstatus = 1 AND pr.is_return = 0 AND pr.name != %s
			AND pr.company = %s AND pr.supplier = %s AND TRIM(pr.supplier_delivery_note) = %s
			AND item.purchase_order_item IN %s
		LIMIT 1 FOR UPDATE""",
		(doc.name or "", doc.company, doc.supplier, delivery_note, tuple(items)),
	):
		frappe.throw(_("This supplier delivery note already has a submitted receipt for the same purchase order line."))


def _enqueue(doctype, name, *, queue="short", coalesce_company=None):
	fulfilment_queue.enqueue(process, doctype=doctype, name=name, queue=queue,
		coalesce_company=coalesce_company)


def enqueue_next(doc, method=None):
	if not _applies(doc):
		return
	_enqueue(doc.doctype, doc.name)
	# Refreshing an earlier document's remaining balance should not occupy the
	# same queue as the next draft currently expected on the submitted source.
	if doc.doctype == RECEIPT:
		if notice := doc.get("custom_receiving_notice"):
			_enqueue(NOTICE, notice, queue="default", coalesce_company=doc.company)
		for order in sorted({row.purchase_order for row in doc.items if row.purchase_order}):
			_enqueue(ORDER, order, queue="default", coalesce_company=doc.company)
	elif doc.doctype == INSPECTION:
		_enqueue(doc.reference_type, doc.reference_name, queue="default", coalesce_company=doc.company)


def enqueue_remaining_release(doc, method=None):
	if doc.docstatus == 1 and (inspection := _release_inspection(doc)) and _enabled_inspection(inspection):
		_enqueue(INSPECTION, inspection.name)


def _receipt_address_condition(draft, blocked):
	"""Partition eligible direct drafts before counting or paginating, including explicit shares."""
	from client_akivision.utils.auto_draft_read import _apply_document_read

	address = Coalesce(draft.supplier_address, "")
	if not frappe.has_permission("Address", "read"):
		return (address != "") if blocked else (address == "")
	visible = frappe.qb.get_query("Address", fields=["name"], ignore_permissions=False)
	visible = _apply_document_read(visible, "Address", frappe.session.user).where(
		frappe.qb.DocType("Address").name == draft.supplier_address
	)
	if blocked:
		return (address != "") & ~ExistsCriterion(visible)
	return (address == "") | ExistsCriterion(visible)


def filter_active_unread_drafts(query, doctype, *, blocked_address=False):
	if doctype == TRANSFER:
		from client_akivision.utils.production_drafts import filter_active_drafts

		query = filter_active_drafts(query)
	if doctype not in DRAFT_SOURCES or not frappe.db.has_column(doctype, GENERATED):
		return query
	source_type, field = DRAFT_SOURCES[doctype]
	draft = frappe.qb.DocType(doctype)
	origins = []
	for origin in (RECEIPT, TRANSFER) if doctype == INSPECTION else (source_type,):
		source = frappe.qb.DocType(origin)
		active = frappe.qb.from_(source).select(source.name).where(
			(source.name == draft[field]) & (source.company == draft.company) & (source.docstatus == 1)
		)
		condition = ExistsCriterion(active)
		if doctype == INSPECTION:
			condition &= draft.reference_type == origin
		origins.append(condition)
	if (doctype == RECEIPT and _warehouse_role() and direct_schema_ready()
		and frappe.has_permission(ORDER, "read") and frappe.has_permission(RECEIPT, "submit")):
		from client_akivision.utils.auto_draft_read import _apply_document_read

		order = frappe.qb.DocType(ORDER)
		line = frappe.qb.DocType("Purchase Order Item")
		item = frappe.qb.DocType("Item")
		pending = frappe.qb.from_(line).join(item).on(item.name == line.item_code).select(line.name).where(
			(line.parent == order.name) & (item.is_stock_item == 1)
			& (Coalesce(line.delivered_by_supplier, 0) == 0) & (line.qty > Coalesce(line.received_qty, 0))
		)
		# Match the PO read check at submission, including responsibility and child warehouse restrictions.
		readable = frappe.qb.get_query(ORDER, fields=["name"], ignore_permissions=False)
		active = _apply_document_read(readable, ORDER, frappe.session.user).where(
			(order.name == draft.custom_purchase_order) & (order.company == draft.company)
			& (order.supplier == draft.supplier) & (order.docstatus == 1) & (order[DIRECT_RECEIPT] == 1)
			& order.status.notin(("Closed", "On Hold", "Cancelled")) & ExistsCriterion(pending)
		)
		direct = ((Coalesce(draft.custom_receiving_notice, "") == "") & (draft.is_return == 0)
			& ExistsCriterion(active) & _receipt_address_condition(draft, blocked_address))
		if blocked_address:
			return query.where((draft[GENERATED] == 1) & direct)
		origins.append(direct)
	if blocked_address:
		return query.where(draft.docstatus < 0)
	return query.where((Coalesce(draft[GENERATED], 0) == 0) | Criterion.any(origins))


def refresh_order_drafts(doc, method=None):
	if not direct_order(doc) or doc.docstatus != 1:
		return
	previous = doc.get_doc_before_save()
	if not previous or previous.docstatus != 1 or previous.status == doc.status:
		return
	stopped = ("Closed", "On Hold")
	if doc.status in stopped or previous.status in stopped:
		invalidate_downstream_drafts(doc)
		if previous.status in stopped and _applies(doc):
			_enqueue(ORDER, doc.name)


def queue_order_refresh(doc, method=None):
	# ERPNext's Update Items saves child rows before the parent, then recalculates
	# per_received afterwards. Read the final balance only in the after-commit job.
	if direct_order(doc) and _open_order(doc):
		invalidate_downstream_drafts(doc)
		_enqueue(ORDER, doc.name, queue="default", coalesce_company=doc.company)
	elif doc.doctype == RECEIPT and doc.get(GENERATED) and not doc.is_return and not doc.get("custom_receiving_notice"):
		for name in sorted({row.purchase_order for row in doc.items if row.purchase_order}):
			_enqueue(ORDER, name, queue="default", coalesce_company=doc.company)


def invalidate_downstream_drafts(doc, method=None):
	from client_akivision.utils.auto_draft_read import CHANGED_EVENT

	target, filters = _draft_filters(doc)
	if frappe.db.has_column(target, GENERATED) and frappe.db.exists(target, {**filters, GENERATED: 1}):
		frappe.publish_realtime(CHANGED_EVENT, {}, room=get_site_room(), after_commit=True)


def _save_draft(doc):
	doc.flags.aki_purchase_receiving_draft = True
	register_generated_draft(doc)
	doc.insert()
	return doc.name


def _prepare_receipt(notice):
	if _draft_names(notice, lock=True):
		return
	draft = quality.build_quarantine_receipt(locked_source=notice)
	if draft.items:
		source_items = tuple(row.purchase_order_item for row in draft.items)
		if frappe.db.sql(
			"""SELECT pri.name FROM `tabPurchase Receipt Item` pri
			JOIN `tabPurchase Receipt` pr ON pr.name = pri.parent
			WHERE pri.purchase_order = %s AND pri.purchase_order_item IN %s
				AND pr.docstatus = 0 AND pr.is_return = 0 AND COALESCE(pr.custom_receiving_notice, '') = ''
			LIMIT 1 FOR UPDATE""",
			(notice.purchase_order, source_items),
		):
			frappe.throw(_("Review the existing direct purchase receipt draft before receiving this notice."))
		draft.posting_date = notice.posting_date
		draft.set_posting_time = 1
		_save_draft(draft)


def _receipt_rows(receipt):
	return [
		row for row in receipt.items if row.purchase_order and flt(row.stock_qty) > 0
		and frappe.get_cached_value("Item", row.item_code, "is_stock_item")
		and quality.state(row.warehouse) == "Quarantine"
	]


def _prepare_inspection(receipt, row, returned, inspected, checked_warehouses):
	draft = quality.build_inspection_for_row(
		receipt, row, returned=returned, inspected=inspected, checked_warehouses=checked_warehouses,
	)
	if draft:
		# An empty string preserves this intentional blank when insert adds defaults.
		draft.inspected_by = ""
		quality.use_locked_inspection_source(draft, receipt, row, returned, inspected, checked_warehouses)
		_save_draft(draft)


def _prepare_release(inspection):
	if _draft_names(inspection, lock=True):
		return
	details = quality.source_details(inspection, lock=True)
	receipt, row, _warehouse, _quantity = details
	receipt.check_permission("read")
	used = quality.released_quantities(inspection.name)
	accepted = flt(inspection.custom_accepted_qty) - flt(used.get("Accepted"))
	rejected = flt(inspection.custom_rejected_qty) - flt(used.get("Rejected"))
	if max(accepted, rejected) <= quality.EPSILON:
		return
	if receipt.doctype == TRANSFER:
		work = frappe.get_doc("Work Order", receipt.work_order)
		work.check_permission("read")
		target = work.fg_warehouse
	else:
		target = frappe.db.get_value(
			"Purchase Order Item", {"name": row.purchase_order_item, "parent": row.purchase_order}, "warehouse"
		)
	if accepted > quality.EPSILON and receipt.doctype == RECEIPT and not target:
		# The inspector confirms quantities. The warehouse operator chooses the actual bin.
		return
	if accepted > quality.EPSILON and (not target or quality.state(target) != "Available"):
		frappe.throw(_("Select an available destination warehouse from the inspection to prepare the release."))
	reject_warehouse = frappe.get_cached_value("Company", receipt.company, "custom_aki_rejected_warehouse")
	entry = quality._build_release(
		inspection, max(accepted, 0), max(rejected, 0),
		accepted_warehouse=target, rejected_warehouse=reject_warehouse, locked=(details, used),
	)
	try:
		_save_draft(entry)
	finally:
		entry.flags.pop("aki_locked_release", None)


def _refresh_direct_receipt(order, draft, order_rows):
	"""Reconcile by order line while preserving warehouse input and this batch's selection."""
	pending = {key: row for key, row in order_rows.items() if flt(row.qty) > flt(row.received_qty)}
	remap = set()
	changed = False
	for row in list(draft.items):
		source = pending.pop(row.purchase_order_item, None)
		prefilled = flt(row.qty) == flt(row.get(PENDING_QTY)) and not (
			draft.supplier_delivery_note or draft.set_posting_time or row.serial_and_batch_bundle or row.serial_no or row.batch_no
		)
		if (not source or row.item_code != source.item_code or row.uom != source.uom
			or flt(row.conversion_factor) != flt(source.conversion_factor)):
			if not prefilled:
				frappe.throw(_("The order has changed. Review the quantities and units on the existing receipt."))
			draft.remove(row)
			if source:
				remap.add(source.name)
			changed = True
			continue
		remaining = flt(source.qty) - flt(source.received_qty)
		if (flt(row.get(ORDERED_QTY)) != flt(source.qty) or flt(row.get(PENDING_QTY)) != remaining
			or flt(row.rate) != flt(source.rate)):
			if prefilled:
				row.qty = remaining
			changed = True

	# Don't add back an older line that the operator deliberately left for the next arrival.
	# Fresh, untouched drafts also take reopened lines from a cancelled earlier receipt.
	add = remap | {key for key, source in pending.items() if not draft.items or draft.creation == draft.modified
		or source.creation > draft.modified}
	if add:
		mapped = quality.build_quarantine_receipt(locked_source=order, locked_order_rows=order_rows)
		for line in mapped.items:
			if line.purchase_order_item in add:
				draft.append("items", line)
				changed = True
	if changed:
		register_generated_draft(draft)
		draft.save()


def _prepare(source, order_rows=None):
	if source.doctype == ORDER:
		if not direct_order(source):
			return
		if order_rows is None:
			order_rows = stock_order_rows(source)
		names = _draft_names(source, lock=True)
		if len(names) > 1:
			frappe.throw(_("Review the existing drafts linked to this document."))
		if names:
			return _refresh_direct_receipt(source, frappe.get_doc(RECEIPT, names[0], for_update=True), order_rows)
		draft = quality.build_quarantine_receipt(locked_source=source, locked_order_rows=order_rows)
		if draft.items:
			draft.set_posting_time = 0
			use_locked_receipt_order(draft, source)
			_save_draft(draft)
		return
	if source.doctype == NOTICE:
		return _prepare_receipt(source)
	if source.doctype == INSPECTION:
		return _prepare_release(source)
	if source.doctype == TRANSFER:
		work = _production_work_order(source)
		rows = [
			row for row in source.items if row.is_finished_item and row.item_code == work.production_item
			and flt(row.transfer_qty) > 0 and quality.state(row.t_warehouse) == "Quarantine"
		]
	else:
		rows = _receipt_rows(source)
	if not rows:
		return
	# The worker holds the source lock. Use a current read for drafts so a
	# simultaneous worker or operator does not create another draft for a row.
	target, filters = _draft_filters(source)
	existing = set(frappe.db.get_values(target, filters, "custom_aki_source_row", pluck=True, for_update=True))
	rows = [row for row in rows if row.name not in existing]
	if not rows:
		return
	row_names = tuple(row.name for row in rows)
	returned = quality.returned_quantities(source, row_names, lock=True)
	inspected = quality.inspected_quantities(source, row_names, lock=True)
	issues = []
	checked_warehouses = set()
	for row in rows:
		if issue := _attempt(
			_prepare_inspection, source, row, returned.get(row.name), inspected.get(row.name), checked_warehouses,
		):
			issues.append(_("Receipt line {0}: {1}").format(row.idx, issue))
	return "\n".join(issues)


def _attempt(action, *args, savepoint="aki_receiving_step"):
	frappe.db.savepoint(savepoint)
	try:
		return action(*args)
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		raise
	except (frappe.ValidationError, frappe.PermissionError, frappe.DoesNotExistError) as error:
		frappe.db.rollback(save_point=savepoint)
		return str(error) or _("The fulfilment service user cannot access the source document or warehouse.")
	except Exception:
		frappe.db.rollback(save_point=savepoint)
		frappe.log_error(title=_("Unable to prepare the next fulfilment draft"))
		return _("The next fulfilment draft could not be prepared. Review the error log and retry.")


@retry_job
def process(doctype, name):
	_process(doctype, name)


def _process(doctype, name):
	from client_akivision.utils.auto_draft_read import notify_follow_up

	if doctype not in STAGES:
		return
	try:
		source = _lock_source(doctype, name)
	except frappe.DoesNotExistError:
		return
	order_rows = None
	if doctype == ORDER and source.docstatus == 1 and direct_order(source) and _open_order(source):
		order_rows = stock_order_rows(source)
	if not _applies(source, order_rows=order_rows):
		return
	issue = _attempt(_prepare_as_service, source, order_rows, savepoint="aki_receiving_source") or ""
	if issue != (source.get(ISSUE) or ""):
		# The error message is workflow feedback, independent of the source version.
		frappe.db.set_value(doctype, name, ISSUE, issue, update_modified=False)
	notify_follow_up(doctype, name)


def _prepare_as_service(source, order_rows=None):
	company = frappe.get_cached_doc("Company", source.company)
	user = company.custom_aki_fulfilment_user
	if issue := _service_issue(user, company, production=_production_source(source)):
		frappe.throw(issue)
	previous_user = frappe.session.user
	try:
		frappe.set_user(user)
		source.check_permission("read")
		return _prepare(source, order_rows)
	except frappe.PermissionError:
		# The native receipt mapper renders the supplier address as the service user.
		# Give the operator an actionable error without disclosing or sharing that address.
		if (direct_order(source) and source.get("supplier_address") and source.has_permission("read")
			and not frappe.has_permission("Address", "read", doc=source.supplier_address)):
			frappe.throw(
				_("The fulfilment service user cannot read the supplier address. Check address permissions and retry preparing the receipt."),
				frappe.PermissionError,
			)
		raise
	finally:
		frappe.set_user(previous_user)


def _read_source(doctype, name):
	if doctype not in STAGES:
		frappe.throw(_("Unsupported purchase receiving source."))
	doc = frappe.get_doc(doctype, name)
	doc.check_permission("read")
	return doc


def _putaway(doc):
	"""Called only for a readable, submitted inspection. Never infer a destination from item defaults."""
	if doc.doctype != INSPECTION or doc.reference_type != RECEIPT or not quality.enabled(doc.company):
		return None
	if not (set(frappe.get_roles()) & {"Stock User", "Stock Manager", "System Manager"}
		and frappe.has_permission(TRANSFER, "create") and frappe.has_permission(RECEIPT, "read", doc=doc.reference_name)
		and frappe.has_permission("Company", "read", doc=doc.company)):
		return None
	receipt, row, source, _ = quality.source_details(doc)
	if not (frappe.has_permission("Warehouse", "read", doc=source) and access_policy.matches("Warehouse", source)):
		return None
	if not row.purchase_order_item or frappe.db.get_value(
		"Purchase Order Item", {"name": row.purchase_order_item, "parent": row.purchase_order}, "warehouse"
	):
		return None
	used = quality.released_quantities(doc.name, lock=False)
	accepted = flt(doc.custom_accepted_qty) - flt(used.get("Accepted"))
	if accepted <= quality.EPSILON:
		return None
	rejected = max(flt(doc.custom_rejected_qty) - flt(used.get("Rejected")), 0)
	return dict(needs_destination=True, accepted_qty=accepted, rejected_qty=rejected, can_retry=False)


@frappe.whitelist(methods=["POST"])
def prepare_putaway(inspection: str, warehouse: str, qty: float):
	_read_source(INSPECTION, inspection)
	doc = _lock_source(INSPECTION, inspection)
	doc.check_permission("read")
	if not _applies(doc) or not (remaining := _putaway(doc)):
		frappe.throw(_("This inspection has no accepted stock awaiting putaway."))
	quality.warehouse_allowed(warehouse, doc.company, "Available")
	if not 0 < flt(qty) <= remaining["accepted_qty"]:
		frappe.throw(_("Enter a positive quantity within the remaining accepted quantity."))
	if draft := existing_draft(doc):
		return draft.name
	rejected = frappe.get_cached_value("Company", doc.company, "custom_aki_rejected_warehouse")
	entry = quality.build_release(doc.name, flt(qty), remaining["rejected_qty"], warehouse, rejected)
	return _save_draft(entry)


@frappe.whitelist(methods=["GET"])
def get_next_step(doctype: str, name: str, waiting: bool = False):
	doc = _read_source(doctype, name)
	if not _applies(doc):
		return None
	target = STAGES[doc.doctype][0]
	drafts = []
	can_read = frappe.has_permission(target, "read")
	can_retry = frappe.has_permission(target, "create")
	names = _draft_names(doc) if can_read or can_retry else []
	if can_read:
		for draft_name in names:
			if frappe.has_permission(target, "read", doc=draft_name):
				drafts.append(draft_name)
	result = {
		"doctype": target, "drafts": drafts, "issue": doc.get(ISSUE) if can_read or can_retry else None,
		"can_retry": can_retry and (not names or bool(direct_order(doc) and doc.get(ISSUE))),
	}
	# An inspection may already be waiting for a warehouse operator to select a destination.
	if waiting and doctype != INSPECTION and not names and not result["issue"]:
		return result
	if not names and can_retry and (putaway := _putaway(doc)):
		result.update(putaway)
	return result


@frappe.whitelist(methods=["POST"])
def retry_next_step(doctype: str, name: str):
	doc = _read_source(doctype, name)
	frappe.has_permission(STAGES[doc.doctype][0], "create", throw=True)
	if not _applies(doc):
		frappe.throw(_("This document is not ready to prepare the next fulfilment draft."))
	_enqueue(doctype, name)


@frappe.whitelist(methods=["POST"])
def claim_inspection(name: str):
	from client_akivision.utils.auto_draft_read import draft_changed

	_read_source(INSPECTION, name)
	doc = _lock_source(INSPECTION, name)
	doc.check_permission("read")
	frappe.has_permission(INSPECTION, "write", throw=True)
	if doc.docstatus != 0 or not doc.get(GENERATED) or not _origin(doc):
		frappe.throw(_("Only a generated receiving or finished goods inspection draft can be claimed."))
	receipt, _row, warehouse, _quantity = quality.source_details(doc)
	receipt.check_permission("read")
	quality.warehouse_allowed(warehouse, doc.company, "Quarantine")
	user = frappe.session.user
	assigned = frappe.db.get_values(
		"ToDo", {"reference_type": INSPECTION, "reference_name": name, "status": "Open"},
		"allocated_to", pluck=True, for_update=True,
	)
	if assigned and user not in assigned:
		frappe.throw(_("This inspection has already been claimed."))
	if user in assigned and doc.inspected_by:
		return
	if user not in assigned:
		assign_to.add({"doctype": INSPECTION, "name": name, "assign_to": [user]})
	doc.check_permission("write")
	if not doc.inspected_by:
		doc.inspected_by = user
		doc.save()
	draft_changed(doc)
