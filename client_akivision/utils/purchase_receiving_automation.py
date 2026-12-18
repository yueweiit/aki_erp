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

from client_akivision.utils import access_policy, automatic_delivery, quality_release as quality, supply_setup
from client_akivision.utils.auto_draft_origin import register_generated_draft
from client_akivision.utils.auto_draft_rules import DRAFT_REVISION


AUTO_RECEIVING = "custom_aki_auto_purchase_receiving"
AUTO_PRODUCTION_QUALITY = "custom_aki_auto_production_quality"
GENERATED = "custom_aki_purchase_receiving_draft"
ISSUE = "custom_aki_purchase_receiving_issue"
PENDING_QTY = "custom_aki_pending_receipt_qty"
NOTICE = "Purchase Receiving Notice"
RECEIPT = "Purchase Receipt"
INSPECTION = "Quality Inspection"
TRANSFER = "Stock Entry"
PURCHASE_STAGES = {
	"Purchase Order": (NOTICE, "purchase_order"),
	NOTICE: (RECEIPT, "custom_receiving_notice"),
	RECEIPT: (INSPECTION, "reference_name"),
	INSPECTION: (TRANSFER, "custom_quality_inspection"),
}
STAGES = {**PURCHASE_STAGES, TRANSFER: (INSPECTION, "reference_name")}
DRAFT_SOURCES = {target: (source, field) for source, (target, field) in PURCHASE_STAGES.items()}
SERVICE_PERMISSIONS = (
	*((doctype, "read") for doctype in PURCHASE_STAGES),
	*((doctype, "create") for doctype, _ in PURCHASE_STAGES.values()),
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
				"fieldname": AUTO_PRODUCTION_QUALITY, "fieldtype": "Check", "default": "0",
				"label": "Automatically Prepare Finished Goods Inspection and Release Drafts",
				"insert_after": AUTO_RECEIVING,
			},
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
	for doctype in DRAFT_SOURCES:
		fields.setdefault(doctype, []).append({
			"fieldname": GENERATED, "fieldtype": "Check", "default": "0",
			"hidden": 1, "read_only": 1, "no_copy": 1, "label": "Generated Purchase Receiving Draft",
		})
	create_custom_fields(fields, update=True)
	# Unconfirmed drafts keep these fields empty. validate_confirmation and the
	# notice controller enforce the original requirements at confirmation.
	make_property_setter(INSPECTION, "inspected_by", "reqd", 0, "Check")
	make_property_setter(NOTICE, "posting_date", "reqd", 0, "Check")


def schema_ready():
	fields = [(dt, ISSUE) for dt in PURCHASE_STAGES]
	fields.extend((dt, field) for dt in DRAFT_SOURCES for field in (GENERATED, DRAFT_REVISION))
	fields.extend([("Company", AUTO_RECEIVING), ("Purchase Receiving Notice Item", PENDING_QTY)])
	return _fields_ready(fields) and not (
		frappe.get_meta(INSPECTION).get_field("inspected_by").reqd
		or frappe.get_meta(NOTICE).get_field("posting_date").reqd
	)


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
		return _("The fulfilment service user needs read and create permissions for purchase receiving drafts.")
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


def validate_company(doc, method=None):
	_validate_switch(doc, AUTO_RECEIVING)
	_validate_switch(doc, AUTO_PRODUCTION_QUALITY)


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
		if not schema_ready():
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
	inspection = frappe.db.get_value(INSPECTION, doc.custom_quality_inspection, (
		"name", "company", "reference_type", "reference_name", "custom_aki_source_row",
	), as_dict=True)
	return inspection if inspection and _inspection_source(inspection) else None


def _origin(doc):
	if doc.doctype == NOTICE and doc.get("purchase_order"):
		return "Purchase Order", doc.purchase_order, None
	if doc.doctype == RECEIPT and doc.get("custom_receiving_notice") and not doc.is_return:
		return NOTICE, doc.custom_receiving_notice, None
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


def _applies(doc):
	if doc.docstatus != 1:
		return False
	if _production_source(doc):
		if doc.doctype == TRANSFER and (doc.purpose != "Manufacture" or not doc.work_order):
			return False
		if not production_enabled(doc.company) or not production_schema_ready():
			return False
		return bool(_production_work_order(doc) if doc.doctype == TRANSFER else _inspection_source(doc))
	if not enabled(doc.get("company")) or not schema_ready():
		return False
	if doc.doctype == "Purchase Order":
		return doc.status not in ("Closed", "On Hold", "Cancelled") and flt(doc.per_received) < 100
	if doc.doctype == RECEIPT:
		return doc.get("custom_aki_quarantine_receipt") and not doc.is_return and any(
			row.purchase_order for row in doc.items
		)
	if doc.doctype == INSPECTION:
		return bool(_origin(doc))
	return doc.doctype == NOTICE


def _draft_names(source_type, source_name, row=None, *, lock=False):
	target, filters = _draft_filters(source_type, source_name, row)
	return frappe.db.get_values(
		target, filters, "name", pluck=True, for_update=lock, order_by="creation asc, name asc"
	)


def _draft_filters(source_type, source_name, row=None):
	target, field = STAGES[source_type]
	filters = {field: source_name, "docstatus": 0}
	if target == INSPECTION:
		filters["reference_type"] = source_type
		if row:
			filters["custom_aki_source_row"] = row
		else:
			filters["custom_aki_source_row"] = ["is", "set"]
	if target == RECEIPT:
		filters["is_return"] = 0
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
		if doc.get(GENERATED) or _enabled_inspection(inspection):
			_lock_source(INSPECTION, inspection.name)
		return
	company_enabled = production_enabled(doc.company) if _production_source(doc) else enabled(doc.get("company"))
	if not (company_enabled or doc.get(GENERATED)):
		return
	if doc.doctype == NOTICE:
		previous = frappe.db.get_value(NOTICE, doc.name, "purchase_order") if not doc.is_new() else None
		lock_purchase_orders((doc.purchase_order, previous))
	elif doc.doctype == RECEIPT:
		previous = _receipt_orders(doc.name) if not doc.is_new() else []
		lock_purchase_orders([*(row.purchase_order for row in doc.items), *previous])
	elif doc.doctype == INSPECTION and (source := _inspection_source(doc)):
		_lock_inspection_receipt(source, doc.reference_name)


def _enabled_inspection(inspection):
	return (production_enabled if inspection.reference_type == TRANSFER else enabled)(inspection.company)


def _lock_inspection_receipt(doctype, name):
	if doctype == TRANSFER:
		_lock_production_company(name)
	frappe.db.get_value(doctype, name, "name", for_update=True)


def _lock_production_company(name):
	from client_akivision.utils.supply_stock import lock_company

	company = frappe.db.get_value(TRANSFER, name, "company")
	if supply_setup.enabled(company):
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


def existing_draft(source, row=None):
	"""Return an actionable draft from the original create button in an opted-in company."""
	if not _applies(source):
		return None
	if not _applies(_lock_source(source.doctype, source.name)):
		return None
	names = _draft_names(source.doctype, source.name, row, lock=True)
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
		if is_generated and doc.is_new():
			if doc.doctype == NOTICE:
				doc.posting_date = None
			elif doc.doctype == INSPECTION:
				doc.inspected_by = None
		if is_generated and previous and _origin_key(previous) != _origin_key(doc):
			frappe.throw(_("The source of an automatically prepared draft cannot be changed."))

	if doc.doctype == INSPECTION and (not is_generated or doc.docstatus == 1) and not doc.inspected_by:
		frappe.throw(_("Enter the actual inspector before submitting the inspection."))
	if is_generated and doc.doctype == TRANSFER and doc.docstatus == 1:
		for row in doc.items:
			item = frappe.get_cached_doc("Item", row.item_code)
			if not row.serial_and_batch_bundle and (
				(item.has_serial_no and not row.serial_no) or (item.has_batch_no and not row.batch_no)
			):
				frappe.throw(_("Select the serial numbers and batches from the inspected receipt before submitting."))
	if not doc.is_new() or doc.docstatus != 0:
		return
	if doc.doctype == RECEIPT and enabled(doc.company):
		validate_receipt_batch(doc)
	if origin := _origin(doc):
		source_type, name, row = origin
		source = frappe.get_doc(source_type, name)
		if _applies(source) and _applies(_lock_source(source_type, name)) and _draft_names(source_type, name, row, lock=True):
			frappe.throw(_("A draft already exists for this step. Open the draft from the source document."))


def noticed_order_items(orders):
	if not orders:
		return set()
	return set(frappe.db.sql(
		"""SELECT item.purchase_order_item
		FROM `tabPurchase Receiving Notice Item` item
		JOIN `tabPurchase Receiving Notice` notice ON notice.name = item.parent
		WHERE notice.purchase_order IN %s AND notice.docstatus = 1 FOR UPDATE""",
		(tuple(orders),), pluck=True,
	))


def open_notice_for_order(order):
	"""Resolve the order's receipt button to its active arrival, if unique."""
	lock_purchase_orders((order.name,))
	notices = frappe.db.get_values(NOTICE, {
		"purchase_order": order.name, "docstatus": 1, "status": ["!=", "Received"],
	}, "name", pluck=True, limit=2, for_update=True, order_by="name")
	if len(notices) > 1:
		frappe.throw(_("Open the receiving notice for this arrival to continue receiving."))
	return notices[0] if notices else None


def validate_receipt_batch(doc, method=None):
	if doc.is_return or not (doc.get(GENERATED) or enabled(doc.company)):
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
			AND COALESCE(pr.custom_receiving_notice, '') != %s AND item.purchase_order_item IN %s
		LIMIT 1 FOR UPDATE""",
		(doc.name or "", doc.company, doc.supplier, delivery_note, notice, tuple(items)),
	):
		frappe.throw(_("This supplier delivery note already has a submitted receipt for these items under another source."))


def _enqueue(doctype, name):
	frappe.enqueue(process, doctype=doctype, name=name, queue="short", enqueue_after_commit=True)


def enqueue_next(doc, method=None):
	if not _applies(doc):
		return
	_enqueue(doc.doctype, doc.name)
	if doc.doctype == RECEIPT:
		if notice := doc.get("custom_receiving_notice"):
			_enqueue(NOTICE, notice)
		for order in sorted({row.purchase_order for row in doc.items if row.purchase_order}):
			_enqueue("Purchase Order", order)
	elif doc.doctype == INSPECTION:
		_enqueue(doc.reference_type, doc.reference_name)


def enqueue_remaining_release(doc, method=None):
	if doc.docstatus == 1 and (inspection := _release_inspection(doc)) and _enabled_inspection(inspection):
		_enqueue(INSPECTION, inspection.name)


def filter_active_unread_drafts(query, doctype):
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
		if doctype == NOTICE:
			active = active.where(
				source.status.notin(("Closed", "On Hold", "Cancelled"))
				& (Coalesce(source.per_received, 0) < 100)
			)
		condition = ExistsCriterion(active)
		if doctype == INSPECTION:
			condition &= draft.reference_type == origin
		origins.append(condition)
	return query.where((Coalesce(draft[GENERATED], 0) == 0) | Criterion.any(origins))


def invalidate_downstream_drafts(doc, method=None):
	from client_akivision.utils.auto_draft_read import CHANGED_EVENT

	target, filters = _draft_filters(doc.doctype, doc.name)
	if frappe.db.has_column(target, GENERATED) and frappe.db.exists(target, {**filters, GENERATED: 1}):
		frappe.publish_realtime(CHANGED_EVENT, {}, room=get_site_room(), after_commit=True)


def _save_draft(doc):
	doc.flags.aki_purchase_receiving_draft = True
	register_generated_draft(doc)
	doc.insert()
	return doc.name


def _prepare_notice(po):
	from client_akivision.utils.purchase_quality_flow import build_receiving_notice

	if _draft_names(po.doctype, po.name, lock=True):
		return
	notice = build_receiving_notice(po, confirm_later=True)
	if notice.items:
		_save_draft(notice)


def _prepare_receipt(notice):
	if _draft_names(NOTICE, notice.name, lock=True):
		return
	draft = quality.build_quarantine_receipt(receiving_notice=notice.name)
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


def _prepare_inspection(receipt, row):
	if _draft_names(receipt.doctype, receipt.name, row.name, lock=True):
		return
	draft = quality.build_inspection(receipt.doctype, receipt.name, row.name)
	if draft:
		# An empty string preserves this intentional blank when insert adds defaults.
		draft.inspected_by = ""
		_save_draft(draft)


def _prepare_release(inspection):
	if _draft_names(INSPECTION, inspection.name, lock=True):
		return
	receipt, row, _warehouse, _quantity = quality.source_details(inspection, lock=True)
	receipt.check_permission("read")
	accepted = flt(inspection.custom_accepted_qty) - quality.used_release(inspection.name, "Accepted")
	rejected = flt(inspection.custom_rejected_qty) - quality.used_release(inspection.name, "Rejected")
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
	entry = quality.build_release(
		inspection.name, max(accepted, 0), max(rejected, 0),
		accepted_warehouse=target, rejected_warehouse=reject_warehouse,
	)
	_save_draft(entry)


def _prepare(source):
	if source.doctype == "Purchase Order":
		return _prepare_notice(source)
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
	issues = []
	for row in rows:
		if issue := _attempt(_prepare_inspection, source, row):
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


def process(doctype, name):
	try:
		_process(doctype, name)
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError) as error:
		frappe.db.rollback()
		raise frappe.RetryBackgroundJobError from error


def _process(doctype, name):
	if doctype not in STAGES:
		return
	try:
		source = _lock_source(doctype, name)
	except frappe.DoesNotExistError:
		return
	if not _applies(source):
		return
	issue = _attempt(_prepare_as_service, source, savepoint="aki_receiving_source") or ""
	if issue != (source.get(ISSUE) or ""):
		# The error message is workflow feedback, independent of the source version.
		frappe.db.set_value(doctype, name, ISSUE, issue, update_modified=False)


def _prepare_as_service(source):
	company = frappe.get_cached_doc("Company", source.company)
	user = company.custom_aki_fulfilment_user
	if issue := _service_issue(user, company, production=_production_source(source)):
		frappe.throw(issue)
	previous_user = frappe.session.user
	try:
		frappe.set_user(user)
		source.check_permission("read")
		return _prepare(source)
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
	accepted = flt(doc.custom_accepted_qty) - quality.used_release(doc.name, "Accepted", lock=False)
	if accepted <= quality.EPSILON:
		return None
	rejected = max(flt(doc.custom_rejected_qty) - quality.used_release(doc.name, "Rejected", lock=False), 0)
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
def get_next_step(doctype: str, name: str):
	doc = _read_source(doctype, name)
	if not _applies(doc):
		return None
	target = STAGES[doctype][0]
	drafts = []
	can_read = frappe.has_permission(target, "read")
	can_retry = frappe.has_permission(target, "create")
	names = _draft_names(doctype, name) if can_read or can_retry else []
	if can_read:
		for draft_name in names:
			if frappe.has_permission(target, "read", doc=draft_name):
				drafts.append(draft_name)
	result = {
		"doctype": target, "drafts": drafts, "issue": doc.get(ISSUE) if can_read or can_retry else None,
		"can_retry": can_retry and not names,
	}
	if not names and can_retry and (putaway := _putaway(doc)):
		result.update(putaway)
	return result


@frappe.whitelist(methods=["POST"])
def retry_next_step(doctype: str, name: str):
	doc = _read_source(doctype, name)
	frappe.has_permission(STAGES[doctype][0], "create", throw=True)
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
	if user in assigned:
		return
	if assigned:
		frappe.throw(_("This inspection has already been claimed."))
	assign_to.add({"doctype": INSPECTION, "name": name, "assign_to": [user]})
	doc.check_permission("write")
	if not doc.inspected_by:
		doc.inspected_by = user
		doc.save()
	draft_changed(doc)
