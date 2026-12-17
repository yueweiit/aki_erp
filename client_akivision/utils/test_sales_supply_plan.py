"""Native AKI supply planning regression. Run in an isolated, migrated Bench test site."""

import unittest
from unittest.mock import patch

import frappe
from frappe.utils import add_days, flt, getdate, today

from client_akivision.utils import auto_draft_read
from client_akivision.utils import automatic_delivery as auto
from client_akivision.utils import supply_buying, supply_events, supply_setup, supply_stock, supply_view
from client_akivision.utils import test_rollout_workflow as rollout
from client_akivision.utils.auto_draft_rules import DRAFT_REVISION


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

	def purchase(self, item, qty, when=None, batches=()):
		date = when or add_days(today(), 2)
		po = frappe.get_doc(
			dict(
				doctype="Purchase Order",
				company=self.company.name,
				supplier=self.supplier,
				transaction_date=today(),
				schedule_date=date,
				items=[dict(item_code=item, qty=qty, rate=12, warehouse=self.wh, schedule_date=date)],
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

	def make_bom(self, product, component, qty, *, output_qty=1):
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
					)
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
			queue="short",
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
		frappe.enqueue.assert_any_call(
			supply_buying.process_request,
			material_request=mr.name,
			comparison_name=comp2.name,
			enqueue_after_commit=True,
			queue="short",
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
		from client_akivision.utils.purchase_quality_flow import create_receiving_notice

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
		notice = frappe.get_doc(
			"Purchase Receiving Notice", create_receiving_notice(po.name)["receiving_notice"]
		)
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
			queue="short",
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
		result = auto.process(later.name)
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

	def test_delayed_worker_respects_earlier_delivery_and_partial_quality_release(self):
		from client_akivision.utils import quality_release
		from client_akivision.utils.purchase_quality_flow import create_receiving_notice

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
		notice = frappe.get_doc(
			"Purchase Receiving Notice", create_receiving_notice(po.name)["receiving_notice"]
		)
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
		from client_akivision.utils.purchase_quality_flow import create_receiving_notice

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
		notice = frappe.get_doc("Purchase Receiving Notice", create_receiving_notice(po.name)["receiving_notice"])
		assert_unread(notice)
		copy = frappe.copy_doc(notice, ignore_no_copy=False)
		self.assertFalse(copy.get(DRAFT_REVISION))
		copy.set(DRAFT_REVISION, notice.get(DRAFT_REVISION))
		copy.insert()
		assert_unread(copy, False)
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
		result = auto.process(order.name)
		self.assertEqual(frappe.db.count("AKI Supply Demand", {"sales_order": order.name}), 0, result)
		(view,) = supply_view.get_plan("Sales Order", order.name)
		self.assertEqual(
			(view.status, view.ordered_qty, view.delivered_qty, view.required_qty), ("Delivered", 2, 2, 0)
		)
		self.assertIn({"doctype": "Delivery Note", "name": result["delivery_note"]}, view.references)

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
