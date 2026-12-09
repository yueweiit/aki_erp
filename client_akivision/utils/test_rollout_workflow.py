"""Native-document inventory regression for the opt-in rollout."""
import unittest
from unittest.mock import patch

import frappe
from frappe.utils import today, add_days, getdate

from client_akivision.utils import automatic_delivery as auto
from client_akivision.utils import quality_release as quality
from client_akivision.utils.stock_entry_types import OTHER_RECEIPT_REASON


def setup_company():
	if not frappe.db.exists("Warehouse Type", "Transit"):
		frappe.get_doc({"doctype": "Warehouse Type", "name": "Transit"}).insert()
	suffix = frappe.generate_hash(length=5) if frappe.db.exists("Company", "AKI Rollout QA") else ""
	company = frappe.get_doc({"doctype": "Company", "company_name": "AKI Rollout QA" + suffix, "abbr": "ARQ" + suffix,
		"default_currency": "CNY", "country": "China", "create_chart_of_accounts_based_on": "Standard Template", "chart_of_accounts": "Standard"}).insert()
	year = getdate(today()).year
	if not frappe.db.exists("Fiscal Year", str(year)):
		frappe.get_doc({"doctype": "Fiscal Year", "year": str(year), "year_start_date": f"{year}-01-01", "year_end_date": f"{year}-12-31"}).insert()
	for purpose in ("Material Receipt", "Material Transfer", "Manufacture", "Material Issue"):
		if not frappe.db.exists("Stock Entry Type", purpose):
			frappe.get_doc({"doctype": "Stock Entry Type", "name": purpose, "purpose": purpose}).insert()
	warehouses = {}
	for stock_state in ("Available", "Quarantine", "Rejected"):
		wh = frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "Rollout " + stock_state,
			"company": company.name, "is_group": 0, "custom_aki_stock_state": stock_state}).insert()
		warehouses[stock_state] = wh.name
	return company, warehouses


class TestNativeRollout(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		frappe.set_user("Administrator")
		cls.queue_patch = patch("frappe.enqueue")
		cls.queue_patch.start()
		cls.company, cls.warehouses = setup_company()
		for field, value in {"enable_stock_reservation": 1, "allow_partial_reservation": 1,
			"allow_negative_stock": 0}.items():
			frappe.db.set_single_value("Stock Settings", field, value)
		frappe.clear_document_cache("Stock Settings", "Stock Settings")
		frappe.db.set_single_value("Selling Settings", "allow_against_multiple_purchase_orders", 1)
		frappe.clear_document_cache("Selling Settings", "Selling Settings")
		if not frappe.db.exists("UOM", "Nos"):
			frappe.get_doc({"doctype": "UOM", "uom_name": "Nos", "must_be_whole_number": 1}).insert()
		group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		if not group:
			group = frappe.get_doc({"doctype": "Item Group", "item_group_name": "Rollout Items",
				"parent_item_group": "All Item Groups"}).insert().name
		cls.item = frappe.get_doc({"doctype": "Item", "item_code": "ROLLOUT-QA-ITEM-" + cls.company.abbr, "item_name": "Rollout QA",
			"item_group": group, "stock_uom": "Nos", "is_stock_item": 1, "is_sales_item": 1,
			"custom_internal_model": "ROLLOUT-QA-INTERNAL", "custom_external_model": "ROLLOUT-QA-EXTERNAL",
			"custom_product_name": "Rollout QA"}).insert()
		if not frappe.db.exists("Customer Group", "All Customer Groups"):
			frappe.get_doc({"doctype": "Customer Group", "customer_group_name": "All Customer Groups", "is_group": 1}).insert()
		if not frappe.db.exists("Territory", "All Territories"):
			frappe.get_doc({"doctype": "Territory", "territory_name": "All Territories", "is_group": 1}).insert()
		if not frappe.db.exists("Customer Group", "Rollout Customers"):
			frappe.get_doc({"doctype": "Customer Group", "customer_group_name": "Rollout Customers", "parent_customer_group": "All Customer Groups", "is_group": 0}).insert()
		if not frappe.db.exists("Territory", "Rollout Territory"):
			frappe.get_doc({"doctype": "Territory", "territory_name": "Rollout Territory", "parent_territory": "All Territories", "is_group": 0}).insert()
		group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name") or "All Customer Groups"
		territory = frappe.db.get_value("Territory", {"is_group": 0}, "name") or "All Territories"
		cls.customer = frappe.get_doc({"doctype": "Customer", "customer_name": "Rollout QA Customer",
			"custom_customer_code": "ROLLOUT-QA-CUSTOMER-" + cls.company.abbr, "customer_type": "Company",
			"customer_group": group, "territory": territory}).insert()
		if not frappe.db.exists("Price List", "Rollout Selling"):
			frappe.get_doc({"doctype": "Price List", "price_list_name": "Rollout Selling", "currency": "CNY", "selling": 1}).insert()
		cls.company.update({"custom_aki_quality_hold": 1, "custom_aki_auto_delivery": 1,
			"custom_aki_quarantine_warehouse": cls.warehouses["Quarantine"],
			"custom_aki_rejected_warehouse": cls.warehouses["Rejected"], "custom_aki_fulfilment_user": "Administrator"})
		cls.company.save()

	@classmethod
	def tearDownClass(cls):
		cls.queue_patch.stop()
		frappe.db.rollback()
		frappe.clear_cache()

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.savepoint("native_rollout_case")
		frappe.flags.warehouse_account_map = {}

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="native_rollout_case")
		frappe.clear_cache()

	def receive(self, qty, *, posting_time=None):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
		entry = make_stock_entry(item_code=self.item.name, qty=qty, to_warehouse=self.warehouses["Quarantine"],
			company=self.company.name, rate=20, do_not_save=True)
		entry.stock_entry_type = "Material Receipt"
		if posting_time:
			entry.update(dict(set_posting_time=1, posting_time=posting_time))
		entry.insert(); entry.submit()
		return entry

	def inspect(self, receipt, qty, accepted):
		data = quality.make_inspection("Stock Entry", receipt.name, receipt.items[0].name)
		qi = frappe.get_doc(data)
		qi.custom_inspection_qty = qty
		qi.custom_accepted_qty = accepted
		qi.custom_rejected_qty = qty - accepted
		qi.custom_rejection_reason = "QA rejected sample" if qty > accepted else ""
		qi.insert(); qi.submit()
		return qi

	def release(self, qi, qty, *, posting_time=None):
		doc = frappe.get_doc(quality.make_release(qi.name, qty, accepted_warehouse=self.warehouses["Available"]))
		if posting_time:
			doc.update(dict(set_posting_time=1, posting_time=posting_time))
		doc.insert(); doc.submit()
		return doc

	def order(self, qty, **values):
		doc = frappe.get_doc({"doctype": "Sales Order", "customer": self.customer.name,
			"company": self.company.name, "currency": "CNY", "conversion_rate": 1, "selling_price_list": "Rollout Selling",
			"transaction_date": today(), "delivery_date": add_days(today(), 7), "po_no": "QA-PO",
			"items": [{"item_code": self.item.name, "qty": qty, "rate": 100, "warehouse": self.warehouses["Available"],
				"delivery_date": add_days(today(), 7)}]})
		doc.update(values)
		doc.insert(); doc.submit()
		return doc

	def production_bom(self):
		raw = frappe.get_doc({"doctype": "Item", "item_code": "ROLLOUT-REVIEW-RAW",
			"item_name": "Review raw material", "item_group": self.item.item_group,
			"stock_uom": "Nos", "is_stock_item": 1, "valuation_rate": 20,
			"custom_internal_model": "REVIEW-RAW-IN", "custom_external_model": "REVIEW-RAW-OUT",
			"custom_product_name": "Review raw material"}).insert()
		bom = frappe.get_doc({"doctype": "BOM", "item": self.item.name, "quantity": 1,
			"company": self.company.name, "currency": "CNY", "conversion_rate": 1,
			"rm_cost_as_per": "Valuation Rate", "items": [{"item_code": raw.name,
				"qty": 1, "uom": "Nos", "stock_uom": "Nos", "rate": 20}]}).insert()
		bom.submit()
		frappe.db.set_value("Item", self.item.name, "default_bom", bom.name)
		frappe.clear_document_cache("Item", self.item.name)
		return bom

	def test_other_receipt_uses_native_ledger_and_quarantine(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		entry = make_stock_entry(item_code=self.item.name, qty=2, to_warehouse=self.warehouses["Available"],
			company=self.company.name, rate=20, do_not_save=True)
		entry.update({"purpose": "Material Issue", "is_return": 1, "custom_stock_direction": "入库",
			"custom_stock_reason": OTHER_RECEIPT_REASON, "remarks": "Warehouse handover"})
		entry.insert()
		self.assertFalse(frappe.db.exists("Stock Ledger Entry", {"voucher_type": "Stock Entry", "voucher_no": entry.name}))
		entry.submit()

		self.assertEqual(entry.stock_entry_type, OTHER_RECEIPT_REASON)
		self.assertEqual(entry.purpose, "Material Receipt")
		self.assertFalse(entry.is_return)
		self.assertEqual(entry.remarks, "Warehouse handover")
		self.assertEqual(entry.custom_aki_quarantine_receipt, 1)
		self.assertFalse(entry.work_order)
		ledger = frappe.get_all("Stock Ledger Entry", filters={"voucher_type": "Stock Entry", "voucher_no": entry.name},
			fields=["warehouse", "actual_qty"])
		self.assertEqual(ledger, [{"warehouse": self.warehouses["Quarantine"], "actual_qty": 2}])

	def test_other_receipt_inherits_header_warehouse_and_can_be_released(self):
		entry = frappe.new_doc("Stock Entry", company=self.company.name, stock_entry_type=OTHER_RECEIPT_REASON,
			to_warehouse=self.warehouses["Available"], remarks="Warehouse handover")
		entry.append("items", {"item_code": self.item.name, "qty": 2, "basic_rate": 20})
		entry.insert()
		self.assertEqual(entry.items[0].t_warehouse, self.warehouses["Quarantine"])
		entry.submit()
		qi = self.inspect(entry, 2, 2)
		release = self.release(qi, 2)
		self.assertEqual(release.purpose, "Material Transfer")
		self.assertEqual(release.docstatus, 1)
		self.assertEqual(release.items[0].t_warehouse, self.warehouses["Available"])

	def test_quarantine_cannot_be_used_without_inspection(self):
		receipt = self.receive(10)
		self.assertEqual(receipt.docstatus, 1)
		self.assertEqual(receipt.custom_aki_quarantine_receipt, 1)
		with self.assertRaises(frappe.ValidationError):
			entry = frappe.get_doc({"doctype": "Stock Entry", "purpose": "Material Transfer", "company": self.company.name,
				"items": [{"item_code": self.item.name, "qty": 1, "transfer_qty": 1,
				"s_warehouse": self.warehouses["Quarantine"], "t_warehouse": self.warehouses["Available"]}]})
			quality.validate_transfer(entry)

	def test_partial_quality_release_and_repeated_release(self):
		receipt = self.receive(10)
		qi = self.inspect(receipt, 10, 6)
		self.release(qi, 4)
		self.release(qi, 2)
		with self.assertRaises(frappe.ValidationError): self.release(qi, 1)
		with self.assertRaises(frappe.ValidationError): quality.before_cancel(qi)

	def test_reconciliation_replans_pending_sales_only_for_available_gains(self):
		def reconciliation(warehouse, qty, rate, posting_time, purpose="Stock Reconciliation"):
			doc = frappe.new_doc("Stock Reconciliation", company=self.company.name, purpose=purpose)
			doc.update(dict(set_posting_time=1, posting_time=posting_time))
			if purpose == "Opening Stock":
				doc.expense_account = frappe.db.get_value("Account",
					{"company": self.company.name, "account_type": "Temporary", "is_group": 0}, "name")
			doc.append("items", {"item_code": self.item.name, "warehouse": warehouse, "qty": qty, "valuation_rate": rate})
			return doc

		order = self.order(3)
		self.assertTrue(auto.process(order.name)["draft"])
		available = self.warehouses["Available"]
		job = "client_akivision.utils.automatic_delivery.replan_items"
		with patch("frappe.enqueue") as enqueue:
			opening = reconciliation(available, 5, 20, "00:00:01", purpose="Opening Stock").insert()
			self.assertFalse(any(call.args and call.args[0] == job for call in enqueue.call_args_list))
			opening.submit()
			enqueue.assert_any_call(job, company=self.company.name, items=[self.item.name], enqueue_after_commit=True, queue="short")
			enqueue.reset_mock()
			reconciliation(available, 5, 21, "00:00:02").insert().submit()
			reconciliation(available, 4, 21, "00:00:03").insert().submit()
			reconciliation(self.warehouses["Quarantine"], 2, 20, "00:00:04").insert().submit()
			self.assertFalse(any(call.args and call.args[0] == job for call in enqueue.call_args_list))
			reconciliation(available, 6, 21, "00:00:05").insert().submit()
			enqueue.assert_any_call(job, company=self.company.name, items=[self.item.name], enqueue_after_commit=True, queue="short")
			auto.replan_items(self.company.name, [self.item.name])
			enqueue.assert_any_call("client_akivision.utils.automatic_delivery.process", sales_order=order.name,
				enqueue_after_commit=True, queue="short")
		self.assertTrue(auto.process(order.name)["delivery_note"])
		self.assertEqual(order.reload().items[0].delivered_qty, 3)

	def test_partial_delivery_replenishment_and_idempotency(self):
		receipt = self.receive(10)
		qi = self.inspect(receipt, 10, 10)
		self.release(qi, 6)
		order = self.order(10)
		result = auto.process(order.name)
		self.assertTrue(result["delivery_note"])
		self.assertTrue(result["draft"])
		order.reload(); self.assertEqual(order.items[0].delivered_qty, 6)
		self.assertEqual(frappe.get_doc("Delivery Note", result["draft"]).items[0].qty, 4)
		again = auto.process(order.name)
		self.assertFalse(again["delivery_note"])
		self.release(qi, 4)
		final = auto.process(order.name)
		self.assertEqual(final["delivery_note"], result["draft"])
		order.reload(); self.assertEqual(order.items[0].delivered_qty, 10)
		self.assertFalse(auto.process(order.name)["delivery_note"])
		from erpnext.stock.utils import get_stock_balance
		self.assertEqual(get_stock_balance(self.item.name, self.warehouses["Available"]), 0)
		auto.confirm_dispatch(final["delivery_note"])
		auto.confirm_dispatch(final["delivery_note"])
		self.assertEqual(get_stock_balance(self.item.name, self.warehouses["Available"]), 0)

	def test_no_stock_produces_draft(self):
		order = self.order(10)
		result = auto.process(order.name)
		self.assertIsNone(result["delivery_note"])
		self.assertTrue(result["draft"])
		self.assertTrue(result["issues"])
		order.reload();self.assertEqual(order.items[0].delivered_qty, 0)

	def test_manual_draft_is_preserved_and_held_orders_stop(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
		order = self.order(10)
		manual = make_delivery_note(order.name); manual.insert()
		result = auto.process(order.name)
		self.assertTrue(result["issues"])
		self.assertIsNone(result["delivery_note"])
		self.assertEqual(frappe.get_doc("Delivery Note", manual.name).items[0].qty, 10)
		frappe.db.set_value("Sales Order", order.name, "status", "On Hold")
		self.assertTrue(auto.process(order.name)["skipped"])

	def test_manual_draft_does_not_replace_stock_or_block_production(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
		self.production_bom()
		receipt = self.receive(6); qi = self.inspect(receipt, 6, 6); self.release(qi, 6)
		order = self.order(10)
		manual = make_delivery_note(order.name); manual.insert()
		original = frappe.get_doc("Delivery Note", manual.name).as_dict()
		result = auto.process(order.name)
		self.assertEqual(len(result["work_orders"]), 1)
		self.assertEqual(frappe.get_doc("Work Order", result["work_orders"][0]).qty, 4)
		self.assertEqual(frappe.get_doc("Delivery Note", manual.name).as_dict(), original)
		self.assertFalse(auto.reserved(order, order.items[0]))
		self.assertFalse(auto.process(order.name)["work_orders"])
		self.assertEqual(frappe.db.count("ToDo", {"reference_type": "Sales Order",
			"reference_name": order.name, "custom_aki_warehouse_task": 1}), 1)

	def test_manual_draft_planning_shares_stock_across_duplicate_item_rows(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
		frappe.db.set_single_value("Selling Settings", "allow_multiple_items", 1)
		frappe.clear_document_cache("Selling Settings", "Selling Settings")
		self.production_bom()
		receipt = self.receive(6); qi = self.inspect(receipt, 6, 6); self.release(qi, 6)
		rows = [{"item_code": self.item.name, "qty": 5, "rate": 100,
			"warehouse": self.warehouses["Available"], "delivery_date": add_days(today(), 7)} for _ in range(2)]
		order = self.order(10, items=rows)
		make_delivery_note(order.name).insert()
		result = auto.process(order.name)
		self.assertEqual(len(result["work_orders"]), 1)
		wo = frappe.get_doc("Work Order", result["work_orders"][0])
		self.assertEqual((wo.sales_order_item, wo.qty), (order.items[1].name, 4))

	def test_manual_work_order_and_header_only_history_are_counted_on_replan(self):
		from client_akivision.utils.customer_order_reference import REF_INPUT

		bom = self.production_bom()
		order = self.order(10)
		work = frappe.get_doc({
			"doctype": "Work Order", "production_item": self.item.name, "qty": 4,
			"company": self.company.name, "bom_no": bom.name, "fg_warehouse": self.warehouses["Available"],
			"sales_order": order.name, REF_INPUT: order.po_no,
		}).insert()
		self.assertEqual(work.sales_order_item, order.items[0].name)
		result = auto.process(order.name)
		self.assertEqual(len(result["work_orders"]), 1)
		self.assertEqual(frappe.db.get_value("Work Order", result["work_orders"][0], "qty"), 6)
		# Simulate a draft imported under the previous header-only format.
		frappe.db.set_value("Work Order", work.name, {"sales_order_item": None, "custom_aki_manual_sales_link": 0})
		self.assertFalse(auto.process(order.name)["work_orders"])

	def test_ambiguous_legacy_work_order_pauses_automatic_production(self):
		frappe.db.set_single_value("Selling Settings", "allow_multiple_items", 1)
		frappe.clear_document_cache("Selling Settings", "Selling Settings")
		bom = self.production_bom()
		rows = [{"item_code": self.item.name, "qty": qty, "rate": 100, "warehouse": self.warehouses["Available"],
			"delivery_date": add_days(today(), 7)} for qty in (4, 6)]
		order = self.order(10, items=rows)
		manual = frappe.get_doc({
			"doctype": "Work Order", "production_item": self.item.name, "qty": 4,
			"company": self.company.name, "bom_no": bom.name, "fg_warehouse": self.warehouses["Available"],
			"sales_order": order.name, "sales_order_item": order.items[0].name,
		}).insert()
		frappe.db.set_value("Work Order", manual.name, "sales_order_item", None)
		result = auto.process(order.name)
		self.assertFalse(result["work_orders"])
		self.assertTrue(any(self.item.name in message for message in result["issues"]))

	def test_native_hold_and_close_cancel_pending_tasks_and_reuse_on_replan(self):
		from erpnext.selling.doctype.sales_order.sales_order import update_status
		order = self.order(10)
		result = auto.process(order.name)
		filters = {"reference_type": "Delivery Note", "reference_name": result["draft"], "custom_aki_warehouse_task": 1}
		task = frappe.db.get_value("ToDo", filters, "name")
		for status in ("On Hold", "Closed"):
			update_status(status, order.name)
			self.assertEqual(frappe.db.get_value("ToDo", task, "status"), "Cancelled")
			self.assertTrue(auto.process(order.name)["skipped"])
			update_status("Draft", order.name)
			self.assertEqual(auto.process(order.name)["draft"], result["draft"])
			self.assertEqual(frappe.db.get_value("ToDo", task, "status"), "Open")
			self.assertEqual(frappe.db.count("ToDo", filters), 1)

	def test_native_hold_cancels_manual_draft_review_task(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note, update_status
		order = self.order(10); make_delivery_note(order.name).insert()
		auto.process(order.name)
		update_status("On Hold", order.name)
		self.assertEqual(frappe.db.get_value("ToDo", {"reference_type": "Sales Order",
			"reference_name": order.name, "custom_aki_warehouse_task": 1}, "status"), "Cancelled")

	def test_manual_completion_closes_order_review_task_on_replan(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
		order = self.order(10)
		manual = make_delivery_note(order.name); manual.insert()
		auto.process(order.name)
		task = frappe.db.get_value("ToDo", {"reference_type": "Sales Order", "reference_name": order.name,
			"custom_aki_warehouse_task": 1}, "name")
		self.assertEqual(frappe.db.get_value("ToDo", task, "status"), "Open")
		receipt = self.receive(10); qi = self.inspect(receipt, 10, 10); self.release(qi, 10)
		manual.reload(); manual.submit()
		result = auto.process(order.name)
		self.assertIsNone(result["delivery_note"])
		self.assertEqual(frappe.db.get_value("ToDo", task, "status"), "Closed")

	def test_customer_order_required_and_split_orders_allowed(self):
		first, second = self.order(2), self.order(3)
		self.assertNotEqual(first.name, second.name)
		self.assertEqual(first.po_no, second.po_no)
		new = frappe.copy_doc(first); new.po_no = ""; new.docstatus = 0
		new.insert()
		with self.assertRaises(frappe.ValidationError): new.submit()

	def test_full_delivery_and_cancellation_pause(self):
		receipt = self.receive(10); qi = self.inspect(receipt, 10, 10); self.release(qi, 10)
		order = self.order(10)
		result = auto.process(order.name)
		self.assertIsNone(result["draft"])
		delivery = frappe.get_doc("Delivery Note", result["delivery_note"])
		delivery.cancel()
		order.reload()
		self.assertTrue(order.custom_aki_fulfilment_paused)
		self.assertTrue(auto.process(order.name)["skipped"])
		self.assertEqual(order.items[0].delivered_qty, 0)

	def test_manual_delivery_cancellation_requires_explicit_resume(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
		receipt = self.receive(2); qi = self.inspect(receipt, 2, 2); self.release(qi, 2)
		order = self.order(2)
		manual = make_delivery_note(order.name); manual.insert(); manual.submit(); manual.cancel()
		order.reload()
		self.assertTrue(order.custom_aki_fulfilment_paused)
		self.assertEqual(order.items[0].delivered_qty, 0)
		self.assertTrue(auto.process(order.name)["skipped"])
		self.assertTrue(auto.resume(order.name)["queued"])
		result = auto.process(order.name)
		self.assertTrue(result["delivery_note"])
		order.reload(); self.assertEqual(order.items[0].delivered_qty, 2)

	def test_manual_cancellation_keeps_disabled_company_legacy_flow(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
		receipt = self.receive(2); qi = self.inspect(receipt, 2, 2); self.release(qi, 2)
		order = self.order(2)
		manual = make_delivery_note(order.name); manual.insert(); manual.submit()
		company = frappe.get_doc("Company", self.company.name)
		company.custom_aki_auto_delivery = 0; company.save()
		manual.cancel(); order.reload()
		self.assertFalse(order.custom_aki_fulfilment_paused)

	def test_native_return_does_not_copy_dispatch_confirmation(self):
		from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return
		receipt = self.receive(2); qi = self.inspect(receipt, 2, 2); self.release(qi, 2)
		order = self.order(2); result = auto.process(order.name)
		auto.confirm_dispatch(result["delivery_note"])
		returned = make_sales_return(result["delivery_note"])
		self.assertFalse(returned.custom_auto_fulfilment)
		self.assertFalse(returned.custom_aki_dispatch_status)
		returned.insert(); returned.submit()
		order.reload()
		self.assertTrue(order.custom_aki_fulfilment_paused)
		self.assertTrue(auto.process(order.name)["skipped"])

	def test_posting_failure_retains_full_draft_and_reservation(self):
		from erpnext.stock.doctype.delivery_note.delivery_note import DeliveryNote
		receipt = self.receive(6); qi = self.inspect(receipt, 6, 6); self.release(qi, 6)
		order = self.order(10)
		with patch.object(DeliveryNote, "submit", side_effect=frappe.ValidationError("QA simulated credit block")):
			result = auto.process(order.name)
		self.assertTrue(result["issues"])
		order.reload(); self.assertEqual(order.items[0].delivered_qty, 0)
		self.assertTrue(order.custom_aki_fulfilment_paused)
		drafts = auto.drafts(order)
		self.assertEqual(len(drafts), 1)
		self.assertEqual(frappe.get_doc("Delivery Note", drafts[0].name).items[0].qty, 10)
		self.assertEqual(sum(r.qty for r in auto.reserved(order, order.items[0])), 6)

	def isolated_fulfilment_service(self):
		# Restrict operator selection to this test's fixtures. tearDown rolls these
		# role rows back together with the users, permissions and business documents.
		frappe.db.delete("Has Role", {"parenttype": "User", "role": ["in", ["Stock User", "Stock Manager"]]})
		user = frappe.get_doc({"doctype": "User", "email": "rollout-service-" + frappe.generate_hash(length=8) + "@example.invalid",
			"first_name": "Rollout service", "user_type": "System User", "send_welcome_email": 0,
			"roles": [{"role": role} for role in ("AKI Business Administrator", "AKI Cost Viewer",
				"Stock User", "Sales User", "Manufacturing User", "Accounts Manager")]}).insert()
		self.assertNotIn("System Manager", frappe.get_roles(user.name))
		frappe.db.set_value("Company", self.company.name, "custom_aki_fulfilment_user", user.name)
		frappe.clear_document_cache("Company", self.company.name)
		return user

	def test_service_user_can_assign_warehouse_tasks_without_system_manager(self):
		user = self.isolated_fulfilment_service()
		operator = frappe.get_doc({"doctype": "User", "email": "rollout-warehouse-" + frappe.generate_hash(length=8) + "@example.invalid",
			"first_name": "Rollout warehouse", "user_type": "System User", "send_welcome_email": 0,
			"roles": [{"role": role} for role in ("Stock User", "AKI Warehouse Scoped User")]}).insert()
		frappe.get_doc({"doctype": "Has Role", "parent": "Administrator", "parenttype": "User",
			"parentfield": "roles", "role": "Stock User"}).db_insert()
		for doctype, name in (("Company", self.company.name), ("Warehouse", self.warehouses["Available"])):
			frappe.get_doc({"doctype": "User Permission", "user": operator.name, "allow": doctype,
				"for_value": name, "apply_to_all_doctypes": 1}).insert()
		receipt = self.receive(1); qi = self.inspect(receipt, 1, 1); self.release(qi, 1)
		order = self.order(2)
		result = auto.process(order.name)
		self.assertTrue(result["delivery_note"])
		self.assertTrue(result["draft"])
		for name in (result["delivery_note"], result["draft"]):
			task = frappe.get_doc("ToDo", {"reference_type": "Delivery Note", "reference_name": name,
				"custom_aki_warehouse_task": 1})
			self.assertEqual(task.assigned_by, user.name)
			self.assertEqual(task.allocated_to, operator.name)
			self.assertTrue(frappe.has_permission("ToDo", "write", doc=task, user=user.name))
			self.assertTrue(frappe.has_permission("ToDo", "read", doc=task, user=operator.name))
		self.assertFalse(auto.process(order.name)["delivery_note"])
		self.assertEqual(frappe.db.count("ToDo", {"reference_type": "Delivery Note",
			"reference_name": ["in", [result["delivery_note"], result["draft"]]], "custom_aki_warehouse_task": 1}), 2)

	def test_warehouse_tasks_fall_back_to_service_user_without_other_operators(self):
		user = self.isolated_fulfilment_service()
		receipt = self.receive(1); qi = self.inspect(receipt, 1, 1); self.release(qi, 1)
		order = self.order(2)
		result = auto.process(order.name)
		self.assertTrue(result["delivery_note"])
		self.assertTrue(result["draft"])
		for name in (result["delivery_note"], result["draft"]):
			task = frappe.get_doc("ToDo", {"reference_type": "Delivery Note", "reference_name": name,
				"custom_aki_warehouse_task": 1})
			self.assertEqual(task.assigned_by, user.name)
			self.assertEqual(task.allocated_to, user.name)
			self.assertTrue(frappe.has_permission("ToDo", "write", doc=task, user=user.name))
		self.assertFalse(auto.process(order.name)["delivery_note"])
		self.assertEqual(frappe.db.count("ToDo", {"reference_type": "Delivery Note",
			"reference_name": ["in", [result["delivery_note"], result["draft"]]], "custom_aki_warehouse_task": 1}), 2)

	def test_fixed_discount_is_split_on_reused_delivery_drafts(self):
		receipt = self.receive(10); qi = self.inspect(receipt, 10, 10); self.release(qi, 1)
		order = self.order(10, discount_amount=500, apply_discount_on="Net Total")
		first = auto.process(order.name)
		delivered = frappe.get_doc("Delivery Note", first["delivery_note"])
		self.assertEqual((delivered.items[0].qty, delivered.discount_amount, delivered.grand_total), (1, 50, 50))
		pending = frappe.get_doc("Delivery Note", first["draft"])
		self.assertEqual((pending.items[0].qty, pending.discount_amount), (9, 450))
		self.release(qi, 3)
		second = auto.process(order.name)
		self.assertEqual(second["delivery_note"], pending.name)
		self.assertEqual(frappe.get_doc("Delivery Note", pending.name).discount_amount, 150)
		self.release(qi, 6)
		third = auto.process(order.name)
		final = frappe.get_doc("Delivery Note", third["delivery_note"])
		self.assertEqual((final.discount_amount, final.grand_total), (300, 300))
		self.assertIsNone(third["draft"])
		order.reload(); self.assertEqual(order.items[0].delivered_qty, 10)

	def test_percentage_discount_remains_proportional(self):
		receipt = self.receive(10); qi = self.inspect(receipt, 10, 10); self.release(qi, 1)
		order = self.order(10, additional_discount_percentage=50, apply_discount_on="Grand Total")
		result = auto.process(order.name)
		first = frappe.get_doc("Delivery Note", result["delivery_note"])
		self.assertEqual((first.additional_discount_percentage, first.discount_amount), (50, 50))
		self.release(qi, 9)
		last = frappe.get_doc("Delivery Note", auto.process(order.name)["delivery_note"])
		self.assertEqual((last.additional_discount_percentage, last.discount_amount), (50, 450))

	def test_fixed_discount_rounding_preserves_order_total(self):
		receipt = self.receive(3); qi = self.inspect(receipt, 3, 3)
		order = self.order(3, discount_amount=1, apply_discount_on="Net Total")
		discounts, totals = [], []
		for _ in range(3):
			self.release(qi, 1)
			delivery = frappe.get_doc("Delivery Note", auto.process(order.name)["delivery_note"])
			discounts.append(delivery.discount_amount); totals.append(delivery.grand_total)
		self.assertAlmostEqual(sum(discounts), 1)
		self.assertAlmostEqual(sum(totals), order.grand_total)

	def test_fixed_grand_total_discount_with_tax_preserves_net_and_tax(self):
		tax_account = frappe.db.get_value("Account", {"company": self.company.name,
			"account_type": "Tax", "is_group": 0}, "name")
		if not tax_account:
			parent = frappe.db.get_value("Account", {"company": self.company.name,
				"root_type": "Liability", "is_group": 1}, "name")
			tax_account = frappe.get_doc({"doctype": "Account", "account_name": "Rollout output tax",
				"company": self.company.name, "parent_account": parent, "account_type": "Tax"}).insert().name
		receipt = self.receive(10); qi = self.inspect(receipt, 10, 10); self.release(qi, 1)
		order = self.order(10, discount_amount=550, apply_discount_on="Grand Total", taxes=[{
			"charge_type": "On Net Total", "account_head": tax_account, "rate": 10, "description": "QA VAT"}])
		first = frappe.get_doc("Delivery Note", auto.process(order.name)["delivery_note"])
		self.assertEqual((first.discount_amount, first.grand_total), (55, 55))
		self.release(qi, 9)
		last = frappe.get_doc("Delivery Note", auto.process(order.name)["delivery_note"])
		self.assertAlmostEqual(first.grand_total + last.grand_total, order.grand_total)
		self.assertAlmostEqual(first.net_total + last.net_total, order.net_total)
		self.assertAlmostEqual(first.total_taxes_and_charges + last.total_taxes_and_charges, order.total_taxes_and_charges)

	def test_partial_mapping_failure_keeps_complete_draft_and_reason(self):
		from erpnext.selling.doctype.sales_order import sales_order as native
		receipt = self.receive(6); qi = self.inspect(receipt, 6, 6); self.release(qi, 6)
		order = self.order(10)
		mapper = native.make_delivery_note
		def mapping(*args, **kwargs):
			if kwargs.get("kwargs", {}).get("for_reserved_stock"):
				raise frappe.ValidationError("QA mapping failure")
			return mapper(*args, **kwargs)
		with patch.object(native, "make_delivery_note", side_effect=mapping):
			result = auto.process(order.name)
		self.assertEqual(result["issues"][0], "QA mapping failure")
		self.assert_blocked_draft(order, result, 10)

	def test_partial_save_validation_failure_keeps_complete_draft(self):
		from erpnext.stock.doctype.delivery_note.delivery_note import DeliveryNote
		receipt = self.receive(6); qi = self.inspect(receipt, 6, 6); self.release(qi, 6)
		order = self.order(10)
		validate = DeliveryNote.validate
		def validate_partial(doc):
			validate(doc)
			if sum(r.qty for r in doc.items) == 6:
				raise frappe.ValidationError("QA draft validation failure")
		with patch.object(DeliveryNote, "validate", validate_partial):
			result = auto.process(order.name)
		self.assertEqual(result["issues"][0], "QA draft validation failure")
		self.assert_blocked_draft(order, result, 10)

	def assert_blocked_draft(self, order, result, qty):
		order.reload()
		self.assertTrue(order.custom_aki_fulfilment_paused)
		self.assertEqual(order.items[0].delivered_qty, 0)
		self.assertIsNone(result["delivery_note"])
		draft = frappe.get_doc("Delivery Note", result["draft"])
		self.assertEqual((draft.docstatus, draft.items[0].qty, draft.custom_aki_dispatch_status), (0, qty, "Blocked"))
		self.assertEqual(len(auto.drafts(order)), 1)
		self.assertTrue(frappe.db.exists("Comment", {"reference_doctype": "Sales Order", "reference_name": order.name,
			"content": ["like", "%" + result["issues"][0] + "%"]}))
		self.assertEqual(sum(r.qty for r in auto.reserved(order, order.items[0])), 6)

	def test_unsavable_full_draft_keeps_order_review_task_without_bypassing_validation(self):
		from erpnext.stock.doctype.delivery_note.delivery_note import DeliveryNote
		order = self.order(10)
		with patch.object(DeliveryNote, "validate", side_effect=frappe.ValidationError("QA invalid full draft")):
			result = auto.process(order.name)
		order.reload()
		self.assertTrue(order.custom_aki_fulfilment_paused)
		self.assertFalse(auto.drafts(order))
		self.assertEqual(result["issues"], ["QA invalid full draft"])
		self.assertEqual(frappe.db.get_value("ToDo", {"reference_type": "Sales Order",
			"reference_name": order.name, "custom_aki_warehouse_task": 1}, "status"), "Open")

	def test_two_warehouses_are_allocated_without_reposting(self):
		second = frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "Rollout Available Two", "company": self.company.name, "is_group": 0,
			"account": frappe.db.get_value("Account", {"company": self.company.name, "account_type": "Stock", "is_group": 0}, "name")}).insert()
		receipt = self.receive(10); qi = self.inspect(receipt, 10, 10)
		self.release(qi, 4)
		release = frappe.get_doc(quality.make_release(qi.name, 6, accepted_warehouse=second.name)); release.insert();release.submit()
		order = self.order(10)
		result = auto.process(order.name)
		delivery = frappe.get_doc("Delivery Note", result["delivery_note"])
		self.assertEqual({r.warehouse for r in delivery.items}, {self.warehouses["Available"], second.name})
		self.assertEqual(sum(r.qty for r in delivery.items), 10)

	def test_project_dependency_selection_uses_native_template(self):
		from client_akivision.utils.project_progress import apply_progress_template
		from client_akivision.utils.project_lifecycle import STAGE_PARALLEL
		template = frappe.get_doc({"doctype": "Project Progress Template", "template_name": "Rollout QA Template",
			"enabled": 1, "sequence_mode": STAGE_PARALLEL, "check_completion_conditions": 0,
			"schedule_from_project_dates": 1, "items": [
				{"milestone_code": "A", "subject": "Design A", "progress_category": "R&D Design", "weight": 40, "completion_rule": "Manual", "start_day_offset": 0, "end_day_offset": 1},
				{"milestone_code": "B", "subject": "Design B", "progress_category": "R&D Design", "weight": 60, "completion_rule": "Manual", "start_day_offset": 0, "end_day_offset": 1}]}).insert()
		project = frappe.get_doc({"doctype": "Project", "project_name": "Rollout QA Project", "company": self.company.name,
			"expected_start_date": today(), "expected_end_date": add_days(today(), 7)}).insert()
		apply_progress_template(project.name, template.name, responsible_user="Administrator", selected_codes=["B"])
		project.reload()
		self.assertEqual(len(project.custom_project_progress_items), 1)
		self.assertEqual(project.custom_project_progress_items[0].milestone_code, "B")
		self.assertEqual(project.custom_project_progress_items[0].weight, 100)

	def test_supplier_creation_continues_existing_baseline(self):
		from client_akivision.utils import supplier_numbering
		if not frappe.db.exists("Supplier Group", "All Supplier Groups"):
			frappe.get_doc({"doctype": "Supplier Group", "supplier_group_name": "All Supplier Groups", "is_group": 1}).insert()
		group = frappe.get_doc("Supplier Group", "Rollout Suppliers") if frappe.db.exists("Supplier Group", "Rollout Suppliers") else frappe.get_doc({"doctype": "Supplier Group", "supplier_group_name": "Rollout Suppliers", "parent_supplier_group": "All Supplier Groups"}).insert()
		baseline = max(57, supplier_numbering.lock_sequence(), supplier_numbering.historical_maximum() or 0) + 1
		original = frappe.get_doc({"doctype": "Supplier", "supplier_name": "Rollout Legacy Supplier", "supplier_group": group.name,
			"custom_supplier_code": f"AKS{baseline:03}", "supplier_type": "Company"}).insert()
		created = frappe.get_doc({"doctype": "Supplier", "supplier_name": "Rollout New Supplier", "supplier_group": group.name,
			"supplier_type": "Company"}).insert()
		self.assertEqual(created.name, f"AKS{baseline + 1:03}")
		self.assertEqual(created.custom_supplier_code, created.name)
		self.assertEqual(original.name, f"AKS{baseline:03}")

	def supplier(self):
		if frappe.db.exists("Supplier", "AKS057"):
			return frappe.get_doc("Supplier", "AKS057")
		if not frappe.db.exists("Supplier Group", "All Supplier Groups"):
			frappe.get_doc({"doctype": "Supplier Group", "supplier_group_name": "All Supplier Groups", "is_group": 1}).insert()
		group = frappe.db.get_value("Supplier Group", {"is_group": 0}, "name")
		if not group:
			group = frappe.get_doc({"doctype": "Supplier Group", "supplier_group_name": "Rollout Suppliers", "parent_supplier_group": "All Supplier Groups"}).insert().name
		return frappe.get_doc({"doctype": "Supplier", "supplier_name": "Rollout Procurement", "supplier_group": group,
			"custom_supplier_code": "AKS057", "supplier_type": "Company"}).insert()

	def test_purchase_receipt_before_inspection_and_project_history(self):
		from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt
		from client_akivision.utils import project_purchasing
		supplier = self.supplier()
		po = frappe.get_doc({"doctype": "Purchase Order", "supplier": supplier.name, "company": self.company.name,
			"currency": "CNY", "conversion_rate": 1, "transaction_date": today(), "schedule_date": add_days(today(), 7),
			"items": [{"item_code": self.item.name, "qty": 10, "rate": 20, "schedule_date": add_days(today(), 7), "warehouse": self.warehouses["Available"]}]}).insert()
		po.submit()
		project = frappe.get_doc({"doctype": "Project", "project_name": "Rollout Procurement Project", "company": self.company.name}).insert()
		project_purchasing.link_items(project.name, po.name, [po.items[0].name])
		self.assertEqual(project_purchasing.get_overview(project.name)["total"], po.base_net_total)
		self.assertFalse(frappe.db.get_value("Purchase Order", po.name, "project"))
		with self.assertRaises(frappe.ValidationError): project_purchasing.link_items(project.name, po.name, [po.items[0].name])
		from client_akivision.utils.purchase_quality_flow import create_receiving_notice
		name = create_receiving_notice(po.name)["receiving_notice"]
		notice = frappe.get_doc("Purchase Receiving Notice", name); notice.submit()
		receipt = frappe.get_doc(quality.make_quarantine_receipt(receiving_notice=name)); receipt.insert(); receipt.submit()
		self.assertEqual(quality.outstanding_notice_qty(po.name, po.items[0].name), 0)
		self.assertEqual(receipt.items[0].warehouse, self.warehouses["Quarantine"])
		qi = frappe.get_doc(quality.make_inspection("Purchase Receipt", receipt.name, receipt.items[0].name))
		qi.custom_accepted_qty = 10; qi.insert(); qi.submit()
		self.release(qi, 10)

	def test_manufacture_cost_and_held_output_prevent_duplicate_work(self):
		from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry
		raw = frappe.get_doc({"doctype": "Item", "item_code": "ROLLOUT-QA-RAW", "item_name": "QA Raw",
			"item_group": self.item.item_group, "stock_uom": "Nos", "is_stock_item": 1,
			"custom_internal_model": "QA-RAW-IN", "custom_external_model": "QA-RAW-OUT", "custom_product_name": "QA Raw"}).insert()
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry as stock_entry
		receipt = stock_entry(item_code=raw.name, qty=5, to_warehouse=self.warehouses["Quarantine"], company=self.company.name, rate=20, do_not_save=True)
		receipt.stock_entry_type = "Material Receipt";receipt.insert();receipt.submit()
		qi = self.inspect(receipt, 5, 5);self.release(qi, 5)
		bom = frappe.get_doc({"doctype": "BOM", "item": self.item.name, "quantity": 1, "company": self.company.name,
			"currency": "CNY", "conversion_rate": 1, "rm_cost_as_per": "Valuation Rate", "inspection_required": 1,
			"items": [{"item_code": raw.name, "qty": 1, "uom": "Nos", "stock_uom": "Nos", "rate": 20}]}).insert()
		bom.submit()
		frappe.db.set_value("Item", self.item.name, "default_bom", bom.name)
		frappe.clear_document_cache("Item", self.item.name)
		order = self.order(5)
		result = auto.process(order.name)
		self.assertEqual(len(result["work_orders"]), 1)
		wo = frappe.get_doc("Work Order", result["work_orders"][0]);wo.skip_transfer=1;wo.source_warehouse=self.warehouses["Available"]
		wo.fg_warehouse=self.warehouses["Quarantine"]
		for row in wo.required_items:row.source_warehouse=self.warehouses["Available"]
		wo.save();wo.submit()
		entry = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", 5));entry.stock_entry_type="Manufacture"
		entry.insert();entry.submit()
		finished = next(r for r in entry.items if r.is_finished_item)
		self.assertGreater(finished.basic_rate, 0)
		self.assertEqual(finished.t_warehouse, self.warehouses["Quarantine"])
		self.assertFalse(auto.process(order.name)["work_orders"])

	def test_production_posting_updates_native_project_cost_without_budget_access(self):
		user = frappe.get_doc({"doctype": "User", "email": "rollout-production-" + frappe.generate_hash(length=8) + "@example.invalid",
			"first_name": "Production", "send_welcome_email": 0,
			"role_profiles": [{"role_profile": "AKI Production"}]}).insert()
		for doctype, name in (("Company", self.company.name), ("Warehouse", self.warehouses["Available"])):
			frappe.get_doc({"doctype": "User Permission", "user": user.name, "allow": doctype,
				"for_value": name, "apply_to_all_doctypes": 1}).insert()
		project = frappe.get_doc({"doctype": "Project", "project_name": "Rollout project " + frappe.generate_hash(length=8),
			"company": self.company.name, "custom_project_leader": user.name}).insert()
		receipt = self.receive(1); qi = self.inspect(receipt, 1, 1); self.release(qi, 1)
		frappe.set_user(user.name)
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
		entry = make_stock_entry(item_code=self.item.name, qty=1, from_warehouse=self.warehouses["Available"],
			company=self.company.name, do_not_save=True)
		entry.stock_entry_type = "Material Issue"
		entry.project = project.name
		entry.items[0].project = project.name
		entry.insert(); entry.submit()
		self.assertEqual(frappe.db.get_value("Project", project.name, "total_consumed_material_cost"), 20)
		from client_akivision.utils.project_permissions import is_project_finance_user
		self.assertFalse(is_project_finance_user())
		entry.cancel()
		self.assertEqual(frappe.db.get_value("Project", project.name, "total_consumed_material_cost"), 0)
