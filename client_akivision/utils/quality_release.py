"""Quarantine receipts and quantity-bounded native Material Transfer releases."""
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt

from client_akivision.utils.auto_draft_origin import prepare_generated_draft
from client_akivision.utils.stock_movement import set_classification

EPSILON = 0.000001
AVAILABLE_STOCK_STATE = "Available"
_LOCKED_RELEASE = object()


def requires_available_sales_stock(doctype, is_return):
	return doctype in ("Delivery Note", "Sales Invoice") and not is_return


def enabled(company):
	return bool(company and frappe.get_meta("Company").has_field("custom_aki_quality_hold")
		and frappe.get_cached_value("Company", company, "custom_aki_quality_hold"))


def state(warehouse):
	if not warehouse or not frappe.get_meta("Warehouse").has_field("custom_aki_stock_state"):
		return AVAILABLE_STOCK_STATE
	return frappe.get_cached_value("Warehouse", warehouse, "custom_aki_stock_state") or AVAILABLE_STOCK_STATE


def warehouse_allowed(warehouse, company, expected=None):
	wh = frappe.get_doc("Warehouse", warehouse)
	wh.check_permission("read")
	if wh.company != company or wh.is_group or wh.disabled or (expected and state(warehouse) != expected):
		frappe.throw(_("Select an enabled leaf warehouse with the required company and quality state."))
	from client_akivision.utils import access_policy
	if not access_policy.matches("Warehouse", warehouse):
		frappe.throw(_("You do not have permission to operate in this warehouse."), frappe.PermissionError)


def quarantine_receipt(doc):
	return enabled(doc.company) and not doc.get("is_return") and (
		doc.doctype == "Purchase Receipt" or (doc.doctype == "Stock Entry" and doc.purpose in ("Manufacture", "Material Receipt")))


def validate_receipt(doc, method=None):
	if not quarantine_receipt(doc):
		return
	count = 0
	checked = set()
	for row in doc.items:
		if not frappe.get_cached_value("Item", row.item_code, "is_stock_item"):
			continue
		if doc.doctype == "Stock Entry" and not row.t_warehouse:
			continue
		if doc.doctype == "Stock Entry" and doc.purpose == "Manufacture" and not row.is_finished_item:
			# Scrap/by-products must also remain quarantined, but are inspected separately.
			pass
		warehouse = row.warehouse if doc.doctype == "Purchase Receipt" else row.t_warehouse
		if warehouse not in checked:
			warehouse_allowed(warehouse, doc.company, "Quarantine")
			checked.add(warehouse)
		if doc.doctype == "Purchase Receipt" and flt(row.get("rejected_qty")):
			frappe.throw(_("Receive all quantities into quarantine; record rejection during inspection."))
		count += 1
	doc.custom_aki_quarantine_receipt = int(bool(count))


def get_quarantine_warehouse(company):
	default = frappe.get_cached_value("Company", company, "custom_aki_quarantine_warehouse")
	if not default:
		frappe.throw(_("Configure the company quarantine warehouse first."))
	return default


def receipt_destination(warehouse, default, *, company=None):
	if warehouse and company and frappe.get_cached_value("Warehouse", warehouse, "company") != company:
		return warehouse  # Preserve an invalid choice for the warehouse validator.
	return default if state(warehouse) == AVAILABLE_STOCK_STATE else warehouse


def prepare_receipt(doc, method=None, *, rows=None):
	if not quarantine_receipt(doc):
		return
	default = get_quarantine_warehouse(doc.company)
	manufacture = doc.doctype == "Stock Entry" and doc.purpose == "Manufacture"
	if manufacture and doc.to_warehouse:
		doc.to_warehouse = receipt_destination(doc.to_warehouse, default, company=doc.company)
	if rows is None:
		rows = doc.items or []
	for row in rows:
		if not frappe.get_cached_value("Item", row.item_code, "is_stock_item"):
			continue
		if doc.doctype == "Purchase Receipt":
			row.warehouse = receipt_destination(row.warehouse, default)
		elif manufacture and row.t_warehouse:
			fallback = doc.to_warehouse if doc.work_order and row.is_finished_item else None
			row.t_warehouse = receipt_destination(row.t_warehouse, fallback or default, company=doc.company)
		elif doc.purpose == "Material Receipt":
			target = row.t_warehouse or doc.to_warehouse
			if target and state(target) == AVAILABLE_STOCK_STATE:
				row.t_warehouse = default


def work_order_sources(doc):
	"""Yield the warehouse and originating field used by native issue and backflush documents."""
	materials = [row for row in doc.required_items if flt(row.required_qty) > 0]
	uses_wip = not doc.skip_transfer or doc.from_wip_warehouse
	wip = doc.wip_warehouse if uses_wip else None
	if wip and not doc.track_semi_finished_goods:
		yield wip, "wip", None

	operations = doc.get("operations") or []
	by_job_card = doc.track_semi_finished_goods or (
		operations and not doc.skip_transfer and doc.transfer_material_against == "Job Card"
	)
	if not by_job_card:
		if not (doc.skip_transfer and wip):
			for row in materials:
				if doc.skip_transfer or row.include_item_in_manufacturing:
					yield row.source_warehouse or doc.source_warehouse, "material", row
		return

	# JobCard.get_required_items matches either operation name or operation row number.
	by_operation, by_index = defaultdict(dict), defaultdict(dict)
	for row in materials:
		if row.operation:
			by_operation[row.operation][row.idx] = row
		if row.operation_row_id:
			by_index[row.operation_row_id][row.idx] = row
	for op in operations:
		rows = by_operation[op.operation] | by_index[op.idx]
		if not rows:
			continue
		header_source = (doc.source_warehouse, "header", None)
		source = (op.source_warehouse, "op_source", op) if op.source_warehouse else header_source
		if uses_wip:
			job_wip = (wip, "wip", None) if wip else (op.wip_warehouse, "op_wip", op)
		else:
			job_wip = header_source if doc.source_warehouse else source
		skip_issue = doc.track_semi_finished_goods and op.skip_material_transfer
		if not skip_issue or op.backflush_from_wip_warehouse:
			yield job_wip
		if skip_issue and op.backflush_from_wip_warehouse:
			continue
		if source[0]:
			yield source
		else:
			for row in rows.values():
				if skip_issue and not row.source_warehouse:
					yield job_wip
				else:
					yield row.source_warehouse, "material", row


def held_source_message(warehouse, field, row):
	warehouse = frappe.utils.escape_html(warehouse)
	if field == "material":
		return _("Row {0} ({1}): {2} is held stock. Select an available source warehouse.").format(
			row.idx, frappe.utils.escape_html(row.item_code), warehouse
		)
	if field == "wip":
		return _("WIP warehouse {0} holds restricted stock. Select an available warehouse.").format(warehouse)
	if field == "header":
		return _("Job cards use the work order source warehouse {0}. Select an available source warehouse.").format(warehouse)
	if field == "op_wip":
		return _("Operation {0} ({1}) uses WIP warehouse {2}. Select an available WIP warehouse.").format(
			row.idx, frappe.utils.escape_html(row.operation), warehouse
		)
	return _("Operation {0} ({1}) uses source warehouse {2}. Select an available source warehouse.").format(
		row.idx, frappe.utils.escape_html(row.operation), warehouse
	)


def validate_work_order_sources(doc, method=None):
	if not frappe.get_meta("Warehouse").has_field("custom_aki_stock_state"):
		return
	sources = list(work_order_sources(doc))
	warehouses = {warehouse for warehouse, _field, _row in sources if warehouse}
	if not warehouses:
		return
	held = set(
		frappe.get_all(
			"Warehouse",
			filters={
				"company": doc.company,
				"name": ["in", list(warehouses)],
				"custom_aki_stock_state": ["in", ["Quarantine", "Rejected"]],
			},
			pluck="name",
		)
	)
	problems = dict.fromkeys(held_source_message(wh, field, row) for wh, field, row in sources if wh in held)
	if problems:
		frappe.throw("<br>".join(problems))


def source_details(qi, lock=False):
	if qi.reference_type not in ("Purchase Receipt", "Stock Entry") or not qi.get("custom_aki_source_row"):
		frappe.throw(_("Select the exact quarantine receipt item."))
	if balance := locked_inspection_source(qi):
		source, row, returned = balance[:3]
		warehouse, qty = _source_item_quantity(qi, source, row)
		return source, row, warehouse, qty - flt(returned)
	source = frappe.get_doc(qi.reference_type, qi.reference_name, for_update=lock)
	row = next((r for r in source.items if r.name == qi.custom_aki_source_row), None)
	warehouse, qty = _source_item_quantity(qi, source, row)
	return source, row, warehouse, qty - flt(returned_quantities(source, (row.name,)).get(row.name))


def _source_item_quantity(qi, source, row):
	if source.docstatus != 1 or not source.get("custom_aki_quarantine_receipt") or not row or source.company != qi.company or row.item_code != qi.item_code:
		frappe.throw(_("The inspection must reference a submitted quarantine receipt item in the same company."))
	warehouse = row.warehouse if source.doctype == "Purchase Receipt" else row.t_warehouse
	if not warehouse or state(warehouse) != "Quarantine":
		frappe.throw(_("The source item is not in a quarantine warehouse."))
	qty = flt(row.stock_qty if source.doctype == "Purchase Receipt" else row.transfer_qty)
	return warehouse, qty


def returned_quantities(source, rows, *, lock=False):
	if source.doctype != "Purchase Receipt":
		return {}
	return dict(frappe.db.sql("""SELECT i.purchase_receipt_item, SUM(ABS(i.stock_qty))
		FROM `tabPurchase Receipt Item` i JOIN `tabPurchase Receipt` p ON p.name=i.parent
		WHERE p.docstatus=1 AND p.is_return=1 AND p.return_against=%s AND i.purchase_receipt_item IN %s
		GROUP BY i.purchase_receipt_item""" + (" FOR UPDATE" if lock else ""), (source.name, rows)))


def inspected_quantities(source, rows, *, lock=False):
	return dict(frappe.db.sql("""SELECT custom_aki_source_row, SUM(custom_inspection_qty)
		FROM `tabQuality Inspection` WHERE reference_type=%s AND reference_name=%s AND docstatus=1
		AND custom_aki_source_row IN %s GROUP BY custom_aki_source_row""" + (" FOR UPDATE" if lock else ""),
		(source.doctype, source.name, rows)))


_LOCKED_INSPECTION = object()


def use_locked_inspection_source(draft, source, row, returned, inspected, checked_warehouses):
	"""Reuse balances read under the receipt lock when inserting a new draft."""
	draft.flags.aki_locked_inspection = (
		_LOCKED_INSPECTION, source, row, returned, inspected, frappe.session.user, checked_warehouses,
	)


def locked_inspection_source(doc):
	balance = doc.flags.get("aki_locked_inspection")
	if (
		doc.is_new() and doc.docstatus == 0 and isinstance(balance, tuple) and len(balance) == 7
		and balance[0] is _LOCKED_INSPECTION and balance[5] == frappe.session.user
		and (doc.reference_type, doc.reference_name, doc.custom_aki_source_row)
		== (balance[1].doctype, balance[1].name, balance[2].name)
	):
		return balance[1:]


def validate_inspection(doc, method=None):
	if not doc.get("custom_aki_source_row"):
		return
	if balance := locked_inspection_source(doc):
		source, row, returned, previous, _user, checked_warehouses = balance
		warehouse, qty = _source_item_quantity(doc, source, row)
		qty -= flt(returned)
	else:
		source, row, warehouse, qty = source_details(doc, lock=True)
		previous = frappe.db.sql("""SELECT COALESCE(SUM(custom_inspection_qty),0) FROM `tabQuality Inspection`
			WHERE docstatus=1 AND reference_type=%s AND reference_name=%s AND custom_aki_source_row=%s AND name!=%s FOR UPDATE""",
			(doc.reference_type, doc.reference_name, row.name, doc.name or ""))[0][0]
		checked_warehouses = ()
	source.check_permission("read")
	if warehouse not in checked_warehouses:
		warehouse_allowed(warehouse, source.company, "Quarantine")
	inspected, accepted, rejected = (flt(doc.get(f)) for f in ("custom_inspection_qty", "custom_accepted_qty", "custom_rejected_qty"))
	if inspected <= 0 or accepted < 0 or rejected < 0 or accepted + rejected > inspected + EPSILON:
		frappe.throw(_("Inspection quantities must be positive and accepted plus rejected cannot exceed inspected quantity."))
	if flt(previous) + inspected > qty + EPSILON:
		frappe.throw(_("Inspection quantity exceeds the uninspected receipt balance."))
	if doc.docstatus == 1 and abs(accepted + rejected - inspected) > EPSILON:
		frappe.throw(_("Classify all inspected quantities before submitting the inspection."))
	if doc.docstatus == 1 and source.get("custom_akivision_sample_loan_doctype") == "Sample Loan In" and (
		row.get("custom_aki_sample_body_no") or frappe.get_cached_value("Item", row.item_code, "has_serial_no")
	):
		# Older receipts may group several native serials on one row. Each result still counts whole units.
		if round(inspected) < 1 or any(abs(q - round(q)) > EPSILON for q in (inspected, accepted, rejected)):
			frappe.throw(_("Classify a numbered sample as one whole unit, either accepted or rejected."))
	if rejected and not doc.get("custom_rejection_reason"):
		frappe.throw(_("A rejection reason is required."))
	if accepted and any(r.status == "Rejected" for r in doc.get("readings", [])):
		frappe.throw(_("Rejected inspection readings cannot release accepted quantities."))
	doc.child_row_reference = row.name
	doc.status = "Pending" if accepted + rejected < inspected else "Accepted" if accepted else "Rejected"


def used_release(qi, kind, exclude="", *, lock=True):
	return flt(frappe.db.sql(f"""SELECT COALESCE(SUM(i.transfer_qty),0) FROM `tabStock Entry Detail` i
		JOIN `tabStock Entry` s ON s.name=i.parent WHERE s.docstatus=1 AND s.custom_quality_inspection=%s
		AND i.custom_aki_release_kind=%s AND s.name!=%s {"FOR UPDATE" if lock else ""}""", (qi, kind, exclude))[0][0])


def released_quantities(inspection, *, lock=True, exclude=""):
	accepted, rejected = frappe.db.sql(f"""SELECT
		SUM(CASE WHEN i.custom_aki_release_kind='Accepted' THEN i.transfer_qty END),
		SUM(CASE WHEN i.custom_aki_release_kind='Rejected' THEN i.transfer_qty END)
		FROM `tabStock Entry Detail` i JOIN `tabStock Entry` s ON s.name=i.parent
		WHERE s.docstatus=1 AND s.custom_quality_inspection=%s AND s.name!=%s
		{"FOR UPDATE" if lock else ""}""", (inspection, exclude or ""))[0]
	return {kind: qty for kind, qty in (("Accepted", accepted), ("Rejected", rejected)) if qty is not None}


def locked_release_source(doc):
	context = doc.flags.get("aki_locked_release")
	if (
		isinstance(context, tuple) and len(context) == 5 and context[0] is _LOCKED_RELEASE
		and doc.is_new() and doc.docstatus == 0 and context[1] == frappe.session.user
		and doc.get("purpose") == "Material Transfer" and doc.company == context[2].company
		and doc.get("custom_quality_inspection") == context[2].name
	):
		return context[2:]


def validate_transfer(doc, method=None):
	if doc.doctype == "Stock Entry":
		validate_receipt(doc)
		used = {"Accepted": 0.0, "Rejected": 0.0}
		qi = None
		for row in doc.items:
			if not row.s_warehouse or state(row.s_warehouse) == "Available":
				if row.get("custom_aki_release_kind") or (doc.get("custom_quality_inspection") and (row.get("custom_aki_sample_origin") or row.get("custom_aki_sample_body_no"))):
					frappe.throw(_("A quality release must originate in quarantine."))
				continue
			if state(row.s_warehouse) == "Rejected" and doc.get("custom_akivision_sample_loan_doctype") == "Sample Loan In Return":
				from client_akivision.utils.sample_custody import trusted_stock_entry
				if row.get("custom_aki_sample_origin") and trusted_stock_entry(doc):
					continue
			if state(row.s_warehouse) != "Quarantine" or doc.purpose != "Material Transfer" or not doc.get("custom_quality_inspection"):
				frappe.throw(_("Held stock can only leave quarantine through an inspected quality release."))
			if qi is None:
				if locked := locked_release_source(doc):
					qi, (source, source_row, warehouse, _source_qty), released = locked
					qi.check_permission("read")
				else:
					qi = frappe.get_doc("Quality Inspection", doc.custom_quality_inspection)
					qi.check_permission("read")
					source, source_row, warehouse, _source_qty = source_details(qi, lock=True)
					qi = frappe.get_doc("Quality Inspection", qi.name, for_update=True)
					released = released_quantities(qi.name, exclude=doc.name)
				if qi.docstatus != 1 or qi.company != doc.company:
					frappe.throw(_("Select a submitted quality inspection from this company."))
				origin = sample_release_origin(source, source_row)
			kind = row.get("custom_aki_release_kind")
			if kind not in used or row.item_code != qi.item_code or row.s_warehouse != warehouse or row.get("custom_aki_source_row") != source_row.name:
				frappe.throw(_("Release source, item and inspection must match."))
			if row.get("custom_aki_sample_origin") and row.custom_aki_sample_origin != origin:
				frappe.throw(_("The sample origin must match the inspected receipt row."))
			if origin:
				from client_akivision.utils.supply_stock import lock_company
				lock_company(doc.company)
				row.custom_aki_sample_origin = origin
				target = frappe.db.get_value("Sample Loan In Item", origin, "loan_warehouse")
				if kind == "Accepted" and row.t_warehouse != target:
					frappe.throw(_("Release accepted samples to their designated sample warehouse."))
			row.custom_aki_sample_body_no = source_row.get("custom_aki_sample_body_no")
			if row.custom_aki_sample_body_no and abs(flt(row.transfer_qty) - 1) > EPSILON:
				frappe.throw(_("Enter each numbered sample once, with a quantity of one."))
			if source.doctype == "Purchase Receipt" and kind == "Accepted":
				from client_akivision.utils.sample_loan_settings import check_sales_warehouse
				check_sales_warehouse(doc.company, row.t_warehouse)
			warehouse_allowed(row.s_warehouse, doc.company, "Quarantine")
			warehouse_allowed(row.t_warehouse, doc.company, "Available" if kind == "Accepted" else "Rejected")
			from client_akivision.utils.purchase_receiving_automation import GENERATED

			awaiting_identifiers = (
				doc.docstatus == 0 and doc.get(GENERATED)
				and not (row.serial_no or row.batch_no or row.serial_and_batch_bundle)
			)
			if not frappe.flags.aki_building_quality_release and not awaiting_identifiers:
				validate_serial_batch_source(row, source_row, doc)
			used[kind] += flt(row.transfer_qty)
			limit = flt(qi.get("custom_accepted_qty" if kind == "Accepted" else "custom_rejected_qty"))
			if used[kind] <= 0 or used[kind] + flt(released.get(kind)) > limit + EPSILON:
				frappe.throw(_("Release quantity exceeds the remaining inspection allowance."))
	elif requires_available_sales_stock(doc.doctype, doc.get("is_return")):
		for row in doc.get("items", []) + doc.get("packed_items", []):
			if doc.docstatus == 1 and doc.get("custom_auto_fulfilment") and row.get("warehouse"):
				from client_akivision.utils.sample_loan_settings import check_sales_warehouse
				check_sales_warehouse(doc.company, row.warehouse)
			if row.get("warehouse") and state(row.warehouse) != AVAILABLE_STOCK_STATE:
				frappe.throw(_("Quarantine and rejected stock cannot be sold."))
	elif doc.doctype == "Stock Reservation Entry":
		warehouse_allowed(doc.warehouse, doc.company, "Available")
		if doc.get("voucher_type") == "Sales Order":
			from client_akivision.utils.sample_loan_settings import check_sales_warehouse
			check_sales_warehouse(doc.company, doc.warehouse)
	elif doc.doctype == "Purchase Invoice" and enabled(doc.company) and doc.get("update_stock"):
		frappe.throw(_("Use a quarantine Purchase Receipt before invoicing in this company."))


def before_cancel(doc, method=None):
	if doc.doctype == "Quality Inspection" and doc.get("custom_aki_source_row"):
		if used_release(doc.name, "Accepted") or used_release(doc.name, "Rejected"):
			frappe.throw(_("Cancel quality releases before cancelling their inspection."))
	elif doc.get("custom_aki_quarantine_receipt"):
		if frappe.db.exists("Quality Inspection", {"reference_type": doc.doctype, "reference_name": doc.name, "docstatus": 1}):
			frappe.throw(_("Cancel inspections before cancelling their quarantine receipt."))


@frappe.whitelist()
def make_inspection(source_type, source_name, source_row):
	from client_akivision.utils.purchase_receiving_automation import existing_draft

	if source_type in ("Purchase Receipt", "Stock Entry"):
		receipt = frappe.get_doc(source_type, source_name)
		receipt.check_permission("read")
		frappe.has_permission("Quality Inspection", "create", throw=True)
		if draft := existing_draft(receipt, source_row):
			return draft.as_dict()
	qi = build_inspection(source_type, source_name, source_row)
	if not qi:
		frappe.throw(_("This receipt item has no uninspected quantity remaining."))
	return prepare_generated_draft(qi.as_dict())


def build_inspection(source_type, source_name, source_row):
	if source_type not in ("Purchase Receipt", "Stock Entry"):
		frappe.throw(_("Unsupported quality receipt type."))
	source = frappe.get_doc(source_type, source_name)
	source.check_permission("read")
	row = next((r for r in source.items if r.name == source_row), None)
	if not row: frappe.throw(_("Receipt item not found."))
	rows = (row.name,)
	return build_inspection_for_row(source, row, returned=returned_quantities(source, rows).get(row.name),
		inspected=inspected_quantities(source, rows).get(row.name))


def build_inspection_for_row(source, row, *, returned, inspected, checked_warehouses=None):
	source.check_permission("read")
	frappe.has_permission("Quality Inspection", "create", throw=True)
	qi = frappe.new_doc("Quality Inspection")
	qi.update({"reference_type": source.doctype, "reference_name": source.name, "item_code": row.item_code,
		"company": source.company, "custom_aki_source_row": row.name, "child_row_reference": row.name,
		"inspection_type": "Incoming" if source.doctype == "Purchase Receipt" else "In Process", "inspected_by": frappe.session.user})
	warehouse, quantity = _source_item_quantity(qi, source, row)
	if checked_warehouses is None or warehouse not in checked_warehouses:
		warehouse_allowed(warehouse, source.company, "Quarantine")
		if checked_warehouses is not None:
			checked_warehouses.add(warehouse)
	qi.custom_inspection_qty = max(quantity - flt(returned) - flt(inspected), 0)
	if qi.custom_inspection_qty <= EPSILON:
		return None
	qi.sample_size = qi.custom_inspection_qty
	return qi


def sample_release_origin(source, row):
	if source.get("custom_akivision_sample_loan_doctype") != "Sample Loan In":
		return None
	if row.get("custom_aki_sample_origin"):
		return row.custom_aki_sample_origin
	# A historic receipt could combine multiple original loan rows.
	from client_akivision.utils.sample_custody import voucher_line
	loan = frappe.get_doc("Sample Loan In", source.custom_akivision_sample_loan_doc)
	candidates = [r for r in loan.items if r.item_code == row.item_code and voucher_line(loan, r).name == row.name]
	if len(candidates) != 1:
		frappe.throw(_("Reconcile the original stock voucher for the inspected sample row {0}.").format(row.idx))
	return candidates[0].name


@frappe.whitelist()
def sample_release_defaults(inspection):
	qi = frappe.get_doc("Quality Inspection", inspection)
	qi.check_permission("read")
	frappe.has_permission("Stock Entry", "create", throw=True)
	source, row, warehouse, _qty = source_details(qi)
	warehouse_allowed(warehouse, qi.company, "Quarantine")
	origin = sample_release_origin(source, row)
	if not origin:
		return {}
	target = frappe.db.get_value("Sample Loan In Item", origin, "loan_warehouse")
	rejected = frappe.get_cached_value("Company", qi.company, "custom_aki_rejected_warehouse")
	# Only present destinations this operator can read. Submission checks the chosen movements again.
	visible = frappe.get_list("Warehouse", filters={"name": ["in", [w for w in (target, rejected) if w]]}, pluck="name")
	return {"accepted_warehouse": target if target in visible else None,
		"rejected_warehouse": rejected if rejected in visible else None, "is_sample": True}


@frappe.whitelist()
def make_release(inspection, accepted_qty=0, rejected_qty=0, accepted_warehouse=None, rejected_warehouse=None):
	from client_akivision.utils.purchase_receiving_automation import existing_draft

	qi = frappe.get_doc("Quality Inspection", inspection)
	qi.check_permission("read")
	frappe.has_permission("Stock Entry", "create", throw=True)
	if draft := existing_draft(qi):
		return draft.as_dict()
	entry = build_release(inspection, accepted_qty, rejected_qty, accepted_warehouse, rejected_warehouse)
	return prepare_generated_draft(entry.as_dict())


def build_release(inspection, accepted_qty, rejected_qty, accepted_warehouse, rejected_warehouse):
	qi = frappe.get_doc("Quality Inspection", inspection)
	return _build_release(qi, accepted_qty, rejected_qty, accepted_warehouse, rejected_warehouse)


def _build_release(qi, accepted_qty, rejected_qty, accepted_warehouse, rejected_warehouse, *, locked=None):
	qi.check_permission("read")
	frappe.has_permission("Stock Entry", "create", throw=True)
	details = locked[0] if locked else source_details(qi)
	source, row, warehouse, _source_qty = details
	origin = sample_release_origin(source, row)
	if origin:
		target = frappe.db.get_value("Sample Loan In Item", origin, "loan_warehouse")
		if accepted_warehouse and accepted_warehouse != target:
			frappe.throw(_("Release accepted samples to their designated sample warehouse."))
		accepted_warehouse = target
		rejected_warehouse = rejected_warehouse or frappe.get_cached_value("Company", qi.company, "custom_aki_rejected_warehouse")
	entry = frappe.new_doc("Stock Entry")
	entry.update({"stock_entry_type": "Material Transfer", "purpose": "Material Transfer", "company": qi.company, "custom_quality_inspection": qi.name})
	if locked:
		entry.flags.aki_locked_release = (_LOCKED_RELEASE, frappe.session.user, qi, details, locked[1])
	for kind, qty, target in (("Accepted", accepted_qty, accepted_warehouse), ("Rejected", rejected_qty, rejected_warehouse)):
		qty = flt(qty)
		if qty < 0: frappe.throw(_("Release quantity cannot be negative."))
		if not qty: continue
		entry.append("items", {"item_code": qi.item_code, "s_warehouse": warehouse, "t_warehouse": target,
			"qty": qty, "transfer_qty": qty, "uom": row.stock_uom, "stock_uom": row.stock_uom, "conversion_factor": 1,
			"custom_aki_source_row": row.name, "custom_aki_release_kind": kind})
		if origin:
			sample = frappe.db.get_value("Sample Loan In Item", origin, ["serial_no", "batch_no"], as_dict=True)
			entry.items[-1].update(dict(custom_aki_sample_origin=origin, serial_no=sample.serial_no, batch_no=sample.batch_no,
				use_serial_batch_fields=int(bool(sample.serial_no or sample.batch_no))))
	if not entry.items: frappe.throw(_("Enter a positive release quantity."))
	previous = frappe.flags.aki_building_quality_release
	try:
		frappe.flags.aki_building_quality_release = True
		validate_transfer(entry)
	finally:
		frappe.flags.aki_building_quality_release = previous
	set_classification(entry)
	return entry


def validate_warehouse(doc, method=None):
	old = doc.get_doc_before_save()
	if old and (old.get("custom_aki_stock_state") or "Available") != (doc.get("custom_aki_stock_state") or "Available"):
		frappe.only_for("System Manager")
		if frappe.db.exists("Stock Ledger Entry", {"warehouse": doc.name}):
			frappe.throw(_("Do not reclassify a warehouse with stock history. Create a separate quality warehouse."))


def guard_return(doc, method=None):
	if doc.doctype != "Purchase Receipt" or not doc.get("is_return") or not doc.get("return_against"):
		return
	frappe.db.sql("SELECT name FROM `tabPurchase Receipt` WHERE name=%s FOR UPDATE", doc.return_against)
	for row in doc.items:
		if row.get("warehouse") and state(row.warehouse) == "Quarantine":
			# Do not return quantities already committed to submitted inspections.
			inspected = frappe.db.sql("""SELECT COALESCE(SUM(custom_inspection_qty),0) FROM `tabQuality Inspection`
				WHERE docstatus=1 AND reference_type='Purchase Receipt' AND reference_name=%s AND custom_aki_source_row=%s FOR UPDATE""",
				(doc.return_against, row.purchase_receipt_item))[0][0]
			if inspected:
				frappe.throw(_("Cancel or resolve submitted inspections before returning their quarantine receipt."))


def validate_serial_batch_source(row, source_row, doc):
	props = frappe.get_cached_value("Item", row.item_code, ["has_serial_no", "has_batch_no"], as_dict=True)
	if not props.has_serial_no and not props.has_batch_no: return
	def identities(item):
		if item.get("serial_and_batch_bundle"):
			return frappe.get_all("Serial and Batch Entry", filters={"parent": item.serial_and_batch_bundle},
				fields=["serial_no", "batch_no", "qty"])
		serials = (item.get("serial_no") or "").splitlines()
		return [frappe._dict(serial_no=sn, batch_no=item.get("batch_no"), qty=1) for sn in serials] if serials else [frappe._dict(batch_no=item.get("batch_no"), qty=item.get("transfer_qty") or item.get("stock_qty"))]
	allowed = identities(source_row)
	selected = identities(row)
	if props.has_serial_no:
		serials = {r.serial_no for r in allowed if r.get("serial_no")}
		if any(not r.get("serial_no") or r.serial_no not in serials for r in selected):
			frappe.throw(_("Select serial numbers from the inspected receipt item."))
	if props.has_batch_no:
		batches = {r.batch_no for r in allowed if r.get("batch_no")}
		if any(not r.get("batch_no") or r.batch_no not in batches for r in selected):
			frappe.throw(_("Select batches from the inspected receipt item."))


@frappe.whitelist()
def company_quality_mode(company):
	frappe.get_doc("Company", company).check_permission("read")
	return {"quarantine": enabled(company)}


def outstanding_notice_qty(purchase_order, purchase_order_item, exclude="", notice="", *, lock=False):
	lock_clause = "FOR UPDATE" if lock else ""
	return flt(frappe.db.sql(f"""SELECT COALESCE(SUM(GREATEST(i.received_qty-COALESCE(
		(SELECT SUM(r.stock_qty / COALESCE(NULLIF(poi.conversion_factor,0),1)) FROM `tabPurchase Receipt Item` r
		JOIN `tabPurchase Receipt` p ON p.name=r.parent JOIN `tabPurchase Order Item` poi ON poi.name=r.purchase_order_item
		WHERE p.docstatus=1 AND p.is_return=0 AND p.custom_receiving_notice=n.name AND r.purchase_order_item=i.purchase_order_item
		{lock_clause}),0),0)),0)
		FROM `tabPurchase Receiving Notice Item` i JOIN `tabPurchase Receiving Notice` n ON n.name=i.parent
		WHERE n.docstatus=1 AND n.purchase_order=%s AND i.purchase_order_item=%s AND n.name!=%s AND (%s='' OR n.name=%s)
		{lock_clause}""",
		(purchase_order, purchase_order_item, exclude, notice, notice))[0][0])


@frappe.whitelist()
def make_quarantine_receipt(purchase_order=None, receiving_notice=None):
	from client_akivision.utils import purchase_receiving_automation as automation

	if purchase_order and not receiving_notice:
		order = frappe.get_doc("Purchase Order", purchase_order)
		order.check_permission("read")
		if automation.direct_order(order):
			if draft := automation.existing_draft(order):
				draft.apply_fieldlevel_read_permissions()
				return draft.as_dict()
			frappe.throw(_("No direct receipt draft is available. Check the purchase order and retry preparation there."))
		receiving_notice = automation.open_notice_for_order(order)

	if receiving_notice:
		notice = frappe.get_doc("Purchase Receiving Notice", receiving_notice)
		notice.check_permission("read")
		frappe.has_permission("Purchase Receipt", "create", throw=True)
		if draft := automation.existing_draft(notice):
			draft.apply_fieldlevel_read_permissions()
			return draft.as_dict()
	doc = build_quarantine_receipt(purchase_order, receiving_notice)
	if not doc.items:
		frappe.throw(_("No unreceived notice quantities remain."))
	return prepare_generated_draft(doc.as_dict())


def build_quarantine_receipt(purchase_order=None, receiving_notice=None, *, locked_source=None, locked_order_rows=None):
	from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt_from_order
	from client_akivision.utils import purchase_receiving_automation as automation

	frappe.has_permission("Purchase Receipt", "create", throw=True)
	locked_order = locked_source if locked_source and locked_source.doctype == "Purchase Order" else None
	notice = locked_source if locked_source and locked_source.doctype == "Purchase Receiving Notice" else None
	notice = notice or (frappe.get_doc("Purchase Receiving Notice", receiving_notice) if receiving_notice else None)
	if notice:
		purchase_order = notice.purchase_order
	po = locked_order or frappe.get_doc("Purchase Order", purchase_order, for_update=bool(notice))
	automated = bool(notice or automation.enabled(po.company) or automation.direct_order(po))
	if automated:
		if not (locked_order or notice):
			po = frappe.get_doc("Purchase Order", purchase_order, for_update=True)
		if notice and not locked_source:
			notice = frappe.get_doc("Purchase Receiving Notice", notice.name, for_update=True)
		if po.docstatus != 1 or po.status in ("Closed", "Cancelled", "On Hold"):
			frappe.throw(_("采购订单必须已提交且未关闭"))
	po.check_permission("read")
	if notice:
		notice.check_permission("read")
		automation.require_notice_route(po)
		if notice.docstatus != 1:
			frappe.throw(_("Submit the receiving notice first."))
	if not enabled(po.company):
		frappe.throw(_("Quarantine receipt processing is not enabled for this company."))
	doc = make_purchase_receipt_from_order(po)
	if automated:
		unreceived = {row.name: max(flt(row.qty) - flt(row.received_qty), 0) for row in po.items}
		for row in doc.items:
			row.qty = min(flt(row.qty), unreceived.get(row.purchase_order_item, 0))
	if notice:
		limits = {r.purchase_order_item: flt(r.received_qty) for r in notice.items}
		doc.custom_receiving_notice = notice.name
		received = _notice_receipt_quantities(notice.name, {row.purchase_order_item for row in doc.items})
		for row in list(doc.items):
			used = flt(received.get(row.purchase_order_item))
			remaining = limits.get(row.purchase_order_item,0) - used / (flt(row.conversion_factor) or 1)
			row.qty = min(flt(row.qty), remaining)
			if row.qty <= 0:
				doc.remove(row)
			else:
				row.received_qty = row.qty
	elif automated:
		noticed = automation.noticed_order_items({po.name})
		stock_rows = None
		if automation.direct_order(po):
			stock_rows = locked_order_rows if locked_order and locked_order_rows is not None else automation.stock_order_rows(po)
		if stock_rows is not None:
			doc.set_warehouse = get_quarantine_warehouse(po.company)
		for row in list(doc.items):
			if (row.purchase_order_item in noticed or flt(row.qty) <= 0
				or (stock_rows is not None and row.purchase_order_item not in stock_rows)):
				doc.remove(row)
			else:
				row.received_qty = row.qty
				if stock_rows is not None:
					row.warehouse = doc.set_warehouse
		if noticed and not doc.items:
			frappe.throw(_("These purchase order items already receive against notices. Open the notice for this arrival."))
	if doc.items:
		prepare_receipt(doc)
		if automated:
			doc.run_method("calculate_taxes_and_totals")
	return doc


def _notice_receipt_quantities(notice, items, exclude=""):
	items = sorted(item for item in items if item)
	if not items:
		return {}
	keys = " UNION ALL ".join(f"SELECT {index} AS row_index, %s AS source_row" for index, _ in enumerate(items))
	return {items[index]: qty for index, qty in frappe.db.sql(
		f"""SELECT k.row_index, SUM(i.stock_qty) FROM `tabPurchase Receipt Item` i
		JOIN `tabPurchase Receipt` p ON p.name=i.parent
		JOIN ({keys}) k ON i.purchase_order_item=k.source_row
		WHERE p.docstatus<2 AND p.is_return=0 AND p.custom_receiving_notice=%s
		AND i.purchase_order_item IN %s AND p.name!=%s GROUP BY k.row_index FOR UPDATE""",
		(*items, notice, tuple(items), exclude),
	)}


def validate_notice_receipt(doc, method=None):
	from client_akivision.utils import purchase_receiving_automation as automation

	if doc.doctype != "Purchase Receipt" or doc.is_return or not doc.get("custom_receiving_notice"):
		return
	if not doc.get(automation.GENERATED) and not quarantine_receipt(doc):
		return
	automation.lock_purchase_orders({row.purchase_order for row in doc.items})
	notice = frappe.get_doc("Purchase Receiving Notice", doc.custom_receiving_notice, for_update=True)
	notice.check_permission("read")
	if notice.docstatus != 1 or notice.company != doc.company or notice.supplier != doc.supplier:
		frappe.throw(_("The receiving notice must match the submitted receipt's company and supplier."))
	limits = {r.purchase_order_item: flt(r.received_qty) for r in notice.items}
	consumed = {}
	items = {row.purchase_order_item for row in doc.items if row.purchase_order_item in limits}
	used_totals = _notice_receipt_quantities(notice.name, items, doc.name or "")
	factors = dict(frappe.db.get_values(
		"Purchase Order Item", {"name": ["in", sorted(items)]}, ["name", "conversion_factor"], for_update=True,
	)) if items else {}
	for row in doc.items:
		if row.purchase_order != notice.purchase_order or row.purchase_order_item not in limits:
			frappe.throw(_("Receipt items must belong to the receiving notice."))
		factor = flt(factors.get(row.purchase_order_item) if row.purchase_order_item in factors else
			frappe.db.get_value("Purchase Order Item", row.purchase_order_item, "conversion_factor")) or 1
		consumed[row.purchase_order_item] = consumed.get(row.purchase_order_item, 0) + flt(row.stock_qty) / factor
		used = flt(used_totals.get(row.purchase_order_item)) / factor
		if used + consumed[row.purchase_order_item] > limits[row.purchase_order_item] + EPSILON:
			frappe.throw(_("Receipt quantity exceeds the receiving notice balance."))
