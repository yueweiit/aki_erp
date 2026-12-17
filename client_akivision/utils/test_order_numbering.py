import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from secrets import randbelow
from threading import Event
from unittest.mock import patch

import frappe
from frappe.model.naming import NamingSeries, set_new_name

from client_akivision.utils import order_numbering


class TestOrderNumbering(unittest.TestCase):
	def setUp(self):
		frappe.db.savepoint("aki_order_numbering_test")
		self.addCleanup(self.restore_settings)

	def restore_settings(self):
		frappe.db.rollback(save_point="aki_order_numbering_test")
		for doctype in (*order_numbering.ORDER_TEMPLATES, "Global Defaults"):
			frappe.clear_cache(doctype=doctype)

	def order(self, doctype, **fields):
		return frappe.get_doc({"doctype": doctype, "transaction_date": "2026-12-31", **fields})

	def test_sync_sets_defaults_and_preserves_previous_templates(self):
		previous = {
			doctype: set(frappe.get_meta(doctype).get_naming_series_options()) - {""}
			for doctype in order_numbering.ORDER_TEMPLATES
		}
		for _ in range(2):
			order_numbering.sync_order_naming_series()
			for doctype, template in order_numbering.ORDER_TEMPLATES.items():
				meta = frappe.get_meta(doctype, cached=False)
				options = meta.get_naming_series_options()
				self.assertEqual(options[0], template)
				self.assertEqual(options.count(template), 1)
				self.assertTrue(previous[doctype].issubset(options))
				self.assertEqual(meta.get_field("naming_series").default, template)

	def test_native_naming_uses_the_site_year_for_each_series(self):
		order_numbering.sync_order_naming_series()
		frappe.db.set_single_value("Global Defaults", "use_posting_datetime_for_naming_documents", 1)
		frappe.clear_document_cache("Global Defaults")

		sale = self.order("Sales Order", naming_series="SAL-ORD-.YYYY.-")
		next_sale = self.order("Sales Order")
		buy = self.order("Purchase Order", naming_series="PUR-ORD-.YYYY.-")
		with patch("erpnext.accounts.utils.now_datetime", return_value=datetime(2096, 1, 1)):
			for doc in (sale, next_sale, buy):
				set_new_name(doc)
		self.assertEqual((sale.name, next_sale.name, buy.name), ("AKISO2096000001", "AKISO2096000002", "AKIPO2096000001"))
		self.assertEqual(sale.naming_series, "AKISO.YYYY.######")
		self.assertEqual(buy.naming_series, "AKIPO.YYYY.######")

		with patch("erpnext.accounts.utils.now_datetime", return_value=datetime(2097, 1, 1)):
			first_sale_of_next_year = self.order("Sales Order")
			set_new_name(first_sale_of_next_year)
		self.assertEqual(first_sale_of_next_year.name, "AKISO2097000001")

	def test_manual_selection_survives_sync_and_the_aki_option_still_uses_the_site_year(self):
		order_numbering.sync_order_naming_series()
		settings = frappe.get_single("Document Naming Settings")
		settings.user_must_always_select = 1
		settings.set_series_options_in_meta("Sales Order", "AKISO.YYYY.######\nSAL-ORD-.YYYY.-")
		order_numbering.sync_order_naming_series()

		meta = frappe.get_meta("Sales Order", cached=False)
		self.assertEqual(meta.get_field("naming_series").default, "")
		self.assertEqual(meta.get_naming_series_options()[0], "")
		frappe.db.set_single_value("Global Defaults", "use_posting_datetime_for_naming_documents", 1)
		frappe.clear_document_cache("Global Defaults")
		with patch("erpnext.accounts.utils.now_datetime", return_value=datetime(2094, 1, 1)):
			aki = self.order("Sales Order", naming_series="AKISO.YYYY.######")
			legacy = self.order("Sales Order", naming_series="SAL-ORD-.YYYY.-")
			set_new_name(aki)
			set_new_name(legacy)
		self.assertEqual(aki.name, "AKISO2094000001")
		self.assertTrue(legacy.name.startswith("SAL-ORD-2026-"))

	def test_legacy_amendment_keeps_its_original_number_family(self):
		order_numbering.sync_order_naming_series()
		amendment = self.order("Sales Order", amended_from="SAL-ORD-2026-90835", naming_series="SAL-ORD-.YYYY.-")
		set_new_name(amendment)
		self.assertEqual(amendment.name, "SAL-ORD-2026-90835-1")

	def test_existing_and_explicitly_imported_numbers_advance_the_series(self):
		order_numbering.sync_order_naming_series()
		self.order("Purchase Order", name="AKIPO2098000020").db_insert()

		with patch("erpnext.accounts.utils.now_datetime", return_value=datetime(2098, 1, 1)):
			order = self.order("Purchase Order")
			set_new_name(order)
			self.assertEqual(order.name, "AKIPO2098000021")

			explicit_import = self.order("Purchase Order", name="AKIPO2098000030")
			with patch.dict(frappe.flags, in_import=True):
				set_new_name(explicit_import)
			explicit_import.flags.in_insert = True
			order_numbering.observe_explicit_order_name(explicit_import)
			self.assertEqual(explicit_import.name, "AKIPO2098000030")

			next_order = self.order("Purchase Order")
			set_new_name(next_order)
		self.assertEqual(next_order.name, "AKIPO2098000031")

	def test_positive_counter_below_an_issued_order_is_repaired(self):
		order_numbering.sync_order_naming_series()
		self.order("Purchase Order", name="AKIPO2095000008").db_insert()
		self.order("Purchase Order", name="AKIPO2095000008-1").db_insert()
		with patch("erpnext.accounts.utils.now_datetime", return_value=datetime(2095, 1, 1)):
			NamingSeries("AKIPO.YYYY.######").update_counter(2)
			order = self.order("Purchase Order")
			set_new_name(order)
		self.assertEqual(order.name, "AKIPO2095000009")
		self.assertEqual(frappe.db.get_value("Series", "AKIPO2095", "current", order_by=None), 9)

	def test_cross_year_deletion_uses_the_issued_prefix_and_preserves_the_original_template(self):
		order_numbering.sync_order_naming_series()
		frappe.db.set_single_value("Global Defaults", "use_posting_datetime_for_naming_documents", 1)
		frappe.clear_document_cache("Global Defaults")
		order_numbering._advance_series("AKISO2092", 0)

		with patch("erpnext.accounts.utils.now_datetime", return_value=datetime(2093, 1, 1)):
			order = self.order("Sales Order", transaction_date="2092-12-31")
			set_new_name(order)
			order.db_insert()
		self.assertEqual(order.name, "AKISO2093000001")
		with patch("frappe.enqueue"):
			frappe.delete_doc("Sales Order", order.name)

		self.assertEqual(frappe.db.get_value("Series", "AKISO2092", "current", order_by=None), 0)
		self.assertEqual(frappe.db.get_value("Series", "AKISO2093", "current", order_by=None), 0)
		deleted = frappe.db.get_value("Deleted Document", {"deleted_doctype": "Sales Order", "deleted_name": order.name}, "data")
		self.assertEqual(json.loads(deleted)["naming_series"], "AKISO.YYYY.######")

	def test_sequence_exhaustion_stops_before_a_seventh_digit(self):
		order_numbering.sync_order_naming_series()
		order_numbering._advance_series("AKISO2099", 999998)
		with patch("erpnext.accounts.utils.now_datetime", return_value=datetime(2099, 1, 1)):
			last = self.order("Sales Order")
			set_new_name(last)
			self.assertEqual(last.name, "AKISO2099999999")
			with self.assertRaises(frappe.ValidationError):
				set_new_name(self.order("Sales Order"))
		self.assertEqual(frappe.db.sql("SELECT current FROM `tabSeries` WHERE name = %s", "AKISO2099")[0][0], 999999)


class TestConcurrentOrderNumbering(unittest.TestCase):
	def test_competing_saves_reuse_current_counter_after_establishing_a_snapshot(self):
		site, sites_path = frappe.local.site, frappe.local.sites_path
		year = 6000 + randbelow(1000)

		def count_from_connection(doctype, prefix, seeded):
			snapshot_ready = Event()
			first_committed = Event()

			def connect():
				frappe.init(site=site, sites_path=sites_path, force=True)
				frappe.connect()

			def first_save():
				connect()
				try:
					self.assertTrue(snapshot_ready.wait(10))
					number = order_numbering._next_number(doctype, prefix, 6)
					frappe.db.commit()
					return number
				finally:
					first_committed.set()
					frappe.destroy()

			def competing_save():
				connect()
				try:
					frappe.db.sql("SELECT name FROM `tabCompany` LIMIT 1")
					snapshot_ready.set()
					self.assertTrue(first_committed.wait(10))
					return order_numbering._next_number(doctype, prefix, 6)
				finally:
					frappe.db.rollback()
					frappe.destroy()

			def manage_fixture(*, remove=False):
				connect()
				try:
					if remove:
						frappe.db.sql("DELETE FROM `tabSeries` WHERE name = %s", prefix)
					else:
						frappe.db.sql("INSERT INTO `tabSeries` (name, current) VALUES (%s, %s)", (prefix, seeded))
					frappe.db.commit()
				finally:
					frappe.destroy()

			self.assertFalse(frappe.db.exists("Series", prefix))
			with ThreadPoolExecutor(max_workers=2) as pool:
				if seeded:
					pool.submit(manage_fixture).result(timeout=10)
				try:
					first = pool.submit(first_save)
					second = pool.submit(competing_save)
					return first.result(timeout=15), second.result(timeout=15)
				finally:
					pool.submit(manage_fixture, remove=True).result(timeout=15)

		self.assertEqual(count_from_connection("Sales Order", f"AKISO{year}", 0), ("000001", "000002"))
		self.assertEqual(count_from_connection("Purchase Order", f"AKIPO{year}", 10), ("000011", "000012"))
