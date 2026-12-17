"""Regression tests for assigning the outward delivery number."""

import unittest
from unittest.mock import patch

import frappe

from client_akivision.utils import delivery_note_number as numbering


DAY = "2098-11-07"
PREFIX = "AKI20981107"
SERIES = "AKI-DELIVERY-ISSUED-20981107"


class TestDeliveryNoteNumber(unittest.TestCase):
	def setUp(self):
		frappe.db.savepoint("aki_delivery_number_case")
		self.addCleanup(frappe.clear_messages)
		self.addCleanup(frappe.db.rollback, save_point="aki_delivery_number_case")
		self.company = "Delivery Number QA " + frappe.generate_hash(length=7)

	def note(self, *, day=DAY, number=None, name=None, is_return=0, docstatus=1):
		return frappe.get_doc({
			"doctype": "Delivery Note",
			"name": name or "AKI-DN-QA-" + frappe.generate_hash(length=12),
			"company": self.company,
			"posting_date": day,
			"is_return": is_return,
			"docstatus": docstatus,
			numbering.NUMBER_FIELD: number,
		})

	def test_number_continues_the_days_original_numbers_and_starts_fresh_the_next_day(self):
		self.note(number=PREFIX + "009").db_insert()
		self.note(name=PREFIX + "010").db_insert()
		self.note(number=PREFIX + "1000").db_insert()

		today, same_day, tomorrow = self.note(), self.note(), self.note(day="2098-11-08")
		for doc in (today, same_day, tomorrow):
			numbering.assign_delivery_number(doc)
		self.assertEqual(today.get(numbering.NUMBER_FIELD), PREFIX + "011")
		self.assertEqual(same_day.get(numbering.NUMBER_FIELD), PREFIX + "012")
		self.assertEqual(tomorrow.get(numbering.NUMBER_FIELD), "AKI20981108001")
		self.assertTrue(today.name.startswith("AKI-DN-QA-"))

	def test_original_numbers_are_preserved_and_a_duplicate_is_rejected(self):
		original = self.note(number=PREFIX + "016")
		numbering.assign_delivery_number(original)
		self.assertEqual(original.get(numbering.NUMBER_FIELD), PREFIX + "016")
		original.db_insert()

		with self.assertRaises(frappe.ValidationError):
			numbering.assign_delivery_number(self.note(number=PREFIX + "016"))

		following = self.note()
		numbering.assign_delivery_number(following)
		self.assertEqual(following.get(numbering.NUMBER_FIELD), PREFIX + "017")

	def test_canceled_original_and_rolled_back_submission_do_not_duplicate_new_numbers(self):
		canceled = self.note(number=PREFIX + "005")
		canceled.docstatus = 2
		canceled.db_insert()
		frappe.db.savepoint("aki_delivery_number_retry")
		first = self.note()
		numbering.assign_delivery_number(first)
		self.assertEqual(first.get(numbering.NUMBER_FIELD), PREFIX + "006")
		frappe.db.rollback(save_point="aki_delivery_number_retry")

		other = self.note()
		numbering.assign_delivery_number(other)
		other.db_insert()
		numbering.assign_delivery_number(first)
		self.assertEqual(other.get(numbering.NUMBER_FIELD), PREFIX + "006")
		self.assertEqual(first.get(numbering.NUMBER_FIELD), PREFIX + "007")

	def test_old_counter_and_draft_numbers_do_not_consume_issued_numbers(self):
		legacy_series = "AKI-DELIVERY-20981107"
		frappe.db.sql("INSERT INTO `tabSeries` (name, current) VALUES (%s, 999)", legacy_series)
		draft = self.note(number=PREFIX + "999", docstatus=0)
		draft.db_insert()
		numbering.assign_delivery_number(draft)
		self.assertFalse(frappe.db.exists("Series", SERIES))

		first = self.note()
		numbering.assign_delivery_number(first)
		self.assertEqual(first.get(numbering.NUMBER_FIELD), PREFIX + "001")
		frappe.db.delete("Delivery Note", {"name": draft.name})

		another = self.note()
		numbering.assign_delivery_number(another)
		self.assertEqual(another.get(numbering.NUMBER_FIELD), PREFIX + "002")
		self.assertEqual(frappe.db.get_value("Series", legacy_series, "current", order_by=None), 999)

	def test_returns_keep_their_own_number_for_printing(self):
		returned = self.note(is_return=1, number=PREFIX + "008")
		numbering.assign_delivery_number(returned)
		self.assertFalse(frappe.db.exists("Series", SERIES))
		numbering.before_print(returned)
		self.assertEqual(returned.sub_heading, returned.name)

	def test_importing_and_submitting_preserve_originals_and_fill_missing_numbers(self):
		historical = self.note(number="LEGACY-008")
		imported = self.note()
		with patch.dict(frappe.flags, in_import=True):
			numbering.assign_delivery_number(historical)
			numbering.assign_delivery_number(imported)
		self.assertEqual(historical.get(numbering.NUMBER_FIELD), "LEGACY-008")
		self.assertEqual(imported.get(numbering.NUMBER_FIELD), PREFIX + "001")

	def test_print_uses_the_business_number_and_syncs_only_the_number_in_existing_headings(self):
		note = self.note(number="A&B")
		numbering.before_print(note)
		self.assertEqual(str(note.sub_heading), "A&amp;B")

		link = '<a href="/desk/delivery-note/{{ doc.name }}">Open</a>'
		stored = {name: markup + link for name, markup in numbering.PRINT_NUMBER_MARKUP.items()}
		with (
			patch.object(frappe.db, "get_value", side_effect=lambda _doctype, filters, _field: stored[filters["name"]]),
			patch.object(frappe.db, "set_value", side_effect=lambda _doctype, name, _field, value: stored.update({name: value})),
		):
			numbering.sync_print_formats()
			numbering.sync_print_formats()
		for html in stored.values():
			self.assertEqual(html.count(numbering.PRINT_NUMBER), 1)
			self.assertIn(link, html)

	def test_sequence_cannot_grow_past_three_digits(self):
		self.note(number=PREFIX + "999").db_insert()
		with self.assertRaises(frappe.ValidationError):
			numbering.assign_delivery_number(self.note())
