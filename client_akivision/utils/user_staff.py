"""One-shot staff setup from the AKI User form, within the original User transaction."""

from contextvars import ContextVar

import erpnext
import frappe
from frappe import STANDARD_USERS, _
from frappe.utils import cint

SALES_PROFILES = frozenset({"AKI Sales", "AKI Sales Lead"})
REQUEST = "__aki_staff"
_syncing_employee_user = ContextVar("aki_syncing_employee_user", default=None)


def is_employee_writeback(user):
	"""Only the outer User save should run the native on_update side effects."""
	return _syncing_employee_user.get() == (frappe.local.site, user.name)


def _can_manage(user):
	# A User is shared with its owner. Personal settings must never grant access to staff setup.
	return (
		user.name not in STANDARD_USERS
		and user.has_permlevel_access_to("role_profiles", permission_type="write")
		and frappe.has_permission(
			"User", "create" if user.is_new() else "write", doc=user, ignore_share_permissions=True
		)
	)


def _default_company():
	if not frappe.has_permission("Company", "read"):
		return None
	company = erpnext.get_default_company()
	if (
		company
		and frappe.db.exists("Company", company)
		and frappe.has_permission("Company", "read", doc=company)
	):
		return company
	companies = frappe.get_list("Company", pluck="name", limit=2)
	return companies[0] if len(companies) == 1 else None


def _employee_ids(user):
	return frappe.get_all(
		"Employee", filters={"user_id": user.name, "status": "Active"}, pluck="name", limit=2
	)


def form_options(user):
	"""Return capabilities and readable links only. Recheck all permissions during save."""
	if not _can_manage(user):
		return None
	can_read = frappe.has_permission("Employee", "read")
	can_sell = frappe.has_permission("Sales Person", "read")
	options = frappe._dict(
		create=can_read and frappe.has_permission("Employee", "create"),
		link=can_read and frappe.has_permission("Employee", "write"),
		read_sales=can_sell,
		create_sales=can_sell and frappe.has_permission("Sales Person", "create"),
		link_sales=can_sell and frappe.has_permission("Sales Person", "write"),
		sales_profiles=sorted(SALES_PROFILES),
	)
	if not can_read:
		return options
	employees = [] if user.is_new() else _employee_ids(user)
	if employees:
		if len(employees) != 1 or not frappe.has_permission("Employee", "read", doc=employees[0]):
			return {"blocked": True}
		options.employee = employees[0]
		options.employee_name = frappe.db.get_value("Employee", options.employee, "employee_name")
		if can_sell:
			sales = frappe.get_list(
				"Sales Person",
				filters={"employee": options.employee},
				fields=["name", "enabled", "is_group"],
				limit=2,
			)
			options.sales_links = sales
			if len(sales) == 1 and sales[0].enabled and not sales[0].is_group:
				options.sales_person = sales[0].name
	elif options.create:
		options.company = _default_company()
	return options


def _text(data, field):
	value = data.get(field)
	if value is None:
		return ""
	if not isinstance(value, str):
		frappe.throw(_("Invalid staff setup request."))
	return value.strip()


def _require_access(doctype, permission, name=None):
	frappe.has_permission(doctype, permission, doc=name, throw=True, ignore_share_permissions=True)


def _locked_record(doctype, data):
	name = _text(data, "name")
	if not name:
		frappe.throw(_("Please select an existing {0}.").format(_(doctype)))
	_require_access(doctype, "read", name)
	return frappe.get_doc(doctype, name, for_update=True)


def _check_sales_link(employee, expected):
	"""Verify the preview while holding the employee lock, including a previously empty link."""
	if expected is not None:
		if not isinstance(expected, dict) or expected.get("enabled") not in (0, 1):
			frappe.throw(_("Invalid staff setup request."))
		name = _text(expected, "name")
		if not name:
			frappe.throw(_("Invalid staff setup request."))
		row = frappe.db.get_value(
			"Sales Person", name, ["employee", "enabled", "is_group"], as_dict=True, for_update=True
		)
		if row and row.employee == employee.name and not row.is_group and row.enabled == expected["enabled"]:
			_require_access("Sales Person", "read", name)
			return
	elif not frappe.db.get_value("Sales Person", {"employee": employee.name}, "name", for_update=True):
		return
	frappe.throw(_("The employee's sales person has changed. Reselect the employee or reload the user."))


def _employee(user, data):
	# The outer save already holds the User row. Lock the selected records before checking ownership.
	assigned = _employee_ids(user)
	if data.get("action") == "link":
		employee = _locked_record("Employee", data)
		if employee.status != "Active" or (employee.user_id and employee.user_id != user.name):
			frappe.throw(_("Select an active employee without another user account."))
		_require_access("Company", "read", employee.company)
		if SALES_PROFILES.intersection(row.role_profile for row in user.role_profiles):
			_check_sales_link(employee, data.get("expected_sales_person"))
		if assigned == [employee.name] and employee.user_id == user.name:
			return employee
		_require_access("Employee", "write", employee)
		if not employee.create_user_permission and frappe.db.exists(
			"User Permission", {"user": user.name, "allow": "Employee", "for_value": employee.name}
		):
			# ERPNext would remove this permission and the Company one on link.
			frappe.throw(_("Check the employee's existing user permissions before linking this account."))
	elif data.get("action") == "new":
		_require_access("Employee", "create")
		company = _text(data, "company")
		joining = _text(data, "date_of_joining")
		if not (user.first_name and user.gender and user.birth_date and company and joining):
			frappe.throw(_("Enter the employee name, gender, date of birth, company and date of joining."))
		_require_access("Company", "read", company)
		department = user.get("custom_department")
		if department:
			_require_access("Department", "read", department)
			if frappe.db.get_value("Department", department, "company") != company:
				frappe.throw(_("The department must belong to the selected company."))
		designation = _text(data, "designation")
		if designation:
			_require_access("Designation", "read", designation)
		restrict = data.get("create_user_permission", 1)
		if restrict not in (0, 1):
			frappe.throw(_("Invalid staff setup request."))
		employee = frappe.new_doc("Employee")
		employee.update(
			{
				"first_name": user.first_name,
				"middle_name": user.middle_name,
				"last_name": user.last_name,
				"gender": user.gender,
				"date_of_birth": user.birth_date,
				"cell_number": user.mobile_no,
				"date_of_joining": joining,
				"company": company,
				"department": department,
				"designation": designation,
				"status": "Active",
				"create_user_permission": cint(restrict),
				"create_user_automatically": 0,
			}
		)
	else:
		frappe.throw(_("Invalid staff setup request."))

	if assigned:
		frappe.throw(_("This account already has an active employee. Reload the user and check the link."))
	employee.user_id = user.name
	# Employee.update_user saves a second User instance synchronously. Its validations
	# still run, and the outer User.on_update runs once with the refreshed details.
	token = _syncing_employee_user.set((frappe.local.site, user.name))
	try:
		employee.save()
	finally:
		_syncing_employee_user.reset(token)
	return employee


def _sales_person(user, employee, data):
	if not SALES_PROFILES.intersection(row.role_profile for row in user.role_profiles):
		frappe.throw(_("Select an AKI sales job before setting up a sales person."))
	current = frappe.db.get_value("Sales Person", {"employee": employee.name})
	if data.get("action") == "link":
		sales = _locked_record("Sales Person", data)
		if not sales.enabled or sales.is_group or (sales.employee and sales.employee != employee.name):
			frappe.throw(_("Select an enabled sales person without another employee."))
		if current == sales.name and sales.employee == employee.name:
			return
		_require_access("Sales Person", "write", sales)
	elif data.get("action") == "new":
		_require_access("Sales Person", "create")
		parent = _text(data, "parent")
		if parent:
			_require_access("Sales Person", "read", parent)
			if not frappe.db.exists("Sales Person", {"name": parent, "enabled": 1, "is_group": 1}):
				frappe.throw(_("Select an enabled sales group."))
		sales = frappe.new_doc("Sales Person")
		sales.sales_person_name = _text(data, "name") or employee.employee_name
		sales.parent_sales_person = parent
		sales.is_group = 0
		sales.enabled = 1
	else:
		frappe.throw(_("Invalid staff setup request."))
	if current:
		frappe.throw(_("This employee already has a sales person. Check the existing link."))
	sales.employee = employee.name
	sales.save()


def apply_setup(user):
	"""Employee.on_update saves a fresh User. Consume the transient request only on the outer save."""
	request = user.__dict__.pop(REQUEST, None)
	if request is None:
		return
	if not _can_manage(user):
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	if not cint(user.enabled) or user.user_type != "System User":
		frappe.throw(_("Staff setup requires an enabled system user with a Desk role."))
	if not isinstance(request, dict) or not isinstance(request.get("employee"), dict):
		frappe.throw(_("Invalid staff setup request."))
	sales = request.get("sales_person")
	if sales is not None and not isinstance(sales, dict):
		frappe.throw(_("Invalid staff setup request."))
	employee = _employee(user, request["employee"])
	if sales is not None:
		_sales_person(user, employee, sales)
	# Native Employee synchronization can change personal details, roles and the modified timestamp.
	user.reload()
