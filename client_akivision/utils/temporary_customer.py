"""Temporary Customer identities and their one-time promotion to an AC number."""

import re
from contextlib import contextmanager
from contextvars import ContextVar

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.model.rename_doc import rename_doc
from frappe.utils import cint
from frappe.utils.global_search import delete_for_document

from client_akivision.utils import access_policy, customer_numbering, party_numbering
from client_akivision.utils.order_record_permissions import get_current_sales_person

TEMP = "custom_aki_is_temporary"
NUMBER = "custom_aki_temporary_number"
SHORT_NAME = "custom_aki_customer_short_name"
SERIES = "AKI-CUSTOMER-TEMP"
PREFIX = "TMP-"
_operation = ContextVar("aki_customer_lifecycle_document", default=None)


@contextmanager
def _changing(doc):
	token = _operation.set(doc)
	try:
		yield
	finally:
		_operation.reset(token)


def ensure_schema():
	former_identity = f"eval:doc.{NUMBER} && !doc.{TEMP}"
	create_custom_fields({
		"Customer": [
			{
				"fieldname": TEMP, "label": "Temporary Customer", "fieldtype": "Check",
				"insert_after": customer_numbering.CODE_FIELD, "default": "0", "read_only": 1,
				"no_copy": 1, "in_standard_filter": 1,
			},
			{
				"fieldname": NUMBER, "label": "Original Temporary Customer Number", "fieldtype": "Data",
				"insert_after": TEMP, "read_only": 1, "no_copy": 1, "unique": 1,
				"in_global_search": 1, "depends_on": former_identity,
			},
			{
				"fieldname": SHORT_NAME, "label": "Original Customer Short Name", "fieldtype": "Data",
				"insert_after": NUMBER, "read_only": 1, "no_copy": 1,
				"in_global_search": 1, "depends_on": former_identity,
			},
		],
	})
	meta = frappe.get_meta("Customer")
	fields = [field.strip() for field in (meta.search_fields or "").split(",") if field.strip()]
	extra = [field for field in (NUMBER, SHORT_NAME) if field not in fields]
	if extra:
		make_property_setter("Customer", None, "search_fields", ", ".join(fields + extra), "Data", for_doctype=True)
	sync_number_series()


def sync_number_series():
	"""Account for numbers stored before installation or while AC numbering was disabled."""
	if not frappe.get_meta("Customer").has_field(NUMBER):
		return
	current = party_numbering.lock_sequence(SERIES)
	maximum = max(
		party_numbering.historical_maximum("Customer", field, PREFIX) or 0
		for field in (customer_numbering.CODE_FIELD, NUMBER)
	)
	party_numbering.advance_locked_sequence(SERIES, current, min(maximum, party_numbering.MAX_SERIES_VALUE))


def _allocate_number():
	current = party_numbering.lock_sequence(SERIES)
	customer = frappe.qb.DocType("Customer")
	for value in range(current + 1, party_numbering.MAX_SERIES_VALUE + 1):
		number = f"{PREFIX}{value:05}"
		# Check indexed identities under the sequence lock, including retired numbers.
		used = (
			(customer.name == number) | (customer[customer_numbering.CODE_FIELD] == number)
			| (customer[NUMBER] == number)
		)
		if not frappe.qb.from_(customer).select(customer.name).where(used).limit(1).for_update().run():
			party_numbering.advance_locked_sequence(SERIES, current, value)
			return number
	frappe.throw(_("The {0} numbering sequence has reached its limit.").format(PREFIX))


def reserved(value):
	return isinstance(value, str) and bool(re.fullmatch(r"TMP-[0-9]+", value.strip(), re.I))


def is_managed_number(value):
	if not reserved(value):
		return False
	return customer_numbering.enabled() or (
		frappe.get_meta("Customer").has_field(NUMBER) and frappe.db.exists("Customer", {NUMBER: value.strip()})
	)


def original_number_match(value):
	"""Only an authorized reader may resolve a former number to a Customer ID."""
	if reserved(value) and frappe.get_meta("Customer").has_field(NUMBER):
		name = frappe.db.get_value("Customer", {NUMBER: value.strip()}, "name")
		if name:
			frappe.get_doc("Customer", name).check_permission("read")
			return name
	return None


def customers_named(value, *, lock=False):
	"""Consider current and original names together so an old workbook cannot choose the wrong party."""
	customer = frappe.qb.DocType("Customer")
	names = customer.customer_name == value
	if frappe.get_meta("Customer").has_field(SHORT_NAME):
		names |= customer[SHORT_NAME] == value
	query = frappe.qb.from_(customer).select(customer.name).where(names).orderby(customer.name).limit(2)
	return (query.for_update() if lock else query).run(pluck=True)


def historical_short_name(doc, identifier, name):
	return (
		reserved(identifier) and not doc.get(TEMP)
		and identifier.strip().upper() == doc.get(NUMBER)
		and isinstance(name, str) and name.strip() == doc.get(SHORT_NAME)
	)


def validate_identity(doc):
	if not doc.meta.has_field(TEMP):
		return
	old = doc.get_doc_before_save()
	if doc is _operation.get():
		return
	for field in (TEMP, NUMBER, SHORT_NAME):
		if (doc.get(field) or 0) != ((old.get(field) if old else None) or 0):
			frappe.throw(_("Use the temporary customer actions to change its registration details."))
	code = customer_numbering.CODE_FIELD
	if (not old and is_managed_number(doc.name)) or (
		(not old or doc.get(code) != old.get(code)) and (is_managed_number(doc.get(code)) or doc.get(TEMP))
	):
		frappe.throw(_("Temporary customer numbers are assigned by the system."))


def check_rename(doc, new, merge):
	if doc.get(TEMP) and doc is not _operation.get():
		frappe.throw(_("Use Convert to Formal Customer to change a temporary customer number."))
	if (not merge and is_managed_number(new)) or (merge and doc.get(NUMBER)):
		frappe.throw(_("The original temporary customer number must remain traceable."))
	if merge and doc.meta.has_field(TEMP) and frappe.db.get_value("Customer", new, TEMP, for_update=True):
		frappe.throw(_("A temporary customer cannot be the target of a customer merge."))


def is_maintainer():
	return access_policy.is_admin() or access_policy.MAINTAINER in access_policy.roles()


def can_promote(doc):
	if not doc.has_permission("write"):
		return False
	return is_maintainer() or bool(
		doc.get("custom_responsible_sales_person") and doc.custom_responsible_sales_person == get_current_sales_person()
	)


def _require_numbering():
	if not customer_numbering.enabled():
		frappe.throw(_("Enable AC customer numbering in Selling Settings first."))
	customer_numbering.check_naming_rules()


def _name(value):
	value = value.strip()
	if not value or len(value) > 140:
		frappe.throw(_("Enter a customer name of 1 to 140 characters."))
	return value


def _run_registration(action, *args):
	# MariaDB may reject a stale snapshot at the sequence lock or a later link
	# update. Replay the whole operation only if it owns all writes in the request.
	owns_writes = not frappe.db.transaction_writes
	for attempt in range(3):
		try:
			return action(*args)
		except frappe.QueryDeadlockError:
			if not owns_writes or attempt == 2:
				raise
			frappe.db.rollback()


@frappe.whitelist(methods=["POST"])
def create(short_name: str):
	return _run_registration(_create, _name(short_name))


def _create(short_name):
	doc = frappe.new_doc("Customer")
	doc.check_permission("create")
	_require_numbering()
	doc.customer_name = short_name
	doc.custom_responsible_sales_person = get_current_sales_person()
	number = _allocate_number()
	doc.update({TEMP: 1, NUMBER: number, SHORT_NAME: short_name, customer_numbering.CODE_FIELD: number})
	with _changing(doc):
		doc.insert(set_name=number)
	return doc.name


@frappe.whitelist(methods=["POST"])
def promote(temporary_number: str, full_name: str, confirm_distinct: bool = False):
	if not reserved(temporary_number):
		frappe.throw(_("Temporary customer not found."), frappe.DoesNotExistError)
	return _run_registration(_promote, temporary_number.strip().upper(), _name(full_name), confirm_distinct)


def _promote(temporary_number, full_name, confirm_distinct):
	# Use the same lock order as normal AC creation, then recheck the identity under lock.
	party_numbering.lock_sequence(customer_numbering.SERIES)
	# The unique original number survives the primary-key rename. Concurrent callers
	# lock the same row and the second sees the completed promotion.
	current = frappe.db.get_value("Customer", {NUMBER: temporary_number}, "name", for_update=True)
	if not current:
		frappe.throw(_("Temporary customer not found."), frappe.DoesNotExistError)
	doc = frappe.get_doc("Customer", current, for_update=True)
	if not can_promote(doc):
		frappe.throw(_("Only the responsible sales person or a master data maintainer may convert this customer."),
			frappe.PermissionError)
	if not doc.get(TEMP):
		return {"name": doc.name}
	_require_numbering()
	duplicate = frappe.db.get_value("Customer", {TEMP: 0, "customer_name": full_name}, "name", for_update=True)
	if duplicate and not (is_maintainer() and cint(confirm_distinct)):
		return {"review_required": True, "can_confirm": is_maintainer()}
	new = customer_numbering.allocate()
	with _changing(doc):
		rename_doc(doc=doc, new=new, show_alert=False, rebuild_search=False)
	# Save and index only the surviving identity. Validation and the rename share a transaction.
	formal = frappe.get_doc("Customer", new)
	formal.customer_name = full_name
	formal.save()
	delete_for_document(doc)
	return {"name": new}


def clear_retired_search_entries():
	"""An older queued Desk search update may arrive after its Customer was promoted."""
	if frappe.conf.disable_global_search or not frappe.get_meta("Customer").has_field(NUMBER):
		return
	customer = frappe.qb.DocType("Customer")
	search = frappe.qb.Table("__global_search")
	former = frappe.qb.from_(customer).select(customer[NUMBER]).where(
		(customer[TEMP] == 0) & (customer[NUMBER] != customer.name)
	)
	frappe.qb.from_(search).delete().where(
		(search.doctype == "Customer") & search.name.like(f"{PREFIX}%") & search.name.isin(former)
	).run()
