"""Sample ownership follows the original receipt row through posted native stock movements."""

from collections import defaultdict
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import flt, getdate

from client_akivision.utils import sample_loan_settings as settings
from client_akivision.utils import sample_loan_access, sample_units
from client_akivision.utils.quality_release import state, warehouse_allowed
from client_akivision.utils.supply_stock import EPSILON, available_stock, lock_company


class SampleBalanceChangedError(frappe.ValidationError):
	"""The whole submission must start again with a fresh database snapshot."""


def current_rows(sql, args, lock=False):
	try:
		return frappe.db.sql(sql + (" FOR UPDATE" if lock else ""), args, as_dict=True)
	except frappe.QueryDeadlockError, frappe.QueryTimeoutError:
		if not lock:
			raise
		frappe.throw(
			_("Sample stock changed during this operation. Reload the document and submit again."),
			SampleBalanceChangedError,
		)


def check_source(doc):
	doc.check_permission("read")
	sample_loan_access.check_operable_source(doc)
	if doc.docstatus != 1:
		frappe.throw(_("Select a submitted sample loan."))


def reconcile(row):
	parenttype = row.get("parenttype") or "Sample Loan In"
	if (
		not row.parent
		or not frappe.db.exists(parenttype, row.parent)
		or not frappe.has_permission(parenttype, "read", doc=row.parent)
	):
		frappe.throw(_("Original stock voucher needs review"))
	frappe.throw(
		_("Reconcile the original stock voucher for sample row {0} ({1}, row {2}).").format(
			frappe.utils.escape_html(row.name), frappe.utils.escape_html(row.parent), row.idx
		)
	)


def voucher_line(doc, row, lock=False):
	"""Resolve a historic row only when its actual movement is unambiguous."""
	if not doc.stock_entry_reference:
		reconcile(row)
	lines = current_rows(
		"""
		SELECT d.name,d.s_warehouse,d.t_warehouse,d.transfer_qty,d.custom_aki_sample_origin,d.custom_aki_sample_row,
			d.serial_no,d.batch_no,d.serial_and_batch_bundle,se.posting_date,se.posting_time,se.creation,d.idx FROM `tabStock Entry Detail` d
		JOIN `tabStock Entry` se ON se.name=d.parent
		WHERE se.name=%s AND se.docstatus=1 AND se.company=%s AND d.item_code=%s""",
		(doc.stock_entry_reference, doc.company, row.item_code),
		lock,
	)
	identified = [r for r in lines if r.custom_aki_sample_row == row.name]
	if len(identified) == 1:
		return identified[0]
	if row.serial_no:
		from client_akivision.utils.sample_loan import _get_serial_nos_from_item_row

		lines = [r for r in lines if row.serial_no in _get_serial_nos_from_item_row(r)]
	elif len([r for r in doc.items if r.item_code == row.item_code]) != 1:
		reconcile(row)
	if len(lines) != 1:
		reconcile(row)
	return lines[0]


def movement_batch(doc, row, lock=False):
	if row.batch_no:
		return row.batch_no
	if not frappe.get_cached_value("Item", row.item_code, "has_batch_no"):
		return None
	line = voucher_line(doc, row, lock)
	if line.batch_no:
		return line.batch_no
	conditions = {"parent": line.serial_and_batch_bundle, "batch_no": ["is", "set"]}
	if row.serial_no:
		conditions["serial_no"] = row.serial_no
	if line.serial_and_batch_bundle:
		batches = set(frappe.get_all("Serial and Batch Entry", filters=conditions, pluck="batch_no"))
		if len(batches) == 1:
			return batches.pop()
	reconcile(row)


def legacy_serial_transfers(loan, row, record, lock):
	# A serial can have several successive owners. Limit each loan to its own receipt interval.
	receipts = current_rows(
		"""
		SELECT r.name, se.posting_date, se.posting_time, se.creation FROM `tabSample Loan In Item` r
		JOIN `tabSample Loan In` p ON p.name=r.parent JOIN `tabStock Entry` se ON se.name=p.stock_entry_reference
		WHERE p.company=%s AND r.serial_no=%s AND p.docstatus=1 AND se.docstatus=1
		ORDER BY se.posting_date,se.posting_time,se.creation""",
		(loan.company, row.serial_no),
		lock,
	)
	sequence = [r.name for r in receipts]
	if row.name not in sequence:
		reconcile(row)
	idx = sequence.index(row.name)

	def stamp(r):
		return (r.posting_date, r.posting_time, r.creation)

	begin = stamp(receipts[idx])
	end = stamp(receipts[idx + 1]) if idx + 1 < len(receipts) else None
	back_to_owner = current_rows(
		"""
		SELECT se.posting_date,se.posting_time,se.creation FROM `tabSample Loan In Return Item` r
		JOIN `tabSample Loan In Return` p ON p.name=r.parent JOIN `tabStock Entry` se ON se.name=p.stock_entry_reference
		WHERE r.loan_in_item=%s AND p.docstatus=1 AND se.docstatus=1
		ORDER BY se.posting_date,se.posting_time,se.creation LIMIT 1""",
		(row.name,),
		lock,
	)
	if back_to_owner:
		returned_at = stamp(back_to_owner[0])
		end = min(end, returned_at) if end else returned_at
	old_loans = current_rows(
		"""
		SELECT d.name,d.parent,se.posting_date,se.posting_time,se.creation FROM `tabSample Loan Out Item` d
		JOIN `tabSample Loan Out` p ON p.name=d.parent JOIN `tabStock Entry` se ON se.name=p.stock_entry_reference
		WHERE p.company=%s AND p.docstatus=1 AND se.docstatus=1 AND d.serial_no=%s AND IFNULL(d.loan_in_item,'')=''
		AND NOT EXISTS (SELECT 1 FROM `tabStock Entry Detail` detail WHERE detail.parent=se.name AND detail.custom_aki_sample_row=d.name)
		ORDER BY se.posting_date,se.posting_time,se.creation""",
		(loan.company, row.serial_no),
		lock,
	)
	for old in old_loans:
		if stamp(old) < begin or (end and stamp(old) >= end):
			continue
		parent = frappe.get_doc("Sample Loan Out", old.parent, for_update=lock)
		move = voucher_line(parent, next(i for i in parent.items if i.name == old.name), lock)
		record(row.name, move, 1)
		returns = current_rows(
			"""
			SELECT p.name,r.name AS detail FROM `tabSample Loan Out Return Item` r
			JOIN `tabSample Loan Out Return` p ON p.name=r.parent
			WHERE p.sample_loan_out=%s AND p.docstatus=1
			AND (r.loan_out_item=%s OR (IFNULL(r.loan_out_item,'')='' AND r.serial_no=%s))""",
			(old.parent, old.name, row.serial_no),
			lock,
		)
		for back in returns:
			doc = frappe.get_doc("Sample Loan Out Return", back.name, for_update=lock)
			received = voucher_line(doc, next(i for i in doc.items if i.name == back.detail), lock)
			if not received.custom_aki_sample_origin:
				record(row.name, received, 1)


def legacy_serial_qty(move, row):
	from client_akivision.utils.sample_loan import _get_serial_nos_from_item_row

	serials = _get_serial_nos_from_item_row(move)
	if flt(row.qty) != 1 or len(serials) != len(set(serials)) or len(serials) != flt(move.transfer_qty):
		reconcile(row)
	return int(row.serial_no in serials)


def legacy_position(row, balances, record, lock, as_of):
	loan = frappe.get_doc("Sample Loan In", row.parent, for_update=lock)
	if row.get("historical_loan_qty") and flt(row.historical_returned_qty) == flt(row.qty):
		return
	receipt = voucher_line(loan, row, lock)
	if as_of and receipt.posting_date > as_of:
		return
	if row.serial_no:
		if not legacy_serial_qty(receipt, row) or sum(r.serial_no == row.serial_no for r in loan.items) != 1:
			reconcile(row)
	elif abs(flt(receipt.transfer_qty) - flt(row.qty)) > EPSILON:
		reconcile(row)
	record(row.name, receipt, flt(row.qty))
	releases = current_rows(
		"""
		SELECT d.s_warehouse,d.t_warehouse,d.transfer_qty,d.serial_no,d.serial_and_batch_bundle,
			se.posting_date,se.posting_time,se.creation,d.idx FROM `tabStock Entry Detail` d
		JOIN `tabStock Entry` se ON se.name=d.parent JOIN `tabQuality Inspection` qi ON qi.name=se.custom_quality_inspection
		WHERE qi.reference_type='Stock Entry' AND qi.reference_name=%s AND d.custom_aki_source_row=%s
		AND se.docstatus=1 AND IFNULL(d.custom_aki_sample_origin,'')=''""",
		(loan.stock_entry_reference, receipt.name),
		lock,
	)
	for move in releases:
		qty = legacy_serial_qty(move, row) if row.serial_no else flt(move.transfer_qty)
		record(row.name, move, qty)
	previous = current_rows(
		"""
		SELECT p.name,r.name AS detail FROM `tabSample Loan In Return Item` r
		JOIN `tabSample Loan In Return` p ON p.name=r.parent
		WHERE p.docstatus=1 AND r.loan_in_item=%s""",
		(row.name,),
		lock,
	)
	for prev in previous:
		doc = frappe.get_doc("Sample Loan In Return", prev.name, for_update=lock)
		detail = next(i for i in doc.items if i.name == prev.detail)
		move = voucher_line(doc, detail, lock)
		if not move.custom_aki_sample_origin:
			record(row.name, move, flt(detail.qty))
	if row.serial_no:
		legacy_serial_transfers(loan, row, record, lock)
	if any(qty < -EPSILON for qty in balances.values()):
		reconcile(row)


def apply_movement(bucket, move, qty):
	if move.s_warehouse:
		bucket[move.s_warehouse] -= qty
	if move.t_warehouse:
		bucket[move.t_warehouse] += qty


def positions(rows, *, lock=False, report=False, as_of=None, protect_later_movements=False):
	"""Return signed custody quantities by source row and actual warehouse, including split QC releases."""
	balances = {row.name: defaultdict(float) for row in rows}
	if not balances:
		return balances
	movements = current_rows(
		"""
		SELECT d.custom_aki_sample_origin AS origin,d.s_warehouse,d.t_warehouse,d.transfer_qty,
			se.custom_akivision_sample_loan_doctype AS voucher,se.posting_date,se.posting_time,se.creation,d.idx
		FROM `tabStock Entry Detail` d JOIN `tabStock Entry` se ON se.name=d.parent
		WHERE se.docstatus=1 AND d.custom_aki_sample_origin IN %s""",
		(tuple(balances),),
		lock,
	)
	received = set()
	as_of = getdate(as_of) if as_of else None
	later = defaultdict(list)

	def record(origin, move, qty):
		if as_of and move.posting_date > as_of:
			if protect_later_movements:
				later[origin].append((move, qty))
		else:
			apply_movement(balances[origin], move, qty)

	for move in movements:
		if move.voucher == "Sample Loan In":
			received.add(move.origin)
		record(move.origin, move, flt(move.transfer_qty))
	for row in rows:
		if row.name not in received:
			if not report:
				legacy_position(row, balances[row.name], record, lock, as_of)
				continue
			try:
				legacy_position(row, balances[row.name], record, lock, as_of)
			except SampleBalanceChangedError:
				raise
			except frappe.ValidationError:
				frappe.clear_last_message()
				balances[row.name] = None
	# A backdated issue must leave enough stock for every later posted movement of this owner's sample.
	for origin, events in later.items():
		minimum = balances[origin]
		if minimum is None:
			continue
		running = minimum.copy()
		for move, qty in sorted(
			events,
			key=lambda event: (event[0].posting_date, event[0].posting_time, event[0].creation, event[0].idx),
		):
			apply_movement(running, move, qty)
			if move.s_warehouse:
				minimum[move.s_warehouse] = min(minimum[move.s_warehouse], running[move.s_warehouse])
	return balances


def return_balances(rows, date, lock):
	return positions(rows, lock=lock, as_of=date, protect_later_movements=True)


def origins(company, item, *, serial=None, batch=None, source=None, lock=False):
	conditions = ["p.docstatus=1", "p.company=%s", "i.item_code=%s", "i.returned=0"]
	args = [company, item]
	if source:
		conditions.append("i.name=%s")
		args.append(source)
	if serial:
		conditions.append("i.serial_no=%s")
		args.append(serial)
	if batch:
		conditions.append("(i.batch_no=%s OR IFNULL(i.batch_no,'')='')")
		args.append(batch)
	rows = current_rows(
		"""SELECT i.name,i.parent,i.idx,i.item_code,i.serial_no,i.batch_no,i.qty,i.loan_warehouse,
			i.historical_loan_qty,i.historical_returned_qty,i.sample_number
		FROM `tabSample Loan In Item` i JOIN `tabSample Loan In` p ON p.name=i.parent WHERE """
		+ " AND ".join(conditions)
		+ " ORDER BY i.name",
		tuple(args),
		lock,
	)
	if not batch:
		return rows
	return [
		r
		for r in rows
		if (
			r.batch_no or movement_batch(frappe.get_doc("Sample Loan In", r.parent, for_update=lock), r, lock)
		)
		== batch
	]


def prepare_opening_balances(doc):
	"""Only an import can establish a workbook balance. Subsequent returns use native vouchers."""
	old = doc.get_doc_before_save()
	before = {r.name: r for r in old.items} if old else {}
	importing = doc.flags.aki_sample_history_import and doc.docstatus == 0
	previous_key = old.get("custom_sample_import_key") if old else None
	if not importing and (doc.get("custom_sample_import_key") or None) != (previous_key or None):
		frappe.throw(_("Use the original workbook to establish the historical sample balance."))
	for row in doc.items:
		if not importing and historical_balance(row) != historical_balance(before.get(row.name)):
			frappe.throw(_("Use the original workbook to establish the historical sample balance."))
		original = flt(row.historical_loan_qty)
		returned = flt(row.historical_returned_qty)
		if doc.get("custom_sample_import_key") and not original and doc.docstatus == 1:
			frappe.throw(
				_("Re-import the original workbook to confirm the opening sample balance before submission.")
			)
		if (original and original != flt(row.qty)) or returned < 0 or returned > flt(row.qty):
			frappe.throw(_("The historical loan and return quantities must match the original workbook."))
		row.returned_qty = returned
		row.returned = int(bool(original) and returned == original)
		row.disposition = "Returned" if row.returned else ""
		row.return_reference = None
		row.return_date = row.historical_return_date if returned else None
		if doc.doctype == "Sample Loan Out":
			row.status = "已归还" if row.returned else ("Partially Returned" if returned else "借出中")
	doc.returned_qty = sum(r.returned_qty for r in doc.items)


def historical_balance(row):
	if row is None:
		return 0, 0, None
	date = row.get("historical_return_date")
	return (
		flt(row.get("historical_loan_qty")),
		flt(row.get("historical_returned_qty")),
		getdate(date) if date else None,
	)


def opening_qty(row):
	return flt(row.qty) - (
		flt(row.historical_returned_qty)
		if row.doctype in ("Sample Loan In Item", "Sample Loan Out Item")
		else 0
	)


def opening_status(doc):
	if not doc.returned_qty:
		return "Loaned"
	return "Returned" if all(r.returned for r in doc.items) else "Partially Returned"


def posting_date(doc):
	if doc.doctype not in ("Sample Loan In", "Sample Loan Out"):
		return getdate(doc.return_date)
	date = getdate(doc.loan_date)
	return max(
		[date]
		+ [
			getdate(r.historical_return_date)
			for r in doc.items
			if r.get("historical_returned_qty") and r.get("historical_return_date")
		]
	)


def sample_number(row):
	number = (row.get("sample_number") or row.serial_no or "").strip()
	if len(number) > 140 or any(ord(char) < 32 for char in number):
		frappe.throw(_("Enter a single sample number of at most 140 characters."))
	if number and abs(flt(row.qty) - 1) > EPSILON:
		frappe.throw(_("Enter each numbered sample once, with a quantity of one."))
	if row.serial_no and number != row.serial_no:
		frappe.throw(_("The sample number differs from the stock serial number."))
	row.sample_number = number or None
	return number


def validate_identity(row, company, *, incoming=False):
	if not row.item_code or flt(row.qty) <= 0:
		frappe.throw(_("Row {0}: select an item and enter a positive quantity.").format(row.idx))
	item = frappe.get_cached_doc("Item", row.item_code)
	if not item.is_stock_item or item.disabled:
		frappe.throw(_("Row {0}: select an enabled stock item.").format(row.idx))
	number = sample_number(row)
	if item.has_serial_no and not number:
		frappe.throw(
			_("Row {0}: serialized items require exactly one serial number per unit.").format(row.idx)
		)
	if item.has_serial_no:
		# The native inward bundle creates a new scanned serial during posting.
		row.serial_no = number if not incoming or frappe.db.exists("Serial No", number) else None
	else:
		row.serial_no = None
		if number and incoming:
			unit = sample_units.current(company, row.item_code, number, row.docstatus == 1)
			if unit and unit.warehouse:
				sample_units.wrong_location()
	if bool(row.batch_no) != bool(item.has_batch_no):
		frappe.throw(_("Row {0}: the batch must match the item's batch tracking setting.").format(row.idx))
	if row.batch_no and frappe.db.get_value("Batch", row.batch_no, "item") != row.item_code:
		frappe.throw(_("Row {0}: the batch belongs to another item.").format(row.idx))
	if row.serial_no:
		sn = frappe.db.get_value(
			"Serial No", row.serial_no, ["item_code", "batch_no", "warehouse", "company"], as_dict=True
		)
		if sn and sn.company and sn.company != company:
			frappe.throw(_("Row {0}: the serial number belongs to another company.").format(row.idx))
		if not sn or sn.item_code != row.item_code or (sn.batch_no and sn.batch_no != row.batch_no):
			frappe.throw(_("Row {0}: serial number does not match the item and batch.").format(row.idx))
		if incoming and sn.warehouse:
			frappe.throw(_("Row {0}: serial number is already in stock.").format(row.idx))


def validate_lending(doc):
	lock = doc.docstatus == 1
	if lock:
		lock_company(doc.company)
	seen = set()
	needed = defaultdict(float)
	item_totals = defaultdict(float)
	batch_totals = defaultdict(float)
	groups = {}
	unlabelled = defaultdict(float)
	registered = {}
	for row in doc.items:
		qty = opening_qty(row)
		if not qty and row.get("historical_loan_qty"):
			continue
		if row.serial_no and not row.item_code:
			row.item_code = frappe.db.get_value("Serial No", row.serial_no, "item_code")
		if row.loan_in_item and not row.get("sample_number"):
			parent = frappe.db.get_value("Sample Loan In Item", row.loan_in_item, "parent")
			if parent:
				check_source(frappe.get_doc("Sample Loan In", parent))
				row.sample_number = frappe.db.get_value(
					"Sample Loan In Item", row.loan_in_item, "sample_number"
				)
		validate_identity(row, doc.company)
		body = sample_units.body_number(row)
		unit = sample_units.current(doc.company, row.item_code, body, lock) if body else None
		if body:
			unit_key = (row.item_code, sample_units.number_key(body))
			if unit_key in seen:
				frappe.throw(_("Enter each numbered sample once, with a quantity of one."))
			seen.add(unit_key)
		if unit:
			if (
				unit.warehouse != row.source_warehouse
				or (unit.batch_no or "") != (row.batch_no or "")
				or (row.loan_in_item and row.loan_in_item != unit.origin_row)
			):
				sample_units.wrong_location()
			row.loan_in_item = unit.origin_row or None
		key = (row.source_warehouse, row.item_code, row.batch_no or "", row.serial_no or "")
		# An explicitly identified quantity loan depends only on that owner's stock.
		# A serial or a claim of company ownership still requires checking all matching origins.
		source_filter = None if row.serial_no else row.loan_in_item
		group_key = (key, source_filter)
		if group_key not in groups:
			sources = origins(
				doc.company,
				row.item_code,
				batch=row.batch_no,
				serial=row.serial_no,
				source=source_filter,
				lock=lock,
			)
			groups[group_key] = ({s.name: s for s in sources}, positions(sources, lock=lock))
		sources, balances = groups[group_key]
		if row.serial_no:
			if (
				row.serial_no in seen
				or frappe.db.get_value("Serial No", row.serial_no, "warehouse", for_update=lock)
				!= row.source_warehouse
			):
				frappe.throw(
					_("Row {0}: select a unique serial number currently in the sample warehouse.").format(
						row.idx
					)
				)
			seen.add(row.serial_no)
			if len(sources) == 1 and not row.loan_in_item:
				row.loan_in_item = next(iter(sources))
			if len(sources) > 1:
				reconcile(row)
		item_totals[row.source_warehouse, row.item_code] += qty
		needed[key, row.loan_in_item or ""] += qty
		stock = available_stock(row.item_code, row.source_warehouse)[0]
		if item_totals[row.source_warehouse, row.item_code] > stock + EPSILON:
			frappe.throw(_("Row {0}: insufficient available sample stock.").format(row.idx))
		if row.batch_no:
			from erpnext.stock.doctype.batch.batch import get_batch_qty

			stock = min(
				stock,
				flt(
					get_batch_qty(
						batch_no=row.batch_no, warehouse=row.source_warehouse, item_code=row.item_code
					)
				),
			)
			batch_totals[row.source_warehouse, row.item_code, row.batch_no] += qty
			if batch_totals[row.source_warehouse, row.item_code, row.batch_no] > stock + EPSILON:
				frappe.throw(_("Row {0}: insufficient available sample stock.").format(row.idx))
		if row.loan_in_item:
			source = sources.get(row.loan_in_item)
			if not source:
				frappe.throw(_("Row {0}: select a matching open borrowed sample row.").format(row.idx))
			check_source(frappe.get_doc("Sample Loan In", source.parent))
			if body and (source.get("sample_number") or "").casefold() != body.casefold():
				sample_units.wrong_location()
			limit = min(stock, balances[source.name].get(row.source_warehouse, 0))
			if doc.loan_date:
				at_date = return_balances([source], posting_date(doc), lock)[source.name]
				limit = min(limit, at_date.get(row.source_warehouse, 0))
		else:
			foreign = sum(max(b.get(row.source_warehouse, 0), 0) for b in balances.values())
			limit = stock - foreign
			if not row.serial_no and not (unit and unit.warehouse):
				location = (row.item_code, row.source_warehouse)
				if location not in registered:
					registered[location] = sample_units.own_units(doc.company, *location, lock=lock)
				bound = sum(r.qty for r in registered[location] if (r.batch_no or "") == (row.batch_no or ""))
				unlabelled[key] += qty
				if bound and unlabelled[key] > limit - bound + EPSILON:
					sample_units.wrong_location()
		if needed[key, row.loan_in_item or ""] > limit + EPSILON:
			frappe.throw(
				_(
					"Row {0}: insufficient stock for the selected owner. Select the original borrowed sample row for onward lending."
				).format(row.idx)
			)


@contextmanager
def posting_sample(doc):
	previous = frappe.flags.aki_sample_posting
	frappe.flags.aki_sample_posting = (doc.doctype, doc.name)
	try:
		yield
	finally:
		frappe.flags.aki_sample_posting = previous


def trusted_stock_entry(entry):
	return frappe.flags.aki_sample_posting == (
		entry.get("custom_akivision_sample_loan_doctype"),
		entry.get("custom_akivision_sample_loan_doc"),
	)


def stock_entry(doc, moves):
	"""One native movement per loan row preserves serial, batch and ownership through inspection."""
	from client_akivision.utils.stock_entry_types import STOCK_ENTRY_TYPE_PURPOSES

	moves = [(r, s, t, o) for r, s, t, o in moves if opening_qty(r)]
	if not moves:
		return
	entry = frappe.new_doc("Stock Entry")
	entry.update(
		dict(
			company=doc.company,
			stock_entry_type=doc.doctype,
			purpose=STOCK_ENTRY_TYPE_PURPOSES[doc.doctype],
			posting_date=posting_date(doc),
			set_posting_time=1,
			custom_akivision_sample_loan_doctype=doc.doctype,
			custom_akivision_sample_loan_doc=doc.name,
		)
	)
	for row, source, target, origin in moves:
		for warehouse in (source, target):
			if warehouse:
				warehouse_allowed(warehouse, doc.company)
		body = sample_units.body_number(row)
		serial = row.serial_no or (row.get("sample_number") if not body else None)
		entry.append(
			"items",
			dict(
				item_code=row.item_code,
				qty=opening_qty(row),
				s_warehouse=source,
				t_warehouse=target,
				serial_no=serial,
				custom_aki_sample_body_no=body,
				batch_no=row.batch_no,
				use_serial_batch_fields=int(bool(serial or row.batch_no)),
				custom_aki_sample_origin=origin,
				custom_aki_sample_row=row.name,
				allow_zero_valuation_rate=1,
			),
		)
	with posting_sample(doc):
		entry.insert(ignore_permissions=True)
		entry.submit()
	if doc.doctype == "Sample Loan In":
		for row, *_ in moves:
			if row.get("sample_number") and not row.serial_no and not sample_units.body_number(row):
				row.db_set("serial_no", row.sample_number, update_modified=False)
	doc.db_set("stock_entry_reference", entry.name)


def cancel_stock(doc):
	from client_akivision.utils.sample_loan import cancel_linked_stock_entry

	with posting_sample(doc):
		cancel_linked_stock_entry(doc.stock_entry_reference)


def protect_stock_entry(entry, method=None):
	from client_akivision.utils.sample_loan import SAMPLE_LOAN_TYPES, is_sample_loan_stock_entry

	if is_sample_loan_stock_entry(entry) or (
		method == "before_submit" and entry.stock_entry_type in SAMPLE_LOAN_TYPES
	):
		if not trusted_stock_entry(entry):
			frappe.throw(_("Post or cancel this warehouse movement through its sample loan document."))
	elif any(
		r.get("custom_aki_sample_row")
		or (r.get("custom_aki_sample_origin") and not entry.get("custom_quality_inspection"))
		or (
			r.get(sample_units.BODY)
			and not (
				entry.get("custom_quality_inspection")
				and r.get("custom_aki_source_row")
				and r.get("custom_aki_sample_origin")
				and r.get("custom_aki_release_kind")
			)
		)
		for r in entry.items
	):
		frappe.throw(_("A sample origin requires its loan document or inspected receipt."))
	if method != "before_cancel":
		# Quality release resolves the original body number before this hook runs.
		for row in entry.items:
			number = row.get(sample_units.BODY)
			row.set(sample_units.MOVEMENT_KEY, sample_units.number_key(number) if number else None)
		return
	claimed = defaultdict(float)
	for row in entry.items:
		if row.get("custom_aki_sample_origin") and row.t_warehouse:
			claimed[row.custom_aki_sample_origin, row.t_warehouse] += flt(row.transfer_qty)
	if claimed:
		lock_company(entry.company)
		rows = [frappe.get_doc("Sample Loan In Item", origin) for origin in sorted({o for o, _ in claimed})]
		balances = positions(rows, lock=True)
		for (origin, wh), qty in claimed.items():
			if qty > balances[origin].get(wh, 0) + EPSILON:
				frappe.throw(_("Reverse the later sample movement before cancelling this voucher."))


def check_posted_stock(doc, method=None):
	"""Verify the native voucher's final balances inside its posting transaction, including reversals."""
	from erpnext.stock.doctype.batch.batch import get_batch_qty

	if doc.doctype == "Stock Entry":
		sample_units.move_units(doc, cancel=doc.docstatus == 2)
		if trusted_stock_entry(doc):
			return
	if doc.doctype in ("Sales Invoice", "Purchase Invoice") and not doc.update_stock:
		return
	affected = current_rows(
		"""
		SELECT DISTINCT item_code,warehouse FROM `tabStock Ledger Entry`
		WHERE voucher_type=%s AND voucher_no=%s AND (actual_qty<0 OR voucher_type='Stock Reconciliation')
		ORDER BY item_code,warehouse""",
		(doc.doctype, doc.name),
		True,
	)
	by_item = defaultdict(set)
	for move in affected:
		by_item[move.item_code].add(move.warehouse)
	for item, locations in by_item.items():
		rows = origins(doc.company, item, lock=True)
		balances = positions(rows, lock=True, report=True)
		required = defaultdict(float)
		batches = defaultdict(float)
		for row in rows:
			buckets = balances[row.name]
			if buckets is None:
				# Unresolved legacy documents must not disable unrelated warehouses for the same item.
				ref = frappe.db.get_value("Sample Loan In", row.parent, "stock_entry_reference")
				possible = settings.reserved_warehouses(doc.company) | {row.loan_warehouse}
				if ref:
					possible.update(
						frappe.get_all(
							"Stock Ledger Entry",
							filters={"voucher_type": "Stock Entry", "voucher_no": ref, "item_code": item},
							pluck="warehouse",
						)
					)
				if possible & locations:
					reconcile(row)
				continue
			for warehouse in locations:
				qty = buckets.get(warehouse, 0)
				if qty <= EPSILON:
					continue
				required[warehouse] += qty
				if (
					row.serial_no
					and frappe.db.get_value("Serial No", row.serial_no, "warehouse", for_update=True)
					!= warehouse
				):
					foreign_stock_error(item, warehouse)
				if frappe.get_cached_value("Item", item, "has_batch_no"):
					batch = row.batch_no or movement_batch(
						frappe.get_doc("Sample Loan In", row.parent), row, True
					)
					batches[warehouse, batch] += qty
		for warehouse in locations:
			for bound in sample_units.own_units(doc.company, item, warehouse, lock=True):
				required[warehouse] += bound.qty
				if bound.batch_no:
					batches[warehouse, bound.batch_no] += bound.qty
		for warehouse, qty in required.items():
			actual = frappe.db.get_value(
				"Bin", {"item_code": item, "warehouse": warehouse}, "actual_qty", for_update=True
			)
			if flt(actual) + EPSILON < qty:
				foreign_stock_error(item, warehouse)
		for (warehouse, batch), qty in batches.items():
			actual = get_batch_qty(
				item_code=item,
				warehouse=warehouse,
				batch_no=batch,
				for_stock_levels=True,
				ignore_reserved_stock=True,
				do_not_check_future_batches=True,
			)
			if flt(actual) + EPSILON < qty:
				foreign_stock_error(item, warehouse)


def foreign_stock_error(item, warehouse):
	frappe.throw(
		_(
			"This movement would consume borrowed samples of {0} in {1}. Use the sample loan or return document."
		).format(frappe.utils.escape_html(item), frappe.utils.escape_html(warehouse))
	)


def returnable_warehouses(parent, source, buckets, lock=False):
	_, away = settings.warehouses(parent.company)
	storages = set(settings.storage_warehouses(parent.company)) | {source.loan_warehouse}
	allowed = {
		w: q
		for w, q in buckets.items()
		if q > EPSILON and w != away and (w in storages or state(w) == "Rejected")
	}
	if not allowed and any(q > EPSILON for q in buckets.values()):
		actual = voucher_line(parent, source, lock).t_warehouse
		if state(actual) == "Available" and actual != away and buckets.get(actual, 0) > EPSILON:
			allowed[actual] = buckets[actual]
	return allowed


def prepare_return(doc):
	inward = doc.doctype == "Sample Loan In Return"
	parenttype, link, key = (
		("Sample Loan In", "sample_loan_in", "loan_in_item")
		if inward
		else ("Sample Loan Out", "sample_loan_out", "loan_out_item")
	)
	if not doc.get(link):
		frappe.throw(_("Select the original sample loan."))
	lock = doc.docstatus == 1
	company = frappe.db.get_value(parenttype, doc.get(link), "company")
	if doc.company and doc.company != company:
		frappe.throw(_("The return and original sample loan must belong to the same company."))
	doc.company = company
	if lock:
		lock_company(company)
	parent = frappe.get_doc(parenttype, doc.get(link), for_update=lock)
	check_source(parent)
	voucher_date = (
		frappe.db.get_value("Stock Entry", parent.stock_entry_reference, "posting_date")
		if parent.stock_entry_reference
		else None
	)
	if any(d and getdate(doc.return_date) < getdate(d) for d in (parent.loan_date, voucher_date)):
		frappe.throw(_("The return date cannot precede the original loan or its stock posting date."))
	source_rows = {r.name: r for r in parent.items}
	requested = {row.get(key) for row in doc.items}
	balances = (
		return_balances([r for r in parent.items if r.name in requested], doc.return_date, lock)
		if inward
		else {}
	)
	allocated = defaultdict(float)
	by_warehouse = defaultdict(float)
	to_remove = defaultdict(float)
	moves = []
	for row in doc.items:
		if not row.get(key) and not inward and row.serial_no:
			matches = [s.name for s in parent.items if s.serial_no == row.serial_no]
			if len(matches) == 1:
				row.set(key, matches[0])
		source = source_rows.get(row.get(key))
		if not source or source.disposition in ("Sold", "Scrapped"):
			frappe.throw(_("Row {0}: select an open row from the original sample loan.").format(row.idx))
		for field, value in (
			("item_code", source.item_code),
			("serial_no", source.serial_no),
			("sample_number", source.get("sample_number") or source.serial_no),
			("batch_no", movement_batch(parent, source, lock)),
		):
			if row.get(field) and row.get(field) != value:
				frappe.throw(
					_("Row {0}: item, serial and batch must match the original row.").format(row.idx)
				)
			row.set(field, value)
		validate_identity(row, company)
		allocated[source.name] += flt(row.qty)
		returned = flt(source.qty if source.returned else source.returned_qty)
		if allocated[source.name] > flt(source.qty) - returned + EPSILON:
			frappe.throw(_("Row {0}: Return qty exceeds remaining loan qty.").format(row.idx))
		if inward:
			buckets = balances[source.name]
			allowed = returnable_warehouses(parent, source, buckets, lock)
			if not row.loan_warehouse:
				row.loan_warehouse = (
					source.loan_warehouse if source.loan_warehouse in allowed else next(iter(allowed), None)
				)
			from_wh, to_wh, origin = row.loan_warehouse, None, source.name
			by_warehouse[source.name, from_wh] += flt(row.qty)
			if by_warehouse[source.name, from_wh] > allowed.get(from_wh, 0) + EPSILON:
				frappe.throw(
					_("Row {0}: this quantity is still on loan or has not been released.").format(row.idx)
				)
		else:
			line = voucher_line(parent, source, lock)
			from_wh = line.t_warehouse
			to_wh = line.s_warehouse
			settings.require_warehouse(company, to_wh)
			for field, value in (("source_warehouse", to_wh), ("loan_warehouse", from_wh)):
				if row.get(field) and row.get(field) != value:
					frappe.throw(
						_("Row {0}: use the warehouse from the original stock movement.").format(row.idx)
					)
				row.set(field, value)
			origin = source.loan_in_item
			if not origin and row.serial_no:
				candidates = origins(company, row.item_code, serial=row.serial_no, lock=lock)
				if len(candidates) > 1:
					reconcile(source)
				origin = candidates[0].name if candidates else None
			if origin:
				if origin not in balances:
					original = frappe.get_doc("Sample Loan In Item", origin, for_update=lock)
					balances.update(return_balances([original], doc.return_date, lock))
				by_warehouse[origin, from_wh] += flt(row.qty)
				if by_warehouse[origin, from_wh] > balances[origin].get(from_wh, 0) + EPSILON:
					reconcile(source)
		warehouse_allowed(from_wh, company)
		to_remove[row.item_code, from_wh] += flt(row.qty)
		if to_remove[row.item_code, from_wh] > available_stock(row.item_code, from_wh)[0] + EPSILON:
			frappe.throw(_("Row {0}: insufficient available sample stock.").format(row.idx))
		if (
			row.serial_no
			and frappe.db.get_value("Serial No", row.serial_no, "warehouse", for_update=lock) != from_wh
		):
			frappe.throw(_("Row {0}: serial number is not in the return warehouse.").format(row.idx))
		moves.append((row, from_wh, to_wh, origin))
	doc.return_qty = sum(flt(row.qty) for row in doc.items)
	return moves


def record_return(doc, cancel=False):
	from client_akivision.utils import sample_loan

	inward = doc.doctype == "Sample Loan In Return"
	key = "loan_in_item" if inward else "loan_out_item"
	parent = frappe.get_doc(
		"Sample Loan In" if inward else "Sample Loan Out",
		doc.get("sample_loan_in" if inward else "sample_loan_out"),
		for_update=True,
	)
	changes = defaultdict(float)
	for row in doc.items:
		ref = row.get(key)
		if not ref and not inward:
			ref = next((s.name for s in parent.items if s.serial_no == row.serial_no and row.serial_no), None)
		if not ref:
			reconcile(row)
		changes[ref] += flt(row.qty or (1 if row.serial_no else 0))
	for source in parent.items:
		if source.name not in changes:
			continue
		prior = flt(source.qty if source.returned else source.returned_qty)
		total = prior + (-1 if cancel else 1) * changes[source.name]
		if total < -EPSILON or total > flt(source.qty) + EPSILON:
			reconcile(source)
		done = total >= flt(source.qty) - EPSILON
		last = current_rows(
			f"""SELECT p.name,p.return_date FROM `tab{doc.doctype} Item` r
			JOIN `tab{doc.doctype}` p ON p.name=r.parent WHERE p.docstatus=1 AND r.{key}=%s
			ORDER BY p.return_date DESC,p.creation DESC LIMIT 1""",
			(source.name,),
			True,
		)
		values = dict(
			returned_qty=total,
			returned=int(done),
			disposition="Returned" if done else "",
			return_reference=last[0].name if last else None,
			return_date=last[0].return_date if last else source.historical_return_date,
		)
		if not inward:
			values["status"] = "已归还" if done else ("Partially Returned" if total > EPSILON else "借出中")
		frappe.db.set_value(source.doctype, source.name, values)
	(
		sample_loan.update_parent_return_status_for_loan_in
		if inward
		else sample_loan.update_parent_return_status
	)(parent.name)


def submit_return(doc):
	stock_entry(doc, doc.flags.sample_moves)
	record_return(doc)
	doc.db_set("status", "Returned")


def cancel_return(doc):
	lock_company(doc.company)
	cancel_stock(doc)
	record_return(doc, cancel=True)
	doc.db_set("status", "Cancelled")
