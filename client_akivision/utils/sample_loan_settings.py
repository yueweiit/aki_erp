"""Additive party and warehouse configuration for sample loans."""

import frappe
from frappe import _
from frappe.utils import cint

SAMPLE = "custom_aki_sample_warehouse"
AWAY = "custom_aki_sample_away_warehouse"
MARK = "custom_aki_is_sample_warehouse"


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
				"hidden": 1,
			}
		]
	}
	fields["Warehouse"] = [
		dict(
			fieldname=MARK,
			label="Use as Sample Warehouse",
			fieldtype="Check",
			insert_after="warehouse_name",
			default="0",
			search_index=1,
		)
	]
	fields["Company"] = [
		{
			"fieldname": SAMPLE,
			"hidden": 1,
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
		dict(
			fieldname="custom_aki_sample_number_key",
			label="Sample Number Key",
			fieldtype="Data",
			length=64,
			read_only=1,
			hidden=1,
			no_copy=1,
			search_index=1,
		),
		dict(
			fieldname="custom_aki_sample_body_no",
			label="Sample Body Number",
			fieldtype="Data",
			read_only=1,
			hidden=1,
			no_copy=1,
			search_index=1,
		),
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


def warehouses(company, configured=None, *, for_update=False):
	"""Resolve the company roles, including same-company defaults on older installations."""
	if not company:
		return (None, None)
	meta = frappe.get_meta("Company")
	if configured is None and meta.has_field(SAMPLE):
		configured = (
			frappe.db.get_value("Company", company, [SAMPLE, AWAY], for_update=True)
			if for_update
			else frappe.get_cached_value("Company", company, [SAMPLE, AWAY])
		)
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


def storage_warehouses(company, *, visible=False):
	"""Warehouse flags are authoritative. Physical stock exclusions never depend on the caller's scope."""
	if not company:
		return []
	filters = {"company": company, MARK: 1, "disabled": 0, "is_group": 0}
	if visible and not frappe.has_permission("Warehouse", "read"):
		return []
	fetch = frappe.get_list if visible else frappe.get_all
	rows = fetch(
		"Warehouse",
		filters=filters,
		fields=["name", "warehouse_type", "custom_aki_stock_state"],
		order_by="name",
		limit_page_length=0,
	)
	return [
		w.name
		for w in rows
		if w.warehouse_type != "Transit" and (w.custom_aki_stock_state or "Available") == "Available"
	]


def reserved_warehouses(company):
	away = warehouses(company)[1]
	return set(storage_warehouses(company)) | ({away} if away else set())


def mark_previous_storage(company, name):
	if name and frappe.db.exists(
		"Warehouse", {"name": name, "company": company, "disabled": 0, "is_group": 0}
	):
		from client_akivision.utils.quality_release import state

		if (
			state(name) == "Available"
			and frappe.get_cached_value("Warehouse", name, "warehouse_type") != "Transit"
			and name != warehouses(company)[1]
		):
			frappe.db.set_value("Warehouse", name, MARK, 1, update_modified=False)


def sync_company_storage(doc, method=None):
	# Also support integrations which still set the original Company field through the ORM.
	if doc.get(SAMPLE) and doc.has_value_changed(SAMPLE):
		warehouse = frappe.get_doc("Warehouse", doc.get(SAMPLE))
		if not warehouse.get(MARK):
			warehouse.set(MARK, 1)
			warehouse.save()


def validate_warehouse(doc, method=None):
	old = doc.get_doc_before_save()
	if not doc.get(MARK) and not (old and old.get(MARK)):
		return
	changed = not old or any(
		doc.has_value_changed(f)
		for f in (MARK, "company", "is_group", "disabled", "warehouse_type", "custom_aki_stock_state")
	)
	if not changed:
		return
	from client_akivision.utils.supply_stock import lock_company

	frappe.only_for(["Stock Manager", "System Manager"])
	lock_company(doc.company)
	if doc.get(MARK):
		if (
			doc.disabled
			or doc.is_group
			or doc.warehouse_type == "Transit"
			or (doc.get("custom_aki_stock_state") or "Available") != "Available"
			or doc.name == warehouses(doc.company)[1]
			or (old and old.company != doc.company)
		):
			frappe.throw(_("Select an enabled leaf warehouse with the required company and quality state."))
		if frappe.db.sql(
			"""SELECT name FROM `tabStock Reservation Entry` WHERE warehouse=%s AND docstatus=1
			AND reserved_qty > COALESCE(delivered_qty,0) + COALESCE(transferred_qty,0) + COALESCE(consumed_qty,0) LIMIT 1 FOR UPDATE""",
			doc.name,
		):
			frappe.throw(_("Resolve the active stock reservations before marking this sample warehouse."))
	elif old and (
		frappe.db.exists("Bin", {"warehouse": doc.name, "actual_qty": ["!=", 0]})
		or frappe.db.exists(
			"Sample Loan In Item", {"docstatus": 1, "loan_warehouse": doc.name, "returned": 0}
		)
		or frappe.db.sql(
			"""SELECT name FROM `tabSample Loan Out Item`
			WHERE docstatus=1 AND source_warehouse=%s AND returned=0
			AND COALESCE(disposition,'') NOT IN ('Sold','Scrapped') LIMIT 1""",
			doc.name,
		)
	):
		frappe.throw(
			_("Reconcile existing sample stock before changing warehouse {0}.").format(
				frappe.utils.escape_html(doc.name)
			)
		)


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
	if roles[1] and (roles[0] == roles[1] or frappe.db.get_value("Warehouse", roles[1], MARK)):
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
	# Reading the Company form also checks its unrelated finance and default warehouse links.
	# The picker exposes the same records as the permission-filtered Warehouse list.
	frappe.has_permission("Warehouse", "read", throw=True)
	stores = storage_warehouses(company, visible=True)
	away = None
	if cint(include_away):
		frappe.get_doc("Company", company).check_permission("read")
		away = warehouses(company)[1]
	if away:
		require_warehouse(company, away)
	return {"storage": stores[0] if len(stores) == 1 else None, "storages": stores, "away": away}


def routing(doc):
	submitting = doc.get("docstatus") == 1
	if submitting:
		from client_akivision.utils.supply_stock import lock_company

		lock_company(doc.company)
	stores = storage_warehouses(doc.company, visible=True)
	if not stores:
		frappe.throw(_("No accessible sample warehouse is marked for this company."))
	outward = doc.doctype == "Sample Loan Out"
	field = "source_warehouse" if outward else "loan_warehouse"
	away = require_warehouse(doc.company, warehouses(doc.company, for_update=submitting)[1]) if outward else None
	for row in doc.get("items"):
		chosen = row.get(field) or (stores[0] if len(stores) == 1 else None)
		if (
			chosen not in stores
			or chosen == away
			or (submitting and not frappe.db.get_value("Warehouse", chosen, MARK, for_update=True))
		):
			frappe.throw(_("Row {0}: select a sample warehouse for this company.").format(row.idx))
		require_warehouse(doc.company, chosen)
		row.set(field, chosen)
		if outward:
			row.set("loan_warehouse", away)


def check_sales_warehouse(company, warehouse, *, excluded=None):
	if warehouse and warehouse in (reserved_warehouses(company) if excluded is None else excluded):
		frappe.throw(
			_("Warehouse {0} is reserved for samples. Review any existing sales reservation.").format(
				frappe.utils.escape_html(warehouse)
			)
		)
