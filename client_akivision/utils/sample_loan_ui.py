"""Permission-scoped Link choices for the two sample forms and their returns."""

import frappe
from frappe import _
from frappe.database.query import Engine
from frappe.desk.reportview import get_match_cond
from frappe.permissions import get_allowed_docs_for_doctype, get_user_permissions
from frappe.query_builder.functions import Coalesce
from frappe.utils import cint, flt
from frappe.utils.formatters import format_value
from pypika.terms import Criterion, ExistsCriterion

from client_akivision.utils import access_policy, sample_custody as custody, sample_loan_access
from client_akivision.utils import sample_loan_settings as settings
from client_akivision.utils.supply_stock import EPSILON

PARENTS = {"Sample Loan In Item": "Sample Loan In", "Sample Loan Out Item": "Sample Loan Out"}
NUMBER_LIMIT = 30


def visible_warehouses(names):
	if not names or not frappe.has_permission("Warehouse", "read"):
		return set()
	return set(
		frappe.get_list("Warehouse", filters={"name": ["in", list(names)]}, pluck="name", limit_page_length=0)
	)


def context(company, warehouse):
	frappe.has_permission("Warehouse", "read", throw=True)
	stores = settings.storage_warehouses(company, visible=True)
	selected = warehouse or (stores[0] if len(stores) == 1 else None)
	return settings.require_warehouse(company, selected) if selected in stores else None


def _visible_receipts(company):
	"""A lead can read the team's receipts but only lend samples from their own receipts."""
	if not frappe.has_permission("Sample Loan In", "read"):
		return None
	return frappe.qb.get_query(
		"Sample Loan In",
		fields=["name"],
		filters={"company": company, "docstatus": 1, **sample_loan_access.receipt_filters()},
		ignore_permissions=False,
	)


def _lending_unit_choices(filters):
	"""Apply ownership in SQL, before limiting the list of non-serial sample numbers."""
	unit = frappe.qb.DocType("AKI Sample Unit")
	allowed = Coalesce(unit.origin_row, "") == ""
	receipts = _visible_receipts(filters["company"])
	if receipts is not None:
		row = frappe.qb.DocType("Sample Loan In Item")
		origin = (
			frappe.qb.from_(row).select(row.name)
			.where(
				(row.name == unit.origin_row)
				& (row.parenttype == "Sample Loan In")
				& (row.parentfield == "items")
				& (row.item_code == unit.item_code)
				& row.parent.isin(receipts)
			)
		)
		allowed |= ExistsCriterion(origin)
	query = frappe.qb.get_query(
		"AKI Sample Unit", filters=filters, fields=["sample_number"], order_by="sample_number asc", limit=NUMBER_LIMIT
	)
	return query.where(allowed).run(pluck=True)


def _lending_serial_choices(filters):
	"""Expose available numbers for a new loan in the already-validated sample warehouse."""
	loan_out = "Sample Loan Out"
	serial_doctype = "Serial No"
	if not frappe.has_permission(loan_out, "create") or not frappe.has_permission(
		"Company", "select", doc=filters["company"]
	):
		return []

	# Loan creation grants this projection. Keep the Serial No row restrictions in the query.
	engine = Engine()
	query = engine.get_query(
		serial_doctype, fields=["name"], filters=filters, order_by="name asc", limit=NUMBER_LIMIT
	)
	serial = engine.table
	conditions = engine.get_user_permission_conditions(serial_doctype, serial)
	conditions.extend(engine.get_permission_query_conditions(serial_doctype))
	user_permissions = get_user_permissions(frappe.session.user)
	strict = frappe.get_system_settings("apply_strict_user_permissions")
	for doctype, field in (
		("Company", "company"), ("Warehouse", "warehouse"), ("Item", "item_code"),
		("Batch", "batch_no"), (serial_doctype, "name"),
	):
		allowed = get_allowed_docs_for_doctype(user_permissions.get(doctype, []), loan_out)
		if allowed:
			condition = serial[field].isin(allowed)
			if field == "batch_no" and not strict:
				condition |= Coalesce(serial.batch_no, "") == ""
			conditions.append(condition)

	receipt = frappe.qb.DocType("Sample Loan In")
	row = frappe.qb.DocType("Sample Loan In Item")
	restricted_receipts = (
		frappe.qb.from_(row).join(receipt).on(row.parent == receipt.name).select(row.name)
		.where(
			(receipt.company == serial.company)
			& (receipt.docstatus == 1)
			& (row.item_code == serial.item_code)
			& (row.returned == 0)
			& (
				(row.serial_no == serial.name)
				| ((Coalesce(row.serial_no, "") == "") & (row.sample_number == serial.name))
			)
		)
	)
	visible_receipts = _visible_receipts(filters["company"])
	if visible_receipts is not None:
		restricted_receipts = restricted_receipts.where(receipt.name.notin(visible_receipts))
	conditions.append(~ExistsCriterion(restricted_receipts))
	return query.where(Criterion.all(conditions)).run(pluck=True)


@frappe.whitelist()
def sample_numbers(
	company: str | None,
	item_code: str | None = None,
	warehouse: str | None = None,
	batch_no: str | None = None,
	outward=0,
	txt: str | None = "",
	**kwargs,
):
	if not company or not item_code:
		return []
	warehouse = context(company, warehouse)
	if not warehouse:
		return []
	outward = cint(outward)
	frappe.has_permission("Sample Loan Out" if outward else "Sample Loan In", "read", throw=True)
	item = frappe.get_doc("Item", item_code)
	item.check_permission("read")
	filters = {"company": company, "item_code": item.name}
	if batch_no:
		filters["batch_no"] = batch_no
	if item.has_serial_no:
		filters.update(name=["like", f"%{txt or ''}%"], warehouse=warehouse if outward else ["is", "not set"])
		if outward:
			filters["status"] = "Active"
		if frappe.has_permission("Serial No", "read"):
			numbers = frappe.get_list(
				"Serial No", filters=filters, pluck="name", order_by="name", limit_page_length=NUMBER_LIMIT
			)
		elif outward and item.is_stock_item and not item.disabled:
			numbers = _lending_serial_choices(filters)
		else:
			return []
	elif outward:
		filters.update(warehouse=warehouse, sample_number=["like", f"%{txt or ''}%"])
		numbers = _lending_unit_choices(filters)
	else:
		return []
	return [{"value": n, "label": frappe.utils.escape_html(n)} for n in numbers]


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def available_items(doctype, txt, searchfield, start, page_len, filters):
	filters = frappe._dict(frappe.parse_json(filters) or {})
	if doctype != "Item" or not filters.company:
		return []
	wh = context(filters.company, filters.warehouse)
	if not wh:
		return []
	frappe.has_permission("Item", "select", throw=True)
	return frappe.db.sql(
		f"""SELECT `tabItem`.name,`tabItem`.item_name FROM `tabItem`
		JOIN `tabBin` b ON b.item_code=`tabItem`.name AND b.warehouse=%s AND b.actual_qty>0
		WHERE `tabItem`.disabled=0 AND `tabItem`.is_stock_item=1 AND (`tabItem`.name LIKE %s OR `tabItem`.item_name LIKE %s)
		{get_match_cond("Item")} ORDER BY `tabItem`.name LIMIT %s OFFSET %s""",
		(wh, f"%{txt}%", f"%{txt}%", min(cint(page_len), 100), cint(start)),
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def loan_rows(doctype, txt, searchfield, start, page_len, filters):
	filters = frappe._dict(frappe.parse_json(filters) or {})
	parent = PARENTS.get(doctype)
	if not parent or not filters.company:
		return []
	frappe.has_permission(parent, "read", throw=True)
	onward = parent == "Sample Loan In" and not filters.parent
	if onward:
		if cint(filters.onward) and not filters.warehouse:
			return []
		warehouse = context(filters.company, filters.warehouse)
		if not warehouse:
			return []
	table = f"`tab{parent}`"
	clauses = [
		f"{table}.company=%s",
		f"{table}.docstatus=1",
		"r.returned=0",
		"IFNULL(r.disposition,'') NOT IN ('Sold','Scrapped')",
	]
	args = [filters.company]
	if sample_loan_access.sales_only(frappe.session.user):
		if parent == sample_loan_access.OUT:
			clauses.append(f"({access_policy.condition(parent, ptype='write')})")
		else:
			clauses.append(f"{table}.loaned_by=%s")
			args.append(frappe.session.user)
	for key, value in (
		("parent", filters.parent),
		("item_code", filters.item_code),
		("serial_no", filters.serial_no),
	):
		if value:
			clauses.append(f"r.{key}=%s")
			args.append(value)
	if filters.sample_number and not onward:
		clauses.append("COALESCE(NULLIF(r.sample_number,''),r.serial_no)=%s")
		args.append(filters.sample_number)
	party = table if parent == "Sample Loan In" else "r"
	borrower = f"COALESCE(NULLIF({party}.supplier,''),{party}.customer,'')"
	if onward and filters.loan_date:
		clauses.append(f"{table}.loan_date<=%s")
		args.append(filters.loan_date)
	source = f"""FROM `tab{doctype}` r JOIN {table} ON {table}.name=r.parent
		WHERE {" AND ".join(clauses)} AND (r.name LIKE %s OR r.parent LIKE %s OR r.item_code LIKE %s OR {borrower} LIKE %s)
		{get_match_cond(parent)} ORDER BY {table}.loan_date DESC,r.parent,r.idx,r.name LIMIT %s OFFSET %s"""
	args.extend([f"%{txt}%"] * 4)
	limit, skip = max(0, min(cint(page_len), 100)), max(cint(start), 0)
	if not onward:
		return frappe.db.sql(
			f"SELECT r.name,r.parent,r.item_code,{borrower},r.qty-r.returned_qty {source}",
			(*args, limit, skip),
		)
	# An original receipt can be split across quarantine, storage and external custody.
	# Page the choices after checking their balance at the selected location.
	number = (filters.sample_number or "").strip().casefold()
	result = []
	offset = 0
	while len(result) < limit:
		rows = frappe.db.sql(
			f"""SELECT r.name,r.parent,r.idx,r.item_code,r.batch_no,r.serial_no,r.sample_number,r.qty,
				r.loan_warehouse,r.historical_loan_qty,r.historical_returned_qty,{borrower} AS party {source}""",
			(*args, 100, offset),
			as_dict=True,
		)
		if not rows:
			break
		offset += len(rows)
		candidates = [
			r
			for r in rows
			if not number or (r.sample_number or r.serial_no or "").strip().casefold() == number
		]
		balances = custody.positions(
			candidates, report=True, as_of=filters.loan_date, protect_later_movements=True
		)
		for row in candidates:
			available = (balances[row.name] or {}).get(warehouse, 0)
			if available <= EPSILON:
				continue
			if (
				filters.batch_no
				and (row.batch_no or custody.movement_batch(frappe.get_doc(parent, row.parent), row))
				!= filters.batch_no
			):
				continue
			if skip:
				skip -= 1
				continue
			result.append((row.name, row.parent, row.item_code, row.party, available))
			if len(result) >= limit:
				break
		if len(rows) < 100:
			break
	return result


@frappe.whitelist()
def row_details(doctype, name, company, parent_name=None):
	if doctype not in PARENTS:
		frappe.throw(_("Select the original sample loan."))
	parent = frappe.db.get_value(doctype, name, "parent")
	if not parent or (parent_name and parent != parent_name):
		frappe.throw(_("Select the original sample loan."), frappe.PermissionError)
	loan = frappe.get_doc(PARENTS[doctype], parent)
	custody.check_source(loan)
	if loan.company != company:
		frappe.throw(_("The return and original sample loan must belong to the same company."))
	row = next(r for r in loan.items if r.name == name)
	data = dict(
		item_code=row.item_code,
		serial_no=row.serial_no,
		sample_number=row.get("sample_number") or row.serial_no,
		batch_no=custody.movement_batch(loan, row),
		qty=max(flt(row.qty) - flt(row.qty if row.returned else row.returned_qty), 0),
	)
	if doctype == "Sample Loan Out Item":
		movement = custody.voucher_line(loan, row)
		data.update(
			source_warehouse=movement.s_warehouse,
			loan_warehouse=movement.t_warehouse,
		)
	else:
		balances = custody.positions([row])[row.name]
		allowed = custody.returnable_warehouses(loan, row, balances)
		visible = visible_warehouses(allowed)
		allowed = {wh: qty for wh, qty in allowed.items() if wh in visible}
		data["warehouses"] = allowed
		data["loan_warehouse"] = (
			row.loan_warehouse if row.loan_warehouse in allowed else next(iter(allowed), None)
		)
		data["qty"] = allowed.get(data["loan_warehouse"], 0)
	for value in {data.get("source_warehouse"), data.get("loan_warehouse"), *data.get("warehouses", {})} - {
		None
	}:
		custody.warehouse_allowed(value, company)
	return data


def open_borrowers(rows):
	"""Fetch visible current borrowers for the incoming report, including uniquely matched legacy serials."""
	from collections import defaultdict

	result = defaultdict(list)
	outside = defaultdict(set)
	if not rows or not frappe.has_permission("Sample Loan Out", "read"):
		return result, outside
	by_serial = defaultdict(list)
	for row in rows:
		if row.serial_no and not row.returned:
			by_serial[row.serial_no].append(row.name)
	for r in frappe.db.sql(
		f"""SELECT i.name,i.parent,i.loan_warehouse,i.loan_in_item,i.serial_no,COALESCE(NULLIF(i.supplier,''),i.customer) party,
		i.qty-i.returned_qty qty FROM `tabSample Loan Out Item` i JOIN `tabSample Loan Out` ON `tabSample Loan Out`.name=i.parent
		WHERE `tabSample Loan Out`.docstatus=1 AND i.returned=0 AND IFNULL(i.disposition,'') NOT IN ('Sold','Scrapped')
		AND (i.loan_in_item IN %s OR (IFNULL(i.loan_in_item,'')='' AND i.serial_no IN %s))
		{get_match_cond("Sample Loan Out")} ORDER BY i.parent,i.idx""",
		(tuple(r.name for r in rows), tuple(by_serial) or ("",)),
		as_dict=True,
	):
		origin = r.loan_in_item or (by_serial[r.serial_no][0] if len(by_serial[r.serial_no]) == 1 else None)
		if origin and r.party:
			result[origin].append(f"{r.party} ({format_value(r.qty, {'fieldtype': 'Float'})})")
			if not r.loan_in_item:
				loan = frappe.get_doc("Sample Loan Out", r.parent)
				try:
					line = custody.voucher_line(loan, next(i for i in loan.items if i.name == r.name))
					outside[origin].add(line.t_warehouse)
				except frappe.ValidationError:
					frappe.clear_last_message()
			else:
				outside[origin].add(r.loan_warehouse)
	return result, outside


def visible_original_owners(rows):
	origins = {r.loan_in_item for r in rows if r.loan_in_item}
	if not origins or not frappe.has_permission("Sample Loan In", "read"):
		return {}
	return {
		r.name: r
		for r in frappe.db.sql(
			f"""SELECT i.name,i.parent,i.idx,i.item_code,i.qty,i.returned_qty,i.returned,i.serial_no,
				i.historical_loan_qty,i.historical_returned_qty,
				COALESCE(NULLIF(`tabSample Loan In`.supplier,''),`tabSample Loan In`.customer) AS party
		FROM `tabSample Loan In Item` i JOIN `tabSample Loan In` ON `tabSample Loan In`.name=i.parent
		WHERE i.name IN %s {get_match_cond("Sample Loan In")}""",
			(tuple(origins),),
			as_dict=True,
		)
	}


def legacy_outgoing(loan, row):
	"""Read the posted warehouses and, for an individually tracked unit, its lender at that date."""
	try:
		move = custody.voucher_line(loan, row)
	except frappe.ValidationError:
		frappe.clear_last_message()
		return None, None, _("Original stock voucher needs review")
	owner = _("Original stock voucher needs review")
	if row.serial_no and frappe.has_permission("Sample Loan In", "read"):
		matches = frappe.db.sql(
			"""SELECT p.name, i.name AS detail
			FROM `tabSample Loan In Item` i JOIN `tabSample Loan In` p ON p.name=i.parent
			JOIN `tabStock Entry` receipt ON receipt.name=p.stock_entry_reference AND receipt.docstatus=1
			JOIN `tabStock Entry` lent ON lent.name=%s
			WHERE p.docstatus=1 AND p.company=%s AND i.item_code=%s AND i.serial_no=%s
			AND (receipt.posting_date,receipt.posting_time,receipt.creation) <= (lent.posting_date,lent.posting_time,lent.creation)
			AND NOT EXISTS (SELECT 1 FROM `tabSample Loan In Return Item` ri JOIN `tabSample Loan In Return` ret ON ret.name=ri.parent
				JOIN `tabStock Entry` se ON se.name=ret.stock_entry_reference
				WHERE ri.loan_in_item=i.name AND ret.docstatus=1 AND se.docstatus=1
				AND (se.posting_date,se.posting_time,se.creation) <= (lent.posting_date,lent.posting_time,lent.creation))
			LIMIT 2""",
			(loan.stock_entry_reference, loan.company, row.item_code, row.serial_no),
			as_dict=True,
		)
		if len(matches) == 1 and frappe.has_permission("Sample Loan In", "read", doc=matches[0].name):
			borrowed = frappe.get_doc("Sample Loan In", matches[0].name)
			try:
				custody.voucher_line(borrowed, next(r for r in borrowed.items if r.name == matches[0].detail))
				owner = borrowed.supplier or borrowed.customer
			except frappe.ValidationError:
				frappe.clear_last_message()
	visible = visible_warehouses({move.s_warehouse, move.t_warehouse} - {None})
	return (
		move.s_warehouse if move.s_warehouse in visible else None,
		move.t_warehouse if move.t_warehouse in visible else None,
		owner,
	)


def position_columns(buckets, outside, visible):
	if buckets is None:
		return {"latest_destination": _("Original stock voucher needs review")}
	in_stock = quarantine = rejected = lent = 0.0
	locations = []
	for wh, qty in sorted(buckets.items()):
		if abs(qty) <= custody.EPSILON:
			continue
		if wh not in visible:
			return {"latest_destination": _("Restricted warehouse")}
		locations.append(f"{wh} ({format_value(qty, {'fieldtype': 'Float'})})")
		if wh in outside:
			lent += qty
		elif custody.state(wh) == "Quarantine":
			quarantine += qty
		elif custody.state(wh) == "Rejected":
			rejected += qty
		else:
			in_stock += qty
	return dict(
		in_storage=in_stock,
		in_quarantine=quarantine,
		in_rejection=rejected,
		on_loan=lent,
		is_loaned_out=_("Yes") if lent > custody.EPSILON else _("No"),
		latest_destination=", ".join(locations),
	)


def return_locations(loans):
	from collections import defaultdict

	history, current, moved = defaultdict(list), defaultdict(list), set()
	if not loans or not frappe.has_permission("Sample Loan Out Return", "read"):
		return history, current, moved
	rows = frappe.db.sql(
		f"""SELECT o.name AS detail,r.item_code,COALESCE(d.t_warehouse,
		(SELECT IF(COUNT(DISTINCT hist.t_warehouse)=1,MIN(hist.t_warehouse),NULL) FROM `tabStock Entry Detail` hist
		 WHERE hist.parent=`tabSample Loan Out Return`.stock_entry_reference AND hist.item_code=r.item_code)) AS warehouse,
		SUM(CASE WHEN r.qty>0 THEN r.qty ELSE 1 END) AS qty,
		MIN(TIMESTAMP(se.posting_date,se.posting_time)) AS first_receipt
		FROM `tabSample Loan Out Return Item` r JOIN `tabSample Loan Out Return` ON `tabSample Loan Out Return`.name=r.parent
		JOIN `tabStock Entry` se ON se.name=`tabSample Loan Out Return`.stock_entry_reference AND se.docstatus=1
		JOIN `tabSample Loan Out Item` o ON o.parent=`tabSample Loan Out Return`.sample_loan_out
		AND (o.name=r.loan_out_item OR (IFNULL(r.loan_out_item,'')='' AND o.serial_no=r.serial_no))
		LEFT JOIN `tabStock Entry Detail` d ON d.parent=`tabSample Loan Out Return`.stock_entry_reference AND d.custom_aki_sample_row=r.name
		WHERE `tabSample Loan Out Return`.docstatus=1 AND o.parent IN %s {get_match_cond("Sample Loan Out Return")}
		GROUP BY detail,r.item_code,warehouse""",
		(tuple(loans),),
		as_dict=True,
	)
	visible = visible_warehouses({r.warehouse for r in rows if r.warehouse})
	last_issue = (
		{
			(r.item_code, r.warehouse): r.last_issue
			for r in frappe.db.sql(
				"""
		SELECT item_code,warehouse,MAX(posting_datetime) AS last_issue FROM `tabStock Ledger Entry`
		WHERE (item_code,warehouse) IN %s AND is_cancelled=0
		AND (actual_qty<0 OR voucher_type='Stock Reconciliation') GROUP BY item_code,warehouse""",
				(tuple({(r.item_code, r.warehouse) for r in rows if r.warehouse in visible}),),
				as_dict=True,
			)
		}
		if visible
		else {}
	)
	for r in rows:
		if r.warehouse and r.warehouse not in visible:
			history[r.detail].append(_("Restricted warehouse"))
			current[r.detail].append(_("Restricted warehouse"))
			continue
		qty = format_value(r.qty, {"fieldtype": "Float"})
		label = f"{r.warehouse or _('Original stock voucher needs review')} ({qty})"
		history[r.detail].append(label)
		last = last_issue.get((r.item_code, r.warehouse))
		if last and last >= r.first_receipt:
			moved.add(r.detail)
			label = _("Received with subsequent stock movements ({0})").format(qty)
		current[r.detail].append(label)
	return history, current, moved


def current_origin_locations(origins):
	balances = custody.positions(origins, report=True)
	visible = visible_warehouses(
		{wh for buckets in balances.values() if buckets for wh, qty in buckets.items() if qty}
	)
	result = {}
	for row in origins:
		buckets = balances[row.name]
		if buckets is None:
			result[row.name] = _("Original stock voucher needs review")
			continue
		if any(qty > custody.EPSILON and wh not in visible for wh, qty in buckets.items()):
			result[row.name] = _("Restricted warehouse")
			continue
		locations = [
			f"{wh} ({format_value(qty, {'fieldtype': 'Float'})})"
			for wh, qty in sorted(buckets.items())
			if qty > custody.EPSILON
		]
		if row.returned_qty:
			locations.append(
				_("Returned to original lender ({0})").format(
					format_value(row.returned_qty, {"fieldtype": "Float"})
				)
			)
		result[row.name] = ", ".join(locations)
	return result
