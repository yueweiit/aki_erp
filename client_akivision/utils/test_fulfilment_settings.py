"""Integration tests for the Desk settings against the native Company flow."""

import json
import unittest
from unittest.mock import patch

import frappe

from client_akivision.utils import automatic_delivery, supply_setup
from client_akivision.utils import test_rollout_workflow as rollout
from client_akivision.utils.fulfilment_settings import get_settings, save_settings


class TestFulfilmentSettings(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		rollout.TestNativeRollout.setUpClass()
		cls.company = rollout.TestNativeRollout.company.name
		cls.fixture = rollout.TestNativeRollout()

	@classmethod
	def tearDownClass(cls):
		rollout.TestNativeRollout.tearDownClass()

	def setUp(self):
		self.fixture.setUp()

	def tearDown(self):
		self.fixture.tearDown()

	def make_user(self, *roles):
		return frappe.get_doc({
			"doctype": "User",
			"email": f"fulfilment-settings-{frappe.generate_hash(length=10)}@example.test",
			"first_name": "Fulfilment Settings QA",
			"send_welcome_email": 0,
			"roles": [{"role": role} for role in roles],
		}).insert().name

	def test_company_save_returns_checks_and_rejects_stale_or_unrelated_updates(self):
		key = "custom_aki_auto_delivery"
		original = get_settings(self.company)
		self.assertEqual(original["fields"][key]["value"], 1)
		self.assertTrue(all(value for _, value in original["checks"][1]["items"]))
		saved = save_settings(self.company, original["modified"], json.dumps({key: 0}))

		self.assertEqual(saved["fields"][key]["value"], 0)
		self.assertEqual(frappe.db.get_value("Company", self.company, key), 0)
		self.assertEqual(save_settings(self.company, saved["modified"], {key: 0})["modified"], saved["modified"])
		with self.assertRaises(frappe.TimestampMismatchError):
			save_settings(self.company, original["modified"], {key: 1})
		with self.assertRaises(frappe.PermissionError):
			save_settings(self.company, saved["modified"], {"company_name": "Other name"})
		with self.assertRaises(frappe.ValidationError):
			save_settings(self.company, saved["modified"], "[]")

	def test_native_company_validation_and_warehouse_scope(self):
		original = get_settings(self.company)
		with self.assertRaises(frappe.ValidationError):
			save_settings(self.company, original["modified"], {"custom_aki_quality_hold": 0})
		self.assertEqual(frappe.db.get_value("Company", self.company, "custom_aki_quality_hold"), 1)

		with self.assertRaises(frappe.ValidationError):
			save_settings(self.company, original["modified"], {
				"custom_aki_quarantine_warehouse": self.fixture.warehouses["Available"],
			})
		self.assertEqual(
			frappe.db.get_value("Company", self.company, "custom_aki_quarantine_warehouse"),
			self.fixture.warehouses["Quarantine"],
		)

	def test_service_user_must_be_able_to_read_sales_orders(self):
		key = "custom_aki_fulfilment_user"
		service_user = self.make_user("Delivery User", "Purchase User", "Manufacturing User")
		self.assertFalse(frappe.has_permission("Sales Order", "read", user=service_user))
		for doctype, permission in automatic_delivery.SERVICE_PERMISSIONS:
			if doctype != "Sales Order":
				self.assertTrue(frappe.has_permission(doctype, permission, user=service_user))

		settings = get_settings(self.company)
		with self.assertRaises(frappe.PermissionError):
			save_settings(self.company, settings["modified"], {key: service_user})
		self.assertEqual(frappe.db.get_value("Company", self.company, key), settings["fields"][key]["value"])

		# Configuration saved before the read-permission check was introduced.
		frappe.db.set_value("Company", self.company, key, service_user)
		checks = dict(get_settings(self.company)["checks"][0]["items"])
		self.assertFalse(checks[frappe._("Service user has automatic delivery permissions")])

	def test_incomplete_supply_schema_hides_switch_and_rejects_activation(self):
		key = supply_setup.PLAN_SUPPLY_FIELD
		self.assertIn(key, get_settings(self.company)["fields"])

		sales_order_meta = frappe.get_meta("Sales Order")
		has_field = sales_order_meta.has_field
		with patch.object(sales_order_meta, "has_field", side_effect=lambda name: name != key and has_field(name)):
			settings = get_settings(self.company)
			self.assertIn(key, settings["missing_fields"])
			self.assertNotIn(key, settings["fields"])
			with self.assertRaises(frappe.PermissionError):
				save_settings(self.company, settings["modified"], {key: 1})

			company = frappe.get_doc("Company", self.company)
			company.update({key: 1, "custom_enable_layered_manufacturing": 1})
			with self.assertRaises(frappe.ValidationError) as error:
				company.save()
			self.assertEqual(str(error.exception), frappe._("Sales supply planning is awaiting site synchronization."))
			self.assertFalse(frappe.db.get_value("Company", self.company, key))

		has_column = frappe.db.has_column
		with patch.object(
			frappe.db,
			"has_column",
			side_effect=lambda doctype, name: (
				(doctype, name) != ("Sales Order", key) and has_column(doctype, name)
			),
		):
			self.assertIn(key, get_settings(self.company)["missing_fields"])

	def test_role_and_company_permissions_apply_to_reads_and_writes(self):
		original = get_settings(self.company)
		other = frappe.db.get_value("Company", {"name": ["!=", self.company]}, "name")
		if not other:
			other = rollout.setup_company()[0].name
		manager = self.make_user("System Manager")
		sales_user = self.make_user("Sales User")
		frappe.get_doc({
			"doctype": "User Permission",
			"user": manager,
			"allow": "Company",
			"for_value": self.company,
			"apply_to_all_doctypes": 1,
		}).insert()

		frappe.set_user(sales_user)
		with self.assertRaises(frappe.PermissionError):
			get_settings(self.company)
		with self.assertRaises(frappe.PermissionError):
			save_settings(self.company, original["modified"], {"custom_aki_auto_delivery": 0})

		frappe.set_user(manager)
		self.assertEqual(get_settings()["company"], self.company)
		with self.assertRaises(frappe.PermissionError):
			get_settings(other)
		with self.assertRaises(frappe.PermissionError):
			save_settings(other, original["modified"], {"custom_aki_auto_delivery": 0})
