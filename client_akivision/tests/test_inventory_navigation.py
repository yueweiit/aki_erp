"""Inventory shortcuts must not conceal user-defined warehouse/report scopes."""

import unittest
from copy import deepcopy
from unittest.mock import patch

import frappe

from client_akivision.utils import master_data_sidebar, stock_sidebar


class TestInventoryNavigation(unittest.TestCase):
	def test_stock_boot_promotes_standard_links_without_relabelling_custom_scopes(self):
		for field, value in (
			("filters", '{"warehouse":"Stores - testD"}'),
			("route_options", {"company": "Company A"}),
			("tab", "Report"),
			("navigate_to_tab", "Report"),
		):
			for link_type, target in (("DocType", "Bin"), ("Report", "Realtime Inventory")):
				with self.subTest(field=field, target=target):
					custom = dict(type="Link", link_type=link_type, link_to=target,
						label="My scoped inventory", child=1, **{field: value})
					before = deepcopy(custom)
					standard = dict(type="Link", link_type=link_type, link_to=target,
						label="Old standard label", child=1)
					sidebar = {"items": [custom, standard]}
					stock_sidebar.configure_inventory_entries(sidebar)
					stock_sidebar.configure_inventory_entries(sidebar)
					self.assertIs(sidebar["items"][0], standard)
					self.assertEqual(standard["child"], 0)
					self.assertEqual({k: custom[k] for k in before}, before)

	def test_stock_boot_with_only_a_custom_scope_does_not_promote_it(self):
		custom = dict(type="Link", link_type="DocType", link_to="Bin",
			label="My warehouse", child=1, filters={"warehouse": "WH-A"})
		sidebar = {"items": [custom]}
		stock_sidebar.configure_inventory_entries(sidebar)
		self.assertEqual(custom["label"], "My warehouse")
		self.assertEqual(custom["child"], 1)
		self.assertEqual(len(sidebar["items"]), 1)

	def test_master_boot_preserves_scopes_and_adds_a_separate_standard_entry(self):
		custom = dict(type="Link", link_type="DocType", link_to="Bin",
			label="My warehouse", child=1, filters={"warehouse": "WH-A"})
		boot = {"workspace_sidebar_item": {master_data_sidebar.SIDEBAR_NAME.lower(): {
			"items": [dict(type="Link", link_to="Warehouse"), custom]},
			"custom": {"items": [deepcopy(custom)]}}, "desktop_icons": []}
		with patch.object(master_data_sidebar, "_can_access_link",
			side_effect=lambda label, target, link_type: target == "Bin"), \
			patch.object(frappe, "has_permission", return_value=False):
			master_data_sidebar.configure_boot_entries(boot)
			master_data_sidebar.configure_boot_entries(boot)
		items = boot["workspace_sidebar_item"][master_data_sidebar.SIDEBAR_NAME.lower()]["items"]
		standard = [row for row in items if stock_sidebar.is_standard_inventory_link(row)]
		self.assertEqual(len(standard), 1)
		self.assertEqual(standard[0]["label"], frappe._("Inventory Details"))
		self.assertEqual(custom["label"], "My warehouse")
		self.assertEqual(boot["workspace_sidebar_item"]["custom"]["items"][0]["label"], "My warehouse")

	def test_master_boot_does_not_add_an_unreadable_standard_entry(self):
		boot = {"workspace_sidebar_item": {master_data_sidebar.SIDEBAR_NAME.lower(): {
			"items": []}}, "desktop_icons": []}
		with patch.object(master_data_sidebar, "_can_access_link", return_value=False), \
			patch.object(frappe, "has_permission", return_value=False):
			master_data_sidebar.configure_boot_entries(boot)
		self.assertEqual(boot["workspace_sidebar_item"][master_data_sidebar.SIDEBAR_NAME.lower()]["items"], [])
