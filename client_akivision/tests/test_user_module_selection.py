"""Exercise the same User insert/save hooks that the Desk form and API use."""

import unittest
from unittest.mock import patch

import frappe
from frappe.desk.form.load import run_onload
from frappe.utils.modules import get_modules_from_all_apps_for_user

from client_akivision.utils.access_policy import INVENTORY_VALUE
from client_akivision.utils.access_policy_setup import PROFILES
from client_akivision.utils.custom_module_navigation import configure_entries
from client_akivision.utils.user_form import (
	BY_PROFILE,
	JOB_ROLE_FIELD,
	MANUAL,
	MODE_FIELD,
	PROFILE_MODULES,
	get_module_options,
)


class TestUserModuleSelection(unittest.TestCase):
	def setUp(self):
		self.initial_user = frappe.session.user
		frappe.set_user("Administrator")
		frappe.db.savepoint("aki_job_modules")
		self.addCleanup(frappe.set_user, self.initial_user)
		self.addCleanup(frappe.db.rollback, save_point="aki_job_modules")

	def new_user(self, *profiles, **fields):
		return frappe.get_doc({
			"doctype": "User",
			"email": f"job-modules-{frappe.generate_hash(length=12)}@example.invalid",
			"first_name": "Module Selection",
			"send_welcome_email": 0,
			"role_profiles": [{"role_profile": name} for name in profiles],
			**fields,
		})

	def test_profile_catalog_and_original_endpoint(self):
		context = get_module_options(with_profile_defaults=1)
		self.assertEqual(set(context["aki_profile_modules"]), set(PROFILES))
		self.assertEqual(get_module_options(), context["all_modules"])
		self.assertIn("基础资料", context["all_modules"])
		self.assertIn("KPI Dashboard", context["all_modules"])

	def test_first_save_and_removing_primary_job(self):
		doc = self.new_user("AKI Sales")
		doc.set_onload("all_modules", ["Selling"])
		doc.insert()
		doc.reload()
		self.assertEqual(doc.get(MODE_FIELD), BY_PROFILE)
		self.assertIn("Sales User", {r.role for r in doc.roles})
		self.assertFalse({"Stock", "Projects", "Selling"}.intersection(doc.get_blocked_modules()))
		self.assertTrue({"Accounts", "Buying", "KPI Dashboard", "基础资料"}.issubset(doc.get_blocked_modules()))
		desk = {m.module_name for m in get_modules_from_all_apps_for_user(doc.name)}
		self.assertIn("Selling", desk)
		self.assertNotIn("Accounts", desk)
		block_rows = {r.name for r in doc.block_modules}
		doc.save()
		self.assertEqual(block_rows, {r.name for r in doc.block_modules})
		doc.append("role_profiles", {"role_profile": "AKI Purchasing"})
		doc.save()
		self.assertFalse({"Selling", "Buying", "基础资料"}.intersection(doc.get_blocked_modules()))
		doc.reload()
		doc.remove(doc.role_profiles[0])
		doc.save()
		doc.reload()
		self.assertEqual([r.role_profile for r in doc.role_profiles], ["AKI Purchasing"])
		self.assertNotIn("Sales User", {r.role for r in doc.roles})
		self.assertIn("Selling", doc.get_blocked_modules())
		self.assertNotIn("Buying", doc.get_blocked_modules())
		doc.set("role_profiles", [])
		doc.save()
		doc.reload()
		self.assertFalse(doc.roles)
		self.assertEqual(doc.user_type, "Website User")
		self.assertTrue({"Selling", "Buying", "Stock"}.issubset(doc.get_blocked_modules()))
		self.assertNotIn("Printing", doc.get_blocked_modules())

	def test_manual_selection_and_native_profile_precedence(self):
		doc = self.new_user("AKI Sales", **{MODE_FIELD: MANUAL}, block_modules=[{"module": "Buying"}])
		doc.insert()
		doc.append("role_profiles", {"role_profile": "AKI Purchasing"})
		doc.save()
		self.assertEqual(doc.get_blocked_modules(), ["Buying"])
		profile = frappe.get_doc({
			"doctype": "Module Profile", "module_profile_name": frappe.generate_hash(length=12),
			"block_modules": [{"module": "Stock"}],
		}).insert()
		doc.module_profile = profile.name
		doc.set(MODE_FIELD, BY_PROFILE)
		doc.save()
		self.assertEqual(doc.get_blocked_modules(), ["Stock"])
		doc.module_profile = None
		doc.save()
		self.assertIn("Accounts", doc.get_blocked_modules())
		self.assertNotIn("Stock", doc.get_blocked_modules())

	def test_native_duplicate_takes_only_the_selected_jobs(self):
		source = self.new_user("AKI Sales").insert()
		clone = frappe.copy_doc(source, ignore_no_copy=False)
		token = frappe.generate_hash(length=12)
		clone.email = f"job-copy-{token}@example.invalid"
		clone.username = f"job-copy-{token}"
		clone.send_welcome_email = 0
		self.assertEqual(clone.get(MODE_FIELD), BY_PROFILE)
		self.assertEqual(clone.role_profile_name, "AKI Sales")
		clone.set("role_profiles", [{"role_profile": "AKI Purchasing"}])
		clone.insert()
		clone.reload()
		self.assertEqual([r.role_profile for r in clone.role_profiles], ["AKI Purchasing"])
		self.assertNotIn("Sales User", {r.role for r in clone.roles})
		self.assertIn("Purchase User", {r.role for r in clone.roles})
		self.assertIn("Selling", clone.get_blocked_modules())
		self.assertNotIn("Buying", clone.get_blocked_modules())

	def test_last_job_removes_grants_but_keeps_explicit_manual_rows(self):
		doc = self.new_user("AKI Finance").insert()
		profile_roles = {row.role for row in frappe.get_doc("Role Profile", "AKI Finance").roles}
		self.assertEqual({r.role for r in doc.roles if r.get(JOB_ROLE_FIELD)}, profile_roles)
		# The inventory reader is derived after profile processing, then revoked on loss of its sources.
		derived = {INVENTORY_VALUE} if frappe.db.exists("Role", INVENTORY_VALUE) else set()
		self.assertEqual({r.role for r in doc.roles if not r.get(JOB_ROLE_FIELD)}, derived - profile_roles)
		doc.set("role_profiles", [])
		doc.append("roles", {"role": "Sales Master Manager"})
		doc.save()
		doc.reload()
		self.assertEqual({r.role for r in doc.roles}, {"Sales Master Manager"})
		self.assertEqual(doc.user_type, "System User")
		self.assertFalse(doc.roles[0].get(JOB_ROLE_FIELD))
		self.assertIn("Accounts", doc.get_blocked_modules())

	def test_clearing_all_jobs_on_an_unmarked_legacy_duplicate(self):
		source = self.new_user("AKI Sales", "AKI Purchasing").insert()
		frappe.db.set_value("Has Role", {"parenttype": "User", "parent": source.name}, JOB_ROLE_FIELD, 0)
		source.reload()
		clone = frappe.copy_doc(source, ignore_no_copy=False)
		token = frappe.generate_hash(length=12)
		clone.email = f"job-copy-{token}@example.invalid"
		clone.username = f"job-copy-{token}"
		clone.send_welcome_email = 0
		clone.set("role_profiles", [])
		clone.insert()
		clone.reload()
		self.assertFalse(clone.roles)
		self.assertEqual(clone.user_type, "Website User")
		self.assertEqual(set(frappe.get_roles(source.name)).intersection({"Sales User", "Purchase User"}),
			{"Sales User", "Purchase User"})

	def test_legacy_grants_removal_and_deliberate_regrant(self):
		doc = self.new_user("AKI Finance").insert()
		frappe.db.set_value("Has Role", {"parenttype": "User", "parent": doc.name}, JOB_ROLE_FIELD, 0)
		doc.reload()
		doc.set("role_profiles", [])
		doc.remove(next(r for r in doc.roles if r.role == "Sales User"))
		doc.append("roles", {"role": "Sales User"})
		doc.save()
		doc.reload()
		self.assertEqual([r.role for r in doc.roles], ["Sales User"])
		self.assertFalse(doc.roles[0].get(JOB_ROLE_FIELD))

	def test_disabled_and_legacy_staged_users_get_job_modules(self):
		doc = self.new_user("AKI Sales", enabled=0).insert()
		self.assertEqual(doc.get(MODE_FIELD), BY_PROFILE)
		self.assertIn("Accounts", doc.get_blocked_modules())
		# Stage an account as it would have been stored by the previous release.
		frappe.db.set_value("User", doc.name, MODE_FIELD, "")
		frappe.db.delete("Block Module", {"parenttype": "User", "parent": doc.name})
		doc.reload()
		doc.enabled = 1
		doc.save()
		doc.reload()
		self.assertEqual(doc.get(MODE_FIELD), BY_PROFILE)
		self.assertIn("Accounts", doc.get_blocked_modules())
		self.assertNotIn("Selling", doc.get_blocked_modules())
		manual = self.new_user("AKI Sales", enabled=0, **{MODE_FIELD: MANUAL}).insert()
		manual.enabled = 1
		manual.save()
		self.assertFalse(manual.get_blocked_modules())

	def test_form_metadata_and_module_profile_follow_user_field_permissions(self):
		doc = self.new_user("AKI Sales").insert()
		run_onload(doc)
		self.assertEqual(doc.get_onload("aki_original_role_profiles"), ["AKI Sales"])
		self.assertIn("AKI Sales", doc.get_onload("aki_job_profile_roles"))
		self.assertEqual(doc.meta.get_field("module_profile").permlevel, doc.meta.get_field(MODE_FIELD).permlevel)
		frappe.set_user(doc.name)
		self.assertTrue(doc.has_permission("read"))
		self.assertFalse(doc.has_permlevel_access_to("module_profile", permission_type="write"))
		run_onload(doc)
		doc.apply_fieldlevel_read_permissions()
		self.assertFalse(doc.get("role_profiles"))
		self.assertFalse(any(key.startswith("aki_") for key in doc.get_onload()))

	def test_employee_editing_own_contact_details_preserves_job_assignments(self):
		profile = frappe.get_doc({
			"doctype": "Module Profile", "module_profile_name": frappe.generate_hash(length=12),
			"block_modules": [{"module": "Buying"}],
		}).insert()
		doc = self.new_user("AKI Sales", module_profile=profile.name).insert()
		roles = {row.role for row in doc.roles}
		frappe.set_user(doc.name)
		doc.reload()
		doc.last_name = "Staff"
		doc.save()
		doc.reload()
		self.assertEqual(doc.module_profile, profile.name)
		self.assertEqual([r.role_profile for r in doc.role_profiles], ["AKI Sales"])
		self.assertEqual({r.role for r in doc.roles}, roles)
		self.assertEqual(doc.get_blocked_modules(), ["Buying"])

	def test_policy_additions_and_removals_apply_without_user_save(self):
		doc = self.new_user("AKI Sales").insert()
		old_blocked = {r.module for r in doc.block_modules}
		updated = (PROFILE_MODULES["AKI Sales"] | {"Buying"}) - {"Projects"}
		with patch.dict(PROFILE_MODULES, {"AKI Sales": updated}):
			blocked = frappe.get_cached_doc("User", doc.name).get_blocked_modules()
			self.assertNotIn("Buying", blocked)
			self.assertIn("Projects", blocked)
			self.assertEqual(old_blocked, {r.module for r in frappe.get_doc("User", doc.name).block_modules})
			actual = {row.module_name for row in get_modules_from_all_apps_for_user(doc.name)}
			self.assertIn("Buying", actual)
			self.assertNotIn("Projects", actual)

	def test_native_profile_hides_an_excluded_sidebar_in_an_allowed_module(self):
		profile = frappe.get_doc({
			"doctype": "Module Profile", "module_profile_name": frappe.generate_hash(length=12),
			"block_modules": [{"module": "Subcontracting"}],
		}).insert()
		doc = self.new_user("AKI Warehouse", module_profile=profile.name).insert()
		frappe.set_user(doc.name)
		boot = {
			"workspace_sidebar_item": {"buying": {"module": "Buying"}, "subcontracting": {"module": "Buying"}},
			"desktop_icons": [{"name": "Buying"}, {"link_type": "Workspace Sidebar", "link_to": "Subcontracting"}],
		}
		configure_entries(boot)
		self.assertEqual(set(boot["workspace_sidebar_item"]), {"buying"})
		self.assertEqual(boot["desktop_icons"], [{"name": "Buying"}])

	def test_legacy_selections_are_preserved_until_opt_in(self):
		doc = self.new_user("AKI Warehouse", block_modules=[{"module": "Projects"}]).insert()
		self.assertFalse(doc.get(MODE_FIELD))
		doc.append("role_profiles", {"role_profile": "AKI Sales"})
		doc.save()
		self.assertFalse(doc.get(MODE_FIELD))
		self.assertEqual(doc.get_blocked_modules(), ["Projects"])
		doc.set(MODE_FIELD, BY_PROFILE)
		doc.save()
		self.assertIn("Accounts", doc.get_blocked_modules())
		self.assertNotIn("Projects", doc.get_blocked_modules())

	def test_unrestricted_legacy_user_can_assign_job_on_change(self):
		doc = self.new_user("AKI Sales", **{MODE_FIELD: MANUAL}).insert()
		doc.set(MODE_FIELD, "")
		doc.first_name = "Legacy"
		doc.save()
		self.assertFalse(doc.get(MODE_FIELD))
		self.assertFalse(doc.get_blocked_modules())
		doc.append("role_profiles", {"role_profile": "AKI Engineering"})
		doc.save()
		self.assertEqual(doc.get(MODE_FIELD), BY_PROFILE)
		self.assertIn("Accounts", doc.get_blocked_modules())
		self.assertNotIn("Manufacturing", doc.get_blocked_modules())

	def test_read_only_employee_cannot_load_assignment_endpoint(self):
		doc = self.new_user("AKI Sales").insert()
		frappe.set_user(doc.name)
		with self.assertRaises(frappe.PermissionError):
			get_module_options(with_profile_defaults=1)

	def test_unrelated_sidebar_in_allowed_parent_module_and_new_module(self):
		user = self.new_user("AKI Warehouse").insert()
		frappe.set_user(user.name)
		with patch("client_akivision.utils.user_form._module_context", return_value=frappe._dict(
			all_modules=["A Newly Installed Module", "Stock"]
		)):
			self.assertIn("A Newly Installed Module", user.get_blocked_modules())
			boot = {
				"workspace_sidebar_item": {
					"buying": {"module": "Buying"}, "subcontracting": {"module": "Buying"},
					"a newly installed module": {"module": "Stock"},
				},
				"desktop_icons": [{"name": "Buying"}, {"name": "Subcontracting"}, {"name": "A Newly Installed Module"}],
			}
			configure_entries(boot)
			self.assertEqual(set(boot["workspace_sidebar_item"]), {"buying"})
			self.assertEqual(boot["desktop_icons"], [{"name": "Buying"}])
