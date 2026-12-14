import unittest
from copy import deepcopy
from unittest.mock import Mock, patch

import frappe
from client_akivision.utils.custom_module_navigation import add_module_options, configure_entries
from client_akivision.utils.workspace_sidebar import configure_user_role_sidebar


class TestCustomModuleNavigation(unittest.TestCase):
	def test_hidden_navigation_does_not_remove_other_modules(self):
		boot = {
			"workspace_sidebar_item": {"kpi dashboard": {}, "基础资料": {}, "selling": {}},
			"desktop_icons": [{"name": "KPI Dashboard"}, {"label": "基础资料"}, {"name": "Selling"}],
		}
		with patch.object(frappe, "session", Mock(user="test@example.com")), \
			patch.object(frappe, "get_cached_doc", side_effect=lambda dt, user: Mock(
				get_blocked_modules=Mock(return_value=["KPI Dashboard"] if user != "Administrator" else []))):
			configure_entries(boot)
		self.assertNotIn("kpi dashboard", boot["workspace_sidebar_item"])
		self.assertIn("基础资料", boot["workspace_sidebar_item"])
		self.assertIn("selling", boot["workspace_sidebar_item"])
		self.assertEqual(len(boot["desktop_icons"]), 2)

	def test_module_options_preserve_existing_and_do_not_duplicate(self):
		doc = Mock()
		doc.get_onload.return_value = ["Selling", "KPI Dashboard"]
		add_module_options(doc)
		doc.set_onload.assert_called_once_with("all_modules", ["Selling", "KPI Dashboard", "基础资料"])

	def test_user_role_sidebar_publishes_standard_links_without_editing_saved_items(self):
		user = {"type": "Link", "link_type": "DocType", "link_to": "User"}
		role = {**user, "link_to": "Role"}
		saved_filter = {**user, "filters": '{"enabled": 1}'}
		audit = {**user, "link_to": "Activity Log"}
		permission = {**user, "link_to": "User Permission"}
		boot = {
			"workspace_sidebar_item": {
				"基础资料": {"items": [user.copy()]},
				"users": {"items": [user.copy(), role.copy(), audit, permission]},
				"build": {"items": [role.copy(), saved_filter]},
				"organization": {"items": [{**user, "route_options": "{}"}]},
				"my workspaces": {"items": [user.copy()]},
			},
			"desktop_icons": [{"link_type": "Workspace Sidebar", "link_to": "基础资料"}],
		}
		original = deepcopy(boot["workspace_sidebar_item"])

		with patch.object(frappe, "has_permission", return_value=True):
			configure_user_role_sidebar(boot)
			configure_user_role_sidebar(boot)

		nav = boot["aki_user_role_sidebar"]
		self.assertEqual(nav["title"], "基础资料")
		self.assertEqual([link["link_to"] for link in nav["links"]], ["User", "Role"])
		self.assertEqual(nav["source_sidebars"], ["users", "build", "organization"])
		self.assertEqual(boot["workspace_sidebar_item"], original)

	def test_user_role_sidebar_requires_visible_master_data_and_each_source(self):
		user = {"type": "Link", "link_type": "DocType", "link_to": "User"}
		boot = {
			"workspace_sidebar_item": {
				"基础资料": {"items": []},
				"organization": {"items": [user]},
			},
			"desktop_icons": [],
		}

		configure_user_role_sidebar(boot)
		self.assertNotIn("aki_user_role_sidebar", boot)

		boot["desktop_icons"].append({"link_type": "Workspace Sidebar", "link_to": "基础资料"})
		boot["workspace_sidebar_item"]["organization"]["items"] = [{**user, "filters": '{"enabled":1}'}]
		with patch.object(frappe, "has_permission", return_value=True):
			configure_user_role_sidebar(boot)
		self.assertNotIn("aki_user_role_sidebar", boot)

		boot["workspace_sidebar_item"]["organization"]["items"] = [user]
		with patch.object(frappe, "has_permission", return_value=False) as can_read:
			configure_user_role_sidebar(boot)
			can_read.assert_called_once_with("User", "read", ignore_share_permissions=True)
		self.assertNotIn("aki_user_role_sidebar", boot)

		with patch.object(frappe, "has_permission", return_value=True):
			configure_user_role_sidebar(boot)
		self.assertEqual([link["link_to"] for link in boot["aki_user_role_sidebar"]["links"]], ["User"])
