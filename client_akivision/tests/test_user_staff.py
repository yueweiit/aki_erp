"""Exercise native User -> Employee -> Sales Person saves in a disposable AKI database."""

import unittest
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.desk.form.load import run_onload
from frappe.utils import getdate

from client_akivision.utils import user_staff
from client_akivision.utils.order_record_permissions import get_current_employee, get_current_sales_person
from client_akivision.utils.purchase_order_fields import (
	get_current_user_procurement_specialist,
	set_and_validate_procurement_specialist,
)
from client_akivision.utils.sales_order_fields import (
	enforce_current_user_sales_person,
	get_current_user_sales_person,
)
from client_akivision.utils.user_form import get_module_options


class TestUserStaff(unittest.TestCase):
	def setUp(self):
		if frappe.local.site != "aki-access-qa.localhost":
			self.skipTest("Requires the isolated AKI permissions QA site")
		self.addCleanup(frappe.set_user, frappe.session.user)
		self.addCleanup(frappe.db.rollback)
		frappe.set_user("Administrator")
		self.company = frappe.db.get_value("Company", {})
		self.gender = frappe.db.get_value("Gender", {})

	def user(self, *profiles, **values):
		name = f"qa-staff-{uuid4().hex[:10]}"
		return frappe.get_doc(
			{
				"doctype": "User",
				"first_name": name,
				"email": f"{name}@example.invalid",
				"birth_date": "1993-02-01",
				"gender": self.gender,
				"send_welcome_email": 0,
				"role_profiles": [{"role_profile": profile} for profile in profiles],
				**values,
			}
		)

	def setup_request(self, user, *, sales=None, employee=None):
		request = {
			"employee": employee
			or {
				"action": "new",
				"company": self.company,
				"date_of_joining": "2025-01-16",
			}
		}
		if sales is not None:
			request["sales_person"] = sales
		user.set(user_staff.REQUEST, request)
		return user

	def employee(self, **fields):
		return frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": f"qa-emp-{uuid4().hex[:10]}",
				"company": self.company,
				"gender": self.gender,
				"date_of_birth": "1990-01-15",
				"date_of_joining": "2024-03-16",
				"create_user_permission": 0,
				**fields,
			}
		).insert()

	def sales_person(self, **fields):
		return frappe.get_doc(
			{
				"doctype": "Sales Person",
				"sales_person_name": f"qa-sp-{uuid4().hex[:10]}",
				"is_group": 0,
				"enabled": 1,
				**fields,
			}
		).insert()

	def permissions(self, user):
		return dict(
			frappe.get_all(
				"User Permission",
				filters={"user": user.name},
				fields=["allow", "for_value"],
				as_list=True,
			)
		)

	def test_sales_and_purchase_share_one_employee_and_native_permissions(self):
		department = frappe.db.get_value("Department", {"company": self.company, "disabled": 0})
		user = self.user(
			"AKI Sales",
			"AKI Purchasing",
			mobile_no="130" + str(uuid4().int)[:8],
			custom_department=department,
			send_welcome_email=1,
		)
		with patch("frappe.core.doctype.user.user.User.send_welcome_mail_to_user") as welcome:
			self.setup_request(user, sales={"action": "new"}).insert()
			user.save()
			welcome.assert_called_once()
		self.assertIsNone(user.get(user_staff.REQUEST))
		self.assertEqual(get_current_sales_person(user.name), user.first_name)
		employee = frappe.get_doc("Employee", get_current_employee(user.name))
		self.assertEqual(employee.department, department)
		self.assertEqual(employee.cell_number, user.mobile_no)
		self.assertEqual(employee.date_of_birth, getdate("1993-02-01"))
		self.assertEqual(employee.date_of_joining, getdate("2025-01-16"))
		self.assertEqual(self.permissions(user), {"Company": self.company, "Employee": employee.name})
		self.assertEqual(frappe.db.count("Employee", {"user_id": user.name}), 1)
		self.assertEqual(frappe.db.count("Sales Person", {"employee": employee.name}), 1)
		run_onload(user)
		options = user.get_onload("aki_staff")
		self.assertEqual(options.employee, employee.name)
		self.assertEqual(options.sales_person, user.first_name)
		frappe.set_user(user.name)
		self.assertEqual(get_current_user_procurement_specialist(), employee.name)
		self.assertEqual(get_current_user_sales_person(), user.first_name)
		self.assertIsNone(user_staff.form_options(user))

	def test_existing_user_can_add_employee_and_then_sales_person(self):
		user = self.user("AKI Sales Lead").insert()
		self.assertIsNone(get_current_employee(user.name))
		self.setup_request(user).save()
		employee = get_current_employee(user.name)
		self.assertTrue(employee)
		sales = self.sales_person()
		self.setup_request(
			user, employee={"action": "link", "name": employee}, sales={"action": "link", "name": sales.name}
		).save()
		self.assertEqual(get_current_sales_person(user.name), sales.name)
		user.reload()
		user.save()
		self.assertEqual(get_current_employee(user.name), employee)

	def test_link_keeps_customer_owner_and_supplies_order_defaults(self):
		sales = self.sales_person()
		customer = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": f"customer-{sales.name}",
				"customer_type": "Company",
				"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
				"territory": frappe.db.get_value("Territory", {"is_group": 0}),
				"custom_responsible_sales_person": sales.name,
			}
		).insert()
		user = self.user("AKI Sales", "AKI Purchasing").insert()
		supplier = frappe.get_doc(
			{
				"doctype": "Supplier",
				"supplier_name": f"supplier-{sales.name}",
				"supplier_type": "Company",
				"supplier_group": frappe.db.get_value("Supplier Group", {"is_group": 0}),
				"custom_responsible_buyer": user.name,
			}
		).insert()
		self.setup_request(user, sales={"action": "link", "name": sales.name}).save()
		self.assertEqual(customer.reload().custom_responsible_sales_person, sales.name)
		self.assertEqual(supplier.reload().custom_responsible_buyer, user.name)
		employee = get_current_employee(user.name)
		frappe.set_user(user.name)
		order = frappe.new_doc("Sales Order")
		order.customer = customer.name
		enforce_current_user_sales_person(order)
		self.assertEqual(order.custom_sales_person, sales.name)
		purchase = frappe.new_doc("Purchase Order")
		purchase.supplier = supplier.name
		set_and_validate_procurement_specialist(purchase)
		self.assertEqual(purchase.custom_procurement_specialist, employee)

	def test_link_preserves_employee_settings_and_sales_ownership(self):
		staff = self.employee()
		sales = self.sales_person()
		user = self.user("AKI Sales")
		self.setup_request(
			user,
			employee={"action": "link", "name": staff.name},
			sales={"action": "link", "name": sales.name},
		).insert()
		self.assertEqual(get_current_employee(user.name), staff.name)
		self.assertEqual(get_current_sales_person(user.name), sales.name)
		self.assertEqual(getdate(user.birth_date), staff.date_of_birth)
		self.assertEqual(self.permissions(user), {})
		self.assertFalse(staff.reload().create_user_permission)
		self.assertEqual(sales.reload().sales_person_name, sales.name)
		self.assertEqual(frappe.db.get_value("User", user.name, "modified"), user.modified)
		user.save()

	def test_purchase_without_permissions_and_no_sales_for_management(self):
		user = self.user("AKI Purchasing")
		self.setup_request(user)
		user.get(user_staff.REQUEST)["employee"]["create_user_permission"] = 0
		user.insert()
		self.assertEqual(self.permissions(user), {})
		self.assertIsNone(get_current_sales_person(user.name))
		frappe.set_user(user.name)
		self.assertEqual(get_current_user_procurement_specialist(), get_current_employee(user.name))
		frappe.set_user("Administrator")
		manager = self.user("AKI Finance")
		with self.assertRaises(frappe.ValidationError):
			self.setup_request(manager, sales={"action": "new"}).insert()

	def test_no_request_does_not_create_or_change_staff(self):
		for user in [self.user("AKI Warehouse"), self.user(), self.user("AKI Sales", enabled=0)]:
			user.insert()
			self.assertIsNone(get_current_employee(user.name))
		self.assertIsNone(user_staff.form_options(frappe.get_doc("User", "Administrator")))
		options = get_module_options(1)["aki_staff"]
		self.assertTrue(options.create and options.link)
		self.assertNotIn("employee", options)
		self.assertEqual(set(options.sales_profiles), {"AKI Sales", "AKI Sales Lead"})

	def test_existing_employee_cannot_be_taken_or_replaced(self):
		owner = self.setup_request(self.user("AKI Purchasing")).insert()
		employee = get_current_employee(owner.name)
		other = self.user("AKI Purchasing").insert()
		with self.assertRaises(frappe.ValidationError):
			self.setup_request(other, employee={"action": "link", "name": employee}).save()
		with self.assertRaises(frappe.ValidationError):
			self.setup_request(owner).save()
		self.assertEqual(get_current_employee(owner.name), employee)
		self.assertIsNone(get_current_employee(other.name))

	def test_inactive_employee_and_disabled_or_website_users_are_rejected(self):
		employee = self.employee(status="Inactive")
		user = self.user("AKI Purchasing").insert()
		with self.assertRaises(frappe.ValidationError):
			self.setup_request(user, employee={"action": "link", "name": employee.name}).save()
		self.assertFalse(employee.reload().user_id)
		for target in [self.user().insert(), self.user("AKI Purchasing", enabled=0).insert()]:
			with self.assertRaises(frappe.ValidationError):
				self.setup_request(target).save()
			self.assertIsNone(get_current_employee(target.name))

	def test_failed_sales_link_rolls_back_user_employee_and_permissions_then_retries(self):
		owner = self.setup_request(self.user("AKI Sales"), sales={"action": "new"}).insert()
		other = self.user("AKI Sales", send_welcome_email=1)
		email = other.email
		count = frappe.db.count("Employee")
		with patch("frappe.core.doctype.user.user.User.send_welcome_mail_to_user") as welcome:
			frappe.db.savepoint("start_user")
			with self.assertRaises(frappe.ValidationError):
				self.setup_request(other, sales={"action": "link", "name": owner.first_name}).insert()
			frappe.db.rollback(save_point="start_user")
			welcome.assert_not_called()
			self.assertFalse(frappe.db.exists("User", email))
			self.assertFalse(frappe.db.exists("User Permission", {"user": email}))
			self.assertEqual(frappe.db.count("Employee"), count)
			self.assertEqual(get_current_sales_person(owner.name), owner.first_name)
			retry = self.user("AKI Sales", email=email, send_welcome_email=1)
			self.setup_request(retry, sales={"action": "new"}).insert()
			welcome.assert_called_once()
		self.assertEqual(get_current_sales_person(email), retry.first_name)

	def test_personal_profile_cannot_request_setup(self):
		user = self.user("AKI Purchasing").insert()
		frappe.set_user(user.name)
		self.assertIsNone(user_staff.form_options(user))
		with self.assertRaises(frappe.PermissionError):
			self.setup_request(user).save()
		self.assertIsNone(get_current_employee(user.name))

	def test_account_admin_cannot_bypass_employee_permissions(self):
		admin = self.user(roles=[{"role": "System Manager"}]).insert()
		frappe.set_user(admin.name)
		options = get_module_options(1)["aki_staff"]
		self.assertFalse(options.create or options.link)
		user = self.user(roles=[{"role": "Sales User"}])
		with self.assertRaises(frappe.PermissionError):
			self.setup_request(user).insert()
		self.assertIsNone(get_current_employee(user.email))

	def test_mandatory_fields_and_company_checked_by_server(self):
		user = self.user("AKI Warehouse", birth_date=None).insert()
		with self.assertRaises(frappe.ValidationError):
			self.setup_request(user).save()
		self.assertFalse(get_current_employee(user.name))
		other = frappe.db.get_value("Department", {"company": ["!=", self.company], "disabled": 0})
		self.assertTrue(other)
		other_user = self.user("AKI Warehouse", custom_department=other)
		with self.assertRaises(frappe.ValidationError):
			self.setup_request(other_user).insert()

	def test_linking_an_employee_with_a_sales_record_reuses_it(self):
		staff = self.employee(create_user_permission=1)
		sales = self.sales_person(employee=staff.name)
		user = self.user("AKI Sales")
		self.setup_request(
			user,
			employee={
				"action": "link",
				"name": staff.name,
				"expected_sales_person": {"name": sales.name, "enabled": 1},
			},
		).insert()
		self.assertEqual(get_current_sales_person(user.name), sales.name)
		self.assertEqual(frappe.db.count("Sales Person", {"employee": staff.name}), 1)
		self.assertEqual(self.permissions(user), {"Company": self.company, "Employee": staff.name})
		self.assertEqual(user_staff.form_options(user).sales_person, sales.name)

	def test_sales_reassignment_or_removal_requires_a_fresh_selection(self):
		staff = self.employee()
		original = self.sales_person(employee=staff.name)
		preview = {
			"action": "link",
			"name": staff.name,
			"expected_sales_person": {"name": original.name, "enabled": 1},
		}
		original.employee = None
		original.save()
		for replacement in (False, True):
			if replacement:
				new_sales = self.sales_person(employee=staff.name)
			user = self.user("AKI Sales")
			frappe.db.savepoint("before_link")
			with self.assertRaises(frappe.ValidationError):
				self.setup_request(user, employee=preview).insert()
			frappe.db.rollback(save_point="before_link")
			self.assertFalse(frappe.db.exists("User", user.email))
			self.assertFalse(staff.reload().user_id)
		preview["expected_sales_person"]["name"] = new_sales.name
		retry = self.setup_request(self.user("AKI Sales"), employee=preview).insert()
		self.assertEqual(get_current_sales_person(retry.name), new_sales.name)

	def test_sales_link_created_after_empty_preview_is_not_silently_adopted(self):
		staff = self.employee()
		user = self.user("AKI Sales Lead").insert()
		sales = self.sales_person(employee=staff.name)
		for link in ({"expected_sales_person": None}, {}, {"expected_sales_person": {"enabled": 1}}):
			with self.assertRaises(frappe.ValidationError):
				self.setup_request(
					user.reload(), employee={"action": "link", "name": staff.name, **link}
				).save()
			self.assertFalse(staff.reload().user_id)
		self.assertEqual(sales.reload().employee, staff.name)

	def test_disabled_sales_person_must_be_confirmed_and_remains_disabled(self):
		staff = self.employee()
		sales = self.sales_person(employee=staff.name)
		user = self.user("AKI Sales").insert()
		selection = {
			"action": "link",
			"name": staff.name,
			"expected_sales_person": {"name": sales.name, "enabled": 1},
		}
		sales.enabled = 0
		sales.save()
		with self.assertRaises(frappe.ValidationError):
			self.setup_request(user, employee=selection).save()
		self.assertFalse(staff.reload().user_id)
		selection["expected_sales_person"]["enabled"] = 0
		self.setup_request(user.reload(), employee=selection).save()
		options = user_staff.form_options(user)
		self.assertEqual(options.employee, staff.name)
		self.assertFalse(options.sales_person)
		self.assertEqual(options.sales_links, [{"name": sales.name, "enabled": 0, "is_group": 0}])
		self.assertIsNone(get_current_sales_person(user.name))
		self.assertFalse(sales.reload().enabled)

	def test_employee_writeback_only_schedules_one_contact_sync_per_save(self):
		staff = self.employee()
		for job, selection in (
			("AKI Sales", None),
			("AKI Purchasing", {"action": "link", "name": staff.name}),
		):
			with self.subTest(job=job), patch("frappe.enqueue", wraps=frappe.enqueue) as enqueue:
				user = self.setup_request(self.user(job), employee=selection).insert()
				self.assertFalse(user_staff.is_employee_writeback(user))
				self.assertTrue(
					frappe.db.exists(
						"DocShare", {"share_doctype": "User", "share_name": user.name, "user": user.name}
					)
				)
				for count in (1, 2):
					if count == 2:
						user.save()
					jobs = [
						call
						for call in enqueue.call_args_list
						if call.args and call.args[0] == "frappe.core.doctype.user.user.create_contact"
					]
					self.assertEqual(len(jobs), count)
					self.assertTrue(jobs[-1].kwargs["enqueue_after_commit"])
					self.assertEqual(jobs[-1].kwargs["user"].name, user.name)

	def test_employee_save_error_clears_writeback_guard(self):
		user = self.user("AKI Sales").insert()
		self.setup_request(user)
		user.get(user_staff.REQUEST)["employee"]["date_of_joining"] = "1990-01-01"
		with self.assertRaises(frappe.ValidationError):
			user.save()
		self.assertFalse(user_staff.is_employee_writeback(user))
		self.assertFalse(get_current_employee(user.name))
		self.setup_request(user.reload()).save()
		self.assertTrue(get_current_employee(user.name))

	def test_existing_employee_permission_is_not_silently_removed(self):
		from frappe.permissions import add_user_permission

		staff = self.employee()
		user = self.user("AKI Warehouse").insert()
		add_user_permission("Employee", staff.name, user.name)
		add_user_permission("Company", staff.company, user.name)
		with self.assertRaises(frappe.ValidationError):
			self.setup_request(user, employee={"action": "link", "name": staff.name}).save()
		self.assertFalse(staff.reload().user_id)
		self.assertEqual(self.permissions(user), {"Company": staff.company, "Employee": staff.name})

	def test_delegated_administrator_with_all_three_permissions(self):
		admin = self.user(
			roles=[
				{"role": "System Manager"},
				{"role": "HR Manager"},
				{"role": "Sales Master Manager"},
			]
		).insert()
		frappe.set_user(admin.name)
		with patch("erpnext.get_default_company", return_value=self.company):
			self.assertEqual(get_module_options(1)["aki_staff"].company, self.company)
		user = self.user("AKI Sales")
		self.setup_request(user, sales={"action": "new", "name": f"sales-{user.first_name}"}).insert()
		self.assertEqual(get_current_sales_person(user.name), f"sales-{user.first_name}")
		self.assertEqual(
			self.permissions(user), {"Company": self.company, "Employee": get_current_employee(user.name)}
		)

	def test_account_and_hr_admin_cannot_create_sales_person(self):
		admin = self.user(roles=[{"role": "System Manager"}, {"role": "HR Manager"}]).insert()
		frappe.set_user(admin.name)
		options = get_module_options(1)["aki_staff"]
		self.assertTrue(options.create)
		self.assertFalse(options.create_sales or options.link_sales)
		with self.assertRaises(frappe.PermissionError):
			self.setup_request(self.user("AKI Sales"), sales={"action": "new"}).insert()

	def test_finance_company_restriction_does_not_create_a_sales_person(self):
		user = self.user("AKI Finance").insert()
		self.setup_request(user).save()
		employee = get_current_employee(user.name)
		self.assertEqual(self.permissions(user), {"Company": self.company, "Employee": employee})
		self.assertFalse(get_current_sales_person(user.name))
		frappe.set_user(user.name)
		self.assertEqual(frappe.get_list("Company", pluck="name"), [self.company])
		self.assertNotIn("Sales Master Manager", frappe.get_roles())

	def test_native_disable_and_reenable_leave_the_link_intact(self):
		user = self.setup_request(self.user("AKI Purchasing")).insert()
		employee = get_current_employee(user.name)
		user.enabled = 0
		user.save()
		self.assertFalse(user.reload().enabled)
		self.assertEqual(get_current_employee(user.name), employee)
		user.enabled = 1
		user.save()
		self.assertEqual(get_current_employee(user.name), employee)
		self.assertEqual(frappe.db.count("Employee", {"user_id": user.name}), 1)

	def test_protected_form_gender_lookup_is_admin_only(self):
		from client_akivision.utils import amount_guard

		form = frappe._dict(doctype="Gender")
		commands = (
			"frappe.desk.search.search_link",
			"frappe.client.validate_link_and_fetch",
			"frappe.desk.search.get_link_title",
		)
		for cmd in commands:
			amount_guard.guard_query(form, cmd)
		with self.assertRaises(frappe.PermissionError):
			amount_guard.guard_query(form, "frappe.desk.reportview.get_list")
		frappe.set_user("Guest")
		for cmd in commands:
			with self.assertRaises(frappe.PermissionError):
				amount_guard.guard_query(form, cmd)
