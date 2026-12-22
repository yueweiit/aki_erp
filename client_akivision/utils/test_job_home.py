import unittest
from unittest.mock import Mock, patch

import frappe

from client_akivision.utils import access_policy, job_home, user_form


class TestJobHome(unittest.TestCase):
	def setUp(self):
		self.user = frappe._dict(user_type="System User", enabled=1, role_profiles=[])
		self.boot = frappe._dict(
			sysdefaults={"setup_complete": True},
			workspace_sidebar_item={},
			page_info={},
			user={"can_read": []},
			aki_fulfilment_views={},
		)
		for dest in [job_home.DASHBOARD, *job_home.JOB_HOMES.values()]:
			self.boot.workspace_sidebar_item[dest.sidebar.lower()] = {
				"module": "Quality Management" if dest.sidebar == "Quality" else dest.sidebar,
				"items": [{"type": "Link", "link_type": dest.kind, "link_to": dest.entity}],
			}
			if dest.kind == "Page":
				self.boot.page_info[dest.entity] = {}
			else:
				self.boot.user["can_read"].append(dest.entity)
				self.boot.aki_fulfilment_views[dest.entity] = {"actionable": True}
		self.blocked = self.enterContext(
			patch.object(job_home.custom_module_navigation, "blocked_modules", return_value=set())
		)
		self.enterContext(patch.object(frappe.local, "session", frappe._dict(user="home@example.test")))
		self.roles = self.enterContext(patch.object(frappe, "get_roles", return_value=["Sales User"]))
		self.policy = self.enterContext(patch.object(access_policy, "enabled", return_value=True))
		# Select a scenario explicitly, independent of the development site's live grants.
		self.protected = self.enterContext(
			patch.object(job_home.amount_protection, "enabled", return_value=False)
		)
		self.read = self.enterContext(patch.object(frappe, "has_permission", return_value=True))
		self.page = Mock()
		self.enterContext(
			patch.object(
				frappe,
				"get_cached_doc",
				side_effect=lambda dt, name: self.user if dt == "User" else self.page,
			)
		)
		self.preference = self.enterContext(
			patch.object(frappe.defaults, "get_user_default", return_value=None)
		)

	def resolve(self, *profiles):
		self.user.role_profiles = [frappe._dict(role_profile=p) for p in profiles]
		job_home.extend_bootinfo(self.boot)
		return self.boot.aki_job_home

	def test_all_ordinary_profiles_and_sales_deduplication(self):
		expected = {
			"AKI Sales": ("Selling", "Sales Order", "pending"),
			"AKI Sales Lead": ("Selling", "Sales Order", "pending"),
			"AKI Production": ("Manufacturing", "Work Order", "actionable"),
			"AKI Quality": ("Quality", "Quality Inspection", "actionable"),
			"AKI Warehouse": ("Stock", "Bin", ""),
			"AKI Purchasing": ("Buying", "Material Request", "actionable"),
			"AKI Engineering Projects": ("Projects", "project-workbench", ""),
			"AKI Engineering": ("Projects", "project-workbench", ""),
			"AKI Master Data": ("基础资料", "Item", ""),
		}
		self.assertEqual(
			set(expected) | {"AKI General Management", "AKI Finance"}, set(user_form.PROFILE_MODULES)
		)
		for profile, values in expected.items():
			with self.subTest(profile=profile):
				target = self.resolve(profile)["target"]
				self.assertEqual((target["sidebar"], target["entity"], target["view"]), values)
		self.assertEqual(len(self.resolve("AKI Sales", "AKI Sales Lead")["jobs"]), 1)
		self.assertIsNone(self.resolve("Other")["target"])
		self.boot.aki_fulfilment_views.clear()
		self.assertEqual(self.resolve("AKI Production")["target"]["view"], "")

	def test_dashboard_needs_privilege_and_actual_page_and_api_access(self):
		for name in ("AKI General Management", "AKI Finance"):
			self.roles.return_value = ["Accounts Manager", access_policy.ADMIN, access_policy.COST]
			self.assertEqual(self.resolve(name, "AKI Sales")["target"]["entity"], "operations-kpi-dashboard")
		self.roles.return_value = ["Accounts Manager", access_policy.ADMIN]
		self.assertIsNone(self.resolve("AKI Finance")["target"])
		self.roles.return_value = [access_policy.ADMIN, access_policy.COST]
		self.assertEqual(self.resolve("AKI Finance")["target"]["entity"], "operations-kpi-dashboard")
		self.roles.return_value = ["System Manager"]
		self.assertIsNone(self.resolve()["target"])
		self.policy.return_value = False
		self.assertIsNone(self.resolve()["target"])
		self.roles.return_value = ["Sales User"]
		self.assertIsNone(self.resolve()["target"])
		frappe.session.user = "Administrator"
		self.assertEqual(self.resolve()["target"]["sidebar"], "KPI Dashboard")
		self.page.is_permitted.return_value = False
		self.assertIsNone(self.resolve()["target"])
		self.page.is_permitted.return_value = True
		self.boot.page_info.clear()
		self.assertIsNone(self.resolve()["target"])

	def test_protected_landing_requires_available_business_links_and_dashboard_grant(self):
		from client_akivision.utils.inventory_navigation import REPORT

		self.protected.return_value = True
		grants = self.enterContext(
			patch.object(job_home.kpi_page_permissions, "protected_dashboard_grants", return_value={})
		)
		for profile in ("AKI Engineering", "AKI Warehouse", "AKI Finance"):
			self.assertIsNone(self.resolve(profile)["target"])
		self.boot.user["can_read"].append("Project")
		self.boot.workspace_sidebar_item["projects"]["items"].append(
			{"type": "Link", "link_type": "DocType", "link_to": "Project"}
		)
		self.boot.workspace_sidebar_item["stock"]["items"].append(
			{"type": "Link", "link_type": "Report", "link_to": REPORT}
		)
		self.boot.allowed_reports = {REPORT: {}}
		self.boot.aki_inventory = {"report": True}
		self.assertEqual(self.resolve("AKI Warehouse")["target"]["entity"], REPORT)
		self.assertEqual(self.resolve("AKI Engineering")["target"]["entity"], "Project")
		self.assertEqual(self.resolve("AKI Finance")["target"]["entity"], "Project")
		grants.return_value = {"Company A": {"finance"}}
		self.assertEqual(self.resolve("AKI Finance")["target"], job_home.DASHBOARD._asdict())

	def test_pinned_then_last_then_chooser_and_revoked_access(self):
		profiles = ("AKI Production", "AKI Quality", "AKI Warehouse")
		self.assertIsNone(self.resolve(*profiles)["target"])
		self.preference.return_value = "AKI Warehouse"
		self.assertEqual(self.resolve(*profiles)["target"]["entity"], "Bin")
		self.user[job_home.DEFAULT_JOB_FIELD] = "AKI Quality"
		self.assertEqual(self.resolve(*profiles)["target"]["entity"], "Quality Inspection")
		self.blocked.return_value = {"Quality Management"}
		self.assertEqual(self.resolve(*profiles)["target"]["entity"], "Bin")
		self.boot.workspace_sidebar_item["stock"]["items"][0]["filters"] = '{"warehouse":"restricted"}'
		self.assertEqual(self.resolve(*profiles)["target"]["entity"], "Work Order")
		self.read.return_value = False
		self.assertFalse(self.resolve(*profiles)["jobs"])
		self.read.return_value = True
		self.boot.user["can_read"].clear()
		self.assertIsNone(self.resolve(*profiles)["target"])

	def test_dashboard_keeps_only_accessible_assigned_jobs_and_switches_temporarily(self):
		self.roles.return_value = [access_policy.ADMIN, access_policy.COST]
		self.preference.return_value = "AKI Quality"
		self.user[job_home.DEFAULT_JOB_FIELD] = "AKI Sales"
		self.blocked.return_value = {"Quality"}
		profiles = ("AKI Finance", "AKI Quality", "AKI Sales", "AKI Sales Lead")
		home = self.resolve(*profiles)
		self.assertEqual(home["target"], job_home.DASHBOARD._asdict())
		self.assertEqual([job["profile"] for job in home["jobs"]], ["AKI Sales"])
		with (
			patch("frappe.sessions.get", return_value=self.boot),
			patch.object(frappe.defaults, "set_user_default") as save,
		):
			self.user[job_home.DEFAULT_JOB_FIELD] = None
			self.resolve(*profiles)
			result = job_home.choose_job("AKI Sales")
			self.assertEqual(result["entity"], "Sales Order")
			self.assertEqual(result["home"]["target"], job_home.DASHBOARD._asdict())
			for unavailable in ("AKI Quality", "AKI Purchasing"):
				with self.assertRaises(frappe.PermissionError):
					job_home.choose_job(unavailable)
			self.boot.user["can_read"].clear()
			self.assertEqual(self.resolve(*profiles)["jobs"], [])
			with self.assertRaises(frappe.PermissionError):
				job_home.choose_job("AKI Sales")
			save.assert_not_called()

	def test_no_default_field_and_dashboard_permission_revoked(self):
		self.user.pop(job_home.DEFAULT_JOB_FIELD, None)
		self.roles.return_value = [access_policy.ADMIN, access_policy.COST]
		profiles = ("AKI Finance", "AKI Production", "AKI Warehouse")
		self.assertEqual(self.resolve(*profiles)["target"], job_home.DASHBOARD._asdict())
		self.page.is_permitted.return_value = False
		self.assertIsNone(self.resolve(*profiles)["target"])
		self.preference.return_value = "AKI Production"
		self.assertEqual(self.resolve(*profiles)["target"]["entity"], "Work Order")
		self.assertFalse(self.resolve("AKI Finance")["jobs"])

	def test_preference_cannot_change_other_users_or_override_an_admin_default(self):
		with (
			patch("frappe.sessions.get", return_value=self.boot),
			patch.object(frappe.defaults, "set_user_default") as save,
		):
			self.resolve("AKI Sales", "AKI Warehouse")
			with self.assertRaises(frappe.PermissionError):
				job_home.choose_job("AKI Purchasing")
			save.assert_not_called()
			result = job_home.choose_job("AKI Sales")
			self.assertEqual(result["entity"], "Sales Order")
			self.assertEqual(result["home"]["target"]["profile"], "AKI Sales")
			self.assertFalse(result["home"]["pinned"])
			save.assert_called_once_with(job_home.LAST_JOB_KEY, "AKI Sales")
			self.user[job_home.DEFAULT_JOB_FIELD] = "AKI Warehouse"
			self.resolve("AKI Sales", "AKI Warehouse")
			result = job_home.choose_job("AKI Sales")
			self.assertEqual(result["entity"], "Sales Order")
			self.assertEqual(result["home"]["target"]["profile"], "AKI Warehouse")
			self.assertTrue(result["home"]["pinned"])
			self.assertEqual(save.call_count, 1)
			self.user[job_home.DEFAULT_JOB_FIELD] = None
			self.preference.return_value = "AKI Warehouse"
			self.resolve("AKI Sales", "AKI Warehouse")
			result = job_home.choose_job("AKI Sales")
			self.assertEqual(result["home"]["target"]["profile"], "AKI Sales")
			self.assertFalse(result["home"]["pinned"])
			self.assertEqual(save.call_count, 2)

	def test_invalid_assignment_rejected_and_removed_profile_clears_existing_default(self):
		doc = Mock(user_type="System User")
		doc.get.return_value = "AKI Quality"
		doc.get_doc_before_save.return_value = None
		with self.assertRaises(frappe.ValidationError):
			job_home.validate_default(doc, {"AKI Production"})
		doc.get_doc_before_save.return_value = {job_home.DEFAULT_JOB_FIELD: "AKI Quality"}
		job_home.validate_default(doc, {"AKI Production"})
		doc.set.assert_called_once_with(job_home.DEFAULT_JOB_FIELD, None)

	def test_setup_and_guest_skip_landing(self):
		self.boot.sysdefaults["setup_complete"] = False
		self.assertIsNone(self.resolve("AKI Sales"))
		self.boot.sysdefaults["setup_complete"] = True
		frappe.session.user = "Guest"
		self.assertIsNone(self.resolve("AKI Sales"))
		self.blocked.assert_not_called()
