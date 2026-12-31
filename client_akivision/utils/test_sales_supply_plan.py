"""Native AKI supply planning regression. Run in an isolated, migrated Bench test site."""

import unittest
from unittest.mock import patch

import frappe
from frappe.utils import add_days, flt, getdate, today

from client_akivision.utils import (
	auto_draft_read,
	fulfilment_tasks,
	supply_buying,
	supply_events,
	supply_routing,
	supply_setup,
	supply_stock,
	supply_view,
)
from client_akivision.utils import automatic_delivery as auto
from client_akivision.utils import test_rollout_workflow as rollout
from client_akivision.utils.auto_draft_rules import DRAFT_REVISION


class TestSupplyDecision(unittest.TestCase):
	def test_unconfigured_item_requires_an_unambiguous_source(self):
		for group, buy, bom, route, basis in (
			("辅材", 1, None, "Purchase", "BuyMaterial"),
			("电子", 1, None, None, "Confirm"),
			("成品", 1, None, None, "Finished"),
			("镜片", 1, "BOM", "Manufacture", "PreferManufacture"),
			("镜片", 0, "BOM", "Manufacture", "MakeOnly"),
			("五金", 0, None, None, "Blocked"),
		):
			with self.subTest(group=group, buy=buy, bom=bom):
				item = frappe._dict(item_group=group, is_purchase_item=buy)
				source = supply_routing.Sources(item, bom=bom)
				actual, reason, error = supply_routing.decide(source, None, infer=True)
				self.assertEqual((actual, reason, bool(error)), (route, basis, basis == "Blocked"))

	def test_only_cancelled_quantities_are_removed_from_mixed_supply(self):
		demand = frappe._dict(
			status="Covered", required_qty=18, stock_qty=4, incoming_qty=6, held_qty=3, arranged_qty=5
		)
		refs = [
			supply_stock.reference("Incoming", "Purchase Order", "PO-1", qty=4, held=2),
			supply_stock.reference("Incoming", "Purchase Order", "PO-2", qty=2, held=1),
			supply_stock.reference("Request", "Material Request", "MR-1", qty=3),
			supply_stock.reference("Production", "Work Order", "WO-1", qty=2),
		]
		for ref in refs:
			ref.parent = "D"
		states = {"PO-1": 2, "PO-2": 1, "MR-1": 0, "WO-1": 2}

		def statuses(doctype, filters, **kwargs):
			return [(name, states[name]) for name in filters["name"][1]]

		with patch.object(frappe, "get_all", side_effect=statuses):
			active, _ = supply_view._active_allocations({"D": demand}, refs)
		self.assertEqual([ref.reference_name for ref in active], ["PO-2", "MR-1"])
		self.assertEqual(
			(demand.status, demand.incoming_qty, demand.held_qty, demand.arranged_qty, demand.shortage_qty),
			("Open", 2, 1, 3, 8),
		)


class TestSalesSupplyPlan(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		rollout.TestNativeRollout.setUpClass()
		cls.fixture = rollout.TestNativeRollout()
		cls.company = cls.fixture.company
		cls.wh = cls.fixture.warehouses["Available"]
		cls.company.update(dict(custom_enable_layered_manufacturing=1, custom_aki_plan_supply=1))
		cls.company.save()

	@classmethod
	def tearDownClass(cls):
		rollout.TestNativeRollout.tearDownClass()

	def setUp(self):
		self.fixture.setUp()
		self.item = self.fixture.item.name
		self.supplier = self.fixture.supplier().name

	def tearDown(self):
		self.fixture.tearDown()

	def set_mode(self, item, mode):
		frappe.db.set_value("Item", item, "custom_supply_mode", mode)
		frappe.clear_document_cache("Item", item)

	def stock(self, item, qty):
		original = self.fixture.item
		try:
			self.fixture.item = frappe.get_doc("Item", item)
			receipt = self.fixture.receive(qty, posting_time="00:00:01")
			self.fixture.release(self.fixture.inspect(receipt, qty, qty), qty, posting_time="00:00:02")
		finally:
			self.fixture.item = original

	def purchase(self, item, qty, when=None, batches=(), warehouse=None):
		date = when or add_days(today(), 2)
		po = frappe.get_doc(
			dict(
				doctype="Purchase Order",
				company=self.company.name,
				supplier=self.supplier,
				transaction_date=today(),
				schedule_date=date,
				items=[dict(item_code=item, qty=qty, rate=12, warehouse=self.wh if warehouse is None else warehouse, schedule_date=date)],
			)
		)
		po.insert()
		for sequence, (days, amount) in enumerate(batches, 1):
			po.append(
				"custom_delivery_plans",
				dict(
					purchase_order_item=po.items[0].name,
					sequence=sequence,
					planned_date=add_days(today(), days),
					planned_qty=amount,
				),
			)
		po.submit()
		return po

	def demand(self, order, code=None):
		return frappe.get_doc("AKI Supply Demand", dict(sales_order=order.name, item_code=code or self.item))

	def test_warehouse_confirmation_starts_managed_supply_only_for_the_shortage(self):
		from client_akivision.utils.sales_warehouse import confirm_delivery_warehouse

		self.set_mode(self.item, "外购")
		self.stock(self.item, 2)
		order = self.fixture.order_without_warehouse(5)
		waiting = auto.process(order.name)
		self.assertFalse(waiting["delivery_note"])
		self.assertFalse(frappe.db.exists("AKI Supply Demand", {"sales_order": order.name}))
		draft = frappe.get_doc("Delivery Note", waiting["draft"])
		draft.set_warehouse = self.wh
		draft.save()
		confirm_delivery_warehouse(draft.name, str(draft.modified))
		result = auto.process(order.name)
		self.assertTrue(result["delivery_note"], result)
		self.assertEqual(order.reload().items[0].delivered_qty, 2)
		demand = self.demand(order)
		self.assertEqual((demand.warehouse, demand.required_qty), (self.wh, 3))
		self.assertEqual(frappe.db.get_value(
			"Material Request Item", {"parent": demand.supplies[0].reference_name}, "qty"
		), 3)

	def test_unassigned_sales_submit_keeps_the_company_lock_for_stock_and_credit(self):
		from client_akivision.utils import sales_warehouse, submit_retry

		for warehouse, limit in ((False, 0), (True, 0), (False, 100000)):
			with self.subTest(warehouse=warehouse, limit=limit):
				frappe.db.set_value("Company", self.company.name, "credit_limit", limit)
				frappe.clear_document_cache("Company", self.company.name)
				make_order = self.fixture.order if warehouse else self.fixture.order_without_warehouse
				order = make_order(1, submit=False)
				operation = submit_retry._allow_unassigned_submit_once(order.submit, order.name)

				with patch.object(supply_stock, "lock_company", wraps=supply_stock.lock_company) as lock:
					operation()
				self.assertEqual(lock.called, bool(warehouse or limit))
				self.assertEqual(order.docstatus, 1)
				if not warehouse:
					self.assertTrue(order.get(sales_warehouse.PENDING))
					self.assertFalse(frappe.db.exists("Stock Reservation Entry", {"voucher_no": order.name}))

	def test_unassigned_sales_submit_rechecks_company_credit_after_eligibility(self):
		from client_akivision.utils import sales_warehouse, submit_retry

		frappe.db.set_value("Company", self.company.name, "credit_limit", 0)
		frappe.clear_document_cache("Company", self.company.name)
		order = self.fixture.order_without_warehouse(1, submit=False)
		can_submit = sales_warehouse.can_submit_unassigned

		def change_limit_after_check(doc):
			self.assertTrue(can_submit(doc))
			frappe.db.set_value("Company", self.company.name, "credit_limit", 1)
			return True

		operation = submit_retry._allow_unassigned_submit_once(order.submit, order.name)
		with patch.object(sales_warehouse, "can_submit_unassigned", side_effect=change_limit_after_check):
			with self.assertRaises(sales_warehouse.SalesSubmitNeedsCompanyLock):
				operation()
		self.assertEqual(frappe.db.get_value("Sales Order", order.name, "docstatus"), 0)

	def test_unassigned_sales_submit_retries_if_a_validation_assigns_a_warehouse(self):
		from client_akivision.utils import sales_warehouse, submit_retry

		order = self.fixture.order_without_warehouse(1, submit=False)
		payload = order.as_json()
		validate = sales_warehouse.stamp_order

		def assign_during_validation(doc, method=None):
			doc.items[0].warehouse = self.wh
			return validate(doc, method)

		def submit():
			return frappe.get_doc(frappe.parse_json(payload)).submit()

		operation = submit_retry._allow_unassigned_submit_once(submit, order.name)
		with (
			patch.object(sales_warehouse, "stamp_order", side_effect=assign_during_validation) as stamp,
			patch.object(supply_stock, "lock_company", wraps=supply_stock.lock_company) as lock,
			patch.object(submit_retry, "sleep"),
		):
			# Use a savepoint for the failed attempt to keep the test fixtures.
			frappe.db.savepoint("before_unassigned_submit")
			with self.assertRaises(sales_warehouse.SalesSubmitNeedsCompanyLock):
				operation()
			frappe.db.rollback(save_point="before_unassigned_submit")
			operation()
		self.assertEqual(stamp.call_count, 2)
		lock.assert_called_once_with(order.company)
		order.reload()
		self.assertEqual((order.docstatus, order.items[0].warehouse), (1, self.wh))
		self.assertFalse(order.get(sales_warehouse.PENDING))

	def test_submitting_an_unsaved_order_uses_the_existing_company_lock(self):
		from client_akivision.utils import sales_warehouse

		template = self.fixture.order_without_warehouse(1, submit=False)
		order = frappe.copy_doc(template)
		with (
			patch.object(sales_warehouse, "can_submit_unassigned", wraps=sales_warehouse.can_submit_unassigned) as check,
			patch.object(supply_stock, "lock_company", wraps=supply_stock.lock_company) as lock,
		):
			order.submit()
		check.assert_not_called()
		lock.assert_called_once_with(order.company)
		self.assertTrue(order.get(sales_warehouse.PENDING))

	def test_component_batch_matches_current_stock_with_reservations_and_historical_keys(self):
		other = self.component()
		self.stock(self.item, 12)
		self.stock(other.name, 6)
		work = "CAPACITY-" + frappe.generate_hash(length=8)
		order = self.fixture.order(4)
		# Seed reservations explicitly to compare the stock read, independently of
		# the stock reservation policies and eligible Work Order states.
		for doctype, voucher, qty in (("Work Order", work, 2), ("Sales Order", order.name, 3)):
			frappe.get_doc(dict(doctype="Stock Reservation Entry", name=frappe.generate_hash(),
				docstatus=1, item_code=self.item, warehouse=self.wh, voucher_type=doctype, voucher_no=voucher,
				reserved_qty=qty, delivered_qty=0, transferred_qty=0, consumed_qty=0)).db_insert()
		claim = frappe.get_doc(dict(doctype="AKI Supply Demand", name=frappe.generate_hash(),
			company=self.company.name, item_code=self.item, warehouse=self.wh, status="Covered",
			sales_order=order.name, sales_order_item=order.items[0].name, soft_qty=1))
		claim.db_insert()
		demands = [
			frappe._dict(name="CAPACITY-TEST-" + str(index), company=self.company.name,
				item_code=item, warehouse=self.wh, work_order=work, required_qty=10)
			for index, item in enumerate((self.item, other.name, self.item.lower(), "CAPACITY-ABSENT"))
		]
		for lock in (False, True):
			expected = [supply_stock.component_stock(demand, lock=lock)[0] for demand in demands]
			self.assertEqual((expected[0], expected[1], expected[-1]), (8, 6, 0))
			with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
				self.assertEqual(supply_stock.component_quantities(demands, lock=lock), expected)
				if frappe.db.db_type == "mariadb":
					self.assertLess(sql.call_count, len(demands))

	def test_posted_component_balances_use_native_ledger_cutoff_and_collation(self):
		from erpnext.stock.utils import get_stock_balance

		future = self.component()
		self.stock(self.item, 12)
		self.stock(future.name, 6)
		entry = frappe.db.get_value("Stock Ledger Entry", {"item_code": future.name, "warehouse": self.wh})
		frappe.db.set_value("Stock Ledger Entry", entry, "posting_datetime", f"{add_days(today(), 2)} 12:00:00")
		pairs = [(self.item, self.wh), (future.name, self.wh), (self.item.lower(), self.wh),
			(self.item, self.fixture.warehouses["Rejected"])]
		expected = {pair: flt(get_stock_balance(*pair)) for pair in pairs}
		self.assertEqual((expected[pairs[0]], expected[pairs[1]], expected[pairs[-1]]), (12, 0, 0))
		for batch_size, query_count in ((len(pairs), 1), (len(pairs) - 1, 2)):
			with (
				self.subTest(batch_size=batch_size),
				patch.object(supply_stock, "COMPONENT_BATCH_SIZE", batch_size),
				patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql,
			):
				self.assertEqual(supply_stock.posted_component_balances(pairs + [pairs[0]]), expected)
				if frappe.db.db_type == "mariadb":
					ledger_queries = [call for call in sql.call_args_list if "tabStock Ledger Entry" in str(call.args[0])]
					self.assertEqual(len(ledger_queries), query_count)

	def test_ordered_qty_keeps_pending_legacy_item_spelling_on_cancellation(self):
		from erpnext.stock.stock_balance import get_ordered_qty_by_bin

		legacy_code = self.item.lower()
		if self.item == legacy_code or frappe.db.get_value("Item", legacy_code, "name") != self.item:
			self.skipTest("Requires a case-insensitive item code collation")
		legacy = self.purchase(self.item, 5)
		frappe.db.set_value("Purchase Order Item", legacy.items[0].name, "item_code", legacy_code)
		current = self.purchase(self.item, 2)
		other = self.component()
		self.purchase(other.name, 3)
		current.cancel()

		canonical_bin = (self.item, self.wh)
		legacy_bin = (legacy_code, self.wh)
		other_bin = (other.name, self.wh)
		self.assertEqual(
			get_ordered_qty_by_bin([canonical_bin, legacy_bin, other_bin]),
			{canonical_bin: 5, legacy_bin: 5, other_bin: 3},
		)
		self.assertEqual(
			frappe.db.get_value("Bin", {"item_code": self.item, "warehouse": self.wh}, "ordered_qty"), 5
		)

	def sales_line(self, item, qty, days):
		return dict(
			item_code=item, qty=qty, rate=100, warehouse=self.wh, delivery_date=add_days(today(), days)
		)

	def purchase_request(self, qty):
		self.set_mode(self.item, "外购")
		order = self.fixture.order(qty)
		auto.process(order.name)
		mr = frappe.get_doc("Material Request", self.demand(order).supplies[0].reference_name)
		mr.custom_preferred_supplier = self.supplier
		return order, mr

	def quote(self, item=None):
		return (
			frappe.get_doc(
				dict(
					doctype="Supplier Quotation",
					company=self.company.name,
					supplier=self.supplier,
					transaction_date=today(),
					valid_till=add_days(today(), 14),
					currency="CNY",
					items=[dict(item_code=item or self.item, qty=1, rate=19, warehouse=self.wh)],
				)
			)
			.insert()
			.submit()
		)

	def make_bom(self, product, component, qty, *, output_qty=1, extra=None):
		uom = frappe.db.get_value("Item", component, "stock_uom")
		bom = frappe.get_doc(
			dict(
				doctype="BOM",
				item=product,
				quantity=output_qty,
				company=self.company.name,
				currency="CNY",
				conversion_rate=1,
				rm_cost_as_per="Valuation Rate",
				items=[
					dict(
						item_code=component,
						qty=qty,
						rate=20,
						uom=uom,
						stock_uom=uom,
						source_warehouse=self.wh,
					),
					*(extra or []),
				],
			)
		).insert()
		bom.submit()
		frappe.db.set_value("Item", product, "default_bom", bom.name)
		frappe.clear_document_cache("Item", product)
		return bom

	def component(self):
		raw = frappe.copy_doc(self.fixture.item)
		raw.item_code = "PLAN-RAW-" + frappe.generate_hash(length=6)
		raw.valuation_rate = 20
		raw.append("item_defaults", dict(company=self.company.name, default_warehouse=self.wh))
		raw.insert()
		return raw

	def test_ten_units_four_delivered_six_made_four_purchased(self):
		raw = self.component()
		self.make_bom(self.item, raw.name, 2)
		self.set_mode(self.item, "自制")
		self.set_mode(raw.name, "外购")
		self.stock(self.item, 4)
		self.stock(raw.name, 5)
		po = self.purchase(raw.name, 3)
		order = self.fixture.order(10)
		first = auto.process(order.name)
		self.assertEqual(order.reload().items[0].delivered_qty, 4)
		self.assertEqual(len(first["work_orders"]), 1, first)
		root = next(r for r in supply_view.get_plan("Sales Order", order.name) if not r.work_order)
		self.assertEqual((root.ordered_qty, root.delivered_qty, root.required_qty), (10, 4, 6))
		self.assertIn(first["delivery_note"], [r["name"] for r in root.references])
		wo = frappe.get_doc("Work Order", first["work_orders"][0])
		self.assertEqual(wo.qty, 6)
		self.assertEqual(wo.docstatus, 0)
		d = self.demand(order, raw.name)
		self.assertEqual(
			(d.required_qty, d.stock_qty, d.incoming_qty, d.arranged_qty, d.shortage_qty),
			(12, 5, 3, 4, 0),
			d.as_dict(),
		)
		request = next(r.reference_name for r in d.supplies if r.kind == "Request")
		self.assertEqual(frappe.get_doc("Material Request", request).items[0].qty, 4)
		self.assertIn(po.name, [r.reference_name for r in d.supplies])
		self.assertEqual(auto.process(order.name)["work_orders"], [])
		self.assertEqual(frappe.db.count("Material Request", {"custom_aki_supply_demand": d.name}), 1)

	def _cross_warehouse_putaway(self):
		from client_akivision.utils import quality_release as quality
		from client_akivision.utils import supply_transfer

		raw = self.component()
		self.make_bom(self.item, raw.name, 2)
		self.set_mode(self.item, "自制")
		self.set_mode(raw.name, "外购")
		other = self.make_adjustment_wip()
		po = self.purchase(raw.name, 4, warehouse="")
		self.assertFalse(po.reload().items[0].warehouse)
		order = self.fixture.order(2)
		auto.process(order.name)
		d = self.demand(order, raw.name)
		self.assertEqual(d.incoming_qty, 4)
		receipt = frappe.get_doc(quality.make_quarantine_receipt(purchase_order=po.name))
		receipt.insert().submit()
		qi = frappe.get_doc(quality.make_inspection("Purchase Receipt", receipt.name, receipt.items[0].name))
		qi.custom_accepted_qty = 4
		qi.insert().submit()
		auto.process(order.name)
		self.assertEqual(d.reload().held_qty, 4)
		release = frappe.get_doc(quality.make_release(qi.name, 4, accepted_warehouse=other))
		release.insert().submit()
		auto.process(order.name)
		d.reload()
		self.assertEqual((d.stock_qty, d.arranged_qty, d.shortage_qty), (0, 4, 0))
		self.assertEqual(frappe.db.count("Material Request", {"custom_aki_supply_demand": d.name}), 0)
		self.assertEqual(supply_stock.soft_claims(self.company.name, raw.name, other), 4)
		transfers = supply_transfer.pending(release)
		self.assertEqual(len(transfers), 1)
		return raw, other, order, d, release, transfers[0]["name"]

	def test_unassigned_purchase_putaway_to_different_warehouse(self):
		from erpnext.stock.utils import get_stock_balance

		from client_akivision.utils import supply_transfer

		raw, _other, order, d, release, key = self._cross_warehouse_putaway()
		name = supply_transfer.prepare_transfer(key, self.company.name, 2)
		self.assertEqual(supply_transfer.prepare_transfer(key, self.company.name, 2), name)
		self.assertFalse(get_stock_balance(raw.name, self.wh))
		move = frappe.get_doc("Stock Entry", name).submit()
		auto.process(order.name)
		d.reload()
		self.assertEqual((d.stock_qty, d.arranged_qty, d.shortage_qty), (2, 2, 0))
		self.assertEqual(supply_transfer.pending(release)[0]["qty"], 2)
		with self.assertRaises(frappe.ValidationError):
			supply_transfer.prepare_transfer(key, self.company.name, 3)
		move.cancel()
		self.assertEqual(supply_transfer.pending(release)[0]["qty"], 4)
		self.assertFalse(get_stock_balance(raw.name, self.wh))

	def test_transfer_coverage_requires_available_stock(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		from client_akivision.utils import supply_transfer

		raw, other, order, d, release, key = self._cross_warehouse_putaway()
		company = self.company.name
		demands = [frappe._dict(name="CAPACITY-TRANSFER", company=company, work_order="CAPACITY-WORK",
			item_code=raw.name, warehouse=warehouse, required_qty=4) for warehouse in (other, self.wh)]
		self.assertEqual(supply_stock.component_quantities(demands), [0, 0])
		for remaining in (2, 0):
			issue = make_stock_entry(
				item_code=raw.name, qty=2, from_warehouse=other, company=company, do_not_save=True
			)
			issue.stock_entry_type = "Material Issue"
			issue.insert().submit()
			self.assertEqual(supply_stock.soft_claims(company, raw.name, other), remaining)
			self.assertEqual(sum(t["qty"] for t in supply_transfer.pending(release)), remaining)
			with self.assertRaises(frappe.ValidationError):
				supply_transfer.prepare_transfer(key, company, remaining + 1)
		for _ in range(2):
			auto.process(order.name)
			self.assertEqual([(r.kind, r.qty) for r in d.reload().supplies], [("Request", 4)])
			self.assertEqual(frappe.db.count("Material Request", {"custom_aki_supply_demand": d.name}), 1)
		self.assertEqual(d.stock_qty, 0)
		raw_plan = next(r for r in supply_view.get_plan("Sales Order", order.name) if r.name == d.name)
		self.assertIn("Approve purchase request", raw_plan.next_actions)

	def test_competing_transfers_share_source_stock_in_due_order(self):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		from client_akivision.utils import quality_release as quality
		from client_akivision.utils import supply_transfer

		raw, other, _, _, first, _ = self._cross_warehouse_putaway()
		company = self.company.name
		po = self.purchase(raw.name, 4, warehouse="")
		order = self.fixture.order(
			2, delivery_date=add_days(today(), 10), items=[self.sales_line(self.item, 2, 10)]
		)
		auto.process(order.name)
		self.assertEqual(self.demand(order, raw.name).incoming_qty, 4)
		receipt = frappe.get_doc(quality.make_quarantine_receipt(purchase_order=po.name)).insert().submit()
		qi = frappe.get_doc(quality.make_inspection("Purchase Receipt", receipt.name, receipt.items[0].name))
		qi.custom_accepted_qty = 4
		qi.insert().submit()
		second = frappe.get_doc(quality.make_release(qi.name, 4, accepted_warehouse=other)).insert().submit()
		auto.process(order.name)

		def check(earlier, later):
			for release, expected in ((first, earlier), (second, later)):
				self.assertEqual(sum(t["qty"] for t in supply_transfer.pending(release)), expected)
			self.assertEqual(supply_stock.soft_claims(company, raw.name, other), earlier + later)

		check(4, 4)
		issues = []
		for qty, expected in ((3, (4, 1)), (2, (3, 0))):
			issue = make_stock_entry(
				item_code=raw.name, qty=qty, from_warehouse=other, company=company, do_not_save=True
			)
			issue.stock_entry_type = "Material Issue"
			issues.append(issue.insert().submit())
			check(*expected)
		issues[1].cancel()
		check(4, 1)
		issues[0].cancel()
		check(4, 4)

	def test_reduced_demand_limits_pending_claim_and_existing_transfer_draft(self):
		from erpnext.controllers.accounts_controller import update_child_qty_rate
		from erpnext.stock.utils import get_stock_balance

		from client_akivision.utils import supply_transfer

		raw, other, order, d, release, key = self._cross_warehouse_putaway()
		company = self.company.name
		draft = supply_transfer.prepare_transfer(key, company, 4)
		row = order.items[0].as_dict()
		row.update(docname=row.name, qty=1)
		update_child_qty_rate("Sales Order", frappe.as_json([row]), order.name)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Stock Entry", draft).submit()
		auto.process(order.name)
		self.assertEqual(d.reload().required_qty, 2)
		self.assertEqual(supply_stock.soft_claims(company, raw.name, other), 2)
		self.assertEqual(supply_transfer.pending(release)[0]["qty"], 2)
		with self.assertRaises(frappe.ValidationError):
			supply_transfer.prepare_transfer(key, company, 4)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Stock Entry", draft).submit()
		move = frappe.get_doc("Stock Entry", draft)
		move.items[0].qty = 2
		move.save().submit()
		self.assertEqual(get_stock_balance(raw.name, self.wh), 2)
		self.assertFalse(supply_transfer.pending(release))
		move.cancel()
		self.assertEqual(supply_transfer.pending(release)[0]["qty"], 2)
		release.reload().cancel()
		self.assertFalse(frappe.db.exists("AKI Supply Transfer", key))

	def test_dedicated_unassigned_order_credited_before_replan(self):
		from client_akivision.utils import layered_manufacturing, supply_transfer
		from client_akivision.utils import quality_release as quality

		raw = self.component()
		self.make_bom(self.item, raw.name, 2)
		self.set_mode(self.item, "自制")
		self.set_mode(raw.name, "外购")
		self.quote(raw.name)
		other = self.make_adjustment_wip()
		order = self.fixture.order(2)
		(work,) = auto.process(order.name)["work_orders"]
		d = self.demand(order, raw.name)
		mr = frappe.get_doc("Material Request", next(r.reference_name for r in d.supplies if r.kind == "Request"))
		mr.custom_preferred_supplier = self.supplier
		mr.submit()
		self.assertFalse(mr.items[0].warehouse)
		self.assertEqual(mr.custom_shortage_source_allocations[0].warehouse, self.wh)
		(po_name,) = supply_buying.process_request(mr.name)
		po = frappe.get_doc("Purchase Order", po_name).submit()
		self.assertFalse(po.items[0].warehouse)
		receipt = frappe.get_doc(quality.make_quarantine_receipt(purchase_order=po_name))
		receipt.insert().submit()

		def settled():
			return layered_manufacturing._settled_purchase_qty(mr.name, raw.name, work, self.wh)

		self.assertEqual(settled(), 0)
		qi = frappe.get_doc(quality.make_inspection("Purchase Receipt", receipt.name, receipt.items[0].name))
		qi.custom_accepted_qty = 4
		qi.insert().submit()
		release = frappe.get_doc(quality.make_release(qi.name, 4, accepted_warehouse=other)).insert().submit()
		self.assertEqual(settled(), 0)
		t, = supply_transfer.pending(release)
		self.assertEqual((t["source"], t["target"], t["qty"]), (other, self.wh, 4))
		auto.process(order.name)
		d.reload()
		self.assertEqual((d.stock_qty, d.arranged_qty, d.held_qty, d.shortage_qty), (0, 4, 0, 0))
		self.assertEqual(frappe.db.count("Material Request", {"custom_aki_supply_demand": d.name}), 1)
		move = frappe.get_doc("Stock Entry", supply_transfer.prepare_transfer(t["name"], self.company.name, 4))
		move.submit()
		self.assertEqual(settled(), 4)
		self.assertFalse(supply_transfer.pending(release))
		move.cancel()
		self.assertEqual(settled(), 0)
		release.reload().cancel()
		self.assertFalse(frappe.db.exists("AKI Supply Transfer", t["name"]))

	def test_purchase_only_deferral_and_receipt_without_quarantine(self):
		from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt
		from erpnext.buying.utils import defer_purchase_warehouse

		from client_akivision.utils.production_reorder import _has_open_request

		raw = self.component()
		company = self.company.name
		for dt in ("Purchase Receipt", "Purchase Invoice", "Stock Entry", "Sales Order"):
			self.assertFalse(defer_purchase_warehouse(dict(doctype=dt)))
		self.assertFalse(defer_purchase_warehouse(dict(doctype="Purchase Order", is_subcontracted=1)))
		self.assertFalse(defer_purchase_warehouse(dict(doctype="Material Request", material_request_type="Material Transfer")))
		mr = frappe.get_doc(dict(doctype="Material Request", company=company, material_request_type="Purchase",
			auto_created_via_reorder=1, transaction_date=today(), schedule_date=today(),
			items=[dict(item_code=raw.name, qty=8, schedule_date=today(), warehouse=self.wh)]))
		mr.insert().submit()
		mr.reload()
		self.assertFalse(mr.items[0].warehouse)
		self.assertEqual(mr.items[0].custom_aki_demand_warehouse, self.wh)
		self.assertTrue(_has_open_request(raw.name, self.wh, "Purchase"))
		frappe.db.set_value("Company", company, "custom_aki_quality_hold", 0)
		frappe.clear_document_cache("Company", company)
		po = self.purchase(raw.name, 5, warehouse="")
		receipt = make_purchase_receipt(po.name)
		self.assertFalse(receipt.items[0].warehouse)
		with self.assertRaises(frappe.ValidationError):
			receipt.insert()
		frappe.clear_messages()
		from client_akivision.utils import purchase_quality_flow as flow

		notice = rollout.historical_notice(po)
		notice.submit()
		qi = frappe.get_doc("Quality Inspection", flow.create_quality_inspections_from_notice(notice.name)["created"][0])
		qi.custom_purchase_quality_items[0].accepted_qty = 5
		qi.submit()
		choice = flow.create_purchase_receipt_from_quality(receiving_notice=notice.name)
		self.assertTrue(choice["needs_destination"])
		result = flow.create_purchase_receipt_from_quality(receiving_notice=notice.name, warehouse=self.wh)
		receipt = frappe.get_doc("Purchase Receipt", result["purchase_receipt"])
		receipt.submit()
		self.assertEqual(receipt.items[0].warehouse, self.wh)
		self.assertFalse(receipt.custom_aki_quarantine_receipt)

	def _run_reorder(self, item):
		from erpnext.stock import reorder_item

		candidates = {item: reorder_item.get_items_for_reorder()[item]}
		with (
			patch.object(reorder_item, "get_items_for_reorder", return_value=candidates),
			patch.object(reorder_item, "send_email_notification"),
			patch.object(reorder_item, "notify_errors") as errors,
		):
			created = reorder_item._reorder_item()
			errors.assert_not_called()
			return created

	def _putaway_reorder(self, mr, warehouse):
		from client_akivision.utils import quality_release as quality

		line = mr.items[0]
		po = frappe.get_doc(dict(
			doctype="Purchase Order", company=self.company.name, supplier=self.supplier,
			transaction_date=today(), schedule_date=today(),
			items=[dict(item_code=line.item_code, qty=line.qty, rate=12, material_request=mr.name,
				material_request_item=line.name, schedule_date=today())],
		)).insert().submit()
		receipt = frappe.get_doc(quality.make_quarantine_receipt(purchase_order=po.name)).insert().submit()
		qi = frappe.get_doc(quality.make_inspection("Purchase Receipt", receipt.name, receipt.items[0].name))
		qi.custom_accepted_qty = line.stock_qty
		qi.insert().submit()
		return frappe.get_doc(quality.make_release(qi.name, line.stock_qty, accepted_warehouse=warehouse)).insert().submit()

	def _issue(self, item, wh, qty):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		issue = make_stock_entry(
			item_code=item, qty=qty, from_warehouse=wh, company=self.company.name, do_not_save=True
		)
		issue.stock_entry_type = "Material Issue"
		return issue.insert().submit()

	def test_group_reorder_counts_sibling_inventory_only_once(self):
		from client_akivision.utils import production_reorder, safety_stock_reorder, supply_transfer
		from client_akivision.utils import quality_release as quality

		def warehouse(label, parent=None):
			return frappe.get_doc(dict(
				doctype="Warehouse", company=self.company.name, warehouse_name="Reorder " + label,
				is_group=int(not parent), parent_warehouse=parent, custom_aki_stock_state="Available",
			)).insert().name

		group = warehouse("group")
		target, sibling = warehouse("target", group), warehouse("sibling", group)
		raw = self.component()
		raw.append("reorder_levels", dict(
			warehouse=target, warehouse_group=group, warehouse_reorder_level=15,
			warehouse_reorder_qty=5, material_request_type="Purchase",
		))
		raw.save()
		key = (raw.name, target)
		receipt = self.fixture.receive(5, item_code=raw.name)
		qi = self.fixture.inspect(receipt, 5, 5)
		frappe.get_doc(quality.make_release(qi.name, 5, accepted_warehouse=target)).insert().submit()
		(mr,) = self._run_reorder(raw.name)
		self.assertEqual(mr.items[0].stock_qty, 10)
		self._issue(raw.name, target, 5)
		release = self._putaway_reorder(mr, sibling)
		scope = {key: group}
		self.assertEqual(production_reorder._group_projected_qty(scope)[raw.name, group], 10)
		self.assertEqual(safety_stock_reorder.pending_replenishment({key})[key], 10)
		self.assertFalse(safety_stock_reorder.pending_replenishment({key}, scope).get(key))
		(supplement,) = self._run_reorder(raw.name)
		self.assertEqual(supplement.items[0].stock_qty, 5)
		(task,) = supply_transfer.pending(release)
		move = supply_transfer.prepare_transfer(task["name"], self.company.name, 10)
		frappe.get_doc("Stock Entry", move).submit()
		self.assertFalse(self._run_reorder(raw.name))
		supplement.cancel()
		(after,) = self._run_reorder(raw.name)
		self.assertEqual(after.items[0].stock_qty, 5)

	def test_obsolete_reorder_does_not_claim_a_later_receipt(self):
		from client_akivision.utils import quality_release as quality
		from client_akivision.utils import supply_transfer

		raw, other = self.component(), self.make_adjustment_wip()
		raw.append("reorder_levels", dict(
			warehouse=self.wh, warehouse_reorder_level=5, warehouse_reorder_qty=10,
			material_request_type="Purchase",
		))
		raw.save()
		(mr,) = self._run_reorder(raw.name)
		release = self._putaway_reorder(mr, other)
		(task,) = supply_transfer.pending(release)
		draft = supply_transfer.prepare_transfer(task["name"], self.company.name, 10)
		# A separate putaway to the target reduces the need without consuming any source stock.
		extra = self.fixture.receive(4, item_code=raw.name)
		inspection = self.fixture.inspect(extra, 4, 4)
		putaway = frappe.get_doc(quality.make_release(inspection.name, 4, accepted_warehouse=self.wh))
		putaway.insert().submit()
		self.assertEqual(supply_transfer.pending(release)[0]["qty"], 6)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Stock Entry", draft).submit()
		putaway.cancel()
		self.assertEqual(supply_transfer.pending(release)[0]["qty"], 10)
		self._issue(raw.name, other, 10)
		self.assertFalse(supply_transfer.pending(release))
		(replacement,) = self._run_reorder(raw.name)
		self._putaway_reorder(replacement, self.wh)
		receipt = self.fixture.receive(10, item_code=raw.name)
		qi = self.fixture.inspect(receipt, 10, 10)
		frappe.get_doc(quality.make_release(qi.name, 10, accepted_warehouse=other)).insert().submit()
		self.assertFalse(supply_transfer.pending(release))
		self.assertFalse(supply_stock.soft_claims(self.company.name, raw.name, other))
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Stock Entry", draft).submit()
		# A new need cannot revive an exhausted source, even if the warehouse has stock again.
		self._issue(raw.name, self.wh, 10)
		with self.assertRaises(frappe.ValidationError):
			supply_transfer.prepare_transfer(task["name"], self.company.name, 1)
		self.assertFalse(supply_transfer.pending(release))

	def test_reorder_counts_held_and_transfer_units_once_until_actual_putaway(self):
		from erpnext.stock import reorder_item

		from client_akivision.utils import quality_release as quality
		from client_akivision.utils import safety_stock_reorder, supply_transfer

		raw = self.component()
		other = self.make_adjustment_wip()
		company = self.company.name
		candidate = frappe._dict(raw.as_dict())
		candidate.update(dict(
			warehouse=self.wh, warehouse_group=None, warehouse_reorder_level=5,
			warehouse_reorder_qty=10, material_request_type="Purchase",
		))

		def run():
			with (
				patch.object(reorder_item, "get_items_for_reorder", return_value={raw.name: [candidate]}),
				patch.object(reorder_item, "send_email_notification"),
				patch.object(reorder_item, "notify_errors") as errors,
			):
				created = reorder_item._reorder_item()
				errors.assert_not_called()
				return created

		def check_pending(qty):
			key = (raw.name, self.wh)
			pending = safety_stock_reorder.pending_replenishment({key, (raw.name, other)})
			self.assertEqual(pending.get(key, 0), qty)
			self.assertFalse(pending.get((raw.name, other)))
			self.assertFalse(run())

		mr, = run()
		self.assertEqual(mr.docstatus, 1)
		po = frappe.get_doc(dict(
			doctype="Purchase Order", company=company, supplier=self.supplier,
			transaction_date=today(), schedule_date=today(),
			items=[dict(item_code=raw.name, qty=10, rate=12, material_request=mr.name,
				material_request_item=mr.items[0].name, schedule_date=today())],
		)).insert().submit()
		receipt = frappe.get_doc(quality.make_quarantine_receipt(purchase_order=po.name)).insert().submit()
		self.assertEqual(mr.reload().status, "Received")
		check_pending(10)
		qi = frappe.get_doc(quality.make_inspection("Purchase Receipt", receipt.name, receipt.items[0].name))
		qi.custom_accepted_qty = 10
		qi.insert().submit()
		release = frappe.get_doc(quality.make_release(qi.name, 10, accepted_warehouse=other)).insert().submit()
		check_pending(10)
		task, = supply_transfer.pending(release)
		move = frappe.get_doc("Stock Entry", supply_transfer.prepare_transfer(task["name"], company, 4)).submit()
		check_pending(6)
		move.cancel()
		check_pending(10)
		release.reload().cancel()
		check_pending(10)
		qi.reload().cancel()
		partial = frappe.get_doc(quality.make_inspection("Purchase Receipt", receipt.name, receipt.items[0].name))
		partial.custom_accepted_qty = 4
		partial.custom_rejected_qty = 6
		partial.custom_rejection_reason = "QA rejected sample"
		partial.insert().submit()
		key = (raw.name, self.wh)
		self.assertEqual(safety_stock_reorder.pending_replenishment({key})[key], 4)
		supplement, = run()
		self.assertEqual(supplement.items[0].stock_qty, 6)
		self.assertFalse(run())
		supplement.cancel()
		partial.reload().cancel()
		receipt.reload().cancel()
		check_pending(0)

	def test_production_reorder_waits_for_quarantine_receipt(self):
		from client_akivision.utils import production_reorder
		from client_akivision.utils import quality_release as quality
		from client_akivision.utils.auto_draft_origin import make_work_order_stock_entry

		raw = self.component()
		self.make_bom(self.item, raw.name, 2)
		self.set_mode(self.item, "自制")
		self.set_mode(raw.name, "外购")
		self.stock(raw.name, 2)
		_, work = self.submit_sales_work(1)
		issue = frappe.get_doc(make_work_order_stock_entry(work.name, "Material Transfer for Manufacture", 1))
		issue.stock_entry_type = "Material Transfer for Manufacture"
		issue.insert().submit()
		frappe.db.set_value("Item", raw.name, "safety_stock", 5)
		reorder = production_reorder.check_reorder_for_stock_entry
		request, = reorder(issue.name)
		mr = frappe.get_doc("Material Request", request)
		self.assertEqual(mr.items[0].stock_qty, 5)
		self.assertEqual(mr.items[0].custom_aki_demand_warehouse, self.wh)
		po = frappe.get_doc(dict(
			doctype="Purchase Order", company=self.company.name, supplier=self.supplier,
			transaction_date=today(), schedule_date=today(),
			items=[dict(item_code=raw.name, qty=5, rate=12, material_request=mr.name,
				material_request_item=mr.items[0].name, schedule_date=today())],
		)).insert().submit()
		receipt = frappe.get_doc(quality.make_quarantine_receipt(purchase_order=po.name)).insert().submit()
		self.assertEqual(mr.reload().status, "Received")
		self.assertFalse(reorder(issue.name))
		qi = frappe.get_doc(quality.make_inspection("Purchase Receipt", receipt.name, receipt.items[0].name))
		qi.custom_accepted_qty = 3
		qi.custom_rejected_qty = 2
		qi.custom_rejection_reason = "QA rejected sample"
		qi.insert().submit()
		supplement, = reorder(issue.name)
		self.assertEqual(frappe.get_doc("Material Request", supplement).items[0].stock_qty, 2)
		self.assertFalse(reorder(issue.name))

	def test_unassigned_request_and_in_transit_totals(self):
		from client_akivision.client_akivision.report.realtime_inventory import realtime_inventory as report

		raw = self.component()
		company = self.company.name
		mr = frappe.get_doc(dict(doctype="Material Request", company=company, material_request_type="Purchase",
			transaction_date=today(), schedule_date=today(), items=[dict(item_code=raw.name, qty=100, schedule_date=today())]))
		mr.insert().submit()
		self.assertFalse(mr.reload().items[0].warehouse)

		def totals():
			pending, transit = report.unassigned_purchase(company, today())
			return pending.get(raw.name, 0), transit.get(raw.name, 0)

		self.assertEqual(totals(), (100, 0))
		po = frappe.get_doc(dict(doctype="Purchase Order", company=company, supplier=self.supplier,
			transaction_date=today(), schedule_date=today(), items=[dict(item_code=raw.name, qty=80, rate=12,
				material_request=mr.name, material_request_item=mr.items[0].name, schedule_date=today())]))
		po.insert().submit()
		self.assertFalse(po.reload().items[0].warehouse)
		self.assertEqual(totals(), (20, 80))
		self.assertNotIn(raw.name, report.get_purchase_in_transit(company, today(), [self.wh]))
		from client_akivision.utils import quality_release as quality

		receipt = frappe.get_doc(quality.make_quarantine_receipt(purchase_order=po.name))
		receipt.items[0].qty = receipt.items[0].received_qty = 50
		receipt.insert().submit()
		self.assertEqual(totals(), (20, 30))
		receipt.cancel()
		self.assertEqual(totals(), (20, 80))
		po.reload().cancel()
		self.assertEqual(totals(), (100, 0))

	def make_adjustment_wip(self):
		return frappe.get_doc(dict(
			doctype="Warehouse", warehouse_name="Production Plan Adjustment WIP", company=self.company.name,
			custom_aki_stock_state="Available",
		)).insert().name

	def submit_sales_work(self, qty, wip=None, batch_size=0):
		order = self.fixture.order(qty)
		work = frappe.get_doc("Work Order", auto.process(order.name)["work_orders"][0])
		work.wip_warehouse = wip or self.make_adjustment_wip()
		work.batch_size = batch_size
		work.submit()
		return order, work.reload()

	def test_adjust_planned_production_keeps_extra_stock_outside_sales_demand(self):
		from client_akivision.utils import quality_release, work_order_plan_quantity
		from client_akivision.utils.auto_draft_origin import make_work_order_stock_entry

		wip = self.make_adjustment_wip()
		raw = self.component()
		self.make_bom(self.item, raw.name, 2)
		self.set_mode(self.item, "自制")
		self.set_mode(raw.name, "外购")
		self.stock(raw.name, 60)
		frappe.db.set_single_value("Manufacturing Settings", {
			"overproduction_percentage_for_sales_order": 0, "overproduction_percentage_for_work_order": 0,
		})
		order, work = self.submit_sales_work(30, wip)
		version = str(work.modified)
		with self.assertRaises(frappe.ValidationError):
			work_order_plan_quantity.adjust(work.name, 29, version)
		with patch.object(work_order_plan_quantity, "_check_unstarted", side_effect=frappe.QueryDeadlockError):
			with self.assertRaises(frappe.TimestampMismatchError):
				work_order_plan_quantity.adjust(work.name, 33, version)
		self.assertEqual(work.reload().qty, 30)
		work_order_plan_quantity.adjust(work.name, 33, version)
		work.reload()
		self.assertEqual((work.qty, work.get(supply_setup.STOCK_BUILD_QTY), work.required_items[0].required_qty), (33, 3, 66))
		with self.assertRaises(frappe.TimestampMismatchError):
			work_order_plan_quantity.adjust(work.name, 34, version)

		result = auto.process(order.name)
		self.assertEqual(result["work_orders"], [])
		root = self.demand(order)
		child = self.demand(order, raw.name)
		self.assertEqual(
			(root.required_qty, root.arranged_qty, child.required_qty, child.stock_qty, child.arranged_qty),
			(30, 30, 66, 60, 6),
		)
		request = next(ref for ref in child.supplies if ref.reference_type == "Material Request")
		self.assertEqual(frappe.db.get_value("Material Request Item", {"parent": request.reference_name}, "qty"), 6)
		self.assertEqual(frappe.db.get_value("Sales Order Item", order.items[0].name, "work_order_qty"), 30)
		self.assertEqual(frappe.db.get_value("Delivery Note Item", {"parent": result["draft"]}, "qty"), 30)

		raw_receipt = self.fixture.receive(6, item_code=raw.name, posting_time="00:00:03")
		self.fixture.release(self.fixture.inspect(raw_receipt, 6, 6), 6, posting_time="00:00:04")
		auto.process(order.name)
		self.assertEqual(frappe.db.count("Material Request", {"custom_aki_supply_demand": child.name}), 1)
		transfer = frappe.get_doc(make_work_order_stock_entry(work.name, "Material Transfer for Manufacture", 33))
		transfer.stock_entry_type = "Material Transfer for Manufacture"
		transfer.insert()
		with self.assertRaisesRegex(frappe.ValidationError, "existing stock documents"):
			work_order_plan_quantity.adjust(work.name, 34, str(work.reload().modified))
		transfer.submit()
		with self.assertRaises(frappe.ValidationError):
			work_order_plan_quantity.adjust(work.name, 34, str(work.reload().modified))
		receipt = frappe.get_doc(make_work_order_stock_entry(work.name, "Manufacture", 33))
		receipt.stock_entry_type = "Manufacture"
		receipt.insert().submit()
		finished = next(r for r in receipt.items if r.is_finished_item)
		auto.process(order.name)
		self.assertEqual(self.demand(order).held_qty, 30)
		inspection = frappe.get_doc(quality_release.make_inspection("Stock Entry", receipt.name, finished.name))
		inspection.update(dict(custom_inspection_qty=33, custom_accepted_qty=33, custom_rejected_qty=0))
		inspection.insert().submit()
		self.fixture.release(inspection, 33)
		auto.process(order.name)
		self.assertEqual((order.reload().items[0].qty, order.items[0].delivered_qty), (30, 30))
		self.assertEqual(frappe.db.get_value("Bin", {"item_code": self.item, "warehouse": self.wh}, "actual_qty"), 3)

	def test_approved_stock_build_follows_sales_reduction(self):
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		from client_akivision.utils.work_order_plan_quantity import adjust

		raw = self.component()
		self.make_bom(self.item, raw.name, 2)
		self.set_mode(self.item, "自制")
		order, work = self.submit_sales_work(30)
		adjust(work.name, 33, str(work.modified))
		row = order.items[0].as_dict()
		row.update(docname=row.name, qty=20)
		update_child_qty_rate("Sales Order", frappe.as_json([row]), order.name)
		self.set_mode(raw.name, "外购")
		auto.process(order.name)
		demand = self.demand(order, raw.name)
		self.assertEqual(demand.required_qty, 46)
		request = frappe.get_doc("Material Request", demand.supplies[0].reference_name)
		self.assertEqual(request.items[0].stock_qty, 46)
		request.custom_preferred_supplier = self.supplier
		request.submit()
		self.assertEqual(request.docstatus, 1)

	def test_unchanged_replan_refreshes_demand_after_work_quantity_round_trip(self):
		from client_akivision.utils.work_order_plan_quantity import adjust

		raw = self.component()
		self.make_bom(self.item, raw.name, 2)
		self.set_mode(self.item, "自制")
		self.set_mode(raw.name, "外购")
		order, work = self.submit_sales_work(30)
		auto.process(order.name)
		original = self.demand(order, raw.name)
		request = frappe.get_doc("Material Request", original.supplies[0].reference_name)

		adjust(work.name, 33, str(work.modified))
		adjust(work.name, 30, str(work.reload().modified))
		request.custom_preferred_supplier = self.supplier
		with self.assertRaisesRegex(frappe.ValidationError, "Recalculate supply"):
			request.submit()

		auto.process(order.name)
		replanned = self.demand(order, raw.name)
		self.assertGreater(replanned.modified, original.modified)
		self.assertEqual(replanned.required_qty, original.required_qty)
		self.assertEqual([ref.name for ref in replanned.supplies], [ref.name for ref in original.supplies])
		revision = replanned.modified
		auto.process(order.name)
		self.assertEqual(replanned.reload().modified, revision)

		request.reload()
		request.custom_preferred_supplier = self.supplier
		request.submit()
		self.assertEqual(request.docstatus, 1)

	def test_stock_build_child_components_remain_approvable_after_sales_delivery(self):
		from client_akivision.utils.work_order_plan_quantity import adjust

		raw, semi = self.component(), self.component()
		self.make_bom(semi.name, raw.name, 3)
		self.make_bom(self.item, semi.name, 2)
		self.set_mode(self.item, "自制")
		self.set_mode(semi.name, "自制")
		order, work = self.submit_sales_work(30)
		adjust(work.name, 33, str(work.modified))
		self.stock(self.item, 30)
		self.set_mode(raw.name, "外购")
		auto.process(order.name)
		self.assertEqual(order.reload().items[0].delivered_qty, 30)
		self.assertEqual(self.demand(order, semi.name).required_qty, 6)
		demand = self.demand(order, raw.name)
		self.assertEqual(demand.required_qty, 18)
		request = frappe.get_doc("Material Request", demand.supplies[0].reference_name)
		request.custom_preferred_supplier = self.supplier
		request.submit()
		self.assertEqual((request.docstatus, request.items[0].stock_qty), (1, 18))

	def test_repeated_work_order_adjustments_use_original_component_quantities(self):
		from client_akivision.utils.work_order_plan_quantity import adjust

		raw = self.component()
		raw.stock_uom = frappe.get_doc(dict(
			doctype="UOM", uom_name="Plan Adjustment Fractional", must_be_whole_number=0,
		)).insert().name
		raw.save()
		self.make_bom(self.item, raw.name, 1, output_qty=7)
		self.set_mode(self.item, "自制")
		_, work = self.submit_sales_work(30)
		adjust(work.name, 31, str(work.modified))
		adjust(work.name, 3000, str(work.reload().modified))
		component = work.reload().required_items[0]
		self.assertEqual(component.required_qty, flt(3000 / 7, component.precision("required_qty")))

	def test_plan_adjustment_adds_tracking_capacity_for_manufacture(self):
		from erpnext.stock.serial_batch_bundle import get_serial_nos_from_bundle

		from client_akivision.utils.auto_draft_origin import make_work_order_stock_entry
		from client_akivision.utils.work_order_plan_quantity import adjust

		frappe.defaults.set_user_default("Company", self.company.name)
		frappe.defaults.set_global_default("company", self.company.name)
		frappe.db.set_single_value("Stock Settings", "enable_serial_and_batch_no_for_item", 1)
		frappe.clear_document_cache("Stock Settings", "Stock Settings")
		frappe.db.set_single_value("Manufacturing Settings", "make_serial_no_batch_from_work_order", 1)
		frappe.clear_document_cache("Manufacturing Settings", "Manufacturing Settings")
		item = frappe.get_doc("Item", self.item)
		item.update(dict(
			has_serial_no=1, serial_no_series="PLAN-ADJUST-SERIAL-.#####",
			has_batch_no=1, create_new_batch=1, batch_number_series="PLAN-ADJUST-BATCH-.#####",
		))
		item.save()
		raw = self.component()
		self.make_bom(self.item, raw.name, 2)
		self.set_mode(self.item, "自制")
		wip = self.make_adjustment_wip()
		self.stock(raw.name, 16)
		_, work = self.submit_sales_work(5, wip, batch_size=3)
		filters = {"work_order": work.name, "item_code": self.item}
		original = set(frappe.get_all("Serial No", filters=filters, pluck="name"))
		self.assertEqual(len(original), 5)
		for qty in (8, 6, 8):
			adjust(work.name, qty, str(work.reload().modified))
		serials = set(frappe.get_all("Serial No", filters=filters, pluck="name"))
		self.assertEqual(len(serials), 8)
		self.assertTrue(original.issubset(serials))
		transfer = frappe.get_doc(make_work_order_stock_entry(work.name, "Material Transfer for Manufacture", 8))
		transfer.stock_entry_type = "Material Transfer for Manufacture"
		transfer.insert().submit()
		receipt = frappe.get_doc(make_work_order_stock_entry(work.name, "Manufacture", 8))
		receipt.stock_entry_type = "Manufacture"
		receipt.insert().submit()
		finished_serials = {
			serial for row in receipt.items if row.is_finished_item
			for serial in get_serial_nos_from_bundle(row.serial_and_batch_bundle)
		}
		self.assertEqual(finished_serials, serials)
		self.assertEqual(frappe.db.count("Batch", {"item": self.item}), 3)
		self.assertEqual(work.reload().produced_qty, 8)

	def test_nested_production_only_requests_uncovered_leaf_material(self):
		raw, semi = self.component(), self.component()
		self.make_bom(semi.name, raw.name, 3)
		self.make_bom(self.item, semi.name, 2)
		self.set_mode(self.item, "自制")
		self.set_mode(semi.name, "自制")
		self.set_mode(raw.name, "外购")
		self.stock(semi.name, 1)
		self.purchase(raw.name, 6, batches=[(2, 4), (12, 2)])
		order = self.fixture.order(2)
		result = auto.process(order.name)
		self.assertEqual(len(result["work_orders"]), 2, result)
		parent, child = (frappe.get_doc("Work Order", n) for n in result["work_orders"])
		self.assertEqual((parent.qty, child.qty, child.custom_parent_work_order), (2, 3, parent.name))
		leaf = self.demand(order, raw.name)
		self.assertEqual(
			(leaf.work_order, leaf.required_qty, leaf.incoming_qty, leaf.arranged_qty), (child.name, 9, 4, 5)
		)
		links = supply_view.manual_shortages(child, [dict(item_code=raw.name, warehouse=self.wh)])
		request = next(r["name"] for r in links if r["doctype"] == "Material Request")
		self.assertEqual(frappe.get_doc("Material Request", request).items[0].qty, 5)
		self.assertEqual(frappe.db.count("Material Request", {"custom_aki_supply_demand": leaf.name}), 1)

	def test_choice_and_active_incoming_not_reused_by_second_order(self):
		self.purchase(self.item, 3)
		order = self.fixture.order(5)
		second = self.fixture.order(4)
		auto.process(order.name)
		auto.process(second.name)
		d = self.demand(order)
		self.assertEqual((d.status, d.incoming_qty, d.shortage_qty), ("Choose Source", 3, 2))
		self.assertEqual(self.demand(second).incoming_qty, 0)
		supply_view.choose_source("Sales Order", order.name, d.name, "Purchase")
		auto.process(order.name)
		self.assertEqual(d.reload().arranged_qty, 2)
		with self.assertRaises(frappe.PermissionError):
			supply_view.choose_source("Sales Order", second.name, d.name, "Manufacture")
		order.update_status("On Hold")
		self.assertEqual(d.reload().status, "Released")
		auto.process(second.name)
		self.assertEqual(self.demand(second).incoming_qty, 3)

	def test_copy_shortage_request_creates_a_regular_purchase_draft(self):
		order, original = self.purchase_request(3)
		self.assertEqual(original.custom_shortage_source_sales_order, order.name)
		self.assertTrue(original.custom_shortage_source_allocations)
		for field in (
			"custom_production_shortage_request",
			"custom_shortage_source_work_order",
			"custom_shortage_source_stock_entry",
			"custom_shortage_source_item_row",
			"custom_shortage_source_sales_order",
			"custom_shortage_source_allocations",
			"custom_layered_work_order",
		):
			with self.subTest(field=field):
				self.assertTrue(original.meta.get_field(field).no_copy)

		duplicate = frappe.copy_doc(original, ignore_no_copy=False).insert()
		self.assertEqual((duplicate.items[0].item_code, duplicate.items[0].qty), (self.item, 3))
		self.assertFalse(duplicate.custom_production_shortage_request)
		self.assertFalse(duplicate.custom_shortage_source_sales_order)
		self.assertFalse(duplicate.custom_shortage_source_allocations)
		self.assertFalse(duplicate.custom_aki_supply_demand)
		self.assertEqual(
			auto_draft_read.get_unread_auto_draft_names("Material Request", [original.name, duplicate.name]),
			[original.name],
		)

	def test_traded_item_request_price_and_native_purchase_links(self):
		self.set_mode(self.item, "外购")
		order = self.fixture.order(3)
		auto.process(order.name)
		d = self.demand(order)
		mr = frappe.get_doc("Material Request", d.supplies[0].reference_name)
		self.assertEqual((mr.docstatus, mr.items[0].sales_order_item), (0, order.items[0].name))
		mr.custom_preferred_supplier = self.supplier
		mr.submit()
		self.assertEqual(supply_buying.process_request(mr.name), [])
		self.assertTrue(d.reload().buying_note)
		quote = frappe.get_doc(
			dict(
				doctype="Supplier Quotation",
				company=self.company.name,
				supplier=self.supplier,
				transaction_date=today(),
				valid_till=add_days(today(), 14),
				currency="CNY",
				items=[dict(item_code=self.item, qty=3, rate=19, warehouse=self.wh)],
			)
		).insert()
		quote.submit()
		mr.db_set("custom_preferred_supplier", None)
		self.assertEqual(supply_buying.process_request(mr.name), [])
		self.assertEqual(
			d.reload().buying_note, frappe._("Confirm a supplier on the request or supplier comparison.")
		)
		mr.db_set("custom_preferred_supplier", self.supplier)
		names = supply_buying.process_request(mr.name)
		self.assertEqual(len(names), 1, d.reload().buying_note)
		po = frappe.get_doc("Purchase Order", names[0])
		self.assertEqual(po.items[0].supplier_quotation, quote.name)
		self.assertEqual(
			(po.docstatus, po.supplier, po.items[0].qty, po.items[0].rate), (0, self.supplier, 3, 19)
		)
		self.assertEqual(
			(po.items[0].schedule_date, po.items[0].sales_order_item, po.items[0].material_request_item),
			(mr.items[0].schedule_date, order.items[0].name, mr.items[0].name),
		)
		self.assertEqual(supply_buying.process_request(mr.name), names)
		auto.process(order.name)
		self.assertEqual(d.reload().arranged_qty, 3)
		self.assertEqual(len([r for r in d.supplies if r.kind == "Dedicated"]), 1)
		po.items[0].qty = 4
		with self.assertRaises(frappe.ValidationError):
			po.save()
		po.reload().submit()
		auto.process(order.name)
		self.assertEqual(d.reload().arranged_qty, 3)
		self.assertIn("Awaiting receipt", supply_view.get_plan("Sales Order", order.name)[0].next_actions)
		po.reload().update_status("Closed")
		self.assertEqual(sum(r.stock_qty for r in supply_buying.ordered_rows(mr.items[0].name)), 0)
		frappe.enqueue.assert_any_call(
			supply_buying.process_request,
			material_request=mr.name,
			comparison_name=po.custom_source_allocations[0].purchase_comparison,
			enqueue_after_commit=True,
			queue="short",
		)
		self.assertEqual(mr.reload().items[0].ordered_qty, 0)
		(replacement,) = supply_buying.process_request(mr.name)
		self.assertNotEqual(replacement, po.name)
		new = frappe.get_doc("Purchase Order", replacement)
		self.assertEqual((new.items[0].material_request_item, new.items[0].qty), (mr.items[0].name, 3))
		new.submit()
		self.assertEqual(mr.reload().items[0].ordered_qty, 3)
		self.assertEqual(supply_buying.process_request(mr.name), [replacement])
		with self.assertRaises(frappe.ValidationError):
			po.reload().update_status("Draft")

	def test_manual_delivery_draft_protects_stock_and_release_on_close(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

		self.stock(self.item, 5)
		first = self.fixture.order(5)
		make_delivery_note(first.name).insert()
		auto.process(first.name)
		self.assertEqual(self.demand(first).soft_qty, 5)
		second = self.fixture.order(5)
		self.assertIsNone(auto.process(second.name)["delivery_note"])
		self.assertEqual(self.demand(second).shortage_qty, 5)
		first.update_status("Closed")
		self.assertEqual(self.demand(first).soft_qty, 0)
		frappe.enqueue.assert_any_call(
			supply_events.replan_affected,
			company=self.company.name,
			items=[self.item],
			enqueue_after_commit=True,
			queue="default",
		)
		self.assertTrue(auto.process(second.name)["delivery_note"])

	def test_partial_comparison_confirmation_is_idempotent_for_workers_and_manual_retries(self):
		from client_akivision.utils import purchase_comparison, supplier_purchase_consolidation

		frappe.db.set_single_value("Buying Settings", "allow_multiple_items", 0)
		order, mr = self.purchase_request(10)
		mr.submit()
		quote = self.quote()
		comp = frappe.get_doc(
			"Purchase Comparison", purchase_comparison.create_from_material_request(mr.name)
		)
		comp.rows[0].order_qty = 2
		comp.save()
		frappe.enqueue.assert_any_call(
			supply_buying.process_request,
			material_request=mr.name,
			confirmed_by="Administrator",
			comparison_name=comp.name,
			enqueue_after_commit=True,
			queue="short",
		)
		(po_name,) = supply_buying.process_request(mr.name)
		self.assertEqual(purchase_comparison.create_po_drafts(comp.name), [po_name])
		self.assertEqual(supply_buying.process_request(mr.name, comparison_name=comp.name), [po_name])
		self.assertEqual(frappe.get_doc("Purchase Order", po_name).items[0].qty, 2)
		comp.reload().rows[0].order_qty = 10
		with self.assertRaises(frappe.ValidationError):
			comp.save()
		# Opening the next comparison is not an instruction for a delayed job to buy its balance.
		comp2 = frappe.get_doc(
			"Purchase Comparison", purchase_comparison.create_from_material_request(mr.name)
		)
		self.assertEqual(comp2.items[0].qty, 8)
		self.assertEqual(supply_buying.process_request(mr.name), [po_name])
		(row,) = [
			r
			for r in supplier_purchase_consolidation.get_pending_sources(supplier=self.supplier)
			if r.material_request == mr.name
		]
		self.assertEqual(row.available_qty, 8)
		comp2.rows[0].order_qty = 3
		comp2.save()
		yesterday = add_days(today(), -1)
		frappe.db.set_value("Supplier Quotation", quote.name, "valid_till", yesterday)
		# The first PO can also create a buying Item Price in ERPNext.
		frappe.db.set_value("Item Price", {"item_code": self.item, "buying": 1}, "valid_upto", yesterday)
		self.assertEqual(supply_buying.process_request(mr.name, comparison_name=comp2.name), [])
		self.assertTrue(self.demand(order).buying_note)
		frappe.enqueue.reset_mock()
		self.quote()
		retry_prices = next(call for call in frappe.enqueue.call_args_list if call.args == (supply_events.retry_prices,))
		self.assertEqual(retry_prices.kwargs["queue"], "default")
		supply_events.retry_prices(retry_prices.kwargs["company"], retry_prices.kwargs["items"])
		frappe.enqueue.assert_any_call(
			supply_buying.process_request,
			material_request=mr.name,
			comparison_name=comp2.name,
			enqueue_after_commit=True,
			queue="default",
		)
		(second_po,) = supply_buying.process_request(mr.name, comparison_name=comp2.name)
		self.assertNotEqual(second_po, po_name)
		self.assertEqual(purchase_comparison.create_po_drafts(comp2.name), [second_po])
		self.assertEqual(sum(r.stock_qty for r in supply_buying.ordered_rows(mr.items[0].name)), 5)

	def test_repeated_manual_delivery_draft_shares_stock_once_across_lines(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

		frappe.db.set_single_value("Selling Settings", "allow_multiple_items", 1)
		self.stock(self.item, 10)
		self.set_mode(self.item, "外购")
		order = self.fixture.order(10, items=[self.sales_line(self.item, 5, day) for day in (10, 5)])
		make_delivery_note(order.name).insert()
		for _ in range(3):
			auto.process(order.name)
			self.assertEqual(
				sorted(
					frappe.get_all("AKI Supply Demand", filters={"sales_order": order.name}, pluck="soft_qty")
				),
				[5, 5],
			)
			self.assertFalse(
				frappe.db.exists("Material Request", {"custom_shortage_source_sales_order": order.name})
			)

	def test_partial_comparison_uses_the_confirmed_purchase_unit(self):
		from client_akivision.utils import purchase_comparison

		unit = "Supply QA Box"
		if not frappe.db.exists("UOM", unit):
			frappe.get_doc(dict(doctype="UOM", uom_name=unit, must_be_whole_number=1)).insert()
		item = frappe.get_doc("Item", self.item)
		item.append("uoms", dict(uom=unit, conversion_factor=2))
		item.save()
		_, mr = self.purchase_request(10)
		mr.items[0].update(dict(uom=unit, conversion_factor=2, qty=5))
		mr.submit()
		self.quote()
		comp = frappe.get_doc(
			"Purchase Comparison", purchase_comparison.create_from_material_request(mr.name)
		)
		self.assertEqual((comp.items[0].uom, comp.items[0].qty), (unit, 5))
		comp.rows[0].order_qty = 2
		comp.save()
		(name,) = purchase_comparison.create_po_drafts(comp.name)
		row = frappe.get_doc("Purchase Order", name).items[0]
		self.assertEqual((row.uom, row.qty, row.stock_qty, row.rate), (unit, 2, 4, 38))
		self.assertEqual(supply_buying.process_request(mr.name), [name])

	def test_new_stock_before_approval_or_purchase_prevents_surplus(self):
		order, mr = self.purchase_request(5)
		self.quote()
		mr.submit()
		self.stock(self.item, 5)
		self.assertEqual(supply_buying.process_request(mr.name), [])
		self.assertTrue(self.demand(order).buying_note)
		self.assertFalse(frappe.db.exists("Purchase Order Item", {"material_request_item": mr.items[0].name}))
		auto.process(order.name)
		self.assertEqual(order.reload().items[0].delivered_qty, 5)

	def test_submitting_existing_purchase_draft_rechecks_current_stock(self):
		order, mr = self.purchase_request(5)
		self.quote()
		mr.submit()
		(po_name,) = supply_buying.process_request(mr.name)
		self.stock(self.item, 5)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Purchase Order", po_name).submit()
		self.assertEqual(frappe.db.get_value("Purchase Order", po_name, "docstatus"), 0)
		self.assertEqual(order.reload().items[0].delivered_qty, 0)

	def test_partially_received_closed_batch_replaces_only_its_unreceived_balance(self):
		from client_akivision.utils import purchase_comparison, quality_release

		order, mr = self.purchase_request(10)
		mr.submit()
		self.quote()
		comp = frappe.get_doc(
			"Purchase Comparison", purchase_comparison.create_from_material_request(mr.name)
		)
		comp.rows[0].order_qty = 6
		comp.save()
		(original,) = purchase_comparison.create_po_drafts(comp.name)
		po = frappe.get_doc("Purchase Order", original).submit()
		notice = rollout.historical_notice(po)
		notice.items[0].received_qty = 2
		notice.submit()
		frappe.get_doc(
			quality_release.make_quarantine_receipt(receiving_notice=notice.name)
		).insert().submit()
		po.reload().update_status("Closed")
		auto.process(order.name)
		self.assertEqual(mr.reload().items[0].ordered_qty, 2)
		(replacement,) = supply_buying.process_request(mr.name, comparison_name=comp.name)
		new = frappe.get_doc("Purchase Order", replacement)
		self.assertEqual(new.items[0].qty, 4)
		new.items[0].qty = 3
		new.save()
		self.assertEqual(supply_buying.process_request(mr.name, comparison_name=comp.name), [replacement])
		self.assertEqual(sum(r.stock_qty for r in supply_buying.ordered_rows(mr.items[0].name)), 5)
		new.reload().items[0].qty = 4
		new.save()
		new.submit()
		self.assertEqual(mr.reload().items[0].ordered_qty, 6)
		self.assertEqual(supply_buying.process_request(mr.name), [replacement])
		self.assertEqual(comp.reload().rows[0].order_qty, 6)

	def test_sales_reduction_nets_material_already_issued_to_wip(self):
		from erpnext.controllers.accounts_controller import update_child_qty_rate
		from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry

		wip = frappe.get_doc(
			dict(
				doctype="Warehouse",
				warehouse_name="Supply QA WIP",
				company=self.company.name,
				custom_aki_stock_state="Available",
			)
		).insert()
		if not frappe.db.exists("Stock Entry Type", "Material Transfer for Manufacture"):
			frappe.get_doc(
				dict(
					doctype="Stock Entry Type",
					name="Material Transfer for Manufacture",
					purpose="Material Transfer for Manufacture",
				)
			).insert()
		raw = self.component()
		self.make_bom(self.item, raw.name, 1)
		self.set_mode(self.item, "自制")
		self.stock(raw.name, 5)
		order = self.fixture.order(10)
		(work,) = auto.process(order.name)["work_orders"]
		wo = frappe.get_doc("Work Order", work)
		wo.update(dict(wip_warehouse=wip.name, source_warehouse=self.wh, skip_transfer=0))
		wo.required_items[0].source_warehouse = self.wh
		wo.submit()
		entry = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture", 5))
		entry.stock_entry_type = "Material Transfer for Manufacture"
		entry.insert().submit()
		self.assertEqual(wo.reload().required_items[0].transferred_qty, 5)
		row = order.items[0].as_dict()
		row.update(dict(docname=row.name, qty=6))
		update_child_qty_rate("Sales Order", frappe.as_json([row]), order.name)
		self.set_mode(raw.name, "外购")
		auto.process(order.name)
		d = self.demand(order, raw.name)
		self.assertEqual((d.required_qty, d.arranged_qty), (1, 1))
		self.assertEqual(frappe.get_doc("Material Request", d.supplies[0].reference_name).items[0].qty, 1)

	def test_release_wakes_order_with_fully_arranged_request(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

		self.stock(self.item, 5)
		first = self.fixture.order(5)
		make_delivery_note(first.name).insert()
		auto.process(first.name)
		second, mr = self.purchase_request(5)
		self.assertEqual(self.demand(second).arranged_qty, 5)
		frappe.enqueue.reset_mock()
		first.update_status("Closed")
		(replan,) = [
			call for call in frappe.enqueue.call_args_list if call.args == (supply_events.replan_affected,)
		]
		supply_events.replan_affected(replan.kwargs["company"], replan.kwargs["items"])
		frappe.enqueue.assert_any_call(
			"client_akivision.utils.automatic_delivery.process",
			sales_order=second.name,
			enqueue_after_commit=True,
			queue="default",
			background_queue="default",
		)
		with self.assertRaises(frappe.ValidationError):
			mr.submit()
		auto.process(second.name)
		self.assertEqual(second.reload().items[0].delivered_qty, 5)

	def test_approval_respects_other_orders_stock_and_released_incoming(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

		self.stock(self.item, 2)
		self.purchase(self.item, 3)
		first = self.fixture.order(5)
		make_delivery_note(first.name).insert()
		auto.process(first.name)
		second, mr = self.purchase_request(5)
		self.quote()
		mr.submit()
		# Another customer's two on hand and three incoming cannot cover this purchase.
		self.assertEqual(supply_stock.excess_supply(self.demand(second)), 0)
		first.update_status("Closed")
		self.assertEqual(supply_stock.excess_supply(self.demand(second)), 5)
		self.assertEqual(supply_buying.process_request(mr.name), [])
		auto.process(second.name)
		d = self.demand(second)
		self.assertEqual((d.status, d.incoming_qty, d.arranged_qty), ("Review", 3, 5))

	def check_delivery_pause(self, return_delivery):
		from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return

		self.stock(self.item, 2)
		self.purchase(self.item, 3)
		first = self.fixture.order(5)
		dn = auto.process(first.name)["delivery_note"]
		self.assertEqual(self.demand(first).incoming_qty, 3)
		if return_delivery:
			make_sales_return(dn).insert().submit()
		else:
			frappe.get_doc("Delivery Note", dn).cancel()
		d = self.demand(first)
		self.assertEqual(
			(first.reload().custom_aki_fulfilment_paused, d.status, d.incoming_qty), (1, "Released", 0)
		)
		second = self.fixture.order(5)
		auto.process(second.name)
		self.assertEqual(self.demand(second).incoming_qty, 3)

	def test_delivery_cancellation_releases_incoming(self):
		self.check_delivery_pause(False)

	def test_return_releases_incoming(self):
		self.check_delivery_pause(True)

	def _order_due_in(self, days, warehouse, qty=5):
		line = self.sales_line(self.item, qty, days)
		line["warehouse"] = warehouse
		return self.fixture.order(qty, items=[line], set_warehouse=warehouse, delivery_date=line["delivery_date"])

	def test_late_arriving_urgent_order_reassigns_only_unassigned_incoming(self):
		other = self.make_adjustment_wip()
		self.set_mode(self.item, "外购")
		po = self.purchase(self.item, 5, warehouse="")
		late = self._order_due_in(12, self.wh)
		auto.process(late.name)
		late_revision = self.demand(late).modified
		self.assertEqual(self.demand(late).incoming_qty, 5)
		urgent = self._order_due_in(5, other)
		frappe.enqueue.reset_mock()
		auto.process(urgent.name)
		frappe.enqueue.assert_any_call(
			"client_akivision.utils.automatic_delivery.process", sales_order=late.name,
			enqueue_after_commit=True, queue="default", background_queue="default",
		)
		d = self.demand(late)
		self.assertNotEqual(d.modified, late_revision)
		self.assertEqual((d.incoming_qty, d.shortage_qty, d.status), (0, 5, "Open"))
		view = supply_view.get_plan("Sales Order", late.name)[0]
		self.assertNotIn(po.name, [r["name"] for r in view.references])
		self.assertEqual(self.demand(urgent).incoming_qty, 5)
		for order in (late, urgent, late):
			auto.process(order.name)
			self.assertEqual(self.demand(urgent).incoming_qty, 5)
			self.assertEqual(d.reload().incoming_qty, 0)
			self.assertEqual(d.arranged_qty, 5)
			self.assertEqual(frappe.db.count("Material Request", {"custom_aki_supply_demand": d.name}), 1)
			self.assertFalse(frappe.db.exists("Material Request", {"custom_aki_supply_demand": self.demand(urgent).name}))

	def test_repeating_the_same_plan_keeps_allocation_ids_and_revision(self):
		self.purchase(self.item, 5, warehouse="")
		order = self._order_due_in(9, self.wh)
		auto.process(order.name)
		demand = self.demand(order)
		self.assertEqual(demand.incoming_qty, 5)
		previous = (demand.modified, [row.name for row in demand.supplies])
		auto.process(order.name)
		demand.reload()
		self.assertEqual((demand.modified, [row.name for row in demand.supplies]), previous)

	def test_urgent_order_preserves_already_received_units_through_quality_release(self):
		self._verify_receipt_priority(5, expected_incoming=0)

	def test_urgent_order_with_spare_supply_preserves_receipt_on_replan(self):
		self._verify_receipt_priority(10, expected_incoming=3)

	def _verify_receipt_priority(self, purchased, expected_incoming):
		from client_akivision.utils import quality_release as quality

		other = self.make_adjustment_wip()
		po = self.purchase(self.item, purchased, warehouse="")
		late = self._order_due_in(12, self.wh)
		auto.process(late.name)
		receipt = frappe.get_doc(quality.make_quarantine_receipt(purchase_order=po.name))
		receipt.items[0].qty = receipt.items[0].received_qty = 2
		receipt.insert().submit()
		urgent = self._order_due_in(5, other, 3)
		# The receipt is posted but its after-commit worker hasn't refreshed the late order yet.
		for order in (urgent, urgent, late, urgent):
			auto.process(order.name)
			d, earlier = self.demand(late), self.demand(urgent)
			self.assertEqual((d.held_qty, d.incoming_qty, d.shortage_qty), (2, expected_incoming, 3 - expected_incoming))
			self.assertEqual((earlier.held_qty, earlier.incoming_qty), (0, 3))
		qi = frappe.get_doc(quality.make_inspection("Purchase Receipt", receipt.name, receipt.items[0].name))
		qi.custom_accepted_qty = 2
		qi.insert().submit()
		frappe.get_doc(quality.make_release(qi.name, 2, accepted_warehouse=self.wh)).insert().submit()
		self.assertEqual(d.reload().soft_qty, 2)
		self.assertEqual(sum(r.qty for r in earlier.reload().supplies if r.kind == "Incoming"), 3)

	def test_interleaved_warehouse_dates_share_unassigned_lots_in_due_order(self):
		frappe.db.set_single_value("Selling Settings", "allow_multiple_items", 1)
		other = self.make_adjustment_wip()
		self.purchase(self.item, 5, warehouse="")
		mixed = self.fixture.order(
			10, items=[self.sales_line(self.item, 5, 12), self.sales_line(self.item, 5, 5)],
			delivery_date=add_days(today(), 12),
		)
		line = self.sales_line(self.item, 5, 7)
		line["warehouse"] = other
		middle = self.fixture.order(5, items=[line], set_warehouse=other)
		for order in (mixed, middle, mixed):
			auto.process(order.name)
			self.assertEqual(frappe.get_all(
				"AKI Supply Demand", filters={"company": self.company.name, "item_code": self.item},
				pluck="incoming_qty", order_by="need_date",
			), [5, 0, 0])

	def test_competing_lines_follow_their_own_due_dates(self):
		frappe.db.set_single_value("Selling Settings", "allow_multiple_items", 1)
		other = self.component()
		self.purchase(self.item, 6)
		mixed = self.fixture.order(
			8,
			items=[
				self.sales_line(other.name, 1, 1),
				self.sales_line(self.item, 5, 20),
				self.sales_line(self.item, 2, 4),
			],
		)
		urgent = self.fixture.order(5)
		auto.process(mixed.name)
		auto.process(urgent.name)

		def incoming(order, row):
			return frappe.db.get_value(
				"AKI Supply Demand", {"sales_order": order.name, "sales_order_item": row.name}, "incoming_qty"
			)

		self.assertEqual(incoming(mixed, mixed.items[2]), 2)
		self.assertEqual(incoming(urgent, urgent.items[0]), 4)
		self.assertEqual(incoming(mixed, mixed.items[1]), 0)

	def test_late_line_does_not_ship_shared_stock_ahead_of_an_urgent_order(self):
		other = self.component()
		self.stock(self.item, 5)
		mixed = self.fixture.order(
			5, items=[self.sales_line(other.name, 1, 1), self.sales_line(self.item, 5, 20)]
		)
		urgent = self.fixture.order(5)
		auto.process(mixed.name)
		self.assertEqual(urgent.reload().items[0].delivered_qty, 5)
		self.assertEqual(mixed.reload().items[1].delivered_qty, 0)

	def test_priority_continuation_finishes_earlier_lines_before_target(self):
		frappe.db.set_single_value("Selling Settings", "allow_multiple_items", 1)
		self.purchase(self.item, 21)
		first = self.fixture.order(21, items=[self.sales_line(self.item, 1, 5) for _ in range(21)])
		later = self.fixture.order(1)
		with patch("client_akivision.utils.auto_draft_read.notify_follow_up") as notify:
			result = auto.process(later.name)
			notify.assert_any_call("Sales Order", first.name)
			notify.assert_any_call("Sales Order", later.name)
		self.assertTrue(result["queued"])
		self.assertEqual(
			frappe.db.count("AKI Supply Demand", {"sales_order": first.name, "incoming_qty": 1}), 20
		)
		self.assertFalse(frappe.db.exists("AKI Supply Demand", {"sales_order": later.name}))
		(job,) = [
			c
			for c in frappe.enqueue.call_args_list
			if c.args == (auto.process,) and c.kwargs.get("priority_after")
		]
		auto.process(later.name, priority_after=job.kwargs["priority_after"])
		self.assertEqual(
			frappe.db.count("AKI Supply Demand", {"sales_order": first.name, "incoming_qty": 1}), 21
		)
		self.assertEqual(self.demand(later).incoming_qty, 0)

	def test_plan_and_supply_decision_require_document_access(self):
		order = self.fixture.order(2)
		auto.process(order.name)
		d = self.demand(order)
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			supply_view.get_plan("Sales Order", order.name)
		with self.assertRaises(frappe.PermissionError):
			supply_view.choose_source("Sales Order", order.name, d.name, "Purchase")

	def test_late_batches_and_historical_order(self):
		self.company.db_set("custom_aki_plan_supply", 0)
		order = self.fixture.order(2)
		self.company.db_set("custom_aki_plan_supply", 1)
		self.assertFalse(order.custom_aki_plan_supply)
		auto.process(order.name)
		self.assertFalse(frappe.db.exists("AKI Supply Demand", {"sales_order": order.name}))
		self.purchase(self.item, 5, add_days(today(), 20))
		current = self.fixture.order(4)
		auto.process(current.name)
		self.assertEqual(self.demand(current).incoming_qty, 0)

	def test_unassigned_incoming_shared_once_across_demand_warehouses(self):
		other = self.make_adjustment_wip()
		self.purchase(self.item, 5, warehouse="")
		line = self.sales_line(self.item, 5, 12)
		line["warehouse"] = other
		later = self.fixture.order(
			5, delivery_date=line["delivery_date"], items=[line], set_warehouse=other
		)
		early = self.fixture.order(3)
		auto.process(later.name)
		self.assertEqual(self.demand(later).warehouse, other)
		self.assertEqual(self.demand(early).incoming_qty, 3)
		self.assertEqual(self.demand(later).incoming_qty, 2)

	def test_delayed_worker_respects_earlier_delivery_and_partial_quality_release(self):
		from client_akivision.utils import quality_release

		po = self.purchase(self.item, 5)
		later = self.fixture.order(
			5,
			delivery_date=add_days(today(), 12),
			items=[
				dict(
					item_code=self.item,
					qty=5,
					rate=100,
					warehouse=self.wh,
					delivery_date=add_days(today(), 12),
				)
			],
		)
		early = self.fixture.order(5)
		auto.process(later.name)
		self.assertEqual(self.demand(early).incoming_qty, 5)
		self.assertEqual(self.demand(later).incoming_qty, 0)
		notice = rollout.historical_notice(po)
		notice.submit()
		receipt = frappe.get_doc(quality_release.make_quarantine_receipt(receiving_notice=notice.name))
		receipt.insert()
		receipt.submit()
		auto.process(early.name)
		d = self.demand(early)
		self.assertEqual((d.held_qty, d.incoming_qty, d.stock_qty, d.shortage_qty), (5, 0, 0, 0))
		qi = frappe.get_doc(
			quality_release.make_inspection("Purchase Receipt", receipt.name, receipt.items[0].name)
		)
		qi.custom_inspection_qty = 5
		qi.custom_accepted_qty = 5
		qi.insert()
		qi.submit()
		self.fixture.release(qi, 2)
		auto.process(later.name)
		self.assertEqual(later.reload().items[0].delivered_qty, 0)
		auto.process(early.name)
		self.assertEqual(early.reload().items[0].delivered_qty, 2)
		self.assertEqual((d.reload().held_qty, d.shortage_qty), (3, 0))

	def test_cancel_releases_claims_and_draft_requires_active_source(self):
		self.set_mode(self.item, "外购")
		self.purchase(self.item, 2)
		order = self.fixture.order(5)
		auto.process(order.name)
		d = self.demand(order)
		mr = frappe.get_doc(
			"Material Request", next(r.reference_name for r in d.supplies if r.kind == "Request")
		)
		order.update_status("Closed")
		self.assertEqual((d.reload().status, d.incoming_qty), ("Released", 0))
		self.assertTrue(frappe.db.exists("ToDo", {"custom_aki_supply_demand": d.name, "status": "Open"}))
		with self.assertRaises(frappe.ValidationError):
			mr.submit()
		second = self.fixture.order(2)
		auto.process(second.name)
		self.assertEqual(self.demand(second).incoming_qty, 2)

	def test_shared_supplier_consolidation_and_sales_order_view(self):
		from client_akivision.utils import purchase_comparison, supplier_purchase_consolidation
		from client_akivision.utils.auto_draft_origin import backfill_generated_purchase_orders

		self.set_mode(self.item, "外购")
		frappe.db.set_single_value("Buying Settings", "allow_multiple_items", 1)
		quote = frappe.get_doc(
			dict(
				doctype="Supplier Quotation",
				company=self.company.name,
				supplier=self.supplier,
				transaction_date=today(),
				valid_till=add_days(today(), 14),
				currency="CNY",
				items=[dict(item_code=self.item, qty=1, rate=11, warehouse=self.wh)],
			)
		).insert()
		quote.submit()
		orders = []
		read = auto_draft_read.mark_auto_draft_read
		unread = auto_draft_read.get_unread_auto_draft_names
		for qty in (2, 4):
			order = self.fixture.order(qty)
			orders.append(order)
			auto.process(order.name)
			mr = frappe.get_doc("Material Request", self.demand(order).supplies[0].reference_name)
			mr.custom_preferred_supplier = self.supplier
			mr.submit()
			if qty == 4:
				comp = frappe.get_doc(
					"Purchase Comparison", purchase_comparison.create_from_material_request(mr.name)
				)
				purchase_comparison.run_comparison(comp)
				comp.save()
				selected = next(r for r in comp.rows if r.selected)
				manual = supplier_purchase_consolidation.create_supplier_purchase_order(
					self.supplier, [dict(comparison_row=selected.name, qty=qty)]
				)
				self.assertEqual(len(manual), 1)
			names = supply_buying.process_request(mr.name)
			self.assertEqual(len(names), 1, self.demand(order).buying_note)
			if qty == 2:
				(first_po,) = names
				original_revision = frappe.db.get_value("Purchase Order", first_po, DRAFT_REVISION)
				self.assertTrue(original_revision)
				self.assertEqual(unread("Purchase Order", names), names)
				self.assertTrue(read("Purchase Order", first_po, original_revision)["read"])
				self.assertEqual(unread("Purchase Order", names), [])
		self.assertEqual(names, [first_po])
		po = frappe.get_doc("Purchase Order", names[0])
		revision = po.get(DRAFT_REVISION)
		self.assertNotEqual(revision, original_revision)
		self.assertFalse(read(po.doctype, po.name, original_revision)["read"])
		self.assertEqual(unread(po.doctype, names), names)
		self.assertTrue(read(po.doctype, po.name, revision)["read"])
		po.remarks = "Administrative note"
		po.save()
		self.assertEqual(po.get(DRAFT_REVISION), revision)
		self.assertEqual(supply_buying.process_request(mr.name), names)
		self.assertEqual(po.reload().get(DRAFT_REVISION), revision)
		self.assertEqual(unread(po.doctype, names), [])
		self.assertEqual([r.qty for r in po.items], [2, 4])
		self.assertEqual({r.sales_order_item for r in po.items}, {o.items[0].name for o in orders})
		self.assertTrue(
			all(r.purchase_order_item in {i.name for i in po.items} for r in po.custom_source_allocations)
		)
		auto.process(orders[0].name)
		view = supply_view.get_plan("Sales Order", orders[0].name)[0]
		self.assertEqual(view.customer_order_no, orders[0].po_no)
		self.assertIn("Purchasing to submit order", view.next_actions)
		self.assertIn(po.name, [r["name"] for r in view.references])
		frappe.db.set_value(po.doctype, po.name, DRAFT_REVISION, None)
		backfill_generated_purchase_orders()
		historical_revision = po.reload().get(DRAFT_REVISION)
		self.assertTrue(historical_revision)
		backfill_generated_purchase_orders()
		self.assertEqual(po.reload().get(DRAFT_REVISION), historical_revision)

	def test_unread_drafts_follow_shortage_purchase_to_production(self):
		from erpnext.manufacturing.doctype.work_order.work_order import create_pick_list
		from frappe.model.mapper import make_mapped_doc

		from client_akivision.utils import quality_release
		from client_akivision.utils.auto_draft_origin import TEMPLATE_DOCTYPE

		def assert_unread(doc, expected=True):
			names = auto_draft_read.get_unread_auto_draft_names(doc.doctype, [doc.name])
			self.assertEqual(names, [doc.name] if expected else [], doc.doctype)

		def save_template(values):
			doc = frappe.get_doc(values)
			reference = doc.get(DRAFT_REVISION)
			self.assertTrue(frappe.db.exists(TEMPLATE_DOCTYPE, reference), doc.doctype)
			self.assertFalse(frappe.db.exists(doc.doctype, {DRAFT_REVISION: reference}))
			doc.insert()
			self.assertNotEqual(doc.get(DRAFT_REVISION), reference)
			self.assertEqual(frappe.db.get_value(TEMPLATE_DOCTYPE, reference, "saved_document"), doc.name)
			assert_unread(doc)
			return doc

		wip = frappe.get_doc(dict(
			doctype="Warehouse", warehouse_name="Unread Draft WIP", company=self.company.name,
			custom_aki_stock_state="Available",
		)).insert()
		raw = self.component()
		self.make_bom(self.item, raw.name, 2)
		self.set_mode(self.item, "自制")
		self.set_mode(raw.name, "外购")
		self.quote(raw.name)
		order = self.fixture.order(2)
		(work,) = auto.process(order.name)["work_orders"]
		demand = self.demand(order, raw.name)
		request = next(row.reference_name for row in demand.supplies if row.kind == "Request")
		mr = frappe.get_doc("Material Request", request)
		assert_unread(mr)
		mr.custom_preferred_supplier = self.supplier
		mr.submit()
		(po_name,) = supply_buying.process_request(mr.name)
		po = frappe.get_doc("Purchase Order", po_name)
		assert_unread(po)
		po.submit()
		assert_unread(po, False)
		native_receipt = make_mapped_doc(
			"erpnext.buying.doctype.purchase_order.purchase_order.make_purchase_receipt", po.name
		)
		self.assertTrue(native_receipt.get(DRAFT_REVISION))
		self.assertFalse(frappe.db.exists(native_receipt.doctype, {DRAFT_REVISION: native_receipt.get(DRAFT_REVISION)}))
		notice = rollout.historical_notice(po)
		assert_unread(notice, False)
		copy = frappe.copy_doc(notice, ignore_no_copy=False)
		copy.set(DRAFT_REVISION, frappe.generate_hash(length=12))
		with self.assertRaisesRegex(frappe.ValidationError, "retired"):
			copy.insert()
		notice.submit()
		receipt = save_template(quality_release.make_quarantine_receipt(receiving_notice=notice.name))
		receipt.submit()
		inspection_values = quality_release.make_inspection("Purchase Receipt", receipt.name, receipt.items[0].name)
		frappe.clear_cache()
		frappe.db.savepoint("unread_draft_failed_save")
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc({**inspection_values, "custom_accepted_qty": 5}).insert()
		frappe.db.rollback(save_point="unread_draft_failed_save")
		inspection_values["custom_accepted_qty"] = 4
		inspection = save_template(inspection_values)
		with self.assertRaisesRegex(frappe.ValidationError, "has already been saved"):
			frappe.get_doc(inspection_values).insert()
		inspection.submit()
		release = save_template(quality_release.make_release(inspection.name, 4, accepted_warehouse=self.wh))
		release.submit()

		wo = frappe.get_doc("Work Order", work)
		wo.update(dict(source_warehouse=self.wh, wip_warehouse=wip.name, skip_transfer=0))
		wo.save()
		wo.submit()
		map_stock_entry = frappe.get_attr(frappe.override_whitelisted_method(
			"erpnext.manufacturing.doctype.work_order.work_order.make_stock_entry"
		))
		transfer_values = map_stock_entry(wo.name, "Material Transfer for Manufacture", 2)
		self.assertTrue(frappe.db.exists(TEMPLATE_DOCTYPE, transfer_values[DRAFT_REVISION]))
		pick_list = create_pick_list(wo.name, for_qty=2).insert().submit()
		make_stock_entry = frappe.get_attr(frappe.override_whitelisted_method(
			"erpnext.stock.doctype.pick_list.pick_list.create_stock_entry"
		))
		transfer = save_template(make_stock_entry(pick_list.as_json()))
		self.assertEqual(transfer.pick_list, pick_list.name)
		transfer.submit()
		manufacture = map_stock_entry(wo.name, "Manufacture", 2)
		manufacture["stock_entry_type"] = manufacture.get("stock_entry_type") or "Manufacture"
		save_template(manufacture)

	def test_full_stock_shows_shipped_sales_line_without_a_planning_record(self):
		self.stock(self.item, 2)
		order = self.fixture.order(2)
		self.assertTrue(order.custom_aki_plan_supply)
		pending = fulfilment_tasks.get_progress(order.doctype, order.name, waiting=True)
		self.assertEqual((pending.next_documents, pending.issues), ([], []))
		result = auto.process(order.name)
		self.assertEqual(frappe.db.count("AKI Supply Demand", {"sales_order": order.name}), 0, result)
		delivery = {"doctype": "Delivery Note", "name": result["delivery_note"]}
		progress = fulfilment_tasks.get_progress(order.doctype, order.name, waiting=True)
		self.assertEqual(progress.next_documents, [delivery])
		with patch.object(supply_view, "_get_plan", side_effect=AssertionError("Link check must not rebuild the plan")):
			self.assertEqual(fulfilment_tasks.get_progress(order.doctype, order.name, links_only=True).next_documents, [delivery])
		(view,) = supply_view.get_plan("Sales Order", order.name)
		self.assertEqual(
			(view.status, view.ordered_qty, view.delivered_qty, view.required_qty), ("Delivered", 2, 2, 0)
		)
		self.assertIn(delivery, view.references)

	def test_waiting_delivery_replan_reuses_an_unchanged_draft(self):
		order = self.fixture.order(5)
		result = auto.process(order.name)
		draft = frappe.get_doc("Delivery Note", result["draft"])
		seen = frappe.as_json(["Administrator", "Guest"], indent=None)
		frappe.db.set_value("Delivery Note", draft.name, "_seen", seen, update_modified=False)
		task = frappe.db.get_value("ToDo", {"reference_type": "Delivery Note", "reference_name": draft.name,
			"custom_aki_warehouse_task": 1}, "modified")
		stored = draft.modified, draft.items[0].name, task
		self.assertEqual(auto.process(order.name)["draft"], draft.name)
		draft.reload()
		task = frappe.db.get_value("ToDo", {"reference_type": "Delivery Note", "reference_name": draft.name,
			"custom_aki_warehouse_task": 1}, "modified")
		self.assertEqual((draft.modified, draft.items[0].name, task), stored)
		self.assertEqual(frappe.db.get_value("Delivery Note", draft.name, "_seen"), seen)

	def test_waiting_delivery_replan_blocks_a_disabled_warehouse(self):
		order = self.fixture.order(5)
		draft = frappe.get_doc("Delivery Note", auto.process(order.name)["draft"])
		warehouse = frappe.get_doc("Warehouse", draft.items[0].warehouse)
		warehouse.disabled = 1
		warehouse.save()

		result = auto.process(order.name)
		self.assertTrue(result["issues"])
		self.assertEqual(draft.reload().custom_aki_dispatch_status, "Blocked")
		self.assertTrue(order.reload().custom_aki_fulfilment_paused)

	def test_waiting_delivery_replan_blocks_a_non_sales_item(self):
		order = self.fixture.order(5)
		draft = frappe.get_doc("Delivery Note", auto.process(order.name)["draft"])
		item = frappe.get_doc("Item", draft.items[0].item_code)
		item.is_sales_item = 0
		item.save()

		result = auto.process(order.name)
		self.assertTrue(result["issues"])
		self.assertEqual(draft.reload().custom_aki_dispatch_status, "Blocked")
		self.assertTrue(order.reload().custom_aki_fulfilment_paused)

	def test_quick_sales_links_filter_the_underlying_documents(self):
		order, request = self.purchase_request(5)
		draft = auto.drafts(order)[0].name
		links = fulfilment_tasks.get_progress(order.doctype, order.name, links_only=True).next_documents
		self.assertEqual(links, [{"doctype": "Delivery Note", "name": draft}])
		has_permission = frappe.has_permission

		def hide_delivery(doctype, *args, **kwargs):
			permission = args[0] if args else kwargs.get("ptype", "read")
			if doctype == "Delivery Note" and permission == "read":
				return False
			return has_permission(doctype, *args, **kwargs)

		with patch.object(frappe, "has_permission", side_effect=hide_delivery):
			quick = fulfilment_tasks.get_progress(order.doctype, order.name, links_only=True)
		self.assertEqual(quick.next_documents, [{"doctype": "Material Request", "name": request.name}])

	def test_multiple_sales_lines_consume_the_same_locked_stock_pool_once(self):
		frappe.db.set_single_value("Selling Settings", "allow_multiple_items", 1)
		self.stock(self.item, 5)
		order = self.fixture.order(8, items=[self.sales_line(self.item, 4, 5), self.sales_line(self.item, 4, 8)])
		result = auto.process(order.name)
		self.assertTrue(result["delivery_note"], result)
		self.assertEqual([row.delivered_qty for row in order.reload().items], [4, 1])
		demand = self.demand(order)
		self.assertEqual((demand.sales_order_item, demand.required_qty), (order.items[1].name, 3))

	def test_reduction_before_worker_prevents_obsolete_purchase(self):
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		self.set_mode(self.item, "外购")
		order = self.fixture.order(8)
		auto.process(order.name)
		d = self.demand(order)
		mr = frappe.get_doc("Material Request", d.supplies[0].reference_name)
		mr.custom_preferred_supplier = self.supplier
		mr.submit()
		row = order.items[0].as_dict()
		row.update(dict(docname=row.name, qty=3))
		update_child_qty_rate("Sales Order", frappe.as_json([row]), order.name)
		self.assertEqual(order.reload().items[0].stock_qty, 3)
		self.assertEqual(supply_buying.process_request(mr.name), [])
		self.assertEqual(
			d.reload().buying_note,
			frappe._("Existing supply exceeds the outstanding demand. Review the linked documents."),
		)
		auto.process(order.name)
		self.assertEqual((d.reload().required_qty, d.arranged_qty, d.status), (3, 8, "Review"))
		self.assertEqual(frappe.db.count("Material Request", {"custom_aki_supply_demand": d.name}), 1)

	def test_cancel_free_incoming_releases_it_for_next_sales_line(self):
		self.purchase(self.item, 2)
		first = self.fixture.order(2)
		auto.process(first.name)
		self.assertEqual(self.demand(first).incoming_qty, 2)
		first.reload().cancel()
		self.assertEqual(self.demand(first).status, "Released")
		next_order = self.fixture.order(2)
		auto.process(next_order.name)
		self.assertEqual(self.demand(next_order).incoming_qty, 2)

	def test_same_product_lines_wait_for_unassigned_legacy_purchase(self):
		frappe.db.set_single_value("Selling Settings", "allow_multiple_items", 1)
		self.set_mode(self.item, "外购")
		order = self.fixture.order(
			2,
			items=[
				dict(
					item_code=self.item,
					qty=2,
					rate=100,
					warehouse=self.wh,
					delivery_date=add_days(today(), 7),
				)
				for _ in range(2)
			],
		)
		po = self.purchase(self.item, 3)
		# A pre-migration purchase row carries the order header only.
		frappe.db.set_value("Purchase Order Item", po.items[0].name, "sales_order", order.name)
		auto.process(order.name)
		rows = supply_view.get_plan("Sales Order", order.name)
		self.assertEqual(len(rows), 2)
		self.assertTrue(all(r.status == "Review" and r.shortage_qty == 2 for r in rows))
		self.assertTrue(all({"doctype": "Purchase Order", "name": po.name} in r.references for r in rows))
		self.assertFalse(
			frappe.db.exists("Material Request", {"custom_shortage_source_sales_order": order.name})
		)

	def _item_settings(self, code, **values):
		frappe.db.set_value("Item", code, values)
		frappe.clear_document_cache("Item", code)

	def test_infer_only_residual_shortages_and_keep_draft_provenance(self):
		lens, barrel = self.component(), self.component()
		self._item_settings(lens.name, item_group="镜片", is_purchase_item=1)
		self._item_settings(barrel.name, item_group="五金", is_purchase_item=1)
		self._item_settings(self.item, item_group="成品", is_purchase_item=0)
		self.make_bom(
			self.item,
			lens.name,
			2,
			extra=[
				dict(
					item_code=barrel.name,
					qty=1,
					rate=20,
					uom="Nos",
					stock_uom="Nos",
					source_warehouse=self.wh,
				)
			],
		)
		self.stock(self.item, 2)
		self.stock(lens.name, 6)
		self.purchase(barrel.name, 3)
		order = self.fixture.order(10)
		self.assertEqual(order.reload().get(supply_setup.INFER_SUPPLY_FIELD), 1)
		result = auto.process(order.name)
		self.assertEqual(len(result["work_orders"]), 1, result)
		self.assertEqual(len(result["material_requests"]), 2)
		work = frappe.get_doc("Work Order", result["work_orders"][0])
		self.assertEqual((work.qty, work.docstatus), (8, 0))
		for code, qty in ((lens.name, 10), (barrel.name, 5)):
			d = self.demand(order, code)
			self.assertEqual((d.work_order, d.route_basis, d.arranged_qty), (work.name, "BuyMaterial", qty))
			self.assertFalse(d.route_choice)
			request = next(r.reference_name for r in d.supplies if r.kind == "Request")
			mr = frappe.get_doc("Material Request", request)
			self.assertEqual((mr.docstatus, mr.items[0].qty), (0, qty))
			self.assertFalse(mr.items[0].warehouse)
		retry = auto.process(order.name)
		self.assertFalse(retry.get("material_requests") or retry["work_orders"])
		rows = {r.item_code: r for r in supply_view.get_plan("Sales Order", order.name)}
		self.assertEqual(rows[self.item].route_basis, "MakeOnly")
		self.assertEqual(rows[lens.name].supply_methods, ["Purchase"])
		self.assertEqual(rows[barrel.name].route_basis, "BuyMaterial")
		self.assertTrue(all(r.decision_reason and not r.can_choose for r in rows.values()))

	def test_existing_order_never_opts_in_and_manual_choice_wins_over_item_change(self):
		self._item_settings(self.item, item_group="镜片", is_purchase_item=1)
		order = self.fixture.order(2)
		frappe.db.set_value("Sales Order", order.name, supply_setup.INFER_SUPPLY_FIELD, 0)
		auto.process(order.name)
		d = self.demand(order)
		self.assertEqual(d.status, "Choose Source")
		# Old rows can still have a blank basis when the order is first paused after upgrading.
		d.db_set("route_basis", None)
		order.reload().update_status("On Hold")
		self.assertEqual((d.reload().status, d.route_basis), ("Released", "Legacy"))
		self.set_mode(self.item, "外购")
		order.reload().update_status("To Deliver and Bill")
		auto.process(order.name)
		self.assertEqual(d.reload().status, "Choose Source")
		self.assertFalse(d.supplies)
		supply_view.choose_source("Sales Order", order.name, d.name, "Purchase")
		self.set_mode(self.item, "自制")
		auto.process(order.name)
		self.assertEqual(
			(d.reload().status, d.route_choice, d.route_basis), ("Covered", "Purchase", "Manual")
		)
		self.assertEqual(d.supplies[0].kind, "Request")

	def test_legacy_wait_survives_temporary_block_and_incoming_coverage(self):
		self._item_settings(self.item, item_group="五金", is_purchase_item=1)
		order = self.fixture.order(5)
		frappe.db.set_value("Sales Order", order.name, supply_setup.INFER_SUPPLY_FIELD, 0)
		auto.process(order.name)
		d = self.demand(order)
		self.assertEqual(d.status, "Choose Source")
		self._item_settings(self.item, is_purchase_item=0)
		auto.process(order.name)
		self.assertEqual((d.reload().status, d.route_basis), ("Review", "Legacy"))
		self._item_settings(self.item, is_purchase_item=1, custom_supply_mode="外购")
		self.assertFalse(auto.process(order.name).get("material_requests"))
		self.assertEqual(d.reload().status, "Choose Source")
		po = self.purchase(self.item, 5)
		auto.process(order.name)
		self.assertEqual((d.reload().status, d.incoming_qty, d.route_basis), ("Covered", 5, "Legacy"))
		po.cancel()
		(view,) = supply_view.get_plan("Sales Order", order.name)
		self.assertEqual((view.status, view.incoming_qty, view.shortage_qty), ("Open", 0, 5))
		self.assertFalse(view.can_choose or view.references)
		self.assertFalse(auto.process(order.name).get("material_requests"))
		(view,) = supply_view.get_plan("Sales Order", order.name)
		self.assertEqual((view.status, view.available_routes), ("Choose Source", ["Purchase"]))

	def test_invalid_route_cannot_be_saved_and_old_selection_can_be_corrected(self):
		self._item_settings(self.item, item_group="成品", is_purchase_item=1)
		order = self.fixture.order(2)
		auto.process(order.name)
		row = supply_view.get_plan("Sales Order", order.name)[0]
		self.assertEqual(
			(row.status, row.route_basis, row.available_routes), ("Choose Source", "Finished", ["Purchase"])
		)
		with self.assertRaises(frappe.ValidationError):
			supply_view.choose_source("Sales Order", order.name, row.name, "Manufacture", row.choice_revision)
		d = self.demand(order)
		self.assertFalse(d.route_choice)
		d.db_set(dict(route_choice="Manufacture", status="Review", route_basis=None))
		before = supply_view.get_plan("Sales Order", order.name)[0]
		self.assertTrue(before.can_choose)
		self.set_mode(self.item, "外购")
		auto.process(order.name)
		current = supply_view.get_plan("Sales Order", order.name)[0]
		self.assertEqual((current.status, current.route_basis), ("Review", "InvalidChoice"))
		self.assertFalse(current.references)
		with self.assertRaises(frappe.ValidationError):
			supply_view.choose_source("Sales Order", order.name, d.name, "Purchase", before.choice_revision)
		supply_view.choose_source("Sales Order", order.name, d.name, "Purchase", current.choice_revision)
		auto.process(order.name)
		self.assertEqual(d.reload().arranged_qty, 2)
		self.assertFalse(supply_view.get_plan("Sales Order", order.name)[0].can_choose)

	def test_unfulfilled_orders_can_infer_a_unique_unselected_bom(self):
		raw = self.component()
		self.set_mode(self.item, "自制")
		old = self.fixture.order(1)
		frappe.db.set_value("Sales Order", old.name, supply_setup.INFER_SUPPLY_FIELD, 0)
		new = self.fixture.order(2)
		bom = self.make_bom(self.item, raw.name, 1)
		self._item_settings(self.item, default_bom=None)
		(old_work,) = auto.process(old.name)["work_orders"]
		(work,) = auto.process(new.name)["work_orders"]
		self.assertEqual(frappe.db.get_value("Work Order", work, "bom_no"), bom.name)
		self.assertEqual(frappe.db.get_value("Work Order", old_work, "bom_no"), bom.name)
		self.assertEqual(self.demand(old).route_basis, "ItemManufacture")

	def test_claim_choice_before_enqueue_and_recheck_permissions_and_stock(self):
		raw = self.component()
		self.set_mode(self.item, "可外购/可自制")
		order = self.fixture.order(2)
		auto.process(order.name)
		self.make_bom(self.item, raw.name, 1)
		plan = supply_view.get_plan("Sales Order", order.name)[0]
		self.assertCountEqual(plan.available_routes, ["Purchase", "Manufacture"])
		original = frappe.permissions.has_permission

		def no_purchase(doctype, ptype="read", *args, **kwargs):
			if (doctype, ptype) == ("Material Request", "create"):
				return False
			return original(doctype, ptype, *args, **kwargs)

		with patch.object(frappe.permissions, "has_permission", side_effect=no_purchase):
			self.assertEqual(
				supply_view.get_plan("Sales Order", order.name)[0].available_routes, ["Manufacture"]
			)
			with self.assertRaises(frappe.PermissionError):
				supply_view.choose_source(
					"Sales Order", order.name, plan.name, "Purchase", plan.choice_revision
				)
			self.assertFalse(self.demand(order).route_choice)
		with patch.object(supply_events, "enqueue_order") as enqueue:
			for _ in range(2):
				supply_view.choose_source(
					"Sales Order", order.name, plan.name, "Purchase", plan.choice_revision
				)
			with self.assertRaises(frappe.ValidationError):
				supply_view.choose_source(
					"Sales Order", order.name, plan.name, "Manufacture", plan.choice_revision
				)
			enqueue.assert_called_once_with(order.name)
		d = self.demand(order)
		self.assertEqual((d.status, d.route_choice), ("Open", "Purchase"))
		self.stock(self.item, 2)
		auto.process(order.name)
		self.assertFalse(frappe.db.exists("Material Request", {"custom_aki_supply_demand": d.name}))

	def test_changed_purchase_permission_and_fresh_stock_block_stale_choice(self):
		self.set_mode(self.item, "可外购/可自制")
		order = self.fixture.order(2)
		auto.process(order.name)
		d = self.demand(order)
		self._item_settings(self.item, is_purchase_item=0)
		with self.assertRaises(frappe.ValidationError):
			supply_view.choose_source("Sales Order", order.name, d.name, "Purchase")
		self.assertFalse(supply_view.get_plan("Sales Order", order.name)[0].can_choose)
		self._item_settings(self.item, is_purchase_item=1)
		self.stock(self.item, 2)
		with self.assertRaises(frappe.ValidationError):
			supply_view.choose_source("Sales Order", order.name, d.name, "Purchase")
		self.assertFalse(d.reload().route_choice)

	def test_choice_rechecks_live_quantity_before_worker_changes_revision(self):
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		self._item_settings(self.item, item_group="成品", is_purchase_item=1)
		order = self.fixture.order(2)
		auto.process(order.name)
		(plan,) = supply_view.get_plan("Sales Order", order.name)
		row = order.items[0].as_dict()
		row.update(docname=row.name, qty=20)
		update_child_qty_rate("Sales Order", frappe.as_json([row]), order.name)
		self.assertEqual((plan.shortage_qty, order.reload().items[0].stock_qty), (2, 20))
		self.assertEqual(plan.choice_revision, str(self.demand(order).modified))
		with patch.object(supply_events, "enqueue_order") as enqueue:
			with self.assertRaises(frappe.ValidationError):
				supply_view.choose_source(
					"Sales Order", order.name, plan.name, "Purchase", plan.choice_revision
				)
			enqueue.assert_not_called()
		self.assertFalse(self.demand(order).route_choice)
		self.assertFalse(auto.process(order.name).get("material_requests"))
		(fresh,) = supply_view.get_plan("Sales Order", order.name)
		self.assertEqual(fresh.shortage_qty, 20)
		supply_view.choose_source("Sales Order", order.name, fresh.name, "Purchase", fresh.choice_revision)
		(mr,) = auto.process(order.name)["material_requests"]
		self.assertEqual(frappe.get_doc("Material Request", mr).items[0].qty, 20)

	def test_partial_stock_and_incoming_changes_require_fresh_confirmation(self):
		self.set_mode(self.item, "可外购/可自制")
		order = self.fixture.order(5)
		auto.process(order.name)
		for change, shortage in ((self.stock, 5), (self.purchase, 4)):
			(plan,) = supply_view.get_plan("Sales Order", order.name)
			self.assertEqual(plan.shortage_qty, shortage)
			change(self.item, 1)
			with self.assertRaises(frappe.ValidationError):
				supply_view.choose_source(
					"Sales Order", order.name, plan.name, "Purchase", plan.choice_revision
				)
			self.assertFalse(self.demand(order).route_choice)
			self.assertFalse(auto.process(order.name).get("material_requests"))
		self.assertEqual(self.demand(order).shortage_qty, 3)

	def test_resumed_managed_issue_requires_refresh_then_explicit_versioned_choice(self):
		from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry

		from client_akivision.utils import layered_manufacturing as layered
		from client_akivision.utils.supplier_purchase_consolidation import (
			create_purchase_requests_for_shortages,
		)

		raw = self.component()
		self.make_bom(self.item, raw.name, 2)
		self.set_mode(self.item, "自制")
		self.set_mode(raw.name, "可外购/可自制")
		order, work = self.submit_sales_work(3)
		d = self.demand(order, raw.name)
		order.update_status("On Hold")
		order.reload().update_status("To Deliver and Bill")
		entry = make_stock_entry(work.name, "Material Transfer for Manufacture", 3)
		row = layered.get_shortage_details(entry)["rows"][0]
		self.assertTrue(row["plan"]["refresh_required"])
		self.assertFalse(row["plan"]["routes"] or row["plan"]["revision"])
		default = layered.get_direct_component_shortage_defaults(entry)["rows"][0]
		self.assertEqual(default["default_source"], "sales_plan")
		key = dict(item_code=raw.name, warehouse=self.wh)
		implicit = dict(**key, create_work_order=False)
		with self.assertRaises(frappe.ValidationError):
			layered.allocate_direct_component_shortage(entry, [implicit])
		refresh = layered.allocate_direct_component_shortage(entry, [dict(**key, plan_only=True)])
		self.assertFalse(refresh["created"] or d.reload().route_choice)
		plan = refresh["rows"][0]["plan"]
		self.assertEqual(plan["routes"], ["Purchase"])
		with self.assertRaises(frappe.ValidationError):
			layered.allocate_direct_component_shortage(entry, [implicit])
		shortcut = create_purchase_requests_for_shortages("Work Order", work.name, [key])
		self.assertFalse(shortcut["created"])
		self.assertEqual(shortcut["failures"][0]["item_code"], raw.name)
		self.assertFalse(d.reload().route_choice or d.supplies)
		self.stock(raw.name, 1)
		with self.assertRaises(frappe.ValidationError):
			layered.allocate_direct_component_shortage(entry, [dict(**implicit, revision=plan["revision"])])
		plan = layered.allocate_direct_component_shortage(entry, [dict(**key, plan_only=True)])["rows"][0]["plan"]
		chosen = layered.allocate_direct_component_shortage(
			entry, [dict(**implicit, revision=plan["revision"])]
		)
		self.assertEqual(chosen["created"][0]["doctype"], "Material Request")
		self.assertEqual((d.reload().route_choice, d.arranged_qty), ("Purchase", 5))

	def test_partial_issue_previews_the_quantity_for_the_whole_work_order(self):
		from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry

		from client_akivision.utils import layered_manufacturing as layered

		raw = self.component()
		self.make_bom(self.item, raw.name, 2)
		self.set_mode(self.item, "自制")
		self.set_mode(raw.name, "可外购/可自制")
		order, work = self.submit_sales_work(10)
		entry = make_stock_entry(work.name, "Material Transfer for Manufacture", 2)
		row = layered.get_shortage_details(entry)["rows"][0]
		plan = row["plan"]
		self.assertEqual((row["shortage_qty"], plan["work_shortage_qty"], plan["expected_qty"]), (4, 20, 20))
		key = dict(item_code=raw.name, warehouse=self.wh, create_work_order=False)
		self.stock(raw.name, 1)
		with self.assertRaises(frappe.ValidationError):
			layered.allocate_direct_component_shortage(entry, [dict(**key, revision=plan["revision"])])
		self.assertFalse(self.demand(order, raw.name).route_choice)
		self.assertTrue(layered.get_shortage_details(entry)["rows"][0]["plan"]["refresh_required"])
		auto.process(order.name)
		row = layered.get_shortage_details(entry)["rows"][0]
		plan = row["plan"]
		self.assertEqual((row["shortage_qty"], plan["work_shortage_qty"], plan["expected_qty"]), (3, 19, 19))
		result = layered.allocate_direct_component_shortage(entry, [dict(**key, revision=plan["revision"])])
		mr = frappe.get_doc("Material Request", result["created"][0]["name"])
		self.assertEqual(mr.items[0].qty, plan["expected_qty"])
		self.assertEqual(result["rows"][0]["plan"]["expected_qty"], 0)

	def test_cancelled_component_request_is_discounted_before_replanning(self):
		from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry

		from client_akivision.utils import layered_manufacturing as layered

		raw = self.component()
		self.make_bom(self.item, raw.name, 2)
		self.set_mode(self.item, "自制")
		self._item_settings(raw.name, item_group="镜片", is_purchase_item=1)
		order, work = self.submit_sales_work(3)
		d = self.demand(order, raw.name)
		mr = frappe.get_doc("Material Request", d.supplies[0].reference_name)
		mr.custom_preferred_supplier = self.supplier
		mr.submit()
		mr.cancel()
		entry = make_stock_entry(work.name, "Material Transfer for Manufacture", 3)
		row = layered.get_shortage_details(entry)["rows"][0]
		self.assertEqual((row["pending_qty"], row["allocatable_qty"], row["links"]), (0, 6, []))
		self.assertTrue(row["plan"]["refresh_required"])
		self.assertEqual(d.reload().arranged_qty, 6)  # The read model does not write to the ledger.
		refresh = dict(item_code=raw.name, warehouse=self.wh, plan_only=True)
		result = layered.allocate_direct_component_shortage(entry, [refresh])
		self.assertEqual(len(result["created"]), 1)
		self.assertNotEqual(result["created"][0]["name"], mr.name)
		self.assertEqual(result["rows"][0]["pending_qty"], 6)
		self.assertFalse(layered.allocate_direct_component_shortage(entry, [refresh])["created"])

	def test_managed_issue_separates_drafts_existing_links_and_open_review(self):
		from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry

		from client_akivision.utils import layered_manufacturing as layered

		raw = self.component()
		self.make_bom(self.item, raw.name, 2)
		self.set_mode(self.item, "自制")
		self.set_mode(raw.name, "可外购/可自制")
		order, work = self.submit_sales_work(3)
		entry = make_stock_entry(work.name, "Material Transfer for Manufacture", 3)
		d = self.demand(order, raw.name)
		d.db_set(dict(route_choice="Manufacture", status="Review", reason="Missing BOM", route_basis=None))
		selection = dict(item_code=raw.name, warehouse=self.wh, plan_only=True)
		review = layered.allocate_direct_component_shortage(entry, [selection])
		self.assertFalse(review["created"] or review["existing"])
		self.assertEqual(review["unresolved"][0]["qty"], 6)
		plan = review["rows"][0]["plan"]
		self.assertEqual(plan["routes"], ["Purchase"])
		selection = dict(
			item_code=raw.name, warehouse=self.wh, create_work_order=False, revision=plan["revision"]
		)
		result = layered.allocate_direct_component_shortage(entry, [selection])
		self.assertFalse(result["existing"] or result["unresolved"])
		self.assertEqual(len(result["created"]), 1)
		self.assertEqual(result["created"][0]["doctype"], "Material Request")
		retry = layered.allocate_direct_component_shortage(entry, [selection])
		self.assertFalse(retry["created"] or retry["unresolved"])
		self.assertEqual(retry["existing"], result["created"])
		self.assertEqual(frappe.db.count("Material Request", {"custom_aki_supply_demand": d.name}), 1)

	def test_reselection_cannot_override_an_active_request_or_unrelated_review(self):
		order, mr = self.purchase_request(3)
		d = self.demand(order)
		d.db_set(
			dict(route_choice="Manufacture", status="Review", route_basis="InvalidChoice", shortage_qty=2)
		)
		self.assertFalse(supply_view.get_plan("Sales Order", order.name)[0].can_choose)
		# Simulate an older snapshot while the linked request is already in the database.
		d.db_set(dict(arranged_qty=0))
		with self.assertRaises(frappe.ValidationError):
			supply_view.choose_source("Sales Order", order.name, d.name, "Purchase", str(d.modified))
		d.db_set(dict(route_basis="Blocked"))
		self.assertFalse(supply_view.get_plan("Sales Order", order.name)[0].can_choose)
		self.assertEqual(mr.reload().docstatus, 0)

	def test_cancelled_request_is_not_listed_as_existing_supply(self):
		order, mr = self.purchase_request(2)
		mr.submit()
		mr.cancel()
		(pending,) = supply_view.get_plan("Sales Order", order.name)
		self.assertEqual((pending.status, pending.arranged_qty, pending.shortage_qty), ("Open", 0, 2))
		self.assertFalse(pending.references or pending.supply_methods or pending.can_choose)
		result = auto.process(order.name)
		(replacement,) = result["material_requests"]
		self.assertNotEqual(replacement, mr.name)
		(plan,) = supply_view.get_plan("Sales Order", order.name)
		self.assertEqual(plan.references, [dict(doctype="Material Request", name=replacement)])
		self.assertEqual((plan.status, plan.arranged_qty, plan.shortage_qty), ("Covered", 2, 0))

	def test_bom_invalidated_on_raw_material_never_falls_back_to_purchase(self):
		raw = self.component()
		self._item_settings(self.item, item_group="五金", is_purchase_item=1)
		bom = self.make_bom(self.item, raw.name, 1)
		order = self.fixture.order(2)
		frappe.db.set_value("BOM", bom.name, "is_active", 0)
		auto.process(order.name)
		d = self.demand(order)
		self.assertEqual((d.status, d.route_basis), ("Choose Source", "CheckBOM"))
		self.assertFalse(d.supplies)
		with self.assertRaises(frappe.ValidationError):
			supply_view.choose_source("Sales Order", order.name, d.name, "Manufacture")
		self.assertFalse(d.reload().route_choice)
