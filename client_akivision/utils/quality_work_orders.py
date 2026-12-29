"""Give the quality job read access through existing inspection sources."""

import frappe
from frappe import _

from client_akivision.utils import job_profiles as jobs, job_scope

WORK_ORDER = "Work Order"
INSPECTION = "Quality Inspection"
RECEIPT = "Stock Entry"
REFERENCE_FIELDS = (
	"inspection_type", "reference_type", "reference_name", "company", "item_code",
	"custom_work_order", "custom_aki_source_row", "child_row_reference",
)


def applies(user, ptype):
	return (
		user not in {"Administrator", "Guest"}
		and ptype in {None, "read", "select"}
		and jobs.QUALITY_WORK_ORDER_READER in frappe.get_roles(user)
	)


def _source_fields_ready():
	meta = frappe.get_meta(INSPECTION)
	return all(meta.has_field(field) for field in REFERENCE_FIELDS)


def read_condition(work, user, ptype, existing):
	"""Preserve access conferred by other roles, including owner-only grants."""
	roles = set(frappe.get_roles(user)) - {jobs.QUALITY_WORK_ORDER_READER}
	permissions = [
		row for row in frappe.get_meta(WORK_ORDER).permissions
		if row.role in roles and not row.permlevel and (row.read or (ptype == "select" and row.select))
	]
	if not permissions:
		existing = job_scope.DENY
	elif all(row.if_owner for row in permissions):
		existing = f"{work}.owner={frappe.db.escape(user)} AND ({existing or '1=1'})"

	if not existing or jobs.QUALITY not in jobs.assigned(user):
		return existing
	if not _source_fields_ready() or not frappe.has_permission(INSPECTION, "read", user=user):
		return existing

	from client_akivision.utils.auto_draft_read import _apply_document_read, document_link_conditions

	# A quality inspection must pass both the list and document read rules. Its
	# company is checked independently from the work order's company permission.
	query = frappe.qb.get_query(
		INSPECTION, fields=["name", "docstatus", *REFERENCE_FIELDS],
		filters={"docstatus": ["<", 2], "inspection_type": "In Process",
			"reference_type": ["in", (WORK_ORDER, RECEIPT)]},
		ignore_permissions=False, user=user,
	)
	query = _apply_document_read(query, INSPECTION, user)
	scope = [job_scope._company(f"{work}.company", user, WORK_ORDER)]
	order_links = document_link_conditions(
		WORK_ORDER, user, include_parent=True, parent=frappe.qb.Table(work.strip("`")),
	)
	scope.extend(link.get_sql(quote_char="`", with_namespace=True, subquery=True) for link in order_links)
	company_scope = job_scope._company("inspection.company", user, INSPECTION)
	related = f"""EXISTS (SELECT 1 FROM ({query.get_sql()}) inspection
		WHERE ({company_scope}) AND ({_source_condition(work, "inspection")}))"""
	scope.append(related)
	return f"({existing}) OR ({' AND '.join(scope)})"


def _source_condition(work, inspection):
	return f"""{work}.docstatus<2 AND {inspection}.docstatus<2
		AND {inspection}.inspection_type='In Process' AND {inspection}.company={work}.company
		AND COALESCE({inspection}.custom_work_order, '') IN ('', {work}.name)
		AND (({inspection}.reference_type='Work Order' AND {inspection}.reference_name={work}.name
			AND {inspection}.item_code={work}.production_item)
			OR ({inspection}.reference_type='Stock Entry' AND EXISTS (
				SELECT 1 FROM `tabStock Entry` receipt
				JOIN `tabStock Entry Detail` item ON item.parent=receipt.name
					AND item.parenttype='Stock Entry' AND item.parentfield='items'
				WHERE receipt.name={inspection}.reference_name AND receipt.work_order={work}.name
					AND receipt.company={work}.company AND receipt.purpose='Manufacture' AND receipt.docstatus<2
					AND item.is_finished_item=1 AND item.item_code={inspection}.item_code
					AND item.name=COALESCE(NULLIF({inspection}.custom_aki_source_row, ''),
						NULLIF({inspection}.child_row_reference, ''), item.name)
			)))"""


def _receipt_work_order(inspection):
	if inspection.reference_type == RECEIPT and inspection.reference_name:
		return frappe.db.get_value(RECEIPT, {
			"name": inspection.reference_name, "purpose": "Manufacture", "docstatus": ["<", 2],
		}, "work_order")


def validate_receipt_reference(doc, method=None):
	"""Require access to at least one source before establishing an inspection link."""
	if doc.inspection_type != "In Process" or doc.reference_type != RECEIPT:
		return
	previous = doc.get_doc_before_save()
	if previous and all(doc.get(field) == previous.get(field) for field in REFERENCE_FIELDS):
		return
	work = _receipt_work_order(doc)
	if work and not (
		frappe.has_permission(RECEIPT, "read", doc=doc.reference_name)
		or frappe.has_permission(WORK_ORDER, "read", doc=work)
	):
		frappe.throw(_("Select a production receipt or work order you can read."), frappe.PermissionError)


def onload(doc, method=None):
	if doc.is_new() or doc.docstatus == 2 or doc.inspection_type != "In Process" or not _source_fields_ready():
		return
	work = doc.reference_name if doc.reference_type == WORK_ORDER else _receipt_work_order(doc)
	if not work:
		return
	if frappe.db.sql(
		f"""SELECT 1 FROM `tabWork Order` work
			JOIN `tabQuality Inspection` inspection ON inspection.name=%s
			WHERE work.name=%s AND ({_source_condition("work", "inspection")})""",
		(doc.name, work),
	) and frappe.has_permission(WORK_ORDER, "read", doc=work):
		doc.set_onload("aki_quality_work_order", work)


def _check_work_order_write(work_order=None, *, reservation_doc=None):
	if not applies(frappe.session.user, "read"):
		return
	if reservation_doc is not None:
		work_order = frappe.parse_json(reservation_doc).get("name")
	if not work_order:
		frappe.throw(_("Select a production work order."), frappe.PermissionError)
	frappe.has_permission(WORK_ORDER, "write", doc=work_order, throw=True)


@frappe.whitelist()
def stop_unstop(work_order, status):
	from erpnext.manufacturing.doctype.work_order import work_order as native

	_check_work_order_write(work_order)
	return native.stop_unstop(work_order, status)


@frappe.whitelist()
def close_work_order(work_order, status):
	from erpnext.manufacturing.doctype.work_order import work_order as native

	_check_work_order_write(work_order)
	return native.close_work_order(work_order, status)


@frappe.whitelist()
def make_stock_reservation_entries(doc, items=None, is_transfer=True, notify=False):
	from erpnext.manufacturing.doctype.work_order import work_order as native

	_check_work_order_write(reservation_doc=doc)
	return native.make_stock_reservation_entries(doc, items=items, is_transfer=is_transfer, notify=notify)


@frappe.whitelist()
def cancel_stock_reservation_entries(doc, sre_list):
	from erpnext.manufacturing.doctype.work_order import work_order as native

	_check_work_order_write(reservation_doc=doc)
	return native.cancel_stock_reservation_entries(doc, sre_list)
