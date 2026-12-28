"""Exercise the purchase draft handoffs against native stock documents."""

import unittest
from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from client_akivision.utils import purchase_receiving_automation as receiving
from client_akivision.utils import access_policy, fulfilment_tasks
from client_akivision.utils import quality_release as quality
from client_akivision.utils import test_rollout_workflow as rollout
from client_akivision.utils.auto_draft_read import get_unread_auto_draft_names, mark_auto_draft_read
from client_akivision.utils.auto_draft_origin import make_purchase_receipt
from client_akivision.utils.auto_draft_rules import DRAFT_REVISION
from client_akivision.utils.fulfilment_settings import get_settings, save_settings
from client_akivision.utils.purchase_quality_flow import create_receiving_notice


class TestPurchaseReceivingAutomation(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		rollout.TestNativeRollout.setUpClass()
		cls.fixture = rollout.TestNativeRollout()
		cls.company = cls.fixture.company.name
		cls.available = cls.fixture.warehouses["Available"]
		cls.quarantine = cls.fixture.warehouses["Quarantine"]

	@classmethod
	def tearDownClass(cls):
		rollout.TestNativeRollout.tearDownClass()

	def setUp(self):
		self.fixture.setUp()
		frappe.db.set_single_value("Buying Settings", "allow_multiple_items", 1)
		frappe.clear_document_cache("Buying Settings", "Buying Settings")
		frappe.enqueue.reset_mock()

	def tearDown(self):
		self.fixture.tearDown()

	def enable(self, value=1):
		settings = get_settings(self.company)
		settings = save_settings(self.company, settings["modified"], {receiving.AUTO_RECEIVING: value})
		self.assertEqual(settings["fields"][receiving.AUTO_RECEIVING]["value"], value)
		return settings

	def order(self, quantities=(10,), warehouse=None, item=None):
		supplier = self.fixture.supplier()
		date = add_days(today(), 7)
		return frappe.get_doc({
			"doctype": "Purchase Order", "supplier": supplier.name, "company": self.company,
			"currency": "CNY", "conversion_rate": 1, "transaction_date": today(), "schedule_date": date,
			"items": [{
				"item_code": item or self.fixture.item.name, "qty": qty, "rate": 20,
				"schedule_date": date, "warehouse": self.available if warehouse is None else warehouse,
			} for qty in quantities],
		}).insert().submit()

	def drafts(self, source, *, expected=1):
		# Exercise the same entry point used by the after-commit worker.
		receiving.process(source.doctype, source.name)
		receiving.process(source.doctype, source.name)
		status = receiving.get_next_step(source.doctype, source.name)
		self.assertIsNotNone(status)
		self.assertFalse(status["issue"], status["issue"])
		self.assertEqual(len(status["drafts"]), expected)
		drafts = [frappe.get_doc(status["doctype"], name) for name in status["drafts"]]
		for draft in drafts:
			self.assertEqual(draft.docstatus, 0)
			self.assertEqual(draft.get(receiving.GENERATED), 1)
			self.assertTrue(draft.get(DRAFT_REVISION))
		return drafts

	def confirm_notice(self, notice, quantities):
		notice.posting_date = today()
		for row, qty in zip(notice.items, quantities, strict=True):
			row.received_qty = qty
		return notice.submit()

	def submit_receipt(self, receipt):
		receipt.set_posting_time = 1
		receipt.posting_time = "10:00:00"
		return receipt.submit()

	def complete_inspection(self, inspection, accepted, *, inspector=None):
		inspection.inspected_by = inspector or frappe.session.user
		inspection.custom_accepted_qty = accepted
		inspection.custom_rejected_qty = inspection.custom_inspection_qty - accepted
		if inspection.custom_rejected_qty:
			inspection.custom_rejection_reason = "Incoming inspection test"
		return inspection.submit()

	def ledger_count(self, voucher):
		return frappe.db.count("Stock Ledger Entry", {"voucher_type": voucher.doctype, "voucher_no": voucher.name})

	def update_items(self, order, changes):
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		rows = [dict(row.as_dict(), docname=row.name, qty=qty, rate=rate)
			for row, (qty, rate) in zip(order.reload().items, changes, strict=True)]
		update_child_qty_rate(order.doctype, frappe.as_json(rows), order.name)
		order.reload()

	def queued_receipt(self, order):
		self.run_queued_receiving()
		step = receiving.get_next_step(order.doctype, order.name)
		self.assertFalse(step["issue"], step["issue"])
		(name,) = step["drafts"]
		return frappe.get_doc(receiving.RECEIPT, name)

	def test_direct_order_change_refreshes_draft_and_valuation(self):
		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice

		self.enable()
		order = self.order(warehouse="")
		initial = self.queued_receipt(order)
		self.update_items(order, [(6, 28)])
		receipt = self.queued_receipt(order)
		self.assertEqual(initial.name, receipt.name)
		self.assertNotEqual(initial.get(DRAFT_REVISION), receipt.get(DRAFT_REVISION))
		row = receipt.items[0]
		self.assertEqual((row.qty, row.received_qty, row.get(receiving.ORDERED_QTY),
			row.get(receiving.PENDING_QTY), row.rate, receipt.grand_total), (6, 6, 6, 6, 28, 168))
		self.assertEqual(self.ledger_count(receipt), 0)
		self.assertEqual(self.drafts(order)[0].get(DRAFT_REVISION), receipt.get(DRAFT_REVISION))
		self.submit_receipt(receipt)
		self.assertEqual(frappe.db.get_value("Stock Ledger Entry", {"voucher_no": receipt.name},
			"stock_value_difference"), 168)
		self.assertEqual(make_purchase_invoice(receipt.name).grand_total, 168)

	def test_direct_submission_uses_current_order_even_before_worker(self):
		self.enable()
		order = self.order()
		receipt = self.queued_receipt(order)
		self.update_items(order, [(10, 30)])
		receipt.items[0].rate = 1
		self.submit_receipt(receipt)
		self.assertEqual(receipt.reload().grand_total, 300)
		self.run_queued_receiving()
		self.assertFalse(frappe.db.exists(receiving.RECEIPT, {"custom_purchase_order": order.name, "docstatus": 0}))

	def test_direct_changes_keep_actuals_and_omitted_lines(self):
		self.enable()
		order = self.order((10, 5))
		receipt = self.queued_receipt(order)
		receipt.supplier_delivery_note = "ARRIVED-3"
		receipt.remove(receipt.items[1])
		receipt.items[0].qty = 3
		receipt.save()
		self.update_items(order, [(8, 24), (5, 20)])
		refreshed = self.queued_receipt(order)
		self.assertEqual(refreshed.supplier_delivery_note, "ARRIVED-3")
		self.assertEqual([(r.qty, r.rate, r.get(receiving.PENDING_QTY)) for r in refreshed.items], [(3, 24, 8)])
		self.submit_receipt(refreshed)
		self.assertEqual([r.qty for r in self.queued_receipt(order).items], [5, 5])

	def test_direct_edited_order_reconciles_added_and_removed_lines(self):
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		self.enable()
		order = self.order((10, 7))
		receipt = self.queued_receipt(order)
		first = order.items[0]
		changes = [
			dict(first.as_dict(), docname=first.name),
			{"item_code": first.item_code, "qty": 8, "rate": 22, "uom": first.uom,
				"conversion_factor": first.conversion_factor, "schedule_date": first.schedule_date},
		]
		update_child_qty_rate(order.doctype, frappe.as_json(changes), order.name)
		refreshed = self.queued_receipt(order)
		self.assertEqual(refreshed.name, receipt.name)
		self.assertEqual([r.purchase_order_item for r in refreshed.items], [r.name for r in order.reload().items])
		self.assertEqual([(r.qty, r.rate) for r in refreshed.items], [(10, 20), (8, 22)])
		self.submit_receipt(refreshed)
		self.assertEqual(order.reload().per_received, 100)

	def test_direct_confirmed_delivery_is_not_increased_by_order_change(self):
		self.enable()
		order = self.order()
		receipt = self.queued_receipt(order)
		receipt.supplier_delivery_note = "ARRIVED-10"
		receipt.save()
		self.update_items(order, [(12, 25)])
		refreshed = self.queued_receipt(order)
		self.assertEqual(refreshed.items[0].get(receiving.PENDING_QTY), 12)
		self.assertEqual(refreshed.items[0].qty, 10)
		self.assertEqual(refreshed.grand_total, 250)
		self.submit_receipt(refreshed)
		self.assertEqual(self.queued_receipt(order).items[0].qty, 2)

	def test_direct_reduction_below_actual_requires_review_and_allows_retry(self):
		self.enable()
		order = self.order()
		receipt = self.queued_receipt(order)
		receipt.items[0].qty = 8
		receipt.save()
		self.update_items(order, [(6, 25)])
		self.run_queued_receiving()
		step = receiving.get_next_step(order.doctype, order.name)
		self.assertTrue(step["issue"])
		self.assertTrue(step["can_retry"])
		self.assertEqual(step["drafts"], [receipt.name])
		self.assertEqual(receipt.reload().items[0].qty, 8)
		with self.assertRaisesRegex(frappe.ValidationError, "cannot exceed"):
			self.submit_receipt(receipt)
		self.assertEqual(self.ledger_count(receipt), 0)
		receipt.reload()
		receipt.items[0].qty = 5
		receipt.save()
		receiving.retry_next_step(order.doctype, order.name)
		checked = self.queued_receipt(order)
		self.assertEqual((checked.name, checked.items[0].qty, checked.grand_total), (receipt.name, 5, 125))
		self.submit_receipt(checked)
		self.assertEqual(self.queued_receipt(order).items[0].qty, 1)

	def test_direct_increase_and_cancel_replenish_unread_draft(self):
		self.enable()
		order = self.order()
		first = self.queued_receipt(order)
		self.submit_receipt(first)
		self.run_queued_receiving()
		self.update_items(order, [(20, 20)])
		second = self.queued_receipt(order)
		self.assertEqual(second.items[0].qty, 10)
		revision = second.get(DRAFT_REVISION)
		mark_auto_draft_read(second.doctype, second.name, revision)
		self.assertFalse(get_unread_auto_draft_names(second.doctype, [second.name]))
		first.reload().cancel()
		remaining = self.queued_receipt(order)
		self.assertEqual(second.name, remaining.name)
		self.assertEqual(remaining.items[0].qty, 20)
		self.assertNotEqual(revision, remaining.get(DRAFT_REVISION))
		self.assertFalse(mark_auto_draft_read(second.doctype, second.name, revision)["read"])
		self.assertEqual(get_unread_auto_draft_names(second.doctype, [second.name]), [second.name])
		self.assertEqual(self.drafts(order)[0].get(DRAFT_REVISION), remaining.get(DRAFT_REVISION))
		self.submit_receipt(remaining)
		self.run_queued_receiving()
		remaining.reload().cancel()
		replacement = self.queued_receipt(order)
		self.assertNotEqual(replacement.name, remaining.name)
		self.assertEqual(replacement.items[0].qty, 20)

	def test_direct_route_survives_switches_for_receiving_and_inspection(self):
		self.enable()
		order = self.order()
		receipt = self.queued_receipt(order)
		save_settings(self.company, get_settings(self.company)["modified"], {
			receiving.AUTO_RECEIVING: 0,
		})
		self.assertEqual(make_purchase_receipt(order.name).name, receipt.name)
		receipt.items[0].qty = 6
		self.submit_receipt(receipt)
		self.assertEqual(self.queued_receipt(order).items[0].qty, 4)
		inspection = self.drafts(receipt)[0]
		self.complete_inspection(inspection, 6)
		self.assertEqual(self.drafts(inspection)[0].doctype, receiving.TRANSFER)
		new_order = self.order()
		self.assertFalse(receiving.direct_order(new_order))
		self.assertIsNone(receiving.get_next_step(new_order.doctype, new_order.name))
		with self.assertRaises(frappe.ValidationError):
			save_settings(self.company, get_settings(self.company)["modified"], {
				"custom_aki_quarantine_warehouse": None,
			})
		with self.assertRaisesRegex(frappe.ValidationError, "outstanding direct"):
			save_settings(self.company, get_settings(self.company)["modified"], {
				"custom_aki_auto_delivery": 0, "custom_aki_quality_hold": 0,
				"custom_aki_auto_production_quality": 0, "custom_aki_plan_supply": 0,
			})

	def disable_quarantine(self):
		return save_settings(self.company, get_settings(self.company)["modified"], {
			receiving.AUTO_RECEIVING: 0, "custom_aki_auto_delivery": 0, "custom_aki_quality_hold": 0,
			receiving.AUTO_PRODUCTION_QUALITY: 0, "custom_aki_plan_supply": 0,
		})

	def test_receiving_in_full_keeps_quarantine_until_final_putaway(self):
		self.enable()
		order = self.order(warehouse="")
		receipt = self.submit_receipt(self.drafts(order)[0])
		self.assertEqual(order.reload().per_received, 100)
		self.enable(0)
		with self.assertRaisesRegex(frappe.ValidationError, "quarantine"):
			self.disable_quarantine()
		inspection = self.complete_inspection(self.drafts(receipt)[0], 8)
		with self.assertRaisesRegex(frappe.ValidationError, "quarantine"):
			self.disable_quarantine()
		self.assertTrue(receiving.get_next_step(inspection.doctype, inspection.name)["needs_destination"])
		for qty, time in ((3, "11:00:00"), (5, "11:05:00")):
			entry = receiving.prepare_putaway(inspection.name, self.available, qty)
			with self.assertRaisesRegex(frappe.ValidationError, "quarantine"):
				self.disable_quarantine()
			release = frappe.get_doc("Stock Entry", entry)
			release.update(dict(set_posting_time=1, posting_time=time))
			release.submit()
		self.disable_quarantine()
		self.assertFalse(quality.enabled(self.company))

	def test_rejected_quantity_stays_in_quarantine_until_transferred(self):
		self.enable()
		order = self.order(warehouse="")
		receipt = self.submit_receipt(self.drafts(order)[0])
		inspection = self.complete_inspection(self.drafts(receipt)[0], 0)
		release = self.drafts(inspection)[0]
		self.assertEqual([(row.custom_aki_release_kind, row.qty) for row in release.items], [("Rejected", 10)])
		self.enable(0)
		with self.assertRaisesRegex(frappe.ValidationError, "quarantine"):
			self.disable_quarantine()
		release.update(dict(set_posting_time=1, posting_time="11:00:00"))
		release.submit()
		self.disable_quarantine()
		self.assertFalse(quality.enabled(self.company))

	def test_cancelled_orders_leave_no_quarantine_dependency_from_unposted_drafts(self):
		self.enable()
		order = self.order()
		draft = self.drafts(order)[0]
		old_order = self.order()
		notice = rollout.historical_notice(old_order, automatic=True)
		self.enable(0)
		order.reload().cancel()
		with self.assertRaisesRegex(frappe.ValidationError, "quarantine"):
			self.disable_quarantine()
		old_order.reload().cancel()
		self.disable_quarantine()
		self.assertFalse(quality.enabled(self.company))
		self.assertEqual(draft.reload().docstatus, 0)
		self.assertEqual(notice.reload().docstatus, 0)
		self.assertEqual(self.ledger_count(draft), 0)

	def test_direct_mixed_order_keeps_service_acceptance(self):
		from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt as native_receipt
		from frappe.model.mapper import make_mapped_doc

		self.enable()
		service = frappe.get_doc({
			"doctype": "Item", "item_code": "QA-FEE-" + frappe.generate_hash(length=6),
			"item_name": "QA fee", "item_group": self.fixture.item.item_group,
			"stock_uom": "Nos", "is_stock_item": 0, "is_purchase_item": 1,
		}).insert()
		date = add_days(today(), 7)
		services_only = self.order(item=service.name)
		self.assertFalse(receiving.direct_order(services_only))
		self.assertIsNone(receiving.get_next_step(services_only.doctype, services_only.name))
		with self.assertRaisesRegex(frappe.ValidationError, "unreceived stock orders"):
			receiving.adopt_pending_order(services_only.name, services_only.company)
		order = frappe.get_doc({
			"doctype": receiving.ORDER, "company": self.company, "supplier": self.fixture.supplier().name,
			"currency": "CNY", "transaction_date": today(), "schedule_date": date,
			"items": [{"item_code": code, "qty": 10, "rate": 20, "schedule_date": date}
				for code in (self.fixture.item.name, service.name)],
		}).insert().submit()
		stock = self.queued_receipt(order)
		self.assertEqual([r.item_code for r in stock.items], [self.fixture.item.name])
		with self.assertRaisesRegex(frappe.ValidationError, "direct receiving"):
			native_receipt(order.name).insert()
		fulfilment_tasks.onload(order)
		self.assertTrue(order.get_onload("aki_pending_services"))
		self.submit_receipt(stock)
		self.run_queued_receiving()
		self.assertEqual(order.reload().per_received, 50)
		manual = make_mapped_doc(receiving.make_service_receipt.__module__ + ".make_service_receipt", order.name)
		self.assertTrue(manual.as_dict()["__onload"]["aki_service_receipt"])
		self.assertEqual([r.item_code for r in manual.items], [service.name])
		manual.insert()
		self.submit_receipt(manual)
		self.assertEqual(order.reload().per_received, 100)
		self.assertEqual(self.ledger_count(manual), 0)
		fulfilment_tasks.onload(order)
		self.assertFalse(order.get_onload("aki_pending_services"))
		with self.assertRaises(frappe.ValidationError):
			receiving.make_service_receipt(order.name)

	def test_direct_unread_and_tasks_require_source_order_access(self):
		self.enable()
		assigned = self.order()
		blocked = self.queued_receipt(assigned)
		unassigned = self.order(warehouse="")
		allowed = self.queued_receipt(unassigned)
		self.update_items(unassigned, [(10, 30)])
		warehouse = self.make_user("Stock User", "AKI Warehouse Scoped User", "AKI Warehouse Operator")
		for dt, value in (("Company", self.company), ("Warehouse", self.quarantine),
			("Warehouse", self.fixture.warehouses["Rejected"])):
			frappe.get_doc({"doctype": "User Permission", "user": warehouse, "allow": dt,
				"for_value": value, "apply_to_all_doctypes": 1}).insert()
		frappe.set_user(warehouse)
		self.assertFalse(assigned.has_permission("read"))
		self.assertTrue(unassigned.has_permission("read"))
		self.assertEqual(get_unread_auto_draft_names(receiving.RECEIPT, [blocked.name, allowed.name]), [allowed.name])
		self.assertFalse(fulfilment_tasks.get_list_steps(receiving.RECEIPT, "actionable", self.company, blocked.name)["tasks"])
		self.assertFalse(blocked.has_permission("submit"))
		with self.assertRaises(frappe.PermissionError):
			self.submit_receipt(blocked)
		self.submit_receipt(allowed)
		self.assertEqual(self.ledger_count(allowed), 1)
		frappe.set_user("Administrator")
		self.assertEqual(allowed.reload().grand_total, 300)

	def test_direct_receipt_partial_quantities_and_inspection(self):
		self.enable()
		order = self.order((100, 5), warehouse="")
		self.assertFalse(order.items[0].warehouse)
		self.assertTrue(order.get(receiving.DIRECT_RECEIPT))
		self.run_queued_receiving()
		(first_name,) = receiving.get_next_step(order.doctype, order.name)["drafts"]
		receipt = self.drafts(order)[0]
		self.assertEqual(receipt.name, first_name)
		self.assertEqual(receipt.doctype, receiving.RECEIPT)
		self.assertEqual(receipt.custom_purchase_order, order.name)
		self.assertFalse(receipt.custom_receiving_notice)
		self.assertEqual(make_purchase_receipt(order.name).name, receipt.name)
		self.assertEqual(quality.make_quarantine_receipt(purchase_order=order.name)["name"], receipt.name)
		self.assertFalse(frappe.db.exists(receiving.NOTICE, {"purchase_order": order.name}))
		self.assertEqual(self.ledger_count(receipt), 0)
		self.assertEqual(order.reload().per_received, 0)
		receipt.posting_date = add_days(today(), -5)
		fulfilment_tasks.onload(receipt)
		self.assertEqual(str(receipt.posting_date), today())
		receipt.set_posting_time = 1
		receipt.posting_date = add_days(today(), -1)
		fulfilment_tasks.onload(receipt)
		self.assertEqual(str(receipt.posting_date), str(add_days(today(), -1)))
		receipt.posting_date = today()
		self.assertTrue(all(row.warehouse == self.quarantine for row in receipt.items))
		receipt.remove(receipt.items[1])
		receipt.items[0].qty = 60
		receipt.supplier_delivery_note = "FIRST"
		self.submit_receipt(receipt)
		self.run_queued_receiving()
		(next_name,) = receiving.get_next_step(order.doctype, order.name)["drafts"]
		self.assertEqual(len(receiving.get_next_step(receipt.doctype, receipt.name)["drafts"]), 1)
		self.assertEqual(self.ledger_count(receipt), 1)
		self.assertEqual([r.received_qty for r in order.reload().items], [60, 0])
		inspection = self.drafts(receipt)[0]
		self.assertEqual(inspection.custom_inspection_qty, 60)
		self.complete_inspection(inspection, 60)
		self.assertTrue(receiving.get_next_step(inspection.doctype, inspection.name)["needs_destination"])
		second = self.drafts(order)[0]
		self.assertEqual(second.name, next_name)
		self.assertNotEqual(receipt.name, second.name)
		self.assertEqual([(r.get(receiving.ORDERED_QTY), r.get(receiving.PENDING_QTY), r.qty)
			for r in second.items], [(100, 40, 40), (5, 5, 5)])
		second.supplier_delivery_note = "FIRST"
		with self.assertRaisesRegex(frappe.ValidationError, "has a submitted receipt"):
			self.submit_receipt(second)
		self.assertEqual(self.ledger_count(second), 0)
		second.reload()
		second.supplier_delivery_note = "SECOND"
		self.submit_receipt(second)
		self.run_queued_receiving()
		self.assertEqual(order.reload().per_received, 100)
		self.assertIsNone(receiving.get_next_step(order.doctype, order.name))
		self.assertEqual(len(self.drafts(second, expected=2)), 2)
		self.assertFalse(frappe.db.exists(receiving.RECEIPT, {"custom_purchase_order": order.name, "docstatus": 0}))

	def test_direct_receipt_inspection_release_and_invoice_links(self):
		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice

		self.enable()
		order = self.order(warehouse="")
		receipt = self.submit_receipt(self.drafts(order)[0])
		inspection = self.complete_inspection(self.drafts(receipt)[0], 8)
		name = receiving.prepare_putaway(inspection.name, self.available, 8)
		release = frappe.get_doc("Stock Entry", name)
		self.assertEqual(
			[(row.custom_aki_release_kind, row.qty, row.t_warehouse) for row in release.items],
			[("Accepted", 8, self.available), ("Rejected", 2, self.fixture.warehouses["Rejected"])],
		)
		release.update(dict(set_posting_time=1, posting_time="11:00:00"))
		release.submit()
		self.assertGreater(self.ledger_count(release), 0)
		self.assertFalse(order.reload().items[0].warehouse)
		(line,) = make_purchase_invoice(receipt.name).items
		self.assertEqual((line.purchase_order, line.purchase_receipt), (order.name, receipt.name))
		self.assertEqual((line.po_detail, line.pr_detail), (order.items[0].name, receipt.items[0].name))

	def test_direct_shortage_order_keeps_purchase_units_for_partial_receipts(self):
		from client_akivision.utils.material_request_workflow import make_merged_purchase_order

		self.enable()
		unit = self.fixture.purchase_box()
		request = self.fixture.shortage_request(10)
		supplier = self.fixture.supplier().name
		self.fixture.shortage_comparison(request, supplier)
		order = make_merged_purchase_order([request.name], supplier)
		order.items[0].update(dict(qty=2, uom=unit, conversion_factor=5, rate=100))
		order.insert().submit()
		self.run_queued_receiving()
		receipt = self.drafts(order)[0]
		receipt.items[0].qty = 1
		self.submit_receipt(receipt)
		self.run_queued_receiving()
		self.assertEqual(order.reload().per_received, 50)
		self.assertEqual(self.drafts(receipt)[0].custom_inspection_qty, 5)
		second = self.drafts(order)[0]
		(row,) = second.items
		self.assertEqual((row.uom, row.qty, row.get(receiving.PENDING_QTY), row.stock_qty), (unit, 1, 1, 5))
		self.submit_receipt(second)
		self.assertEqual(order.reload().per_received, 100)
		self.assertEqual(order.custom_procurement_flow_status, "待对账")

	def test_direct_receipt_keeps_legacy_notices_and_rejects_parallel_sources(self):
		old = self.order()
		notice = rollout.historical_notice(old, automatic=True)
		self.enable()
		order = self.order()
		receiving.process(old.doctype, old.name)
		self.assertIsNone(receiving.get_next_step(old.doctype, old.name))
		self.assertEqual(create_receiving_notice(old.name)["receiving_notice"], notice.name)
		self.confirm_notice(notice, (10,))
		self.assertEqual(self.drafts(notice)[0].custom_receiving_notice, notice.name)
		self.enable(0)
		receipt = self.drafts(order)[0]
		with self.assertRaisesRegex(frappe.ValidationError, "direct receiving"):
			create_receiving_notice(order.name)
		copied = frappe.copy_doc(receipt, ignore_no_copy=False)
		self.assertFalse(copied.items[0].purchase_order)
		self.assertFalse(copied.get(receiving.GENERATED))
		with self.assertRaisesRegex(frappe.ValidationError, "direct receiving"):
			quality.build_quarantine_receipt(purchase_order=order.name).insert()
		receipt.items[0].qty = 11
		with self.assertRaisesRegex(frappe.ValidationError, "cannot exceed"):
			self.submit_receipt(receipt)
		receipt.reload()
		receipt.items[0].purchase_order_item = old.items[0].name
		with self.assertRaisesRegex(frappe.ValidationError, "source order line"):
			receipt.save()
		self.assertEqual(order.reload().per_received, 0)
		self.assertEqual(self.ledger_count(receipt), 0)
		manual = self.order()
		self.assertFalse(receiving.direct_order(manual))
		self.assertIsNone(receiving.get_next_step(manual.doctype, manual.name))

	def test_retired_creation_and_explicit_order_cutover(self):
		order = self.order((2, 4))
		with self.assertRaisesRegex(frappe.ValidationError, "retired"):
			create_receiving_notice(order.name)
		with self.assertRaisesRegex(frappe.ValidationError, "retired"):
			frappe.get_doc({"doctype": receiving.NOTICE, "company": order.company,
				"supplier": order.supplier, "purchase_order": order.name}).insert()
		self.enable()
		with self.assertRaises(frappe.ValidationError):
			receiving.adopt_pending_order(order.name, "another company")
		with patch.object(receiving, "_prepare_as_service", side_effect=frappe.ValidationError):
			with self.assertRaises(frappe.ValidationError):
				receiving.adopt_pending_order(order.name, order.company)
		self.assertFalse(receiving.direct_order(order.reload()))
		self.assertTrue(receiving.adopt_pending_order(order.name, order.company))
		self.assertFalse(receiving.adopt_pending_order(order.name, order.company))
		receipt = self.drafts(order.reload())[0]
		self.assertEqual([row.qty for row in receipt.items], [2, 4])
		self.assertEqual(self.ledger_count(receipt), 0)
		self.assertFalse(frappe.db.exists(receiving.NOTICE, {"purchase_order": order.name}))

	def test_order_cutover_rejects_existing_notices_and_receipts(self):
		orders = [self.order(), self.order()]
		rollout.historical_notice(orders[0])
		quality.build_quarantine_receipt(purchase_order=orders[1].name).insert()
		self.enable()
		for order in orders:
			with self.assertRaisesRegex(frappe.ValidationError, "original workflow"):
				receiving.adopt_pending_order(order.name, order.company)
			self.assertFalse(receiving.direct_order(order.reload()))

	def test_direct_sidebar_preserves_outstanding_notices(self):
		old = self.order()
		notice = rollout.historical_notice(old, automatic=True)
		self.enable()
		buyer = self.make_user("Purchase User")
		frappe.get_doc({"doctype": "User Permission", "user": buyer, "allow": "Company",
			"for_value": self.company, "apply_to_all_doctypes": 1}).insert()
		frappe.db.set_value("Purchase Order", old.name, "owner", buyer)
		frappe.db.set_value("Supplier", old.supplier, "custom_responsible_buyer", buyer)
		frappe.set_user(buyer)
		plain = dict(type="Link", link_type="DocType", link_to=receiving.NOTICE)
		custom = dict(plain, route_options='{"status":"Draft"}')
		boot = {"workspace_sidebar_item": {"buying": {"items": [plain, custom]}},
			"user": {"can_create": [receiving.NOTICE, receiving.RECEIPT]}}
		fulfilment_tasks.configure_sidebar(boot)
		self.assertEqual(boot["user"]["can_create"], [receiving.RECEIPT])
		self.assertEqual(boot["workspace_sidebar_item"]["buying"]["items"], [custom])
		self.assertNotIn(receiving.NOTICE, boot["aki_fulfilment_views"])
		self.assertEqual(create_receiving_notice(old.name)["receiving_notice"], notice.name)

	def test_direct_receipt_requires_auto_receiving_and_stops_with_order(self):
		self.assertNotIn(receiving.DIRECT_RECEIPT, get_settings(self.company)["fields"])
		with self.assertRaises(frappe.PermissionError):
			save_settings(self.company, get_settings(self.company)["modified"], {
				receiving.AUTO_RECEIVING: 0, receiving.DIRECT_RECEIPT: 1,
			})
		self.enable()
		order = self.order()
		receipt = self.drafts(order)[0]
		for state in ("On Hold", "Closed", "Cancelled"):
			if state == "Cancelled":
				order.reload().cancel()
			else:
				order.reload().update_status(state)
			self.assertFalse(get_unread_auto_draft_names(receipt.doctype, [receipt.name]))
			self.assertIsNone(receiving.get_next_step(order.doctype, order.name))
			with self.assertRaises(frappe.ValidationError):
				self.submit_receipt(receipt.reload())
			self.assertEqual(self.ledger_count(receipt), 0)
			if state != "Cancelled":
				order.reload().update_status("To Receive and Bill")
				self.assertEqual(self.drafts(order)[0].name, receipt.name)

	def test_direct_receipt_warehouse_task_and_scoped_unread(self):
		self.enable()
		order = self.order(warehouse="")
		receipt = self.drafts(order)[0]
		buyer = self.make_user("Purchase User")
		other_buyer = self.make_user("Purchase User")
		frappe.db.set_value("Supplier", order.supplier, "custom_responsible_buyer", buyer)
		frappe.db.set_value("Purchase Order", order.name, "owner", buyer)
		warehouse, other = [self.make_user("Stock User", "AKI Warehouse Scoped User", "AKI Warehouse Operator")
			for _ in range(2)]
		for user, locations in ((warehouse, self.fixture.warehouses.values()), (other, [self.available])):
			for dt, value in [("Company", self.company), *(("Warehouse", wh) for wh in locations)]:
				frappe.get_doc({
					"doctype": "User Permission", "user": user, "allow": dt, "for_value": value,
					"apply_to_all_doctypes": 1,
				}).insert()
		frappe.set_user(buyer)
		self.assertIn(receipt.name, receiving.get_next_step(order.doctype, order.name)["drafts"])
		self.assertEqual(frappe.get_list(receipt.doctype, filters={"custom_purchase_order": order.name},
			pluck="name"), [receipt.name])
		self.assertFalse(receipt.has_permission("write"))
		self.assertFalse(receipt.has_permission("submit"))
		self.assertFalse(get_unread_auto_draft_names(receipt.doctype, [receipt.name]))
		frappe.set_user(other_buyer)
		self.assertFalse(receipt.has_permission("read"))
		self.assertFalse(frappe.get_list(receipt.doctype, filters={"custom_purchase_order": order.name}, limit=1))
		frappe.set_user(other)
		self.assertFalse(get_unread_auto_draft_names(receipt.doctype, [receipt.name]))
		frappe.set_user(warehouse)
		self.assertEqual(get_unread_auto_draft_names(receipt.doctype, [receipt.name]), [receipt.name])
		tasks = fulfilment_tasks.get_list_steps(receipt.doctype, "actionable", self.company, receipt.name)["tasks"]
		self.assertEqual([r["stage"] for r in tasks], ["review_receipt"])
		self.assertTrue(mark_auto_draft_read(receipt.doctype, receipt.name, receipt.get(DRAFT_REVISION))["read"])
		self.assertFalse(get_unread_auto_draft_names(receipt.doctype, [receipt.name]))
		self.submit_receipt(receipt)
		self.assertEqual(self.ledger_count(receipt), 1)

	def test_partial_arrival_and_release_reuse_existing_drafts(self):
		self.enable()
		order = self.order((10, 5))
		self.assertTrue(any(
			call.args[0] == receiving.process and call.kwargs == {
				"doctype": order.doctype, "name": order.name, "queue": "short", "enqueue_after_commit": True,
			} for call in frappe.enqueue.call_args_list
		))
		notice = rollout.historical_notice(order, automatic=True)
		self.assertFalse(notice.posting_date)
		self.assertEqual([row.received_qty for row in notice.items], [0, 0])
		self.assertEqual([row.get(receiving.PENDING_QTY) for row in notice.items], [10, 5])
		self.assertEqual(create_receiving_notice(order.name)["receiving_notice"], notice.name)

		self.confirm_notice(notice, (6, 0))
		notice.reload()
		self.assertEqual([(row.purchase_order_item, row.received_qty) for row in notice.items], [(order.items[0].name, 6)])
		receipt = self.drafts(notice)[0]
		self.assertEqual(quality.make_quarantine_receipt(receiving_notice=notice.name)["name"], receipt.name)
		self.assertEqual(receipt.items[0].warehouse, self.quarantine)
		self.assertEqual(receipt.items[0].qty, 6)
		self.assertEqual(self.ledger_count(receipt), 0)
		self.submit_receipt(receipt)
		self.assertGreater(self.ledger_count(receipt), 0)

		order.reload()
		receiving.process(order.doctype, order.name)
		self.assertEqual(frappe.db.count(receiving.NOTICE, {"purchase_order": order.name}), 1)
		remaining = frappe.get_doc(quality.make_quarantine_receipt(purchase_order=order.name))
		self.assertEqual([row.qty for row in remaining.items], [4, 5])
		inspection = self.drafts(receipt)[0]
		self.assertFalse(inspection.inspected_by)
		self.assertEqual(inspection.status, "Pending")
		self.assertEqual(inspection.custom_inspection_qty, 6)
		self.assertEqual(quality.make_inspection(receipt.doctype, receipt.name, receipt.items[0].name)["name"], inspection.name)
		self.complete_inspection(inspection, 4)

		release = self.drafts(inspection)[0]
		self.assertEqual(self.ledger_count(release), 0)
		self.assertEqual(
			[(row.custom_aki_release_kind, row.qty, row.t_warehouse) for row in release.items],
			[("Accepted", 4, self.available), ("Rejected", 2, self.fixture.warehouses["Rejected"])],
		)
		self.assertEqual(quality.make_release(inspection.name)["name"], release.name)
		release.set_posting_time = 1
		release.posting_time = "11:00:00"
		release.submit()
		self.assertGreater(self.ledger_count(release), 0)
		self.drafts(inspection, expected=0)

	def test_generated_inspection_never_defaults_to_the_submitter(self):
		self.enable()
		receipt = self.submit_receipt(self.drafts(self.order())[0])
		inspection = self.drafts(receipt)[0]
		inspection.custom_accepted_qty = inspection.custom_inspection_qty
		inspection.save()
		self.assertFalse(inspection.reload().inspected_by)
		# Even when the client omits the read-only origin flag, the persisted
		# draft needs an actual inspector before it can release stock.
		inspection.set(receiving.GENERATED, 0)
		with self.assertRaises(frappe.ValidationError) as error:
			inspection.submit()
		self.assertIn(
			frappe._("Enter the actual inspector before submitting the inspection."), str(error.exception)
		)
		frappe.clear_messages()
		self.assertEqual(inspection.reload().docstatus, 0)
		self.assertFalse(inspection.inspected_by)
		receiving.claim_inspection(inspection.name)
		self.assertEqual(inspection.reload().inspected_by, frappe.session.user)
		inspection.submit()
		self.assertEqual(inspection.docstatus, 1)

	def test_same_item_on_two_receipt_rows_keeps_two_inspections(self):
		self.enable()
		order = self.order((5, 3))
		notice = rollout.historical_notice(order, automatic=True)
		self.confirm_notice(notice, (5, 3))
		receipt = self.submit_receipt(self.drafts(notice)[0])
		inspections = self.drafts(receipt, expected=2)
		self.assertEqual(
			{doc.custom_aki_source_row: doc.custom_inspection_qty for doc in inspections},
			{row.name: row.stock_qty for row in receipt.items},
		)

	def test_receipt_with_a_missing_inspection_stays_in_quality_waiting_list(self):
		self.enable()
		order = self.order((5, 3))
		notice = self.confirm_notice(rollout.historical_notice(order, automatic=True), (5, 3))
		# A manually created receipt follows the company switch. Generated receipts
		# keep their inspection route, covered by test_legacy_receipt_stays_on_its_notice_when_automation_stops.
		receipt = frappe.get_doc(quality.make_quarantine_receipt(receiving_notice=notice.name)).insert()
		self.assertFalse(receipt.get(receiving.GENERATED))
		self.submit_receipt(receipt)

		def waiting():
			return fulfilment_tasks.get_fulfilment_tasks(self.company, "quality", "waiting", receipt.name)["tasks"]

		self.assertEqual([task["name"] for task in waiting()], [receipt.name])
		first, second = self.drafts(receipt, expected=2)
		self.assertFalse(waiting())
		second.delete()
		self.assertEqual(receiving.get_next_step(receipt.doctype, receipt.name)["drafts"], [first.name])
		self.assertEqual([task["name"] for task in waiting()], [receipt.name])

		settings = get_settings(self.company)
		save_settings(self.company, settings["modified"], {receiving.AUTO_RECEIVING: 0})
		self.assertIsNone(receiving.get_next_step(receipt.doctype, receipt.name))
		(task,) = waiting()
		self.assertEqual((task["name"], task["action"]), (receipt.name, "open"))

		inspector = self.make_user("Quality Manager", "AKI Quality Operator", "AKI Stock Reader")
		frappe.get_doc({
			"doctype": "User Permission", "user": inspector, "allow": "Warehouse", "for_value": self.available,
			"apply_to_all_doctypes": 0, "applicable_for": "Warehouse",
		}).insert()
		frappe.set_user(inspector)
		self.assertTrue(receipt.has_permission("read"))
		self.assertFalse(waiting())

	def test_disabled_company_and_cancelled_source_do_not_generate(self):
		order = self.order()
		receiving.process(order.doctype, order.name)
		self.assertIsNone(receiving.get_next_step(order.doctype, order.name))
		self.assertFalse(frappe.db.exists(receiving.NOTICE, {"purchase_order": order.name}))
		self.enable()
		self.assertFalse(frappe.db.exists(receiving.NOTICE, {"purchase_order": order.name}))
		with self.assertRaises(frappe.ValidationError):
			receiving.retry_next_step(order.doctype, order.name)
		self.assertFalse(frappe.db.exists(receiving.RECEIPT, {"custom_purchase_order": order.name}))
		order.cancel()
		receiving.process(order.doctype, order.name)
		self.assertFalse(frappe.db.exists(receiving.NOTICE, {"purchase_order": order.name}))

	def test_unconfirmed_notice_cannot_be_posted_after_cancelling_its_order(self):
		self.enable()
		order = self.order()
		notice = rollout.historical_notice(order, automatic=True)
		order.cancel()
		with self.assertRaises(frappe.ValidationError):
			self.confirm_notice(notice, (10,))
		self.assertEqual(notice.reload().docstatus, 0)
		self.assertFalse(frappe.db.exists(receiving.RECEIPT, {"custom_receiving_notice": notice.name}))

	def test_unassigned_purchase_waits_for_warehouse_and_can_be_split(self):
		self.enable()
		order = self.order(warehouse="")
		self.assertFalse(order.reload().items[0].warehouse)
		notice = rollout.historical_notice(order, automatic=True)
		self.assertFalse(notice.items[0].warehouse)
		self.confirm_notice(notice, (10,))
		receipt = self.submit_receipt(self.drafts(notice)[0])
		self.assertEqual(receipt.items[0].warehouse, self.quarantine)
		qi = self.complete_inspection(self.drafts(receipt)[0], 8)
		self.drafts(qi, expected=0)
		step = receiving.get_next_step(qi.doctype, qi.name)
		self.assertTrue(step["needs_destination"])
		self.assertFalse(step["can_retry"])
		self.assertEqual((step["accepted_qty"], step["rejected_qty"]), (8, 2))
		self.assertEqual(receiving.get_next_step(qi.doctype, qi.name, waiting=True), step)
		with self.assertRaises(frappe.ValidationError):
			receiving.prepare_putaway(qi.name, self.available, 9)
		with self.assertRaises(frappe.ValidationError):
			receiving.prepare_putaway(qi.name, self.quarantine, 4)
		first = receiving.prepare_putaway(qi.name, self.available, 3)
		self.assertEqual(receiving.prepare_putaway(qi.name, self.available, 3), first)
		release = frappe.get_doc("Stock Entry", first)
		self.assertEqual(self.ledger_count(release), 0)
		self.assertEqual([r.qty for r in release.items], [3, 2])
		release.update(dict(set_posting_time=1, posting_time="11:00:00"))
		release.submit()
		self.drafts(qi, expected=0)
		self.assertEqual(receiving.get_next_step(qi.doctype, qi.name)["accepted_qty"], 5)
		second = receiving.prepare_putaway(qi.name, self.available, 5)
		last = frappe.get_doc("Stock Entry", second)
		last.update(dict(set_posting_time=1, posting_time="11:05:00"))
		last.submit()
		self.assertFalse(receiving.get_next_step(qi.doctype, qi.name).get("needs_destination"))
		self.assertFalse(order.reload().items[0].warehouse)
		last.cancel()
		self.assertEqual(receiving.get_next_step(qi.doctype, qi.name)["accepted_qty"], 5)

	def test_missing_release_destination_keeps_submitted_inspection(self):
		self.enable()
		order = self.order(warehouse=self.quarantine)
		notice = rollout.historical_notice(order, automatic=True)
		self.confirm_notice(notice, (10,))
		receipt = self.submit_receipt(self.drafts(notice)[0])
		inspection = self.complete_inspection(self.drafts(receipt)[0], 10)
		receiving.process(inspection.doctype, inspection.name)
		step = receiving.get_next_step(inspection.doctype, inspection.name)
		self.assertIn("destination warehouse", step["issue"])
		self.assertEqual(step["drafts"], [])
		self.assertEqual(inspection.reload().docstatus, 1)
		fallback = quality.make_release(inspection.name, 10, accepted_warehouse=self.available)
		self.assertEqual(fallback["items"][0]["t_warehouse"], self.available)

	def test_unlinked_receipt_draft_is_preserved_and_cannot_take_noticed_qty(self):
		self.enable()
		order = self.order()
		notice = rollout.historical_notice(order, automatic=True)
		direct = frappe.get_doc(quality.make_quarantine_receipt(purchase_order=order.name)).insert()
		self.confirm_notice(notice, (6,))
		receiving.process(notice.doctype, notice.name)
		step = receiving.get_next_step(notice.doctype, notice.name)
		self.assertIn("direct purchase receipt draft", step["issue"])
		self.assertEqual(step["drafts"], [])
		self.assertEqual(direct.reload().items[0].qty, 10)
		with self.assertRaisesRegex(frappe.ValidationError, "already receive against notices"):
			self.submit_receipt(direct)
		self.assertEqual(direct.reload().docstatus, 0)
		direct.delete()
		self.assertEqual(self.drafts(notice)[0].items[0].qty, 6)

	def test_order_receipt_buttons_reuse_the_arrival_draft(self):
		from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt as native_map

		self.enable()
		order = self.order((20,))
		notice = self.confirm_notice(rollout.historical_notice(order, automatic=True), (6,))
		receipt = self.drafts(notice)[0]
		self.assertEqual(quality.make_quarantine_receipt(purchase_order=order.name)["name"], receipt.name)
		self.assertEqual(make_purchase_receipt(order.name).name, receipt.name)
		separate = native_map(order.name)
		separate.items[0].qty = separate.items[0].received_qty = 6
		with self.assertRaisesRegex(frappe.ValidationError, "already receive against notices"):
			separate.insert()
		self.submit_receipt(receipt)
		self.assertEqual(order.reload().items[0].received_qty, 6)

	def test_legacy_receipt_stays_on_its_notice_when_automation_stops(self):
		from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt as native_map

		self.enable()
		order = self.order()
		notice = self.confirm_notice(rollout.historical_notice(order, automatic=True), (6,))
		draft = self.drafts(notice)[0]
		self.enable(0)
		with self.assertRaisesRegex(frappe.ValidationError, "quarantine"):
			self.disable_quarantine()
		for origin in ({"purchase_order": order.name}, {"receiving_notice": notice.name}):
			self.assertEqual(quality.make_quarantine_receipt(**origin)["name"], draft.name)
		self.assertEqual(make_purchase_receipt(order.name).name, draft.name)
		with self.assertRaisesRegex(frappe.ValidationError, "already receive against notices"):
			native_map(order.name).insert()
		self.assertEqual(order.reload().per_received, 0)
		self.assertEqual(self.ledger_count(draft), 0)
		self.submit_receipt(draft)
		self.assertEqual(notice.reload().status, "Received")
		self.assertEqual(order.reload().items[0].received_qty, 6)
		self.assertEqual(self.drafts(draft)[0].custom_inspection_qty, 6)
		remaining = frappe.get_doc(quality.make_quarantine_receipt(purchase_order=order.name))
		self.assertFalse(remaining.custom_receiving_notice)
		self.assertEqual(remaining.items[0].qty, 4)
		self.submit_receipt(remaining.insert())
		self.assertEqual(order.reload().per_received, 100)

	def test_manual_balance_cannot_repeat_a_supplier_delivery_on_the_same_line(self):
		self.enable()
		order = self.order((20, 3))
		notice = self.confirm_notice(rollout.historical_notice(order, automatic=True), (6, 0))
		self.submit_receipt(self.drafts(notice)[0])

		def manual(line):
			doc = frappe.get_doc(quality.make_quarantine_receipt(purchase_order=order.name))
			doc.set("items", [row for row in doc.items if row.purchase_order_item == order.items[line].name])
			doc.items[0].qty = doc.items[0].received_qty = 3
			doc.supplier_delivery_note = "QA-SAME-DELIVERY"
			return doc.insert()

		self.submit_receipt(manual(0))
		self.submit_receipt(manual(1))
		duplicate = manual(0)
		for enabled in (True, False):
			if not enabled:
				self.enable(0)
			duplicate.reload()
			duplicate.supplier_delivery_note = " QA-SAME-DELIVERY "
			with self.assertRaisesRegex(frappe.ValidationError, "has a submitted receipt"):
				self.submit_receipt(duplicate)
			self.assertEqual(self.ledger_count(duplicate), 0)
			self.assertEqual([row.received_qty for row in order.reload().items], [9, 3])
		duplicate.reload()
		duplicate.supplier_delivery_note = "QA-NEXT-DELIVERY"
		self.submit_receipt(duplicate)
		self.assertEqual(order.reload().items[0].received_qty, 12)

	def test_supplier_delivery_note_cannot_be_booked_under_two_sources(self):
		self.enable()
		order = self.order((20,))
		notice = rollout.historical_notice(order, automatic=True)
		direct = frappe.get_doc(quality.make_quarantine_receipt(purchase_order=order.name))
		direct.items[0].qty = direct.items[0].received_qty = 6
		direct.supplier_delivery_note = "QA-ARRIVAL-01"
		self.submit_receipt(direct.insert())
		self.confirm_notice(notice, (6,))
		receipt = self.drafts(notice)[0]
		receipt.supplier_delivery_note = direct.supplier_delivery_note
		with self.assertRaisesRegex(frappe.ValidationError, "has a submitted receipt"):
			self.submit_receipt(receipt)
		self.assertEqual(order.reload().items[0].received_qty, 6)
		self.assertEqual(self.ledger_count(receipt), 0)
		receipt.reload()
		receipt.supplier_delivery_note = "QA-ARRIVAL-02"
		self.submit_receipt(receipt)
		self.assertEqual(order.reload().items[0].received_qty, 12)

	def run_queued_receiving(self):
		for call in frappe.enqueue.call_args_list[:]:
			if call.args and call.args[0] is receiving.process:
				self.assertTrue(call.kwargs["enqueue_after_commit"])
				receiving.process(call.kwargs["doctype"], call.kwargs["name"])
		frappe.enqueue.reset_mock()

	def test_partial_submissions_prepare_each_remaining_draft(self):
		self.enable()
		order = self.order()
		notice = self.confirm_notice(rollout.historical_notice(order, automatic=True), (6,))
		receipt = self.drafts(notice)[0]
		frappe.enqueue.reset_mock()
		receipt.items[0].qty = receipt.items[0].received_qty = 4
		self.submit_receipt(receipt)
		self.run_queued_receiving()
		next_step = receiving.get_next_step(notice.doctype, notice.name)
		remainder = frappe.get_doc(receiving.RECEIPT, next_step["drafts"][0])
		self.assertEqual(remainder.items[0].qty, 2)
		inspection = frappe.get_doc(
			receiving.INSPECTION, receiving.get_next_step(receipt.doctype, receipt.name)["drafts"][0]
		)
		inspection.custom_inspection_qty = inspection.sample_size = 2
		self.complete_inspection(inspection, 2)
		self.run_queued_receiving()
		remainder = frappe.get_doc(
			receiving.INSPECTION, receiving.get_next_step(receipt.doctype, receipt.name)["drafts"][0]
		)
		self.assertEqual(remainder.custom_inspection_qty, 2)
		release = frappe.get_doc(
			receiving.TRANSFER, receiving.get_next_step(inspection.doctype, inspection.name)["drafts"][0]
		)
		release.items[0].qty = 1
		release.set_posting_time = 1
		release.posting_time = "11:00:00"
		release.submit()
		self.run_queued_receiving()
		remainder = frappe.get_doc(
			receiving.TRANSFER, receiving.get_next_step(inspection.doctype, inspection.name)["drafts"][0]
		)
		self.assertEqual(remainder.items[0].qty, 1)

	def test_order_lock_precedes_notice_lock_on_both_submit_paths(self):
		self.enable()
		order = self.order()
		notice = self.confirm_notice(rollout.historical_notice(order, automatic=True), (6,))
		receipt = self.drafts(notice)[0]
		second = rollout.historical_notice(order, automatic=True)
		sql = frappe.db.sql
		for submit in (lambda: self.confirm_notice(second, (4,)), lambda: self.submit_receipt(receipt)):
			locks = []

			def record(query, *args, **kwargs):
				statement = str(query).lower().replace('"', "`")
				if "for update" in statement:
					for doctype in ("Purchase Order", receiving.NOTICE, receiving.RECEIPT):
						if f"from `tab{doctype.lower()}`" in statement:
							locks.append(doctype)
				return sql(query, *args, **kwargs)

			with patch.object(frappe.db, "sql", side_effect=record):
				submit()
			self.assertEqual(locks[0], "Purchase Order", locks)
			self.assertIn(receiving.NOTICE, locks)

	def test_other_stock_receipt_can_keep_separate_release_drafts(self):
		self.enable()
		receipt = self.fixture.receive(5, posting_time="09:15:00")
		inspection = self.fixture.inspect(receipt, 5, 5)
		for qty in (1, 2):
			frappe.get_doc(quality.make_release(inspection.name, qty, accepted_warehouse=self.available)).insert()
		self.assertEqual(frappe.db.count(receiving.TRANSFER, {"custom_quality_inspection": inspection.name}), 2)

	def test_cancelled_source_draft_is_excluded_from_buyers_unread_list(self):
		self.enable()
		order = self.order()
		buyer = self.make_user("Purchase User")
		frappe.db.set_value(order.doctype, order.name, "owner", buyer)
		frappe.db.set_value("Supplier", order.supplier, "custom_responsible_buyer", buyer)
		notice = rollout.historical_notice(order, automatic=True)
		frappe.set_user(buyer)
		self.assertEqual(get_unread_auto_draft_names(notice.doctype, [notice.name]), [])
		frappe.set_user("Administrator")
		order.reload().cancel()
		frappe.set_user(buyer)
		self.assertEqual(get_unread_auto_draft_names(notice.doctype, [notice.name]), [])
		self.assertEqual(frappe.db.get_value(notice.doctype, notice.name, "docstatus"), 0)

	def test_batch_can_be_selected_on_the_release_draft(self):
		self.enable()
		frappe.db.set_single_value("Stock Settings", "enable_serial_and_batch_no_for_item", 1)
		frappe.clear_document_cache("Stock Settings", "Stock Settings")
		item = frappe.copy_doc(self.fixture.item)
		item.item_code = f"RECEIVING-BATCH-{frappe.generate_hash(length=8)}"
		item.has_batch_no = 1
		item.insert()
		batch = frappe.get_doc({
			"doctype": "Batch", "item": item.name, "batch_id": item.item_code,
		}).insert()
		order = self.order((2,), item=item.name)
		notice = rollout.historical_notice(order, automatic=True)
		self.confirm_notice(notice, (2,))
		receipt = self.drafts(notice)[0]
		receipt.items[0].use_serial_batch_fields = 1
		receipt.items[0].batch_no = batch.name
		self.submit_receipt(receipt)
		inspection = self.complete_inspection(self.drafts(receipt)[0], 2)
		release = self.drafts(inspection)[0]
		self.assertFalse(release.items[0].batch_no)
		self.assertFalse(release.items[0].serial_and_batch_bundle)
		with self.assertRaises(frappe.ValidationError):
			release.submit()
		release.reload()
		release.items[0].use_serial_batch_fields = 1
		release.items[0].batch_no = batch.name
		release.set_posting_time = 1
		release.posting_time = "11:00:00"
		release.submit()
		self.assertGreater(self.ledger_count(release), 0)

	def make_user(self, *roles):
		return frappe.get_doc({
			"doctype": "User", "email": f"purchase-drafts-{frappe.generate_hash(length=10)}@example.test",
			"first_name": "Purchase Draft QA", "send_welcome_email": 0,
			"roles": [{"role": role} for role in roles],
		}).insert().name

	def test_permissions_and_quality_unread_handoff(self):
		self.enable()
		order = self.order()
		buyer = self.make_user("Purchase User")
		warehouse = self.make_user("Stock User", "AKI Warehouse Scoped User", "AKI Warehouse Operator")
		inspector = self.make_user("Quality Manager", "AKI Quality Operator", "AKI Stock Reader")
		other_inspector = self.make_user("Quality Manager", "AKI Quality Operator", "AKI Stock Reader")
		restricted_inspector = self.make_user("Quality Manager", "AKI Quality Operator", "AKI Stock Reader")
		stranger = self.make_user("Sales User")
		frappe.db.set_value("Purchase Order", order.name, "owner", buyer)
		frappe.db.set_value("Supplier", order.supplier, "custom_responsible_buyer", buyer)
		for wh in self.fixture.warehouses.values():
			frappe.get_doc({
				"doctype": "User Permission", "user": warehouse, "allow": "Warehouse", "for_value": wh,
				"apply_to_all_doctypes": 1,
			}).insert()
		frappe.get_doc({
			"doctype": "User Permission", "user": restricted_inspector, "allow": "Warehouse",
			"for_value": self.available, "apply_to_all_doctypes": 1,
		}).insert()
		frappe.set_user(buyer)
		draft = self.drafts(order)[0]
		self.assertEqual(get_unread_auto_draft_names(draft.doctype, [draft.name]), [])
		frappe.set_user(warehouse)
		self.assertIn(draft.name, get_unread_auto_draft_names(draft.doctype, [draft.name]))
		receipt = self.submit_receipt(frappe.get_doc(draft.doctype, draft.name))
		frappe.set_user(inspector)
		inspection = self.drafts(receipt)[0]
		self.assertIn(inspection.name, get_unread_auto_draft_names(inspection.doctype, [inspection.name]))
		frappe.set_user(restricted_inspector)
		self.assertNotIn(inspection.name, get_unread_auto_draft_names(inspection.doctype, [inspection.name]))
		with self.assertRaises(frappe.PermissionError):
			receiving.claim_inspection(inspection.name)
		frappe.set_user(inspector)
		receiving.claim_inspection(inspection.name)
		receiving.claim_inspection(inspection.name)
		frappe.set_user(other_inspector)
		self.assertNotIn(inspection.name, get_unread_auto_draft_names(inspection.doctype, [inspection.name]))
		with self.assertRaises(frappe.PermissionError):
			receiving.claim_inspection(inspection.name)
		frappe.set_user(inspector)
		self.assertEqual(inspection.reload().inspected_by, inspector)
		self.complete_inspection(inspection, 10)
		frappe.set_user(stranger)
		self.assertNotIn(inspection.name, get_unread_auto_draft_names(inspection.doctype, [inspection.name]))
		with self.assertRaises(frappe.PermissionError):
			receiving.retry_next_step(order.doctype, order.name)

	def test_service_must_have_quality_inspection_permissions(self):
		user = self.make_user("Purchase User", "Stock User", "Delivery User", "Manufacturing User")
		self.assertFalse(receiving.service_ready(user))
		settings = get_settings(self.company)
		with self.assertRaises(frappe.ValidationError):
			save_settings(self.company, settings["modified"], {
				receiving.AUTO_RECEIVING: 1, "custom_aki_fulfilment_user": user,
			})
		self.assertFalse(frappe.db.get_value("Company", self.company, receiving.AUTO_RECEIVING))

	def test_supplier_address_permission_failure_and_scoped_retry(self):
		from frappe.share import add as share

		service = self.make_user("Purchase Manager", "Stock User", "Quality Manager", access_policy.ADMIN)
		save_settings(self.company, get_settings(self.company)["modified"], {
			receiving.AUTO_RECEIVING: 1, "custom_aki_fulfilment_user": service, "custom_aki_auto_delivery": 0,
		})
		supplier = self.fixture.supplier()
		country = frappe.defaults.get_global_default("country") or "China"
		if not (frappe.db.exists("Address Template", country) or frappe.db.exists("Address Template", {"is_default": 1})):
			frappe.get_doc({"doctype": "Address Template", "country": country, "is_default": 1}).insert()
		address = frappe.get_doc({
			"doctype": "Address", "address_title": "Receiving QA", "address_type": "Billing",
			"city": "QA", "address_line1": "Supplier QA", "country": country, "is_primary_address": 1,
			"links": [{"link_doctype": "Supplier", "link_name": supplier.name}],
		}).insert()
		order = self.order()
		self.assertEqual(order.supplier_address, address.name)
		self.assertFalse(address.has_permission("read", user=service))
		receiving.process(order.doctype, order.name)
		self.assertIn("supplier address", order.reload().get(receiving.ISSUE))
		self.assertFalse(receiving._draft_names(order))
		self.assertFalse(address.has_permission("read", user=service))
		share("Address", address.name, user=service, read=1, notify=0)
		receipt = self.drafts(order)[0]
		self.assertEqual(receipt.owner, service)
		self.assertEqual(self.ledger_count(receipt), 0)
		warehouse = self.make_user("Stock User", "AKI Warehouse Scoped User", "AKI Warehouse Operator")
		for dt, value in (("Company", self.company), ("Warehouse", self.available), ("Warehouse", self.quarantine),
			("Warehouse", self.fixture.warehouses["Rejected"])):
			frappe.get_doc({
				"doctype": "User Permission", "user": warehouse, "allow": dt, "for_value": value,
				"apply_to_all_doctypes": 1,
			}).insert()
		frappe.set_user(warehouse)

		def receipt_tasks(view):
			return fulfilment_tasks.get_list_steps(receipt.doctype, view, self.company, receipt.name)["tasks"]

		self.assertTrue(receipt.has_permission("submit"))
		self.assertFalse(address.has_permission("read"))
		self.assertNotIn(receipt.name, get_unread_auto_draft_names(receipt.doctype, [receipt.name]))
		self.assertFalse(mark_auto_draft_read(receipt.doctype, receipt.name, receipt.get(DRAFT_REVISION))["read"])
		self.assertFalse(receipt_tasks("actionable"))
		(blocked,) = receipt_tasks("blocked")
		self.assertEqual((blocked["stage"], blocked["action"]), ("receipt_address", "open"))
		self.assertIn("supplier address", blocked["issue"])
		self.assertNotIn(address.name, blocked["issue"])
		fulfilment_tasks.onload(receipt)
		self.assertTrue(receipt.get_onload("aki_receipt_address_blocked"))
		with self.assertRaisesRegex(frappe.PermissionError, "supplier address"):
			self.submit_receipt(frappe.get_doc(receipt.doctype, receipt.name))
		self.assertEqual(receipt.reload().docstatus, 0)
		self.assertEqual(self.ledger_count(receipt), 0)
		frappe.set_user("Administrator")
		share("Address", address.name, user=warehouse, read=1, notify=0)
		frappe.set_user(warehouse)
		self.assertIn(receipt.name, get_unread_auto_draft_names(receipt.doctype, [receipt.name]))
		self.assertFalse(receipt_tasks("blocked"))
		self.assertEqual(receipt_tasks("actionable")[0]["stage"], "review_receipt")
		fulfilment_tasks.onload(receipt)
		self.assertFalse(receipt.get_onload("aki_receipt_address_blocked"))
		self.submit_receipt(frappe.get_doc(receipt.doctype, receipt.name))
		self.assertEqual(self.ledger_count(receipt), 1)

	def test_company_wide_switch_rejects_service_scoped_to_individual_buyer(self):
		self.assertTrue(access_policy.enabled())
		user = self.make_user("Purchase User", "Stock User", "Quality Manager")
		self.assertTrue(all(frappe.has_permission(dt, action, user=user) for dt, action in receiving.SERVICE_PERMISSIONS))
		settings = get_settings(self.company)
		with self.assertRaisesRegex(frappe.ValidationError, "company-wide procurement access"):
			save_settings(self.company, settings["modified"], {
				receiving.AUTO_RECEIVING: 1, "custom_aki_fulfilment_user": user,
				"custom_aki_auto_delivery": 0,
			})
		self.assertFalse(frappe.db.get_value("Company", self.company, receiving.AUTO_RECEIVING))

	def test_company_scoped_service_with_cross_buyer_access_can_generate(self):
		service = self.make_user("Purchase User", "Stock User", "Quality Manager", access_policy.ADMIN)
		frappe.get_doc({
			"doctype": "User Permission", "user": service, "allow": "Company",
			"for_value": self.company, "apply_to_all_doctypes": 1,
		}).insert()
		settings = get_settings(self.company)
		save_settings(self.company, settings["modified"], {
			receiving.AUTO_RECEIVING: 1, "custom_aki_fulfilment_user": service, "custom_aki_auto_delivery": 0,
		})
		order = self.order()
		buyer = self.make_user("Purchase User")
		frappe.db.set_value(order.doctype, order.name, "owner", buyer)
		self.assertEqual(self.drafts(order)[0].owner, service)
