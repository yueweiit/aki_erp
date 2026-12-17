"""Exercise the Desk handoffs with scoped users and native stock documents."""

import unittest

import frappe
from erpnext.stock.utils import get_stock_balance
from frappe.utils import today

from client_akivision.utils import access_policy, automatic_delivery, fulfilment_tasks, supply_buying
from client_akivision.utils import purchase_receiving_automation as receiving
from client_akivision.utils import test_sales_supply_plan as supply_tests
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
		inspection.inspected_by = inspector
		inspection.custom_accepted_qty = accepted
		inspection.custom_rejected_qty = inspection.custom_inspection_qty - accepted
		if inspection.custom_rejected_qty:
			inspection.custom_rejection_reason = "QA dimensional test"
		inspection.submit()
		frappe.set_user(warehouse)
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

	def test_purchase_production_and_dispatch_by_responsible_role(self):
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
		self.assertEqual(supply_buying.claim_purchase_draft(request.name), name)
		purchase.reload()
		self.assertEqual(purchase.owner, buyer)
		self.task("buying", purchase, "review_purchase_order")
		purchase.submit()

		for raw_quantity, made, sales_delivered in ((2, 1, 1), (4, 2, 2)):
			frappe.set_user(buyer)
			notice = self.next_document(purchase)
			self.task("buying", notice, "confirm_arrival")
			notice.posting_date = today()
			notice.items[0].received_qty = raw_quantity
			notice.submit()

			frappe.set_user(warehouse)
			receipt = self.next_document(notice)
			self.task("warehouse", receipt, "review_receipt")
			receipt.submit()
			self.assertEqual(get_stock_balance(raw.name, self.plan.wh), 0)
			self.inspect_and_release(receipt, raw_quantity, inspector, inspector)
			self.assertEqual(get_stock_balance(raw.name, self.plan.wh), raw_quantity)

			frappe.set_user("Administrator")
			automatic_delivery.process(order.name)
			frappe.set_user(production)
			task = self.task("production", work, "production_batch")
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
		inspection = self.next_document(receipt)
		self.task("quality", inspection, "inspect")
		receipt.cancel()
		receiving.process(receipt.doctype, receipt.name)
		self.assertIsNone(receiving.get_next_step(receipt.doctype, receipt.name))
		self.assertFalse(fulfilment_tasks.get_fulfilment_tasks(self.company, "quality", query=inspection.name)["tasks"])
		self.assertEqual(inspection.reload().docstatus, 0)
