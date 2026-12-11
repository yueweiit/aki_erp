"""Site opt-in for customer numbers with an independent AC sequence."""

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import cint

from client_akivision.utils import party_numbering

SERIES = "AKI-CUSTOMER-AC"
PREFIX = "AC"
SETTINGS = "Selling Settings"
ENABLED_FIELD = "custom_aki_customer_auto_numbering"
BASELINE_FIELD = "custom_aki_customer_number_baseline"
CODE_FIELD = "custom_customer_code"


def ensure_schema():
	create_custom_fields({
		SETTINGS: [
			{
				"fieldname": ENABLED_FIELD,
				"label": "Automatically Assign AC Customer Numbers",
				"fieldtype": "Check",
				"insert_after": "cust_master_name",
				"default": "0",
			},
			{
				"fieldname": BASELINE_FIELD,
				"label": "Confirmed AC Numbering Baseline",
				"description": "Enter the last confirmed AC customer number. AC000 sets the first number to AC001.",
				"fieldtype": "Data",
				"insert_after": ENABLED_FIELD,
				"depends_on": f"eval:doc.{ENABLED_FIELD}",
			},
		],
	})
	frappe.db.sql("INSERT IGNORE INTO `tabSeries` (name, current) VALUES (%s, 0)", SERIES)


def enabled():
	return bool(
		frappe.get_meta(SETTINGS).has_field(ENABLED_FIELD)
		and cint(frappe.db.get_single_value(SETTINGS, ENABLED_FIELD))
	)


def historical_maximum():
	return party_numbering.historical_maximum("Customer", CODE_FIELD, PREFIX)


def read_baseline(value):
	if not str(value or "").strip():
		return None
	baseline = party_numbering.numeric_code(value, PREFIX)
	if baseline is None or baseline >= party_numbering.MAX_SERIES_VALUE:
		frappe.throw(_("Enter a valid AC customer number as the baseline, for example AC000."))
	return baseline


def missing_baseline_message():
	return _("No AC numbering baseline exists. Confirm the customer numbering baseline before enabling automatic numbering.")


def check_naming_rules():
	autoname = (frappe.get_meta("Customer").autoname or "").lower()
	rules = frappe.cache_manager.get_doctype_map(
		"Document Naming Rule",
		"Customer",
		filters={"document_type": "Customer", "disabled": 0},
		order_by="priority desc",
	)
	if autoname in {"prompt", "uuid", "autoincrement"} or rules:
		frappe.throw(_("Customer AC numbering conflicts with the current Customer document naming rule."))


def validate_settings(doc, method=None):
	if not cint(doc.get(ENABLED_FIELD)):
		return
	if doc.cust_master_name == "Naming Series":
		frappe.throw(_("Choose Customer Name or Auto Name before enabling AC customer numbering."))
	check_naming_rules()
	baseline = read_baseline(doc.get(BASELINE_FIELD))
	current = party_numbering.lock_sequence(SERIES)
	if baseline is None and current == 0 and historical_maximum() is None:
		frappe.throw(missing_baseline_message())
	if baseline is not None:
		# Publish the confirmed floor and the setting in the same transaction.
		party_numbering.advance_locked_sequence(SERIES, current, baseline)
	previous = doc.get_doc_before_save()
	if not (cint(previous.get(ENABLED_FIELD)) if previous else enabled()):
		from client_akivision.utils.temporary_customer import sync_number_series

		sync_number_series()


def prepare_customer_name(doc, method=None):
	if enabled():
		check_naming_rules()
	if frappe.flags.in_import:
		code = str(doc.get(CODE_FIELD) or "").strip()
		if code:
			if doc.name and str(doc.name).strip() != code:
				frappe.throw(_("The imported Customer ID and customer number refer to different records."))
			doc.name = code


def allocate():
	return party_numbering.allocate(
		SERIES,
		PREFIX,
		historical_maximum,
		missing_baseline_message(),
		baseline=read_baseline(frappe.db.get_single_value(SETTINGS, BASELINE_FIELD)),
	)


def has_managed_number(name, code):
	return name == code and party_numbering.numeric_code(name, PREFIX) is not None


def validate_customer_number(doc, method=None):
	from client_akivision.utils.temporary_customer import validate_identity

	validate_identity(doc)
	if doc.is_new():
		if enabled():
			# Explicit imports can bypass autoname. Observe their ID before inserting the row.
			doc.set(CODE_FIELD, doc.name)
			party_numbering.observe(SERIES, PREFIX, doc.name)
		return

	previous = doc.get_doc_before_save()
	if (
		previous
		and has_managed_number(previous.name, previous.get(CODE_FIELD))
		and doc.get(CODE_FIELD) != previous.get(CODE_FIELD)
	):
		frappe.throw(_("Use Rename to change an AC customer number."))


def boot_session(bootinfo):
	from client_akivision.utils.temporary_customer import TEMP

	bootinfo.aki_customer_auto_numbering = enabled()
	bootinfo.aki_temporary_customers = bool(
		bootinfo.aki_customer_auto_numbering and frappe.get_meta("Customer").has_field(TEMP)
		and frappe.get_doc({"doctype": "Customer"}).has_permission("create")
	)
