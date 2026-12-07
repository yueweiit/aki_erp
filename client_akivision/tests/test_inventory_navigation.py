"""Inventory shortcuts must not conceal user-defined warehouse/report scopes."""

import unittest
from copy import deepcopy
from unittest.mock import patch

import frappe

from client_akivision.utils import master_data_sidebar, other_forms_sidebar, stock_sidebar


class TestInventoryNavigation(unittest.TestCase):
	def test_sidebar_sync_keeps_stock_shortcuts_with_distinct_routes(self):
		definition = {"link_type": "DocType", "link_to": "Stock Entry", "label": "Stock Movements"}
		heading = frappe._dict(name="common", type="Section Break", label="Common Forms", child=0)
		standard = frappe._dict(definition, name="standard", type="Link", child=1)
		duplicate = frappe._dict(standard, name="duplicate")
		shortcuts = [frappe._dict(standard, name=field, label=field, **{field: value}) for field, value in (
			("filters", '{"company":"Company A"}'),
			("route_options", '{"custom_stock_direction":"入库"}'),
			("navigate_to_tab", "Report"),
		)]
		originals = deepcopy(shortcuts)
		rows = [heading, *shortcuts, standard, duplicate]
		with (
			patch.object(other_forms_sidebar, "_get_items", side_effect=lambda name: rows.copy()),
			patch.object(other_forms_sidebar, "_delete_sidebar_item") as remove,
			patch.object(other_forms_sidebar, "_create_item") as create,
			patch.object(frappe.db, "set_value"),
		):
			other_forms_sidebar._sync_sidebar("Stock", [definition], [])
		remove.assert_called_once_with(duplicate.name)
		create.assert_not_called()
		self.assertEqual(standard.child, 0)
		self.assertEqual(shortcuts, originals)

	def test_sidebar_sync_adds_standard_link_when_only_a_filtered_route_exists(self):
		definition = {"link_type": "DocType", "link_to": "Stock Entry", "label": "Stock Movements"}
		scoped = frappe._dict(definition, name="scoped", type="Link", child=0, label="My warehouse",
			filters='{"company":"Company A"}')
		original = deepcopy(scoped)
		with (
			patch.object(other_forms_sidebar, "_get_items", return_value=[scoped]),
			patch.object(other_forms_sidebar, "_delete_sidebar_item") as remove,
			patch.object(other_forms_sidebar, "_create_item", return_value=frappe._dict(name="standard")) as create,
			patch.object(frappe.db, "exists", return_value=True),
			patch.object(frappe.db, "set_value"),
		):
			other_forms_sidebar._sync_sidebar("Stock", [definition], [])
		remove.assert_not_called()
		create.assert_called_once_with("Stock", {**definition, "type": "Link", "child": 0})
		self.assertEqual(scoped, original)

	def test_stock_boot_promotes_standard_links_without_relabelling_custom_scopes(self):
		for field, value in (
			("filters", '{"warehouse":"Stores - testD"}'),
			("route_options", {"company": "Company A"}),
			("tab", "Report"),
			("navigate_to_tab", "Report"),
		):
			for (link_type, target), label in stock_sidebar.STANDARD_INVENTORY_LABELS.items():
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
					self.assertEqual(standard["label"], frappe._(label))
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
