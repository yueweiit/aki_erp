"""Prepare the next draft after a confirmed procurement event."""

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.desk.form import assign_to
from frappe.permissions import get_allowed_docs_for_doctype, get_user_permissions
from frappe.query_builder.functions import Coalesce
from frappe.realtime import get_site_room
from frappe.utils import cint, flt
from pypika.terms import ExistsCriterion

from client_akivision.utils import access_policy, automatic_delivery, quality_release as quality
from client_akivision.utils.auto_draft_origin import register_generated_draft
from client_akivision.utils.auto_draft_rules import DRAFT_REVISION


AUTO_RECEIVING = "custom_aki_auto_purchase_receiving"
GENERATED = "custom_aki_purchase_receiving_draft"
ISSUE = "custom_aki_purchase_receiving_issue"
PENDING_QTY = "custom_aki_pending_receipt_qty"
NOTICE = "Purchase Receiving Notice"
RECEIPT = "Purchase Receipt"
INSPECTION = "Quality Inspection"
TRANSFER = "Stock Entry"
STAGES = {
	"Purchase Order": (NOTICE, "purchase_order"),
	NOTICE: (RECEIPT, "custom_receiving_notice"),
	RECEIPT: (INSPECTION, "reference_name"),
	INSPECTION: (TRANSFER, "custom_quality_inspection"),
}
DRAFT_SOURCES = {target: (source, field) for source, (target, field) in STAGES.items()}
SERVICE_PERMISSIONS = (
	*((doctype, "read") for doctype in STAGES),
	*((doctype, "create") for doctype, _ in STAGES.values()),
	("Warehouse", "read"),
)


def ensure_schema():
	fields = {
		"Company": [{
			"fieldname": AUTO_RECEIVING, "fieldtype": "Check", "default": "0",
			"label": "Automatically Prepare Purchase Receiving Drafts",
			"insert_after": "custom_aki_quality_hold",
		}],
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
	for doctype, _ in STAGES.values():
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
	fields = [(dt, ISSUE) for dt in STAGES]
	fields.extend((dt, field) for dt, _ in STAGES.values() for field in (GENERATED, DRAFT_REVISION))
	fields.extend([("Company", AUTO_RECEIVING), ("Purchase Receiving Notice Item", PENDING_QTY)])
	return all(
		frappe.get_meta(dt).has_field(field) and frappe.db.has_column(dt, field)
		for dt, field in fields
	) and not (
		frappe.get_meta(INSPECTION).get_field("inspected_by").reqd
		or frappe.get_meta(NOTICE).get_field("posting_date").reqd
	)


def enabled(company):
	return bool(company and frappe.get_meta("Company").has_field(AUTO_RECEIVING)
		and frappe.db.has_column("Company", AUTO_RECEIVING) and frappe.db.get_value("Company", company, AUTO_RECEIVING))


def _service_issue(user, company):
	if not automatic_delivery.is_active_service_user(user) or not all(
		frappe.has_permission(doctype, action, user=user) for doctype, action in SERVICE_PERMISSIONS
	):
		return _("The fulfilment service user needs read and create permissions for purchase receiving drafts.")
	# The company switch covers orders from all buyers, including suppliers
	# that are outside an individual buyer's responsibility scope.
	if access_policy.enabled() and not access_policy.is_admin(user):
		return _("The fulfilment service user needs company-wide procurement access under AKI responsibility rules.")
	if company and user != "Administrator":
		company_rules = get_user_permissions(user).get("Company", [])
		for doctype, _action in SERVICE_PERMISSIONS:
			allowed = get_allowed_docs_for_doctype(company_rules, doctype)
			if allowed and company.name not in allowed:
				return _("The fulfilment service user's Company permissions exclude this company.")
		for field in ("custom_aki_quarantine_warehouse", "custom_aki_rejected_warehouse"):
			if (warehouse := company.get(field)) and not frappe.has_permission("Warehouse", "read", doc=warehouse, user=user):
				return _("The fulfilment service user cannot access the configured quarantine or rejected warehouse.")
	return None


def service_ready(user, company=None):
	return not _service_issue(user, company)


def validate_company(doc, method=None):
	previous = doc.get_doc_before_save()
	is_enabled = bool(cint(doc.get(AUTO_RECEIVING)))
	if is_enabled != bool(cint(previous and previous.get(AUTO_RECEIVING))):
		frappe.only_for("System Manager")
	if not is_enabled:
		return
	if not schema_ready():
		frappe.throw(_("Purchase receiving automation is awaiting site synchronization."))
	if not doc.get("custom_aki_quality_hold"):
		frappe.throw(_("Enable quarantine receiving before preparing purchase receiving drafts automatically."))
	if not (doc.custom_aki_quarantine_warehouse and doc.custom_aki_rejected_warehouse):
		frappe.throw(_("Configure the quarantine and rejected warehouses for purchase receiving."))
	quality.warehouse_allowed(doc.custom_aki_quarantine_warehouse, doc.name, "Quarantine")
	quality.warehouse_allowed(doc.custom_aki_rejected_warehouse, doc.name, "Rejected")
	if issue := _service_issue(doc.custom_aki_fulfilment_user, doc):
		frappe.throw(issue)


def _is_purchase_inspection(doc):
	return bool(
		doc.reference_type == RECEIPT and doc.reference_name and doc.get("custom_aki_source_row")
		and frappe.db.get_value("Purchase Receipt Item", {
			"name": doc.custom_aki_source_row, "parent": doc.reference_name, "parenttype": RECEIPT,
		}, "purchase_order")
	)


def _purchase_inspection_for_release(doc):
	if doc.get("purpose") != "Material Transfer" or not doc.get("custom_quality_inspection"):
		return None
	inspection = frappe.db.get_value(INSPECTION, doc.custom_quality_inspection, (
		"name", "reference_type", "reference_name", "custom_aki_source_row",
	), as_dict=True)
	return inspection if inspection and _is_purchase_inspection(inspection) else None


def _origin(doc):
	if doc.doctype == NOTICE and doc.get("purchase_order"):
		return "Purchase Order", doc.purchase_order, None
	if doc.doctype == RECEIPT and doc.get("custom_receiving_notice") and not doc.is_return:
		return NOTICE, doc.custom_receiving_notice, None
	if doc.doctype == INSPECTION and _is_purchase_inspection(doc):
		return RECEIPT, doc.reference_name, doc.custom_aki_source_row
	if doc.doctype == TRANSFER and (inspection := _purchase_inspection_for_release(doc)):
		return INSPECTION, inspection.name, None
	return None


def _applies(doc):
	if doc.docstatus != 1 or not enabled(doc.get("company")):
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
	target, field = STAGES[source_type]
	filters = {field: source_name, "docstatus": 0}
	if target == INSPECTION:
		filters["reference_type"] = RECEIPT
		if row:
			filters["custom_aki_source_row"] = row
		else:
			filters["custom_aki_source_row"] = ["is", "set"]
	if target == RECEIPT:
		filters["is_return"] = 0
	if target == TRANSFER:
		filters["purpose"] = "Material Transfer"
	return frappe.db.get_values(
		target, filters, "name", pluck=True, for_update=lock, order_by="creation asc, name asc"
	)


def lock_purchase_orders(orders):
	for name in sorted({name for name in orders if name}):
		frappe.db.get_value("Purchase Order", name, "name", for_update=True)


def _receipt_orders(name):
	return frappe.db.get_values("Purchase Receipt Item", {
		"parent": name, "parenttype": RECEIPT,
	}, "purchase_order", pluck=True)


def lock_before_document_save(doc):
	"""Take locks before Frappe locks the previous version of a document."""
	if not (enabled(doc.get("company")) or doc.get(GENERATED)):
		return
	if doc.doctype == NOTICE:
		previous = frappe.db.get_value(NOTICE, doc.name, "purchase_order") if not doc.is_new() else None
		lock_purchase_orders((doc.purchase_order, previous))
	elif doc.doctype == RECEIPT:
		previous = _receipt_orders(doc.name) if not doc.is_new() else []
		lock_purchase_orders([*(row.purchase_order for row in doc.items), *previous])
	elif doc.doctype == INSPECTION and _is_purchase_inspection(doc):
		frappe.db.get_value(RECEIPT, doc.reference_name, "name", for_update=True)
	elif doc.doctype == TRANSFER and (inspection := _purchase_inspection_for_release(doc)):
		_lock_source(INSPECTION, inspection.name)


def _lock_source(doctype, name):
	if doctype == NOTICE:
		lock_purchase_orders((frappe.db.get_value(NOTICE, name, "purchase_order"),))
	elif doctype == RECEIPT:
		lock_purchase_orders(_receipt_orders(name))
	if doctype == INSPECTION:
		# The stock validator locks the receipt before the inspection.
		reference_type, receipt = frappe.db.get_value(
			INSPECTION, name, ("reference_type", "reference_name")
		) or (None, None)
		if reference_type == RECEIPT and receipt:
			frappe.db.get_value(RECEIPT, receipt, "name", for_update=True)
	return frappe.get_doc(doctype, name, for_update=True)


def existing_draft(source, row=None):
	"""Return an actionable draft from the original create button in an opted-in company."""
	if not _applies(source) or not schema_ready():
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
		if is_generated and previous and _origin(previous) != _origin(doc):
			frappe.throw(_("The source of an automatically prepared purchase draft cannot be changed."))

	if doc.doctype == INSPECTION and (not is_generated or doc.docstatus == 1) and not doc.inspected_by:
		frappe.throw(_("Enter the actual inspector before submitting the inspection."))
	if is_generated and doc.doctype == TRANSFER and doc.docstatus == 1:
		for row in doc.items:
			item = frappe.get_cached_doc("Item", row.item_code)
			if not row.serial_and_batch_bundle and (
				(item.has_serial_no and not row.serial_no) or (item.has_batch_no and not row.batch_no)
			):
				frappe.throw(_("Select the serial numbers and batches from the inspected receipt before submitting."))
	if not doc.is_new() or doc.docstatus != 0 or not enabled(doc.get("company")):
		return
	if doc.doctype == RECEIPT:
		validate_receipt_batch(doc)
	origin = _origin(doc)
	if origin and schema_ready():
		source_type, name, row = origin
		_lock_source(source_type, name)
		if _draft_names(source_type, name, row, lock=True):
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
		_enqueue(RECEIPT, doc.reference_name)


def enqueue_remaining_release(doc, method=None):
	if doc.docstatus == 1 and enabled(doc.company) and (inspection := _purchase_inspection_for_release(doc)):
		_enqueue(INSPECTION, inspection.name)


def filter_active_unread_drafts(query, doctype):
	if doctype not in DRAFT_SOURCES or not frappe.db.has_column(doctype, GENERATED):
		return query
	source_type, field = DRAFT_SOURCES[doctype]
	draft = frappe.qb.DocType(doctype)
	source = frappe.qb.DocType(source_type)
	active = frappe.qb.from_(source).select(source.name).where(
		(source.name == draft[field]) & (source.company == draft.company) & (source.docstatus == 1)
	)
	if doctype == NOTICE:
		active = active.where(
			source.status.notin(("Closed", "On Hold", "Cancelled"))
			& (Coalesce(source.per_received, 0) < 100)
		)
	return query.where((Coalesce(draft[GENERATED], 0) == 0) | ExistsCriterion(active))


def invalidate_downstream_drafts(doc, method=None):
	from client_akivision.utils.auto_draft_read import CHANGED_EVENT

	target, field = STAGES[doc.doctype]
	if frappe.db.has_column(target, GENERATED) and frappe.db.exists(target, {
		field: doc.name, "docstatus": 0, GENERATED: 1,
	}):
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
	if _draft_names(RECEIPT, receipt.name, row.name, lock=True):
		return
	draft = quality.build_inspection(RECEIPT, receipt.name, row.name)
	if draft:
		# An empty string preserves this intentional blank when insert adds defaults.
		draft.inspected_by = ""
		_save_draft(draft)


def _prepare_release(inspection):
	if _draft_names(INSPECTION, inspection.name, lock=True):
		return
	receipt, row, _warehouse, _quantity = quality.source_details(inspection, lock=True)
	receipt.check_permission("read")
	if not row.purchase_order:
		return
	accepted = flt(inspection.custom_accepted_qty) - quality.used_release(inspection.name, "Accepted")
	rejected = flt(inspection.custom_rejected_qty) - quality.used_release(inspection.name, "Rejected")
	if max(accepted, rejected) <= quality.EPSILON:
		return
	target = frappe.db.get_value(
		"Purchase Order Item", {"name": row.purchase_order_item, "parent": row.purchase_order}, "warehouse"
	)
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
	issues = []
	for row in _receipt_rows(source):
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
		frappe.log_error(title=_("Unable to prepare purchase receiving draft"))
		return _("The purchase receiving draft could not be prepared. Review the error log and retry.")


def process(doctype, name):
	try:
		_process(doctype, name)
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError) as error:
		frappe.db.rollback()
		raise frappe.RetryBackgroundJobError from error


def _process(doctype, name):
	if doctype not in STAGES or not schema_ready():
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
	if issue := _service_issue(user, company):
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


@frappe.whitelist(methods=["GET"])
def get_next_step(doctype: str, name: str):
	doc = _read_source(doctype, name)
	if not schema_ready() or not _applies(doc):
		return None
	target = STAGES[doctype][0]
	drafts = []
	can_read = frappe.has_permission(target, "read")
	can_retry = frappe.has_permission(target, "create")
	if can_read:
		for draft_name in _draft_names(doctype, name):
			if frappe.has_permission(target, "read", doc=draft_name):
				drafts.append(draft_name)
	return {
		"doctype": target, "drafts": drafts, "issue": doc.get(ISSUE) if can_read or can_retry else None,
		"can_retry": can_retry,
	}


@frappe.whitelist(methods=["POST"])
def retry_next_step(doctype: str, name: str):
	doc = _read_source(doctype, name)
	frappe.has_permission(STAGES[doctype][0], "create", throw=True)
	if not schema_ready() or not _applies(doc):
		frappe.throw(_("This document is not ready for automatic purchase receiving."))
	_enqueue(doctype, name)


@frappe.whitelist(methods=["POST"])
def claim_inspection(name: str):
	from client_akivision.utils.auto_draft_read import draft_changed

	doc = _lock_source(INSPECTION, name)
	doc.check_permission("read")
	frappe.has_permission(INSPECTION, "write", throw=True)
	if doc.docstatus != 0 or not doc.get(GENERATED) or not _origin(doc):
		frappe.throw(_("Only a generated incoming inspection draft can be claimed."))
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
	draft_changed(doc)
