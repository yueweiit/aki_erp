"""Sales Order field defaults and layout synchronization."""

import json

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate

from client_akivision.utils.amount_protection import reject


def keep_target_pricing_policy(doc, method, source, table_maps):
	"""Do not copy the order-wide switch onto manually added delivery/invoice lines."""
	if source.doctype == "Sales Order" and doc.doctype in ("Delivery Note", "Sales Invoice"):
		mapping = table_maps[source.doctype]
		mapping["field_no_map"] = [*mapping.get("field_no_map", []), "ignore_pricing_rule"]


def enforce_tax_inclusive_sales_pricing(doc, method=None):
	"""Treat entered sales prices as tax-inclusive for the standard 13% output tax."""
	if doc.get("doctype") == "Sales Order" and not doc.get("amended_from") and doc.is_new():
		doc.ignore_pricing_rule = 1
	for tax in doc.get("taxes") or []:
		if tax.charge_type == "On Net Total" and frappe.utils.flt(tax.rate) == 13:
			tax.included_in_print_rate = 1


def set_source_amount_status(doc, method=None):
	for row in doc.get("items") or ():
		# Existing currency columns store both an absent amount and an explicit zero as 0.
		if flt(row.get("custom_excel_order_amount")):
			row.custom_aki_source_amount_status = "Provided"
		elif row.is_new() and row.get("custom_aki_source_amount_status") != "Provided":
			row.custom_aki_source_amount_status = "Not Provided"


def sync_sales_order_period(doc, method=None):
	"""Derive the reporting year and month from the order date."""
	if doc.doctype != "Sales Order" or not doc.get("transaction_date"):
		return

	order_date = getdate(doc.transaction_date)
	doc.custom_excel_year = order_date.year
	doc.custom_excel_month = order_date.month


def sync_customer_code(doc, method=None):
	"""Keep the order's customer code aligned with the selected customer."""
	if doc.doctype != "Sales Order" or doc.docstatus != 0:
		return

	doc.custom_excel_customer_code = (
		(frappe.db.get_value("Customer", doc.customer, "custom_customer_code") or doc.customer)
		if doc.customer else None
	)


def _get_customer_sales_person(customer):
	"""Return the enabled leaf Sales Person configured on a customer."""
	if customer:
		sales_person = frappe.db.get_value("Customer", customer, "custom_responsible_sales_person")
		if _enabled_sales_person(sales_person):
			return sales_person


def _enabled_sales_person(name):
	if not name:
		return None
	sales_person = frappe.db.get_value("Sales Person", name, ["enabled", "is_group", "employee"], as_dict=True)
	if sales_person and sales_person.enabled and not sales_person.is_group:
		return sales_person


def _default_sales_person(customer):
	from client_akivision.utils.order_record_permissions import get_current_sales_person

	return _get_customer_sales_person(customer) or get_current_sales_person()


def _resolve_sales_order_person(doc, previous):
	sales_person = doc.get("custom_sales_person")
	if sales_person and sales_person != doc.get("custom_aki_default_sales_person"):
		# A different explicit value also covers older API clients and orders with no stored default.
		doc.custom_aki_default_sales_person = None
		return sales_person

	if not sales_person or (previous and doc.customer != previous.customer):
		sales_person = _default_sales_person(doc.get("customer"))
	doc.custom_aki_default_sales_person = sales_person
	return sales_person


@frappe.whitelist()
def get_customer_default_sales_person(customer=None, fallback_to_current_user=0):
	"""Expose defaults for an order form and preserve the customer-only lookup."""
	if customer and not frappe.has_permission("Customer", "read", doc=customer):
		reject(_("Not permitted to read this customer."), frappe.PermissionError)
	if cint(fallback_to_current_user):
		if not (frappe.has_permission("Sales Order", "create") or frappe.has_permission("Sales Order", "write")):
			reject(_("Not permitted to enter Sales Orders."), frappe.PermissionError)
		return _default_sales_person(customer)
	return _get_customer_sales_person(customer)


@frappe.whitelist()
def get_current_user_sales_person():
	"""Return the logged-in Sales User's assigned business person."""
	from client_akivision.utils.order_record_permissions import get_current_sales_person, is_scoped_user

	if not is_scoped_user("Sales Order"):
		return None
	sales_person = get_current_sales_person()
	if not sales_person:
		frappe.throw(_("当前账号没有唯一有效的业务人员关联，请联系管理员维护 Employee 和 Sales Person。"))
	return sales_person


def set_and_validate_sales_person(doc, method=None):
	"""Apply the order's attribution and validate transfers within its existing scope."""
	from client_akivision.utils import access_policy as policy
	from client_akivision.utils.order_record_permissions import get_current_sales_person, is_scoped_user

	doc.flags.aki_sales_order_handoff_user = None
	legacy = policy.enabled()
	if legacy:
		policy.validate(doc, method)

	scoped = is_scoped_user("Sales Order")
	previous = doc.get_doc_before_save()
	stored_person = previous.custom_sales_person if previous else None
	doc.custom_sales_person = _resolve_sales_order_person(doc, previous)
	if not doc.custom_sales_person:
		if scoped:
			reject(_("Select a Business Person for this Sales Order."))
		return
	sales_person = _enabled_sales_person(doc.custom_sales_person)
	if not sales_person:
		reject(_("Select an enabled, non-group Business Person for this Sales Order."))

	current_person = get_current_sales_person() if scoped else None
	if scoped and not legacy and previous:
		stored_team = {row.sales_person for row in previous.sales_team}
		if current_person not in (stored_team | {stored_person}) or not current_person:
			frappe.throw(_("您只能修改归属自己的销售订单。"), frappe.PermissionError)
		if {row.sales_person for row in doc.sales_team} != stored_team:
			if doc.customer == previous.customer:
				frappe.throw(_("普通业务人员不能变更销售订单销售团队成员。"), frappe.PermissionError)
			# Native party details can replace the members when the customer changes.
			doc.set("sales_team", [row.as_dict() for row in previous.sales_team])

	changed = stored_person != doc.custom_sales_person
	handoff = scoped and doc.custom_sales_person != current_person
	reassigning = bool(previous and stored_person)
	if changed and (handoff or reassigning):
		if doc.docstatus == 1:
			reject(_("Save the draft with the new Business Person before submitting."))
		recipient = _handoff_recipient(sales_person.employee)
		if not recipient:
			reject(_("Select a Business Person with an active user account to hand off this Sales Order."))
		project = doc.get("project")
		if project and (
			not frappe.has_permission("Project", "read", doc=project, user=recipient)
			or (not legacy and not policy.matches("Project", project, recipient))
		):
			reject(_("The selected Business Person cannot access the linked Project."), frappe.PermissionError)
		doc.flags.aki_sales_order_handoff_user = recipient

	if (scoped and not legacy and not previous) or (changed and _has_unchanged_default_team(doc, previous)):
		doc.set("sales_team", [])
	if not doc.sales_team:
		doc.append("sales_team", {"sales_person": doc.custom_sales_person, "allocated_percentage": 100})


def _has_unchanged_default_team(doc, previous):
	if not previous or len(previous.sales_team) != 1 or len(doc.sales_team) != 1:
		return False
	return all(
		row.sales_person == previous.custom_sales_person
		and flt(row.allocated_percentage) == 100 and not flt(row.commission_rate)
		for row in (previous.sales_team[0], doc.sales_team[0])
	)


def _handoff_recipient(employee):
	if employee:
		user = frappe.db.get_value("Employee", {"name": employee, "status": "Active"}, "user_id")
		if user and frappe.db.get_value("User", user, "enabled"):
			return user


def validate_sales_order_handoff(doc, method=None):
	"""Check the saved targets inside the transaction using the recipient's real permissions."""
	user = doc.flags.get("aki_sales_order_handoff_user")
	if not user:
		return
	order = frappe.get_doc(doc.doctype, doc.name)
	if not all(frappe.has_permission(doc.doctype, ptype, doc=order, user=user) for ptype in ("read", "write")):
		reject(
			_("The selected Business Person cannot handle this order under the company or customer permissions."),
			frappe.PermissionError,
		)


def backfill_sales_order_period_fields():
	"""Fill missing period fields on existing orders without changing imports."""
	if not frappe.db.exists("DocType", "Sales Order"):
		return
	if not frappe.db.has_column("Sales Order", "custom_excel_year"):
		return
	if not frappe.db.has_column("Sales Order", "custom_excel_month"):
		return

	frappe.db.sql(
		"""
		UPDATE `tabSales Order`
		SET custom_excel_year = YEAR(transaction_date),
		    custom_excel_month = MONTH(transaction_date)
		WHERE transaction_date IS NOT NULL
		  AND (custom_excel_year IS NULL OR custom_excel_year = 0
		       OR custom_excel_month IS NULL OR custom_excel_month = 0)
		"""
	)


def ensure_sales_order_layout():
	"""Keep customer references in the header and Sales Team in the details tab."""
	if not frappe.db.exists("DocType", "Sales Order"):
		return

	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	meta = frappe.get_meta("Sales Order")
	field_order = [field.fieldname for field in meta.fields]
	customer_code_field = "custom_excel_customer_code"
	if meta.get_field(customer_code_field):
		while customer_code_field in field_order:
			field_order.remove(customer_code_field)
		try:
			customer_code_at = field_order.index("customer") + 1
		except ValueError:
			customer_code_at = 0
		field_order.insert(customer_code_at, customer_code_field)

		for property_name, value, property_type in (
			("hidden", "0", "Check"),
			("read_only", "1", "Check"),
		):
			existing = frappe.db.get_value(
				"Property Setter",
				{
					"doc_type": "Sales Order",
					"field_name": customer_code_field,
					"property": property_name,
				},
				"value",
			)
			if str(existing) != value:
				make_property_setter(
					"Sales Order",
					customer_code_field,
					property_name,
					value,
					property_type,
					is_system_generated=True,
				)

	# Older Excel layouts placed the native customer PO number in More Info.
	if meta.get_field("po_no") and meta.get_field("customer"):
		while "po_no" in field_order:
			field_order.remove("po_no")
		anchor = customer_code_field if meta.get_field(customer_code_field) else "customer"
		field_order.insert(field_order.index(anchor) + 1, "po_no")

	for fieldname in ("section_break1", "sales_team"):
		while fieldname in field_order:
			field_order.remove(fieldname)

	try:
		insert_at = field_order.index("contact_info")
	except ValueError:
		insert_at = 0

	field_order[insert_at:insert_at] = ["section_break1", "sales_team"]
	# Place the source warehouse beside the barcode controls in the same row.
	for fieldname in ("set_warehouse", "column_break_28"):
		while fieldname in field_order:
			field_order.remove(fieldname)
	try:
		warehouse_at = field_order.index("last_scanned_warehouse") + 1
	except ValueError:
		warehouse_at = field_order.index("sec_warehouse") + 1
	field_order[warehouse_at:warehouse_at] = ["column_break_28", "set_warehouse"]
	value = json.dumps(field_order, ensure_ascii=False)
	existing = frappe.db.get_value(
		"Property Setter",
		{
			"doctype_or_field": "DocType",
			"doc_type": "Sales Order",
			"property": "field_order",
		},
		"value",
	)
	if existing != value:
		make_property_setter(
			"Sales Order", None, "field_order", value, "JSON", for_doctype=True, is_system_generated=True
		)
	frappe.clear_cache(doctype="Sales Order")
