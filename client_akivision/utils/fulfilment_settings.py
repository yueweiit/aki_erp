"""Company fulfilment settings and their site prerequisites for Desk."""

import frappe
from frappe import _
from frappe.utils import cint, cstr

from client_akivision.utils import automatic_delivery, supply_setup
from client_akivision.utils.quality_release import warehouse_allowed


PLAN_SUPPLY = supply_setup.PLAN_SUPPLY_FIELD
SERVICE_USER = "custom_aki_fulfilment_user"
WAREHOUSE_STATES = {
	"custom_aki_quarantine_warehouse": "Quarantine",
	"custom_aki_rejected_warehouse": "Rejected",
}
COMPANY_FIELDS = (
	"custom_aki_auto_delivery",
	"custom_enable_layered_manufacturing",
	PLAN_SUPPLY,
	"custom_aki_quality_hold",
	*WAREHOUSE_STATES,
	SERVICE_USER,
)


@frappe.whitelist(methods=["GET"])
def get_settings(company: str | None = None):
	frappe.only_for("System Manager")
	if not company:
		preferred = frappe.defaults.get_user_default("Company")
		visible = frappe.get_list("Company", pluck="name", filters={"name": preferred}, limit=1) if preferred else []
		if not visible:
			visible = frappe.get_list("Company", pluck="name", order_by="name", limit=1)
		if not visible:
			return None
		company = visible[0]

	doc = frappe.get_doc("Company", company)
	doc.check_permission("read")
	return _settings_snapshot(doc)


@frappe.whitelist(methods=["POST"])
def save_settings(company: str, modified: str, values: dict | str):
	frappe.only_for("System Manager")
	try:
		values = frappe.parse_json(values)
	except ValueError:
		frappe.throw(_("Invalid JSON payload."))
	if not isinstance(values, dict):
		frappe.throw(_("Invalid JSON payload."))

	doc = frappe.get_doc("Company", company, for_update=True)
	doc.check_permission("read")
	doc.check_permission("write")
	if cstr(doc.modified) != modified:
		frappe.throw(
			_("Company settings have changed. Refresh the page before saving."),
			frappe.TimestampMismatchError,
		)

	writable = set(doc.meta.get_permitted_fieldnames(permission_type="write"))
	available = _available_fields(doc)
	if any(key not in writable or key not in available or available[key].read_only for key in values):
		frappe.throw(_("Some fulfilment settings cannot be edited for this company."), frappe.PermissionError)

	changes = {}
	for key, value in values.items():
		if available[key].fieldtype == "Check":
			if not isinstance(value, int) or value not in (0, 1):
				frappe.throw(_("Invalid value for {0}.").format(_(available[key].label)))
			if value != cint(doc.get(key)):
				changes[key] = value
		else:
			if value is not None and not isinstance(value, str):
				frappe.throw(_("Invalid value for {0}.").format(_(available[key].label)))
			value = value or None
			if value != (doc.get(key) or None):
				if value and key in WAREHOUSE_STATES:
					warehouse_allowed(value, doc.name, WAREHOUSE_STATES[key])
				changes[key] = value

	if changes:
		doc.update(changes)
		doc.save()
	return _settings_snapshot(doc)


def _available_fields(doc):
	columns = set(frappe.db.get_table_columns("Company"))
	fields = {key: doc.meta.get_field(key) for key in COMPANY_FIELDS if key in columns and doc.meta.has_field(key)}
	if PLAN_SUPPLY in fields and not supply_setup.schema_ready():
		fields.pop(PLAN_SUPPLY)
	return fields


def _settings_snapshot(doc):
	available = _available_fields(doc)
	readable = set(doc.meta.get_permitted_fieldnames(permission_type="read"))
	writable = set(doc.meta.get_permitted_fieldnames(permission_type="write")) if doc.has_permission("write") else set()
	fields = {}
	for key, df in available.items():
		if key not in readable:
			continue
		value = cint(doc.get(key)) if df.fieldtype == "Check" else doc.get(key)
		field = fields[key] = {
			"label": _(df.label),
			"fieldtype": df.fieldtype,
			"options": df.options,
			"read_only": bool(df.read_only or key not in writable),
			"value": value,
		}
		if key in WAREHOUSE_STATES:
			field["filters"] = {"company": doc.name, "is_group": 0, "disabled": 0}
			if frappe.get_meta("Warehouse").has_field("custom_aki_stock_state"):
				field["filters"]["custom_aki_stock_state"] = WAREHOUSE_STATES[key]
		elif key == SERVICE_USER:
			field["filters"] = {"enabled": 1, "user_type": "System User"}

	requirements = automatic_delivery.site_requirements()
	company_checks = []
	if "custom_aki_quality_hold" in fields:
		company_checks.append(
			(_("Quarantine receipt processing is enabled"), bool(doc.get("custom_aki_quality_hold")))
		)
	for key, state in WAREHOUSE_STATES.items():
		if key in fields:
			company_checks.append(
				(fields[key]["label"], _warehouse_ready(doc.get(key), doc.name, state))
			)
	if SERVICE_USER in fields:
		user = doc.get(SERVICE_USER)
		active = automatic_delivery.is_active_service_user(user)
		company_checks.extend([
			(_("Fulfilment service user is enabled"), active),
			(
				_("Service user has automatic delivery permissions"),
				active and all(
					frappe.has_permission(doctype, permission, user=user)
					for doctype, permission in automatic_delivery.SERVICE_PERMISSIONS
				),
			),
		])
		if PLAN_SUPPLY in fields:
			company_checks.append((
				_("Service user has sales supply planning permissions"),
				active and all(
					frappe.has_permission(doctype, "create", user=user)
					for doctype in supply_setup.SERVICE_CREATE_DOCTYPES
				),
			))

	return {
		"company": doc.name,
		"modified": cstr(doc.modified),
		"fields": fields,
		"missing_fields": [key for key in COMPANY_FIELDS if key not in available],
		"checks": [
			{"label": _("Company"), "items": company_checks},
			{
				"label": _("Stock Settings"),
				"link": "Stock Settings" if frappe.has_permission("Stock Settings", "read") else None,
				"items": [
					(_("Stock reservation is enabled"), requirements.stock_reservation),
					(_("Partial reservation is enabled"), requirements.partial_reservation),
					(_("Negative stock is disabled"), requirements.negative_stock_disabled),
				],
			},
			{
				"label": _("Selling Settings"),
				"link": "Selling Settings" if frappe.has_permission("Selling Settings", "read") else None,
				"items": [(_("Sales orders can share a customer order number"), requirements.split_orders)],
			},
		],
	}


def _warehouse_ready(warehouse, company, state):
	if not warehouse:
		return False
	previous_mute = frappe.flags.mute_messages
	frappe.flags.mute_messages = True
	try:
		warehouse_allowed(warehouse, company, state)
	except (frappe.PermissionError, frappe.ValidationError, frappe.DoesNotExistError):
		return False
	finally:
		frappe.flags.mute_messages = previous_mute
	return True
