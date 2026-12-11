"""Track a physical label on quantity-based items through the native sample stock vouchers."""

import hashlib

import frappe
from frappe import _
from frappe.utils import flt, get_datetime

from client_akivision.utils.supply_stock import EPSILON, lock_company

UNIT = "AKI Sample Unit"
BODY = "custom_aki_sample_body_no"
MOVEMENT_KEY = "custom_aki_sample_number_key"


def number_key(number):
	"""Ignore case while retaining distinctions such as full-width characters and accents."""
	return hashlib.sha256(number.strip().casefold().encode()).hexdigest()


def current(company, item, number, lock=False):
	from client_akivision.utils.sample_custody import current_rows

	rows = current_rows(
		"""SELECT name,warehouse,batch_no,origin_row,stock_entry,posting_datetime
		FROM `tabAKI Sample Unit` WHERE company=%s AND item_code=%s AND number_key=%s""",
		(company, item, number_key(number)),
		lock,
	)
	return rows[0] if rows else None


def own_units(company, item, warehouse, lock=False):
	"""External units are already protected by their original receipt."""
	from client_akivision.utils.sample_custody import current_rows

	return current_rows(
		"""SELECT batch_no,COUNT(*) AS qty FROM `tabAKI Sample Unit`
		WHERE company=%s AND item_code=%s AND warehouse=%s AND IFNULL(origin_row,'')=''
		GROUP BY batch_no""",
		(company, item, warehouse),
		lock,
	)


def body_number(row):
	"""Quantity-based sample labels never enter ERPNext's native serial bundle."""
	if row.get("sample_number") and not frappe.get_cached_value("Item", row.item_code, "has_serial_no"):
		return row.sample_number
	return None


def wrong_location():
	frappe.throw(_("This sample number is unavailable for the selected warehouse, owner or batch."))


def posting_time(entry):
	return get_datetime(f"{entry.posting_date} {entry.posting_time or '00:00:00'}")


def move_units(entry, cancel=False):
	rows = [r for r in entry.items if r.get(BODY)]
	if not rows:
		return
	lock_company(entry.company)
	seen = set()
	for row in rows:
		number = row.get(BODY)
		digest = number_key(number)
		identity = (row.item_code, digest)
		if identity in seen or abs(flt(row.transfer_qty) - 1) > EPSILON:
			frappe.throw(_("Enter each numbered sample once, with a quantity of one."))
		seen.add(identity)
		unit = current(entry.company, row.item_code, number, lock=True)
		if cancel:
			if not unit or unit.stock_entry != entry.name:
				frappe.throw(_("Reverse the later sample movement before cancelling this voucher."))
			previous = frappe.db.sql(
				"""SELECT d.t_warehouse AS warehouse,d.batch_no,d.custom_aki_sample_origin AS origin_row,
					se.name AS stock_entry,TIMESTAMP(se.posting_date,se.posting_time) AS posting_datetime
				FROM `tabStock Entry Detail` d JOIN `tabStock Entry` se ON se.name=d.parent
				WHERE se.docstatus=1 AND se.company=%s AND d.item_code=%s AND d.custom_aki_sample_number_key=%s AND se.name!=%s
				ORDER BY se.posting_date DESC,se.posting_time DESC,se.creation DESC LIMIT 1 FOR UPDATE""",
				(entry.company, row.item_code, digest, entry.name),
				as_dict=True,
			)
			if previous:
				frappe.db.set_value(UNIT, unit.name, previous[0])
			else:
				frappe.db.delete(UNIT, {"name": unit.name})
			continue
		if unit and unit.stock_entry == entry.name:
			continue
		at = posting_time(entry)
		if unit and unit.posting_datetime and at < unit.posting_datetime:
			frappe.throw(_("This sample number has a later posted movement."))
		if unit and unit.warehouse:
			if (
				unit.warehouse != row.s_warehouse
				or (unit.batch_no or "") != (row.batch_no or "")
				or (unit.origin_row or "") != (row.get("custom_aki_sample_origin") or "")
			):
				wrong_location()
		elif row.s_warehouse and (
			unit
			or entry.get("custom_akivision_sample_loan_doctype") != "Sample Loan Out"
			or row.get("custom_aki_sample_origin")
		):
			wrong_location()
		values = dict(
			warehouse=row.t_warehouse,
			batch_no=row.batch_no,
			origin_row=row.get("custom_aki_sample_origin"),
			stock_entry=entry.name,
			posting_datetime=at,
		)
		if unit:
			frappe.db.set_value(UNIT, unit.name, values)
		else:
			frappe.get_doc(
				dict(
					doctype=UNIT,
					name=frappe.generate_hash(length=32),
					number_key=digest,
					company=entry.company,
					item_code=row.item_code,
					sample_number=number,
					**values,
				)
			).db_insert()
