import unittest
from unittest.mock import patch

import frappe
from client_akivision.utils.sample_loan_settings import prepare, routing


class Record(frappe._dict):
	def set(self, key, value):
		self[key] = value


class TestSampleLoanSettings(unittest.TestCase):
	def test_supplier_loan_out(self):
		row = Record(party_type="Supplier", supplier="SUP-1", customer="OLD")
		doc = frappe._dict(doctype="Sample Loan Out")
		doc.items = [row]
		prepare(doc)
		self.assertIsNone(row.customer)
		self.assertEqual(row.supplier, "SUP-1")

	def test_customer_loan_in_default_warehouse(self):
		doc = Record(doctype="Sample Loan In", party_type="Customer", customer="C-1", supplier="OLD")
		doc.company = "Sample Test"
		doc.items = [Record(loan_warehouse=None, idx=1)]
		with patch("client_akivision.utils.sample_loan_settings.storage_warehouses", return_value=["Sample"]), patch(
			"client_akivision.utils.sample_loan_settings.require_warehouse", side_effect=lambda company, wh: wh
		):
			prepare(doc)
			routing(doc)
			self.assertEqual(doc["items"][0].loan_warehouse, "Sample")
			doc["items"][0].loan_warehouse = "Ordinary"
			with self.assertRaises(frappe.ValidationError):
				routing(doc)
		self.assertIsNone(doc.supplier)
