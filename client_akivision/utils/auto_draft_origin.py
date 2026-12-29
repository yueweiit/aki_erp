"""Register only drafts produced by a workflow, with a revision for each new handoff."""

import json
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256

import frappe
from frappe import _
from frappe.auth import SAFE_HTTP_METHODS
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.sessions import get_expiry_in_seconds
from frappe.utils import add_to_date, cint, now_datetime

from client_akivision.utils.auto_draft_rules import DRAFT_REVISION, REVISION_DOCTYPES, TEMPLATE_SOURCE_FIELDS

TEMPLATE_DOCTYPE = "Auto Draft Template"
TEMPLATE_PREFIX = "template-"
NATIVE_INSPECTION_SOURCES = (
	"Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt", "Delivery Note", "Sales Invoice", "Stock Entry",
)

_draft_matcher = ContextVar("aki_generated_draft_matcher", default=None)


@contextmanager
def _register_matching_drafts(matches):
	token = _draft_matcher.set(matches)
	try:
		yield
	finally:
		_draft_matcher.reset(token)


def _origin_digest(doc):
	doctype = doc.get("doctype")
	fields = TEMPLATE_SOURCE_FIELDS[doctype]
	if doctype == "Quality Inspection" and doc.get("bom_no") and not doc.get("custom_aki_source_row"):
		# The BOM mapper fills these fields. The operator fills the inspection reference later.
		fields = ("bom_no", "item_code")
	origin = [doctype, doc.get("company") or "", *(doc.get(field) or "" for field in fields)]
	if doctype == "Purchase Receipt":
		origin.extend(
			[
				cint(doc.get("is_return")),
				sorted({row.get("purchase_order") for row in doc.get("items") or () if row.get("purchase_order")}),
			]
		)
	return sha256(json.dumps(origin, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def prepare_generated_draft(values, *, previous=None):
	"""Keep a mapper's provenance durable until its first successful save."""
	request = getattr(frappe.local, "request", None)
	if request and request.method in SAFE_HTTP_METHODS:
		# Frappe rolls back read-only requests. Desk calls the mappers using POST.
		return values
	if not (
		frappe.get_meta(values["doctype"]).has_field(DRAFT_REVISION)
		and frappe.db.table_exists(TEMPLATE_DOCTYPE)
		and frappe.has_permission(values["doctype"], "create")
	):
		return values

	reference = previous.get(DRAFT_REVISION) if previous else None
	if _is_template_reference(reference):
		row = _lock_open_template(reference)
		if row.origin_digest == _origin_digest(previous):
			frappe.db.set_value(
				TEMPLATE_DOCTYPE, reference, "origin_digest", _origin_digest(values), update_modified=False
			)
		values[DRAFT_REVISION] = reference
		return values

	template = frappe.get_doc(
		{
			"doctype": TEMPLATE_DOCTYPE,
			"name": TEMPLATE_PREFIX + frappe.generate_hash(length=32),
			"origin_digest": _origin_digest(values),
			"expires_at": add_to_date(now_datetime(), seconds=get_expiry_in_seconds()),
		}
	)
	template.db_insert()
	values[DRAFT_REVISION] = template.name
	return values


def _is_template_reference(value):
	return (
		isinstance(value, str)
		and value.startswith(TEMPLATE_PREFIX)
		and len(value) == len(TEMPLATE_PREFIX) + 32
		and value[len(TEMPLATE_PREFIX):].isalnum()
	)


def lock_generated_draft_template(doc, method=None):
	"""Reserve the source before the native naming series or document is changed."""
	reference = doc.get(DRAFT_REVISION)
	if not _is_template_reference(reference):
		return
	row = _lock_open_template(reference)
	doc.flags.aki_locked_draft_template = (reference, row.origin_digest)


def _lock_open_template(reference):
	row = None
	if frappe.db.table_exists(TEMPLATE_DOCTYPE):
		try:
			row = frappe.db.get_value(
				TEMPLATE_DOCTYPE,
				reference,
				["owner", "origin_digest", "expires_at", "saved_document"],
				as_dict=True,
				for_update=True,
			)
		except frappe.QueryDeadlockError:
			frappe.throw(_("This generated draft changed during saving. Check the list before retrying."))
	if not row or row.owner != frappe.session.user or row.expires_at <= now_datetime():
		frappe.throw(_("This generated draft has expired or is unavailable. Open it again from its source document."))
	if row.saved_document:
		frappe.throw(_("This generated draft has already been saved. Open the saved document from the list."))
	return row


def clear_expired_templates():
	if frappe.db.table_exists(TEMPLATE_DOCTYPE):
		frappe.db.delete(TEMPLATE_DOCTYPE, {"expires_at": ("<=", now_datetime())})


def register_generated_draft(doc):
	"""Call before saving a generated draft or appending a new system allocation."""
	if doc.docstatus == 0 and doc.meta.has_field(DRAFT_REVISION):
		revision = frappe.generate_hash(length=32)
		doc.set(DRAFT_REVISION, revision)
		doc.flags.aki_draft_revision = revision


def retain_generated_draft_revision(doc, method=None):
	if not doc.meta.has_field(DRAFT_REVISION):
		return
	revision = doc.get(DRAFT_REVISION)
	if doc.docstatus == 0 and revision and revision == doc.flags.aki_draft_revision:
		return

	if doc.is_new():
		matches = _draft_matcher.get()
		if doc.docstatus == 0 and matches and matches(doc):
			register_generated_draft(doc)
			return
		template = doc.flags.pop("aki_locked_draft_template", None)
		if template:
			reference, digest = template
			if reference == revision:
				# The lock, claim and insert share a transaction, including on validation failure.
				frappe.db.set_value(TEMPLATE_DOCTYPE, reference, "saved_document", doc.name, update_modified=False)
				if doc.docstatus == 0 and digest == _origin_digest(doc):
					register_generated_draft(doc)
					return

	previous = doc.get_doc_before_save()
	doc.set(DRAFT_REVISION, previous.get(DRAFT_REVISION) if previous else None)


@frappe.whitelist()
def make_work_order_stock_entry(
	work_order_id: str,
	purpose: str,
	qty: float | None = None,
	target_warehouse: str | None = None,
	is_additional_transfer_entry: bool = False,
	source_stock_entry: str | None = None,
):
	from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry

	from client_akivision.utils import quality_work_orders

	if quality_work_orders.applies(frappe.session.user, "read"):
		frappe.has_permission("Work Order", "write", doc=work_order_id, throw=True)
		frappe.has_permission("Stock Entry", "create", throw=True)
	values = make_stock_entry(
		work_order_id, purpose, qty, target_warehouse, is_additional_transfer_entry, source_stock_entry
	)
	if purpose in ("Material Transfer for Manufacture", "Manufacture") and frappe.has_permission(
		"Work Order", "read", work_order_id
	):
		prepare_generated_draft(values)
	return values


@frappe.whitelist()
def make_purchase_receipt(source_name, target_doc=None, args=None):
	from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt as map_receipt

	if not target_doc and not args and not frappe.flags.selected_children:
		from client_akivision.utils import purchase_receiving_automation, quality_release

		company = frappe.db.get_value("Purchase Order", source_name, "company")
		if purchase_receiving_automation.use_receipt_flow(source_name, company):
			return frappe.get_doc(quality_release.make_quarantine_receipt(purchase_order=source_name))

	if isinstance(target_doc, str) and target_doc:
		target_doc = frappe.get_doc(frappe.parse_json(target_doc))
	previous = target_doc.as_dict() if target_doc else None
	previous_count = len(previous.get("items") or []) if previous else 0
	doc = map_receipt(source_name, target_doc, args)
	if doc.is_new() and any(item.purchase_order == source_name for item in doc.items[previous_count:]):
		values = prepare_generated_draft(doc.as_dict(), previous=previous)
		if reference := values.get(DRAFT_REVISION):
			doc.set(DRAFT_REVISION, reference)
	return doc


@frappe.whitelist()
def make_pick_list_stock_entry(pick_list):
	from erpnext.stock.doctype.pick_list.pick_list import create_stock_entry

	values = create_stock_entry(pick_list)
	if values and values.get("purpose") == "Material Transfer for Manufacture" and values.get("work_order"):
		name = values.get("pick_list")
		if name and frappe.db.exists("Pick List", name):
			source = frappe.get_doc("Pick List", name)
			if (
				source.docstatus == 1
				and source.purpose == values["purpose"]
				and source.work_order == values["work_order"]
				and source.company == values["company"]
				and source.has_permission("read")
			):
				prepare_generated_draft(values)
	return values


@frappe.whitelist()
def make_job_card_stock_entry(source_name, target_doc=None):
	from erpnext.manufacturing.doctype.job_card.job_card import make_stock_entry

	doc = make_stock_entry(source_name, target_doc)
	if not target_doc and doc.is_new() and doc.items and doc.job_card == source_name and doc.work_order:
		if reference := prepare_generated_draft(doc.as_dict()).get(DRAFT_REVISION):
			doc.set(DRAFT_REVISION, reference)
	return doc


class JobCardDraftOriginMixin:
	@frappe.whitelist()
	def make_stock_entry_for_semi_fg_item(self, auto_submit: bool = False):
		if auto_submit or not self.name:
			return super().make_stock_entry_for_semi_fg_item(auto_submit=auto_submit)
		source = frappe.db.get_value("Job Card", self.name, ["work_order", "company"], as_dict=True)

		def matches(doc):
			return (
				source
				and doc.doctype == "Stock Entry"
				and doc.purpose == "Manufacture"
				and doc.job_card == self.name
				and doc.work_order == source.work_order
				and doc.company == source.company
			)

		with _register_matching_drafts(matches):
			return super().make_stock_entry_for_semi_fg_item(auto_submit=auto_submit)


@frappe.whitelist()
def make_quality_inspections(company: str, doctype: str, docname: str, items: str | list, inspection_type: str):
	from erpnext.controllers.stock_controller import make_quality_inspections as make_inspections

	if doctype not in NATIVE_INSPECTION_SOURCES or not docname or not frappe.db.exists(doctype, docname):
		return make_inspections(company, doctype, docname, items, inspection_type)
	source = frappe.get_doc(doctype, docname)
	if source.docstatus == 2 or source.company != company or not source.has_permission("read"):
		return make_inspections(company, doctype, docname, items, inspection_type)
	source_items = {row.name: row.item_code for row in source.get("items", [])}
	item_codes = set(source_items.values())

	def matches(doc):
		return (
			doc.doctype == "Quality Inspection"
			and doc.company == company
			and doc.reference_type == doctype
			and doc.reference_name == docname
			and doc.item_code in item_codes
			and (not doc.child_row_reference or source_items.get(doc.child_row_reference) == doc.item_code)
		)

	with _register_matching_drafts(matches):
		return make_inspections(company, doctype, docname, items, inspection_type)


@frappe.whitelist()
def make_bom_quality_inspection(source_name, target_doc=None):
	from erpnext.stock.doctype.quality_inspection.quality_inspection import make_quality_inspection

	doc = make_quality_inspection(source_name, target_doc)
	if not target_doc and doc.is_new() and doc.bom_no == source_name:
		if reference := prepare_generated_draft(doc.as_dict()).get(DRAFT_REVISION):
			doc.set(DRAFT_REVISION, reference)
	return doc


def ensure_schema():
	create_custom_fields(
		{
			doctype: [
				dict(
					fieldname=DRAFT_REVISION,
					label="Unread Draft Revision",
					fieldtype="Data",
					hidden=1,
					read_only=1,
					no_copy=1,
					search_index=1,
				)
			]
			for doctype in REVISION_DOCTYPES
			if frappe.db.exists("DocType", doctype)
		},
		update=True,
	)
	backfill_generated_purchase_orders()
	backfill_generated_purchase_receipts()


def backfill_generated_purchase_orders():
	if not (
		frappe.db.table_exists("Purchase Order Source Allocation")
		and frappe.db.table_exists("Purchase Comparison")
		and frappe.db.has_column("Purchase Comparison", "purchase_orders")
		and frappe.db.has_column("Purchase Order", DRAFT_REVISION)
		and frappe.db.has_column("Material Request", "custom_production_shortage_request")
	):
		return

	# The confirmed comparison must name this PO, and the allocation must
	# reference both an item of this PO and the matching shortage request.
	names = frappe.db.sql(
		"""
		SELECT DISTINCT po.name
		FROM `tabPurchase Order` po
		JOIN `tabPurchase Order Source Allocation` a
		  ON a.parent = po.name AND a.parenttype = 'Purchase Order'
		JOIN `tabPurchase Order Item` item
		  ON item.name = a.purchase_order_item AND item.parent = po.name
		  AND item.material_request_item = a.material_request_item
		JOIN `tabMaterial Request` mr
		  ON mr.name = a.material_request AND mr.company = po.company
		JOIN `tabPurchase Comparison` pc
		  ON pc.name = a.purchase_comparison AND pc.material_request = mr.name
		  AND FIND_IN_SET(po.name, REPLACE(pc.purchase_orders, ', ', ',')) > 0
		WHERE po.docstatus = 0 AND COALESCE(po.custom_aki_unread_draft_revision, '') = ''
		  AND mr.custom_production_shortage_request = 1
		""",
		pluck=True,
	)
	_backfill_revisions("Purchase Order", names)


def backfill_generated_purchase_receipts():
	if not (
		frappe.db.has_column("Purchase Receipt", DRAFT_REVISION)
		and frappe.db.has_column("Purchase Receipt", "custom_purchase_order")
		and frappe.db.has_column("Quality Inspection", "custom_purchase_order")
	):
		return

	# Legacy inspection-first receipts write the link in both directions.
	names = frappe.db.sql(
		"""
		SELECT DISTINCT pr.name
		FROM `tabPurchase Receipt` pr
		JOIN `tabPurchase Receipt Item` item
		  ON item.parent = pr.name AND item.purchase_order = pr.custom_purchase_order
		JOIN `tabQuality Inspection` qi
		  ON qi.name = item.quality_inspection AND qi.custom_purchase_order = item.purchase_order
		  AND qi.reference_type = 'Purchase Receipt' AND qi.reference_name = pr.name
		  AND qi.child_row_reference = item.name AND qi.docstatus = 1
		WHERE pr.docstatus = 0 AND pr.is_return = 0
		  AND COALESCE(pr.custom_aki_unread_draft_revision, '') = ''
		""",
		pluck=True,
	)
	_backfill_revisions("Purchase Receipt", names)


def _backfill_revisions(doctype, names):
	for name in names:
		frappe.db.set_value(
			doctype,
			{"name": name, "docstatus": 0, DRAFT_REVISION: ["is", "not set"]},
			DRAFT_REVISION,
			frappe.generate_hash(length=32),
			update_modified=False,
		)
