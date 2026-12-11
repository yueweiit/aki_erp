"""Additive party and warehouse configuration for sample loans."""

import frappe
from frappe import _
from frappe.utils import cint

SAMPLE = "custom_aki_sample_warehouse"
AWAY = "custom_aki_sample_away_warehouse"


def ensure_schema():
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	fields = {
		"Stock Settings": [
			{
				"fieldname": "custom_sample_in_warehouse",
				"label": "默认借回样品仓",
				"fieldtype": "Link",
				"options": "Warehouse",
			}
		]
	}
	fields["Company"] = [
		{
			"fieldname": SAMPLE,
			"label": "Sample Storage Warehouse",
			"fieldtype": "Link",
			"options": "Warehouse",
			"insert_after": "custom_aki_rejected_warehouse",
		},
		{
			"fieldname": AWAY,
			"label": "Samples on Loan Warehouse",
			"fieldtype": "Link",
			"options": "Warehouse",
			"insert_after": SAMPLE,
		},
	]
	fields["Stock Entry Detail"] = [
		{
			"fieldname": "custom_aki_sample_row",
			"label": "Sample Voucher Row",
			"fieldtype": "Data",
			"read_only": 1,
			"no_copy": 1,
			"hidden": 1,
		},
		{
			"fieldname": "custom_aki_sample_origin",
			"label": "Original Borrowed Sample Row",
			"fieldtype": "Data",
			"read_only": 1,
			"no_copy": 1,
			"search_index": 1,
			"hidden": 1,
		},
	]
	for dt, default, anchor, other in (
		("Sample Loan Out Item", "Customer", "customer", "supplier"),
		("Sample Loan In", "Supplier", "supplier", "customer"),
	):
		fields[dt] = [
			{
				"fieldname": "party_type",
				"label": "往来单位类型",
				"fieldtype": "Select",
				"options": "Customer\nSupplier",
				"default": default,
				"insert_after": anchor,
			},
			{
				"fieldname": other,
				"label": "供应商" if other == "supplier" else "客户",
				"fieldtype": "Link",
				"options": "Supplier" if other == "supplier" else "Customer",
				"insert_after": "party_type",
				"depends_on": "eval:doc.party_type == '%s'"
				% ("Supplier" if other == "supplier" else "Customer"),
			},
		]
	for dt in ("Sample Loan In", "Sample Loan Out"):
		fields.setdefault(dt, []).append(
			{
				"fieldname": "custom_sample_import_key",
				"label": "Sample Import Row Key",
				"fieldtype": "Data",
				"read_only": 1,
				"hidden": 1,
				"unique": 1,
				"no_copy": 1,
			}
		)
	create_custom_fields(fields, update=True)
	for dt, anchor, kind in (
		("Sample Loan Out Item", "customer", "Customer"),
		("Sample Loan In", "supplier", "Supplier"),
	):
		make_property_setter(dt, anchor, "reqd", 0, "Check")
		make_property_setter(dt, anchor, "depends_on", "eval:doc.party_type == '%s'" % kind, "Data")
	make_property_setter(
		"Stock Settings", "custom_customer_loan_warehouse", "label", "Samples on Loan Warehouse", "Data"
	)
	frappe.clear_cache()


def prepare(doc):
	rows = doc.get("items") if doc.doctype == "Sample Loan Out" else [doc]
	for row in rows:
		kind = row.get("party_type") or ("Customer" if doc.doctype == "Sample Loan Out" else "Supplier")
		field = "supplier" if kind == "Supplier" else "customer"
		if kind not in ("Customer", "Supplier") or not row.get(field):
			frappe.throw(_("Select the customer or supplier for this sample loan."))
		row.set("customer" if field == "supplier" else "supplier", None)
		row.party_type = kind


def warehouses(company, configured=None):
	"""Resolve the company roles, including same-company defaults on older installations."""
	if not company:
		return (None, None)
	meta = frappe.get_meta("Company")
	if configured is None and meta.has_field(SAMPLE):
		configured = frappe.get_cached_value("Company", company, [SAMPLE, AWAY])
	result = []
	for value, old_field in zip(
		configured or (None, None),
		("custom_sample_in_warehouse", "custom_customer_loan_warehouse"),
		strict=True,
	):
		if not value and frappe.get_meta("Stock Settings").has_field(old_field):
			old = frappe.db.get_single_value("Stock Settings", old_field)
			if old and frappe.get_cached_value("Warehouse", old, "company") == company:
				value = old
		result.append(value)
	return tuple(result)


def require_warehouse(company, warehouse):
	from client_akivision.utils.quality_release import warehouse_allowed

	if not warehouse:
		frappe.throw(
			_("Configure the sample warehouses for company {0}.").format(
				frappe.utils.escape_html(company or "")
			)
		)
	warehouse_allowed(warehouse, company, "Available")
	return warehouse


def validate_company(doc, method=None):
	from client_akivision.utils.quality_release import state

	if not doc.meta.has_field(SAMPLE):
		return
	if not any(doc.has_value_changed(field) for field in (SAMPLE, AWAY)):
		return
	frappe.only_for("System Manager")
	roles = warehouses(doc.name, (doc.get(SAMPLE), doc.get(AWAY)))
	if roles[0] and roles[0] == roles[1]:
		frappe.throw(_("Select different warehouses for stored and lent samples."))
	old = doc.get_doc_before_save()
	previous_roles = warehouses(doc.name, (old.get(SAMPLE), old.get(AWAY))) if old else (None, None)
	for previous, warehouse in zip(previous_roles, roles, strict=True):
		if previous == warehouse:
			continue
		if previous and (
			frappe.db.exists("Bin", {"warehouse": previous, "actual_qty": ["!=", 0]})
			or frappe.db.exists(
				"Sample Loan In Item", {"docstatus": 1, "loan_warehouse": previous, "returned": 0}
			)
		):
			frappe.throw(
				_("Reconcile existing sample stock before changing warehouse {0}.").format(
					frappe.utils.escape_html(previous)
				)
			)
		if not warehouse:
			continue
		wh = frappe.get_doc("Warehouse", warehouse)
		if wh.company != doc.name or wh.is_group or wh.disabled or state(warehouse) != "Available":
			frappe.throw(_("Select an enabled leaf warehouse with the required company and quality state."))


@frappe.whitelist()
def get_sample_warehouses(company, include_away=1):
	frappe.get_doc("Company", company).check_permission("read")
	storage, away = warehouses(company)
	if not cint(include_away):
		away = None
	for warehouse in (storage, away):
		if warehouse:
			require_warehouse(company, warehouse)
	return {"storage": storage, "away": away}


def routing(doc):
	storage, away = warehouses(doc.company)
	storage = require_warehouse(doc.company, storage)
	if doc.doctype == "Sample Loan Out":
		away = require_warehouse(doc.company, away)
		if away == storage:
			frappe.throw(_("Select different warehouses for stored and lent samples."))
	for row in doc.get("items"):
		expected = (
			{"loan_warehouse": storage}
			if doc.doctype == "Sample Loan In"
			else {
				"source_warehouse": storage,
				"loan_warehouse": away,
			}
		)
		for key, value in expected.items():
			if row.get(key) and row.get(key) != value:
				frappe.throw(
					_("Row {0}: use the configured sample warehouse {1}.").format(
						row.idx, frappe.utils.escape_html(value)
					)
				)
			row.set(key, value)


def check_sales_warehouse(company, warehouse):
	if warehouse and warehouse in warehouses(company):
		frappe.throw(
			_("Warehouse {0} is reserved for samples. Review any existing sales reservation.").format(
				frappe.utils.escape_html(warehouse)
			)
		)
