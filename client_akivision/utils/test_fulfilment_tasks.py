"""Exercise the Desk handoffs with scoped users and native stock documents."""

import unittest
from unittest.mock import patch

import frappe
from erpnext.stock.utils import get_stock_balance
from frappe.utils import today

from client_akivision.utils import access_policy, automatic_delivery, fulfilment_tasks, production_drafts, supply_buying
from client_akivision.utils import purchase_receiving_automation as receiving
from client_akivision.utils import test_sales_supply_plan as supply_tests
from client_akivision.utils.test_rollout_workflow import historical_notice
from client_akivision.utils.auto_draft_rules import DRAFT_REVISION
from client_akivision.utils.fulfilment_settings import get_settings, save_settings
from client_akivision.utils.test_access_policy import record


class TestFulfilmentTasks(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		supply_tests.TestSalesSupplyPlan.setUpClass()
		cls.plan = supply_tests.TestSalesSupplyPlan()

	@classmethod
	def tearDownClass(cls):
		supply_tests.TestSalesSupplyPlan.tearDownClass()

	def setUp(self):
		self.plan.setUp()
		self.company = self.plan.company.name
		self.wip = self.plan.make_adjustment_wip()
		self.warehouses = self.plan.fixture.warehouses
		settings = get_settings(self.company)
		self.assertEqual(settings["fields"][receiving.AUTO_PRODUCTION_QUALITY]["value"], 0)
		save_settings(self.company, settings["modified"], {receiving.AUTO_RECEIVING: 1})

	def tearDown(self):
		self.plan.tearDown()

	def enable_production(self):
		settings = get_settings(self.company)
		save_settings(self.company, settings["modified"], {receiving.AUTO_PRODUCTION_QUALITY: 1})

	def user(self, *roles, warehouses=()):
		user = frappe.get_doc({
			"doctype": "User", "email": f"fulfilment-tasks-{frappe.generate_hash(length=10)}@example.test",
			"first_name": "Fulfilment QA", "send_welcome_email": 0,
			"roles": [{"role": role} for role in roles],
		}).insert()
		for doctype, value in [("Company", self.company), *[("Warehouse", wh) for wh in warehouses]]:
			frappe.get_doc({
				"doctype": "User Permission", "user": user.name, "allow": doctype, "for_value": value,
				"apply_to_all_doctypes": 1,
			}).insert()
		return user.name

	def task(self, role, doc, stage, view="actionable", query=None):
		tasks = fulfilment_tasks.get_fulfilment_tasks(self.company, role, view, query or doc.name)["tasks"]
		# Qty lists contain no supplier pricing, company costs, or stock-entry valuation.
		for task in tasks:
			for item in task["items"]:
				self.assertLessEqual(set(item), {"item_code", "qty", "uom", "delivered_qty", "dispatched_qty"})
		self.assertIn((doc.name, stage), [(task["name"], task["stage"]) for task in tasks])
		return next(task for task in tasks if task["name"] == doc.name and task["stage"] == stage)

	def next_document(self, source):
		receiving.process(source.doctype, source.name)
		receiving.process(source.doctype, source.name)
		result = receiving.get_next_step(source.doctype, source.name)
		self.assertIsNotNone(result)
		self.assertFalse(result["issue"], result["issue"])
		(name,) = result["drafts"]
		doc = frappe.get_doc(result["doctype"], name)
		self.assertEqual(doc.docstatus, 0)
		self.assertTrue(doc.get(DRAFT_REVISION))
		self.assertFalse(frappe.db.exists("Stock Ledger Entry", {"voucher_no": name, "voucher_type": doc.doctype}))
		return doc

	def inspect_and_release(self, receipt, accepted, inspector, warehouse, restricted=None, *, check_revocation=False):
		frappe.set_user(inspector)
		inspection = self.next_document(receipt)
		self.assertEqual(inspection.reference_name, receipt.name)
		self.assertFalse(inspection.inspected_by)
		self.assertEqual(self.task("quality", inspection, "inspect", query=inspection.item_code)["action"], "claim")
		if restricted:
			frappe.set_user(restricted)
			self.assertFalse(fulfilment_tasks.get_fulfilment_tasks(self.company, "quality", query=inspection.name)["tasks"])
			with self.assertRaises(frappe.PermissionError):
				receiving.claim_inspection(inspection.name)
			frappe.clear_messages()
			frappe.set_user(inspector)
		receiving.claim_inspection(inspection.name)
		receiving.claim_inspection(inspection.name)
		if check_revocation:
			self.check_claimed_inspection_scope(inspection, inspector)
		inspection.reload()
		self.assertEqual(inspection.inspected_by, inspector)
		inspection.custom_accepted_qty = accepted
		inspection.custom_rejected_qty = inspection.custom_inspection_qty - accepted
		if inspection.custom_rejected_qty:
			inspection.custom_rejection_reason = "QA dimensional test"
		inspection.submit()
		frappe.set_user(warehouse)
		if receipt.doctype == "Purchase Receipt":
			receiving.process(inspection.doctype, inspection.name)
			self.task("warehouse", inspection, "putaway")
			target = self.warehouses["Available"]
			release = frappe.get_doc("Stock Entry", receiving.prepare_putaway(inspection.name, target, accepted))
		else:
			release = self.next_document(inspection)
		self.task("warehouse", release, "review_release")
		self.assertEqual(release.items[0].t_warehouse, self.warehouses["Available"])
		release.submit()

	def check_claimed_inspection_scope(self, inspection, inspector):
		self.assertTrue(inspection.has_permission("read"))
		frappe.set_user("Administrator")
		restriction = frappe.get_doc({
			"doctype": "User Permission", "user": inspector, "allow": "Warehouse",
			"for_value": self.warehouses["Available"], "apply_to_all_doctypes": 0, "applicable_for": "Stock Entry",
		}).insert()
		frappe.set_user(inspector)
		self.assertFalse(inspection.has_permission("read"))
		self.assertFalse(access_policy.matches(inspection.doctype, inspection.name, ptype="export"))
		self.assertFalse(frappe.get_list("Quality Inspection", filters={"name": inspection.name}))
		self.assertFalse(fulfilment_tasks.get_fulfilment_tasks(self.company, "quality", query=inspection.name)["tasks"])
		frappe.set_user("Administrator")
		restriction.delete()
		frappe.set_user(inspector)
		self.assertTrue(inspection.has_permission("read"))

	def test_purchase_ignores_single_permitted_warehouse_only_on_new_rows(self):
		frappe.db.set_single_value(access_policy.SETTINGS, "procurement_scope", "Creator")
		frappe.clear_document_cache(access_policy.SETTINGS, access_policy.SETTINGS)
		wh = self.plan.wh
		buyer = self.user("Stock User", "Purchase Manager", "Purchase User", warehouses=(wh,))
		raw = self.plan.component()
		supplier = self.plan.supplier
		frappe.db.set_value("Supplier", supplier, "owner", buyer)
		frappe.set_user(buyer)
		try:
			for dt in ("Material Request", "Purchase Order"):
				doc = frappe.new_doc(dt)
				self.assertEqual(doc.set_warehouse, wh)
				doc.update(dict(company=self.company, transaction_date=today(), schedule_date=today()))
				if dt == "Material Request":
					doc.material_request_type = "Purchase"
				else:
					doc.supplier = supplier
				doc.append("items", dict(item_code=raw.name, qty=2, rate=5, schedule_date=today()))
				doc.insert().reload()
				self.assertFalse(doc.set_warehouse)
				self.assertFalse(doc.items[0].warehouse)
				# An existing, explicitly assigned warehouse survives the next save.
				doc.set_warehouse = doc.items[0].warehouse = wh
				doc.save().reload()
				self.assertEqual(doc.items[0].warehouse, wh)
				doc.save().reload()
				self.assertEqual(doc.set_warehouse, wh)
				self.assertEqual(doc.items[0].warehouse, wh)
		finally:
			frappe.set_user("Administrator")

	def test_mapped_purchases_follow_source_instead_of_single_warehouse_permission(self):
		from erpnext.stock.doctype.material_request.material_request import (
			make_purchase_order,
			make_request_for_quotation,
		)

		from client_akivision.utils import purchase_comparison

		frappe.db.set_single_value(access_policy.SETTINGS, "procurement_scope", "Creator")
		frappe.clear_document_cache(access_policy.SETTINGS, access_policy.SETTINGS)
		wh = self.plan.wh
		buyer = self.user("Stock User", "Purchase Manager", "Purchase User", access_policy.COST, warehouses=(wh,))
		raw = self.plan.component()
		supplier = self.plan.supplier
		frappe.db.set_value("Supplier", supplier, "owner", buyer)
		frappe.set_user(buyer)
		try:
			for destination in (None, wh):
				mr = frappe.new_doc("Material Request")
				mr.update(dict(company=self.company, transaction_date=today(), schedule_date=today(),
					material_request_type="Purchase"))
				mr.append("items", dict(item_code=raw.name, qty=2, rate=5, schedule_date=today()))
				mr.insert()
				if destination:
					mr.set_warehouse = mr.items[0].warehouse = destination
					mr.save()
				mr.submit().reload()
				comparison = frappe.get_doc("Purchase Comparison", purchase_comparison.create_from_material_request(mr.name))
				quotation = make_request_for_quotation(mr.name)
				po = make_purchase_order(mr.name)
				for doc in (mr, comparison, quotation, po):
					self.assertEqual(doc.items[0].warehouse or None, destination, doc.doctype)
				po.supplier = supplier
				po.items[0].rate = 5
				po.insert().submit().reload()
				self.assertEqual(po.items[0].warehouse or None, destination)
				doc = historical_notice(po)
				self.assertEqual(doc.items[0].warehouse or None, destination)
		finally:
			frappe.set_user("Administrator")

	def test_direct_receipt_scoped_to_available_warehouse_and_submitted_source(self):
		from client_akivision.utils import purchase_quality_flow as flow

		frappe.db.set_single_value(access_policy.SETTINGS, "procurement_scope", "Creator")
		frappe.clear_document_cache(access_policy.SETTINGS, access_policy.SETTINGS)
		frappe.db.set_value("Company", self.company, {
			"custom_aki_quality_hold": 0, receiving.AUTO_RECEIVING: 0, "custom_aki_auto_delivery": 0,
		})
		frappe.clear_document_cache("Company", self.company)
		roles = ("Stock User", "AKI Warehouse Operator", "AKI Warehouse Scoped User")
		operator = self.user(*roles, warehouses=(self.plan.wh,))
		restricted = self.user(*roles, warehouses=(self.warehouses["Quarantine"],))
		raw = self.plan.component()
		fixed = self.plan.purchase(raw.name, 2, warehouse=self.wip)
		po = self.plan.purchase(raw.name, 5, warehouse="")
		notice = historical_notice(po).submit()
		qi = frappe.get_doc("Quality Inspection", flow.create_quality_inspections_from_notice(notice.name)["created"][0])
		qi.custom_purchase_quality_items[0].accepted_qty = 5
		qi.submit()
		frappe.set_user(restricted)
		for source in (po, notice, qi):
			self.assertFalse(source.has_permission("read"))
		with self.assertRaises(frappe.PermissionError):
			flow.create_purchase_receipt_from_quality(receiving_notice=notice.name, warehouse=self.plan.wh)

		frappe.set_user(operator)
		self.assertFalse(fixed.has_permission("read"))
		self.assertFalse(access_policy.can_view_purchase_prices())
		for source in (po, notice, qi):
			self.assertTrue(source.has_permission("read"))
			self.assertIn(source.name, frappe.get_list(source.doctype, filters={"name": source.name}, pluck="name"))
			self.assertFalse(source.has_permission("write"))
			self.assertFalse(access_policy.matches(source.doctype, source.name, ptype="export"))
		self.assertTrue(flow.create_purchase_receipt_from_quality(receiving_notice=notice.name)["needs_destination"])
		with self.assertRaises(frappe.PermissionError):
			flow.create_purchase_receipt_from_quality(receiving_notice=notice.name, warehouse=self.wip)
		result = flow.create_purchase_receipt_from_quality(receiving_notice=notice.name, warehouse=self.plan.wh)
		receipt = frappe.get_doc("Purchase Receipt", result["purchase_receipt"]).submit()
		self.assertEqual(receipt.items[0].warehouse, self.plan.wh)
		self.assertEqual(get_stock_balance(raw.name, self.plan.wh), 5)
		for source in (po, notice, qi):
			self.assertFalse(source.has_permission("read"))

	def test_missing_responsible_buyer_leaves_request_open(self):
		frappe.db.set_single_value(access_policy.SETTINGS, "procurement_scope", "Creator")
		frappe.clear_document_cache(access_policy.SETTINGS, access_policy.SETTINGS)
		production = self.user("Manufacturing User", "AKI Production Operator")
		self.plan.quote()
		order, request = self.plan.purchase_request(3)
		frappe.set_user(production)
		request.submit()
		frappe.set_user("Administrator")
		self.assertEqual(supply_buying.process_request(request.name, confirmed_by=production), [])
		self.assertFalse(supply_buying.orders_by_request([request.items[0].name]))
		self.assertIn("Assign a buyer", self.plan.demand(order).buying_note)
		buyer = self.user("Purchase User")
		frappe.db.set_value("Supplier", self.plan.supplier, "custom_responsible_buyer", buyer)
		(name,) = supply_buying.process_request(request.name, confirmed_by=production)
		self.assertEqual(frappe.db.get_value("Purchase Order", name, "owner"), buyer)

	def test_process_loss_consumes_transferred_capacity(self):
		work = frappe._dict(qty=10, docstatus=1, status="In Process", produced_qty=3, process_loss_qty=1,
			material_transferred_for_manufacturing=4)
		self.assertEqual(fulfilment_tasks._batch_step(work), (fulfilment_tasks.TRANSFER, 6))
		work.material_transferred_for_manufacturing = 6
		self.assertEqual(fulfilment_tasks._batch_step(work), (fulfilment_tasks.MAKE, 2))

	def enable_entries(self):
		settings = get_settings(self.company)
		save_settings(self.company, settings["modified"], {production_drafts.SWITCH: 1})

	def auto_batch(self, work, purpose, expected):
		production_drafts.process(work.name)
		self.assertFalse(work.reload().get(production_drafts.ISSUE), work.get(production_drafts.ISSUE))
		(name,) = production_drafts._drafts(work)
		doc = frappe.get_doc("Stock Entry", name)
		self.assertEqual((doc.purpose, doc.fg_completed_qty), (purpose, expected))
		self.assertTrue(doc.get(production_drafts.GENERATED))
		self.assertTrue(doc.get(DRAFT_REVISION))
		self.assertFalse(frappe.db.exists("Stock Ledger Entry", {"voucher_no": name}))
		production_drafts.process(work.name)
		self.assertEqual(production_drafts._drafts(work), [name])
		self.assertEqual(frappe.db.get_value("Stock Entry", name, "modified"), doc.modified)
		return doc

	def test_automatic_partial_batches_by_role(self):
		self.enable_entries()
		self.run_fulfilment(auto=True)

	def test_purchase_production_and_dispatch_by_responsible_role(self):
		self.run_fulfilment(auto=False)

	def run_fulfilment(self, auto):
		frappe.db.set_single_value(access_policy.SETTINGS, "procurement_scope", "Creator")
		frappe.clear_document_cache(access_policy.SETTINGS, access_policy.SETTINGS)
		stock_warehouses = (*self.warehouses.values(), self.wip)
		sales = self.user("Sales User")
		buyer = self.user("Purchase User")
		production = self.user("Manufacturing User", "AKI Production Operator", "AKI Warehouse Scoped User",
			warehouses=stock_warehouses)
		quality_roles = ("Quality Manager", "AKI Quality Operator", "AKI Stock Reader")
		quality_only = self.user(*quality_roles)
		restricted = self.user(*quality_roles)
		frappe.get_doc({
			"doctype": "User Permission", "user": restricted, "allow": "Warehouse",
			"for_value": self.warehouses["Available"], "apply_to_all_doctypes": 0, "applicable_for": "Stock Entry",
		}).insert()
		stock_roles = ("Stock User", "AKI Warehouse Operator", "AKI Warehouse Scoped User")
		warehouse = self.user(*stock_roles, warehouses=stock_warehouses)
		inspector = self.user(*quality_roles, *stock_roles, warehouses=stock_warehouses)
		other_buyer = self.user("Purchase User")
		employee = record("Employee", frappe.generate_hash(length=12), status="Active", user_id=sales)
		agent = record("Sales Person", frappe.generate_hash(length=12), enabled=1, is_group=0, employee=employee.name)
		frappe.db.set_value("Customer", self.plan.fixture.customer.name, "custom_responsible_sales_person", agent.name)
		frappe.db.set_value("Supplier", self.plan.supplier, "custom_responsible_buyer", buyer)
		raw = self.plan.component()
		self.plan.quote(raw.name)
		self.plan.make_bom(self.plan.item, raw.name, 2)
		self.plan.set_mode(self.plan.item, "自制")
		self.plan.set_mode(raw.name, "外购")
		other_company = frappe.db.get_value("Company", {"name": ["!=", self.company]}, "name")
		self.assertIsNotNone(other_company)

		frappe.set_user(sales)
		order = self.plan.fixture.order(3)
		self.task("sales", order, "sales_progress", "waiting")
		cleared = fulfilment_tasks.get_fulfilment_tasks("", "sales", "waiting")
		self.assertEqual((cleared["company"], cleared["tasks"]), ("", []))
		with self.assertRaises(frappe.PermissionError):
			fulfilment_tasks.get_fulfilment_tasks(self.company, "production")
		with self.assertRaises(frappe.PermissionError):
			fulfilment_tasks.get_fulfilment_tasks(other_company, "sales")
		frappe.clear_messages()

		frappe.set_user("Administrator")
		initial = automatic_delivery.process(order.name)
		(work_name,) = initial["work_orders"]
		frappe.db.set_value("Delivery Note", initial["draft"], {
			"posting_time": "00:00:01", "set_posting_time": 1,
		})
		work = frappe.get_doc("Work Order", work_name)
		request = frappe.get_doc("Material Request",
			frappe.db.get_value("Material Request", {"custom_aki_supply_demand": self.plan.demand(order, raw.name).name}))
		frappe.set_user(production)
		self.task("production", work, "review_work_order")
		self.task("production", request, "review_request")
		work.update(dict(source_warehouse=self.plan.wh, wip_warehouse=self.wip, skip_transfer=0))
		work.submit()
		if auto:
			frappe.enqueue.assert_any_call(production_drafts.process, queue="short", work_order=work.name,
				enqueue_after_commit=True)
			production_drafts.process(work.name)
			self.assertFalse(production_drafts._drafts(work))
		request.custom_preferred_supplier = self.plan.supplier
		request.submit()
		self.task("production", work, "await_material", "waiting")

		frappe.set_user("Administrator")
		(name,) = supply_buying.process_request(request.name, confirmed_by=production)
		self.assertEqual(supply_buying.process_request(request.name, confirmed_by=production), [name])
		frappe.set_user(buyer)
		purchase = frappe.get_doc("Purchase Order", name)
		self.assertEqual(purchase.owner, buyer)
		self.task("buying", purchase, "review_purchase_order")
		self.assertEqual(purchase.items[0].stock_qty, 6)
		self.assertEqual(purchase.items[0].rate, 19)
		# A draft left by the older worker can be taken over without generating a second order.
		frappe.db.set_value("Purchase Order", name, "owner", "Administrator")
		frappe.set_user(other_buyer)
		self.assertFalse(supply_buying.can_claim_purchase_draft(request))
		with self.assertRaises(frappe.ValidationError):
			supply_buying.claim_purchase_draft(request.name)
		frappe.clear_messages()
		frappe.set_user(buyer)
		self.assertFalse(purchase.reload().has_permission("read"))
		self.assertEqual(self.task("buying", request, "confirm_purchase")["action"], "claim_purchase")
		info = fulfilment_tasks.get_progress(request.doctype, request.name)
		self.assertTrue(info.claim_purchase)
		self.assertFalse(info.links)
		with self.assertRaises(frappe.PermissionError):
			fulfilment_tasks.get_fulfilment_exceptions(self.company)
		frappe.clear_messages()
		self.assertEqual(supply_buying.claim_purchase_draft(request.name), name)
		purchase.reload()
		self.assertIn({"doctype": purchase.doctype, "name": purchase.name},
			fulfilment_tasks.get_progress(request.doctype, request.name).links)
		self.assertEqual(purchase.owner, buyer)
		self.task("buying", purchase, "review_purchase_order")
		self.assertFalse(purchase.items[0].warehouse)
		purchase.submit()

		for raw_quantity, made, sales_delivered in ((2, 1, 1), (4, 2, 2)):
			frappe.set_user(warehouse)
			receipt = self.next_document(purchase)
			self.assertEqual(receipt.doctype, receiving.RECEIPT)
			self.assertFalse(frappe.db.exists(receiving.NOTICE, {"purchase_order": purchase.name}))
			self.task("warehouse", receipt, "review_receipt")
			line = purchase.reload().items[0]
			self.assertEqual(receipt.items[0].qty, line.qty - line.received_qty)
			receipt.items[0].qty = raw_quantity
			receipt.submit()
			self.assertEqual(get_stock_balance(raw.name, self.plan.wh), 0)
			self.inspect_and_release(receipt, raw_quantity, inspector, inspector)
			self.assertEqual(get_stock_balance(raw.name, self.plan.wh), raw_quantity)

			frappe.set_user("Administrator")
			automatic_delivery.process(order.name)
			frappe.set_user(production)
			if auto:
				transfer = self.auto_batch(work, fulfilment_tasks.TRANSFER, made)
				transfer.submit()
				make = self.auto_batch(work, fulfilment_tasks.MAKE, made).name
			else:
				task = self.task("production", work, "production_batch")
				self.assertEqual(task["max_qty"], made)
				args = (work.name, fulfilment_tasks.TRANSFER, made, task["version"])
				transfer = fulfilment_tasks.prepare_production_entry(*args)
				self.assertEqual(fulfilment_tasks.prepare_production_entry(*args), transfer)
				frappe.get_doc("Stock Entry", transfer).submit()
				task = self.task("production", work, "production_batch")
				make = fulfilment_tasks.prepare_production_entry(work.name, fulfilment_tasks.MAKE, made, task["version"])
			manufacture = frappe.get_doc("Stock Entry", make).submit()
			self.assertEqual(get_stock_balance(self.plan.item, self.plan.wh), 0)
			if made == 1:
				# The existing production process can submit into quarantine with this opt-in disabled.
				receiving.process(manufacture.doctype, manufacture.name)
				self.assertFalse(frappe.db.exists("Quality Inspection", {"reference_name": make}))
				frappe.set_user(inspector)
				self.assertEqual(self.task("quality", manufacture, "await_inspection_draft", "waiting")["action"], "open")
				frappe.set_user("Administrator")
				self.enable_production()
			self.inspect_and_release(manufacture, 1, quality_only if made == 1 else inspector, inspector,
				restricted=restricted, check_revocation=made == 1)

			frappe.set_user("Administrator")
			result = automatic_delivery.process(order.name)
			self.assertEqual(order.reload().items[0].delivered_qty, sales_delivered, result["issues"])
			delivery = frappe.get_doc("Delivery Note", result["delivery_note"])
			frappe.set_user(warehouse)
			self.task("warehouse", delivery, "dispatch")
			before_confirming = get_stock_balance(self.plan.item, self.plan.wh)
			automatic_delivery.confirm_dispatch(delivery.name)
			automatic_delivery.confirm_dispatch(delivery.name)
			self.assertEqual(get_stock_balance(self.plan.item, self.plan.wh), before_confirming)

		self.assertEqual(get_stock_balance(self.plan.item, self.warehouses["Rejected"]), 1)
		frappe.set_user(sales)
		item = self.task("sales", order, "sales_progress", "waiting")["items"][0]
		self.assertEqual((item["delivered_qty"], item["dispatched_qty"]), (2, 2))

	def test_cancelled_production_receipt_is_no_longer_an_inspection_task(self):
		self.enable_production()
		raw = self.plan.component()
		self.plan.make_bom(self.plan.item, raw.name, 2)
		self.plan.set_mode(self.plan.item, "自制")
		self.plan.stock(raw.name, 2)
		_, work = self.plan.submit_sales_work(1, self.wip)
		task = self.task("production", work, "production_batch")
		transfer = fulfilment_tasks.prepare_production_entry(work.name, fulfilment_tasks.TRANSFER, 1, task["version"])
		frappe.get_doc("Stock Entry", transfer).submit()
		task = self.task("production", work, "production_batch")
		make = fulfilment_tasks.prepare_production_entry(work.name, fulfilment_tasks.MAKE, 1, task["version"])
		receipt = frappe.get_doc("Stock Entry", make).submit()
		frappe.enqueue.assert_any_call(receiving.process, doctype="Stock Entry", name=make, queue="short", enqueue_after_commit=True)
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
			inspection = self.next_document(receipt)
		company_queries = [call.args[0] for call in sql.call_args_list
			if str(call.args[0]).startswith("SELECT name FROM tabCompany WHERE name=%s ")]
		self.assertTrue(company_queries)
		self.assertTrue(company_queries[0].endswith("FOR UPDATE"), company_queries)
		self.task("quality", inspection, "inspect")
		receipt.cancel()
		receiving.process(receipt.doctype, receipt.name)
		self.assertIsNone(receiving.get_next_step(receipt.doctype, receipt.name))
		self.assertFalse(fulfilment_tasks.get_fulfilment_tasks(self.company, "quality", query=inspection.name)["tasks"])
		self.assertEqual(inspection.reload().docstatus, 0)

	def production_fixture(self, stock=6):
		raw = self.plan.component()
		self.plan.make_bom(self.plan.item, raw.name, 2)
		self.plan.set_mode(self.plan.item, "自制")
		self.plan.set_mode(raw.name, "外购")
		self.plan.stock(raw.name, stock)
		return self.plan.submit_sales_work(3, self.wip)

	def test_personal_alert_ignores_quarantine_and_duplicate_events(self):
		from client_akivision.utils import material_watch as watch

		self.enable_entries()
		_, work = self.production_fixture(stock=1)
		choice, = watch.get_options(work.name)
		code, wh = choice["item_code"], choice["warehouse"]
		with self.assertRaises(frappe.ValidationError):
			watch.set_watch(work.name, code, wh, 1)
		frappe.clear_messages()
		watch.set_watch(work.name, code, wh, 2)
		watch.set_watch(work.name, code, wh, 3)
		self.assertEqual(frappe.db.count(watch.WATCH, {"work_order": work.name}), 1)
		self.assertEqual(watch.get_options(work.name)[0]["qty"], 3)
		restricted = self.user("Sales User")
		frappe.set_user(restricted)
		with self.assertRaises(frappe.PermissionError):
			watch.get_options(work.name)
		frappe.clear_messages()
		frappe.set_user("Administrator")
		receipt = self.plan.fixture.receive(2, item_code=code, posting_time="00:00:03")
		watch.check_arrivals(self.company, [code])
		self.assertEqual(watch.get_options(work.name)[0]["qty"], 3)
		qi = self.plan.fixture.inspect(receipt, 2, 2)
		self.plan.fixture.release(qi, 2, posting_time="00:00:04")
		for _ in range(2):
			watch.check_arrivals(self.company, [code])
		self.assertIsNone(watch.get_options(work.name)[0]["qty"])
		self.assertEqual(frappe.db.count("Notification Log", {"document_name": work.name,
			"for_user": "Administrator", "type": "Alert"}), 1)
		watch.set_watch(work.name, code, wh, 4)
		watch.set_watch(work.name, code, wh, 0)
		self.assertIsNone(watch.get_options(work.name)[0]["qty"])

	def test_arrival_alert_is_personal_and_can_be_cancelled(self):
		from client_akivision.utils import material_watch as watch

		self.enable_entries()
		_, work = self.production_fixture(stock=1)
		operator = self.user("Manufacturing User", "AKI Production Operator", "AKI Warehouse Scoped User",
			warehouses=(*self.warehouses.values(), self.wip))
		frappe.set_user(operator)
		with self.assertRaises(frappe.PermissionError):
			watch.get_options(work.name)
		frappe.clear_messages()
		frappe.set_user("Administrator")
		frappe.get_doc({"doctype": "ToDo", "allocated_to": operator, "description": "QA work",
			"reference_type": "Work Order", "reference_name": work.name}).insert()
		frappe.set_user(operator)
		choice, = watch.get_options(work.name)
		args = (work.name, choice["item_code"], choice["warehouse"])
		watch.set_watch(*args, 2)
		frappe.set_user("Administrator")
		self.assertIsNone(watch.get_options(work.name)[0]["qty"])
		watch.set_watch(*args, 2)
		watch.set_watch(*args, 0)
		self.plan.stock(args[1], 2)
		watch.check_arrivals(self.company, [args[1]])
		self.assertEqual(frappe.db.get_value(watch.WATCH, {"user": operator, "work_order": work.name},
			"status"), "Notified")
		self.assertEqual(frappe.db.get_value(watch.WATCH, {"user": "Administrator", "work_order": work.name},
			"status"), "Closed")
		self.assertEqual(frappe.db.count("Notification Log", {"document_name": work.name, "for_user": operator,
			"type": "Alert"}), 1)

	def test_work_order_delete_removes_only_its_own_material_watches(self):
		from client_akivision.utils import material_watch as watch

		prefix = "WATCH-" + frappe.generate_hash(length=10)
		for suffix in ("-target", "-other"):
			work = record("Work Order", prefix + suffix, company=self.company, status="Cancelled", docstatus=2)
			for status in ("Waiting", "Closed", "Notified"):
				record(watch.WATCH, work.name + status, work_order=work.name, company=self.company,
					item_code=self.plan.item, warehouse=self.warehouses["Available"], qty=1,
					user="Administrator", status=status)
		target = prefix + "-target"
		# A real business link still blocks deletion. Rolling back must also restore the alerts.
		frappe.db.savepoint("linked_work_order")
		record("Stock Entry", prefix + "-stock", work_order=target, company=self.company)
		with self.assertRaises(frappe.LinkExistsError):
			frappe.delete_doc("Work Order", target)
		frappe.db.rollback(save_point="linked_work_order")
		frappe.clear_messages()
		self.assertEqual(frappe.db.count(watch.WATCH, {"work_order": target}), 3)
		frappe.delete_doc("Work Order", target)
		self.assertFalse(frappe.db.exists("Work Order", target))
		self.assertFalse(frappe.db.exists(watch.WATCH, {"work_order": target}))
		self.assertEqual(frappe.db.count(watch.WATCH, {"work_order": prefix + "-other"}), 3)

	def test_batch_retry_cannot_open_supplement_or_return(self):
		_, work = self.production_fixture()
		for flag in ("is_additional_transfer_entry", "is_return"):
			draft = frappe.new_doc("Stock Entry")
			draft.update(dict(company=self.company, work_order=work.name, purpose=production_drafts.TRANSFER))
			draft.set(flag, 1)
			draft.name = frappe.generate_hash(length=12)
			draft.db_insert()
		self.assertFalse(production_drafts._drafts(work))
		args = (work.name, production_drafts.TRANSFER, 1, str(work.modified))
		first = fulfilment_tasks.prepare_production_entry(*args)
		self.assertEqual(fulfilment_tasks.prepare_production_entry(*args), first)
		self.assertEqual(production_drafts._drafts(work), [first])

	def test_replan_reuses_draft_but_preserves_operator_edits(self):
		from client_akivision.utils import work_order_plan_quantity

		self.enable_entries()
		order, work = self.production_fixture(stock=12)
		first = self.auto_batch(work, fulfilment_tasks.TRANSFER, 3)
		work_order_plan_quantity.adjust(work.name, 5, str(work.modified))
		second = self.auto_batch(work, fulfilment_tasks.TRANSFER, 5)
		self.assertEqual(second.name, first.name)
		self.assertEqual(second.items[0].qty, 10)
		self.assertNotEqual(first.get(DRAFT_REVISION), second.get(DRAFT_REVISION))
		second.remarks = "QA operator"
		second.set(production_drafts.GENERATED, 0)
		second.save()
		self.assertTrue(second.get(production_drafts.EDITED))
		production_drafts.process(work.name)
		self.assertEqual(second.reload().remarks, "QA operator")
		self.assertTrue(work.reload().get(production_drafts.ISSUE))
		self.assertIn(work.name, [t["name"] for t in fulfilment_tasks.get_fulfilment_exceptions(
			self.company, "production", work.name)["tasks"]])
		with self.assertRaises(frappe.ValidationError):
			work_order_plan_quantity.adjust(work.name, 6, str(work.modified))
		frappe.clear_messages()
		from client_akivision.utils.auto_draft_read import get_unread_auto_draft_names

		self.assertIn(second.name, get_unread_auto_draft_names("Stock Entry", [second.name]))
		frappe.db.set_value("Sales Order", order.name, "custom_aki_fulfilment_paused", 1)
		self.assertNotIn(second.name, get_unread_auto_draft_names("Stock Entry", [second.name]))
		self.assertFalse(fulfilment_tasks.get_list_steps("Stock Entry", "actionable", self.company, second.name)["tasks"])
		with self.assertRaises(frappe.ValidationError):
			second.submit()

	def test_manual_draft_prevents_automatic_duplicate(self):
		_, work = self.production_fixture()
		name = fulfilment_tasks.prepare_production_entry(work.name, fulfilment_tasks.TRANSFER, 1, str(work.modified))
		self.enable_entries()
		production_drafts.process(work.name)
		self.assertEqual(production_drafts._drafts(work), [name])
		self.assertEqual(frappe.db.get_value("Stock Entry", name, "fg_completed_qty"), 1)
		self.assertTrue(work.reload().get(production_drafts.ISSUE))
		self.assertTrue(fulfilment_tasks.get_list_steps("Stock Entry", "actionable", self.company, name,
			purpose=fulfilment_tasks.TRANSFER)["tasks"])
		self.assertFalse(fulfilment_tasks.get_list_steps("Stock Entry", "actionable", self.company, name,
			purpose=fulfilment_tasks.MAKE)["tasks"])
		self.assertIn({"doctype": "Stock Entry", "name": name},
			fulfilment_tasks.get_progress("Work Order", work.name).links)

	def test_paused_and_short_orders_do_not_issue(self):
		self.enable_entries()
		order, work = self.production_fixture(stock=1)
		production_drafts.process(work.name)
		self.assertFalse(production_drafts._drafts(work))
		frappe.db.set_value("Sales Order", order.name, "custom_aki_fulfilment_paused", 1)
		self.plan.stock(work.required_items[0].item_code, 5)
		production_drafts.process(work.name)
		self.assertFalse(production_drafts._drafts(work))

	def test_resolved_note_only_closes_after_full_coverage(self):
		from client_akivision.utils import supply_planning

		self.plan.quote()
		order, request = self.plan.purchase_request(3)
		request.submit()
		demand = self.plan.demand(order)
		supply_buying.record_buying_note(demand, "QA unresolved price")
		supply_planning.clear_resolved_note(demand)
		self.assertTrue(demand.buying_note)
		self.assertTrue(fulfilment_tasks.get_list_steps("Material Request", "blocked",
			self.company, request.name)["tasks"])
		supply_buying.process_request(request.name)
		supply_buying.record_buying_note(demand.reload(), "QA stale note")
		automatic_delivery.process(order.name)
		self.assertFalse(demand.reload().buying_note)
		self.assertFalse(frappe.db.exists("ToDo", {"custom_aki_supply_demand": demand.name, "status": "Open"}))

	def test_reservation_discrepancy_retries_once_without_duplicate_supply(self):
		from unittest.mock import patch

		self.plan.stock(self.plan.item, 2)
		order = self.plan.fixture.order(2)
		path = "erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry.get_available_qty_to_reserve"
		with patch(path, return_value=0):
			result = automatic_delivery.process(order.name)
			self.assertTrue(result["queued"])
			frappe.enqueue.assert_any_call(automatic_delivery.process, sales_order=order.name, balance_retry=True,
				enqueue_after_commit=True, queue="short")
			self.assertFalse(result["work_orders"])
			self.assertFalse(order.reload().custom_aki_fulfilment_paused)
		retry = automatic_delivery.process(order.name, balance_retry=True)
		self.assertEqual(retry["delivery_note"], result["draft"])
		self.assertEqual(order.reload().items[0].delivered_qty, 2)

	def test_partial_confirmation_and_return_to_transfer(self):
		self.enable_entries()
		_, work = self.production_fixture()
		issue = self.auto_batch(work, fulfilment_tasks.TRANSFER, 3)
		issue.fg_completed_qty = 1
		with self.assertRaisesRegex(frappe.ValidationError, "component quantities"):
			issue.submit()
		frappe.clear_messages()
		issue.reload()
		issue.fg_completed_qty = 1
		issue.items[0].qty = 2
		issue.submit()
		fulfilment_tasks.onload(issue)
		self.assertTrue(issue.get_onload().aki_batch_progress)
		self.auto_batch(work, fulfilment_tasks.MAKE, 1).submit()
		next_issue = self.auto_batch(work, fulfilment_tasks.TRANSFER, 2)
		self.assertEqual(next_issue.items[0].qty, 4)

	def test_partial_sales_delivery_reduces_existing_draft_and_blocks_stale_issue(self):
		self.enable_entries()
		order, work = self.production_fixture()
		old = self.auto_batch(work, production_drafts.TRANSFER, 3)
		self.plan.stock(work.production_item, 2)
		automatic_delivery.process(order.name)
		self.assertEqual(order.reload().items[0].delivered_qty, 2)
		with self.assertRaisesRegex(frappe.ValidationError, "production batch has changed"):
			old.submit()
		frappe.clear_messages()
		issue = self.auto_batch(work, production_drafts.TRANSFER, 1)
		self.assertEqual((issue.name, issue.items[0].qty), (old.name, 2))
		issue.submit()
		self.auto_batch(work, production_drafts.MAKE, 1).submit()
		production_drafts.process(work.name)
		self.assertFalse(production_drafts._drafts(work))

	def test_sales_reduction_keeps_explicit_stock_build_only_once(self):
		from client_akivision.utils import supply_setup, work_order_plan_quantity

		self.enable_entries()
		order, work = self.production_fixture(stock=12)
		work_order_plan_quantity.adjust(work.name, 5, str(work.modified))
		self.plan.stock(work.production_item, 2)
		automatic_delivery.process(order.name)
		self.assertEqual(order.reload().items[0].delivered_qty, 2)
		self.auto_batch(work, production_drafts.TRANSFER, 3).submit()
		receipt = self.auto_batch(work, production_drafts.MAKE, 3)
		receipt.submit()
		self.assertEqual(supply_setup.remaining_stock_build(work.reload()), 0)
		automatic_delivery.process(order.name)
		production_drafts.process(work.name)
		self.assertFalse(production_drafts._drafts(work))
		self.assertEqual(work.reload().get(supply_setup.STOCK_BUILD_QTY), 2)
		receipt.cancel()
		self.assertEqual(supply_setup.remaining_stock_build(work.reload()), 2)
		self.auto_batch(work, production_drafts.MAKE, 3)

	def test_partial_manufacture_cannot_consume_the_full_batch(self):
		self.enable_entries()
		_, work = self.production_fixture()
		self.auto_batch(work, production_drafts.TRANSFER, 3).submit()
		receipt = self.auto_batch(work, production_drafts.MAKE, 3)
		receipt.fg_completed_qty = 1
		next(r for r in receipt.items if r.is_finished_item).qty = 1
		with self.assertRaisesRegex(frappe.ValidationError, "component quantities"):
			receipt.submit()
		frappe.clear_messages()
		self.assertFalse(frappe.db.exists("Stock Ledger Entry", {"voucher_no": receipt.name}))
		receipt.reload()
		receipt.fg_completed_qty = 1
		receipt.get_items()
		receipt.submit()
		self.assertEqual(work.reload().required_items[0].consumed_qty, 2)
		self.auto_batch(work, production_drafts.MAKE, 2).submit()
		self.assertEqual(work.reload().produced_qty, 3)

	def test_transfer_requires_the_actual_wip_warehouse(self):
		self.enable_entries()
		_, work = self.production_fixture()
		issue = self.auto_batch(work, production_drafts.TRANSFER, 3)
		for target in (self.warehouses["Quarantine"], self.warehouses["Rejected"], self.plan.wh):
			issue.items[0].t_warehouse = target
			with self.assertRaisesRegex(frappe.ValidationError, "WIP warehouse"):
				issue.submit()
			frappe.clear_messages()
			issue.reload()
		self.assertEqual(work.reload().material_transferred_for_manufacturing, 0)
		issue.submit()
		self.assertEqual(work.reload().material_transferred_for_manufacturing, 3)

	def test_skip_transfer_uses_wip_stock_when_selected(self):
		self.enable_entries()
		raw = self.plan.component()
		self.plan.make_bom(self.plan.item, raw.name, 2)
		self.plan.set_mode(self.plan.item, "自制")
		self.plan.set_mode(raw.name, "外购")
		self.plan.stock(raw.name, 6)
		order = self.plan.fixture.order(3)
		work = frappe.get_doc("Work Order", automatic_delivery.process(order.name)["work_orders"][0])
		work.update(dict(wip_warehouse=self.wip, skip_transfer=1, from_wip_warehouse=1))
		work.submit()
		production_drafts.process(work.name)
		self.assertFalse(production_drafts._drafts(work))
		progress = fulfilment_tasks.get_progress("Work Order", work.name)
		self.assertFalse(progress.retry_production)
		self.assertTrue(progress.steps)
		self.assertFalse(progress.get("details_deferred"))
		waiting = fulfilment_tasks.get_progress("Work Order", work.name, waiting=True)
		self.assertTrue(waiting.details_deferred)
		self.assertFalse(waiting.steps)
		move = frappe.new_doc("Stock Entry")
		move.update(dict(company=self.company, stock_entry_type="Material Transfer", purpose="Material Transfer"))
		move.append("items", dict(item_code=raw.name, qty=2, s_warehouse=self.plan.wh, t_warehouse=self.wip))
		move.insert().submit()
		automatic_delivery.process(order.name)
		self.assertEqual(self.plan.demand(order, raw.name).warehouse, self.wip)
		receipt = self.auto_batch(work, production_drafts.MAKE, 1)
		self.assertEqual(next(r.s_warehouse for r in receipt.items if r.s_warehouse), self.wip)
		receipt.submit()

	def test_manual_return_reverses_only_an_issued_batch(self):
		from erpnext.manufacturing.doctype.work_order.work_order import make_stock_return_entry

		self.enable_entries()
		_, work = self.production_fixture()
		issue = self.auto_batch(work, production_drafts.TRANSFER, 3)
		for flag in ("is_return", "is_additional_transfer_entry"):
			issue.set(flag, 1)
			with self.assertRaisesRegex(frappe.ValidationError, "cannot be changed"):
				issue.submit()
			frappe.clear_messages()
			issue.reload()
		issue.submit()
		returned = make_stock_return_entry(work.name)
		returned.insert()
		self.assertEqual(returned.items[0].s_warehouse, self.wip)
		returned.submit()
		self.assertEqual(get_stock_balance(work.required_items[0].item_code, self.wip), 0)

	def test_additional_transfer_is_not_a_new_production_batch(self):
		from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry

		self.enable_entries()
		frappe.db.set_single_value("Manufacturing Settings", "transfer_extra_materials_percentage", 40)
		_, work = self.production_fixture(stock=8)
		self.auto_batch(work, production_drafts.TRANSFER, 3).submit()
		extra = frappe.get_doc(make_stock_entry(work.name, production_drafts.TRANSFER, 1,
			is_additional_transfer_entry=True))
		extra.insert().submit()
		self.assertEqual(work.reload().additional_transferred_qty, 1)
		self.assertEqual(production_drafts.batch_step(work), (production_drafts.MAKE, 3))

	def test_integral_components_use_largest_compatible_batch(self):
		self.enable_entries()
		raw = self.plan.component()
		self.plan.make_bom(self.plan.item, raw.name, 3, output_qty=2)
		self.plan.set_mode(self.plan.item, "自制")
		self.plan.set_mode(raw.name, "外购")
		self.plan.stock(raw.name, 5)
		_, work = self.plan.submit_sales_work(4, self.wip)
		issue = self.auto_batch(work, production_drafts.TRANSFER, 2)
		self.assertEqual(issue.items[0].qty, 3)
		issue.submit()
		self.auto_batch(work, production_drafts.MAKE, 2).submit()
		production_drafts.process(work.name)
		self.assertFalse(production_drafts._drafts(work))

	def child_production_fixture(self):
		self.enable_entries()
		raw, semi = self.plan.component(), self.plan.component()
		self.plan.make_bom(semi.name, raw.name, 3)
		self.plan.make_bom(self.plan.item, semi.name, 2)
		self.plan.set_mode(self.plan.item, "自制")
		self.plan.set_mode(semi.name, "自制")
		self.plan.set_mode(raw.name, "外购")
		self.plan.stock(raw.name, 12)
		order = self.plan.fixture.order(2)
		parent, child = automatic_delivery.process(order.name)["work_orders"]
		return order, parent, child

	def test_child_work_appears_in_pending_and_exception_views(self):
		_, parent, child = self.child_production_fixture()
		tasks = fulfilment_tasks.get_list_steps("Work Order", "actionable", self.company)["tasks"]
		self.assertEqual({parent, child}, {t["name"] for t in tasks})
		work = frappe.get_doc("Work Order", child)
		work.wip_warehouse = self.wip
		work.submit()
		issue = self.auto_batch(work, production_drafts.TRANSFER, 4)
		issue.remarks = "QA"
		issue.save()
		production_drafts.process(child)
		tasks = fulfilment_tasks.get_fulfilment_exceptions(self.company, "production", child)["tasks"]
		self.assertEqual([t["name"] for t in tasks], [child])

	def test_child_issue_waits_for_replan_after_sales_reduction(self):
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		order, _, child = self.child_production_fixture()
		work = frappe.get_doc("Work Order", child)
		work.wip_warehouse = self.wip
		work.submit()
		issue = self.auto_batch(work, production_drafts.TRANSFER, 4)
		row = order.items[0].as_dict()
		row.update(docname=row.name, qty=1)
		update_child_qty_rate("Sales Order", frappe.as_json([row]), order.name)
		self.assertEqual(production_drafts.preview(work), (None, 0))
		with self.assertRaisesRegex(frappe.ValidationError, "Recalculate supply"):
			issue.submit()
		frappe.clear_messages()
		automatic_delivery.process(order.name)
		reduced = self.auto_batch(work, production_drafts.TRANSFER, 2)
		self.assertEqual(reduced.name, issue.name)
		reduced.submit()

	def test_incomplete_kit_and_paused_source_do_not_offer_retry(self):
		self.enable_entries()
		order, work = self.production_fixture(stock=1)
		automatic_delivery.process(order.name)
		self.task("production", work, "await_material", "waiting")
		for paused in (False, True):
			if paused:
				frappe.db.set_value("Sales Order", order.name, "custom_aki_fulfilment_paused", 1)
				self.assertFalse(fulfilment_tasks.get_list_steps("Work Order", "waiting", self.company, work.name)["tasks"])
			self.assertFalse(fulfilment_tasks.get_list_steps("Work Order", "actionable", self.company, work.name)["tasks"])
			self.assertFalse(fulfilment_tasks.get_progress("Work Order", work.name).retry_production)
			with self.assertRaises(frappe.ValidationError):
				production_drafts.retry(work.name)
			frappe.clear_messages()

	def test_reservation_retry_respects_earlier_order_priority(self):
		from unittest.mock import patch

		self.plan.stock(self.plan.item, 2)
		first, later = self.plan.fixture.order(2), self.plan.fixture.order(2)
		path = "erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry.get_available_qty_to_reserve"
		with patch(path, return_value=0) as reserve:
			self.assertTrue(automatic_delivery.process(later.name)["queued"])
			reserve.assert_called_once()
		frappe.enqueue.assert_any_call(automatic_delivery.process, sales_order=later.name,
			balance_retry=True, enqueue_after_commit=True, queue="short")
		self.assertFalse(first.reload().custom_aki_fulfilment_paused)
		self.assertFalse(later.reload().items[0].delivered_qty)
		automatic_delivery.process(later.name, balance_retry=True)
		self.assertEqual(first.reload().items[0].delivered_qty, 2)
		self.assertFalse(later.reload().items[0].delivered_qty)

	def test_persistent_discrepancy_blocks_the_priority_pass_after_one_retry(self):
		from unittest.mock import patch

		self.plan.stock(self.plan.item, 2)
		first, later = self.plan.fixture.order(2), self.plan.fixture.order(2)
		path = "erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry.get_available_qty_to_reserve"
		with patch(path, return_value=0) as reserve:
			self.assertTrue(automatic_delivery.process(later.name)["queued"])
			result = automatic_delivery.process(later.name, balance_retry=True)
			self.assertEqual(reserve.call_count, 2)
		self.assertTrue(result["issues"])
		self.assertFalse(result.get("queued"))
		self.assertTrue(first.reload().custom_aki_fulfilment_paused)
		self.assertFalse(later.reload().items[0].delivered_qty)

	def test_sidebar_roles_and_idempotent_links(self):
		menus = {key: {"items": [{"link_to": fulfilment_tasks.PAGE}]} for key in (
			"selling", "buying", "stock", "manufacturing", "quality",
		)}
		boot = {"page_info": {fulfilment_tasks.PAGE: {}}, "workspace_sidebar_item": menus}
		menus["deeplinkerp settings"] = {"items": [], "label": "AKI Setting"}
		for _i in range(2):
			fulfilment_tasks.configure_sidebar(boot)
		for key, sidebar in menus.items():
			self.assertEqual(sum(i["link_to"] == fulfilment_tasks.PAGE for i in sidebar["items"]),
				int(key == "deeplinkerp settings"))
		self.assertEqual({frappe.parse_json(i["route_options"])["purpose"] for i in menus["manufacturing"]["items"]},
			set(fulfilment_tasks.PRODUCTION_PURPOSES))
		frappe.set_user(self.user("Sales User"))
		menus["deeplinkerp settings"]["items"] = []
		fulfilment_tasks.configure_sidebar(boot)
		self.assertFalse(menus["deeplinkerp settings"]["items"])
		self.assertNotIn("Quality Inspection", boot["aki_fulfilment_views"])
