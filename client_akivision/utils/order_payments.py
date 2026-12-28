"""Atomic order allocations. All writers lock the original orders in the same order."""

import hashlib
import json
import re
from collections import defaultdict
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.meta import get_field_precision
from frappe.utils import get_datetime, nowdate

from client_akivision.client_akivision.doctype.aki_order_payment.aki_order_payment import REGISTRATION
from client_akivision.utils import order_ledger as ledger
from client_akivision.utils import submit_retry
from client_akivision.utils.amount_protection import reject

METHODS = ("Bank", "Cash", "Acceptance", "Other")
MAX_LINES = 100


def run_write(operation, order_type, company, *args):
	"""Retry the entire standalone transaction with the same payload and request ID."""
	def attempt():
		ledger.check_access(order_type, company, write=True)
		return operation(order_type, company, *args)

	def reauthorize():
		ledger.protection.invalidate()
		frappe.flags.pop("aki_role_profiles", None)

	# A caller with pending writes owns the rollback boundary.
	if frappe.db.transaction_writes:
		return attempt()
	return submit_retry._retry(
		attempt, retry_on=(frappe.QueryDeadlockError, frappe.QueryTimeoutError), before_retry=reauthorize,
	)


def digest(value):
	return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def money(value, precision):
	text = str(value).strip()
	if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,9})?", text):
		reject(_("Enter a non-negative amount using the order currency precision."))
	number = Decimal(text)
	if number != number.quantize(Decimal(1).scaleb(-precision)):
		reject(_("Enter a non-negative amount using the order currency precision."))
	return number


def _text(value, length=140):
	if not isinstance(value, str) or len(value) > length or "\x00" in value:
		reject(_("Check the length and format of the payment details."))
	return value.strip()


def get_orders(order_type, company, names, *, lock=False):
	if not names or len(set(names)) != len(names) or len(names) > MAX_LINES:
		reject(_("Choose between 1 and 100 distinct orders."))
	party = ledger.identifiers(order_type)[0]
	orders = frappe.db.sql(
		f"""SELECT o.name, o.{party} AS party, o.company, o.currency, o.grand_total, o.creation,
			o.docstatus, o.status
		FROM `tab{order_type}` o WHERE o.company=%(company)s AND o.name IN %(names)s
			AND o.docstatus IN (1,2) {ledger.scope(order_type)}
		ORDER BY o.name {"FOR UPDATE" if lock else ""}""",
		{"company": company, "names": tuple(sorted(names))}, as_dict=True,
	)
	if {r.name for r in orders} != set(names):
		reject(_("Some orders are unavailable. Refresh and check your permissions."), frappe.PermissionError)
	for row in orders:
		row.grand_total = Decimal(str(row.grand_total))
	return {r.name: r for r in orders}


def history(order_type, company, names, *, lock=False):
	# Use current reads after the order locks even on REPEATABLE READ connections.
	rows = frappe.db.sql(
		f"""SELECT e.name, e.entry_kind, e.party, e.currency, e.creation, a.order_no, a.amount, a.order_total
		FROM `tabAKI Order Payment Allocation` a JOIN `tabAKI Order Payment` e ON e.name=a.parent
		WHERE e.company=%s AND e.order_type=%s AND a.order_no IN %s
			AND e.reversed_by IS NULL AND e.entry_kind!='Reversal'
		ORDER BY a.order_no, {ledger.REFERENCE_ORDER}"""
		+ (" FOR UPDATE" if lock else ""),
		(company, order_type, tuple(sorted(names))), as_dict=True,
	)
	result = defaultdict(list)
	for row in rows:
		result[row.order_no].append(row)
	return result


def _net(rows):
	return sum((-1 if r.entry_kind == "Refund" else 1) * Decimal(str(r.amount)) for r in rows)


def _checked_amount(order, rows, kind, amount):
	if any((r.party, r.currency) != (order.party, order.currency) for r in rows):
		reject(_("The counterparty or currency changed. Review the payment history."))
	changed = rows and Decimal(str(rows[0].order_total)) != order.grand_total
	if kind == "Reconcile":
		if not changed or order.docstatus != 1 or order.status in ("Closed", "Cancelled"):
			reject(_("The order amount change is no longer available. Refresh the ledger."))
		if _net(rows) > order.grand_total:
			reject(_("Refund the excess before confirming the order amount change."))
		return
	if kind == "Payment" and changed:
		reject(_("Confirm the order amount change before registering another payment."))
	old = order.creation < get_datetime(frappe.db.get_global(ledger.START))
	opened = any(r.entry_kind == "Opening" for r in rows)
	if kind == "Opening":
		if not old or opened or order.docstatus != 1 or amount > order.grand_total:
			reject(_("Opening balance is unavailable or exceeds the order total."))
		return
	if kind == "Terms":
		if order.docstatus != 1 or any(r.entry_kind == "Terms" for r in rows):
			reject(_("Reverse the previous due date before setting a new one."))
		return
	if old and not opened:
		reject(_("Confirm the opening balance first, including a zero balance."))
	if amount <= 0:
		reject(_("Each payment or refund must be greater than zero."))
	paid = _net(rows)
	if kind == "Refund":
		if amount > paid:
			reject(_("The refund exceeds the net amount registered."))
	elif order.docstatus != 1 or order.status in ("Closed", "Cancelled") or paid + amount > order.grand_total:
		reject(_("Order closed or payment exceeds the remaining balance. Refresh the ledger."))


def _request(order_type, company, request_id, data):
	if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", request_id):
		reject(_("Invalid registration ID. Refresh and try again."))
	key = digest([frappe.session.user, order_type, company, request_id])
	signature = digest(data)
	return key, signature


def _retry(key, signature):
	existing = frappe.db.sql(
		"SELECT name,request_digest FROM `tabAKI Order Payment` WHERE request_id=%s FOR UPDATE", key,
		as_dict=True,
	)
	if existing:
		if existing[0].request_digest != signature:
			reject(_("This registration ID has already been used."))
		return existing[0].name


def _insert(values, lines, key, signature):
	# Internal records have no generic Desk CRUD permissions. Only call after
	# validating the cashier, access to every order and all allocations.
	doc = frappe.get_doc({
		"doctype": ledger.ENTRY, **values, "allocations": lines,
		"request_id": key, "request_digest": signature,
	})
	doc.flags.registration = REGISTRATION
	doc.insert(ignore_permissions=True)
	return doc.name


def _line(order, amount):
	return {"order_no": order.name, "currency": order.currency, "amount": amount, "order_total": order.grand_total}


def precision(order_type, currency):
	return get_field_precision(frappe.get_meta(order_type).get_field("grand_total"), currency=currency)


def prepare(order_type, company, payload, request_id, proof=None):
	"""Build a single-party registration from server-verified sources."""
	if not isinstance(payload, dict) or payload.get("kind") not in ("Opening", "Payment", "Refund", "Terms", "Reconcile"):
		reject(_("Choose a valid order payment action."))
	kind = payload["kind"]
	if proof and kind not in ("Opening", "Payment", "Refund"):
		reject(_("Select an opening, payment or refund entry for the proof file."))
	lines = payload.get("lines")
	if not isinstance(lines, list) or not lines or not all(isinstance(line, dict) for line in lines):
		reject(_("Select the orders to allocate."))
	if kind in ("Terms", "Opening", "Reconcile") and len(lines) != 1:
		reject(_("Select a single order for this action."))
	names = [_text(line.get("order_no")) for line in lines]
	orders = get_orders(order_type, company, names, lock=True)
	proof_signature = proof.fingerprint() if proof and kind == "Opening" else proof and proof.content
	key, signature = _request(order_type, company, request_id, [payload, proof_signature])
	if retry := _retry(key, signature):
		return retry
	records = history(order_type, company, names, lock=True)
	party, currency = payload.get("party"), payload.get("currency")
	if any((o.party, o.currency) != (party, currency) for o in orders.values()):
		reject(_("Choose orders for the same company, counterparty and currency."))
	digits = precision(order_type, currency)
	non_cash = kind in ("Terms", "Reconcile")
	allocations = []
	for line, name in zip(lines, names, strict=True):
		amount = Decimal(0) if non_cash else money(line.get("amount"), digits)
		_checked_amount(orders[name], records[name], kind, amount)
		allocation = _line(orders[name], amount)
		if kind == "Reconcile":
			previous = Decimal(str(records[name][0].order_total))
			if (
				money(line.get("previous_total"), digits) != previous
				or money(line.get("order_total"), digits) != orders[name].grand_total
				or money(line.get("paid"), digits) != _net(records[name])
			):
				reject(_("Order totals or payments changed. Refresh and review the amounts again."))
			allocation["previous_total"] = previous
		allocations.append(allocation)
	total = sum(line["amount"] for line in allocations)
	if not non_cash and total != money(payload.get("amount"), digits):
		reject(_("The allocation total must equal the transaction amount."))
	today = nowdate()
	start = str(frappe.db.get_global(ledger.START))[:10]
	entry = {
		"order_type": order_type, "company": company, "entry_kind": kind, "party": party, "currency": currency,
		"posting_date": start if kind == "Opening" else today, "amount": total,
		"remarks": _text(payload.get("remarks", ""), 500),
	}
	if kind == "Terms":
		entry["due_date"] = ledger.iso_date(payload.get("due_date"))
	if kind == "Reconcile" and not entry["remarks"]:
		reject(_("Enter the reason for confirming the order amount change."))
	if kind in ("Payment", "Refund"):
		day = ledger.iso_date(payload.get("date"))
		if not start <= day <= today or payload.get("method") not in METHODS:
			reject(_("Check the payment method and select a date between ledger activation and today."))
		entry.update(posting_date=day, payment_method=payload["method"])
		if reference := _text(payload.get("reference", "")):
			bank_key = digest([company, order_type, kind, reference.casefold()])
			if frappe.db.sql("SELECT name FROM `tabAKI Order Payment` WHERE reference_key=%s FOR UPDATE", bank_key):
				reject(_("This bank reference has already been registered."))
			entry.update(bank_reference=reference, reference_key=bank_key)
		if proof:
			entry["proof_type"] = proof.extension
	name = _insert(entry, allocations, key, signature)
	if proof:
		from client_akivision.utils import order_ledger_attachments

		order_ledger_attachments.save(proof, entry_id=name)
	return name


def register(order_type, company, payload, request_id):
	from client_akivision.utils.order_ledger_files import read_proof

	ledger.check_access(order_type, company, write=True)
	# Consume the request stream once. A retried insert must retain the same proof.
	return run_write(prepare, order_type, company, payload, request_id, read_proof())


def linked_entry(order_type, company, entry_id, *, lock=False):
	# Retrieve the entire split for permission checks, never an arbitrary visible subset.
	entry = frappe.db.get_value(ledger.ENTRY, {"name": entry_id, "company": company, "order_type": order_type},
		["name", "entry_kind", "party", "currency", "amount", "proof_type"], as_dict=True)
	if not entry:
		reject(_("You cannot access these order payments."), frappe.PermissionError)
	lines = frappe.get_all(ledger.ALLOCATION, filters={"parent": entry_id, "parenttype": ledger.ENTRY},
		fields=["order_no", "amount", "order_total", "currency"], order_by="idx")
	orders = get_orders(order_type, company, [r.order_no for r in lines], lock=lock)
	if any((o.party, o.currency) != (entry.party, entry.currency) for o in orders.values()):
		reject(_("You cannot access these order payments."), frappe.PermissionError)
	return entry, lines, orders


def reverse(order_type, company, entry_id, reason, request_id):
	return run_write(_reverse, order_type, company, entry_id, reason, request_id)


def _reverse(order_type, company, entry_id, reason, request_id):
	reason = _text(reason, 500)
	if not reason:
		reject(_("Enter a reason for reversing the entire entry."))
	entry, lines, orders = linked_entry(order_type, company, entry_id, lock=True)
	if entry.entry_kind == "Reconcile":
		reject(_("Order amount confirmations are audit records and cannot be reversed."))
	key, signature = _request(order_type, company, request_id, [entry_id, reason])
	if retry := _retry(key, signature):
		return retry
	records = history(order_type, company, orders, lock=True)
	for name, order in orders.items():
		rows = records[name]
		original = next((r for r in rows if r.name == entry.name), None)
		if not original:
			reject(_("Only an active entry can be reversed."))
		rest = [r for r in rows if r.name != entry.name]
		if entry.entry_kind == "Opening" and any(r.entry_kind in ("Payment", "Refund") for r in rest):
			reject(_("Reverse the subsequent payments and refunds first."))
		# A price cut can leave a legitimate overpayment. Undoing a mistaken refund
		# may restore it, but cannot create an excess from a subsequent payment.
		net = _net(rest)
		if net < 0 or (
			entry.entry_kind == "Refund" and net > order.grand_total
			and any(r.entry_kind == "Payment" and r.creation >= original.creation for r in rest)
		):
			reject(_("Reverse the subsequent payments and refunds first."))
	reversal = _insert({
		"order_type": order_type, "company": company, "party": entry.party, "currency": entry.currency,
		"entry_kind": "Reversal", "reverses": entry.name, "remarks": reason,
		"posting_date": nowdate(), "amount": entry.amount,
	}, lines, key, signature)
	# Keep the original bank reference and proof for audit, release only the active unique key.
	frappe.db.set_value(ledger.ENTRY, entry.name, {"reversed_by": reversal, "reference_key": None})
	return reversal
