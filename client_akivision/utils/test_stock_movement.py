import unittest
from unittest.mock import patch

import frappe

from client_akivision.utils import stock_movement as movement
from client_akivision.utils.stock_entry_types import STOCK_ENTRY_REASON_MAP, STOCK_ENTRY_TYPE_PURPOSES, apply_stock_entry_reason


class TestStockMovement(unittest.TestCase):
	def test_manual_entries_and_generated_types_share_business_reasons(self):
		for reason, rule in STOCK_ENTRY_REASON_MAP.items():
			with self.subTest(reason=reason):
				entry_type = rule["stock_entry_type"]
				doc = frappe._dict(stock_entry_type=entry_type, purpose=STOCK_ENTRY_TYPE_PURPOSES[entry_type])
				expected = (movement.MANUAL_DIRECTIONS[rule["direction"]], rule["list_reason"])
				self.assertEqual(movement.classify(doc, ()), expected)
				doc.update({"custom_stock_direction": rule["direction"], "custom_stock_reason": reason, "purpose": "Material Transfer"})
				self.assertEqual(movement.classify(doc, ()), expected)

	def test_quality_dispositions_require_a_linked_transfer_and_detail_markers(self):
		doc = frappe._dict(purpose="Material Transfer")
		self.assertEqual(movement.classify(doc, ["Accepted"]), ("Warehouse Transfer", "Material Transfer"))
		doc.custom_quality_inspection = "QI-TEST"
		for kinds, reason in (
			([], "Material Transfer"), (["Accepted", "Accepted"], "Accepted Quality Release"),
			(["Rejected"], "Rejected Quality Transfer"), (["Rejected", "Accepted"], "Mixed Quality Disposition"),
		):
			with self.subTest(kinds=kinds):
				self.assertEqual(movement.classify(doc, kinds), ("Warehouse Transfer", reason))
		doc.purpose = "Manufacture"
		self.assertEqual(movement.classify(doc, ["Accepted"]), ("Stock Inbound", "Production Receipt"))

	def test_return_flag_preserves_manual_work_order_validation(self):
		doc = frappe.new_doc("Stock Entry")
		doc.update({"purpose": "Material Transfer for Manufacture", "is_return": 1,
			"custom_stock_direction": "出库", "custom_stock_reason": "生产领料"})
		with self.assertRaises(frappe.ValidationError):
			apply_stock_entry_reason(doc)

	def test_return_receipt_sample_and_unknown_purposes(self):
		for fields, expected in (
			({"stock_entry_type": "组装领料", "purpose": "Material Transfer for Manufacture", "is_return": 1},
			 ("Stock Inbound", "Production Material Return")),
			({"is_return": 1, "purpose": "Material Transfer for Manufacture", "stock_entry_type": "组装领料",
				"custom_stock_direction": "出库", "custom_stock_reason": "生产领料"},
			 ("Stock Inbound", "Production Material Return")),
			({"is_return": 1, "work_order": "WO", "purpose": "Material Receipt", "stock_entry_type": "组装退料"},
			 ("Stock Inbound", "Production Material Return")),
			({"is_return": 1, "stock_entry_type": "组装领料"}, ("Stock Inbound", "Production Material Return")),
			({"is_return": 1, "purpose": "Material Transfer"}, ("Warehouse Transfer", "Material Transfer")),
			({"purpose": "Material Receipt"}, ("Stock Inbound", "Material Receipt")),
			({"stock_entry_type": "Sample Loan Out", "purpose": "Material Transfer"}, ("Warehouse Transfer", "Sample Loan Out")),
			({"stock_entry_type": "Custom purpose"}, ("Unclassified", "Unclassified")),
		):
			with self.subTest(fields=fields):
				self.assertEqual(movement.classify(fields, ()), expected)

	def test_native_list_uses_selectable_codes_and_historical_fields_remain_available(self):
		meta = frappe.get_meta("Stock Entry")
		direction = meta.get_field(movement.DIRECTION)
		reason = meta.get_field(movement.REASON)
		for df in (direction, reason):
			self.assertTrue(df.in_list_view and df.in_standard_filter and df.read_only)
		for name in ("custom_stock_direction", "custom_stock_reason", "custom_excel_receipt_type",
			"custom_excel_delivery_note", "custom_excel_outbound_no", "custom_excel_issue_category"):
			df = meta.get_field(name)
			self.assertFalse(df.in_list_view or df.in_standard_filter or df.hidden)
		classifications = set(movement.BY_PURPOSE.values())
		for entry_type, purpose in STOCK_ENTRY_TYPE_PURPOSES.items():
			classifications.add(movement.classify({"stock_entry_type": entry_type, "purpose": purpose}, ()))
		classifications.update(("Warehouse Transfer", reason) for reason in movement.RELEASE_REASONS.values())
		classifications.add(("Unclassified", "Unclassified"))
		self.assertEqual(set(direction.options.splitlines()) - {""}, {d for d, _ in classifications})
		self.assertEqual(set(reason.options.splitlines()) - {""}, {r for _, r in classifications})

	def test_backfill_batches_preserve_source_rows_and_modification_dates(self):
		frappe.db.savepoint("aki_movement_backfill")
		self.addCleanup(frappe.db.rollback, save_point="aki_movement_backfill")
		names = []
		for status in (0, 1, 2):
			doc = frappe.new_doc("Stock Entry")
			doc.name = f"TEST-MOVEMENT-{frappe.generate_hash(length=10)}"
			doc.update({"docstatus": status, "purpose": "Material Transfer", "stock_entry_type": "Material Transfer",
				"custom_quality_inspection": "TEST-QI", "custom_excel_outbound_no": "OLD-1"})
			# A pre-upgrade document has no classification and must not be resaved to obtain one.
			doc.db_insert()
			row = doc.append("items", {"custom_aki_release_kind": "Accepted"})
			row.db_insert()
			names.append(doc.name)
		filters = {"name": ["in", names]}
		fields = ["name", "docstatus", "modified", "modified_by", "custom_stock_direction", "custom_excel_outbound_no"]
		before = frappe.get_all("Stock Entry", filters=filters, fields=fields, order_by="name")
		with patch.object(movement, "BACKFILL_BATCH_SIZE", 1):
			self.assertGreaterEqual(movement.backfill(), len(names))
			self.assertEqual(movement.backfill(), 0)
		self.assertEqual(before, frappe.get_all("Stock Entry", filters=filters, fields=fields, order_by="name"))
		self.assertEqual(frappe.db.count("Stock Entry", {
			**filters, movement.DIRECTION: "Warehouse Transfer", movement.REASON: "Accepted Quality Release",
		}), len(names))
		self.assertFalse(frappe.db.exists("Stock Ledger Entry", {"voucher_type": "Stock Entry", "voucher_no": ["in", names]}))

	def test_backfill_corrects_an_already_classified_work_order_return_once(self):
		frappe.db.savepoint("aki_return_classification")
		self.addCleanup(frappe.db.rollback, save_point="aki_return_classification")
		doc = frappe.new_doc("Stock Entry")
		doc.name = f"TEST-RETURN-{frappe.generate_hash(length=8)}"
		doc.update({"docstatus": 1, "is_return": 1, "purpose": "Material Transfer for Manufacture",
			"custom_stock_direction": "出库", "custom_stock_reason": "生产领料",
			movement.DIRECTION: "Stock Outbound", movement.REASON: "Material Transfer for Manufacture"})
		doc.db_insert()
		self.assertGreaterEqual(movement.backfill(), 1)
		self.assertEqual(movement.backfill(), 0)
		doc.reload()
		self.assertEqual((doc.get(movement.DIRECTION), doc.get(movement.REASON)),
			("Stock Inbound", "Production Material Return"))
		self.assertEqual((doc.custom_stock_direction, doc.custom_stock_reason), ("出库", "生产领料"))
