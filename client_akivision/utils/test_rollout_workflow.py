"""Native-document inventory regression for the opt-in rollout."""
import unittest
from unittest.mock import patch

import frappe
from frappe.utils import today, add_days, getdate

from client_akivision.utils import automatic_delivery as auto
from client_akivision.utils import quality_release as quality
from client_akivision.utils import sales_warehouse
from client_akivision.utils.stock_entry_types import OTHER_RECEIPT_REASON


def capture_fulfilment_enqueue(method, *, queue, at_front=False, coalesce_company=None, **kwargs):
	"""Keep the business suite's queue assertions independent of transaction commits."""
	options = {"at_front": True} if at_front else {}
	frappe.enqueue(method, queue=queue, enqueue_after_commit=True, **kwargs, **options)


def historical_notice(po, *, automatic=False):
	"""Seed a pre-cutover draft and exercise normal save/submit on the persisted record."""
	from client_akivision.utils import purchase_receiving_automation as receiving
	from client_akivision.utils.auto_draft_rules import DRAFT_REVISION

	if receiving.direct_order(po):
		assert not frappe.db.exists("Purchase Receipt Item", {"purchase_order": po.name})
		frappe.db.set_value(po.doctype, po.name, receiving.DIRECT_RECEIPT, 0)
		po.reload()
	notice = frappe.new_doc(receiving.NOTICE)
	notice.name = "QA-RN-" + frappe.generate_hash(length=12)
	notice.update(dict(company=po.company, supplier=po.supplier, purchase_order=po.name))
	notice.posting_date = None if automatic else today()
	notice.set(receiving.GENERATED, int(automatic))
	if automatic:
		notice.set(DRAFT_REVISION, frappe.generate_hash(length=12))
	notice.db_insert()
	for row in po.items:
		child = notice.append("items", {
			"item_code": row.item_code, "item_name": row.item_name, "purchase_order_item": row.name,
			"ordered_qty": row.qty, "received_qty": 0 if automatic else row.qty - (row.received_qty or 0),
			"uom": row.uom, "warehouse": row.warehouse,
		})
		child.db_insert()
	return frappe.get_doc(receiving.NOTICE, notice.name).save()


def setup_company():
	if not frappe.db.exists("Warehouse Type", "Transit"):
		frappe.get_doc({"doctype": "Warehouse Type", "name": "Transit"}).insert()
	suffix = frappe.generate_hash(length=5) if frappe.db.exists("Company", "AKI Rollout QA") else ""
	company = frappe.get_doc({"doctype": "Company", "company_name": "AKI Rollout QA" + suffix, "abbr": "ARQ" + suffix,
		"default_currency": "CNY", "country": "China", "create_chart_of_accounts_based_on": "Standard Template", "chart_of_accounts": "Standard"}).insert()
	year = getdate(today()).year
	if not frappe.db.exists("Fiscal Year", str(year)):
		frappe.get_doc({"doctype": "Fiscal Year", "year": str(year), "year_start_date": f"{year}-01-01", "year_end_date": f"{year}-12-31"}).insert()
	for purpose in ("Material Receipt", "Material Transfer", "Material Transfer for Manufacture", "Manufacture", "Material Issue"):
		if not frappe.db.exists("Stock Entry Type", purpose):
			frappe.get_doc({"doctype": "Stock Entry Type", "name": purpose, "purpose": purpose, "is_standard": 1}).insert()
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
		cls.fulfilment_queue_patch = patch(
			"client_akivision.utils.fulfilment_queue.enqueue", side_effect=capture_fulfilment_enqueue
		)
		cls.fulfilment_queue_patch.start()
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
		# This fixture exercises legacy fulfilment. Supply and receipt suites opt in separately.
		# Mark these as explicit choices so pending company defaults cannot switch the flow on save.
		legacy = ("custom_enable_layered_manufacturing", "custom_aki_plan_supply", "custom_aki_auto_purchase_receiving")
		cls.company.flags.explicit_fulfilment_switches = legacy
		cls.company.update({**dict.fromkeys(legacy, 0), "custom_aki_quality_hold": 1, "custom_aki_auto_delivery": 1,
			"custom_aki_quarantine_warehouse": cls.warehouses["Quarantine"],
			"custom_aki_rejected_warehouse": cls.warehouses["Rejected"], "custom_aki_fulfilment_user": "Administrator"})
		cls.company.save()

	@classmethod
	def tearDownClass(cls):
		cls.fulfilment_queue_patch.stop()
		cls.queue_patch.stop()
		frappe.db.rollback()
		frappe.clear_cache()

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.savepoint("native_rollout_case")
		frappe.flags.warehouse_account_map = {}
		# Each case acts as a new request and can create different warehouses.
		frappe.flags.pop("aki_sales_source_warehouses", None)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="native_rollout_case")
		frappe.clear_cache()

	def receive(self, qty, *, posting_time=None, item_code=None):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
		entry = make_stock_entry(item_code=item_code or self.item.name, qty=qty, to_warehouse=self.warehouses["Quarantine"],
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

	def order(self, qty, *, submit=True, **values):
		doc = frappe.get_doc({"doctype": "Sales Order", "customer": self.customer.name,
			"company": self.company.name, "currency": "CNY", "conversion_rate": 1, "selling_price_list": "Rollout Selling",
			"transaction_date": today(), "delivery_date": add_days(today(), 7), "po_no": "QA-PO",
			"items": [{"item_code": self.item.name, "qty": qty, "rate": 100, "warehouse": self.warehouses["Available"],
				"delivery_date": add_days(today(), 7)}]})
		doc.update(values)
		doc.insert()
		if submit:
			doc.submit()
		return doc

	def order_without_warehouse(self, qty, *, submit=True):
		return self.order(qty, submit=submit, items=[{"item_code": self.item.name, "qty": qty, "rate": 100,
			"delivery_date": add_days(today(), 7)}])

	def warehouse_operator(self, warehouse):
		from client_akivision.utils import job_profiles

		user = frappe.get_doc({"doctype": "User", "first_name": "Warehouse QA",
			"email": f"warehouse-{frappe.generate_hash(length=8)}@example.test", "send_welcome_email": 0,
			"role_profiles": [{"role_profile": job_profiles.WAREHOUSE}]}).insert().name
		for doctype, value in (("Company", self.company.name), ("Warehouse", warehouse)):
			frappe.get_doc({"doctype": "User Permission", "user": user, "allow": doctype, "for_value": value}).insert()
		return user

	def test_deferred_warehouse_partial_delivery_and_replenishment(self):
		from erpnext.stock.utils import get_stock_balance

		from client_akivision.utils import fulfilment_tasks

		warehouse = self.warehouses["Available"]
		other = frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "Rollout Second Source",
			"company": self.company.name}).insert().name
		receipt = self.receive(12)
		inspection = self.inspect(receipt, 12, 12)
		self.release(inspection, 2)
		release = frappe.get_doc(quality.make_release(inspection.name, 10, accepted_warehouse=other))
		release.insert().submit()
		item = frappe.get_doc("Item", self.item.name)
		item.append("item_defaults", {"company": self.company.name, "default_warehouse": other})
		item.save()
		self.production_bom()

		user = self.warehouse_operator(warehouse)
		order = self.order_without_warehouse(5)
		self.assertTrue(order.get(sales_warehouse.PENDING))
		self.assertFalse(order.items[0].warehouse)
		first = auto.process(order.name)
		self.assertFalse(first["delivery_note"])
		self.assertFalse(first["work_orders"])
		self.assertEqual(auto.process(order.name)["draft"], first["draft"])

		frappe.set_user(user)
		try:
			self.assertFalse(frappe.has_permission("Sales Order", "write", doc=order))
			pending = fulfilment_tasks.get_list_steps("Delivery Note", "actionable", self.company.name)["tasks"]
			self.assertIn(first["draft"], [task["name"] for task in pending])
			draft = frappe.get_doc("Delivery Note", first["draft"])
			self.assertEqual(frappe.db.get_value("ToDo", {"reference_name": draft.name,
				"reference_type": "Delivery Note", "status": "Open"}, "allocated_to"), user)
			self.assertEqual(draft.get(sales_warehouse.STATUS), sales_warehouse.AWAITING)
			self.assertFalse(draft.items[0].warehouse)
			with self.assertRaises(frappe.ValidationError):
				sales_warehouse.confirm_delivery_warehouse(draft.name, str(draft.modified))
			draft.set_warehouse = warehouse
			draft.save()
			with self.assertRaisesRegex(frappe.ValidationError, "Confirm the source warehouse"):
				draft.submit()
			draft.reload()
			self.assertTrue(sales_warehouse.confirm_delivery_warehouse(draft.name, str(draft.modified))["queued"])
			self.assertTrue(sales_warehouse.confirm_delivery_warehouse(draft.name, str(draft.modified))["already_confirmed"])
		finally:
			frappe.set_user("Administrator")

		self.assertEqual(get_stock_balance(self.item.name, warehouse), 2)
		self.assertEqual(get_stock_balance(self.item.name, other), 10)
		self.assertFalse(frappe.db.exists("Stock Reservation Entry", {"voucher_no": order.name, "docstatus": 1}))
		order.reload()
		self.assertEqual(order.items[0].warehouse, warehouse)
		self.assertEqual(order.get(sales_warehouse.CONFIRMED_BY), user)
		self.assertTrue(order.get(sales_warehouse.CONFIRMED_ON))

		result = auto.process(order.name)
		self.assertEqual(result["delivery_note"], first["draft"])
		posting = frappe.get_doc("Delivery Note", result["delivery_note"])
		self.assertEqual([(row.warehouse, row.qty) for row in posting.items], [(warehouse, 2)])
		self.assertEqual(get_stock_balance(self.item.name, other), 10)
		self.assertEqual(frappe.db.get_value("Work Order", {"sales_order": order.name}, "qty"), 3)
		self.assertFalse(auto.process(order.name)["delivery_note"])
		self.assertEqual(frappe.db.count("Work Order", {"sales_order": order.name}), 1)

		self.release(self.inspect(self.receive(3), 3, 3), 3)
		follow_up = auto.process(order.name)
		self.assertTrue(follow_up["delivery_note"], follow_up)
		self.assertEqual(order.reload().items[0].delivered_qty, 5)
		self.assertEqual(get_stock_balance(self.item.name, other), 10)

	def test_deferred_warehouse_leaves_delivery_manual_when_auto_delivery_is_off(self):
		from erpnext.stock.utils import get_stock_balance

		from client_akivision.utils import access_policy
		from client_akivision.utils.sales_order_auto_fulfilment import create_draft_fulfilment_documents

		warehouse = self.warehouses["Available"]
		self.release(self.inspect(self.receive(6), 6, 6), 6)
		user = self.warehouse_operator(warehouse)
		frappe.db.set_value("Company", self.company.name, "custom_aki_auto_delivery", 0)
		frappe.db.set_single_value(access_policy.SETTINGS, "enabled", 1)
		frappe.clear_document_cache(access_policy.SETTINGS, access_policy.SETTINGS)
		order = self.order_without_warehouse(4)
		draft = frappe.get_doc("Delivery Note", create_draft_fulfilment_documents(order.name)["draft"])
		frappe.set_user(user)
		try:
			self.assertFalse(frappe.has_permission("Customer", "read", doc=self.customer.name))
			draft.set_warehouse = warehouse
			draft.save()
			result = sales_warehouse.confirm_delivery_warehouse(draft.name, str(draft.modified))
			self.assertFalse(result["queued"])
			self.assertEqual(draft.reload().docstatus, 0)
			self.assertEqual(order.reload().items[0].delivered_qty, 0)
			self.assertEqual(order.items[0].warehouse, warehouse)
			draft.submit()
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(draft.docstatus, 1)
		self.assertEqual(order.reload().items[0].delivered_qty, 4)
		self.assertEqual(get_stock_balance(self.item.name, warehouse), 2)

	def test_manual_delivery_draft_checks_all_source_orders_before_locking_the_note(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

		first = self.order(2)
		second = self.order(3)
		orders = sorted((first.name, second.name))
		draft = make_delivery_note(orders[0], target_doc=make_delivery_note(orders[1]))
		read_values = frappe.db.get_values
		load_previous_note = draft.load_doc_before_save
		events = []

		def get_values(doctype, filters=None, *args, **kwargs):
			if doctype == "Sales Order" and kwargs.get("for_update"):
				events.append(("orders", filters["name"][1], kwargs["order_by"]))
			return read_values(doctype, filters, *args, **kwargs)

		def load_previous(*args, **kwargs):
			events.append(("delivery",))
			return load_previous_note(*args, **kwargs)

		with (
			patch.object(frappe.db, "get_values", side_effect=get_values),
			patch.object(draft, "load_doc_before_save", side_effect=load_previous),
		):
			draft.insert()
			self.assertEqual(events[:2], [("orders", orders, "name"), ("delivery",)])
			events.clear()
			draft.remarks = "Corrected dispatch instructions"
			draft.save()
			self.assertEqual(events[:2], [("orders", orders, "name"), ("delivery",)])

	def test_bulk_delivery_draft_requires_warehouse_confirmation(self):
		from erpnext.utilities.bulk_transaction import task

		assigned = self.order(2)
		pending = self.order_without_warehouse(2)
		bulk_transaction = frappe.flags.bulk_transaction
		try:
			task(assigned.name, "Sales Order", "Delivery Note")
			self.assertEqual(len(auto.drafts(assigned, lock=False)), 1)
			with self.assertRaisesRegex(frappe.ValidationError, "Confirm the source warehouse"):
				task(pending.name, "Sales Order", "Delivery Note")
			self.assertFalse(auto.drafts(pending, lock=False))
		finally:
			frappe.flags.bulk_transaction = bulk_transaction

	def test_pending_delivery_uses_saved_state_and_batches_stock_reads(self):
		from erpnext.stock.utils import get_bin

		order = self.order_without_warehouse(2)
		draft = frappe.get_doc("Delivery Note", auto.process(order.name)["draft"])
		template = draft.items[0].as_dict()
		draft.set("items", [template.copy() for _ in range(100)])
		draft._action = "save"
		draft.load_doc_before_save(raise_exception=True)

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
			draft.validate_warehouse()
			draft.update_current_stock()
		self.assertFalse(any("tabDelivery Note" in str(call.args[0]) or "tabBin" in str(call.args[0])
			for call in sql.call_args_list))
		self.assertTrue(all(row.actual_qty is None for row in draft.items))

		warehouse = self.warehouses["Available"]
		bin = get_bin(self.item.name, warehouse)
		frappe.db.set_value("Bin", bin.name, {"actual_qty": 5, "projected_qty": 7})
		for row in draft.items:
			row.warehouse = warehouse
		draft.items[-1].warehouse = self.warehouses["Rejected"]
		packed = draft.append("packed_items", {"item_code": self.item.name, "warehouse": warehouse})
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
			draft.update_current_stock()
		self.assertEqual(sum("tabBin" in str(call.args[0]) for call in sql.call_args_list), 1)
		self.assertTrue(all(row.actual_qty == 5 for row in draft.items[:-1]))
		self.assertIsNone(draft.items[-1].actual_qty)
		self.assertEqual((packed.actual_qty, packed.projected_qty), (5, 7))

	def test_first_warehouse_draft_reuses_party_details_and_returns_complete_progress(self):
		from erpnext.accounts import party

		from client_akivision.utils import fulfilment_tasks

		order = self.order_without_warehouse(2)
		with patch.object(party, "_get_party_details", wraps=party._get_party_details) as get_party_details:
			name = sales_warehouse.prepare_draft(order, first_only=True)
		self.assertEqual(get_party_details.call_count, 1)
		draft = frappe.get_doc("Delivery Note", name)
		self.assertEqual((draft.customer, draft.grand_total), (order.customer, order.grand_total))
		self.assertEqual((draft.items[0].so_detail, draft.items[0].qty), (order.items[0].name, 2))

		full = fulfilment_tasks.get_progress(order.doctype, order.name)
		quick = fulfilment_tasks.get_progress(order.doctype, order.name, links_only=True)
		self.assertTrue(quick.pop("links_only"))
		self.assertTrue(quick.pop("details_complete"))
		self.assertEqual(quick, full)
		self.assertEqual(quick.next_documents, [{"doctype": "Delivery Note", "name": name}])
		self.assertIn(frappe._(sales_warehouse.AWAITING), quick.steps)

	def test_new_warehouse_draft_reloads_party_details_when_posting_date_changes(self):
		from erpnext.accounts import party

		order = self.order_without_warehouse(1)
		draft = frappe.new_doc("Delivery Note")
		draft.update({
			"custom_auto_fulfilment": 1, sales_warehouse.SOURCE: order.name,
			sales_warehouse.STATUS: sales_warehouse.AWAITING,
		})
		draft.flags.aki_create_warehouse_draft = True
		draft.flags.aki_reuse_mapped_party_details = True
		with patch.object(party, "_get_party_details", wraps=party._get_party_details) as get_party_details:
			draft._get_customer_party_details(order.customer, doctype=draft.doctype,
				company=order.company, posting_date=today())
			draft._get_customer_party_details(order.customer, doctype=draft.doctype,
				company=order.company, posting_date=add_days(today(), 1))
		self.assertEqual(get_party_details.call_count, 2)

	def test_deferred_warehouse_keeps_explicit_lines_and_waits_if_the_chosen_warehouse_is_empty(self):
		frappe.db.set_single_value("Selling Settings", "allow_multiple_items", 1)
		frappe.clear_document_cache("Selling Settings", "Selling Settings")
		chosen = self.warehouses["Available"]
		other = frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "Rollout Other Sales Stock",
			"company": self.company.name}).insert().name
		inspection = self.inspect(self.receive(5), 5, 5)
		frappe.get_doc(quality.make_release(inspection.name, 5, accepted_warehouse=other)).insert().submit()
		rows = [{"item_code": self.item.name, "qty": 2, "rate": 100, "delivery_date": add_days(today(), 7),
			"warehouse": warehouse} for warehouse in (chosen, None)]
		order = self.order(4, items=rows)
		self.assertEqual([row.warehouse or None for row in order.items], [chosen, None])
		draft = frappe.get_doc("Delivery Note", auto.process(order.name)["draft"])
		self.assertEqual([row.warehouse or None for row in draft.items], [chosen, None])
		draft.items[0].warehouse = other
		with self.assertRaisesRegex(frappe.ValidationError, "keep the warehouse already specified"):
			draft.save()
		draft.reload()
		draft.items[1].warehouse = chosen
		draft.save()
		sales_warehouse.confirm_delivery_warehouse(draft.name, str(draft.modified))
		result = auto.process(order.name)
		self.assertFalse(result["delivery_note"])
		self.assertEqual(result["draft"], draft.name)
		self.assertEqual(order.reload().per_delivered, 0)

	def test_cancelling_order_retires_warehouse_confirmation(self):
		from client_akivision.client_akivision.api.unified_delivery_notes import get_deliveries
		from client_akivision.utils.auto_draft_read import unread_count
		from client_akivision.utils.fulfilment_tasks import get_list_steps

		order = self.order_without_warehouse(5)
		draft = frappe.get_doc("Delivery Note", auto.process(order.name)["draft"])

		def pending_count():
			return get_deliveries(company=order.company, keyword=draft.name, pending_only=1)["total"]

		self.assertEqual(pending_count(), 1)
		before = unread_count("Delivery Note")
		order.cancel()
		self.assertTrue(auto.process(order.name)["skipped"])
		self.assertEqual(unread_count("Delivery Note"), before - 1)
		self.assertEqual(pending_count(), 0)
		tasks = get_list_steps("Delivery Note", "actionable", self.company.name)["tasks"]
		self.assertNotIn(draft.name, [task["name"] for task in tasks])
		with self.assertRaises(frappe.PermissionError):
			sales_warehouse.confirm_delivery_warehouse(draft.name, str(draft.modified))

	def test_submitted_quantity_change_refreshes_the_same_pending_delivery(self):
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		order = self.order_without_warehouse(5)
		draft_name = auto.process(order.name)["draft"]
		draft = frappe.get_doc("Delivery Note", draft_name)
		draft.items[0].warehouse = self.warehouses["Available"]
		draft.save()
		row = order.items[0]
		update_child_qty_rate("Sales Order", frappe.as_json([{
			"docname": row.name, "item_code": row.item_code, "qty": 6, "rate": row.rate,
			"delivery_date": row.delivery_date, "uom": row.uom, "conversion_factor": row.conversion_factor,
		}]), order.name)
		self.assertEqual(auto.process(order.name)["draft"], draft_name)
		self.assertEqual(draft.reload().items[0].qty, 6)
		self.assertEqual(draft.items[0].warehouse, self.warehouses["Available"])
		self.assertTrue(order.reload().get(sales_warehouse.PENDING))

	def test_new_stock_line_reopens_warehouse_confirmation_and_uses_lock_order(self):
		from erpnext.controllers.accounts_controller import update_child_qty_rate
		from erpnext.stock.utils import get_stock_balance

		from client_akivision.utils import supply_stock

		frappe.db.set_single_value("Selling Settings", "allow_multiple_items", 1)
		frappe.clear_document_cache("Selling Settings", "Selling Settings")
		warehouse = self.warehouses["Available"]
		other = frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "Rollout New Line Default",
			"company": self.company.name}).insert().name
		item = frappe.get_doc("Item", self.item.name)
		item.append("item_defaults", {"company": self.company.name, "default_warehouse": other})
		item.save()
		inspection = self.inspect(self.receive(2), 2, 2)
		frappe.get_doc(quality.make_release(inspection.name, 2, accepted_warehouse=other)).insert().submit()

		order = self.order_without_warehouse(5)
		draft = frappe.get_doc("Delivery Note", auto.process(order.name)["draft"])
		draft.items[0].warehouse = warehouse
		draft.save()
		sales_warehouse.confirm_delivery_warehouse(draft.name, str(draft.modified))
		order.reload()
		row = order.items[0]
		line = {field: row.get(field) for field in ("item_code", "rate", "uom", "conversion_factor", "delivery_date")}
		update_child_qty_rate("Sales Order", frappe.as_json([
			{**line, "docname": row.name, "qty": row.qty}, {**line, "qty": 2},
		]), order.name)
		order.reload()
		self.assertTrue(order.get(sales_warehouse.PENDING))
		self.assertEqual([r.warehouse or None for r in order.items], [warehouse, None])
		result = auto.process(order.name)
		self.assertFalse(result["delivery_note"])
		self.assertEqual(result["draft"], draft.name)
		draft.reload()
		self.assertEqual(draft.get(sales_warehouse.STATUS), sales_warehouse.AWAITING)
		self.assertEqual([r.warehouse or None for r in draft.items], [warehouse, None])
		self.assertEqual(get_stock_balance(item.name, other), 2)
		draft.items[1].warehouse = other
		draft.save()
		sales_warehouse.confirm_delivery_warehouse(draft.name, str(draft.modified))

		locks = []
		real_lock_company, real_get_doc = supply_stock.lock_company, frappe.get_doc

		def lock_company(company, **kwargs):
			if company == order.company:
				locks.append("Company")
			return real_lock_company(company, **kwargs)

		def get_doc(*args, **kwargs):
			if args[:2] == ("Sales Order", order.name) and kwargs.get("for_update"):
				locks.append("Sales Order")
			return real_get_doc(*args, **kwargs)

		with patch.object(supply_stock, "lock_company", side_effect=lock_company), patch.object(
			frappe, "get_doc", side_effect=get_doc,
		):
			result = auto.process(order.name)
		self.assertEqual(locks[:2], ["Company", "Sales Order"])
		self.assertEqual(result["delivery_note"], draft.name)
		self.assertEqual([r.delivered_qty for r in order.reload().items], [0, 2])
		self.assertEqual(get_stock_balance(item.name, other), 0)

	def test_quotation_warehouse_is_a_suggestion_when_creating_sales_order(self):
		from erpnext.selling.doctype.quotation.quotation import make_sales_order

		warehouse = self.warehouses["Available"]
		item = frappe.get_doc("Item", self.item.name)
		item.append("item_defaults", {"company": self.company.name, "default_warehouse": warehouse})
		item.save()
		quote = frappe.get_doc({"doctype": "Quotation", "quotation_to": "Customer", "party_name": self.customer.name,
			"company": self.company.name, "currency": "CNY", "selling_price_list": "Rollout Selling",
			"items": [{"item_code": item.name, "qty": 1, "rate": 100}]}).insert().submit()
		self.assertEqual(quote.items[0].warehouse, warehouse)
		order = make_sales_order(quote.name)
		self.assertFalse(order.items[0].warehouse)
		order.po_no = "QA-QUOTATION-PO"
		order.delivery_date = order.items[0].delivery_date = add_days(today(), 7)
		order.insert().submit()
		self.assertTrue(order.get(sales_warehouse.PENDING))
		draft = frappe.get_doc("Delivery Note", auto.process(order.name)["draft"])
		self.assertFalse(draft.items[0].warehouse)
		draft.run_method("onload")
		self.assertEqual(draft.get_onload("aki_warehouse_suggestions"), {item.name: warehouse})

	def test_legacy_pending_order_can_replace_a_warehouse_that_is_no_longer_usable(self):
		frappe.db.set_single_value("Selling Settings", "allow_multiple_items", 1)
		frappe.clear_document_cache("Selling Settings", "Selling Settings")
		other = frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "Rollout Old Source",
			"company": self.company.name}).insert().name
		row = {"item_code": self.item.name, "qty": 1, "rate": 100, "delivery_date": add_days(today(), 7)}
		with self.assertRaisesRegex(frappe.ValidationError, "required company and quality state"):
			self.order(2, items=[{**row, "warehouse": self.warehouses["Quarantine"]}, row.copy()])

		order = self.order(2, items=[{**row, "warehouse": other}, row.copy()])
		draft_name = auto.process(order.name)["draft"]
		frappe.db.set_value("Warehouse", other, "custom_aki_stock_state", "Quarantine")
		frappe.flags.pop("aki_sales_source_warehouses", None)
		self.assertEqual(auto.process(order.name)["draft"], draft_name)
		self.assertEqual(order.reload().items[0].warehouse, other)
		draft = frappe.get_doc("Delivery Note", draft_name)
		self.assertTrue(all(not line.warehouse for line in draft.items))
		draft.set_warehouse = self.warehouses["Available"]
		draft.save()
		sales_warehouse.confirm_delivery_warehouse(draft.name, str(draft.modified))
		self.assertEqual([line.warehouse for line in order.reload().items], [self.warehouses["Available"]] * 2)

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
			enqueue.assert_any_call(job, company=self.company.name, items=[self.item.name], enqueue_after_commit=True, queue="default")
			enqueue.reset_mock()
			reconciliation(available, 5, 21, "00:00:02").insert().submit()
			reconciliation(available, 4, 21, "00:00:03").insert().submit()
			reconciliation(self.warehouses["Quarantine"], 2, 20, "00:00:04").insert().submit()
			self.assertFalse(any(call.args and call.args[0] == job for call in enqueue.call_args_list))
			reconciliation(available, 6, 21, "00:00:05").insert().submit()
			enqueue.assert_any_call(job, company=self.company.name, items=[self.item.name], enqueue_after_commit=True, queue="default")
			auto.replan_items(self.company.name, [self.item.name])
			enqueue.assert_any_call("client_akivision.utils.automatic_delivery.process", sales_order=order.name,
				enqueue_after_commit=True, queue="default", background_queue="default")
		self.assertTrue(auto.process(order.name)["delivery_note"])
		self.assertEqual(order.reload().items[0].delivered_qty, 3)

	def test_partial_delivery_replenishment_and_idempotency(self):
		receipt = self.receive(10, posting_time="00:00:01")
		qi = self.inspect(receipt, 10, 10)
		self.release(qi, 6, posting_time="00:00:02")
		order = self.order(10)
		result = auto.process(order.name)
		self.assertTrue(result["delivery_note"])
		self.assertTrue(result["draft"])
		order.reload(); self.assertEqual(order.items[0].delivered_qty, 6)
		self.assertEqual(frappe.get_doc("Delivery Note", result["draft"]).items[0].qty, 4)
		again = auto.process(order.name)
		self.assertFalse(again["delivery_note"])
		self.release(qi, 4, posting_time="00:00:03")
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
		receipt = self.receive(6, posting_time="00:00:01")
		qi = self.inspect(receipt, 6, 6)
		self.release(qi, 6, posting_time="00:00:02")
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
		from erpnext.selling.doctype.sales_order import sales_order as native

		receipt = self.receive(10, posting_time="00:00:01")
		qi = self.inspect(receipt, 10, 10)
		self.release(qi, 10, posting_time="00:00:02")
		order = self.order(10)
		with patch.object(native, "make_delivery_note", wraps=native.make_delivery_note) as mapper:
			result = auto.process(order.name)
		mapper.assert_called_once_with(order.name, kwargs={"for_reserved_stock": True})
		self.assertIsNone(result["draft"], result)
		delivery = frappe.get_doc("Delivery Note", result["delivery_note"])
		delivery.cancel()
		order.reload()
		self.assertTrue(order.custom_aki_fulfilment_paused)
		self.assertTrue(auto.process(order.name)["skipped"])
		self.assertEqual(order.items[0].delivered_qty, 0)

	def test_automatic_and_manual_submissions_share_the_delivery_number_sequence(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

		receipt = self.receive(4, posting_time="00:00:01")
		inspection = self.inspect(receipt, 4, 4)
		self.release(inspection, 4, posting_time="00:00:02")
		automatic_order, manual_order = self.order(2), self.order(2)

		result = auto.process(automatic_order.name)
		self.assertTrue(result["delivery_note"], result)
		automatic = frappe.get_doc("Delivery Note", result["delivery_note"])
		prefix = f"AKI{getdate(automatic.posting_date):%Y%m%d}"
		self.assertRegex(automatic.custom_excel_delivery_no, f"^{prefix}[0-9]{{3}}$")

		manual = make_delivery_note(manual_order.name)
		manual.insert()
		self.assertFalse(manual.custom_excel_delivery_no)
		manual.submit()
		manual.reload()
		next_sequence = int(automatic.custom_excel_delivery_no[-3:]) + 1
		self.assertEqual(manual.custom_excel_delivery_no, f"{prefix}{next_sequence:03d}")

	def test_imported_notes_take_numbers_at_submit_in_either_entry(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

		receipt = self.receive(4, posting_time="00:00:01")
		inspection = self.inspect(receipt, 4, 4)
		self.release(inspection, 4, posting_time="00:00:02")
		direct, draft = (make_delivery_note(self.order(2).name) for _ in range(2))
		for delivery, posting_time in ((direct, "00:00:03"), (draft, "00:00:04")):
			delivery.set_posting_time = 1
			delivery.posting_time = posting_time
		with patch.dict(frappe.flags, in_import=True):
			direct.insert()
			direct.submit()
			draft.insert()
		self.assertFalse(draft.custom_excel_delivery_no)
		draft.submit()
		prefix = f"AKI{getdate(direct.posting_date):%Y%m%d}"
		self.assertRegex(direct.custom_excel_delivery_no, f"^{prefix}[0-9]{{3}}$")
		following = int(direct.custom_excel_delivery_no[-3:]) + 1
		self.assertEqual(draft.custom_excel_delivery_no, f"{prefix}{following:03d}")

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
		import json

		from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return
		receipt = self.receive(2); qi = self.inspect(receipt, 2, 2); self.release(qi, 2)
		order = self.order(2); result = auto.process(order.name)
		auto.confirm_dispatch(result["delivery_note"])
		issued = frappe.get_doc("Delivery Note", result["delivery_note"])
		self.assertTrue(issued.custom_excel_delivery_no)
		with open(frappe.get_app_path("client_akivision", "config", "excel_form_fields.json"), encoding="utf-8") as file:
			fields = json.load(file)["custom_fields"]["Delivery Note"]
		number_field = next(field for field in fields if field["fieldname"] == "custom_excel_delivery_no")
		# Apply the installed metadata in memory when the QA site has not been migrated yet.
		with patch.object(issued.meta.get_field("custom_excel_delivery_no"), "no_copy", number_field["no_copy"]):
			duplicate = frappe.copy_doc(issued, ignore_no_copy=False)
			returned = make_sales_return(issued.name)
		self.assertFalse(duplicate.custom_excel_delivery_no)
		self.assertFalse(returned.custom_excel_delivery_no)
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

	def test_warehouse_scoped_service_can_map_a_pending_order_without_general_read_access(self):
		from client_akivision.utils import job_profiles
		from client_akivision.utils.test_job_access import TestJobAccess

		user = TestJobAccess.user(job_profiles.WAREHOUSE, job_profiles.PRODUCTION)
		for doctype, value in (("Company", self.company.name), ("Warehouse", self.warehouses["Available"])):
			frappe.get_doc({"doctype": "User Permission", "user": user, "allow": doctype,
				"for_value": value, "apply_to_all_doctypes": 1}).insert()
		company = frappe.get_doc("Company", self.company.name)
		company.custom_aki_fulfilment_user = user
		company.save()
		for first_draft in (False, True):
			with self.subTest(first_draft=first_draft):
				order = self.order_without_warehouse(2)
				self.assertFalse(order.has_permission("read", user=user))
				result = (sales_warehouse._prepare_first_draft(order.name, order)
					if first_draft else auto.process(order.name))
				self.assertFalse(result["delivery_note"])
				draft = frappe.get_doc("Delivery Note", result["draft"])
				self.assertEqual(draft.get(sales_warehouse.STATUS), sales_warehouse.AWAITING)
				self.assertFalse(draft.items[0].warehouse)
				self.assertFalse(order.has_permission("read", user=user))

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
		receipt = self.receive(3, posting_time="00:00:01")
		qi = self.inspect(receipt, 3, 3)
		order = self.order(3, discount_amount=1, apply_discount_on="Net Total")
		discounts, totals = [], []
		for second in range(2, 5):
			self.release(qi, 1, posting_time=f"00:00:{second:02d}")
			result = auto.process(order.name)
			self.assertIsNotNone(result["delivery_note"], result)
			delivery = frappe.get_doc("Delivery Note", result["delivery_note"])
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

	def test_merge_purchase_requests_saves_allocations(self):
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		from client_akivision.utils.material_request_workflow import make_merged_purchase_order

		frappe.db.set_single_value("Buying Settings", "allow_multiple_items", 1)
		requests = []
		date = getdate(add_days(today(), 7))
		for qty in (6, 4):
			requests.append(frappe.get_doc({
				"doctype": "Material Request",
				"material_request_type": "Purchase",
				"company": self.company.name,
				"schedule_date": date,
				"items": [{
					"item_code": self.item.name,
					"qty": qty,
					"warehouse": self.warehouses["Available"],
					"schedule_date": date,
				}],
			}).insert().submit())

		po = make_merged_purchase_order([request.name for request in requests], self.supplier().name)
		self.assertTrue(po.is_new())
		self.assertFalse(po.get("custom_procurement_flow_status"))
		self.assertEqual(
			[(row.material_request, row.material_request_item, row.qty) for row in po.custom_source_allocations],
			[(request.name, request.items[0].name, request.items[0].qty) for request in requests],
		)

		# A stale form can still send the old Select default.
		po.custom_procurement_flow_status = "待收货"
		po.insert().reload()
		self.assertFalse(po.get("custom_procurement_flow_status"))
		self.assertEqual(
			[row.purchase_order_item for row in po.custom_source_allocations], [item.name for item in po.items],
		)
		allocation_names = [row.name for row in po.custom_source_allocations]
		po.items[0].qty = 5
		po.append("items", {
			"item_code": self.item.name,
			"qty": 2,
			"rate": 20,
			"warehouse": self.warehouses["Available"],
			"schedule_date": date,
		})
		po.save().reload()
		self.assertEqual([row.name for row in po.custom_source_allocations], allocation_names)
		self.assertEqual([row.qty for row in po.custom_source_allocations], [5, 4])
		po.submit()
		self.assertEqual(po.custom_procurement_flow_status, "待收货")
		self.assertEqual(
			[(row.material_request, row.qty, row.docstatus) for row in po.reload().custom_source_allocations],
			[(requests[0].name, 5, 1), (requests[1].name, 4, 1)],
		)
		self.assertEqual([request.reload().items[0].ordered_qty for request in requests], [5, 4])

		updated_items = [dict(row.as_dict(), docname=row.name) for row in po.items]
		updated_items[0]["qty"] = 4
		update_child_qty_rate("Purchase Order", frappe.as_json(updated_items), po.name)
		self.assertEqual([row.qty for row in po.reload().custom_source_allocations], [4, 4])
		self.assertEqual(requests[0].reload().items[0].ordered_qty, 4)

	def shortage_request(self, qty, *, uom="Nos", conversion_factor=1):
		date = getdate(add_days(today(), 7))
		return frappe.get_doc({
			"doctype": "Material Request",
			"material_request_type": "Purchase",
			"company": self.company.name,
			"custom_production_shortage_request": 1,
			"schedule_date": date,
			"items": [{
				"item_code": self.item.name, "qty": qty, "uom": uom, "conversion_factor": conversion_factor,
				"warehouse": self.warehouses["Available"], "schedule_date": date,
			}],
		}).insert().submit()

	def shortage_comparison(self, request, supplier, *, qty=None):
		source = request.items[0]
		qty = source.qty if qty is None else qty
		return frappe.get_doc({
			"doctype": "Purchase Comparison",
			"company": self.company.name,
			"material_request": request.name,
			"status": "Compared",
			"items": [{
				"item_code": source.item_code, "material_request_item": source.name,
				"qty": qty, "uom": source.uom, "warehouse": source.warehouse,
			}],
			"rows": [{
				"item_code": source.item_code, "material_request_item": source.name, "supplier": supplier,
				"selected": 1, "order_qty": qty, "recommended_qty": qty, "recommended_rate": 20,
			}],
		}).insert()

	def purchase_box(self):
		unit = "Rollout QA Box"
		if not frappe.db.exists("UOM", unit):
			frappe.get_doc({"doctype": "UOM", "uom_name": unit, "must_be_whole_number": 1}).insert()
		item = frappe.get_doc("Item", self.item.name)
		item.append("uoms", {"uom": unit, "conversion_factor": 5})
		item.save()
		return unit

	def receive_purchase_order(self, po, qty=None):
		notice = historical_notice(po)
		if qty is not None:
			notice.items[0].received_qty = qty
		notice.submit()
		frappe.get_doc(quality.make_quarantine_receipt(receiving_notice=notice.name)).insert().submit()

	def test_closed_shortage_order_releases_unreceived_stock_for_repurchase(self):
		from client_akivision.utils.material_request_workflow import make_merged_purchase_order
		from client_akivision.utils.supplier_purchase_consolidation import (
			create_supplier_purchase_order,
			get_pending_sources,
		)

		unit = self.purchase_box()
		request = self.shortage_request(10)
		supplier = self.supplier().name
		self.shortage_comparison(request, supplier)
		po = make_merged_purchase_order([request.name], supplier)
		po.items[0].update(dict(qty=1, uom=unit, conversion_factor=5, rate=100))
		po.insert()
		self.assertEqual(get_pending_sources(self.company.name, supplier)[0].available_qty, 5)
		po.items[0].qty = 2
		po.save().submit()
		self.assertEqual(get_pending_sources(self.company.name, supplier), [])

		self.receive_purchase_order(po, qty=1)
		po.reload().update_status("Closed")
		self.assertEqual(request.reload().items[0].ordered_qty, 5)
		self.assertEqual(get_pending_sources(self.company.name, supplier)[0].available_qty, 5)
		comparison = self.shortage_comparison(request, supplier, qty=5)
		self.assertEqual(get_pending_sources(self.company.name, supplier)[0].available_qty, 5)
		(replacement,) = create_supplier_purchase_order(
			supplier, [{"comparison_row": comparison.rows[0].name, "qty": 5}],
		)
		new_po = frappe.get_doc("Purchase Order", replacement["purchase_order"]).submit()
		self.assertEqual(new_po.items[0].stock_qty, 5)
		self.assertEqual(request.reload().items[0].ordered_qty, 10)
		self.assertEqual(get_pending_sources(self.company.name, supplier), [])

		frappe.db.set_single_value("Buying Settings", "over_order_allowance", 0)
		frappe.db.set_single_value("Stock Settings", "role_allowed_to_over_deliver_receive", "")
		frappe.db.savepoint("reopen_closed_shortage_po")
		with self.assertRaises(frappe.ValidationError):
			po.reload().update_status("Submitted")
		frappe.db.rollback(save_point="reopen_closed_shortage_po")
		self.assertEqual(po.reload().status, "Closed")
		self.assertEqual(request.reload().items[0].ordered_qty, 10)

	def test_supplier_consolidation_preserves_the_request_purchase_unit(self):
		from client_akivision.utils.material_request_workflow import make_merged_purchase_order
		from client_akivision.utils.supplier_purchase_consolidation import (
			create_supplier_purchase_order,
			get_pending_sources,
		)

		unit = self.purchase_box()
		request = self.shortage_request(2, uom=unit, conversion_factor=5)
		supplier = self.supplier().name
		comparison = self.shortage_comparison(request, supplier)
		po = make_merged_purchase_order([request.name], supplier)
		po.items[0].update(dict(qty=5, uom="Nos", stock_uom="Nos", conversion_factor=1, rate=4))
		po.insert()
		self.assertEqual(get_pending_sources(self.company.name, supplier)[0].available_qty, 1)

		(result,) = create_supplier_purchase_order(
			supplier, [{"comparison_row": comparison.rows[0].name, "qty": 1}],
		)
		batch = frappe.get_doc("Purchase Order", result["purchase_order"])
		item = batch.items[0]
		source = batch.custom_source_allocations[0]
		self.assertEqual((item.uom, item.qty, item.stock_qty), (unit, 1, 5))
		self.assertEqual((source.purchase_order_item, source.purchase_comparison), (item.name, comparison.name))
		self.assertEqual(get_pending_sources(self.company.name, supplier), [])

	def test_purchase_allocations_use_the_explicit_comparison(self):
		from client_akivision.utils.material_request_workflow import make_merged_purchase_order
		from client_akivision.utils.purchase_comparison import create_po_drafts

		request = self.shortage_request(10)
		supplier = self.supplier().name
		first = self.shortage_comparison(request, supplier)
		second = self.shortage_comparison(request, supplier)
		preview = make_merged_purchase_order([request.name], supplier)
		self.assertFalse(preview.custom_source_allocations[0].purchase_comparison)

		(name,) = create_po_drafts(first.name)
		po = frappe.get_doc("Purchase Order", name)
		self.assertEqual(po.custom_source_allocations[0].purchase_comparison, first.name)
		po.custom_source_allocations[0].purchase_comparison = second.name
		po.save().reload()
		self.assertEqual(po.custom_source_allocations[0].purchase_comparison, first.name)

	def test_increasing_submitted_purchase_quantity_refreshes_receiving_status(self):
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		from client_akivision.utils.material_request_workflow import make_merged_purchase_order

		request = self.shortage_request(20)
		po = make_merged_purchase_order([request.name], self.supplier().name)
		po.items[0].update(dict(qty=10, rate=20))
		po.insert().submit()
		self.receive_purchase_order(po)
		po.reload()
		self.assertEqual((po.per_received, po.custom_procurement_flow_status), (100, "待对账"))

		item = dict(po.items[0].as_dict(), docname=po.items[0].name, qty=20)
		update_child_qty_rate("Purchase Order", frappe.as_json([item]), po.name)
		po.reload()
		self.assertEqual((po.per_received, po.custom_procurement_flow_status), (50, "待收货"))
		self.assertEqual(po.custom_source_allocations[0].qty, 20)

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
		notice = historical_notice(po).submit()
		receipt = frappe.get_doc(quality.make_quarantine_receipt(receiving_notice=notice.name)).insert().submit()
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

	def test_return_components_keeps_the_work_order_and_reverses_the_transfer(self):
		from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry, make_stock_return_entry

		wip = frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "Return test WIP", "company": self.company.name,
			"custom_aki_stock_state": "Available"}).insert().name
		bom = self.production_bom()
		receipt = self.receive(3, item_code=bom.items[0].item_code)
		inspection = self.inspect(receipt, 3, 3)
		source = self.warehouses["Available"]
		release = frappe.get_doc(quality.make_release(inspection.name, 3, accepted_warehouse=source))
		self.assertEqual(release.custom_aki_movement_reason, "Accepted Quality Release")
		release.insert()
		release.reload()
		self.assertEqual((release.docstatus, release.custom_aki_movement_direction), (0, "Warehouse Transfer"))
		release.submit()
		work = frappe.get_doc({"doctype": "Work Order", "company": self.company.name, "production_item": self.item.name,
			"bom_no": bom.name, "qty": 3, "source_warehouse": source, "wip_warehouse": wip,
			"fg_warehouse": self.warehouses["Quarantine"], "planned_start_date": today(), "skip_transfer": 0})
		work.set_required_items()
		work.insert()
		work.submit()
		purpose = "Material Transfer for Manufacture"
		issued = frappe.get_doc(make_stock_entry(work.name, purpose, 3))
		issued.insert()
		issued.submit()
		returned = make_stock_return_entry(work.name)
		self.assertTrue(returned.is_return)
		self.assertEqual((returned.company, returned.custom_aki_movement_reason), (self.company.name, "Production Material Return"))
		returned.insert()
		returned.reload()
		self.assertFalse(returned.custom_stock_reason or returned.custom_stock_direction)
		self.assertEqual(returned.work_order, work.name)
		# Simulate a return opened in a tab that still has the old manual selector script.
		returned.update({"purpose": "Material Receipt", "stock_entry_type": "组装退料",
			"custom_stock_direction": "入库", "custom_stock_reason": "生产退料"})
		returned.save()
		returned.reload()
		self.assertEqual((returned.stock_entry_type, returned.purpose, returned.work_order), (purpose, purpose, work.name))
		self.assertEqual((returned.items[0].s_warehouse, returned.items[0].t_warehouse), (wip, source))
		self.assertEqual((returned.custom_aki_movement_direction, returned.custom_aki_movement_reason),
			("Stock Inbound", "Production Material Return"))
		returned.submit()
		rows = frappe.get_all("Stock Ledger Entry", filters={"voucher_type": "Stock Entry", "voucher_no": returned.name},
			fields=["warehouse", "actual_qty"])
		self.assertCountEqual([(r.warehouse, r.actual_qty) for r in rows], [(wip, -3), (source, 3)])

	def test_manufacture_preview_and_posting_for_three_components(self):
		from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry as receipt_entry

		source = self.warehouses["Available"]
		qc = self.warehouses["Quarantine"]
		wip = frappe.get_doc({
			"doctype": "Warehouse", "warehouse_name": "Rollout shared WIP and FG", "company": self.company.name,
			"custom_aki_stock_state": "Available",
		}).insert().name
		materials = []
		for index in range(3):
			code = f"ROLLOUT-MFG-{self.company.abbr}-{index}"
			raw = frappe.get_doc({
				"doctype": "Item", "item_code": code, "item_name": code, "item_group": self.item.item_group,
				"stock_uom": "Nos", "is_stock_item": 1, "include_item_in_manufacturing": 1,
				"custom_internal_model": code, "custom_external_model": code, "custom_product_name": code,
			}).insert()
			materials.append(raw.name)
			receipt = receipt_entry(item_code=raw.name, qty=20, company=self.company.name,
				to_warehouse=qc, rate=10, do_not_save=True)
			receipt.stock_entry_type = "Material Receipt"
			receipt.insert()
			receipt.submit()
			self.release(self.inspect(receipt, 20, 20), 20)

		bom = frappe.get_doc({
			"doctype": "BOM", "company": self.company.name, "item": self.item.name, "quantity": 1,
			"currency": "CNY", "conversion_rate": 1, "rm_cost_as_per": "Valuation Rate",
			"items": [{"item_code": code, "qty": 1, "uom": "Nos", "stock_uom": "Nos", "rate": 10}
				for code in materials],
		}).insert()
		bom.submit()
		work = frappe.get_doc({
			"doctype": "Work Order", "company": self.company.name, "production_item": self.item.name,
			"bom_no": bom.name, "qty": 20, "source_warehouse": source, "wip_warehouse": wip, "fg_warehouse": wip,
			"planned_start_date": today(), "skip_transfer": 0,
		})
		work.set_required_items()
		work.required_items[1].source_warehouse = qc
		work.insert()
		with self.assertRaisesRegex(frappe.ValidationError, materials[1]):
			work.submit()
		work.reload()
		work.required_items[1].source_warehouse = source
		work.save()
		work.submit()

		transfer_type = "Material Transfer for Manufacture"
		transfer = frappe.get_doc(make_stock_entry(work.name, transfer_type, 20))
		transfer.stock_entry_type = transfer_type
		self.assertTrue(all(row.s_warehouse == source and row.t_warehouse == wip for row in transfer.items))
		transfer.insert()
		transfer.submit()
		entry = frappe.get_doc(make_stock_entry(work.name, "Manufacture", 20))
		entry.stock_entry_type = "Manufacture"
		expected = [(self.item.name, qc, 20), *((code, wip, -20) for code in materials)]
		def directions():
			return [(r.item_code, r.t_warehouse or r.s_warehouse,
				r.transfer_qty if r.t_warehouse else -r.transfer_qty) for r in entry.items]
		self.assertEqual(entry.to_warehouse, qc)
		self.assertCountEqual(directions(), expected)
		entry.insert()
		ledger_filter = {"voucher_type": "Stock Entry", "voucher_no": entry.name, "is_cancelled": 0}
		self.assertFalse(frappe.db.exists("Stock Ledger Entry", ledger_filter))
		entry.submit()
		rows = frappe.get_all("Stock Ledger Entry", filters=ledger_filter, fields=["item_code", "warehouse", "actual_qty"])
		self.assertCountEqual([(r.item_code, r.warehouse, r.actual_qty) for r in rows], expected)
		self.assertEqual(frappe.db.get_value("Work Order", work.name, "fg_warehouse"), wip)

	def test_work_order_checks_only_effective_warehouse_sources(self):
		available = self.warehouses["Available"]
		rejected = self.warehouses["Rejected"]
		work = frappe._dict(company=self.company.name, skip_transfer=1, from_wip_warehouse=0,
			source_warehouse=rejected, wip_warehouse=rejected, required_items=[
				frappe._dict(idx=1, item_code=self.item.name, source_warehouse=available, required_qty=20,
					include_item_in_manufacturing=1)])
		quality.validate_work_order_sources(work)
		work.required_items[0].source_warehouse = None
		with self.assertRaisesRegex(frappe.ValidationError, self.item.name):
			quality.validate_work_order_sources(work)
		work.from_wip_warehouse = 1
		work.wip_warehouse = available
		quality.validate_work_order_sources(work)
		work.wip_warehouse = rejected
		with self.assertRaisesRegex(frappe.ValidationError, rejected):
			quality.validate_work_order_sources(work)

	def test_manufacture_targets_preserve_alternate_quarantine_and_source_only_rows(self):
		from erpnext.stock.doctype.stock_entry.stock_entry import StockEntry

		available = self.warehouses["Available"]
		qc = self.warehouses["Quarantine"]
		alternate = frappe.get_doc({
			"doctype": "Warehouse", "warehouse_name": "Rollout alternate QC", "company": self.company.name,
			"custom_aki_stock_state": "Quarantine",
		}).insert().name
		entry = frappe.get_doc({
			"doctype": "Stock Entry", "purpose": "Manufacture", "company": self.company.name,
			"work_order": "Preview", "to_warehouse": available,
			"items": [
				{"item_code": self.item.name, "s_warehouse": available},
				{"item_code": self.item.name, "t_warehouse": alternate, "type": "By-Product"},
				{"item_code": self.item.name, "t_warehouse": available, "is_finished_item": 1},
			],
		})
		with patch.object(quality, "enabled", return_value=False):
			quality.prepare_receipt(entry)
			self.assertEqual(entry.to_warehouse, available)
			self.assertEqual(entry.items[2].t_warehouse, available)
		quality.prepare_receipt(entry)
		self.assertEqual(entry.to_warehouse, qc)
		self.assertFalse(entry.items[0].t_warehouse)
		self.assertEqual(entry.items[0].s_warehouse, available)
		self.assertEqual(entry.items[1].t_warehouse, alternate)
		self.assertEqual(entry.items[2].t_warehouse, qc)
		with patch.object(StockEntry, "set_batchwise_finished_goods") as allocate:
			entry.set_batchwise_finished_goods({"to_warehouse": available}, None)
			self.assertEqual(allocate.call_args.args[0]["to_warehouse"], qc)
			entry.set_batchwise_finished_goods({}, None, existing_row=entry.items[1])
			self.assertEqual(allocate.call_args.args[0]["to_warehouse"], alternate)

		entry.to_warehouse = alternate
		entry.items[2].t_warehouse = available
		entry.items[1].t_warehouse = qc
		quality.prepare_receipt(entry)
		self.assertEqual(entry.items[2].t_warehouse, alternate)
		self.assertEqual(entry.items[1].t_warehouse, qc)
		entry.items[2].t_warehouse = self.warehouses["Rejected"]
		quality.prepare_receipt(entry)
		with self.assertRaises(frappe.ValidationError):
			quality.validate_receipt(entry)
		self.assertEqual(quality.receipt_destination(available, alternate, company="Another Company"), available)

	def test_alternate_quarantine_survives_manufacture_quantity_change(self):
		self.assert_alternate_manufacture_posting(batch=False)

	def test_batch_bundle_and_ledger_use_alternate_quarantine_after_quantity_change(self):
		self.assert_alternate_manufacture_posting(batch=True)

	def assert_alternate_manufacture_posting(self, *, batch):
		from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry

		qc, source = self.warehouses["Quarantine"], self.warehouses["Available"]
		alternate = frappe.get_doc({"doctype": "Warehouse", "company": self.company.name,
			"warehouse_name": "Rollout alternate FG", "custom_aki_stock_state": "Quarantine"}).insert().name
		if batch:
			frappe.db.set_single_value("Stock Settings", "enable_serial_and_batch_no_for_item", 1)
			frappe.db.set_single_value("Manufacturing Settings", "make_serial_no_batch_from_work_order", 1)
			frappe.defaults.set_user_default("company", self.company.name)
			frappe.local.new_doc_templates.pop("Serial and Batch Bundle", None)
			item = frappe.get_doc("Item", self.item.name)
			item.update({"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "AKI-QA-FG-.#####"})
			item.save()

		bom = self.production_bom()
		raw = bom.items[0].item_code
		receipt = self.receive(2, item_code=raw)
		self.release(self.inspect(receipt, 2, 2), 2)
		work = frappe.get_doc({"doctype": "Work Order", "company": self.company.name, "production_item": self.item.name,
			"bom_no": bom.name, "qty": 2, "skip_transfer": 1, "planned_start_date": today(),
			"has_batch_no": int(batch), "source_warehouse": source, "fg_warehouse": qc if batch else source})
		work.set_required_items()
		work.insert()
		work.submit()
		entry = frappe.get_doc(make_stock_entry(work.name, "Manufacture", 2))
		entry.stock_entry_type = "Manufacture"
		self.assertEqual(next(row.t_warehouse for row in entry.items if row.is_finished_item), qc)
		entry.to_warehouse = alternate
		for row in entry.items:  # Desk copies a changed header to every line.
			row.t_warehouse = alternate
		entry.fg_completed_qty = 1
		entry.get_items()
		fg = next(row for row in entry.items if row.is_finished_item)
		self.assertEqual((entry.to_warehouse, fg.t_warehouse, fg.qty), (alternate, alternate, 1))
		if batch:
			self.assertTrue(fg.serial_and_batch_bundle)
			self.assertEqual(frappe.db.get_value("Serial and Batch Bundle", fg.serial_and_batch_bundle, "warehouse"), alternate)
		entry.insert()
		entry.submit()
		ledger = frappe.get_all("Stock Ledger Entry", filters={"voucher_type": "Stock Entry", "voucher_no": entry.name,
			"is_cancelled": 0}, fields=["item_code", "warehouse", "actual_qty", "serial_and_batch_bundle"])
		self.assertCountEqual([(r.item_code, r.warehouse, r.actual_qty) for r in ledger],
			[(raw, source, -1), (self.item.name, alternate, 1)])
		if batch:
			bundle = frappe.get_doc("Serial and Batch Bundle", next(r.serial_and_batch_bundle for r in ledger if r.item_code == self.item.name))
			self.assertEqual((bundle.docstatus, bundle.warehouse), (1, alternate))
			self.assertEqual([(row.warehouse, row.qty) for row in bundle.entries], [(alternate, 1)])

	def test_job_card_uses_operation_then_header_then_material_source(self):
		from frappe.model.mapper import make_mapped_doc

		from client_akivision.utils.auto_draft_read import get_unread_auto_draft_names
		from client_akivision.utils.auto_draft_rules import DRAFT_REVISION

		source, held = self.warehouses["Available"], self.warehouses["Quarantine"]
		wip = frappe.get_doc({"doctype": "Warehouse", "company": self.company.name,
			"warehouse_name": "Rollout Job WIP", "custom_aki_stock_state": "Available"}).insert().name
		bom = self.production_bom()
		receipt = self.receive(2, item_code=bom.items[0].item_code)
		self.release(self.inspect(receipt, 2, 2), 2)
		operation = frappe.get_doc({"doctype": "Operation", "name": "Rollout Assembly"}).insert().name
		station = frappe.get_doc({"doctype": "Workstation", "workstation_name": "Rollout Assembly Bench",
			"production_capacity": 1}).insert().name
		frappe.db.set_single_value("Manufacturing Settings", "disable_capacity_planning", 1)
		work = frappe.get_doc({"doctype": "Work Order", "company": self.company.name, "production_item": self.item.name,
			"bom_no": bom.name, "qty": 2, "planned_start_date": today(), "skip_transfer": 0,
			"transfer_material_against": "Job Card", "wip_warehouse": wip, "fg_warehouse": source, "source_warehouse": held})
		work.append("operations", {"operation": operation, "workstation": station, "time_in_mins": 10})
		work.set_required_items()
		row = work.required_items[0]
		row.operation = operation
		row.source_warehouse = source
		work.insert()
		with self.assertRaisesRegex(frappe.ValidationError, held):
			work.submit()
		work.reload()
		work.source_warehouse = source
		work.operations[0].source_warehouse = held
		work.save()
		with self.assertRaisesRegex(frappe.ValidationError, operation):
			work.submit()
		work.reload()
		work.source_warehouse = held
		work.required_items[0].source_warehouse = held
		work.operations[0].source_warehouse = source
		work.save()
		work.submit()
		card = frappe.get_doc("Job Card", {"work_order": work.name, "operation": operation})
		self.assertEqual([row.source_warehouse for row in card.items], [source])
		transfer = make_mapped_doc("erpnext.manufacturing.doctype.job_card.job_card.make_stock_entry", card.name)
		transfer.stock_entry_type = "Material Transfer for Manufacture"
		self.assertEqual([(r.s_warehouse, r.t_warehouse) for r in transfer.items], [(source, wip)])
		self.assertTrue(transfer.get(DRAFT_REVISION))
		transfer.insert()
		self.assertEqual(get_unread_auto_draft_names("Stock Entry", [transfer.name]), [transfer.name])
		transfer.submit()
		ledger = frappe.get_all("Stock Ledger Entry", filters={"voucher_no": transfer.name, "voucher_type": "Stock Entry",
			"is_cancelled": 0, "item_code": bom.items[0].item_code}, fields=["warehouse", "actual_qty"])
		self.assertCountEqual([(r.warehouse, r.actual_qty) for r in ledger], [(source, -2), (wip, 2)])

	def test_native_quality_inspection_draft_is_unread(self):
		from client_akivision.utils.auto_draft_read import get_unread_auto_draft_names

		receipt = self.receive(2)
		row = receipt.items[0]
		make_inspections = frappe.get_attr(
			frappe.override_whitelisted_method("erpnext.controllers.stock_controller.make_quality_inspections")
		)
		names = make_inspections(
			self.company.name,
			"Stock Entry",
			receipt.name,
			[dict(item_code=row.item_code, qty=row.qty, sample_size=1, child_row_reference=row.name)],
			"Outgoing",
		)
		self.assertEqual(len(names), 1)
		inspection = frappe.get_doc("Quality Inspection", names[0])
		self.assertEqual(inspection.child_row_reference, row.name)
		self.assertEqual(get_unread_auto_draft_names("Quality Inspection", names), names)

	def test_job_card_saves_unread_semi_finished_manufacture(self):
		from erpnext.manufacturing.doctype.work_order.work_order import make_work_order
		from frappe.handler import run_doc_method
		from werkzeug.wrappers import Request

		from client_akivision.utils.auto_draft_read import get_unread_auto_draft_names

		source = self.warehouses["Available"]
		raw, semi = [
			frappe.get_doc({
				"doctype": "Item",
				"item_code": f"ROLLOUT-QA-{stage}-{self.company.abbr}",
				"item_group": self.item.item_group,
				"stock_uom": "Nos",
				"is_stock_item": 1,
			}).insert().name
			for stage in ("RAW", "SEMI")
		]
		bom = frappe.get_doc({
			"doctype": "BOM",
			"item": self.item.name,
			"company": self.company.name,
			"quantity": 1,
			"with_operations": 1,
			"track_semi_finished_goods": 1,
		})
		station = frappe.get_doc({
			"doctype": "Workstation", "workstation_name": "Rollout Semi-Finished Bench", "production_capacity": 1,
		}).insert().name
		for idx, (component, product, label) in enumerate(
			((raw, semi, "Prepare"), (semi, self.item.name, "Finish")), 1
		):
			operation = frappe.get_doc({"doctype": "Operation", "name": f"Rollout Semi-Finished {label}"}).insert().name
			bom.append("operations", {
				"operation": operation,
				"workstation": station,
				"time_in_mins": 10,
				"sequence_id": idx,
				"finished_good": product,
				"finished_good_qty": 1,
				"is_final_finished_good": idx == 2,
				"skip_material_transfer": 1,
				"source_warehouse": source,
				"fg_warehouse": self.warehouses["Quarantine"],
			})
			bom.append("items", {"item_code": component, "qty": 1, "uom": "Nos", "operation_row_id": idx})
		bom.insert().submit()

		frappe.db.set_single_value("Manufacturing Settings", "disable_capacity_planning", 1)
		receipt = self.receive(2, item_code=raw)
		self.release(self.inspect(receipt, 2, 2), 2)
		work = make_work_order(bom.name, self.item.name, qty=2, company=self.company.name)
		work.update({
			"planned_start_date": today(),
			"skip_transfer": 1,
			"source_warehouse": source,
			"wip_warehouse": source,
			"fg_warehouse": self.warehouses["Quarantine"],
		})
		work.insert().submit()
		card = frappe.get_doc("Job Card", {"work_order": work.name, "operation": bom.operations[0].operation})
		card.append("time_logs", {
			"from_time": f"{today()} 08:00:00", "to_time": f"{today()} 08:10:00", "completed_qty": card.for_quantity,
		})
		card.submit()
		response = frappe._dict(docs=[])
		with (
			patch.object(frappe.local, "request", Request.from_values(method="POST"), create=True),
			patch.object(frappe.local, "response", response, create=True),
		):
			run_doc_method("make_stock_entry_for_semi_fg_item", dt=card.doctype, dn=card.name, args={"auto_submit": 0})
		entry = frappe.get_doc("Stock Entry", response.message["name"])
		self.assertEqual((entry.docstatus, entry.job_card, entry.purpose), (0, card.name, "Manufacture"))
		self.assertEqual([row.item_code for row in entry.items if row.is_finished_item], [semi])
		self.assertEqual(get_unread_auto_draft_names(entry.doctype, [entry.name]), [entry.name])

	def test_legacy_shortage_comparison_creates_and_updates_unread_purchase_drafts(self):
		from client_akivision.utils import auto_draft_read, purchase_comparison, supplier_purchase_consolidation
		from client_akivision.utils.auto_draft_rules import DRAFT_REVISION
		from client_akivision.utils.purchase_order_draft import add_item_to_supplier_po_draft

		frappe.db.set_single_value("Buying Settings", "allow_multiple_items", 0)
		bom = self.production_bom()
		item = bom.items[0].item_code
		warehouse = self.warehouses["Available"]
		supplier = self.supplier().name
		date = today()
		frappe.get_doc({
			"doctype": "Supplier Quotation",
			"company": self.company.name,
			"supplier": supplier,
			"transaction_date": date,
			"valid_till": add_days(date, 7),
			"currency": "CNY",
			"items": [dict(item_code=item, qty=1, rate=19, warehouse=warehouse)],
		}).insert().submit()

		for first_order in ("none", "manual", "partial_consolidation", "full_consolidation"):
			frappe.db.savepoint("legacy_shortage_order_case")
			with self.subTest(first_order=first_order):
				work = frappe.get_doc({
					"doctype": "Work Order",
					"company": self.company.name,
					"production_item": self.item.name,
					"qty": 4,
					"bom_no": bom.name,
					"planned_start_date": date,
					"source_warehouse": warehouse,
					"wip_warehouse": warehouse,
					"fg_warehouse": warehouse,
				}).insert()
				result = supplier_purchase_consolidation.create_purchase_requests_for_shortages(
					work.doctype, work.name, [dict(item_code=item, warehouse=warehouse, shortage_qty=2)]
				)
				self.assertFalse(result["failures"])
				request = frappe.get_doc("Material Request", result["created"][0]["material_request"])
				request.submit()
				comparison = purchase_comparison.create_from_material_request(request.name)
				purchase_comparison.run_comparison_for(comparison)

				seed = None
				if first_order == "manual":
					seed = add_item_to_supplier_po_draft(
						supplier, item, 1, 19, self.company.name,
						material_request=request.name,
						material_request_item=request.items[0].name,
						purchase_comparison=comparison,
						warehouse=warehouse,
					)["purchase_order"]
					self.assertFalse(frappe.db.get_value("Purchase Order", seed, DRAFT_REVISION))
				elif first_order.endswith("consolidation"):
					(pending,) = supplier_purchase_consolidation.get_pending_sources(self.company.name, supplier)
					qty = pending.available_qty if first_order == "full_consolidation" else 1
					(merged,) = supplier_purchase_consolidation.create_supplier_purchase_order(
						supplier, [dict(comparison_row=pending.comparison_row, qty=qty)]
					)
					seed = merged["purchase_order"]

				(name,) = purchase_comparison.create_po_drafts(comparison)
				if first_order in ("manual", "full_consolidation"):
					self.assertEqual(name, seed)
				elif seed:
					self.assertNotEqual(name, seed)
				po = frappe.get_doc("Purchase Order", name)
				revision = po.get(DRAFT_REVISION)
				self.assertTrue(revision)
				self.assertEqual(po.items[0].qty, 1 if first_order == "partial_consolidation" else 2)
				allocated = frappe.get_all(
					"Purchase Order Item", filters={"material_request_item": request.items[0].name}, pluck="stock_qty"
				)
				self.assertEqual(sum(allocated), 2)
				self.assertFalse(supplier_purchase_consolidation.get_pending_sources(self.company.name, supplier))
				self.assertEqual(auto_draft_read.get_unread_auto_draft_names(po.doctype, [name]), [name])
				self.assertTrue(auto_draft_read.mark_auto_draft_read(po.doctype, name, revision)["read"])
				self.assertEqual(purchase_comparison.create_po_drafts(comparison), [name])
				self.assertEqual(po.reload().items[0].qty, 1 if first_order == "partial_consolidation" else 2)
				self.assertEqual(po.get(DRAFT_REVISION), revision)
				self.assertEqual(auto_draft_read.get_unread_auto_draft_names(po.doctype, [name]), [])
			frappe.db.rollback(save_point="legacy_shortage_order_case")

	def test_receipt_mapping_keeps_one_unread_draft_when_adding_purchase_orders(self):
		from frappe.model.mapper import map_docs

		from client_akivision.utils.auto_draft_origin import TEMPLATE_DOCTYPE
		from client_akivision.utils.auto_draft_read import get_unread_auto_draft_names
		from client_akivision.utils.auto_draft_rules import DRAFT_REVISION

		supplier = self.supplier().name
		date = add_days(today(), 5)
		second_item = frappe.get_doc({
			"doctype": "Item",
			"item_code": "ROLLOUT-RECEIPT-OTHER-" + self.company.abbr,
			"item_group": self.item.item_group,
			"stock_uom": self.item.stock_uom,
		}).insert()
		orders = [
			frappe.get_doc({
				"doctype": "Purchase Order",
				"supplier": supplier,
				"company": self.company.name,
				"currency": "CNY",
				"schedule_date": date,
				"items": [dict(
					item_code=item.name, qty=2, rate=15, schedule_date=date, warehouse=self.warehouses["Available"],
				)],
			}).insert().submit()
			for item in (self.item, second_item)
		]
		target = frappe.new_doc("Purchase Receipt")
		target.update({"supplier": supplier, "company": self.company.name})
		method = "erpnext.buying.doctype.purchase_order.purchase_order.make_purchase_receipt"
		first = map_docs(method, frappe.as_json([orders[0].name]), target.as_json())
		reference = first.get(DRAFT_REVISION)
		self.assertTrue(reference)
		mapped = map_docs(method, frappe.as_json([orders[1].name]), first.as_json())
		self.assertEqual(mapped.get(DRAFT_REVISION), reference)

		payload = mapped.as_dict()
		receipt = frappe.get_doc(payload).insert()
		self.assertCountEqual([row.purchase_order for row in receipt.items], [order.name for order in orders])
		self.assertEqual(get_unread_auto_draft_names(receipt.doctype, [receipt.name]), [receipt.name])
		self.assertEqual(frappe.db.get_value(TEMPLATE_DOCTYPE, reference, "saved_document"), receipt.name)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(payload).insert()

	def test_bom_quality_inspection_is_unread_after_entering_the_reference(self):
		from frappe.model.mapper import make_mapped_doc

		from client_akivision.utils.auto_draft_read import get_unread_auto_draft_names
		from client_akivision.utils.auto_draft_rules import DRAFT_REVISION

		bom = self.production_bom()
		bom.db_set("inspection_required", 1, update_modified=False)
		receipt = self.receive(2)
		inspection = make_mapped_doc(
			"erpnext.stock.doctype.quality_inspection.quality_inspection.make_quality_inspection", bom.name
		)
		self.assertTrue(inspection.get(DRAFT_REVISION))
		inspection.update({
			"inspection_type": "In Process", "reference_type": receipt.doctype,
			"reference_name": receipt.name, "sample_size": 1,
		})
		inspection.insert()
		self.assertEqual(get_unread_auto_draft_names(inspection.doctype, [inspection.name]), [inspection.name])

	def test_operation_source_fallback_and_semi_finished_backflush(self):
		available, held = self.warehouses["Available"], self.warehouses["Rejected"]
		row = frappe._dict(idx=1, item_code="RAW", required_qty=1, operation_row_id=2,
			source_warehouse=held, include_item_in_manufacturing=0)
		op = frappe._dict(idx=2, operation="Assembly", wip_warehouse=available)
		work = frappe._dict(company=self.company.name, operations=[op], required_items=[row],
			transfer_material_against="Job Card", skip_transfer=0)
		with self.assertRaisesRegex(frappe.ValidationError, "RAW"):
			quality.validate_work_order_sources(work)
		row.operation_row_id = 3
		quality.validate_work_order_sources(work)
		row.operation = op.operation
		work.track_semi_finished_goods = 1
		work.skip_transfer = 1
		work.from_wip_warehouse = 1
		op.skip_material_transfer = 1
		op.backflush_from_wip_warehouse = 1
		quality.validate_work_order_sources(work)
		op.wip_warehouse = held
		with self.assertRaisesRegex(frappe.ValidationError, "Assembly"):
			quality.validate_work_order_sources(work)
		work.wip_warehouse = available
		quality.validate_work_order_sources(work)
		op.backflush_from_wip_warehouse = 0
		with self.assertRaisesRegex(frappe.ValidationError, "RAW"):
			quality.validate_work_order_sources(work)
		op.source_warehouse = available
		work.wip_warehouse = held
		quality.validate_work_order_sources(work)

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
