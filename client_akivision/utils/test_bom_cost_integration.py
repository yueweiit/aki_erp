"""Database regressions for cost permissions and native BOM/Routing calculation.

Run on an isolated test site with the app's cost permission schema installed.
All records are synthetic and rolled back by IntegrationTestCase.
"""

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from client_akivision.utils.bom_cost_permissions import ROLE


class TestBOMCostIntegration(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, "Administrator")
		self.prefix = "QA-COST-" + frappe.generate_hash(length=8)
		self.company = frappe.db.get_single_value("Global Defaults", "default_company")
		self.currency = frappe.get_cached_value("Company", self.company, "default_currency")
		self.user = self.prefix.lower() + "@example.test"
		frappe.get_doc({"doctype": "User", "email": self.user, "first_name": self.prefix,
			"send_welcome_email": 0, "roles": [{"role": "Manufacturing User"}]}).insert()
		self.parts = []
		group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		for suffix, stock, price in (("FG", 1, 0), ("A", 0, 10), ("B", 0, 20)):
			item = frappe.get_doc({"doctype": "Item", "item_code": self.prefix + suffix,
				"item_name": self.prefix + suffix, "item_group": group, "stock_uom": "Nos",
				"is_stock_item": stock, "valuation_rate": price, "last_purchase_rate": price,
				"include_item_in_manufacturing": stock}).insert()
			self.parts.append(item.name)
		component = frappe.get_doc({"doctype": "Workstation Operating Component",
			"component_name": self.prefix}).insert()
		self.stations = []
		for price in (120, 240, 0):
			station = frappe.get_doc({"doctype": "Workstation", "workstation_name": self.prefix + str(price),
				"production_capacity": 1, "workstation_costs": [
					{"operating_component": component.name, "operating_cost": price}] if price else []}).insert()
			self.stations.append(station.name)
		operation = frappe.get_doc({"doctype": "Operation", "name": self.prefix}).insert()
		self.doc = frappe.get_doc({"doctype": "BOM", "company": self.company, "item": self.parts[0],
			"currency": self.currency, "quantity": 1, "conversion_rate": 1,
			"rm_cost_as_per": "Last Purchase Rate", "with_operations": 1,
			"items": [{"item_code": self.parts[1], "qty": 2, "uom": "Nos", "conversion_factor": 1}],
			"operations": [{"operation": operation.name, "workstation": self.stations[0],
				"time_in_mins": 60, "batch_size": 2, "set_cost_based_on_bom_qty": 1}]}).insert()

	def test_float_costs_follow_parent_bom_read_permission(self):
		self.assertEqual(self.doc.operations[0].cost_per_unit, 60)
		for can_view in (False, True):
			if can_view:
				frappe.get_doc("User", self.user).add_roles(ROLE)
			frappe.set_user(self.user)
			doc = frappe.get_doc("BOM", self.doc.name)
			doc.apply_fieldlevel_read_permissions()
			for field in ("cost_per_unit", "base_cost_per_unit"):
				self.assertEqual(doc.operations[0].get(field), 60 if can_view else None)
			frappe.set_user("Administrator")

	def test_changing_non_stock_item_uses_new_server_price(self):
		frappe.set_user(self.user)
		self.doc.items[0].item_code = self.parts[2]
		self.doc.items[0].rate = 99999
		self.doc.save().reload()
		self.assertEqual(self.doc.items[0].rate, 20)
		self.assertEqual(self.doc.items[0].amount, 40)

	def test_changing_uom_uses_new_conversion_factor(self):
		item = frappe.get_doc("Item", self.parts[1])
		uom = frappe.get_doc({"doctype": "UOM", "uom_name": self.prefix + " Box"}).insert()
		item.append("uoms", {"uom": uom.name, "conversion_factor": 3})
		item.save()
		frappe.set_user(self.user)
		self.doc.items[0].uom = uom.name
		self.doc.items[0].conversion_factor = 3
		self.doc.items[0].rate = 99999
		self.doc.save().reload()
		self.assertEqual(self.doc.items[0].rate, 30)
		self.assertEqual(self.doc.items[0].amount, 60)

	def test_changing_workstation_recalculates_all_operation_costs(self):
		frappe.set_user(self.user)
		self.doc.operations[0].workstation = self.stations[1]
		self.doc.operations[0].hour_rate = 99999
		self.doc.operations[0].cost_per_unit = 99999
		self.doc.save().reload()
		row = self.doc.operations[0]
		self.assertEqual((row.hour_rate, row.operating_cost, row.cost_per_unit, row.base_cost_per_unit),
			(240, 240, 120, 120))

	def test_zero_rate_workstation_does_not_keep_previous_costs(self):
		frappe.set_user(self.user)
		self.doc.operations[0].workstation = self.stations[2]
		self.doc.save().reload()
		row = self.doc.operations[0]
		for field in ("hour_rate", "base_hour_rate", "operating_cost", "base_operating_cost",
			"cost_per_unit", "base_cost_per_unit"):
			self.assertEqual(row.get(field), 0, field)

	def test_unchanged_basis_preserves_trusted_manual_rates(self):
		self.doc.items[0].rate = 17
		self.doc.operations[0].hour_rate = 125
		self.doc.save()
		frappe.set_user(self.user)
		self.doc.items[0].rate = 99999
		self.doc.items[0].qty = 3
		self.doc.operations[0].hour_rate = 99999
		self.doc.operations[0].time_in_mins = 120
		self.doc.save().reload()
		self.assertEqual((self.doc.items[0].rate, self.doc.items[0].amount), (17, 51))
		self.assertEqual((self.doc.operations[0].hour_rate, self.doc.operations[0].operating_cost), (125, 250))

	def test_controller_update_cost_reprices_non_stock_item(self):
		frappe.set_user(self.user)
		self.doc.items[0].item_code = self.parts[2]
		self.doc.items[0].rate = 99999
		self.doc.operations[0].workstation = self.stations[1]
		with patch.object(frappe.local, "request", SimpleNamespace(), create=True):
			self.doc.run_method("update_cost", update_parent=False, save=False)
		self.assertEqual((self.doc.items[0].rate, self.doc.items[0].amount), (20, 40))
		self.assertEqual(self.doc.operations[0].hour_rate, 240)

	def test_routing_keeps_existing_cost_read_and_write_access(self):
		routing = frappe.get_doc({"doctype": "Routing", "routing_name": self.prefix,
			"operations": [self.doc.operations[0].as_dict()]}).insert()
		frappe.set_user(self.user)
		routing = frappe.get_doc("Routing", routing.name)
		routing.check_permission("write")
		routing.apply_fieldlevel_read_permissions()
		self.assertEqual(routing.operations[0].hour_rate, 120)
		routing.operations[0].hour_rate = 135
		routing.save().reload()
		self.assertEqual(routing.operations[0].hour_rate, 135)
		self.assertEqual(routing.operations[0].operating_cost, 135)
