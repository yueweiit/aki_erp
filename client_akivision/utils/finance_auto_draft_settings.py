import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import get_datetime, now_datetime

FINANCE_ENABLED_AT = "auto_draft_finance_enabled_at"


def get_enabled_at():
	if not frappe.get_meta("System Settings").has_field(FINANCE_ENABLED_AT):
		return None
	# The typed single-value getter converts a blank Datetime to datetime.min.
	value = frappe.get_system_settings(FINANCE_ENABLED_AT)
	return get_datetime(value) if value else None


def ensure_schema():
	"""Add missing fields and activate a newly added setting on configured sites."""
	add_enabled_at = not frappe.get_meta("System Settings").has_field(FINANCE_ENABLED_AT)
	fields = {}
	if add_enabled_at:
		fields["System Settings"] = [
			{
				"fieldname": FINANCE_ENABLED_AT,
				"label": "Finance Auto Draft Reminder Enabled At",
				"fieldtype": "Datetime",
				"hidden": 1,
				"read_only": 1,
			}
		]

	if (
		frappe.db.exists("DocType", "Purchase Follow Up")
		and not frappe.get_meta("Purchase Follow Up").has_field("auto_reconciliation_statement")
	):
		fields["Purchase Follow Up"] = [
			{
				"fieldname": "auto_reconciliation_statement",
				"label": "自动创建来源对账单",
				"fieldtype": "Link",
				"options": "China Reconciliation Statement",
				"hidden": 1,
				"read_only": 1,
			}
		]

	if fields:
		create_custom_fields(fields, update=False)
	if add_enabled_at and frappe.is_setup_complete() and not get_enabled_at():
		frappe.db.set_single_value("System Settings", FINANCE_ENABLED_AT, now_datetime())


def after_app_install(app_name):
	if app_name == "china_finance":
		ensure_schema()


def initialize_on_setup(_args):
	"""Record the cutoff after the wizard has saved the site's timezone."""
	if frappe.get_meta("System Settings").has_field(FINANCE_ENABLED_AT):
		frappe.db.set_single_value("System Settings", FINANCE_ENABLED_AT, now_datetime())
